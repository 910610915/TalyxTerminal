"""Comprehensive adversarial regression tests for Quant v0.4.1 Block 1 (Strategy Credibility).

Covers all 13 strategy execution credibility scenarios:
 1. Coarse OHLC flat-entry bracket/independent TP blocked same bar vs existing-position TP & SL
 2. Crossing limit slippage/impact breach -> IOC expires, GTC rests with requires_trade_through>=1 tick
 3. Magnifier perpetual Mark/Index real sub-bar streaming (no lookahead) + missing-stream rejection
 4. MT5 non-FX CFD swap mode=2 & cross-currency margin FX (never multiplies index price)
 5. Single-day non-24h market (US 390m / CN 240m) annualization, no lunch-break flat padding, shortSample parity
 6. Legacy freeze missing corporate_actions hard-blocked for equity strategies (allows TW/no-dividend empty map)
 7. Continuous bar latency: pure OHLC forces latency=0; Magnifier delayed Market Sell & flat-account delayed orders
 8. Walk-Forward mid-day split duplicate-day coalescing + ^IRX array alignment + by-year day-1 & rf slicing
 9. Strategy benchmark day-0 true return (symbol Bar/Tick & Hold/Equal) + cross-currency FX conversion & freeze
10. CN default halfSpreadBps=2.0, impact=0.3, slippageBps=0.0
11. CN/TW limit-down liquidation locked by price limits until limit opens or bankruptcy clears zombie position
12. liquidation_enabled=False intraday bankruptcy for shorts & leveraged longs vs 1x cash long fast-path
13. Pure tick passive resting limit fills strictly at own limit_price on gap ticks (no free gap improvement)
"""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import (
    freeze_extras,
    strategy_compute,
    strategy_inputs,
    strategy_settings,
)
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.strategy_inputs_market import align_symbol_benchmark_series
from modules.quant.backend.strategy_specs import resolve_tick_benchmark
from modules.quant.native import metrics as M
from modules.quant.native.strategy_engine.analysis import run_walk_forward_by_year
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import build_strategy_report
from modules.quant.native.strategy_engine.runtime import RustClockEngine
from modules.quant.native.strategy_engine.sweep import run_walk_forward
from modules.quant.native.strategy_engine.types import (
    EngineConfig,
    InstrumentSpec,
    OrderSide,
    OrderStatus,
    TimeInForce,
    TriggerBasis,
)

DAY_NS = 86_400_000_000_000
HOUR_NS = 3_600_000_000_000
MIN_NS = 60_000_000_000


def _bar_dict(
    t_open_ns: int,
    t_close_ns: int,
    o: float,
    h: float,
    low: float,
    c: float,
    v: float = 1_000_000.0,
) -> dict[str, Any]:
    return {
        "time": t_open_ns // 1_000_000,
        "closeTime": t_close_ns // 1_000_000,
        "open": float(o),
        "high": float(h),
        "low": float(low),
        "close": float(c),
        "volume": float(v),
    }


def _us_spec(symbol: str = "AAPL", **overrides: Any) -> InstrumentSpec:
    base: dict[str, Any] = dict(
        symbol=symbol,
        instrument_id=f"US:{symbol}",
        market="US",
        asset_class="equity",
        currency="USD",
        calendar_id="NYSE",
        timezone="America/New_York",
        min_qty=1.0,
        qty_step=1.0,
        price_tick=0.01,
        leverage=1.0,
        commission_rate=0.0,
        commission_per_share=0.0,
        half_spread_bps=0.0,
        slippage_bps=0.0,
        impact_coeff=0.0,
        liquidation_enabled=True,
    )
    base.update(overrides)
    return InstrumentSpec(**base)


def _build_md(
    specs: list[InstrumentSpec],
    bars_per_sym: list[list[dict[str, Any]]],
    *,
    mark_bars: list[list[dict[str, Any]]] | None = None,
    fx_rates: np.ndarray | None = None,
    lower_limit: np.ndarray | None = None,
    upper_limit: np.ndarray | None = None,
):
    n_syms = len(specs)
    n_bars = len(bars_per_sym[0])
    o_ns = np.array([int(b["time"]) * 1_000_000 for b in bars_per_sym[0]], dtype=np.int64)
    c_ns = np.array([int(b["closeTime"]) * 1_000_000 for b in bars_per_sym[0]], dtype=np.int64)
    ro = np.column_stack([[float(b["open"]) for b in bs] for bs in bars_per_sym])
    rh = np.column_stack([[float(b["high"]) for b in bs] for bs in bars_per_sym])
    rl = np.column_stack([[float(b["low"]) for b in bs] for bs in bars_per_sym])
    rc = np.column_stack([[float(b["close"]) for b in bs] for bs in bars_per_sym])
    rv = np.column_stack([[float(b["volume"]) for b in bs] for bs in bars_per_sym])
    mark_ohlc = None
    if mark_bars is not None:
        mo = np.column_stack([[float(b["open"]) for b in bs] for bs in mark_bars])
        mh = np.column_stack([[float(b["high"]) for b in bs] for bs in mark_bars])
        ml = np.column_stack([[float(b["low"]) for b in bs] for bs in mark_bars])
        mc = np.column_stack([[float(b["close"]) for b in bs] for bs in mark_bars])
        mark_ohlc = (mo, mh, ml, mc)
    assert ro.shape == (n_bars, n_syms)
    return build_market_data(
        specs=specs,
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=rv,
        mark_ohlc=mark_ohlc,
        fx_rates=fx_rates,
        lower_limit=lower_limit,
        upper_limit=upper_limit,
    )


def _cn_spec(symbol: str = "000001.SZ", **overrides: Any) -> InstrumentSpec:
    base: dict[str, Any] = dict(
        symbol=symbol,
        instrument_id=f"CN:{symbol}",
        market="CN",
        asset_class="equity",
        currency="CNY",
        calendar_id="SSE",
        timezone="Asia/Shanghai",
        min_qty=100.0,
        qty_step=100.0,
        price_tick=0.01,
        sell_after_trading_days=1,
        leverage=1.0,
        commission_rate=0.0,
        stamp_duty_enabled=False,
        half_spread_bps=0.0,
        slippage_bps=0.0,
        impact_coeff=0.0,
        liquidation_enabled=True,
    )
    base.update(overrides)
    return InstrumentSpec(**base)


def _perp_spec(symbol: str = "BTCUSDT", **overrides: Any) -> InstrumentSpec:
    base: dict[str, Any] = dict(
        symbol=symbol,
        instrument_id=f"CRYPTO_PERP:{symbol}",
        market="CRYPTO_PERP",
        asset_class="crypto",
        currency="USDT",
        calendar_id="24_7",
        timezone="UTC",
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.1,
        contract_multiplier=1.0,
        leverage=10.0,
        maintenance_margin_rate=0.02,
        maker_fee=0.0,
        taker_fee=0.0,
        half_spread_bps=0.0,
        slippage_bps=0.0,
        impact_coeff=0.0,
    )
    base.update(overrides)
    return InstrumentSpec(**base)


# ── Item 1: Coarse OHLC flat-entry same-bar TP blocked vs existing-position TP & SL ──


def test_item01_coarse_ohlc_flat_entry_blocks_same_bar_tp_but_keeps_sl_and_existing_tp():
    """Item 1: Coarse OHLC blocks same-bar bracket/independent TP for flat entry, allows SL & held-position TP."""
    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    # Bar 0: flat, submits buy limit @ 100 with TP=108, SL=90
    # Bar 1: open=102, low=98 (triggers buy limit @ 100), high=112 (above TP=108!), close=105
    # Bar 2: open=106, high=110 (triggers deferred TP @ 108 on next bar), low=104, close=109
    bars = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 102, 104, 101, 102),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 102, 112, 98, 105),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 106, 110, 104, 109),
    ]
    md = _build_md([_us_spec()], [bars])

    class FlatLimitBracket:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("AAPL", "buy", 10, price=100.0, stop_loss=90.0, take_profit=108.0)

    res = RustClockEngine(md, FlatLimitBracket(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res.fills) == 2
    assert res.fills[0].bar_idx == 1 and res.fills[0].side == OrderSide.BUY
    # TP MUST NOT fill on bar 1 in coarse OHLC; it fills on bar 2
    assert res.fills[1].bar_idx == 2 and res.fills[1].side == OrderSide.SELL
    assert math.isclose(res.fills[1].price, 108.0, abs_tol=1e-6)

    # Case B: Same setup, but bar 1 hits SL=95 (low=94) -> SL MUST still trigger pessimistically on bar 1!
    bars_sl = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 102, 104, 101, 102),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 102, 112, 94, 105),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 106, 110, 104, 109),
    ]
    md_sl = _build_md([_us_spec()], [bars_sl])

    class FlatLimitSL:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("AAPL", "buy", 10, price=100.0, stop_loss=95.0, take_profit=108.0)

    res_sl = RustClockEngine(md_sl, FlatLimitSL(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_sl.fills) == 2
    assert res_sl.fills[0].bar_idx == 1 and res_sl.fills[0].side == OrderSide.BUY
    assert res_sl.fills[1].bar_idx == 1 and res_sl.fills[1].side == OrderSide.SELL

    # Case C: Phase-1 market entry at bar 1 open (fill_mode=nextOpen) with bracket TP=108 CAN fill on bar 1!
    class OpenMarketBracket:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "buy", 10, stop_loss=90.0, take_profit=108.0)

    res_open = RustClockEngine(md, OpenMarketBracket(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_open.fills) == 2
    assert res_open.fills[0].bar_idx == 1 and res_open.fills[1].bar_idx == 1

    # Case D: Independent TakeProfit order submitted alongside flat-entry limit is ALSO blocked on bar 1!
    class IndependentTpFlat:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("AAPL", "buy", 10, price=100.0)
                ctx.broker.take_profit("AAPL", "sell", 10, trigger_price=108.0, reduce_only=True)

    res_ind = RustClockEngine(md, IndependentTpFlat(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_ind.fills) == 2
    assert res_ind.fills[0].bar_idx == 1
    assert res_ind.fills[1].bar_idx == 2

    # Case E: Magnifier mode with missing sub-bars on bar 1 falls back to OHLC -> still blocks same-bar TP!
    res_mag_fb = RustClockEngine(
        md,
        FlatLimitBracket(),
        EngineConfig(initial_capital=100_000.0, intrabar="magnifier", magnifier_timeframe="1h"),
        magnifier_bars=[[]],
    ).run()
    assert len(res_mag_fb.fills) == 2
    assert res_mag_fb.fills[0].bar_idx == 1
    assert res_mag_fb.fills[1].bar_idx == 2


# ── Item 2: Crossing Limit slippage/impact breach (Rule A: IOC expire, GTC trade-through) ──


def test_item02_crossing_limit_slippage_breach_ioc_and_gtc_trade_through():
    """Item 2: Taker limit whose slippage exceeds limit_price must NOT free-fill; IOC expires, GTC needs >=1 tick."""
    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    # Spec with 50 bps slippage (at 100.0 -> 0.50 adverse slippage!) and limit_through_ticks = 0
    sp = _us_spec(slippage_bps=50.0, price_tick=0.10, limit_through_ticks=0)

    # Bar 0: close=100.00 -> submit marketable Buy Limit @ 100.00 (crosses close -> Taker, rested_on_book=False!)
    # Bar 1: open=100.00 (crossing! exec_px = 100.00 * 1.005 = 100.50 > 100.00!), low=100.00 (touches only, no 1-tick break)
    # Bar 2: open=100.50, low=100.00 (still touches only, no 1-tick break -> MUST NOT fill!)
    # Bar 3: open=100.50, low=99.90 (trades strictly through 100.00 - 0.10 = 99.90 -> fills passively @ 100.00!)
    bars = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100.0, 101.0, 99.5, 100.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100.0, 101.0, 100.00, 100.5),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 100.5, 101.0, 100.00, 100.5),
        _bar_dict(d0 + 3 * DAY_NS, d0 + 3 * DAY_NS + 6 * HOUR_NS, 100.5, 101.0, 99.90, 100.5),
    ]
    md = _build_md([sp], [bars])

    class CrossingGtcLimit:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("AAPL", "buy", 10, price=100.00)

    res_gtc = RustClockEngine(md, CrossingGtcLimit(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_gtc.fills) == 1
    assert res_gtc.fills[0].bar_idx == 3, f"Expected bar 3 trade-through fill, got bar {res_gtc.fills[0].bar_idx}"
    assert math.isclose(res_gtc.fills[0].price, 100.00, abs_tol=1e-6)

    # IOC version in bar mode -> expires as ioc_expired with 0 fills
    class CrossingIocLimit:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("AAPL", "buy", 10, price=100.00, tif=TimeInForce.IOC)

    res_ioc = RustClockEngine(md, CrossingIocLimit(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_ioc.fills) == 0
    assert any(o.status == OrderStatus.EXPIRED and o.reason == "ioc_expired" for o in res_ioc.orders)

    # Pure Tick mode: crossing buy limit @ 100.10 vs ask=100.00 with 50 bps slippage ->
    # Tick 1 submits (ask=100.00 -> crosses -> rested_on_book=False)
    # Tick 2 tries taker fill at ask=100.10 (exec_px=100.60 > 100.10 -> rests with requires_trade_through=True!)
    # Tick 3 touches ask=100.10 (0 ticks through -> MUST NOT fill even with limit_through_ticks=0!)
    # Tick 4 trades 1 tick through at ask=100.00 (<= 100.10 - 0.10) -> fills passively @ 100.10!
    class TickCrossingGtc:
        def __init__(self):
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                ctx.broker.limit("AAPL", "buy", 10, price=100.10)

    ts_arr = np.array([d0 + 1_000, d0 + 2_000, d0 + 3_000, d0 + 4_000], dtype=np.int64)
    bid_arr = np.array([99.90, 100.00, 100.00, 99.90], dtype=np.float64)
    ask_arr = np.array([100.00, 100.10, 100.10, 100.00], dtype=np.float64)
    res_tick = RustClockEngine(
        None,
        TickCrossingGtc(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes"),
        specs=[sp],
    ).run_tick_arrays(ts_arr, bid_arr, ask_arr, is_trade=False)
    assert len(res_tick.fills) == 1
    assert res_tick.fills[0].fill_time_ns == d0 + 4_000
    assert math.isclose(res_tick.fills[0].price, 100.10, abs_tol=1e-6)

    # Slippage-band loophole check (Bar mode): limit=100.03 above open=100.00 (tick=0.01) with 50bps slippage
    # (exec_px=100.50 > 100.03). Bar 1 rallies straight up from 100.00 (L=100.00, H=105.00) -> MUST NOT
    # immediately free-fill as Maker at 100.00 in phase2_intraday leg 0! Only fills on Bar 2 (L=99.99 <= 100.00 - 0.01)!
    sp_band = _us_spec(slippage_bps=50.0, price_tick=0.01, limit_through_ticks=0)
    bars_band = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100.0, 101.0, 99.5, 100.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100.00, 105.00, 100.00, 104.00),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 104.00, 104.50, 99.99, 101.00),
    ]
    md_band = _build_md([sp_band], [bars_band])

    class BandLimit:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("AAPL", "buy", 10, price=100.03)

    res_band = RustClockEngine(md_band, BandLimit(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_band.fills) == 1
    assert res_band.fills[0].bar_idx == 2, f"Expected bar 2 trade-through fill, got bar {res_band.fills[0].bar_idx}"
    assert math.isclose(res_band.fills[0].price, 100.03, abs_tol=1e-6)

    # Bar mode with volume_cap_pct: breached aggressive limit on leg 0 fills at limit_price (100.00), NEVER at bar low (95.00)!
    sp_vcap = _us_spec(slippage_bps=50.0, price_tick=0.10, limit_through_ticks=0, volume_cap_pct=10.0)
    bars_vcap = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100.0, 101.0, 99.5, 100.0, v=10_000.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100.0, 101.0, 95.0, 100.5, v=10_000.0),
    ]
    md_vcap = _build_md([sp_vcap], [bars_vcap])
    res_vcap = RustClockEngine(md_vcap, CrossingGtcLimit(), EngineConfig(initial_capital=100_000.0)).run()
    assert len(res_vcap.fills) == 1
    assert res_vcap.fills[0].bar_idx == 1
    assert math.isclose(res_vcap.fills[0].price, 100.00, abs_tol=1e-6)

    # Normal passive buy limit @ 99.50 (non-crossing when ask=100.00) still fills on exact touch ask=99.50 when limit_through_ticks=0
    class TickNormalPassive:
        def __init__(self):
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                ctx.broker.limit("AAPL", "buy", 10, price=99.50)

    res_pass = RustClockEngine(
        None,
        TickNormalPassive(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes"),
        specs=[sp],
    ).run_tick_arrays(
        np.array([d0 + 1_000, d0 + 2_000], dtype=np.int64),
        np.array([99.90, 99.40], dtype=np.float64),
        np.array([100.00, 99.50], dtype=np.float64),
        is_trade=False,
    )
    assert len(res_pass.fills) == 1
    assert res_pass.fills[0].fill_time_ns == d0 + 2_000
    assert math.isclose(res_pass.fills[0].price, 99.50, abs_tol=1e-6)


# ── Item 3: Magnifier perpetual Mark/Index real stream & missing-stream error ──


def test_item03_magnifier_perp_real_mark_no_lookahead_and_missing_stream_error(tmp_path: Path):
    """Item 3: Magnifier perp uses real sub-bar mark/index without future main-bar lookahead; missing stream fails loudly."""
    d0 = int(datetime(2025, 1, 1, 0, 0, tzinfo=UTC).timestamp()) * 1_000_000_000
    # Main bar 0: flat entry; Main bar 1 (4h): last price stays calm (100..101),
    # while main bar's mark_low is 90 ONLY because sub-bar 2 crashes (sub-bar 0 mark_low=99!).
    # Under old lookahead scaling, sub-bar 0 would have been falsely scaled to 90 and stopped out early!
    bars = [
        _bar_dict(d0, d0 + 4 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 4 * HOUR_NS, d0 + 8 * HOUR_NS, 100, 101, 99, 100),
    ]
    mark_bars = [
        _bar_dict(d0, d0 + 4 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 4 * HOUR_NS, d0 + 8 * HOUR_NS, 100, 101, 90, 92),
    ]
    sp = _perp_spec()
    md = _build_md([sp], [bars], mark_bars=[mark_bars])

    t1 = d0 + 4 * HOUR_NS
    # 15-tuple sub-bars: (open_ns, close_ns, o, h, l, c, v, mark_o, mark_h, mark_l, mark_c, idx_o, idx_h, idx_l, idx_c)
    sub_bars_real = [
        (t1, t1 + HOUR_NS, 100.0, 101.0, 99.5, 100.0, 100.0, 100.0, 100.5, 99.0, 99.5, 100.0, 100.5, 99.0, 99.5),
        (t1 + HOUR_NS, t1 + 2 * HOUR_NS, 100.0, 100.5, 99.5, 100.0, 100.0, 99.5, 99.5, 98.5, 99.0, 99.5, 99.5, 98.5, 99.0),
        # Only sub-bar 2 breaks mark stop 95.0!
        (t1 + 2 * HOUR_NS, t1 + 3 * HOUR_NS, 100.0, 100.2, 99.5, 100.0, 100.0, 99.0, 99.0, 90.0, 92.0, 99.0, 99.0, 90.0, 92.0),
    ]

    class PerpMarkStop:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("BTCUSDT", "buy", 1.0, stop_loss=95.0, stop_trigger_basis=TriggerBasis.MARK)

    cfg = EngineConfig(
        initial_capital=10_000.0,
        currency="USDT",
        intrabar="magnifier",
        magnifier_timeframe="1h",
        default_trigger_basis=TriggerBasis.MARK,
    )
    res = RustClockEngine(md, PerpMarkStop(), cfg, magnifier_bars=[sub_bars_real]).run()
    assert len(res.fills) == 2
    assert res.fills[1].side == OrderSide.SELL
    # Must fill during sub-bar 2 (NOT sub-bar 0!)
    assert res.fills[1].fill_time_ns >= t1 + 2 * HOUR_NS

    # Missing mark fields in 7-tuple sub-bars MUST raise a hard error instead of silently interpolating
    sub_bars_no_mark = [(sb[0], sb[1], sb[2], sb[3], sb[4], sb[5], sb[6]) for sb in sub_bars_real]
    with pytest.raises((ValueError, RuntimeError), match="mark"):
        RustClockEngine(md, PerpMarkStop(), cfg, magnifier_bars=[sub_bars_no_mark]).run()

    # Backend loader check: missing magnifier_mark stream in freeze raises ContractError("unavailable")
    class _FakeFreezeStore:
        def read_stream_files(self, freeze_id: str, kind: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            if kind == "magnifier":
                p = tmp_path / "mag.parquet"
                pd.DataFrame({
                    "time": [t1 // 1_000_000],
                    "closeTime": [(t1 + HOUR_NS) // 1_000_000],
                    "open": [100.0],
                    "high": [101.0],
                    "low": [99.0],
                    "close": [100.0],
                    "volume": [10.0],
                }).to_parquet(p)
                return [{"instrumentId": "CRYPTO_PERP:BTCUSDT", "path": p}], {}
            return [], {}

    with pytest.raises(ContractError) as exc_info:
        strategy_compute._load_magnifier_bars_from_freeze(
            _FakeFreezeStore(),
            "fz-1",
            [sp],
            eff_run={"exchange": {"stopTrigger": "mark", "liquidation": True}},
        )
    assert exc_info.value.code == "unavailable"


# ── Item 4: MT5 non-FX CFD swap mode=2 & cross-currency margin FX ────────────


def test_item04_mt5_non_fx_cfd_swap_mode2_and_margin_fx_never_multiply_index_price():
    """Item 4: US500/DE40 CFD swap mode=2 & margin FX never multiply by index price; EURUSD FX direct pair still does."""
    # Day 0 (Mon 2025-01-06) -> Day 1 (Tue 2025-01-07): 1 rollover night
    d0 = int(datetime(2025, 1, 6, 12, 0, tzinfo=UTC).timestamp()) * 1_000_000_000
    d1 = d0 + DAY_NS
    bars_us500 = [
        _bar_dict(d0, d0 + HOUR_NS, 5000.0, 5000.0, 5000.0, 5000.0),
        _bar_dict(d1, d1 + HOUR_NS, 5000.0, 5000.0, 5000.0, 5000.0),
        _bar_dict(d1 + DAY_NS, d1 + DAY_NS + HOUR_NS, 5000.0, 5000.0, 5000.0, 5000.0),
    ]
    sp_us500 = InstrumentSpec(
        symbol="US500",
        instrument_id="MT5_CFD:US500",
        market="MT5_CFD",
        asset_class="cfd",
        currency="USD",
        calendar_id="24_5",
        timezone="UTC",
        min_qty=0.1,
        qty_step=0.1,
        price_tick=0.1,
        contract_multiplier=1.0,
        leverage=20.0,
        maintenance_margin_rate=0.01,
        cfd_swap_mode=2,  # CURRENCY_SYMBOL
        cfd_swap_long=-5.0,
        cfd_swap_short=0.0,
        cfd_currency_base="USD",
        cfd_currency_profit="USD",
        cfd_currency_margin="USD",
        cfd_swap_rollover_3days=3,
    )
    md_us500 = _build_md([sp_us500], [bars_us500])

    class HoldOneLot:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                sym = next(iter(bars.keys()))
                ctx.broker.market(sym, "buy", 1.0)

    res_us500 = RustClockEngine(
        md_us500,
        HoldOneLot(),
        EngineConfig(initial_capital=100_000.0, currency="USD", swap_enabled=True),
    ).run()
    swap_rows = [row for row in res_us500.ledger if row.kind == "swap"]
    assert len(swap_rows) == 1
    # Must be -5.0 USD (NOT -5.0 * 5000 = -25,000 USD!)
    assert math.isclose(swap_rows[0].amount, -5.0, rel_tol=1e-6)

    # DE40: EUR index @ 18,000 in USD account (EURUSD=1.10), cfd_swap_mode=2, cfd_margin_currency=EUR
    bars_de40 = [
        _bar_dict(d0, d0 + HOUR_NS, 18_000.0, 18_000.0, 18_000.0, 18_000.0),
        _bar_dict(d1, d1 + HOUR_NS, 18_000.0, 18_000.0, 18_000.0, 18_000.0),
        _bar_dict(d1 + DAY_NS, d1 + DAY_NS + HOUR_NS, 18_000.0, 18_000.0, 18_000.0, 18_000.0),
    ]
    sp_de40 = InstrumentSpec(
        symbol="DE40",
        instrument_id="MT5_CFD:DE40",
        market="MT5_CFD",
        asset_class="cfd",
        currency="EUR",
        calendar_id="24_5",
        timezone="UTC",
        min_qty=0.1,
        qty_step=0.1,
        price_tick=0.1,
        contract_multiplier=1.0,
        leverage=20.0,
        maintenance_margin_rate=0.01,
        cfd_margin_initial=900.0,
        cfd_margin_maintenance=450.0,
        cfd_swap_mode=2,
        cfd_swap_long=-5.0,
        cfd_swap_short=0.0,
        cfd_currency_base="EUR",
        cfd_currency_profit="EUR",
        cfd_currency_margin="EUR",
        cfd_swap_rollover_3days=3,
    )
    fx_de40 = np.full((3, 1), 1.10, dtype=np.float64)
    md_de40 = _build_md([sp_de40], [bars_de40], fx_rates=fx_de40)
    res_de40 = RustClockEngine(
        md_de40,
        HoldOneLot(),
        EngineConfig(initial_capital=100_000.0, currency="USD", swap_enabled=True),
    ).run()
    de40_swaps = [row for row in res_de40.ledger if row.kind == "swap"]
    assert len(de40_swaps) == 1
    # -5.0 EUR * 1.10 USD/EUR = -5.50 USD (NOT -5.0 * 18000 * 1.10!)
    assert math.isclose(de40_swaps[0].amount, -5.50, rel_tol=1e-6)
    # Initial margin via cfd_margin_initial = 1 * 900 EUR * 1.10 = 990 USD (NOT 900 * 18000 * 1.10 = 17.82M USD!)
    assert res_de40.margin_used is not None
    assert math.isclose(float(res_de40.margin_used[1]), 990.0, rel_tol=1e-4)

    # Same DE40 with cfd_margin_initial=900 in pure Tick mode: must NOT reject order due to 18000x blown-up margin!
    class TickBuyDe40:
        def __init__(self):
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                ctx.broker.market("DE40", "buy", 1.0)

    res_de40_tick = RustClockEngine(
        None,
        TickBuyDe40(),
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes"),
        specs=[sp_de40],
        fx_events=[[{"time_ns": d0, "rate": 1.10}]],
    ).run_tick_arrays(
        np.array([d0 + 1_000, d0 + 2_000], dtype=np.int64),
        np.array([18_000.0, 18_000.0], dtype=np.float64),
        np.array([18_000.0, 18_000.0], dtype=np.float64),
        is_trade=False,
    )
    assert len(res_de40_tick.fills) == 1


# ── Item 5: Single-day non-24h market annualization & no lunch-break padding ──


def test_item05_single_day_non_24h_annualization_no_lunch_padding_and_short_sample_parity():
    """Item 5: Single-day CN (240m) / US (390m) use true trading minutes, skip lunch padding, keep shortSample=True."""
    # Single CN trading day: 4 hourly bars (09:30, 10:30, [lunch break 11:30-13:00], 13:00, 14:00 CST)
    # 2025-01-02 09:30 CST == 01:30 UTC
    base_utc = int(datetime(2025, 1, 2, 1, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    cn_bars = [
        _bar_dict(base_utc, base_utc + HOUR_NS, 10.0, 10.2, 9.9, 10.1),
        _bar_dict(base_utc + HOUR_NS, base_utc + 2 * HOUR_NS, 10.1, 10.4, 10.0, 10.3),
        # 1.5h lunch gap before 13:00 CST (05:00 UTC)
        _bar_dict(base_utc + int(3.5 * HOUR_NS), base_utc + int(4.5 * HOUR_NS), 10.3, 10.6, 10.2, 10.5),
        _bar_dict(base_utc + int(4.5 * HOUR_NS), base_utc + int(5.5 * HOUR_NS), 10.5, 10.9, 10.4, 10.8),
    ]
    sp_cn = _cn_spec()
    md_cn = _build_md([sp_cn], [cn_bars])

    class BuyAtStart:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("000001.SZ", "buy", 1000.0)

    cfg_cn = EngineConfig(initial_capital=100_000.0, currency="CNY", annualization=242)
    res_cn = RustClockEngine(md_cn, BuyAtStart(), cfg_cn).run()

    # 240 trading minutes / 60 min bar = 4 buckets/day -> eff_ann = 242 * 4 = 968 (NOT 242 * 24 = 5808!)
    assert res_cn.stats["subdailyAnnualization"] == 242 * 4
    # 4 real hourly bars -> 4 sub-daily returns (NO synthetic 0.0 return padded into lunch gap!)
    assert res_cn.stats["subdailyObservations"] == 4
    assert res_cn.stats["days"] == 1
    assert res_cn.stats["shortSample"] is True

    rep = build_strategy_report(res_cn, md_cn, cfg_cn)
    assert rep["work"]["shortSample"] is True
    assert rep["work"]["stats"]["shortSample"] is True
    assert rep["work"]["stats"]["days"] == 1
    assert rep["sections"]["summary"]["shortSample"] is True
    ret_map = {row["name"]: row["run"] for row in rep["sections"]["summary"]["returnStatistics"]}
    assert ret_map["Days"] == 1
    assert ret_map["Daily VaR 95%"] is None
    assert ret_map["Daily CVaR 95%"] is None

    # Single US day with 30-min bars (390m / 30m = 13 buckets/day -> 252 * 13 = 3276, NOT 252 * 48 = 12096)
    us_base = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    us_bars = [
        _bar_dict(us_base + i * 30 * MIN_NS, us_base + (i + 1) * 30 * MIN_NS, 100 + i, 101 + i, 99 + i, 100.5 + i)
        for i in range(6)
    ]
    md_us = _build_md([_us_spec()], [us_bars])
    cfg_us = EngineConfig(initial_capital=100_000.0, currency="USD", annualization=252)

    class BuyUs:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "buy", 100.0)

    res_us = RustClockEngine(md_us, BuyUs(), cfg_us).run()
    assert res_us.stats["subdailyAnnualization"] == 252 * 13
    assert res_us.stats["days"] == 1
    assert res_us.stats["shortSample"] is True


# ── Item 6: Missing corporate_actions legacy freeze blocked (TW/no-div allowed) ──


def test_item06_missing_corporate_actions_freeze_blocked_without_false_positive_on_empty_map():
    """Item 6: Reusing legacy equity freeze missing corporate_actions fails loudly; empty byInstrument & crypto pass."""
    us_inst = {"instrumentId": "US:AAPL", "symbol": "AAPL", "market": "US", "adjustmentEligible": True}
    tw_inst = {"instrumentId": "TW:2330", "symbol": "2330", "market": "TW", "adjustmentEligible": True}
    btc_inst = {"instrumentId": "CRYPTO_PERP:BTCUSDT", "symbol": "BTCUSDT", "market": "CRYPTO_PERP", "adjustmentEligible": False}

    # 1. Missing corporate_actions extra for equity freeze -> ContractError("unavailable")
    legacy_info = {"meta": {"instruments": [us_inst]}, "extras": {"limits": {}}}
    with pytest.raises(ContractError) as exc_legacy:
        strategy_inputs.require_corporate_actions_for_freeze(legacy_info, freeze_id="fz-old")
    assert exc_legacy.value.code == "unavailable"

    # 2. TW / no-dividend stock freeze where corporate_actions extra IS present with empty byInstrument -> ALLOWED!
    tw_info = {"meta": {"instruments": [tw_inst]}, "extras": {"corporate_actions": {"byInstrument": {}}}}
    strategy_inputs.require_corporate_actions_for_freeze(tw_info, ca_extra={"byInstrument": {}}, freeze_id="fz-tw")

    # 3. Non-equity crypto freeze without corporate_actions -> ALLOWED!
    btc_info = {"meta": {"instruments": [btc_inst]}, "extras": {}}
    strategy_inputs.require_corporate_actions_for_freeze(btc_info, ca_extra=None, freeze_id="fz-btc")

    # 4. StrategyAdapter.prepare blocks reusing legacy freezeId missing corporate_actions
    class _StubFreezeStore:
        def get(self, fid: str) -> dict[str, Any]:
            return {"meta": {"instruments": [us_inst], "timeframe": "1d"}, "extras": {"limits": {}}}

    class _StubServices:
        freeze_store = _StubFreezeStore()

    adapter = StrategyAdapter()
    obj = {
        "settings": {
            "data": {"freezeId": "fz-old", "symbols": ["US:AAPL"], "timeframe": "1d"},
            "run": {},
            "params": {},
        }
    }
    with pytest.raises(ContractError) as exc_prep:
        asyncio.run(adapter.prepare(obj, {}, _StubServices(), None))
    assert exc_prep.value.code == "unavailable"


# ── Item 7: Continuous bar latency (OHLC=0, Magnifier Market Sell & flat-account) ──


def test_item07_bar_latency_ohlc_zero_and_magnifier_delayed_sell_and_flat_entry():
    """Item 7: Pure OHLC forces latency=0; Magnifier delayed Market Sell & flat-account delayed orders execute on time."""
    # A. strategy_settings zeroes latencyMs in pure OHLC
    eff = strategy_settings.effective("US", {"eventMode": "bars", "intrabar": "ohlc", "latencyMs": 500})
    assert eff["latencyMs"] == 0

    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    bars = [
        _bar_dict(d0, d0 + 4 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 4 * HOUR_NS, d0 + 8 * HOUR_NS, 100, 102, 99, 101),
        _bar_dict(d0 + 8 * HOUR_NS, d0 + 12 * HOUR_NS, 101, 103, 100, 102),
    ]
    md = _build_md([_us_spec()], [bars])

    # B. Pure OHLC in Rust ignores latency_ms=10_000 and fills bar 1 open cleanly
    class BuyBar0:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "buy", 10)

    res_ohlc = RustClockEngine(
        md,
        BuyBar0(),
        EngineConfig(initial_capital=100_000.0, intrabar="ohlc", latency_ms=10_000.0),
    ).run()
    assert len(res_ohlc.fills) == 1
    assert res_ohlc.fills[0].bar_idx == 1

    # C. Magnifier mode with latency=90 min:
    # - Bar 0 (flat account!) submits delayed Market Buy at bar 0 close (d0 + 4h), due at d0 + 5.5h -> must wake up in bar 1 sub-bar 1!
    # - Bar 1 submits delayed Market Sell at bar 1 close (d0 + 8h), due at d0 + 9.5h -> must fill in bar 2 sub-bar 1 (not stuck!)
    t1 = d0 + 4 * HOUR_NS
    t2 = d0 + 8 * HOUR_NS
    sub_bars = [
        # Bar 1 sub-bars (1h each)
        (t1, t1 + HOUR_NS, 100.0, 100.5, 99.5, 100.2, 1000.0),
        (t1 + HOUR_NS, t1 + 2 * HOUR_NS, 100.2, 101.0, 100.0, 100.8, 1000.0),
        (t1 + 2 * HOUR_NS, t1 + 3 * HOUR_NS, 100.8, 101.5, 100.5, 101.0, 1000.0),
        # Bar 2 sub-bars (1h each)
        (t2, t2 + HOUR_NS, 101.0, 101.5, 100.5, 101.2, 1000.0),
        (t2 + HOUR_NS, t2 + 2 * HOUR_NS, 101.2, 102.0, 101.0, 101.8, 1000.0),
        (t2 + 2 * HOUR_NS, t2 + 3 * HOUR_NS, 101.8, 102.5, 101.5, 102.0, 1000.0),
    ]

    class DelayedBuyThenSell:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "buy", 10)
            elif ctx.bar_index == 1:
                ctx.broker.market("AAPL", "sell", 10)

    res_mag = RustClockEngine(
        md,
        DelayedBuyThenSell(),
        EngineConfig(
            initial_capital=100_000.0,
            intrabar="magnifier",
            magnifier_timeframe="1h",
            latency_ms=90 * 60 * 1000,  # 90 minutes -> activates during sub-bar 1 (t+1h .. t+2h)!
        ),
        magnifier_bars=[sub_bars],
    ).run()
    assert len(res_mag.fills) == 2
    assert res_mag.fills[0].side == OrderSide.BUY and res_mag.fills[0].bar_idx == 1
    assert t1 + HOUR_NS <= res_mag.fills[0].fill_time_ns <= t1 + 2 * HOUR_NS
    assert res_mag.fills[1].side == OrderSide.SELL and res_mag.fills[1].bar_idx == 2
    assert t2 + HOUR_NS <= res_mag.fills[1].fill_time_ns <= t2 + 2 * HOUR_NS


# ── Item 8: Walk-Forward intraday duplicate-day merge & by-year day-1 + rf ───


def test_item08_walk_forward_intraday_duplicate_day_merge_and_by_year_first_day_and_rf():
    """Item 8: Intraday WF splits coalesce duplicate session_ids with ^IRX array; by-year keeps day-1 trades & slices rf."""
    # 12 trading days across 2024-12-26 .. 2025-01-10, 4 bars/day (48 bars total), split with unit="hour" (mid-day boundaries!)
    start_dt = datetime(2024, 12, 26, 14, 30, tzinfo=UTC)
    bars: list[dict[str, Any]] = []
    px = 100.0
    for d in range(12):
        day_base = int(start_dt.timestamp()) * 1_000_000_000 + d * DAY_NS
        for b in range(4):
            t_o = day_base + b * HOUR_NS
            t_c = t_o + HOUR_NS
            delta = 0.6 if (d + b) % 2 == 0 else -0.2
            bars.append(_bar_dict(t_o, t_c, px, px + 1.0, px - 0.5, px + delta))
            px = max(50.0, px + delta)

    sp = _us_spec(commission_rate=0.001)
    md = _build_md([sp], [bars])
    n_sessions = int(np.sum(md.session_ends))
    # Per-day ^IRX risk-free rate array (high rate 12%/yr so Sharpe vs rf=0 is clearly distinct!)
    rf_daily = np.full(n_sessions, 0.12 / 252.0, dtype=np.float64)

    class TradeEveryMorning:
        def __init__(self, qty: float = 50.0):
            self.qty = float(qty)

        def on_bars(self, ctx, _bars):
            pos = ctx.portfolio.position("AAPL").qty
            if pos == 0:
                ctx.broker.market("AAPL", "buy", self.qty)
            elif ctx.bar_index % 2 == 1:
                ctx.broker.market("AAPL", "sell", self.qty)

    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        annualization=252,
        risk_free_per_day=rf_daily,
    )
    # unit="hour", train=48h, test=30h -> intentionally splits sessions mid-day!
    wf = run_walk_forward(
        md,
        [{"name": "qty", "values": [40.0, 60.0]}],
        cfg,
        strategy_factory=lambda p: TradeEveryMorning(qty=p.get("qty", 50.0)),
        window_type="rolling",
        unit="hour",
        train_length=48,
        test_length=30,
        max_workers=1,
        include_run_result=True,
    )
    oos_res = wf["runResult"]
    # Coalesced daily_session_ids must be strictly increasing (zero duplicate days!)
    sids = oos_res.daily_session_ids
    assert len(sids) == len(set(sids.tolist()))
    assert np.all(np.diff(sids) > 0)

    # By-year breakdown must include 2025 day-1 morning fills/costs AND apply non-zero rf!
    by_yr_rf = run_walk_forward_by_year(oos_res, cfg, data=md)
    by_yr_zero = run_walk_forward_by_year(
        oos_res,
        EngineConfig(initial_capital=100_000.0, currency="USD", annualization=252, risk_free_per_day=0.0),
        data=md,
    )
    yr_map_rf = {r["year"]: r for r in by_yr_rf["years"]}
    yr_map_zero = {r["year"]: r for r in by_yr_zero["years"]}
    assert 2025 in yr_map_rf

    # Verify day-1 morning fills of 2025 are captured in yr_map_rf[2025]["costs"]["fees"]
    first_2025_sid = int(sids[np.flatnonzero([datetime.fromordinal(int(s)).year == 2025 for s in sids])[0]])
    day1_2025_bars = set(np.flatnonzero(md.daily_day_ids == first_2025_sid).tolist())
    day1_fills = [f for f in oos_res.fills if f.bar_idx in day1_2025_bars]
    assert len(day1_fills) > 0
    total_2025_fees = sum(
        f.fee for f in oos_res.fills
        if datetime.fromordinal(int(md.daily_day_ids[f.bar_idx])).year == 2025
    )
    assert math.isclose(yr_map_rf[2025]["costs"]["fees"], total_2025_fees, rel_tol=1e-6)

    # Non-zero risk_free_per_day must reduce Sharpe compared to rf=0
    sh_rf = yr_map_rf[2025]["stats"]["sharpe"]
    sh_zero = yr_map_zero[2025]["stats"]["sharpe"]
    assert sh_rf is not None and sh_zero is not None and sh_rf < sh_zero


# ── Item 9: Benchmark day-0 true return & cross-currency FX conversion ────────


def test_item09_benchmark_day0_true_return_and_cross_currency_fx():
    """Item 9: Symbol & Hold benchmarks reflect true day-0 return (CAGR corrected) and causally convert FX."""
    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    # 3 trading days; Day 0 opens at 100 and closes at 110 (+10% day-0 return!)
    bars = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100.0, 111.0, 99.0, 110.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 110.0, 122.0, 109.0, 121.0),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 121.0, 134.0, 120.0, 133.1),
    ]
    md = _build_md([_us_spec()], [bars])

    class DoNothing:
        def on_bars(self, ctx, _bars):
            pass

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", annualization=252)
    res = RustClockEngine(md, DoNothing(), cfg).run()

    # A. Hold benchmark (no warmup): day 0 must be close[0]/open[0] - 1 = +10%, NOT 0%!
    rep_hold = build_strategy_report(res, md, cfg, benchmark_mode="hold")
    expected_cagr = M.cagr(np.array([0.10, 0.10, 0.10]), 252)
    assert math.isclose(rep_hold["work"]["stats"]["benchmarkCagr"], expected_cagr, rel_tol=1e-4)

    # B. Cross-currency symbol benchmark (EUR index converted to USD account) with prior-day close!
    # Prior day (2025-01-01): 100 EUR @ 1.00 USD/EUR = 100 USD
    # Day 0 (2025-01-02):     100 EUR @ 1.10 USD/EUR = 110 USD (+10% FX-adjusted!)
    # Day 1 (2025-01-03):     110 EUR @ 1.10 USD/EUR = 121 USD (+10%)
    # Day 2 (2025-01-04):     110 EUR @ 1.21 USD/EUR = 133.1 USD (+10%)
    from datetime import date as _date

    day_prev = int(datetime(2025, 1, 1, 16, 0, tzinfo=UTC).timestamp()) * 1000
    day_0 = int(datetime(2025, 1, 2, 20, 30, tzinfo=UTC).timestamp()) * 1000
    day_1 = int(datetime(2025, 1, 3, 20, 30, tzinfo=UTC).timestamp()) * 1000
    day_2 = int(datetime(2025, 1, 4, 20, 30, tzinfo=UTC).timestamp()) * 1000
    bench_extra = {
        "byInstrument": {
            "EU:SX5E": {
                "instrument": {"symbol": "SX5E", "currency": "EUR"},
                "rows": [
                    {"knownAt": day_prev, "close": 100.0},
                    {"knownAt": day_0, "close": 100.0},
                    {"knownAt": day_1, "close": 110.0},
                    {"knownAt": day_2, "close": 110.0},
                ],
            }
        }
    }
    fx_extra = {
        "byInstrument": {
            "FX:EUR_USD": {
                "rows": [
                    {"knownAt": day_prev, "close": 1.00},
                    {"knownAt": day_0, "close": 1.10},
                    {"knownAt": day_1, "close": 1.10},
                    {"knownAt": day_2, "close": 1.21},
                ]
            }
        }
    }

    class _BenchFreezeStore:
        def read_extra(self, freeze_id: str, kind: str):
            if kind == "benchmark":
                return bench_extra
            if kind == "fx":
                return fx_extra
            return None

    bench_store = _BenchFreezeStore()
    close_ms = np.array([day_0, day_1, day_2], dtype=np.int64)
    run_days = [_date(2025, 1, 2), _date(2025, 1, 3), _date(2025, 1, 4)]
    ser_bar = align_symbol_benchmark_series(
        bench_store,
        "fz-bench",
        "EU:SX5E",
        close_ms,
        run_days,
        account_currency="USD",
        first_open_ms=d0 // 1_000_000,
    )
    assert ser_bar is not None and len(ser_bar) == 4  # prior close + 3 run days!
    assert math.isclose(float(ser_bar.iloc[0]), 100.0, rel_tol=1e-9)
    assert math.isclose(float(ser_bar.iloc[1]), 110.0, rel_tol=1e-9)
    assert math.isclose(float(ser_bar.iloc[3]), 133.1, rel_tol=1e-9)

    rep_sym = build_strategy_report(
        res, md, cfg, benchmark_prices=ser_bar, benchmark_label="EU:SX5E", benchmark_mode="symbol"
    )
    assert math.isclose(rep_sym["work"]["stats"]["benchmarkCagr"], expected_cagr, rel_tol=1e-4)

    # C. Pure Tick resolve_tick_benchmark shares the exact same helper & FX conversion
    ser_tick, _, _ = resolve_tick_benchmark(
        bench_store,
        {"kind": "symbol", "symbol": "EU:SX5E"},
        res,
        "fz-bench",
        account_currency="USD",
    )
    assert ser_tick is not None and len(ser_tick) == 4
    assert math.isclose(float(ser_tick.iloc[1]), 110.0, rel_tol=1e-9)

    # D. freeze_auxiliaries in strategy mode fetches benchmark currency FX when different from account currency
    called_fx_currencies: list[str] = []

    async def _fake_fx_layered(ctx, mandatory_codes, optional_codes, start, end, *, cache_only=False):
        called_fx_currencies.extend(sorted(mandatory_codes))
        return {f"FX:{c}_USD": {"rows": [{"knownAt": day_0, "close": 1.10}]} for c in mandatory_codes - {"USD"}}, []

    async def _fake_daily(ctx, symbol, start, end, *, adjusted=True, cache_only=False):
        return {
            "instrument": {"symbol": symbol, "currency": "EUR"},
            "rows": [{"knownAt": day_0, "close": 100.0}],
        }

    async def _fake_empty(*args, **kwargs):
        return {}

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(freeze_extras, "_fx_layered", _fake_fx_layered)
        monkey.setattr(freeze_extras, "_daily", _fake_daily)
        monkey.setattr(freeze_extras, "_terms", _fake_empty)
        info_stub = {
            "instruments": [
                {
                    "instrumentId": "US:AAPL",
                    "symbol": "AAPL",
                    "market": "US",
                    "marketType": "spot",
                    "currency": "USD",
                    "adjustmentEligible": False,
                }
            ],
            "coverage": {"start": "2025-01-02", "end": "2025-01-04"},
        }
        asyncio.run(
            freeze_extras.freeze_auxiliaries(
                object(),
                [],
                info_stub,
                {"start": "2025-01-02", "end": "2025-01-04"},
                "1d",
                strategy={"currency": "USD", "benchmark": {"kind": "symbol", "symbol": "EU:SX5E"}, "riskFree": {"basis": "zero"}},
                allocation=None,
            )
        )
    finally:
        monkey.undo()
    assert "EUR" in called_fx_currencies


# ── Item 10: CN default halfSpreadBps=2.0 and impact=0.3 ─────────────────────


def test_item10_cn_default_half_spread_and_impact():
    """Item 10: CN default friction matches US/HK/TW (halfSpreadBps=2.0, impact=0.3, slippageBps=0.0)."""
    cn_def = strategy_settings.defaults_for_market("CN")
    assert cn_def["costs"]["halfSpreadBps"] == 2.0
    assert math.isclose(cn_def["costs"]["impact"], M.IMPACT_COEFFICIENT, abs_tol=1e-12)
    assert cn_def["costs"]["slippageBps"] == 0.0


# ── Item 11: CN/TW limit-down liquidation locked by price limits & bankruptcy ─


def test_item11_cn_limit_down_liquidation_locked_and_bankruptcy_clears_position():
    """Item 11: Regular liquidation obeys limit-down lock; bankruptcy clears zombie position with respect_price_limits=False."""
    d0 = int(datetime(2025, 1, 2, 1, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    # 5x leveraged CN long: initial_capital=20_000, buy 10_000 shares @ 10.0 (notional 100_000, borrowed 80_000).
    # Maint margin = 25% of notional.
    # Day 0: buy at Day 1 open (10.0)
    # Day 1: close=10.0 (equity=20_000, maint=25_000 -> wait, use 4x leverage: cap=30_000, buy 10_000 @ 10 = 100k, cash=-70k)
    #   Day 1: close=10.0 -> eq=30k > maint 25k (safe!)
    #   Day 2: flat limit-down @ 9.00 (O=H=L=C=9.00, exactly -10% limit down!). eq = -70k + 90k = 20k < maint (22.5k) -> triggers liquidation,
    #          BUT bar is locked limit-down! Must NOT sell on Day 2!
    #   Day 3: limit opens (O=8.50, H=8.80, L=8.20, C=8.60, not locked!) -> deferred liquidation fills at Day 3 open!
    bars_recover = [
        _bar_dict(d0, d0 + 4 * HOUR_NS, 10.0, 10.0, 10.0, 10.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 4 * HOUR_NS, 10.0, 10.0, 10.0, 10.0),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 4 * HOUR_NS, 9.0, 9.0, 9.0, 9.0),
        _bar_dict(d0 + 3 * DAY_NS, d0 + 3 * DAY_NS + 4 * HOUR_NS, 8.5, 8.8, 8.2, 8.6),
    ]
    sp = _cn_spec(leverage=5.0, maintenance_margin_rate=0.25, liquidation_enabled=True, sell_after_trading_days=0)
    lim_lo_rec = np.array([[9.0], [9.0], [9.0], [8.1]], dtype=np.float64)
    lim_hi_rec = np.array([[11.0], [11.0], [11.0], [9.9]], dtype=np.float64)
    md_rec = _build_md([sp], [bars_recover], lower_limit=lim_lo_rec, upper_limit=lim_hi_rec)

    class Buy10k:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("000001.SZ", "buy", 10_000.0)

    cfg = EngineConfig(initial_capital=30_000.0, currency="CNY", max_position=5.0, liquidation_enabled=True)
    res_rec = RustClockEngine(md_rec, Buy10k(), cfg).run()
    assert len(res_rec.fills) == 2
    assert res_rec.fills[0].bar_idx == 1 and res_rec.fills[0].side == OrderSide.BUY
    # Liquidation MUST NOT execute on limit-down bar 2; executes on bar 3 when limit opens!
    assert res_rec.fills[1].bar_idx == 3 and res_rec.fills[1].side == OrderSide.SELL
    assert not res_rec.bankrupt

    # Case B: Consecutive flat limit-down bars all the way to bankruptcy (eq <= 0):
    # Day 2: 9.00 (locked, eq=20k < maint 22.5k -> pending liquidation)
    # Day 3: 8.10 (locked, eq=11k > 0 -> still locked)
    # Day 4: 7.29 (locked, eq=2.9k > 0 -> still locked)
    # Day 5: 6.56 (locked, eq=-4.4k <= 0 -> BANKRUPTCY! Must force-clear with respect_price_limits=False!)
    bars_bk = [
        _bar_dict(d0, d0 + 4 * HOUR_NS, 10.0, 10.0, 10.0, 10.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 4 * HOUR_NS, 10.0, 10.0, 10.0, 10.0),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 4 * HOUR_NS, 9.00, 9.00, 9.00, 9.00),
        _bar_dict(d0 + 3 * DAY_NS, d0 + 3 * DAY_NS + 4 * HOUR_NS, 8.10, 8.10, 8.10, 8.10),
        _bar_dict(d0 + 4 * DAY_NS, d0 + 4 * DAY_NS + 4 * HOUR_NS, 7.29, 7.29, 7.29, 7.29),
        _bar_dict(d0 + 5 * DAY_NS, d0 + 5 * DAY_NS + 4 * HOUR_NS, 6.56, 6.56, 6.56, 6.56),
    ]
    lim_lo_bk = np.array([[9.0], [9.0], [9.0], [8.10], [7.29], [6.56]], dtype=np.float64)
    lim_hi_bk = np.array([[11.0], [11.0], [11.0], [9.90], [8.91], [8.02]], dtype=np.float64)
    md_bk = _build_md([sp], [bars_bk], lower_limit=lim_lo_bk, upper_limit=lim_hi_bk)
    res_bk = RustClockEngine(md_bk, Buy10k(), cfg).run()
    assert res_bk.bankrupt is True
    assert res_bk.bankrupt_bar == 5
    # Zombie position MUST be cleared upon bankruptcy (final holdings == 0)!
    assert res_bk.holdings_daily is not None
    assert abs(float(res_bk.holdings_daily[-1, 0])) < 1e-9
    # And the liquidation fill did NOT happen prematurely on bar 2/3/4
    sell_fills = [f for f in res_bk.fills if f.side == OrderSide.SELL]
    assert len(sell_fills) == 1 and sell_fills[0].bar_idx == 5


# ── Item 12: liquidation_enabled=False intraday bankruptcy for shorts & margin longs ──


def test_item12_liquidation_disabled_checks_intraday_bankruptcy_for_short_and_margin_long():
    """Item 12: With liquidation_enabled=False, short & leveraged long still bankrupt on intraday eq<=0; 1x cash long safe."""
    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000

    # A. Short position: cap=10_000, short 100 @ 100 (notional 10_000).
    # Bar 2 spikes to high=210 (intraday loss = 11_000 > 10_000 -> eq = -1_000 <= 0!) then closes back at 105!
    bars_short = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 100, 210, 99, 105),
    ]
    sp_short = _us_spec(leverage=2.0, liquidation_enabled=False)
    md_short = _build_md([sp_short], [bars_short])

    class Short100:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "sell", 100.0)

    res_short = RustClockEngine(
        md_short,
        Short100(),
        EngineConfig(initial_capital=10_000.0, max_position=2.0, shorting="allowed", liquidation_enabled=False),
    ).run()
    assert res_short.bankrupt is True
    assert res_short.bankrupt_bar == 2

    # B. Leveraged margin long (2x): cap=10_000, buy 200 @ 100 (notional 20_000, cash=-10_000).
    # Bar 2 crashes intraday to low=45 (200*45 - 10_000 = -1_000 <= 0!) then recovers to close=100!
    bars_mlong = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 100, 101, 45, 100),
    ]
    md_mlong = _build_md([sp_short], [bars_mlong])

    class Long200:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "buy", 200.0)

    res_mlong = RustClockEngine(
        md_mlong,
        Long200(),
        EngineConfig(initial_capital=10_000.0, max_position=2.0, liquidation_enabled=False),
    ).run()
    assert res_mlong.bankrupt is True
    assert res_mlong.bankrupt_bar == 2

    # C. 1x fully paid cash long: cap=10_000, buy 100 @ 100 (cash=0). Low=45 -> eq=4_500 > 0, NOT bankrupt!
    sp_cash = _us_spec(leverage=1.0, liquidation_enabled=False)
    md_cash = _build_md([sp_cash], [bars_mlong])

    class Long100Cash:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAPL", "buy", 100.0)

    res_cash = RustClockEngine(
        md_cash,
        Long100Cash(),
        EngineConfig(initial_capital=10_000.0, max_position=1.0, liquidation_enabled=False),
    ).run()
    assert res_cash.bankrupt is False
    assert math.isclose(res_cash.final_equity, 10_000.0, abs_tol=1e-6)


# ── Item 13: Pure tick passive resting limit fills strictly at own limit_price ──


def test_item13_tick_passive_resting_limit_fills_strictly_at_limit_price():
    """Item 13: Passive resting buy/sell limits hit by gap ticks fill strictly at own limit_price; crossing limit fills at quote."""
    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    sp = _us_spec(limit_through_ticks=0)

    # A. Passive Buy Limit @ 99.0 rests while ask=100.5; next tick gaps down to bid=94.5, ask=95.0 -> fills at 99.0!
    class PassiveBuyGap:
        def __init__(self):
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                ctx.broker.limit("AAPL", "buy", 10, price=99.0)

    res_buy = RustClockEngine(
        None,
        PassiveBuyGap(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes"),
        specs=[sp],
    ).run_tick_arrays(
        np.array([d0 + 1_000, d0 + 2_000], dtype=np.int64),
        np.array([100.0, 94.5], dtype=np.float64),
        np.array([100.5, 95.0], dtype=np.float64),
        is_trade=False,
    )
    assert len(res_buy.fills) == 1
    assert math.isclose(res_buy.fills[0].price, 99.0, abs_tol=1e-9)

    # B. Passive Sell Limit @ 101.0 rests while bid=99.5; next tick gaps up to bid=106.0, ask=106.5 -> fills at 101.0!
    class PassiveSellGap:
        def __init__(self):
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                ctx.broker.limit("AAPL", "sell", 10, price=101.0)

    res_sell = RustClockEngine(
        None,
        PassiveSellGap(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes", shorting="allowed"),
        specs=[sp],
    ).run_tick_arrays(
        np.array([d0 + 1_000, d0 + 2_000], dtype=np.int64),
        np.array([99.5, 106.0], dtype=np.float64),
        np.array([100.0, 106.5], dtype=np.float64),
        is_trade=False,
    )
    assert len(res_sell.fills) == 1
    assert math.isclose(res_sell.fills[0].price, 101.0, abs_tol=1e-9)

    # C. Aggressive crossing Buy Limit @ 105.0 while ask=100.5 -> fills immediately as taker at 100.5!
    class CrossingBuy:
        def __init__(self):
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                ctx.broker.limit("AAPL", "buy", 10, price=105.0)

    res_cross = RustClockEngine(
        None,
        CrossingBuy(),
        EngineConfig(initial_capital=100_000.0, event_mode="quotes"),
        specs=[sp],
    ).run_tick_arrays(
        np.array([d0 + 1_000, d0 + 2_000], dtype=np.int64),
        np.array([100.0, 100.0], dtype=np.float64),
        np.array([100.5, 100.5], dtype=np.float64),
        is_trade=False,
    )
    assert len(res_cross.fills) == 1
    assert math.isclose(res_cross.fills[0].price, 100.5, abs_tol=1e-9)


def test_rev1_audit_edge_cases_and_invariants():
    """Adversarial regression tests for edge cases uncovered in independent Block 1 review."""
    d0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000

    # 1. Item 1 DualSide / intraday new-short: holding Long at bar start must still block
    #    independent Buy TakeProfit for a brand-new intraday Short opened on the same coarse OHLC bar.
    bars_ds = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100.0, 101.0, 99.0, 100.0),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100.0, 101.0, 99.0, 100.0),
        # Bar 2: opens 100, rallies to 105 (fills short limit @ 104), drops to 94 (below Buy TP @ 96!)
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 100.0, 105.0, 94.0, 99.0),
        # Bar 3: drops to 95 -> deferred Buy TP @ 96 fills on bar 3!
        _bar_dict(d0 + 3 * DAY_NS, d0 + 3 * DAY_NS + 6 * HOUR_NS, 99.0, 100.0, 95.0, 97.0),
    ]
    md_ds = _build_md([_perp_spec(liquidation_enabled=False)], [bars_ds])

    class DualSideIndTp:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("BTCUSDT", "buy", 1.0, position_side="long")
            elif ctx.bar_index == 1:
                ctx.broker.limit("BTCUSDT", "sell", 1.0, price=104.0, position_side="short")
                ctx.broker.take_profit("BTCUSDT", "buy", 1.0, trigger_price=96.0, reduce_only=True, position_side="short")

    res_ds = RustClockEngine(
        md_ds,
        DualSideIndTp(),
        EngineConfig(
            initial_capital=100_000.0,
            currency="USDT",
            position_mode="dual_side",
            shorting="allowed",
            liquidation_enabled=False,
        ),
    ).run()
    buy_tp_fills = [f for f in res_ds.fills if f.side == OrderSide.BUY and f.bar_idx >= 2]
    assert len(buy_tp_fills) == 1
    assert buy_tp_fills[0].bar_idx == 3

    # 2. Item 3 + Item 7: Delayed Index-basis stop arriving on sub-bar leg==1 must evaluate real sub-bar index!
    p0 = int(datetime(2025, 1, 1, 0, 0, tzinfo=UTC).timestamp()) * 1_000_000_000
    bars_perp = [
        _bar_dict(p0, p0 + 4 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(p0 + 4 * HOUR_NS, p0 + 8 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(p0 + 8 * HOUR_NS, p0 + 12 * HOUR_NS, 100, 101, 99, 100),
    ]
    sp_perp = _perp_spec(liquidation_enabled=False)
    md_perp = _build_md([sp_perp], [bars_perp])
    t2 = p0 + 8 * HOUR_NS
    # Sub-bar 0 [t2, t2+2h]: last stays calm (99.5..100.5), real index drops to 92.0 (triggers delayed Index stop @ 95!)
    sub_perp_idx = [
        (t2, t2 + 2 * HOUR_NS, 100.0, 100.5, 99.5, 100.0, 100.0, 100.0, 100.5, 99.5, 100.0, 100.0, 100.5, 92.0, 93.0),
    ]

    class DelayedIndexStop:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("BTCUSDT", "buy", 1.0)
            elif ctx.bar_index == 1:
                ctx.broker.stop_market("BTCUSDT", "sell", 1.0, trigger_price=95.0, reduce_only=True, trigger_basis=TriggerBasis.INDEX)

    res_idx = RustClockEngine(
        md_perp,
        DelayedIndexStop(),
        EngineConfig(
            initial_capital=10_000.0,
            currency="USDT",
            intrabar="magnifier",
            magnifier_timeframe="2h",
            liquidation_enabled=False,
            latency_ms=30 * 60 * 1000,  # 30m latency -> arrives at leg==1 of sub-bar 0!
        ),
        magnifier_bars=[sub_perp_idx],
    ).run()
    assert len(res_idx.fills) == 2
    assert res_idx.fills[1].side == OrderSide.SELL and res_idx.fills[1].bar_idx == 2

    # 3. Item 5: CN single-day 2-hour bars across 1.5h lunch break (open-to-open diff = 3.5h, true bar dur = 2h!)
    base_cn = int(datetime(2025, 1, 2, 1, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    cn_2h = [
        _bar_dict(base_cn, base_cn + 2 * HOUR_NS, 10.0, 10.3, 9.9, 10.2),
        _bar_dict(base_cn + int(3.5 * HOUR_NS), base_cn + int(5.5 * HOUR_NS), 10.2, 10.6, 10.1, 10.5),
    ]
    md_cn2h = _build_md([_cn_spec()], [cn_2h])

    class BuyCnOnce:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("000001.SZ", "buy", 1000.0)

    res_cn2h = RustClockEngine(
        md_cn2h,
        BuyCnOnce(),
        EngineConfig(initial_capital=100_000.0, currency="CNY", annualization=242),
    ).run()
    # 240m / 120m = 2 buckets/day -> 242 * 2 = 484 (NOT distorted by 3.5h lunch gap!)
    assert res_cn2h.stats["subdailyAnnualization"] == 242 * 2

    # 4. Item 7: Multi-symbol Magnifier delayed cancel on sym 1 due at t+30m MUST NOT fire during sym 0's sub-bar leg==1
    #    before sym 1's own sub-bar leg 0 [t, t+1h] runs!
    m0 = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1_000_000_000
    bars_a = [
        _bar_dict(m0, m0 + 2 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(m0 + 2 * HOUR_NS, m0 + 4 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(m0 + 4 * HOUR_NS, m0 + 6 * HOUR_NS, 100, 101, 99, 100),
    ]
    bars_b = [
        _bar_dict(m0, m0 + 2 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(m0 + 2 * HOUR_NS, m0 + 4 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(m0 + 4 * HOUR_NS, m0 + 6 * HOUR_NS, 100, 101, 95, 100),
    ]
    md_ab = _build_md([_us_spec("AAA"), _us_spec("BBB")], [bars_a, bars_b])
    t_b2 = m0 + 4 * HOUR_NS
    mag_ab = [
        [(t_b2, t_b2 + HOUR_NS, 100.0, 101.0, 99.0, 100.0, 1000.0)],
        # Sym B dips to 95.0 on leg 0 (open -> low), crossing passive buy limit @ 98.0 BEFORE the t+30m cancel!
        [(t_b2, t_b2 + HOUR_NS, 100.0, 101.0, 95.0, 100.0, 1000.0)],
    ]

    class MultiSymCancelRace:
        def __init__(self):
            self.oid = None

        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                self.oid = ctx.broker.limit("BBB", "buy", 10, price=98.0).order_id
            elif ctx.bar_index == 1 and self.oid is not None:
                ctx.broker.cancel(self.oid)

    res_race = RustClockEngine(
        md_ab,
        MultiSymCancelRace(),
        EngineConfig(
            initial_capital=100_000.0,
            intrabar="magnifier",
            magnifier_timeframe="1h",
            latency_ms=30 * 60 * 1000,  # cancel due at t_b2 + 30m (leg==1 of Sym B, AFTER Sym B leg 0!)
        ),
        magnifier_bars=mag_ab,
    ).run()
    assert len(res_race.fills) == 1
    assert res_race.fills[0].symbol == "BBB"

    # 5. Item 9: Cross-timezone benchmark (benchmark Day 0 closes at 07:00 UTC before US opens at 14:30 UTC)
    #    must still use Day -1 close as base (NOT Day 0's own close!) and convert Day -1 close with Day -1 FX!
    from datetime import date as _date

    cn_prev_ms = int(datetime(2025, 1, 1, 7, 0, tzinfo=UTC).timestamp()) * 1000
    cn_day0_ms = int(datetime(2025, 1, 2, 7, 0, tzinfo=UTC).timestamp()) * 1000
    cn_day1_ms = int(datetime(2025, 1, 3, 7, 0, tzinfo=UTC).timestamp()) * 1000
    us_open0_ms = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp()) * 1000
    us_close0_ms = int(datetime(2025, 1, 2, 21, 0, tzinfo=UTC).timestamp()) * 1000
    us_close1_ms = int(datetime(2025, 1, 3, 21, 0, tzinfo=UTC).timestamp()) * 1000

    class _CrossTzStore:
        def read_extra(self, freeze_id: str, kind: str):
            if kind == "benchmark":
                return {
                    "byInstrument": {
                        "CN:000300.SH": {
                            "instrument": {"symbol": "000300.SH", "currency": "CNY"},
                            "rows": [
                                {"knownAt": cn_prev_ms, "close": 100.0},
                                {"knownAt": cn_day0_ms, "close": 110.0},
                                {"knownAt": cn_day1_ms, "close": 121.0},
                            ],
                        }
                    }
                }
            if kind == "fx":
                return {
                    "byInstrument": {
                        "FX:CNY_USD": {
                            "rows": [
                                {"knownAt": cn_prev_ms, "close": 0.14},
                                # Midnight UTC FX update on Jan 2 (before US open, after Jan 1 CN close)
                                {"knownAt": cn_day0_ms, "close": 0.15},
                                {"knownAt": cn_day1_ms, "close": 0.15},
                            ]
                        }
                    }
                }
            return None

    ser_tz = align_symbol_benchmark_series(
        _CrossTzStore(),
        "fz-tz",
        "CN:000300.SH",
        np.array([us_close0_ms, us_close1_ms], dtype=np.int64),
        [_date(2025, 1, 2), _date(2025, 1, 3)],
        account_currency="USD",
        first_open_ms=us_open0_ms,
    )
    assert ser_tz is not None and len(ser_tz) == 3
    # Day -1: 100 CNY * 0.14 = 14.0 USD (NOT 110 CNY * 0.15!)
    assert math.isclose(float(ser_tz.iloc[0]), 14.0, rel_tol=1e-9)
    # Day 0: 110 CNY * 0.15 = 16.5 USD (true Day-0 return != 0%)
    assert math.isclose(float(ser_tz.iloc[1]), 16.5, rel_tol=1e-9)

    # 6. Item 12: Opening-gap bankruptcy on Short with liquidation_enabled=False bankrupts at phase1_open
    #    BEFORE a queued phase-1 order on another symbol can execute!
    bars_gap_s = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 250, 260, 240, 250),
    ]
    bars_other = [
        _bar_dict(d0, d0 + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + DAY_NS, d0 + DAY_NS + 6 * HOUR_NS, 100, 101, 99, 100),
        _bar_dict(d0 + 2 * DAY_NS, d0 + 2 * DAY_NS + 6 * HOUR_NS, 100, 101, 99, 100),
    ]
    md_gap = _build_md(
        [_us_spec("AAA", leverage=2.0, liquidation_enabled=False), _us_spec("BBB", leverage=2.0, liquidation_enabled=False)],
        [bars_gap_s, bars_other],
    )

    class ShortAndBuyNextOpen:
        def on_bars(self, ctx, _bars):
            if ctx.bar_index == 0:
                ctx.broker.market("AAA", "sell", 100.0)
            elif ctx.bar_index == 1:
                ctx.broker.market("BBB", "buy", 10.0)

    res_gap = RustClockEngine(
        md_gap,
        ShortAndBuyNextOpen(),
        EngineConfig(initial_capital=10_000.0, max_position=2.0, shorting="allowed", liquidation_enabled=False),
    ).run()
    assert res_gap.bankrupt is True and res_gap.bankrupt_bar == 2
    assert not any(f.symbol == "BBB" for f in res_gap.fills)
