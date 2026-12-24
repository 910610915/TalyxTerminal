"""Microstructure storage keys, bounded caches, trades I/O, bar volume backfill, and streaming POC."""

from __future__ import annotations

from typing import Any

import numpy as np

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import DAY_NS, NS, now_ns
from ..microstructure_calc import _PRICE_EPS, _step_decimals, compute_poc_for_windows
from ..routing import in_worker
from ..store import SeriesKey, Spans, partition_bounds
from . import daily_store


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
    with store.lock_many(resolved_trades_key, key):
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
        step = timeframe_nanoseconds(key.timeframe) if key.timeframe else None
        if step is not None and step < 60 * NS:
            # Sub-minute bars (1s..30s) are already synthesized from/isolated from trade backfill.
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
        caches = [ms._trade_day_cache, ms._closed_bar_cache, ms._auto_step_cache]
        poc_cache = getattr(ms, "_poc_cache", None)
        if poc_cache is not None:
            caches.append(poc_cache)
        for cache in caches:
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


def _day_part_sig(store, key: SeriesKey, day: int, fallback_sig: tuple) -> tuple:
    """Stable per-day cache signature: only changes when parts overlapping ``day`` actually change."""
    d_start = day * DAY_NS
    d_end = d_start + DAY_NS
    parts = store.part_paths(key, d_start, d_end)
    if not parts:
        return ()
    return tuple((label, path.name) for label, path in parts) if parts else fallback_sig


def _read_trade_day(ms, key: SeriesKey, day: int, ptr_sig: tuple) -> dict[str, np.ndarray]:
    day_sig = _day_part_sig(ms.market.store, key, day, ptr_sig)
    if not day_sig:
        return {}
    ck = (key, day, day_sig)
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
        if key.capability == "ohlcv"
        and key.price_basis == "last"
        and key.import_id is None
        and (
            key.timeframe is None
            or (timeframe_nanoseconds(key.timeframe) or DAY_NS) >= 60 * NS
        )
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
    """Store trades in daily Parquet and recompute fully-covered closed base K-line buy/sell volumes."""
    key = ms.trades_key(instrument, environment)
    normalized = daily_store.normalize_trade_columns(trades)
    pointer = daily_store.write_daily_trades(ms.market.store, key, normalized, source=source, fetched=fetched)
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


def _poc_from_bins(vol_by_price: dict[float, float], min_px: float, max_px: float) -> float:
    if not vol_by_price:
        return float("nan")
    max_vol = max(vol_by_price.values())
    if max_vol <= 0:
        return float("nan")
    mid = 0.5 * (min_px + max_px)
    tol = max(1e-12, max_vol * 1e-12)
    best = [px for px, v in vol_by_price.items() if abs(v - max_vol) <= tol]
    return float(min(best, key=lambda px: (abs(px - mid), px)))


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
    """Compute streaming POC day-by-day using bounded UTC-day cache without full-range ``read_trades`` OOM."""
    n = len(opens)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    key = ms.trades_key(instrument, environment)
    store = ms.market.store
    ptr_sig = ms._pointer_sig(key)
    poc = np.full(n, np.nan, dtype=np.float64)
    if not ptr_sig:
        return poc

    win_lo = int(opens[0])
    win_hi = int(closes[-1])
    overlapping_parts = store.part_paths(key, win_lo, win_hi)
    if not overlapping_parts:
        return poc

    # Collect only UTC day indices backed by at least one stored part overlapping the bar window.
    stored_days: set[int] = set()
    for label, _path in overlapping_parts:
        lo_p, hi_p = partition_bounds("day", label)
        d0 = max(win_lo, lo_p) // DAY_NS
        d1 = (min(win_hi, hi_p) - 1) // DAY_NS
        for d in range(d0, d1 + 1):
            stored_days.add(d)
    if not stored_days:
        return poc

    poc_cache = getattr(ms, "_poc_cache", None)
    single_day_bars: dict[int, list[int]] = {}
    multi_day_bars: list[tuple[int, list[int]]] = []

    for i in range(n):
        b_open, b_close = int(opens[i]), int(closes[i])
        if b_close <= b_open:
            continue
        d_lo = b_open // DAY_NS
        d_hi = (b_close - 1) // DAY_NS
        if d_lo == d_hi:
            if d_lo in stored_days:
                single_day_bars.setdefault(d_lo, []).append(i)
        else:
            touched = [d for d in range(d_lo, d_hi + 1) if d in stored_days]
            if touched:
                multi_day_bars.append((i, touched))

    # 1. Single-day bars (all intraday 1m..4h and UTC 1d): read one day at a time via bounded day cache.
    for day, idxs in single_day_bars.items():
        day_sig = _day_part_sig(store, key, day, ptr_sig)
        if not day_sig:
            continue
        uncached: list[int] = []
        if poc_cache is not None:
            with ms._cache_lock:
                for idx in idxs:
                    ck = (key, day_sig, int(opens[idx]), int(closes[idx]), price_step)
                    hit = poc_cache.get(ck)
                    if hit is not None:
                        poc_cache.move_to_end(ck)
                        poc[idx] = hit
                    else:
                        uncached.append(idx)
        else:
            uncached = idxs
        if not uncached:
            continue
        day_trades = _read_trade_day(ms, key, day, ptr_sig)
        if not day_trades:
            continue
        u_arr = np.asarray(uncached, dtype=np.int64)
        vals = compute_poc_for_windows(opens[u_arr], closes[u_arr], day_trades, price_step=price_step)
        poc[u_arr] = vals
        if poc_cache is not None:
            with ms._cache_lock:
                for idx, val in zip(uncached, vals.tolist(), strict=True):
                    ck = (key, day_sig, int(opens[idx]), int(closes[idx]), price_step)
                    poc_cache[ck] = float(val)
                    poc_cache.move_to_end(ck)
                while len(poc_cache) > 8192:
                    poc_cache.popitem(last=False)

    # 2. Multi-day bars (e.g. 1w or exchange-local 1d crossing UTC midnight): stream day-by-day into price bins.
    if multi_day_bars:
        decimals = _step_decimals(price_step) if (price_step is not None and price_step > 0) else 8
        for idx, touched_days in multi_day_bars:
            b_open, b_close = int(opens[idx]), int(closes[idx])
            vol_by_price: dict[float, float] = {}
            min_px = float("inf")
            max_px = float("-inf")
            for day in touched_days:
                day_trades = _read_trade_day(ms, key, day, ptr_sig)
                if not day_trades:
                    continue
                t_arr = day_trades["time"]
                lo = int(np.searchsorted(t_arr, b_open, side="left"))
                hi = int(np.searchsorted(t_arr, b_close, side="left"))
                if hi <= lo:
                    continue
                p_sl = day_trades["price"][lo:hi]
                s_sl = day_trades["size"][lo:hi]
                min_px = min(min_px, float(np.min(p_sl)))
                max_px = max(max_px, float(np.max(p_sl)))
                if price_step is not None and price_step > 0:
                    q = np.floor(p_sl / price_step + _PRICE_EPS).astype(np.int64)
                    binned = np.round(q * price_step, decimals)
                else:
                    binned = np.round(p_sl, 8)
                uniq, inv = np.unique(binned, return_inverse=True)
                vols = np.bincount(inv, weights=s_sl)
                for px_v, v_sum in zip(uniq.tolist(), vols.tolist(), strict=True):
                    vol_by_price[px_v] = vol_by_price.get(px_v, 0.0) + float(v_sum)
            if vol_by_price:
                poc[idx] = _poc_from_bins(vol_by_price, min_px, max_px)

    if price_mult is not None and len(price_mult) == len(poc):
        poc = poc * price_mult
    return poc
