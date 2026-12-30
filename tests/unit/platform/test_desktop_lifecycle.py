"""Host desktop lifecycle tests: update task cancellation on close, install.json error surfacing,
supervisor stderr resilience, and Windows AUMID icon location."""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
from pathlib import Path

from host.app import Host, HostConfig
from host.notifications import aumid
from host.secrets import MemorySecrets
from host.updates import Updates, fork_version, release


def test_host_close_cancels_update_tasks_and_fetch_writes_verified_installer(tmp_path):
    """Host.close cancels in-flight update check/download tasks, and Updates._fetch verifies SHA-256."""
    from aiohttp import web

    async def async_checks():
        host = Host(
            HostConfig(
                data_dir=tmp_path / "host_data",
                user_dir=tmp_path / "host_user",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )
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
            host2 = Host(
                HostConfig(
                    data_dir=tmp_path / "host_data2",
                    user_dir=tmp_path / "host_user2",
                    secrets_store=MemorySecrets(),
                    only=set(),
                )
            )
            await host2.updates._fetch(
                {"version": "0.3.9", "notes": "Release notes"},
                {
                    "kind": "Setup",
                    "url": f"http://127.0.0.1:{port}/installer.exe",
                    "sha256": expected_sha,
                    "size": len(payload),
                },
            )
            dl = host2.updates.state["download"]
            assert dl["state"] == "ready"
            assert Path(dl["path"]).read_bytes() == payload
            assert (host2.updates.folder / "notes-0.3.9.md").read_text(encoding="utf-8") == "Release notes"
            await host2.close()
        finally:
            await runner.cleanup()

    asyncio.run(async_checks())


def test_updates_settle_surfaces_install_json_error_immediately(tmp_path):
    """Updates._settle surfaces an installer failure from install.json with checkedAt=None."""
    ver = release(fork_version())
    assert ver is not None
    major, minor, patch, revision = ver
    next_ver = f"{major}.{minor}.{patch}-Fork.{revision + 1}"
    updates_dir = tmp_path / "updates-settle"
    updates_dir.mkdir(parents=True)
    (updates_dir / "install.json").write_text(
        json.dumps(
            {
                "version": next_ver,
                "installer": f"TALYX-Fork-Setup-{next_ver}.exe",
                "code": -1,
                "error": "Access is denied",
            }
        ),
        encoding="utf-8",
    )
    upd = Updates(lambda: False, updates_dir, fresh=True)
    assert upd.state["problem"] is not None
    assert "code -1: Access is denied" in upd.state["problem"]
    assert upd.state["checkedAt"] is None


def test_module_process_log_line_tolerates_missing_or_broken_stderr(monkeypatch):
    """ModuleProcess._log_line keeps buffering output and never aborts _watch when sys.stderr is None or broken."""
    from host import supervisor as supervisor_mod

    proc = object.__new__(supervisor_mod.ModuleProcess)
    proc.output = collections.deque(maxlen=40)

    monkeypatch.setattr(supervisor_mod.sys, "stderr", None)
    proc._log_line(b"line-when-none\n")

    class _BrokenStderr:
        def __init__(self, exc: BaseException):
            self._exc = exc

        def write(self, _data: str) -> int:
            raise self._exc

        def flush(self) -> None:
            raise self._exc

    monkeypatch.setattr(supervisor_mod.sys, "stderr", _BrokenStderr(OSError("broken pipe")))
    proc._log_line(b"line-when-oserror\n")

    monkeypatch.setattr(supervisor_mod.sys, "stderr", _BrokenStderr(ValueError("I/O operation on closed file")))
    proc._log_line(b"line-when-closed\n")

    assert list(proc.output) == ["line-when-none", "line-when-oserror", "line-when-closed"]


def test_aumid_default_icon_points_to_desktop_assets():
    assert aumid.DEFAULT_ICON_PATH.parts[-3:] == ("desktop", "assets", "talyx.ico")
    assert aumid.DEFAULT_ICON_PATH.is_file()
