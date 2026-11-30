"""Per-Monitor DPI V2 awareness for the Windows desktop process."""

import ctypes
import sys
from ctypes import wintypes

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_PER_MONITOR_DPI_AWARE = 2
ERROR_ACCESS_DENIED = 5


def enable_per_monitor_dpi() -> None:
    """Opt the process into Per-Monitor V2 DPI before any window or tray is created."""
    if sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        set_context = user32.SetProcessDpiAwarenessContext
    except AttributeError:
        set_context = None
    if set_context is not None:
        set_context.argtypes = [ctypes.c_void_p]
        set_context.restype = wintypes.BOOL
        if set_context(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return
        if ctypes.get_last_error() == ERROR_ACCESS_DENIED:
            return
    try:
        shcore = ctypes.WinDLL("shcore")
        set_awareness = shcore.SetProcessDpiAwareness
    except (AttributeError, OSError):
        return
    set_awareness.argtypes = [ctypes.c_int]
    set_awareness.restype = ctypes.c_long
    set_awareness(PROCESS_PER_MONITOR_DPI_AWARE)
