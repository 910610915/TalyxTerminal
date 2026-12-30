"""Cross-platform single-instance lock per TALYX data root and Windows installer AppMutex."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import orjson
from talyx_sdk.atomic import read_text_shared

from .files import write_json

if sys.platform != "win32":
    import fcntl
else:
    fcntl = None

APP_INSTALL_MUTEX = "TALYX-Fork.Desktop"
HELD: set[str] = set()
_LOCK = threading.Lock()

__all__ = [
    "APP_INSTALL_MUTEX",
    "AppInstallMutex",
    "HELD",
    "HostAlreadyRunning",
    "HostInstance",
    "identity",
]


def identity(root: Path | str) -> str:
    return hashlib.sha256(os.path.normcase(str(Path(root).resolve())).encode("utf-8")).hexdigest()


def _win32_kernel():
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenMutexW.restype = wintypes.HANDLE
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    return kernel


def _write_instance_json_posix(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write ``instance.json`` with ``0o600`` permissions so ``desktopToken`` stays user-private."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = orjson.dumps(payload)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(temporary, flags, 0o600)
    replaced = False
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
        os.replace(temporary, path)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def _is_lock_contention(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)


class HostAlreadyRunning(RuntimeError):
    pass


class HostInstance:
    """Enforce a single live Host process per canonical data root on Windows and POSIX."""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.path = self.root / "host" / "instance.json"
        self.lock_path = self.root / "host" / "host.lock"
        if sys.platform == "win32":
            self.name = "Local\\TALYX.Host." + identity(self.root)
            self.kernel = _win32_kernel()
        else:
            self.name = str(self.lock_path)
            self.kernel = None
        self.handle: Any = None
        self._lock_fd: int | None = None

    def acquire(self, address: dict[str, Any]) -> None:
        payload = {"pid": os.getpid(), **address}
        if sys.platform == "win32":
            self._acquire_win32(payload)
        else:
            self._acquire_posix(payload)

    def _acquire_win32(self, payload: dict[str, Any]) -> None:
        with _LOCK:
            if self.name in HELD:
                raise HostAlreadyRunning("A TALYX Host is already running for this data directory")
            ctypes.set_last_error(0)
            handle = self.kernel.CreateMutexW(None, True, self.name)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            if ctypes.get_last_error() == 183:
                state = self.kernel.WaitForSingleObject(handle, 0)
                if state not in {0, 128}:
                    self.kernel.CloseHandle(handle)
                    if state == 258:
                        raise HostAlreadyRunning("A TALYX Host is already running for this data directory")
                    raise ctypes.WinError(ctypes.get_last_error())
            self.handle = handle
            HELD.add(self.name)
        try:
            write_json(self.path, payload)
        except (OSError, ValueError):
            with _LOCK:
                self.kernel.ReleaseMutex(self.handle)
                self.kernel.CloseHandle(self.handle)
                self.handle = None
                HELD.discard(self.name)
            raise

    def _acquire_posix(self, payload: dict[str, Any]) -> None:
        assert fcntl is not None
        with _LOCK:
            if self.name in HELD:
                raise HostAlreadyRunning("A TALYX Host is already running for this data directory")
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                if _is_lock_contention(exc):
                    raise HostAlreadyRunning("A TALYX Host is already running for this data directory") from None
                raise
            self._lock_fd = fd
            HELD.add(self.name)
        try:
            _write_instance_json_posix(self.path, payload)
        except (OSError, ValueError):
            with _LOCK:
                if self._lock_fd is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                    with contextlib.suppress(OSError):
                        os.close(self._lock_fd)
                    self._lock_fd = None
                HELD.discard(self.name)
            raise

    def close(self) -> None:
        if sys.platform == "win32":
            if self.handle is not None:
                try:
                    self.path.unlink(missing_ok=True)
                finally:
                    with _LOCK:
                        if self.handle is not None:
                            self.kernel.ReleaseMutex(self.handle)
                            self.kernel.CloseHandle(self.handle)
                            self.handle = None
                            HELD.discard(self.name)
            return
        if self._lock_fd is not None:
            try:
                self.path.unlink(missing_ok=True)
            finally:
                with _LOCK:
                    fd = self._lock_fd
                    self._lock_fd = None
                    if fd is not None:
                        if fcntl is not None:
                            with contextlib.suppress(OSError):
                                fcntl.flock(fd, fcntl.LOCK_UN)
                        with contextlib.suppress(OSError):
                            os.close(fd)
                    HELD.discard(self.name)

    @staticmethod
    def running(root: Path | str) -> dict[str, Any] | None:
        resolved = Path(root).resolve()
        if sys.platform == "win32":
            return HostInstance._running_win32(resolved)
        return HostInstance._running_posix(resolved)

    @staticmethod
    def _running_win32(resolved: Path) -> dict[str, Any] | None:
        kernel = _win32_kernel()
        name = "Local\\TALYX.Host." + identity(resolved)
        handle = kernel.OpenMutexW(0x00100001, False, name)
        if not handle:
            if ctypes.get_last_error() == 2:
                return None
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            with _LOCK:
                held_here = name in HELD
            if not held_here:
                state = kernel.WaitForSingleObject(handle, 0)
                if state in {0, 128}:
                    kernel.ReleaseMutex(handle)
                    return None
                if state != 258:
                    raise ctypes.WinError(ctypes.get_last_error())
            path = resolved / "host" / "instance.json"
            try:
                return json.loads(read_text_shared(path, encoding="utf-8"))
            except FileNotFoundError:
                raise HostAlreadyRunning("TALYX Host is starting; wait for its launch to finish") from None
        finally:
            kernel.CloseHandle(handle)

    @staticmethod
    def _running_posix(resolved: Path) -> dict[str, Any] | None:
        assert fcntl is not None
        lock_path = resolved / "host" / "host.lock"
        instance_path = resolved / "host" / "instance.json"
        name = str(lock_path)
        with _LOCK:
            held_here = name in HELD
        if not held_here:
            try:
                fd = os.open(lock_path, os.O_RDONLY)
            except FileNotFoundError:
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if not _is_lock_contention(exc):
                    raise
            else:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                return None
            finally:
                os.close(fd)
        try:
            return json.loads(instance_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise HostAlreadyRunning("TALYX Host is starting; wait for its launch to finish") from None


class AppInstallMutex:
    """Windows global named mutex matching Inno Setup ``AppMutex=TALYX-Fork.Desktop``.

    Enabled only on Windows when ``--hold-app-mutex`` is passed so isolated trial runs never block upgrades.
    """

    def __init__(self, name: str = APP_INSTALL_MUTEX):
        self.name = name
        self.handle: Any = None
        self._kernel = _win32_kernel() if sys.platform == "win32" else None

    def acquire(self) -> bool:
        if sys.platform != "win32" or self._kernel is None:
            return False
        if self.handle is not None:
            return True
        ctypes.set_last_error(0)
        handle = self._kernel.CreateMutexW(None, False, self.name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle
        return True

    def close(self) -> None:
        if self.handle is not None and self._kernel is not None:
            self._kernel.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self) -> AppInstallMutex:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def is_held(name: str = APP_INSTALL_MUTEX) -> bool:
        if sys.platform != "win32":
            return False
        kernel = _win32_kernel()
        handle = kernel.OpenMutexW(0x00100000, False, name)
        if handle:
            kernel.CloseHandle(handle)
            return True
        return False
