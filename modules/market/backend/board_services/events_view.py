"""Events view service bridging Intel calendar, news flashes, filings, and global watchlist filtering."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from talyx_sdk.errors import ContractError

from ..common import DAY_NS, MarketError, iso_of_ns, now_ns
from ..intel import FLASH_PROVIDERS, provider_display_name
from ..intel_providers.filings import is_sec_noise_form
from ..network import UI_LANGUAGE
from ..public_identity import instant
from ..routing import in_worker

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_english_filing_noise(ev: dict[str, Any], *, is_zh: bool, only_watchlists: bool) -> bool:
    provider = str(ev.get("provider") or "")
    meta = ev.get("meta") or {}
    if provider == "sec_edgar":
        form = meta.get("form") or meta.get("filingType")
        if is_sec_noise_form(form):
            return True
    if not is_zh and not only_watchlists:
        if provider == "eastmoney_filings":
            return True
        if provider == "hkexnews" and _CJK_RE.search(str(ev.get("title") or "")):
            return True
        if str(ev.get("country") or "").upper() in ("CN", "HK") and _CJK_RE.search(str(ev.get("title") or "")):
            return True
    return False


class EventsBoardService:
    """Explicit service for Market Board ``events_view()``."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def events_view(self, value: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        _ = workspace_id
        b = self.board
        ui_lang = str(value.get("language") or "en")
        only_watchlists = bool(value.get("onlyWatchlists", False))
        watchlist_id = str(value.get("watchlistId") or "").strip() or None
        kind_filter = value.get("kind")
        force = bool(value.get("force", False))

        wl_recs, wl_ids, wl_coins, wl_syms = await in_worker(self._watchlist_scope, only_watchlists, watchlist_id)
        has_cal, has_news, has_filings = await in_worker(self._existing_intel_flags, ui_lang)

        intel = b.market.intel
        lang_tok = UI_LANGUAGE.set(ui_lang)
        try:
            await asyncio.gather(
                b._await_bounded(
                    asyncio.create_task(intel.refresh_calendar_if_stale(ui_language=ui_lang, wait=(not has_cal or force), force=force)),
                    7.5 if (not has_cal or force) else 4.5,
                ),
                b._await_bounded(
                    asyncio.create_task(intel.refresh_flashes_if_stale(ui_lang, wait=(not has_news or force), force=force)),
                    4.5,
                ),
                b._await_bounded(
                    asyncio.create_task(
                        intel.refresh_announcements_if_stale(
                            wl_recs if only_watchlists else None,
                            watchlist_only=only_watchlists,
                            wait=(not has_filings or force),
                            force=force,
                        )
                    ),
                    4.5,
                ),
                return_exceptions=True,
            )
        finally:
            UI_LANGUAGE.reset(lang_tok)

        now = now_ns()
        cal_start_ns, cal_end_ns = self._resolve_window(value, now)
        syncing_calendar, syncing_stream = self._sync_flags(intel, ui_lang)
        return await in_worker(
            self._build_events_payload,
            ui_lang, only_watchlists, kind_filter, wl_ids, wl_coins, wl_syms,
            cal_start_ns, cal_end_ns, now, syncing_calendar, syncing_stream,
        )

    def _watchlist_scope(
        self, only_watchlists: bool, watchlist_id: str | None = None
    ) -> tuple[list[dict[str, Any]], list[str] | None, list[str] | None, set[str]]:
        if not only_watchlists:
            return [], None, None, set()
        if watchlist_id:
            try:
                target_lists = [self.board.market.watchlists.get(watchlist_id)]
            except (MarketError, ContractError):
                target_lists = []
        else:
            target_lists = self.board.market.watchlists.all()
        recs: list[dict[str, Any]] = []
        ids: set[str] = set()
        coins: set[str] = set()
        syms: set[str] = set()
        for wl in target_lists:
            for sec in wl.get("sections") or []:
                for m in sec.get("members") or []:
                    inst = m["instrument"]
                    iid = inst["instrumentId"]
                    if iid not in ids:
                        ids.add(iid)
                        recs.append(inst)
                    if inst.get("symbol"):
                        syms.add(str(inst["symbol"]).upper())
                    if inst.get("base"):
                        coins.add(str(inst["base"]).upper())
        return recs, sorted(ids), sorted(coins), syms

    def _existing_intel_flags(self, ui_lang: str) -> tuple[bool, bool, bool]:
        intel = self.board.market.intel
        st = intel.store
        now_check = now_ns()
        has_macro_cal = bool(
            st.query(
                kinds=["macro", "central_bank"],
                providers=intel.calendar_providers(ui_lang),
                start_ns=now_check - DAY_NS,
                end_ns=now_check + 5 * DAY_NS,
                limit=1,
            )
        )
        return has_macro_cal, bool(st.query(kinds=["news"], limit=1)), bool(st.query(kinds=["filing"], limit=1))

    @staticmethod
    def _resolve_window(value: dict[str, Any], now: int) -> tuple[int, int]:
        if value.get("startNs") is not None and value.get("endNs") is not None:
            return int(value["startNs"]), int(value["endNs"])
        if value.get("start") and value.get("end"):
            return (
                instant(str(value["start"]), "24_7") or (now - DAY_NS),
                instant(str(value["end"]), "24_7", inclusive_end=True) or (now + 5 * DAY_NS),
            )
        return now - DAY_NS, now + 5 * DAY_NS

    @staticmethod
    def _sync_flags(intel: Any, ui_lang: str) -> tuple[bool, bool]:
        primary_cal_task = "wscn_calendar" if ui_lang.lower().startswith("zh") else "forexfactory"
        tasks_snapshot = list(intel._refresh_tasks.items())
        syncing_calendar = any(
            not tsk.done() and (k == primary_cal_task or k.startswith("nasdaq_earnings:"))
            for k, tsk in tasks_snapshot
        )
        syncing_stream = any(
            not tsk.done()
            and (
                k in ("wscn_lives", "eastmoney_live", "sina_live")
                or k.startswith(("rss:", "em_filing:", "hkex:", "sec:", "crypto_ann:"))
            )
            for k, tsk in tasks_snapshot
        )
        return syncing_calendar, syncing_stream

    def _build_events_payload(
        self,
        ui_lang: str,
        only_watchlists: bool,
        kind_filter: Any,
        wl_ids: list[str] | None,
        wl_coins: list[str] | None,
        wl_syms: set[str],
        cal_start_ns: int,
        cal_end_ns: int,
        now: int,
        syncing_calendar: bool,
        syncing_stream: bool,
    ) -> dict[str, Any]:
        intel = self.board.market.intel
        is_zh = ui_lang.lower().startswith("zh")
        switches = intel.store.provider_switches(ui_lang)
        enabled_news_providers = [s["id"] for s in switches if s["enabled"]]
        cal_events = intel.store.query(
            kinds=["macro", "central_bank", "earnings"],
            start_ns=cal_start_ns, end_ns=cal_end_ns,
            providers=intel.calendar_providers(ui_lang), limit=800,
        )
        if only_watchlists:
            cal_events = self._filter_watchlist_calendar(cal_events, set(wl_ids or []), wl_syms, kind_filter)
        cal_events.sort(key=lambda x: x["timeNs"])
        for ev in cal_events:
            if ev.get("provider"):
                ev["providerName"] = provider_display_name(str(ev["provider"]), ui_lang)

        exclude_filing_provs = ["eastmoney_filings"] if (not is_zh and not only_watchlists) else None
        if only_watchlists and not wl_ids and not wl_coins:
            stream_filings: list[dict[str, Any]] = []
            stream_news: list[dict[str, Any]] = []
        else:
            raw_filings = intel.store.query(
                kinds=["filing"],
                instrument_ids=wl_ids if only_watchlists else None,
                coins=wl_coins if only_watchlists else None,
                exclude_providers=exclude_filing_provs,
                limit=200,
            )
            stream_filings = [
                ev for ev in raw_filings
                if not _is_english_filing_noise(ev, is_zh=is_zh, only_watchlists=only_watchlists)
            ][:150]
            stream_news = intel.store.query(
                kinds=["news"],
                instrument_ids=wl_ids if only_watchlists else None,
                coins=wl_coins if only_watchlists else None,
                providers=enabled_news_providers,
                limit=250,
            )
        stream = sorted([*stream_filings, *stream_news], key=lambda x: x["timeNs"], reverse=True)[:300]
        for ev in stream:
            if ev.get("provider"):
                ev["providerName"] = provider_display_name(str(ev["provider"]), ui_lang)

        watchlists = [
            {
                "id": wl["id"],
                "name": wl["name"],
                "count": sum(len(sec.get("members") or ()) for sec in wl.get("sections") or ()),
            }
            for wl in self.board.market.watchlists.all()
        ]

        return {
            "now": iso_of_ns(now), "refreshedAt": iso_of_ns(now),
            "syncingCalendar": syncing_calendar, "syncingStream": syncing_stream,
            "calendar": cal_events, "stream": stream,
            "providers": switches, "allProviders": FLASH_PROVIDERS,
            "watchlists": watchlists,
            "errors": intel.errors(ui_language=ui_lang),
        }

    @staticmethod
    def _filter_watchlist_calendar(
        cal_events: list[dict[str, Any]], wl_id_set: set[str], wl_syms: set[str], kind_filter: Any
    ) -> list[dict[str, Any]]:
        filtered: list[dict[str, Any]] = []
        for ev in cal_events:
            if ev["kind"] == "earnings":
                ev_ids: set[str] = set()
                if ev.get("instrumentId"):
                    ev_ids.add(str(ev["instrumentId"]))
                for eid in ev.get("instrumentIds") or ():
                    if eid:
                        ev_ids.add(str(eid))
                ev_sym = str(ev.get("symbol") or (ev.get("meta") or {}).get("symbol") or "").upper()
                if (ev_ids & wl_id_set) or (ev_sym and ev_sym in wl_syms):
                    filtered.append(ev)
            elif kind_filter != "E":
                filtered.append(ev)
        return filtered
