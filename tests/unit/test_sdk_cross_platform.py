"""Unit tests for cross-platform SDK helpers: platform_open, POSIX Job cleanup, route epoch, and macOS nofile."""

from __future__ import annotations

import asyncio
import signal
from types import SimpleNamespace

import pytest
from talyx_sdk import jobs, network, network_changes, platform_open
from talyx_sdk import process as sdk_process
from talyx_sdk.declare import Module


def test_platform_open_folder_and_reveal_file_across_platforms(tmp_path, monkeypatch):
    folder = tmp_path / "workspace"
    folder.mkdir()
    target_file = folder / "report.txt"
    target_file.write_text("ok", encoding="utf-8")

    # Validation errors
    with pytest.raises(FileNotFoundError):
        platform_open.open_folder(tmp_path / "missing")
    with pytest.raises(NotADirectoryError):
        platform_open.open_folder(target_file)
    with pytest.raises(FileNotFoundError):
        platform_open.reveal_file(tmp_path / "missing.txt")

    # Windows
    started: list[str] = []
    detached: list[list[str]] = []
    monkeypatch.setattr(platform_open.sys, "platform", "win32")
    monkeypatch.setattr(platform_open.os, "startfile", lambda p: started.append(p), raising=False)
    monkeypatch.setattr(platform_open, "spawn_detached", lambda args: detached.append(list(args)))
    platform_open.open_folder(folder)
    platform_open.reveal_file(target_file)
    assert started == [str(folder.resolve())]
    assert detached == [["explorer.exe", "/select,", str(target_file.resolve())]]

    # macOS
    detached.clear()
    monkeypatch.setattr(platform_open.sys, "platform", "darwin")
    platform_open.open_folder(folder)
    platform_open.reveal_file(target_file)
    assert detached == [
        ["/usr/bin/open", str(folder.resolve())],
        ["/usr/bin/open", "-R", str(target_file.resolve())],
    ]

    # Linux fallback
    detached.clear()
    monkeypatch.setattr(platform_open.sys, "platform", "linux")
    monkeypatch.setattr(platform_open.shutil, "which", lambda cmd: "/usr/bin/xdg-open" if cmd == "xdg-open" else None)
    platform_open.open_folder(folder)
    platform_open.reveal_file(target_file)
    assert detached == [
        ["/usr/bin/xdg-open", str(folder.resolve())],
        ["/usr/bin/xdg-open", str(folder.resolve())],
    ]

    monkeypatch.setattr(platform_open.shutil, "which", lambda _cmd: None)
    with pytest.raises(OSError, match="No file manager opener"):
        platform_open.open_folder(folder)


def test_job_posix_own_process_group_terminate_and_close(monkeypatch):
    killpg_calls: list[tuple[int, int]] = []
    # Simulated POSIX process group table: pgid -> set of live member PIDs (leader and/or grandchildren).
    live_groups: dict[int, set[int]] = {}
    perm_groups: set[int] = set()

    def fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        if pgid in perm_groups:
            raise PermissionError("eperm on pgid")
        members = live_groups.get(pgid)
        if not members:
            raise ProcessLookupError(f"no such process group {pgid}")
        if sig == 0:
            return
        if sig == 9:
            members.clear()

    monkeypatch.setattr(jobs.sys, "platform", "darwin")
    monkeypatch.setattr(jobs.os, "killpg", fake_killpg, raising=False)
    monkeypatch.setattr(jobs.signal, "SIGKILL", 9, raising=False)

    class _FakeProc:
        def __init__(self, pid: int, alive: bool = True):
            self.pid = pid
            self.returncode = None if alive else 0
            self.killed = 0

        def kill(self):
            self.killed += 1
            self.returncode = -9
            live_groups.get(self.pid, set()).discard(self.pid)

    # 1. Leader already exited/reaped, but a grandchild remains in pgid == leader pid:
    # alive() must report True, ended() must stay False while grandchild lives, and terminate() must send SIGKILL.
    live_groups[4100] = {4101}  # grandchild 4101 still running after leader 4100 exited
    p1 = _FakeProc(4100, alive=False)
    j1 = jobs.Job(p1, own_process_group=True)
    assert j1.alive() is True
    assert asyncio.run(j1.ended(seconds=0.05)) is False
    j1.terminate()
    assert (4100, 9) in killpg_calls
    assert live_groups[4100] == set()
    assert j1.alive() is False
    assert asyncio.run(j1.ended(seconds=0.5)) is True

    # 2. Leader already exited/reaped, grandchild remains -> close() kills the grandchild and is idempotent.
    killpg_calls.clear()
    live_groups[4150] = {4151}
    p1b = _FakeProc(4150, alive=False)
    j1b = jobs.Job(p1b, own_process_group=True)
    assert j1b.alive() is True
    j1b.close()
    assert (4150, 9) in killpg_calls
    assert live_groups[4150] == set()
    assert j1b.alive() is False
    calls_after_first_close = list(killpg_calls)
    j1b.close()
    assert killpg_calls == calls_after_first_close

    # 3. Leader and all group members are already gone -> never sends SIGKILL, and latches against PID recycling.
    killpg_calls.clear()
    p2 = _FakeProc(4200, alive=False)
    j2 = jobs.Job(p2, own_process_group=True)
    assert j2.alive() is False
    j2.terminate()
    j2.close()
    assert [c for c in killpg_calls if c[1] == 9] == []
    # Even if the kernel later recycles PID 4200 for an unrelated process group, j2 stays latched dead.
    live_groups[4200] = {4200}
    assert j2.alive() is False
    j2.terminate()
    assert [c for c in killpg_calls if c[1] == 9] == []

    # 4. own_process_group=False -> kills only the child, never killpg (would kill parent group!).
    killpg_calls.clear()
    p3 = _FakeProc(4300, alive=True)
    j3 = jobs.Job(p3, own_process_group=False)
    j3.close()
    assert killpg_calls == []
    assert p3.killed == 1

    # 5. PermissionError on killpg(pid, 0) implies group is still alive; PermissionError on SIGKILL falls back to kill().
    killpg_calls.clear()
    perm_groups.add(4400)
    p4_dead_leader = _FakeProc(4400, alive=False)
    j4_dead_leader = jobs.Job(p4_dead_leader, own_process_group=True)
    assert j4_dead_leader.alive() is True

    p4 = _FakeProc(4400, alive=True)
    j4 = jobs.Job(p4, own_process_group=True)
    j4.terminate()
    assert p4.killed == 1


def test_spawn_posix_sets_start_new_session_and_own_process_group(monkeypatch):
    seen_options: dict = {}

    async def fake_exec(*args, **options):
        seen_options.update(options)
        return SimpleNamespace(pid=5555, returncode=None, kill=lambda: None)

    monkeypatch.setattr(jobs.sys, "platform", "darwin")
    monkeypatch.setattr(jobs.asyncio, "create_subprocess_exec", fake_exec)

    async def scenario():
        _proc, job = await jobs.spawn(["echo", "hi"])
        assert seen_options.get("start_new_session") is True
        assert job.own_process_group is True

    asyncio.run(scenario())


def test_bump_route_epoch_and_module_process_power_resume(monkeypatch):
    before = network_changes.network_changes().epoch
    after = network_changes.bump_route_epoch()
    assert after == before + 1
    assert network_changes.network_changes().epoch == after

    retired: list[bool] = []
    monkeypatch.setattr(network, "retire_network_connections", lambda: retired.append(True))

    mod = Module("sample")
    proc = sdk_process.ModuleProcess(mod, reader=None, writer=None)
    epoch_before = network_changes.network_changes().epoch
    proc._dispatch_frame({"t": "power_resume"}, b"")
    assert network_changes.network_changes().epoch == epoch_before + 1
    assert retired == [True]


def test_raise_macos_nofile_limit(monkeypatch):
    # Non-darwin returns None
    monkeypatch.setattr(sdk_process.sys, "platform", "win32")
    assert sdk_process.raise_macos_nofile_limit() is None

    # Mock darwin + resource module
    calls: list[tuple[int, tuple[int, int]]] = []

    class _FakeResource:
        RLIMIT_NOFILE = 8
        RLIM_INFINITY = -1

        def __init__(self, soft: int, hard: int, *, fail_above: int | None = None):
            self.soft = soft
            self.hard = hard
            self.fail_above = fail_above

        def getrlimit(self, which):
            assert which == self.RLIMIT_NOFILE
            return (self.soft, self.hard)

        def setrlimit(self, which, limit):
            calls.append((which, limit))
            if self.fail_above is not None and limit[0] > self.fail_above:
                raise ValueError("limit exceeds kern.maxfilesperproc")
            self.soft, self.hard = limit

    monkeypatch.setattr(sdk_process.sys, "platform", "darwin")

    # Standard macOS default (256, unlimited) -> raised to 10240
    fake_res = _FakeResource(256, -1)
    monkeypatch.setitem(sdk_process.sys.modules, "resource", fake_res)
    assert sdk_process.raise_macos_nofile_limit() == (10240, -1)
    assert calls[-1] == (8, (10240, -1))

    # Hard limit smaller than target -> clamped to min(hard, 10240)
    fake_res2 = _FakeResource(256, 4096)
    monkeypatch.setitem(sdk_process.sys.modules, "resource", fake_res2)
    assert sdk_process.raise_macos_nofile_limit() == (4096, 4096)

    # Rejection above 4096 falls back cleanly
    fake_res3 = _FakeResource(256, -1, fail_above=4096)
    monkeypatch.setitem(sdk_process.sys.modules, "resource", fake_res3)
    assert sdk_process.raise_macos_nofile_limit() == (4096, -1)
    _ = signal.SIGINT
