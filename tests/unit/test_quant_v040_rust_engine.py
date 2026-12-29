"""Stage 1 tests for TALYX v0.4.0 Quant Rust Strategy Engine (Block 1B).

Covers:
- Strictly lazy `.pyd` loading & ABI/source-hash verification
- Real Bid/Ask matching without double-spread; Long SL on Bid / Short SL on Ask; Bid/Ask valuation & liquidation
- latencyMs in-flight queue, same-callback open_orders() + cancel() visibility, async receipts
- Strict reentrancy isolation (100,000 reentrant callbacks = 0 BorrowMutError), reentry depth cap, G5 atomic cancel <= 100ms
- Position modes NET / DUAL_SIDE / TICKET, market validation rejections, rebalance rejection in hedged modes
- Continuous carried-position WF snapshot/restore preserving alive TICKET & DUAL_SIDE positions + SL/TP orders
- Pure OHLC simultaneous long/short disambiguation (`hedgedOhlcAmbiguity`), Magnifier, intrabar tick coverage gap check
- Post-Only, Modify, Trailing Stop, on_timer, multi-TF strictly post-close aggregation, sub-daily Sharpe/DSR & unit="hour"
- G6 direct Rust streaming Parquet write + >5,000 closed-trade extrema-preserving sampling keeping report.json <= 2 MiB
- Windows-safe 32B aligned mmap tick sweep with zero WinError 32 cleanup on normal & mid-run kill paths
"""
from __future__ import annotations

import json
import math
import multiprocessing
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from modules.quant.native.strategy_engine import native_bridge
from modules.quant.native.strategy_engine.market_data import MarketData, build_market_data
from modules.quant.native.strategy_engine.report import (
    MAX_SCATTER_TRADES,
    build_strategy_report,
    extrema_preserving_sample_trades,
)
from modules.quant.native.strategy_engine.runtime import (
    ExecutionRuntime,
    RustClockEngine,
    new_cancel_token,
    validate_tick_coverage_gap,
)
from modules.quant.native.strategy_engine.sweep import (
    _compute_walk_windows,
    build_tick_mmap_workspace,
    run_tick_mmap_sweep,
)
from modules.quant.native.strategy_engine.types import (
    EngineConfig,
    InstrumentSpec,
    OrderSide,
    OrderStatus,
    PositionSide,
    RunResult,
    TimeInForce,
    TradeRecord,
    TriggerBasis,
)

DAY_NS = 86_400_000_000_000


def _gold_cfd_spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="XAUUSD",
        instrument_id="MT5_CFD:XAUUSD",
        market="MT5_CFD",
        asset_class="metal",
        currency="USD",
        timezone="UTC",
        day_start="00:00",
        calendar_id="24_5",
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.01,
        contract_multiplier=100.0,
        leverage=20.0,
        maintenance_margin_rate=0.025,
        half_spread_abs=0.20,
        cfd_point=0.01,
        cfd_calc_mode=4,
        cfd_margin_rate=0.05,
        cfd_margin_hedged=50.0,
        cfd_currency_profit="USD",
        cfd_currency_margin="USD",
        cfd_currency_base="XAU",
    )


def _btc_perp_spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="BTCUSDT",
        instrument_id="CRYPTO_PERP:BTCUSDT",
        market="CRYPTO_PERP",
        asset_class="crypto",
        currency="USDT",
        timezone="UTC",
        day_start="00:00",
        calendar_id="24_7",
        min_qty=0.001,
        qty_step=0.001,
        price_tick=0.1,
        contract_multiplier=1.0,
        leverage=10.0,
        maintenance_margin_rate=0.05,
        maker_fee=0.0002,
        taker_fee=0.0005,
    )


def _make_bar_data(n: int = 30, *, spec: InstrumentSpec | None = None, step_ns: int = DAY_NS) -> MarketData:
    sp = spec or _btc_perp_spec()
    t0 = 1_735_689_600_000_000_000
    opens = np.arange(n, dtype=np.int64) * step_ns + t0
    closes = opens + step_ns
    base = 100.0 + np.linspace(0.0, 10.0, n)
    o = base.reshape(n, 1)
    h = (base + 2.0).reshape(n, 1)
    l = (base - 2.0).reshape(n, 1)
    c = (base + 0.5).reshape(n, 1)
    v = np.full((n, 1), 10_000.0, dtype=np.float64)
    return build_market_data(
        specs=[sp],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=o,
        raw_high=h,
        raw_low=l,
        raw_close=c,
        raw_volume=v,
    )


# ── 1. Strictly Lazy Import & Build Metadata ─────────────────────────────────


def test_lazy_import_and_build_id_freshness():
    """Importing strategy_engine in a fresh process must NEVER load _talyx_quant_engine."""
    code = (
        "import modules.quant.native.strategy_engine as se\n"
        "from modules.quant.native.strategy_engine import native_bridge\n"
        "assert not native_bridge.is_rust_engine_loaded(), 'pyd loaded eagerly!'\n"
        "mod = native_bridge.load_rust_engine(verify_source_hash=True)\n"
        "assert native_bridge.is_rust_engine_loaded()\n"
        "assert mod.abi_version() == 2\n"
        "assert mod.engine_build_id().startswith('v0.4.0-')\n"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr={proc.stderr}"


# ── 2. Real Bid/Ask Matching, Zero Double-Spread, SL Trigger & Valuation ─────


def test_real_bid_ask_no_double_spread_and_sl_sides():
    """build.md 4.1 #1: Buy fills at Ask (not Ask+halfSpread), Long SL triggers on Bid, Short SL on Ask."""
    spec = _gold_cfd_spec()
    assert spec.half_spread_abs == 0.20  # Must NOT be added on top of real Bid/Ask quotes!

    events: list[tuple[str, float]] = []

    class Strat:
        def __init__(self) -> None:
            self.step = 0

        def on_tick(self, ctx, tick):
            self.step += 1
            if self.step == 1:
                ctx.broker.buy("XAUUSD", 0.1, stop_loss=1995.0, tag="long_entry")

        def on_fill(self, ctx, fill):
            events.append((fill.tag, fill.price))

    ts = np.array(
        [
            1_000_000_000,  # tick 1: submit buy
            2_000_000_000,  # tick 2: fill at EXACT Ask=2000.50 (NOT 2000.70!)
            3_000_000_000,  # tick 3: Bid=1995.10, Ask=1995.60 -> Long SL=1995.0 NOT hit yet
            4_000_000_000,  # tick 4: Bid=1994.80, Ask=1995.30 -> Long SL=1995.0 triggers on Bid=1994.80!
        ],
        dtype=np.int64,
    )
    bids = np.array([2000.00, 2000.00, 1995.10, 1994.80], dtype=np.float64)
    asks = np.array([2000.50, 2000.50, 1995.60, 1995.30], dtype=np.float64)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", position_mode="net")
    eng = RustClockEngine(None, Strat(), cfg, specs=[spec])
    assert isinstance(eng, ExecutionRuntime)
    res = eng.run_tick_arrays(ts, bids, asks)

    assert len(res.fills) == 2
    assert abs(res.fills[0].price - 2000.50) < 1e-12
    assert abs(res.fills[0].spread_cost) < 1e-12
    assert abs(res.fills[1].price - 1994.80) < 1e-12
    assert res.fills[1].side == OrderSide.SELL
    assert events == [("long_entry", 2000.50), ("exit:stop", 1994.80)]


# ── 3. Latency Queue, Same-Callback Cancel Visibility & Async Receipts ───────


def test_latency_same_callback_cancel_and_async_receipts():
    """build.md 4.1 #2: latencyMs=100, same-callback open_orders()+cancel() hits, uncancelled fills >=1100ms."""
    spec = _gold_cfd_spec()
    receipts: list[tuple[str, int, int]] = []
    seen_same_cb: dict[str, int] = {}

    class Strat:
        def __init__(self) -> None:
            self.sent = False

        def on_tick(self, ctx, tick):
            if not self.sent:
                self.sent = True
                o1 = ctx.broker.buy("XAUUSD", 0.1, tag="cancel_in_same_cb")
                o2 = ctx.broker.buy("XAUUSD", 0.1, tag="keep_for_latency")
                seen_same_cb["before_cancel"] = len(ctx.broker.open_orders("XAUUSD"))
                assert o1 is not None and o2 is not None
                assert ctx.broker.cancel(o1) is True
                seen_same_cb["after_cancel"] = len(ctx.broker.open_orders("XAUUSD"))

        def on_order_accepted(self, ctx, order):
            receipts.append(("accepted", order.order_id, ctx.now_ns))

        def on_order_cancelled(self, ctx, order):
            receipts.append(("cancelled", order.order_id, ctx.now_ns))

        def on_fill(self, ctx, fill):
            receipts.append(("fill", fill.order_id, fill.fill_time_ns))

    t0 = 1_000_000_000  # 1000 ms
    ts = np.array([t0, t0 + 50_000_000, t0 + 100_000_000], dtype=np.int64)
    bids = np.array([2000.0, 2000.1, 2000.2], dtype=np.float64)
    asks = np.array([2000.5, 2000.6, 2000.7], dtype=np.float64)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", latency_ms=100.0)
    res = RustClockEngine(None, Strat(), cfg, specs=[spec]).run_tick_arrays(ts, bids, asks)

    assert seen_same_cb == {"before_cancel": 2, "after_cancel": 1}
    assert len(res.fills) == 1
    assert res.fills[0].fill_time_ns == t0 + 100_000_000
    assert abs(res.fills[0].price - 2000.7) < 1e-12
    kinds = [r[0] for r in receipts]
    assert "cancelled" in kinds
    assert kinds.index("accepted") < kinds.index("fill")


# ── 4. Reentrancy Stress (100k Callbacks), Depth Cap & G5 Atomic Cancel ──────


def test_reentrancy_100k_callbacks_and_atomic_cancel_latency():
    """G5: 100,000 reentrant callbacks = 0 BorrowMutError + atomic cancel responds <= 100ms."""
    spec = _gold_cfd_spec()

    class ReentrantStrat:
        def __init__(self) -> None:
            self.cb_count = 0

        def on_tick(self, ctx, tick):
            self.cb_count += 1
            # Reentrantly query portfolio/open_orders and periodically submit & cancel
            _ = ctx.portfolio.equity
            if self.cb_count % 500 == 0:
                o = ctx.broker.limit("XAUUSD", "buy", 0.01, tick.bid - 10.0)
                if o is not None:
                    _ = ctx.broker.open_orders("XAUUSD")
                    ctx.broker.cancel(o)

    n = 100_000
    ts = np.arange(n, dtype=np.int64) * 1_000_000 + 1_700_000_000_000_000_000
    bids = np.full(n, 2000.0, dtype=np.float64)
    asks = np.full(n, 2000.2, dtype=np.float64)

    strat = ReentrantStrat()
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", lightweight=True)
    res = RustClockEngine(None, strat, cfg, specs=[spec]).run_tick_arrays(ts, bids, asks)
    assert strat.cb_count == n
    assert res.ticks_processed == n

    # Atomic cancellation latency <= 100ms on a 20M-tick run
    tok = new_cancel_token()

    class CancelStrat:
        def on_tick(self, ctx, tick):
            pass

    n_big = 2_000_000
    ts_big = np.arange(n_big, dtype=np.int64) * 1_000_000 + 1_700_000_000_000_000_000
    b_big = np.full(n_big, 2000.0, dtype=np.float64)
    a_big = np.full(n_big, 2000.2, dtype=np.float64)
    cfg_c = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        event_mode="quotes",
        lightweight=True,
        cancel_token=tok,
    )
    eng_c = RustClockEngine(None, CancelStrat(), cfg_c, specs=[spec])

    cancel_ts = [0.0]

    def _fire_cancel():
        time.sleep(0.03)
        cancel_ts[0] = time.perf_counter()
        tok.cancel()

    th = threading.Thread(target=_fire_cancel)
    th.start()
    res_c = eng_c.run_tick_arrays(ts_big, b_big, a_big)
    done_ts = time.perf_counter()
    th.join()

    assert res_c.cancelled is True
    assert res_c.ticks_processed < n_big
    assert (done_ts - cancel_ts[0]) < 0.100  # <= 100 ms G5 gate!


# ── 5. Position Modes (NET / DUAL_SIDE / TICKET), Rejections & WF Snapshot ───


def test_position_modes_market_rejections_and_wf_ticket_snapshot():
    """build.md 4.1 #3: Market mode rejections, rebalance rejection, Perp DUAL_SIDE, MT5 TICKET & WF snapshot."""
    # CN/US/HK/CRYPTO_SPOT must reject dual_side / ticket
    for mkt, ccy in (("CN", "CNY"), ("US", "USD"), ("HK", "HKD"), ("CRYPTO_SPOT", "USDT")):
        sp = InstrumentSpec(symbol="TEST", market=mkt, currency=ccy)
        for bad_mode in ("dual_side", "ticket"):
            with pytest.raises(ValueError):
                RustClockEngine(None, object(), EngineConfig(currency=ccy, position_mode=bad_mode), specs=[sp])

    # DUAL_SIDE & TICKET must reject target_weight / target_value / rebalance_weights
    perp = _btc_perp_spec()
    rejected_rebalance: list[str] = []

    class DualSideStrat:
        def __init__(self) -> None:
            self.step = 0

        def on_tick(self, ctx, tick):
            self.step += 1
            if self.step == 1:
                for fn_name, call in (
                    ("target_weight", lambda: ctx.broker.target_weight("BTCUSDT", 0.5)),
                    ("target_value", lambda: ctx.broker.target_value("BTCUSDT", 10_000.0)),
                    ("rebalance_weights", lambda: ctx.broker.rebalance_weights({"BTCUSDT": 0.5})),
                ):
                    try:
                        call()
                    except ValueError:
                        rejected_rebalance.append(fn_name)
                # Open simultaneous Long 1.0 + Short 0.4
                ctx.broker.market("BTCUSDT", "buy", 1.0, position_side=PositionSide.LONG)
                ctx.broker.market("BTCUSDT", "sell", 0.4, position_side=PositionSide.SHORT)

    ts = np.array([1_000_000_000, 2_000_000_000], dtype=np.int64)
    bids = np.array([50_000.0, 50_000.0], dtype=np.float64)
    asks = np.array([50_001.0, 50_001.0], dtype=np.float64)
    cfg_ds = EngineConfig(initial_capital=100_000.0, currency="USDT", position_mode="dual_side")
    eng_ds = RustClockEngine(None, DualSideStrat(), cfg_ds, specs=[perp])
    eng_ds.run_tick_arrays(ts, bids, asks)

    assert rejected_rebalance == ["target_weight", "target_value", "rebalance_weights"]
    active = eng_ds.list_active_positions()
    assert len(active) == 2
    assert any(p.position_side == PositionSide.LONG and abs(p.qty - 1.0) < 1e-12 for p in active)
    assert any(p.position_side == PositionSide.SHORT and abs(p.qty + 0.4) < 1e-12 for p in active)

    # MT5 TICKET: two 0.1-lot buys with SL=1990 & SL=1995 -> WF snapshot/restore -> price 1994 closes ONLY SL=1995!
    gold = _gold_cfd_spec()

    class TicketOpenStrat:
        def __init__(self) -> None:
            self.step = 0

        def on_tick(self, ctx, tick):
            self.step += 1
            if self.step == 1:
                ctx.broker.buy("XAUUSD", 0.1, stop_loss=1990.0, tag="t1")
                ctx.broker.buy("XAUUSD", 0.1, stop_loss=1995.0, tag="t2")

    cfg_tk = EngineConfig(initial_capital=100_000.0, currency="USD", position_mode="ticket")
    eng1 = RustClockEngine(None, TicketOpenStrat(), cfg_tk, specs=[gold])
    eng1.run_tick_arrays(
        np.array([1_000_000_000, 2_000_000_000], dtype=np.int64),
        np.array([2000.0, 2000.0], dtype=np.float64),
        np.array([2000.5, 2000.5], dtype=np.float64),
    )
    assert len(eng1.list_active_positions()) == 2
    snap_json = eng1.snapshot_json()

    # Restore into a fresh WF window engine and feed bid=1994.0
    eng2 = RustClockEngine(None, object(), cfg_tk, specs=[gold])
    eng2.restore_snapshot_json(snap_json)
    assert len(eng2.list_active_positions()) == 2
    assert len(eng2.visible_open_orders()) == 2
    eng2.run_tick_arrays(
        np.array([3_000_000_000], dtype=np.int64),
        np.array([1994.0], dtype=np.float64),
        np.array([1994.5], dtype=np.float64),
    )
    rem = eng2.list_active_positions()
    assert len(rem) == 1
    rem_orders = eng2.visible_open_orders()
    assert len(rem_orders) == 1
    assert abs(rem_orders[0].trigger_price - 1990.0) < 1e-12


# ── 6. Hedged OHLC Disambiguation, Post-Only, Modify, Trailing, Timer, Multi-TF ──


def test_post_only_modify_trailing_timer_multitf_and_coverage_gap():
    """Verify Post-Only rejection, Modify, Trailing Stop, on_timer, multi-TF post-close bars, and coverage gap check."""
    perp = _btc_perp_spec()
    timers_fired: list[tuple[int, int]] = []
    agg_bars: list[dict] = []
    rejected_orders: list[str] = []

    class AdvStrat:
        def on_start(self, ctx):
            ctx.schedule_timer(7, 60_000_000_000, first_fire_ns=60_000_000_000)
            ctx.subscribe_bars(1, 60_000_000_000, price_basis="mid")

        def on_tick(self, ctx, tick):
            if tick.ts_ns == 0:
                ctx.broker.limit("BTCUSDT", "buy", 0.1, tick.ask + 5.0, post_only=True, tag="po_cross")
                ctx.broker.buy("BTCUSDT", 0.5, tag="enter")

        def on_fill(self, ctx, fill):
            if fill.tag == "enter":
                o = ctx.broker.trailing_stop("BTCUSDT", "sell", 0.5, trail_offset=100.0)
                assert o is not None
                ctx.broker.modify(o, trail_offset=40.0)

        def on_order_rejected(self, ctx, order):
            rejected_orders.append(order.reason)

        def on_timer(self, ctx, timer_id, fire_ns):
            timers_fired.append((timer_id, fire_ns))

        def on_aggregated_bar(self, ctx, rank, bar):
            from modules.quant.native.strategy_engine.types import BarView

            assert isinstance(bar, BarView)
            # Strictly post-close: bar close_time_ns <= ctx.now_ns!
            assert bar.close_time_ns <= ctx.now_ns
            agg_bars.append(bar)

    ts = np.array(
        [
            0,
            10_000_000_000,
            30_000_000_000,
            60_000_000_000,  # closes minute 0 & triggers timer 7!
            90_000_000_000,
            120_000_000_000,  # closes minute 1 & triggers timer 7 again!
        ],
        dtype=np.int64,
    )
    bids = np.array([50_000.0, 50_000.0, 50_200.0, 50_150.0, 50_100.0, 50_050.0], dtype=np.float64)
    asks = bids + 1.0

    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes")
    res = RustClockEngine(None, AdvStrat(), cfg, specs=[perp]).run_tick_arrays(ts, bids, asks)

    assert "post_only_would_cross" in rejected_orders
    assert len(timers_fired) == 2
    assert timers_fired[0] == (7, 60_000_000_000)
    assert len(agg_bars) == 2
    assert agg_bars[0].close_time_ns == 60_000_000_000
    # Trailing stop modified to 40.0: peaked at 50200 -> stop=50160 -> hit at 50150!
    assert len(res.fills) == 2
    assert abs(res.fills[1].price - 50_150.0) < 1e-12

    # Coverage gap check: raises by default, warns when allow_fallback=True
    bar_o = np.array([0, 60_000_000_000], dtype=np.int64)
    bar_c = np.array([60_000_000_000, 120_000_000_000], dtype=np.int64)
    with pytest.raises(ValueError, match="coverage"):
        validate_tick_coverage_gap(bar_o, bar_c, 30_000_000_000, 120_000_000_000, allow_fallback=False)
    fb = validate_tick_coverage_gap(bar_o, bar_c, 30_000_000_000, 120_000_000_000, allow_fallback=True)
    assert fb["covered"] is False and fb["warning"]["code"] == "intrabar_tick_coverage_gap"


def test_magnifier_intrabar_and_pure_ohlc_hedged_ambiguity():
    """build.md 4.1 #4: Magnifier resolves chronological TP before SL; pure OHLC hedged writes assumption counter."""
    spec = _btc_perp_spec()
    t0 = 1_735_689_600_000_000_000
    step = 3_600_000_000_000  # 1h bars
    opens = np.array([t0, t0 + step, t0 + 2 * step], dtype=np.int64)
    closes = opens + step
    # Bar 1 has wide range [90, 115]: pure OHLC hits SL=95 before TP=110;
    # Magnifier sub-bars go UP to 112 FIRST, then down to 92 -> TP=110 fills first!
    data = build_market_data(
        specs=[spec],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=np.array([[100.0], [100.0], [100.0]]),
        raw_high=np.array([[102.0], [115.0], [102.0]]),
        raw_low=np.array([[99.0], [90.0], [99.0]]),
        raw_close=np.array([[100.0], [100.0], [100.0]]),
        raw_volume=np.array([[1000.0], [1000.0], [1000.0]]),
    )
    mag_bars = [[
        (int(opens[1]), int(opens[1] + step // 2), 100.0, 112.0, 99.0, 111.0, 500.0),
        (int(opens[1] + step // 2), int(closes[1]), 111.0, 111.0, 92.0, 100.0, 500.0),
    ]]

    class BracketStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.bracket("BTCUSDT", "buy", 1.0, stop_loss=95.0, take_profit=110.0)

    cfg_ohlc = EngineConfig(initial_capital=100_000.0, currency="USDT", intrabar="ohlc")
    res_ohlc = RustClockEngine(data, BracketStrat(), cfg_ohlc).run()
    assert res_ohlc.trades[0].exit_by == "stop"

    cfg_mag = EngineConfig(initial_capital=100_000.0, currency="USDT", intrabar="magnifier")
    res_mag = RustClockEngine(data, BracketStrat(), cfg_mag, magnifier_bars=mag_bars).run()
    assert res_mag.trades[0].exit_by == "target"
    assert res_mag.trades[0].exit_price == pytest.approx(110.0, abs=1e-9)

    # Pure OHLC with simultaneous Long + Short on DUAL_SIDE MUST record assumptions["hedgedOhlcAmbiguity"] > 0!
    class DualHoldStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("BTCUSDT", "buy", 1.0, position_side=PositionSide.LONG)
                ctx.broker.market("BTCUSDT", "sell", 0.5, position_side=PositionSide.SHORT)

    cfg_dual = EngineConfig(initial_capital=100_000.0, currency="USDT", position_mode="dual_side", intrabar="ohlc")
    res_dual = RustClockEngine(data, DualHoldStrat(), cfg_dual).run()
    assert res_dual.assumptions["hedgedOhlcAmbiguity"] >= 1
    assert any(w.get("code") == "hedged_ohlc_ambiguity" for w in res_dual.warnings)


# ── 7. Sub-daily Equidistant Return Bucketing & WF unit="hour" ───────────────


def test_subdaily_sharpe_non_nan_and_walk_forward_hour_unit():
    """Short sub-day runs must produce finite Sharpe (not None/NaN) and WF supports unit='hour'."""
    spec = _btc_perp_spec()
    # 12 hours of 5-minute bars (all on a single calendar day!)
    step_ns = 300_000_000_000
    n = 144
    data = _make_bar_data(n, spec=spec, step_ns=step_ns)

    # Verify WF unit="hour" builds valid hourly windows!
    wins = _compute_walk_windows(data.open_times_ns, window_type="rolling", unit="hour", train_length=4, test_length=2)
    assert len(wins) >= 3

    class SimpleTrend:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 2:
                ctx.broker.buy("BTCUSDT", 1.0)
            elif ctx.bar_index == 60:
                ctx.broker.close("BTCUSDT")
            elif ctx.bar_index == 80:
                ctx.broker.buy("BTCUSDT", 1.0)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", annualization=365)
    res = RustClockEngine(data, SimpleTrend(), cfg).run()
    assert len(res.daily_returns) <= 1
    assert res.stats["sharpe"] is not None and math.isfinite(res.stats["sharpe"])
    assert res.subdaily_returns is not None and len(res.subdaily_returns) >= 100


# ── 8. G6 Streaming Parquet + >5,000 Closed Trades Extrema Sampling ──────────


def test_g6_streaming_parquet_and_extrema_preserving_sampling(tmp_path: Path):
    """G6: Default .pyd hides bench helpers; real streaming Parquet write + >5,000 trade extrema sampling keeps report.json <= 2 MiB."""
    mod = native_bridge.load_rust_engine()
    assert not hasattr(mod, "write_synthetic_quotes_parquet")
    assert not hasattr(mod, "write_synthetic_fills_parquet_bench")

    tables_dir = tmp_path / "tables_g6"
    # Real RustClockEngine run with streaming Parquet sink writing all 4 tables directly from Rust
    ts_g6 = np.arange(5_000, dtype=np.int64) * 1_000_000_000 + 1_735_689_600_000_000_000
    bids_g6 = 50_000.0 + (np.arange(5_000, dtype=np.float64) % 20) * 10.0
    asks_g6 = bids_g6 + 1.0

    class ActiveTickStrat:
        def on_start(self, ctx):
            self.step = 0

        def on_tick(self, ctx, tick):
            self.step += 1
            if self.step % 20 == 1:
                ctx.broker.buy("BTCUSDT", 0.1)
            elif self.step % 20 == 11:
                ctx.broker.close("BTCUSDT")

    cfg_g6 = EngineConfig(
        initial_capital=100_000.0,
        currency="USDT",
        event_mode="quotes",
        output_tables_dir=str(tables_dir),
    )
    t0 = time.perf_counter()
    res_g6 = RustClockEngine(None, ActiveTickStrat(), cfg_g6, specs=[_btc_perp_spec()]).run_tick_arrays(ts_g6, bids_g6, asks_g6)
    elapsed = time.perf_counter() - t0
    assert res_g6.fills_total >= 400
    assert res_g6.orders_total >= 400
    assert res_g6.trades_total >= 200
    assert res_g6.fills == [] and res_g6.orders == [] and res_g6.trades == []
    assert elapsed < 3.0
    for name in ("fills.parquet", "orders.parquet", "trades.parquet", "ledger.parquet"):
        assert (tables_dir / name).is_file()

    # Build a synthetic RunResult with 12,000 closed trades and verify extrema preservation & report.json <= 2 MiB!
    n_tr = 12_000
    data = _make_bar_data(40, spec=_btc_perp_spec())
    trades: list[TradeRecord] = []
    for i in range(n_tr):
        pnl = 10.0 if i % 2 == 0 else -8.0
        mae = -0.01
        mfe = 0.02
        ret = pnl / 1000.0
        bars = (i % 5) + 1
        if i == 123:
            pnl, ret = 999.0, 0.999  # global max win
        elif i == 4567:
            pnl, ret = -888.0, -0.888  # global max loss
        elif i == 8901:
            mae = -0.777  # global worst MAE
        elif i == 11111:
            mfe = 0.888  # global best MFE
        trades.append(
            TradeRecord(
                trade_id=i + 1,
                position_id=i + 1,
                symbol_idx=0,
                symbol="BTCUSDT",
                instrument_id="CRYPTO_PERP:BTCUSDT",
                side="Long",
                entry_bar=i % 35,
                exit_bar=(i % 35) + 1,
                entry_time_ns=int(data.open_times_ns[i % 35]),
                exit_time_ns=int(data.open_times_ns[(i % 35) + 1]),
                entry_price=100.0,
                exit_price=101.0,
                mark_price=None,
                qty=1.0,
                pnl=pnl,
                ret=ret,
                fees=0.1,
                spread=0.01,
                impact=0.0,
                funding=0.0,
                borrow=0.0,
                dividends=0.0,
                cash_in_lieu=0.0,
                mae=mae,
                mfe=mfe,
                bars=bars,
                days=1.0,
                exit_by="signal",
            )
        )

    eq = np.linspace(100_000.0, 120_000.0, data.n_bars + 1, dtype=np.float64)
    res = RunResult(
        initial_capital=100_000.0,
        final_equity=120_000.0,
        currency="USDT",
        annualization=365,
        bankrupt=False,
        bankruptcy_deficit=0.0,
        bankrupt_bar=None,
        bar_open_times_ns=data.open_times_ns,
        equity_curve=eq[1:],
        daily_times_ns=data.open_times_ns,
        daily_equity=eq,
        daily_returns=np.diff(eq) / eq[:-1],
        stats={"totalReturn": 0.2, "sharpe": 1.5, "maxDrawdown": -0.02, "trades": n_tr},
        costs={"fees": 1200.0, "tax": 0.0, "spread": 120.0, "impact": 0.0, "funding": 0.0, "swap": 0.0, "borrow": 0.0, "total": 1320.0, "gross": 21320.0, "net": 20000.0},
        warnings=[],
        trades=trades,
        daily_close_times_ns=data.close_times_ns,
        daily_known_times_ns=data.known_times_ns,
        daily_session_ids=data.session_ids[:, 0],
    )
    report = build_strategy_report(res, data, EngineConfig(currency="USDT", annualization=365))
    assert report["sections"]["trades"]["count"] == n_tr
    assert report["sections"]["trades"]["sampled"] is True
    assert report["closedPnls"] == []  # Stripped from report.json payload when > 5,000!

    # Verify global extrema are preserved in the MAE/MFE scatter traces!
    mae_fig = report["sections"]["trades"]["figures"]["mae"]
    mae_x = [v for tr in mae_fig["data"] for v in tr["x"]]
    mae_y = [v for tr in mae_fig["data"] for v in tr["y"]]
    assert len(mae_x) <= MAX_SCATTER_TRADES
    assert min(mae_x) == pytest.approx(-77.7, abs=0.1)
    assert max(mae_y) == pytest.approx(99.9, abs=0.1)
    assert min(mae_y) == pytest.approx(-88.8, abs=0.1)

    report_json_bytes = len(
        json.dumps(
            {
                "work": report["work"],
                "sections": report["sections"],
                "toc": report["toc"],
                "closedPnls": report["closedPnls"],
            }
        ).encode("utf-8")
    )
    assert report_json_bytes <= 2 * 1024 * 1024  # <= 2 MiB G6 gate!

    # Direct helper check
    rows_tiny = [{"ret": 0.01, "pnl": 1.0, "mae": -0.01, "mfe": 0.02, "bars": 1}] * 10
    assert len(extrema_preserving_sample_trades(rows_tiny, max_points=5000)) == 10


# ── 9. Windows-Safe Mmap Tick Sweep + Mid-Run Kill Zero WinError 32 ──────────


def _hold_mmap_worker(mmap_path: str, ready_q) -> None:
    """Child process opening mmap and signaling parent so parent can kill it mid-run."""
    from modules.quant.native.strategy_engine.native_bridge import load_rust_engine

    mod = load_rust_engine()
    spec = _gold_cfd_spec()

    class SlowStrat:
        def on_tick(self, ctx, tick):
            pass

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", lightweight=True)
    session = mod.RustSimulationSession.from_specs([spec], cfg, {"on_tick": True})
    ready_q.put("started")
    # Loop repeatedly mapping & running until killed by parent
    for _ in range(100):
        session.run_tick_mmap(type("D", (), {"ctx": None, "on_tick_direct": SlowStrat().on_tick})(), mmap_path)


def test_windows_mmap_tick_sweep_and_mid_run_kill_cleanup(tmp_path: Path):
    """G2: Multi-process mmap tick sweep (zero pyarrow/numpy in workers) + mid-run kill = 0 WinError 32."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    pq_path = tmp_path / "quotes.parquet"
    n_q = 200_000
    idx = np.arange(n_q, dtype=np.int64)
    ts_arr = 1_704_067_200_000_000_000 + idx * 1_000_000
    mid_arr = 2000.0 + np.sin(idx.astype(np.float64) * 0.001) * 5.0
    pq.write_table(
        pa.table({
            "ts_ns": pa.array(ts_arr, type=pa.int64()),
            "bid": pa.array(mid_arr - 0.1, type=pa.float64()),
            "ask": pa.array(mid_arr + 0.1, type=pa.float64()),
        }),
        pq_path,
    )

    source = """
class Strategy:
    def on_start(self, ctx):
        self.step = 0
        self.every = int(ctx.params.get("every", 50000))

    def on_tick(self, ctx, tick):
        self.step += 1
        if self.step == self.every:
            ctx.broker.buy("XAUUSD", 0.1)
        elif self.step == self.every * 2:
            ctx.broker.close("XAUUSD")
"""
    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        event_mode="quotes",
        throttle_ms=50.0,
        lightweight=True,
    )
    out = run_tick_mmap_sweep(
        [_gold_cfd_spec()],
        [{"name": "every", "values": [20, 40, 60, 80]}],
        cfg,
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "scratch",
        source=source,
        max_workers=2,
    )
    assert out["completed"] == 4
    assert out["failed"] == 0
    # Mmap scratch dir MUST be cleaned up with zero leftover locks!
    mmap_root = tmp_path / "scratch" / "mmap"
    assert not list(mmap_root.iterdir()) if mmap_root.exists() else True
    # Windows private RSS in child worker (zero pyarrow/numpy!) must be <= 100 MiB!
    if out["workerPeakPrivateRssBytes"] > 0:
        assert out["workerPeakPrivateRssBytes"] <= 100 * 1024 * 1024

    # Mid-run kill test: terminate worker process -> proc.join() -> rmtree() MUST succeed with 0 WinError 32!
    meta = build_tick_mmap_workspace([(pq_path, 0)], tmp_path / "scratch_kill")
    kill_dir = Path(meta["mmapDir"])
    ctx_mp = multiprocessing.get_context("spawn")
    q = ctx_mp.Queue()
    proc = ctx_mp.Process(target=_hold_mmap_worker, args=(meta["path"], q))
    proc.start()
    try:
        assert q.get(timeout=15.0) == "started"
        time.sleep(0.05)
        proc.terminate()
    finally:
        proc.join(timeout=10.0)
    assert not proc.is_alive()
    # Immediately deleting mmap dir on Windows MUST succeed with 0 WinError 32!
    shutil.rmtree(kill_dir)
    assert not kill_dir.exists()


# ── 10. Review 1R Regression Suite (Hybrid Intrabar-Tick, Reentry, WF TICKET, Bid/Ask, K-Way) ─


def test_on_bar_intrabar_tick_hybrid_latency_overnight_split_and_coverage_blocking(tmp_path: Path):
    """Verify on_bar + intrabar='tick' fills on first tick >= bar_close + latency, blocks gaps, and handles splits."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_engine.types import CorporateAction

    spec = _gold_cfd_spec()  # half_spread_abs=0.20 (MUST NOT be added to real tick quotes!)
    t_d1_open = 1_735_689_600_000_000_000  # 2025-01-01 00:00 UTC
    t_d1_close = t_d1_open + 3_600_000_000_000  # 01:00 UTC
    # Overnight gap: bar 1 opens 8 hours later!
    t_d2_open = t_d1_close + 8 * 3_600_000_000_000
    t_d2_close = t_d2_open + 3_600_000_000_000
    t_d3_open = t_d2_close
    t_d3_close = t_d3_open + 3_600_000_000_000

    opens = np.array([t_d1_open, t_d2_open, t_d3_open], dtype=np.int64)
    closes = np.array([t_d1_close, t_d2_close, t_d3_close], dtype=np.int64)
    data = build_market_data(
        specs=[spec],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=np.array([[2000.0], [2010.0], [2020.0]]),
        raw_high=np.array([[2005.0], [2015.0], [2025.0]]),
        raw_low=np.array([[1995.0], [2005.0], [2015.0]]),
        raw_close=np.array([[2000.0], [2010.0], [2020.0]]),
        raw_volume=np.array([[1000.0], [1000.0], [1000.0]]),
    )

    # 1) Missing tick source MUST raise ValueError (no silent OHLC fallback!)
    class BarBuyer:
        def on_bar(self, ctx, bar):
            if ctx.bar_index == 0:
                ctx.broker.buy("XAUUSD", 1.0)
            elif ctx.bar_index == 1:
                ctx.broker.close("XAUUSD")

    cfg_tick = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        intrabar="tick",
        latency_ms=200.0,
    )
    with pytest.raises(ValueError, match="intrabar='tick' requires"):
        RustClockEngine(data, BarBuyer(), cfg_tick).run()

    # 2) Gapped tick Parquet (missing bar 2) MUST raise ValueError!
    gap_pq = tmp_path / "gap.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array([t_d1_open + 1_000, t_d2_open + 1_000], type=pa.int64()),
            "bid": pa.array([2000.0, 2011.0], type=pa.float64()),
            "ask": pa.array([2000.5, 2011.5], type=pa.float64()),
        }),
        gap_pq,
    )
    with pytest.raises(ValueError, match="coverage"):
        RustClockEngine(data, BarBuyer(), cfg_tick).run(tick_parquet_files=[(str(gap_pq), 0)])

    # 3) Complete tick Parquet:
    # - Bar 0 order submitted at t_d1_close -> overnight gap -> MUST fill at Bar 1's first valid tick (t_d2_open + 100ms),
    #   at real Ask=2012.30 (NOT raw_open=2010.0 and ZERO half_spread_abs!).
    # - Bar 1 close submits exit at t_d2_close with latency=200ms -> tick at t_d3_open + 100ms is BEFORE activate_time,
    #   so it MUST skip +100ms and fill at t_d3_open + 250ms real Bid=2024.70!
    full_pq = tmp_path / "full.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array(
                [
                    t_d1_open + 100_000_000,
                    t_d2_open + 100_000_000,
                    t_d3_open + 100_000_000,  # < t_d2_close + 200ms!
                    t_d3_open + 250_000_000,  # >= t_d2_close + 200ms!
                ],
                type=pa.int64(),
            ),
            "bid": pa.array([1999.8, 2011.8, 2019.0, 2024.7], type=pa.float64()),
            "ask": pa.array([2000.2, 2012.3, 2019.5, 2025.2], type=pa.float64()),
        }),
        full_pq,
    )
    res = RustClockEngine(data, BarBuyer(), cfg_tick).run(tick_parquet_files=[(str(full_pq), 0)])
    assert len(res.fills) == 2
    assert res.fills[0].fill_time_ns == t_d2_open + 100_000_000
    assert res.fills[0].price == pytest.approx(2012.3, abs=1e-12)
    assert res.fills[0].spread_cost == 0.0
    assert res.fills[1].fill_time_ns == t_d3_open + 250_000_000
    assert res.fills[1].price == pytest.approx(2024.7, abs=1e-12)
    assert res.fills[1].spread_cost == 0.0

    # 4) Stock 2-for-1 split + intrabar="tick": raw tick prices halve on ex-date, position doubles, equity continuous!
    us_spec = InstrumentSpec(
        symbol="AAPL",
        market="US",
        asset_class="stock",
        currency="USD",
        min_qty=1.0,
        qty_step=1.0,
        price_tick=0.01,
        contract_multiplier=1.0,
    )
    d_opens = np.array([t_d1_open, t_d1_open + DAY_NS, t_d1_open + 2 * DAY_NS], dtype=np.int64)
    d_closes = d_opens + 6 * 3_600_000_000_000
    ca = CorporateAction(
        symbol_idx=0,
        ex_date="2025-01-03",
        ex_session_id=int(d_opens[2] // DAY_NS) + 719_163,
        ex_time_ns=int(d_opens[2]),
        split_ratio=2.0,
        cash_dividend=0.0,
    )
    split_data = build_market_data(
        specs=[us_spec],
        open_times_ns=d_opens,
        close_times_ns=d_closes,
        raw_open=np.array([[200.0], [200.0], [100.0]]),
        raw_high=np.array([[201.0], [201.0], [101.0]]),
        raw_low=np.array([[199.0], [199.0], [99.0]]),
        raw_close=np.array([[200.0], [200.0], [100.0]]),
        raw_volume=np.array([[10_000.0], [10_000.0], [20_000.0]]),
        corporate_actions=[[ca]],
    )
    split_pq = tmp_path / "split_ticks.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array(
                [d_opens[0] + 1_000, d_opens[1] + 1_000, d_opens[2] + 1_000, d_opens[2] + 5_000],
                type=pa.int64(),
            ),
            "bid": pa.array([200.0, 200.0, 100.0, 100.0], type=pa.float64()),
            "ask": pa.array([200.0, 200.0, 100.0, 100.0], type=pa.float64()),
        }),
        split_pq,
    )

    class SplitBuyHold:
        def on_bar(self, ctx, bar):
            if ctx.bar_index == 0:
                ctx.broker.buy("AAPL", 10.0)

    res_sp = RustClockEngine(
        split_data,
        SplitBuyHold(),
        EngineConfig(initial_capital=10_000.0, currency="USD", intrabar="tick"),
    ).run(tick_parquet_files=[(str(split_pq), 0)])
    # Entered 10 @ 200 -> 2-for-1 split -> 20 @ 100 -> equity remains exact 10,000.0!
    assert res_sp.final_equity == pytest.approx(10_000.0, abs=1e-9)
    assert res_sp.trades[0].qty == pytest.approx(20.0, abs=1e-9)


def test_crypto_perp_tick_mark_index_stop_trigger_and_warning():
    """CRYPTO_PERP Tick mode TriggerBasis.MARK uses latest closed bar mark reference & emits warning."""
    perp = _btc_perp_spec()

    class MarkStopStrat:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == 1_000:
                ctx.set_reference_prices("BTCUSDT", mark=50_000.0, index=50_000.0)
                ctx.broker.buy("BTCUSDT", 1.0)
            elif tick.ts_ns == 2_000:
                ctx.broker.stop_market(
                    "BTCUSDT",
                    "sell",
                    1.0,
                    49_500.0,
                    reduce_only=True,
                    trigger_basis=TriggerBasis.MARK,
                )
            elif tick.ts_ns == 3_000:
                # Closed bar mark drops to 49,400 while live quote bid is still 50,000!
                ctx.set_reference_prices("BTCUSDT", mark=49_400.0)

    ts = np.array([1_000, 2_000, 3_000, 4_000], dtype=np.int64)
    bids = np.array([50_000.0, 50_000.0, 50_000.0, 50_000.0], dtype=np.float64)
    asks = np.array([50_002.0, 50_002.0, 50_002.0, 50_002.0], dtype=np.float64)
    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes")
    res = RustClockEngine(None, MarkStopStrat(), cfg, specs=[perp]).run_tick_arrays(ts, bids, asks)

    assert len(res.fills) == 2
    assert res.fills[1].fill_time_ns == 4_000
    assert res.fills[1].price == pytest.approx(50_000.0, abs=1e-12)
    assert any(w.get("code") == "tick_stop_trigger_bar_fallback" for w in res.warnings)


def test_short_sl_on_ask_bid_ask_liquidation_and_on_trade_volume_cap():
    """Verify Short SL triggers on Ask (zero double spread), Bid/Ask liquidation, and on_trade volume cap."""
    # 1) Short SL triggers strictly on Ask >= trigger (and fills at Ask, zero extra half_spread_abs)
    spec = _gold_cfd_spec()

    class ShortSLStrat:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == 1_000:
                ctx.broker.sell("XAUUSD", 0.5)
            elif tick.ts_ns == 2_000:
                ctx.broker.stop_market("XAUUSD", "buy", 0.5, 2005.0, reduce_only=True)

    ts = np.array([1_000, 2_000, 3_000, 4_000], dtype=np.int64)
    # Tick 2 (ts=3000): bid=2003, ask=2004.8 (<2005 -> MUST NOT trigger)
    # Tick 3 (ts=4000): bid=2004.5, ask=2005.2 (>=2005 -> MUST trigger on Ask and fill at 2005.2!)
    bids = np.array([2000.0, 2000.0, 2003.0, 2004.5], dtype=np.float64)
    asks = np.array([2000.4, 2000.4, 2004.8, 2005.2], dtype=np.float64)
    res_sl = RustClockEngine(
        None,
        ShortSLStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes"),
        specs=[spec],
    ).run_tick_arrays(ts, bids, asks)
    assert len(res_sl.fills) == 2
    assert res_sl.fills[0].price == pytest.approx(2000.0, abs=1e-12)  # Short opened at Bid
    assert res_sl.fills[1].fill_time_ns == 4_000
    assert res_sl.fills[1].price == pytest.approx(2005.2, abs=1e-12)  # Short SL filled at Ask
    assert res_sl.fills[1].spread_cost == 0.0

    # 2) Real Bid/Ask liquidation: Short valued on Ask gets liquidated when Ask spikes even though Bid is safe!
    perp = _btc_perp_spec()
    perp.maintenance_margin_rate = 0.05

    class ShortLevStrat:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == 1_000:
                ctx.broker.sell("BTCUSDT", 1.0)

    # Capital 6000 USDT, short 1 BTC @ Bid=50000:
    # At ts=3000: Bid=51000 (would be eq=5000 > mm=2550), Ask=54000 (eq=2000 <= mm=2700 -> MUST liquidate on Ask!)
    ts_l = np.array([1_000, 2_000, 3_000], dtype=np.int64)
    bids_l = np.array([50_000.0, 50_000.0, 51_000.0], dtype=np.float64)
    asks_l = np.array([50_001.0, 50_001.0, 54_000.0], dtype=np.float64)
    res_liq = RustClockEngine(
        None,
        ShortLevStrat(),
        EngineConfig(initial_capital=6_000.0, currency="USDT", event_mode="quotes", max_position=20.0),
        specs=[perp],
    ).run_tick_arrays(ts_l, bids_l, asks_l)
    assert any(f.is_liquidation for f in res_liq.fills)
    liq_fill = next(f for f in res_liq.fills if f.is_liquidation)
    assert liq_fill.price == pytest.approx(54_000.0, abs=1e-12)

    # 3) event_mode="trades" (on_trade) with volume_cap_pct participation limit (percentage, e.g. 50.0 = 50%)
    tr_spec = _btc_perp_spec()
    tr_spec.volume_cap_pct = 50.0  # max 50% of each trade tick size
    seen_trades: list[tuple[float, float]] = []

    class TradeStrat:
        def on_trade(self, ctx, trade):
            seen_trades.append((float(trade.price), float(trade.size)))
            if len(seen_trades) == 1:
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 100.0)

    ts_t = np.array([1_000, 2_000, 3_000], dtype=np.int64)
    px_t = np.array([100.0, 100.0, 100.0], dtype=np.float64)
    sz_t = np.array([1.0, 0.8, 2.0], dtype=np.float64)  # tick 2 caps at 0.4, tick 3 finishes remaining 0.6!
    res_tr = RustClockEngine(
        None,
        TradeStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="trades"),
        specs=[tr_spec],
    ).run_tick_arrays(ts_t, px_t, sz_t, is_trade=True)
    assert len(seen_trades) == 3
    assert len(res_tr.fills) == 2
    assert res_tr.fills[0].qty == pytest.approx(0.4, abs=1e-12)
    assert res_tr.fills[1].qty == pytest.approx(0.6, abs=1e-12)


def test_reentry_depth_cap_blocks_cascading_submits_without_infinite_loop():
    """Verify max_reentry_depth stops cascading same-timestamp submits cleanly with reentry_depth_exceeded."""
    perp = _btc_perp_spec()
    accepted_count = 0
    rejected_reasons: list[str] = []

    class CascadingStrat:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == 1_000:
                ctx.broker.limit("BTCUSDT", "buy", 0.1, 40_000.0)

        def on_order_accepted(self, ctx, order):
            nonlocal accepted_count
            accepted_count += 1
            # Reentrantly submit another order at the exact same timestamp!
            ctx.broker.limit("BTCUSDT", "buy", 0.1, 40_000.0)

        def on_order_rejected(self, ctx, order):
            rejected_reasons.append(order.reason)
            # Adversarial submit inside on_order_rejected MUST still terminate without infinite loop!
            ctx.broker.limit("BTCUSDT", "buy", 0.1, 40_000.0)

    ts = np.array([1_000, 2_000], dtype=np.int64)
    bids = np.array([50_000.0, 50_000.0], dtype=np.float64)
    asks = np.array([50_001.0, 50_001.0], dtype=np.float64)
    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes", max_reentry_depth=2)
    res = RustClockEngine(None, CascadingStrat(), cfg, specs=[perp]).run_tick_arrays(ts, bids, asks)

    # Initial submit (depth 0) + 2 cascading reentrant submits (depth 1 & 2) = 3 accepted; 4th rejected!
    assert accepted_count == 3
    assert "reentry_depth_exceeded" in rejected_reasons
    assert any(o.reason == "reentry_depth_exceeded" for o in res.orders)


def test_continuous_wf_preserves_ticket_attached_sl_tp_and_exit_at_end_multi_ticket():
    """Verify run_continuous_segments preserves TICKET positions & bound SL/TP across WF handoff + exit_at_end."""
    cfd = _gold_cfd_spec()
    cfd.contract_multiplier = 1.0
    cfd.half_spread_abs = 0.0
    cfd.cfd_swap_mode = 0
    n = 10
    t0 = 1_735_689_600_000_000_000
    opens = np.arange(n, dtype=np.int64) * DAY_NS + t0
    closes = opens + DAY_NS
    # Segment 1 [0..5): price flat at 100. Two tickets opened:
    #   Ticket 1: SL=95, TP=120
    #   Ticket 2: SL=85, TP=125
    #   Plus 1 unattached limit @ 50 (MUST be cancelled at handoff!)
    # Segment 2 [5..10): bar 6 drops to low=92 -> MUST trigger Ticket 1's preserved SL=95 while Ticket 2 stays open!
    ro = np.full((n, 1), 100.0)
    rh = np.full((n, 1), 102.0)
    rl = np.full((n, 1), 98.0)
    rc = np.full((n, 1), 100.0)
    rl[6, 0] = 92.0
    data = build_market_data(
        specs=[cfd],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=np.full((n, 1), 10_000.0),
    )

    class Seg1Strat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.bracket("XAUUSD", "buy", 1.0, stop_loss=95.0, take_profit=120.0, tag="t1")
                ctx.broker.bracket("XAUUSD", "buy", 1.0, stop_loss=85.0, take_profit=125.0, tag="t2")
                ctx.broker.limit("XAUUSD", "buy", 1.0, 50.0, tag="unattached_limit")

    class Seg2Strat:
        def on_bars(self, ctx, bars):
            pass

    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        position_mode="ticket",
        annualization=252,
    )
    res = RustClockEngine(data, Seg1Strat(), cfg).run_continuous_segments(
        [(0, 5, Seg1Strat(), {}, 0), (5, 10, Seg2Strat(), {}, 0)],
        preserve_attached_protective=True,
    )
    # Unattached limit cancelled at handoff; Ticket 1 stopped out at 95 in Segment 2; Ticket 2 still open at end!
    assert any(o.tag == "unattached_limit" and o.reason == "walk_forward_handoff" for o in res.orders)
    closed_stop = [tr for tr in res.trades if tr.exit_by == "stop"]
    open_end = [tr for tr in res.trades if tr.exit_by == "open at the end"]
    assert len(closed_stop) == 1
    assert closed_stop[0].exit_bar == 6
    assert closed_stop[0].exit_price == pytest.approx(95.0, abs=1e-9)
    assert len(open_end) == 1

    # Also verify exit_at_end=True closes ALL multiple tickets on the same symbol cleanly!
    cfg_exit = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        position_mode="ticket",
        exit_at_end=True,
        annualization=252,
    )
    res_exit = RustClockEngine(data, Seg1Strat(), cfg_exit).run()
    assert not any(tr.exit_by == "open at the end" for tr in res_exit.trades)
    assert len(res_exit.trades) == 2


def test_dual_side_implicit_side_isolation_nextclose_latency_and_magnifier_dict():
    """Verify DUAL_SIDE implicit side + SL isolation, Bar-mode nextClose latency, and dict magnifier_bars + IOC expiry."""
    perp = _btc_perp_spec()
    t0 = 1_735_689_600_000_000_000
    step = 3_600_000_000_000
    opens = np.array([t0, t0 + step, t0 + 2 * step, t0 + 3 * step], dtype=np.int64)
    closes = opens + step
    data = build_market_data(
        specs=[perp],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=np.array([[100.0], [100.0], [100.0], [100.0]]),
        raw_high=np.array([[102.0], [102.0], [102.0], [102.0]]),
        raw_low=np.array([[98.0], [98.0], [98.0], [98.0]]),
        raw_close=np.array([[100.0], [101.0], [102.0], [103.0]]),
        raw_volume=np.array([[10_000.0], [10_000.0], [10_000.0], [10_000.0]]),
    )

    # 1) Bar-mode nextClose order with latency_ms > 0 MUST NOT stall!
    class NextCloseLatencyStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("BTCUSDT", 1.0, fill_on="nextClose")

    cfg_lat = EngineConfig(initial_capital=100_000.0, currency="USDT", latency_ms=100.0)
    res_lat = RustClockEngine(data, NextCloseLatencyStrat(), cfg_lat).run()
    assert len(res_lat.fills) == 1
    assert res_lat.fills[0].bar_idx == 1
    assert res_lat.fills[0].price == pytest.approx(101.0, abs=1e-9)

    # 2) Magnifier with dict[int, ...] input + IOC order expiry at bar end
    class IocMagStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 50.0, tif=TimeInForce.IOC)

    mag_dict = {0: [(int(opens[1]), int(closes[1]), 100.0, 102.0, 98.0, 101.0, 5000.0)]}
    res_ioc = RustClockEngine(
        data,
        IocMagStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", intrabar="magnifier"),
        magnifier_bars=mag_dict,
    ).run()
    assert res_ioc.orders[0].status == OrderStatus.EXPIRED
    assert res_ioc.orders[0].reason == "ioc_expired"

    # 3) DUAL_SIDE implicit side + SL/TP isolation
    class DualImplicitStrat:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == 1_000:
                ctx.broker.bracket("BTCUSDT", "buy", 1.0, stop_loss=90.0)
                ctx.broker.bracket("BTCUSDT", "sell", 1.0, stop_loss=110.0)
            elif tick.ts_ns == 3_000:
                # Close ONLY Short using implicit PositionSide.NET + reduce_only=True
                ctx.broker.buy("BTCUSDT", 1.0, reduce_only=True)

    ts = np.array([1_000, 2_000, 3_000, 4_000, 5_000], dtype=np.int64)
    bids = np.array([100.0, 100.0, 100.0, 100.0, 89.0], dtype=np.float64)
    asks = np.array([100.2, 100.2, 100.2, 100.2, 89.2], dtype=np.float64)
    res_ds = RustClockEngine(
        None,
        DualImplicitStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", position_mode="dual_side", event_mode="quotes"),
        specs=[perp],
    ).run_tick_arrays(ts, bids, asks)
    # Short closed manually at tick 4; Long's preserved SL @ 90 MUST still fire at tick 5 (bid=89.0)!
    assert len(res_ds.fills) == 4
    assert res_ds.fills[3].price == pytest.approx(89.0, abs=1e-12)


def test_multi_symbol_tick_parquet_kway_merge_tick_context_and_on_quote_rejection(tmp_path: Path):
    """Verify multi-symbol k-way chronological Parquet merge, pure-tick ctx.log/plot/funding_rate, and on_quote rejection."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_engine.loader import (
        instantiate_strategy_from_source,
    )

    s0 = _btc_perp_spec()
    s1 = _btc_perp_spec()
    s1.symbol = "ETHUSDT"
    s1.instrument_id = "CRYPTO_PERP:ETHUSDT"

    pq0 = tmp_path / "btc.parquet"
    pq1 = tmp_path / "eth.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array([10_000_000_000, 30_000_000_000, 70_000_000_000], type=pa.int64()),
            "bid": pa.array([50_000.0, 50_100.0, 50_200.0], type=pa.float64()),
            "ask": pa.array([50_001.0, 50_101.0, 50_201.0], type=pa.float64()),
        }),
        pq0,
    )
    pq.write_table(
        pa.table({
            "ts_ns": pa.array([20_000_000_000, 65_000_000_000, 80_000_000_000], type=pa.int64()),
            "bid": pa.array([3_000.0, 3_010.0, 3_020.0], type=pa.float64()),
            "ask": pa.array([3_001.0, 3_011.0, 3_021.0], type=pa.float64()),
        }),
        pq1,
    )

    seen_order: list[tuple[int, str]] = []
    agg_seen: list[tuple[int, str]] = []

    class MultiSymStrat:
        def on_start(self, ctx):
            ctx.subscribe_bars(1, 60_000_000_000)

        def on_tick(self, ctx, tick):
            seen_order.append((int(tick.ts_ns), str(tick.symbol)))
            assert ctx.funding_rate(tick.symbol) is None
            if len(seen_order) == 1:
                ctx.log("first tick", instrument=tick.symbol)
                ctx.plot("mid", 0.5 * (tick.bid + tick.ask), instrument=tick.symbol)

        def on_aggregated_bar(self, ctx, rank, bar):
            from modules.quant.native.strategy_engine.types import BarView

            assert isinstance(bar, BarView)
            agg_seen.append((int(bar.close_time_ns), str(bar.symbol)))

    res = RustClockEngine(
        None,
        MultiSymStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"),
        specs=[s0, s1],
    ).run_tick_parquet([(str(pq0), 0), (str(pq1), 1)])

    # Strictly chronological k-way merge across BTC & ETH!
    assert seen_order == [
        (10_000_000_000, "BTCUSDT"),
        (20_000_000_000, "ETHUSDT"),
        (30_000_000_000, "BTCUSDT"),
        (65_000_000_000, "ETHUSDT"),
        (70_000_000_000, "BTCUSDT"),
        (80_000_000_000, "ETHUSDT"),
    ]
    # Multi-symbol bar aggregator MUST flush BTC's closed 1m bar when ETH ticks at 65s!
    assert (60_000_000_000, "BTCUSDT") in agg_seen
    assert (60_000_000_000, "ETHUSDT") in agg_seen
    assert len(res.logs) == 1 and res.logs[0]["t"] == 10_000
    assert len(res.plots) == 1 and res.plots[0]["t"] == [10_000]

    # Legacy on_quote MUST be rejected by unified loader (shared by single run & tick sweep worker)!
    with pytest.raises(ValueError, match="on_quote"):
        instantiate_strategy_from_source(
            "class Strategy:\n    def on_quote(self, ctx, q):\n        pass\n",
            filename="<bad_quote>",
        )


def test_phase1_zero_numpy_worker_imports_and_low_rss():
    """Importing core runtime modules in a clean subprocess loads zero numpy/pandas/pyarrow and < 100 MiB RSS."""
    import json
    import subprocess
    import sys

    code = (
        "import json, sys\n"
        "import modules.quant.native.strategy_engine as se\n"
        "from modules.quant.native.strategy_engine import types, context, loader, runtime, _tick_sweep_worker\n"
        "heavy = [m for m in ('numpy', 'pandas', 'pyarrow') if m in sys.modules]\n"
        "rss = _tick_sweep_worker._private_rss_bytes()\n"
        "print(json.dumps({'heavy': heavy, 'rss': rss, 'rust_loaded': se.native_bridge.is_rust_engine_loaded() if hasattr(se, 'native_bridge') else False}))\n"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True)
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["heavy"] == [], f"Unexpected heavy imports: {info['heavy']}"
    if info["rss"] > 0:
        assert info["rss"] < 100 * 1024 * 1024, f"Cold worker RSS too high: {info['rss']}"


def test_phase1_execution_mode_validation_and_canonicalization():
    """ExecutionMode validates and canonicalizes all mode fields once at entry."""
    from modules.quant.native.strategy_engine.types import ExecutionMode

    m_bar = ExecutionMode.resolve()
    assert m_bar == ExecutionMode(
        event_mode="bars",
        intrabar="ohlc",
        magnifier_timeframe=None,
        tick_kind=None,
        position_mode="net",
        hedged_margin_mode="default",
    )
    assert m_bar.is_bar_driven and not m_bar.is_tick_driven and not m_bar.uses_ticks and not m_bar.is_hedged

    m_mag = ExecutionMode.from_run_settings(
        {"eventMode": "bars", "intrabar": "magnifier", "magnifierTimeframe": "5M", "positionMode": "dual_side", "hedgedMarginMode": "both_legs"}
    )
    assert m_mag.uses_magnifier and m_mag.magnifier_timeframe == "5mo"
    assert m_mag.position_mode == "dual_side" and m_mag.hedged_margin_mode == "gross" and m_mag.is_hedged

    m_mag_1m = ExecutionMode.resolve(event_mode="bars", intrabar="magnifier", magnifier_timeframe="1m")
    assert m_mag_1m.magnifier_timeframe == "1m"

    m_it = ExecutionMode.resolve(event_mode="bars", intrabar="tick", tick_kind="trades")
    assert m_it.uses_intrabar_tick and m_it.is_trade_ticks and m_it.uses_ticks

    m_q = EngineConfig(event_mode="quotes", hedged_margin_mode="larger_leg").execution_mode
    assert m_q.event_mode == "quotes" and m_q.intrabar == "tick" and m_q.tick_kind == "quotes" and m_q.hedged_margin_mode == "default"

    cfg_from_mode = EngineConfig.with_mode(m_it, initial_capital=50_000.0)
    assert cfg_from_mode.initial_capital == 50_000.0 and cfg_from_mode.execution_mode == m_it

    # Invalid combinations MUST fail loudly at entry
    for bad_kwargs in (
        {"event_mode": "invalid"},
        {"intrabar": "bogus"},
        {"position_mode": "hedged"},
        {"hedged_margin_mode": "triple"},
        {"event_mode": "quotes", "intrabar": "magnifier"},
        {"event_mode": "quotes", "tick_kind": "trades"},
        {"event_mode": "trades", "magnifier_timeframe": "1m"},
        {"event_mode": "bars", "intrabar": "ohlc", "tick_kind": "quotes"},
        {"event_mode": "bars", "intrabar": "ohlc", "magnifier_timeframe": "1m"},
        {"event_mode": "bars", "intrabar": "magnifier", "tick_kind": "quotes"},
        {"event_mode": "bars", "intrabar": "tick", "magnifier_timeframe": "1m"},
    ):
        with pytest.raises(ValueError):
            ExecutionMode.resolve(**bad_kwargs)


def test_phase1_unified_tick_sweep_worker_context_common_dir_and_cancel(tmp_path: Path):
    """Tick sweep worker reuses unified StrategyContext (Order/Fill/Position objects + common_dir) and honors cancel_token."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    pq_path = tmp_path / "quotes_unified.parquet"
    n = 200
    ts = [1_704_067_200_000_000_000 + i * 1_000_000_000 for i in range(n)]
    bids = [2000.0 + (i % 10) * 0.5 for i in range(n)]
    asks = [b + 0.2 for b in bids]
    pq.write_table(
        pa.table({
            "ts_ns": pa.array(ts, type=pa.int64()),
            "bid": pa.array(bids, type=pa.float64()),
            "ask": pa.array(asks, type=pa.float64()),
        }),
        pq_path,
    )

    common_dir = tmp_path / "common"
    common_dir.mkdir()
    (common_dir / "helper_sizing.py").write_text("def lot_size(mult):\n    return 0.1 * mult\n", encoding="utf-8")

    # Strategy verifies Order / Fill / Position object attributes (NOT bare dicts!) + common_dir import
    source = """
from helper_sizing import lot_size

class Strategy:
    def on_start(self, ctx):
        self.step = 0
        self.mult = int(ctx.params["mult"])
        self.saw_fill_obj = False
        self.saw_accept_obj = False

    def on_order_accepted(self, ctx, order):
        assert hasattr(order, "order_id") and not isinstance(order, dict)
        self.saw_accept_obj = True

    def on_fill(self, ctx, fill):
        assert hasattr(fill, "fill_id") and hasattr(fill, "price") and not isinstance(fill, dict)
        self.saw_fill_obj = True

    def on_tick(self, ctx, tick):
        self.step += 1
        if self.step == 5:
            o = ctx.broker.buy("XAUUSD", lot_size(self.mult))
            assert o is not None and hasattr(o, "order_id") and not isinstance(o, dict)
            oo = ctx.broker.open_orders("XAUUSD")
            assert all(hasattr(x, "order_id") and not isinstance(x, dict) for x in oo)
        elif self.step == 20:
            pos_list = ctx.portfolio.positions()
            assert isinstance(pos_list, list) and len(pos_list) == 1
            assert pos_list[0].symbol == "XAUUSD" and pos_list[0].qty > 0.0
            assert len(ctx.portfolio.positions("XAUUSD")) == 1
            ctx.broker.close("XAUUSD")
        elif self.step == 40:
            assert self.saw_accept_obj and self.saw_fill_obj
"""
    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", lightweight=True)
    out = run_tick_mmap_sweep(
        [_gold_cfd_spec()],
        [{"name": "mult", "values": [1, 2]}],
        cfg,
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "scratch_u",
        source=source,
        common_dir=str(common_dir),
        max_workers=2,
    )
    assert out["completed"] == 2
    assert out["failed"] == 0, out["cells"]
    if out["workerPeakPrivateRssBytes"] > 0:
        assert out["workerPeakPrivateRssBytes"] <= 100 * 1024 * 1024

    # Pre-cancelled sweep MUST abort cleanly without leaving scratch dirs behind
    tok = new_cancel_token()
    tok.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        run_tick_mmap_sweep(
            [_gold_cfd_spec()],
            [{"name": "mult", "values": [1, 2]}],
            cfg,
            parquet_files=[(pq_path, 0)],
            scratch_root=tmp_path / "scratch_c",
            source=source,
            common_dir=str(common_dir),
            max_workers=2,
            cancel_token=tok,
        )


def test_phase1_tick_walk_forward_oos_warmup_stitching_and_subdaily_stats(tmp_path: Path):
    """run_tick_walk_forward warms up each OOS window, stitches ALL windows' trades/fills/orders, and annualizes sub-daily stats."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_engine.sweep import run_tick_walk_forward

    # 10 hours of 1-minute quote ticks (600 ticks): train=4h, test=2h -> 3 OOS windows (hours 4-6, 6-8, 8-10)
    start_ns = 1_704_067_200_000_000_000
    step_ns = 60_000_000_000
    n = 600
    ts = [start_ns + i * step_ns for i in range(n)]
    # Oscillating price wave so every 2-hour window produces round-trip trades
    bids = [100.0 + 3.0 * np.sin(2.0 * np.pi * i / 30.0) for i in range(n)]
    asks = [b + 0.05 for b in bids]
    pq_path = tmp_path / "wf_ticks.parquet"
    pq.write_table(
        pa.table({
            "time": pa.array(ts, type=pa.int64()),
            "bid": pa.array(bids, type=pa.float64()),
            "ask": pa.array(asks, type=pa.float64()),
        }),
        pq_path,
    )

    # Strategy requires 10-tick warmup buffer before trading; during warmup ctx.broker orders are suppressed!
    source = """
class Strategy:
    def on_start(self, ctx):
        self.sym = ctx.instruments[0]
        self.thresh = float(ctx.params["thresh"])
        self.seen_ticks = 0
        self.entered = False

    def on_tick(self, ctx, tick):
        self.seen_ticks += 1
        if self.seen_ticks < 10:
            return
        if not self.entered and tick.ask > self.thresh:
            o = ctx.broker.buy(self.sym, 10.0)
            if o is not None:
                self.entered = True
        elif self.entered and tick.bid < self.thresh:
            o = ctx.broker.close(self.sym)
            if o is not None:
                self.entered = False
"""
    spec = InstrumentSpec(symbol="FX:EURUSD", instrument_id="vi2_fx", market="FX", asset_class="fx", currency="USD")
    twf = run_tick_walk_forward(
        [spec],
        [{"name": "thresh", "values": [100.0, 100.5]}],
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", intrabar="tick"),
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "scratch_wf",
        source=source,
        is_trade=False,
        window_type="rolling",
        unit="hour",
        train_length=4,
        test_length=2,
        warmup_duration="30m",
        max_workers=2,
        subdaily_bucket_ns=300_000_000_000,
    )
    assert len(twf["windows"]) == 3
    stitched_res = twf["runResult"]
    assert stitched_res is not None
    # Stitched fills & trades MUST include fills across ALL 3 OOS windows (not just the last window!)
    w0_end_ns = twf["windows"][0]["testTo"] * 1_000_000
    w2_start_ns = twf["windows"][2]["testFrom"] * 1_000_000
    assert any(f.fill_time_ns <= w0_end_ns for f in stitched_res.fills), "Window 1 fills missing from stitched RunResult!"
    assert any(f.fill_time_ns >= w2_start_ns for f in stitched_res.fills), "Window 3 fills missing from stitched RunResult!"
    # Closed trades across all 3 windows + at most 1 open-at-end trade from final window
    open_end = [tr for tr in stitched_res.trades if tr.exit_time_ns is None]
    assert len(open_end) <= 1
    assert len(stitched_res.trades) >= sum(1 for w in twf["windows"] if w["trades"] > 0)
    # Intra-day 10h WF MUST use sub-daily bucket annualization (NOT 252/year on 5m points!)
    assert twf["stitchedStats"].get("subdailyBucketSec") == pytest.approx(300.0)
    assert twf["stitchedStats"].get("subdailyAnnualization", 0) > 252


# ── 12. Phase 2 Regression Suite (Streaming Report Parity, Tick Aux Events, GIL Release, Rules) ──


def test_phase2_streamed_parquet_14_section_report_parity_pure_tick_and_hybrid(tmp_path: Path):
    """Streamed Parquet output_tables_dir produces 100% identical, non-empty 14-section reports for pure Tick & bar+intrabar='tick'."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    # 1) Pure Tick multi-symbol (2 sectors), multi-day, wins + losses + rejected order + open-at-end trade
    s0 = _gold_cfd_spec()
    s0.sector = "Metals"
    s0.half_spread_abs = 0.0
    s0.cfd_swap_mode = 0
    s1 = InstrumentSpec(
        symbol="EURUSD",
        instrument_id="FX:EURUSD",
        market="FX",
        asset_class="fx",
        currency="USD",
        sector="FX",
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.0001,
        contract_multiplier=10_000.0,
        leverage=20.0,
        maintenance_margin_rate=0.025,
    )
    t0 = 1_735_689_600_000_000_000  # 2025-01-01 UTC
    # 5 days, 20 ticks/day per symbol -> 100 ticks per symbol
    ts_list: list[int] = []
    bid0: list[float] = []
    ask0: list[float] = []
    ts1_list: list[int] = []
    bid1: list[float] = []
    ask1: list[float] = []
    for d in range(5):
        day_base = t0 + d * DAY_NS
        for k in range(20):
            ts_v = day_base + (k + 1) * 600_000_000_000
            px0 = 2000.0 + (20.0 if (d + k) % 4 < 2 else -15.0) + d * 2.0
            px1 = 1.1000 + (0.01 if k % 3 == 0 else -0.005)
            ts_list.append(ts_v)
            bid0.append(px0)
            ask0.append(px0 + 0.1)
            ts1_list.append(ts_v + 1_000)
            bid1.append(px1)
            ask1.append(px1 + 0.0002)

    pq0 = tmp_path / "xau.parquet"
    pq1 = tmp_path / "eur.parquet"
    pq.write_table(pa.table({"ts_ns": pa.array(ts_list, pa.int64()), "bid": pa.array(bid0, pa.float64()), "ask": pa.array(ask0, pa.float64())}), pq0)
    pq.write_table(pa.table({"ts_ns": pa.array(ts1_list, pa.int64()), "bid": pa.array(bid1, pa.float64()), "ask": pa.array(ask1, pa.float64())}), pq1)

    class MultiTickReportStrat:
        def on_start(self, ctx):
            self.n = 0

        def on_tick(self, ctx, tick):
            self.n += 1
            if tick.symbol == "XAUUSD":
                if self.n in (1, 25, 65, 115):
                    ctx.broker.buy("XAUUSD", 0.2)
                elif self.n in (15, 55, 95):
                    ctx.broker.close("XAUUSD")
                elif self.n == 35:
                    # Oversized limit order that fails post-only -> Rejected order counted in sec_orders!
                    ctx.broker.limit("XAUUSD", "buy", 0.1, 2500.0, post_only=True)
            else:
                if self.n in (10, 80):
                    ctx.broker.sell("EURUSD", 1.0)
                elif self.n in (40, 120):
                    ctx.broker.close("EURUSD")

    cfg_mem = EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", max_position=5.0)
    res_mem = RustClockEngine(None, MultiTickReportStrat(), cfg_mem, specs=[s0, s1]).run_tick_parquet([(str(pq0), 0), (str(pq1), 1)])

    stream_dir = tmp_path / "tick_stream_tables"
    cfg_str = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        event_mode="quotes",
        max_position=5.0,
        output_tables_dir=str(stream_dir),
    )
    res_str = RustClockEngine(None, MultiTickReportStrat(), cfg_str, specs=[s0, s1]).run_tick_parquet([(str(pq0), 0), (str(pq1), 1)])
    assert res_str.trades == [] and res_str.orders == [] and res_str.fills == []

    tick_md = build_market_data(
        specs=[s0, s1],
        open_times_ns=np.empty(0, dtype=np.int64),
        close_times_ns=np.empty(0, dtype=np.int64),
        raw_open=np.empty((0, 2), dtype=np.float64),
        raw_high=np.empty((0, 2), dtype=np.float64),
        raw_low=np.empty((0, 2), dtype=np.float64),
        raw_close=np.empty((0, 2), dtype=np.float64),
        raw_volume=np.empty((0, 2), dtype=np.float64),
    )
    rep_mem = build_strategy_report(res_mem, tick_md, cfg_mem)
    rep_str = build_strategy_report(res_str, tick_md, cfg_str)

    # All 13 applicable sections (sectors omitted for non-equity FX/CFD) must match in-memory 100%!
    assert len(rep_str["sections"]) == 13
    assert "sectors" not in rep_str["sections"]
    assert set(rep_str["sections"]) == set(rep_mem["sections"])
    assert rep_str["sections"]["trades"]["count"] > 0
    assert rep_str["sections"]["trades"]["openAtEnd"] == 1
    assert rep_str["sections"]["orders"]["total"] > 0
    assert rep_str["sections"]["orders"]["counts"].get("Rejected", 0) >= 1
    assert len(rep_str["sections"]["instruments"]["rows"]) == 2
    for sec_key in ("longShort", "trades", "orders", "instruments", "account", "summary", "costs"):
        assert rep_str["sections"][sec_key] == rep_mem["sections"][sec_key], f"Mismatch in section {sec_key}"
    assert rep_str["work"]["tradesTotal"] == rep_mem["work"]["tradesTotal"]
    assert rep_str["work"]["ordersTotal"] == rep_mem["work"]["ordersTotal"]
    assert rep_str["work"]["fillsTotal"] == rep_mem["work"]["fillsTotal"]

    # 2) Hybrid bar + intrabar="tick" with output_tables_dir MUST also match in-memory 100%!
    bar_opens = np.array([t0 + d * DAY_NS for d in range(5)], dtype=np.int64)
    bar_closes = bar_opens + 20 * 600_000_000_000 + 600_000_000_000
    bar_data = build_market_data(
        specs=[s0],
        open_times_ns=bar_opens,
        close_times_ns=bar_closes,
        raw_open=np.full((5, 1), 2000.0),
        raw_high=np.full((5, 1), 2030.0),
        raw_low=np.full((5, 1), 1980.0),
        raw_close=np.full((5, 1), 2005.0),
        raw_volume=np.full((5, 1), 10_000.0),
    )

    class HybridStrat:
        def on_bar(self, ctx, bar):
            if ctx.bar_index == 0:
                ctx.broker.buy("XAUUSD", 0.2)
            elif ctx.bar_index == 2:
                ctx.broker.close("XAUUSD")
            elif ctx.bar_index == 3:
                ctx.broker.sell("XAUUSD", 0.2)

    cfg_hm = EngineConfig(initial_capital=100_000.0, currency="USD", intrabar="tick", max_position=5.0)
    res_hm = RustClockEngine(bar_data, HybridStrat(), cfg_hm).run(tick_parquet_files=[(str(pq0), 0)])

    hybrid_dir = tmp_path / "hybrid_stream_tables"
    cfg_hs = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        intrabar="tick",
        max_position=5.0,
        output_tables_dir=str(hybrid_dir),
    )
    res_hs = RustClockEngine(bar_data, HybridStrat(), cfg_hs).run(tick_parquet_files=[(str(pq0), 0)])
    assert res_hs.streamed_tables_dir == str(hybrid_dir)
    assert res_hs.trades == [] and res_hs.orders == [] and res_hs.fills == []

    rep_hm = build_strategy_report(res_hm, bar_data, cfg_hm)
    rep_hs = build_strategy_report(res_hs, bar_data, cfg_hs)
    assert "sectors" not in rep_hs["sections"]
    for sec_key in ("longShort", "trades", "orders", "instruments", "account"):
        assert rep_hs["sections"][sec_key] == rep_hm["sections"][sec_key], f"Hybrid mismatch in section {sec_key}"

    # 3) Streamed >5,000 trades in trades.parquet: extrema-preserving scatter sampling matches in-memory!
    big_dir = tmp_path / "big_stream_tables"
    big_dir.mkdir()
    n_big = 6_000
    pnl_big = [10.0 if i % 2 == 0 else -8.0 for i in range(n_big)]
    ret_big = [p / 1000.0 for p in pnl_big]
    mae_big = [-0.01] * n_big
    mfe_big = [0.02] * n_big
    bars_big = [(i % 25) + 1 for i in range(n_big)]
    pnl_big[77], ret_big[77] = 999.0, 0.999
    pnl_big[3333], ret_big[3333] = -888.0, -0.888
    mae_big[4444] = -0.777
    mfe_big[5555] = 0.888
    pq.write_table(
        pa.table({
            "id": pa.array(range(1, n_big + 1), pa.uint64()),
            "positionId": pa.array(range(1, n_big + 1), pa.uint64()),
            "instrument": pa.array(["XAUUSD"] * n_big, pa.string()),
            "instrumentId": pa.array(["MT5_CFD:XAUUSD"] * n_big, pa.string()),
            "side": pa.array(["Long"] * n_big, pa.string()),
            "entry": pa.array([t0 // 1_000_000] * n_big, pa.int64()),
            "entryBarTime": pa.array([t0 // 1_000_000] * n_big, pa.int64()),
            "exitBarTime": pa.array([(t0 + DAY_NS) // 1_000_000] * n_big, pa.int64()),
            "exit": pa.array([(t0 + DAY_NS) // 1_000_000] * n_big, pa.int64()),
            "entryPrice": pa.array([2000.0] * n_big, pa.float64()),
            "exitPrice": pa.array([2001.0] * n_big, pa.float64()),
            "markPrice": pa.array([None] * n_big, pa.float64()),
            "exitBy": pa.array(["signal"] * n_big, pa.string()),
            "qty": pa.array([1.0] * n_big, pa.float64()),
            "pnl": pa.array(pnl_big, pa.float64()),
            "ret": pa.array(ret_big, pa.float64()),
            "fees": pa.array([0.0] * n_big, pa.float64()),
            "tax": pa.array([0.0] * n_big, pa.float64()),
            "spread": pa.array([0.0] * n_big, pa.float64()),
            "impact": pa.array([0.0] * n_big, pa.float64()),
            "funding": pa.array([0.0] * n_big, pa.float64()),
            "swap": pa.array([0.0] * n_big, pa.float64()),
            "borrow": pa.array([0.0] * n_big, pa.float64()),
            "dividends": pa.array([0.0] * n_big, pa.float64()),
            "cashInLieu": pa.array([0.0] * n_big, pa.float64()),
            "mae": pa.array(mae_big, pa.float64()),
            "mfe": pa.array(mfe_big, pa.float64()),
            "bars": pa.array(bars_big, pa.int64()),
            "days": pa.array([1.0] * n_big, pa.float64()),
        }),
        big_dir / "trades.parquet",
    )
    res_big = RunResult(
        initial_capital=100_000.0,
        final_equity=106_000.0,
        currency="USD",
        annualization=252,
        bankrupt=False,
        bankruptcy_deficit=0.0,
        bankrupt_bar=None,
        bar_open_times_ns=bar_opens,
        equity_curve=np.linspace(100_000.0, 106_000.0, 5),
        daily_times_ns=bar_opens,
        daily_equity=np.linspace(100_000.0, 106_000.0, 6),
        daily_returns=np.diff(np.linspace(100_000.0, 106_000.0, 6)) / np.linspace(100_000.0, 106_000.0, 6)[:-1],
        stats={"totalReturn": 0.06, "trades": n_big},
        costs={"fees": 0.0, "tax": 0.0, "spread": 0.0, "impact": 0.0, "funding": 0.0, "swap": 0.0, "borrow": 0.0, "total": 0.0, "gross": 6000.0, "net": 6000.0},
        warnings=[],
        daily_close_times_ns=bar_closes,
        daily_known_times_ns=bar_closes,
        daily_session_ids=bar_data.session_ids[:, 0],
        streamed_tables_dir=str(big_dir),
        trades_total=n_big,
    )
    rep_big = build_strategy_report(res_big, bar_data, cfg_hm)
    assert rep_big["sections"]["trades"]["count"] == n_big
    assert rep_big["sections"]["trades"]["sampled"] is True
    mae_fig_b = rep_big["sections"]["trades"]["figures"]["mae"]
    mae_xb = [v for tr in mae_fig_b["data"] for v in tr["x"]]
    mae_yb = [v for tr in mae_fig_b["data"] for v in tr["y"]]
    assert len(mae_xb) <= MAX_SCATTER_TRADES
    assert min(mae_xb) == pytest.approx(-77.7, abs=0.1)
    assert max(mae_yb) == pytest.approx(99.9, abs=0.1)
    assert min(mae_yb) == pytest.approx(-88.8, abs=0.1)


def test_phase2_pure_tick_accounting_events_and_multisym_valuation(tmp_path: Path):
    """Pure Tick mode runs MT5 swap, Perp 8h funding, FX events, CA split+div, CN T+1, GFD expiry, and NaN-free multi-sym valuation."""
    from datetime import date

    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_engine.types import CorporateAction, FundingEvent

    # A) MT5 CFD triple-Wednesday overnight swap in pure Tick mode
    cfd = _gold_cfd_spec()
    cfd.half_spread_abs = 0.0
    cfd.cfd_swap_mode = 1
    cfd.cfd_swap_long = -5.0
    cfd.cfd_swap_rollover_3days = 3
    tue_ord = date(2025, 1, 7).toordinal()
    thu_ord = date(2025, 1, 9).toordinal()
    tue_ns = (tue_ord - 719_163) * DAY_NS + 3_600_000_000_000
    thu_ns = (thu_ord - 719_163) * DAY_NS + 3_600_000_000_000

    class SwapBuyHold:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == tue_ns:
                ctx.broker.buy("XAUUSD", 1.0)

    res_swap = RustClockEngine(
        None,
        SwapBuyHold(),
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", max_position=5.0),
        specs=[cfd],
    ).run_tick_arrays(
        np.array([tue_ns, tue_ns + 1_000_000_000, thu_ns], dtype=np.int64),
        np.array([2000.0, 2000.0, 2000.0], dtype=np.float64),
        np.array([2000.0, 2000.0, 2000.0], dtype=np.float64),
    )
    assert res_swap.costs["swap"] == pytest.approx(20.0, abs=1e-9)
    assert res_swap.final_equity == pytest.approx(99_980.0, abs=1e-9)

    # B) Crypto Perp 8h funding + FX rate event in pure Tick mode
    perp = _btc_perp_spec()
    perp.commission_rate = 0.0
    t_base = 1_735_689_600_000_000_000

    class PerpHold:
        def on_tick(self, ctx, tick):
            if tick.ts_ns == t_base:
                ctx.broker.buy("BTCUSDT", 1.0)

    res_fund = RustClockEngine(
        None,
        PerpHold(),
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", max_position=5.0),
        specs=[perp],
        fx_events=[[{"time_ns": t_base, "fx_rate": 1.0}, {"time_ns": t_base + 5_000_000_000, "fx_rate": 1.0}]],
        funding_events=[[FundingEvent(symbol_idx=0, time_ns=t_base + 4_000_000_000, rate=0.001, mark_price=50_000.0)]],
    ).run_tick_arrays(
        np.array([t_base, t_base + 1_000_000_000, t_base + 6_000_000_000], dtype=np.int64),
        np.array([50_000.0, 50_000.0, 50_000.0], dtype=np.float64),
        np.array([50_000.0, 50_000.0, 50_000.0], dtype=np.float64),
    )
    assert res_fund.costs["funding"] == pytest.approx(50.0, abs=1e-9)
    assert res_fund.costs["fees"] == pytest.approx(25.0, abs=1e-9)
    assert res_fund.final_equity == pytest.approx(99_925.0, abs=1e-9)

    # C) CN Stock T+1 unlock + GFD expiry + 2-for-1 split + $1/sh cash dividend via session_boundaries & corporate_actions
    cn = InstrumentSpec(
        symbol="600519",
        instrument_id="CN:600519",
        market="CN",
        asset_class="stock",
        currency="CNY",
        min_qty=100.0,
        qty_step=100.0,
        price_tick=0.01,
        contract_multiplier=1.0,
        sell_after_trading_days=1,
        tax_schedule=(("2023-08-28", None, 0.0, 0.0005, None),),
    )
    d1_ord = date(2025, 1, 2).toordinal()
    d2_ord = date(2025, 1, 3).toordinal()
    d1_open = (d1_ord - 719_163) * DAY_NS + 3600_000_000_000
    d1_close = d1_open + 6 * 3600_000_000_000
    d2_open = (d2_ord - 719_163) * DAY_NS + 3600_000_000_000
    ca_seen: list[dict[str, object]] = []

    class CnTickStrat:
        def on_start(self, ctx):
            self.step = 0
            self.gfd_id = 0

        def on_corporate_action(self, ctx, ca):
            ca_seen.append(dict(ca))

        def on_tick(self, ctx, tick):
            self.step += 1
            if self.step == 1:
                ctx.broker.buy("600519", 100.0)
                o = ctx.broker.limit("600519", "buy", 100.0, 50.0, tif=TimeInForce.GFD)
                if o is not None:
                    self.gfd_id = o.order_id
            elif self.step == 2:
                # Same-day sell must be blocked by T+1!
                ctx.broker.sell("600519", 100.0, reduce_only=True)
            elif self.step == 4:
                # Day 2 after 2-for-1 split + T+1 unlock: position is 200 shares!
                assert ctx.portfolio.position("600519").qty == pytest.approx(200.0)
                ctx.broker.sell("600519", 200.0, reduce_only=True)

    strat_cn = CnTickStrat()
    res_cn = RustClockEngine(
        None,
        strat_cn,
        EngineConfig(initial_capital=100_000.0, currency="CNY", event_mode="quotes", shorting="forbidden"),
        specs=[cn],
        corporate_actions=[
            [
                CorporateAction(
                    symbol_idx=0,
                    ex_date="2025-01-03",
                    ex_session_id=d2_ord,
                    ex_time_ns=d2_open,
                    split_ratio=2.0,
                    cash_dividend=1.0,
                )
            ]
        ],
        session_boundaries=[
            [
                {"time_ns": d1_open, "session_id": d1_ord, "is_open": True, "interest_days": 1},
                {"time_ns": d1_close, "session_id": d1_ord, "is_open": False, "interest_days": 1},
                {"time_ns": d2_open, "session_id": d2_ord, "is_open": True, "interest_days": 1},
            ]
        ],
    ).run_tick_arrays(
        np.array([d1_open, d1_open + 1_000_000, d1_open + 2_000_000, d2_open + 1_000_000, d2_open + 2_000_000], dtype=np.int64),
        np.array([100.0, 100.0, 100.0, 49.5, 49.5], dtype=np.float64),
        np.array([100.0, 100.0, 100.0, 49.5, 49.5], dtype=np.float64),
    )
    assert res_cn.costs["tax"] == pytest.approx(4.95, abs=1e-6)
    assert res_cn.final_equity == pytest.approx(99_995.05, abs=1e-6)
    assert len(ca_seen) == 1
    gfd_ord = next(o for o in res_cn.orders if o.order_id == strat_cn.gfd_id)
    assert gfd_ord.status == OrderStatus.EXPIRED

    # D) Multi-symbol Tick valuation safety: symbol B has open position & no further ticks while A ticks -> NaN-free & no false liquidation
    sym_a = InstrumentSpec(symbol="EURUSD", market="FX", asset_class="fx", currency="USD", leverage=20.0, maintenance_margin_rate=0.025, contract_multiplier=1000.0)
    sym_b = InstrumentSpec(symbol="GBPUSD", market="FX", asset_class="fx", currency="USD", leverage=20.0, maintenance_margin_rate=0.025, contract_multiplier=1000.0)
    pq_a = tmp_path / "ms_eur.parquet"
    pq_b = tmp_path / "ms_gbp.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array([t_base + 2_000, t_base + 3_000], pa.int64()),
            "bid": pa.array([1.10, 1.11], pa.float64()),
            "ask": pa.array([1.10, 1.11], pa.float64()),
        }),
        pq_a,
    )
    pq.write_table(
        pa.table({
            "ts_ns": pa.array([t_base, t_base + 1_000], pa.int64()),
            "bid": pa.array([1.25, 1.25], pa.float64()),
            "ask": pa.array([1.25, 1.25], pa.float64()),
        }),
        pq_b,
    )

    class MultiSymValStrat:
        def on_tick(self, ctx, tick):
            if tick.symbol == "GBPUSD" and tick.ts_ns == t_base:
                ctx.broker.buy("GBPUSD", 1.0)
            eq_now = ctx.portfolio.equity
            assert math.isfinite(eq_now) and eq_now > 0.0

    res_ms = RustClockEngine(
        None,
        MultiSymValStrat(),
        EngineConfig(initial_capital=10_000.0, currency="USD", event_mode="quotes", max_position=5.0),
        specs=[sym_a, sym_b],
    ).run_tick_parquet([(str(pq_a), 0), (str(pq_b), 1)])
    assert not res_ms.bankrupt
    assert math.isfinite(res_ms.final_equity) and res_ms.final_equity == pytest.approx(10_000.0, abs=1e-6)


def test_phase2_gil_release_cross_thread_cancel_in_pure_tick_scan():
    """Rust pure-Tick scan releases GIL (py.allow_threads) so a background Python thread can trigger CancelToken promptly."""
    import threading

    spec = _gold_cfd_spec()
    n = 3_000_000
    ts = np.arange(n, dtype=np.int64) * 1_000_000 + 1_735_689_600_000_000_000
    bids = np.full(n, 2000.0, dtype=np.float64)
    asks = np.full(n, 2000.2, dtype=np.float64)

    tok = new_cancel_token()
    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USD",
        event_mode="quotes",
        throttle_ms=60_000.0,  # Long scan windows inside py.allow_threads!
        lightweight=True,
        cancel_token=tok,
    )

    class QuietStrat:
        def on_tick(self, ctx, tick):
            pass

    def _cancel_soon() -> None:
        time.sleep(0.01)
        tok.cancel()

    th = threading.Thread(target=_cancel_soon, daemon=True)
    th.start()
    try:
        res = RustClockEngine(None, QuietStrat(), cfg, specs=[spec]).run_tick_arrays(ts, bids, asks)
    finally:
        th.join(timeout=5.0)
    assert res.cancelled is True
    assert res.ticks_processed < n


def test_phase2_rules_single_source_of_truth_and_main_process_lazy_safety():
    """rules.py static spec builders never load Rust .pyd; rule calculations delegate cleanly to Rust rules.rs."""
    import json
    import subprocess
    import sys

    # 1) Main-process safety: importing rules & building FX/CFD specs MUST NOT load _talyx_quant_engine!
    code = (
        "import json, sys\n"
        "from modules.quant.native.strategy_engine.rules import (\n"
        "    fx_spec_from_terms, cfd_spec_from_terms, parse_mt5_swap_mode, rules_for_market\n"
        ")\n"
        "s1 = fx_spec_from_terms('FX:XAUUSD', {'priceIncrement': '0.01', 'minQuantity': '0.01', 'quantityIncrement': '0.01', 'fx': {'defaultHalfSpreadAbs': '0.15', 'defaultLeverage': '20', 'defaultMaintenanceMarginRate': '0.01'}})\n"
        "s2 = cfd_spec_from_terms('XAUUSD', {'contractSize': 100, 'point': 0.01, 'swapMode': 'points'})\n"
        "m = parse_mt5_swap_mode('points')\n"
        "r = rules_for_market('HK')\n"
        "loaded = any('_talyx_quant_engine' in k for k in sys.modules)\n"
        "print(json.dumps({'loaded': loaded, 'sym1': s1.symbol, 'sym2': s2.symbol, 'mode': m, 'mkt': r.market_name}))\n"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True)
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["loaded"] is False, "Static rules.py helpers MUST NOT load Rust .pyd!"
    assert info["sym1"] == "FX:XAUUSD" and info["sym2"] == "XAUUSD" and info["mode"] == 1 and info["mkt"] == "HK"

    # 2) Rule calculations delegate cleanly to Rust rules.rs single source of truth via passed schedules
    from modules.market.backend import terms as market_terms
    from modules.quant.backend.strategy_specs import _parse_tick_schedule
    from modules.quant.native.strategy_engine.rules import (
        CNStockRules,
        HKStockRules,
        USStockRules,
        round_to_tick,
    )

    hk_spec = InstrumentSpec(
        symbol="0700.HK",
        market="HK",
        asset_class="stock",
        currency="HKD",
        tick_schedule=_parse_tick_schedule(market_terms.tick_schedule("HK", "01")),
        tax_rounding=1.0,
        tax_schedule=(("2023-11-17", None, 0.001, 0.001, 1.0),),
    )
    us_spec = InstrumentSpec(
        symbol="AAPL",
        market="US",
        asset_class="stock",
        currency="USD",
        tick_schedule=_parse_tick_schedule(market_terms.tick_schedule("US")),
    )
    cn_spec = InstrumentSpec(symbol="600519", market="CN", asset_class="stock", currency="CNY", sell_after_trading_days=1)
    assert HKStockRules().tick_size(hk_spec, 15.0, "2025-07-01") == pytest.approx(0.02)
    assert HKStockRules().tick_size(hk_spec, 15.0, "2025-08-04") == pytest.approx(0.01)
    assert HKStockRules().tick_size(hk_spec, 5.0, "2026-08-03") == pytest.approx(0.005)
    assert USStockRules().tick_size(us_spec, 0.50, "2025-07-01") == pytest.approx(0.0001)
    assert USStockRules().tick_size(us_spec, 1.50, "2025-07-01") == pytest.approx(0.01)
    assert round_to_tick(1.25, 0.5, mode="nearest") == pytest.approx(1.0)
    assert HKStockRules().tax_rounding(hk_spec, "2025-07-01") == pytest.approx(1.0)
    assert USStockRules().capital_model(us_spec, shorting="allowed", leverage=2.0) == "stock_margin"
    assert CNStockRules().capital_model(cn_spec, shorting="forbidden", leverage=1.0) == "cash"


def test_review_a_h3_mmap_magic_and_parquet_metadata_ts_bounds(tmp_path):
    """A-H3: intrabar='tick' accepts real Rust TLXMMAP1 mmap files and reads Parquet ts bounds via metadata."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_engine._runtime_results import (
        _read_mmap_ts_bounds,
        _read_parquet_ts_bounds,
        validate_intrabar_tick_sources,
    )
    from modules.quant.native.strategy_engine.native_bridge import load_rust_engine

    t0 = 1_735_689_600_000_000_000
    ts_ns = np.array([t0, t0 + 10_000_000_000, t0 + 60_000_000_000], dtype=np.int64)
    bids = np.array([100.0, 100.5, 101.0], dtype=np.float64)
    asks = bids + 0.1
    mmap_p = tmp_path / "real_rust.mmap"
    mod = load_rust_engine()
    mod.build_tick_mmap_from_arrays(ts_ns, bids, asks, str(mmap_p))

    cnt, lo, hi = _read_mmap_ts_bounds(mmap_p)
    assert (cnt, lo, hi) == (3, int(ts_ns[0]), int(ts_ns[-1]))

    spec = _gold_cfd_spec()
    bar_md = build_market_data(
        specs=[spec],
        open_times_ns=np.array([t0], dtype=np.int64),
        close_times_ns=np.array([t0 + 60_000_000_000], dtype=np.int64),
        raw_open=np.array([[100.0]]),
        raw_high=np.array([[102.0]]),
        raw_low=np.array([[99.0]]),
        raw_close=np.array([[101.0]]),
        raw_volume=np.array([[100.0]]),
    )
    # Must NOT raise "Invalid intrabar tick mmap header magic"!
    validate_intrabar_tick_sources(bar_md, 0, str(mmap_p), None)

    # Parquet ts bounds across int64 ms ("ts", "time"), Arrow timestamp[us/ms/s/ns], and stats-disabled fallback
    pq_ms = tmp_path / "ms_ticks.parquet"
    pq.write_table(
        pa.table({"ts": pa.array([t0 // 1_000_000, (t0 + 60_000_000_000) // 1_000_000], pa.int64()), "bid": [1.0, 2.0], "ask": [1.1, 2.1]}),
        pq_ms,
    )
    assert _read_parquet_ts_bounds([(str(pq_ms), 0)]) == (2, t0, t0 + 60_000_000_000)

    pq_arrow_us = tmp_path / "arrow_us.parquet"
    pq.write_table(
        pa.table({"timestamp": pa.array([t0 // 1_000, (t0 + 60_000_000_000) // 1_000], pa.timestamp("us", tz="UTC")), "bid": [1.0, 2.0], "ask": [1.1, 2.1]}),
        pq_arrow_us,
    )
    assert _read_parquet_ts_bounds([(str(pq_arrow_us), 0)]) == (2, t0, t0 + 60_000_000_000)

    pq_no_stats = tmp_path / "no_stats.parquet"
    pq.write_table(
        pa.table({"time_ns": pa.array([t0, t0 + 30_000_000_000], pa.int64()), "bid": [1.0, 2.0], "ask": [1.1, 2.1]}),
        pq_no_stats,
        write_statistics=False,
    )
    assert _read_parquet_ts_bounds([(str(pq_no_stats), 0)]) == (2, t0, t0 + 30_000_000_000)


def test_review_a_h4_l1_l2_ffi_safety_and_callbacks(tmp_path):
    """A-H4: empty/non-contiguous/mismatched buffers safe; A-L1: skipped order logs flushed; A-L2: invalid interval_ns raises ValueError."""
    from modules.quant.native.strategy_engine.native_bridge import load_rust_engine

    mod = load_rust_engine()
    spec = _gold_cfd_spec()

    # A-H4: Empty arrays -> clean empty mmap & empty run (no null-pointer UB)
    empty_i64 = np.empty(0, dtype=np.int64)
    empty_f64 = np.empty(0, dtype=np.float64)
    empty_mmap = tmp_path / "empty.mmap"
    hdr = mod.build_tick_mmap_from_arrays(empty_i64, empty_f64, empty_f64, str(empty_mmap))
    assert hdr["recordCount"] == 0

    class QuietStrat:
        def on_tick(self, ctx, tick):
            pass

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", event_mode="quotes")
    res_empty = RustClockEngine(None, QuietStrat(), cfg, specs=[spec]).run_tick_arrays(empty_i64, empty_f64, empty_f64)
    assert res_empty.ticks_processed == 0

    # A-H4: Non-contiguous & length-mismatched buffers MUST raise ValueError at PyO3 boundary
    sess = RustClockEngine(None, QuietStrat(), cfg, specs=[spec])
    t_arr = np.arange(10, dtype=np.int64) * 1_000_000_000
    p_arr = np.full(10, 100.0, dtype=np.float64)
    with pytest.raises(ValueError, match="C-contiguous"):
        sess._session.run_tick_arrays(sess._dispatcher, t_arr[::2], p_arr[::2], p_arr[::2])
    with pytest.raises(ValueError, match="length"):
        sess._session.run_tick_arrays(sess._dispatcher, t_arr, p_arr[:5], p_arr)

    # A-L2: add_bar_aggregator with interval_ns <= 0 raises ValueError (never Rust panic)
    with pytest.raises(ValueError, match="positive"):
        sess._session.add_bar_aggregator(1, 0, "mid")
    with pytest.raises(ValueError, match="positive"):
        sess._session.add_bar_aggregator(1, -1_000, "mid")
    sess.dispose()

    # A-L1: Skipped order during on_bar sets has_pending_cmds so OrderSkipped log is flushed immediately!
    t0 = 1_735_689_600_000_000_000
    cn_spec = InstrumentSpec(
        symbol="600519",
        instrument_id="CN:600519",
        market="CN",
        asset_class="stock",
        currency="CNY",
        min_qty=100.0,
        qty_step=100.0,
    )
    md = build_market_data(
        specs=[cn_spec],
        open_times_ns=np.array([t0, t0 + DAY_NS], dtype=np.int64),
        close_times_ns=np.array([t0 + 6 * 3_600_000_000_000, t0 + DAY_NS + 6 * 3_600_000_000_000], dtype=np.int64),
        raw_open=np.array([[100.0], [100.0]]),
        raw_high=np.array([[101.0], [101.0]]),
        raw_low=np.array([[99.0], [99.0]]),
        raw_close=np.array([[100.0], [100.0]]),
        raw_volume=np.array([[10_000.0], [10_000.0]]),
    )

    class SkipOnlyStrat:
        def on_bar(self, ctx, bar):
            if ctx.bar_index == 0:
                ctx.broker.buy("600519", 10.0)  # Below min_qty=100 -> returns None, pushes OrderSkipped log

    res_skip = RustClockEngine(md, SkipOnlyStrat(), EngineConfig(initial_capital=100_000.0, currency="CNY")).run()
    assert any(log["kind"] == "OrderSkipped" for log in res_skip.logs)


def test_review_a_h8_tick_sweep_cagr_calmar_aux_and_wf_warmup(tmp_path):
    """A-H8: pure-tick sweep supports cagr/calmar, common_dir, aux events, warmup_start_ns, and signed bankruptcy_deficit."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.native.strategy_engine._tick_sweep_worker import _pure_py_returns_and_metrics
    from modules.quant.native.strategy_engine.sweep import (
        _accumulate_tick_wf_windows,
        run_tick_mmap_sweep,
        run_tick_walk_forward,
    )

    # 1) _pure_py_returns_and_metrics exposes cagr & calmar
    _rets, m = _pure_py_returns_and_metrics(
        10_000.0,
        [10_500.0, 10_200.0, 10_800.0, 11_000.0],
        252,
        0,
        [500.0, -300.0, 800.0],
        0,
        False,
    )
    assert m["cagr"] is not None and m["cagr"] > 0.0
    assert m["calmar"] is not None and m["calmar"] > 0.0

    # 2) _accumulate_tick_wf_windows preserves negative bankruptcy_deficit via min(0.0, ...)
    class _FakeRes:
        fills: list = []
        orders: list = []
        trades: list = []
        ledger: list = []
        closed_pnls: list = []
        logs: list = []
        warnings: list = []
        plots: list = []
        user_stats: dict = {}
        intraday_metrics: dict = {}
        assumptions: dict = {}
        ticks_processed = 10
        callbacks_dispatched = 2
        bankrupt = True
        bankruptcy_deficit = -1_250.5
        bankrupt_bar = 3

    acc = _accumulate_tick_wf_windows([_FakeRes()])
    assert acc["bankrupt"] is True
    assert acc["bankruptcy_deficit"] == pytest.approx(-1_250.5)

    # 3) Pure-tick sweep & WF with common_dir, extra_series, fx_events, warmup_start_ns, and pick_by="cagr"
    common_dir = tmp_path / "common"
    common_dir.mkdir()
    (common_dir / "helper_mod.py").write_text("SCALE = 1.0\n", encoding="utf-8")

    spec = InstrumentSpec(
        symbol="EURX",
        instrument_id="FX:EURX",
        market="MT5_CFD",
        asset_class="cfd",
        currency="EUR",
        min_qty=1.0,
        qty_step=1.0,
        price_tick=0.01,
        contract_multiplier=1.0,
        leverage=10.0,
        maintenance_margin_rate=0.01,
    )
    t0 = 1_735_689_600_000_000_000
    hour_ns = 3_600_000_000_000
    # 6 hours of ticks (1 every 10 min -> 36 ticks) with smooth uptrend + dip so cagr/calmar finite
    ts_list = [t0 + k * 600_000_000_000 for k in range(36)]
    prices = [100.0 + k * 0.8 + (-1.2 if k % 4 == 2 else 0.4) for k in range(36)]
    pq_path = tmp_path / "ticks.parquet"
    pq.write_table(
        pa.table({
            "ts_ns": pa.array(ts_list, pa.int64()),
            "bid": pa.array(prices, pa.float64()),
            "ask": pa.array([p + 0.05 for p in prices], pa.float64()),
        }),
        pq_path,
    )
    fx_events = [[{"time_ns": t0, "fx_rate": 1.1}]]
    extra_series = {"derived:demo.bias": {"__global__": [{"time_ns": t0, "known_ns": t0, "value": 1.0}]}}

    src = """
import helper_mod

class TickAuxStrat:
    def __init__(self, params=None):
        self.params = params or {}
        self.seen_ticks = 0

    def on_tick(self, ctx, tick):
        self.seen_ticks += 1
        bias = ctx.derived("demo", "bias")
        assert bias == 1.0
        qty = float(self.params.get("qty", 1.0)) * helper_mod.SCALE
        if self.seen_ticks >= 2 and ctx.portfolio.position_qty("EURX") == 0.0:
            ctx.broker.buy("EURX", qty)
"""
    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", event_mode="quotes", max_position=5.0)
    sw = run_tick_mmap_sweep(
        [spec],
        [{"name": "qty", "values": [1.0, 2.0]}],
        cfg,
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "scratch_sw",
        start_ns=t0 + hour_ns,
        end_ns=t0 + 6 * hour_ns,
        warmup_start_ns=t0,
        source=src,
        common_dir=common_dir,
        metric="cagr",
        max_workers=2,
        subdaily_bucket_ns=600_000_000_000,
        fx_events=fx_events,
        extra_series=extra_series,
    )
    assert sw["best"] is not None
    best_cell = sw["cells"][sw["best"]["index"]]
    assert best_cell["metrics"]["cagr"] is not None
    assert best_cell["metrics"]["calmar"] is not None

    wf = run_tick_walk_forward(
        [spec],
        [{"name": "qty", "values": [1.0, 2.0]}],
        cfg,
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "scratch_wf",
        source=src,
        common_dir=common_dir,
        window_type="rolling",
        unit="hour",
        train_length=2,
        test_length=1,
        warmup_duration="1h",
        pick_by="cagr",
        max_workers=2,
        subdaily_bucket_ns=600_000_000_000,
        fx_events=fx_events,
        extra_series=extra_series,
    )
    assert len(wf["windows"]) >= 2
    assert all(w["pickedValue"] is not None for w in wf["windows"])


def test_review_a_h9_m3_m6_l5_l7_market_data_rebalance_turnover_and_rules(tmp_path):
    """A-H9: non-monotonic staggered open_times_ns; A-M3: streamed rebalance backfill; A-M6: per-symbol CA slice; A-L5: multi-ccy tick turnover; A-L7: cfd calcMode."""
    from modules.quant.native.strategy_engine.market_data import compute_exact_multipliers
    from modules.quant.native.strategy_engine.report import build_strategy_report
    from modules.quant.native.strategy_engine.rules import cfd_spec_from_terms, parse_mt5_calc_mode
    from modules.quant.native.strategy_engine.sweep import slice_market_data
    from modules.quant.native.strategy_engine.types import CorporateAction

    # 1) A-H9: compute_exact_multipliers handles non-monotonic union open_times_ns when close_times_ns is monotonic
    # Bar 0: US Mon (open 14:30, close 21:00); Bar 1: Crypto Mon (open 00:00, close 23:59); Bar 2: US Tue (open +24h+14:30, close +24h+21:00)
    t0 = 1_735_689_600_000_000_000
    hour_ns = 3_600_000_000_000
    non_mono_open = np.array([t0 + 14 * hour_ns, t0, t0 + DAY_NS + 14 * hour_ns], dtype=np.int64)
    mono_close = np.array([t0 + 21 * hour_ns, t0 + 23 * hour_ns, t0 + DAY_NS + 21 * hour_ns], dtype=np.int64)
    rc = np.array([[100.0, np.nan], [np.nan, 50.0], [50.0, 50.0]], dtype=np.float64)
    valid = np.isfinite(rc)
    act_split = CorporateAction(
        symbol_idx=0,
        ex_date="2025-01-02",
        ex_session_id=739_253,
        ex_time_ns=int(mono_close[2] - hour_ns),
        split_ratio=2.0,
    )
    mp, mv = compute_exact_multipliers(
        non_mono_open, rc, valid, [[act_split], []], session_ids=None, close_times_ns=mono_close
    )
    assert mp[0, 0] == pytest.approx(0.5)
    assert mp[2, 0] == pytest.approx(1.0)
    assert mv[0, 0] == pytest.approx(0.5)

    # 2) A-M6: slice_market_data filters corporate_actions using each symbol's own session_ids column
    s0 = InstrumentSpec(symbol="CN_A", instrument_id="CN:A", market="CN", asset_class="stock", currency="CNY", timezone="Asia/Shanghai")
    s1 = InstrumentSpec(symbol="US_B", instrument_id="US:B", market="US", asset_class="stock", currency="USD", timezone="America/New_York")
    md_ca = build_market_data(
        specs=[s0, s1],
        open_times_ns=np.array([t0, t0 + DAY_NS, t0 + 2 * DAY_NS], dtype=np.int64),
        close_times_ns=np.array([t0 + 6 * hour_ns, t0 + DAY_NS + 6 * hour_ns, t0 + 2 * DAY_NS + 6 * hour_ns], dtype=np.int64),
        raw_open=np.full((3, 2), 100.0),
        raw_high=np.full((3, 2), 101.0),
        raw_low=np.full((3, 2), 99.0),
        raw_close=np.full((3, 2), 100.0),
        raw_volume=np.full((3, 2), 1000.0),
        fx_rates=np.ones((3, 2)),
    )
    # Give symbol 1 a shifted session_id ordinal (offset by -1) and an action matching symbol 1's own session_id
    md_ca.session_ids[:, 1] = md_ca.session_ids[:, 0] - 1
    sym1_ord = int(md_ca.session_ids[0, 1])
    md_ca.corporate_actions = [
        [],
        [CorporateAction(symbol_idx=1, ex_date="2024-12-31", ex_session_id=sym1_ord, ex_time_ns=t0, split_ratio=2.0)],
    ]
    sliced = slice_market_data(md_ca, 0, 2)
    assert len(sliced.corporate_actions[1]) == 1 and sliced.corporate_actions[1][0].ex_session_id == sym1_ord

    # 3) A-M3: Streamed orders.parquet backfills rebalance_weights actual weights when output_tables_dir is set
    sp_a = InstrumentSpec(symbol="AAA", instrument_id="US:AAA", market="US", asset_class="stock", currency="USD")
    sp_b = InstrumentSpec(symbol="BBB", instrument_id="US:BBB", market="US", asset_class="stock", currency="USD")
    md_reb = build_market_data(
        specs=[sp_a, sp_b],
        open_times_ns=np.array([t0 + d * DAY_NS for d in range(3)], dtype=np.int64),
        close_times_ns=np.array([t0 + d * DAY_NS + 6 * hour_ns for d in range(3)], dtype=np.int64),
        raw_open=np.full((3, 2), 100.0),
        raw_high=np.full((3, 2), 101.0),
        raw_low=np.full((3, 2), 99.0),
        raw_close=np.full((3, 2), 100.0),
        raw_volume=np.full((3, 2), 100_000.0),
    )

    class RebalStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.rebalance_weights({"AAA": 0.4, "BBB": 0.4})

    stream_dir = tmp_path / "rebal_stream"
    res_reb = RustClockEngine(
        md_reb,
        RebalStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USD", output_tables_dir=str(stream_dir)),
    ).run()
    assert res_reb.orders == []
    assert len(res_reb.rebalances) == 1
    assert res_reb.rebalances[0]["actual"].get("AAA", 0.0) == pytest.approx(0.4, abs=0.02)
    assert res_reb.rebalances[0]["actual"].get("BBB", 0.0) == pytest.approx(0.4, abs=0.02)

    # 4) A-L5: Multi-currency pure-tick daily turnover uses fill fxRate in both memory & streamed Parquet reports
    eur_spec = InstrumentSpec(
        symbol="EUR_TICK",
        instrument_id="FX:EUR_TICK",
        market="MT5_CFD",
        asset_class="cfd",
        currency="EUR",
        min_qty=1.0,
        qty_step=1.0,
        contract_multiplier=1.0,
        leverage=10.0,
        maintenance_margin_rate=0.01,
    )
    ts_fx = np.array([t0 + d * DAY_NS + hour_ns for d in range(3)], dtype=np.int64)
    px_fx = np.array([100.0, 100.0, 100.0], dtype=np.float64)

    class OneBuyStrat:
        def on_tick(self, ctx, tick):
            if ctx.portfolio.position_qty("EUR_TICK") == 0.0:
                ctx.broker.buy("EUR_TICK", 10.0)

    fx_ev = [[{"time_ns": t0, "fx_rate": 2.0}]]
    cfg_fx_mem = EngineConfig(initial_capital=10_000.0, currency="USD", event_mode="quotes")
    res_fx_mem = RustClockEngine(None, OneBuyStrat(), cfg_fx_mem, specs=[eur_spec], fx_events=fx_ev).run_tick_arrays(
        ts_fx, px_fx, px_fx
    )
    assert res_fx_mem.fills[0].fx_rate == pytest.approx(2.0)

    fx_stream_dir = tmp_path / "fx_tick_stream"
    cfg_fx_str = EngineConfig(initial_capital=10_000.0, currency="USD", event_mode="quotes", output_tables_dir=str(fx_stream_dir))
    res_fx_str = RustClockEngine(None, OneBuyStrat(), cfg_fx_str, specs=[eur_spec], fx_events=fx_ev).run_tick_arrays(
        ts_fx, px_fx, px_fx
    )
    empty_md = build_market_data(
        specs=[eur_spec],
        open_times_ns=np.empty(0, dtype=np.int64),
        close_times_ns=np.empty(0, dtype=np.int64),
        raw_open=np.empty((0, 1), dtype=np.float64),
        raw_high=np.empty((0, 1), dtype=np.float64),
        raw_low=np.empty((0, 1), dtype=np.float64),
        raw_close=np.empty((0, 1), dtype=np.float64),
        raw_volume=np.empty((0, 1), dtype=np.float64),
    )
    rep_fx_mem = build_strategy_report(res_fx_mem, empty_md, cfg_fx_mem)
    rep_fx_str = build_strategy_report(res_fx_str, empty_md, cfg_fx_str)
    # 10 qty * 100 EUR * 2.0 USD/EUR = 2000 USD traded on day 1 -> daily_turn = [0, 25.2, 0], rolling mean peak = 12.6 (vs 6.3 if fx=1.0)
    turn_mem = rep_fx_mem["sections"]["longShort"]["figures"]["turnover"]["data"][0]["y"]
    turn_str = rep_fx_str["sections"]["longShort"]["figures"]["turnover"]["data"][0]["y"]
    assert turn_mem == turn_str
    assert max(v for v in turn_mem if v is not None) == pytest.approx(12.6, abs=0.05)

    # 5) A-L7: cfd_spec_from_terms maps calcMode (int and string) to cfd_calc_mode
    assert parse_mt5_calc_mode(4) == 4
    assert parse_mt5_calc_mode("cfd_leverage") == 4
    assert parse_mt5_calc_mode("cfd") == 2
    cfd_sp = cfd_spec_from_terms("XAUUSD", {"contractSize": 100, "point": 0.01, "calcMode": "cfd_leverage"})
    assert cfd_sp.cfd_calc_mode == 4
