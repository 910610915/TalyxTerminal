"""Windows-safe atomic file replacement and shared-delete reading.

On Windows NTFS, standard ``os.replace`` (``MoveFileExW``) raises ``PermissionError`` (WinError 5 / 32) whenever
another handle has the target file open, even transiently (concurrent readers, language servers, antivirus scanners).
This module provides:

- ``replace_atomic`` / ``write_atomic`` / ``write_text_atomic`` / ``write_json_atomic``: uses
  ``SetFileInformationByHandle(FileRenameInfoEx)`` with POSIX replace semantics on Windows when available (succeeding
  immediately while concurrent readers hold ``FILE_SHARE_DELETE`` handles), falling back to ``os.replace`` and bounded
  exponential backoff retries for transient sharing violations, and always cleaning up the temporary file on error.
- ``open_shared_read`` / ``read_bytes_shared`` / ``read_text_shared``: opens files on Windows with
  ``FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE`` so writers can replace the path without blocking.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

__all__ = [
    "open_shared_read",
    "read_bytes_shared",
    "read_text_shared",
    "replace_atomic",
    "write_atomic",
    "write_json_atomic",
    "write_text_atomic",
]

_TRANSIENT_WINERRORS = {5, 32, 33}  # ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_UNSUPPORTED_POSIX_RENAME_WINERRORS = {1, 50, 87}  # INVALID_FUNCTION, NOT_SUPPORTED, INVALID_PARAMETER

if sys.platform == "win32":
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _GENERIC_READ = 0x80000000
    _DELETE = 0x00010000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _FILE_SHARE_ALL = _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    _FILE_RENAME_INFO_EX = 22
    _FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x00000001
    _FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x00000002
    _FILE_RENAME_FLAG_IGNORE_READONLY_ATTRIBUTE = 0x00000040
    _POSIX_REPLACE_FLAGS = (
        _FILE_RENAME_FLAG_REPLACE_IF_EXISTS
        | _FILE_RENAME_FLAG_POSIX_SEMANTICS
        | _FILE_RENAME_FLAG_IGNORE_READONLY_ATTRIBUTE
    )

    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.SetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _posix_replace_win32(src: str, dst: str) -> None:
        handle = _kernel32.CreateFileW(
            src,
            _DELETE,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # FileName in FILE_RENAME_INFO_EX must be NUL-terminated for kernelbase's
            # RtlDosPathNameToNtPathName_U; FileNameLength is in bytes excluding the NUL.
            target = os.path.abspath(dst)
            raw_name = target.encode("utf-16-le")
            char_count = len(raw_name) // 2

            class _FileRenameInfoEx(ctypes.Structure):
                _fields_ = [
                    ("Flags", wintypes.DWORD),
                    ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD),
                    ("FileName", ctypes.c_uint16 * (char_count + 1)),
                ]

            info = _FileRenameInfoEx()
            info.Flags = _POSIX_REPLACE_FLAGS
            info.RootDirectory = None
            info.FileNameLength = len(raw_name)
            ctypes.memmove(ctypes.byref(info.FileName), raw_name, len(raw_name))
            info.FileName[char_count] = 0
            ok = _kernel32.SetFileInformationByHandle(
                handle,
                _FILE_RENAME_INFO_EX,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _kernel32.CloseHandle(handle)


def _is_transient_lock(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    return winerror in _TRANSIENT_WINERRORS


def replace_atomic(
    src: str | Path,
    dst: str | Path,
    *,
    attempts: int = 20,
    initial_delay: float = 0.005,
    max_delay: float = 0.1,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows sharing violations."""
    src_str, dst_str = os.fspath(src), os.fspath(dst)
    if sys.platform != "win32":
        os.replace(src_str, dst_str)
        return

    use_posix = True
    tries = max(1, attempts)
    for attempt in range(tries):
        try:
            if use_posix:
                try:
                    _posix_replace_win32(src_str, dst_str)
                    return
                except OSError as exc:
                    if getattr(exc, "winerror", None) in _UNSUPPORTED_POSIX_RENAME_WINERRORS:
                        use_posix = False
                        os.replace(src_str, dst_str)
                        return
                    raise
            else:
                os.replace(src_str, dst_str)
                return
        except OSError as exc:
            if not _is_transient_lock(exc) or attempt + 1 >= tries:
                raise
            delay = min(max_delay, initial_delay * (1.5 ** attempt))
            time.sleep(delay)


def write_atomic(
    path: str | Path,
    data: bytes,
    *,
    fsync: bool = False,
    attempts: int = 20,
    initial_delay: float = 0.005,
    max_delay: float = 0.1,
) -> None:
    """Write ``data`` to a unique sibling temporary file and atomically replace ``path``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Keep the sibling temp filename compact so 64-char content-addressed blobs do not push deep paths past Windows MAX_PATH.
    temporary = target.with_name(f".{target.name[:24]}.{os.getpid()}.{uuid4().hex[:12]}.tmp")
    replaced = False
    try:
        with open(temporary, "wb") as stream:
            stream.write(data)
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        replace_atomic(temporary, target, attempts=attempts, initial_delay=initial_delay, max_delay=max_delay)
        replaced = True
    finally:
        if not replaced:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def write_text_atomic(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    fsync: bool = False,
    attempts: int = 20,
) -> None:
    """Atomically write text to ``path`` with optional newline translation."""
    if newline is not None and newline != "\n":
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)
    elif newline == "\n":
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    write_atomic(path, text.encode(encoding), fsync=fsync, attempts=attempts)


def write_json_atomic(
    path: str | Path,
    value: Any,
    *,
    sort_keys: bool = False,
    indent: int | None = None,
    ensure_ascii: bool = False,
    fsync: bool = False,
    attempts: int = 20,
) -> None:
    """Atomically write ``value`` serialized as UTF-8 JSON to ``path``."""
    encoded = json.dumps(value, sort_keys=sort_keys, indent=indent, ensure_ascii=ensure_ascii).encode("utf-8")
    write_atomic(path, encoded, fsync=fsync, attempts=attempts)


def open_shared_read(path: str | Path, mode: str = "rb", *, encoding: str | None = None):
    """Open ``path`` for reading while permitting concurrent atomic replacements on Windows."""
    if "r" not in mode or any(flag in mode for flag in ("w", "a", "x", "+")):
        raise ValueError(f"open_shared_read only supports read modes, got {mode!r}")
    if sys.platform != "win32":
        return open(path, mode, encoding=encoding)

    handle = _kernel32.CreateFileW(
        os.fspath(path),
        _GENERIC_READ,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    flags = os.O_RDONLY | (os.O_BINARY if "b" in mode else os.O_TEXT)
    try:
        fd = msvcrt.open_osfhandle(handle, flags)
    except OSError:
        _kernel32.CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, mode, encoding=encoding)
    except Exception:
        os.close(fd)
        raise


def read_bytes_shared(path: str | Path) -> bytes:
    """Read raw bytes from ``path`` with ``FILE_SHARE_DELETE`` on Windows."""
    with open_shared_read(path, "rb") as stream:
        return stream.read()


def read_text_shared(path: str | Path, *, encoding: str = "utf-8", errors: str = "strict") -> str:
    """Read decoded text from ``path`` with ``FILE_SHARE_DELETE`` on Windows."""
    return read_bytes_shared(path).decode(encoding, errors=errors)
