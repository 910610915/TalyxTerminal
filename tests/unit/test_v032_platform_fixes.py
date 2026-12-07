"""Unit tests for v0.3.2 Block 1 platform fixes:
- Desktop window restore visibility ordering & non-blocking maximized dispatch (A1).
- Desktop Bridge backoff reconnect loop & reconnect hook without deadlock (A2).
- Host /ws/bridge process-unique bootId & loopback keepalive options (A3).
- Platform global setting autoSaveWorkspaces (C1).
- Two-phase workspace save rollback on overwrite and first save (D1).
- Workspace close event delivery barrier & module endpoint flush (D2).
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets
from fastapi.testclient import TestClient
from talyx_sdk.errors import ContractError

from host.app import Host, HostConfig
from host.desktop import app as desktop_app
from host.desktop import install as desktop_install
from host.desktop.bridge import Bridge
from host.secrets import MemorySecrets
from host.server import create_app, server_options
from host.supervisor import ModuleEndpoint
from host.updates import Updates, current_version, release
from host.workspaces import Workspaces


def _valid_workspace_payload(panel_id: str = "p1", title: str = "Panel 1") -> dict:
    return {
        "version": 6,
        "layout": {
            "grid": {
                "root": {"type": "branch", "data": []},
                "width": 1000,
                "height": 1000,
                "orientation": "HORIZONTAL",
            },
            "panels": {panel_id: {"id": panel_id, "contentComponent": "module", "title": title}},
        },
        "panels": [{"id": panel_id, "kind": "module:demo", "state": {"x": 1}}],
        "activePanelId": panel_id,
    }


def test_desktop_restore_shows_webview_before_js_and_never_blocks(monkeypatch, tmp_path):
    """Restoring or maximizing a desktop window makes WebView2 visible immediately and dispatches JS asynchronously."""
    events: list[str] = []
    js_started = threading.Event()
    js_release = threading.Event()
    js_calls: list[str] = []

    class _EventSlot:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

        def fire(self):
            for fn in list(self.handlers):
                fn()

    class _FakeWindow:
        def __init__(self):
            self.events = SimpleNamespace(
                before_show=_EventSlot(),
                before_load=_EventSlot(),
                loaded=_EventSlot(),
                closing=_EventSlot(),
                closed=_EventSlot(),
                maximized=_EventSlot(),
                restored=_EventSlot(),
                minimized=_EventSlot(),
            )
            self.native = SimpleNamespace(Invoke=lambda fn: fn())

        def show(self):
            events.append("window.show")

        def evaluate_js(self, script: str):
            events.append("js.start")
            js_started.set()
            assert js_release.wait(timeout=5.0)
            js_calls.append(script)
            events.append("js.end")

    fake_window = _FakeWindow()
    monkeypatch.setattr(desktop_app.webview, "create_window", lambda *_a, **_kw: fake_window)

    desktop = desktop_app.Desktop("http://127.0.0.1:8760/", backend_port=8760, data_root=tmp_path)
    monkeypatch.setattr(desktop, "page_shown", lambda _state, shown: events.append(f"page_shown:{shown}"))

    state = desktop.open_window()
    state.ready = True

    # Even while evaluate_js is blocked (simulating a suspended WebView2 renderer), restored returns immediately
    # AFTER page_shown(True) has already executed.
    t0 = time.monotonic()
    fake_window.events.restored.fire()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert events[0] == "page_shown:True"
    assert js_started.wait(timeout=2.0)

    # Rapid maximize while restore JS is still in flight coalesces cleanly without spawning unbounded threads.
    fake_window.events.maximized.fire()
    assert events.count("page_shown:True") == 2
    js_release.set()

    deadline = time.monotonic() + 3.0
    while len(js_calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(js_calls) == 2
    assert "maximized:false" in js_calls[0].lower()
    assert "maximized:true" in js_calls[1].lower()

    # bring_to_front makes WebView2 visible before window.show() so the dark form background never blocks the page.
    events.clear()
    state.frame = None
    desktop.bring_to_front(state)
    assert events == ["page_shown:True", "window.show"]


def test_desktop_bridge_reconnects_after_disconnect_and_runs_reconnect_hook(tmp_path):
    """Desktop Bridge survives a /ws/bridge drop with backoff reconnect and serves calls after reconnecting."""
    token_dir = tmp_path / "host"
    token_dir.mkdir(parents=True)
    (token_dir / "instance.json").write_text(json.dumps({"desktopToken": "tok-1"}), encoding="utf-8")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    connections = 0
    drop_first_server_side = threading.Event()
    server_ready = threading.Event()
    stop_server = threading.Event()
    reconnect_calls: list[dict] = []
    reconnected_event = threading.Event()

    async def serve():
        nonlocal connections

        async def handler(ws):
            nonlocal connections
            connections += 1
            conn_no = connections
            await ws.send(json.dumps({"t": "welcome", "session": f"s-{conn_no}", "bootId": "boot-1"}).encode() + b"\n")
            if conn_no == 1:
                await asyncio.to_thread(drop_first_server_side.wait, 5.0)
                await ws.close(code=1011, reason="simulated sleep drop")
                return
            async for raw in ws:
                head, _, _body = raw.partition(b"\n")
                env = json.loads(head)
                if env.get("t") == "call":
                    await ws.send(
                        json.dumps({"t": "result", "id": env["id"]}).encode()
                        + b"\n"
                        + json.dumps({"ok": True, "conn": conn_no, "cap": env["cap"]}).encode()
                    )

        async with websockets.serve(handler, "127.0.0.1", port, ping_interval=None):
            server_ready.set()
            while not stop_server.is_set():
                await asyncio.sleep(0.02)

    server_thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    server_thread.start()
    assert server_ready.wait(timeout=5.0)

    bridge_ref: list[Bridge] = []

    def on_reconnect():
        # Calling bridge.call inside on_reconnect must NOT deadlock the reader thread.
        res = bridge_ref[0].call("platform.settings.read", {"keys": ["language"]}, timeout=5.0)
        reconnect_calls.append(res)
        reconnected_event.set()

    bridge = Bridge(
        f"ws://127.0.0.1:{port}/ws/bridge",
        tmp_path,
        on_reconnect=on_reconnect,
        reconnect_delays=(0.05, 0.1),
    )
    bridge_ref.append(bridge)
    try:
        assert bridge.session == "s-1"
        assert bridge.boot_id == "boot-1"
        drop_first_server_side.set()
        assert reconnected_event.wait(timeout=5.0), "Bridge did not reconnect and run hook"
        assert bridge.session == "s-2"
        assert reconnect_calls == [{"ok": True, "conn": 2, "cap": "platform.settings.read"}]
        ans = bridge.call("platform.workspace.list_open", {}, timeout=5.0)
        assert ans == {"ok": True, "conn": 2, "cap": "platform.workspace.list_open"}
    finally:
        bridge.close()
        stop_server.set()
        server_thread.join(timeout=5.0)
        assert not bridge.reader.is_alive()


def test_server_welcome_boot_id_and_loopback_ws_options(tmp_path):
    """Host welcome includes a process-unique bootId; loopback server disables short pong timeout."""
    opts = server_options(8123)
    assert opts["ws_ping_interval"] == 60.0
    assert opts["ws_ping_timeout"] is None

    def make_host(subdir: str) -> Host:
        return Host(
            HostConfig(
                data_dir=tmp_path / subdir / "data",
                user_dir=tmp_path / subdir / "user",
                official_root=tmp_path / subdir / "modules",
                port=8123,
                ui_url="http://127.0.0.1:8123/",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )

    host1 = make_host("h1")
    host2 = make_host("h2")
    assert host1.boot_id != host2.boot_id

    with TestClient(create_app(host1), base_url="http://127.0.0.1:8123") as client:
        with client.websocket_connect("/ws/bridge", headers={"origin": "http://127.0.0.1:8123"}) as ws1:
            msg1 = json.loads(ws1.receive_bytes().partition(b"\n")[0])
        with client.websocket_connect("/ws/bridge", headers={"origin": "http://127.0.0.1:8123"}) as ws2:
            msg2 = json.loads(ws2.receive_bytes().partition(b"\n")[0])

    assert msg1["t"] == "welcome" and msg2["t"] == "welcome"
    assert msg1["bootId"] == host1.boot_id == msg2["bootId"]
    assert msg1["session"] != msg2["session"]


def test_auto_save_workspaces_global_only_setting(tmp_path):
    """autoSaveWorkspaces is declared under General, defaults to False, and rejects workspace overrides."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        spec = host.platform_contract["settings"]["autoSaveWorkspaces"]
        assert spec["globalOnly"] is True
        assert spec["group"] == "General"
        assert spec["default"] is False

        initial = host.settings.read("platform", "global", ["autoSaveWorkspaces"])
        assert initial["values"]["autoSaveWorkspaces"]["value"] is False

        updated = await host.settings.write("platform", "global", {"autoSaveWorkspaces": True})
        assert updated["values"]["autoSaveWorkspaces"]["value"] is True

        opened = await host.workspaces.open({"name": "Desk"})
        with pytest.raises(ContractError) as exc:
            await host.settings.write("platform", opened["workspaceId"], {"autoSaveWorkspaces": False})
        assert exc.value.code == "permission_denied"

    asyncio.run(scenario())


def test_two_phase_workspace_save_rollback_overwrite_and_first_save(tmp_path):
    """Rollback restores the exact prior snapshot on overwrite failure and removes only the snapshot on first-save failure."""

    async def scenario():
        ws = Workspaces(tmp_path / "platform", tmp_path / "workspaces", (tmp_path / "private",))

        # 1. First-save rollback: removes unfinished snapshot file, keeps folder + files intact, resets snapshotId,
        #    and publishes an explicit rollback sync event on workspace.changes.
        change_events: list[dict] = []

        async def collect_changes():
            async for ev in ws.changes():
                change_events.append(ev)
                if len(change_events) >= 3:
                    break

        collector = asyncio.create_task(collect_changes())
        await asyncio.sleep(0)

        opened_new = await ws.open({"name": "Scratch"})
        wid_new = opened_new["workspaceId"]
        folder = Path((await ws.folder(wid_new))["path"])
        (folder / "notes.txt").write_text("keep-me", encoding="utf-8")

        first = await ws.save({"name": "Scratch", "workspace": _valid_workspace_payload("p1", "V1")}, wid_new)
        snap_path = ws.snapshots / f"{first['snapshotId']}.json"
        assert snap_path.is_file()
        assert ws.opened[wid_new]["snapshotId"] == first["snapshotId"]

        rolled = await ws.rollback_save(first["snapshotId"], first["revision"])
        assert rolled["snapshotId"] is None
        assert rolled["revision"] is None
        assert not snap_path.exists()
        assert ws.opened[wid_new]["snapshotId"] is None
        assert (folder / "notes.txt").read_text(encoding="utf-8") == "keep-me"
        await asyncio.wait_for(collector, timeout=2.0)
        assert change_events[-1] == {
            "kind": "saved",
            "workspaceId": wid_new,
            "snapshotId": None,
            "name": "Scratch",
            "revision": None,
            "savedAt": None,
        }

        # 2. Overwrite rollback: restores exact v1 snapshot content, savedAt, name, and revision.
        v1 = await ws.save({"name": "Desk", "workspace": _valid_workspace_payload("p1", "V1")}, wid_new)
        v1_disk = await ws.load(v1["snapshotId"])
        v2 = await ws.save(
            {
                "name": "Desk Renamed",
                "workspace": _valid_workspace_payload("p2", "V2"),
                "snapshotId": v1["snapshotId"],
                "expectedRevision": v1["revision"],
            },
            wid_new,
        )
        assert (await ws.load(v1["snapshotId"]))["revision"] == v2["revision"]

        restored = await ws.rollback_save(v2["snapshotId"], v2["revision"])
        assert restored == {
            "snapshotId": v1["snapshotId"],
            "revision": v1["revision"],
            "savedAt": v1["savedAt"],
            "name": "Desk",
        }
        after_disk = await ws.load(v1["snapshotId"])
        assert after_disk == v1_disk
        assert ws.opened[wid_new]["name"] == "Desk"

        # 3. Conflict guard: rollback with stale revision after a newer save fails with conflict.
        v3 = await ws.save(
            {
                "name": "Desk V3",
                "workspace": _valid_workspace_payload("p3", "V3"),
                "snapshotId": v1["snapshotId"],
                "expectedRevision": v1["revision"],
            },
            wid_new,
        )
        v4 = await ws.save(
            {
                "name": "Desk V4",
                "workspace": _valid_workspace_payload("p4", "V4"),
                "snapshotId": v1["snapshotId"],
                "expectedRevision": v3["revision"],
            },
            wid_new,
        )
        with pytest.raises(ContractError) as exc:
            await ws.rollback_save(v3["snapshotId"], v3["revision"])
        assert exc.value.code == "conflict"
        assert (await ws.load(v1["snapshotId"]))["revision"] == v4["revision"]

    asyncio.run(scenario())


def test_close_workspace_delivers_closed_event_and_flushes_module_endpoints(tmp_path):
    """close_workspace waits for workspace.changes subscribers to receive 'closed' and drains module writers."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
        opened = await host.workspaces.open({"name": "SavedOne"})
        wid = opened["workspaceId"]
        await host.workspaces.save({"name": "SavedOne", "workspace": _valid_workspace_payload()}, wid)

        received: list[dict] = []

        async def consume():
            async for item in host.workspaces.changes():
                received.append(item)
                if item.get("kind") == "closed":
                    break

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0)

        # Register a fake ModuleEndpoint subscribed to platform.workspace.changes to verify flush() runs.
        flushed = False

        class _FakeWriter:
            def is_closing(self):
                return False

            def write(self, _data: bytes):
                pass

            async def drain(self):
                nonlocal flushed
                flushed = True

        fake_proc = SimpleNamespace(module_id="demo")
        endpoint = ModuleEndpoint(fake_proc, _FakeWriter(), pid=1234)
        host.router.subscriptions["sub-1"] = SimpleNamespace(
            origin=endpoint,
            origin_id="o1",
            provider=host.platform,
            capability="platform.workspace.changes",
            caller={"origin": "module", "module": "demo"},
            event=False,
        )

        await host.close_workspace(wid)
        # Immediately upon close_workspace returning, the closed event has already been delivered and drained.
        assert any(ev.get("kind") == "closed" and ev.get("workspaceId") == wid for ev in received)
        assert flushed is True
        await asyncio.wait_for(consumer, timeout=2.0)

    asyncio.run(scenario())


def test_notify_maximized_resets_dispatch_flag_on_unexpected_exception():
    """An unexpected exception from WebView2 evaluate_js must log and reset _maximized_dispatching, never wedge."""

    class _CustomJsError(Exception):
        pass

    state = desktop_app.WindowState()
    state.ready = True
    calls: list[str] = []
    done = threading.Event()

    class _FlakyWindow:
        def __init__(self):
            self.fail_once = True

        def evaluate_js(self, script: str):
            if self.fail_once:
                self.fail_once = False
                raise _CustomJsError("WebView2 disposed")
            calls.append(script)
            done.set()

    state.window = _FlakyWindow()
    state.notify_maximized(True)

    deadline = time.monotonic() + 2.0
    while state._maximized_dispatching and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state._maximized_dispatching is False

    state.notify_maximized(False)
    assert done.wait(timeout=2.0)
    assert len(calls) == 1 and "maximized:false" in calls[0].lower()


def test_desktop_bridge_no_deprecation_warning_reconnect_key_error_and_pending_cleanup(tmp_path):
    """Bridge uses context-managed connect() without warnings, survives KeyError during reconnect, cleans timed-out pending,
    and waits for reconnect across a mid-call socket blip."""
    token_dir = tmp_path / "host"
    token_dir.mkdir(parents=True)
    instance_file = token_dir / "instance.json"
    instance_file.write_text(json.dumps({"desktopToken": "tok-1"}), encoding="utf-8")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    connections = 0
    drop_first = threading.Event()
    server_ready = threading.Event()
    stop_server = threading.Event()
    reconnected = threading.Event()

    async def serve():
        nonlocal connections

        async def handler(ws):
            nonlocal connections
            connections += 1
            conn_no = connections
            await ws.send(json.dumps({"t": "welcome", "session": f"s-{conn_no}", "bootId": "b1"}).encode() + b"\n")
            if conn_no == 1:
                async for raw in ws:
                    head, _, _ = raw.partition(b"\n")
                    env = json.loads(head)
                    if env.get("t") == "call" and env.get("cap") == "slow.timeout":
                        # Deliberately never answer so call() times out and must clean self.pending.
                        await asyncio.to_thread(drop_first.wait, 5.0)
                        await ws.close(code=1011, reason="blip")
                        return
            else:
                reconnected.set()
                async for raw in ws:
                    head, _, _ = raw.partition(b"\n")
                    env = json.loads(head)
                    if env.get("t") == "call":
                        await ws.send(
                            json.dumps({"t": "result", "id": env["id"]}).encode()
                            + b"\n"
                            + json.dumps({"ok": True, "conn": conn_no}).encode()
                        )

        async with websockets.serve(handler, "127.0.0.1", port, ping_interval=None):
            server_ready.set()
            while not stop_server.is_set():
                await asyncio.sleep(0.02)

    server_thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    server_thread.start()
    assert server_ready.wait(timeout=5.0)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        bridge = Bridge(
            f"ws://127.0.0.1:{port}/ws/bridge",
            tmp_path,
            reconnect_delays=(0.03, 0.05),
        )
        try:
            # 1. Timed-out call cleans self.pending via finally.
            with pytest.raises(TimeoutError):
                bridge.call("slow.timeout", {}, timeout=0.1)
            assert bridge.pending == {}

            # 2. Break instance.json (KeyError on desktopToken) before dropping socket: reader thread stays alive
            #    and recovers once instance.json is valid again.
            instance_file.write_text(json.dumps({}), encoding="utf-8")
            drop_first.set()
            time.sleep(0.15)
            assert bridge.reader.is_alive()

            # 3. Call started while socket is None (before restore) waits for reconnect and succeeds within deadline.
            def restore_token():
                time.sleep(0.08)
                instance_file.write_text(json.dumps({"desktopToken": "tok-1"}), encoding="utf-8")

            threading.Thread(target=restore_token, daemon=True).start()
            result = bridge.call("platform.workspace.list_open", {}, timeout=5.0)
            assert result == {"ok": True, "conn": 2}
            assert reconnected.is_set()
        finally:
            bridge.close()
            stop_server.set()
            server_thread.join(timeout=5.0)

    ws_deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning) and "connect()" in str(w.message)]
    assert ws_deprecations == []


def test_auto_update_runs_after_nonzero_backend_exit_and_records_install_errors(monkeypatch, tmp_path):
    """Desktop still runs pending update after non-zero backend exit once backend stopped; install script has
    Get-Process fallback + /LOG + error JSON; Updates._settle surfaces install.json error."""
    started_updates: list[tuple[Path, str, Path]] = []
    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _p: None)
    monkeypatch.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(desktop_app.install, "start", lambda inst, ver, folder: started_updates.append((inst, ver, folder)))
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: SimpleNamespace(run=lambda: None, stop=lambda: None))
    monkeypatch.setattr(desktop_app.Image, "open", lambda *_a, **_kw: object())

    desktop = desktop_app.Desktop("http://127.0.0.1:8765/", backend_port=8765, data_root=tmp_path)
    fake_backend = SimpleNamespace(stdin=None, poll=lambda: 1, wait=lambda timeout=None: 1)

    def fake_start_backend():
        desktop.backend = fake_backend
        desktop.bridge = SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(desktop, "start_backend", fake_start_backend)
    monkeypatch.setattr(desktop, "read_language", lambda: None)
    monkeypatch.setattr(desktop, "open_window", lambda *_a, **_kw: None)

    installer_path = tmp_path / "platform" / "updates" / "TALYX-Setup-9.9.9.exe"
    installer_path.parent.mkdir(parents=True, exist_ok=True)
    installer_path.write_bytes(b"MZ")

    def fake_webview_start(*_a, **_kw):
        desktop.quitting = True
        desktop.exit_code = 1
        desktop.pending_update = (installer_path, "9.9.9")

    monkeypatch.setattr(desktop_app.webview, "start", fake_webview_start)

    code = desktop.run()
    assert code == 1
    assert started_updates == [(installer_path, "9.9.9", tmp_path / "platform" / "updates")]

    # Verify install.script includes WMI catch -> Get-Process fallback, /LOG, and ConvertTo-Json error reporting.
    ps = desktop_install.script(
        4242,
        installer_path,
        "9.9.9",
        installer_path.parent / "install.json",
        [str(tmp_path / "app/.venv/Scripts/pythonw.exe"), "-B", str(tmp_path / "app/launch.py")],
        str(tmp_path / "app"),
        install_dir=tmp_path / "app",
    )
    assert "Get-CimInstance Win32_Process -ErrorAction Stop" in ps
    assert "Get-Process -ErrorAction SilentlyContinue" in ps
    assert f'/LOG="{installer_path.parent / "install.log"}"' in ps
    assert "ConvertTo-Json -Compress" in ps

    # Verify Updates._settle reads optional error field from install.json when code != 0 and != REFUSED.
    major, minor, patch = release(current_version())
    next_ver = f"{major}.{minor}.{patch + 1}"
    updates_dir = tmp_path / "updates-settle"
    updates_dir.mkdir(parents=True)
    (updates_dir / "install.json").write_text(
        json.dumps({"version": next_ver, "installer": f"TALYX-Setup-{next_ver}.exe", "code": -1, "error": "Access is denied"}),
        encoding="utf-8",
    )
    upd = Updates(lambda: False, updates_dir, fresh=True)
    assert upd.state["problem"] is not None
    assert "code -1: Access is denied" in upd.state["problem"]
    assert upd.state["checkedAt"] is None


def test_desktop_visibility_reconciles_win32_state_and_wakes_on_activate(monkeypatch, tmp_path):
    """Late pywebview minimized threads cannot hide a visible window; WM_ACTIVATE/WM_SIZE wake WebView2 synchronously."""
    from host.desktop import frame as desktop_frame

    seen_visibility: list[bool] = []
    win_state = {"visible": True, "iconic": False}

    monkeypatch.setattr(desktop_frame.user32, "IsWindowVisible", lambda _hwnd: 1 if win_state["visible"] else 0)
    monkeypatch.setattr(desktop_frame.user32, "IsIconic", lambda _hwnd: 1 if win_state["iconic"] else 0)
    monkeypatch.setattr(desktop_frame.user32, "CallWindowProcW", lambda *_a: 0)

    frm = object.__new__(desktop_frame.Frame)
    frm.hwnd = 1234
    frm._min_size = (960, 600)
    frm._dpi = 96
    frm._icons = {}
    frm._restore_size = None
    frm._was_zoomed = False
    frm._restoring = False
    frm._pending_restore = False
    frm._pos_depth = 0
    frm._on_visibility = seen_visibility.append
    frm.previous = 0

    # Minimize -> WM_SIZE(SIZE_MINIMIZED) synchronously reports False.
    win_state["iconic"] = True
    frm._proc(1234, desktop_frame.WM_SIZE, desktop_frame.SIZE_MINIMIZED, 0)
    assert seen_visibility[-1] is False

    # Restore + taskbar click -> WM_ACTIVATE synchronously reports True when IsWindowVisible && !IsIconic.
    win_state["iconic"] = False
    frm._proc(1234, desktop_frame.WM_ACTIVATE, 1, 0)
    assert seen_visibility[-1] is True

    # A stale pywebview minimized thread calling _apply_page_shown(state, False) while the window is restored
    # reconciles against frame.is_showing() and keeps control.Visible = True.
    focused: list[bool] = []
    control = SimpleNamespace(Visible=False, Focus=lambda: focused.append(True))
    state = desktop_app.WindowState()
    state.frame = frm
    state.window = SimpleNamespace(native=SimpleNamespace(browser=SimpleNamespace(webview=control)))
    desktop = desktop_app.Desktop("http://127.0.0.1:8760/", backend_port=8760, data_root=tmp_path)

    desktop._apply_page_shown(state, False)
    assert control.Visible is True
    assert focused == [True]

    # Explicit tray hide (force=True) still hides the control even before window.hide() clears IsWindowVisible.
    desktop._apply_page_shown(state, False, force=True)
    assert control.Visible is False
