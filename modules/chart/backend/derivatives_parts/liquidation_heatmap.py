"""Native ``liquidation_heatmap`` indicator (quantity-space ΔOI liquidation cluster model).

Implements liquidation heatmap estimation:
- Auto-locked calculation timeframe from ``lookback`` (24h->5m, 3d/7d->15m, 30d/90d->1h, fallback 4h).
- Quantity-space ΔOI (eliminates price-drift hallucination for linear, inverse, and aggregated series).
- Bounded causal long/short skew (``w_long in [0.30, 0.70]``) from taker flow or funding rate.
- Leverage tiers ``(5x, 10x, 25x, 50x, 100x)`` with linear and nonlinear inverse liquidation formulas.
- Price penetration sweep (``high >= bin`` clears short, ``low <= bin`` clears long).
- Negative-ΔOI proportional decay + bounded turnover decay.
- Emits compact visible-window ``heatmapGrid`` (``<= 2500`` columns) with ``time: []`` and ``values: {}``.
"""
from __future__ import annotations

import asyncio
import math
from bisect import bisect_left, bisect_right

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from ..marketdata import Market
from ..orderflow_alerts import bar_time_ms, timeframe_ms
from ..wire import DEFAULT_WINDOW
from .base import (
    MAX_DERIV_PAGES,
    MAX_DERIV_POINTS,
    BaseDerivativeInstance,
)

DAY_MS = 86_400_000
MAX_HEATMAP_COLUMNS = 2_500
MAX_LEVELS_PER_COL = 120
_SKEW_WINDOW = 48


def _resample_ohlcv_bars(
    times: list[int],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float | None],
    buy_vols: list[float | None],
    sell_vols: list[float | None],
    target_step_ms: int,
) -> tuple[
    list[int],
    list[float],
    list[float],
    list[float],
    list[float | None],
    list[float | None],
    list[float | None],
]:
    """Resample finer OHLCV bars into exact ``target_step_ms`` buckets."""
    if not times or target_step_ms <= 0:
        return [], [], [], [], [], [], []
    n = min(len(times), len(highs), len(lows), len(closes))
    buckets: dict[int, list] = {}
    for i in range(n):
        t_ms = times[i]
        hi, lo, cl = highs[i], lows[i], closes[i]
        if not (math.isfinite(hi) and math.isfinite(lo) and math.isfinite(cl) and cl > 0):
            continue
        b_open = (t_ms // target_step_ms) * target_step_ms
        vol = volumes[i] if i < len(volumes) else None
        bv = buy_vols[i] if i < len(buy_vols) else None
        sv = sell_vols[i] if i < len(sell_vols) else None
        slot = buckets.get(b_open)
        if slot is None:
            buckets[b_open] = [t_ms, hi, lo, cl, vol, bv, sv]
        else:
            if hi > slot[1]:
                slot[1] = hi
            if lo < slot[2]:
                slot[2] = lo
            if t_ms >= slot[0]:
                slot[0] = t_ms
                slot[3] = cl
            if vol is not None and math.isfinite(vol):
                slot[4] = (slot[4] or 0.0) + vol
            if bv is not None and math.isfinite(bv):
                slot[5] = (slot[5] or 0.0) + bv
            if sv is not None and math.isfinite(sv):
                slot[6] = (slot[6] or 0.0) + sv
    sorted_t = sorted(buckets)
    return (
        sorted_t,
        [buckets[t][1] for t in sorted_t],
        [buckets[t][2] for t in sorted_t],
        [buckets[t][3] for t in sorted_t],
        [buckets[t][4] for t in sorted_t],
        [buckets[t][5] for t in sorted_t],
        [buckets[t][6] for t in sorted_t],
    )

LOOKBACK_CONFIG: dict[str, tuple[int, str]] = {
    "24h": (1 * DAY_MS, "5m"),
    "3d": (3 * DAY_MS, "15m"),
    "7d": (7 * DAY_MS, "15m"),
    "30d": (30 * DAY_MS, "1h"),
    "90d": (90 * DAY_MS, "1h"),
}

LEVERAGE_TIERS: tuple[tuple[float, float], ...] = (
    (5.0, 0.08),
    (10.0, 0.22),
    (25.0, 0.30),
    (50.0, 0.25),
    (100.0, 0.15),
)


def liquidation_prices(
    price: float,
    leverage: float,
    mmr: float,
    *,
    inverse: bool = False,
) -> tuple[float, float] | None:
    """Compute ``(lp_long, lp_short)`` for linear or inverse perpetual contracts.

    Returns ``None`` if ``leverage < 2`` or maintenance margin invalidates the denominator
    (i.e. ``1 / leverage <= mmr`` or non-positive denominator).
    """
    if not (math.isfinite(price) and price > 0 and math.isfinite(leverage) and leverage >= 2.0):
        return None
    if not (math.isfinite(mmr) and 0.0 < mmr < 0.5):
        return None
    inv_l = 1.0 / leverage
    if inv_l <= mmr:
        return None
    if inverse:
        denom_long = 1.0 + inv_l - mmr
        denom_short = 1.0 - inv_l + mmr
        if denom_long <= 0.0 or denom_short <= 0.0:
            return None
        return price / denom_long, price / denom_short
    factor_long = 1.0 - inv_l + mmr
    factor_short = 1.0 + inv_l - mmr
    if factor_long <= 0.0 or factor_short <= 0.0:
        return None
    return price * factor_long, price * factor_short


def compute_price_grid_step(ref_price: float, price_increment: float | None = None) -> float:
    """Align ~0.12% price bin step upward to ``price_increment`` (tick size) for crisp horizontal clusters."""
    if not (math.isfinite(ref_price) and ref_price > 0):
        return 1.0
    raw_step = ref_price * 0.0012
    tick = (
        float(price_increment)
        if price_increment is not None and math.isfinite(price_increment) and price_increment > 0
        else 0.0
    )
    if tick > 0:
        return max(tick, math.ceil(raw_step / tick) * tick)
    return max(raw_step, 1e-8)


def bounded_long_short_weights(z_flow: float) -> tuple[float, float]:
    """Bounded long/short skew respecting the Long OI == Short OI identity: ``w_long in [0.30, 0.70]``."""
    if not math.isfinite(z_flow):
        return 0.5, 0.5
    w_long = max(0.30, min(0.70, 0.5 + 0.20 * math.tanh(z_flow)))
    return w_long, 1.0 - w_long


def _causal_z_scores(series: list[float | None], window: int = _SKEW_WINDOW) -> list[float]:
    """Strict causal rolling z-score (uses only indices ``<= i``; zero lookahead)."""
    out: list[float] = []
    hist: list[float] = []
    for val in series:
        if val is None or not math.isfinite(val):
            out.append(0.0)
            continue
        hist.append(val)
        if len(hist) > window:
            hist.pop(0)
        if len(hist) < 3:
            out.append(0.0)
            continue
        mean = sum(hist) / len(hist)
        var = sum((x - mean) ** 2 for x in hist) / len(hist)
        std = math.sqrt(var)
        out.append((val - mean) / std if std > 1e-12 else 0.0)
    return out


def compute_liquidation_heatmap(
    *,
    times: list[int],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float | None],
    oi_coin: list[float | None],
    oi_usd: list[float | None],
    buy_volumes: list[float | None] | None = None,
    sell_volumes: list[float | None] | None = None,
    funding_rates: list[float | None] | None = None,
    inverse: bool = False,
    aggregated: bool = False,
    mmr: float = 0.005,
    color_mode: str = "bipolar",
    price_increment: float | None = None,
    cutoff_ms: int | None = None,
    window_start_ms: int | None = None,
    max_columns: int = MAX_HEATMAP_COLUMNS,
    bar_step_ms: int | None = None,
    contract_size: float | None = None,
) -> dict:
    """Compute a compact dual-channel estimated liquidation heatmap grid from aligned bar/OI arrays.

    Returns ``{"colorMode": ..., "priceStep": ..., "columns": [{"time": ms, "levels": [...]}]}``.
    """
    n = min(len(times), len(highs), len(lows), len(closes))
    if n < 2:
        return {"colorMode": color_mode, "priceStep": 0.0, "columns": []}

    # Respect replay cutoff strictly by bar CLOSE (half-open [t, t + step) is closed iff t + step - 1 <= cutoff_ms)
    # so an in-progress higher-timeframe calc bar NEVER leaks future high/low/close sweeps or OI changes.
    inferred_step = min((times[k + 1] - times[k] for k in range(n - 1) if times[k + 1] > times[k]), default=0)
    eff_step = bar_step_ms if (bar_step_ms is not None and bar_step_ms > 0) else inferred_step
    end_idx = n
    if cutoff_ms is not None:
        end_idx = bisect_right(times, cutoff_ms + 1 - eff_step, 0, n)
    if end_idx < 2:
        return {"colorMode": color_mode, "priceStep": 0.0, "columns": []}

    valid_closes = [c for c in closes[:end_idx] if math.isfinite(c) and c > 0]
    if not valid_closes:
        return {"colorMode": color_mode, "priceStep": 0.0, "columns": []}
    ref_price = sorted(valid_closes)[len(valid_closes) // 2]
    step = compute_price_grid_step(ref_price, price_increment)

    # Pre-validate leverage tiers against MMR and normalize weights.
    active_tiers: list[tuple[float, float]] = []
    for lev, weight in LEVERAGE_TIERS:
        if liquidation_prices(ref_price, lev, mmr, inverse=inverse) is not None:
            active_tiers.append((lev, weight))
    if not active_tiers:
        return {"colorMode": color_mode, "priceStep": step, "columns": []}
    weight_sum = sum(w for _, w in active_tiers)
    norm_tiers = [(lev, w / weight_sum) for lev, w in active_tiers]

    # Build causal flow z-score: prefer taker (buy-sell)/vol, else funding rate, else 0.0.
    raw_flow: list[float | None] = []
    has_taker = False
    for i in range(end_idx):
        bv = buy_volumes[i] if (buy_volumes is not None and i < len(buy_volumes)) else None
        sv = sell_volumes[i] if (sell_volumes is not None and i < len(sell_volumes)) else None
        vol = volumes[i] if i < len(volumes) else None
        if (
            bv is not None and sv is not None
            and math.isfinite(bv) and math.isfinite(sv)
            and vol is not None and math.isfinite(vol) and vol > 0
        ):
            raw_flow.append((bv - sv) / vol)
            has_taker = True
        else:
            raw_flow.append(None)
    if not has_taker and funding_rates is not None:
        raw_flow = []
        for i in range(end_idx):
            fr_val = funding_rates[i] if i < len(funding_rates) else None
            raw_flow.append(fr_val if (fr_val is not None and math.isfinite(fr_val)) else None)
    z_scores = _causal_z_scores(raw_flow)

    # Active cluster state: bin_idx -> [long_usd, short_usd]
    bins: dict[int, list[float]] = {}
    prev_qty: float | None = None
    raw_cols: list[dict] = []

    for i in range(end_idx):
        t_ms = times[i]
        hi = highs[i]
        lo = lows[i]
        cl = closes[i]
        if not (math.isfinite(hi) and math.isfinite(lo) and math.isfinite(cl) and cl > 0):
            continue

        c_coin = oi_coin[i] if i < len(oi_coin) else None
        c_usd = oi_usd[i] if i < len(oi_usd) else None
        if c_coin is not None and not math.isfinite(c_coin):
            c_coin = None
        if c_usd is not None and not math.isfinite(c_usd):
            c_usd = None

        # Resolve quantity-space OI & USD OI cleanly for linear, inverse, and aggregated modes.
        if inverse and not aggregated:
            cur_qty = c_usd if c_usd is not None else (c_coin * cl if c_coin is not None else None)
            cur_oi_usd = cur_qty if cur_qty is not None else 0.0
        else:
            cur_qty = c_coin if c_coin is not None else (c_usd / cl if c_usd is not None else None)
            cur_oi_usd = c_usd if c_usd is not None else (cur_qty * cl if cur_qty is not None else 0.0)

        # 1. Price penetration sweep: high >= bin_price clears short; low <= bin_price clears long.
        if bins:
            for b_idx in list(bins):
                b_price = b_idx * step
                slot = bins[b_idx]
                if hi >= b_price and slot[1] > 0.0:
                    slot[1] = 0.0
                if lo <= b_price and slot[0] > 0.0:
                    slot[0] = 0.0
                if slot[0] <= 0.0 and slot[1] <= 0.0:
                    del bins[b_idx]

        # 2. Decay: negative ΔOI proportional scaling + bounded turnover decay.
        add_usd = 0.0
        oi_scale = 1.0
        if cur_qty is not None and prev_qty is not None:
            delta_qty = cur_qty - prev_qty
            if delta_qty > 0.0:
                add_usd = delta_qty if (inverse and not aggregated) else (delta_qty * cl)
            elif delta_qty < 0.0 and prev_qty > 0.0:
                oi_scale = max(0.0, cur_qty / prev_qty)
        if cur_qty is not None:
            prev_qty = cur_qty

        vol = volumes[i] if i < len(volumes) else None
        if vol is not None and math.isfinite(vol) and vol > 0:
            if inverse and not aggregated:
                cs = (
                    contract_size
                    if (contract_size is not None and math.isfinite(contract_size) and contract_size > 0)
                    else 1.0
                )
                vol_usd = float(vol) * cs
            else:
                vol_usd = float(vol) * cl
        else:
            vol_usd = 0.0
        turnover_decay = math.exp(-min(0.25, 0.08 * vol_usd / max(cur_oi_usd, 1.0))) if cur_oi_usd > 0 else 1.0
        total_decay = oi_scale * turnover_decay

        if bins and total_decay < 1.0:
            max_val = max(max(s[0], s[1]) for s in bins.values())
            dust = max(1.0, max_val * 1e-5)
            for b_idx in list(bins):
                slot = bins[b_idx]
                slot[0] *= total_decay
                slot[1] *= total_decay
                if slot[0] < dust:
                    slot[0] = 0.0
                if slot[1] < dust:
                    slot[1] = 0.0
                if slot[0] <= 0.0 and slot[1] <= 0.0:
                    del bins[b_idx]

        # 3. Deposit new quantity-space ΔOI across leverage tiers with bounded skew.
        if add_usd > 0.0:
            w_long, w_short = bounded_long_short_weights(z_scores[i])
            for lev, w_tier in norm_tiers:
                lp = liquidation_prices(cl, lev, mmr, inverse=inverse)
                if lp is None:
                    continue
                lp_long, lp_short = lp
                long_idx = round(lp_long / step)
                short_idx = round(lp_short / step)
                if long_idx > 0:
                    l_slot = bins.get(long_idx)
                    if l_slot is None:
                        bins[long_idx] = [add_usd * w_long * w_tier, 0.0]
                    else:
                        l_slot[0] += add_usd * w_long * w_tier
                if short_idx > 0:
                    s_slot = bins.get(short_idx)
                    if s_slot is None:
                        bins[short_idx] = [0.0, add_usd * w_short * w_tier]
                    else:
                        s_slot[1] += add_usd * w_short * w_tier

        # 4. Snapshot column if inside visible/output window.
        if window_start_ms is not None and t_ms < window_start_ms:
            continue
        if not bins:
            continue
        items = list(bins.items())
        if len(items) > MAX_LEVELS_PER_COL:
            items.sort(key=lambda kv: kv[1][0] + kv[1][1], reverse=True)
            items = items[:MAX_LEVELS_PER_COL]
        items.sort(key=lambda kv: kv[0])
        levels = [
            {
                "price": round(b_idx * step, 10),
                "longQty": round(slot[0], 2),
                "shortQty": round(slot[1], 2),
            }
            for b_idx, slot in items
            if slot[0] > 0.0 or slot[1] > 0.0
        ]
        if levels:
            raw_cols.append({"time": int(t_ms), "levels": levels})

    # Bound column count to <= max_columns cleanly without mutating timestamps.
    if len(raw_cols) > max_columns > 0:
        stride = len(raw_cols) / max_columns
        sampled = [raw_cols[min(len(raw_cols) - 1, int(k * stride))] for k in range(max_columns - 1)]
        sampled.append(raw_cols[-1])
        raw_cols = sampled

    return {
        "colorMode": "intensity" if color_mode == "intensity" else "bipolar",
        "priceStep": round(step, 10),
        "columns": raw_cols,
    }


class LiquidationHeatmapInstance(BaseDerivativeInstance):
    """Main-pane estimated liquidation heatmap backed by quantity-space ΔOI simulation."""

    def __init__(self, manager, key, feed, indicator_id, params):
        super().__init__(manager, key, feed, indicator_id, params)
        raw_lb = str(self.params.get("lookback") or "7d")
        self._lookback = raw_lb if raw_lb in LOOKBACK_CONFIG else "7d"
        raw_cm = str(self.params.get("color_mode") or "bipolar")
        self._color_mode = "intensity" if raw_cm == "intensity" else "bipolar"
        mmr_param = self.params.get("mmr")
        try:
            raw_mmr = float(mmr_param) if mmr_param is not None else 0.005
        except (TypeError, ValueError):
            raw_mmr = 0.005
        self._mmr = max(0.001, min(0.05, raw_mmr if math.isfinite(raw_mmr) else 0.005))

        # Calculation-timeframe bars, OI, and optional funding series
        self._calc_tf: str = LOOKBACK_CONFIG[self._lookback][1]
        self._bar_times: list[int] = []
        self._bar_highs: list[float] = []
        self._bar_lows: list[float] = []
        self._bar_closes: list[float] = []
        self._bar_volumes: list[float | None] = []
        self._bar_buy_vols: list[float | None] = []
        self._bar_sell_vols: list[float | None] = []

        self._oi_times: list[int] = []
        self._oi_coin: list[float | None] = []
        self._oi_usd: list[float | None] = []
        self._fr_times: list[int] = []
        self._fr_rates: list[float] = []
        self._unsupported: bool = False
        self._forward_task: asyncio.Task | None = None

    def _cancel_tasks(self) -> tuple[asyncio.Task | None, asyncio.Task | None]:
        prev_fwd = self._forward_task
        if prev_fwd is not None and not prev_fwd.done():
            prev_fwd.cancel()
        self._forward_task = None
        return super()._cancel_tasks()

    async def aclose(self) -> None:
        fwd = self._forward_task
        await super().aclose()
        if fwd is not None and not fwd.done():
            await asyncio.gather(fwd, return_exceptions=True)

    def _clear_bars(self) -> None:
        self._bar_times.clear()
        self._bar_highs.clear()
        self._bar_lows.clear()
        self._bar_closes.clear()
        self._bar_volumes.clear()
        self._bar_buy_vols.clear()
        self._bar_sell_vols.clear()

    def _set_bar_arrays(
        self,
        times: list[int],
        highs: list[float],
        lows: list[float],
        closes: list[float],
        volumes: list[float | None],
        buy_vols: list[float | None],
        sell_vols: list[float | None],
    ) -> None:
        if len(times) > MAX_DERIV_POINTS:
            times = times[-MAX_DERIV_POINTS:]
            highs = highs[-MAX_DERIV_POINTS:]
            lows = lows[-MAX_DERIV_POINTS:]
            closes = closes[-MAX_DERIV_POINTS:]
            volumes = volumes[-MAX_DERIV_POINTS:]
            buy_vols = buy_vols[-MAX_DERIV_POINTS:]
            sell_vols = sell_vols[-MAX_DERIV_POINTS:]
        self._bar_times = list(times)
        self._bar_highs = list(highs)
        self._bar_lows = list(lows)
        self._bar_closes = list(closes)
        self._bar_volumes = list(volumes)
        self._bar_buy_vols = list(buy_vols)
        self._bar_sell_vols = list(sell_vols)

    def _clear_data(self) -> None:
        super()._clear_data()
        self._calc_tf = LOOKBACK_CONFIG[self._lookback][1]
        self._clear_bars()
        self._oi_times.clear()
        self._oi_coin.clear()
        self._oi_usd.clear()
        self._fr_times.clear()
        self._fr_rates.clear()
        self._unsupported = False

    def _is_inverse(self) -> bool:
        return str(self.raw.instrument.get("contractOrientation") or "").lower() == "inverse"

    def _contract_size(self) -> float | None:
        raw_cs = self.raw.instrument.get("contractSize")
        if raw_cs is None:
            return None
        try:
            cs = float(raw_cs)
        except (TypeError, ValueError):
            return None
        return cs if (math.isfinite(cs) and cs > 0) else None

    def _lookback_ms(self) -> int:
        return LOOKBACK_CONFIG[self._lookback][0]

    def _latest_raw_close_ms(self) -> int | None:
        raw_times = self.raw.columns.get("time") or ()
        if not raw_times:
            return None
        raw_closes = self.raw.columns.get("closeTime") or ()
        last_open = int(raw_times[-1])
        if raw_closes and int(raw_closes[-1]) > last_open:
            return int(raw_closes[-1])
        return last_open + self._step_ms()

    def _sim_bounds(self) -> tuple[int, int] | None:
        if self._is_replay:
            shown_end = self._latest_raw_close_ms()
            cutoff = self._cutoff_ms()
            if shown_end is None:
                if cutoff is None:
                    return None
                shown_end = cutoff + 1
            elif cutoff is not None and cutoff + 1 > shown_end:
                shown_end = cutoff + 1
            all_bounds = self._history_bounds()
            all_end = all_bounds[1] if all_bounds is not None else shown_end
            calc_step = timeframe_ms(self._calc_tf) or 900_000
            sim_start = max(0, shown_end - self._lookback_ms())
            forward_buf = max(self._lookback_ms(), calc_step * 500)
            sim_end = max(shown_end, min(all_end, shown_end + forward_buf))
            return sim_start, sim_end
        end_ms = self._latest_raw_close_ms()
        if end_ms is None:
            return None
        sim_start = max(0, end_ms - self._lookback_ms())
        return sim_start, end_ms

    def _backfill_target_window(self) -> tuple[int, int] | None:
        # Never backfill outside the active heatmap lookback window.
        return self._sim_bounds()

    # ── Ingestion helpers ───────────────────────────────────────────────────

    def _ingest_bars(self, columns: dict | None) -> int:
        if not isinstance(columns, dict):
            return 0
        raw_t = columns.get("time") or ()
        if not raw_t:
            return 0
        highs = columns.get("high") or ()
        lows = columns.get("low") or ()
        closes = columns.get("close") or ()
        vols = columns.get("volume") or ()
        buys = columns.get("buyVolume") or ()
        sells = columns.get("sellVolume") or ()
        by_time: dict[int, tuple[float, float, float, float | None, float | None, float | None]] = {
            self._bar_times[i]: (
                self._bar_highs[i], self._bar_lows[i], self._bar_closes[i],
                self._bar_volumes[i], self._bar_buy_vols[i], self._bar_sell_vols[i],
            )
            for i in range(len(self._bar_times))
        }
        added = 0
        for i, rt in enumerate(raw_t):
            if i >= len(highs) or i >= len(lows) or i >= len(closes):
                break
            try:
                ms = bar_time_ms(rt)
                hi = float(highs[i])
                lo = float(lows[i])
                cl = float(closes[i])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(hi) and math.isfinite(lo) and math.isfinite(cl) and cl > 0):
                continue
            raw_v = vols[i] if i < len(vols) else None
            raw_bv = buys[i] if i < len(buys) else None
            raw_sv = sells[i] if i < len(sells) else None
            v = float(raw_v) if raw_v is not None else None
            bv = float(raw_bv) if raw_bv is not None else None
            sv = float(raw_sv) if raw_sv is not None else None
            by_time[ms] = (hi, lo, cl, v, bv, sv)
            added += 1
        if not added:
            return 0
        sorted_t = sorted(by_time)
        if len(sorted_t) > MAX_DERIV_POINTS:
            sorted_t = sorted_t[-MAX_DERIV_POINTS:]
        self._bar_times = sorted_t
        self._bar_highs = [by_time[t][0] for t in sorted_t]
        self._bar_lows = [by_time[t][1] for t in sorted_t]
        self._bar_closes = [by_time[t][2] for t in sorted_t]
        self._bar_volumes = [by_time[t][3] for t in sorted_t]
        self._bar_buy_vols = [by_time[t][4] for t in sorted_t]
        self._bar_sell_vols = [by_time[t][5] for t in sorted_t]
        return added

    def _ingest_oi(self, columns: dict | None, *, aggregated: bool) -> int:
        if not isinstance(columns, dict):
            return 0
        raw_t = columns.get("time") or ()
        if not raw_t:
            return 0
        coin_col = (columns.get("oiCoin") if aggregated else columns.get("value")) or ()
        usd_col = (columns.get("oiUsd") if aggregated else columns.get("valueQuote")) or ()
        added = 0
        for i, rt in enumerate(raw_t):
            try:
                ms = bar_time_ms(rt)
            except (TypeError, ValueError):
                continue
            rc = coin_col[i] if i < len(coin_col) else None
            ru = usd_col[i] if i < len(usd_col) else None
            c_val = float(rc) if rc is not None and math.isfinite(float(rc)) else None
            u_val = float(ru) if ru is not None and math.isfinite(float(ru)) else None
            if c_val is None and u_val is None:
                continue
            idx = bisect_left(self._oi_times, ms)
            if idx < len(self._oi_times) and self._oi_times[idx] == ms:
                self._oi_coin[idx] = c_val if c_val is not None else self._oi_coin[idx]
                self._oi_usd[idx] = u_val if u_val is not None else self._oi_usd[idx]
            else:
                self._oi_times.insert(idx, ms)
                self._oi_coin.insert(idx, c_val)
                self._oi_usd.insert(idx, u_val)
            added += 1
        overflow = len(self._oi_times) - MAX_DERIV_POINTS
        if overflow > 0:
            del self._oi_times[:overflow]
            del self._oi_coin[:overflow]
            del self._oi_usd[:overflow]
        return added

    def _ingest_funding(self, columns: dict | None) -> int:
        if not isinstance(columns, dict):
            return 0
        raw_t = columns.get("time") or ()
        rate_col = columns.get("rate") or ()
        added = 0
        for i, rt in enumerate(raw_t):
            if i >= len(rate_col) or rate_col[i] is None:
                continue
            try:
                ms = bar_time_ms(rt)
                r = float(rate_col[i])
            except (TypeError, ValueError):
                continue
            if not math.isfinite(r):
                continue
            idx = bisect_left(self._fr_times, ms)
            if idx < len(self._fr_times) and self._fr_times[idx] == ms:
                self._fr_rates[idx] = r
            else:
                self._fr_times.insert(idx, ms)
                self._fr_rates.insert(idx, r)
            added += 1
        return added

    def _raw_ohlcv_arrays(
        self,
    ) -> tuple[
        list[int],
        list[float],
        list[float],
        list[float],
        list[float | None],
        list[float | None],
        list[float | None],
    ]:
        cols = self.raw.columns
        times = [int(v) for v in (cols.get("time") or ())]
        highs = [float(v) for v in (cols.get("high") or ())]
        lows = [float(v) for v in (cols.get("low") or ())]
        closes = [float(v) for v in (cols.get("close") or ())]
        vols: list[float | None] = [float(v) if v is not None else None for v in (cols.get("volume") or ())]
        buys: list[float | None] = [float(v) if v is not None else None for v in (cols.get("buyVolume") or ())]
        sells: list[float | None] = [float(v) if v is not None else None for v in (cols.get("sellVolume") or ())]
        return times, highs, lows, closes, vols, buys, sells

    # ── Computation & Emit ──────────────────────────────────────────────────

    def _aligned_inputs(
        self,
    ) -> tuple[
        list[int],
        list[float],
        list[float],
        list[float],
        list[float | None],
        list[float | None],
        list[float | None],
        list[float | None],
        list[float | None],
        list[float | None],
        int,
    ]:
        # When chart timeframe matches calc_tf, read directly from self.raw.columns so live appends
        # and replay step reveals automatically advance the heatmap without freezing.
        if self._bar_timeframe() == self._calc_tf or not self._bar_times:
            times, highs, lows, closes, vols, buys, sells = self._raw_ohlcv_arrays()
            step = self._step_ms()
        else:
            times = self._bar_times
            highs = self._bar_highs
            lows = self._bar_lows
            closes = self._bar_closes
            vols = self._bar_volumes
            buys = self._bar_buy_vols
            sells = self._bar_sell_vols
            step = timeframe_ms(self._calc_tf) or 900_000

        cutoff = self._cutoff_ms()
        aligned_coin: list[float | None] = []
        aligned_usd: list[float | None] = []
        aligned_fr: list[float | None] = []
        for t_ms in times:
            upper = min(t_ms + step, cutoff + 1) if cutoff is not None else (t_ms + step)
            oi_idx = bisect_left(self._oi_times, upper) - 1
            if oi_idx >= 0:
                aligned_coin.append(self._oi_coin[oi_idx])
                aligned_usd.append(self._oi_usd[oi_idx])
            else:
                aligned_coin.append(None)
                aligned_usd.append(None)
            fr_idx = bisect_left(self._fr_times, upper) - 1
            aligned_fr.append(self._fr_rates[fr_idx] if fr_idx >= 0 else None)
        return times, highs, lows, closes, vols, aligned_coin, aligned_usd, buys, sells, aligned_fr, step

    def _compute_grid(self) -> dict:
        times, highs, lows, closes, vols, oi_c, oi_u, buys, sells, frs, step = self._aligned_inputs()
        sim_bounds = self._sim_bounds()
        raw_times = self.raw.columns.get("time") or ()
        chart_start = int(raw_times[0]) if raw_times else None
        sim_start = sim_bounds[0] if sim_bounds is not None else None
        win_candidates = [x for x in (sim_start, chart_start) if x is not None]
        win_start = max(win_candidates) if win_candidates else None
        pf = getattr(self.raw, "price_format", None) or {}
        min_move = pf.get("minMove")
        return compute_liquidation_heatmap(
            times=times,
            highs=highs,
            lows=lows,
            closes=closes,
            volumes=vols,
            oi_coin=oi_c,
            oi_usd=oi_u,
            buy_volumes=buys if any(v is not None for v in buys) else None,
            sell_volumes=sells if any(v is not None for v in sells) else None,
            funding_rates=frs if any(v is not None for v in frs) else None,
            inverse=self._is_inverse(),
            aggregated=(self._scope == "aggregated"),
            mmr=self._mmr,
            color_mode=self._color_mode,
            price_increment=float(min_move) if isinstance(min_move, (int, float)) and min_move > 0 else None,
            cutoff_ms=self._cutoff_ms(),
            window_start_ms=win_start,
            bar_step_ms=step,
            contract_size=self._contract_size(),
        )

    def _status_fields_for_grid(self, grid: dict) -> dict:
        fields = super()._status_fields()
        if self._unsupported:
            fields["statusText"] = fields["statusText"] or t("No open interest data for this symbol")
            fields["statusDetail"] = None
            fields["remedy"] = None
            return fields
        if not grid["columns"] and not fields["statusText"]:
            fields["statusText"] = t("No open interest history for heatmap")
        return fields

    def emit_replace(self) -> None:
        grid = self._compute_grid()
        self._emitted_replace = True
        self._broadcast({
            "op": "replace",
            "meta": [],
            "behindChart": True,
            "noScale": False,
            "time": [],
            "values": {},
            "colors": {},
            "heatmapGrid": grid,
            **self._status_fields_for_grid(grid),
        })

    def _schedule_forward_sync(self, start_ms: int, end_ms: int, *, include_oi: bool = False) -> None:
        if self._closed or end_ms <= start_ms:
            return
        market = self._market()
        if market is None:
            return
        if self._forward_task is not None and not self._forward_task.done():
            self._forward_task.cancel()
        gen = self._generation

        async def _sync() -> None:
            try:
                if include_oi:
                    added = await self._load_range(market, start_ms, end_ms, max_pages=3)
                else:
                    added = await self._load_calc_bars(market, self._calc_tf, start_ms, end_ms)
                    if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
                        self._loaded_end_ms = end_ms
            except asyncio.CancelledError:
                raise
            except (ContractError, OSError):
                return
            if not self._closed and gen == self._generation and added > 0 and self._emitted_replace:
                self.emit_replace()

        self._forward_task = asyncio.create_task(
            _sync(),
            name=f"derivatives:heatmap-sync:{self.feed.key}",
        )

    def on_appended(self, feed, count: int) -> None:
        if not self._emitted_replace or count <= 0:
            return
        if self._bar_timeframe() == self._calc_tf:
            self.emit_replace()
            return
        last_close = self._latest_raw_close_ms()
        if self._is_replay:
            if last_close is not None and self._loaded_end_ms is not None and last_close > self._loaded_end_ms:
                calc_step = timeframe_ms(self._calc_tf) or 900_000
                self._schedule_forward_sync(
                    self._loaded_end_ms,
                    last_close + max(self._lookback_ms(), calc_step * 500),
                    include_oi=True,
                )
            self.emit_replace()
            return
        if last_close is None:
            return
        calc_step = timeframe_ms(self._calc_tf) or 900_000
        if not self._bar_times or last_close >= self._bar_times[-1] + 2 * calc_step:
            fetch_start = self._bar_times[-1] if self._bar_times else max(0, last_close - self._lookback_ms())
            self._schedule_forward_sync(fetch_start, last_close, include_oi=False)

    def on_replaced(self, feed) -> None:
        prev_gen = self._generation
        super().on_replaced(feed)
        if self._closed or self._generation != prev_gen or not self._emitted_replace:
            return
        if self._bar_timeframe() == self._calc_tf or self._is_replay:
            return
        last_close = self._latest_raw_close_ms()
        if last_close is None:
            return
        calc_step = timeframe_ms(self._calc_tf) or 900_000
        if not self._bar_times or last_close >= self._bar_times[-1] + 2 * calc_step:
            fetch_start = self._bar_times[-1] if self._bar_times else max(0, last_close - self._lookback_ms())
            self._schedule_forward_sync(fetch_start, last_close, include_oi=False)

    def on_format(self, feed) -> None:
        if self._emitted_replace:
            self.emit_replace()

    # ── Market I/O ──────────────────────────────────────────────────────────

    async def _load_calc_bars(self, market: Market, calc_tf: str, start_ms: int, end_ms: int) -> int:
        if self._bar_timeframe() == calc_tf:
            return 0
        ohlcv_series = market.default_series(self.raw.instrument, calc_tf)
        try:
            page = await market.span(self.raw.instrument, ohlcv_series, start_ms, end_ms, limit=10_000, fill="await")
            if isinstance(page, dict):
                return self._ingest_bars(page.get("columns"))
        except asyncio.CancelledError:
            raise
        except ContractError:
            return 0
        return 0

    async def _sync_bars_after_tf_fallback(
        self,
        market: Market,
        prev_tf: str,
        new_tf: str,
        start_ms: int,
        end_ms: int,
    ) -> None:
        """Reload or resample ``_bar_*`` to ``new_tf`` BEFORE switching ``self._calc_tf`` (zero lookahead)."""
        if self._bar_times:
            prior = (
                list(self._bar_times),
                list(self._bar_highs),
                list(self._bar_lows),
                list(self._bar_closes),
                list(self._bar_volumes),
                list(self._bar_buy_vols),
                list(self._bar_sell_vols),
            )
        elif self._bar_timeframe() == prev_tf:
            prior = self._raw_ohlcv_arrays()
        else:
            prior = ([], [], [], [], [], [], [])

        self._clear_bars()
        if self._bar_timeframe() == new_tf:
            return
        loaded = await self._load_calc_bars(market, new_tf, start_ms, end_ms)
        if loaded == 0 and prior[0]:
            target_step = timeframe_ms(new_tf) or (4 * 3_600_000)
            resampled = _resample_ohlcv_bars(*prior, target_step)
            self._set_bar_arrays(*resampled)

    async def _load_aggregated_oi_pages(
        self,
        market: Market,
        tf: str,
        start_ms: int,
        end_ms: int,
        *,
        max_pages: int,
    ) -> int:
        cur_end = end_ms
        added = 0
        for _ in range(max_pages):
            if self._closed or cur_end <= start_ms:
                break
            page = await market.aggregate_series(
                instrument_id=self._instrument_id(),
                metric="open_interest",
                timeframe=tf,
                start_ms=start_ms,
                end_ms=cur_end,
                fill="await",
            )
            if not isinstance(page, dict):
                break
            self._absorb_page_status(page, aggregated=True)
            cols = page.get("columns")
            raw_t = cols.get("time") if isinstance(cols, dict) else None
            if not raw_t:
                break
            added += self._ingest_oi(cols, aggregated=True)
            next_before = page.get("nextBefore")
            earliest = min(bar_time_ms(rt) for rt in raw_t)
            if not next_before or earliest <= start_ms:
                break
            nb_ms = bar_time_ms(next_before)
            if nb_ms >= cur_end:
                break
            cur_end = nb_ms
        return added

    async def _load_range(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        inst = MarketInstrument.from_wire(self.raw.instrument)
        calc_tf = self._calc_tf
        added = 0

        # 1. Load calculation-timeframe OHLCV bars (when bar_tf == calc_tf, read self.raw.columns directly).
        if self._bar_timeframe() != calc_tf:
            n_bars = await self._load_calc_bars(market, calc_tf, start_ms, end_ms)
            added += n_bars
            if n_bars == 0 and not self._bar_times:
                calc_step = timeframe_ms(calc_tf) or 0
                if calc_step > self._step_ms() > 0:
                    resampled = _resample_ohlcv_bars(*self._raw_ohlcv_arrays(), calc_step)
                    self._set_bar_arrays(*resampled)

        # 2. Load OI (venue or paginated aggregated; 90d fallback 1h -> 4h resyncs bars BEFORE setting _calc_tf).
        if self._scope == "aggregated":
            for tf_try in ((calc_tf, "4h") if self._lookback == "90d" and calc_tf == "1h" else (calc_tf,)):
                n_oi = await self._load_aggregated_oi_pages(
                    market, tf_try, start_ms, end_ms, max_pages=max_pages,
                )
                added += n_oi
                if n_oi > 0:
                    if tf_try != calc_tf:
                        await self._sync_bars_after_tf_fallback(market, calc_tf, tf_try, start_ms, end_ms)
                    self._calc_tf = tf_try
                    break
        else:
            oi_series = market_data_series(inst, "open_interest").to_dict()
            before_ms = end_ms + 1
            for _ in range(max_pages):
                if self._closed or before_ms <= start_ms:
                    break
                page = await market.client.read_series({
                    "instrumentId": self._instrument_id(),
                    "series": oi_series,
                    "start": str(start_ms * 1_000_000),
                    "before": str(before_ms * 1_000_000),
                    "limit": 10_000,
                    "fill": "await",
                })
                if not isinstance(page, dict):
                    break
                self._absorb_page_status(page, aggregated=False)
                cols = page.get("columns")
                raw_t = cols.get("time") if isinstance(cols, dict) else None
                if not raw_t:
                    break
                added += self._ingest_oi(cols, aggregated=False)
                earliest = min(bar_time_ms(rt) for rt in raw_t)
                if earliest <= start_ms or earliest >= before_ms or not page.get("hasMoreBefore"):
                    break
                before_ms = earliest

        # 3. Optional funding rate fallback for skew when bars lack taker buy/sell volume.
        has_buy_vol = (
            any(v is not None for v in (self.raw.columns.get("buyVolume") or ()))
            if (self._bar_timeframe() == self._calc_tf or not self._bar_times)
            else any(v is not None for v in self._bar_buy_vols)
        )
        if not has_buy_vol:
            try:
                fr_series = market_data_series(inst, "funding_rate").to_dict()
                fr_page = await market.client.read_series({
                    "instrumentId": self._instrument_id(),
                    "series": fr_series,
                    "start": str(start_ms * 1_000_000),
                    "before": str((end_ms + 1) * 1_000_000),
                    "limit": 2_000,
                    "fill": "none",
                })
                if isinstance(fr_page, dict):
                    self._ingest_funding(fr_page.get("columns"))
            except asyncio.CancelledError:
                raise
            except (ContractError, OSError):
                pass

        if self._loaded_start_ms is None or start_ms < self._loaded_start_ms:
            self._loaded_start_ms = start_ms
        if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
            self._loaded_end_ms = end_ms
        return added

    def _handle_oi_stream_item(self, item: dict, *, aggregated: bool) -> bool:
        kind = item.get("type")
        if kind == "status":
            status_changed = self._absorb_stream_status(item)
            state = item.get("state")
            if state in ("live", "delayed"):
                self._live_connected = True
            elif state == "failed":
                self._live_connected = False
                if self._emitted_replace:
                    self.emit_replace()
                return False
            else:
                self._live_connected = False
            if status_changed and self._emitted_replace:
                self.emit_replace()
            return True
        if kind == "replace":
            page = item.get("page") or {}
            self._absorb_page_status(page, aggregated=aggregated)
            if self._ingest_oi(page.get("columns"), aggregated=aggregated) > 0:
                self._schedule_throttled(0.5, self.emit_replace)
            return True
        if kind == "append":
            if self._ingest_oi(item.get("columns"), aggregated=aggregated) > 0:
                self._schedule_throttled(0.5, self.emit_replace)
            return True
        if kind == "update":
            row = item.get("row")
            if isinstance(row, dict) and row.get("time") is not None:
                cols = {
                    "time": [row["time"]],
                    ("oiCoin" if aggregated else "value"): [row.get("oiCoin" if aggregated else "value")],
                    ("oiUsd" if aggregated else "valueQuote"): [row.get("oiUsd" if aggregated else "valueQuote")],
                }
                if self._ingest_oi(cols, aggregated=aggregated) > 0:
                    self._schedule_throttled(1.0, self.emit_replace)
            return True
        return True

    async def _run(self, gen: int) -> None:
        market = self._market()
        if market is None:
            self._broadcast({
                "op": "error",
                "code": "unavailable",
                "message": t("Market data service is unavailable"),
                "line": None,
            })
            return

        self._is_historical_mode = self._wants_bounded
        sub = None
        try:
            sim_bounds = self._sim_bounds()
            if sim_bounds is not None:
                await self._load_range(market, sim_bounds[0], sim_bounds[1], max_pages=MAX_DERIV_PAGES)
            if self._closed or gen != self._generation:
                return
            self.emit_replace()
            if self._is_historical_mode or self._unsupported:
                return

            if self._scope == "aggregated":
                sub = await market.subscribe_aggregate(
                    instrument_id=self._instrument_id(),
                    metric="open_interest",
                    timeframe=self._calc_tf,
                )
            else:
                inst = MarketInstrument.from_wire(self.raw.instrument)
                oi_series = market_data_series(inst, "open_interest").to_dict()
                sub = await market.subscribe(self.raw.instrument, oi_series, DEFAULT_WINDOW)
            if self._closed or gen != self._generation:
                await sub.close()
                return
            self._sub = sub
            async for item in sub:
                if self._closed or gen != self._generation:
                    return
                if not self._handle_oi_stream_item(item, aggregated=(self._scope == "aggregated")):
                    return
        except asyncio.CancelledError:
            raise
        except ContractError as exc:
            if self._closed or gen != self._generation:
                return
            if exc.code in ("unsupported", "no_data"):
                self._unsupported = True
                self._status_text = exc.message or t("No open interest data for this symbol")
                self.emit_replace()
                return
            self._emit_contract_error(exc)
        except OSError as exc:
            if self._closed or gen != self._generation:
                return
            self._emit_io_error(exc)
        finally:
            if sub is not None:
                if self._sub is sub:
                    self._sub = None
                try:
                    await sub.close()
                except (ContractError, OSError):
                    pass
