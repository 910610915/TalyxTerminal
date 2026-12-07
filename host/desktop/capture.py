"""Capture the laid-out panel from its own WebView2 frame (works while visible, minimized, or in the tray)."""

import ctypes
import hashlib
import io
import json
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from uuid import uuid4

from PIL import Image


class PanelNotCapturable(Exception):
    """The panel is not on screen as it is, or the window changed while it was captured: the user can fix it."""


CAPTURE_TIMEOUT_MS = 10_000
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
LWA_ALPHA = 0x00000002
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7


def _win32_user32():
    user32 = ctypes.windll.user32
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.IsIconic.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.c_int
    user32.SetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ubyte, ctypes.c_uint32]
    user32.SetLayeredWindowAttributes.restype = ctypes.c_int
    return user32


@contextmanager
def _render_surface_for_capture(state):
    """Temporarily restore a transparent, non-activating render surface when the window is minimized or in the tray.

    Idle windows hide their WebView2 control so animations rest; background captures need WebView2 to composite one
    frame without stealing focus or flashing on screen, then restore the exact prior state.
    """
    from System import Action

    user32 = _win32_user32()
    saved: dict = {}

    def prepare():
        form = state.window.native
        control = form.browser.webview
        hwnd = int(form.Handle.ToInt64())
        was_form_visible = bool(form.Visible)
        was_iconic = bool(user32.IsIconic(hwnd))
        was_control_visible = bool(control.Visible)
        saved.update(
            hwnd=hwnd,
            was_form_visible=was_form_visible,
            was_iconic=was_iconic,
            was_control_visible=was_control_visible,
            modified=False,
        )
        if was_form_visible and not was_iconic and was_control_visible:
            return
        prior_exstyle = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
        saved["prior_exstyle"] = prior_exstyle
        saved["modified"] = True
        # Make window transparent and non-activating before showing so background capture never flashes or steals focus.
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, prior_exstyle | WS_EX_LAYERED | WS_EX_NOACTIVATE)
        user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        if not was_form_visible or was_iconic:
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        if not was_control_visible:
            control.Visible = True

    def restore():
        if not saved.get("modified"):
            return
        form = state.window.native
        control = form.browser.webview
        hwnd = saved["hwnd"]
        if not saved["was_control_visible"]:
            control.Visible = False
        if not saved["was_form_visible"]:
            user32.ShowWindow(hwnd, SW_HIDE)
        elif saved["was_iconic"]:
            user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
        prior_exstyle = saved["prior_exstyle"]
        if prior_exstyle & WS_EX_LAYERED:
            user32.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA)
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, prior_exstyle)

    state.window.native.Invoke(Action(prepare))
    try:
        if saved.get("modified"):
            # Flush layout and allow WebView2 one compositor frame before reading bounds and capturing.
            state.js("void document.body.offsetHeight")
            time.sleep(0.08)
        yield
    finally:
        state.window.native.Invoke(Action(restore))


def panel_png(state, workspace, panel):
    return _capture(state, workspace, panel, preview=False)


def workspace_thumbnail(state, workspace):
    return _capture(state, workspace, None, preview=True)


def _capture(state, workspace, panel, *, preview):
    from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
    from System import Action
    from System.IO import MemoryStream

    target = json.dumps([workspace, panel, preview])
    script = """(([workspace, panel, preview]) => {
      const frame = [...document.querySelectorAll('iframe[data-workspace-id]')]
        .find(f => f.dataset.workspaceId === workspace);
      const doc = frame ? frame.contentDocument : document;
      if (!doc || (!frame && new URL(location.href).searchParams.get('workspaceId') !== workspace)) return null;
      if (preview && (!frame || document.hidden || !doc.querySelector('[data-talyx-panel]'))) return null;
      const hasDialog = root => [...root.querySelectorAll('[role="dialog"], [role="alertdialog"], dialog[open]')]
        .some(dialog => dialog.checkVisibility());
      if (preview && (hasDialog(document) || hasDialog(doc))) return null;
      const element = preview ? doc.querySelector('[data-workspace-surface="dockview"]') :
        [...doc.querySelectorAll('[data-talyx-panel]')].find(e => e.dataset.talyxPanel === panel);
      if (!element || !element.checkVisibility() || (frame && !frame.checkVisibility())) return null;
      const rect = element.getBoundingClientRect(), parent = frame?.getBoundingClientRect();
      const x = (parent?.x ?? 0) + rect.x, y = (parent?.y ?? 0) + rect.y;
      if (rect.width <= 0 || rect.height <= 0 || x < -0.5 || y < -0.5 ||
          x + rect.width > innerWidth + 0.5 || y + rect.height > innerHeight + 0.5) return null;
      return [innerWidth, innerHeight, x, y, x + rect.width, y + rect.height];
    })(""" + target + ")"
    with nullcontext() if preview else _render_surface_for_capture(state):
        rect = state.js(script)
        if not rect:
            raise PanelNotCapturable("Open the panel in the workspace window to capture it")
        stream = MemoryStream()
        tasks = []

        def start():
            core = state.window.native.browser.webview.CoreWebView2
            fmt = CoreWebView2CapturePreviewImageFormat.Jpeg if preview else CoreWebView2CapturePreviewImageFormat.Png
            tasks.append(core.CapturePreviewAsync(fmt, stream))

        try:
            state.window.native.Invoke(Action(start))
            if not tasks[0].Wait(CAPTURE_TIMEOUT_MS):
                raise PanelNotCapturable("Timed out capturing the panel; try again")
            tasks[0].GetAwaiter().GetResult()
            if state.js(script) != rect:
                raise PanelNotCapturable("The panel moved while the window was being captured")
            with Image.open(io.BytesIO(bytes(stream.ToArray()))) as source:
                width, height, left, top, right, bottom = rect
                sx, sy = source.width / width, source.height / height
                if abs(sx - sy) > 0.03:
                    raise PanelNotCapturable("The window changed size during capture")
                box = (max(0, round(left * sx)), max(0, round(top * sy)),
                       min(source.width, round(right * sx)), min(source.height, round(bottom * sy)))
                image = source.crop(box)
                result = io.BytesIO()
                if preview:
                    image.thumbnail((840, 560), Image.Resampling.LANCZOS)
                    image.convert("RGB").save(result, format="JPEG", quality=84)
                else:
                    image.save(result, format="PNG")
                return result.getvalue()
        finally:
            stream.Dispose()


def save_png(directory: Path, pixels: bytes) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - 24 * 3600
    for old in directory.glob("*.png"):
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
    path = directory / (uuid4().hex + ".png")
    with path.open("xb") as output:
        output.write(pixels)
    return {"path": str(path.resolve()), "bytes": len(pixels), "sha256": hashlib.sha256(pixels).hexdigest()}
