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
    """Subscribes to ``market.watchlists`` per open workspace and falls back to ``market.read_watchlist``."""

    def __init__(self, market: Market):
        self.market = market
        self._cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._tasks: dict[str, tuple[Any, asyncio.Task]] = {}
        self._closing_tasks: set[asyncio.Task] = set()
        self.changed: list[Callable[[str, str], None]] = []

    def all(self, workspace: str) -> list[dict[str, Any]]:
        return list(self._cache.get(workspace, {}).values())

    def get(self, workspace: str, watchlist_id: str) -> dict[str, Any]:
        found = self._cache.get(workspace, {}).get(watchlist_id)
        if found is None:
            raise ContractError("not_found", t("No watchlist {watchlist_id} in this workspace", watchlist_id=watchlist_id))
        return found

    async def fetch(self, workspace: str, watchlist_id: str) -> dict[str, Any]:
        cached = self._cache.get(workspace, {}).get(watchlist_id)
        if cached is not None:
            return cached
        sections_by_id: dict[str, dict[str, Any]] = {}
        section_order: list[str] = []
        cursor: str | None = None
        summary: dict[str, Any] | None = None
        while True:
            page = await self.market.ctx.call(
                "market.read_watchlist",
                {
                    "view": "one",
                    "watchlistId": watchlist_id,
                    "includeQuotes": False,
                    "limit": 500,
                    **({"cursor": cursor} if cursor else {}),
                },
                workspace=workspace,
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
        self._cache.setdefault(workspace, {})[watchlist_id] = record
        return record

    def _notify(self, workspace: str, watchlist_id: str) -> None:
        for listener in self.changed:
            listener(workspace, watchlist_id)

    def workspace_opened(self, workspace: str) -> None:
        if workspace in self._tasks:
            return

        async def run() -> None:
            delays = (0.5, 1.0, 2.0, 4.0, 8.0, 10.0)
            attempt = 0
            try:
                while True:
                    sub = None
                    try:
                        sub = await self.market.ctx.subscribe("market.watchlists", {}, workspace=workspace)
                        self._tasks[workspace] = (sub, asyncio.current_task())
                        async for item in sub:
                            attempt = 0
                            kind = item.get("type")
                            if kind == "snapshot":
                                prev_ids = set(self._cache.get(workspace, {}))
                                next_map = {wl["id"]: wl for wl in item.get("watchlists", [])}
                                self._cache[workspace] = next_map
                                for wl_id in prev_ids | set(next_map):
                                    self._notify(workspace, wl_id)
                            elif kind == "watchlist":
                                wl = item["value"]
                                self._cache.setdefault(workspace, {})[wl["id"]] = wl
                                self._notify(workspace, wl["id"])
                            elif kind == "watchlist_removed":
                                wl_id = item["id"]
                                self._cache.setdefault(workspace, {}).pop(wl_id, None)
                                self._notify(workspace, wl_id)
                    except asyncio.CancelledError:
                        raise
                    except ContractError as exc:
                        if (exc.code, exc.message) == ("unavailable", "TALYX is closing"):
                            break
                        LOG.warning("Market watchlists stream for %s stopped: %s", workspace, exc.message)
                    except Exception:  # noqa: BLE001 - background subscription must not crash Chart
                        LOG.exception("Market watchlists stream for %s failed", workspace)
                    finally:
                        if sub is not None:
                            try:
                                await sub.close()
                            except (ContractError, OSError, RuntimeError) as exc:
                                LOG.debug("Closing watchlists stream for %s: %s", workspace, exc)
                    current = self._tasks.get(workspace)
                    if current is None or current[1] is not asyncio.current_task():
                        break
                    self._tasks[workspace] = (None, asyncio.current_task())
                    delay = delays[min(attempt, len(delays) - 1)]
                    attempt += 1
                    await asyncio.sleep(delay)
            finally:
                current = self._tasks.get(workspace)
                if current is not None and current[1] is asyncio.current_task():
                    self._tasks.pop(workspace, None)

        task = asyncio.create_task(run(), name=f"market.watchlists:{workspace}")
        self._tasks[workspace] = (None, task)

    def workspace_closed(self, workspace: str) -> None:
        entry = self._tasks.pop(workspace, None)
        self._cache.pop(workspace, None)
        if entry is not None:
            sub, task = entry
            task.cancel()
            if sub is not None:
                closing = asyncio.ensure_future(sub.close())
                self._closing_tasks.add(closing)
                closing.add_done_callback(self._closing_tasks.discard)

    async def close(self) -> None:
        entries = list(self._tasks.values())
        self._tasks.clear()
        self._cache.clear()
        for sub, task in entries:
            task.cancel()
            if sub is not None:
                await sub.close()
        pending = [task for _, task in entries] + list(self._closing_tasks)
        self._closing_tasks.clear()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
