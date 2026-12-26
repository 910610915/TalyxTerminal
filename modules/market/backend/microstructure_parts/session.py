"""Live ``market.footprint_session`` stream: forming-bar seeding, bucket rollover, and reconnect backoff."""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from ..common import NS, MarketError, now_ns
from ..microstructure_calc import (
    _auto_price_step,
    _extract_live_trades,
    _parse_live_trade,
    build_footprint_bars,
)
from ..routing import in_worker

_FATAL_LIVE_CODES = frozenset({"unauthorized", "forbidden", "unsupported", "not_found", "invalid_input", "payment_required"})


@dataclass
class _LiveBucketState:
    resolved_live_step: float
    bucket_open: int | None = None
    bucket_close: int | None = None
    buf_t: list[int] = field(default_factory=list)
    buf_p: list[float] = field(default_factory=list)
    buf_s: list[float] = field(default_factory=list)
    buf_side: list[int] = field(default_factory=list)
    seeded_sigs: Counter[tuple[int, float, float, int]] = field(default_factory=Counter)
    seen_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    seeded_buckets: set[int] = field(default_factory=set)


def _build_live_bar_sync(
    b_open: int,
    b_close: int,
    ts_list: list[int],
    px_list: list[float],
    sz_list: list[float],
    sd_list: list[int],
    step: float,
    sk: str,
    imb_ratio: float,
    min_run: int,
) -> list[dict[str, Any]]:
    t_arr = np.asarray(ts_list, dtype=np.int64)
    p_arr = np.asarray(px_list, dtype=np.float64)
    s_arr = np.asarray(sz_list, dtype=np.float64)
    d_arr = np.asarray(sd_list, dtype=np.int8)
    if len(t_arr) > 1 and np.any(t_arr[1:] < t_arr[:-1]):
        order = np.argsort(t_arr, kind="mergesort")
        t_arr, p_arr, s_arr, d_arr = t_arr[order], p_arr[order], s_arr[order], d_arr[order]
    return build_footprint_bars(
        np.asarray([b_open], dtype=np.int64),
        np.asarray([b_close], dtype=np.int64),
        {"time": t_arr, "price": p_arr, "size": s_arr, "side": d_arr},
        price_step=step,
        imbalance_ratio=imb_ratio,
        min_run=min_run,
        side_kind=sk,
    )


async def _seed_live_bucket(
    ms, record: dict[str, Any], environment: str, b_open: int, b_close: int, state: _LiveBucketState
) -> int:
    if b_open in state.seeded_buckets:
        return 0
    state.seeded_buckets.add(b_open)
    if len(state.seeded_buckets) > 64:
        state.seeded_buckets.discard(min(state.seeded_buckets))
    stored = await in_worker(ms.read_trades, record, b_open, b_close, environment=environment)
    if not stored or not len(stored.get("time", ())):
        return 0
    seeded_counts = Counter(zip(state.buf_t, state.buf_p, state.buf_s, state.buf_side, strict=True))
    added = 0
    for t_v, p_v, s_v, d_v in zip(
        stored["time"].tolist(),
        stored["price"].tolist(),
        stored["size"].tolist(),
        stored["side"].tolist(),
        strict=True,
    ):
        sig = (int(t_v), float(p_v), float(s_v), int(d_v))
        if seeded_counts.get(sig, 0) > 0:
            seeded_counts[sig] -= 1
            continue
        state.seeded_sigs[sig] += 1
        state.buf_t.append(sig[0])
        state.buf_p.append(sig[1])
        state.buf_s.append(sig[2])
        state.buf_side.append(sig[3])
        added += 1
    return added


async def _preseed_forming_bucket(
    ms,
    record: dict[str, Any],
    cal_id: str,
    tf: str,
    step_ns: int,
    environment: str,
    snapshot: dict[str, Any],
    state: _LiveBucketState,
) -> None:
    # Pre-seed forming bucket ONLY when stored trades actually exist for the active forming bar.
    # Leaving bucket_open=None when empty ensures streams with historical/offset timestamps are never dropped.
    now_seed = now_ns()
    if snapshot["bars"]:
        last_b = snapshot["bars"][-1]
        lb_open, lb_close = int(last_b["time"]), int(last_b["closeTime"])
        if lb_open <= now_seed < lb_close:
            if await _seed_live_bucket(ms, record, environment, lb_open, lb_close, state) > 0:
                state.bucket_open, state.bucket_close = lb_open, lb_close
    if state.bucket_open is None:
        cur_open_now, cur_close_now = ms._bucket_bounds(cal_id, tf, step_ns, now_seed)
        if cur_open_now <= now_seed < cur_close_now:
            if await _seed_live_bucket(ms, record, environment, cur_open_now, cur_close_now, state) > 0:
                state.bucket_open, state.bucket_close = cur_open_now, cur_close_now


async def _build_state_bar_event(
    state: _LiveBucketState,
    *,
    step_ns: int,
    price_step: float,
    imb_ratio: float,
    min_run: int,
    sk: str,
    closed: bool,
) -> dict[str, Any] | None:
    assert state.bucket_open is not None
    step = price_step if price_step > 0 else (
        state.resolved_live_step if state.resolved_live_step > 0 else _auto_price_step(np.asarray(state.buf_p, dtype=np.float64))
    )
    built = await in_worker(
        _build_live_bar_sync,
        state.bucket_open,
        state.bucket_close or (state.bucket_open + step_ns),
        list(state.buf_t),
        list(state.buf_p),
        list(state.buf_s),
        list(state.buf_side),
        step,
        sk,
        imb_ratio,
        min_run,
    )
    if not built:
        return None
    return {"type": "bar", "bar": built[0], "closed": closed, "priceStep": step}


async def _ingest_live_trades(
    ms,
    record: dict[str, Any],
    cal_id: str,
    tf: str,
    step_ns: int,
    environment: str,
    raw_trades: list[dict[str, Any]],
    state: _LiveBucketState,
    *,
    is_cn: bool,
    price_step: float,
    imb_ratio: float,
    min_run: int,
    from_backfill: bool = False,
) -> list[dict[str, Any]]:
    emitted: list[dict[str, Any]] = []
    sk = "inferred" if is_cn else "exchange"
    # On reconnect backfill, deduplicate multiset against trades already in the active buffer so
    # inclusive overlap at max(buf_t) and already-flushed prints are never double-counted.
    buf_overlap: Counter[tuple[int, float, float, int]] = (
        Counter(zip(state.buf_t, state.buf_p, state.buf_s, state.buf_side, strict=True))
        if from_backfill
        else Counter()
    )
    for item in raw_trades:
        ts, px, sz, side_int, trade_sk = _parse_live_trade(record["venueId"], item)
        sk = "inferred" if is_cn else trade_sk
        if state.resolved_live_step <= 0 and px > 0:
            state.resolved_live_step = _auto_price_step(np.asarray([px], dtype=np.float64))
        b, b_end = ms._bucket_bounds(cal_id, tf, step_ns, ts)
        if state.bucket_open is not None and b < state.bucket_open:
            continue
        if state.bucket_open is not None and b > state.bucket_open and state.buf_t:
            closed_ev = await _build_state_bar_event(
                state, step_ns=step_ns, price_step=price_step, imb_ratio=imb_ratio, min_run=min_run, sk=sk, closed=True
            )
            if closed_ev is not None:
                emitted.append(closed_ev)
            state.buf_t, state.buf_p, state.buf_s, state.buf_side = [], [], [], []
            state.seeded_sigs.clear()
            buf_overlap.clear()
        if state.bucket_open != b:
            state.bucket_open = b
            state.bucket_close = b_end
            state.seeded_sigs.clear()
            buf_overlap.clear()
            await _seed_live_bucket(ms, record, environment, b, b_end, state)
            if from_backfill:
                buf_overlap = Counter(zip(state.buf_t, state.buf_p, state.buf_s, state.buf_side, strict=True))
        sig = (ts, px, sz, side_int)
        if from_backfill:
            if buf_overlap.get(sig, 0) > 0:
                buf_overlap[sig] -= 1
                continue
            state.seeded_sigs[sig] += 1
        elif state.seeded_sigs.get(sig, 0) > 0:
            state.seeded_sigs[sig] -= 1
            continue
        state.buf_t.append(ts)
        state.buf_p.append(px)
        state.buf_s.append(sz)
        state.buf_side.append(side_int)
    if state.bucket_open is not None and state.buf_t:
        open_ev = await _build_state_bar_event(
            state, step_ns=step_ns, price_step=price_step, imb_ratio=imb_ratio, min_run=min_run, sk=sk, closed=False
        )
        if open_ev is not None:
            emitted.append(open_ev)
    return emitted


async def _initial_footprint_snapshot(
    ms,
    record: dict[str, Any],
    params: dict[str, Any],
    cal_id: str,
    tf: str,
    step_ns: int,
    environment: str,
) -> dict[str, Any]:
    now = now_ns()
    if step_ns <= 15 * 60 * NS:
        cur_open, _cur_close = ms._bucket_bounds(cal_id, tf, step_ns, now)
        forming_fill_start = max(cur_open, now - min(step_ns, 15 * 60 * NS))
        if now > forming_fill_start:
            await ms.ensure_footprint_trades(
                record, forming_fill_start, now,
                environment=environment, max_units=2, archive_max_units=0,
                timeout_s=3.5, rest_max_calls=2, rest_timeout_s=3.2,
            )
    return await ms._read_footprint_impl(
        {
            "symbol": params["instrument"]["instrumentId"],
            "timeframe": tf,
            "mode": params.get("mode") or "auto",
            "priceStep": params.get("priceStep"),
            "imbalanceRatio": params.get("imbalanceRatio", 3.0),
            "minImbalanceRun": params.get("minImbalanceRun", 3),
            "environment": environment,
        },
        autofill_max_span_ns=0, max_units=0, archive_max_units=0,
        timeout_s=0.0, rest_max_calls=0, rest_timeout_s=0.0,
    )


async def footprint_session(ms, params: dict[str, Any]):
    """Public ``market.footprint_session`` live stream: sends initial snapshot then live bar updates."""
    tf = normalize_timeframe(params.get("timeframe") or "1m")
    step_ns = timeframe_nanoseconds(tf) or 60 * NS
    if step_ns < 60 * NS:
        raise MarketError(
            "unsupported",
            t("Footprint charts require 1m or higher timeframes"),
        )
    environment = params.get("environment", "production")
    record = ms.market.instrument_record(params["instrument"])
    cal_id = record["calendarId"]
    snapshot = await _initial_footprint_snapshot(ms, record, params, cal_id, tf, step_ns, environment)
    yield {
        "type": "snapshot",
        "bars": snapshot["bars"],
        "sideKind": snapshot["sideKind"],
        "priceStep": snapshot.get("priceStep"),
    }
    ranked = ms.market.registry.rank(record, "trades", history=False)
    if not ranked:
        yield {
            "type": "status", "state": "degraded",
            "problem": MarketError("unsupported", t("No live trades source for {symbol}", symbol=record["symbol"])).problem(),
        }
        return
    source_id = ranked[0][0]
    target = ms.market.data.target(record, environment, source_id)
    entry = ms.market.registry.entry(source_id)
    price_step = float(params.get("priceStep") or 0.0)
    imb_ratio = float(params.get("imbalanceRatio") or 3.0)
    min_run = int(params.get("minImbalanceRun") or 3)
    is_cn = str(record.get("venueId") or "").upper() == "CN"
    state = _LiveBucketState(
        resolved_live_step=price_step if price_step > 0 else float(snapshot.get("priceStep") or 0.0)
    )
    await _preseed_forming_bucket(ms, record, cal_id, tf, step_ns, environment, snapshot, state)

    attempt = 0
    gap_started_ns: int | None = None
    while True:
        saw_gap = False
        try:
            async for event in entry.source.live(source_id, target, "trades", None, "last", None):
                etype = event.get("type")
                if etype == "status":
                    yield event
                    continue
                if etype == "gap":
                    saw_gap = True
                    if gap_started_ns is None:
                        gap_started_ns = max(state.buf_t) if state.buf_t else now_ns()
                    yield {"type": "status", "state": "degraded", "problem": event.get("problem")}
                    continue
                if etype == "subscribed":
                    attempt = 0
                    saw_gap = False
                    if gap_started_ns is not None:
                        fill_from = gap_started_ns
                        fill_to = now_ns()
                        gap_started_ns = None
                        if fill_to > fill_from:
                            try:
                                await ms.ensure_footprint_trades(
                                    record, fill_from, fill_to,
                                    environment=environment, max_units=4, archive_max_units=0,
                                    timeout_s=4.0, rest_max_calls=4, rest_timeout_s=3.5,
                                )
                            except MarketError:
                                pass
                            stored = await in_worker(ms.read_trades, record, fill_from, fill_to, environment=environment)
                            if stored and len(stored.get("time", ())):
                                backfilled = [
                                    {
                                        "time": int(t_v),
                                        "price": float(p_v),
                                        "amount": float(s_v),
                                        "side": "buy" if int(d_v) > 0 else "sell" if int(d_v) < 0 else None,
                                    }
                                    for t_v, p_v, s_v, d_v in zip(
                                        stored["time"].tolist(),
                                        stored["price"].tolist(),
                                        stored["size"].tolist(),
                                        stored["side"].tolist(),
                                        strict=True,
                                    )
                                ]
                                for bar_ev in await _ingest_live_trades(
                                    ms, record, cal_id, tf, step_ns, environment, backfilled, state,
                                    is_cn=is_cn, price_step=price_step, imb_ratio=imb_ratio, min_run=min_run,
                                    from_backfill=True,
                                ):
                                    yield bar_ev
                    yield {"type": "status", "state": "subscribed", "problem": None}
                    continue
                raw_trades = _extract_live_trades(event, state.seen_ids)
                if not raw_trades:
                    continue
                for bar_ev in await _ingest_live_trades(
                    ms, record, cal_id, tf, step_ns, environment, raw_trades, state,
                    is_cn=is_cn, price_step=price_step, imb_ratio=imb_ratio, min_run=min_run,
                ):
                    yield bar_ev
            if not saw_gap:
                return
            delay = ms._reconnect_backoff[min(attempt, len(ms._reconnect_backoff) - 1)]
            attempt += 1
            await asyncio.sleep(min(delay, 30.0))
        except asyncio.CancelledError:
            raise
        except MarketError as exc:
            if gap_started_ns is None:
                gap_started_ns = max(state.buf_t) if state.buf_t else now_ns()
            yield {"type": "status", "state": "degraded", "problem": exc.problem()}
            if exc.code in _FATAL_LIVE_CODES:
                return
            delay = ms._reconnect_backoff[min(attempt, len(ms._reconnect_backoff) - 1)]
            if exc.retry_at:
                delay = max(delay, (exc.retry_at - now_ns()) / 1e9)
            attempt += 1
            await asyncio.sleep(min(delay, 30.0))
