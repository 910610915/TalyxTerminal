"""Market Intel, Economic Calendar, Corporate Filings, and Flash News (``intel.sqlite``).

Orchestrates background refreshes, earnings/financials synthesis, and public
``market.read_events`` / ``market.read_event_body`` actions by delegating to cohesive
submodules under ``intel_providers/``. SQLite persistence lives in ``intel_storage.py``;
all symbols previously exported from this module remain re-exported for compatibility.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from talyx_sdk.i18n import language as active_language

from . import intel_providers as _providers
from .common import MarketError
from .intel_parsers import (
    _CCY_TO_COUNTRY,
    _CENTRAL_BANK_RE,
    _CN_BRACKET_TITLE_RE,
    _CN_COUNTRY_NAME_MAP,
    _CN_FINANCE_KEEP_RE,
    _CN_NOISE_RE,
    _CRYPTO_TOKEN_RE,
    _EGRESS_SOURCE_MAP,
    _EMPTY_STAT_VALUES,
    _HOLIDAY_RE,
    _HTML_TAG_RE,
    _MAJOR_MACRO_FE_RE,
    _NON_MACRO_EVENT_RE,
    _NY,
    _SEC_ACCESSION_RE,
    _SHANGHAI,
    _STRIP_TITLE_RE,
    _WSCN_COUNTRY_MAP,
    BINANCE_ANN_URL,
    BYBIT_ANN_URL,
    CRYPTO_RSS_PROVIDERS,
    DEDUP_SIMILARITY_THRESHOLD,
    DEDUP_WINDOW_NS,
    DEFAULT_BODY_CACHE_MAX_BYTES,
    DEFAULT_RSS_URLS,
    EASTMONEY_FILINGS_URL,
    EASTMONEY_LIVE_URL,
    EASTMONEY_NOTICE_DETAIL_URL,
    FLASH_PROVIDERS,
    FOREXFACTORY_URL,
    HKEX_SEARCH_URL,
    HKEX_STOCK_LIST_URL,
    NASDAQ_EARNINGS_URL,
    NASDAQ_HEADERS,
    OKX_ANN_URL,
    PROVIDER_DISPLAY_NAMES,
    SEC_CURRENT_ATOM_URL,
    SEC_HEADERS,
    SEC_SUBMISSIONS_URL,
    SEC_TICKERS_URL,
    SINA_LIVE_URL,
    UNLINKED_RETENTION_DAYS,
    WSCN_CALENDAR_URL,
    WSCN_LIVES_URL,
    YAHOO_SYMBOL_RSS_URL,
    _ArticleExtractor,
    _clean_stat,
    _extract_eastmoney_art_code,
    _extract_sec_accession,
    _is_binary_or_pdf,
    _normalize_region,
    _parse_iso_or_rfc_dt,
    _parse_market_cap_usd,
    _parse_shanghai_dt,
    _split_cn_flash,
    _stable_id,
    clean_news_text,
    egress_source_id,
    extract_article_text,
    extract_mainstream_coin,
    is_cn_non_financial_noise,
    is_nav_or_junk_text,
    is_non_macro_calendar_event,
    match_exchange_announcement_coin,
    normalize_title,
    parse_crypto_exchange_announcements,
    parse_eastmoney_filings,
    parse_eastmoney_financial_summary,
    parse_eastmoney_live_news,
    parse_forexfactory_calendar,
    parse_hkex_filings,
    parse_hkex_stock_map,
    parse_nasdaq_earnings,
    parse_rss_feed,
    parse_sec_submissions,
    parse_sina_live_news,
    parse_wscn_calendar,
    parse_wscn_lives,
    provider_display_name,
    resolve_sec_index_document_url,
    title_similarity,
    title_trigrams,
)
from .intel_providers import (
    _EPS_PRIORITY,
    _NET_INCOME_PRIORITY,
    _NET_INCOME_YOY_EXACT,
    _REVENUE_PRIORITY,
    _REVENUE_YOY_EXACT,
    MAX_EVENT_BODY_BYTES,
    _is_sec_gov_url,
    _normalize_metric_key,
)
from .intel_storage import IntelStore
from .network import localize_error

logger = logging.getLogger(__name__)


class IntelService:
    """High-level Intel & Events service exposed via ``market.read_events`` / ``market.read_event_body``."""

    def __init__(self, market):
        self.market = market
        self._last_errors: dict[str, str] = {}
        self._last_error_objs: dict[str, tuple[str, BaseException]] = {}
        self.store = IntelStore(market.root / "intel.sqlite", on_provider_toggle=self._on_provider_toggle)
        self.nasdaq_earnings_url = NASDAQ_EARNINGS_URL
        self.wscn_lives_url = WSCN_LIVES_URL
        self.wscn_calendar_url = WSCN_CALENDAR_URL
        self.forexfactory_url = FOREXFACTORY_URL
        self.hkex_stock_list_url = HKEX_STOCK_LIST_URL
        self.hkex_search_url = HKEX_SEARCH_URL
        self.eastmoney_live_url = EASTMONEY_LIVE_URL
        self.sina_live_url = SINA_LIVE_URL
        self.eastmoney_filings_url = EASTMONEY_FILINGS_URL
        self.eastmoney_notice_detail_url = EASTMONEY_NOTICE_DETAIL_URL
        self.sec_tickers_url = SEC_TICKERS_URL
        self.sec_submissions_url = SEC_SUBMISSIONS_URL
        self.sec_current_atom_url = SEC_CURRENT_ATOM_URL
        self.binance_ann_url = BINANCE_ANN_URL
        self.okx_ann_url = OKX_ANN_URL
        self.bybit_ann_url = BYBIT_ANN_URL
        self.yahoo_symbol_rss_url = YAHOO_SYMBOL_RSS_URL
        self.rss_urls: dict[str, str] = dict(DEFAULT_RSS_URLS)
        self.public_body_only: bool = True
        self.max_body_bytes: int = MAX_EVENT_BODY_BYTES
        self._hkex_stock_map: dict[str, str] = {}
        self._sec_cik_map: dict[str, str] = {}
        self._refreshed_at: dict[str, float] = {}
        self._refresh_tasks: dict[str, asyncio.Task] = {}
        self._wscn_backfilled_spans: list[tuple[int, int]] = []

    def close(self) -> None:
        for task in list(self._refresh_tasks.values()):
            task.cancel()
        self._refresh_tasks.clear()
        self.store.close()

    @staticmethod
    def calendar_providers(ui_language: str | None = None, *, include_earnings: bool = True) -> list[str]:
        return _providers.calendar.calendar_providers(ui_language, include_earnings=include_earnings)

    @staticmethod
    def excluded_calendar_providers(ui_language: str | None = None) -> list[str]:
        return _providers.calendar.excluded_calendar_providers(ui_language)

    def _clear_provider_errors(self, provider: str) -> None:
        pid = (provider or "").strip()
        if not pid:
            return
        prefixes = (pid, f"rss:{pid}", f"{pid}_lives", f"{pid}_calendar", f"{pid}:")
        for key in list(self._last_errors):
            if key == pid or key.startswith(prefixes):
                self._last_errors.pop(key, None)
                self._last_error_objs.pop(key, None)
        for key in list(self._last_error_objs):
            if key == pid or key.startswith(prefixes):
                self._last_error_objs.pop(key, None)

    def _on_provider_toggle(self, provider: str, enabled: bool) -> None:
        if not enabled:
            self._clear_provider_errors(provider)

    def set_provider_enabled(self, provider: str, enabled: bool) -> None:
        self.store.set_provider_enabled(provider, enabled)

    def errors(self, ui_language: str | None = None) -> dict[str, str]:
        """Return only errors belonging to currently enabled/active providers (never disabled or yahoo_news)."""
        lang = ui_language or active_language()
        is_zh = lang.lower().startswith("zh")
        switches = self.store.provider_switches(lang)
        enabled_flash = {s["id"] for s in switches if s["enabled"]}
        all_flash = {p["id"] for p in FLASH_PROVIDERS}
        inactive_cal = "forexfactory" if is_zh else "wscn_calendar"
        visible: dict[str, str] = {}
        for key, msg in list(self._last_errors.items()):
            if not msg:
                continue
            if "yahoo_news" in key or "prnewswire" in key:
                self._last_errors.pop(key, None)
                self._last_error_objs.pop(key, None)
                continue
            if key == inactive_cal:
                continue
            if key.startswith("rss:"):
                if key.split(":", 1)[1] not in enabled_flash:
                    continue
            elif key == "wscn_lives" and "wscn" not in enabled_flash:
                continue
            elif key in all_flash and key not in enabled_flash:
                continue
            stored = self._last_error_objs.get(key)
            visible[key] = localize_error(stored[1], ui_language=lang) if (stored is not None and stored[0] == msg) else msg
        return visible

    def _can_refresh(self, url: str) -> bool:
        if self.market.ctx is not None:
            return True
        return url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))

    def _is_stale(self, key: str, ttl_seconds: float) -> bool:
        last = self._refreshed_at.get(key)
        return last is None or (time.monotonic() - last) >= ttl_seconds

    def _wscn_span_covered(self, start_s: int, end_s: int) -> bool:
        return any(a <= start_s and end_s <= b for a, b in self._wscn_backfilled_spans)

    def _record_wscn_span(self, start_s: int, end_s: int) -> None:
        spans = sorted([*self._wscn_backfilled_spans, (start_s, end_s)])
        merged: list[tuple[int, int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        self._wscn_backfilled_spans = merged

    def _resolve_codes_batch(self, market_code: str, symbols: list[str]) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for sym in dict.fromkeys(s for s in symbols if s):
            iid = self.market.identity.find_code(market_code, sym)
            if iid:
                resolved[sym] = iid
        return resolved

    async def _run_refresh(
        self, key: str, ttl_seconds: float, coro_factory, *, wait: bool = False, force: bool = False
    ) -> bool:
        if not force and not self._is_stale(key, ttl_seconds):
            return False
        existing = self._refresh_tasks.get(key)
        if existing is not None and not existing.done():
            if wait:
                await asyncio.gather(existing, return_exceptions=True)
            return True

        async def _runner() -> None:
            try:
                await coro_factory()
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                msg = localize_error(exc)
                self._last_errors[key] = msg
                self._last_error_objs[key] = (msg, exc)
                logger.debug("Intel refresh %s failed (TTL NOT locked): %s", key, exc)
            else:
                self._refreshed_at[key] = time.monotonic()
                self._last_errors.pop(key, None)
                self._last_error_objs.pop(key, None)
            finally:
                if self._refresh_tasks.get(key) is asyncio.current_task():
                    self._refresh_tasks.pop(key, None)

        task = asyncio.create_task(_runner())
        self._refresh_tasks[key] = task
        self.market.track_task(task)
        if wait:
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def refresh_calendar_if_stale(self, *, ui_language: str | None = None, ttl_seconds: float = 900.0, wait: bool = False, force: bool = False) -> bool:
        return await _providers.calendar.refresh_calendar_if_stale(self, ui_language=ui_language, ttl_seconds=ttl_seconds, wait=wait, force=force)

    async def refresh_flashes_if_stale(self, ui_language: str = "en", *, ttl_seconds: float = 45.0, wait: bool = False, force: bool = False) -> bool:
        return await _providers.news.refresh_flashes_if_stale(self, ui_language, ttl_seconds=ttl_seconds, wait=wait, force=force)

    async def refresh_announcements_if_stale(self, records: list[dict[str, Any]] | None = None, *, watchlist_only: bool = False, ttl_seconds: float = 120.0, wait: bool = False, force: bool = False) -> bool:
        return await _providers.filings.refresh_announcements_if_stale(self, records, watchlist_only=watchlist_only, ttl_seconds=ttl_seconds, wait=wait, force=force)

    async def refresh_instrument_filings_if_stale(self, record: dict[str, Any], *, ttl_seconds: float = 900.0, wait: bool = False, force: bool = False) -> bool:
        return await _providers.filings.refresh_instrument_filings_if_stale(self, record, ttl_seconds=ttl_seconds, wait=wait, force=force)

    def venue_catalog_tokens(self, venue: str) -> dict[str, tuple[str, str]]:
        return _providers.crypto_macro.venue_catalog_tokens(self.market, venue)

    async def fetch_nasdaq_earnings(self, report_date: str) -> list[dict[str, Any]]:
        return await _providers.calendar.fetch_nasdaq_earnings(self, report_date)

    async def fetch_forexfactory(self) -> list[dict[str, Any]]:
        return await _providers.calendar.fetch_forexfactory(self)

    async def fetch_wscn_calendar(self, start_ts: int | None = None, end_ts: int | None = None) -> list[dict[str, Any]]:
        return await _providers.calendar.fetch_wscn_calendar(self, start_ts, end_ts)

    async def fetch_wscn_lives(self, limit: int = 40) -> list[dict[str, Any]]:
        return await _providers.news.fetch_wscn_lives(self, limit)

    async def fetch_eastmoney_live(self, limit: int = 40) -> list[dict[str, Any]]:
        return await _providers.news.fetch_eastmoney_live(self, limit)

    async def fetch_sina_live(self, limit: int = 40) -> list[dict[str, Any]]:
        return await _providers.news.fetch_sina_live(self, limit)

    async def fetch_eastmoney_filings(self, stock_code: str | None = None, page_size: int = 25) -> list[dict[str, Any]]:
        return await _providers.filings.fetch_eastmoney_filings(self, stock_code, page_size)

    async def fetch_sec_filings(self, symbol: str, instrument_id: str | None = None) -> list[dict[str, Any]]:
        return await _providers.filings.fetch_sec_filings(self, symbol, instrument_id)

    async def fetch_sec_rolling(self, count: int = 30) -> list[dict[str, Any]]:
        return await _providers.filings.fetch_sec_rolling(self, count)

    async def fetch_yahoo_symbol_news(self, symbol: str, instrument_id: str | None = None, *, coin: str | None = None) -> list[dict[str, Any]]:
        return await _providers.news.fetch_yahoo_symbol_news(self, symbol, instrument_id, coin=coin)

    async def fetch_crypto_announcements(self, venues: list[str] | None = None) -> list[dict[str, Any]]:
        return await _providers.crypto_macro.fetch_crypto_announcements(self, venues)

    async def fetch_rss(self, url: str, provider: str) -> list[dict[str, Any]]:
        return await _providers.news.fetch_rss(self, url, provider)

    async def fetch_hkex_filings(self, stock_code: str | None = None) -> list[dict[str, Any]]:
        return await _providers.filings.fetch_hkex_filings(self, stock_code)

    @staticmethod
    def _macro_countries_for_records(records: list[dict[str, Any]]) -> set[str] | None:
        return _providers.crypto_macro.macro_countries_for_records(records)

    @staticmethod
    def _event_matches_countries(ev: dict[str, Any], allowed_countries: set[str] | None) -> bool:
        return _providers.crypto_macro.event_matches_countries(ev, allowed_countries)

    async def read_events(self, request: dict[str, Any], workspace_id: str | None = None) -> dict[str, Any]:
        return await _providers.events.read_events(self, request, workspace_id)

    def _financial_periods_pit(self, instrument_id: str, as_of_ns: int) -> list[dict[str, Any]]:
        return _providers.earnings.financial_periods_pit(self.market, instrument_id, as_of_ns)

    @staticmethod
    def _match_financial_period(periods: list[dict[str, Any]], event_ns: int) -> dict[str, Any] | None:
        return _providers.earnings.match_financial_period(periods, event_ns)

    @staticmethod
    def _apply_financials_to_details(details: dict[str, Any], period: dict[str, Any] | None, fallback_ccy: str | None) -> None:
        _providers.earnings.apply_financials_to_details(details, period, fallback_ccy)

    def _enrich_and_synthesize_earnings(self, target_records: list[dict[str, Any]], items: list[dict[str, Any]], start_ns: int | None, end_ns: int | None, as_of_ns: int) -> None:
        _providers.earnings.enrich_and_synthesize_earnings(self, target_records, items, start_ns, end_ns, as_of_ns)

    @staticmethod
    def _format_public_event(ev: dict[str, Any], *, ui_language: str | None = None) -> dict[str, Any]:
        return _providers.events.format_public_event(ev, ui_language=ui_language)

    async def _fetch_eastmoney_notice_body(self, art_code: str) -> tuple[str | None, str, str | None]:
        return await _providers.http.fetch_eastmoney_notice_body(self, art_code)

    async def read_event_body(self, event_id: str) -> dict[str, Any]:
        return await _providers.http.read_event_body(self, event_id)


__all__ = [
    "BINANCE_ANN_URL", "BYBIT_ANN_URL", "CRYPTO_RSS_PROVIDERS", "DEDUP_SIMILARITY_THRESHOLD", "DEDUP_WINDOW_NS",
    "DEFAULT_BODY_CACHE_MAX_BYTES", "DEFAULT_RSS_URLS", "EASTMONEY_FILINGS_URL", "EASTMONEY_LIVE_URL",
    "EASTMONEY_NOTICE_DETAIL_URL", "FLASH_PROVIDERS", "FOREXFACTORY_URL", "HKEX_SEARCH_URL", "HKEX_STOCK_LIST_URL",
    "MAX_EVENT_BODY_BYTES", "NASDAQ_EARNINGS_URL", "NASDAQ_HEADERS", "OKX_ANN_URL", "PROVIDER_DISPLAY_NAMES",
    "SEC_CURRENT_ATOM_URL", "SEC_HEADERS", "SEC_SUBMISSIONS_URL", "SEC_TICKERS_URL", "SINA_LIVE_URL",
    "UNLINKED_RETENTION_DAYS", "WSCN_CALENDAR_URL", "WSCN_LIVES_URL", "YAHOO_SYMBOL_RSS_URL", "IntelService",
    "IntelStore", "_ArticleExtractor", "_CCY_TO_COUNTRY", "_CENTRAL_BANK_RE", "_CN_BRACKET_TITLE_RE",
    "_CN_COUNTRY_NAME_MAP", "_CN_FINANCE_KEEP_RE", "_CN_NOISE_RE", "_CRYPTO_TOKEN_RE", "_EGRESS_SOURCE_MAP",
    "_EMPTY_STAT_VALUES", "_EPS_PRIORITY", "_HOLIDAY_RE", "_HTML_TAG_RE", "_MAJOR_MACRO_FE_RE",
    "_NET_INCOME_PRIORITY", "_NET_INCOME_YOY_EXACT", "_NON_MACRO_EVENT_RE", "_NY", "_REVENUE_PRIORITY",
    "_REVENUE_YOY_EXACT", "_SEC_ACCESSION_RE", "_SHANGHAI", "_STRIP_TITLE_RE", "_WSCN_COUNTRY_MAP", "_clean_stat",
    "_extract_eastmoney_art_code", "_extract_sec_accession", "_is_binary_or_pdf", "_is_sec_gov_url",
    "_normalize_metric_key", "_normalize_region", "_parse_iso_or_rfc_dt", "_parse_market_cap_usd",
    "_parse_shanghai_dt", "_split_cn_flash", "_stable_id", "clean_news_text", "egress_source_id",
    "extract_article_text", "extract_mainstream_coin", "is_cn_non_financial_noise", "is_nav_or_junk_text",
    "is_non_macro_calendar_event", "match_exchange_announcement_coin", "normalize_title",
    "parse_crypto_exchange_announcements", "parse_eastmoney_filings", "parse_eastmoney_financial_summary",
    "parse_eastmoney_live_news", "parse_forexfactory_calendar", "parse_hkex_filings", "parse_hkex_stock_map",
    "parse_nasdaq_earnings", "parse_rss_feed", "parse_sec_submissions", "parse_sina_live_news",
    "parse_wscn_calendar", "parse_wscn_lives", "provider_display_name", "resolve_sec_index_document_url",
    "title_similarity", "title_trigrams",
]
