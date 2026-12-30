"""Pure read-only planning and time-window decisions for Market series reads, fills, capabilities, and upgrades.

``Planner`` performs zero network IO and reads only ``Registry``, ``Store.pointer``, and ``IdentityStore``.
Every Market subsystem (``Data``, ``capabilities``, ``admin.moves``, ``jobs.estimate_fetch``) consumes the
same immutable ``FetchPlan`` produced by ``Planner``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import is_sub_minute_timeframe, timeframe_divides, timeframe_nanoseconds
from vocabulary.instruments import MarketSeries

from . import bars, calendars, derived
from .common import DAY_NS, NS, MarketError, iso_of_ns
from .common import now_ns as _common_now_ns
from .planner import Layers
from .routing import duration_ns, period_reaches, period_start
from .store import SeriesKey, Spans

MINUTE_NS = 60 * NS
PRICE_KINDS = {"ohlcv": "bars"}
SERIES_CAPABILITIES = {
    "funding_rate",
    "open_interest",
    "liquidations",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "option_metrics",
    "quotes",
    "trades",
    "order_book",
    "derived_value",
}
_DEFAULT_CALENDARS: dict[str, str] = {
    "CN": "XSHG",
    "US": "XNYS",
    "HK": "XHKG",
    "TW": "XTAI",
    "FX": calendars.FX_24_5,
}


@dataclass(frozen=True)
class FetchPlan:
    """Immutable planning decision for one series read or fetch."""

    instrument: dict
    series: MarketSeries | None
    kind: str
    key: SeriesKey
    base: str | None
    source_id: str | None
    period: dict | None
    derived_asset: str | None = None
    derived_binding: str | None = None
    publish_delay_text: str | None = None
    replace_source: str | None = None
    conflict: dict[str, Any] | None = None
    selection_reason: str | None = None
    paid_tier: bool = False
    pinned: bool = False

    @property
    def base_period(self) -> dict | None:
        return self.period

    @property
    def depth_conflict(self) -> dict[str, Any] | None:
        return self.conflict


Plan = FetchPlan


def kind_of(capability: str) -> str:
    return PRICE_KINDS.get(capability, capability)


def _default_timeframe(series: MarketSeries) -> str:
    if series.timeframe:
        return series.timeframe
    return {
        "open_interest": "5m",
        "funding_rate": "8h",
        "liquidations": "1h",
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
    if series.capability == "liquidations":
        return bars.LIQUIDATION_TICK_COLUMNS if series.timeframe is None else bars.LIQUIDATION_SYNTH_COLUMNS
    return ("time",)


def _rebase(series: MarketSeries, instrument: dict) -> MarketSeries:
    values = series.to_dict()
    values.pop("seriesId")
    values["instrumentId"] = instrument["instrumentId"]
    return MarketSeries.from_wire(values)


def _problem_error(problem: dict) -> MarketError:
    from .network import localize_problem

    return MarketError(
        problem["code"],
        localize_problem(problem),
        source_id=problem.get("sourceId"),
        status=problem.get("status"),
        retry_at=int(problem["retryAt"]) if problem.get("retryAt") else None,
        remedy=problem.get("remedy"),
    )


def _is_subminute(timeframe: str | None) -> bool:
    return bool(timeframe) and is_sub_minute_timeframe(timeframe)


def _historical_trades_row_ok(market, sid: str, record: dict[str, Any], cov_row: dict[str, Any]) -> bool:
    entry = market.registry.entries.get(sid)
    if entry is not None and not entry.source.supports_historical_download(sid, record, "trades"):
        return False
    periods = cov_row.get("periods") or []
    if not periods:
        return False
    first_depth = str(periods[0].get("depth") or "")
    return not (first_depth == "P1D" and not periods[0].get("archives"))


class Planner:
    """Pure read-only source planner, conflict detector, capability prober, and window calculator."""

    def __init__(self, market, *, clock: Callable[[], int] = _common_now_ns):
        self.market = market
        self.store = market.store
        self.registry = market.registry
        self._clock = clock

    def now(self) -> int:
        return self._clock()

    def is_disabled_source(self, source_id: str | None) -> bool:
        if not source_id or source_id.startswith("import:"):
            return False
        return source_id in self.registry.entries and self.registry.role(source_id) == "disabled"

    def is_paid_tier(self, source_id: str | None) -> bool:
        if not source_id or source_id.startswith("import:"):
            return False
        entry = self.registry.entries.get(source_id)
        return self.registry.is_paid_tier(entry) if entry is not None else False

    def is_unkeyed_paid(self, source_id: str | None) -> bool:
        if not source_id or source_id.startswith("import:"):
            return False
        entry = self.registry.entries.get(source_id)
        return self.registry.is_unkeyed_paid(entry) if entry is not None else False

    def _make_plan(
        self,
        instrument: dict,
        series: MarketSeries | None,
        kind: str,
        key: SeriesKey,
        base: str | None,
        source_id: str | None,
        period: dict | None,
        **extra: Any,
    ) -> FetchPlan:
        return FetchPlan(
            instrument,
            series,
            kind,
            key,
            base,
            source_id,
            period,
            paid_tier=self.is_paid_tier(source_id),
            **extra,
        )

    def _best_period_for(
        self,
        source_id: str,
        instrument: dict,
        kind: str,
        target_tf: str | None,
        price_basis: str,
        start: int | None,
        now: int,
    ) -> dict | None:
        if source_id not in self.registry.entries:
            return None
        if kind != "bars":
            gran = ("tick" if target_tf is None else "periodic") if kind == "liquidations" else None
            periods = self.registry.periods(source_id, instrument, kind, granularity=gran)
            if not periods:
                return None
            if target_tf is not None:
                exact = next((p for p in periods if p.get("timeframe") == target_tf), None)
                if exact is not None:
                    return exact
                if kind == "liquidations":
                    target_ns = timeframe_nanoseconds(target_tf)
                    dividing = [
                        p for p in periods
                        if p.get("timeframe")
                        and (p_ns := timeframe_nanoseconds(p["timeframe"])) is not None
                        and target_ns is not None
                        and p_ns <= target_ns
                        and target_ns % p_ns == 0
                    ]
                    if not dividing:
                        return None
                    dividing.sort(key=lambda p: timeframe_nanoseconds(p["timeframe"]) or 0, reverse=True)
                    return dividing[0]
            return periods[0]
        if target_tf is not None and not bars.is_intraday(target_tf):
            return self.period_of(source_id, instrument, "1d")
        periods = [
            p
            for p in self.registry.periods(source_id, instrument, kind)
            if bars.is_intraday(p["timeframe"])
            and (target_tf is None or bars.divides(p["timeframe"], target_tf, instrument["calendarId"]))
        ]
        if not periods:
            return None
        periods.sort(key=lambda p: timeframe_nanoseconds(p["timeframe"]) or 0, reverse=True)
        chosen = next(
            (p for p in periods if start is None or period_start(p, price_basis, now) <= start),
            None,
        )
        if chosen is None and start is not None:
            chosen = next((p for p in periods if period_reaches(p, price_basis, start, now)), None)
        if chosen is None:
            chosen = min(periods, key=lambda p: period_start(p, price_basis, now))
        return chosen

    def _build_depth_conflict(
        self,
        instrument: dict,
        kind: str,
        timeframe: str | None,
        start: int,
        pref_sid: str,
        pref_earliest: int,
        deeper_sid: str,
        deeper_earliest: int,
    ) -> dict[str, Any]:
        pref_entry = self.registry.entries[pref_sid]
        deeper_entry = self.registry.entries[deeper_sid]
        pref_ref = self.market.source_ref(pref_sid) or {"sourceId": pref_sid, "name": pref_sid}
        deeper_ref = self.market.source_ref(deeper_sid) or {"sourceId": deeper_sid, "name": deeper_sid}
        pref_date = (iso_of_ns(max(pref_earliest, 0)) or "")[:10]
        return {
            "code": "source_depth_conflict",
            "instrumentId": instrument["instrumentId"],
            "symbol": instrument.get("symbol"),
            "kind": kind,
            "timeframe": timeframe,
            "requestedStart": str(start),
            "preferredSource": {
                "sourceId": pref_sid,
                "name": pref_ref["name"],
                "earliest": str(max(pref_earliest, 0)),
                "paid": bool(pref_entry.descriptor.get("paid")),
                "usageBilled": self.registry.is_usage_billed(pref_entry),
            },
            "deeperSource": {
                "sourceId": deeper_sid,
                "name": deeper_ref["name"],
                "earliest": str(max(deeper_earliest, 0)),
                "paid": bool(deeper_entry.descriptor.get("paid")),
                "usageBilled": self.registry.is_usage_billed(deeper_entry),
            },
            "options": [
                {
                    "id": "keep_preferred_trim_start",
                    "sourceId": pref_sid,
                    "start": str(max(pref_earliest, 0)),
                    "label": t("Keep {source} (from {date})", source=pref_ref["name"], date=pref_date),
                },
                {
                    "id": "use_deeper_free",
                    "sourceId": deeper_sid,
                    "start": str(start),
                    "label": t("Use {source} for full range", source=deeper_ref["name"]),
                },
            ],
        }

    def _resolve_fresh_source(
        self,
        instrument: dict,
        kind: str,
        target_tf: str | None,
        price_basis: str,
        start: int | None,
        ranked: list[tuple[str, dict]],
        now: int,
        *,
        conflict_policy: str = "keep_preferred",
    ) -> tuple[str | None, dict | None, dict[str, Any] | None, str | None]:
        """Choose source + period for an uncached series, handling supplement step-in and depth conflicts."""
        if not ranked:
            return None, None, None, None
        candidates: list[tuple[str, dict]] = []
        for sid, _row in ranked:
            period = self._best_period_for(sid, instrument, kind, target_tf, price_basis, start, now)
            if period is not None:
                candidates.append((sid, period))
        if not candidates:
            return ranked[0][0], None, None, None
        top_sid, top_period = candidates[0]
        if start is None or period_reaches(top_period, price_basis, start, now):
            return top_sid, top_period, None, None

        top_earliest = period_start(top_period, price_basis, now)
        top_paid = self.is_paid_tier(top_sid)
        deeper = next(
            (
                (sid, period, period_start(period, price_basis, now))
                for sid, period in candidates[1:]
                if not self.is_unkeyed_paid(sid)
                and period_reaches(period, price_basis, start, now)
                and period_start(period, price_basis, now) < top_earliest
                and (not top_paid or not self.is_paid_tier(sid))
            ),
            None,
        )
        if deeper is None:
            return top_sid, top_period, None, None
        deeper_sid, deeper_period, deeper_earliest = deeper

        if not top_paid:
            return deeper_sid, deeper_period, None, None

        conflict = self._build_depth_conflict(
            instrument, kind, target_tf, start, top_sid, top_earliest, deeper_sid, deeper_earliest
        )
        if conflict_policy == "prefer_deeper":
            pref_name = (self.market.source_ref(top_sid) or {"name": top_sid})["name"]
            deeper_name = (self.market.source_ref(deeper_sid) or {"name": deeper_sid})["name"]
            reason = t(
                "Used {deeper} instead of {preferred} (starts {date}) to cover requested range",
                deeper=deeper_name,
                preferred=pref_name,
                date=(iso_of_ns(max(top_earliest, 0)) or "")[:10],
            )
            return deeper_sid, deeper_period, conflict, reason
        if conflict_policy == "report":
            return top_sid, top_period, conflict, None
        return top_sid, top_period, None, None

    def _check_shallow_upgrade(
        self,
        instrument: dict,
        kind: str,
        target_tf: str | None,
        price_basis: str,
        start: int | None,
        pointer: dict,
        ranked: list[tuple[str, dict]],
        now: int,
    ) -> tuple[str, dict] | None:
        """When a shallow free cache blocks a deeper request, find a deeper source for atomic whole-series replacement."""
        if start is None:
            return None
        ptr_src = pointer.get("source")
        if not ptr_src or ptr_src.startswith("import:") or self.is_paid_tier(ptr_src):
            return None
        ptr_period = self._best_period_for(ptr_src, instrument, kind, target_tf, price_basis, start, now)
        if ptr_period is not None and period_reaches(ptr_period, price_basis, start, now):
            return None
        ptr_first = pointer.get("first")
        for sid, _row in ranked:
            if sid == ptr_src or self.is_unkeyed_paid(sid):
                continue
            cand_period = self._best_period_for(sid, instrument, kind, target_tf, price_basis, start, now)
            if cand_period is None or not period_reaches(cand_period, price_basis, start, now):
                continue
            if ptr_first is not None and period_start(cand_period, price_basis, now) > int(ptr_first):
                continue
            return sid, cand_period
        return None

    def _history_sources(self, instrument: dict, kind: str, timeframe: str | None) -> list[tuple[str, dict]]:
        """Prefer Baostock for fresh mainland daily bars, without overriding pinned or cached sources."""
        gran = ("tick" if timeframe is None else "periodic") if kind == "liquidations" else None
        ranked = self.registry.rank(instrument, kind, timeframe, granularity=gran)
        if (kind == "bars" and timeframe == "1d" and instrument.get("venueId") == "CN"
                and instrument.get("assetClass") == "equity" and instrument["symbol"].endswith((".SH", ".SZ"))
                and ranked and ranked[0][0] in ("sina", "yfinance")):
            return sorted(ranked, key=lambda item: item[0] != "baostock")
        return ranked

    def source_for(self, instrument: dict, kind: str, timeframe: str | None, key: SeriesKey | None) -> str | None:
        """The series keeps the source holding its rows (unless disabled: offline read-only); else best ranked."""
        ranked = self._history_sources(instrument, kind, timeframe)
        best = ranked[0][0] if ranked else None
        if key is not None:
            pointer = self.store.pointer(key)
            if pointer and pointer.get("source") and pointer["parts"]:
                ptr_src = pointer["source"]
                if self.is_disabled_source(ptr_src):
                    return None
                return ptr_src
        return best

    def resolve_instrument(self, value_inst: dict, series: MarketSeries) -> dict:
        if series.capability == "derived_value" and series.provider and series.key:
            if derived.is_global_instrument(value_inst, series.provider, series.key):
                return derived.global_instrument_wire(series.provider, series.key)
            if derived.is_synthetic_asset_instrument(value_inst):
                return value_inst
        return self.market.instrument_record(value_inst)

    def _plan_derived(self, instrument: dict, series: MarketSeries, environment: str) -> FetchPlan:
        provider = derived.validate_derived_id(series.provider, "provider")
        mkey = derived.validate_derived_id(series.key, "key")
        target_tf = series.timeframe
        resolved = self.registry.resolve_derived(instrument, provider, mkey, target_tf)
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
            entry = self.registry.entries.get(resolved.source_id)
            supports_history = entry is not None and "history" in entry.descriptor.get("supports", ())
            plan_inst = (
                derived.global_instrument_wire(provider, mkey)
                if resolved.binding == "global"
                else instrument
            )
            return self._make_plan(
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
                    return self._make_plan(
                        plan_inst, series, "derived_value", stored_key, stored_key.timeframe, None, None,
                        derived_binding=binding,
                    )

        fallback_id = (
            derived.global_storage_id(provider)
            if derived.is_global_instrument(instrument, provider, mkey)
            else instrument["instrumentId"]
        )
        fallback_key = SeriesKey(
            fallback_id, "derived_value", "last", "all", target_tf, None, environment, provider=provider, key=mkey
        )
        return self._make_plan(instrument, series, "derived_value", fallback_key, target_tf, None, None)

    def _resolve_override_replace(self, key: SeriesKey, source_override: str, replace_source: bool) -> str | None:
        pointer = self.store.pointer(key)
        old_src = pointer.get("source") if (pointer and pointer.get("parts")) else None
        if not old_src or old_src == source_override:
            return None
        if replace_source:
            return old_src
        old_name = (self.market.source_ref(old_src) or {"name": old_src})["name"]
        new_name = (self.market.source_ref(source_override) or {"name": source_override})["name"]
        raise MarketError(
            "conflict",
            t(
                "Series is already stored from {current}; set replaceSource=true to switch to {target}",
                current=old_name,
                target=new_name,
            ),
            source_id=source_override,
            details={"currentSource": old_src, "targetSource": source_override},
        )

    def _plan_with_override(
        self,
        instrument: dict,
        series: MarketSeries,
        kind: str,
        target_tf: str | None,
        start: int | None,
        environment: str,
        source_override: str,
        *,
        replace_source: bool = False,
    ) -> FetchPlan:
        entry = self.registry.entry(source_override)
        if not self.registry.usable(entry):
            if self.registry.role(source_override) == "disabled":
                raise MarketError(
                    "source_unavailable",
                    t("Data source {source} is disabled", source=entry.descriptor.get("name") or source_override),
                    source_id=source_override,
                )
            raise MarketError(
                "source_unavailable",
                t("Data source {source} is not ready", source=entry.descriptor.get("name") or source_override),
                source_id=source_override,
            )
        now = self.now()
        if kind != "bars":
            eff_tf = None if kind in ("trades", "quotes") else target_tf
            period = self._best_period_for(source_override, instrument, kind, eff_tf, series.priceBasis, start, now)
            if period is None and kind in ("quotes", "trades", "order_book", "funding_rate", "open_interest", "liquidations"):
                raise MarketError(
                    "unsupported",
                    t(
                        "{source} does not provide {kind} for {symbol}",
                        source=entry.descriptor.get("name") or source_override,
                        kind=kind,
                        symbol=instrument["symbol"],
                    ),
                    source_id=source_override,
                )
            store_tf = (period.get("timeframe") if period else eff_tf) if (kind == "liquidations" and eff_tf is not None) else eff_tf
            key = self._key(instrument, series, store_tf, environment)
            rep = self._resolve_override_replace(key, source_override, replace_source)
            base = None if (kind == "liquidations" and eff_tf is None) else (store_tf or (period.get("timeframe") if period else None))
            return self._make_plan(instrument, series, kind, key, base, source_override, period, replace_source=rep)
        period = self._best_period_for(source_override, instrument, "bars", target_tf, series.priceBasis, start, now)
        if period is None:
            raise MarketError(
                "unsupported",
                t(
                    "{source} does not provide {target_tf} bars for {symbol}",
                    source=entry.descriptor.get("name") or source_override,
                    target_tf=target_tf,
                    symbol=instrument["symbol"],
                ),
                source_id=source_override,
            )
        base_tf = period["timeframe"]
        key = self._key(instrument, series, base_tf, environment)
        rep = self._resolve_override_replace(key, source_override, replace_source)
        return self._make_plan(instrument, series, kind, key, base_tf, source_override, period, replace_source=rep)

    def _plan_non_bars(
        self,
        instrument: dict,
        series: MarketSeries,
        kind: str,
        target_tf: str | None,
        start: int | None,
        environment: str,
        now: int,
        *,
        local_only: bool,
        replace_source: bool,
        conflict_policy: str,
    ) -> FetchPlan:
        if kind in ("trades", "quotes"):
            target_tf = None
        gran = ("tick" if target_tf is None else "periodic") if kind == "liquidations" else None
        key = self._key(instrument, series, target_tf, environment)
        pointer = self.store.pointer(key)
        ranked = self._history_sources(instrument, kind, target_tf)
        if pointer and pointer.get("source") and pointer["parts"] and not replace_source:
            ptr_src = pointer["source"]
            if self.is_disabled_source(ptr_src):
                return self._make_plan(instrument, series, kind, key, target_tf, None, None)
            if not local_only:
                upgrade = self._check_shallow_upgrade(
                    instrument, kind, target_tf, series.priceBasis, start, pointer, ranked, now
                )
                if upgrade is not None:
                    up_sid, up_period = upgrade
                    up_tf = up_period.get("timeframe") if up_period else target_tf
                    base = (
                        None
                        if (kind == "liquidations" and target_tf is None)
                        else (up_tf if (kind == "liquidations" and target_tf is not None and up_tf) else (target_tf or up_tf))
                    )
                    up_key = self._key(instrument, series, base, environment) if (kind == "liquidations" and target_tf is not None) else key
                    return self._make_plan(instrument, series, kind, up_key, base, up_sid, up_period, replace_source=ptr_src)
            period = self._best_period_for(ptr_src, instrument, kind, target_tf, series.priceBasis, start, now)
            base = None if (kind == "liquidations" and target_tf is None) else (target_tf or (period.get("timeframe") if period else None))
            return self._make_plan(instrument, series, kind, key, base, ptr_src, period)
        source, period, conflict, reason = self._resolve_fresh_source(
            instrument, kind, target_tf, series.priceBasis, start, ranked, now, conflict_policy=conflict_policy
        )
        if source is None:
            source = self.source_for(instrument, kind, target_tf, key)
        store_tf = (period.get("timeframe") if period else target_tf) if (kind == "liquidations" and target_tf is not None) else target_tf
        if store_tf != target_tf:
            key = self._key(instrument, series, store_tf, environment)
            pointer = self.store.pointer(key)
        base = None if (kind == "liquidations" and target_tf is None) else (store_tf or (period.get("timeframe") if period else None))
        old_src = pointer.get("source") if (replace_source and pointer and pointer.get("parts")) else None
        rep = old_src if (old_src and old_src != source) else None
        return self._make_plan(
            instrument, series, kind, key, base, source, period,
            replace_source=rep, conflict=conflict, selection_reason=reason,
        )

    def _plan_daily_bars(
        self,
        instrument: dict,
        series: MarketSeries,
        kind: str,
        start: int | None,
        environment: str,
        now: int,
        *,
        local_only: bool,
        replace_source: bool,
        conflict_policy: str,
    ) -> FetchPlan | None:
        key = self._key(instrument, series, "1d", environment)
        pointer = self.store.pointer(key)
        ranked = self._history_sources(instrument, kind, "1d")
        if pointer and pointer.get("source") and pointer["parts"] and not replace_source:
            ptr_src = pointer["source"]
            if self.is_disabled_source(ptr_src):
                return self._make_plan(instrument, series, kind, key, "1d", None, None)
            if not local_only:
                upgrade = self._check_shallow_upgrade(
                    instrument, kind, "1d", series.priceBasis, start, pointer, ranked, now
                )
                if upgrade is not None:
                    up_sid, up_period = upgrade
                    return self._make_plan(instrument, series, kind, key, "1d", up_sid, up_period, replace_source=ptr_src)
            return self._make_plan(instrument, series, kind, key, "1d", ptr_src, self.period_of(ptr_src, instrument, "1d"))
        source, period, conflict, reason = self._resolve_fresh_source(
            instrument, kind, "1d", series.priceBasis, start, ranked, now, conflict_policy=conflict_policy
        )
        if source is None:
            source = self.source_for(instrument, kind, "1d", key)
        if source is None and calendars.canonical(instrument["calendarId"]) == calendars.CONTINUOUS:
            return None
        old_src = pointer.get("source") if (replace_source and pointer and pointer.get("parts")) else None
        rep = old_src if (old_src and old_src != source) else None
        return self._make_plan(
            instrument, series, kind, key, "1d", source, period,
            replace_source=rep, conflict=conflict, selection_reason=reason,
        )

    def _reconcile_intraday_cache(
        self,
        instrument: dict,
        series: MarketSeries,
        kind: str,
        base_tf: str,
        key: SeriesKey,
        source: str,
        chosen: dict | None,
        conflict,
        reason,
        start: int | None,
        ranked: list,
        environment: str,
        now: int,
        *,
        replace_source: bool,
    ) -> FetchPlan:
        pointer = self.store.pointer(key)
        rep_src: str | None = None
        if pointer and pointer.get("source") and pointer["parts"] and not replace_source:
            ptr_src = pointer["source"]
            if self.is_disabled_source(ptr_src):
                return self._make_plan(instrument, series, kind, key, base_tf, None, None)
            if ptr_src != source:
                upgrade = self._check_shallow_upgrade(
                    instrument, kind, base_tf, series.priceBasis, start, pointer, ranked, now
                )
                if upgrade is not None:
                    source, chosen = upgrade
                    if chosen["timeframe"] == base_tf:
                        rep_src = ptr_src
                    else:
                        base_tf = chosen["timeframe"]
                        key = self._key(instrument, series, base_tf, environment)
                        new_ptr = self.store.pointer(key)
                        rep_src = (
                            new_ptr.get("source")
                            if new_ptr and new_ptr.get("parts") and new_ptr.get("source") != source
                            else None
                        )
                else:
                    source = ptr_src
                    chosen = self.period_of(ptr_src, instrument, base_tf)
                    conflict, reason = None, None
        elif replace_source and pointer and pointer.get("parts") and pointer.get("source") != source:
            rep_src = pointer.get("source")
        return self._make_plan(
            instrument, series, kind, key, base_tf, source, chosen,
            replace_source=rep_src, conflict=conflict, selection_reason=reason,
        )

    def _plan_intraday_bars(
        self,
        instrument: dict,
        series: MarketSeries,
        kind: str,
        target_tf: str,
        start: int | None,
        environment: str,
        now: int,
        *,
        local_only: bool,
        replace_source: bool,
        conflict_policy: str,
    ) -> FetchPlan:
        local = [
            candidate
            for candidate in self._local_bases(instrument, series, environment)
            if bars.divides(candidate, target_tf, instrument["calendarId"])
        ]
        if local_only and local:
            local.sort(key=lambda tf: timeframe_nanoseconds(tf) or 0, reverse=True)
            if start is not None:
                for base in local:
                    ptr = self.store.pointer(self._key(instrument, series, base, environment))
                    if ptr and ptr["first"] is not None and ptr["first"] <= start:
                        return self._plan_base(instrument, series, base, environment)
            return self._plan_base(instrument, series, local[0], environment)
        tf_query = target_tf if bars.is_intraday(target_tf) else "intraday"
        ranked = self.registry.rank(instrument, kind, tf_query)
        source, chosen, conflict, reason = self._resolve_fresh_source(
            instrument, kind, target_tf if bars.is_intraday(target_tf) else None,
            series.priceBasis, start, ranked, now, conflict_policy=conflict_policy,
        )
        if source is None:
            if local:
                return self._plan_base(instrument, series, max(local, key=lambda tf: timeframe_nanoseconds(tf) or 0), environment)
            return self._make_plan(
                instrument, series, kind, self._key(instrument, series, target_tf, environment), target_tf, None, None
            )
        if chosen is None:
            raise MarketError(
                "unsupported",
                t("No source gives {target_tf} bars for {symbol}", target_tf=target_tf, symbol=instrument["symbol"]),
            )
        base_tf = chosen["timeframe"]
        key = self._key(instrument, series, base_tf, environment)
        return self._reconcile_intraday_cache(
            instrument, series, kind, base_tf, key, source, chosen, conflict, reason,
            start, ranked, environment, now, replace_source=replace_source,
        )

    def _has_stored_data(self, key: SeriesKey) -> bool:
        pointer = self.store.pointer(key)
        return bool(pointer and (pointer.get("parts") or pointer.get("rows")))

    def _plan_import(
        self,
        instrument: dict,
        series: MarketSeries,
        kind: str,
        target_tf: str | None,
        environment: str,
    ) -> FetchPlan:
        source_id = f"import:{series.importId}"
        scopes = (series.sessionScope, "regular") if series.sessionScope == "continuous" else (series.sessionScope,)
        for scope in scopes:
            exact_key = SeriesKey(
                instrument["instrumentId"],
                series.capability,
                series.priceBasis,
                scope,
                target_tf,
                series.importId,
                environment,
            )
            if self._has_stored_data(exact_key):
                return self._make_plan(instrument, series, kind, exact_key, target_tf, source_id, None)

        if kind == "bars":
            bar_target = target_tf or "1d"
            all_keys = self.store.keys(instrument["instrumentId"], environment=environment)
            for scope in scopes:
                dividing = [
                    k
                    for k in all_keys
                    if k.capability == series.capability
                    and k.price_basis == series.priceBasis
                    and k.session_scope == scope
                    and k.import_id == series.importId
                    and k.timeframe is not None
                    and timeframe_divides(k.timeframe, bar_target, continuous=True)
                    and self._has_stored_data(k)
                ]
                if dividing:
                    best = max(dividing, key=lambda k: timeframe_nanoseconds(k.timeframe) or 0)
                    return self._make_plan(instrument, series, kind, best, best.timeframe, source_id, None)

        default_key = SeriesKey(
            instrument["instrumentId"],
            series.capability,
            series.priceBasis,
            series.sessionScope,
            target_tf,
            series.importId,
            environment,
        )
        return self._make_plan(instrument, series, kind, default_key, target_tf, source_id, None)

    def plan(
        self,
        instrument: dict,
        series: MarketSeries,
        start: int | None,
        *,
        local_only: bool = False,
        environment: str = "production",
        source_override: str | None = None,
        replace_source: bool = False,
        conflict_policy: str = "keep_preferred",
    ) -> FetchPlan:
        kind = kind_of(series.capability)
        target_tf = series.timeframe
        if series.importId:
            return self._plan_import(instrument, series, kind, target_tf, environment)
        if kind == "derived_value":
            return self._plan_derived(instrument, series, environment)
        if source_override is not None and not local_only:
            return replace(self._plan_with_override(
                instrument, series, kind, target_tf, start, environment, source_override,
                replace_source=replace_source,
            ), pinned=True)
        now = self.now()
        if kind != "bars":
            return self._plan_non_bars(
                instrument, series, kind, target_tf, start, environment, now,
                local_only=local_only, replace_source=replace_source, conflict_policy=conflict_policy,
            )
        bar_tf = target_tf or "1d"
        if not bars.is_intraday(bar_tf):
            daily_plan = self._plan_daily_bars(
                instrument, series, kind, start, environment, now,
                local_only=local_only, replace_source=replace_source, conflict_policy=conflict_policy,
            )
            if daily_plan is not None:
                return daily_plan
        return self._plan_intraday_bars(
            instrument, series, kind, bar_tf, start, environment, now,
            local_only=local_only, replace_source=replace_source, conflict_policy=conflict_policy,
        )

    def fallback_to_cached_source(
        self,
        instrument: dict,
        series: MarketSeries,
        current: FetchPlan,
        start: int | None,
    ) -> FetchPlan | None:
        """Restore the existing free cached source when a shallow upgrade to a usage-billed source hits 402."""
        cached_sid = current.replace_source
        if not cached_sid:
            return None
        if self.is_disabled_source(cached_sid):
            return self._make_plan(instrument, series, current.kind, current.key, current.base, None, None)
        entry = self.registry.entries.get(cached_sid)
        if entry is None or self.registry.is_usage_billed(entry):
            return None
        now = self.now()
        target_tf = current.base if current.kind == "bars" else (None if current.kind in ("trades", "quotes") else current.base)
        period = self._best_period_for(cached_sid, instrument, current.kind, target_tf, series.priceBasis, start, now)
        if period is None and current.kind == "bars" and current.base:
            period = self.period_of(cached_sid, instrument, current.base)
        return self._make_plan(instrument, series, current.kind, current.key, current.base, cached_sid, period)

    def _free_fallback_non_bars(
        self,
        instrument: dict,
        series: MarketSeries,
        current: FetchPlan,
        start: int | None,
        tried_sources: set[str],
        now: int,
    ) -> FetchPlan | None:
        eff_tf = None if current.kind in ("trades", "quotes") else series.timeframe
        gran = ("tick" if eff_tf is None else "periodic") if current.kind == "liquidations" else None
        ranked = self.registry.rank(instrument, current.kind, eff_tf, history=True, granularity=gran)
        for sid, _row in ranked:
            if sid in tried_sources or self.is_unkeyed_paid(sid):
                continue
            entry = self.registry.entries.get(sid)
            if entry is None or self.registry.is_usage_billed(entry):
                continue
            period = self._best_period_for(sid, instrument, current.kind, eff_tf, series.priceBasis, start, now)
            if period is None and current.kind in ("quotes", "trades", "order_book", "funding_rate", "open_interest", "liquidations"):
                continue
            store_tf = (period.get("timeframe") if period else eff_tf) if (current.kind == "liquidations" and eff_tf is not None) else eff_tf
            base = None if (current.kind == "liquidations" and eff_tf is None) else (store_tf or (period.get("timeframe") if period else None))
            key = self._key(instrument, series, store_tf, current.key.environment)
            return self._make_plan(instrument, series, current.kind, key, base, sid, period)
        return None

    def free_fallback_plan(
        self,
        instrument: dict,
        series: MarketSeries,
        current: FetchPlan,
        start: int | None,
        tried_sources: set[str],
    ) -> FetchPlan | None:
        """Fallback to the next usable non-usage-billed source when a supplement usage-billed source hits 402."""
        now = self.now()
        if current.kind != "bars":
            return self._free_fallback_non_bars(instrument, series, current, start, tried_sources, now)
        target_tf = series.timeframe
        tf_query = "1d" if (target_tf and not bars.is_intraday(target_tf)) else (target_tf or "1d")
        ranked = self.registry.rank(instrument, current.kind, tf_query, history=True)
        for sid, _row in ranked:
            if sid in tried_sources or self.is_unkeyed_paid(sid):
                continue
            entry = self.registry.entries.get(sid)
            if entry is None or self.registry.is_usage_billed(entry):
                continue
            eff_target = target_tf or "1d"
            if not bars.is_intraday(eff_target):
                period = self.period_of(sid, instrument, "1d")
                if period is None:
                    continue
                key = self._key(instrument, series, "1d", current.key.environment)
                return self._make_plan(instrument, series, current.kind, key, "1d", sid, period)
            periods = [
                p
                for p in self.registry.periods(sid, instrument, current.kind)
                if bars.is_intraday(p["timeframe"]) and bars.divides(p["timeframe"], eff_target, instrument["calendarId"])
            ]
            if not periods:
                continue
            periods.sort(key=lambda p: timeframe_nanoseconds(p["timeframe"]) or 0, reverse=True)
            basis = series.priceBasis
            chosen = next((p for p in periods if start is None or period_start(p, basis, now) <= start), None)
            if chosen is None:
                chosen = min(periods, key=lambda p: period_start(p, basis, now))
            key = self._key(instrument, series, chosen["timeframe"], current.key.environment)
            return self._make_plan(instrument, series, current.kind, key, chosen["timeframe"], sid, chosen)
        return None

    # ── shared capability / upgrade / eligibility queries ──────────────────

    def probe_bars(
        self,
        instrument: dict[str, Any],
        timeframe: str,
        calendar_id: str,
        now: int,
        *,
        price_basis: str = "last",
    ) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
        """Single source of truth for bar-timeframe capability probing (mirrors ``plan()``)."""
        intraday = bars.is_intraday(timeframe)
        if not intraday:
            for sid, cov_row in self.registry.rank(instrument, "bars", "1d", history=True, price_basis=price_basis):
                period = self.period_of(sid, instrument, "1d")
                if period is not None:
                    return sid, period, cov_row
            if calendars.canonical(calendar_id) != calendars.CONTINUOUS:
                return None
        for sid, cov_row in self.registry.rank(
            instrument, "bars", timeframe if intraday else "1m", history=True, price_basis=price_basis,
        ):
            dividing = [
                p
                for p in self.registry.periods(sid, instrument, "bars")
                if bars.is_intraday(p["timeframe"]) and bars.divides(p["timeframe"], timeframe, calendar_id)
            ]
            if dividing:
                return sid, min(dividing, key=lambda p: period_start(p, price_basis, now)), cov_row
        return None

    def _background_move_for(self, key: SeriesKey, now: int) -> tuple[SeriesKey, dict, str, str] | None:
        pointer = self.store.pointer(key)
        if not pointer or not pointer.get("source") or not pointer["parts"]:
            return None
        old_source = pointer["source"]
        if self.is_disabled_source(old_source):
            return None
        old_entry = self.registry.entries.get(old_source)
        if old_entry is not None and self.registry.is_usage_billed(old_entry):
            return None
        record = self.market.identity.record(key.instrument_id)
        if record is None:
            return None
        best = next(
            (
                (sid, period)
                for sid, row in self.registry.rank(record, "bars", key.timeframe)
                for period in (row.get("periods") or ())
                if period["timeframe"] == key.timeframe
            ),
            None,
        )
        if best is None or best[0] == old_source:
            return None
        new_source, period = best
        new_entry = self.registry.entries.get(new_source)
        if new_entry is None or self.registry.is_usage_billed(new_entry):
            return None
        if self.is_paid_tier(old_source) and not self.is_paid_tier(new_source):
            return None
        if pointer.get("first") is None or period_start(period, key.price_basis, now) > int(pointer["first"]):
            return None
        return key, record, old_source, new_source

    def plan_background_moves(self, now: int | None = None) -> list[tuple[SeriesKey, dict, str, str]]:
        """Compute safe background source upgrades without overwriting paid data or truncating depth."""
        now_val = self.now() if now is None else now
        moves: list[tuple[SeriesKey, dict, str, str]] = []
        for key in self.store.keys(environment=None):
            if key.import_id or key.capability != "ohlcv":
                continue
            move = self._background_move_for(key, now_val)
            if move is not None:
                moves.append(move)
        return moves

    def _dataset_source_candidates(
        self,
        sample_record: dict[str, Any],
        lookup: str,
        timeframe: str | None,
        cal_id: str,
    ) -> list[tuple[str, dict[str, Any]]]:
        if lookup != "bars":
            eff_tf = None if lookup in ("trades", "quotes") else timeframe
            gran = ("tick" if eff_tf is None else "periodic") if lookup == "liquidations" else None
            return list(self.registry.rank(sample_record, lookup, eff_tf, history=True, granularity=gran))
        target_tf = timeframe or "1d"
        if bars.is_intraday(target_tf):
            return list(self.registry.rank(sample_record, "bars", target_tf, history=True))
        candidates = list(self.registry.rank(sample_record, "bars", "1d", history=True))
        if calendars.canonical(cal_id) == calendars.CONTINUOUS:
            candidates.extend(self.registry.rank(sample_record, "bars", "1m", history=True))
        return candidates

    def _dataset_source_matches(
        self,
        sample_record: dict[str, Any],
        sid: str,
        cov_row: dict[str, Any],
        lookup: str,
        timeframe: str | None,
        cal_id: str,
        price_basis: str,
    ) -> bool:
        if lookup == "bars":
            target_tf = timeframe or "1d"
            bases = self.registry.price_bases(
                sample_record, "bars", target_tf, source_id=sid, history=True,
            ) or [b.lower() for b in (cov_row.get("priceBases") or ["last"]) if isinstance(b, str)]
            if price_basis.lower() not in bases:
                return False
            return any(
                bars.divides(p["timeframe"], target_tf, cal_id)
                for p in self.registry.periods(sid, sample_record, "bars")
            )
        if lookup == "trades":
            return _historical_trades_row_ok(self.market, sid, sample_record, cov_row)
        if lookup == "quotes":
            return bool(cov_row.get("periods"))
        return True

    def eligible_sources(
        self,
        sample_record: dict[str, Any] | None,
        kind: str,
        timeframe: str | None,
        *,
        price_basis: str = "last",
    ) -> list[dict[str, Any]]:
        """Enabled, usable sources that can legally replace/re-fetch this dataset using real divisibility & coverage."""
        if not sample_record or kind.startswith("import:") or kind in ("derived_value", "order_book"):
            return []
        lookup = "bars" if kind == "ohlcv" else kind
        venue_id = str(sample_record.get("venueId") or "")
        cal_id = str(sample_record.get("calendarId") or _DEFAULT_CALENDARS.get(venue_id.upper(), "24_7"))
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for sid, cov_row in self._dataset_source_candidates(sample_record, lookup, timeframe, cal_id):
            if sid in seen:
                continue
            entry = self.registry.entries.get(sid)
            if entry is None or not self._dataset_source_matches(
                sample_record, sid, cov_row, lookup, timeframe, cal_id, price_basis
            ):
                continue
            seen.add(sid)
            ref = self.market.source_ref(sid)
            out.append({
                "sourceId": sid,
                "name": ref["name"] if ref else sid,
                "role": self.registry.role(sid),
                "paid": bool(entry.descriptor.get("paid")),
                "usageBilled": bool(self.registry.is_usage_billed(entry)),
            })
        return out

    # ── local store helpers ────────────────────────────────────────────────

    def _plan_base(self, instrument: dict, series: MarketSeries, base: str, environment: str) -> FetchPlan:
        key = self._key(instrument, series, base, environment)
        pointer = self.store.pointer(key)
        source = pointer.get("source") if pointer else None
        if self.is_disabled_source(source):
            return self._make_plan(instrument, series, "bars", key, base, None, None)
        return self._make_plan(instrument, series, "bars", key, base, source, self.period_of(source, instrument, base))

    def period_of(self, source: str | None, instrument: dict, timeframe: str) -> dict | None:
        if source is None or source.startswith("import:") or source not in self.registry.entries:
            return None
        return next(
            (p for p in self.registry.periods(source, instrument, "bars") if p["timeframe"] == timeframe),
            None,
        )

    def _key(self, instrument: dict, series: MarketSeries, timeframe: str | None, environment: str) -> SeriesKey:
        return SeriesKey(
            instrument["instrumentId"],
            series.capability,
            series.priceBasis,
            series.sessionScope,
            timeframe,
            series.importId,
            environment,
        )

    def _local_bases(self, instrument: dict, series: MarketSeries, environment: str) -> list[str]:
        return [
            key.timeframe
            for key in self.store.keys(instrument["instrumentId"], environment=environment)
            if key.capability == series.capability
            and key.price_basis == series.priceBasis
            and key.session_scope == series.sessionScope
            and key.import_id == series.importId
            and key.timeframe
            and bars.is_intraday(key.timeframe)
        ]

    # ── calendar & window arithmetic ───────────────────────────────────────

    @staticmethod
    def bars_between(instrument: dict, timeframe: str, start: int, end: int, scope: str) -> int:
        if end <= start:
            return 0
        return calendars.bar_count(instrument["calendarId"], timeframe, start, end, scope)

    def publish_delay(self, source_id: str | None, instrument: dict, kind: str, timeframe: str | None) -> int:
        if source_id is None or source_id not in self.registry.entries:
            return 0
        gran = ("tick" if timeframe is None else "periodic") if kind == "liquidations" else None
        row = self.registry.row(source_id, instrument, kind, timeframe, granularity=gran)
        return duration_ns(row.get("publishDelay")) if row else 0

    def published_through(self, plan: FetchPlan, now: int) -> int:
        if plan.kind == "derived_value":
            return now - duration_ns(plan.publish_delay_text)
        return now - self.publish_delay(plan.source_id, plan.instrument, plan.kind, plan.base)

    @staticmethod
    def closed_until(instrument: dict, timeframe: str, moment: int) -> int:
        tf = timeframe if bars.is_intraday(timeframe) else "1d"
        calendar = instrument["calendarId"]
        if timeframe == "1d" and calendars.canonical(calendar) in calendars.EXCHANGES:
            closes = calendars._schedule(calendar)[2]
            count = closes.searchsorted(moment, side="right")
            if count:
                return int(closes[count - 1])
        bar = calendars.bar_at(calendar, tf, moment)
        return bar[0] if bar is not None else moment

    @staticmethod
    def last_closed_open(calendar: str, timeframe: str, moment: int) -> int:
        tf = timeframe if bars.is_intraday(timeframe) else "1d"
        bar = calendars.last_closed_bar(calendar, tf, moment)
        return bar[0] if bar is not None else moment - 10 * DAY_NS

    def reach_end(self, plan: FetchPlan, end: int, now: int) -> int:
        cutoff = self.published_through(plan, now)
        return min(
            end,
            self.closed_until(plan.instrument, plan.base or "1d", cutoff) if plan.kind == "bars" else cutoff + 1,
        )

    def layers(self, plan: FetchPlan, now: int) -> Layers | None:
        if plan.period is None:
            return None
        step = timeframe_nanoseconds(plan.base) if plan.base else None
        continuous = calendars.canonical(plan.instrument["calendarId"]) == calendars.CONTINUOUS
        entry = self.registry.entries.get(plan.source_id)
        pieces = (entry.coverage.get("concurrency") or 1) if entry is not None and entry.coverage else 1
        is_tick = plan.kind in ("trades", "quotes")
        is_liq_tick = plan.kind == "liquidations" and plan.key.timeframe is None
        if is_liq_tick:
            # Liquidations are sparse events (not 60/min dense trade streams); estimate ~1 event/hour
            # so a 7-day OKX REST tick liquidation read does not trip READ_REQUEST_LIMIT as fill_too_large.
            row_estimator = lambda a, b: max(1, (b - a) // (3600 * NS))
        else:
            tick_scale = 60 if is_tick else 1
            row_estimator = lambda a, b: self.bars_between(plan.instrument, plan.base or "1d", a, b, plan.key.session_scope) * tick_scale
        return Layers(
            plan.period,
            plan.key.price_basis,
            now,
            pieces,
            row_estimator,
            step if (continuous and not is_tick and not is_liq_tick) else None,
        )

    @staticmethod
    def base_end(plan: FetchPlan, start: int, end: int) -> int:
        if plan.series is None or plan.kind != "bars" or not plan.series.timeframe or plan.base == plan.series.timeframe or end <= start:
            return end
        target = plan.series.timeframe
        calendar = plan.instrument["calendarId"]
        if not bars.is_intraday(target):
            opened = int(calendars.period_starts(calendar, target, np.array([end - 1]))[0])
            return max(end, calendars.period_end(calendar, target, opened)) if opened >= start else end
        step = timeframe_nanoseconds(target) or DAY_NS
        last_bar = calendars.last_bar_opening_before(
            calendar, target, max(start, end - step), end, plan.series.sessionScope
        )
        return max(end, last_bar[1]) if last_bar is not None else end

    def replace_window(
        self,
        plan: FetchPlan,
        start: int,
        end: int,
        pointer: dict | None,
        now: int,
    ) -> tuple[int, int]:
        """Single shared left/right-expanded replacement window ``[full_start, full_end)``."""
        full_start = max(start, 0)
        if pointer and pointer.get("first") is not None:
            full_start = min(full_start, max(int(pointer["first"]), 0))
        full_end = end
        if pointer and pointer.get("last") is not None:
            step = timeframe_nanoseconds(plan.base) if plan.base else DAY_NS
            full_end = max(full_end, int(pointer["last"]) + (step or DAY_NS))
        full_end = self.reach_end(plan, self.base_end(plan, full_start, full_end), now)
        return full_start, full_end

    def missing(
        self,
        plan: FetchPlan,
        start: int,
        end: int,
        retry_unavailable: bool = False,
        *,
        now: int | None = None,
    ) -> list[tuple[int, int]]:
        if plan.key.import_id is not None or (plan.source_id is not None and plan.source_id.startswith("import:")):
            return []
        pointer = self.store.pointer(plan.key)
        now_val = self.now() if now is None else now
        if plan.replace_source is not None:
            start, end = self.replace_window(plan, start, end, pointer, now_val)
            pointer = None
        else:
            if pointer and pointer["source"] != plan.source_id and not pointer["parts"]:
                pointer = None
            end = self.reach_end(plan, self.base_end(plan, start, end), now_val)
            start = max(start, 0)
        spans = pointer["spans"] if pointer else []
        if end <= start:
            return []
        layers = self.layers(plan, now_val)
        reach = layers.reach() if layers is not None else [(start, end)]
        waiting = (
            []
            if retry_unavailable or pointer is None
            else [[a, b, "have"] for a, b, retry, _problem in pointer.get("unavailable", []) if int(retry) > now_val]
        )
        held = sorted(spans + waiting) if waiting else spans
        gaps = [
            (max(a, lo), min(b, hi))
            for lo, hi in reach
            for a, b in Spans.missing(held, start, end)
            if a < hi and lo < b
        ]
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

    @staticmethod
    def window_start(instrument: dict, timeframe: str, end: int, count: int) -> int:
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

    def window(self, instrument: dict, series: MarketSeries, start, end, before, limit) -> tuple[int, int, bool]:
        now = self.now()
        window_end = end if end is not None else (before if before is not None else now + DAY_NS)
        if start is not None:
            return start, window_end, False
        return self.window_start(instrument, _default_timeframe(series), min(window_end, now), limit), window_end, True

    def action_gaps(self, plan: FetchPlan, start: int, end: int):
        end = self.base_end(plan, start, end)
        ranked = self.registry.rank(plan.instrument, "actions")
        if not ranked:
            return None, []
        published = self.closed_until(plan.instrument, plan.base or "1d", self.published_through(plan, self.now()))
        gaps = self.market.actions.missing(plan.instrument["instrumentId"], max(start, 0), min(end, published))
        return ranked[0][0], gaps

    def revision(self, plan: FetchPlan) -> int:
        pointer = self.store.pointer(plan.key)
        value = pointer["revision"] if pointer else 0
        if plan.series is not None and plan.series.adjustment in ("split", "split_dividend"):
            value = max(value, self.market.actions.read(plan.key.instrument_id)["revision"])
        return value

    def has_more_before(self, plan: FetchPlan, first: int | None) -> bool:
        if first is None:
            return False
        pointer = self.store.pointer(plan.key)
        if pointer and pointer["first"] is not None and pointer["first"] < first:
            return True
        layers = self.layers(plan, self.now())
        if layers is None:
            return False
        return bool(self.missing(plan, layers.reach()[0][0], first))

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

    def waiting_problem(self, plan: FetchPlan, start: int, end: int) -> dict | None:
        pointer = self.store.pointer(plan.key)
        now = self.now()
        return next(
            (
                self.waiting_text(problem, retry)
                for a, b, retry, problem in (pointer.get("unavailable", []) if pointer else [])
                if a < end and start < b and int(retry) > now
            ),
            None,
        )
