"""Market Board facade composing explicit board services (equities, crypto, global/detail/events,
watchlists/screener live) on top of a unified ``SingleflightCache``, without mixin inheritance.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .board_services import (
    BoardOverviewService,
    BoardPreferencesService,
    BoardTransportService,
    CnEquitiesService,
    CnFlowService,
    CryptoBoardService,
    EventsBoardService,
    GlobalBoardService,
    HkEquitiesService,
    InstrumentDetailService,
    ScreenerLiveService,
    SingleflightCache,
    TwEquitiesService,
    UsEquitiesService,
    WatchlistEnrichmentService,
    WatchlistMetricsService,
    _BoundedDict,
)
from .board_services.common import (
    _build_map_groups,
    _to_yahoo_symbol,
    annualized_volatility_pct,
    complete_industry_name,
    compute_adjusted_metrics,
    compute_breadth_buckets,
    filter_liquid_hk_movers,
    filter_liquid_tw_movers,
    filter_liquid_us_movers,
    is_market_closed,
    is_non_theme_concept,
    market_is_open,
    shanghai_trade_dates,
    x_val,
)
from .board_services.constants import (
    _SHANGHAI,
    DEFAULT_BENCHMARKS,
    DEFAULT_GLOBAL_GROUPS,
    EASTMONEY_CLIST_URL,
    EASTMONEY_FIN_SUMMARY_URL,
    EASTMONEY_POOL_URLS,
    KNOWN_BENCHMARK_NAMES,
    NON_THEME_CONCEPTS,
    TENCENT_MINUTE_URL,
    TENCENT_QUOTE_URL,
    YAHOO_CHART_URL,
    YAHOO_SPARK_URL,
)
from .board_services.crypto_rules import (
    build_crypto_map_groups,
    clean_crypto_rows,
    crypto_sector_for,
    is_excluded_crypto_base,
)
from .board_services.equities_cn_flow import _dedupe_lhb_rows
from .board_services.parsers import (
    parse_eastmoney_boards,
    parse_eastmoney_hk_list,
    parse_eastmoney_lhb_seats,
    parse_eastmoney_limit_pool,
    parse_eastmoney_margin_history,
    parse_eastmoney_stock_clist,
    parse_yahoo_spark,
)
from .sources.eastmoney import DATACENTER_URL as EM_DATACENTER_URL
from .sources.precious import SWISSQUOTE_URL

__all__ = [
    "BoardService",
    "DEFAULT_BENCHMARKS",
    "DEFAULT_GLOBAL_GROUPS",
    "EASTMONEY_CLIST_URL",
    "EASTMONEY_FIN_SUMMARY_URL",
    "EASTMONEY_POOL_URLS",
    "KNOWN_BENCHMARK_NAMES",
    "NON_THEME_CONCEPTS",
    "SingleflightCache",
    "TENCENT_MINUTE_URL",
    "TENCENT_QUOTE_URL",
    "YAHOO_CHART_URL",
    "YAHOO_SPARK_URL",
    "_SHANGHAI",
    "_build_map_groups",
    "_dedupe_lhb_rows",
    "_to_yahoo_symbol",
    "annualized_volatility_pct",
    "build_crypto_map_groups",
    "clean_crypto_rows",
    "complete_industry_name",
    "compute_adjusted_metrics",
    "compute_breadth_buckets",
    "crypto_sector_for",
    "filter_liquid_hk_movers",
    "filter_liquid_tw_movers",
    "filter_liquid_us_movers",
    "is_excluded_crypto_base",
    "is_non_theme_concept",
    "parse_eastmoney_boards",
    "parse_eastmoney_hk_list",
    "parse_eastmoney_lhb_seats",
    "parse_eastmoney_limit_pool",
    "parse_eastmoney_margin_history",
    "parse_eastmoney_stock_clist",
    "parse_yahoo_spark",
    "shanghai_trade_dates",
    "x_val",
]

# Explicit service delegation map for internal/helper board operations (keeps BoardService clean & non-shadowing).
_SERVICE_DELEGATES: dict[str, str] = {
    "_can_refresh": "_transport",
    "_source_enabled": "_transport",
    "_dc_json": "_transport",
    "_fetch_yahoo_spark": "_transport",
    "_fetch_tencent_batch": "_transport",
    "_fetch_tencent_minute": "_transport",
    "_fetch_tencent_minute_batch": "_transport",
    "_local_summary": "_transport",
    "_market_instruments": "_transport",
    "load_cn_boards": "_cn",
    "load_cn_pool": "_cn",
    "_synthesize_cn_industries": "_cn",
    "_fetch_cn_tencent_fallback": "_cn",
    "_cn_margin_top": "_cn_flow",
    "fetch_cn_lhb_seats": "_cn_flow",
    "_sse_daily_closes_2y": "_cn_flow",
    "load_hk_snapshot": "_hk",
    "resolve_industries": "_hk",
    "_parse_and_link_hk_snapshot": "_hk",
    "_fetch_hk_tencent_fallback": "_hk",
    "_known_us_tickers": "_crypto",
    "_coingecko_source": "_crypto",
    "_enabled_crypto_venues": "_crypto",
    "_crypto_scopes": "_crypto",
    "_fetch_crypto_sparklines": "_crypto",
    "_fetch_coingecko_bundle": "_crypto",
    "_crypto_news_rows": "_crypto",
    "_ensure_crypto_news": "_crypto",
    "_fetch_precious_daily_paginated": "_global",
    "_fetch_precious_bbo": "_global",
    "_fetch_precious_context": "_global",
    "_fetch_watchlist_1y_cache": "_watchlist_enrichment",
    "_fetch_watchlist_fundamentals_cache": "_watchlist_enrichment",
}


class BoardService:
    """Real-time backend facade composing explicit Market Board services over a unified ``SingleflightCache``."""

    def __init__(self, market: Any) -> None:
        self.market = market
        self._cache = SingleflightCache(track_task=market.track_task)

        self._cn_industries: list[dict[str, Any]] = []
        self._cn_concepts: list[dict[str, Any]] = []
        self._cn_sector_constituents: dict[str, list[dict[str, Any]]] = _BoundedDict(256)
        self._cn_csi300_snapshot: list[dict[str, Any]] = []
        self._cn_all_snapshot: list[dict[str, Any]] = []
        self._us_top_snapshot: list[dict[str, Any]] = []
        self._us_all_snapshot: list[dict[str, Any]] = []
        self._us_breadth_pcts: list[float] = []
        self._us_breadth_turnover: float | None = None
        self._hk_snapshot: dict[str, Any] = {"total": 0, "rows": [], "mapGroups": []}
        self._tw_snapshot: dict[str, Any] = {
            "total": 0, "rows": [], "mapGroups": [], "snapshotMode": None,
            "tradeDate": None, "settledExchanges": [], "indices": {}, "marketTurnover": None,
        }
        self._tw_eod_snapshot: dict[str, Any] = {
            "total": 0, "rows": [], "mapGroups": [], "snapshotMode": None,
            "tradeDate": None, "settledExchanges": [], "indices": {}, "marketTurnover": None,
        }
        self._tw_insti_flow: dict[str, Any] | None = None
        self._tw_valuations: dict[str, dict[str, float | None]] = {}
        self._tw_company_meta: dict[str, dict[str, Any]] = {}
        self._tpex_intraday_samples: dict[str, Any] = {"date": None, "prev": None, "points": []}
        self._crypto_snapshots: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._crypto_sparks: dict[str, dict[str, Any]] = _BoundedDict(512)
        self._cn_lhb: list[dict[str, Any]] = []
        self._cn_lhb_seats: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = _BoundedDict(256)
        self._cn_margin_series: list[dict[str, Any]] = []
        self._live_spark: dict[str, dict[str, Any]] = _BoundedDict(2048)
        self._tencent_minute_cache: dict[str, dict[str, Any]] = _BoundedDict(1024)
        self._tencent_minute_sem = asyncio.Semaphore(6)
        self._precious_quotes: dict[str, dict[str, Any]] = {}
        self._precious_context: dict[str, dict[str, Any]] = {}
        self._wl_1y_cache: dict[str, dict[str, Any]] = _BoundedDict(1024)
        self._wl_fund_cache: dict[str, dict[str, Any]] = _BoundedDict(1024)
        self._perf_fill_jobs: dict[str, str] = _BoundedDict(256)

        self.cn_industry_url = EASTMONEY_CLIST_URL
        self.cn_concept_url = EASTMONEY_CLIST_URL
        self.cn_stock_clist_url = EASTMONEY_CLIST_URL
        self.us_stock_clist_url = EASTMONEY_CLIST_URL
        self.us_nasdaq_screener_url = "https://api.nasdaq.com/api/screener/stocks"
        self.hk_snapshot_url = EASTMONEY_CLIST_URL
        self.cn_pool_urls: dict[str, str] = dict(EASTMONEY_POOL_URLS)
        self.fin_summary_url = EASTMONEY_FIN_SUMMARY_URL
        self.datacenter_url = EM_DATACENTER_URL
        self.yahoo_spark_url = YAHOO_SPARK_URL
        self.yahoo_chart_url = YAHOO_CHART_URL
        self.tencent_quote_url = TENCENT_QUOTE_URL
        self.tencent_minute_url = TENCENT_MINUTE_URL
        self.swissquote_url = SWISSQUOTE_URL

        self._transport = BoardTransportService(self)
        self._prefs = BoardPreferencesService(self)
        self._crypto = CryptoBoardService(self)
        self._cn = CnEquitiesService(self)
        self._cn_flow = CnFlowService(self)
        self._hk = HkEquitiesService(self)
        self._tw = TwEquitiesService(self)
        self._us = UsEquitiesService(self)
        self._overview = BoardOverviewService(self)
        self._global = GlobalBoardService(self)
        self._detail = InstrumentDetailService(self)
        self._events = EventsBoardService(self)
        self._watchlist_enrichment = WatchlistEnrichmentService(self)
        self._watchlist = WatchlistMetricsService(self)
        self._screener_live = ScreenerLiveService(self)

    def __getattr__(self, name: str) -> Any:
        svc_attr = _SERVICE_DELEGATES.get(name)
        if svc_attr is not None:
            return getattr(self.__dict__[svc_attr], name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    @property
    def _refreshed_at(self) -> dict[str, float]:
        return self._cache.refreshed_at

    @_refreshed_at.setter
    def _refreshed_at(self, value: dict[str, float]) -> None:
        self._cache.refreshed_at = value

    @property
    def _refresh_tasks(self) -> dict[str, Any]:
        return self._cache.tasks

    @_refresh_tasks.setter
    def _refresh_tasks(self, value: dict[str, Any]) -> None:
        self._cache.tasks = value

    @property
    def _errors(self) -> dict[str, tuple[float, str]]:
        return self._cache.errors

    @_errors.setter
    def _errors(self, value: dict[str, tuple[float, str]]) -> None:
        self._cache.errors = value

    @property
    def _error_objs(self) -> dict[str, tuple[float, BaseException]]:
        return self._cache.error_objs

    @_error_objs.setter
    def _error_objs(self, value: dict[str, tuple[float, BaseException]]) -> None:
        self._cache.error_objs = value

    # ── Singleflight Cache & Calendar Delegation ────────────────────────────

    def _record_error(self, key: str, exc: BaseException) -> str:
        return self._cache.record_error(key, exc)

    def _localized_error(self, key: str) -> str | None:
        return self._cache.localized_error(key)

    def _is_stale(self, key: str, ttl_seconds: float) -> bool:
        return self._cache.is_stale(key, ttl_seconds)

    async def _run_refresh(
        self, key: str, ttl_seconds: float, coro_factory: Any,
        *, wait: bool = False, force: bool = False, timeout: float | None = None,
    ) -> bool:
        return await self._cache.run_refresh(key, ttl_seconds, coro_factory, wait=wait, force=force, timeout=timeout)

    async def _await_bounded(self, awaitable: Any, timeout: float | None) -> None:
        await self._cache.await_bounded(awaitable, timeout)

    def clear_source_errors(self, source_id: str) -> None:
        self._cache.clear_source_errors(source_id)

    @staticmethod
    def _market_is_open(market: str) -> bool:
        return market_is_open(market)

    @staticmethod
    def _is_market_closed(rec: dict[str, Any]) -> bool:
        return is_market_closed(rec)

    # ── Public Board Entrypoints (Explicit Service Delegation) ──────────────

    def _pref_key(self, workspace_id: str | None, name: str) -> str:
        return self._prefs.pref_key(workspace_id, name)

    def get_benchmarks(self, market: str, workspace_id: str | None) -> list[dict[str, Any]]:
        return self._prefs.get_benchmarks(market, workspace_id)

    def set_benchmarks(self, market: str, items: list[dict[str, Any]], workspace_id: str | None) -> list[dict[str, Any]]:
        return self._prefs.set_benchmarks(market, items, workspace_id)

    def get_global_groups(self, workspace_id: str | None) -> list[dict[str, Any]]:
        return self._prefs.get_global_groups(workspace_id)

    def set_global_groups(self, groups: list[dict[str, Any]], workspace_id: str | None) -> list[dict[str, Any]]:
        return self._prefs.set_global_groups(groups, workspace_id)

    async def overview(self, value: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        return await self._overview.overview(value, workspace_id)

    async def sectors(self, value: dict[str, Any]) -> dict[str, Any]:
        return await self._cn.sectors(value)

    async def cn_sectors(self, *, kind: str = "industry", limit: int = 50, force: bool = False) -> dict[str, Any]:
        return await self._cn.cn_sectors(kind=kind, limit=limit, force=force)

    async def sector_constituents(
        self, code: str, *, board_kind: str = "industry", force: bool = False, timeout: float = 8.0
    ) -> dict[str, Any]:
        return await self._cn.sector_constituents(code, board_kind=board_kind, force=force, timeout=timeout)

    async def lhb(self, value: dict[str, Any]) -> dict[str, Any]:
        return await self._cn_flow.lhb(value)

    async def market_breadth(self, market: str = "a-shares", *, force: bool = False) -> dict[str, Any]:
        return await self._overview.market_breadth(market, force=force)

    async def global_view(self, workspace_id: str | None, value: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._global.global_view(workspace_id, value)

    async def instrument_detail(self, value: dict[str, Any]) -> dict[str, Any]:
        return await self._detail.instrument_detail(value)

    async def events_view(self, value: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        return await self._events.events_view(value, workspace_id)

    async def crypto_categories(self, *, force: bool = False) -> dict[str, Any]:
        return await self._crypto.crypto_categories(force=force)

    async def crypto_global(self, *, force: bool = False) -> dict[str, Any]:
        return await self._crypto.crypto_global(force=force)

    async def list_rows(self, value: dict[str, Any], workspace_id: str | None) -> dict[str, Any]:
        return await self._screener_live.list_rows(value, workspace_id)

    async def watchlist_metrics(self, value: dict[str, Any], workspace_id: str | None = None) -> dict[str, Any]:
        return await self._watchlist.watchlist_metrics(value, workspace_id)

    async def screener_live_snapshot(
        self, scope: dict[str, Any], pool_name: str | None, records: list[dict[str, Any]],
        live_quotes: dict[str, dict[str, Any]], *, force: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        return await self._screener_live.screener_live_snapshot(scope, pool_name, records, live_quotes, force=force)

    async def refresh_cn_boards_if_stale(self, **kwargs: Any) -> bool:
        return await self._cn.refresh_cn_boards_if_stale(**kwargs)

    async def refresh_cn_csi300_if_stale(self, **kwargs: Any) -> bool:
        return await self._cn.refresh_cn_csi300_if_stale(**kwargs)

    async def refresh_cn_all_if_stale(self, **kwargs: Any) -> bool:
        return await self._cn.refresh_cn_all_if_stale(**kwargs)

    async def refresh_cn_pools_if_stale(self, **kwargs: Any) -> bool:
        return await self._cn.refresh_cn_pools_if_stale(**kwargs)

    async def refresh_cn_margin_if_stale(self, **kwargs: Any) -> bool:
        return await self._cn_flow.refresh_cn_margin_if_stale(**kwargs)

    async def refresh_cn_lhb_if_stale(self, **kwargs: Any) -> bool:
        return await self._cn_flow.refresh_cn_lhb_if_stale(**kwargs)

    async def refresh_hk_snapshot_if_stale(self, **kwargs: Any) -> bool:
        return await self._hk.refresh_hk_snapshot_if_stale(**kwargs)

    async def refresh_tw_snapshot_if_stale(self, **kwargs: Any) -> bool:
        return await self._tw.refresh_tw_snapshot_if_stale(**kwargs)

    async def refresh_tw_screener_snapshot_if_stale(self, **kwargs: Any) -> bool:
        return await self._tw.refresh_tw_screener_snapshot_if_stale(**kwargs)

    async def refresh_tw_institutional_if_stale(self, **kwargs: Any) -> bool:
        return await self._tw.refresh_tw_institutional_if_stale(**kwargs)

    async def refresh_us_top_if_stale(self, **kwargs: Any) -> bool:
        return await self._us.refresh_us_top_if_stale(**kwargs)

    async def refresh_us_breadth_if_stale(self, **kwargs: Any) -> bool:
        return await self._us.refresh_us_breadth_if_stale(**kwargs)

    async def refresh_crypto_snapshot_if_stale(self, venue: str, market_type: str = "spot", **kwargs: Any) -> bool:
        return await self._crypto.refresh_crypto_snapshot_if_stale(venue, market_type, **kwargs)
