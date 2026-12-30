"""Order-book snapshot storage (heatmap/DOM) and live recording manager (independent of autoUpdate)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from ..common import NS, MarketError, iso_of_ns, now_ns
from ..microstructure_calc import (
    _auto_price_step,
    _extract_live_trades,
    _parse_live_trade,
    bin_order_book,
)
from ..routing import in_worker
from . import daily_store

logger = logging.getLogger(__name__)

_RECORDABLE_KINDS = frozenset({"trades", "order_book", "liquidations"})
EXCHANGE_LIQ_VENUES = frozenset({"binance", "okx", "gate"})

_FATAL_RECORDING_CODES = frozenset({
    "unauthorized",
    "forbidden",
    "unsupported",
    "not_found",
    "invalid_input",
    "disk_full",
    "insufficient_space",
})
_DISK_FULL_CODES = frozenset({"disk_full", "insufficient_space"})


def write_order_book_snapshot(
    ms,
    instrument: dict[str, Any],
    ts_ns: int,
    bids: list,
    asks: list,
    *,
    price_step: float,
    source: str,
    environment: str = "production",
) -> None:
    bucket = ts_ns - (ts_ns % (60 * NS))
    binned = bin_order_book(bids, asks, price_step)
    key = ms.order_book_key(instrument, environment)
    cols = {
        "time": np.asarray([bucket], dtype=np.int64),
        "levels": np.asarray([json.dumps(binned, separators=(",", ":"))], dtype=object),
    }
    ms.market.store.write(key, cols, fetched=[(bucket, bucket + 60 * NS)], source=source)


def read_order_book(
    ms,
    instrument: dict[str, Any],
    start: int | None,
    end: int | None,
    *,
    environment: str = "production",
) -> list[dict[str, Any]]:
    key = ms.order_book_key(instrument, environment)
    cols = ms.market.store.read(key, start, end)
    if not cols or len(cols.get("time", ())) == 0:
        return []
    out = []
    for ts, raw in zip(cols["time"].tolist(), cols["levels"].tolist(), strict=True):
        parsed = json.loads(raw) if isinstance(raw, str) else {"bids": [], "asks": []}
        out.append({"time": str(int(ts)), "bids": parsed.get("bids", []), "asks": parsed.get("asks", [])})
    return out


def list_recordings(ms) -> list[dict[str, Any]]:
    out = []
    store = ms.market.store
    for rec_id in ms.recordings_doc.ids():
        doc = ms.recordings_doc.read(rec_id)
        if not doc:
            continue
        scope = str(doc.get("scope") or "instrument")
        running = rec_id in ms._tasks and not ms._tasks[rec_id].done()
        stats = ms._stats.get(rec_id, {})
        env = doc.get("environment") or "production"
        kind = doc.get("kind")
        if scope == "exchange":
            venue = str(doc.get("venue") or "")
            mt = daily_store.normalize_exchange_market_type(
                venue,
                str(doc.get("marketType") or "swap"),
                orientation=doc.get("orientation"),
            )
            orient = doc.get("orientation") or (
                "inverse" if mt.endswith("_inverse") else ("linear" if mt.endswith("_linear") else None)
            )
            ex_spans = (
                daily_store.read_exchange_spans(ms.market.root, venue, mt)
                if getattr(ms.market, "root", None) is not None and venue
                else []
            )
            gaps = max(0, len(ex_spans) - 1) if ex_spans else 0
            symbols_seen = stats.get("symbols")
            live_sym_cnt = len(symbols_seen) if isinstance(symbols_seen, set) else int(stats.get("symbolsCount") or 0)
            symbols_count = max(live_sym_cnt, int(doc.get("symbolsCount") or 0))
            rows_count = max(int(stats.get("rows") or 0), int(doc.get("rows") or 0))
            bytes_count = max(int(stats.get("bytes") or 0), int(doc.get("bytes") or 0))
            out.append({
                **doc,
                "scope": "exchange",
                "marketType": mt,
                "orientation": orient,
                "active": running,
                "connected": bool(stats.get("connected", running and not stats.get("error"))),
                "rows": rows_count,
                "bytes": bytes_count,
                "symbolsCount": symbols_count,
                "gaps": gaps,
                "lastAt": stats.get("lastAt") or doc.get("lastAt"),
                "error": stats.get("error"),
            })
            continue
        inst = ms.market.identity.record(doc["instrumentId"]) if doc.get("instrumentId") else None
        ptr = None
        if inst is not None and kind in _RECORDABLE_KINDS:
            if kind == "trades":
                key = ms.trades_key(inst, env)
            elif kind == "order_book":
                key = ms.order_book_key(inst, env)
            else:
                key = daily_store.liquidation_tick_key(inst, env)
            ptr = store.pointer(key)
        ptr_bytes = int(ptr.get("bytes") or 0) if ptr else 0
        ptr_rows = int(ptr.get("rows") or 0) if ptr else 0
        ptr_last = iso_of_ns(int(ptr["last"])) if (ptr and ptr.get("last") is not None) else None
        spans = (ptr.get("spans") or []) if ptr else []
        have_spans = [s for s in spans if len(s) >= 3 and s[2] == "have"]
        gaps = max(0, len(have_spans) - 1) if have_spans else 0
        out.append({
            **doc,
            "scope": scope,
            "active": running,
            "connected": bool(stats.get("connected", running and not stats.get("error"))),
            "rows": ptr_rows or stats.get("rows", doc.get("rows", 0)),
            "bytes": ptr_bytes,
            "gaps": gaps,
            "lastAt": stats.get("lastAt") or ptr_last or doc.get("lastAt"),
            "error": stats.get("error"),
        })
    return sorted(out, key=lambda r: r.get("createdAt", ""), reverse=True)


async def start_recording(
    ms,
    instrument: dict[str, Any],
    kind: str,
    *,
    price_step: float = 0.0,
    environment: str = "production",
) -> dict[str, Any]:
    if kind not in _RECORDABLE_KINDS:
        raise MarketError("invalid_input", t("Recording supports trades, order_book, or liquidations"))
    if kind == "order_book" and instrument.get("venueId") == "CN":
        raise MarketError("unsupported", t("Order-book snapshot recording is not available for A-shares"))
    ranked = ms.market.registry.rank(
        instrument,
        kind,
        None,
        history=False,
        granularity="tick" if kind == "liquidations" else None,
    )
    if not ranked:
        raise MarketError("unsupported", t("No live source for {kind}", kind=kind))
    rec_id = f"{instrument['instrumentId']}__{kind}"
    existing = await in_worker(ms.recordings_doc.read, rec_id)
    already_running = rec_id in ms._tasks and not ms._tasks[rec_id].done()
    if already_running and existing is not None:
        return {**existing, "active": True}
    doc = {
        "id": rec_id,
        "scope": "instrument",
        "instrumentId": instrument["instrumentId"],
        "symbol": ms.market.public.spelling(instrument),
        "venue": instrument["venueId"],
        "kind": kind,
        "priceStep": float((existing or {}).get("priceStep") or price_step),
        "environment": environment,
        "createdAt": (existing or {}).get("createdAt") or iso_of_ns(now_ns()),
        "rows": int((existing or {}).get("rows") or 0),
        "lastAt": (existing or {}).get("lastAt"),
    }
    await in_worker(ms.recordings_doc.write, rec_id, doc)
    task = asyncio.create_task(ms._record_loop(rec_id, instrument, kind, doc["priceStep"], environment))
    ms._tasks[rec_id] = task
    ms.market.track_task(task)
    return {**doc, "active": True}


async def start_exchange_recording(
    ms,
    venue_id: str,
    market_type: str = "swap",
    *,
    kind: str = "liquidations",
    orientation: str | None = None,
    environment: str = "production",
) -> dict[str, Any]:
    venue = str(venue_id or "").strip().lower()
    mt = daily_store.normalize_exchange_market_type(venue, market_type, orientation=orientation)
    orient = (
        "inverse" if mt.endswith("_inverse")
        else "linear" if mt.endswith("_linear")
        else None
    )
    if kind != "liquidations":
        raise MarketError("invalid_input", t("Exchange-wide recording supports liquidations only"))
    if venue not in ms.market.registry.entries:
        raise MarketError("not_found", t("No data source {source_id}", source_id=venue))
    entry = ms.market.registry.entry(venue)
    if not ms.market.registry.usable(entry) or not hasattr(entry.source, "live_exchange"):
        raise MarketError("unsupported", t("{venue} does not support exchange-wide liquidation recording", venue=venue))
    rec_id = f"venue__{venue}__{mt}__{kind}"
    existing = await in_worker(ms.recordings_doc.read, rec_id)
    doc = {
        "id": rec_id,
        "scope": "exchange",
        "instrumentId": None,
        "symbol": f"{venue}:{mt}",
        "venue": venue,
        "marketType": mt,
        "orientation": orient,
        "kind": kind,
        "priceStep": 0.0,
        "environment": environment,
        "createdAt": (existing or {}).get("createdAt") or iso_of_ns(now_ns()),
        "rows": int((existing or {}).get("rows") or 0),
        "bytes": int((existing or {}).get("bytes") or 0),
        "symbolsCount": int((existing or {}).get("symbolsCount") or 0),
        "lastAt": (existing or {}).get("lastAt"),
    }
    await in_worker(ms.recordings_doc.write, rec_id, doc)
    if rec_id not in ms._tasks or ms._tasks[rec_id].done():
        task = asyncio.create_task(exchange_record_loop(ms, rec_id, venue, mt, kind, environment))
        ms._tasks[rec_id] = task
        ms.market.track_task(task)
    return {**doc, "active": True}


async def stop_recording(ms, rec_id: str) -> dict[str, Any]:
    task = ms._tasks.pop(rec_id, None)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await in_worker(ms.recordings_doc.delete, rec_id)
    ms._stats.pop(rec_id, None)
    return {"id": rec_id, "stopped": True}


async def resume_recordings(ms) -> int:
    resumed = 0
    rec_ids = await in_worker(ms.recordings_doc.ids)
    for rec_id in rec_ids:
        doc = await in_worker(ms.recordings_doc.read, rec_id)
        if not doc or not doc.get("kind"):
            continue
        scope = str(doc.get("scope") or "instrument")
        if scope == "exchange":
            venue = str(doc.get("venue") or "").strip().lower()
            mt = daily_store.normalize_exchange_market_type(
                venue,
                str(doc.get("marketType") or "swap"),
                orientation=doc.get("orientation"),
            )
            if not venue or venue not in ms.market.registry.entries:
                continue
            if rec_id not in ms._tasks or ms._tasks[rec_id].done():
                task = asyncio.create_task(
                    exchange_record_loop(
                        ms, rec_id, venue, mt, doc["kind"], doc.get("environment") or "production"
                    )
                )
                ms._tasks[rec_id] = task
                ms.market.track_task(task)
                resumed += 1
            continue
        if not doc.get("instrumentId"):
            continue
        instrument = await in_worker(ms.market.identity.record, doc["instrumentId"])
        if instrument is None:
            continue
        if rec_id not in ms._tasks or ms._tasks[rec_id].done():
            task = asyncio.create_task(
                ms._record_loop(
                    rec_id,
                    instrument,
                    doc["kind"],
                    float(doc.get("priceStep") or 0.0),
                    doc.get("environment") or "production",
                )
            )
            ms._tasks[rec_id] = task
            ms.market.track_task(task)
            resumed += 1
    return resumed


@dataclass
class _RecordingState:
    fixed_step: float
    last_flush: float
    trade_buf: list[tuple[int, float, float, int, str]] = field(default_factory=list)
    liq_buf: list[tuple[int, float, float, float, str, str]] = field(default_factory=list)
    seen_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    book_buf: daily_store.OrderBookThrottleBuffer = field(default_factory=daily_store.OrderBookThrottleBuffer)
    span_start: int | None = None
    attempt: int = 0
    saw_gap: bool = False


async def _flush_order_book(
    ms,
    instrument: dict[str, Any],
    state: _RecordingState,
    source_id: str,
    environment: str,
    stats: dict[str, Any],
    now_mono: float,
) -> None:
    batch = state.book_buf.drain(now_mono)
    if not batch:
        return
    key = ms.order_book_key(instrument, environment)
    async with ms.market.data.lock(key):
        ptr = await in_worker(daily_store.write_daily_order_book_batch, ms.market.store, key, batch, source=source_id)
    if ptr is not None:
        stats["rows"] = int(ptr.get("rows") or 0)
        stats["bytes"] = int(ptr.get("bytes") or 0)
    last_ts = state.book_buf.last_event_ts or max(batch)
    stats["lastAt"] = iso_of_ns(int(last_ts))


async def _handle_recording_book_event(
    ms,
    rec_id: str,
    instrument: dict[str, Any],
    event: dict[str, Any],
    source_id: str,
    environment: str,
    stats: dict[str, Any],
    state: _RecordingState,
) -> None:
    etype = event.get("type")
    payload = event.get("row") if etype == "observation" else event
    if not isinstance(payload, dict) or ("bids" not in payload and "asks" not in payload):
        return
    state.attempt = 0
    state.saw_gap = False
    stats["error"] = None
    ts = int(payload["time"])
    bids, asks = payload.get("bids") or [], payload.get("asks") or []
    if state.fixed_step <= 0:
        ref_px = float(bids[0][0]) if bids else (float(asks[0][0]) if asks else 0.0)
        state.fixed_step = _auto_price_step(np.asarray([ref_px], dtype=np.float64)) if ref_px > 0 else 0.01
        existing_doc = await in_worker(ms.recordings_doc.read, rec_id)
        if existing_doc is not None:
            await in_worker(ms.recordings_doc.write, rec_id, {**existing_doc, "priceStep": state.fixed_step})
    now_m = asyncio.get_running_loop().time()
    if state.book_buf.update(ts, bids, asks, state.fixed_step, now_m):
        await _flush_order_book(ms, instrument, state, source_id, environment, stats, now_m)
    else:
        stats["lastAt"] = iso_of_ns(ts)


async def _flush_state_trades(
    ms,
    instrument: dict[str, Any],
    state: _RecordingState,
    source_id: str,
    environment: str,
    stats: dict[str, Any],
) -> None:
    if not state.trade_buf:
        return
    min_t = min(r[0] for r in state.trade_buf)
    max_t = max(r[0] for r in state.trade_buf)
    span_lo = min(state.span_start, min_t) if state.span_start is not None else min_t
    span_hi = max_t + 1
    await flush_trades(
        ms, instrument, state.trade_buf, source_id, environment, stats,
        fetched=[(span_lo, span_hi)] if span_hi > span_lo else (),
    )
    state.trade_buf.clear()
    state.span_start = span_hi


def _extract_liq_rows(event: dict[str, Any]) -> list[dict[str, Any]]:
    etype = event.get("type")
    if etype == "liquidation":
        return [event]
    if etype == "liquidations":
        rows = event.get("rows")
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    return []


async def _flush_state_liquidations(
    ms,
    instrument: dict[str, Any],
    state: _RecordingState,
    source_id: str,
    environment: str,
    stats: dict[str, Any],
    *,
    advance_span_to: int | None = None,
) -> None:
    key = daily_store.liquidation_tick_key(instrument, environment)
    now_t = advance_span_to if advance_span_to is not None else now_ns()
    if state.liq_buf:
        times = np.asarray([r[0] for r in state.liq_buf], dtype=np.int64)
        cols: dict[str, np.ndarray] = {
            "time": times,
            "price": np.asarray([r[1] for r in state.liq_buf], dtype=np.float64),
            "size": np.asarray([r[2] for r in state.liq_buf], dtype=np.float64),
            "notionalUsd": np.asarray([r[3] for r in state.liq_buf], dtype=np.float64),
            "side": np.asarray([r[4] for r in state.liq_buf], dtype=object),
            "eventId": np.asarray([r[5] for r in state.liq_buf], dtype=object),
        }
        min_t, max_t = int(np.min(times)), int(np.max(times))
        span_lo = min(state.span_start, min_t) if state.span_start is not None else min_t
        span_hi = max(max_t + 1, now_t)
        async with ms.market.data.lock(key):
            ptr = await in_worker(
                daily_store.write_daily_liquidations,
                ms.market.store,
                key,
                cols,
                source=source_id,
                fetched=[(span_lo, span_hi)] if span_hi > span_lo else (),
            )
        state.liq_buf.clear()
        state.span_start = span_hi
        stats["rows"] = int(ptr.get("rows") or 0)
        stats["bytes"] = int(ptr.get("bytes") or 0)
        stats["lastAt"] = iso_of_ns(max_t)
    elif state.span_start is not None and now_t > state.span_start:
        async with ms.market.data.lock(key):
            await in_worker(
                ms.market.store.write,
                key,
                None,
                fetched=[(state.span_start, now_t)],
                source=source_id,
            )
        state.span_start = now_t


async def _drain_recording_stream(
    ms,
    rec_id: str,
    instrument: dict[str, Any],
    kind: str,
    source_id: str,
    entry: Any,
    target: Any,
    environment: str,
    stats: dict[str, Any],
    state: _RecordingState,
    *,
    span_flush_interval_s: float | None = None,
) -> None:
    depth = 200 if kind == "order_book" else None
    flush_interval = (
        daily_store.EXCHANGE_SPAN_FLUSH_INTERVAL_S
        if span_flush_interval_s is None
        else float(span_flush_interval_s)
    )
    stream_it = entry.source.live(source_id, target, kind, None, "last", depth).__aiter__()
    pending: asyncio.Task[Any] | None = None
    try:
        while True:
            if kind == "liquidations":
                if pending is None:
                    pending = asyncio.ensure_future(stream_it.__anext__())
                pending_task = pending
                assert pending_task is not None
                done, _ = await asyncio.wait({pending_task}, timeout=flush_interval)
                if not done:
                    if state.span_start is not None or state.liq_buf:
                        await _flush_state_liquidations(ms, instrument, state, source_id, environment, stats)
                    continue
                pending = None
                try:
                    event = pending_task.result()
                except StopAsyncIteration:
                    break
            else:
                try:
                    event = await stream_it.__anext__()
                except StopAsyncIteration:
                    break
            etype = event.get("type")
            if etype == "subscribed":
                state.attempt = 0
                state.saw_gap = False
                stats["error"] = None
                stats["connected"] = True
                if kind in ("trades", "liquidations") and state.span_start is None:
                    state.span_start = now_ns()
                continue
            if etype == "gap":
                if kind == "trades" and state.trade_buf:
                    await _flush_state_trades(ms, instrument, state, source_id, environment, stats)
                elif kind == "order_book" and state.book_buf.pending:
                    await _flush_order_book(ms, instrument, state, source_id, environment, stats, asyncio.get_running_loop().time())
                elif kind == "liquidations":
                    await _flush_state_liquidations(ms, instrument, state, source_id, environment, stats)
                state.saw_gap = True
                state.span_start = None
                stats["connected"] = False
                prob = event.get("problem") or {}
                if prob.get("message"):
                    stats["error"] = str(prob["message"])[:200]
                continue
            if kind == "trades" and etype in ("trade", "trades"):
                state.attempt = 0
                state.saw_gap = False
                stats["error"] = None
                for item in _extract_live_trades(event, state.seen_ids):
                    ts, px, sz, side_int, _ = _parse_live_trade(instrument["venueId"], item)
                    raw_tid = item.get("trade_id") if item.get("trade_id") is not None else item.get("id")
                    tid = "" if raw_tid is None else str(raw_tid)
                    state.trade_buf.append((ts, px, sz, side_int, tid))
                now_m = asyncio.get_running_loop().time()
                if state.trade_buf and (
                    len(state.trade_buf) >= daily_store.TRADE_FLUSH_ROWS
                    or now_m - state.last_flush >= daily_store.TRADE_FLUSH_INTERVAL_S
                ):
                    await _flush_state_trades(ms, instrument, state, source_id, environment, stats)
                    state.last_flush = now_m
            elif kind == "liquidations" and etype in ("liquidation", "liquidations"):
                state.attempt = 0
                state.saw_gap = False
                stats["error"] = None
                stats["connected"] = True
                for item in _extract_liq_rows(event):
                    try:
                        ts = int(item["time"])
                        px = float(item["price"])
                        sz = float(item["size"])
                        notional = float(item["notionalUsd"])
                        side_s = str(item["side"]).strip().lower()
                        if side_s not in ("long", "short"):
                            continue
                        eid = "" if item.get("eventId") is None else str(item["eventId"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    state.liq_buf.append((ts, px, sz, notional, side_s, eid))
                now_m = asyncio.get_running_loop().time()
                if state.liq_buf and (
                    len(state.liq_buf) >= 100
                    or now_m - state.last_flush >= daily_store.TRADE_FLUSH_INTERVAL_S
                ):
                    await _flush_state_liquidations(ms, instrument, state, source_id, environment, stats)
                    state.last_flush = now_m
            elif kind == "order_book" and etype in ("book", "observation"):
                await _handle_recording_book_event(ms, rec_id, instrument, event, source_id, environment, stats, state)
    finally:
        await _close_stream_task(pending, stream_it)


_EXCHANGE_LEDGER_SAFETY_LAG_NS = 2 * NS


def _is_disk_full_oserror(exc: OSError) -> bool:
    return (
        getattr(exc, "errno", None) == 28
        or getattr(exc, "winerror", None) == 112
        or "No space" in str(exc)
        or "not enough space" in str(exc)
    )


def _compute_reconnect_delay(backoff: tuple[float, ...], attempt: int, retry_at: int | None = None) -> float:
    delay = float(backoff[min(attempt, len(backoff) - 1)])
    if retry_at:
        delay = max(delay, (retry_at - now_ns()) / 1e9)
    return min(delay, 30.0)


async def _close_stream_task(pending: asyncio.Task[Any] | None, stream_it: Any) -> None:
    if pending is not None and not pending.done():
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    aclose = getattr(stream_it, "aclose", None)
    if aclose is not None:
        await aclose()


def _classify_recording_error(exc: MarketError | OSError) -> tuple[bool, bool, str, int | None]:
    """Return ``(is_disk_full, is_fatal, message, retry_at)`` for recoverable vs terminal stream errors."""
    if isinstance(exc, MarketError):
        return (
            exc.code in _DISK_FULL_CODES,
            exc.code in _FATAL_RECORDING_CODES,
            str(exc.message)[:200],
            exc.retry_at,
        )
    disk_full = _is_disk_full_oserror(exc)
    return (disk_full, disk_full, str(exc)[:200], None)


async def _safe_flush_on_exit(
    ms,
    instrument: dict[str, Any],
    kind: str,
    state: _RecordingState,
    source_id: str,
    environment: str,
    stats: dict[str, Any],
) -> bool:
    """Flush buffered recording data on loop exit/error; returns False if disk is full."""
    try:
        if kind == "trades" and state.trade_buf:
            await _flush_state_trades(ms, instrument, state, source_id, environment, stats)
        elif kind == "order_book" and state.book_buf.pending:
            await _flush_order_book(ms, instrument, state, source_id, environment, stats, asyncio.get_running_loop().time())
        elif kind == "liquidations" and (state.liq_buf or state.span_start is not None):
            await _flush_state_liquidations(ms, instrument, state, source_id, environment, stats)
        return True
    except MarketError as exc:
        if exc.code in _DISK_FULL_CODES:
            stats["error"] = str(exc.message)[:200]
            state.trade_buf.clear()
            state.liq_buf.clear()
            state.book_buf.pending.clear()
            return False
        raise
    except OSError as exc:
        if _is_disk_full_oserror(exc):
            stats["error"] = str(exc)[:200]
            state.trade_buf.clear()
            state.liq_buf.clear()
            state.book_buf.pending.clear()
            return False
        raise


async def record_loop(
    ms, rec_id: str, instrument: dict[str, Any], kind: str, price_step: float, environment: str
) -> None:
    ranked = ms.market.registry.rank(
        instrument,
        kind,
        None,
        history=False,
        granularity="tick" if kind == "liquidations" else None,
    )
    if not ranked:
        ms._stats[rec_id] = {"rows": 0, "connected": False, "error": t("No live source for {kind}", kind=kind)}
        return
    source_id = ranked[0][0]
    entry = ms.market.registry.entry(source_id)
    target = ms.market.data.target(instrument, environment, source_id)
    stats = ms._stats.setdefault(rec_id, {"rows": 0, "connected": False, "lastAt": None, "error": None})
    stats["connected"] = False
    # Lock one consistent price_step per order-book recording sequence so grids never drift mid-series.
    state = _RecordingState(
        fixed_step=price_step if price_step > 0 else 0.0,
        last_flush=asyncio.get_running_loop().time(),
    )

    def _clear_all_buffers() -> None:
        state.trade_buf.clear()
        state.liq_buf.clear()
        state.book_buf.pending.clear()

    try:
        while True:
            state.saw_gap = False
            try:
                await _drain_recording_stream(
                    ms, rec_id, instrument, kind, source_id, entry, target, environment, stats, state
                )
                stats["connected"] = False
                if not await _safe_flush_on_exit(ms, instrument, kind, state, source_id, environment, stats):
                    return
                if not state.saw_gap:
                    return
                state.span_start = None
                delay = _compute_reconnect_delay(ms._reconnect_backoff, state.attempt)
                state.attempt += 1
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except (MarketError, OSError) as exc:
                stats["connected"] = False
                disk_full, fatal, msg, retry_at = _classify_recording_error(exc)
                stats["error"] = msg
                if disk_full:
                    _clear_all_buffers()
                    return
                if not await _safe_flush_on_exit(ms, instrument, kind, state, source_id, environment, stats):
                    return
                state.span_start = None
                if fatal:
                    return
                delay = _compute_reconnect_delay(ms._reconnect_backoff, state.attempt, retry_at)
                state.attempt += 1
                await asyncio.sleep(delay)
    except asyncio.CancelledError:
        stats["connected"] = False
        try:
            await _safe_flush_on_exit(ms, instrument, kind, state, source_id, environment, stats)
        except MarketError:
            pass
        except OSError as exc:
            if not _is_disk_full_oserror(exc):
                raise
        raise


async def flush_trades(
    ms,
    instrument: dict[str, Any],
    buf: Sequence[tuple[int, float, float, int] | tuple[int, float, float, int, str]],
    source_id: str,
    environment: str,
    stats: dict[str, Any],
    *,
    fetched: list[tuple[int, int]] | tuple[tuple[int, int], ...] | None = None,
) -> None:
    if not buf:
        return
    times = np.asarray([r[0] for r in buf], dtype=np.int64)
    cols: dict[str, np.ndarray] = {
        "time": times,
        "price": np.asarray([r[1] for r in buf], dtype=np.float64),
        "size": np.asarray([r[2] for r in buf], dtype=np.float64),
        "side": np.asarray([r[3] for r in buf], dtype=np.int8),
    }
    if any(len(r) > 4 and r[4] for r in buf):
        cols["trade_id"] = np.asarray([r[4] if len(r) > 4 else "" for r in buf], dtype=object)
    spans = list(fetched) if fetched is not None else [(int(np.min(times)), int(np.max(times)) + 1)]
    key = ms.trades_key(instrument, environment)
    async with ms.market.data.lock(key):
        res = await in_worker(
            ms.write_trades, instrument, cols, source=source_id, fetched=spans, environment=environment
        )
    ptr = res.get("pointer") if isinstance(res, dict) else None
    if ptr is not None:
        stats["rows"] = int(ptr.get("rows") or 0)
        stats["bytes"] = int(ptr.get("bytes") or 0)
    else:
        stats["rows"] = stats.get("rows", 0) + len(buf)
    stats["lastAt"] = iso_of_ns(int(np.max(times)))


async def _flush_exchange_liq_buffers(
    ms,
    venue_id: str,
    environment: str,
    buffers: dict[str, tuple[dict[str, Any], list[tuple[int, float, float, float, str, str]]]],
    stats: dict[str, Any],
    *,
    rec_id: str | None = None,
) -> None:
    if not buffers:
        return
    symbols_seen: set[str] = stats.setdefault("symbols", set())
    total_written = 0
    max_ts = 0
    for inst_id, (instrument, rows) in list(buffers.items()):
        if not rows:
            continue
        times = np.asarray([r[0] for r in rows], dtype=np.int64)
        cols: dict[str, np.ndarray] = {
            "time": times,
            "price": np.asarray([r[1] for r in rows], dtype=np.float64),
            "size": np.asarray([r[2] for r in rows], dtype=np.float64),
            "notionalUsd": np.asarray([r[3] for r in rows], dtype=np.float64),
            "side": np.asarray([r[4] for r in rows], dtype=object),
            "eventId": np.asarray([r[5] for r in rows], dtype=object),
        }
        key = daily_store.liquidation_tick_key(instrument, environment)
        async with ms.market.data.lock(key):
            ptr = await in_worker(
                daily_store.write_daily_liquidations,
                ms.market.store,
                key,
                cols,
                source=venue_id,
                fetched=[],
            )
        symbols_seen.add(inst_id)
        total_written += len(rows)
        max_ts = max(max_ts, int(np.max(times)))
        stats.setdefault("_bytes_by_inst", {})[inst_id] = int(ptr.get("bytes") or 0)
    buffers.clear()
    if total_written:
        stats["rows"] = int(stats.get("rows") or 0) + total_written
        base_bytes = int(stats.get("_persisted_bytes") or 0)
        stats["bytes"] = max(base_bytes, sum(stats.get("_bytes_by_inst", {}).values()))
        stats["symbolsCount"] = max(int(stats.get("symbolsCount") or 0), len(symbols_seen))
        stats["lastAt"] = iso_of_ns(max_ts)
        if rec_id:
            existing_doc = await in_worker(ms.recordings_doc.read, rec_id)
            if existing_doc is not None:
                await in_worker(
                    ms.recordings_doc.write,
                    rec_id,
                    {
                        **existing_doc,
                        "rows": stats["rows"],
                        "bytes": stats["bytes"],
                        "symbolsCount": stats["symbolsCount"],
                        "lastAt": stats["lastAt"],
                    },
                )


def _load_venue_contract_cache(
    ms,
    venue_id: str,
    *,
    market_type: str = "swap",
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load derivative-only ``(by_id, by_native, by_symbol)`` lookup maps for ``venue_id`` off the event loop.

    Strictly excludes spot instruments and respects margin orientation (``swap_linear`` vs ``swap_inverse``)
    so spot ``BTCUSDT``/``BTC_USDT`` never shadows perpetual contracts or corrupts ``contractSize``.
    """
    by_id: dict[str, dict[str, Any]] = {}
    by_native: dict[str, dict[str, Any]] = {}
    by_symbol: dict[str, dict[str, Any]] = {}
    identity = ms.market.identity
    db_fn = getattr(identity, "db", None)
    db: Any = db_fn() if callable(db_fn) else None
    if db is None:
        return by_id, by_native, by_symbol
    norm_mt = daily_store.normalize_exchange_market_type(venue_id, market_type)
    want_orient = (
        "inverse" if norm_mt.endswith("_inverse")
        else "linear" if norm_mt.endswith("_linear")
        else None
    )
    want_base_mt = "future" if norm_mt.startswith("future") else "swap"
    rows = db.execute(
        "SELECT record FROM instruments WHERE merged_into IS NULL AND kind = 'contract' "
        "AND json_extract(record, '$.venueId') = ? "
        "AND json_extract(record, '$.marketType') IN ('swap', 'future')",
        (venue_id,),
    ).fetchall()
    parsed_recs: list[dict[str, Any]] = []
    for (raw,) in rows:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if want_orient and str(rec.get("contractOrientation") or "").strip().lower() != want_orient:
            continue
        parsed_recs.append(rec)
    # Process matching base marketType & active contracts last so they take precedence on any collision.
    parsed_recs.sort(
        key=lambda r: (
            1 if str(r.get("marketType") or "").lower() == want_base_mt else 0,
            1 if r.get("active") is not False else 0,
        )
    )
    for rec in parsed_recs:
        iid = rec.get("instrumentId")
        if isinstance(iid, str) and iid:
            by_id[iid] = rec
        native = str(rec.get("nativeId") or "").strip()
        if native:
            by_native[native] = rec
            by_native[native.upper()] = rec
        sym = str(rec.get("symbol") or "").strip()
        if sym:
            by_symbol[sym] = rec
    return by_id, by_native, by_symbol


async def exchange_record_loop(
    ms,
    rec_id: str,
    venue_id: str,
    market_type: str,
    kind: str,
    environment: str,
    *,
    span_flush_interval_s: float | None = None,
) -> None:
    """Single-connection exchange-wide liquidation recording loop with single-file ``exchange_spans`` ledger."""
    entry = ms.market.registry.entries.get(venue_id)
    if entry is None or not hasattr(entry.source, "live_exchange"):
        ms._stats[rec_id] = {"rows": 0, "connected": False, "error": t("No exchange-wide stream for {venue}", venue=venue_id)}
        return
    mt = daily_store.normalize_exchange_market_type(venue_id, market_type)
    flush_interval = (
        daily_store.EXCHANGE_SPAN_FLUSH_INTERVAL_S
        if span_flush_interval_s is None
        else float(span_flush_interval_s)
    )
    persisted = await in_worker(ms.recordings_doc.read, rec_id) or {}
    stats = ms._stats.setdefault(
        rec_id,
        {
            "rows": int(persisted.get("rows") or 0),
            "bytes": int(persisted.get("bytes") or 0),
            "_persisted_bytes": int(persisted.get("bytes") or 0),
            "symbols": set(),
            "symbolsCount": int(persisted.get("symbolsCount") or 0),
            "connected": False,
            "lastAt": persisted.get("lastAt"),
            "error": None,
        },
    )
    buffers: dict[str, tuple[dict[str, Any], list[tuple[int, float, float, float, str, str]]]] = {}
    span_start: int | None = None
    attempt = 0
    last_event_flush = asyncio.get_running_loop().time()
    last_span_flush = last_event_flush
    unknown_warned: set[str] = set()
    catalog_refresh_triggered = False
    by_id_cache, by_native_cache, by_symbol_cache = await in_worker(
        _load_venue_contract_cache, ms, venue_id, market_type=mt
    )
    last_cache_refresh = asyncio.get_running_loop().time()

    async def _lookup_inst(item: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal by_id_cache, by_native_cache, by_symbol_cache, last_cache_refresh
        iid = item.get("instrumentId")
        native = str(item.get("nativeId") or item.get("instId") or "").strip()
        sym = str(item.get("symbol") or "").strip()
        found = (
            (by_id_cache.get(iid) if isinstance(iid, str) and iid else None)
            or (by_native_cache.get(native) or by_native_cache.get(native.upper()) if native else None)
            or (by_symbol_cache.get(sym) if sym else None)
        )
        if found is not None:
            return found
        now_m = asyncio.get_running_loop().time()
        if now_m - last_cache_refresh >= 5.0:
            by_id_cache, by_native_cache, by_symbol_cache = await in_worker(
                _load_venue_contract_cache, ms, venue_id, market_type=mt
            )
            last_cache_refresh = now_m
            found = (
                (by_id_cache.get(iid) if isinstance(iid, str) and iid else None)
                or (by_native_cache.get(native) or by_native_cache.get(native.upper()) if native else None)
                or (by_symbol_cache.get(sym) if sym else None)
            )
            if found is not None:
                return found
        if isinstance(iid, str) and iid:
            rec = await in_worker(ms.market.identity.record, iid)
            if rec is not None and rec.get("marketType") in ("swap", "future"):
                by_id_cache[iid] = rec
                return rec
        return None

    async def _flush_and_advance_ledger(*, end_ns: int | None = None, apply_safety_lag: bool = True) -> None:
        """Strictly flush RAM buffers to Parquet BEFORE advancing the ``exchange_spans`` ledger (MK-H1)."""
        nonlocal span_start, last_event_flush, last_span_flush
        await _flush_exchange_liq_buffers(ms, venue_id, environment, buffers, stats, rec_id=rec_id)
        last_event_flush = asyncio.get_running_loop().time()
        if span_start is None:
            return
        if end_ns is not None:
            cur = end_ns
        else:
            raw_now = now_ns()
            cur = max(span_start, raw_now - _EXCHANGE_LEDGER_SAFETY_LAG_NS) if apply_safety_lag else raw_now
        if cur > span_start and getattr(ms.market, "root", None) is not None:
            await in_worker(daily_store.advance_exchange_span, ms.market.root, venue_id, mt, span_start, cur)
            span_start = cur
        last_span_flush = asyncio.get_running_loop().time()

    try:
        while True:
            saw_gap = False
            retry_at_exc: int | None = None
            stream_it = entry.source.live_exchange(venue_id, mt, kind).__aiter__()
            pending: asyncio.Task[Any] | None = None
            try:
                while True:
                    if pending is None:
                        pending = asyncio.ensure_future(stream_it.__anext__())
                    pending_task = pending
                    assert pending_task is not None
                    done, _ = await asyncio.wait({pending_task}, timeout=flush_interval)
                    if not done:
                        await _flush_and_advance_ledger(apply_safety_lag=True)
                        continue
                    pending = None
                    try:
                        event = pending_task.result()
                    except StopAsyncIteration:
                        break
                    etype = event.get("type")
                    if etype == "subscribed":
                        attempt = 0
                        saw_gap = False
                        stats["error"] = None
                        stats["connected"] = True
                        if span_start is None:
                            span_start = now_ns()
                            last_span_flush = asyncio.get_running_loop().time()
                        continue
                    if etype == "gap":
                        await _flush_and_advance_ledger(apply_safety_lag=False)
                        span_start = None
                        saw_gap = True
                        stats["connected"] = False
                        prob = event.get("problem") or {}
                        if prob.get("message"):
                            stats["error"] = str(prob["message"])[:200]
                        continue
                    if etype in ("liquidation", "liquidations"):
                        attempt = 0
                        stats["error"] = None
                        stats["connected"] = True
                        if span_start is None:
                            span_start = now_ns()
                        for item in _extract_liq_rows(event):
                            inst = await _lookup_inst(item)
                            if inst is None:
                                raw_key = str(item.get("nativeId") or item.get("instId") or item.get("symbol") or "?")
                                if raw_key not in unknown_warned:
                                    unknown_warned.add(raw_key)
                                    logger.warning("Exchange liquidation recording %s saw uncataloged contract %s", venue_id, raw_key)
                                    if not catalog_refresh_triggered and hasattr(ms.market, "instruments"):
                                        catalog_refresh_triggered = True
                                        loader = getattr(ms.market.instruments, "start_loading", None)
                                        if callable(loader):
                                            loader()
                                continue
                            try:
                                ts = int(item["time"])
                                px = float(item["price"])
                                sz = float(item["size"])
                                notional = float(item["notionalUsd"])
                                side_s = str(item["side"]).strip().lower()
                                if side_s not in ("long", "short"):
                                    continue
                                eid = "" if item.get("eventId") is None else str(item["eventId"])
                            except (KeyError, TypeError, ValueError):
                                continue
                            iid = inst["instrumentId"]
                            if iid not in buffers:
                                buffers[iid] = (inst, [])
                            buffers[iid][1].append((ts, px, sz, notional, side_s, eid))
                        now_m = asyncio.get_running_loop().time()
                        if now_m - last_span_flush >= flush_interval:
                            # Always flush RAM buffers BEFORE advancing the span ledger!
                            await _flush_and_advance_ledger(apply_safety_lag=True)
                        elif buffers and (now_m - last_event_flush >= daily_store.TRADE_FLUSH_INTERVAL_S):
                            await _flush_exchange_liq_buffers(ms, venue_id, environment, buffers, stats, rec_id=rec_id)
                            last_event_flush = now_m
            except asyncio.CancelledError:
                raise
            except (MarketError, OSError) as exc:
                stats["connected"] = False
                disk_full, fatal, msg, retry_at_exc = _classify_recording_error(exc)
                stats["error"] = msg
                if disk_full:
                    buffers.clear()
                    return
                await _flush_and_advance_ledger(apply_safety_lag=False)
                span_start = None
                if fatal:
                    return
                saw_gap = True
            finally:
                await _close_stream_task(pending, stream_it)
            await _flush_and_advance_ledger(apply_safety_lag=False)
            if not saw_gap:
                stats["connected"] = False
                return
            span_start = None
            delay = _compute_reconnect_delay(ms._reconnect_backoff, attempt, retry_at_exc)
            attempt += 1
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        stats["connected"] = False
        try:
            await _flush_and_advance_ledger(apply_safety_lag=False)
        except (MarketError, OSError):
            pass
        raise


async def close_recordings(ms) -> None:
    for task in list(ms._tasks.values()):
        task.cancel()
    await asyncio.gather(*ms._tasks.values(), return_exceptions=True)
    ms._tasks.clear()
