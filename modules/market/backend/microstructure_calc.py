"""Pure microstructure computation kernels: trade normalization, footprint bucketing,
OHLCV intrabar footprint approximation, streaming POC, order-book binning, and auto price-step.

All functions in this module are pure, stateless, and safe to call from worker threads.
"""

from __future__ import annotations

import math
from collections import OrderedDict, defaultdict
from typing import Any

import numpy as np

MS = 1_000_000
US = 1_000
NS = 1_000_000_000
_PRICE_EPS = 1e-9


def _step_decimals(step: float) -> int:
    if step <= 0:
        return 8
    return max(0, int(math.ceil(-math.log10(step)))) + 2


def _min_imbalance_threshold(tot_v: np.ndarray, total_vol: float, explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    if len(tot_v) >= 2 and total_vol > 0:
        return max(1e-8, min(0.05 * float(np.median(tot_v)), 0.01 * float(total_vol)))
    return 1e-8

# Coinbase raw public trade feeds publish MAKER side -> invert to aggressor side unless
# the caller already received CCXT's unified taker side (``normalized_taker=True``).
MAKER_SIDE_VENUES = frozenset({"coinbase"})


def normalize_timestamp_ns(raw: int | float | str) -> int:
    """Normalize seconds / milliseconds / microseconds / nanoseconds timestamps to epoch nanoseconds.

    Handles Binance's 2025 transition from millisecond to microsecond timestamps automatically.
    """
    val = int(float(raw))
    if val >= 10**17:
        return val
    if val >= 10**14:
        return val * US
    if val >= 10**11:
        return val * MS
    return val * NS


def normalize_trade_side(
    venue: str,
    raw_side: str | bool | int | float | None = None,
    *,
    is_buyer_maker: bool | None = None,
    signed_amount: float | None = None,
    normalized_taker: bool = False,
) -> tuple[int, str]:
    """Return ``(side_int, side_kind)`` where ``side_int`` is +1 (aggressor buy), -1 (aggressor sell), or 0 (unknown).

    Covers all 11 major crypto venues (Binance, OKX, Bybit, Coinbase, Bitget, Gate, KuCoin, HTX,
    MEXC, Kraken, Deribit, plus Bitfinex & Hyperliquid) and CN A-shares (Tencent ``B``/``S``/``M``).

    Pass ``normalized_taker=True`` when ``raw_side`` already represents the aggressor/taker side
    (for example CCXT unified ``parse_trade`` / ``handle_trade`` output for Coinbase, where CCXT
    already inverted Coinbase's public maker side).
    """
    v = venue.strip().lower()
    default_kind = "inferred" if v == "cn" else "exchange"
    invert_maker = (v in MAKER_SIDE_VENUES) and not normalized_taker
    # Binance aggTrades/trades: isBuyerMaker=True means buyer was maker -> aggressor was SELLER (-1).
    if is_buyer_maker is not None:
        return (-1 if is_buyer_maker else 1), default_kind
    # Bitfinex signed amount: positive = aggressor buy, negative = aggressor sell.
    if signed_amount is not None and raw_side is None:
        if signed_amount > 0:
            return 1, default_kind
        if signed_amount < 0:
            return -1, default_kind
        return 0, default_kind
    if raw_side is None:
        return 0, "inferred"
    if isinstance(raw_side, bool):
        if v == "binance":
            return (-1 if raw_side else 1), default_kind
        return (1 if raw_side else -1), default_kind
    if isinstance(raw_side, (int, float)):
        if raw_side > 0:
            return (-1 if invert_maker else 1), default_kind
        if raw_side < 0:
            return (1 if invert_maker else -1), default_kind
        return 0, default_kind

    text = str(raw_side).strip().lower()
    if text in ("buy", "b", "bid", "taker_buy", "1", "+1"):
        return (-1 if invert_maker else 1), default_kind
    if text in ("sell", "s", "ask", "taker_sell", "-1"):
        return (1 if invert_maker else -1), default_kind
    if text in ("m", "neutral", "0", ""):
        return 0, default_kind
    return 0, "inferred"


def bin_price(price: float, step: float | None) -> float:
    if step is None or step <= 0:
        return round(float(price), 8)
    decimals = _step_decimals(step)
    return round(math.floor(float(price) / step + _PRICE_EPS) * step, decimals)


def bin_order_book(
    bids: list[list[float] | tuple[float, float]],
    asks: list[list[float] | tuple[float, float]],
    price_step: float,
    *,
    max_levels: int = 200,
) -> dict[str, list[list[float]]]:
    """Aggregate full-depth order book into price-step bins bounded to ``max_levels`` per side."""
    bid_bins: dict[float, float] = defaultdict(float)
    ask_bins: dict[float, float] = defaultdict(float)
    px_decimals = max(8, _step_decimals(price_step)) if price_step > 0 else 8
    for item in bids:
        if len(item) < 2:
            continue
        p, q = float(item[0]), float(item[1])
        if q > 0 and p > 0:
            bp = math.floor(p / price_step + _PRICE_EPS) * price_step if price_step > 0 else p
            bid_bins[round(bp, px_decimals)] += q
    for item in asks:
        if len(item) < 2:
            continue
        p, q = float(item[0]), float(item[1])
        if q > 0 and p > 0:
            ap = math.ceil(p / price_step - _PRICE_EPS) * price_step if price_step > 0 else p
            ask_bins[round(ap, px_decimals)] += q
    sorted_bids = [[p, round(q, 8)] for p, q in sorted(bid_bins.items(), key=lambda x: -x[0])[:max_levels]]
    sorted_asks = [[p, round(q, 8)] for p, q in sorted(ask_bins.items(), key=lambda x: x[0])[:max_levels]]
    return {"bids": sorted_bids, "asks": sorted_asks}


def compute_poc_for_windows(
    opens: np.ndarray,
    closes: np.ndarray,
    trades: dict[str, np.ndarray],
    *,
    price_step: float | None = None,
) -> np.ndarray:
    """Streamingly compute Point of Control (price with highest total traded volume) for each ``[open, close)`` bar."""
    n = len(opens)
    poc = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or not trades or len(trades.get("time", ())) == 0:
        return poc
    t_times = np.asarray(trades["time"], dtype=np.int64)
    t_prices = np.asarray(trades["price"], dtype=np.float64)
    t_sizes = np.asarray(trades["size"], dtype=np.float64)

    lefts = np.searchsorted(t_times, opens, side="left")
    rights = np.searchsorted(t_times, closes, side="left")
    for i in range(n):
        lo, hi = int(lefts[i]), int(rights[i])
        if hi <= lo:
            continue
        p_slice = t_prices[lo:hi]
        s_slice = t_sizes[lo:hi]
        if price_step is not None and price_step > 0:
            decimals = _step_decimals(price_step)
            q = np.floor(p_slice / price_step + _PRICE_EPS).astype(np.int64)
            q_min = int(np.min(q))
            q_span = int(np.max(q)) - q_min + 1
            if 0 < q_span <= 200_000:
                rel = q - q_min
                vols_dense = np.bincount(rel, weights=s_slice, minlength=q_span)
                present = np.flatnonzero(vols_dense > 0)
                if len(present) == 0:
                    continue
                uniq = np.round((present + q_min) * price_step, decimals)
                vols = vols_dense[present]
            else:
                binned = np.round(q * price_step, decimals)
                uniq, inv = np.unique(binned, return_inverse=True)
                vols = np.bincount(inv, weights=s_slice)
        else:
            binned = np.round(p_slice, 8)
            uniq, inv = np.unique(binned, return_inverse=True)
            vols = np.bincount(inv, weights=s_slice)
        max_vol = float(np.max(vols))
        if max_vol <= 0:
            continue
        best_indices = np.flatnonzero(np.isclose(vols, max_vol, rtol=1e-12, atol=1e-12))
        if len(best_indices) == 1:
            poc[i] = float(uniq[best_indices[0]])
        else:
            mid = 0.5 * (float(np.min(p_slice)) + float(np.max(p_slice)))
            best = min(best_indices.tolist(), key=lambda idx: (abs(float(uniq[idx]) - mid), float(uniq[idx])))
            poc[i] = float(uniq[best])
    return poc


def _imbalance_runs(
    prices: np.ndarray, flags: list[bool], step: float, decimals: int, min_run: int
) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    start_idx: int | None = None
    prev_px: float | None = None
    for idx, flag in enumerate(flags):
        px = float(prices[idx])
        contiguous = prev_px is not None and (step == 0 or abs((px - prev_px) - step) <= 10 ** (-decimals + 1))
        if flag:
            if start_idx is None or not contiguous:
                if start_idx is not None and idx - start_idx >= min_run:
                    runs.append({"fromPrice": float(prices[start_idx]), "toPrice": float(prices[idx - 1]),
                                 "count": idx - start_idx})
                start_idx = idx
            prev_px = px
        else:
            if start_idx is not None and idx - start_idx >= min_run:
                runs.append({"fromPrice": float(prices[start_idx]), "toPrice": float(prices[idx - 1]),
                             "count": idx - start_idx})
            start_idx = None
            prev_px = None
    if start_idx is not None and len(flags) - start_idx >= min_run:
        runs.append({"fromPrice": float(prices[start_idx]), "toPrice": float(prices[-1]),
                     "count": len(flags) - start_idx})
    return runs


def _finalize_footprint_bar(
    bar_open: int,
    bar_close: int,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    total_vol: float,
    uniq: np.ndarray,
    buy_v: np.ndarray,
    sell_v: np.ndarray,
    tot_v: np.ndarray,
    levels: list[dict[str, Any]],
    buy_imb_flags: list[bool],
    sell_imb_flags: list[bool],
    *,
    step_r: float,
    decimals: int,
    min_run: int,
    side_kind: str,
) -> dict[str, Any]:
    buy_runs = _imbalance_runs(uniq, buy_imb_flags, step_r, decimals, min_run)
    sell_runs = _imbalance_runs(uniq, sell_imb_flags, step_r, decimals, min_run)
    max_tot = float(np.max(tot_v)) if len(tot_v) else 0.0
    best_idx = np.flatnonzero(np.isclose(tot_v, max_tot, rtol=1e-12, atol=1e-12))
    mid = 0.5 * (float(uniq[0]) + float(uniq[-1]))
    poc_idx = min(best_idx.tolist(), key=lambda idx: (abs(float(uniq[idx]) - mid), float(uniq[idx])))
    total_buy = float(np.sum(buy_v))
    total_sell = float(np.sum(sell_v))
    return {
        "time": str(int(bar_open)),
        "closeTime": str(int(bar_close)),
        "open": float(open_px),
        "high": float(high_px),
        "low": float(low_px),
        "close": float(close_px),
        "volume": round(float(total_vol), 8),
        "buyVolume": round(total_buy, 8),
        "sellVolume": round(total_sell, 8),
        "delta": round(total_buy - total_sell, 8),
        "poc": float(uniq[poc_idx]),
        "sideKind": side_kind,
        "buyImbalanceRuns": buy_runs,
        "sellImbalanceRuns": sell_runs,
        "levels": levels,
    }


def _assemble_footprint_bar_dense(
    bar_open: int,
    bar_close: int,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    total_vol: float,
    q_min: int,
    q_span: int,
    present: np.ndarray,
    cnt_dense: np.ndarray,
    buy_dense: np.ndarray,
    sell_dense: np.ndarray,
    tot_dense: np.ndarray,
    *,
    price_step: float,
    decimals: int,
    step_r: float,
    imbalance_ratio: float,
    min_run: int,
    side_kind: str,
    min_imbalance_vol: float | None = None,
) -> dict[str, Any]:
    uniq = np.round((present + q_min) * price_step, decimals)
    buy_v = buy_dense[present]
    sell_v = sell_dense[present]
    tot_v = tot_dense[present]
    min_vol = _min_imbalance_threshold(tot_v, total_vol, min_imbalance_vol)
    levels: list[dict[str, Any]] = []
    buy_imb_flags: list[bool] = []
    sell_imb_flags: list[bool] = []
    for k in range(len(present)):
        r_idx = int(present[k])
        px = float(uniq[k])
        bv = float(buy_v[k])
        sv = float(sell_v[k])
        tv = float(tot_v[k])
        has_below = r_idx > 0
        has_above = r_idx + 1 < q_span
        below_sell = float(sell_dense[r_idx - 1]) if (has_below and int(cnt_dense[r_idx - 1]) > 0) else 0.0
        above_buy = float(buy_dense[r_idx + 1]) if (has_above and int(cnt_dense[r_idx + 1]) > 0) else 0.0
        b_imb = bool(bv >= min_vol and bv > 0 and has_below and (below_sell == 0.0 or bv >= imbalance_ratio * below_sell))
        s_imb = bool(sv >= min_vol and sv > 0 and has_above and (above_buy == 0.0 or sv >= imbalance_ratio * above_buy))
        buy_imb_flags.append(b_imb)
        sell_imb_flags.append(s_imb)
        levels.append({
            "price": px,
            "buyVolume": round(bv, 8),
            "sellVolume": round(sv, 8),
            "totalVolume": round(tv, 8),
            "delta": round(bv - sv, 8),
            "buyImbalance": b_imb,
            "sellImbalance": s_imb,
        })
    return _finalize_footprint_bar(
        bar_open, bar_close, open_px, high_px, low_px, close_px, total_vol,
        uniq, buy_v, sell_v, tot_v, levels, buy_imb_flags, sell_imb_flags,
        step_r=step_r, decimals=decimals, min_run=min_run, side_kind=side_kind,
    )


def _assemble_footprint_bar_sparse(
    bar_open: int,
    bar_close: int,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    total_vol: float,
    uniq: np.ndarray,
    buy_v: np.ndarray,
    sell_v: np.ndarray,
    tot_v: np.ndarray,
    *,
    decimals: int,
    step_r: float,
    imbalance_ratio: float,
    min_run: int,
    side_kind: str,
    min_imbalance_vol: float | None = None,
) -> dict[str, Any]:
    level_map = {float(uniq[k]): k for k in range(len(uniq))}
    min_vol = _min_imbalance_threshold(tot_v, total_vol, min_imbalance_vol)
    levels: list[dict[str, Any]] = []
    buy_imb_flags: list[bool] = []
    sell_imb_flags: list[bool] = []
    for k in range(len(uniq)):
        px = float(uniq[k])
        bv = float(buy_v[k])
        sv = float(sell_v[k])
        tv = float(tot_v[k])
        has_below = step_r > 0 and k > 0
        has_above = step_r > 0 and (k + 1 < len(uniq))
        below_k = level_map.get(round(px - step_r, decimals)) if has_below else None
        above_k = level_map.get(round(px + step_r, decimals)) if has_above else None
        below_sell = float(sell_v[below_k]) if below_k is not None else 0.0
        above_buy = float(buy_v[above_k]) if above_k is not None else 0.0
        b_imb = bool(bv >= min_vol and bv > 0 and has_below and (below_sell == 0.0 or bv >= imbalance_ratio * below_sell))
        s_imb = bool(sv >= min_vol and sv > 0 and has_above and (above_buy == 0.0 or sv >= imbalance_ratio * above_buy))
        buy_imb_flags.append(b_imb)
        sell_imb_flags.append(s_imb)
        levels.append({
            "price": px,
            "buyVolume": round(bv, 8),
            "sellVolume": round(sv, 8),
            "totalVolume": round(tv, 8),
            "delta": round(bv - sv, 8),
            "buyImbalance": b_imb,
            "sellImbalance": s_imb,
        })
    return _finalize_footprint_bar(
        bar_open, bar_close, open_px, high_px, low_px, close_px, total_vol,
        uniq, buy_v, sell_v, tot_v, levels, buy_imb_flags, sell_imb_flags,
        step_r=step_r, decimals=decimals, min_run=min_run, side_kind=side_kind,
    )


def build_footprint_bars(
    opens: np.ndarray,
    closes: np.ndarray,
    trades: dict[str, np.ndarray],
    *,
    price_step: float,
    imbalance_ratio: float = 3.0,
    min_run: int = 3,
    side_kind: str = "exchange",
    min_imbalance_vol: float | None = None,
) -> list[dict[str, Any]]:
    """Build footprint cluster bars (levels, POC, Delta, diagonal imbalances, continuous imbalance runs)."""
    n = len(opens)
    if n == 0:
        return []
    t_times = np.asarray(trades.get("time", ()), dtype=np.int64) if trades else np.empty(0, dtype=np.int64)
    t_prices = np.asarray(trades.get("price", ()), dtype=np.float64) if trades else np.empty(0, dtype=np.float64)
    t_sizes = np.asarray(trades.get("size", ()), dtype=np.float64) if trades else np.empty(0, dtype=np.float64)
    t_sides = np.asarray(trades.get("side", ()), dtype=np.int8) if trades else np.empty(0, dtype=np.int8)
    if len(t_times) > 1 and np.any(t_times[1:] < t_times[:-1]):
        order = np.argsort(t_times, kind="mergesort")
        t_times, t_prices, t_sizes, t_sides = t_times[order], t_prices[order], t_sizes[order], t_sides[order]

    lefts = np.searchsorted(t_times, opens, side="left")
    rights = np.searchsorted(t_times, closes, side="left")
    decimals = max(0, int(math.ceil(-math.log10(price_step)))) + 2 if price_step > 0 else 8
    step_r = round(price_step, decimals) if price_step > 0 else 0.0

    out: list[dict[str, Any]] = []
    for i in range(n):
        lo, hi = int(lefts[i]), int(rights[i])
        if hi <= lo:
            continue
        p_slice = t_prices[lo:hi]
        s_slice = t_sizes[lo:hi]
        side_slice = t_sides[lo:hi]
        buy_w = np.where(side_slice > 0, s_slice, 0.0)
        sell_w = np.where(side_slice < 0, s_slice, 0.0)

        if price_step > 0:
            q = np.floor(p_slice / price_step + _PRICE_EPS).astype(np.int64)
            q_min = int(np.min(q))
            q_span = int(np.max(q)) - q_min + 1
        else:
            q = None
            q_min = 0
            q_span = 0

        if q is not None and 0 < q_span <= 200_000:
            rel = q - q_min
            cnt_dense = np.bincount(rel, minlength=q_span)
            present = np.flatnonzero(cnt_dense > 0)
            buy_dense = np.bincount(rel, weights=buy_w, minlength=q_span)
            sell_dense = np.bincount(rel, weights=sell_w, minlength=q_span)
            tot_dense = np.bincount(rel, weights=s_slice, minlength=q_span)
            out.append(_assemble_footprint_bar_dense(
                int(opens[i]), int(closes[i]),
                float(p_slice[0]), float(np.max(p_slice)), float(np.min(p_slice)), float(p_slice[-1]),
                float(np.sum(s_slice)),
                q_min, q_span, present, cnt_dense, buy_dense, sell_dense, tot_dense,
                price_step=price_step, decimals=decimals, step_r=step_r,
                imbalance_ratio=imbalance_ratio, min_run=min_run, side_kind=side_kind,
                min_imbalance_vol=min_imbalance_vol,
            ))
        else:
            binned = np.round(q * price_step, decimals) if q is not None else np.round(p_slice, 8)
            uniq, inv = np.unique(binned, return_inverse=True)
            buy_v = np.bincount(inv, weights=buy_w, minlength=len(uniq))
            sell_v = np.bincount(inv, weights=sell_w, minlength=len(uniq))
            tot_v = np.bincount(inv, weights=s_slice, minlength=len(uniq))
            out.append(_assemble_footprint_bar_sparse(
                int(opens[i]), int(closes[i]),
                float(p_slice[0]), float(np.max(p_slice)), float(np.min(p_slice)), float(p_slice[-1]),
                float(np.sum(s_slice)),
                uniq, buy_v, sell_v, tot_v,
                decimals=decimals, step_r=step_r,
                imbalance_ratio=imbalance_ratio, min_run=min_run, side_kind=side_kind,
                min_imbalance_vol=min_imbalance_vol,
            ))
    return out


def build_footprint_bars_from_ohlcv(
    opens: np.ndarray,
    closes: np.ndarray,
    sub_bars: dict[str, np.ndarray],
    *,
    price_step: float,
    imbalance_ratio: float = 3.0,
    min_run: int = 3,
) -> list[dict[str, Any]]:
    """Estimate footprint cluster bars from lower-timeframe OHLCV sub-bars (TradingView Intrabar rule).

    Direction per sub-bar: ``close > open`` -> buy, ``close < open`` -> sell, ``close == open`` -> compare
    with previous sub-bar close, else inherit previous direction, else 50/50 split. Volume is distributed
    uniformly across all ``price_step`` bins touched by ``[low, high]``. Output schema & imbalance/POC
    calculations match ``build_footprint_bars`` identically with ``sideKind="inferred"``.
    """
    n = len(opens)
    if n == 0 or not sub_bars or len(sub_bars.get("time", ())) == 0:
        return []
    s_time = np.asarray(sub_bars["time"], dtype=np.int64)
    s_open = np.asarray(sub_bars["open"], dtype=np.float64)
    s_high = np.asarray(sub_bars["high"], dtype=np.float64)
    s_low = np.asarray(sub_bars["low"], dtype=np.float64)
    s_close = np.asarray(sub_bars["close"], dtype=np.float64)
    n_sub = len(s_time)
    if "volume" in sub_bars:
        raw_vol = np.asarray(sub_bars["volume"], dtype=np.float64)
        has_real_volume = bool(np.any(np.isfinite(raw_vol) & (raw_vol > 0.0)))
        if has_real_volume:
            # Never fabricate volume=1.0 for zero-volume bars in markets that report real volume.
            s_vol = np.where(np.isfinite(raw_vol) & (raw_vol > 0.0), raw_vol, 0.0)
        else:
            s_vol = np.ones(n_sub, dtype=np.float64)
    else:
        s_vol = np.ones(n_sub, dtype=np.float64)

    # TradingView Intrabar direction rule (vectorized across all sub-bars).
    dirs = np.where(s_close > s_open, 1, np.where(s_close < s_open, -1, 0)).astype(np.int8)
    if n_sub > 1 and np.any(dirs == 0):
        diff_prev = np.zeros(n_sub, dtype=np.int8)
        diff_prev[1:] = np.where(s_close[1:] > s_close[:-1], 1, np.where(s_close[1:] < s_close[:-1], -1, 0))
        dirs = np.where(dirs != 0, dirs, diff_prev)
        if np.any(dirs == 0):
            nz_idx = np.where(dirs != 0, np.arange(n_sub), 0)
            np.maximum.accumulate(nz_idx, out=nz_idx)
            dirs = np.where(dirs != 0, dirs, dirs[nz_idx])
    buy_frac = np.where(dirs > 0, 1.0, np.where(dirs < 0, 0.0, 0.5))
    s_buy_vol = s_vol * buy_frac
    s_sell_vol = s_vol * (1.0 - buy_frac)

    lefts = np.searchsorted(s_time, opens, side="left")
    rights = np.searchsorted(s_time, closes, side="left")
    decimals = max(0, int(math.ceil(-math.log10(price_step)))) + 2 if price_step > 0 else 8
    step_r = round(price_step, decimals) if price_step > 0 else 0.0

    out: list[dict[str, Any]] = []
    for i in range(n):
        lo, hi = int(lefts[i]), int(rights[i])
        if hi <= lo:
            continue
        o_sl = s_open[lo:hi]
        h_sl = s_high[lo:hi]
        l_sl = s_low[lo:hi]
        c_sl = s_close[lo:hi]
        v_sl = s_vol[lo:hi]
        bv_sl = s_buy_vol[lo:hi]
        sv_sl = s_sell_vol[lo:hi]
        lo_p = np.minimum(l_sl, np.minimum(o_sl, c_sl))
        hi_p = np.maximum(h_sl, np.maximum(o_sl, c_sl))

        bar_open_px = float(o_sl[0])
        bar_high_px = float(np.max(hi_p))
        bar_low_px = float(np.min(lo_p))
        bar_close_px = float(c_sl[-1])
        bar_total_vol = float(np.sum(v_sl))

        if price_step > 0:
            q_lo = np.floor(lo_p / price_step + _PRICE_EPS).astype(np.int64)
            q_hi = np.maximum(q_lo, np.floor(hi_p / price_step + _PRICE_EPS).astype(np.int64))
            q_min = int(np.min(q_lo))
            q_max = int(np.max(q_hi))
            q_span = q_max - q_min + 1
        else:
            q_lo = q_hi = None
            q_min = q_span = 0

        if q_lo is not None and q_hi is not None and 0 < q_span <= 200_000:
            cnt = (q_hi - q_lo + 1).astype(np.float64)
            bv_per = bv_sl / cnt
            sv_per = sv_sl / cnt
            tv_per = v_sl / cnt
            rel_lo = q_lo - q_min
            rel_hi_next = q_hi - q_min + 1

            diff_cnt = np.zeros(q_span + 1, dtype=np.int64)
            diff_bcnt = np.zeros(q_span + 1, dtype=np.int64)
            diff_scnt = np.zeros(q_span + 1, dtype=np.int64)
            diff_buy = np.zeros(q_span + 1, dtype=np.float64)
            diff_sell = np.zeros(q_span + 1, dtype=np.float64)
            diff_tot = np.zeros(q_span + 1, dtype=np.float64)

            np.add.at(diff_cnt, rel_lo, 1)
            np.add.at(diff_cnt, rel_hi_next, -1)
            has_b = (bv_per > 0.0).astype(np.int64)
            has_s = (sv_per > 0.0).astype(np.int64)
            np.add.at(diff_bcnt, rel_lo, has_b)
            np.add.at(diff_bcnt, rel_hi_next, -has_b)
            np.add.at(diff_scnt, rel_lo, has_s)
            np.add.at(diff_scnt, rel_hi_next, -has_s)
            np.add.at(diff_buy, rel_lo, bv_per)
            np.add.at(diff_buy, rel_hi_next, -bv_per)
            np.add.at(diff_sell, rel_lo, sv_per)
            np.add.at(diff_sell, rel_hi_next, -sv_per)
            np.add.at(diff_tot, rel_lo, tv_per)
            np.add.at(diff_tot, rel_hi_next, -tv_per)

            cnt_dense = np.cumsum(diff_cnt[:-1])
            bcnt_dense = np.cumsum(diff_bcnt[:-1])
            scnt_dense = np.cumsum(diff_scnt[:-1])
            buy_dense = np.where(bcnt_dense > 0, np.maximum(0.0, np.cumsum(diff_buy[:-1])), 0.0)
            sell_dense = np.where(scnt_dense > 0, np.maximum(0.0, np.cumsum(diff_sell[:-1])), 0.0)
            tot_dense = np.where(cnt_dense > 0, np.maximum(0.0, np.cumsum(diff_tot[:-1])), 0.0)
            present = np.flatnonzero(cnt_dense > 0)
            if len(present) == 0:
                continue
            out.append(_assemble_footprint_bar_dense(
                int(opens[i]), int(closes[i]),
                bar_open_px, bar_high_px, bar_low_px, bar_close_px, bar_total_vol,
                q_min, q_span, present, cnt_dense, buy_dense, sell_dense, tot_dense,
                price_step=price_step, decimals=decimals, step_r=step_r,
                imbalance_ratio=imbalance_ratio, min_run=min_run, side_kind="inferred",
            ))
        else:
            mids = 0.5 * (lo_p + hi_p)
            binned = np.round(np.floor(mids / price_step + _PRICE_EPS) * price_step, decimals) if price_step > 0 else np.round(mids, 8)
            uniq, inv = np.unique(binned, return_inverse=True)
            buy_v = np.bincount(inv, weights=bv_sl, minlength=len(uniq))
            sell_v = np.bincount(inv, weights=sv_sl, minlength=len(uniq))
            tot_v = np.bincount(inv, weights=v_sl, minlength=len(uniq))
            out.append(_assemble_footprint_bar_sparse(
                int(opens[i]), int(closes[i]),
                bar_open_px, bar_high_px, bar_low_px, bar_close_px, bar_total_vol,
                uniq, buy_v, sell_v, tot_v,
                decimals=decimals, step_r=step_r,
                imbalance_ratio=imbalance_ratio, min_run=min_run, side_kind="inferred",
            ))
    return out


def _extract_live_trades(event: dict[str, Any], seen_ids: OrderedDict[str, None]) -> list[dict[str, Any]]:
    etype = event.get("type")
    items = [event] if etype == "trade" else (event.get("rows") or []) if etype == "trades" else []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        tid = item.get("id")
        if tid is not None:
            key = str(tid)
            if key in seen_ids:
                continue
            seen_ids[key] = None
            if len(seen_ids) > 5000:
                seen_ids.popitem(last=False)
        out.append(item)
    return out


def _parse_live_trade(venue_id: str, item: dict[str, Any]) -> tuple[int, float, float, int, str]:
    ts = int(item["time"])
    px = float(item["price"])
    raw_sz = item.get("size") if item.get("size") is not None else item.get("amount")
    sz = float(raw_sz or 0.0)
    # Live trade feeds (CCXT trade_row, Tencent, MT5) already emit normalized aggressor/taker side.
    side_int, sk = normalize_trade_side(venue_id, item.get("side"), normalized_taker=True)
    return ts, px, sz, side_int, sk


def _auto_price_step(prices: np.ndarray) -> float:
    if len(prices) == 0:
        return 0.01
    pos = prices[np.isfinite(prices) & (prices > 0)]
    if len(pos) == 0:
        return 0.01
    ref = float(np.median(pos))
    if ref >= 10000:
        return 10.0
    if ref >= 1000:
        return 1.0
    if ref >= 100:
        return 0.1
    if ref >= 1:
        return 0.01
    if ref >= 0.01:
        return 0.0001
    # Adaptive step for sub-$0.01 / sub-$0.001 coins (e.g. SHIB, PEPE) so order books & footprints keep resolution.
    exp = math.floor(math.log10(ref)) - 2
    return round(10.0 ** exp, max(8, -exp + 2))


def _nice_step_value(target: float, *, floor: float = 1e-12) -> float:
    """Snap a positive target price step to a clean 1/2/5 × 10^k value."""
    val = max(floor, float(target))
    exp = math.floor(math.log10(val))
    scale = 10.0 ** exp
    norm = val / scale
    nice = 1.0 if norm <= 1.0 else 2.0 if norm <= 2.0 else 5.0 if norm <= 5.0 else 10.0
    return round(nice * scale, max(8, -exp + 2))


def _auto_footprint_step_from_spans(ref_prices: np.ndarray, spans: list[float]) -> float:
    """TradingView-style Auto row size: target ~12–28 price levels per bar using smooth clean steps."""
    base = _auto_price_step(ref_prices)
    if not spans or base <= 0:
        return base
    p75_span = float(np.percentile(spans, 75))
    if p75_span <= 0:
        return base
    if p75_span < base * 8.0:
        return _nice_step_value(p75_span / 14.0, floor=min(1e-12, base * 0.01))
    if p75_span <= base * 24.0:
        return base
    target = p75_span / 20.0
    ratio = max(1.0, target / base)
    exp = math.floor(math.log10(ratio))
    scale = 10.0 ** exp
    norm = ratio / scale
    nice = (
        1.0 if norm <= 1.0
        else 1.5 if norm <= 1.5
        else 2.0 if norm <= 2.0
        else 2.5 if norm <= 2.5
        else 3.0 if norm <= 3.0
        else 4.0 if norm <= 4.0
        else 5.0 if norm <= 5.0
        else 6.0 if norm <= 6.0
        else 8.0 if norm <= 8.0
        else 10.0
    )
    val = base * nice * scale
    return round(val, max(8, _step_decimals(val)))


def _auto_footprint_step(trades: dict[str, np.ndarray], opens: np.ndarray, closes: np.ndarray) -> float:
    """TradingView-style Auto row size from traded prices over ``[opens, closes)``."""
    t_prices = np.asarray(trades["price"], dtype=np.float64)
    if len(opens) == 0 or len(t_prices) == 0:
        return _auto_price_step(t_prices)
    t_times = np.asarray(trades["time"], dtype=np.int64)
    lefts = np.searchsorted(t_times, opens, side="left")
    rights = np.searchsorted(t_times, closes, side="left")
    spans: list[float] = []
    for lo, hi in zip(lefts.tolist(), rights.tolist(), strict=True):
        if hi > lo:
            sl = t_prices[lo:hi]
            spans.append(float(np.max(sl) - np.min(sl)))
    return _auto_footprint_step_from_spans(t_prices, spans)


def _auto_footprint_step_mixed(
    trades: dict[str, np.ndarray],
    sub_bars: dict[str, np.ndarray],
    opens: np.ndarray,
    closes: np.ndarray,
    real_indices: list[int],
    est_indices: list[int],
) -> float:
    """Compute a unified auto priceStep across both real-trade bars and OHLCV-estimated bars."""
    ref_parts: list[np.ndarray] = []
    spans: list[float] = []
    if real_indices and trades and len(trades.get("time", ())) > 0:
        t_times = np.asarray(trades["time"], dtype=np.int64)
        t_prices = np.asarray(trades["price"], dtype=np.float64)
        ref_parts.append(t_prices)
        r_opens = opens[real_indices]
        r_closes = closes[real_indices]
        lefts = np.searchsorted(t_times, r_opens, side="left")
        rights = np.searchsorted(t_times, r_closes, side="left")
        for lo, hi in zip(lefts.tolist(), rights.tolist(), strict=True):
            if hi > lo:
                sl = t_prices[lo:hi]
                spans.append(float(np.max(sl) - np.min(sl)))
    if est_indices and sub_bars and len(sub_bars.get("time", ())) > 0:
        s_times = np.asarray(sub_bars["time"], dtype=np.int64)
        s_high = np.asarray(sub_bars["high"], dtype=np.float64)
        s_low = np.asarray(sub_bars["low"], dtype=np.float64)
        s_close = np.asarray(sub_bars["close"], dtype=np.float64)
        ref_parts.append(s_close)
        e_opens = opens[est_indices]
        e_closes = closes[est_indices]
        lefts = np.searchsorted(s_times, e_opens, side="left")
        rights = np.searchsorted(s_times, e_closes, side="left")
        for lo, hi in zip(lefts.tolist(), rights.tolist(), strict=True):
            if hi > lo:
                spans.append(float(np.max(s_high[lo:hi]) - np.min(s_low[lo:hi])))
    ref_prices = np.concatenate(ref_parts) if ref_parts else np.empty(0, dtype=np.float64)
    return _auto_footprint_step_from_spans(ref_prices, spans)
