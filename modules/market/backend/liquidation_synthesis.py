"""Unified Market-side periodic liquidation synthesis, calendar-aligned bar bucketing, and coverage helpers.

Extracted from ``data_render.py`` so ``data_render.py``, ``live.py``, ``live_aux.py``, ``public_data.py``,
and ``crypto_aggregate_parts`` share a single public implementation without private cross-calls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from . import bars, calendars
from .common import DAY_NS, time_range
from .microstructure_parts import daily_store
from .store import SeriesKey, Spans

if TYPE_CHECKING:
    from .data_plan import FetchPlan


def bucket_grid(start: int, end: int, timeframe: str) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(opens, closes)`` for continuous 24/7 bars in ``[start, end)`` using calendar alignment.

    Ensures ``1w`` aligns to Monday 00:00 UTC (matching ``calendars.period_starts("24_7", "1w", ...)``),
    ``1mo`` aligns to calendar month boundaries, and intraday timeframes align to UTC step multiples.
    """
    if end <= start:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty
    tf = normalize_timeframe(timeframe)
    return calendars.bar_grid("24_7", tf, start, end, "continuous")


def bucket_opens_of(times: np.ndarray, timeframe: str) -> np.ndarray:
    """Map an array of nanosecond timestamps to their calendar-aligned 24/7 bucket open timestamps."""
    arr = np.asarray(times, dtype=np.int64)
    if not len(arr):
        return np.empty(0, dtype=np.int64)
    tf = normalize_timeframe(timeframe)
    step = timeframe_nanoseconds(tf)
    if step is not None and 0 < step < DAY_NS:
        return arr - (arr % step)
    return calendars.period_starts("24_7", tf, arr)


def bucket_open_of(ts_ns: int, timeframe: str) -> int:
    """Map a single nanosecond timestamp to its calendar-aligned 24/7 bucket open timestamp."""
    tf = normalize_timeframe(timeframe)
    step = timeframe_nanoseconds(tf)
    if step is not None and 0 < step < DAY_NS:
        return int(ts_ns) - (int(ts_ns) % step)
    return int(calendars.period_starts("24_7", tf, np.asarray([int(ts_ns)], dtype=np.int64))[0])


def bucket_close_of(bucket_open_ns: int, timeframe: str) -> int:
    """Return the exclusive close instant of the 24/7 bucket opening at ``bucket_open_ns``."""
    tf = normalize_timeframe(timeframe)
    step = timeframe_nanoseconds(tf)
    if step is not None and 0 < step < DAY_NS:
        return int(bucket_open_ns) + step
    return calendars.period_end("24_7", tf, int(bucket_open_ns))


def clip_liquidation_meta(
    meta: dict[str, Any],
    *,
    clip_lo: int | None,
    clip_hi: int | None,
) -> dict[str, Any]:
    """Clip ``coveredSpans``, ``tickCoveredSpans``, and ``sourceSegments`` to the actually returned slice."""
    def _clip_ranges(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        raw = [(int(it["start"]), int(it["end"])) for it in items]
        return [time_range(a, b) for a, b in daily_store.clip_spans(raw, lo=clip_lo, hi=clip_hi)]

    clipped_segs: list[dict[str, Any]] = []
    for seg in meta.get("sourceSegments") or ():
        a = int(seg["start"])
        b = int(seg["end"])
        if clip_lo is not None:
            a = max(a, clip_lo)
        if clip_hi is not None:
            b = min(b, clip_hi)
        if b > a:
            clipped_segs.append({**seg, "start": str(a), "end": str(b)})
    distinct_sources = {s["sourceId"] for s in clipped_segs}
    distinct_grans = {s["granularity"] for s in clipped_segs}
    return {
        "coveredSpans": _clip_ranges(meta.get("coveredSpans") or []),
        "tickCoveredSpans": _clip_ranges(meta.get("tickCoveredSpans") or []),
        "mixedSources": len(distinct_sources) > 1 or len(distinct_grans) > 1,
        "sourceSegments": clipped_segs,
    }


def _can_rollup_fine(fine_tf: str, target_tf: str) -> bool:
    """Return True if ``fine_tf`` cleanly divides ``target_tf`` without straddling bar boundaries."""
    fine_step = timeframe_nanoseconds(fine_tf)
    target_step = timeframe_nanoseconds(target_tf)
    if fine_step is None or fine_step <= 0:
        return False
    if target_step is not None and target_step > 0:
        return fine_step < target_step and target_step % fine_step == 0
    # Calendar month/year targets accept daily or intraday steps dividing 1d.
    return fine_step <= DAY_NS and DAY_NS % fine_step == 0


def fine_periodic_liq_keys(
    store,
    instrument_id: str,
    target_tf: str,
    environment: str,
) -> list[tuple[int, SeriesKey]]:
    candidates: list[tuple[int, SeriesKey]] = []
    norm_target = normalize_timeframe(target_tf)
    for k in store.keys(instrument_id, environment=environment):
        if (
            k.capability != "liquidations"
            or k.timeframe is None
            or normalize_timeframe(k.timeframe) == norm_target
            or k.import_id is not None
        ):
            continue
        if _can_rollup_fine(k.timeframe, norm_target):
            fine_step = timeframe_nanoseconds(k.timeframe) or 0
            candidates.append((fine_step, k))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates


def has_local_more_before(store, plan: FetchPlan, cutoff: int | None) -> bool:
    """Check tick, fine periodic, AND exact target periodic stores for data older than ``cutoff`` (QT-M4)."""
    if cutoff is None:
        return False
    inst = plan.instrument
    env = plan.key.environment
    t_ptr = store.pointer(daily_store.liquidation_tick_key(inst, env))
    if t_ptr and t_ptr.get("first") is not None and int(t_ptr["first"]) < cutoff:
        return True
    if plan.series is not None and plan.series.timeframe is not None:
        exact_key = SeriesKey(
            inst["instrumentId"],
            "liquidations",
            plan.key.price_basis,
            plan.key.session_scope,
            plan.series.timeframe,
            plan.key.import_id,
            env,
        )
        if exact_key != plan.key:
            e_ptr = store.pointer(exact_key)
            if e_ptr and e_ptr.get("first") is not None and int(e_ptr["first"]) < cutoff:
                return True
        for _fs, fk in fine_periodic_liq_keys(store, inst["instrumentId"], plan.series.timeframe, env):
            fptr = store.pointer(fk)
            if fptr and fptr.get("first") is not None and int(fptr["first"]) < cutoff:
                return True
    return False


def uncovered_periodic_liq_spans(
    market,
    instrument: dict[str, Any],
    target_tf: str,
    start: int,
    end: int,
    environment: str,
) -> list[tuple[int, int]]:
    """Return ``[open, close)`` spans not yet covered by local tick or fine-periodic ``have`` spans.

    Strictly ignores ``none`` spans (``source_has_none``) so empty/out-of-retention responses from a
    shallow source never block deeper sources from filling older history (MK-C1).
    """
    if end <= start:
        return []
    bar_opens, bar_closes = bucket_grid(start, end, target_tf)
    if not len(bar_opens):
        return []
    grid_lo = int(bar_opens[0])
    grid_hi = int(bar_closes[-1])
    tick_spans = daily_store.tick_covered_spans(
        market, instrument, environment=environment, start=grid_lo, end=grid_hi
    )
    tick_tagged = [[a, b, "have"] for a, b in tick_spans]
    store = getattr(market, "store", None) or getattr(getattr(market, "data", None), "store", None)
    fine_entries: list[list[list[Any]]] = []
    if store is not None:
        for _fine_step, fk in fine_periodic_liq_keys(store, instrument["instrumentId"], target_tf, environment):
            fptr = store.pointer(fk)
            if not fptr:
                continue
            # MK-C1: ONLY genuine "have" spans count as covered — NEVER "none"!
            fspans = [[int(a), int(b), "have"] for a, b, st in (fptr.get("spans") or ()) if st == "have"]
            if fspans:
                fine_entries.append(fspans)
    uncovered_bars: list[tuple[int, int]] = []
    for b_open_v, b_close_v in zip(bar_opens.tolist(), bar_closes.tolist(), strict=True):
        b_open = int(b_open_v)
        b_close = int(b_close_v)
        if tick_tagged and not Spans.missing(tick_tagged, b_open, b_close):
            continue
        if any(not Spans.missing(fspans, b_open, b_close) for fspans in fine_entries):
            continue
        uncovered_bars.append((b_open, b_close))
    return daily_store.merge_raw_spans(uncovered_bars)


def tick_liquidation_meta(market, plan: FetchPlan, start: int, end: int) -> dict[str, Any]:
    tick_spans = daily_store.tick_covered_spans(
        market, plan.instrument, environment=plan.key.environment, start=start, end=end
    )
    wire_spans = [time_range(a, b) for a, b in tick_spans]
    store = getattr(market, "store", None) or getattr(getattr(market, "data", None), "store", None)
    ptr = store.pointer(plan.key) if store is not None else None
    src_id = (
        (ptr.get("source") if ptr and ptr.get("source") else None)
        or plan.source_id
        or str(plan.instrument.get("venueId") or "")
    )
    segments = [
        {
            "start": str(a),
            "end": str(b),
            "sourceId": src_id,
            "granularity": "tick",
            "sourceTimeframe": None,
        }
        for a, b in tick_spans
    ] if src_id else []
    return {
        "coveredSpans": wire_spans,
        "tickCoveredSpans": wire_spans,
        "mixedSources": False,
        "sourceSegments": segments,
    }


def synthesize_periodic_liquidations(
    market,
    plan: FetchPlan,
    target_tf: str,
    start: int,
    end: int,
) -> tuple[bars.Columns, dict[str, Any]]:
    """Unified Market-side periodic liquidation synthesis:
    1) 100%-tick-covered bars -> aggregate ticks to (longUsd, shortUsd, count).
    2) Remaining bars with 100% fine-periodic ``have`` coverage -> sum fine bars (count=NaN).
    3) Remaining bars from target periodic store ``have`` spans (count=NaN).
    Never splits coarse->fine, never sums partial fine bars, and never treats ``none`` spans as covered.
    """
    store = getattr(market, "store", None) or getattr(getattr(market, "data", None), "store", None)
    instrument = plan.instrument
    environment = plan.key.environment
    empty_cols: bars.Columns = {
        "time": np.empty(0, dtype=np.int64),
        "longUsd": np.empty(0, dtype=np.float64),
        "shortUsd": np.empty(0, dtype=np.float64),
        "count": np.empty(0, dtype=np.float64),
    }
    if store is None or end <= start:
        return empty_cols, {
            "coveredSpans": [],
            "tickCoveredSpans": [],
            "mixedSources": False,
            "sourceSegments": [],
        }
    bar_opens, bar_closes = bucket_grid(start, end, target_tf)
    n_bars = len(bar_opens)
    tick_spans_win = daily_store.tick_covered_spans(
        market, instrument, environment=environment, start=start, end=end
    )
    if n_bars == 0:
        wire_tick = [time_range(a, b) for a, b in tick_spans_win]
        return empty_cols, {
            "coveredSpans": wire_tick,
            "tickCoveredSpans": wire_tick,
            "mixedSources": False,
            "sourceSegments": [],
        }
    grid_lo = int(bar_opens[0])
    grid_hi = int(bar_closes[-1])
    tick_spans = daily_store.tick_covered_spans(
        market, instrument, environment=environment, start=grid_lo, end=grid_hi
    )
    tick_tagged = [[a, b, "have"] for a, b in tick_spans]

    # Per-bar resolution tuple: (longUsd, shortUsd, count, sourceId, granularity, sourceTimeframe, emit_row)
    resolved: dict[int, tuple[float, float, float, str, str, str | None, bool]] = {}

    # Tier 1: Tick aggregation on 100%-covered bars
    tick_bar_idxs = [
        i for i in range(n_bars)
        if tick_tagged and not Spans.missing(tick_tagged, int(bar_opens[i]), int(bar_closes[i]))
    ]
    if tick_bar_idxs:
        tkey = daily_store.liquidation_tick_key(instrument, environment)
        tptr = store.pointer(tkey)
        tick_src = (
            (tptr.get("source") if tptr and tptr.get("source") else None)
            or str(instrument.get("venueId") or "local")
        )
        t_lo = int(bar_opens[tick_bar_idxs[0]])
        t_hi = int(bar_closes[tick_bar_idxs[-1]])
        ticks = store.read(tkey, t_lo, t_hi)
        t_times = (
            np.asarray(ticks["time"], dtype=np.int64)
            if ticks and bars.length(ticks)
            else np.empty(0, dtype=np.int64)
        )
        t_notional = (
            np.asarray(ticks["notionalUsd"], dtype=np.float64)
            if len(t_times)
            else np.empty(0, dtype=np.float64)
        )
        t_sides = np.asarray(ticks["side"]) if len(t_times) else np.empty(0, dtype=object)
        for i in tick_bar_idxs:
            b_open = int(bar_opens[i])
            b_close = int(bar_closes[i])
            if len(t_times):
                lo_idx = int(np.searchsorted(t_times, b_open, side="left"))
                hi_idx = int(np.searchsorted(t_times, b_close, side="left"))
            else:
                lo_idx = hi_idx = 0
            cnt = hi_idx - lo_idx
            if cnt > 0:
                sl_n = t_notional[lo_idx:hi_idx]
                sl_s = t_sides[lo_idx:hi_idx]
                long_v = float(np.sum(sl_n[sl_s == "long"]))
                short_v = float(np.sum(sl_n[sl_s == "short"]))
                resolved[i] = (long_v, short_v, float(cnt), tick_src, "tick", None, True)
            else:
                resolved[i] = (0.0, 0.0, 0.0, tick_src, "tick", None, False)

    # Tier 2: 100%-covered fine-to-coarse periodic rollup (ONLY "have" spans — MK-C1!)
    if len(resolved) < n_bars:
        for _fine_step, fk in fine_periodic_liq_keys(store, instrument["instrumentId"], target_tf, environment):
            fptr = store.pointer(fk)
            if not fptr:
                continue
            fspans = [[int(a), int(b), "have"] for a, b, st in (fptr.get("spans") or ()) if st == "have"]
            if not fspans:
                continue
            matched_idxs = [
                i for i in range(n_bars)
                if i not in resolved and not Spans.missing(fspans, int(bar_opens[i]), int(bar_closes[i]))
            ]
            if not matched_idxs:
                continue
            f_lo = int(bar_opens[matched_idxs[0]])
            f_hi = int(bar_closes[matched_idxs[-1]])
            fcols = store.read(fk, f_lo, f_hi)
            f_times = (
                np.asarray(fcols["time"], dtype=np.int64)
                if fcols and bars.length(fcols)
                else np.empty(0, dtype=np.int64)
            )
            f_long = (
                np.asarray(fcols["longUsd"], dtype=np.float64)
                if len(f_times)
                else np.empty(0, dtype=np.float64)
            )
            f_short = (
                np.asarray(fcols["shortUsd"], dtype=np.float64)
                if len(f_times)
                else np.empty(0, dtype=np.float64)
            )
            f_src = str(fptr.get("source") or fk.timeframe or "periodic")
            for i in matched_idxs:
                b_open = int(bar_opens[i])
                b_close = int(bar_closes[i])
                if len(f_times):
                    lo_idx = int(np.searchsorted(f_times, b_open, side="left"))
                    hi_idx = int(np.searchsorted(f_times, b_close, side="left"))
                else:
                    lo_idx = hi_idx = 0
                if hi_idx > lo_idx:
                    long_v = float(np.sum(f_long[lo_idx:hi_idx]))
                    short_v = float(np.sum(f_short[lo_idx:hi_idx]))
                    resolved[i] = (long_v, short_v, float("nan"), f_src, "periodic", fk.timeframe, True)
                else:
                    resolved[i] = (0.0, 0.0, float("nan"), f_src, "periodic", fk.timeframe, False)
            if len(resolved) == n_bars:
                break

    # Tier 3: Target periodic store (matching target_tf or plan.key; ONLY "have" spans — MK-C1!)
    if len(resolved) < n_bars:
        target_keys: list[SeriesKey] = []
        exact_key = SeriesKey(
            instrument["instrumentId"],
            "liquidations",
            plan.key.price_basis,
            plan.key.session_scope,
            target_tf,
            plan.key.import_id,
            environment,
        )
        target_keys.append(exact_key)
        if plan.key != exact_key and plan.key.timeframe is not None:
            if (
                normalize_timeframe(plan.key.timeframe) == normalize_timeframe(target_tf)
                or _can_rollup_fine(plan.key.timeframe, target_tf)
            ):
                target_keys.append(plan.key)
        for tk in target_keys:
            tptr = store.pointer(tk)
            if not tptr:
                continue
            tspans = [[int(a), int(b), "have"] for a, b, st in (tptr.get("spans") or ()) if st == "have"]
            if not tspans:
                continue
            matched_idxs = [
                i for i in range(n_bars)
                if i not in resolved and not Spans.missing(tspans, int(bar_opens[i]), int(bar_closes[i]))
            ]
            if not matched_idxs:
                continue
            t_lo = int(bar_opens[matched_idxs[0]])
            t_hi = int(bar_closes[matched_idxs[-1]])
            tcols = store.read(tk, t_lo, t_hi)
            t_times = (
                np.asarray(tcols["time"], dtype=np.int64)
                if tcols and bars.length(tcols)
                else np.empty(0, dtype=np.int64)
            )
            t_long = (
                np.asarray(tcols["longUsd"], dtype=np.float64)
                if len(t_times)
                else np.empty(0, dtype=np.float64)
            )
            t_short = (
                np.asarray(tcols["shortUsd"], dtype=np.float64)
                if len(t_times)
                else np.empty(0, dtype=np.float64)
            )
            t_src = str(tptr.get("source") or plan.source_id or "periodic")
            for i in matched_idxs:
                b_open = int(bar_opens[i])
                b_close = int(bar_closes[i])
                if len(t_times):
                    lo_idx = int(np.searchsorted(t_times, b_open, side="left"))
                    hi_idx = int(np.searchsorted(t_times, b_close, side="left"))
                else:
                    lo_idx = hi_idx = 0
                if hi_idx > lo_idx:
                    long_v = float(np.sum(t_long[lo_idx:hi_idx]))
                    short_v = float(np.sum(t_short[lo_idx:hi_idx]))
                    resolved[i] = (long_v, short_v, float("nan"), t_src, "periodic", tk.timeframe, True)
                else:
                    resolved[i] = (0.0, 0.0, float("nan"), t_src, "periodic", tk.timeframe, False)

    # Assemble output columns, covered spans, and merged sourceSegments
    out_times: list[int] = []
    out_long: list[float] = []
    out_short: list[float] = []
    out_count: list[float] = []
    covered_raw: list[tuple[int, int]] = []
    segments: list[dict[str, Any]] = []
    for i in sorted(resolved):
        b_open = int(bar_opens[i])
        b_close = int(bar_closes[i])
        long_v, short_v, count_v, src_id, gran, stf, emit_row = resolved[i]
        covered_raw.append((b_open, b_close))
        if (
            segments
            and int(segments[-1]["end"]) == b_open
            and segments[-1]["sourceId"] == src_id
            and segments[-1]["granularity"] == gran
            and segments[-1]["sourceTimeframe"] == stf
        ):
            segments[-1]["end"] = str(b_close)
        else:
            segments.append({
                "start": str(b_open),
                "end": str(b_close),
                "sourceId": src_id,
                "granularity": gran,
                "sourceTimeframe": stf,
            })
        if emit_row:
            out_times.append(b_open)
            out_long.append(long_v)
            out_short.append(short_v)
            out_count.append(count_v)

    merged_covered = daily_store.merge_raw_spans(covered_raw)
    merged_tick = daily_store.clip_spans(tick_spans, lo=grid_lo, hi=grid_hi)
    distinct_sources = {seg["sourceId"] for seg in segments}
    distinct_grans = {seg["granularity"] for seg in segments}
    cols: bars.Columns = {
        "time": np.asarray(out_times, dtype=np.int64),
        "longUsd": np.asarray(out_long, dtype=np.float64),
        "shortUsd": np.asarray(out_short, dtype=np.float64),
        "count": np.asarray(out_count, dtype=np.float64),
    }
    meta = {
        "coveredSpans": [time_range(a, b) for a, b in merged_covered],
        "tickCoveredSpans": [time_range(a, b) for a, b in merged_tick],
        "mixedSources": len(distinct_sources) > 1 or len(distinct_grans) > 1,
        "sourceSegments": segments,
    }
    return cols, meta
