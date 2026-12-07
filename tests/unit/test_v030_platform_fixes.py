"""Unit tests for v0.3.0 platform fixes:
- Desktop graceful exit ordering (backend stdin close + wait(0) before job.close() TerminateJobObject).
- Launcher (`installer/launch.py`) distinguishing startup failure vs post-startup quit / unexpected exit.
- Static AST anti-pattern checks (`scripts/checks/check_antipatterns.py`).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.checks.check_antipatterns import scan_python_source


def test_desktop_confirmed_exit_and_finally_wait_before_job_close(monkeypatch, tmp_path):
    from host.desktop import app as desktop_app

    events: list[str] = []

    class FakeStdin:
        def close(self):
            events.append("stdin.close")

    class FakeBackend:
        def __init__(self):
            self.stdin = FakeStdin()
            self._code: int | None = None

        def poll(self):
            return self._code

        def wait(self, timeout=None):
            events.append(f"backend.wait({self._code})")
            self._code = 0
            return 0

    class FakeJob:
        def __init__(self, backend):
            self.backend = backend

        def close(self):
            # Real Job.close() calls TerminateJobObject(handle, 1) if backend is still running!
            if self.backend.poll() is None:
                self.backend._code = 1
            events.append(f"job.close(backend_code={self.backend.poll()})")

    class FakeTray:
        def __init__(self):
            self.stopped = False

        def run(self):
            pass

        def stop(self):
            self.stopped = True
            events.append("tray.stop")

    class FakeBridge:
        def close(self):
            events.append("bridge.close")

    class FakeWindow:
        def destroy(self):
            events.append("window.destroy")

    desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    backend = FakeBackend()
    desktop.backend = backend
    desktop.job = FakeJob(backend)
    desktop.bridge = FakeBridge()
    desktop.tray = FakeTray()
    state = desktop_app.WindowState()
    state.window = FakeWindow()
    desktop.windows = [state]

    desktop.confirmed_exit()
    assert desktop.exit_code == 0
    assert events.index("window.destroy") < events.index("stdin.close")
    assert events.index("bridge.close") < events.index("stdin.close")
    assert backend.poll() == 0

    # Also verify run()'s finally path when webview exits before confirmed_exit ran (e.g. unexpected window loop exit):
    events.clear()
    backend2 = FakeBackend()
    job2 = FakeJob(backend2)
    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: SimpleNamespace(close=lambda: events.append("activation.close")))
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: FakeTray())
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: None)

    desktop2 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    desktop2.stdout_thread = SimpleNamespace(join=lambda _t: events.append("stdout.join"))

    def fake_start_backend():
        desktop2.backend = backend2
        desktop2.job = job2
        desktop2.bridge = FakeBridge()

    monkeypatch.setattr(desktop2, "start_backend", fake_start_backend)
    monkeypatch.setattr(desktop2, "read_language", lambda: None)
    monkeypatch.setattr(desktop2, "open_window", lambda _ws=None: None)

    ready_seen: list[bool] = []
    rc = desktop2.run(on_ready=lambda inst: ready_seen.append(inst.started))
    assert rc == 0
    assert ready_seen == [True]
    # stdin.close and backend.wait MUST happen BEFORE job.close so TerminateJobObject never forces exit code 1.
    assert events.index("stdin.close") < events.index("job.close(backend_code=0)")


def test_launcher_distinguishes_startup_failure_from_normal_and_quit_exits(monkeypatch, tmp_path):
    from installer import launch

    boxes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        launch.ctypes.windll.user32,
        "MessageBoxW",
        lambda _hwnd, text, caption, _flags: boxes.append((caption, text)),
    )
    monkeypatch.setattr(launch.sys, "executable", r"C:\TALYX\.venv\Scripts\pythonw.exe")

    # 1. Normal exit (SystemExit(0)) after startup -> zero MessageBox popups
    boxes.clear()
    monkeypatch.setattr(
        launch,
        "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=True)), (_ for _ in ()).throw(SystemExit(0))),
    )
    with pytest.raises(SystemExit) as exc0:
        launch.run_launcher(["--data-root", str(tmp_path / "d0")])
    assert exc0.value.code == 0
    assert boxes == []

    # 2. Startup failure before on_ready -> shows 'TALYX could not start'
    boxes.clear()
    monkeypatch.setattr(launch, "main", lambda _data, *, on_ready=None: (_ for _ in ()).throw(SystemExit(1)))
    with pytest.raises(SystemExit) as exc1:
        launch.run_launcher(["--data-root", str(tmp_path / "d1")])
    assert exc1.value.code == 1
    assert len(boxes) == 1 and "TALYX could not start" in boxes[0][1]

    # 3. User-initiated quit (`quitting=True`) with non-zero teardown code -> logged, never pops 'could not start'
    boxes.clear()
    monkeypatch.setattr(
        launch,
        "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=True)), (_ for _ in ()).throw(SystemExit(1))),
    )
    with pytest.raises(SystemExit) as exc2:
        launch.run_launcher(["--data-root", str(tmp_path / "d2")])
    assert exc2.value.code == 1
    assert boxes == []

    # 4. Post-startup unexpected crash (`started=True, quitting=False`) -> says 'exited unexpectedly', not 'could not start'
    boxes.clear()
    monkeypatch.setattr(
        launch,
        "main",
        lambda _data, *, on_ready=None: (on_ready(SimpleNamespace(quitting=False)), (_ for _ in ()).throw(RuntimeError("boom"))),
    )
    with pytest.raises(SystemExit) as exc3:
        launch.run_launcher(["--data-root", str(tmp_path / "d3")])
    assert exc3.value.code == 1
    assert len(boxes) == 1 and "TALYX exited unexpectedly" in boxes[0][1]


def test_ast_antipattern_scanner_catches_broad_pass_and_unshallowed_store_selectors(tmp_path):
    root = Path(__file__).resolve().parents[2]
    # Python AST check
    bad_py = "try:\n    work()\nexcept Exception:\n    pass\n"
    good_py = "try:\n    work()\nexcept ValueError:\n    pass\n"
    assert len(scan_python_source(bad_py)) == 1
    assert scan_python_source(good_py) == []

    # TypeScript AST check via ts_antipatterns.mjs
    sample_dir = tmp_path / "web" / "src"
    sample_dir.mkdir(parents=True)
    (sample_dir / "Sample.tsx").write_text(
        """
        import { useStore } from "./store";
        import { useShallow } from "zustand/react/shallow";
        export function Bad() {
          const a = useStore(s => ({ x: s.x }));
          const b = useStore(s => [s.x, s.y]);
          const c = useStore(s => s.items.filter(Boolean));
          const d = useStore(s => s.items.map(i => i.id));
          return [a, b, c, d];
        }
        export function Good() {
          const a = useStore(useShallow(s => ({ x: s.x })));
          const b = useStore(s => s.items);
          const c = useStore(store, s => ({ x: s.x }), shallow);
          return [a, b, c];
        }
        """,
        encoding="utf-8",
    )
    out = subprocess.run(
        ["node", str(root / "scripts/checks/ts_antipatterns.mjs"), str(tmp_path)],
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    parsed = json.loads(out.stdout)
    assert len(parsed["violations"]) == 4
    assert [v["rule"] for v in parsed["violations"]] == ["unshallowed-store-selector"] * 4


def test_desktop_suspended_job_exit_code_guard_and_host_close_update_tasks(monkeypatch, tmp_path):
    """Desktop starts backend suspended on win32 before Job attach, launches update installer only
    on exit_code == 0, joins tray_thread in finally on exception, and Host.close awaits update tasks."""
    import asyncio
    import hashlib

    from aiohttp import web

    from host.app import Host, HostConfig
    from host.desktop import app as desktop_app
    from host.secrets import MemorySecrets

    # 1. Desktop.start_backend passes CREATE_SUSPENDED and Job(..., suspended=True, allow_breakaway=True)
    popen_calls: list[dict] = []
    job_calls: list[dict] = []

    class _FakeProc:
        def __init__(self, *_a, **kw):
            popen_calls.append(kw)
            self.stdout = iter(["TALYX UI: http://127.0.0.1:8751/\n"])
            self.killed = False

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.killed = True

    with monkeypatch.context() as mp:
        mp.setattr(desktop_app.subprocess, "Popen", _FakeProc)
        mp.setattr(desktop_app, "Job", lambda proc, **kw: job_calls.append(kw) or SimpleNamespace(close=lambda: None))
        mp.setattr(desktop_app, "Bridge", lambda *_a, **_k: SimpleNamespace(close=lambda: None))
        desktop = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
        desktop.start_backend()
        assert len(popen_calls) == 1
        if desktop_app.sys.platform == "win32":
            assert popen_calls[0]["creationflags"] & 0x00000004
            assert job_calls == [{"suspended": True, "allow_breakaway": True}]
        desktop.stdout_thread.join(timeout=5)

    # 2. Desktop.run joins tray_thread even on webview exception and skips update installer when backend is still alive
    tray_events: list[str] = []
    installer_calls: list[tuple] = []

    class _FakeTray:
        def run(self):
            tray_events.append("tray.run")

        def stop(self):
            tray_events.append("tray.stop")

    monkeypatch.setattr(desktop_app, "enable_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop_app, "_apply_native_menu_theme", lambda _pol: None)
    monkeypatch.setattr(desktop_app, "DesktopActivation", lambda *_a, **_kw: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(desktop_app.pystray, "Icon", lambda *_a, **_kw: _FakeTray())
    monkeypatch.setattr(desktop_app.install, "start", lambda *a: installer_calls.append(a))

    desktop2 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    monkeypatch.setattr(desktop2, "start_backend", lambda: None)
    monkeypatch.setattr(desktop2, "read_language", lambda: None)
    monkeypatch.setattr(desktop2, "open_window", lambda _ws=None: None)
    desktop2.quitting = True
    desktop2.exit_code = 1
    desktop2.backend = SimpleNamespace(stdin=None, poll=lambda: None, wait=lambda timeout=None: None)
    desktop2.pending_update = (tmp_path / "update.exe", "0.3.1")
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: None)
    assert desktop2.run() == 1
    assert installer_calls == []
    assert "tray.stop" in tray_events

    # Exception in webview.start still cleans up tray_thread in finally
    tray_events.clear()
    desktop3 = desktop_app.Desktop("http://127.0.0.1:8751/", backend_port=8751, data_root=tmp_path)
    monkeypatch.setattr(desktop3, "start_backend", lambda: None)
    monkeypatch.setattr(desktop3, "read_language", lambda: None)
    monkeypatch.setattr(desktop3, "open_window", lambda _ws=None: None)
    monkeypatch.setattr(desktop_app.webview, "start", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        desktop3.run()
    assert "tray.stop" in tray_events

    # 3. Host.close cancels & awaits update_checks + updates.downloading, and Updates._fetch writes/hashes off-loop
    async def async_checks():
        host = Host(HostConfig(
            data_dir=tmp_path / "host_data",
            user_dir=tmp_path / "host_user",
            secrets_store=MemorySecrets(),
            only=set(),
        ))
        cancelled: list[str] = []

        async def sleeper(name: str):
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        host.update_checks = asyncio.create_task(sleeper("update_checks"))
        host.updates.downloading = asyncio.create_task(sleeper("downloading"))
        await asyncio.sleep(0)
        await host.close()
        assert host.update_checks.cancelled()
        assert host.updates.downloading.cancelled()
        assert set(cancelled) == {"update_checks", "downloading"}

        # Verify Updates._fetch real download & SHA-256 verification via local HTTP server
        payload = b"TALYX-UPDATE-BINARY" * 2048
        expected_sha = hashlib.sha256(payload).hexdigest()
        app = web.Application()

        async def _serve_installer(_r):
            return web.Response(body=payload)

        app.router.add_get("/installer.exe", _serve_installer)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            host2 = Host(HostConfig(
                data_dir=tmp_path / "host_data2",
                user_dir=tmp_path / "host_user2",
                secrets_store=MemorySecrets(),
                only=set(),
            ))
            await host2.updates._fetch(
                {"version": "0.3.9", "notes": "Release notes"},
                {"kind": "Setup", "url": f"http://127.0.0.1:{port}/installer.exe", "sha256": expected_sha, "size": len(payload)},
            )
            dl = host2.updates.state["download"]
            assert dl["state"] == "ready"
            assert Path(dl["path"]).read_bytes() == payload
            assert (host2.updates.folder / "notes-0.3.9.md").read_text(encoding="utf-8") == "Release notes"
            await host2.close()
        finally:
            await runner.cleanup()

    asyncio.run(async_checks())
