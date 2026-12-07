"""Market watchlists: workspace-isolated instrument lists, default seeding, migration, and change stream.

Watchlists live in Market with no 200-symbol cap. Fresh v0.3.0 installs seed a default list directly in
Market (even when Chart is disabled). Existing v0.2.282 databases upgraded via Market's data_format 5 -> 6
step set ``watchlist_migration_pending`` so Market waits for Chart's idempotent migration before seeding.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import mark, t

from .public_identity import fits, offset
from .workspace_store import WorkspaceStore

LOG = logging.getLogger("talyx.market.watchlists")
MIGRATION_PENDING_KEY = "watchlist_migration_pending"
DEFAULT_LIST = (mark("Watchlist"), (
    (mark("Crypto"), ("okx:BTC/USDT", "okx:ETH/USDT", "okx:SOL/USDT")),
    (mark("Stocks"), ("US:AAPL", "US:NVDA", "US:MSFT", "US:TSLA", "US:AMZN")),
))
QUOTES_BATCH = 100


def checked_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = [section["id"] for section in sections]
    if len(set(ids)) != len(ids):
        raise ContractError("invalid_input", t("Section ids repeat"))
    members = [member["instrument"].get("instrumentId") for section in sections for member in section["members"]]
    if None in members:
        raise ContractError("invalid_input", t("A member's instrument has no instrumentId"))
    if len(set(members)) != len(members):
        raise ContractError("invalid_input", t("A symbol is in the watchlist more than once"))
    return sections


def watchlist_summary(watchlist: dict[str, Any]) -> dict[str, Any]:
    member_count = sum(len(section["members"]) for section in watchlist["sections"])
    return {
        "id": watchlist["id"],
        "name": watchlist["name"],
        "revision": watchlist["revision"],
        "sections": [
            {"id": section["id"], "name": section["name"], "members": len(section["members"])}
            for section in watchlist["sections"]
        ],
        "memberCount": member_count,
    }


class Watchlists:
    def __init__(self, market, store: WorkspaceStore):
        self.market = market
        self.store = store
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self._seeding: dict[str, asyncio.Task] = {}
        self._pending_seed_workspaces: set[str] = set()
        self._migration_timer: asyncio.Task | None = None
        self.migration_timeout_s: float = 60.0

    # ── basic queries & mutations ───────────────────────────────────────────

    def migration_pending(self) -> bool:
        return self.store.get_meta(MIGRATION_PENDING_KEY) == "1"

    def set_migration_pending(self, pending: bool) -> None:
        self.store.set_meta(MIGRATION_PENDING_KEY, "1" if pending else None)
        if not pending and self._migration_timer is not None:
            self._migration_timer.cancel()
            self._migration_timer = None

    def check_migration_pending(self) -> None:
        """Called on Market startup: if migration was marked pending, arm a fallback timeout
        so Market never deadlocks without probing another module's private storage."""
        if not self.migration_pending():
            return
        self._arm_migration_timeout()

    def _arm_migration_timeout(self) -> None:
        if self._migration_timer is not None and not self._migration_timer.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._migration_timer = loop.create_task(self._wait_migration_timeout())

    async def _wait_migration_timeout(self) -> None:
        try:
            await asyncio.sleep(self.migration_timeout_s)
            if self.migration_pending():
                LOG.warning(
                    "Timed out after %.1fs waiting for Chart watchlist migration; clearing lock",
                    self.migration_timeout_s,
                )
                self.set_migration_pending(False)
                self._seed_pending_workspaces()
        except asyncio.CancelledError:
            raise
        finally:
            if self._migration_timer is asyncio.current_task():
                self._migration_timer = None

    def _seed_pending_workspaces(self) -> None:
        targets = set(self._pending_seed_workspaces) | set(self._subscribers)
        self._pending_seed_workspaces.clear()
        for ws in targets:
            self.seed_if_needed(ws)

    def all(self, workspace: str) -> list[dict[str, Any]]:
        return self.store.list_watchlists(workspace)

    def get(self, workspace: str, watchlist_id: str) -> dict[str, Any]:
        found = self.store.get_watchlist(workspace, watchlist_id)
        if found is None:
            raise ContractError("not_found", t("No watchlist {watchlist_id} in this workspace", watchlist_id=watchlist_id))
        return found

    def publish(self, workspace: str, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers.get(workspace, ())):
            queue.put_nowait(event)

    def create(self, workspace: str, name: str, sections: list[dict[str, Any]], *, call=None) -> dict[str, Any]:
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 120:
            raise ContractError("invalid_input", t("Watchlist name must be 1 to 120 characters"))
        value = {
            "id": "wl-" + uuid.uuid4().hex[:12],
            "name": cleaned,
            "revision": 1,
            "sections": checked_sections(sections),
        }
        self.store.put_watchlist(workspace, value, call=call)
        self.publish(workspace, {"type": "watchlist", "value": value})
        return value

    def update(self, workspace: str, watchlist_id: str, revision: int, name: str | None,
               sections: list[dict[str, Any]] | None, *, call=None) -> dict[str, Any]:
        current = self.get(workspace, watchlist_id)
        if revision != current["revision"]:
            raise ContractError("conflict", t("The watchlist changed meanwhile"), {"revision": current["revision"]})
        next_name = current["name"] if name is None else name.strip()
        if not next_name or len(next_name) > 120:
            raise ContractError("invalid_input", t("Watchlist name must be 1 to 120 characters"))
        value = {
            "id": current["id"],
            "name": next_name,
            "revision": revision + 1,
            "sections": current["sections"] if sections is None else checked_sections(sections),
        }
        self.store.put_watchlist(workspace, value, call=call)
        self.publish(workspace, {"type": "watchlist", "value": value})
        return value

    def delete(self, workspace: str, watchlist_id: str, *, call=None) -> None:
        self.get(workspace, watchlist_id)
        self.store.delete_watchlist(workspace, watchlist_id, call=call)
        self.publish(workspace, {"type": "watchlist_removed", "id": watchlist_id})

    # ── migration & seeding ─────────────────────────────────────────────────

    def migrate(self, workspaces: list[dict[str, Any]], *, done: bool = False) -> dict[str, Any]:
        """Idempotently import legacy watchlists preserving wl-* ids, sections, order and seeded state."""
        migrated = 0
        skipped = 0
        touched_workspaces: set[str] = set()
        for entry in workspaces:
            workspace = entry["workspaceId"]
            seeded = bool(entry.get("seeded"))
            items = entry.get("watchlists") or []
            for position, item in enumerate(items):
                wl_id = item["id"]
                if self.store.watchlist_exists(wl_id):
                    skipped += 1
                    continue
                sections = checked_sections(item.get("sections") or [])
                value = {
                    "id": wl_id,
                    "name": item["name"],
                    "revision": max(1, int(item.get("revision", 1))),
                    "sections": sections,
                }
                self.store.put_watchlist(workspace, value, position=position)
                self.publish(workspace, {"type": "watchlist", "value": value})
                migrated += 1
                touched_workspaces.add(workspace)
            if seeded or items:
                self.store.mark_seeded(workspace)
        if done:
            self.set_migration_pending(False)
            self._seed_pending_workspaces()
        return {"migrated": migrated, "skipped": skipped, "watchlist": None}

    def seed_if_needed(self, workspace: str) -> None:
        if not workspace or self.store.is_seeded(workspace):
            return
        if self.migration_pending():
            self._pending_seed_workspaces.add(workspace)
            self._arm_migration_timeout()
            return
        if workspace in self._seeding or self.all(workspace):
            return
        self._seeding[workspace] = asyncio.ensure_future(self._make_default(workspace))

    async def ensure_seeded(self, workspace: str) -> None:
        if not workspace or self.store.is_seeded(workspace) or self.all(workspace):
            return
        if self.migration_pending():
            self._pending_seed_workspaces.add(workspace)
            self._arm_migration_timeout()
            return
        task = self._seeding.get(workspace)
        if task is None:
            task = self._seeding[workspace] = asyncio.ensure_future(self._make_default(workspace))
        await asyncio.shield(task)

    async def _make_default(self, workspace: str) -> None:
        try:
            if self.migration_pending() or self.store.is_seeded(workspace) or self.all(workspace):
                return
            name, groups = DEFAULT_LIST
            sections = []
            for index, (title, symbols) in enumerate(groups):
                members = []
                for text in symbols:
                    match = await self.market.public.match(text, {})
                    if match["status"] in ("found", "redirect") and match.get("instrument"):
                        members.append({"instrument": match["instrument"]})
                    else:
                        LOG.warning("Default watchlist leaves out %s: %s", text, match["status"])
                sections.append({"id": f"s{index + 1}", "name": t(title), "members": members})
            # Offline cold start resolved 0 symbols: do NOT write an empty list or lock seeded=1.
            total_members = sum(len(section["members"]) for section in sections)
            if total_members == 0:
                LOG.warning("Default watchlist resolved 0 symbols for workspace %s; deferring seeding", workspace)
                return
            # Re-check after async resolution in case migration or user create arrived concurrently.
            if self.migration_pending() or self.store.is_seeded(workspace) or self.all(workspace):
                return
            self.create(workspace, t(name), sections)
            self.store.mark_seeded(workspace)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - seeding must never crash background loop
            LOG.exception("Failed to seed default watchlist for workspace %s", workspace)
        finally:
            if self._seeding.get(workspace) is asyncio.current_task():
                self._seeding.pop(workspace, None)

    # ── workspace lifecycle ─────────────────────────────────────────────────

    def copy_workspace(self, source: str, copy: str) -> dict[str, str]:
        id_map: dict[str, str] = {}
        for position, watchlist in enumerate(self.all(source)):
            new_id = "wl-" + uuid.uuid4().hex[:12]
            id_map[watchlist["id"]] = new_id
            copied = {**watchlist, "id": new_id, "revision": 1}
            self.store.put_watchlist(copy, copied, position=position)
        self.store.mark_seeded(copy)
        return id_map

    def delete_workspace(self, workspace: str, *, preview: bool) -> list[str]:
        lists = self.all(workspace)
        if preview:
            return [f"Watchlist · {item['name']}" for item in lists]
        task = self._seeding.pop(workspace, None)
        if task is not None:
            task.cancel()
        for item in lists:
            self.publish(workspace, {"type": "watchlist_removed", "id": item["id"]})
        return []

    async def close(self) -> None:
        if self._migration_timer is not None:
            self._migration_timer.cancel()
            await asyncio.gather(self._migration_timer, return_exceptions=True)
            self._migration_timer = None
        for task in list(self._seeding.values()):
            task.cancel()
        if self._seeding:
            await asyncio.gather(*self._seeding.values(), return_exceptions=True)
        self._seeding.clear()

    # ── change stream ───────────────────────────────────────────────────────

    async def stream(self, workspace: str) -> AsyncIterator[dict[str, Any]]:
        if not workspace:
            raise ContractError("invalid_input", t("Watchlists stream requires a workspace"))
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(workspace, set()).add(queue)
        try:
            yield {"type": "snapshot", "watchlists": self.all(workspace)}
            self.seed_if_needed(workspace)
            while True:
                yield await queue.get()
        finally:
            subs = self._subscribers.get(workspace)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subscribers.pop(workspace, None)

    # ── public action handlers ──────────────────────────────────────────────

    async def _resolve_symbol(self, text: str) -> dict[str, Any]:
        return await self.market.public.record(text)

    async def _sections_from_input(self, raw_sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        taken = {str(s["id"]) for s in raw_sections if s.get("id")}
        next_idx = 1
        for section in raw_sections:
            section_id = section.get("id")
            if not section_id:
                while f"s{next_idx}" in taken:
                    next_idx += 1
                section_id = f"s{next_idx}"
                taken.add(section_id)
                next_idx += 1
            members = []
            if section.get("members") is not None:
                for member in section["members"]:
                    if member.get("instrument") is not None:
                        record = self.market.instrument_record(member["instrument"])
                    elif member.get("symbol"):
                        record = await self._resolve_symbol(member["symbol"])
                    else:
                        raise ContractError("invalid_input", t("Each member needs an instrument or symbol"))
                    members.append({"instrument": record})
            elif section.get("instruments") is not None:
                for inst in section["instruments"]:
                    members.append({"instrument": self.market.instrument_record(inst)})
            elif section.get("symbols") is not None:
                for symbol in section["symbols"]:
                    members.append({"instrument": await self._resolve_symbol(symbol)})
            raw_name = section.get("name")
            out.append({"id": section_id, "name": "" if raw_name is None else raw_name, "members": members})
        return out

    async def _quotes_of(self, instruments: list[dict[str, Any]]) -> dict[str, dict[str, Any] | None]:
        found: dict[str, dict[str, Any] | None] = {}
        for start in range(0, len(instruments), QUOTES_BATCH):
            batch = instruments[start:start + QUOTES_BATCH]
            answer = await self.market.public.quotes({
                "symbols": [item["instrumentId"] for item in batch],
                "limit": len(batch),
            })
            for item in answer["items"]:
                quote = item["quote"]
                found[item["instrumentId"]] = None if quote is None else {
                    "price": quote["price"],
                    "change": quote["change"],
                    "changePercent": quote["changePct"],
                    "changeBasis": quote["changeBasis"],
                    "delayed": quote["delayed"],
                    "asOf": quote["asOf"],
                }
        return found

    async def read_action(self, value: dict[str, Any], workspace: str) -> dict[str, Any]:
        if not workspace:
            raise ContractError("invalid_input", t("Watchlists belong to a workspace"))
        view = value.get("view", "list")
        if view == "list":
            lists = self.all(workspace)
            start = offset(value)
            limit = min(int(value.get("limit") or 50), 200)
            summaries = [watchlist_summary(item) for item in lists[start:start + limit]]
            # Fit inside 18 KB AI page budget.
            while len(summaries) > 1 and not fits({"view": "list", "watchlists": summaries, "nextCursor": str(start + len(summaries))}):
                summaries.pop()
            end = start + len(summaries)
            return {
                "view": "list",
                "watchlists": summaries,
                "nextCursor": str(end) if end < len(lists) else None,
            }
        watchlist_id = value.get("watchlistId")
        if not watchlist_id:
            raise ContractError("invalid_input", t("view=one needs watchlistId"))
        watchlist = self.get(workspace, watchlist_id)
        flat = [
            (section["id"], section["name"], member["instrument"])
            for section in watchlist["sections"]
            for member in section["members"]
        ]
        start = offset(value)
        limit = min(int(value.get("limit") or 50), 500)
        page_slice = flat[start:start + limit]
        include_quotes = value.get("includeQuotes", True)
        quotes = await self._quotes_of([inst for _, _, inst in page_slice]) if (include_quotes and page_slice) else {}
        summary = watchlist_summary(watchlist)
        rows = []
        for section_id, section_name, instrument in page_slice:
            row = {
                "symbol": self.market.public.spelling(instrument),
                "instrumentId": instrument["instrumentId"],
                "section": section_name,
                "sectionId": section_id,
                "name": instrument.get("name"),
                "instrument": instrument,
                "quote": quotes.get(instrument["instrumentId"]),
            }
            candidate = {"view": "one", "watchlist": summary, "members": [*rows, row],
                         "nextCursor": str(start + len(rows) + 1)}
            if rows and not fits(candidate):
                break
            rows.append(row)
        end = start + len(rows)
        return {
            "view": "one",
            "watchlist": summary,
            "members": rows,
            "nextCursor": str(end) if end < len(flat) else None,
        }

    async def write_action(self, value: dict[str, Any], workspace: str | None, call=None) -> dict[str, Any]:
        operation = value["operation"]
        op = operation["op"]
        if op == "migrate":
            return self.migrate(operation.get("workspaces") or [], done=bool(operation.get("done")))
        if not workspace:
            raise ContractError("invalid_input", t("Watchlists belong to a workspace"))
        if op == "create":
            sections = await self._sections_from_input(operation.get("sections") or [])
            created = self.create(workspace, operation["name"], sections, call=call)
            return {"watchlist": watchlist_summary(created)}
        if op == "delete":
            self.delete(workspace, operation["watchlistId"], call=call)
            return {"watchlist": None}
        if op == "update":
            current = self.get(workspace, operation["watchlistId"])
            sections = None
            if "sections" in operation and operation["sections"] is not None:
                sections = await self._sections_from_input(operation["sections"])
            if operation.get("add") or operation.get("remove"):
                sections = [{**section, "members": list(section["members"])} for section in (sections if sections is not None else current["sections"])]
                for text in operation.get("remove") or []:
                    def _matches(inst: dict[str, Any], target: str = text) -> bool:
                        return target in (inst["instrumentId"], self.market.public.spelling(inst), inst.get("displaySymbol"))
                    if not any(_matches(member["instrument"]) for section in sections for member in section["members"]):
                        raise ContractError("not_found", t("{text} is not in this watchlist", text=text))
                    for section in sections:
                        section["members"] = [member for member in section["members"] if not _matches(member["instrument"])]
                for item in operation.get("add") or []:
                    if item.get("instrument") is not None:
                        record = self.market.instrument_record(item["instrument"])
                    elif item.get("symbol"):
                        record = await self._resolve_symbol(item["symbol"])
                    else:
                        raise ContractError("invalid_input", t("Each addition needs an instrument or symbol"))
                    raw_section = item.get("section")
                    section_name = (sections[-1]["name"] if sections else "") if raw_section is None else raw_section
                    section = next((s for s in sections if s["name"] == section_name), None)
                    if section is None:
                        taken = {s["id"] for s in sections}
                        section_id = next(f"s{i}" for i in range(1, len(sections) + 2) if f"s{i}" not in taken)
                        section = {"id": section_id, "name": section_name, "members": []}
                        sections.append(section)
                    section["members"].append({"instrument": record})
            updated = self.update(workspace, current["id"], operation["revision"], operation.get("name"), sections, call=call)
            return {"watchlist": watchlist_summary(updated)}
        raise ContractError("invalid_input", t("Unknown watchlist operation {op}", op=op))
