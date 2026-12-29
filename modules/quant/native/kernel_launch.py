"""The notebook kernel's start: Python 3.13 ipykernel with TALYX's code and cross-platform interrupt handling.

On Windows, ipykernel's ParentPollerWindows only calls ``_thread.interrupt_main()`` without signaling CPython's
``_PyOS_SigintEvent()``, leaving blocking calls like ``time.sleep()`` stuck until they finish naturally. This launcher
opens the Host's named event and watches it on a dedicated daemon thread that sets both ``_thread.interrupt_main()``
and ``_PyOS_SigintEvent()`` so sleeping and CPU-bound cells stop immediately.

On POSIX/macOS, the Host interrupts the kernel directly via ``os.kill(pid, signal.SIGINT)`` without Windows named
events or ``OpenEventW``; this launcher ensures ``SIGINT`` is not left ignored before launching ipykernel.
"""
from __future__ import annotations

import _thread
import argparse
import ctypes
import os
import signal
import sys
import threading
from pathlib import Path

if __package__:
    from .ml_runtime import apply_ml_extras_runtime
else:
    from ml_runtime import apply_ml_extras_runtime

EVENT_MODIFY_STATE, SYNCHRONIZE = 0x0002, 0x100000
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF


def _bind_win32_event_api():
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenEventW.restype = ctypes.c_void_p
    kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.ResetEvent.restype = ctypes.c_int
    kernel32.ResetEvent.argtypes = [ctypes.c_void_p]
    kernel32.SetEvent.restype = ctypes.c_int
    kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    ctypes.pythonapi._PyOS_SigintEvent.restype = ctypes.c_void_p
    ctypes.pythonapi._PyOS_SigintEvent.argtypes = []
    return kernel32


def trigger_main_interrupt(kernel32=None):
    """Interrupt the main thread immediately, waking blocking waits like `time.sleep()` via `_PyOS_SigintEvent()`."""
    kernel32 = kernel32 or _bind_win32_event_api()
    handler = signal.getsignal(signal.SIGINT)
    if handler == signal.SIG_IGN:
        return False
    _thread.interrupt_main()
    sigint_event = ctypes.pythonapi._PyOS_SigintEvent()
    if sigint_event:
        kernel32.SetEvent(sigint_event)
    return True


def start_interrupt_watcher(handle, kernel32=None):
    """Watch the Host's manual-reset named event and wake/interrupt the main thread on each signal."""
    kernel32 = kernel32 or _bind_win32_event_api()

    def _watch():
        while True:
            result = kernel32.WaitForSingleObject(handle, INFINITE)
            if result != WAIT_OBJECT_0:
                break
            kernel32.ResetEvent(handle)
            trigger_main_interrupt(kernel32)

    thread = threading.Thread(target=_watch, name="talyx-interrupt-watcher", daemon=True)
    thread.start()
    return thread


def configure_sys_path(extra_paths: list[str], *, here: Path | None = None) -> None:
    """Strip the launcher directory from ``sys.path`` and prepend explicit ``--path`` roots."""
    launcher_dir = (here or Path(__file__).resolve().parent).resolve()
    sys.path[:] = [path for path in sys.path if Path(path or os.getcwd()).resolve() != launcher_dir]
    sys.path[:0] = list(extra_paths)


def configure_interrupt_handling(
    interrupt_event: str | None,
    *,
    platform: str | None = None,
) -> threading.Thread | None:
    """Configure platform-native interrupt handling for the kernel process.

    - Windows: opens the Host's named event via ``OpenEventW`` and starts the watcher thread.
    - POSIX/macOS: skips Win32 events entirely and ensures ``SIGINT`` is not ignored so
      ``os.kill(pid, signal.SIGINT)`` interrupts running cells cleanly.
    """
    # Prevent ipykernel's ParentPollerWindows from racing on a named handle without waking `_PyOS_SigintEvent()`.
    os.environ.pop("JPY_INTERRUPT_EVENT", None)
    eff_platform = platform or sys.platform
    if eff_platform != "win32":
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        return None
    if not interrupt_event:
        raise ValueError("--interrupt-event is required on Windows")
    kernel32 = _bind_win32_event_api()
    handle = kernel32.OpenEventW(EVENT_MODIFY_STATE | SYNCHRONIZE, False, interrupt_event)
    if not handle:
        raise ctypes.WinError()
    return start_interrupt_watcher(handle, kernel32)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-f", dest="connection", required=True)
    parser.add_argument("--interrupt-event", default=None)
    parser.add_argument("--path", action="append", default=[])
    arguments = parser.parse_args()
    # This file's directory holds adapters, never importable names of the user's code.
    configure_sys_path(arguments.path)
    apply_ml_extras_runtime()
    configure_interrupt_handling(arguments.interrupt_event)
    from ipykernel.kernelapp import launch_new_instance
    startup = Path(__file__).resolve().parent / "kernel_startup.py"
    launch_new_instance(argv=["-f", arguments.connection, f"--IPKernelApp.exec_files=[{str(startup)!r}]"])


if __name__ == "__main__":
    main()
