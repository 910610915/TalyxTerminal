"""Declarative causal indicator registration & PIT-consistent scaling (E5 / E6).

Strictly enforces the 4 E6 indicator scaling classes:
1. ``HOMOGENEOUS_PRICE`` (degree 1 in price): precomputed on exact ``P_bwd``, served at bar ``t``
   divided by ``M_P(t)`` (``sma``, ``ema``, ``wma``, ``atr``, ``bbands``, ``donchian``, ``slope``, ``macd``).
2. ``DIMENSIONLESS`` (degree 0): precomputed on ``P_bwd``, served unchanged ``* 1.0``
   (NEVER divided by ``M_P(t)``: ``rsi``, ``roc``, ``momentum``, ``adx``, ``cci``, ``zscore``, ``volatility``).
3. ``VOLUME`` (pure-split homogeneous): precomputed on ``V_bwd = V_raw / M_V``, served multiplied
   by ``M_V(t)`` (NEVER mixes cash dividends: ``volume_sma``, ``obv``). ``turnover_sma`` is invariant (``* 1``).
4. ``NON_HOMOGENEOUS`` (e.g. ``log(P)``, ``var(P)``, absolute price thresholds, cross-symbol spreads):
   explicitly REJECTED from O(1) scaling and MUST be recomputed per window via ``ctx.history``.

All precomputations are 100% causal (bar ``t`` depends strictly on indices ``<= t``) and
use pure vectorized NumPy/bottleneck operations (zero pandas overhead in sweeps).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from .market_data import MarketData

# Scaling class constants
SCALE_PRICE = "price"            # Class 1: val_bwd / mp[t]
SCALE_DIMENSIONLESS = "none"     # Class 2: val_bwd * 1.0
SCALE_VOLUME = "volume"          # Class 3: val_bwd * mv[t]
SCALE_NON_HOMOGENEOUS = "forbidden"  # Class 4: cannot be O(1) scaled

INDICATOR_CLASSES: dict[str, str] = {
    # Class 1: Homogeneous degree-1 price indicators -> divide by mp[t]
    "sma": SCALE_PRICE,
    "ema": SCALE_PRICE,
    "wma": SCALE_PRICE,
    "atr": SCALE_PRICE,
    "bb_mid": SCALE_PRICE,
    "bb_upper": SCALE_PRICE,
    "bb_lower": SCALE_PRICE,
    "donchian_high": SCALE_PRICE,
    "donchian_low": SCALE_PRICE,
    "slope": SCALE_PRICE,
    "macd": SCALE_PRICE,
    "macd_signal": SCALE_PRICE,
    "macd_hist": SCALE_PRICE,
    # Class 2: Dimensionless degree-0 indicators -> multiply by 1.0
    "rsi": SCALE_DIMENSIONLESS,
    "roc": SCALE_DIMENSIONLESS,
    "momentum": SCALE_DIMENSIONLESS,
    "adx": SCALE_DIMENSIONLESS,
    "cci": SCALE_DIMENSIONLESS,
    "zscore": SCALE_DIMENSIONLESS,
    "volatility": SCALE_DIMENSIONLESS,
    "turnover_sma": SCALE_DIMENSIONLESS,
    # Class 3: Volume indicators -> multiply by pure-split mv[t]
    "volume_sma": SCALE_VOLUME,
    "obv": SCALE_VOLUME,
    # Class 4: Non-homogeneous -> explicitly forbidden from O(1) scaling
    "log_price": SCALE_NON_HOMOGENEOUS,
    "price_variance": SCALE_NON_HOMOGENEOUS,
    "price_spread": SCALE_NON_HOMOGENEOUS,
}

SUPPORTED_INDICATORS: tuple[str, ...] = tuple(
    sorted(name for name, cls in INDICATOR_CLASSES.items() if cls != SCALE_NON_HOMOGENEOUS)
)


def _sma_2d(arr: np.ndarray, window: int) -> np.ndarray:
    """Causal rolling mean along axis 0 for 2D ``(T, S)`` array (NaN-safe, zero cancellation via centered/cumsum on clean)."""
    n_bars, n_syms = arr.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= 0 or n_bars < window:
        return out
    finite = np.isfinite(arr)
    if finite.all():
        # Exact causal cumulative sum on finite contiguous arrays (O(T*S))
        cs = np.empty((n_bars + 1, n_syms), dtype=np.float64)
        cs[0, :] = 0.0
        np.cumsum(arr, axis=0, out=cs[1:, :])
        out[window - 1 :, :] = (cs[window:, :] - cs[:-window, :]) / float(window)
        return out
    for s in range(n_syms):
        col = arr[:, s]
        ok = finite[:, s]
        valid_idx = np.flatnonzero(ok)
        if len(valid_idx) < window:
            continue
        vals = col[valid_idx]
        cs = np.empty(len(vals) + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(vals, out=cs[1:])
        means = (cs[window:] - cs[:-window]) / float(window)
        out[valid_idx[window - 1 :], s] = means
    return out


def _ema_2d(arr: np.ndarray, window: int) -> np.ndarray:
    """Causal exponential moving average (alpha = 2 / (window + 1), seeded at first valid bar)."""
    n_bars, n_syms = arr.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= 0 or n_bars == 0:
        return out
    alpha = 2.0 / (window + 1.0)
    one_m = 1.0 - alpha
    for s in range(n_syms):
        col = arr[:, s]
        val = float("nan")
        seen = 0
        for t in range(n_bars):
            x = float(col[t])
            if not math.isfinite(x):
                continue
            seen += 1
            if not math.isfinite(val):
                val = x
            else:
                val = alpha * x + one_m * val
            if seen >= window:
                out[t, s] = val
    return out


def _wma_2d(arr: np.ndarray, window: int) -> np.ndarray:
    """Causal linearly-weighted moving average (weights 1..window / sum(1..window))."""
    n_bars, n_syms = arr.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= 0 or n_bars < window:
        return out
    weights = np.arange(1, window + 1, dtype=np.float64)
    weights /= weights.sum()
    for s in range(n_syms):
        col = arr[:, s]
        valid_idx = np.flatnonzero(np.isfinite(col))
        if len(valid_idx) < window:
            continue
        vals = col[valid_idx]
        # Strided convolution is strictly causal
        sw = np.lib.stride_tricks.sliding_window_view(vals, window)
        out[valid_idx[window - 1 :], s] = sw @ weights
    return out


def _rolling_std_2d(arr: np.ndarray, window: int, ddof: int = 0) -> np.ndarray:
    """Window-centered rolling std (zero catastrophic cancellation)."""
    n_bars, n_syms = arr.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= ddof or n_bars < window:
        return out
    for s in range(n_syms):
        col = arr[:, s]
        valid_idx = np.flatnonzero(np.isfinite(col))
        if len(valid_idx) < window:
            continue
        vals = col[valid_idx]
        sw = np.lib.stride_tricks.sliding_window_view(vals, window)
        mu = sw.mean(axis=1, keepdims=True)
        diff = sw - mu
        var = (diff * diff).sum(axis=1) / float(window - ddof)
        out[valid_idx[window - 1 :], s] = np.sqrt(np.maximum(var, 0.0))
    return out


def _donchian_2d(high: np.ndarray, low: np.ndarray, window: int, *, side: str) -> np.ndarray:
    """Causal rolling high / low over ``window`` valid bars."""
    n_bars, n_syms = high.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= 0 or n_bars < window:
        return out
    src = high if side == "high" else low
    for s in range(n_syms):
        col = src[:, s]
        valid_idx = np.flatnonzero(np.isfinite(col))
        if len(valid_idx) < window:
            continue
        vals = col[valid_idx]
        sw = np.lib.stride_tricks.sliding_window_view(vals, window)
        res = sw.max(axis=1) if side == "high" else sw.min(axis=1)
        out[valid_idx[window - 1 :], s] = res
    return out


def _atr_2d(high: np.ndarray, low: np.ndarray, close: np.ndarray, window: int) -> np.ndarray:
    """Causal Average True Range (SMA of True Range over ``window`` bars)."""
    n_bars, n_syms = close.shape
    tr = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    for s in range(n_syms):
        prev_c = float("nan")
        for t in range(n_bars):
            h, lo, c = float(high[t, s]), float(low[t, s]), float(close[t, s])
            if not (math.isfinite(h) and math.isfinite(lo) and math.isfinite(c)):
                continue
            if math.isfinite(prev_c):
                tr[t, s] = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
            else:
                tr[t, s] = h - lo
            prev_c = c
    return _sma_2d(tr, window)


def _rsi_2d(close: np.ndarray, window: int) -> np.ndarray:
    """Causal Wilder RSI in [0, 100] (dimensionless degree 0)."""
    n_bars, n_syms = close.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= 0 or n_bars <= window:
        return out
    for s in range(n_syms):
        col = close[:, s]
        valid_idx = np.flatnonzero(np.isfinite(col))
        if len(valid_idx) <= window:
            continue
        vals = col[valid_idx]
        deltas = np.diff(vals)
        gains = np.maximum(deltas, 0.0)
        losses = np.maximum(-deltas, 0.0)
        avg_g = float(gains[:window].mean())
        avg_l = float(losses[:window].mean())
        out[valid_idx[window], s] = (
            50.0
            if (avg_g == 0.0 and avg_l == 0.0)
            else (100.0 if avg_l == 0.0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l))
        )
        inv_w = 1.0 / window
        w_m1 = window - 1.0
        for i in range(window, len(deltas)):
            avg_g = (avg_g * w_m1 + float(gains[i])) * inv_w
            avg_l = (avg_l * w_m1 + float(losses[i])) * inv_w
            out[valid_idx[i + 1], s] = (
                50.0
                if (avg_g == 0.0 and avg_l == 0.0)
                else (100.0 if avg_l == 0.0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l))
            )
    return out


def _roc_2d(close: np.ndarray, window: int) -> np.ndarray:
    """Causal percentage return ``close[t] / close[t - window] - 1`` (dimensionless)."""
    n_bars, n_syms = close.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window <= 0 or n_bars <= window:
        return out
    ok = np.isfinite(close) & (close > 0.0)
    if ok.all():
        out[window:, :] = close[window:, :] / close[:-window, :] - 1.0
        return out
    for s in range(n_syms):
        col = close[:, s]
        valid_idx = np.flatnonzero(ok[:, s])
        if len(valid_idx) <= window:
            continue
        vals = col[valid_idx]
        out[valid_idx[window:], s] = vals[window:] / vals[:-window] - 1.0
    return out


def _slope_2d(close: np.ndarray, window: int) -> np.ndarray:
    """Causal OLS price slope per bar over ``window`` bars (homogeneous degree 1 in price)."""
    n_bars, n_syms = close.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window < 2 or n_bars < window:
        return out
    x = np.arange(window, dtype=np.float64)
    xc = x - x.mean()
    denom = float((xc * xc).sum())
    coeffs = xc / denom
    for s in range(n_syms):
        col = close[:, s]
        valid_idx = np.flatnonzero(np.isfinite(col))
        if len(valid_idx) < window:
            continue
        vals = col[valid_idx]
        sw = np.lib.stride_tricks.sliding_window_view(vals, window)
        out[valid_idx[window - 1 :], s] = sw @ coeffs
    return out


def _zscore_2d(close: np.ndarray, window: int) -> np.ndarray:
    """Causal rolling z-score ``(close - sma) / std`` (dimensionless degree 0)."""
    sma = _sma_2d(close, window)
    std = _rolling_std_2d(close, window, ddof=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(std > 0.0, (close - sma) / std, np.nan)
    return out


def _cci_2d(high: np.ndarray, low: np.ndarray, close: np.ndarray, window: int) -> np.ndarray:
    """Causal Commodity Channel Index (dimensionless degree 0)."""
    tp = (high + low + close) / 3.0
    n_bars, n_syms = tp.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window < 2 or n_bars < window:
        return out
    for s in range(n_syms):
        col = tp[:, s]
        valid_idx = np.flatnonzero(np.isfinite(col))
        if len(valid_idx) < window:
            continue
        vals = col[valid_idx]
        sw = np.lib.stride_tricks.sliding_window_view(vals, window)
        mu = sw.mean(axis=1)
        mad = np.abs(sw - mu[:, None]).mean(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            cci = np.where(mad > 0.0, (vals[window - 1 :] - mu) / (0.015 * mad), 0.0)
        out[valid_idx[window - 1 :], s] = cci
    return out


def _adx_2d(high: np.ndarray, low: np.ndarray, close: np.ndarray, window: int) -> np.ndarray:
    """Causal Wilder ADX (dimensionless degree 0)."""
    n_bars, n_syms = close.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    if window < 2 or n_bars < 2 * window:
        return out
    for s in range(n_syms):
        ok = np.isfinite(high[:, s]) & np.isfinite(low[:, s]) & np.isfinite(close[:, s])
        idx = np.flatnonzero(ok)
        if len(idx) < 2 * window:
            continue
        h = high[idx, s]
        lo = low[idx, s]
        c = close[idx, s]
        up_move = np.diff(h)
        dn_move = -np.diff(lo)
        plus_dm = np.where((up_move > dn_move) & (up_move > 0.0), up_move, 0.0)
        minus_dm = np.where((dn_move > up_move) & (dn_move > 0.0), dn_move, 0.0)
        tr = np.maximum(h[1:] - lo[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(lo[1:] - c[:-1])))
        sm_tr = float(tr[:window].sum())
        sm_p = float(plus_dm[:window].sum())
        sm_m = float(minus_dm[:window].sum())
        dx_vals = []
        for i in range(window - 1, len(tr)):
            if i >= window:
                sm_tr = sm_tr - sm_tr / window + float(tr[i])
                sm_p = sm_p - sm_p / window + float(plus_dm[i])
                sm_m = sm_m - sm_m / window + float(minus_dm[i])
            pdi = 100.0 * sm_p / sm_tr if sm_tr > 0.0 else 0.0
            mdi = 100.0 * sm_m / sm_tr if sm_tr > 0.0 else 0.0
            denom = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / denom if denom > 0.0 else 0.0
            dx_vals.append(dx)
            if len(dx_vals) == window:
                adx = float(np.mean(dx_vals))
                out[idx[i + 1], s] = adx
            elif len(dx_vals) > window:
                adx = (adx * (window - 1) + dx) / window
                out[idx[i + 1], s] = adx
    return out


def _volatility_2d(close: np.ndarray, window: int) -> np.ndarray:
    """Causal rolling std of bar-to-bar simple returns (dimensionless)."""
    n_bars, n_syms = close.shape
    rets = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    for s in range(n_syms):
        idx = np.flatnonzero(np.isfinite(close[:, s]) & (close[:, s] > 0.0))
        if len(idx) >= 2:
            vals = close[idx, s]
            rets[idx[1:], s] = vals[1:] / vals[:-1] - 1.0
    return _rolling_std_2d(rets, window, ddof=1)


def _obv_2d(bwd_close: np.ndarray, bwd_volume: np.ndarray) -> np.ndarray:
    """Causal On-Balance Volume on ``bwd_volume`` (Class 3: scales by ``mv[t]``)."""
    n_bars, n_syms = bwd_close.shape
    out = np.full((n_bars, n_syms), np.nan, dtype=np.float64)
    for s in range(n_syms):
        acc = 0.0
        prev_c = float("nan")
        for t in range(n_bars):
            c = float(bwd_close[t, s])
            v = float(bwd_volume[t, s])
            if not (math.isfinite(c) and math.isfinite(v)):
                continue
            if math.isfinite(prev_c):
                if c > prev_c:
                    acc += v
                elif c < prev_c:
                    acc -= v
            prev_c = c
            out[t, s] = acc
    return out


@dataclass(slots=True)
class RegisteredIndicator:
    name: str
    kind: str
    scale_class: str
    lookback: int
    values_bwd: np.ndarray  # (T, S) float64


class IndicatorRegistry:
    """Declarative causal indicator registry bound to a ``MarketData`` run.

    Strategies register indicators inside ``on_start(ctx)`` via ``ctx.indicators.register(...)``
    (or convenience methods like ``ctx.indicators.sma("fast", 10)``). In backtests the entire
    ``(T, S)`` matrix is batch-precomputed once causally; at bar ``t`` each lookup is O(1)
    with exact E6 PIT scaling.
    """

    __slots__ = ("_data", "_items", "_max_lookback", "_clock")

    def __init__(self, data: MarketData, clock: Any = None) -> None:
        self._clock = clock
        self._data = data
        self._items: dict[str, RegisteredIndicator] = {}
        self._max_lookback = 0

    @property
    def max_lookback(self) -> int:
        return self._max_lookback

    def register(
        self,
        name: str,
        kind: str,
        window: int = 20,
        *,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        num_std: float = 2.0,
        field: str = "close",
    ) -> str:
        """Register a causal indicator for O(1) PIT lookup during ``on_bars``/``on_bar``."""
        k = kind.strip().lower()
        if k not in INDICATOR_CLASSES:
            raise ValueError(f"Unknown declarative indicator kind: {kind!r}")
        scale_class = INDICATOR_CLASSES[k]
        if scale_class == SCALE_NON_HOMOGENEOUS:
            raise ValueError(
                f"Indicator '{k}' is non-homogeneous and CANNOT use O(1) PIT scaling (E6 rule); "
                "compute it dynamically on a PIT window via ctx.history instead."
            )

        d = self._data
        price_sources = {
            "open": d.bwd_open,
            "high": d.bwd_high,
            "low": d.bwd_low,
            "close": d.bwd_close,
        }
        if field not in price_sources:
            raise ValueError(
                f"Unknown indicator field: {field!r}; expected one of {sorted(price_sources)}."
            )
        price_src = price_sources[field]

        lookback = int(window)
        if k == "sma":
            arr = _sma_2d(price_src, window)
        elif k == "ema":
            arr = _ema_2d(price_src, window)
        elif k == "wma":
            arr = _wma_2d(price_src, window)
        elif k == "atr":
            arr = _atr_2d(d.bwd_high, d.bwd_low, d.bwd_close, window)
        elif k == "bb_mid":
            arr = _sma_2d(d.bwd_close, window)
        elif k == "bb_upper":
            arr = _sma_2d(d.bwd_close, window) + num_std * _rolling_std_2d(d.bwd_close, window, ddof=0)
        elif k == "bb_lower":
            arr = _sma_2d(d.bwd_close, window) - num_std * _rolling_std_2d(d.bwd_close, window, ddof=0)
        elif k == "donchian_high":
            arr = _donchian_2d(d.bwd_high, d.bwd_low, window, side="high")
        elif k == "donchian_low":
            arr = _donchian_2d(d.bwd_high, d.bwd_low, window, side="low")
        elif k == "slope":
            arr = _slope_2d(price_src, window)
        elif k in ("macd", "macd_signal", "macd_hist"):
            lookback = max(fast, slow) + signal
            ema_f = _ema_2d(d.bwd_close, fast)
            ema_s = _ema_2d(d.bwd_close, slow)
            macd_line = ema_f - ema_s
            if k == "macd":
                arr = macd_line
            else:
                sig_line = _ema_2d(macd_line, signal)
                arr = sig_line if k == "macd_signal" else (macd_line - sig_line)
        elif k == "rsi":
            arr = _rsi_2d(d.bwd_close, window)
            lookback = window + 1
        elif k in ("roc", "momentum"):
            arr = _roc_2d(d.bwd_close, window)
            lookback = window + 1
        elif k == "adx":
            arr = _adx_2d(d.bwd_high, d.bwd_low, d.bwd_close, window)
            lookback = 2 * window
        elif k == "cci":
            arr = _cci_2d(d.bwd_high, d.bwd_low, d.bwd_close, window)
        elif k == "zscore":
            arr = _zscore_2d(d.bwd_close, window)
        elif k == "volatility":
            arr = _volatility_2d(d.bwd_close, window)
            lookback = window + 1
        elif k == "volume_sma":
            arr = _sma_2d(d.bwd_volume, window)
        elif k == "obv":
            arr = _obv_2d(d.bwd_close, d.bwd_volume)
            lookback = 1
        elif k == "turnover_sma":
            tv_src = np.where(
                np.isfinite(d.raw_turnover) & (d.raw_turnover >= 0.0),
                d.raw_turnover,
                d.raw_close * d.raw_volume,
            )
            arr = _sma_2d(tv_src, window)
        else:
            raise ValueError(f"Unsupported indicator kind: {kind!r}")

        self._items[name] = RegisteredIndicator(
            name=name,
            kind=k,
            scale_class=scale_class,
            lookback=lookback,
            values_bwd=arr,
        )
        if lookback > self._max_lookback:
            self._max_lookback = lookback
        return name

    # Convenience registration methods
    def sma(self, name: str, window: int, *, field: str = "close") -> str:
        return self.register(name, "sma", window, field=field)

    def ema(self, name: str, window: int, *, field: str = "close") -> str:
        return self.register(name, "ema", window, field=field)

    def wma(self, name: str, window: int, *, field: str = "close") -> str:
        return self.register(name, "wma", window, field=field)

    def atr(self, name: str, window: int = 14) -> str:
        return self.register(name, "atr", window)

    def bb_mid(self, name: str, window: int = 20) -> str:
        return self.register(name, "bb_mid", window)

    def bb_upper(self, name: str, window: int = 20, *, num_std: float = 2.0) -> str:
        return self.register(name, "bb_upper", window, num_std=num_std)

    def bb_lower(self, name: str, window: int = 20, *, num_std: float = 2.0) -> str:
        return self.register(name, "bb_lower", window, num_std=num_std)

    def slope(self, name: str, window: int = 20, *, field: str = "close") -> str:
        return self.register(name, "slope", window, field=field)

    def macd(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str:
        return self.register(name, "macd", fast=fast, slow=slow, signal=signal)

    def macd_signal(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str:
        return self.register(name, "macd_signal", fast=fast, slow=slow, signal=signal)

    def macd_hist(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str:
        return self.register(name, "macd_hist", fast=fast, slow=slow, signal=signal)

    def rsi(self, name: str, window: int = 14) -> str:
        return self.register(name, "rsi", window)

    def roc(self, name: str, window: int = 20) -> str:
        return self.register(name, "roc", window)

    def momentum(self, name: str, window: int = 20) -> str:
        return self.register(name, "momentum", window)

    def adx(self, name: str, window: int = 14) -> str:
        return self.register(name, "adx", window)

    def cci(self, name: str, window: int = 20) -> str:
        return self.register(name, "cci", window)

    def zscore(self, name: str, window: int = 20) -> str:
        return self.register(name, "zscore", window)

    def volatility(self, name: str, window: int = 20) -> str:
        return self.register(name, "volatility", window)

    def donchian_high(self, name: str, window: int = 20) -> str:
        return self.register(name, "donchian_high", window)

    def donchian_low(self, name: str, window: int = 20) -> str:
        return self.register(name, "donchian_low", window)

    def volume_sma(self, name: str, window: int = 20) -> str:
        return self.register(name, "volume_sma", window)

    def turnover_sma(self, name: str, window: int = 20) -> str:
        return self.register(name, "turnover_sma", window)

    def obv(self, name: str) -> str:
        return self.register(name, "obv", 1)

    def value_at(self, name: str, bar_idx: int, symbol_idx: int) -> float:
        """O(1) PIT-scaled indicator value at ``(bar_idx, symbol_idx)``."""
        item = self._items[name]
        if bar_idx < 0 or (self._clock is not None and bar_idx > self._clock.visible_bar):
            return float("nan")
        raw_val = item.values_bwd.item(bar_idx, symbol_idx)
        sc = item.scale_class
        if sc == SCALE_PRICE:
            if self._data.mp_all_ones:
                return raw_val
            if raw_val != raw_val:
                return raw_val
            mp = self._data.mp.item(bar_idx, symbol_idx)
            return raw_val / mp if mp > 0.0 else float("nan")
        if sc == SCALE_VOLUME:
            if self._data.mv_all_ones:
                return raw_val
            if raw_val != raw_val:
                return raw_val
            mv = self._data.mv.item(bar_idx, symbol_idx)
            return raw_val * mv
        # SCALE_DIMENSIONLESS: * 1.0 (never divided by mp!)
        return raw_val

    def _value_at_visible(self, name: str, bar_idx: int, symbol_idx: int) -> float:
        """Fast internal lookup when ``bar_idx`` was already read from ``engine.visible_bar``."""
        if bar_idx < 0:
            return float("nan")
        item = self._items[name]
        raw_val = item.values_bwd.item(bar_idx, symbol_idx)
        sc = item.scale_class
        if sc == SCALE_PRICE:
            if self._data.mp_all_ones:
                return raw_val
            if raw_val != raw_val:
                return raw_val
            mp = self._data.mp.item(bar_idx, symbol_idx)
            return raw_val / mp if mp > 0.0 else float("nan")
        if sc == SCALE_VOLUME:
            if self._data.mv_all_ones:
                return raw_val
            if raw_val != raw_val:
                return raw_val
            mv = self._data.mv.item(bar_idx, symbol_idx)
            return raw_val * mv
        return raw_val

    def row_at(self, name: str, bar_idx: int) -> np.ndarray:
        """Vectorized O(S) PIT-scaled cross-sectional indicator row at ``bar_idx`` (defensive copy)."""
        item = self._items[name]
        if bar_idx < 0 or (self._clock is not None and bar_idx > self._clock.visible_bar):
            return np.full(self._data.n_symbols, np.nan)
        row = item.values_bwd[bar_idx]
        sc = item.scale_class
        if sc == SCALE_PRICE:
            return row.copy() if self._data.mp_all_ones else row / self._data.mp[bar_idx]
        if sc == SCALE_VOLUME:
            return row.copy() if self._data.mv_all_ones else row * self._data.mv[bar_idx]
        return row.copy()

    def meta(self) -> list[dict[str, Any]]:
        return [
            {"name": it.name, "kind": it.kind, "scaleClass": it.scale_class, "lookback": it.lookback}
            for it in self._items.values()
        ]
