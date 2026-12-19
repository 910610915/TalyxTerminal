"""Footprint/CVD/delta bar assembly (trades-only and auto-hybrid), auto step resolution, and pagination."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..microstructure_calc import (
    _auto_footprint_step,
    _auto_footprint_step_mixed,
    _auto_price_step,
    build_footprint_bars,
    build_footprint_bars_from_ohlcv,
)
from ..public_identity import fits, instant, offset
from ..routing import in_worker
from ..store import SeriesKey, Spans


async def fallback_price_step(ms, record: dict[str, Any], environment: str = "production") -> float:
    for key in ("tickSize", "priceIncrement"):
        val = record.get(key)
        if val not in (None, ""):
            try:
                num = float(val)
                if num > 0:
                    return num
            except (TypeError, ValueError):
                pass
    try:
        ans = await asyncio.wait_for(
            ms.market.quotes.current({"instruments": [record], "environment": environment}), timeout=3.0
        )
        items = ans.get("items") or []
        q = items[0].get("quote") if items else None
        if q and q.get("price") is not None:
            px = float(q["price"])
            if px > 0:
                return _auto_price_step(np.asarray([px], dtype=np.float64))
    except (TimeoutError, MarketError, ValueError, TypeError, KeyError, IndexError):
        pass
    return 0.01


def bucket_bounds(cal_id: str, tf: str, step_ns: int, ts: int) -> tuple[int, int]:
    if step_ns >= DAY_NS:
        b = int(calendars.period_starts(cal_id, tf, np.asarray([ts], dtype=np.int64))[0])
        return b, calendars.period_end(cal_id, tf, b)
    if calendars.canonical(cal_id) == calendars.CONTINUOUS:
        b = ts - (ts % step_ns)
        return b, b + step_ns
    opens, closes = calendars.bar_grid(cal_id, tf, ts - 3 * DAY_NS, ts + DAY_NS, "regular")
    if len(opens):
        idx = int(np.searchsorted(opens, ts, side="right")) - 1
        if 0 <= idx < len(opens) and opens[idx] <= ts < closes[idx]:
            return int(opens[idx]), int(closes[idx])
    b = ts - (ts % step_ns)
    return b, b + step_ns


@dataclass(frozen=True)
class _FootprintParams:
    record: dict[str, Any]
    tf: str
    step_ns: int
    mode: str
    cal: str
    scope: str
    now: int
    today_utc_start: int
    start_ns: int
    end_ns: int
    has_explicit_start: bool
    price_step: float
    imbalance_ratio: float
    min_run: int
    environment: str
    is_cn: bool
    use_auto_hybrid: bool


async def _parse_footprint_request(ms, request: dict[str, Any]) -> _FootprintParams:
    environment = request.get("environment", "production")
    record = await ms.market.public.record(request["symbol"], environment=environment)
    tf = normalize_timeframe(request.get("timeframe") or "1m")
    step_ns = timeframe_nanoseconds(tf)
    if step_ns is None or step_ns > DAY_NS:
        raise MarketError("invalid_input", t("Footprint supports intraday and daily timeframes"))
    mode = str(request.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "trades"):
        raise MarketError("invalid_input", t("Footprint mode must be auto or trades"))
    cal = record["calendarId"]
    scope = "continuous" if calendars.canonical(cal) == calendars.CONTINUOUS else "regular"
    now = now_ns()
    end_ns = instant(request.get("end"), cal, inclusive_end=True) or now
    parsed_start = instant(request.get("start"), cal)
    start_ns = parsed_start if parsed_start is not None else (end_ns - ms._default_footprint_span(step_ns))
    return _FootprintParams(
        record=record, tf=tf, step_ns=step_ns, mode=mode, cal=cal, scope=scope,
        now=now, today_utc_start=(now // DAY_NS) * DAY_NS, start_ns=start_ns, end_ns=end_ns,
        has_explicit_start=(parsed_start is not None), price_step=float(request.get("priceStep") or 0.0),
        imbalance_ratio=float(request.get("imbalanceRatio") or 3.0), min_run=int(request.get("minImbalanceRun") or 3),
        environment=environment, is_cn=(str(record.get("venueId") or "").upper() == "CN"),
        use_auto_hybrid=(mode == "auto" and step_ns >= 5 * 60 * NS),
    )


def _is_fragmented_today_bar(
    b_open: int, b_close: int, spans: list[list], params: _FootprintParams, incomplete_spans: list[tuple[int, int]]
) -> bool:
    if params.step_ns < 4 * 3600 * NS or b_close <= params.today_utc_start:
        return False
    effective_end = min(b_close, params.now)
    dur = effective_end - b_open
    if dur <= 0:
        return False
    inc_overlap = sum(
        max(0, min(effective_end, hi) - max(b_open, lo))
        for lo, hi in incomplete_spans
        if lo < effective_end and hi > b_open
    )
    if inc_overlap > 0.15 * dur:
        return True
    if spans and sum(hi - lo for lo, hi in Spans.missing(spans, b_open, effective_end)) > 0.15 * dur:
        return True
    return False


def _build_cached_bars(
    ms,
    opens: np.ndarray,
    closes: np.ndarray,
    indices: Sequence[int],
    *,
    cache_key: tuple,
    now: int,
    builder: Callable[[np.ndarray, np.ndarray], list[dict[str, Any]]],
) -> dict[int, dict[str, Any]]:
    cached_map = ms._closed_bar_snapshot(cache_key)
    miss_idx = [i for i in indices if int(opens[i]) not in cached_map or int(closes[i]) > now]
    built_by_t: dict[int, dict[str, Any]] = {}
    if miss_idx:
        built_by_t = {int(b["time"]): b for b in builder(opens[miss_idx], closes[miss_idx])}
        new_closed: dict[int, dict[str, Any] | None] = {}
        for i in miss_idx:
            bo = int(opens[i])
            if int(closes[i]) <= now:
                val = built_by_t.get(bo)
                cached_map[bo] = val
                new_closed[bo] = val
        ms._closed_bar_put(cache_key, new_closed)

    out_by_t: dict[int, dict[str, Any]] = {}
    for i in indices:
        bo = int(opens[i])
        item = cached_map[bo] if (int(closes[i]) <= now and bo in cached_map) else built_by_t.get(bo)
        if item is not None:
            out_by_t[bo] = item
    return out_by_t


def _build_trades_only(
    ms, params: _FootprintParams, incomplete_spans: list[tuple[int, int]]
) -> tuple[list[dict[str, Any]], str, float | None]:
    opens, closes = calendars.bar_grid(params.cal, params.tf, params.start_ns, params.end_ns, params.scope)
    t_key = ms.trades_key(params.record, params.environment)
    ptr = ms.market.store.pointer(t_key)
    ptr_sig = ms._pointer_sig(t_key)
    default_side = "inferred" if params.is_cn else "exchange"
    if not ptr_sig or len(opens) == 0:
        return [], default_side, None
    read_lo = int(opens[0])
    read_hi = int(closes[-1])
    trades = ms._read_trades_cached(
        params.record, read_lo, read_hi, environment=params.environment, sig=ptr_sig
    )
    if not trades or len(trades.get("time", ())) == 0:
        return [], default_side, None
    if params.price_step > 0:
        step = params.price_step
    else:
        step_ck = (t_key, params.tf, "trades", int(opens[0]), int(closes[-1]), ptr_sig)
        cached_step = ms._get_auto_step_cached(step_ck)
        if cached_step is not None:
            step = cached_step
        else:
            step = _auto_footprint_step(trades, opens, closes)
            ms._set_auto_step_cached(step_ck, step)
    side_kind = "inferred" if params.is_cn else ("exchange" if np.any(trades["side"] != 0) else "inferred")
    spans = (ptr.get("spans") or []) if ptr else []
    bar_ck = (
        t_key, params.tf, "trades", float(step), float(params.imbalance_ratio), int(params.min_run), side_kind, ptr_sig
    )
    by_t = _build_cached_bars(
        ms, opens, closes, range(len(opens)), cache_key=bar_ck, now=params.now,
        builder=lambda o, c: build_footprint_bars(
            o, c, trades, price_step=step, imbalance_ratio=params.imbalance_ratio,
            min_run=params.min_run, side_kind=side_kind,
        ),
    )
    bars_out: list[dict[str, Any]] = []
    for i in range(len(opens)):
        b_open, b_close = int(opens[i]), int(closes[i])
        if params.mode == "trades" and _is_fragmented_today_bar(b_open, b_close, spans, params, incomplete_spans):
            continue
        item = by_t.get(b_open)
        if item is not None:
            bars_out.append(item)
    return bars_out, side_kind, step


def _inspect_local_trades(
    ms, params: _FootprintParams
) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray], SeriesKey | None, tuple, list[float], list[bool], list[int]]:
    opens, closes = calendars.bar_grid(params.cal, params.tf, params.start_ns, params.end_ns, params.scope)
    if len(opens) == 0:
        return opens, closes, {}, None, (), [], [], []
    t_key = ms.trades_key(params.record, params.environment)
    ptr = ms.market.store.pointer(t_key)
    ptr_sig = ms._pointer_sig(t_key)
    spans = (ptr.get("spans") or []) if ptr else []
    read_lo = int(opens[0])
    read_hi = int(closes[-1])
    trades = (
        ms._read_trades_cached(params.record, read_lo, read_hi, environment=params.environment, sig=ptr_sig)
        if ptr_sig else {}
    )
    t_times = np.asarray(trades.get("time", ()), dtype=np.int64) if trades else np.empty(0, dtype=np.int64)
    t_sizes = np.asarray(trades.get("size", ()), dtype=np.float64) if trades else np.empty(0, dtype=np.float64)
    lefts = np.searchsorted(t_times, opens, side="left")
    rights = np.searchsorted(t_times, closes, side="left")
    trade_vols: list[float] = []
    definite_real: list[bool] = []
    need_sub_idx: list[int] = []
    for i in range(len(opens)):
        lo, hi = int(lefts[i]), int(rights[i])
        has_tr = hi > lo
        trade_vols.append(float(np.sum(t_sizes[lo:hi])) if has_tr else 0.0)
        b_open, b_close = int(opens[i]), int(closes[i])
        is_non_today_complete = (
            has_tr and b_close <= params.today_utc_start and bool(spans) and not Spans.missing(spans, b_open, b_close)
        )
        definite_real.append(is_non_today_complete)
        if not is_non_today_complete:
            need_sub_idx.append(i)
    return opens, closes, trades, t_key, ptr_sig, trade_vols, definite_real, need_sub_idx


def _partition_hybrid_indices(
    opens: np.ndarray,
    closes: np.ndarray,
    definite_real: list[bool],
    trade_vols: list[float],
    sub_cols: dict[str, np.ndarray],
) -> tuple[list[int], list[int]]:
    has_sub = bool(sub_cols) and bars.length(sub_cols) > 0
    s_times = np.asarray(sub_cols["time"], dtype=np.int64) if has_sub else np.empty(0, dtype=np.int64)
    s_vol_raw = (
        np.asarray(sub_cols["volume"], dtype=np.float64)
        if has_sub and "volume" in sub_cols else np.empty(0, dtype=np.float64)
    )
    s_lefts = np.searchsorted(s_times, opens, side="left") if has_sub else np.zeros(len(opens), dtype=np.int64)
    s_rights = np.searchsorted(s_times, closes, side="left") if has_sub else np.zeros(len(opens), dtype=np.int64)

    real_indices: list[int] = []
    est_indices: list[int] = []
    for i in range(len(opens)):
        if definite_real[i]:
            real_indices.append(i)
            continue
        has_tr = trade_vols[i] > 0.0
        slo, shi = int(s_lefts[i]), int(s_rights[i])
        has_bar_sub = has_sub and shi > slo
        if has_tr:
            if not has_bar_sub:
                real_indices.append(i)
                continue
            sl_v = s_vol_raw[slo:shi]
            bar_vol = float(np.sum(np.where(np.isfinite(sl_v) & (sl_v > 0.0), sl_v, 0.0))) if len(s_vol_raw) else 0.0
            if bar_vol > 0.0 and trade_vols[i] >= 0.85 * bar_vol:
                real_indices.append(i)
                continue
        if has_bar_sub:
            est_indices.append(i)
    return real_indices, est_indices


def _resolve_hybrid_step(
    ms,
    params: _FootprintParams,
    t_key: SeriesKey | None,
    sub_key: SeriesKey | None,
    t_ptr_sig: tuple,
    sub_ptr_sig: tuple,
    local_trades: dict[str, np.ndarray],
    sub_cols: dict[str, np.ndarray],
    opens: np.ndarray,
    closes: np.ndarray,
    real_indices: list[int],
    est_indices: list[int],
) -> float:
    if params.price_step > 0:
        return params.price_step
    step_ck = (
        t_key, sub_key, params.tf, "auto", int(opens[0]), int(closes[-1]),
        t_ptr_sig if real_indices else (), sub_ptr_sig if est_indices else (),
    )
    cached_step = ms._get_auto_step_cached(step_ck)
    if cached_step is not None:
        return cached_step
    step = _auto_footprint_step_mixed(
        local_trades if real_indices else {},
        sub_cols if est_indices else {},
        opens, closes, real_indices, est_indices,
    )
    ms._set_auto_step_cached(step_ck, step)
    return step


def _build_auto_hybrid(
    ms,
    params: _FootprintParams,
    opens: np.ndarray,
    closes: np.ndarray,
    local_trades: dict[str, np.ndarray],
    t_key: SeriesKey | None,
    t_ptr_sig: tuple,
    trade_vols: list[float],
    definite_real: list[bool],
    sub_tf: str | None,
    sub_key: SeriesKey | None,
    sub_cols: dict[str, np.ndarray],
    sub_ptr_sig: tuple,
) -> tuple[list[dict[str, Any]], str, float | None]:
    has_local_trades = bool(local_trades) and len(local_trades.get("time", ())) > 0
    has_sub = bool(sub_cols) and bars.length(sub_cols) > 0
    if len(opens) == 0 or (not has_local_trades and not has_sub):
        return [], "inferred", None

    real_indices, est_indices = _partition_hybrid_indices(opens, closes, definite_real, trade_vols, sub_cols)
    if not real_indices and not est_indices:
        return [], "inferred", None
    step = _resolve_hybrid_step(
        ms, params, t_key, sub_key, t_ptr_sig, sub_ptr_sig, local_trades, sub_cols,
        opens, closes, real_indices, est_indices,
    )

    real_by_t: dict[int, dict[str, Any]] = {}
    if real_indices:
        real_side_kind = (
            "inferred" if params.is_cn else ("exchange" if np.any(local_trades["side"] != 0) else "inferred")
        )
        r_ck = (
            t_key, params.tf, "trades", float(step), float(params.imbalance_ratio),
            int(params.min_run), real_side_kind, t_ptr_sig,
        )
        real_by_t = _build_cached_bars(
            ms, opens, closes, real_indices, cache_key=r_ck, now=params.now,
            builder=lambda o, c: build_footprint_bars(
                o, c, local_trades, price_step=step, imbalance_ratio=params.imbalance_ratio,
                min_run=params.min_run, side_kind=real_side_kind,
            ),
        )

    est_by_t: dict[int, dict[str, Any]] = {}
    if est_indices and sub_key is not None:
        e_ck = (
            sub_key, sub_tf, params.tf, "auto_ohlcv", float(step), float(params.imbalance_ratio),
            int(params.min_run), sub_ptr_sig,
        )
        est_by_t = _build_cached_bars(
            ms, opens, closes, est_indices, cache_key=e_ck, now=params.now,
            builder=lambda o, c: build_footprint_bars_from_ohlcv(
                o, c, sub_cols, price_step=step, imbalance_ratio=params.imbalance_ratio, min_run=params.min_run,
            ),
        )

    merged_bars = [
        item for i in range(len(opens))
        if (item := real_by_t.get(int(opens[i])) or est_by_t.get(int(opens[i]))) is not None
    ]
    top_side = (
        "exchange" if merged_bars and all(b.get("sideKind") == "exchange" for b in merged_bars) else "inferred"
    )
    return merged_bars, top_side, step


def _fit_bars_window(
    base: dict[str, Any], slice_bars: list[dict[str, Any]], probe_cursor: str | None, *, from_tail: bool
) -> list[dict[str, Any]]:
    if not slice_bars:
        return []
    if fits({**base, "bars": slice_bars, "nextCursor": probe_cursor}):
        return slice_bars
    lo, hi, best = 1, len(slice_bars), 1
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = slice_bars[-mid:] if from_tail else slice_bars[:mid]
        if fits({**base, "bars": candidate, "nextCursor": probe_cursor}):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return slice_bars[-best:] if from_tail else slice_bars[:best]


def _paginate_footprint(
    base: dict[str, Any], all_bars: list[dict[str, Any]], request: dict[str, Any], *, has_explicit_start: bool
) -> tuple[list[dict[str, Any]], str | None]:
    total = len(all_bars)
    raw_cursor = request.get("cursor")
    req_limit = int(request["limit"]) if request.get("limit") is not None else None
    if isinstance(raw_cursor, str) and raw_cursor.startswith("before:"):
        tail_text = raw_cursor[7:]
        if not tail_text.isascii() or not tail_text.isdecimal():
            raise MarketError("invalid_input", t("Invalid page cursor"))
        end_idx = min(int(tail_text), total)
        window = all_bars[max(0, end_idx - req_limit):end_idx] if req_limit is not None else all_bars[:end_idx]
        page_bars = _fit_bars_window(base, window, f"before:{end_idx}", from_tail=True)
        start_idx = end_idx - len(page_bars)
        return page_bars, (f"before:{start_idx}" if start_idx > 0 else None)
    if raw_cursor is not None:
        start_idx = offset(request)
        window = all_bars[start_idx:start_idx + req_limit] if req_limit is not None else all_bars[start_idx:]
        page_bars = _fit_bars_window(base, window, str(start_idx + len(window)), from_tail=False)
        end_idx = start_idx + len(page_bars)
        return page_bars, (str(end_idx) if end_idx < total else None)
    if not has_explicit_start:
        window = all_bars[-req_limit:] if req_limit is not None else all_bars
        page_bars = _fit_bars_window(base, window, f"before:{total}", from_tail=True)
        start_idx = total - len(page_bars)
        return page_bars, (f"before:{start_idx}" if start_idx > 0 else None)
    window = all_bars[:req_limit] if req_limit is not None else all_bars
    probe = str(len(window)) if len(window) < total else None
    if fits({**base, "bars": window, "nextCursor": probe}):
        return window, probe
    page_bars = _fit_bars_window(base, window, f"before:{len(window)}", from_tail=True)
    start_idx = len(window) - len(page_bars)
    return page_bars, (f"before:{start_idx}" if start_idx > 0 else None)


async def _maybe_backfill_trades(
    ms,
    params: _FootprintParams,
    request: dict[str, Any],
    *,
    autofill_max_span_ns: int | None,
    max_units: int,
    archive_max_units: int,
    timeout_s: float,
    rest_max_calls: int,
    rest_timeout_s: float,
) -> list[tuple[int, int]]:
    incomplete_spans: list[tuple[int, int]] = []
    if params.use_auto_hybrid or request.get("cursor") is not None or max_units <= 0 or autofill_max_span_ns == 0:
        return incomplete_spans
    cap_span = autofill_max_span_ns if autofill_max_span_ns is not None else ms._max_autofill_span(params.step_ns)
    fill_start = (
        max(params.start_ns, params.end_ns - cap_span)
        if (params.has_explicit_start or autofill_max_span_ns is not None)
        else params.start_ns
    )
    await ms.ensure_footprint_trades(
        params.record, fill_start, params.end_ns,
        environment=params.environment, max_units=max_units, archive_max_units=archive_max_units,
        timeout_s=timeout_s, rest_max_calls=rest_max_calls, rest_timeout_s=rest_timeout_s,
        skip_today_rest=(params.mode == "trades" and params.step_ns >= 4 * 3600 * NS),
        incomplete_out=incomplete_spans,
    )
    return incomplete_spans


async def read_footprint_impl(
    ms,
    request: dict[str, Any],
    *,
    autofill_max_span_ns: int | None = None,
    max_units: int = 30,
    archive_max_units: int = 1,
    timeout_s: float = 25.0,
    rest_max_calls: int = 3,
    rest_timeout_s: float = 10.0,
) -> dict[str, Any]:
    params = await _parse_footprint_request(ms, request)
    incomplete_spans = await _maybe_backfill_trades(
        ms, params, request,
        autofill_max_span_ns=autofill_max_span_ns, max_units=max_units,
        archive_max_units=archive_max_units, timeout_s=timeout_s,
        rest_max_calls=rest_max_calls, rest_timeout_s=rest_timeout_s,
    )
    if not params.use_auto_hybrid:
        all_bars, side_kind, used_step = await in_worker(_build_trades_only, ms, params, incomplete_spans)
    else:
        opens, closes, local_trades, t_key, t_ptr_sig, trade_vols, definite_real, need_sub_idx = await in_worker(
            _inspect_local_trades, ms, params
        )
        sub_tf: str | None = None
        sub_key: SeriesKey | None = None
        sub_cols: dict[str, np.ndarray] = {}
        sub_ptr_sig: tuple = ()
        if need_sub_idx:
            sub_tf, sub_key, sub_cols, sub_ptr_sig = await ms._read_footprint_sub_bars(
                params.record, params.tf, params.step_ns, params.scope,
                int(opens[need_sub_idx[0]]), int(closes[need_sub_idx[-1]]),
                environment=params.environment, now=params.now, allow_fill=(request.get("cursor") is None),
                target_opens=opens[need_sub_idx], target_closes=closes[need_sub_idx],
            )
        all_bars, side_kind, used_step = await in_worker(
            _build_auto_hybrid,
            ms, params, opens, closes, local_trades, t_key, t_ptr_sig, trade_vols, definite_real,
            sub_tf, sub_key, sub_cols, sub_ptr_sig,
        )

    if params.price_step > 0:
        resolved_step: float | None = params.price_step
    elif used_step is not None and used_step > 0:
        resolved_step = used_step
    else:
        resolved_step = await ms._fallback_price_step(params.record, params.environment)
    base: dict[str, Any] = {
        "symbol": ms.market.public.spelling(params.record),
        "instrumentId": params.record["instrumentId"],
        "timeframe": params.tf,
        "priceStep": resolved_step,
        "sideKind": side_kind,
        "total": len(all_bars),
    }
    page_bars, next_cursor = _paginate_footprint(
        base, all_bars, request, has_explicit_start=params.has_explicit_start
    )
    return {**base, "bars": page_bars, "nextCursor": next_cursor}
