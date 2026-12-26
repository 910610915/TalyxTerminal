"""Reading series: compositional facade over ``Planner``, ``ArchiveFetcher``, and ``SeriesRenderer``.

``Data`` delegates to three single-responsibility collaborators with explicit unidirectional dependencies
(``SeriesRenderer -> ArchiveFetcher -> Planner``) and preserves full external method compatibility.
"""

from __future__ import annotations

from vocabulary.instruments import MarketInstrument

from .common import now_ns, problem_of
from .data_fill import (
    _SKIP_UNAVAIL_ON_API_REFUSAL,
    FIRST_PAGE_MAX_ROWS,
    MAX_PAGE,
    READ_REQUEST_LIMIT,
    WINDOW_FILL_LIMIT,
    ArchiveFetcher,
    Fill,
    build_payment_remedy,
    build_payment_required_remedy,
    build_resume_paid_remedy,
    resolve_history_step,
)
from .data_plan import (
    PRICE_KINDS,
    SERIES_CAPABILITIES,
    FetchPlan,
    Plan,
    Planner,
    _columns_for,
    _default_timeframe,
    _problem_error,
    _rebase,
    kind_of,
)
from .data_render import SeriesRenderer
from .planner import RETRY_REFUSED
from .routing import FREE_BILLING, PAID_BILLING, BillingPolicy


def _current_time_ns() -> int:
    return now_ns()


def _current_retry_refused() -> int:
    return RETRY_REFUSED


class Data:
    """Facade composing ``Planner``, ``ArchiveFetcher``, and ``SeriesRenderer``."""

    def __init__(self, market):
        self.market = market
        self.store = market.store
        self.planner = Planner(market, clock=_current_time_ns)
        self.fetcher = ArchiveFetcher(
            market, self.planner, clock=_current_time_ns, retry_refused=_current_retry_refused
        )
        self.renderer = SeriesRenderer(market, self.planner, self.fetcher, clock=_current_time_ns)

    # Compatibility accessors for internal collaborators
    @property
    def _locks(self):
        return self.fetcher._locks

    @property
    def _partial_gaps(self):
        return self.fetcher._partial_gaps

    @property
    def _coord(self):
        return self.fetcher._coord

    @property
    def _api_refusals(self):
        return self.fetcher._api_refusals

    # ── Planning delegates ─────────────────────────────────────────────────

    def plan(self, *args, **kwargs) -> FetchPlan:
        return self.planner.plan(*args, **kwargs)

    def source_for(self, *args, **kwargs):
        return self.planner.source_for(*args, **kwargs)

    def _resolve_instrument(self, value_inst: dict, series):
        return self.planner.resolve_instrument(value_inst, series)

    def _period(self, source: str | None, instrument: dict, timeframe: str) -> dict | None:
        return self.planner.period_of(source, instrument, timeframe)

    def _key(self, *args, **kwargs):
        return self.planner._key(*args, **kwargs)

    def _is_paid_tier(self, source_id: str | None) -> bool:
        return self.planner.is_paid_tier(source_id)

    def _is_disabled_source(self, source_id: str | None) -> bool:
        return self.planner.is_disabled_source(source_id)

    @staticmethod
    def bars_between(*args, **kwargs) -> int:
        return Planner.bars_between(*args, **kwargs)

    def publish_delay(self, *args, **kwargs) -> int:
        return self.planner.publish_delay(*args, **kwargs)

    def published_through(self, *args, **kwargs) -> int:
        return self.planner.published_through(*args, **kwargs)

    @staticmethod
    def closed_until(*args, **kwargs) -> int:
        return Planner.closed_until(*args, **kwargs)

    @staticmethod
    def last_closed_open(*args, **kwargs) -> int:
        return Planner.last_closed_open(*args, **kwargs)

    def reach_end(self, *args, **kwargs) -> int:
        return self.planner.reach_end(*args, **kwargs)

    def layers(self, *args, **kwargs):
        return self.planner.layers(*args, **kwargs)

    @staticmethod
    def base_end(*args, **kwargs) -> int:
        return Planner.base_end(*args, **kwargs)

    def replace_window(self, *args, **kwargs):
        return self.planner.replace_window(*args, **kwargs)

    def missing(self, *args, **kwargs):
        return self.planner.missing(*args, **kwargs)

    @staticmethod
    def window_start(*args, **kwargs) -> int:
        return Planner.window_start(*args, **kwargs)

    def window(self, *args, **kwargs):
        return self.planner.window(*args, **kwargs)

    def action_gaps(self, *args, **kwargs):
        return self.planner.action_gaps(*args, **kwargs)

    def revision(self, *args, **kwargs) -> int:
        return self.planner.revision(*args, **kwargs)

    def has_more_before(self, *args, **kwargs) -> bool:
        return self.planner.has_more_before(*args, **kwargs)

    def waiting_text(self, *args, **kwargs) -> dict:
        return self.planner.waiting_text(*args, **kwargs)

    def waiting_problem(self, *args, **kwargs) -> dict | None:
        return self.planner.waiting_problem(*args, **kwargs)

    # ── Fetch / storage delegates ──────────────────────────────────────────

    def api_scope(self, plan: FetchPlan) -> tuple[str, str]:
        return self.fetcher.api_scope(plan)

    def active_api_refusal(self, *args, **kwargs):
        return self.fetcher.active_api_refusal(*args, **kwargs)

    def record_api_refusal(self, *args, **kwargs) -> None:
        self.fetcher.record_api_refusal(*args, **kwargs)

    def clear_api_refusals(self, *args, **kwargs) -> None:
        self.fetcher.clear_api_refusals(*args, **kwargs)

    def target(self, *args, **kwargs):
        return self.fetcher.target(*args, **kwargs)

    def lock(self, key):
        return self.fetcher.lock(key)

    async def fill(self, *args, **kwargs) -> Fill:
        return await self.fetcher.fill(*args, **kwargs)

    async def replace_series(self, *args, **kwargs):
        return await self.fetcher.replace_series(*args, **kwargs)

    async def fill_newest(self, *args, **kwargs) -> Fill:
        return await self.fetcher.fill_newest(*args, **kwargs)

    async def unavailable(self, *args, **kwargs) -> None:
        await self.fetcher.unavailable(*args, **kwargs)

    def held(self, *args, **kwargs):
        return self.fetcher.held(*args, **kwargs)

    async def commit(self, *args, **kwargs) -> None:
        await self.fetcher.commit(*args, **kwargs)

    def _store_answer(self, *args, **kwargs):
        return self.fetcher.store_answer(*args, **kwargs)

    def late_from(self, *args, **kwargs):
        return self.fetcher.late_from(*args, **kwargs)

    def last_held(self, *args, **kwargs):
        return self.fetcher.last_held(*args, **kwargs)

    def late_point_from(self, *args, **kwargs):
        return self.fetcher.late_point_from(*args, **kwargs)

    async def fill_actions(self, *args, **kwargs) -> None:
        await self.fetcher.fill_actions(*args, **kwargs)

    async def fill_reference_closes(self, *args, **kwargs) -> None:
        await self.fetcher.fill_reference_closes(*args, **kwargs)

    # ── Render / read / coverage delegates ─────────────────────────────────

    async def read(self, *args, **kwargs) -> dict:
        return await self.renderer.read(*args, **kwargs)

    async def page(self, *args, **kwargs) -> dict:
        return await self.renderer.page(*args, **kwargs)

    async def coverage(self, *args, **kwargs) -> dict:
        return await self.renderer.coverage(*args, **kwargs)

    def coverage_items(self, *args, **kwargs) -> list[dict]:
        return self.renderer.coverage_items(*args, **kwargs)

    def local_rows(self, *args, **kwargs):
        return self.renderer.local_rows(*args, **kwargs)

    def render(self, *args, **kwargs):
        return self.renderer.render(*args, **kwargs)

    def gaps(self, *args, **kwargs) -> list[dict]:
        return self.renderer.gaps(*args, **kwargs)


__all__ = [
    "Data",
    "FetchPlan",
    "Plan",
    "Planner",
    "ArchiveFetcher",
    "SeriesRenderer",
    "BillingPolicy",
    "FREE_BILLING",
    "PAID_BILLING",
    "Fill",
    "PRICE_KINDS",
    "SERIES_CAPABILITIES",
    "READ_REQUEST_LIMIT",
    "WINDOW_FILL_LIMIT",
    "FIRST_PAGE_MAX_ROWS",
    "MAX_PAGE",
    "RETRY_REFUSED",
    "_SKIP_UNAVAIL_ON_API_REFUSAL",
    "kind_of",
    "resolve_history_step",
    "build_payment_required_remedy",
    "build_payment_remedy",
    "build_resume_paid_remedy",
    "_default_timeframe",
    "_columns_for",
    "_rebase",
    "_problem_error",
    "now_ns",
    "problem_of",
    "MarketInstrument",
]
