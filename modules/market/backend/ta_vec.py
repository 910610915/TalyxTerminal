"""Vectorized technical indicators aligned < 1e-6 with Chart's PyneCore built-ins.

All functions accept 2D float64 arrays of shape ``(N, T)`` (instruments × bars, right-aligned
with leading ``NaN`` padding for shorter series) or 1D float64 arrays of shape ``(T,)``.
Formulas match ``pynecore/lib/ta.py`` bit-for-bit on finite bars:
- ``sma``: arithmetic mean of last ``n`` finite values.
- ``ema``: SMA-seeded exponential moving average using ``prev + alpha * (x - prev)``.
- ``rma``: Wilder smoothing seeded with SMA using ``(prev * (n - 1) + x) / n``.
- ``rsi``: Wilder RMA of upward/downward price changes starting after first finite bar.
- ``macd``: ``ema(fast) - ema(slow)``, signal ``ema(macd, sig)``, hist ``macd - signal``.
- ``atr``: ``rma(tr(handle_na=True), n)``.
- ``bbands``: ``sma(n)`` ± ``mult * stdev(n, biased=True)`` (population std, ``ddof=0``).
"""

from __future__ import annotations

import numpy as np


def _as_2d(arr: np.ndarray) -> tuple[np.ndarray, bool]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        return a[np.newaxis, :], True
    return a, False


def _unwrap(out: np.ndarray, was_1d: bool) -> np.ndarray:
    return out[0] if was_1d else out


def sma(series: np.ndarray, length: int) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("sma length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    if n == 1:
        return _unwrap(x.copy(), was_1d)
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if cols < n:
        return _unwrap(out, was_1d)
    finite = np.isfinite(x)
    clean = np.where(finite, x, 0.0)
    csum = np.empty((rows, cols + 1), dtype=np.float64)
    csum[:, 0] = 0.0
    np.cumsum(clean, axis=1, out=csum[:, 1:])
    ccnt = np.empty((rows, cols + 1), dtype=np.int32)
    ccnt[:, 0] = 0
    np.cumsum(finite, axis=1, out=ccnt[:, 1:])
    win_cnt = ccnt[:, n:] - ccnt[:, :-n]
    win_sum = csum[:, n:] - csum[:, :-n]
    valid = win_cnt == n
    out[:, n - 1:] = np.where(valid, win_sum / n, np.nan)
    return _unwrap(out, was_1d)


def ema(series: np.ndarray, length: int) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("ema length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    if n == 1:
        return _unwrap(x.copy(), was_1d)
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if cols < n:
        return _unwrap(out, was_1d)
    alpha = 2.0 / (n + 1.0)
    state = np.full(rows, np.nan, dtype=np.float64)
    warm_sum = np.zeros(rows, dtype=np.float64)
    warm_cnt = np.zeros(rows, dtype=np.int32)
    for t in range(cols):
        v = x[:, t]
        fin = np.isfinite(v)
        if not fin.any():
            continue
        has_state = np.isfinite(state)
        upd = fin & has_state
        if upd.any():
            state[upd] = state[upd] + alpha * (v[upd] - state[upd])
            out[upd, t] = state[upd]
        warming = fin & ~has_state
        if warming.any():
            warm_sum[warming] += v[warming]
            warm_cnt[warming] += 1
            ready = warming & (warm_cnt == n)
            if ready.any():
                state[ready] = warm_sum[ready] / n
                out[ready, t] = state[ready]
    return _unwrap(out, was_1d)


def rma(series: np.ndarray, length: int) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("rma length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    if n == 1:
        return _unwrap(x.copy(), was_1d)
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if cols < n:
        return _unwrap(out, was_1d)
    state = np.full(rows, np.nan, dtype=np.float64)
    warm_sum = np.zeros(rows, dtype=np.float64)
    warm_cnt = np.zeros(rows, dtype=np.int32)
    n_minus_1 = float(n - 1)
    n_float = float(n)
    for t in range(cols):
        v = x[:, t]
        fin = np.isfinite(v)
        if not fin.any():
            continue
        has_state = np.isfinite(state)
        upd = fin & has_state
        if upd.any():
            state[upd] = (state[upd] * n_minus_1 + v[upd]) / n_float
            out[upd, t] = state[upd]
        warming = fin & ~has_state
        if warming.any():
            warm_sum[warming] += v[warming]
            warm_cnt[warming] += 1
            ready = warming & (warm_cnt == n)
            if ready.any():
                state[ready] = warm_sum[ready] / n_float
                out[ready, t] = state[ready]
    return _unwrap(out, was_1d)


def rsi(series: np.ndarray, length: int = 14) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("rsi length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    if cols <= n:
        return _unwrap(np.full((rows, cols), np.nan, dtype=np.float64), was_1d)
    u = np.full((rows, cols), np.nan, dtype=np.float64)
    d = np.full((rows, cols), np.nan, dtype=np.float64)
    prev = np.full(rows, np.nan, dtype=np.float64)
    for t in range(cols):
        v = x[:, t]
        fin = np.isfinite(v)
        if not fin.any():
            continue
        has_prev = np.isfinite(prev)
        step = fin & has_prev
        if step.any():
            diff = v[step] - prev[step]
            u[step, t] = np.maximum(diff, 0.0)
            d[step, t] = np.maximum(-diff, 0.0)
        prev[fin] = v[fin]
    ru = rma(u, n)
    rd = rma(d, n)
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    valid = np.isfinite(ru) & np.isfinite(rd)
    if valid.any():
        with np.errstate(divide="ignore", invalid="ignore"):
            rs = np.where(rd > 0.0, ru / rd, np.inf)
            val = np.where(rd == 0.0, 100.0, np.where(ru == 0.0, 0.0, 100.0 - 100.0 / (1.0 + rs)))
        out[valid] = val[valid]
    return _unwrap(out, was_1d)


def macd(
    series: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    x, was_1d = _as_2d(series)
    ef = ema(x, int(fast))
    es = ema(x, int(slow))
    line = np.where(np.isfinite(ef) & np.isfinite(es), ef - es, np.nan)
    sig = ema(line, int(signal))
    hist = np.where(np.isfinite(line) & np.isfinite(sig), line - sig, np.nan)
    return _unwrap(line, was_1d), _unwrap(sig, was_1d), _unwrap(hist, was_1d)


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    h, was_1d = _as_2d(high)
    lo, _ = _as_2d(low)
    c, _ = _as_2d(close)
    rows, cols = h.shape
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    prev_c = np.full(rows, np.nan, dtype=np.float64)
    for t in range(cols):
        ht = h[:, t]
        lt = lo[:, t]
        ct = c[:, t]
        fin = np.isfinite(ht) & np.isfinite(lt)
        if not fin.any():
            continue
        has_prev = np.isfinite(prev_c)
        first = fin & ~has_prev
        if first.any():
            out[first, t] = ht[first] - lt[first]
        rest = fin & has_prev
        if rest.any():
            out[rest, t] = np.maximum(
                ht[rest] - lt[rest],
                np.maximum(np.abs(ht[rest] - prev_c[rest]), np.abs(lt[rest] - prev_c[rest])),
            )
        fin_c = np.isfinite(ct)
        prev_c[fin_c] = ct[fin_c]
    return _unwrap(out, was_1d)


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, length: int = 14) -> np.ndarray:
    tr = true_range(high, low, close)
    return rma(tr, int(length))


def stdev(series: np.ndarray, length: int) -> np.ndarray:
    """Population standard deviation (ddof=0) over last ``length`` bars, matching PyneCore ``ta.stdev``."""
    n = int(length)
    if n <= 0:
        raise ValueError("stdev length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if cols < n:
        return _unwrap(out, was_1d)
    if n == 1:
        out[np.isfinite(x)] = 0.0
        return _unwrap(out, was_1d)
    # Numerically stable sliding window via stride_tricks for exact mean-centered variance.
    from numpy.lib.stride_tricks import sliding_window_view

    win = sliding_window_view(x, window_shape=n, axis=1)  # (rows, cols - n + 1, n)
    mean = np.mean(win, axis=2, keepdims=True)
    var = np.mean((win - mean) ** 2, axis=2)
    out[:, n - 1:] = np.sqrt(np.maximum(var, 0.0))
    return _unwrap(out, was_1d)


def bbands(
    series: np.ndarray, length: int = 20, mult: float = 2.0
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    x, was_1d = _as_2d(series)
    mid = sma(x, int(length))
    sd = stdev(x, int(length)) * float(mult)
    upper = mid + sd
    lower = mid - sd
    return _unwrap(mid, was_1d), _unwrap(upper, was_1d), _unwrap(lower, was_1d)


def highest(series: np.ndarray, length: int) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("highest length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if cols < n:
        return _unwrap(out, was_1d)
    from numpy.lib.stride_tricks import sliding_window_view

    win = sliding_window_view(x, window_shape=n, axis=1)
    out[:, n - 1:] = np.max(win, axis=2)
    return _unwrap(out, was_1d)


def lowest(series: np.ndarray, length: int) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("lowest length must be > 0")
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if cols < n:
        return _unwrap(out, was_1d)
    from numpy.lib.stride_tricks import sliding_window_view

    win = sliding_window_view(x, window_shape=n, axis=1)
    out[:, n - 1:] = np.min(win, axis=2)
    return _unwrap(out, was_1d)


def rolling_sum(series: np.ndarray, length: int) -> np.ndarray:
    n = int(length)
    if n <= 0:
        raise ValueError("sum length must be > 0")
    return sma(series, n) * n


def shift(series: np.ndarray, periods: int = 1) -> np.ndarray:
    k = int(periods)
    x, was_1d = _as_2d(series)
    rows, cols = x.shape
    if k == 0:
        return _unwrap(x.copy(), was_1d)
    out = np.full((rows, cols), np.nan, dtype=np.float64)
    if 0 < k < cols:
        out[:, k:] = x[:, :-k]
    return _unwrap(out, was_1d)


def pct_change(series: np.ndarray, periods: int = 1) -> np.ndarray:
    k = int(periods)
    x, was_1d = _as_2d(series)
    prev = shift(x, k)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where((prev != 0.0) & np.isfinite(prev) & np.isfinite(x), (x - prev) / prev, np.nan)
    return _unwrap(out, was_1d)


def diff(series: np.ndarray, periods: int = 1) -> np.ndarray:
    k = int(periods)
    x, was_1d = _as_2d(series)
    prev = shift(x, k)
    return _unwrap(x - prev, was_1d)


def rank_pct(values: np.ndarray) -> np.ndarray:
    """Cross-sectional percentile rank in ``[0.0, 1.0]`` for a 1D array (or last column of 2D)."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim == 2:
        if arr.shape[1] == 0:
            return np.full(arr.shape[0], np.nan, dtype=np.float64)
        arr = arr[:, -1]
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    fin = np.isfinite(arr)
    count = int(np.sum(fin))
    if count == 0:
        return out
    if count == 1:
        out[fin] = 1.0
        return out
    idx = np.flatnonzero(fin)
    vals = arr[idx]
    order = np.argsort(vals, kind="mergesort")
    ranks = np.empty(count, dtype=np.float64)
    ranks[order] = np.arange(count, dtype=np.float64) / float(count - 1)
    # Assign average rank to ties for deterministic ranking.
    sorted_v = vals[order]
    tie_starts = np.flatnonzero(np.concatenate(([True], sorted_v[1:] != sorted_v[:-1])))
    tie_ends = np.append(tie_starts[1:], count)
    for a, b in zip(tie_starts.tolist(), tie_ends.tolist(), strict=True):
        if b - a > 1:
            avg = 0.5 * (a + b - 1) / float(count - 1)
            ranks[order[a:b]] = avg
    out[idx] = ranks
    return out
