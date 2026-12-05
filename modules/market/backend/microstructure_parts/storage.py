"""Microstructure storage keys, bounded caches, trades I/O, bar volume backfill, and streaming POC."""

from __future__ import annotations

from typing import Any

import numpy as np

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import DAY_NS, NS, now_ns
from ..microstructure_calc import compute_poc_for_windows
from ..routing import in_worker
from ..store import SeriesKey, Spans


def trade_session_scope(instrument: dict[str, Any]) -> str:
    """Canonical trades/order-book sessionScope aligned with ``vocabulary.instruments.default_session_scope``."""
    cal = str(instrument.get("calendarId") or "24_7").strip().upper()
    return "continuous" if cal in ("24_7", "FX_24_5") else "regular"


def trades_key(instrument: dict[str, Any], environment: str = "production") -> SeriesKey:
    return SeriesKey(
        instrument["instrumentId"], "trades", "last", trade_session_scope(instrument), None, None, environment
    )


def order_book_key(instrument: dict[str, Any], environment: str = "production") -> SeriesKey:
    return SeriesKey(
        instrument["instrumentId"], "order_book", "last", trade_session_scope(instrument), "1m", None, environment
    )


def _resolve_trades_key(
    store, instrument_id: str, environment: str, explicit_key: SeriesKey | None
) -> SeriesKey:
    if explicit_key is not None:
        return explicit_key
    stored_trade_keys = [
        k
        for k in store.keys(instrument_id, environment=environment)
        if k.capability == "trades" and k.price_basis == "last" and k.import_id is None
    ]
    if stored_trade_keys:
        return next(
            (k for k in stored_trade_keys if (store.pointer(k) or {}).get("parts")),
            stored_trade_keys[0],
        )
    return SeriesKey(instrument_id, "trades", "last", "continuous", None, None, environment)


def _load_bar_trades_window(
    store,
    resolved_trades_key: SeriesKey,
    opens: np.ndarray,
    closes: np.ndarray,
    overlapping: np.ndarray,
    has_persisted_trades: bool,
    fallback_trades: tuple[np.ndarray, np.ndarray, np.ndarray] | None,
) -> tuple[list[int], np.ndarray, np.ndarray, np.ndarray] | None:
    if not has_persisted_trades:
        assert fallback_trades is not None
        t_times, t_sizes, t_sides = fallback_trades
        return np.flatnonzero(overlapping).tolist(), t_times, t_sizes, t_sides

    # Re-read current spans under both locks and keep only bars with complete [open, close) trade coverage.
    cur_t_ptr = store.pointer(resolved_trades_key)
    cur_spans = list(cur_t_ptr.get("spans") or []) if cur_t_ptr else []
    if not cur_spans:
        return None
    eligible_idx = [
        idx
        for idx in np.flatnonzero(overlapping).tolist()
        if not Spans.missing(cur_spans, int(opens[idx]), int(closes[idx]))
    ]
    if not eligible_idx:
        return None
    read_lo = int(opens[eligible_idx[0]])
    read_hi = int(closes[eligible_idx[-1]])
    stored_tr = store.read(resolved_trades_key, read_lo, read_hi)
    if not stored_tr or len(stored_tr.get("time", ())) == 0:
        return None
    return (
        eligible_idx,
        np.asarray(stored_tr["time"], dtype=np.int64),
        np.asarray(stored_tr["size"], dtype=np.float64),
        np.asarray(stored_tr["side"], dtype=np.int8),
    )


def _apply_bar_volumes(
    store,
    key: SeriesKey,
    pointer: dict[str, Any],
    existing: dict[str, np.ndarray],
    eligible_idx: list[int],
    t_times: np.ndarray,
    t_sizes: np.ndarray,
    t_sides: np.ndarray,
) -> bool:
    opens = existing["time"]
    closes = existing["close_time"]
    lefts = np.searchsorted(t_times, opens, side="left")
    rights = np.searchsorted(t_times, closes, side="left")
    valid_idx = [idx for idx in eligible_idx if rights[idx] > lefts[idx]]
    if not valid_idx:
        return False

    n = len(opens)
    buy_col = (
        np.asarray(existing["buyVolume"], dtype=np.float64).copy()
        if "buyVolume" in existing
        else np.full(n, np.nan, dtype=np.float64)
    )
    sell_col = (
        np.asarray(existing["sellVolume"], dtype=np.float64).copy()
        if "sellVolume" in existing
        else np.full(n, np.nan, dtype=np.float64)
    )
    for idx in valid_idx:
        a, b = int(lefts[idx]), int(rights[idx])
        sl_sizes = t_sizes[a:b]
        sl_sides = t_sides[a:b]
        buy_col[idx] = float(np.sum(sl_sizes[sl_sides > 0]))
        sell_col[idx] = float(np.sum(sl_sizes[sl_sides < 0]))
    patched = {**existing, "buyVolume": buy_col, "sellVolume": sell_col}
    written_times = set(patched["time"].tolist())
    preserved_repaired = [
        item for item in (pointer.get("repaired") or ()) if int(item["time"]) in written_times
    ]
    store.write(key, patched, source=pointer.get("source"), repaired=preserved_repaired)
    return True


def _backfill_single_bar_key(
    store,
    resolved_trades_key: SeriesKey,
    key: SeriesKey,
    lo_t: int,
    hi_t: int,
    now: int,
    has_persisted_trades: bool,
    fallback_trades: tuple[np.ndarray, np.ndarray, np.ndarray] | None,
) -> bool:
    with store.lock(resolved_trades_key), store.lock(key):
        pointer = store.pointer(key)
        if not pointer or not pointer.get("parts"):
            return False
        step = timeframe_nanoseconds(key.timeframe) if key.timeframe else DAY_NS
        margin = (step or DAY_NS) + (2 * 3600 * NS if (step is None or step >= DAY_NS) else 0)
        if pointer.get("last") is not None and int(pointer["last"]) + margin <= lo_t:
            return False
        if pointer.get("first") is not None and int(pointer["first"]) > hi_t:
            return False
        existing = store.read(key, lo_t - margin, hi_t + margin)
        if not existing or not bars.length(existing):
            return False
        opens = existing["time"]
        closes = existing["close_time"]
        overlapping = (closes > lo_t) & (opens <= hi_t) & (closes <= now)
        if not overlapping.any():
            return False
        loaded = _load_bar_trades_window(
            store, resolved_trades_key, opens, closes, overlapping, has_persisted_trades, fallback_trades
        )
        if loaded is None:
            return False
        eligible_idx, t_times, t_sizes, t_sides = loaded
        return _apply_bar_volumes(store, key, pointer, existing, eligible_idx, t_times, t_sizes, t_sides)


def backfill_bar_volumes_from_trades(
    store,
    instrument_id: str,
    trades: dict[str, np.ndarray],
    *,
    environment: str = "production",
    only_key: SeriesKey | None = None,
    require_complete_span: bool | None = None,
    trades_key: SeriesKey | None = None,
) -> int:
    """Recompute & rewrite ``buyVolume`` and ``sellVolume`` on stored closed base K-line series.

    When persisted trades exist in ``store`` (the normal ``Data.commit`` / ``write_trades`` path),
    only closed bars whose full ``[open, close)`` range is covered in the trades pointer spans are
    updated, and their volumes are recomputed from ALL persisted trades read from ``store`` under
    both ``store.lock(trades_key)`` and ``store.lock(bar_key)`` — never from a partial batch slice.
    """
    if not trades or len(trades.get("time", ())) == 0:
        return 0
    in_times = np.asarray(trades["time"], dtype=np.int64)
    lo_t, hi_t = int(np.min(in_times)), int(np.max(in_times))
    now = now_ns()

    resolved_key = _resolve_trades_key(store, instrument_id, environment, trades_key)
    with store.lock(resolved_key):
        t_ptr = store.pointer(resolved_key)
        has_persisted_trades = bool(t_ptr and t_ptr.get("parts"))
        trades_spans = list(t_ptr.get("spans") or []) if has_persisted_trades else []

    if has_persisted_trades and not trades_spans:
        # Unfetched partial live recording slices must never overwrite historical closed bars.
        return 0
    if require_complete_span and not has_persisted_trades:
        return 0

    fallback_trades: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    if not has_persisted_trades:
        t_sizes_in = np.asarray(trades["size"], dtype=np.float64)
        t_sides_in = np.asarray(trades["side"], dtype=np.int8)
        order = np.argsort(in_times, kind="mergesort")
        fallback_trades = (in_times[order], t_sizes_in[order], t_sides_in[order])

    candidate_keys = [only_key] if only_key is not None else store.keys(instrument_id, environment=environment)
    updated = 0
    for key in candidate_keys:
        if key.capability != "ohlcv" or key.price_basis != "last" or key.import_id is not None:
            continue
        if _backfill_single_bar_key(
            store, resolved_key, key, lo_t, hi_t, now, has_persisted_trades, fallback_trades
        ):
            updated += 1
    return updated


def pointer_sig(store, key: SeriesKey) -> tuple:
    pointer = store.pointer(key)
    if not pointer:
        return ()
    parts = pointer.get("parts") or ()
    if isinstance(parts, dict):
        items = sorted(parts.items())
        return (
            pointer.get("first"),
            pointer.get("last"),
            tuple((k, v.get("rows") if isinstance(v, dict) else v) for k, v in items),
        )
    return (
        pointer.get("first"),
        pointer.get("last"),
        tuple(
            (p.get("file") or p.get("month"), p.get("rows"), p.get("last"))
            if isinstance(p, dict)
            else p
            for p in parts
        ),
    )


def invalidate_trades_cache(ms, key: SeriesKey) -> None:
    with ms._cache_lock:
        for cache in (ms._trade_day_cache, ms._closed_bar_cache, ms._auto_step_cache):
            stale = [ck for ck in list(cache) if ck[0] == key]
            for ck in stale:
                cache.pop(ck, None)


def get_auto_step_cached(ms, key: tuple) -> float | None:
    with ms._cache_lock:
        val = ms._auto_step_cache.get(key)
        if val is not None:
            ms._auto_step_cache.move_to_end(key)
        return val


def set_auto_step_cached(ms, key: tuple, step: float) -> None:
    with ms._cache_lock:
        ms._auto_step_cache[key] = step
        ms._auto_step_cache.move_to_end(key)
        while len(ms._auto_step_cache) > 64:
            ms._auto_step_cache.popitem(last=False)


def closed_bar_snapshot(ms, key: tuple) -> dict[int, dict[str, Any] | None]:
    with ms._cache_lock:
        cached = ms._closed_bar_cache.get(key)
        if cached is None:
            return {}
        ms._closed_bar_cache.move_to_end(key)
        return dict(cached)


def closed_bar_put(ms, key: tuple, entries: dict[int, dict[str, Any] | None]) -> None:
    if not entries:
        return
    with ms._cache_lock:
        cached = ms._closed_bar_cache.get(key)
        if cached is None:
            cached = {}
            ms._closed_bar_cache[key] = cached
            while len(ms._closed_bar_cache) > 48:
                ms._closed_bar_cache.popitem(last=False)
        else:
            ms._closed_bar_cache.move_to_end(key)
        cached.update(entries)


def _read_trade_day(ms, key: SeriesKey, day: int, ptr_sig: tuple) -> dict[str, np.ndarray]:
    ck = (key, day, ptr_sig)
    with ms._cache_lock:
        cached = ms._trade_day_cache.get(ck)
        if cached is not None:
            ms._trade_day_cache.move_to_end(ck)
            return cached
    d_start = day * DAY_NS
    raw = ms.market.store.read(key, d_start, d_start + DAY_NS)
    if raw and len(raw.get("time", ())) > 0:
        cached = {
            "time": np.asarray(raw["time"], dtype=np.int64),
            "price": np.asarray(raw["price"], dtype=np.float64),
            "size": np.asarray(raw["size"], dtype=np.float64),
            "side": np.asarray(raw["side"], dtype=np.int8),
        }
    else:
        cached = {}
    with ms._cache_lock:
        ms._trade_day_cache[ck] = cached
        ms._trade_day_cache.move_to_end(ck)
        while len(ms._trade_day_cache) > 20:
            ms._trade_day_cache.popitem(last=False)
    return cached


def read_trades_cached(
    ms,
    record: dict[str, Any],
    start: int,
    end: int,
    *,
    environment: str = "production",
    sig: tuple | None = None,
) -> dict[str, np.ndarray]:
    """Read trades across ``[start, end)`` using bounded thread-safe UTC-day decoded NumPy cache."""
    if end <= start or end - start > 16 * DAY_NS:
        return ms.read_trades(record, start, end, environment=environment)
    key = ms.trades_key(record, environment)
    ptr_sig = ms._pointer_sig(key) if sig is None else sig
    if not ptr_sig:
        return {}
    day_lo = start // DAY_NS
    day_hi = (end - 1) // DAY_NS
    chunks: list[dict[str, np.ndarray]] = []
    for d in range(day_lo, day_hi + 1):
        cached = _read_trade_day(ms, key, d, ptr_sig)
        if not cached:
            continue
        t_col = cached["time"]
        lo = int(np.searchsorted(t_col, start, side="left")) if d == day_lo else 0
        hi = int(np.searchsorted(t_col, end, side="left")) if d == day_hi else len(t_col)
        if hi > lo:
            chunks.append({
                "time": t_col[lo:hi],
                "price": cached["price"][lo:hi],
                "size": cached["size"][lo:hi],
                "side": cached["side"][lo:hi],
            })
    if not chunks:
        return {}
    if len(chunks) == 1:
        return chunks[0]
    return {
        "time": np.concatenate([c["time"] for c in chunks]),
        "price": np.concatenate([c["price"] for c in chunks]),
        "size": np.concatenate([c["size"] for c in chunks]),
        "side": np.concatenate([c["side"] for c in chunks]),
    }


async def sync_bar_volumes_from_trades(
    ms,
    instrument_id: str,
    trades: dict[str, np.ndarray],
    *,
    environment: str = "production",
    trades_key: SeriesKey | None = None,
) -> int:
    """Async backfill helper that holds each OHLCV series' ``data.lock(bar_key)`` before updating."""
    if not trades or len(trades.get("time", ())) == 0:
        return 0
    if trades_key is None:
        rec = await in_worker(ms.market.identity.record, instrument_id)
        if rec is not None:
            trades_key = ms.trades_key(rec, environment)
    bar_keys = [
        key
        for key in await in_worker(ms.market.store.keys, instrument_id, environment=environment)
        if key.capability == "ohlcv" and key.price_basis == "last" and key.import_id is None
    ]
    updated = 0
    for bar_key in bar_keys:
        async with ms.market.data.lock(bar_key):
            updated += await in_worker(
                backfill_bar_volumes_from_trades,
                ms.market.store,
                instrument_id,
                trades,
                environment=environment,
                only_key=bar_key,
                require_complete_span=True,
                trades_key=trades_key,
            )
    return updated


def write_trades(
    ms,
    instrument: dict[str, Any],
    trades: dict[str, np.ndarray],
    *,
    source: str,
    fetched: list[tuple[int, int]] = (),
    environment: str = "production",
) -> dict[str, Any]:
    """Store trades in monthly Parquet and recompute fully-covered closed base K-line buy/sell volumes."""
    key = ms.trades_key(instrument, environment)
    normalized: dict[str, np.ndarray] = {
        "time": np.asarray(trades["time"], dtype=np.int64),
        "price": np.asarray(trades["price"], dtype=np.float64),
        "size": np.asarray(trades["size"], dtype=np.float64),
        "side": np.asarray(trades["side"], dtype=np.int8),
    }
    if "trade_id" in trades:
        normalized["trade_id"] = np.asarray(trades["trade_id"])
    elif "id" in trades:
        normalized["id"] = np.asarray(trades["id"])
    pointer = ms.market.store.write(key, normalized, fetched=fetched, source=source)
    ms._invalidate_trades_cache(key)
    bars_updated = backfill_bar_volumes_from_trades(
        ms.market.store, instrument["instrumentId"], normalized, environment=environment, trades_key=key
    )
    return {"pointer": pointer, "barsUpdated": bars_updated}


def read_trades(
    ms, instrument: dict[str, Any], start: int | None, end: int | None, *, environment: str = "production"
) -> dict[str, np.ndarray]:
    key = ms.trades_key(instrument, environment)
    return ms.market.store.read(key, start, end)


def compute_poc(
    ms,
    instrument: dict[str, Any],
    opens: np.ndarray,
    closes: np.ndarray,
    *,
    price_step: float | None = None,
    price_mult: np.ndarray | None = None,
    environment: str = "production",
) -> np.ndarray:
    """Compute streaming POC from stored trades over ``[opens, closes)`` and scale by ``price_mult`` if adjusted."""
    if len(opens) == 0:
        return np.empty(0, dtype=np.float64)
    trades = ms.read_trades(instrument, int(opens[0]), int(closes[-1]), environment=environment)
    poc = compute_poc_for_windows(opens, closes, trades, price_step=price_step)
    if price_mult is not None and len(price_mult) == len(poc):
        poc = poc * price_mult
    return poc
