"""The desktop window without the system title bar: the shell's top bar is the title bar.

The window keeps its standard resizable frame, so Windows still gives it a shadow, edge resizing, snapping and the
maximize animation; only the caption is taken out of the frame (WM_NCCALCSIZE). The top bar moves the window and
resizes it from the top edge by handing the press to Windows as a press on the caption or top border, which keeps
snapping and the system's own drag.
"""

import ctypes
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

ICON = Path(__file__).with_name("talyx.ico")

user32 = ctypes.windll.user32
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowLongPtrW.restype = ctypes.c_void_p
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
user32.CallWindowProcW.restype = LRESULT
user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.SetWindowPos.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.GetDpiForWindow.argtypes = [wintypes.HWND]
user32.GetDpiForWindow.restype = wintypes.UINT
user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
user32.GetSystemMetricsForDpi.restype = ctypes.c_int

GWLP_WNDPROC = -4
WM_SIZE = 0x0005
WM_ACTIVATE = 0x0006
WM_SHOWWINDOW = 0x0018
WM_GETMINMAXINFO = 0x0024
WM_WINDOWPOSCHANGED = 0x0047
WM_NCDESTROY = 0x0082
WM_NCCALCSIZE = 0x0083
WM_NCLBUTTONDOWN = 0x00A1
WM_EXITSIZEMOVE = 0x0232
WM_DPICHANGED = 0x02E0
SIZE_RESTORED, SIZE_MINIMIZED, SIZE_MAXIMIZED = 0, 1, 2
HTCAPTION, HTTOP, HTTOPLEFT, HTTOPRIGHT = 2, 12, 13, 14
SM_CYFRAME, SM_CXPADDEDBORDER = 33, 92
SWP_FRAMECHANGED, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x20, 0x2, 0x1, 0x4, 0x10
SW_RESTORE = 9
WM_SETICON, ICON_SMALL, ICON_BIG = 0x0080, 0, 1
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
SM_CXICON, SM_CXSMICON = 11, 49
EDGES = {"top": HTTOP, "top-left": HTTOPLEFT, "top-right": HTTOPRIGHT}


class NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]


class MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", wintypes.POINT),
        ("ptMaxSize", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("ptMinTrackSize", wintypes.POINT),
        ("ptMaxTrackSize", wintypes.POINT),
    ]


class Frame:
    """One window's frame. Every call runs on the window's own thread (the caller marshals)."""

    def __init__(self, hwnd: int, min_size: tuple[int, int], on_visibility: Callable[[bool], None] | None = None):
        self.hwnd = hwnd
        self._min_size = min_size
        self._on_visibility = on_visibility
        self._dpi = user32.GetDpiForWindow(hwnd) or 96
        self._icons: dict[int, int] = {}
        self._restore_size: tuple[int, int, int] | None = None
        self._was_zoomed = bool(user32.IsZoomed(hwnd))
        self._restoring = False
        self._pending_restore = False
        self._pos_depth = 0
        self.proc = WNDPROC(self._proc)  # kept alive as long as the window
        self.previous = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, ctypes.cast(self.proc, ctypes.c_void_p))
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        self._remember_normal_size()
        self._apply_icons(self._dpi)

    def _apply_icons(self, dpi: int) -> None:
        # The taskbar and Alt+Tab show the TALYX mark, not the Python interpreter's icon.
        for kind, metric in ((ICON_BIG, SM_CXICON), (ICON_SMALL, SM_CXSMICON)):
            size = user32.GetSystemMetricsForDpi(metric, dpi)
            icon = user32.LoadImageW(None, str(ICON), IMAGE_ICON, size, size, LR_LOADFROMFILE)
            if icon:
                previous = self._icons[kind] if kind in self._icons else None
                user32.SendMessageW(self.hwnd, WM_SETICON, kind, icon)
                self._icons[kind] = icon
                if previous:
                    user32.DestroyIcon(previous)

    def _destroy_icons(self) -> None:
        icons = list(self._icons.values())
        self._icons.clear()
        for icon in icons:
            user32.DestroyIcon(icon)

    def _window_size(self) -> tuple[int, int] | None:
        rect = wintypes.RECT()
        if not user32.GetWindowRect(self.hwnd, ctypes.byref(rect)):
            return None
        width, height = rect.right - rect.left, rect.bottom - rect.top
        return (width, height) if width > 0 and height > 0 else None

    def _remember_normal_size(self) -> None:
        if user32.IsZoomed(self.hwnd) or user32.IsIconic(self.hwnd):
            return
        size = self._window_size()
        if size is not None:
            self._restore_size = (size[0], size[1], self._dpi)

    def _apply_restore_size(self, hwnd: int) -> None:
        if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            return
        # WinForms adds the hidden WS_CAPTION height when restoring from Maximized to Normal.
        # Re-apply the pre-maximize outer size, scaled to the current DPI if the monitor changed.
        current = self._window_size()
        if self._restore_size is None or current is None:
            return
        width, height, saved_dpi = self._restore_size
        target = (
            round(width * self._dpi / saved_dpi),
            round(height * self._dpi / saved_dpi),
        )
        if current != target:
            self._restoring = True
            try:
                user32.SetWindowPos(
                    hwnd,
                    None,
                    0,
                    0,
                    target[0],
                    target[1],
                    SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE,
                )
            finally:
                self._restoring = False
        self._remember_normal_size()

    def _proc(self, hwnd, message, wparam, lparam):
        if message == WM_NCCALCSIZE and wparam:
            params = ctypes.cast(lparam, ctypes.POINTER(NCCALCSIZE_PARAMS)).contents
            top = params.rgrc[0].top
            result = user32.CallWindowProcW(self.previous, hwnd, message, wparam, lparam)
            # The client area starts at the window's top: no caption. Maximized, the frame hangs off the screen, so
            # the client starts where the screen does.
            dpi = self._dpi
            params.rgrc[0].top = top + (user32.GetSystemMetricsForDpi(SM_CYFRAME, dpi)
                                        + user32.GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi) if user32.IsZoomed(hwnd) else 0)
            return result
        if message == WM_GETMINMAXINFO:
            result = user32.CallWindowProcW(self.previous, hwnd, message, wparam, lparam)
            if lparam:
                info = ctypes.cast(lparam, ctypes.POINTER(MINMAXINFO)).contents
                min_w, min_h = self._min_size
                info.ptMinTrackSize.x = max(info.ptMinTrackSize.x, round(min_w * self._dpi / 96))
                info.ptMinTrackSize.y = max(info.ptMinTrackSize.y, round(min_h * self._dpi / 96))
            return result
        if message == WM_DPICHANGED:
            new_dpi = (wparam & 0xFFFF) or user32.GetDpiForWindow(hwnd) or 96
            self._dpi = new_dpi
            if lparam:
                rect = ctypes.cast(lparam, ctypes.POINTER(wintypes.RECT)).contents
                user32.SetWindowPos(
                    hwnd,
                    None,
                    rect.left,
                    rect.top,
                    rect.right - rect.left,
                    rect.bottom - rect.top,
                    SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
            self._remember_normal_size()
            self._apply_icons(new_dpi)
            return 0
        if message == WM_NCDESTROY:
            try:
                return user32.CallWindowProcW(self.previous, hwnd, message, wparam, lparam)
            finally:
                self._destroy_icons()
        if message == WM_WINDOWPOSCHANGED:
            self._pos_depth += 1
            try:
                result = user32.CallWindowProcW(self.previous, hwnd, message, wparam, lparam)
            finally:
                self._pos_depth -= 1
            if self._pos_depth == 0 and self._pending_restore and not self._restoring:
                self._pending_restore = False
                self._apply_restore_size(hwnd)
            return result
        result = user32.CallWindowProcW(self.previous, hwnd, message, wparam, lparam)
        if message == WM_SIZE:
            if wparam == SIZE_MAXIMIZED:
                self._was_zoomed = True
                self._pending_restore = False
                self._notify_visibility(self.is_showing())
            elif wparam == SIZE_MINIMIZED:
                self._notify_visibility(False)
            elif wparam == SIZE_RESTORED and not self._restoring:
                if self._was_zoomed:
                    self._was_zoomed = False
                    if self._pos_depth > 0:
                        self._pending_restore = True
                    else:
                        self._apply_restore_size(hwnd)
                elif not self._pending_restore:
                    self._remember_normal_size()
                self._notify_visibility(self.is_showing())
        elif message == WM_SHOWWINDOW:
            self._notify_visibility(bool(wparam) and not bool(user32.IsIconic(hwnd)))
        elif message == WM_ACTIVATE and (wparam & 0xFFFF) != 0:
            self._notify_visibility(self.is_showing())
        elif message == WM_EXITSIZEMOVE and not self._restoring:
            self._remember_normal_size()
        return result

    def _notify_visibility(self, showing: bool) -> None:
        if self._on_visibility is not None:
            self._on_visibility(showing)

    def is_showing(self) -> bool:
        return bool(user32.IsWindowVisible(self.hwnd)) and not bool(user32.IsIconic(self.hwnd))

    def _press(self, hit):
        point = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.ReleaseCapture()
        user32.SendMessageW(self.hwnd, WM_NCLBUTTONDOWN, hit, (point.y & 0xFFFF) << 16 | point.x & 0xFFFF)

    def drag(self):
        """Moves the window with the pressed mouse, as from the caption (snapping included)."""
        self._press(HTCAPTION)

    def resize(self, edge):
        """Resizes the window from its top edge or a top corner with the pressed mouse."""
        if not user32.IsZoomed(self.hwnd):
            self._press(EDGES[edge])

    def maximized(self):
        return bool(user32.IsZoomed(self.hwnd))

    def bring_to_front(self):
        """Shows the window in front, restored to how it was if minimized (maximized stays maximized)."""
        if user32.IsIconic(self.hwnd):
            user32.ShowWindow(self.hwnd, SW_RESTORE)
        user32.SetForegroundWindow(self.hwnd)
