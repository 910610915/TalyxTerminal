"""Order-book snapshot storage (heatmap/DOM) and live recording manager (independent of autoUpdate)."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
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

_FATAL_RECORDING_CODES = frozenset({"unauthorized", "forbidden", "unsupported", "not_found", "invalid_input"})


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
    for rec_id in ms.recordings_doc.ids():
        doc = ms.recordings_doc.read(rec_id)
        if not doc:
            continue
        running = rec_id in ms._tasks and not ms._tasks[rec_id].done()
        stats = ms._stats.get(rec_id, {})
        out.append({
            **doc,
            "active": running,
            "rows": stats.get("rows", doc.get("rows", 0)),
            "lastAt": stats.get("lastAt", doc.get("lastAt")),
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
    if kind not in ("trades", "order_book"):
        raise MarketError("invalid_input", t("Recording supports trades or order_book"))
    if kind == "order_book" and instrument.get("venueId") == "CN":
        raise MarketError("unsupported", t("Order-book snapshot recording is not available for A-shares"))
    if not ms.market.registry.rank(instrument, kind, history=False):
        raise MarketError("unsupported", t("No live source for {kind}", kind=kind))
    rec_id = f"{instrument['instrumentId']}__{kind}"
    doc = {
        "id": rec_id,
        "instrumentId": instrument["instrumentId"],
        "symbol": ms.market.public.spelling(instrument),
        "venue": instrument["venueId"],
        "kind": kind,
        "priceStep": price_step,
        "environment": environment,
        "createdAt": iso_of_ns(now_ns()),
        "rows": 0,
        "lastAt": None,
    }
    await in_worker(ms.recordings_doc.write, rec_id, doc)
    if rec_id not in ms._tasks or ms._tasks[rec_id].done():
        task = asyncio.create_task(ms._record_loop(rec_id, instrument, kind, price_step, environment))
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
        if not doc or not doc.get("instrumentId") or not doc.get("kind"):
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
    trade_buf: list[tuple[int, float, float, int]] = field(default_factory=list)
    seen_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    attempt: int = 0
    saw_gap: bool = False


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
    await in_worker(
        ms.write_order_book_snapshot,
        instrument, ts, bids, asks,
        price_step=state.fixed_step, source=source_id, environment=environment,
    )
    stats["rows"] += 1
    stats["lastAt"] = iso_of_ns(ts)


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
) -> None:
    depth = 200 if kind == "order_book" else None
    async for event in entry.source.live(source_id, target, kind, None, "last", depth):
        etype = event.get("type")
        if etype == "subscribed":
            state.attempt = 0
            state.saw_gap = False
            stats["error"] = None
            continue
        if etype == "gap":
            state.saw_gap = True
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
                state.trade_buf.append((ts, px, sz, side_int))
            now_m = asyncio.get_running_loop().time()
            if state.trade_buf and (len(state.trade_buf) >= 200 or now_m - state.last_flush >= 5.0):
                await ms._flush_trades(instrument, state.trade_buf, source_id, environment, stats)
                state.trade_buf.clear()
                state.last_flush = now_m
        elif kind == "order_book" and etype in ("book", "observation"):
            await _handle_recording_book_event(ms, rec_id, instrument, event, source_id, environment, stats, state)


async def record_loop(
    ms, rec_id: str, instrument: dict[str, Any], kind: str, price_step: float, environment: str
) -> None:
    ranked = ms.market.registry.rank(instrument, kind, history=False)
    if not ranked:
        ms._stats[rec_id] = {"rows": 0, "error": t("No live source for {kind}", kind=kind)}
        return
    source_id = ranked[0][0]
    entry = ms.market.registry.entry(source_id)
    target = ms.market.data.target(instrument, environment, source_id)
    stats = ms._stats.setdefault(rec_id, {"rows": 0, "lastAt": None, "error": None})
    # Lock one consistent price_step per order-book recording sequence so grids never drift mid-series.
    state = _RecordingState(
        fixed_step=price_step if price_step > 0 else 0.0,
        last_flush=asyncio.get_running_loop().time(),
    )
    try:
        while True:
            state.saw_gap = False
            try:
                await _drain_recording_stream(
                    ms, rec_id, instrument, kind, source_id, entry, target, environment, stats, state
                )
                if state.trade_buf:
                    await ms._flush_trades(instrument, state.trade_buf, source_id, environment, stats)
                    state.trade_buf.clear()
                if not state.saw_gap:
                    return
                delay = ms._reconnect_backoff[min(state.attempt, len(ms._reconnect_backoff) - 1)]
                state.attempt += 1
                await asyncio.sleep(min(delay, 30.0))
            except asyncio.CancelledError:
                raise
            except MarketError as exc:
                if state.trade_buf:
                    await ms._flush_trades(instrument, state.trade_buf, source_id, environment, stats)
                    state.trade_buf.clear()
                stats["error"] = str(exc.message)[:200]
                if exc.code in _FATAL_RECORDING_CODES:
                    return
                delay = ms._reconnect_backoff[min(state.attempt, len(ms._reconnect_backoff) - 1)]
                if exc.retry_at:
                    delay = max(delay, (exc.retry_at - now_ns()) / 1e9)
                state.attempt += 1
                await asyncio.sleep(min(delay, 30.0))
            except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
                if state.trade_buf:
                    await ms._flush_trades(instrument, state.trade_buf, source_id, environment, stats)
                    state.trade_buf.clear()
                stats["error"] = str(exc)[:200]
                delay = ms._reconnect_backoff[min(state.attempt, len(ms._reconnect_backoff) - 1)]
                state.attempt += 1
                await asyncio.sleep(min(delay, 30.0))
    except asyncio.CancelledError:
        if state.trade_buf:
            await ms._flush_trades(instrument, state.trade_buf, source_id, environment, stats)
        raise


async def flush_trades(
    ms,
    instrument: dict[str, Any],
    buf: list[tuple[int, float, float, int]],
    source_id: str,
    environment: str,
    stats: dict[str, Any],
) -> None:
    if not buf:
        return
    cols = {
        "time": np.asarray([r[0] for r in buf], dtype=np.int64),
        "price": np.asarray([r[1] for r in buf], dtype=np.float64),
        "size": np.asarray([r[2] for r in buf], dtype=np.float64),
        "side": np.asarray([r[3] for r in buf], dtype=np.int8),
    }
    key = ms.trades_key(instrument, environment)
    async with ms.market.data.lock(key):
        await in_worker(ms.write_trades, instrument, cols, source=source_id, environment=environment)
    stats["rows"] += len(buf)
    stats["lastAt"] = iso_of_ns(int(cols["time"][-1]))


async def close_recordings(ms) -> None:
    for task in list(ms._tasks.values()):
        task.cancel()
    await asyncio.gather(*ms._tasks.values(), return_exceptions=True)
    ms._tasks.clear()
