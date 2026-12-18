"""Market watchlists: global software-wide instrument lists, default seeding, lossless v6->v7 migration, and change stream.

Watchlists live in Market's ``workspace.sqlite`` ``watchlists`` table as global (shared across all
workspaces) with no 200-symbol cap. Fresh installs seed a single default list directly in Market
(even when Chart is disabled). Upgrading from v6 (workspace-isolated watchlists) or v5 (Chart
watchlists via ``migrate``) uses one shared lossless merge & deduplication routine that deduplicates
identical / unmodified default lists, suffixes same-name different-content lists with their source
workspace name (or short ID fallback), rewrites ``screens`` references, and records
``watchlist_id_redirects`` so legacy references never dangle.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import mark, t

from .public_identity import fits, offset
from .workspace_store import GLOBAL_WORKSPACE, WorkspaceStore

LOG = logging.getLogger("talyx.market.watchlists")
MIGRATION_PENDING_KEY = "watchlist_migration_pending"
DEFAULT_LIST = (mark("Watchlist"), (
    (mark("Crypto"), ("okx:BTC/USDT", "okx:ETH/USDT", "okx:SOL/USDT")),
    (mark("Stocks"), ("US:AAPL", "US:NVDA", "US:MSFT", "US:TSLA", "US:AMZN")),
))
_DEFAULT_NAMES = frozenset({"watchlist", "自选", "自选列表", "自选股"})
_DEFAULT_SYMBOLS = frozenset({"BTC/USDT", "ETH/USDT", "SOL/USDT", "AAPL", "NVDA", "MSFT", "TSLA", "AMZN"})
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


def _content_fingerprint(sections: list[dict[str, Any]]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple(
        (
            str(sec.get("name") or "").strip(),
            tuple(
                str((m.get("instrument") or {}).get("instrumentId") or "")
                for m in (sec.get("members") or ())
            ),
        )
        for sec in (sections or ())
    )


def _member_ids_sorted(sections: list[dict[str, Any]]) -> tuple[str, ...]:
    ids = [
        str((m.get("instrument") or {}).get("instrumentId") or "")
        for sec in (sections or ())
        for m in (sec.get("members") or ())
        if (m.get("instrument") or {}).get("instrumentId")
    ]
    return tuple(sorted(ids))


def _is_unmodified_default(wl: dict[str, Any]) -> bool:
    name_low = str(wl.get("name") or "").strip().lower()
    if name_low not in _DEFAULT_NAMES:
        return False
    sections = wl.get("sections") or []
    if len(sections) > 2:
        return False
    symbols: list[str] = []
    for sec in sections:
        for m in (sec.get("members") or ()):
            inst = m.get("instrument") or {}
            sym = str(inst.get("symbol") or "").strip()
            if not sym:
                return False
            symbols.append(sym)
    if not symbols or len(symbols) > len(_DEFAULT_SYMBOLS):
        return False
    return all(sym in _DEFAULT_SYMBOLS for sym in symbols)


def _unique_suffixed_name(base_name: str, ws_label: str, used_names: set[str]) -> str:
    clean_base = base_name.strip() or "Watchlist"
    clean_ws = ws_label.strip() or "workspace"
    suffix = f" ({clean_ws})"
    candidate = f"{clean_base[: max(1, 120 - len(suffix))]}{suffix}"
    if candidate.lower() not in used_names:
        return candidate
    idx = 2
    while True:
        tag = f" ({clean_ws} #{idx})"
        candidate = f"{clean_base[: max(1, 120 - len(tag))]}{tag}"
        if candidate.lower() not in used_names:
            return candidate
        idx += 1


def merge_watchlists_into_global(
    store: WorkspaceStore,
    incoming: Sequence[tuple[str, dict[str, Any]]],
    *,
    workspace_names: dict[str, str] | None = None,
    replace_existing_table: bool = False,
    mark_seeded_if_any: bool = True,
) -> dict[str, Any]:
    """Losslessly merge workspace-scoped watchlists into the global table.

    Shared by ``upgrade_v7`` (v6 -> v7) and ``Watchlists.migrate`` (v5 -> v6 -> v7).
    - Identical watchlists (same name + same content) and unmodified factory defaults with the same
      members are deduplicated, recording ``old_id -> canonical_id`` in ``watchlist_id_redirects``
      and rewriting ``screens`` references.
    - Same-name watchlists with different contents are both preserved, with subsequent lists
      suffixed by their source workspace display name (or short ID fallback).
    - Idempotent: existing IDs are skipped without duplication.
    """
    ws_names = workspace_names or {}
    existing: list[dict[str, Any]] = [] if replace_existing_table else store.list_watchlists()

    kept: list[dict[str, Any]] = list(existing)
    seen_ids: set[str] = {w["id"] for w in kept}
    used_names: set[str] = {w["name"].strip().lower() for w in kept}
    # (name_lower, content_fp) -> canonical_id
    by_name_content: dict[tuple[str, tuple], str] = {
        (w["name"].strip().lower(), _content_fingerprint(w["sections"])): w["id"]
        for w in kept
    }
    # sorted member_ids -> canonical_id for unmodified factory defaults
    default_by_members: dict[tuple[str, ...], str] = {
        _member_ids_sorted(w["sections"]): w["id"]
        for w in kept
        if _is_unmodified_default(w)
    }

    redirects: dict[str, str] = {}
    added: list[dict[str, Any]] = []
    migrated = 0
    skipped = 0

    for ws_id, raw in incoming:
        wl_id = str(raw["id"])
        if wl_id in seen_ids:
            skipped += 1
            continue
        sections = checked_sections(raw.get("sections") or [])
        name = str(raw.get("name") or "").strip() or "Watchlist"
        revision = max(1, int(raw.get("revision", 1)))
        candidate = {
            "id": wl_id,
            "name": name,
            "revision": revision,
            "sections": sections,
        }

        # 1. Deduplicate unmodified factory defaults with identical members (even across EN/ZH default names).
        if _is_unmodified_default(candidate):
            m_key = _member_ids_sorted(sections)
            canonical_def = default_by_members.get(m_key)
            if canonical_def is not None:
                if wl_id != canonical_def:
                    redirects[wl_id] = canonical_def
                skipped += 1
                continue

        # 2. Deduplicate same-name + exact-same-content lists.
        name_low = name.lower()
        fp = _content_fingerprint(sections)
        canonical_exact = by_name_content.get((name_low, fp))
        if canonical_exact is not None:
            if wl_id != canonical_exact:
                redirects[wl_id] = canonical_exact
            skipped += 1
            continue

        # 3. Same name, DIFFERENT content -> preserve both with workspace name (or short ID) suffix.
        final_name = name
        if name_low in used_names:
            ws_label = (ws_names.get(ws_id) or "").strip() or (ws_id[:8] if ws_id else "workspace")
            final_name = _unique_suffixed_name(name, ws_label, used_names)

        final_wl = {
            "id": wl_id,
            "name": final_name,
            "revision": revision,
            "sections": sections,
        }
        kept.append(final_wl)
        added.append(final_wl)
        seen_ids.add(wl_id)
        used_names.add(final_name.lower())
        by_name_content[(final_name.lower(), fp)] = wl_id
        by_name_content.setdefault((name_low, fp), wl_id)
        if _is_unmodified_default(final_wl):
            default_by_members.setdefault(_member_ids_sorted(sections), wl_id)
        migrated += 1

    with store.transaction():
        if replace_existing_table:
            store.db.execute("DELETE FROM watchlists")
            for pos, wl in enumerate(kept):
                store.put_watchlist(wl, position=pos)
        else:
            start_pos = len(existing)
            for offset_idx, wl in enumerate(added):
                store.put_watchlist(wl, position=start_pos + offset_idx)
        if redirects:
            store.add_watchlist_redirects(redirects)
            store.rewrite_screen_watchlist_ids(redirects)
        if mark_seeded_if_any and kept:
            store.mark_seeded()

    return {
        "migrated": migrated,
        "skipped": skipped,
        "redirects": redirects,
        "added": added,
        "total": len(kept),
    }


def merge_stored_watchlists_to_global(
    store: WorkspaceStore,
    *,
    workspace_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Idempotently migrate an existing v6 ``workspace.sqlite`` table to global watchlists."""
    raw_rows = store.list_raw_watchlists()
    if not raw_rows:
        return {"migrated": 0, "skipped": 0, "redirects": {}, "added": [], "total": 0}
    # Already migrated to global (all rows have workspace == "") -> strictly idempotent no-op.
    if all((row.get("workspace") or "") == GLOBAL_WORKSPACE for row in raw_rows):
        return {"migrated": 0, "skipped": len(raw_rows), "redirects": {}, "added": [], "total": len(raw_rows)}
    incoming = [
        (
            str(row.get("workspace") or ""),
            {
                "id": row["id"],
                "name": row["name"],
                "revision": row["revision"],
                "sections": row["sections"],
            },
        )
        for row in raw_rows
    ]
    return merge_watchlists_into_global(
        store,
        incoming,
        workspace_names=workspace_names,
        replace_existing_table=True,
        mark_seeded_if_any=True,
    )


class Watchlists:
    def __init__(self, market, store: WorkspaceStore):
        self.market = market
        self.store = store
        self._subscribers: set[asyncio.Queue] = set()
        self._seeding_task: asyncio.Task | None = None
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
        targets = set(self._pending_seed_workspaces)
        self._pending_seed_workspaces.clear()
        if targets:
            for ws in targets:
                self.seed_if_needed(ws)
        elif self._subscribers:
            self.seed_if_needed()

    def _lookup(self, watchlist_id: str) -> dict[str, Any] | None:
        found = self.store.get_watchlist(watchlist_id)
        if found is not None:
            return found
        resolved = self.store.resolve_watchlist_id(watchlist_id)
        if resolved != watchlist_id:
            return self.store.get_watchlist(resolved)
        return None

    def all(self, workspace: str | None = None) -> list[dict[str, Any]]:
        _ = workspace
        return self.store.list_watchlists()

    def get(self, watchlist_id: str, workspace: str | None = None) -> dict[str, Any]:
        """Fetch a global watchlist by ID (resolving legacy deduplication redirects).

        Accepts both ``get(watchlist_id)`` / ``get(watchlist_id, workspace=...)`` and legacy
        two-argument ``get(workspace, watchlist_id)`` during Wave 1 -> Wave 2 transition.
        """
        found = self._lookup(watchlist_id)
        if found is None and workspace is not None:
            found = self._lookup(workspace)
        if found is None:
            err_id = workspace if (workspace is not None and not watchlist_id.startswith("wl-")) else watchlist_id
            raise ContractError("not_found", t("No watchlist {watchlist_id}", watchlist_id=err_id))
        return found

    def publish(self, event_or_workspace: dict[str, Any] | str, event: dict[str, Any] | None = None) -> None:
        payload = event_or_workspace if isinstance(event_or_workspace, dict) else event
        if payload is None:
            return
        for queue in list(self._subscribers):
            queue.put_nowait(payload)

    def create(
        self,
        name_or_workspace: str,
        sections_or_name: list[dict[str, Any]] | str,
        legacy_sections: list[dict[str, Any]] | None = None,
        *,
        call=None,
    ) -> dict[str, Any]:
        if isinstance(sections_or_name, list):
            name = name_or_workspace
            sections = sections_or_name
        else:
            name = sections_or_name
            sections = legacy_sections if legacy_sections is not None else []
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 120:
            raise ContractError("invalid_input", t("Watchlist name must be 1 to 120 characters"))
        value = {
            "id": "wl-" + uuid.uuid4().hex[:12],
            "name": cleaned,
            "revision": 1,
            "sections": checked_sections(sections),
        }
        self.store.put_watchlist(value, call=call)
        self.publish({"type": "watchlist", "value": value})
        return value

    def update(
        self,
        watchlist_id_or_workspace: str,
        revision_or_id: int | str,
        name_or_revision: str | int | None = None,
        sections_or_name: list[dict[str, Any]] | str | None = None,
        legacy_sections: list[dict[str, Any]] | None = None,
        *,
        call=None,
    ) -> dict[str, Any]:
        if isinstance(revision_or_id, int):
            watchlist_id = watchlist_id_or_workspace
            revision = revision_or_id
            name = name_or_revision if isinstance(name_or_revision, str) or name_or_revision is None else str(name_or_revision)
            sections = sections_or_name if isinstance(sections_or_name, list) else None
        else:
            watchlist_id = revision_or_id
            assert isinstance(name_or_revision, int)
            revision = name_or_revision
            name = sections_or_name if isinstance(sections_or_name, str) or sections_or_name is None else None
            sections = legacy_sections
        current = self.get(watchlist_id)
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
        self.store.put_watchlist(value, call=call)
        self.publish({"type": "watchlist", "value": value})
        return value

    def delete(
        self,
        watchlist_id_or_workspace: str,
        legacy_watchlist_id: str | None = None,
        *,
        call=None,
    ) -> None:
        current = self.get(watchlist_id_or_workspace, legacy_watchlist_id)
        self.store.delete_watchlist(current["id"], call=call)
        self.publish({"type": "watchlist_removed", "id": current["id"]})

    # ── migration & seeding ─────────────────────────────────────────────────

    def migrate(
        self,
        workspaces: list[dict[str, Any]],
        *,
        done: bool = False,
        workspace_names: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Idempotently import legacy multi-workspace watchlists using the unified global merge logic."""
        names: dict[str, str] = dict(workspace_names or {})
        incoming: list[tuple[str, dict[str, Any]]] = []
        any_seeded = False
        for entry in workspaces:
            ws_id = str(entry.get("workspaceId") or "")
            if entry.get("name"):
                names[ws_id] = str(entry["name"])
            if entry.get("seeded"):
                any_seeded = True
            for item in (entry.get("watchlists") or ()):
                incoming.append((ws_id, item))

        result = merge_watchlists_into_global(
            self.store,
            incoming,
            workspace_names=names,
            replace_existing_table=False,
            mark_seeded_if_any=True,
        )
        if any_seeded:
            self.store.mark_seeded()
        for wl in result["added"]:
            self.publish({"type": "watchlist", "value": wl})
        if done:
            self.set_migration_pending(False)
            self._seed_pending_workspaces()
        return {"migrated": result["migrated"], "skipped": result["skipped"], "watchlist": None}

    def seed_if_needed(self, workspace: str | None = None) -> None:
        if self.store.is_seeded():
            return
        if self.migration_pending():
            if workspace:
                self._pending_seed_workspaces.add(workspace)
            self._arm_migration_timeout()
            return
        if (self._seeding_task is not None and not self._seeding_task.done()) or self.all():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._seeding_task = loop.create_task(self._make_default())

    async def ensure_seeded(self, workspace: str | None = None) -> None:
        if self.store.is_seeded() or self.all():
            return
        if self.migration_pending():
            if workspace:
                self._pending_seed_workspaces.add(workspace)
            self._arm_migration_timeout()
            return
        task = self._seeding_task
        if task is None or task.done():
            task = self._seeding_task = asyncio.ensure_future(self._make_default())
        await asyncio.shield(task)

    async def _make_default(self) -> None:
        try:
            if self.migration_pending() or self.store.is_seeded() or self.all():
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
                LOG.warning("Default watchlist resolved 0 symbols; deferring seeding")
                return
            # Re-check after async resolution in case migration or user create arrived concurrently.
            if self.migration_pending() or self.store.is_seeded() or self.all():
                return
            self.create(t(name), sections)
            self.store.mark_seeded()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - seeding must never crash background loop
            LOG.exception("Failed to seed default watchlist")
        finally:
            if self._seeding_task is asyncio.current_task():
                self._seeding_task = None

    # ── workspace lifecycle (no-op for global watchlists) ───────────────────

    def copy_workspace(self, source: str, copy: str) -> dict[str, str]:
        _ = source, copy
        # Global watchlists are shared across all workspaces: never duplicate on workspace copy.
        return {}

    def delete_workspace(self, workspace: str, *, preview: bool) -> list[str]:
        _ = workspace, preview
        # Global watchlists are never owned or deleted by a single workspace.
        return []

    async def close(self) -> None:
        if self._migration_timer is not None:
            self._migration_timer.cancel()
            await asyncio.gather(self._migration_timer, return_exceptions=True)
            self._migration_timer = None
        if self._seeding_task is not None and not self._seeding_task.done():
            self._seeding_task.cancel()
            await asyncio.gather(self._seeding_task, return_exceptions=True)
        self._seeding_task = None

    # ── global change stream ────────────────────────────────────────────────

    async def stream(self, workspace: str | None = None) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.add(queue)
        try:
            yield {"type": "snapshot", "watchlists": self.all()}
            self.seed_if_needed(workspace)
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)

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

    async def read_action(self, value: dict[str, Any], workspace: str | None = None) -> dict[str, Any]:
        _ = workspace
        view = value.get("view", "list")
        if view == "list":
            lists = self.all()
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
        watchlist = self.get(watchlist_id)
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

    async def write_action(self, value: dict[str, Any], workspace: str | None = None, call=None) -> dict[str, Any]:
        _ = workspace
        operation = value["operation"]
        op = operation["op"]
        if op == "migrate":
            return self.migrate(operation.get("workspaces") or [], done=bool(operation.get("done")))
        if op == "create":
            sections = await self._sections_from_input(operation.get("sections") or [])
            created = self.create(operation["name"], sections, call=call)
            return {"watchlist": watchlist_summary(created)}
        if op == "delete":
            self.delete(operation["watchlistId"], call=call)
            return {"watchlist": None}
        if op == "update":
            current = self.get(operation["watchlistId"])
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
            updated = self.update(current["id"], operation["revision"], operation.get("name"), sections, call=call)
            return {"watchlist": watchlist_summary(updated)}
        raise ContractError("invalid_input", t("Unknown watchlist operation {op}", op=op))
