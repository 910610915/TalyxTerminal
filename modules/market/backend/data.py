"""Reading series: local first, fill only the missing part, adjust and aggregate on read.

A read picks the series' source (the one already holding its rows, else the best
ranked) and the base period: daily and longer from daily bars; intraday from the
coarsest base period that divides the request and reaches back far enough. The
missing spans of the window are estimated in source requests; more than the read
bound fails with ``fill_too_large`` before any request, except for a page before a time,
which fills the newest part the bound allows and returns fewer rows (more before them). A failed fill still returns
local rows with ``fill.problem``.
"""

from __future__ import annotations

import asyncio
import contextvars
import math
from dataclasses import dataclass

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketInstrument, MarketSeries, ohlcv_series

from . import bar_gaps, bars, calendars, derived, fill_coord
from .common import DAY_NS, MarketError, now_ns, problem_of, time_range
from .planner import RETRY_REFUSED, Layers, Unit
from .routing import duration_ns, in_worker, period_reaches, period_start
from .sources.base import Target
from .store import SeriesKey, Spans

READ_REQUEST_LIMIT = 50
# A live session's window (up to 10,000 rows, 30,000 scrolled back) is filled in the background with its own bound:
# 10,000 rows at OKX's 100 rows a page for mark and index prices is 100 requests.
WINDOW_FILL_LIMIT = 400
FIRST_PAGE_MAX_ROWS = 1_000
MAX_PAGE = 10_000
_SKIP_UNAVAIL_ON_API_REFUSAL: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "market_skip_unavail_on_api_refusal", default=False
)
PRICE_KINDS = {"ohlcv": "bars"}
SERIES_CAPABILITIES = {"funding_rate", "open_interest", "long_short_account_ratio", "top_trader_account_ratio",
                       "top_trader_position_ratio", "taker_volume", "option_metrics",
                       "quotes", "trades", "order_book", "derived_value"}


@dataclass
class Plan:
    instrument: dict
    series: MarketSeries
    kind: str
    key: SeriesKey
    base: str | None
    source_id: str | None
    period: dict | None
    derived_asset: str | None = None
    derived_binding: str | None = None
    publish_delay_text: str | None = None


@dataclass
class Fill:
    state: str
    problem: dict | None = None
    requests: int = 0

    def wire(self) -> dict:
        return {"state": self.state, "problem": self.problem}


def kind_of(capability: str) -> str:
    return PRICE_KINDS.get(capability, capability)


def resolve_history_step(history, cursor: int, end_cursor: int) -> tuple[str, int, int, int | None]:
    """Unified ``fetched_start`` / ``next`` boundary rule shared by ``Data.fill`` and ``Microstructure.ensure_footprint_trades``.

    Returns ``(action, commit_start, commit_end, next_cursor)``:
    - ``"stop_unfetched"``: ``fetched_start >= end_cursor`` (do not mark "have"; stop advancing).
    - ``"backward"``: ``cursor < fetched_start < end_cursor`` (commit ``[fetched_start, end_cursor)`` and move ``end_cursor``).
    - ``"forward"``: commit ``[cursor, next or end_cursor)`` and advance ``cursor = history.next``.
    """
    if history.fetched_start is not None:
        if history.fetched_start >= end_cursor:
            return "stop_unfetched", end_cursor, end_cursor, None
        if cursor < history.fetched_start < end_cursor:
            return "backward", history.fetched_start, end_cursor, None
    stop = history.next if history.next is not None else end_cursor
    return "forward", cursor, stop, history.next


class Data:
    def __init__(self, market):
        self.market = market
        self.store = market.store
        self._locks: dict[SeriesKey, asyncio.Lock] = {}
        self._action_locks: dict[str, asyncio.Lock] = {}
        self._partial_gaps = bar_gaps.PartialGapTracker()
        self._coord = fill_coord.FillCoordinator()
        # Scope-level HTTP 451/403 API refusal cooldowns: (source_id, api_scope) -> (retry_at, problem).
        # Skips hitting region-blocked API endpoints before retry cooldown expires so archive files answer immediately.
        self._api_refusals: dict[tuple[str, str], tuple[int, dict]] = {}

    @staticmethod
    def api_scope(plan: Plan) -> tuple[str, str]:
        """Distinguish Binance spot/um/cm endpoints so an fapi 451 never blocks spot data-api."""
        source_id = plan.source_id or ""
        if source_id == "binance":
            inst = plan.instrument
            mtype = inst.get("marketType")
            if mtype == "spot" or inst.get("contractOrientation") == "none":
                return ("binance", "spot")
            if inst.get("contractOrientation") == "inverse":
                return ("binance", "futures/cm")
            return ("binance", "futures/um")
        return (source_id, "default")

    def active_api_refusal(self, plan: Plan, now: int | None = None) -> tuple[int, dict] | None:
        if not plan.source_id:
            return None
        key = self.api_scope(plan)
        entry = self._api_refusals.get(key)
        if entry is None:
            return None
        retry_at, problem = entry
        if retry_at <= (now_ns() if now is None else now):
            self._api_refusals.pop(key, None)
            return None
        return retry_at, problem

    def record_api_refusal(self, plan: Plan, retry_at: int, problem: dict) -> None:
        if plan.source_id:
            self._api_refusals[self.api_scope(plan)] = (retry_at, problem)

    def clear_api_refusals(self, *, source_id: str | None = None, scope: tuple[str, str] | None = None) -> None:
        if scope is not None:
            self._api_refusals.pop(scope, None)
            return
        if source_id is None:
            self._api_refusals.clear()
            return
        for key in [k for k in self._api_refusals if k[0] == source_id]:
            self._api_refusals.pop(key, None)

    # ── planning ────────────────────────────────────────────────────────────

    def _legacy_yfinance_precious(self, instrument: dict, pointer: dict | None) -> bool:
        return (
            instrument.get("venueId") == "FX"
            and instrument.get("assetClass") == "precious_metal"
            and pointer is not None
            and pointer.get("source") == "yfinance"
        )

    def source_for(self, instrument: dict, kind: str, timeframe: str | None, key: SeriesKey | None) -> str | None:
        """The series keeps the source holding its rows; otherwise the best ranked one."""
        ranked = self.market.registry.rank(instrument, kind, timeframe)
        best = ranked[0][0] if ranked else None
        if (kind == "bars" and timeframe == "1d" and instrument.get("venueId") == "CN"
                and instrument.get("assetClass") == "equity" and instrument["symbol"].endswith((".SH", ".SZ"))
                and best in ("sina", "yfinance") and any(source == "baostock" for source, _ in ranked)):
            best = "baostock"
        if key is not None:
            pointer = self.store.pointer(key)
            if pointer and pointer.get("source") and pointer["parts"]:
                if self._legacy_yfinance_precious(instrument, pointer) and best == "dukascopy":
                    return best
                return pointer["source"]
        return best

    def _resolve_instrument(self, value_inst: dict, series: MarketSeries) -> dict:
        if series.capability == "derived_value" and series.provider and series.key:
            if derived.is_global_instrument(value_inst, series.provider, series.key):
                return derived.global_instrument_wire(series.provider, series.key)
            if derived.is_synthetic_asset_instrument(value_inst):
                return value_inst
        return self.market.instrument_record(value_inst)

    def _plan_derived(self, instrument: dict, series: MarketSeries, environment: str) -> Plan:
        provider = derived.validate_derived_id(series.provider, "provider")
        mkey = derived.validate_derived_id(series.key, "key")
        target_tf = series.timeframe
        resolved = self.market.registry.resolve_derived(instrument, provider, mkey, target_tf)
        if resolved is not None:
            if target_tf is not None:
                period = next((p for p in resolved.periods if p.get("timeframe") == target_tf), None)
            else:
                period = resolved.periods[0] if resolved.periods else None
                target_tf = period["timeframe"] if period is not None else None
            key = SeriesKey(
                resolved.storage_instrument_id,
                "derived_value",
                "last",
                "all",
                target_tf,
                None,
                environment,
                provider=provider,
                key=mkey,
            )
            entry = self.market.registry.entries.get(resolved.source_id)
            supports_history = entry is not None and "history" in entry.descriptor.get("supports", ())
            plan_inst = (
                derived.global_instrument_wire(provider, mkey)
                if resolved.binding == "global"
                else instrument
            )
            return Plan(
                plan_inst,
                series,
                "derived_value",
                key,
                target_tf,
                resolved.source_id if supports_history else None,
                period if supports_history else None,
                derived_asset=resolved.asset_code,
                derived_binding=resolved.binding,
                publish_delay_text=resolved.row.get("publishDelay"),
            )

        # Offline / disabled-source fallback: locate cached series by candidate storage ids.
        for candidate_id in derived.candidate_storage_ids(instrument, provider, mkey):
            for stored_key in self.store.keys(candidate_id, environment=environment):
                if (
                    stored_key.capability == "derived_value"
                    and stored_key.provider == provider
                    and stored_key.key == mkey
                    and (target_tf is None or stored_key.timeframe == target_tf)
                ):
                    binding = (
                        "global"
                        if derived.is_global_storage_id(candidate_id)
                        else ("asset" if derived.is_asset_storage_id(candidate_id) else "instrument")
                    )
                    plan_inst = (
                        derived.global_instrument_wire(provider, mkey) if binding == "global" else instrument
                    )
                    return Plan(
                        plan_inst,
                        series,
                        "derived_value",
                        stored_key,
                        stored_key.timeframe,
                        None,
                        None,
                        derived_binding=binding,
                    )

        fallback_id = (
            derived.global_storage_id(provider)
            if derived.is_global_instrument(instrument, provider, mkey)
            else instrument["instrumentId"]
        )
        fallback_key = SeriesKey(
            fallback_id,
            "derived_value",
            "last",
            "all",
            target_tf,
            None,
            environment,
            provider=provider,
            key=mkey,
        )
        return Plan(instrument, series, "derived_value", fallback_key, target_tf, None, None)

    def plan(self, instrument: dict, series: MarketSeries, start: int | None, *, local_only: bool = False,
             environment: str = "production") -> Plan:
        kind = kind_of(series.capability)
        target_tf = series.timeframe
        if series.importId:
            key = SeriesKey(instrument["instrumentId"], series.capability, series.priceBasis, series.sessionScope,
                            target_tf, series.importId, environment)
            return Plan(instrument, series, kind, key, target_tf, f"import:{series.importId}", None)
        if kind == "derived_value":
            return self._plan_derived(instrument, series, environment)
        if kind != "bars":
            if kind in ("trades", "quotes"):
                target_tf = None
            key = self._key(instrument, series, target_tf, environment)
            source = self.source_for(instrument, kind, target_tf, key)
            period = None
            if source and source in self.market.registry.entries:
                period = next(iter(self.market.registry.periods(source, instrument, kind)), None)
            # Observations (funding, open interest) keep the series' timeframe; requests are sized by the
            # source's period.
            base = target_tf or (period["timeframe"] if period else None)
            return Plan(instrument, series, kind, key, base, source, period)
        if not bars.is_intraday(target_tf):
            key = self._key(instrument, series, "1d", environment)
            source = self.source_for(instrument, kind, "1d", key)
            if source is not None or calendars.canonical(instrument["calendarId"]) != calendars.CONTINUOUS:
                period = self._period(source, instrument, "1d")
                return Plan(instrument, series, kind, key, "1d", source, period)
            # A venue that cuts no UTC days (HTX, Deribit) gives no daily bars: its days come from intraday bars.
        # Intraday: coarsest dividing base period that is local (local_only) or reaches back to start.
        local = []
        for candidate in self._local_bases(instrument, series, environment):
            if bars.divides(candidate, target_tf, instrument["calendarId"]):
                local.append(candidate)
        if local_only and local:
            local.sort(key=lambda tf: timeframe_nanoseconds(tf), reverse=True)
            if start is not None:
                for base in local:
                    pointer = self.store.pointer(self._key(instrument, series, base, environment))
                    if pointer and pointer["first"] is not None and pointer["first"] <= start:
                        return self._plan_base(instrument, series, base, environment)
            return self._plan_base(instrument, series, local[0], environment)
        # Ranking distinguishes intraday periods that divide target_tf; daily-from-intraday (24/7 venues without UTC days) accepts any intraday period.
        source = self.source_for(instrument, kind, target_tf if bars.is_intraday(target_tf) else "intraday", None)
        if source is None:
            if local:
                return self._plan_base(instrument, series, max(local, key=timeframe_nanoseconds), environment)
            return Plan(instrument, series, kind, self._key(instrument, series, target_tf, environment), target_tf, None, None)
        periods = [p for p in self.market.registry.periods(source, instrument, kind)
                   if bars.is_intraday(p["timeframe"]) and bars.divides(p["timeframe"], target_tf, instrument["calendarId"])]
        if not periods:
            raise MarketError("unsupported", t("No source gives {target_tf} bars for {symbol}", target_tf=target_tf, symbol=instrument['symbol']))
        now = now_ns()
        periods.sort(key=lambda p: timeframe_nanoseconds(p["timeframe"]), reverse=True)
        basis = series.priceBasis
        chosen = next(
            (p for p in periods if start is None or period_start(p, basis, now) <= start),
            None,
        )
        if chosen is None and start is not None:
            chosen = next((p for p in periods if period_reaches(p, basis, start, now)), None)
        if chosen is None:
            chosen = min(periods, key=lambda p: period_start(p, basis, now))
        key = self._key(instrument, series, chosen["timeframe"], environment)
        pointer = self.store.pointer(key)
        if pointer and pointer.get("source") and pointer["parts"]:
            if not (self._legacy_yfinance_precious(instrument, pointer) and source == "dukascopy"):
                source = pointer["source"]
        return Plan(instrument, series, kind, key, chosen["timeframe"], source, chosen)

    def _free_fallback_plan(
        self,
        instrument: dict,
        series: MarketSeries,
        current: Plan,
        start: int | None,
        tried_sources: set[str],
    ) -> Plan | None:
        """Fallback to the next usable non-usage-billed source (e.g. Databento 402 -> Yahoo)."""
        target_tf = series.timeframe
        tf_query = "1d" if (target_tf and not bars.is_intraday(target_tf)) else (target_tf or "1d")
        ranked = self.market.registry.rank(instrument, current.kind, tf_query, history=True)
        now = now_ns()
        for sid, _row in ranked:
            if sid in tried_sources:
                continue
            entry = self.market.registry.entries.get(sid)
            if entry is None or getattr(entry.source, "usage_billed", False):
                continue
            if not bars.is_intraday(target_tf or "1d"):
                period = self._period(sid, instrument, "1d")
                if period is None:
                    continue
                key = self._key(instrument, series, "1d", current.key.environment)
                return Plan(instrument, series, current.kind, key, "1d", sid, period)
            periods = [
                p for p in self.market.registry.periods(sid, instrument, current.kind)
                if bars.is_intraday(p["timeframe"]) and bars.divides(p["timeframe"], target_tf, instrument["calendarId"])
            ]
            if not periods:
                continue
            periods.sort(key=lambda p: timeframe_nanoseconds(p["timeframe"]), reverse=True)
            basis = series.priceBasis
            chosen = next((p for p in periods if start is None or period_start(p, basis, now) <= start), None)
            if chosen is None:
                chosen = min(periods, key=lambda p: period_start(p, basis, now))
            key = self._key(instrument, series, chosen["timeframe"], current.key.environment)
            return Plan(instrument, series, current.kind, key, chosen["timeframe"], sid, chosen)
        return None

    def _plan_base(self, instrument, series, base, environment):
        key = self._key(instrument, series, base, environment)
        pointer = self.store.pointer(key)
        source = pointer.get("source") if pointer else None
        return Plan(instrument, series, "bars", key, base, source, self._period(source, instrument, base))

    def _period(self, source: str | None, instrument: dict, timeframe: str) -> dict | None:
        if source is None or source.startswith("import:") or source not in self.market.registry.entries:
            return None
        return next((p for p in self.market.registry.periods(source, instrument, "bars")
                     if p["timeframe"] == timeframe), None)

    def _key(self, instrument: dict, series: MarketSeries, timeframe: str | None, environment: str) -> SeriesKey:
        return SeriesKey(instrument["instrumentId"], series.capability, series.priceBasis, series.sessionScope,
                         timeframe, series.importId, environment)

    def _local_bases(self, instrument: dict, series: MarketSeries, environment: str) -> list[str]:
        found = []
        for key in self.store.keys(instrument["instrumentId"], environment=environment):
            if (key.capability == series.capability and key.price_basis == series.priceBasis
                    and key.session_scope == series.sessionScope and key.import_id == series.importId
                    and key.timeframe and bars.is_intraday(key.timeframe)):
                found.append(key.timeframe)
        return found

    # ── estimating ──────────────────────────────────────────────────────────

    def bars_between(self, instrument: dict, timeframe: str, start: int, end: int, scope: str) -> int:
        step = timeframe_nanoseconds(timeframe)
        calendar = instrument["calendarId"]
        if end <= start:
            return 0
        if calendars.canonical(calendar) == calendars.CONTINUOUS and step is not None:
            return math.ceil((end - start) / step)
        if step is not None and step >= DAY_NS or step is None:
            opens, _closes = calendars.bar_grid(calendar, "1d", start, end)
            return len(opens)
        # Intraday on a 24/5 rule calendar (FX_24_5, mt5:*) runs 24h per trading day; exchanges run ~6.5h.
        opens, _closes = calendars.bar_grid(calendar, "1d", start, end)
        hours = 24.0 if calendars._rule_spec(calendars.canonical(calendar)) is not None else 6.5
        per_day = max(1, math.ceil(hours * 3600 * 10**9 / step))
        return len(opens) * per_day

    def publish_delay(self, source_id: str | None, instrument: dict, kind: str, timeframe: str | None) -> int:
        """How long after a period closes the source publishes it as final (its declaration for that period)."""
        if source_id is None or source_id not in self.market.registry.entries:
            return 0
        row = self.market.registry.row(source_id, instrument, kind, timeframe)
        return duration_ns(row.get("publishDelay")) if row else 0

    def published_through(self, plan: Plan, now: int) -> int:
        """The series' one publish cutoff: bars that closed at or before this instant are final at the source. Reads,
        fetches, live rows, coverage and exports (and Quant's "Latest close", through coverage) all go by it."""
        if plan.kind == "derived_value":
            return now - duration_ns(plan.publish_delay_text)
        return now - self.publish_delay(plan.source_id, plan.instrument, plan.kind, plan.base)

    def closed_until(self, instrument: dict, timeframe: str, moment: int) -> int:
        """Rows before the returned instant had closed at ``moment`` (pass the publish cutoff for "published")."""
        step = timeframe_nanoseconds(timeframe)
        calendar = instrument["calendarId"]
        if calendars.canonical(calendar) == calendars.CONTINUOUS and step is not None:
            return moment - moment % step if step < DAY_NS else moment - moment % DAY_NS
        if timeframe == "1d" and calendars.canonical(calendar) in calendars.EXCHANGES:
            closes = calendars._schedule(calendar)[2]
            count = closes.searchsorted(moment, side="right")
            if count:
                return int(closes[count - 1])
        opens, closes = calendars.bar_grid(calendar, timeframe if bars.is_intraday(timeframe) else "1d",
                                           moment - 10 * DAY_NS, moment + DAY_NS)
        forming = np.flatnonzero((opens <= moment) & (closes > moment))
        return int(opens[forming[0]]) if len(forming) else moment

    def last_closed_open(self, calendar: str, timeframe: str, moment: int) -> int:
        """When the newest bar of this calendar and period closed by ``moment`` opened (outside trading hours: the last
        session's, not the one before ``moment``)."""
        step = timeframe_nanoseconds(timeframe)
        if calendars.canonical(calendar) == calendars.CONTINUOUS and step is not None:
            grid = step if step < DAY_NS else DAY_NS
            return moment - moment % grid - grid
        opens, closes = calendars.bar_grid(calendar, timeframe if bars.is_intraday(timeframe) else "1d",
                                           moment - 10 * DAY_NS, moment + DAY_NS)
        done = opens[closes <= moment]
        return int(done[-1]) if len(done) else moment - 10 * DAY_NS

    def reach_end(self, plan: Plan, end: int, now: int) -> int:
        """Where [.., end) stops for the source: bars count once their period has closed and passed the publish
        cutoff; funding and open interest are points at their instant."""
        cutoff = self.published_through(plan, now)
        return min(end, self.closed_until(plan.instrument, plan.base or "1d", cutoff) if plan.kind == "bars"
                   else cutoff + 1)

    def layers(self, plan: Plan, now: int) -> Layers | None:
        """The source's request layers for this series (its files, then its API); None when it declares none."""
        if plan.period is None:
            return None
        step = timeframe_nanoseconds(plan.base) if plan.base else None
        continuous = calendars.canonical(plan.instrument["calendarId"]) == calendars.CONTINUOUS
        entry = self.market.registry.entries.get(plan.source_id)
        pieces = (entry.coverage.get("concurrency") or 1) if entry is not None and entry.coverage else 1
        is_tick = plan.kind in ("trades", "quotes")
        tick_scale = 60 if is_tick else 1
        return Layers(plan.period, plan.key.price_basis, now, pieces,
                      lambda a, b: self.bars_between(plan.instrument, plan.base or "1d", a, b, plan.key.session_scope) * tick_scale,
                      step if (continuous and not is_tick) else None)

    @staticmethod
    def base_end(plan: Plan, start: int, end: int) -> int:
        """Include the entire last target bucket whose open is in the requested window."""
        if plan.series is None or plan.kind != "bars" or plan.base == plan.series.timeframe or end <= start:
            return end
        target = plan.series.timeframe
        calendar = plan.instrument["calendarId"]
        if not bars.is_intraday(target):
            opened = int(calendars.period_starts(calendar, target, np.array([end - 1]))[0])
            return max(end, calendars.period_end(calendar, target, opened)) if opened >= start else end
        step = timeframe_nanoseconds(target)
        _, closes = calendars.bar_grid(calendar, target, max(start, end - step), end, plan.series.sessionScope)
        return max(end, int(closes[-1])) if len(closes) else end

    def missing(self, plan: Plan, start: int, end: int, retry_unavailable: bool = False,
                *, now: int | None = None) -> list[tuple[int, int]]:
        """What to ask the source for in [start, end): not stored, within what some layer of the source reaches, and
        not recorded unavailable with its retry time still ahead (unless ``retry_unavailable``: a fetch the user or
        AI asked for)."""
        pointer = self.store.pointer(plan.key)
        if pointer and pointer["source"] != plan.source_id and (
            not pointer["parts"] or (self._legacy_yfinance_precious(plan.instrument, pointer) and plan.source_id == "dukascopy")
        ):
            pointer = None  # an empty response from another source (or legacy yfinance before dukascopy) says nothing about this source
        spans = pointer["spans"] if pointer else []
        if now is None:
            now = now_ns()
        end = self.reach_end(plan, self.base_end(plan, start, end), now)
        # Vocabulary times are non-negative nanoseconds: nothing before 1970 is asked for or kept (IBM's history
        # from 1962 starts at 1970 here).
        start = max(start, 0)
        if end <= start:
            return []
        layers = self.layers(plan, now)
        reach = layers.reach() if layers is not None else [(start, end)]
        waiting = [] if retry_unavailable or pointer is None else \
            [[a, b, "have"] for a, b, retry, _problem in pointer.get("unavailable", []) if int(retry) > now]
        held = sorted(spans + waiting) if waiting else spans
        gaps = [(max(a, lo), min(b, hi)) for lo, hi in reach for a, b in Spans.missing(held, start, end)
                if a < hi and lo < b]
        if (gaps and pointer and pointer["last"] is not None and plan.kind == "bars" and plan.base == "1d"
                and calendars.canonical(plan.instrument["calendarId"]) in calendars.EXCHANGES):
            # A legacy pointer can end mid-session; between Friday's close and Monday's label
            # there is no daily row to fetch. Keep genuine holes within the historical series too.
            daily = calendars._session_midnights(plan.instrument["calendarId"])
            needed = []
            for a, b in gaps:
                if daily[0] <= a and b <= daily[-1] + DAY_NS:
                    pos = daily.searchsorted(a)
                    if pos == len(daily) or daily[pos] >= b:
                        continue
                    a = int(daily[pos])
                needed.append((a, b))
            return needed
        return gaps

    # ── filling ─────────────────────────────────────────────────────────────

    def target(
        self,
        instrument: dict,
        environment: str,
        source_id: str,
        *,
        key: str | None = None,
        source_key: str | None = None,
    ) -> Target:
        if derived.is_any_global_instrument(instrument):
            return Target(instrument, [], source_key, key=key, environment=environment)
        codes = self.market.identity.codes(instrument["instrumentId"]) if instrument["identityVersion"] == 2 else []
        keys = self.market.identity.external_ids(instrument["instrumentId"])
        chosen_source_key = source_key if source_key is not None else keys.get(source_id)
        return Target(instrument, codes, chosen_source_key, key=key, environment=environment)

    def lock(self, key: SeriesKey) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def fill(self, plan: Plan, start: int, end: int, *, limit: int | None = READ_REQUEST_LIMIT,
                   progress=None, retry_unavailable: bool = False) -> Fill:
        """Ask the source for what [start, end) is missing, unit by unit at once (``planner``), committing every
        answer as it arrives. A file that is missing or cannot be had falls to the layers below it. A span no layer
        could give, or the source refused, is recorded unavailable with when to ask again; one another failure left
        is the fill's problem and asked for again by the next fill."""
        if plan.source_id is None or plan.source_id.startswith("import:"):
            return Fill("not_needed")
        from .routing import BILLING, PRIORITY
        entry = self.market.registry.entries.get(plan.source_id)
        if entry is not None and getattr(entry.source, "usage_billed", False) and BILLING.get() != "paid":
            raise MarketError(
                "payment_required",
                t("{Source} historical data is billed per request; estimate cost and run fetch with billing='paid'",
                  Source=entry.descriptor["name"]),
                source_id=plan.source_id,
                status=402,
            )
        caller_priority = PRIORITY.get()
        skip_unavail_on_api_refusal = _SKIP_UNAVAIL_ON_API_REFUSAL.get()
        async with self._coord.track(plan.key):
            pointer = await in_worker(self.store.pointer, plan.key)
            if plan.kind == "bars" and pointer and pointer["parts"] and pointer["source"] != plan.source_id:
                if not (self._legacy_yfinance_precious(plan.instrument, pointer) and plan.source_id == "dukascopy"):
                    # A switch may have finished before this fill planned its gaps.
                    plan.source_id = pointer["source"]
                    plan.period = self._period(plan.source_id, plan.instrument, plan.base)
            # Pointer, actions and identity reads are files and SQLite: in a worker, never on the event loop.
            now = now_ns()
            gaps = await in_worker(self.missing, plan, start, end, retry_unavailable, now=now)
            if not gaps:
                return Fill("not_needed")
            layers = self.layers(plan, now)
            has_archives = bool(layers is not None and layers.archives)
            api_refusal = self.active_api_refusal(plan, now) if has_archives else None
            use_api = api_refusal is None

            def _source_matches_and_unheld(a: int | None = None, b: int | None = None) -> tuple[bool, list[tuple[int, int]]]:
                ptr = self.store.pointer(plan.key)
                if plan.kind == "bars" and ptr and ptr["parts"] and ptr["source"] != plan.source_id:
                    if not (self._legacy_yfinance_precious(plan.instrument, ptr) and plan.source_id == "dukascopy"):
                        return False, []
                if a is None or b is None:
                    return True, []
                if b <= a:
                    return True, []
                have_spans = [span for span in (ptr["spans"] if ptr else ()) if span[2] == "have"]
                return True, Spans.missing(have_spans, a, b)

            async def _commit_locked(
                history,
                commit_start: int,
                commit_end: int,
                *,
                exclude_spans: list[tuple[int, int]] = (),
            ) -> None:
                async with self.lock(plan.key):
                    ok, _ = await in_worker(_source_matches_and_unheld)
                    if not ok:
                        return
                    await self.commit(plan, history, commit_start, commit_end, exclude_spans=exclude_spans)

            async def _unavailable_locked(a: int, b: int, retry_at: int, problem: dict) -> None:
                async with self.lock(plan.key):
                    ok, spans = await in_worker(_source_matches_and_unheld, a, b)
                    if not ok or not spans:
                        return
                    unavail = [(lo, hi, retry_at, problem) for lo, hi in spans]
                    await in_worker(self.store.write, plan.key, None, unavailable=unavail, source=plan.source_id)

            async def _none_locked(a: int, b: int) -> None:
                async with self.lock(plan.key):
                    ok, spans = await in_worker(_source_matches_and_unheld, a, b)
                    if not ok or not spans:
                        return
                    await in_worker(self.store.write, plan.key, None, none=spans, source=plan.source_id)

            units = layers.units(gaps, api=use_api) if layers is not None else [Unit(a, b) for a, b in gaps]
            estimate = layers.requests(units) if layers is not None else len(units)
            if limit is not None and estimate > limit:
                raise MarketError("fill_too_large",
                                  t("Filling this read takes about {estimate} requests to {source_id}; download it with the fetch action first", estimate=estimate, source_id=plan.source_id),
                                  source_id=plan.source_id, details={"estimatedRequests": estimate})
            target = await in_worker(
                self.target,
                plan.instrument,
                plan.key.environment,
                plan.source_id,
                key=plan.series.key if plan.kind == "derived_value" else None,
                source_key=plan.derived_asset,
            )
            requests, problems = [0], []

            async def ask(cursor: int, stop: int, archive):
                history = await self.market.registry.call(plan.source_id, "history", target, plan.kind, plan.base,
                                                          plan.series.priceBasis, cursor, stop, archive)
                requests[0] += 1
                if plan.kind == "bars" and bars.inconsistent(history.columns).any():
                    # Bars whose high and low do not contain open and close are asked for once more; what is still
                    # inconsistent then is contained when stored (commit).
                    history = await self.market.registry.call(plan.source_id, "history", target, plan.kind,
                                                              plan.base, plan.series.priceBasis, cursor, stop, archive)
                    requests[0] += 1
                if progress:
                    progress(requests[0])
                return history

            async def failed(a: int, b: int, exc: MarketError, *, is_api: bool = False) -> dict:
                prob = exc.problem()
                if exc.code == "forbidden":  # a refusal (HTTP 451, 403): not asked again for a while
                    retry_at = now_ns() + RETRY_REFUSED
                    if is_api and has_archives and exc.status in (403, 451):
                        self.record_api_refusal(plan, retry_at, prob)
                    if not (is_api and skip_unavail_on_api_refusal):
                        await _unavailable_locked(a, b, retry_at, prob)
                problems.append(prob)
                return prob

            async def _run_unit_body(unit: Unit, cause: MarketError | None = None) -> dict | None:
                if unit.none:
                    if cause is not None:
                        return await failed(unit.start, unit.end, cause)
                    if api_refusal is not None and layers is not None and unit.end > layers.api_from:
                        # API layer was skipped solely due to active 451/403 cooldown: never mark the API-reachable
                        # portion permanently "none". Only the prefix strictly outside API reach can be confirmed none.
                        if unit.start < layers.api_from:
                            await _none_locked(unit.start, layers.api_from)
                        refusal_start = max(unit.start, layers.api_from)
                        refusal_retry, refusal_problem = api_refusal
                        await _unavailable_locked(refusal_start, unit.end, refusal_retry, refusal_problem)
                        problems.append(refusal_problem)
                        return refusal_problem
                    await _none_locked(unit.start, unit.end)
                    return None
                if unit.retry_at is not None:
                    if cause is not None:
                        return await failed(unit.start, unit.end, cause)
                    if api_refusal is not None and layers is not None and unit.end > layers.api_from:
                        if unit.start < layers.api_from:
                            late_prob = MarketError(
                                "no_data", t("Fills in later"), source_id=plan.source_id, retry_at=unit.retry_at
                            ).problem()
                            await _unavailable_locked(unit.start, layers.api_from, unit.retry_at, late_prob)
                        refusal_start = max(unit.start, layers.api_from)
                        refusal_retry, refusal_problem = api_refusal
                        await _unavailable_locked(refusal_start, unit.end, refusal_retry, refusal_problem)
                        problems.append(refusal_problem)
                        return refusal_problem
                    problem = MarketError("no_data", t("Fills in later"), source_id=plan.source_id, retry_at=unit.retry_at).problem()
                    await _unavailable_locked(unit.start, unit.end, unit.retry_at, problem)
                    problems.append(problem)
                    return problem
                cursor, end_cursor = unit.start, unit.end
                unit_problem: dict | None = None
                try:
                    while cursor is not None and cursor < end_cursor:
                        try:
                            history, lost = await ask(cursor, end_cursor, unit.archive), None
                        except MarketError as exc:
                            if exc.status in (403, 451) or unit.archive is None:
                                raise
                            # A file that cannot be had (its host unreachable or refusing, the file unreadable)
                            # falls to the layers below it, as a missing one does.
                            history, lost = None, exc
                        if lost is not None or history.missing:
                            child_probs = await asyncio.gather(*(run(item, lost) for item in layers.below(
                                Unit(cursor, end_cursor, unit.archive), api=use_api
                            )))
                            first_child = next((p for p in child_probs if p is not None), None)
                            return unit_problem or first_child
                        action, commit_start, commit_end, next_cursor = resolve_history_step(
                            history, cursor, end_cursor
                        )
                        if action == "stop_unfetched":
                            if history.unavailable or history.none or bars.length(history.columns):
                                await _commit_locked(history, end_cursor, end_cursor)
                            break
                        if action == "backward":
                            await _commit_locked(history, commit_start, commit_end)
                            end_cursor = commit_start
                            continue
                        unanswered_units: list[Unit] = []
                        if unit.archive is not None and history.empty_reason is None and layers is not None:
                            unanswered_units = layers.unanswered(
                                Unit(cursor, min(commit_end, end_cursor), unit.archive),
                                history.columns["time"] if bars.length(history.columns) else [], history.none,
                                api=use_api,
                            )
                        exclude_spans = [(item.start, item.end) for item in unanswered_units if item.end > item.start]
                        await _commit_locked(history, commit_start, commit_end, exclude_spans=exclude_spans)
                        if unanswered_units:
                            child_probs = await asyncio.gather(*(run(item) for item in unanswered_units))
                            if unit_problem is None:
                                unit_problem = next((p for p in child_probs if p is not None), None)
                        cursor = next_cursor
                except MarketError as exc:
                    return await failed(cursor, end_cursor, exc, is_api=(unit.archive is None))
                return unit_problem

            async def run(unit: Unit, cause: MarketError | None = None) -> dict | None:
                """``cause``: why the file above this unit could not be had; a part no layer below reaches fails
                with it (it is not a file still to come)."""
                if unit.retry_at is not None or unit.none:
                    return await _run_unit_body(unit, cause)
                deduped, peer_problem = await self._coord.execute_unit(
                    plan.key, unit.start, unit.end, unit.archive, caller_priority,
                    lambda: _run_unit_body(unit, cause),
                    source_id=plan.source_id,
                    persist_refusal=not (unit.archive is None and skip_unavail_on_api_refusal),
                )
                if deduped and peer_problem is not None:
                    problems.append(peer_problem)
                return peer_problem

            await asyncio.gather(*(run(unit) for unit in units))
            if problems:
                return Fill("partial" if requests[0] else "failed", problems[0], requests[0])
            return Fill("done", None, requests[0])

    async def unavailable(self, plan: Plan, start: int, end: int, retry_at: int, problem: dict) -> None:
        await in_worker(self.store.write, plan.key, None, unavailable=[(start, end, retry_at, problem)],
                        source=plan.source_id)

    def held(self, plan: Plan, start: int, end: int) -> tuple[Fill, int]:
        """A live session's opening page, without asking the source: where the newest rows held without a break start,
        and ``Fill("filling")`` when anything of [start, end) is missing (the newest published bars, or older parts),
        for the session to fill in the background."""
        now = now_ns()
        gaps = self.missing(plan, start, end, now=now)
        if not gaps:
            return Fill("not_needed"), start
        # Gaps ending before ``newest`` are older parts of the window; one reaching it is the newest bars still to come.
        newest = self.reach_end(plan, end, now)
        older = [gap for gap in gaps if gap[1] < newest]
        return Fill("filling"), max(start, older[-1][1]) if older else start

    async def fill_newest(self, plan: Plan, start: int, end: int, environment: str) -> Fill:
        """The newest source page of [start, end) when the newest published bar is missing (a live session fills it
        first, before the rest of its window): the rows one API request gives back from the newest bar, within its
        depth. ``Fill("not_needed")`` when the newest bar is held."""
        now = now_ns()
        gaps = await in_worker(self.missing, plan, start, end, now=now)
        if not gaps or gaps[-1][1] < self.reach_end(plan, end, now):
            return Fill("not_needed")
        layers = self.layers(plan, now)
        if layers is not None and layers.archives:
            refusal = self.active_api_refusal(plan, now)
            if refusal is not None:
                # API endpoint is in 451/403 cooldown: skip straight to WindowFill's archive-file pass (0 network delay).
                return Fill("failed", refusal[1], 0)
        gap_start = gaps[-1][0] if layers is None else max(gaps[-1][0], min(layers.api_from, gaps[-1][1] - 1))
        page_rows = min(layers.rows, FIRST_PAGE_MAX_ROWS) if layers is not None and layers.rows is not None else None
        page_start = gap_start if page_rows is None else \
            max(gap_start, self.window_start(plan.instrument, plan.base or "1d", gaps[-1][1], page_rows))
        skip_unavail = bool(layers is not None and layers.archives)
        token = _SKIP_UNAVAIL_ON_API_REFUSAL.set(skip_unavail)
        try:
            result = await self.fill(plan, page_start, end, limit=None)
        finally:
            _SKIP_UNAVAIL_ON_API_REFUSAL.reset(token)
        if plan.series.adjustment in ("split", "split_dividend") and plan.kind == "bars":
            await self.fill_actions(plan, page_start, end, READ_REQUEST_LIMIT, environment)
        return result

    async def commit(
        self,
        plan: Plan,
        history,
        start: int,
        end: int,
        *,
        exclude_spans: list[tuple[int, int]] = (),
    ) -> None:
        identity = self.market.identity
        instrument_id = plan.instrument["instrumentId"]
        revision = await in_worker(self.market.next_revision, plan.key.instrument_id)
        actions = history.extra.get("actions")
        if actions is not None:
            # Actions are known for the span fetched, like the rows.
            actions = [row for row in actions if start <= int(row["exDate"]) < end]
            await in_worker(self.market.actions.write, instrument_id, actions, start=start, end=end,
                            source=plan.source_id, revision=revision)
        columns = await in_worker(self._store_answer, plan, history, start, end, revision, exclude_spans)
        if plan.key.capability == "trades" and bars.length(columns):
            micro = getattr(self.market, "microstructure", None)
            if micro is not None:
                await micro.sync_bar_volumes_from_trades(
                    instrument_id, columns, environment=plan.key.environment, trades_key=plan.key
                )
        if bars.length(columns) and plan.instrument["identityVersion"] == 2 and plan.kind == "bars":
            if await in_worker(identity.observe_first_bar, instrument_id, int(columns["time"][0])):
                self.market.instrument_changed(instrument_id)

    def _store_answer(
        self,
        plan: Plan,
        history,
        start: int,
        end: int,
        revision: int,
        exclude_spans: list[tuple[int, int]] = (),
    ) -> bars.Columns:
        """One source answer for [start, end) into the series.

        Only rows inside the span asked for are kept (the span ends at the publish cutoff, so nothing unpublished
        is stored as final). A tail the source is late with stays unfetched (see ``late_from``). Bars whose high and
        low do not contain open and close keep the source's open and close, are widened just enough, and their
        original values are kept in the series' record.
        """
        columns = history.columns
        if bars.length(columns):
            times = columns["time"]
            columns = bars.take(columns, (times >= max(start, 0)) & (times < end))  # nothing before 1970
        none = [(start, end)] if history.empty_reason else \
            [(max(a, start), min(b, end)) for a, b in history.none if b > start and a < end]
        fetched = [] if history.empty_reason else [(start, end)]
        repaired = []
        late = self.late_from(plan, columns, start, end) if plan.kind == "bars" else \
            self.late_point_from(plan, columns, start, end)
        if late is not None:
            fetched = [(start, late)] if late > start else []
            none = [(a, min(b, late)) for a, b in none if a < late]
        clipped_ex: list[tuple[int, int]] = []
        if exclude_spans and fetched:
            clipped_ex = [(max(a, start), min(b, late if late is not None else end)) for a, b in exclude_spans if b > a]
            clipped_ex = [(a, b) for a, b in clipped_ex if b > a]
            if clipped_ex:
                fetched = [
                    piece
                    for lo, hi in fetched
                    for piece in bar_gaps.split_covered_spans(lo, hi, clipped_ex)
                ]
        if plan.kind == "bars":
            if bars.length(columns):
                bad = bars.inconsistent(columns)
                if bad.any():
                    repaired = [{"time": str(int(columns["time"][i])),
                                 **{name: bars.decimal_text(columns[name][i:i + 1])[0]
                                    for name in ("open", "high", "low", "close")}} for i in np.flatnonzero(bad)]
                    columns = bars.contain(columns)
        if plan.source_id == "dukascopy" and plan.instrument.get("venueId") == "FX" \
                and plan.instrument.get("assetClass") == "precious_metal" and bars.length(columns) \
                and plan.key.import_id is None:
            # Delayed migration of legacy (FX, XAUUSD=X) / (FX, XAGUSD=X): keep old yfinance chunks readable offline,
            # and clear only the current series key right before the first dukascopy write so other timeframes stay intact.
            existing_ptr = self.store.pointer(plan.key)
            if existing_ptr and existing_ptr.get("source") == "yfinance":
                self.store.delete(plan.key)
        unavailable = list(getattr(history, "unavailable", ()) or ())
        raw_holes = getattr(history, "partial_holes", ()) or ()
        eff_end = late if late is not None else end
        if raw_holes and not history.empty_reason and not unavailable:
            clipped_holes = [
                (max(a, start, 0), min(b, eff_end))
                for a, b in raw_holes
                if min(b, eff_end) > max(a, start, 0)
            ]
            if clipped_holes:
                excluded_spans = [*clipped_ex, *clipped_holes]
                fetched = bar_gaps.split_covered_spans(start, eff_end, excluded_spans) if eff_end > start else []
                if bars.length(columns) and fetched:
                    self._partial_gaps.resolve(plan.key, fetched)
                hole_unavail, hole_none = self._partial_gaps.classify(
                    plan.key, clipped_holes, now_ns(), plan.source_id
                )
                unavailable.extend(hole_unavail)
                none.extend(hole_none)
                if not bars.length(columns) and not hole_unavail and fetched:
                    # All trading holes confirmed none with zero rows returned: mark the full span none.
                    none.extend(fetched)
                    fetched = []
            elif bars.length(columns) and fetched:
                self._partial_gaps.resolve(plan.key, fetched)
        else:
            if unavailable and not bars.length(columns):
                fetched = []
            elif bars.length(columns) and fetched:
                self._partial_gaps.resolve(plan.key, fetched)
        # Never let a lagging concurrent fill overwrite already-held spans with stale none/unavailable entries.
        if none or unavailable:
            existing_ptr = self.store.pointer(plan.key)
            if existing_ptr and existing_ptr.get("spans"):
                have_spans = [span for span in existing_ptr["spans"] if span[2] == "have"]
                if have_spans:
                    if none:
                        none = [span for a, b in none for span in Spans.missing(have_spans, a, b)]
                    if unavailable:
                        unavailable = [
                            (lo, hi, retry, prob)
                            for a, b, retry, prob in unavailable
                            for lo, hi in Spans.missing(have_spans, a, b)
                        ]
        self.store.write(plan.key, columns, fetched=fetched, none=none, unavailable=unavailable,
                         source=plan.source_id, revision=revision, repaired=repaired)
        return columns

    def late_from(self, plan: Plan, columns: bars.Columns, start: int, end: int) -> int | None:
        """Where an answer about [start, end) stops counting, when the source is late with the newest published bar.

        The series (with this answer) holds the bar before the newest published one but not that one: the source has
        not put it out yet, so from just after the last bar held the span stays unfetched and is asked for again,
        never recorded as "the source has none". Only the newest bar: older silence is a real gap (a delisted name is
        not asked again forever). None when the answer covers what it should.
        """
        calendar = plan.instrument["calendarId"]
        newest = self.last_closed_open(calendar, plan.base, self.published_through(plan, now_ns()))
        if not start <= newest < end:
            return None
        last = self.last_held(plan, columns)
        before_newest = self.last_closed_open(calendar, plan.base, newest)
        if last is None or not before_newest <= last < newest:
            return None
        return max(start, last + 1)

    def last_held(self, plan: Plan, columns: bars.Columns) -> int | None:
        """The newest row the series holds with this answer: the answer's last row or the stored pointer."""
        pointer = self.store.pointer(plan.key)
        held = [int(columns["time"][-1])] if bars.length(columns) else []
        if pointer and pointer["last"] is not None:
            held.append(int(pointer["last"]))
        return max(held, default=None)

    def late_point_from(self, plan: Plan, columns: bars.Columns, start: int, end: int) -> int | None:
        """``late_from`` for points (funding, open interest, derived_value): when an answer reaching the publish cutoff
        ends less than two periods after the series' newest point, the source may not have put the next one out yet, so
        the span after that point stays unfetched and is asked for again. Older silence is a real gap."""
        if not plan.base:
            return None
        step = timeframe_nanoseconds(plan.base)
        if step is None:
            return None
        if end + step <= self.published_through(plan, now_ns()):
            return None
        last = self.last_held(plan, columns)
        if last is None or last >= end or end - last >= 2 * step:
            return None
        return max(start, last + 1)

    # ── reading ─────────────────────────────────────────────────────────────

    async def read(self, value: dict, *, encoded: bool = False) -> dict:
        """One page; ``encoded``: its columns as ``TextColumn`` (the public answer), else lists."""
        series = MarketSeries.from_wire(value["series"])
        if series.instrumentId != value["instrument"]["instrumentId"]:
            raise MarketError("invalid_input", t("series.instrumentId does not name the instrument"))
        instrument = await in_worker(self._resolve_instrument, value["instrument"], series)
        if instrument["instrumentId"] != series.instrumentId:
            series = _rebase(series, instrument)
        limit = min(int(value.get("limit", 1000)), MAX_PAGE)
        fill_mode = value.get("fill", "await")
        environment = value.get("environment", "production")
        start = int(value["start"]) if value.get("start") else None
        end = int(value["end"]) if value.get("end") else None
        before = int(value["before"]) if value.get("before") else None
        page = await self.page(instrument, series, start=start, end=end, before=before, limit=limit,
                               fill=fill_mode, environment=environment, encoded=encoded)
        return page

    async def page(self, instrument: dict, series: MarketSeries, *, start=None, end=None, before=None, limit=1000,
                   fill="await", environment="production", request_limit=READ_REQUEST_LIMIT, extra=None,
                   sent=None, encoded=False, raise_on_problem: bool = True) -> dict:
        return await self._page(instrument, series, start, end, before, limit, fill, environment, request_limit,
                                extra, sent, encoded, raise_on_problem)

    def window(self, instrument: dict, series: MarketSeries, start, end, before, limit) -> tuple[int, int, bool]:
        """[start, end) a page reads and whether it is the latest page (no start given)."""
        now = now_ns()
        window_end = end if end is not None else (before if before is not None else now + DAY_NS)
        if start is not None:
            return start, window_end, False
        return self.window_start(instrument, _default_timeframe(series), min(window_end, now), limit), window_end, True

    async def _page(self, instrument, series, start, end, before, limit, fill_mode, environment, request_limit,
                    extra=None, sent=None, encoded=False, raise_on_problem: bool = True):
        """``fill_mode``: "await" fills the window first; "none" reads what is stored; "filling" (a live session's
        replaces until its window is filled) answers the newest rows held without a break without asking the source,
        with ``fill.state`` "filling" when anything of the window is missing (the session fills it in the background).
        ``extra``: a live session's unwritten rows of the plan's base; ``sent``: the closed rows a live session built
        from another base's live rows and sent, put in where the store does not hold the bar."""
        target_tf = series.timeframe
        explicit_start = start is not None
        start, window_end, latest = self.window(instrument, series, start, end, before, limit)
        # Planning lists the instrument's stored series and reads their pointers: in a worker.
        plan = await in_worker(self.plan, instrument, series, start, local_only=(fill_mode == "none"), environment=environment)
        if not explicit_start and series.capability == "derived_value" and target_tf is None and plan.base:
            start = self.window_start(instrument, plan.base, min(window_end, now_ns()), limit)
        effective_tf = target_tf or plan.base or "1d"
        if latest and fill_mode == "none":
            # Without filling, the latest page is the latest stored rows, however old.
            pointer = await in_worker(self.store.pointer, plan.key)
            if pointer and pointer.get("last") is not None and int(pointer["last"]) < start:
                start = self.window_start(instrument, effective_tf, min(window_end, int(pointer["last"]) + 1),
                                          limit)
        result = Fill("skipped" if fill_mode == "none" else "not_needed")
        if fill_mode == "await" and plan.source_id is not None:
            from .routing import BILLING
            tried_sources: set[str] = {plan.source_id}
            while True:
                try:
                    result = await self.fill(plan, start, window_end, limit=request_limit)
                    break
                except MarketError as exc:
                    if (
                        (exc.code == "payment_required" or exc.status == 402)
                        and BILLING.get() != "paid"
                        and plan.kind == "bars"
                    ):
                        ptr = await in_worker(self.store.pointer, plan.key)
                        if not ptr or not ptr.get("parts"):
                            fallback = self._free_fallback_plan(instrument, series, plan, start, tried_sources)
                            if fallback is not None:
                                plan = fallback
                                tried_sources.add(plan.source_id)
                                continue
                    # A page before a time (scrolling back, a chart's intrabars reaching back) fills what the read
                    # bound allows, newest first, and says there is more before it: the next page asks for the rest.
                    if exc.code != "fill_too_large" or explicit_start or before is None or window_end - start < 2:
                        raise
                    share = request_limit / exc.details["estimatedRequests"]
                    start = window_end - max(1, int((window_end - start) * share * 0.9))
            if series.adjustment in ("split", "split_dividend") and plan.kind == "bars":
                await self.fill_actions(plan, start, window_end, request_limit, environment)
        elif fill_mode == "filling" and plan.source_id is not None:
            # Pointer and bar-grid reads: in a worker.
            result, start = await in_worker(self.held, plan, start, window_end)
        unwritten = extra(plan) if callable(extra) else None

        def assemble():  # stored rows, the pointer's files and up to 10,000 rows of text: off the event loop, in one go
            page_result = result
            read_revision = self.revision(plan)
            columns = self.local_rows(plan, start, window_end, unwritten, include_forming=True)
            forming = None
            if plan.kind == "bars" and plan.base != series.timeframe and columns and bars.length(columns):
                closed = columns["close_time"] <= now_ns()
                if not closed[-1]:
                    last = bars.to_wire(bars.take(columns, slice(-1, None)))
                    forming = {key: values[0] for key, values in last.items()}
                    columns = bars.take(columns, closed)
            if sent is not None and bars.length(sent):
                columns = bars.merge(bars.window(sent, start, window_end), columns)
            has_rows = bool(columns) and bars.length(columns) > 0
            if page_result.problem is None and page_result.state != "filling" and \
                    (waiting := self.waiting_problem(plan, start, window_end)) is not None:
                page_result = Fill("partial" if has_rows else "failed", waiting)  # not asked again yet: say why it is missing
            # Reaching back, a span that only waits (no file yet, a rate limit) comes as an empty page with its retryAt
            # and Chart reads it again then; any other problem is raised, so the chart says why it can't go back.
            waits = before is not None and page_result.problem is not None and page_result.problem.get("retryAt") is not None \
                and page_result.problem["code"] in ("no_data", "rate_limited")
            if raise_on_problem and not has_rows and page_result.problem is not None and page_result.state != "filling" and not waits:
                raise _problem_error(page_result.problem)
            rows = columns if columns else bars.empty(_columns_for(series))
            rows = bars.take(rows, slice(max(bars.length(rows) - limit, 0), None)) if end is None else \
                bars.take(rows, slice(0, limit))
            first = int(rows["time"][0]) if bars.length(rows) else None
            pointer = self.store.pointer(plan.key)
            if read_revision != self.revision(plan):
                raise MarketError("conflict", t("The series changed during the read. Retry the request."))
            return (rows, first, forming, pointer, read_revision,
                    self.has_more_before(plan, first if first is not None else start),
                    self.gaps(plan, start, window_end), bars.to_wire(rows, encoded=encoded), page_result)
        for attempt in range(3):
            try:
                rows, first, forming, pointer, revision, has_more, gaps, wire, result = await in_worker(assemble)
                break
            except MarketError as exc:
                if exc.code != "conflict" or attempt == 2:
                    raise
        page = {
            "instrumentId": instrument["instrumentId"], "seriesId": series.seriesId,
            "columns": wire,
            "forming": (self.market.sessions.forming(series, environment) if self.market.sessions else None) or forming,
            "range": time_range(first, int(rows["time"][-1]) + 1) if first is not None else None,
            "gaps": gaps[:500], "hasMoreBefore": has_more,
            "nextBefore": str(first) if has_more and first is not None else None,
            "source": self.market.source_ref(pointer["source"] if pointer and pointer.get("source") else plan.source_id),
            "fill": result.wire(), "revision": revision,
        }
        return page

    # ── coverage ────────────────────────────────────────────────────────────

    async def coverage(self, value: dict) -> dict:
        """What exists for one instrument, per capability and period (data.coverage)."""
        instrument = self.market.instrument_record(value["instrument"])
        wanted = set(value.get("capabilities") or [])
        return {"instrumentId": instrument["instrumentId"],
                "items": await in_worker(self.coverage_items, instrument, wanted, value.get("environment", "production"))}

    def coverage_items(self, instrument: dict, wanted: set[str] | None = None, environment="production") -> list[dict]:
        now = now_ns()
        stored: dict[str, dict[tuple[str | None, str], SeriesKey]] = {}
        for key in self.store.keys(instrument["instrumentId"], environment=environment):
            if key.import_id is None and key.capability != "derived_value":
                stored.setdefault(key.capability, {})[(key.timeframe, key.price_basis)] = key
        items = []
        kinds = {"ohlcv": "bars"}
        for entry in self.market.registry.entries.values():
            for row in ((entry.coverage or {}).get("rows") or ()):
                if row["kind"] in SERIES_CAPABILITIES and row["kind"] != "derived_value":
                    kinds.setdefault(row["kind"], row["kind"])
        for capability, kind in kinds.items():
            if wanted and capability not in wanted:
                continue
            ranked = self.market.registry.rank(instrument, kind, "1d" if kind == "bars" else None)
            intraday = self.market.registry.rank(instrument, kind, "intraday") if kind == "bars" else []
            live_only = self.market.registry.rank(instrument, kind, None, history=False) if kind != "bars" else []
            sources = {}
            for source_id, row in ranked + intraday + live_only:
                row_periods = row.get("periods") or []
                if not row_periods:
                    sources.setdefault(None, (source_id, row, None))
                for period in row_periods:
                    sources.setdefault(period["timeframe"], (source_id, row, period))
            cap_stored = stored.get(capability, {})
            # Pair every (timeframe, price_basis) stored locally plus every declared timeframe at default "last" basis.
            entries_keys: set[tuple[str | None, str]] = set(cap_stored.keys())
            for timeframe in sources:
                entries_keys.add((timeframe, "last"))
            sorted_keys = sorted(
                entries_keys,
                key=lambda pair: (timeframe_nanoseconds(pair[0]) if pair[0] is not None else 0,
                                  0 if pair[1] == "last" else 1, pair[1]),
            )
            for timeframe, price_basis in sorted_keys:
                key = cap_stored.get((timeframe, price_basis))
                pointer = self.store.pointer(key) if key else None
                source_id, row, period = sources.get(timeframe, (None, None, None))
                if pointer and pointer.get("source"):
                    source_id = pointer["source"]
                    row = self.market.registry.row(source_id, instrument, kind, timeframe) \
                        if source_id in self.market.registry.entries else row
                cutoff = now - self.publish_delay(source_id, instrument, kind, timeframe)
                local = None
                if pointer and pointer["rows"]:
                    first, last = int(pointer["first"]), int(pointer["last"])
                    step = (timeframe_nanoseconds(timeframe) if timeframe is not None else None) or DAY_NS
                    plan = Plan(instrument, None, kind, key, timeframe, source_id, period)
                    gaps = self.gaps(plan, first, last + step) if period is not None and timeframe is not None else []
                    local = {"range": time_range(first, last + step), "rows": pointer["rows"],
                             "bytes": pointer["bytes"], "gaps": gaps[:200],
                             "repaired": pointer.get("repaired", [])[:200]}
                earliest = None
                if local is not None and not self.has_more_before(plan, first):
                    earliest = local["range"]["start"]
                elif period is not None:
                    earliest = str(max(period_start(period, price_basis, now), 0))
                if instrument.get("active") is False or instrument.get("delistedAt"):
                    status = "delisted"
                elif local is None:
                    status = "not_stored"
                else:
                    lock = self._locks.get(key)
                    newest = self.last_closed_open(instrument["calendarId"], timeframe, cutoff) if timeframe is not None else cutoff - DAY_NS
                    updating = self._coord.is_active(key) or (lock is not None and lock.locked())
                    status = "updating" if updating else \
                        "behind" if int(pointer["last"]) < newest else "current"
                revision = pointer["revision"] if pointer else 0
                available = {"periods": [p["timeframe"] for p in ((row or {}).get("periods") or ())],
                             "earliest": earliest, "live": (row or {}).get("live") or "none"}
                if row and row.get("priceBases"):
                    available["priceBases"] = list(row["priceBases"])
                items.append({
                    "capability": capability, "timeframe": timeframe, "priceBasis": price_basis,
                    "source": self.market.source_ref(source_id),
                    "local": local, "available": available,
                    "status": status, "problem": None, "revision": revision,
                    "publishDelay": (row or {}).get("publishDelay"), "publishedThrough": str(max(cutoff, 0)),
                })
        return items

    def window_start(self, instrument: dict, timeframe: str, end: int, count: int) -> int:
        """Where ``count`` bars before ``end`` start, at the earliest 1970: times are non-negative on the wire, and a
        chart's 10,000 weekly or monthly bars would reach back centuries (past what an int64 holds, for months)."""
        step = timeframe_nanoseconds(timeframe)
        calendar = instrument["calendarId"]
        if calendars.canonical(calendar) == calendars.CONTINUOUS and step is not None:
            aligned = end - end % step if step < DAY_NS else end - end % DAY_NS
            return max(0, aligned - count * step)
        if step is None or step >= DAY_NS:
            days = count * (step // DAY_NS if step else 31)
            return max(0, end - int(days * 1.5 + 10) * DAY_NS)
        hours = 24.0 if calendars._rule_spec(calendars.canonical(calendar)) is not None else 6.5
        per_day = max(1, int(hours * 3600 * 10**9 // step))
        return max(0, end - int((count / per_day) * 1.5 + 5) * DAY_NS)

    def local_rows(self, plan: Plan, start: int, end: int, extra: bars.Columns | None = None,
                   *, include_forming: bool = False) -> bars.Columns:
        """Stored rows of the plan's base (plus ``extra`` unwritten live rows), adjusted and aggregated."""
        series = plan.series
        if plan.kind != "bars":
            return self.store.read(plan.key, start, end)
        target = series.timeframe
        read_end = self.base_end(plan, start, end)
        raw = self.store.read(plan.key, start, read_end)
        if extra is not None and bars.length(extra):
            raw = bars.merge(raw, bars.window(extra, start, read_end))
        if not raw or not bars.length(raw):
            return {}
        if bars.inconsistent(raw).any():
            # A bar stored before the rule (MK-07) is read by the same rule a fetched one is stored by: open and close as given,
            # high and low widened just enough; the stored values stay as they are.
            raw = bars.contain(raw)
        rows = bars.window(self.render(plan, raw), start, end)
        if plan.base == target or not bars.length(rows):
            return rows
        closed = rows["close_time"] <= now_ns()
        keep = np.ones(len(closed), dtype=bool) if include_forming else closed.copy()
        # A local-only read can have just the first few days of a historical week. An unqueried
        # base slot makes that bucket incomplete. A source-confirmed no-trade span is known.
        pointer = self.store.pointer(plan.key)
        spans = pointer["spans"] if pointer else []
        for lo, hi in Spans.missing(spans, int(rows["time"][0]), int(rows["close_time"][-1])):
            for i in np.flatnonzero(closed & keep & (rows["time"] < hi) & (rows["close_time"] > lo)):
                expected, _ = calendars.bar_grid(plan.instrument["calendarId"], plan.base,
                    max(lo, int(rows["time"][i])), min(hi, int(rows["close_time"][i])), plan.key.session_scope)
                if len(expected) and not np.isin(expected, raw["time"], assume_unique=True).all():
                    keep[i] = False
        return bars.take(rows, keep)

    def render(self, plan: Plan, raw: bars.Columns) -> bars.Columns:
        """Raw base rows → the series' rows: adjust (at read time), aggregate, derive delta & streaming POC."""
        series = plan.series
        factors_args = None
        if bars.length(raw) and series.adjustment in ("split", "split_dividend"):
            daily = SeriesKey(plan.key.instrument_id, "ohlcv", "last", plan.key.session_scope, "1d")
            times, ratios, dividends = self.market.actions.factors(plan.key.instrument_id,
                daily if series.adjustment == "split_dividend" else None, plan.instrument["calendarId"],
                int(raw["time"][0]) if series.adjustmentAnchor != "earliest" else None,
                int(raw["time"][-1]) + 1 if series.adjustmentAnchor == "earliest" else None)
            factors_args = (times, ratios, dividends)
            raw = bars.adjust(raw, times, ratios, dividends, series.adjustment, series.adjustmentAnchor)
        out = bars.aggregate(raw, plan.base or series.timeframe, series.timeframe, plan.instrument["calendarId"],
                             series.sessionScope)
        if bars.length(out) and plan.kind == "bars":
            if "buyVolume" in out and "sellVolume" in out and "delta" not in out:
                out = {**out, "delta": out["buyVolume"] - out["sellVolume"]}
            micro = getattr(self.market, "microstructure", None)
            if micro is not None:
                trades_key = micro.trades_key(plan.instrument, plan.key.environment)
                t_ptr = self.store.pointer(trades_key)
                if t_ptr and t_ptr.get("rows") and t_ptr.get("first") is not None and t_ptr.get("last") is not None:
                    if int(t_ptr["last"]) >= int(out["time"][0]) and int(t_ptr["first"]) < int(out["close_time"][-1]):
                        price_mult = None
                        if factors_args is not None:
                            price_mult, _ = bars.multipliers(
                                out["time"], *factors_args, series.adjustment, series.adjustmentAnchor
                            )
                        poc = micro.compute_poc(
                            plan.instrument, out["time"], out["close_time"],
                            price_mult=price_mult, environment=plan.key.environment,
                        )
                        if not np.isnan(poc).all():
                            out = {**out, "poc": poc}
        return out

    def action_gaps(self, plan, start, end):
        end = self.base_end(plan, start, end)
        ranked = self.market.registry.rank(plan.instrument, "actions")
        if not ranked:
            return None, []
        published = self.closed_until(plan.instrument, plan.base or "1d", self.published_through(plan, now_ns()))
        gaps = self.market.actions.missing(plan.instrument["instrumentId"], max(start, 0), min(end, published))
        return ranked[0][0], gaps

    async def fill_actions(self, plan: Plan, start: int, end: int, request_limit, environment) -> None:
        # Different bar series of a stock share the same corporate-action document.
        async with self._action_locks.setdefault(plan.key.instrument_id, asyncio.Lock()):
            await self._fill_action_gaps(plan, start, end, request_limit, environment)
        if plan.series.adjustment == "split_dividend":
            await self.fill_reference_closes(plan, request_limit, start, self.base_end(plan, start, end))

    async def _fill_action_gaps(self, plan, start, end, request_limit, environment):
        instrument = plan.instrument
        source, gaps = await in_worker(self.action_gaps, plan, start, end)
        if gaps:
            target = await in_worker(self.target, instrument, environment, source)
        for gap_start, gap_end in gaps[:request_limit]:
            history = await self.market.registry.call(source, "history", target, "actions", None, "last",
                                                      gap_start, gap_end)
            revision = await in_worker(self.market.next_revision, instrument["instrumentId"])
            rows = [row for row in history.extra.get("actions", []) if int(row["exDate"]) >= 0]
            await in_worker(self.market.actions.write, instrument["instrumentId"], rows, start=gap_start,
                            end=gap_end, source=source, revision=revision)

    async def fill_reference_closes(self, plan, request_limit, start=None, end=None):
        from .actions import reference_close

        def missing():
            rows = self.market.actions.read(plan.key.instrument_id)["rows"]
            rows = self.market.actions.events(rows, start if plan.series.adjustmentAnchor != "earliest" else None,
                                              end if plan.series.adjustmentAnchor == "earliest" else None)
            days = self.market.actions.reference_days(rows, plan.instrument["calendarId"])
            if not days:
                return None, []
            series = ohlcv_series(MarketInstrument.from_wire(plan.instrument), "1d", adjustment="raw",
                                  session_scope=plan.series.sessionScope)
            daily = self.plan(plan.instrument, series, None, environment=plan.key.environment)
            pointer = self.store.pointer(daily.key)
            prices = self.store.read(daily.key) if pointer else {}
            spans = pointer["spans"] if pointer else []
            return daily, [day for day in sorted(set(days.values())) if reference_close(prices, day, spans) is None]

        daily, days = await in_worker(missing)
        if not days:
            return
        if request_limit is not None and len(days) > request_limit:
            # Fetch the whole spanning range in one request when daily history covers it.
            result = await self.fill(daily, days[0], days[-1] + DAY_NS, limit=request_limit)
            if result.problem:
                raise _problem_error(result.problem)
            return
        if len(days) > 1:
            result = await self.fill(daily, days[0], days[-1] + DAY_NS, limit=request_limit)
            if result.problem:
                raise _problem_error(result.problem)
            return
        for day in days:
            result = await self.fill(daily, day, day + DAY_NS, limit=request_limit)
            if result.problem:
                raise _problem_error(result.problem)


    def revision(self, plan: Plan) -> int:
        pointer = self.store.pointer(plan.key)
        value = pointer["revision"] if pointer else 0
        if plan.series.adjustment in ("split", "split_dividend"):
            value = max(value, self.market.actions.read(plan.key.instrument_id)["revision"])
        return value

    def has_more_before(self, plan: Plan, first: int | None) -> bool:
        if first is None:
            return False
        pointer = self.store.pointer(plan.key)
        if pointer and pointer["first"] is not None and pointer["first"] < first:
            return True
        layers = self.layers(plan, now_ns())
        if layers is None:
            return False
        # Known to be empty before (or out of every layer's reach): the source has nothing earlier to give.
        return bool(self.missing(plan, layers.reach()[0][0], first))

    def gaps(self, plan: Plan, start: int, end: int) -> list[dict]:
        """Why rows are absent in [start, end): the source confirmed none, not asked yet, or unavailable (asked and
        no layer could give it, with when it is asked again; or no layer of the source reaches it at all)."""
        end = self.base_end(plan, start, end)
        pointer = self.store.pointer(plan.key)
        spans = pointer["spans"] if pointer else []
        unavailable = pointer.get("unavailable", []) if pointer else []
        out = []
        for a, b, state in spans:
            if b <= start or a >= end:
                continue
            if state == "none":
                out.append({"start": str(max(a, start)), "end": str(min(b, end)), "reason": "source_has_none"})
        for a, b, retry, problem in unavailable:
            if a < end and start < b:
                out.append({"start": str(max(a, start)), "end": str(min(b, end)), "reason": "unavailable",
                            "retryAt": str(retry), "problem": self.waiting_text(problem, retry)})
        now = now_ns()
        layers = self.layers(plan, now)
        reach = layers.reach() if layers is not None else [(0, 2**62)]
        held = sorted(spans + [[a, b, "unavailable"] for a, b, _retry, _problem in unavailable])
        # Between the layers the source keeps (after its last file, before its API's depth) nothing can be asked.
        holes = [(reach[i][1], reach[i + 1][0]) for i in range(len(reach) - 1)]
        for a, b in Spans.missing(held, start, min(end, now)):
            for lo, hi in reach:
                if a < hi and lo < b:
                    out.append({"start": str(max(a, lo)), "end": str(min(b, hi)), "reason": "not_fetched"})
            for lo, hi in holes:
                if a < hi and lo < b:
                    out.append({"start": str(max(a, lo)), "end": str(min(b, hi)), "reason": "unavailable",
                                "retryAt": None, "problem": MarketError(
                                    "no_data", t("The source has no data here"), source_id=plan.source_id).problem()})
        out.sort(key=lambda g: int(g["start"]))
        return out

    def waiting_text(self, problem: dict, retry: int) -> dict:
        if problem["status"] in (403, 451):
            name = self.market.source_ref(problem["sourceId"])["name"]
            message = t("{Source} isn't available in your region. Change your proxy, then retry.", Source=name)
        elif problem["status"] == 402:
            message = t("{Source} needs a paid plan", Source=self.market.source_ref(problem["sourceId"])["name"])
        elif problem["code"] == "forbidden":
            message = t("Refused")
        else:
            message = t("Fills in later")
        return {**problem, "message": message, "retryAt": str(retry)}

    def waiting_problem(self, plan: Plan, start: int, end: int) -> dict | None:
        """The reason of a span in [start, end) recorded unavailable that is asked again later, if any."""
        pointer = self.store.pointer(plan.key)
        return next((self.waiting_text(problem, retry) for a, b, retry, problem in (pointer.get("unavailable", []) if pointer else [])
                     if a < end and start < b and int(retry) > now_ns()), None)


def _default_timeframe(series: MarketSeries) -> str:
    if series.timeframe:
        return series.timeframe
    return {
        "open_interest": "5m",
        "funding_rate": "8h",
        "taker_volume": "5m",
        "long_short_account_ratio": "5m",
        "top_trader_account_ratio": "5m",
        "top_trader_position_ratio": "5m",
    }.get(series.capability, "1d")


def _columns_for(series: MarketSeries) -> tuple[str, ...]:
    if series.capability == "ohlcv":
        return bars.BAR_COLUMNS
    if series.capability == "derived_value":
        return bars.DERIVED_VALUE_COLUMNS
    return ("time",)


def _rebase(series: MarketSeries, instrument: dict) -> MarketSeries:
    values = series.to_dict()
    values.pop("seriesId")
    values["instrumentId"] = instrument["instrumentId"]
    return MarketSeries.from_wire(values)


def _problem_error(problem: dict) -> MarketError:
    from .network import localize_problem
    return MarketError(problem["code"], localize_problem(problem), source_id=problem.get("sourceId"),
                       status=problem.get("status"), retry_at=int(problem["retryAt"]) if problem.get("retryAt") else None)


__all__ = ["Data", "Plan", "Fill", "problem_of", "MarketInstrument"]
