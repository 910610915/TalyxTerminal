"""Cross-platform desktop toast notifications bridged to the connected desktop shell."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from ..desktop_channel import DesktopChannel

DEFAULT_TOAST_TIMEOUT_S = 10.0
MAX_CLICK_ENTRIES = 500
CLICK_TTL_S = 24 * 3600.0

__all__ = ["CLICK_TTL_S", "DEFAULT_TOAST_TIMEOUT_S", "MAX_CLICK_ENTRIES", "Toasts"]


class Toasts:
    """Delivers OS notifications through the connected desktop host and tracks click navigation targets."""

    def __init__(
        self,
        channel: DesktopChannel | None = None,
        *,
        on_activate: Callable[[dict[str, Any]], None] | None = None,
        timeout_s: float = DEFAULT_TOAST_TIMEOUT_S,
        max_clicks: int = MAX_CLICK_ENTRIES,
        click_ttl_s: float = CLICK_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.channel = channel
        self.on_activate = on_activate
        self.timeout_s = timeout_s
        self.max_clicks = max_clicks
        self.click_ttl_s = click_ttl_s
        self._clock = clock
        self._clicks: OrderedDict[str, tuple[dict[str, Any] | None, Callable[[], None] | None, float]] = OrderedDict()

    def _prune_expired(self, now: float) -> None:
        expired = [
            toast_id
            for toast_id, (_nav, _cb, created_at) in self._clicks.items()
            if now - created_at > self.click_ttl_s
        ]
        for toast_id in expired:
            self._clicks.pop(toast_id, None)

    def _remember_click(
        self,
        toast_id: str,
        navigation: dict[str, Any] | None,
        activate: Callable[[], None] | None,
    ) -> None:
        if navigation is None and activate is None:
            return
        now = self._clock()
        self._prune_expired(now)
        while len(self._clicks) >= self.max_clicks:
            self._clicks.popitem(last=False)
        self._clicks[toast_id] = (navigation, activate, now)

    async def show(
        self,
        title: str,
        message: str,
        *,
        activate: Callable[[], None] | None = None,
        navigation: dict[str, Any] | None = None,
        silent: bool = False,
    ) -> str:
        if self.channel is None:
            raise ContractError("unavailable", t("Desktop notifications require the TALYX desktop app"))
        toast_id = uuid4().hex
        self._remember_click(toast_id, navigation, activate)
        try:
            await self.channel.send_toast(
                toast_id,
                title,
                message,
                silent=bool(silent),
                timeout=self.timeout_s,
            )
        except BaseException:
            self._clicks.pop(toast_id, None)
            raise
        return toast_id

    def handle_click(self, toast_id: str) -> bool:
        now = self._clock()
        self._prune_expired(now)
        entry = self._clicks.get(toast_id)
        if entry is None:
            return False
        self._clicks.move_to_end(toast_id)
        navigation, activate, _created_at = entry
        if activate is not None:
            activate()
        elif navigation is not None and self.on_activate is not None:
            self.on_activate({"id": toast_id, "navigation": navigation})
        return True
