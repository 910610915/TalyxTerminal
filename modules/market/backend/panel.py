"""The Market panel's private route (``market.panel``): thin dispatcher delegating to ``panel_parts/*``.

Every ``async def _*`` method on ``Panel`` corresponds 1:1 with ``modules/market/parity.json``
(verified by ``tests/governance/test_private_parity.py`` AST inspection).
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from typing import Any

from talyx_sdk import i18n as sdk_i18n
from talyx_sdk.i18n import t

from . import library
from .common import MarketError
from .home_rankings import HomeRankings
from .network import UI_LANGUAGE
from .panel_parts import get_lists as _get_lists_part
from .panel_parts import library as _library_part
from .panel_parts import recordings as _recordings_part
from .panel_parts.library import (
    DENSITY_BINS,
    LIBRARY_COLUMNS,
    LIBRARY_PAGE,
    dataset_of,
    density,
)
from .routing import in_worker

__all__ = [
    "DENSITY_BINS",
    "LIBRARY_COLUMNS",
    "LIBRARY_PAGE",
    "Panel",
    "_series_of",
    "dataset_of",
    "density",
]

_series_of = _library_part.series_of


class Panel:
    def __init__(self, market):
        self.market = market
        self.home_rankings = HomeRankings(market)
        self._library_cache: dict[str, Any] | None = None
        self._library_cache_lock = threading.Lock()

    async def call(self, value: dict, workspace_id=None) -> dict:
        req_lang = value.get("language")
        lang_token = None
        if isinstance(req_lang, str) and req_lang in sdk_i18n.LANGUAGES:
            if req_lang != sdk_i18n.language():
                sdk_i18n.set_language(req_lang)
            lang_token = UI_LANGUAGE.set(req_lang)
        op = value["op"]
        handler = getattr(self, "_" + op, None)
        if handler is None:
            if lang_token is not None:
                UI_LANGUAGE.reset(lang_token)
            raise MarketError("invalid_input", t("Unknown panel operation {op}", op=op))
        try:
            return await handler(value, workspace_id)
        finally:
            if lang_token is not None:
                UI_LANGUAGE.reset(lang_token)

    # ── library ─────────────────────────────────────────────────────────────

    async def _home_gainers(self, value: dict, _ctx) -> dict:
        return await self.home_rankings.read(value.get("market"))

    async def _fund_sections(self, value: dict, _ctx) -> dict:
        """Use the same source, cache and visibility checks as individual stock details."""
        from .intelligence import A_SHARE, FLOWS, INCREASE_FEEDS, STOCK_RE, now_ms
        code = value.get("symbol")
        if (not isinstance(code, str) or not STOCK_RE.fullmatch(code)
                or not A_SHARE.fullmatch(code[-2:].lower()+code[:6])):
            raise MarketError("invalid_input", "请选择有效的 A 股代码")
        service = self.market.intelligence
        feeds = INCREASE_FEEDS if value.get("purchases") is True else FLOWS
        results = await asyncio.gather(*(service._refresh(code, k) for k in feeds), return_exceptions=True)
        issues = {k: "暂不可用" if isinstance(r, BaseException) else r for k, r in zip(feeds, results)}
        sections = await asyncio.to_thread(service._result, code, feeds, now_ms(), issues, False)
        return {"symbol": code, "sections": sections}

    async def _monitor(self, value: dict, _ctx) -> dict:
        return await self.market.monitor.request(value)

    def library_view(self) -> dict:
        return _library_part.library_view(self)

    def library_rows(self, dataset: str | None, query: str, offset: int) -> dict:
        return _library_part.library_rows(self.market, dataset, query, offset, page_size=LIBRARY_PAGE)

    def _record_for_library_item(self, item: dict) -> dict:
        return _library_part.record_for_library_item(self.market, item)

    async def _library(self, value: dict, _ctx) -> dict:
        if value.get("dataset") or value.get("query"):
            return await in_worker(
                self.library_rows, value.get("dataset"), value.get("query") or "", int(value.get("offset") or 0)
            )
        return await in_worker(self.library_view)

    async def _updates(self, value: dict, _ctx) -> dict:
        return {"requests": await in_worker(_library_part.build_updates, self.market, value)}

    async def _selections(self, value: dict, _ctx) -> dict:
        return {"selections": await in_worker(_library_part.build_selections, self.market, value)}

    async def _detail(self, value: dict, _ctx) -> dict:
        return await _library_part.build_detail(self.market, value)

    # ── sources ─────────────────────────────────────────────────────────────

    async def _sources(self, _value: dict, _ctx) -> dict:
        """read_source's list with what the panel needs to draw each row (key kind, local program, coverage, held, mt5)."""
        def held_counts() -> dict[str, int]:
            from .research import MULTI_SOURCE_KINDS, parse_doc_key

            counts: dict[str, int] = {}
            for row in library.series_rows(self.market, {}):
                src = row.get("source")
                if src:
                    counts[src] = counts.get(src, 0) + 1
            for r_kind, doc_store in self.market.research.documents.items():
                for raw_key in doc_store.ids():
                    src = parse_doc_key(raw_key)[1] if r_kind in MULTI_SOURCE_KINDS else None
                    if not src:
                        doc = doc_store.read_uncached(raw_key)
                        src = doc.get("source") if isinstance(doc, dict) else None
                    if src:
                        counts[src] = counts.get(src, 0) + 1
            return counts

        counts = await in_worker(held_counts)
        admin, out = self.market.admin, []
        for source_id in sorted(self.market.registry.entries):
            entry = self.market.registry.entry(source_id)
            details = admin.details(source_id, include_status_detail=False)
            raw_plan = details["coverage"].get("plan")
            plan_text = t(raw_plan) if isinstance(raw_plan, str) and raw_plan else raw_plan
            first_kind = (entry.descriptor.get("kinds") or ["liquidations"])[0]
            source_note = entry.source.note(source_id, first_kind)
            row = {
                **admin.row(source_id),
                "credentials": entry.descriptor["credentials"],
                "localGateway": bool(entry.descriptor.get("localGateway")),
                "usageBilled": self.market.registry.is_usage_billed(entry),
                "held": counts.get(source_id, 0),
                "plan": plan_text,
                "note": source_note,
                "coverage": _dedup_display_coverage(details["coverage"]["rows"]),
                "settings": details["settings"],
                "network": None if entry.descriptor.get("localGateway") else self.market.source_network_view(source_id),
                "lastTest": details["lastTest"],
            }
            detail_key = getattr(entry.source, "status_detail_key", None)
            if detail_key:
                detail = await in_worker(entry.source.status_detail, source_id)
                if detail is not None:
                    row[detail_key] = detail
            out.append(row)

        def _sort_key(item: dict) -> tuple[int, int, str]:
            lt = item.get("lastTest") or {}
            tests = lt.get("tests") or []
            failed_test = any(tst.get("unreachable") or tst.get("failed") for tst in tests)
            broken = bool(item.get("enabled")) and bool(
                item.get("problem")
                or item.get("state") in ("failing", "rate_limited", "unsubscribed", "unreachable", "key_rejected")
                or failed_test
            )
            src = item.get("source") or {}
            return (0 if broken else 1, 0 if item.get("enabled") else 1, src.get("name") or src.get("sourceId") or "")

        out.sort(key=_sort_key)
        return {
            "sources": out,
            "selection": admin.selection(),
            "startupLaunchFailure": self.market.pending_startup_launch_failure(),
        }

    async def _ack_startup_launch_failure(self, value: dict, _ctx) -> dict:
        acked = self.market.acknowledge_startup_launch_failure(value.get("id"))
        return {"acknowledged": acked}

    async def _auto_update(self, _value: dict, _ctx) -> dict:
        return {"autoUpdate": await self.market.auto_update_enabled()}

    # ── live recordings ─────────────────────────────────────────────────────

    async def _recordings(self, _value: dict, _ctx) -> dict:
        return {"recordings": await in_worker(_recordings_part.list_recordings_enriched, self.market)}

    async def _start_recording(self, value: dict, workspace_id) -> dict:
        return await _recordings_part.start_recording_panel(self.market, value, workspace_id)

    async def _stop_recording(self, value: dict, _ctx) -> dict:
        return await _recordings_part.stop_recording_panel(self.market, value)

    # ── get lists & capabilities ────────────────────────────────────────────

    async def resolve_screen_matches(self, screen_id: str, workspace_id: str | None, *, limit: int = 1000) -> list[str]:
        return await _get_lists_part.resolve_screen_matches(self.market, screen_id, workspace_id, limit=limit)

    async def _resolve_screen_targets(self, value: dict, workspace_id) -> dict:
        screen_id = str(value.get("screenId") or "").strip()
        if not screen_id:
            raise MarketError("invalid_input", t("Give a screen id"))
        symbols = await self.resolve_screen_matches(screen_id, workspace_id, limit=1000)
        return {"screenId": screen_id, "symbols": symbols, "count": len(symbols)}

    async def _get_lists(self, value: dict, workspace_id) -> dict:
        return await _get_lists_part.build_get_lists(self.market, value, workspace_id)

    async def _capabilities(self, value: dict, _ctx) -> dict:
        return await _get_lists_part.resolve_capabilities(self.market, value)

    async def _split_fetch(self, value: dict, _ctx) -> dict:
        return await _get_lists_part.split_fetch_for_panel(self.market, value)

    # ── source configuration & deletion ─────────────────────────────────────

    async def _delete_source_data(self, value: dict, _ctx) -> dict:
        source_id = str(value.get("source") or "").strip()
        if not source_id:
            raise MarketError("invalid_input", t("Give a source id"))

        def purge() -> int:
            from .research import MULTI_SOURCE_KINDS, parse_doc_key

            deleted = 0
            for key in list(self.market.store.keys(environment=None)):
                pointer = self.market.store.pointer(key)
                if pointer and pointer.get("source") == source_id:
                    self.market.store.delete(key)
                    deleted += 1
            for inst_id in list(self.market.actions.documents.ids()):
                if self.market.actions.read(inst_id).get("source") == source_id:
                    self.market.actions.documents.delete(inst_id)
                    if self.market.actions.on_commit is not None:
                        self.market.actions.on_commit(inst_id)
                    deleted += 1
            touched_fin: set[str] = set()
            touched_sh: set[str] = set()
            for r_kind, doc_store in self.market.research.documents.items():
                for raw_key in list(doc_store.ids()):
                    inst_part, src_part = parse_doc_key(raw_key) if r_kind in MULTI_SOURCE_KINDS else (raw_key, None)
                    matched = src_part == source_id
                    if not matched:
                        doc = doc_store.read_uncached(raw_key)
                        matched = doc is not None and doc.get("source") == source_id
                    if matched:
                        doc_store.delete(raw_key)
                        if r_kind == "financials":
                            self.market.research.financials_raw.delete(raw_key)
                            touched_fin.add(inst_part)
                        elif r_kind == "shares":
                            touched_sh.add(inst_part)
                        deleted += 1
            # Purge any orphan raw financials sidecars owned by source_id.
            for raw_key in list(self.market.research.financials_raw.ids()):
                _inst_part, src_part = parse_doc_key(raw_key)
                matched = src_part == source_id
                if not matched:
                    raw_doc = self.market.research.financials_raw.read_uncached(raw_key)
                    matched = raw_doc is not None and raw_doc.get("source") == source_id
                if matched:
                    self.market.research.financials_raw.delete(raw_key)
                    deleted += 1
            for inst_id in touched_fin:
                if self.market.research.on_financials_commit is not None:
                    self.market.research.on_financials_commit(inst_id)
            for inst_id in touched_sh:
                if self.market.research.on_shares_commit is not None:
                    self.market.research.on_shares_commit(inst_id)
            return deleted

        return {"deleted": await in_worker(purge)}

    async def _configure_network(self, value: dict, _ctx) -> dict:
        """Per-source network routing override (global / direct / custom proxy with optional secret password)."""
        source_id = str(value.get("source") or "").strip()
        if not source_id:
            raise MarketError("invalid_input", t("Give a source id"))
        updated = await self.market.configure_source_network(source_id, value)
        return {"changed": True, "network": updated}

    async def _configure(self, value: dict, _ctx) -> dict:
        """Settings typed in the panel, keys included (the user's own hand; AI cannot set keys)."""
        source_id = value["source"]
        settings = value["settings"]
        entry = self.market.registry.entry(source_id)
        declared = {item["name"]: item for item in entry.descriptor.get("settings") or []}
        sets_secret = any(
            declared.get(name, {}).get("secret") and item is not None and (not isinstance(item, str) or item.strip())
            for name, item in settings.items()
        )
        verify_paid = sets_secret and entry.descriptor["credentials"] == "required" and self.market.registry.enabled(source_id)
        await self.market.admin.configure(source_id, settings, allow_secrets=True, defer_switch=verify_paid)
        if verify_paid and entry.source.key_configured:
            test_result = await self.market.admin.test(source_id)
            if test_result["unreachable"] is None and not test_result["failed"]:
                if entry.source.supports("catalog"):
                    self.market.instruments.start_loading()
                if hasattr(entry.source, "code_history"):
                    self.market.track_task(asyncio.ensure_future(self.market.load_code_history(force=True)))
                self.market.admin.start_switch()
            return {"changed": True, "test": test_result}
        return {"changed": True}

    # ── jobs, disk, folders ─────────────────────────────────────────────────

    async def _jobs(self, _value: dict, workspace_id) -> dict:
        return {"jobs": [self.market.jobs.summary(record) for record in self.market.jobs.list(workspace_id)[:50]]}

    async def _cancel(self, value: dict, workspace_id) -> dict:
        return await self.market.jobs.control("cancel", value["jobId"], workspace_id)

    async def _resume(self, value: dict, workspace_id) -> dict:
        return await self.market.jobs.control("resume", value["jobId"], workspace_id)

    async def _retry_failed(self, value: dict, workspace_id) -> dict:
        return await self.market.jobs.control("retry_failed", value["jobId"], workspace_id)

    async def _disk(self, value: dict, ctx) -> dict:
        folder = await self.market.folder(value.get("folder"), ctx) if value.get("folder") else self.market.root
        target = folder
        while not target.exists() and target.parent != target:
            target = target.parent
        usage = await in_worker(shutil.disk_usage, target)
        return {"drive": target.anchor or str(target), "free": usage.free, "folder": str(folder)}

    async def _folder(self, value: dict, ctx) -> dict:
        return {"folder": str(await self.market.folder(value.get("folder"), ctx))}

    async def _scan(self, value: dict, workspace_id) -> dict:
        folder = await self.market.folder(value.get("folder"), workspace_id)
        return await self.market.write_data.scan_folder(folder, value.get("spec") or {})

    async def _rebuild_merged(self, _value: dict, _ctx) -> dict:
        """Rebuild yearly merged daily Parquet files, factors.parquet, and financials.parquet from local series."""
        return await in_worker(self.market.merged.rebuild)

    async def _import(self, value: dict, workspace_id) -> dict:
        folder = await self.market.folder(value.get("folder"), workspace_id)
        return await self.market.write_data.import_folder(folder, value.get("spec") or {})

    # ── board views (Markets, Screener presets, Events, Detail) ──────────────

    async def _board_overview(self, value: dict, workspace_id) -> dict:
        return await self.market.board.overview(value, workspace_id)

    async def _board_sectors(self, value: dict, _ctx) -> dict:
        return await self.market.board.sectors(value)

    async def _board_lhb(self, value: dict, _ctx) -> dict:
        return await self.market.board.lhb(value)

    async def _board_global(self, value: dict, workspace_id) -> dict:
        return await self.market.board.global_view(workspace_id, value)

    async def _board_detail(self, value: dict, _ctx) -> dict:
        return await self.market.board.instrument_detail(value)

    async def _board_events(self, value: dict, workspace_id) -> dict:
        return await self.market.board.events_view(value, workspace_id)

    async def _board_presets(self, _value: dict, _ctx) -> dict:
        return {"presets": self.market.screener.presets()}

    async def _board_set_benchmarks(self, value: dict, workspace_id) -> dict:
        market_name = str(value.get("market") or "a-shares")
        items = list(value.get("items") or [])
        saved = await in_worker(self.market.board.set_benchmarks, market_name, items, workspace_id)
        return {"benchmarks": saved}

    async def _board_set_global(self, value: dict, workspace_id) -> dict:
        groups = list(value.get("groups") or [])
        saved = await in_worker(self.market.board.set_global_groups, groups, workspace_id)
        return {"groups": saved}

    async def _board_set_provider(self, value: dict, _ctx) -> dict:
        provider = str(value.get("provider") or "").strip()
        enabled = bool(value.get("enabled", True))
        if not provider:
            raise MarketError("invalid_input", t("Give a provider id"))
        await in_worker(self.market.intel.store.set_provider_enabled, provider, enabled)
        return {"provider": provider, "enabled": enabled}

    async def _board_list_rows(self, value: dict, workspace_id) -> dict:
        return await self.market.board.list_rows(value, workspace_id)

    async def _board_watchlist_metrics(self, value: dict, workspace_id) -> dict:
        return await self.market.board.watchlist_metrics(value, workspace_id)


def _dedup_display_coverage(rows: list[dict]) -> list[dict]:
    """Deduplicate coverage rows that render identically in the Sources 'Gives' table (e.g. spot & swap trades)."""
    seen: set[tuple] = set()
    out: list[dict] = []
    for row in rows:
        scope = row.get("scope") or {}
        periods = row.get("periods") or []
        key = (
            tuple(scope.get("markets") or ()),
            tuple(scope.get("venues") or ()),
            row.get("kind"),
            tuple(p.get("timeframe") for p in periods),
            periods[0].get("depth") if periods else None,
            row.get("historyRole"),
            row.get("live"),
            tuple(row.get("priceBases") or ()),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out
