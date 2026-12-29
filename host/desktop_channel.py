"""Host <-> Desktop shell control channel over ``/ws/bridge`` (toasts, activation, power resume)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from kernel.router import Endpoint

log = logging.getLogger("talyx.desktop_channel")

__all__ = ["DesktopChannel"]


class DesktopChannel:
    """Manages the authenticated desktop shell connection and ``desktop_*`` control frames."""

    def __init__(
        self,
        *,
        on_toast_clicked: Callable[[str], object] | None = None,
        on_power_resume: Callable[[], object] | None = None,
    ) -> None:
        self._endpoint: Endpoint | None = None
        self._capabilities: frozenset[str] = frozenset()
        self._pending_toasts: dict[str, asyncio.Future[tuple[bool, str | None]]] = {}
        self.on_toast_clicked = on_toast_clicked
        self.on_power_resume = on_power_resume

    @property
    def connected(self) -> bool:
        return self._endpoint is not None

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def supports(self, capability: str) -> bool:
        return self._endpoint is not None and capability in self._capabilities

    def _fail_pending_toasts(self, message: str) -> None:
        if not self._pending_toasts:
            return
        error = ContractError("unavailable", message)
        for future in list(self._pending_toasts.values()):
            if not future.done():
                future.set_exception(error)
        self._pending_toasts.clear()

    def handle_frame(self, endpoint: Endpoint, envelope: dict, *, is_desktop_host: bool) -> None:
        """Process a ``desktop_*`` frame from ``/ws/bridge`` before router dispatch."""
        if not is_desktop_host:
            error = ContractError(
                "permission_denied",
                t("Desktop control frames are only accepted from the desktop host"),
            )
            endpoint.deliver({
                "t": "error",
                "id": envelope.get("id", envelope.get("sub")),
                "err": error.to_dict(),
            })
            return

        kind = envelope.get("t")
        if kind == "desktop_hello":
            if self._endpoint is not None and self._endpoint is not endpoint:
                self._fail_pending_toasts(t("The desktop host disconnected before showing the notification"))
            raw_caps = envelope.get("capabilities")
            caps = frozenset(item for item in raw_caps if isinstance(item, str)) if isinstance(raw_caps, list) else frozenset()
            self._endpoint = endpoint
            self._capabilities = caps
            return

        if kind == "desktop_toast_result":
            toast_id = envelope.get("id")
            if not isinstance(toast_id, str):
                return
            future = self._pending_toasts.pop(toast_id, None)
            if future is not None and not future.done():
                ok = bool(envelope.get("ok"))
                raw_error = envelope.get("error")
                error_text = str(raw_error) if raw_error is not None else None
                future.set_result((ok, error_text))
            return

        if kind == "desktop_toast_clicked":
            toast_id = envelope.get("id")
            if isinstance(toast_id, str) and toast_id and self.on_toast_clicked is not None:
                self.on_toast_clicked(toast_id)
            return

        if kind == "desktop_power_resume":
            if self.on_power_resume is not None:
                self.on_power_resume()
            return

        log.warning("Ignoring unknown desktop control frame %r", kind)

    def endpoint_closed(self, endpoint: Endpoint) -> None:
        if self._endpoint is endpoint:
            self._endpoint = None
            self._capabilities = frozenset()
            self._fail_pending_toasts(t("The desktop host disconnected before showing the notification"))

    async def send_toast(
        self,
        toast_id: str,
        title: str,
        message: str,
        *,
        silent: bool = False,
        timeout: float = 10.0,
    ) -> None:
        if self._endpoint is None:
            raise ContractError("unavailable", t("Desktop notifications require the TALYX desktop app"))
        if "toast" not in self._capabilities:
            raise ContractError("unavailable", t("Desktop notifications are unavailable in this desktop session"))
        future: asyncio.Future[tuple[bool, str | None]] = asyncio.get_running_loop().create_future()
        self._pending_toasts[toast_id] = future
        self._endpoint.deliver({
            "t": "desktop_toast",
            "id": toast_id,
            "title": title,
            "message": message,
            "silent": bool(silent),
        })
        try:
            ok, error = await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise ContractError(
                "unavailable",
                t("The desktop app did not confirm showing the notification in time"),
            ) from exc
        finally:
            self._pending_toasts.pop(toast_id, None)
        if not ok:
            if error:
                raise ContractError("unavailable", t("Desktop notification failed: {reason}", reason=error))
            raise ContractError("unavailable", t("Desktop notifications are unavailable"))

    def activate(self) -> bool:
        if self._endpoint is None or "activate" not in self._capabilities:
            return False
        self._endpoint.deliver({"t": "desktop_activate"})
        return True

    def close(self) -> None:
        self._endpoint = None
        self._capabilities = frozenset()
        self._fail_pending_toasts(t("TALYX is closing"))
