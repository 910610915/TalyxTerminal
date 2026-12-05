"""Sub-timeframe OHLCV candidate selection, local adjusted reads, fill deferral, and coverage merging."""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import MarketInstrument, ohlcv_series

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError
from ..routing import in_worker
from ..store import SeriesKey
from .backfill import source_supports_free_history


def sub_timeframe_candidates(tf: str, step_ns: int, span_ns: int) -> list[str]:
    if step_ns < 5 * 60 * NS:
        return []
    if tf == "5m":
        raw = ["1m"]
    elif tf == "15m":
        raw = ["1m", "5m"]
    elif tf == "30m":
        raw = ["1m", "5m", "15m"]
    elif step_ns < DAY_NS:
        raw = ["1m", "5m", "15m", "30m", "1h"] if span_ns <= 55 * DAY_NS else ["5m", "15m", "1h", "1m"]
    elif span_ns <= 20 * DAY_NS:
        raw = ["1m", "5m", "15m", "1h"]
    elif span_ns <= 55 * DAY_NS:
        raw = ["5m", "15m", "1h"]
    else:
        raw = ["1h", "15m", "5m"]
    out: list[str] = []
    for cand in raw:
        c_step = timeframe_nanoseconds(cand)
        if c_step is not None and c_step < step_ns and cand not in out:
            out.append(cand)
    return out


def read_sub_bars_local(ms, plan, start_ns: int, end_ns: int) -> dict[str, np.ndarray]:
    """Read locally stored sub-timeframe OHLCV bars adjusted & aggregated without re-scanning trades for POC."""
    read_end = ms.market.data.base_end(plan, start_ns, end_ns)
    raw = ms.market.store.read(plan.key, start_ns, read_end)
    if not raw or not bars.length(raw):
        return {}
    if bars.inconsistent(raw).any():
        raw = bars.contain(raw)
    series = plan.series
    if series.adjustment in ("split", "split_dividend"):
        daily = SeriesKey(plan.key.instrument_id, "ohlcv", "last", plan.key.session_scope, "1d")
        times, ratios, dividends = ms.market.actions.factors(
            plan.key.instrument_id,
            daily if series.adjustment == "split_dividend" else None,
            plan.instrument["calendarId"],
            int(raw["time"][0]) if series.adjustmentAnchor != "earliest" else None,
            int(raw["time"][-1]) + 1 if series.adjustmentAnchor == "earliest" else None,
        )
        raw = bars.adjust(raw, times, ratios, dividends, series.adjustment, series.adjustmentAnchor)
    if plan.base and plan.base != series.timeframe:
        raw = bars.aggregate(raw, plan.base, series.timeframe, plan.instrument["calendarId"], series.sessionScope)
    return bars.window(raw, start_ns, end_ns)


async def _should_defer_sub_plan(
    ms, plan: Any, need_start: int, need_end: int, span_ns: int, now: int, max_fill_requests: int
) -> tuple[bool, bool]:
    gaps = await in_worker(ms.market.data.missing, plan, need_start, need_end, now=now)
    layers = ms.market.data.layers(plan, now)
    if layers is None:
        return False, True
    reach_lo = layers.reach()[0][0]
    ptr = await in_worker(ms.market.store.pointer, plan.key)
    local_first = int(ptr["first"]) if ptr and ptr.get("first") is not None else None
    if (
        need_start < reach_lo
        and span_ns > 0
        and (reach_lo - need_start) > 0.15 * span_ns
        and (local_first is None or local_first > need_start + int(0.15 * span_ns))
    ):
        return True, True
    if gaps and layers.requests(layers.units(gaps)) > max_fill_requests:
        return True, False
    return False, True


async def _evaluate_sub_plan(
    ms,
    sub_tf: str,
    plan: Any,
    can_fill: bool,
    *,
    need_start: int,
    need_end: int,
    allow_fill: bool,
    max_fill_requests: int,
    fill_timeout_s: float,
    environment: str,
    t_opens: np.ndarray,
    t_closes: np.ndarray,
    n_expected: int,
) -> dict[str, Any] | None:
    incomplete_fill = False
    if can_fill and allow_fill and plan.source_id is not None and not plan.source_id.startswith("import:"):
        try:
            fill_res = await asyncio.wait_for(
                ms.market.data.fill(plan, need_start, need_end, limit=max_fill_requests),
                timeout=fill_timeout_s,
            )
            if getattr(fill_res, "state", None) in ("partial", "failed"):
                incomplete_fill = True
        except (MarketError, TimeoutError):
            incomplete_fill = True
        if plan.series.adjustment in ("split", "split_dividend"):
            try:
                await asyncio.wait_for(
                    ms.market.data.fill_actions(plan, need_start, need_end, max_fill_requests, environment),
                    timeout=6.0,
                )
            except (MarketError, TimeoutError):
                pass
    cols = await in_worker(ms._read_sub_bars_local, plan, need_start, need_end)
    if not cols or bars.length(cols) == 0:
        return None
    if n_expected > 0:
        s_times = np.asarray(cols["time"], dtype=np.int64)
        lefts = np.searchsorted(s_times, t_opens, side="left")
        rights = np.searchsorted(s_times, t_closes, side="left")
        mask = rights > lefts
        covered = int(np.count_nonzero(mask))
        ratio = covered / n_expected
    else:
        mask = np.empty(0, dtype=bool)
        covered = 0
        ratio = 1.0
    return {
        "sub_tf": sub_tf,
        "key": plan.key,
        "cols": cols,
        "sig": ms._pointer_sig(plan.key),
        "incomplete": incomplete_fill,
        "covered": covered,
        "ratio": ratio,
        "mask": mask,
        "step_ns": timeframe_nanoseconds(sub_tf) or 0,
    }


def _sub_candidate_rank(item: dict[str, Any], adequate_coverage: float) -> tuple[int, int, int, int, int]:
    adequate_clean = (not item["incomplete"]) and (item["ratio"] >= adequate_coverage)
    adequate_any = item["ratio"] >= adequate_coverage
    return (
        1 if adequate_clean else 0,
        1 if adequate_any else 0,
        item["covered"],
        0 if item["incomplete"] else 1,
        -item["step_ns"],
    )


def _merge_sub_bar_candidates(
    best: dict[str, Any],
    evaluated: list[dict[str, Any]],
    t_opens: np.ndarray,
    t_closes: np.ndarray,
    n_expected: int,
) -> tuple[str | None, SeriesKey | None, dict[str, np.ndarray], tuple]:
    if n_expected <= 0 or best["covered"] >= n_expected or len(evaluated) <= 1:
        return best["sub_tf"], best["key"], best["cols"], best["sig"]
    missing_idx = np.flatnonzero(~best["mask"])
    others = sorted(
        (c for c in evaluated if c is not best),
        key=lambda c: (0 if c["incomplete"] else 1, -c["step_ns"]),
        reverse=True,
    )
    extra_slices: list[dict[str, np.ndarray]] = []
    extra_sigs: list[tuple] = []
    for idx in missing_idx.tolist():
        bo, bc = int(t_opens[idx]), int(t_closes[idx])
        for other in others:
            if other["mask"][idx]:
                sl = bars.window(other["cols"], bo, bc)
                if sl and bars.length(sl) > 0:
                    extra_slices.append(sl)
                    if other["sig"] not in extra_sigs:
                        extra_sigs.append(other["sig"])
                break
    if not extra_slices:
        return best["sub_tf"], best["key"], best["cols"], best["sig"]
    parts = [best["cols"], *extra_slices]
    common_keys = [
        k for k in ("time", "close_time", "open", "high", "low", "close", "volume") if all(k in p for p in parts)
    ]
    merged_raw = {k: np.concatenate([p[k] for p in parts]) for k in common_keys}
    merged_cols = bars.sort_unique(merged_raw)
    merged_sig = ("merged", best["sig"], *extra_sigs)
    return best["sub_tf"], best["key"], merged_cols, merged_sig


async def read_footprint_sub_bars(
    ms,
    record: dict[str, Any],
    tf: str,
    step_ns: int,
    scope: str,
    need_start: int,
    need_end: int,
    *,
    environment: str,
    now: int,
    allow_fill: bool = True,
    target_opens: np.ndarray | None = None,
    target_closes: np.ndarray | None = None,
    fill_timeout_s: float = 15.0,
) -> tuple[str | None, SeriesKey | None, dict[str, np.ndarray], tuple]:
    span_ns = max(0, need_end - need_start)
    candidates = ms._sub_timeframe_candidates(tf, step_ns, span_ns)
    if not candidates:
        return None, None, {}, ()
    if target_opens is None or target_closes is None:
        t_opens, t_closes = await in_worker(calendars.bar_grid, record["calendarId"], tf, need_start, need_end, scope)
    else:
        t_opens = np.asarray(target_opens, dtype=np.int64)
        t_closes = np.asarray(target_closes, dtype=np.int64)
    if len(t_opens):
        started = t_opens <= now
        if started.any():
            t_opens = t_opens[started]
            t_closes = t_closes[started]
    n_expected = len(t_opens)

    inst = MarketInstrument.from_wire(record)
    deferred: list[tuple[str, Any, bool]] = []
    evaluated: list[dict[str, Any]] = []
    max_fill_requests = 30
    adequate_coverage = 0.75
    full_coverage = 0.95
    eval_kwargs = dict(
        need_start=need_start, need_end=need_end, allow_fill=allow_fill,
        max_fill_requests=max_fill_requests, fill_timeout_s=fill_timeout_s,
        environment=environment, t_opens=t_opens, t_closes=t_closes, n_expected=n_expected,
    )

    for sub_tf in candidates:
        sub_series = ohlcv_series(inst, sub_tf, session_scope=scope)
        try:
            plan = await in_worker(ms.market.data.plan, record, sub_series, need_start, environment=environment)
        except MarketError:
            continue
        can_fill = source_supports_free_history(ms.market, plan.source_id, require_bars=True)
        if can_fill and allow_fill:
            defer, defer_can_fill = await _should_defer_sub_plan(
                ms, plan, need_start, need_end, span_ns, now, max_fill_requests
            )
            if defer:
                deferred.append((sub_tf, plan, defer_can_fill))
                continue
        cand = await _evaluate_sub_plan(ms, sub_tf, plan, can_fill, **eval_kwargs)
        if cand is not None:
            if not cand["incomplete"] and cand["ratio"] >= full_coverage:
                return cand["sub_tf"], cand["key"], cand["cols"], cand["sig"]
            evaluated.append(cand)

    if not any(not c["incomplete"] and c["ratio"] >= adequate_coverage for c in evaluated):
        for sub_tf, plan, can_fill in deferred:
            cand = await _evaluate_sub_plan(ms, sub_tf, plan, can_fill, **eval_kwargs)
            if cand is not None:
                if not cand["incomplete"] and cand["ratio"] >= full_coverage:
                    return cand["sub_tf"], cand["key"], cand["cols"], cand["sig"]
                evaluated.append(cand)

    if not evaluated:
        return None, None, {}, ()
    best = max(evaluated, key=lambda item: _sub_candidate_rank(item, adequate_coverage))
    return _merge_sub_bar_candidates(best, evaluated, t_opens, t_closes, n_expected)
