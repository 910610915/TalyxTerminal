"""Built-in strategy presets rewritten on the native pure-Python Strategy protocol (E4).

Zero Nautilus imports, zero module-level global state. Each preset is self-contained,
uses ``q.param``/``q.choice``/``q.pick`` declarations, declarative causal indicators
(``ctx.indicators``), and ``ctx.broker``/``ctx.portfolio``/``ctx.history``/``ctx.signals``/
``ctx.plot``/``ctx.stat``/``ctx.log``.

The first preset (``strategy_ma_cross``) is the default cold-start runnable preset.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from .i18n import mark


def default_since_2y(now: datetime | None = None) -> str:
    """Return ISO YYYY-MM-DD 24 months before ``now`` (UTC), matching frontend ``monthsBack(24)``."""
    cur = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    target_year = cur.year - 2
    try:
        return date(target_year, cur.month, cur.day).isoformat()
    except ValueError:
        return date(target_year, 3, 1).isoformat()


def default_since_days(days: int, now: datetime | None = None) -> str:
    """Return ISO YYYY-MM-DD ``days`` before ``now`` (UTC) for high-frequency tick presets."""
    cur = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    return (cur.date() - timedelta(days=max(1, int(days)))).isoformat()

STRATEGY_MA_CROSS = '''"""Dual Moving Average Crossover (cold-start runnable default preset).

Goes long when the fast SMA crosses above the slow SMA; flattens (or flips short when
allowed) on a cross below. Uses declarative causal indicators with exact E6 PIT scaling.
"""
import math

import talyx_quant as q

FAST = q.param("fast", 10, min=2, max=200, step=1, label="Fast window")
SLOW = q.param("slow", 30, min=5, max=500, step=1, label="Slow window")
SHORTS = q.param("shorts", False, label="Trade the short side")
INVEST = q.param("invest", 0.95, min=0.05, max=1.0, step=0.05, label="Target weight")


class Strategy:
    def on_start(self, ctx):
        self.fast = int(ctx.params.get("fast", FAST))
        self.slow = int(ctx.params.get("slow", SLOW))
        self.shorts = bool(ctx.params.get("shorts", SHORTS))
        self.invest = float(ctx.params.get("invest", INVEST))
        if self.fast >= self.slow:
            raise ValueError("fast window must be strictly less than slow window.")
        ctx.indicators.sma("fast", self.fast)
        ctx.indicators.sma("slow", self.slow)
        self._above = {}

    def on_bars(self, ctx, bars):
        for sym, bar in bars.items():
            f = ctx.indicator("fast", sym)
            s = ctx.indicator("slow", sym)
            if not (math.isfinite(f) and math.isfinite(s)):
                continue
            ctx.plot("fast", f, pane="price", instrument=sym)
            ctx.plot("slow", s, pane="price", instrument=sym)
            above = f > s
            prev = self._above.get(sym)
            self._above[sym] = above
            if prev is None or above == prev:
                continue
            qty = ctx.portfolio.position_qty(sym)
            if above:
                if qty <= 0.0:
                    ctx.broker.target_weight(sym, self.invest, tag="entry:cross_up")
            else:
                if self.shorts:
                    ctx.broker.target_weight(sym, -self.invest, tag="entry:cross_down")
                elif qty > 0.0:
                    ctx.broker.close(sym, reason="cross_down")
'''

STRATEGY_MOMENTUM = '''"""Cross-Sectional Top-K Momentum Rotation across a multi-asset universe.

Ranks all valid instruments by causal lookback momentum on each rebalance period
and allocates equal weight to the top K winners using ``ctx.broker.rebalance_weights``.
"""
import math

import numpy as np
import talyx_quant as q

LOOKBACK = q.param("lookback", 20, min=5, max=252, step=5, label="Momentum window")
TOP_K = q.param("top_k", 5, min=1, max=100, step=1, label="Top K names")
REBALANCE_EVERY = q.param("rebalance_every", 5, min=1, max=63, step=1, label="Rebalance every N bars")
INVEST = q.param("invest", 0.95, min=0.1, max=1.0, step=0.05, label="Total invested weight")


class Strategy:
    def on_start(self, ctx):
        self.lookback = int(ctx.params.get("lookback", LOOKBACK))
        self.top_k = int(ctx.params.get("top_k", TOP_K))
        self.rebalance_every = int(ctx.params.get("rebalance_every", REBALANCE_EVERY))
        self.invest = float(ctx.params.get("invest", INVEST))
        ctx.indicators.momentum("mom", self.lookback)
        self._bar_count = 0

    def on_bars(self, ctx, bars):
        self._bar_count += 1
        if self._bar_count < self.lookback + 1:
            return
        if (self._bar_count - self.lookback - 1) % self.rebalance_every != 0:
            return
        scores = ctx.indicator_row("mom")
        symbols = ctx.instruments
        valid_pairs = [
            (float(scores[i]), symbols[i])
            for i in range(len(symbols))
            if symbols[i] in bars and math.isfinite(float(scores[i]))
        ]
        if not valid_pairs:
            return
        valid_pairs.sort(key=lambda pair: (-pair[0], pair[1]))
        chosen = {sym for _, sym in valid_pairs[: min(self.top_k, len(valid_pairs))]}
        weight = self.invest / len(chosen)
        targets = {sym: (weight if sym in chosen else 0.0) for sym in bars if sym in chosen or ctx.portfolio.position_qty(sym)}
        ctx.broker.rebalance_weights(targets, tag="rebalance")
'''

STRATEGY_MEAN_REVERSION = '''"""Mean Reversion Band with ATR Stop-Loss and Take-Profit Bracket Orders.

Enters long on a z-score pullback below ``-entry_z`` with attached exchange-hosted
Bracket OCO stop-loss and take-profit orders (gated by T+1 sellable_qty automatically).
"""
import math

import talyx_quant as q

WINDOW = q.param("window", 20, min=5, max=120, step=1, label="Band window")
ENTRY_Z = q.param("entry_z", 2.0, min=0.5, max=4.0, step=0.25, label="Entry z-score")
STOP_ATR = q.param("stop_atr", 2.0, min=0.5, max=6.0, step=0.5, label="Stop loss (ATR)")
TARGET_ATR = q.param("target_atr", 3.0, min=0.5, max=10.0, step=0.5, label="Take profit (ATR)")
RISK_PCT = q.param("risk_pct", 1.0, min=0.1, max=5.0, step=0.1, label="Risk per trade (%)")


class Strategy:
    def on_start(self, ctx):
        self.window = int(ctx.params.get("window", WINDOW))
        self.entry_z = float(ctx.params.get("entry_z", ENTRY_Z))
        self.stop_atr = float(ctx.params.get("stop_atr", STOP_ATR))
        self.target_atr = float(ctx.params.get("target_atr", TARGET_ATR))
        self.risk_pct = float(ctx.params.get("risk_pct", RISK_PCT))
        ctx.indicators.zscore("z", self.window)
        ctx.indicators.atr("atr", 14)

    def on_bars(self, ctx, bars):
        for sym, bar in bars.items():
            z = ctx.indicator("z", sym)
            atr = ctx.indicator("atr", sym)
            if not (math.isfinite(z) and math.isfinite(atr) and atr > 0.0):
                continue
            ctx.plot("zscore", z, pane="own", instrument=sym)
            if ctx.portfolio.position_qty(sym) != 0.0 or ctx.broker.open_orders(sym):
                continue
            if z <= -self.entry_z:
                stop_dist = self.stop_atr * atr
                qty = q.risk_size(self.risk_pct, ctx.portfolio.equity, stop_dist, bar.close, ctx.max_position)
                if qty > 0.0:
                    ctx.broker.bracket(
                        sym,
                        "buy",
                        qty,
                        stop_loss=bar.close - stop_dist,
                        take_profit=bar.close + self.target_atr * atr,
                        tag="entry:pullback",
                    )
'''

STRATEGY_SIGNAL_LONG_ONLY = '''"""Immutable Snapshot Signal Strategy (consumes ``ctx.signals`` with ``availableAt <= T_close``).

Ranks instruments by the latest published signal snapshot and rotates into the top N
names with optional turnover buffer.
"""
import talyx_quant as q

SIGNAL = q.pick("signal", None, kinds=("signal",), label="Signal snapshot")
TOP_N = q.param("top_n", 10, min=1, max=100, step=1, label="Hold top N")
BUFFER = q.param("buffer", 0, min=0, max=50, step=1, label="Hold buffer")
INVEST = q.param("invest", 0.95, min=0.1, max=1.0, step=0.05, label="Invested share")


class Strategy:
    def on_start(self, ctx):
        self.signal_name = "signal"
        self.top_n = int(ctx.params.get("top_n", TOP_N))
        self.buffer = int(ctx.params.get("buffer", BUFFER))
        self.invest = float(ctx.params.get("invest", INVEST))
        self._last_ts = None

    def on_bars(self, ctx, bars):
        ts = ctx.signals.latest_timestamp(self.signal_name)
        if ts is None or ts == self._last_ts:
            return
        scores = ctx.signals.cross_section(self.signal_name)
        present = {sym: val for sym, val in scores.items() if sym in bars}
        if not present:
            return
        self._last_ts = ts
        ranked = sorted(present, key=lambda s: (-present[s], s))
        held = {sym for sym in present if ctx.portfolio.position_qty(sym) > 0.0}
        chosen = list(ranked[: self.top_n])
        if self.buffer > 0:
            chosen.extend(s for s in ranked[self.top_n : self.top_n + self.buffer] if s in held)
        if not chosen:
            return
        weight = self.invest / len(chosen)
        chosen_set = set(chosen)
        targets = {sym: (weight if sym in chosen_set else 0.0) for sym in present}
        ctx.broker.rebalance_weights(targets, tag="signal_rebalance")
'''

STRATEGY_FUNDING_CARRY = '''"""USDT-Margined Perpetual Trend & Funding Carry Strategy.

Reads real 8-hour funding rates via ``ctx.funding_rate(sym)``, sizes contracts with
``multiplier=ctx.contract_multiplier(sym)``, and trades Donchian breakouts filtered
by funding carry with ATR stop protection.
"""
import math

import talyx_quant as q

LOOKBACK = q.param("lookback", 48, min=12, max=240, step=6, label="Breakout window (bars)")
STOP_ATR = q.param("stop_atr", 2.0, min=0.5, max=6.0, step=0.5, label="Stop loss (ATR)")
RISK_PCT = q.param("risk_pct", 1.0, min=0.1, max=5.0, step=0.25, label="Risk per trade (%)")
FUNDING_CAP_BPS = q.param("funding_cap_bps", 5.0, min=0.0, max=50.0, step=0.5, label="Max adverse funding (bps / 8h)")
SHORTS = q.param("shorts", True, label="Trade the short side")


class Strategy:
    def on_start(self, ctx):
        self.lookback = int(ctx.params.get("lookback", LOOKBACK))
        self.stop_atr = float(ctx.params.get("stop_atr", STOP_ATR))
        self.risk_pct = float(ctx.params.get("risk_pct", RISK_PCT))
        self.funding_cap = float(ctx.params.get("funding_cap_bps", FUNDING_CAP_BPS)) / 10_000.0
        self.shorts = bool(ctx.params.get("shorts", SHORTS))
        ctx.indicators.donchian_high("ch_hi", self.lookback)
        ctx.indicators.donchian_low("ch_lo", self.lookback)
        ctx.indicators.atr("atr", 14)
        self._prev_hi = {}
        self._prev_lo = {}

    def on_bars(self, ctx, bars):
        for sym, bar in bars.items():
            hi = ctx.indicator("ch_hi", sym)
            lo = ctx.indicator("ch_lo", sym)
            atr = ctx.indicator("atr", sym)
            funding = ctx.funding_rate(sym)
            if funding is not None and math.isfinite(funding):
                ctx.plot("Funding (bps)", funding * 10_000.0, pane="own", instrument=sym)
            prev_hi = self._prev_hi.get(sym)
            prev_lo = self._prev_lo.get(sym)
            self._prev_hi[sym] = hi
            self._prev_lo[sym] = lo
            if prev_hi is None or not (math.isfinite(prev_hi) and math.isfinite(prev_lo) and math.isfinite(atr) and atr > 0.0):
                continue
            ctx.plot("ATR", atr, pane="own", instrument=sym)
            pos_qty = ctx.portfolio.position_qty(sym)
            mult = ctx.contract_multiplier(sym)
            if pos_qty == 0.0 and not ctx.broker.open_orders(sym):
                stop_dist = self.stop_atr * atr
                qty = q.risk_size(
                    self.risk_pct,
                    ctx.portfolio.equity,
                    stop_dist,
                    bar.close,
                    ctx.max_position,
                    multiplier=mult,
                )
                if qty <= 0.0:
                    continue
                long_funding_ok = funding is None or self.funding_cap <= 0.0 or funding <= self.funding_cap
                short_funding_ok = funding is None or self.funding_cap <= 0.0 or (-funding) <= self.funding_cap
                if bar.close > prev_hi and long_funding_ok:
                    ctx.broker.bracket(sym, "buy", qty, stop_loss=bar.close - stop_dist, tag="entry:breakout")
                elif self.shorts and bar.close < prev_lo and short_funding_ok:
                    ctx.broker.bracket(sym, "sell", qty, stop_loss=bar.close + stop_dist, tag="entry:breakdown")
            elif pos_qty > 0.0 and bar.close < prev_lo:
                ctx.broker.cancel_all(sym)
                ctx.broker.close(sym, reason="channel")
            elif pos_qty < 0.0 and bar.close > prev_hi:
                ctx.broker.cancel_all(sym)
                ctx.broker.close(sym, reason="channel")
'''

STRATEGY_ALLOCATION_REBALANCE = '''"""Allocation Snapshot Rebalance Strategy.

Consumes target portfolio weights from a published Allocation snapshot via ``ctx.signals``
and rebalances whenever a new allocation weight timestamp becomes available.
"""
import math

import talyx_quant as q

ALLOCATION = q.pick("allocation", kinds=("allocation",), label="Allocation snapshot")
SCALE = q.param("scale", 1.0, min=0.0, max=5.0, step=0.05, label="Weight scale")


class Strategy:
    def on_start(self, ctx):
        self.scale = float(ctx.params.get("scale", SCALE))
        self._last_ts = None

    def on_bars(self, ctx, bars):
        names = ctx.signals.names()
        sig_name = "allocation" if "allocation" in names else (names[0] if names else None)
        if sig_name is None:
            return
        ts = ctx.signals.latest_timestamp(sig_name)
        if ts is None or ts == self._last_ts:
            return
        raw_weights = ctx.signals.cross_section(sig_name)
        if not raw_weights:
            return
        targets = {}
        for sym, w in raw_weights.items():
            if sym in bars and math.isfinite(w):
                targets[sym] = float(w) * self.scale
        if not targets:
            return
        self._last_ts = ts
        ctx.broker.rebalance_weights(targets, tag="allocation_rebalance", close_missing=True)
'''

STRATEGY_QUOTE_SPREAD_SCALPER = '''"""Quote Tick Spread Breakout & Order-Book Imbalance Scalper (pure ``on_tick``).

Filters wide Bid/Ask spreads, measures top-of-book depth imbalance via ``tick.bid_size`` and
``tick.ask_size``, tracks O(1) Rust streaming EMAs + 1-minute aggregated ``BarView`` trend,
and enters with bracket stop-loss / take-profit orders.
"""
import math

import talyx_quant as q

MAX_SPREAD_BPS = q.param("max_spread_bps", 3.0, min=0.2, max=50.0, step=0.2, label="Max spread (bps)")
IMBALANCE_MIN = q.param("imbalance_min", 0.35, min=0.05, max=0.95, step=0.05, label="Min book imbalance")
FAST_EMA = q.param("fast_ema", 12, min=3, max=100, step=1, label="Fast tick EMA")
SLOW_EMA = q.param("slow_ema", 36, min=6, max=300, step=1, label="Slow tick EMA")
STOP_BPS = q.param("stop_bps", 12.0, min=2.0, max=200.0, step=1.0, label="Stop loss (bps)")
TARGET_BPS = q.param("target_bps", 18.0, min=2.0, max=400.0, step=1.0, label="Take profit (bps)")
RISK_PCT = q.param("risk_pct", 0.5, min=0.1, max=5.0, step=0.1, label="Risk per trade (%)")
SHORTS = q.param("shorts", True, label="Trade the short side")


class Strategy:
    def on_start(self, ctx):
        self.max_spread_bps = float(ctx.params.get("max_spread_bps", MAX_SPREAD_BPS))
        self.imbalance_min = float(ctx.params.get("imbalance_min", IMBALANCE_MIN))
        self.fast_ema = int(ctx.params.get("fast_ema", FAST_EMA))
        self.slow_ema = int(ctx.params.get("slow_ema", SLOW_EMA))
        self.stop_bps = float(ctx.params.get("stop_bps", STOP_BPS))
        self.target_bps = float(ctx.params.get("target_bps", TARGET_BPS))
        self.risk_pct = float(ctx.params.get("risk_pct", RISK_PCT))
        self.shorts = bool(ctx.params.get("shorts", SHORTS))
        if self.fast_ema >= self.slow_ema:
            raise ValueError("fast_ema must be strictly less than slow_ema.")
        ctx.register_stream_indicator("fast_ema", "ema", window=self.fast_ema)
        ctx.register_stream_indicator("slow_ema", "ema", window=self.slow_ema)
        ctx.subscribe_bars(1, 60_000_000_000, price_basis="mid")
        self._bar_bias = {}

    def on_aggregated_bar(self, ctx, timeframe_rank, bar):
        sym = bar.symbol
        self._bar_bias[sym] = 1 if bar.close >= bar.open else -1
        ctx.plot("Spread", bar.spread, pane="own", instrument=sym)

    def on_tick(self, ctx, tick):
        sym = tick.symbol
        mid = tick.mid
        if mid <= 0.0:
            return
        spread_bps = (tick.spread / mid) * 10_000.0
        if spread_bps > self.max_spread_bps:
            return
        total_size = tick.bid_size + tick.ask_size
        if total_size <= 0.0:
            return
        imbalance = (tick.bid_size - tick.ask_size) / total_size
        fast = ctx.stream_indicator("fast_ema", sym)
        slow = ctx.stream_indicator("slow_ema", sym)
        if not (math.isfinite(fast) and math.isfinite(slow)):
            return
        if ctx.portfolio.position_qty(sym) != 0.0 or ctx.broker.open_orders(sym):
            return
        bias = self._bar_bias.get(sym, 0)
        stop_dist = mid * (self.stop_bps / 10_000.0)
        target_dist = mid * (self.target_bps / 10_000.0)
        qty = q.risk_size(
            self.risk_pct,
            ctx.portfolio.equity,
            stop_dist,
            mid,
            ctx.max_position,
            multiplier=ctx.contract_multiplier(sym),
        )
        if qty <= 0.0:
            return
        if fast > slow and imbalance >= self.imbalance_min and bias >= 0:
            ctx.broker.bracket(
                sym,
                "buy",
                qty,
                stop_loss=tick.ask - stop_dist,
                take_profit=tick.ask + target_dist,
                tag="entry:quote_long",
            )
        elif self.shorts and fast < slow and imbalance <= -self.imbalance_min and bias <= 0:
            ctx.broker.bracket(
                sym,
                "sell",
                qty,
                stop_loss=tick.bid + stop_dist,
                take_profit=tick.bid - target_dist,
                tag="entry:quote_short",
            )
'''

STRATEGY_TRADE_FLOW_MOMENTUM = '''"""Trade Tick Order-Flow Momentum with Aggregated Bar Trend Filter (pure ``on_trade``).

Measures buyer- vs seller-initiated aggressor trade flow over a rolling window of trade prints,
confirms direction against closed 1-minute aggregated ``BarView`` delta and O(1) Rust streaming
EMAs, and exits on bracket stops or aggressor flow reversal.
"""
from collections import deque
import math

import talyx_quant as q

FLOW_WINDOW = q.param("flow_window", 40, min=5, max=500, step=5, label="Flow window (trades)")
IMBALANCE_ENTRY = q.param("imbalance_entry", 0.55, min=0.1, max=0.95, step=0.05, label="Flow imbalance threshold")
STOP_BPS = q.param("stop_bps", 25.0, min=5.0, max=300.0, step=5.0, label="Stop loss (bps)")
TARGET_BPS = q.param("target_bps", 40.0, min=5.0, max=500.0, step=5.0, label="Take profit (bps)")
RISK_PCT = q.param("risk_pct", 0.5, min=0.1, max=5.0, step=0.1, label="Risk per trade (%)")
SHORTS = q.param("shorts", True, label="Trade the short side")


class Strategy:
    def on_start(self, ctx):
        self.flow_window = int(ctx.params.get("flow_window", FLOW_WINDOW))
        self.imbalance_entry = float(ctx.params.get("imbalance_entry", IMBALANCE_ENTRY))
        self.stop_bps = float(ctx.params.get("stop_bps", STOP_BPS))
        self.target_bps = float(ctx.params.get("target_bps", TARGET_BPS))
        self.risk_pct = float(ctx.params.get("risk_pct", RISK_PCT))
        self.shorts = bool(ctx.params.get("shorts", SHORTS))
        ctx.register_stream_indicator("fast_ema", "ema", window=20)
        ctx.register_stream_indicator("slow_ema", "ema", window=60)
        ctx.subscribe_bars(1, 60_000_000_000, price_basis="mid")
        self._flow = {}
        self._bar_bias = {}

    def on_aggregated_bar(self, ctx, timeframe_rank, bar):
        sym = bar.symbol
        if bar.close > bar.open and bar.delta >= 0.0:
            self._bar_bias[sym] = 1
        elif bar.close < bar.open and bar.delta <= 0.0:
            self._bar_bias[sym] = -1
        else:
            self._bar_bias[sym] = 0
        ctx.plot("Bar Delta", bar.delta, pane="own", instrument=sym)

    def on_trade(self, ctx, trade):
        sym = trade.symbol
        if trade.price <= 0.0 or trade.size <= 0.0:
            return
        state = self._flow.get(sym)
        if state is None:
            state = [deque(), 0.0, 0.0]
            self._flow[sym] = state
        window, buy_sum, sell_sum = state
        buy_v = trade.size if trade.side > 0 else 0.0
        sell_v = trade.size if trade.side < 0 else 0.0
        window.append((buy_v, sell_v))
        buy_sum += buy_v
        sell_sum += sell_v
        if len(window) > self.flow_window:
            old_b, old_s = window.popleft()
            buy_sum -= old_b
            sell_sum -= old_s
        state[1] = max(0.0, buy_sum)
        state[2] = max(0.0, sell_sum)
        if len(window) < self.flow_window:
            return
        total_v = state[1] + state[2]
        if total_v <= 0.0:
            return
        flow_imb = (state[1] - state[2]) / total_v

        pos_qty = ctx.portfolio.position_qty(sym)
        if pos_qty > 0.0 and flow_imb <= -self.imbalance_entry:
            ctx.broker.cancel_all(sym)
            ctx.broker.close(sym, reason="flow_reversal")
            return
        if pos_qty < 0.0 and flow_imb >= self.imbalance_entry:
            ctx.broker.cancel_all(sym)
            ctx.broker.close(sym, reason="flow_reversal")
            return
        if pos_qty != 0.0 or ctx.broker.open_orders(sym):
            return

        fast = ctx.stream_indicator("fast_ema", sym)
        slow = ctx.stream_indicator("slow_ema", sym)
        if not (math.isfinite(fast) and math.isfinite(slow)):
            return
        bias = self._bar_bias.get(sym, 0)
        stop_dist = trade.price * (self.stop_bps / 10_000.0)
        target_dist = trade.price * (self.target_bps / 10_000.0)
        qty = q.risk_size(
            self.risk_pct,
            ctx.portfolio.equity,
            stop_dist,
            trade.price,
            ctx.max_position,
            multiplier=ctx.contract_multiplier(sym),
        )
        if qty <= 0.0:
            return
        if flow_imb >= self.imbalance_entry and fast > slow and bias >= 0:
            ctx.broker.bracket(
                sym,
                "buy",
                qty,
                stop_loss=trade.price - stop_dist,
                take_profit=trade.price + target_dist,
                tag="entry:flow_long",
            )
        elif self.shorts and flow_imb <= -self.imbalance_entry and fast < slow and bias <= 0:
            ctx.broker.bracket(
                sym,
                "sell",
                qty,
                stop_loss=trade.price + stop_dist,
                take_profit=trade.price - target_dist,
                tag="entry:flow_short",
            )
'''

DEFAULT_PRESET_ID = "strategy_ma_cross"

PRESETS: dict[str, dict[str, Any]] = {
    "strategy_ma_cross": {
        "id": "strategy_ma_cross",
        "kind": "strategy",
        "name": mark("Moving Average Crossover"),
        "label": mark("Moving Average Crossover"),
        "description": mark("Dual moving average trend strategy on daily or intraday bars (cold-start runnable)."),
        "source": STRATEGY_MA_CROSS,
        "shortParameter": "shorts",
        "default": True,
        "data": {"symbols": ["US:SPY"], "timeframe": "1d"},
    },
    "strategy_momentum": {
        "id": "strategy_momentum",
        "kind": "strategy",
        "name": mark("Cross-Sectional Momentum"),
        "label": mark("Cross-Sectional Momentum"),
        "description": mark("Periodic top-ranked momentum rotation across a multi-asset universe."),
        "source": STRATEGY_MOMENTUM,
        "shortParameter": None,
        "data": {"symbols": ["US:AAPL", "US:MSFT", "US:NVDA", "US:AMZN", "US:GOOGL"], "timeframe": "1d"},
    },
    "strategy_mean_reversion": {
        "id": "strategy_mean_reversion",
        "kind": "strategy",
        "name": mark("Mean Reversion Band"),
        "label": mark("Mean Reversion Band"),
        "description": mark("Short-horizon pullback entry with stop-loss and take-profit bracket orders."),
        "source": STRATEGY_MEAN_REVERSION,
        "shortParameter": None,
        "data": {"symbols": ["US:SPY"], "timeframe": "1d"},
    },
    "strategy_signal_long_only": {
        "id": "strategy_signal_long_only",
        "kind": "strategy",
        "name": mark("Snapshot Signal Strategy"),
        "label": mark("Snapshot Signal Strategy"),
        "description": mark("Consumes a published immutable signal snapshot via ctx.signals."),
        "source": STRATEGY_SIGNAL_LONG_ONLY,
        "shortParameter": None,
        "data": {"symbols": ["US:AAPL", "US:MSFT"], "timeframe": "1d"},
    },
    "strategy_allocation_rebalance": {
        "id": "strategy_allocation_rebalance",
        "kind": "strategy",
        "name": mark("Allocation Rebalance Strategy"),
        "label": mark("Allocation Rebalance Strategy"),
        "description": mark("Rebalances to target weights published by an Allocation snapshot."),
        "source": STRATEGY_ALLOCATION_REBALANCE,
        "shortParameter": None,
        "data": {"symbols": ["US:SPY", "US:TLT"], "timeframe": "1d"},
    },
    "strategy_funding_carry": {
        "id": "strategy_funding_carry",
        "kind": "strategy",
        "name": mark("Perpetual Trend & Funding"),
        "label": mark("Perpetual Trend & Funding"),
        "description": mark("USDT-margined crypto perpetual strategy reading real 8-hour funding rates."),
        "source": STRATEGY_FUNDING_CARRY,
        "shortParameter": "shorts",
        "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1h"},
    },
    "strategy_quote_spread_scalper": {
        "id": "strategy_quote_spread_scalper",
        "kind": "strategy",
        "name": mark("Quote Tick Spread Scalper"),
        "label": mark("Quote Tick Spread Scalper"),
        "description": mark("Pure Bid/Ask quote tick strategy using spread filtering, top-of-book imbalance, and bracket stops."),
        "source": STRATEGY_QUOTE_SPREAD_SCALPER,
        "shortParameter": "shorts",
        "defaultLookbackDays": 7,
        "data": {"symbols": ["FX:EURUSD"], "timeframe": "1m"},
        "run": {"eventMode": "quotes"},
    },
    "strategy_trade_flow_momentum": {
        "id": "strategy_trade_flow_momentum",
        "kind": "strategy",
        "name": mark("Trade Tick Order-Flow Momentum"),
        "label": mark("Trade Tick Order-Flow Momentum"),
        "description": mark("Pure trade tick strategy combining aggressor order-flow imbalance with aggregated bar trend confirmation."),
        "source": STRATEGY_TRADE_FLOW_MOMENTUM,
        "shortParameter": "shorts",
        "defaultLookbackDays": 3,
        "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1m"},
        "run": {"eventMode": "trades"},
    },
}


def preset_list() -> list[dict[str, Any]]:
    since_default = default_since_2y()
    items: list[dict[str, Any]] = []
    for item in PRESETS.values():
        lookback_days = item.get("defaultLookbackDays")
        since = default_since_days(int(lookback_days)) if lookback_days else since_default
        entry: dict[str, Any] = {
            "id": item["id"],
            "kind": "strategy",
            "name": item["name"],
            "label": item["label"],
            "description": item["description"],
            "default": bool(item.get("default", False)),
            "data": {
                "since": since,
                "until": "latest",
                **dict(item.get("data") or {}),
            },
        }
        if item.get("run"):
            entry["run"] = dict(item["run"])
        items.append(entry)
    return items


def preset_source(preset_id: str) -> str:
    if preset_id not in PRESETS:
        raise KeyError(f"Unknown strategy preset: {preset_id!r}")
    return PRESETS[preset_id]["source"]


def preset_by_id(preset_id: str) -> dict[str, Any] | None:
    item = PRESETS.get(preset_id)
    if item is None:
        return None
    lookback_days = item.get("defaultLookbackDays")
    data = dict(item.get("data") or {})
    if lookback_days and "since" not in data:
        data["since"] = default_since_days(int(lookback_days))
    return {**item, "data": data, "code": item["source"]}
