"""Windows desktop toast notifications backed by InteractableWindowsToaster and TALYX's AUMID."""

from __future__ import annotations

import asyncio
import importlib
import logging
import sys
import threading
import time
from pathlib import Path

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import mark, t

from .aumid import APP_DISPLAY_NAME, APP_USER_MODEL_ID, ensure_aumid_registered

log = logging.getLogger("talyx.notifications.toast")

__all__ = ["Toasts"]


def _is_setting_disabled(setting: object) -> bool:
    name = getattr(setting, "name", None)
    if isinstance(name, str):
        return name.upper() != "ENABLED"
    if not isinstance(setting, bool) and isinstance(setting, int):
        return setting != 0
    return False


def _format_toast_failure(event: object) -> str:
    if event is None:
        return "unknown"
    code = getattr(event, "error_code", None)
    if code is not None:
        raw = getattr(code, "value", code)
        if isinstance(raw, int):
            return f"0x{raw & 0xFFFFFFFF:08X}"
        return str(raw)
    return str(event)


class Toasts:
    """Windows toasts; ``activate`` runs (on another thread) when the user clicks one."""

    def __init__(
        self,
        *,
        register_aumid: bool = False,
        aumid: str = APP_USER_MODEL_ID,
        icon_path: Path | None = None,
        failed_wait_s: float = 0.2,
    ) -> None:
        self.aumid = aumid
        self.failed_wait_s = failed_wait_s
        self.toaster = self.kind = self.audio_kind = self.audio_default = None
        self.error_type = ""
        self.reason = mark("Windows toasts are not available on this system")
        self._lock = asyncio.Lock()
        if sys.platform == "win32":
            if register_aumid:
                try:
                    ensure_aumid_registered(icon_path, aumid=self.aumid)
                except OSError as exc:
                    log.warning("Could not register Windows toast AUMID %s: %s", self.aumid, exc)
            try:
                module = importlib.import_module("windows_toasts")
                self.kind = module.Toast
                self.toaster = module.InteractableWindowsToaster(APP_DISPLAY_NAME, notifierAUMID=self.aumid)
                self.audio_kind, self.audio_default = module.ToastAudio, module.AudioSource.Default
            except ImportError:
                self.reason = mark("The Windows-Toasts package is not installed")
            except Exception as exc:  # noqa: BLE001 - the WinRT runtime itself may be missing
                self.reason = mark("Windows toasts are unavailable: {reason}")
                self.error_type = type(exc).__name__

    def _check_enabled(self) -> None:
        notifier = getattr(self.toaster, "toastNotifier", None)
        if notifier is None:
            return
        try:
            setting = notifier.setting
        except OSError:
            # Unregistered or first-use AUMIDs can raise E_NOTFOUND (-2147023728) when querying .setting.
            return
        if setting is not None and _is_setting_disabled(setting):
            raise ContractError("unavailable", t("Windows notifications are turned off for TALYX"))

    async def show(self, title: str, message: str, *, activate=None, silent: bool = False) -> None:
        if self.toaster is None:
            raise ContractError("unavailable", t(self.reason, reason=self.error_type))

        def deliver() -> None:
            self._check_enabled()
            last_error: OSError | None = None
            for attempt in range(4):
                failed_event = threading.Event()
                failure_reasons: list[str] = []
                returned = threading.Event()

                toast = self.kind()
                toast.text_fields = [title, message]
                if silent and self.audio_kind is not None:
                    toast.audio = self.audio_kind(self.audio_default, silent=True)
                if activate is not None:
                    toast.on_activated = lambda _event: activate()

                def on_failed(
                    event: object,
                    ev: threading.Event = failed_event,
                    reasons: list[str] = failure_reasons,
                    done: threading.Event = returned,
                ) -> None:
                    reason = _format_toast_failure(event)
                    reasons.append(reason)
                    ev.set()
                    if done.is_set():
                        log.warning("Windows toast failed after show() returned: %s", reason)

                toast.on_failed = on_failed
                try:
                    self.toaster.show_toast(toast)
                except OSError as exc:
                    # Windows WpnService wpndatabase.db SQLITE_CONSTRAINT_UNIQUE (-2018572269 / 0x87AF0013)
                    last_error = exc
                    if getattr(exc, "winerror", None) != -2018572269 or attempt == 3:
                        raise
                    time.sleep(0.05 * (attempt + 1))
                    continue

                if self.failed_wait_s > 0:
                    failed_event.wait(self.failed_wait_s)
                returned.set()
                if failed_event.is_set():
                    reason = failure_reasons[0] if failure_reasons else "unknown"
                    raise ContractError("unavailable", t("Windows toast failed: {reason}", reason=reason))
                return
            if last_error is not None:
                raise last_error

        async with self._lock:
            try:
                await asyncio.to_thread(deliver)
            except OSError as exc:
                raise ContractError("unavailable", t("Windows toasts are unavailable: {reason}", reason=str(exc))) from exc
