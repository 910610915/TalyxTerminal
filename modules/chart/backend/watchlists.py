"""Chart's live view of Market watchlists (backing watchlist alerts via Market's public stream & action)."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .marketdata import Market

LOG = logging.getLogger(__name__)
MAX_CHART_WATCHLIST_MEMBERS = 200


def member_count(watchlist: dict[str, Any]) -> int:
    if isinstance(watchlist.get("memberCount"), int):
        return watchlist["memberCount"]
    return sum(len(section.get("members") or ()) for section in watchlist.get("sections") or ())


class Watchlists:
    """Subscribes to one global ``market.watchlists`` stream and falls back to ``market.read_watchlist``."""

    def __init__(self, market: Market):
        self.market = market
        self._cache: dict[str, dict[str, Any]] = {}
        self._snapshot_ready = False
        self._sub: Any = None
        self._task: asyncio.Task | None = None
        self._closing_tasks: set[asyncio.Task] = set()
        self.changed: list[Callable[[str | None, str], None]] = []
        self.snapshot_received: list[Callable[[], None]] = []

    @property
    def snapshot_ready(self) -> bool:
        return self._snapshot_ready

    def all(self, workspace: str | None = None) -> list[dict[str, Any]]:
        return list(self._cache.values())

    def get(self, workspace: str, watchlist_id: str) -> dict[str, Any]:
        found = self._cache.get(watchlist_id)
        if found is None:
            raise ContractError("not_found", t("No watchlist {watchlist_id} in this workspace", watchlist_id=watchlist_id))
        return found

    async def fetch(self, workspace: str | None, watchlist_id: str) -> dict[str, Any]:
        cached = self._cache.get(watchlist_id)
        if cached is not None:
            return cached
        sections_by_id: dict[str, dict[str, Any]] = {}
        section_order: list[str] = []
        cursor: str | None = None
        summary: dict[str, Any] | None = None
        while True:
            call_kwargs = {"workspace": workspace} if workspace is not None else {}
            page = await self.market.ctx.call(
                "market.read_watchlist",
                {
                    "view": "one",
                    "watchlistId": watchlist_id,
                    "includeQuotes": False,
                    "limit": 500,
                    **({"cursor": cursor} if cursor else {}),
                },
                **call_kwargs,
            )
            summary = page["watchlist"]
            for sec in summary["sections"]:
                if sec["id"] not in sections_by_id:
                    sections_by_id[sec["id"]] = {"id": sec["id"], "name": sec["name"], "members": []}
                    section_order.append(sec["id"])
            for row in page["members"]:
                sec_id = row["sectionId"]
                if sec_id not in sections_by_id:
                    sections_by_id[sec_id] = {"id": sec_id, "name": row["section"], "members": []}
                    section_order.append(sec_id)
                sections_by_id[sec_id]["members"].append({"instrument": row["instrument"]})
            cursor = page.get("nextCursor")
            if not cursor:
                break
        assert summary is not None
        record = {
            "id": summary["id"],
            "name": summary["name"],
            "revision": summary["revision"],
            "sections": [sections_by_id[sid] for sid in section_order],
        }
        self._cache[watchlist_id] = record
        return record

    def _notify(self, watchlist_id: str) -> None:
        for listener in list(self.changed):
            listener(None, watchlist_id)

    def _notify_snapshot(self) -> None:
        for listener in list(self.snapshot_received):
            listener()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return

        async def run() -> None:
            delays = (0.5, 1.0, 2.0, 4.0, 8.0, 10.0)
            attempt = 0
            try:
                while True:
                    sub = None
                    try:
                        sub = await self.market.ctx.subscribe("market.watchlists", {})
                        self._sub = sub
                        async for item in sub:
                            attempt = 0
                            kind = item.get("type")
                            if kind == "snapshot":
                                prev_ids = set(self._cache)
                                next_map = {wl["id"]: wl for wl in item.get("watchlists", [])}
                                self._cache = next_map
                                self._snapshot_ready = True
                                for wl_id in prev_ids | set(next_map):
                                    self._notify(wl_id)
                                self._notify_snapshot()
                            elif kind == "watchlist":
                                wl = item["value"]
                                self._cache[wl["id"]] = wl
                                self._notify(wl["id"])
                            elif kind == "watchlist_removed":
                                wl_id = item["id"]
                                self._cache.pop(wl_id, None)
                                self._notify(wl_id)
                    except asyncio.CancelledError:
                        raise
                    except ContractError as exc:
                        if (exc.code, exc.message) == ("unavailable", "TALYX is closing"):
                            break
                        LOG.warning("Global market.watchlists stream stopped: %s", exc.message)
                    except Exception:  # noqa: BLE001 - background subscription must not crash Chart
                        LOG.exception("Global market.watchlists stream failed")
                    finally:
                        if self._sub is sub:
                            self._sub = None
                        if sub is not None:
                            try:
                                await sub.close()
                            except (ContractError, OSError, RuntimeError) as exc:
                                LOG.debug("Closing global market.watchlists stream: %s", exc)
                    if self._task is not asyncio.current_task():
                        break
                    delay = delays[min(attempt, len(delays) - 1)]
                    attempt += 1
                    await asyncio.sleep(delay)
            finally:
                if self._task is asyncio.current_task():
                    self._task = None

        self._task = asyncio.create_task(run(), name="market.watchlists:global")

    def workspace_opened(self, workspace: str) -> None:
        self.start()

    def workspace_closed(self, workspace: str) -> None:
        # Watchlists are global across workspaces; keep the single global subscription running.
        pass

    async def close(self) -> None:
        task, self._task = self._task, None
        sub, self._sub = self._sub, None
        self._cache.clear()
        self._snapshot_ready = False
        if task is not None:
            task.cancel()
        if sub is not None:
            try:
                await sub.close()
            except (ContractError, OSError, RuntimeError) as exc:
                LOG.debug("Closing global market.watchlists stream on shutdown: %s", exc)
        pending = ([task] if task is not None else []) + list(self._closing_tasks)
        self._closing_tasks.clear()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
