"""Targeted Block 1 foundation tests covering Windows atomic writes, IPC/Job races,
security boundaries, network/queue resilience, static web/dist serving, and installer slimming."""

from __future__ import annotations

import asyncio
import gc
import itertools
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient
from talyx_sdk import ContractError, atomic, memory, network, rest_queue, ws_limits
from talyx_sdk.jobs import Job
from talyx_sdk.process import Activity, ModuleProcess

from host.ai import _is_local_host_header, _is_local_origin_header, summary_paths
from host.app import Host, HostConfig, PlatformEndpoint
from host.catalog import Catalog
from host.notifications import Toasts
from host.platform import declarations as platform_decl
from host.secrets import MemorySecrets
from host.server import create_app


def test_windows_atomic_replace_under_50_concurrent_readers(tmp_path):
    """UD-P3: 50 consecutive atomic replacements under concurrent reader handles must never raise PermissionError."""
    target = tmp_path / "state.json"
    atomic.write_json_atomic(target, {"step": -1})
    stop = threading.Event()
    errors: list[BaseException] = []
    reads = 0

    def reader():
        nonlocal reads
        while not stop.is_set():
            try:
                text = atomic.read_text_shared(target)
                data = json.loads(text)
                assert isinstance(data.get("step"), int)
                reads += 1
            except FileNotFoundError:
                pass
            except BaseException as exc:
                errors.append(exc)
                return

    threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        for step in range(50):
            atomic.write_json_atomic(target, {"step": step, "payload": "x" * 256})
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    assert not errors, f"Concurrent reader errors: {errors}"
    assert json.loads(atomic.read_text_shared(target))["step"] == 49
    assert reads > 0


def test_windows_atomic_replace_exact_filenames_across_all_alignments(tmp_path):
    """Regression (#6): FileRenameInfoEx must NUL-terminate FileName for every path length mod 4."""
    seen_mods: set[int] = set()
    for extra in range(16):
        sub = tmp_path / f"dir_{extra}"
        sub.mkdir()
        name = f"h{'a' * extra}.parquet"
        target = sub / name
        seen_mods.add(len(str(target.resolve())) % 4)
        # Create and then overwrite twice to test both create-rename and replace-rename paths.
        atomic.write_atomic(target, f"v1-{extra}".encode())
        assert [p.name for p in sub.iterdir()] == [name]
        atomic.write_atomic(target, f"v2-{extra}".encode())
        assert [p.name for p in sub.iterdir()] == [name]
        assert atomic.read_bytes_shared(target) == f"v2-{extra}".encode()
    assert seen_mods == {0, 1, 2, 3}


def test_late_activity_progress_and_job_exit_wait():
    """P-P0-02 / P-P1-12: late activity_progress after finish is a safe no-op, and _done waits for Job children."""

    async def scenario():
        sent: list[dict] = []

        def fake_send(envelope: dict, body=b""):
            sent.append(envelope)

        process = ModuleProcess.__new__(ModuleProcess)
        process.send = fake_send
        process.activities = {}
        process.ids = itertools.count(1)

        activity = Activity(process, "act-1", "ws-1", "test")
        process.activities[activity.id] = activity
        # Spawn a short-lived child process inside the activity's Win32 Job.
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.35)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        job = Job(child)
        activity.add_job(job)

        # Mark the task body done immediately while child is still alive.
        done_task = asyncio.create_task(asyncio.sleep(0))
        await done_task
        activity._done(done_task)
        await asyncio.sleep(0.05)
        assert not activity.finished, "Activity must wait for Win32 Job child process to exit before finishing"

        # Wait for the child to exit and watcher to finish the activity.
        deadline = time.monotonic() + 5.0
        while not activity.finished and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert activity.finished
        assert child.poll() is not None
        assert any(msg.get("t") == "activity_end" and msg.get("activity") == activity.id for msg in sent)

        # Late progress call after finish must be a silent no-op and emit no extra frame.
        before = len(sent)
        activity.progress("late update")
        assert len(sent) == before

    asyncio.run(scenario())


def test_platform_endpoint_effects_on_output_error_and_cancel(tmp_path):
    """A-P0-02: Host PlatformEndpoint._call sets effects='may_have_occurred' after handler ran."""

    async def scenario():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "data",
                user_dir=tmp_path / "user",
                official_root=tmp_path / "modules",
                port=8011,
                secrets_store=MemorySecrets(),
            )
        )
        answers: list[dict] = []
        host.router.answer = lambda _ep, env, _body=b"": answers.append(env)
        endpoint = PlatformEndpoint(host)
        started = asyncio.Event()

        async def bad_output_handler(_val, _call):
            return {"n": "not-an-int"}

        async def slow_handler(_val, _call):
            started.set()
            await asyncio.sleep(10)
            return {}

        platform_decl.module.actions["__test_bad_output"] = SimpleNamespace(
            input=dict, output=dict[str, int], handler=bad_output_handler
        )
        platform_decl.module.actions["__test_cancel_me"] = SimpleNamespace(
            input=dict, output=dict, handler=slow_handler
        )
        try:
            await endpoint._call(
                {"id": "c1", "cap": "platform.__test_bad_output", "from": {"origin": "user", "module": None}},
                b"{}",
            )
            assert answers[-1]["t"] == "error"
            assert answers[-1]["err"]["code"] == "invalid_output"
            assert answers[-1]["err"]["effects"] == "may_have_occurred"

            task = asyncio.create_task(
                endpoint._call(
                    {"id": "c2", "cap": "platform.__test_cancel_me", "from": {"origin": "user", "module": None}},
                    b"{}",
                )
            )
            await started.wait()
            task.cancel()
            await task
            assert answers[-1]["t"] == "error"
            assert answers[-1]["err"]["code"] == "cancelled"
            assert answers[-1]["err"]["effects"] == "may_have_occurred"
        finally:
            platform_decl.module.actions.pop("__test_bad_output", None)
            platform_decl.module.actions.pop("__test_cancel_me", None)

    asyncio.run(scenario())


def test_toasts_10_concurrent_calls_zero_unique_constraint_errors():
    """P-P1-01: 10 concurrent Toasts.show calls serialize cleanly and retry transient SQLITE_CONSTRAINT_UNIQUE."""

    class FakeToaster:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.calls = 0
            self.flaky_remaining = 3

        def show_toast(self, toast):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(0.01)
                self.calls += 1
                if self.flaky_remaining > 0:
                    self.flaky_remaining -= 1
                    err = OSError("SQLITE_CONSTRAINT_UNIQUE")
                    err.winerror = -2018572269
                    raise err
            finally:
                self.active -= 1

    class FakeToast:
        def __init__(self):
            self.text_fields = []
            self.on_activated = None

    async def scenario():
        fake = FakeToaster()
        toasts = Toasts()
        toasts.kind = FakeToast
        toasts.toaster = fake
        await asyncio.gather(*(toasts.show(f"Title {i}", f"Body {i}") for i in range(10)))
        assert fake.max_active == 1
        assert fake.calls == 13  # 10 successes + 3 transient retries

    asyncio.run(scenario())


def test_mcp_origin_host_guard_and_static_web_dist_and_module_file_restriction(tmp_path):
    """P-P1-09 / P-P1-10 / OE-P1: MCP rejects cross-site Origin/Host; module_file blocks .py; Host serves web/dist."""
    web_dist = tmp_path / "web_dist"
    (web_dist / "assets").mkdir(parents=True)
    (web_dist / "entries").mkdir(parents=True)
    (web_dist / "index.html").write_text("<!doctype html><div id='root'>DIST-OK</div>", encoding="utf-8")
    (web_dist / "entries" / "demo.js").write_text("export const ok = 1;\n", encoding="utf-8")

    # Minimal module with a backend python file and a frontend js file.
    mod_dir = tmp_path / "modules" / "demo"
    (mod_dir / "backend").mkdir(parents=True)
    (mod_dir / "frontend").mkdir(parents=True)
    (mod_dir / "backend" / "secret.py").write_text("SECRET = 'nope'\n", encoding="utf-8")
    (mod_dir / "frontend" / "app.js").write_text("export function activate() {}\n", encoding="utf-8")
    (mod_dir / "talyx.module.json").write_text(
        json.dumps({
            "manifestVersion": 5,
            "id": "demo",
            "name": "Demo",
            "version": "1.0.0",
            "entries": {"frontend": "frontend/app.js"},
        }),
        encoding="utf-8",
    )
    (mod_dir / "public").mkdir(parents=True)
    (mod_dir / "public" / "contract.json").write_text(
        json.dumps({"contractVersion": "1", "module": "demo", "actions": {}, "streams": {}, "events": {}, "extensionPoints": {}, "settings": {}, "$defs": {}}),
        encoding="utf-8",
    )

    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=8011,
            ui_url="http://127.0.0.1:8011/",
            secrets_store=MemorySecrets(),
            web_dist=web_dist,
        )
    )
    app = create_app(host)
    with TestClient(app, base_url="http://127.0.0.1:8011") as client:
        # Static web/dist & SPA fallback
        root_resp = client.get("/")
        assert root_resp.status_code == 200 and "DIST-OK" in root_resp.text
        entry_resp = client.get("/entries/demo.js")
        assert entry_resp.status_code == 200 and "javascript" in entry_resp.headers["content-type"]
        spa_resp = client.get("/design-system")
        assert spa_resp.status_code == 200 and "DIST-OK" in spa_resp.text
        # Reserved API/module/MCP prefixes must NOT fall back to index.html.
        assert client.get("/api/nonexistent").status_code == 404
        mod_resp = client.get("/m/nonexistent/foo")
        assert mod_resp.status_code in (400, 403, 404, 503) and "DIST-OK" not in mod_resp.text

        # module_file allows frontend js and blocks backend .py source disclosure.
        assert client.get("/api/modules/demo/files/v1/frontend/app.js").status_code == 200
        assert client.get("/api/modules/demo/files/v1/backend/secret.py").status_code in (403, 404)
        assert client.get("/api/modules/demo/files/v1/talyx.module.json").status_code in (403, 404)

        # MCP rejects cross-site Origin and non-localhost Host.
        bad_origin = client.post(
            "/mcp/workspaces/ws-1",
            headers={"Origin": "https://evil.example", "Host": "127.0.0.1:8011"},
            json={},
        )
        assert bad_origin.status_code == 403
        bad_host = client.post(
            "/mcp/workspaces/ws-1",
            headers={"Host": "evil.example:8011"},
            json={},
        )
        assert bad_host.status_code == 403
        assert _is_local_origin_header("http://127.0.0.1:8011")
        assert _is_local_origin_header("http://localhost:5174")
        assert not _is_local_origin_header("https://evil.example")
        assert _is_local_host_header("127.0.0.1:8011")
        assert not _is_local_host_header("evil.example:8011")


def test_settings_write_authorization_and_dependency_cycle_check(tmp_path):
    """P-P1-15 / P-P1-16 / UD-P7: settings write guard and module dependency/cycle validation."""
    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=8011,
            secrets_store=MemorySecrets(),
        )
    )
    # Global settings only writable by user (origin="user", module=None)
    host.authorize_settings_write({"origin": "user", "module": None, "workspaceId": None}, "platform", "global")
    with pytest.raises(ContractError) as exc_ai:
        host.authorize_settings_write({"origin": "ai", "module": None, "workspaceId": "ws-1"}, "platform", "global")
    assert exc_ai.value.code == "permission_denied"
    with pytest.raises(ContractError) as exc_mod:
        host.authorize_settings_write({"origin": "module", "module": "chart", "workspaceId": "ws-1"}, "platform", "global")
    assert exc_mod.value.code == "permission_denied"
    # Cross-workspace write rejected
    with pytest.raises(ContractError) as exc_ws:
        host.authorize_settings_write({"origin": "ai", "module": None, "workspaceId": "ws-1"}, "chart", "ws-2")
    assert exc_ws.value.code == "permission_denied"
    # Same-workspace write allowed
    host.authorize_settings_write({"origin": "ai", "module": None, "workspaceId": "ws-1"}, "chart", "ws-1")

    # Dependency cycle detection
    catalog = Catalog(tmp_path / "modules", tmp_path / "installed", tmp_path / "state.json", tmp_path / "envs")
    for mod_id, req in (("alpha", {"beta": {}}), ("beta", {"alpha": {}})):
        d = tmp_path / "modules" / mod_id
        (d / "public").mkdir(parents=True)
        (d / "talyx.module.json").write_text(
            json.dumps({"manifestVersion": 5, "id": mod_id, "name": mod_id, "version": "1.0.0", "entries": {}, "requires": req}),
            encoding="utf-8",
        )
        (d / "public" / "contract.json").write_text(
            json.dumps({"contractVersion": "1", "module": mod_id, "actions": {}, "streams": {}, "events": {}, "extensionPoints": {}, "settings": {}, "$defs": {}}),
            encoding="utf-8",
        )
    for mod_id in ("alpha", "beta"):
        catalog.modules[mod_id] = catalog.load(tmp_path / "modules" / mod_id, "official")
    with pytest.raises(ContractError) as cycle_exc:
        catalog.check_dependencies("alpha", {"beta": {}})
    assert cycle_exc.value.code == "conflict" and "circular" in str(cycle_exc.value).lower()


def test_network_ssrf_and_windows_bypass_and_ws_limits_remote_close(monkeypatch):
    """A-P0-03 / M-P1-19 / M-P1-20: block 198.18.0.0/15, fix [::1] bypass, release WS slot on remote close."""
    assert not network.is_public_ip("198.18.0.1")
    assert not network.is_public_ip("198.19.255.254")
    assert not network.is_public_ip("127.0.0.1")
    assert not network.is_public_ip("10.0.0.5")
    assert not network.is_public_ip("169.254.169.254")
    assert not network.is_public_ip("::1")
    assert network.is_public_ip("8.8.8.8")
    assert network.is_public_ip("2606:4700:4700::1111")

    assert network._windows_bypass(urlsplit("http://[::1]:8000/"), "<local>")
    assert network._windows_bypass(urlsplit("http://127.0.0.2:8000/"), "127.0.0.1")
    assert network._windows_bypass(urlsplit("http://10.2.3.4/"), "10.0.0.0/8")

    async def ws_scenario():
        finished_tickets: list[object] = []
        fake_ticket = object()

        async def fake_acquire(_profile):
            return fake_ticket

        monkeypatch.setattr(ws_limits, "_profiles", lambda api, url, connection=None: [SimpleNamespace(scope="ws")])
        monkeypatch.setattr(rest_queue, "acquire", fake_acquire)
        monkeypatch.setattr(rest_queue, "owner", lambda: SimpleNamespace(finished=lambda t: finished_tickets.append(t)))

        released = False

        class FakeClient:
            url = "wss://example.com/ws"

            async def connect(self, _session, _delay=0):
                return self

            async def close(self):
                pass

            async def send(self, _msg):
                pass

            def on_close(self):
                nonlocal released
                released = True

        client = FakeClient()
        ws_limits.guard_client(client, "example")
        await client.connect(None)
        assert finished_tickets == []
        # Simulate server-initiated remote close without calling close().
        client.on_close()
        assert released
        assert finished_tickets == [fake_ticket]

    asyncio.run(ws_scenario())


def test_rest_queue_sqlite_error_resilience_dead_pid_and_zero_window(tmp_path, monkeypatch):
    """M-P0-07 / OE-P3: RequestQueue survives transient sqlite3.Error, prunes dead PIDs, avoids window==0 spin."""
    db_file = tmp_path / "request-domains.sqlite"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS users (domain TEXT NOT NULL, process TEXT NOT NULL, seen REAL NOT NULL, PRIMARY KEY(domain, process))"
        )
        conn.execute("INSERT OR REPLACE INTO users VALUES (?, ?, ?)", ("demo", "99999999", time.time()))
        conn.commit()
    share = rest_queue.process_share(tmp_path, "demo", "live-worker")
    assert share == 1.0

    # Domain.delay with window == 0 must not spin when capacity * share < cost.
    profile = SimpleNamespace(api="demo", scope="demo", url="https://example.com", capacity=1.0, window=0.0, cost=1.0)
    domain = rest_queue.Domain(capacity=1.0, window=0.0, share=0.25)
    assert domain.delay(profile, priority=0, now=10.0) == 0.0

    # RequestQueue._dispatch catches transient sqlite3.OperationalError without killing thread.
    monkeypatch.setenv("TALYX_SHARED_DIR", str(tmp_path))
    flaky = {"left": 1}
    orig_share = rest_queue.process_share

    def sometimes_locked(folder, dom, proc):
        if flaky["left"] > 0:
            flaky["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return orig_share(folder, dom, proc)

    monkeypatch.setattr(rest_queue, "process_share", sometimes_locked)
    queue = rest_queue.RequestQueue()
    try:
        req_profile = SimpleNamespace(
            api="demo", scope="demo", url="https://example.com", capacity=10.0, window=1.0, cost=1.0, feedback=False
        )
        ticket = queue.submit(req_profile, priority=0).result(timeout=5)
        assert ticket.profile is req_profile
        assert queue.thread.is_alive()
    finally:
        queue.close()


def test_memory_settle_does_not_freeze_or_disable_gc():
    """M-P2-08 / OE-P4: memory.settle must not freeze GC or raise thresholds to 1_000_000."""
    before = gc.get_threshold()
    task = memory.settle(lambda: False)
    assert task is None
    assert gc.get_threshold() == before
    assert gc.get_freeze_count() == 0


def test_ai_summary_paths_handles_additional_properties_and_non_dict():
    """A-P1-06: summary_paths traverses additionalProperties and prefixItems safely."""
    summary_leaf = {"type": "object", "x-talyx-vocabulary": "https://talyx.local/vocab/v2#/$defs/Summary"}
    schema = {
        "type": "object",
        "properties": {
            "direct": summary_leaf,
            "bad": True,
            "mapping": {"type": "object", "additionalProperties": summary_leaf},
            "tuple": {"type": "array", "prefixItems": [summary_leaf]},
        },
    }
    paths = list(summary_paths(schema, {}))
    assert ("direct",) in paths
    assert ("mapping", "*") in paths
    assert ("tuple", "*") in paths


def test_installer_slimming_and_dynamic_port_and_upgrade_wait(tmp_path):
    """P-P0-03 / P-P2-10 / OE-P1: no web/node_modules in DEPENDENCIES, no preview.mjs/5201, dynamic port, install wait."""
    import installer.build as inst_build
    import installer.launch as inst_launch
    from host.desktop import install as desktop_install

    assert "web/node_modules" not in inst_build.DEPENDENCIES
    assert not (Path("installer/preview.mjs")).exists()
    launch_src = Path("installer/launch.py").read_text(encoding="utf-8")
    assert "preview.mjs" not in launch_src and "5201" not in launch_src

    # Verify pick_backend_port falls back cleanly when preferred port is occupied.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        picked = inst_launch.pick_backend_port(preferred=busy_port)
        assert picked != busy_port and picked > 0

    # Verify desktop install script waits for all processes under install_dir, not just a single PID.
    ps = desktop_install.script(
        12345,
        tmp_path / "TALYX-Setup-x64.exe",
        "0.2.26",
        tmp_path / "install.json",
        [str(tmp_path / "app/.venv/Scripts/pythonw.exe"), "-B", str(tmp_path / "app/launch.py")],
        str(tmp_path / "app"),
        install_dir=tmp_path / "app",
    )
    assert "Get-CimInstance Win32_Process" in ps
    assert "$installPrefix" in ps


def test_capture_render_surface_restores_minimized_and_tray_windows(monkeypatch):
    """P-P1-11: _render_surface_for_capture transparently wakes minimized/tray windows and always restores them."""
    from host.desktop import capture as desktop_capture

    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    monkeypatch.setattr(desktop_capture.time, "sleep", lambda _secs: None)

    def make_env(*, form_visible: bool, control_visible: bool, iconic: bool, prior_exstyle: int = 0x100):
        calls: list[tuple] = []

        class FakeUser32:
            def IsIconic(self, hwnd):
                calls.append(("IsIconic", hwnd))
                return 1 if iconic else 0

            def GetWindowLongPtrW(self, hwnd, idx):
                calls.append(("GetWindowLongPtrW", hwnd, idx))
                return prior_exstyle

            def SetWindowLongPtrW(self, hwnd, idx, val):
                calls.append(("SetWindowLongPtrW", hwnd, idx, val))
                return prior_exstyle

            def SetLayeredWindowAttributes(self, hwnd, key, alpha, flags):
                calls.append(("SetLayeredWindowAttributes", hwnd, key, alpha, flags))
                return 1

            def ShowWindow(self, hwnd, cmd):
                calls.append(("ShowWindow", hwnd, cmd))
                return 1

        control = SimpleNamespace(Visible=control_visible)
        form = SimpleNamespace(
            Handle=SimpleNamespace(ToInt64=lambda: 0x123456789),
            Visible=form_visible,
            browser=SimpleNamespace(webview=control),
            Invoke=lambda fn: fn(),
        )
        js_calls: list[str] = []
        state = SimpleNamespace(window=SimpleNamespace(native=form), js=lambda code: js_calls.append(code))
        monkeypatch.setattr(desktop_capture, "_win32_user32", lambda: FakeUser32())
        return state, control, calls, js_calls

    # Tray-hidden window: wakes with layered alpha=0 + SW_SHOWNOACTIVATE + control.Visible=True, restores SW_HIDE even on error.
    state, control, calls, js_calls = make_env(form_visible=False, control_visible=False, iconic=False)
    with pytest.raises(RuntimeError, match="boom"):
        with desktop_capture._render_surface_for_capture(state):
            assert control.Visible is True
            assert ("SetWindowLongPtrW", 0x123456789, desktop_capture.GWL_EXSTYLE, 0x100 | desktop_capture.WS_EX_LAYERED | desktop_capture.WS_EX_NOACTIVATE) in calls
            assert ("SetLayeredWindowAttributes", 0x123456789, 0, 0, desktop_capture.LWA_ALPHA) in calls
            assert ("ShowWindow", 0x123456789, desktop_capture.SW_SHOWNOACTIVATE) in calls
            assert js_calls == ["void document.body.offsetHeight"]
            raise RuntimeError("boom")
    assert control.Visible is False
    assert ("ShowWindow", 0x123456789, desktop_capture.SW_HIDE) in calls
    assert calls[-1] == ("SetWindowLongPtrW", 0x123456789, desktop_capture.GWL_EXSTYLE, 0x100)

    # Minimized window: restores SW_SHOWMINNOACTIVE and control.Visible=False.
    state, control, calls, _ = make_env(form_visible=True, control_visible=False, iconic=True)
    with desktop_capture._render_surface_for_capture(state):
        assert control.Visible is True
        assert ("ShowWindow", 0x123456789, desktop_capture.SW_SHOWNOACTIVATE) in calls
    assert control.Visible is False
    assert ("ShowWindow", 0x123456789, desktop_capture.SW_SHOWMINNOACTIVE) in calls

    # Visible active window: zero Win32 window state mutations.
    state, control, calls, js_calls = make_env(form_visible=True, control_visible=True, iconic=False)
    with desktop_capture._render_surface_for_capture(state):
        assert control.Visible is True
    assert not any(c[0] in {"SetWindowLongPtrW", "ShowWindow", "SetLayeredWindowAttributes"} for c in calls)
    assert js_calls == []


def test_public_proxy_ssrf_pins_validated_ip_for_socks5_and_http(monkeypatch):
    """A-P0-03: SystemConnector(public_only=True) pins resolved public IP across SOCKS5 and HTTP proxies."""
    import aiohttp
    from yarl import URL

    async def run():
        connector = network.SystemConnector(public_only=True)
        try:
            async def fake_resolve(host, port, family=0):
                if host == "private.example":
                    return [{"host": "10.0.0.5", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]
                return [{"host": "93.184.216.34", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}]

            monkeypatch.setattr(connector._resolver, "resolve", fake_resolve)

            # 1) SOCKS5 proxy must dial validated IP directly with rdns=False and keep TLS SNI hostname.
            socks_calls: list[tuple] = []
            wrap_calls: list[tuple] = []

            class FakeProxy:
                def __init__(self, rdns: bool):
                    self.rdns = rdns

                async def connect(self, dest_host, dest_port, timeout=None):
                    socks_calls.append((dest_host, dest_port, self.rdns))
                    return object()

            import python_socks.async_.asyncio as psa

            monkeypatch.setattr(psa.Proxy, "from_url", staticmethod(lambda _url, rdns=True: FakeProxy(rdns)))

            async def fake_wrap(_factory, *, req, timeout, sock, ssl, server_hostname=None):
                wrap_calls.append((server_hostname, req.host))
                return "wrapped-transport", "wrapped-proto"

            monkeypatch.setattr(connector, "_wrap_existing_connection", fake_wrap)
            req = SimpleNamespace(
                proxy=URL("socks5://127.0.0.1:1080"),
                url=URL("https://example.com/data"),
                host="example.com",
                port=443,
                server_hostname=None,
                headers={},
                ssl=True,
                is_ssl=lambda: True,
            )
            res = await connector._create_proxy_connection(req, [], SimpleNamespace(sock_connect=5.0))
            assert res == ("wrapped-transport", "wrapped-proto")
            assert socks_calls == [("93.184.216.34", 443, False)]
            assert wrap_calls == [("example.com", "example.com")]

            # 2) HTTP proxy must receive checked IP in req.url, preserve Host header & SNI, and restore HTTPS url.
            seen_http: list[tuple] = []

            async def fake_super_proxy(self, request, traces, timeout):
                seen_http.append((request.url.host, request.headers.get("Host"), request.server_hostname))
                return "http-transport", "http-proto"

            monkeypatch.setattr(aiohttp.TCPConnector, "_create_proxy_connection", fake_super_proxy)
            http_req = SimpleNamespace(
                proxy=URL("http://127.0.0.1:8080"),
                url=URL("https://example.com/api"),
                host="example.com",
                port=443,
                server_hostname=None,
                headers={},
                ssl=True,
                is_ssl=lambda: True,
            )
            await connector._create_proxy_connection(http_req, [], SimpleNamespace(sock_connect=5.0))
            assert seen_http == [("93.184.216.34", "example.com", "example.com")]
            assert http_req.url.host == "example.com"

            # 3) Private DNS resolution must still be rejected before dialing proxy.
            bad_req = SimpleNamespace(
                proxy=URL("http://127.0.0.1:8080"),
                url=URL("https://private.example/secret"),
                host="private.example",
                port=443,
                server_hostname=None,
                headers={},
                ssl=True,
                is_ssl=lambda: True,
            )
            with pytest.raises(network.NetworkConfigurationError):
                await connector._create_proxy_connection(bad_req, [], SimpleNamespace(sock_connect=5.0))
        finally:
            await connector.close()

    asyncio.run(run())


def test_activity_stop_waits_for_job_ended_and_same_tick_task_cancel_no_leak():
    """P-P1-12 / P-P1-13: Activity.stop never finishes/closes before job.ended(); same-tick task cancel sends task_end."""

    async def run():
        # Part 1: Job.alive() returns True while _still_ending() is true.
        fake_job_obj = Job.__new__(Job)
        fake_job_obj.process = SimpleNamespace(pid=0, returncode=0, poll=lambda: 0)
        fake_job_obj.handle = None
        fake_job_obj._still_ending = lambda: True  # type: ignore[method-assign]
        assert fake_job_obj.alive() is True

        # Part 2: Activity.stop() must wait for job.ended() before finish() or job.close() runs.
        job_gate = asyncio.Event()
        events: list[str] = []

        class SlowJob:
            def __init__(self):
                self.closed = False

            def alive(self):
                return not job_gate.is_set()

            async def ended(self):
                await job_gate.wait()
                events.append("job_ended")

            def terminate(self):
                events.append("job_terminate")

            def close(self):
                self.closed = True
                events.append("job_close")

        fake_proc = SimpleNamespace(
            activities={},
            next_id=lambda: "act-1",
            send=lambda env, _body=b"": events.append(str(env.get("t"))),
        )
        act = Activity(fake_proc, "ws-1", "test", "user", None)
        fake_proc.activities[act.id] = act
        slow_job = SlowJob()
        act.add_job(slow_job)  # type: ignore[arg-type]

        async def sleeper():
            await asyncio.sleep(60)

        act.add_task(asyncio.create_task(sleeper()))
        stop_task = asyncio.create_task(act.stop())
        # Let cancelled sleeper task settle and trigger _done().
        for _ in range(5):
            await asyncio.sleep(0)
        assert "activity_end" not in events
        assert slow_job.closed is False

        job_gate.set()
        await stop_task
        assert slow_job.closed is True
        assert events.count("activity_end") == 1
        assert events.index("job_ended") < events.index("job_close")
        assert events.index("job_ended") < events.index("activity_end")

        # Part 3: Same-tick cancellation of a spec.task action must not leak self.running or drop task_end.
        proc = ModuleProcess.__new__(ModuleProcess)
        proc.running = {}
        proc.activities = {}
        proc.module = SimpleNamespace(
            id="demo",
            actions={
                "long_op": SimpleNamespace(
                    name="long_op",
                    title="Long Op",
                    task=True,
                    input=None,
                    output=None,
                    effects=("write",),
                    handler=lambda _val, _call: asyncio.sleep(60),
                )
            },
            implementations={},
        )
        proc.ctx = SimpleNamespace(activity=lambda *_a, **_k: None)
        sent: list[dict] = []

        async def fake_request(_env, _body):
            return {"taskId": "task-1"}

        proc.request = fake_request  # type: ignore[method-assign]
        proc.send = lambda env, _body=b"": sent.append(env)  # type: ignore[method-assign]

        await proc._call(
            {"id": "call-1", "cap": "demo.long_op", "from": {"origin": "user", "workspaceId": "ws-1"}},
            b"{}",
        )
        assert "task-1" in proc.running
        task = proc.running["task-1"]
        # Cancel on the very same tick before _task coroutine body runs.
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert "task-1" not in proc.running
        task_ends = [m for m in sent if m.get("t") == "task_end" and m.get("task") == "task-1"]
        assert len(task_ends) == 1
        assert task_ends[0]["err"]["code"] == "cancelled"
        assert task_ends[0]["err"]["execution"] == "not_started"

    asyncio.run(run())


def test_host_reload_marks_failed_when_requirements_prepare_fails(tmp_path, monkeypatch):
    """P-P1-15: Host.reload records a failed ModuleProcess with problem when prepare_environment fails."""
    host = Host(
        HostConfig(
            official_root=tmp_path / "modules",
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=MemorySecrets(),
        )
    )
    mod_dir = host.catalog.installed_root / "broken_req"
    (mod_dir / "backend").mkdir(parents=True)
    (mod_dir / "backend" / "main.py").write_text("# stub\n", encoding="utf-8")
    (mod_dir / "talyx.module.json").write_text(
        json.dumps(
            {
                "manifestVersion": 5,
                "id": "broken_req",
                "name": "Broken Req",
                "version": "1.0.0",
                "entries": {"backend": "backend.main"},
                "python": {"requirements": ["nonexistent-pkg==0.0.0"]},
            }
        ),
        encoding="utf-8",
    )
    (mod_dir / "public").mkdir(parents=True)
    (mod_dir / "public" / "contract.json").write_text(
        json.dumps(
            {
                "contractVersion": "1",
                "module": "broken_req",
                "actions": {},
                "streams": {},
                "events": {},
                "extensionPoints": {},
                "settings": {},
                "$defs": {},
            }
        ),
        encoding="utf-8",
    )
    host.catalog.discover()
    item = host.catalog.get("broken_req")
    assert item is not None

    async def fail_prepare(mod_item):
        if mod_item.id == "broken_req":
            mod_item.environment_problem = "uv install failed for nonexistent-pkg"

    monkeypatch.setattr(host, "prepare_environment", fail_prepare)

    async def run():
        with pytest.raises(ContractError, match="uv install failed"):
            await host.reload("broken_req")
        state = host.module_state(item)
        assert state["state"] == "failed"
        assert "uv install failed" in (state["problem"] or "")

    asyncio.run(run())


def test_mcp_http_guard_rejects_empty_host_userinfo_and_cross_site_fetch(tmp_path):
    """P-P1-14: MCP rejects empty Host, userinfo Host bypasses, and cross-site Sec-Fetch-Site."""
    from host.ai import MCP

    assert _is_local_host_header("") is False
    assert _is_local_host_header("evil@127.0.0.1:8011") is False
    assert _is_local_host_header("127.0.0.1/evil") is False

    host = Host(
        HostConfig(
            official_root=tmp_path / "modules",
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            secrets_store=MemorySecrets(),
        )
    )
    mcp = MCP(host.ai)

    async def call_asgi(headers: list[tuple[bytes, bytes]]) -> int:
        status_holder: list[int] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                status_holder.append(int(msg["status"]))

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/mcp/workspaces/missing-ws",
            "path_params": {"workspace_id": "missing-ws"},
            "client": ("127.0.0.1", 55555),
            "headers": headers,
        }
        await mcp(scope, receive, send)
        return status_holder[0]

    async def run():
        # Missing Host header -> 403
        assert await call_asgi([]) == 403
        # Userinfo spoofed Host header -> 403
        assert await call_asgi([(b"host", b"evil@127.0.0.1:8011")]) == 403
        # Cross-site Sec-Fetch-Site on GET -> 403
        assert await call_asgi([(b"host", b"127.0.0.1:8011"), (b"sec-fetch-site", b"cross-site")]) == 403
        # Same-origin Sec-Fetch-Site passes guard -> reaches workspace lookup (404, not 403)
        assert await call_asgi([(b"host", b"127.0.0.1:8011"), (b"sec-fetch-site", b"same-origin")]) == 404

    asyncio.run(run())
