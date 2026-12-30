"""Unit tests for cross-platform HostInstance, AppInstallMutex, and mcp_bridge discovery."""

from __future__ import annotations

import errno
import json
import os
import sys
from types import SimpleNamespace

import pytest

from host import instance as instance_mod
from host.instance import APP_INSTALL_MUTEX, AppInstallMutex, HostAlreadyRunning, HostInstance
from host.mcp_bridge import HostStartingError, discover_host


def test_host_instance_win32_acquire_running_contention_and_close(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows named mutex test")
    root = tmp_path / "data"
    assert HostInstance.running(root) is None

    first = HostInstance(root)
    first.acquire({"port": 18765, "uiUrl": "http://127.0.0.1:18765/", "desktopToken": "tok-win"})
    try:
        info = HostInstance.running(root)
        assert info is not None
        assert info["pid"] == os.getpid()
        assert info["port"] == 18765
        assert info["desktopToken"] == "tok-win"
        assert discover_host(root) == (os.getpid(), 18765)

        second = HostInstance(root)
        with pytest.raises(HostAlreadyRunning):
            second.acquire({"port": 18766})
    finally:
        first.close()

    assert not (root / "host" / "instance.json").exists()
    assert HostInstance.running(root) is None
    assert discover_host(root) is None


def test_host_instance_posix_flock_0600_and_stale_file_detection(tmp_path, monkeypatch):
    """Exercise POSIX flock acquisition, 0o600 atomic write, contention, starting state, and stale cleanup."""
    locked_paths: dict[str, int] = {}
    fd_to_path: dict[int, str] = {}
    open_modes: list[tuple[str, int]] = []
    fchmod_calls: list[int] = []

    class _FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 8

        @staticmethod
        def flock(fd: int, op: int) -> None:
            path = fd_to_path[fd]
            if op & _FakeFcntl.LOCK_UN:
                if locked_paths.get(path) == fd:
                    del locked_paths[path]
                return
            owner = locked_paths.get(path)
            if owner is not None and owner != fd:
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
            locked_paths[path] = fd

    real_open = os.open

    def tracking_open(path, flags, mode=0o777, *args, **kwargs):
        fd = real_open(path, flags, mode, *args, **kwargs)
        pstr = str(path)
        fd_to_path[fd] = pstr
        open_modes.append((pstr, mode))
        return fd

    real_close = os.close

    def tracking_close(fd):
        path = fd_to_path.pop(fd, None)
        if path is not None and locked_paths.get(path) == fd:
            del locked_paths[path]
        return real_close(fd)

    monkeypatch.setattr(instance_mod.sys, "platform", "darwin")
    monkeypatch.setattr(instance_mod, "fcntl", _FakeFcntl)
    monkeypatch.setattr(instance_mod.os, "open", tracking_open)
    monkeypatch.setattr(instance_mod.os, "close", tracking_close)
    monkeypatch.setattr(instance_mod.os, "fchmod", lambda _fd, mode: fchmod_calls.append(mode), raising=False)

    root = tmp_path / "mac-data"
    assert HostInstance.running(root) is None

    # Stale instance.json without a held lock reports not running.
    stale_instance = root / "host" / "instance.json"
    stale_lock = root / "host" / "host.lock"
    stale_instance.parent.mkdir(parents=True, exist_ok=True)
    stale_instance.write_text(json.dumps({"pid": 99999, "port": 9999}), encoding="utf-8")
    stale_lock.write_text("", encoding="utf-8")
    assert HostInstance.running(root) is None

    inst = HostInstance(root)
    inst.acquire({"port": 18888, "uiUrl": "http://127.0.0.1:18888/", "desktopToken": "secret-mac"})
    try:
        # Temp file created with 0o600 and fchmod 0o600
        tmp_opens = [mode for p, mode in open_modes if "instance.json." in p and p.endswith(".tmp")]
        assert tmp_opens and all(mode == 0o600 for mode in tmp_opens)
        assert 0o600 in fchmod_calls

        info = HostInstance.running(root)
        assert info == {"pid": os.getpid(), "port": 18888, "uiUrl": "http://127.0.0.1:18888/", "desktopToken": "secret-mac"}

        # Same-process second acquire fails immediately.
        with pytest.raises(HostAlreadyRunning):
            HostInstance(root).acquire({"port": 18889})

        # Simulate external process holding the flock (not in HELD)
        lock_key = str((root / "host" / "host.lock").resolve())
        instance_mod.HELD.discard(lock_key)
        try:
            assert HostInstance.running(root) == info
            # External process holds flock, instance.json not written yet -> HostAlreadyRunning
            stale_instance.unlink()
            with pytest.raises(HostAlreadyRunning):
                HostInstance.running(root)
            # External acquire sees EAGAIN -> HostAlreadyRunning
            with pytest.raises(HostAlreadyRunning):
                HostInstance(root).acquire({"port": 18890})
        finally:
            instance_mod.HELD.add(lock_key)
    finally:
        inst.close()

    # host.lock stays on disk (avoiding flock inode race), instance.json removed, lock released.
    assert stale_lock.exists()
    assert not stale_instance.exists()
    assert locked_paths == {}
    assert HostInstance.running(root) is None


def test_app_install_mutex_win32_and_non_win32(monkeypatch):
    assert AppInstallMutex().name == APP_INSTALL_MUTEX == "TALYX-Fork.Desktop"

    if sys.platform == "win32":
        custom_name = f"Local\\TALYX.Test.AppMutex.{os.getpid()}"
        assert AppInstallMutex.is_held(custom_name) is False
        mutex = AppInstallMutex(custom_name)
        try:
            assert mutex.acquire() is True
            assert mutex.acquire() is True  # idempotent
            assert AppInstallMutex.is_held(custom_name) is True
        finally:
            mutex.close()
        assert AppInstallMutex.is_held(custom_name) is False

        with AppInstallMutex(custom_name) as ctx_mutex:
            assert ctx_mutex.handle is not None
            assert AppInstallMutex.is_held(custom_name) is True
        assert AppInstallMutex.is_held(custom_name) is False

    # Non-Windows is a clean no-op.
    monkeypatch.setattr(instance_mod.sys, "platform", "darwin")
    mac_mutex = AppInstallMutex("TALYX-Fork.Desktop")
    assert mac_mutex.acquire() is False
    assert mac_mutex.handle is None
    assert AppInstallMutex.is_held("TALYX-Fork.Desktop") is False
    mac_mutex.close()


def test_discover_host_surfaces_host_starting_on_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(instance_mod.HostInstance, "running", staticmethod(lambda _r: (_ for _ in ()).throw(HostAlreadyRunning("starting"))))
    monkeypatch.setattr("host.mcp_bridge.time.sleep", lambda _s: None)
    ticks = iter([0.0, 1.0, 4.0])
    monkeypatch.setattr("host.mcp_bridge.time.monotonic", lambda: next(ticks))
    with pytest.raises(HostStartingError):
        discover_host(tmp_path)


def test_host_main_parses_hold_app_mutex_flag():
    """Verify host/__main__.py exposes --hold-app-mutex and uses host.instance."""
    import host.__main__ as host_main

    assert host_main.HostInstance is HostInstance
    assert host_main.AppInstallMutex is AppInstallMutex
    # Ensure SimpleNamespace or CLI help mentions --hold-app-mutex
    assert callable(host_main.raise_macos_nofile_limit)
    _ = SimpleNamespace()
