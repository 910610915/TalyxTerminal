"""Comprehensive behavioral regression suite for Quant v0.4.0 Wave 1 Block 1 remediations.

Covers:
- Q-01 (P0): Pure-tick Walk-Forward aux-event cursor isolation (no double-charging funding/swap/CA,
             no pre-window flat daily equity points, causal FX continuity, shared mmap cleanup)
- Q-04 (P0): Real `ask_size` preservation across Parquet / mmap / arrays and `on_aggregated_bar`
             real `BarView` contract with unified `spread` field
- Q-06 (P1):
  1. Crossing/marketable limit orders as taker (fee + slippage/impact) & passive `limit_through_ticks`
  2. Magnifier sub-bar partial-fill continuation & `Mark` / `Index` stop triggers
  3. Single Run vs lightweight (`Sweep`/`WF`) live `Order` handle parity without memory leak
  4. Bar WF warmup portfolio isolation (`[w_start, te_s)` never leaks future carried state)
  5. MT5 `cfd_margin_hedged` MQL5 semantics (contract-size & fixed-amount modes)
  6. `broker.limit(..., stop_loss=..., take_profit=...)` trigger-basis inheritance & `broker.oco` forwarding
  7. Tick sweep metrics parity + `risk_free_per_day`, sub-daily DSR scaling, non-Sharpe WF `efficiency`,
     bar WF `common_dir`, concurrent mmap workspace safety, and sub-daily stub/gap Sharpe accuracy
  8. O(1) `StreamingIndicatorEngine` accuracy & scaling (`Sma`, `Atr`, `Donchian`, `Bollinger`, `ZScore`)
"""
from __future__ import annotations

import math
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from modules.quant.native import metrics as M
from modules.quant.native.strategy_engine._runtime_results import compute_subdaily_stats
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.native_bridge import load_rust_engine
from modules.quant.native.strategy_engine.rules import cfd_spec_from_terms
from modules.quant.native.strategy_engine.runtime import RustClockEngine
from modules.quant.native.strategy_engine.sweep import (
    build_tick_mmap_workspace,
    cleanup_orphan_mmap_dirs,
    run_tick_mmap_sweep,
    run_tick_walk_forward,
    run_walk_forward,
)
from modules.quant.native.strategy_engine.types import (
    BarView,
    CorporateAction,
    EngineConfig,
    InstrumentSpec,
    OrderStatus,
    PositionSide,
    TriggerBasis,
)

DAY_NS = 86_400_000_000_000
HOUR_NS = 3_600_000_000_000
MIN_NS = 60_000_000_000


def _perp_spec(symbol: str = "BTCUSDT", **overrides) -> InstrumentSpec:
    base = dict(
        symbol=symbol,
        instrument_id=f"CRYPTO_PERP:{symbol}",
        market="CRYPTO_PERP",
        asset_class="crypto",
        currency="USDT",
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.1,
        contract_multiplier=1.0,
        leverage=10.0,
        maintenance_margin_rate=0.02,
        maker_fee=0.0,
        taker_fee=0.0,
    )
    base.update(overrides)
    return InstrumentSpec(**base)


def _write_quote_parquet(
    path: Path,
    ts_ns: np.ndarray,
    bid: np.ndarray,
    ask: np.ndarray,
    *,
    bid_size: np.ndarray | None = None,
    ask_size: np.ndarray | None = None,
    camel_case: bool = False,
) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq

    cols: dict[str, object] = {
        "ts_ns": pa.array(ts_ns, type=pa.int64()),
        "bid": pa.array(bid, type=pa.float64()),
        "ask": pa.array(ask, type=pa.float64()),
    }
    if bid_size is not None:
        cols["bidSize" if camel_case else "bid_size"] = pa.array(bid_size, type=pa.float64())
    if ask_size is not None:
        cols["askSize" if camel_case else "ask_size"] = pa.array(ask_size, type=pa.float64())
    pq.write_table(pa.table(cols), path)
    return path


# ── 1. Q-01: Pure-Tick Walk-Forward Aux-Event Isolation & Shared Mmap ─────────


def test_q01_tick_wf_carried_funding_swap_ca_and_training_equity_isolation(tmp_path: Path):
    """Q-01: Carried tick WF must never double-charge funding/CA/swap or inject pre-window flat daily points."""
    # Part A: 10-day Perp quote stream (train=4d, test=2d -> 3 rolling windows: [0,4)->[4,6), [2,6)->[6,8), [4,8)->[8,10))
    d0 = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000
    # 1 tick per 2 hours across 10 days (120 ticks)
    n_ticks = 120
    ts = np.array([d0 + i * 2 * HOUR_NS for i in range(n_ticks)], dtype=np.int64)
    # Gentle uptrend so training windows produce positive Sharpe and valid trades
    prices = 1000.0 + np.linspace(0.0, 200.0, n_ticks) + 5.0 * np.sin(np.arange(n_ticks) * 0.7)
    pq_path = _write_quote_parquet(tmp_path / "btc.parquet", ts, prices, prices)

    spec = _perp_spec("BTCUSDT", currency="USDT", leverage=10.0)
    # Causal FX: 1.0 before Day 6, 1.2 from Day 6 onwards
    fx_events = [
        [
            {"time_ns": d0, "fx_rate": 1.0},
            {"time_ns": d0 + 6 * DAY_NS, "fx_rate": 1.2},
        ]
    ]
    # Daily funding at 12:00 UTC on EVERY day 0..9 (rate=0.01, mark=1000.0 -> $10 * fx per day if holding 1.0 BTC)
    funding_events = [
        [
            {"time_ns": d0 + day * DAY_NS + 12 * HOUR_NS, "rate": 0.01, "mark_price": 1000.0}
            for day in range(10)
        ]
    ]
    # Explicit session open/close boundaries on EVERY day 0..9
    base_ord = datetime(2025, 1, 1, tzinfo=UTC).date().toordinal()
    session_boundaries = [
        [
            ev
            for day in range(10)
            for ev in (
                {"time_ns": d0 + day * DAY_NS, "session_id": base_ord + day, "is_open": True, "interest_days": 1},
                {
                    "time_ns": d0 + (day + 1) * DAY_NS - 1_000_000_000,
                    "session_id": base_ord + day,
                    "is_open": False,
                    "interest_days": 1,
                },
            )
        ]
    ]

    # Strategy buys 1.0 BTC once if flat (in OOS, carries across windows 1 -> 2 -> 3!)
    strat_src = """
class CarryLongTick:
    def __init__(self):
        self.target = 1.0
        self.submitted = False

    def on_start(self, ctx):
        self.target = float(ctx.params.get("qty", 1.0))

    def on_tick(self, ctx, tick):
        if not self.submitted and ctx.portfolio.position_qty("BTCUSDT") == 0.0:
            ctx.broker.buy("BTCUSDT", self.target)
            self.submitted = True
"""
    scratch = tmp_path / "scratch_wf"
    wf = run_tick_walk_forward(
        [spec],
        [{"name": "qty", "values": [1.0]}],
        EngineConfig(
            initial_capital=100_000.0,
            currency="USD",
            event_mode="quotes",
            funding_enabled=True,
            liquidation_enabled=False,
        ),
        parquet_files=[(pq_path, 0)],
        scratch_root=scratch,
        source=strat_src,
        unit="day",
        train_length=4,
        test_length=2,
        pick_by="cagr",
        max_workers=1,
        fx_events=fx_events,
        funding_events=funding_events,
        session_boundaries=session_boundaries,
    )
    assert len(wf["windows"]) == 3
    res = wf["runResult"]
    # OOS spans Days 4..9 (6 days). Buy fills on tick 1 of Day 4 (02:00 UTC) -> holds through all 6 funding events:
    # Days 4, 5 @ fx=1.0 -> 2 * $10 = $20; Days 6, 7, 8, 9 @ fx=1.2 -> 4 * $12 = $48. Total = $68.0 EXACTLY!
    # Before Q-01 fix, Days 0..3 ($40), Days 0..5 ($60), Days 0..7 ($84) were re-charged across windows (> $200!).
    assert res.costs["funding"] == pytest.approx(68.0, abs=1e-6)
    # Exactly 6 funding ledger entries across OOS Days 4..9 (zero duplicates!)
    funding_entries = [le for le in res.ledger if le.kind == "funding"]
    assert len(funding_entries) == 6
    # Daily timeline starts strictly on Day 4 (base_ord + 4), never injecting flat pre-window days 0..3
    assert int(res.daily_session_ids[0]) == base_ord + 4
    # Shared mmap workspace must be completely cleaned up after WF completes
    mmap_dir = scratch / "mmap"
    assert not mmap_dir.exists() or list(mmap_dir.iterdir()) == []

    # Part B: CN stock 2-for-1 split + cash dividend in OOS Window 1 carried into OOS Window 2 (must NEVER re-apply!)
    cn_spec = InstrumentSpec(
        symbol="600519",
        instrument_id="CN:600519",
        market="CN",
        asset_class="equity",
        currency="CNY",
        min_qty=100.0,
        qty_step=100.0,
        price_tick=0.01,
        stamp_duty_enabled=False,
    )
    n_cn = 80
    ts_cn = np.array([d0 + i * 3 * HOUR_NS for i in range(n_cn)], dtype=np.int64)  # 10 days
    px_cn = np.full(n_cn, 100.0, dtype=np.float64)
    # Split happens at Day 5 00:00 -> post-split price is 50.0
    px_cn[ts_cn >= d0 + 5 * DAY_NS] = 50.0
    # Add small movement during training days 0..4 so training has non-zero CAGR
    px_cn[ts_cn < d0 + 4 * DAY_NS] = np.linspace(95.0, 100.0, int(np.sum(ts_cn < d0 + 4 * DAY_NS)))
    pq_cn = _write_quote_parquet(tmp_path / "cn.parquet", ts_cn, px_cn, px_cn)
    ca_list = [
        [
            CorporateAction(
                symbol_idx=0,
                ex_date="2025-01-06",
                ex_session_id=base_ord + 5,
                ex_time_ns=d0 + 5 * DAY_NS,
                split_ratio=2.0,
                cash_dividend=1.0,
                dividend_factor=1.0,
                source="test",
            )
        ]
    ]
    cn_src = """
class HoldCN:
    def __init__(self):
        self.lots = 100.0
        self.done = False

    def on_start(self, ctx):
        self.lots = float(ctx.params.get("lots", 100.0))

    def on_tick(self, ctx, tick):
        if not self.done and ctx.portfolio.position_qty("600519") == 0.0:
            ctx.broker.buy("600519", self.lots)
            self.done = True
"""
    wf_cn = run_tick_walk_forward(
        [cn_spec],
        [{"name": "lots", "values": [100.0]}],
        EngineConfig(initial_capital=100_000.0, currency="CNY", event_mode="quotes", shorting="forbidden"),
        parquet_files=[(pq_cn, 0)],
        scratch_root=tmp_path / "scratch_cn",
        source=cn_src,
        unit="day",
        train_length=4,
        test_length=2,
        pick_by="cagr",
        max_workers=1,
        corporate_actions=ca_list,
    )
    res_cn = wf_cn["runResult"]
    # Bought 100 shares @ 100 on Day 4 (-10,000), split 2:1 on Day 5 -> 200 shares @ 50 (+10,000) + $100 dividend.
    # Carried through Days 6..9 -> final equity MUST be 100,100.0 (NOT split again to 400 shares / +$200 div!).
    assert res_cn.final_equity == pytest.approx(100_100.0, abs=1e-6)
    div_entries = [le for le in res_cn.ledger if le.kind == "dividend"]
    assert len(div_entries) == 1

    # Part C: MT5 CFD overnight swap across carried OOS boundary WITHOUT explicit session_boundaries (implicit UTC roll)
    # Use Mon 00:00 -> Fri 00:00 (4 days): train=2d [Mon,Wed), test1=[Wed,Thu), test2=[Thu,Fri)
    mon0 = int(datetime(2025, 1, 6, 0, 0, tzinfo=UTC).timestamp()) * 1_000_000_000  # Monday 2025-01-06
    ts_gold = np.array([mon0 + i * 2 * HOUR_NS for i in range(48)], dtype=np.int64)
    px_gold = np.linspace(2000.0, 2020.0, 48)
    pq_gold = _write_quote_parquet(tmp_path / "gold.parquet", ts_gold, px_gold, px_gold)
    gold_spec = InstrumentSpec(
        symbol="XAUUSD",
        instrument_id="MT5_CFD:XAUUSD",
        market="MT5_CFD",
        asset_class="cfd",
        currency="USD",
        min_qty=0.01,
        qty_step=0.01,
        price_tick=0.01,
        contract_multiplier=100.0,
        leverage=20.0,
        cfd_point=0.01,
        cfd_calc_mode=4,
        cfd_margin_rate=0.05,
        cfd_swap_enabled=True,
        cfd_swap_mode=1,  # points: -5 pts * 0.01 * 100 = -$5/lot/day
        cfd_swap_long=-5.0,
        cfd_swap_rollover_3days=3,  # Wednesday = triple swap (3x)
        cfd_currency_profit="USD",
        cfd_currency_margin="USD",
        cfd_currency_base="XAU",
    )
    gold_src = """
class HoldGold:
    def __init__(self):
        self.lots = 1.0
        self.done = False

    def on_start(self, ctx):
        self.lots = float(ctx.params.get("lots", 1.0))

    def on_tick(self, ctx, tick):
        if not self.done and ctx.portfolio.position_qty("XAUUSD") == 0.0:
            ctx.broker.buy("XAUUSD", self.lots)
            self.done = True
"""
    wf_gold = run_tick_walk_forward(
        [gold_spec],
        [{"name": "lots", "values": [1.0]}],
        EngineConfig(
            initial_capital=100_000.0,
            currency="USD",
            event_mode="quotes",
            swap_enabled=True,
            max_position=5.0,
        ),
        parquet_files=[(pq_gold, 0)],
        scratch_root=tmp_path / "scratch_gold",
        source=gold_src,
        unit="day",
        train_length=2,
        test_length=1,
        pick_by="cagr",
        max_workers=1,
    )
    assert len(wf_gold["windows"]) == 2
    # Window 1 OOS is Wednesday (buys 1.0 lot on Wed), Window 2 OOS is Thursday -> crosses Wed->Thu (triple swap = 3 * $5 = $15)!
    assert wf_gold["runResult"].costs["swap"] == pytest.approx(15.0, abs=1e-6)


# ── 2. Q-04 Engine Side: Real ask_size + on_aggregated_bar BarView ───────────


def test_q04_real_ask_size_and_aggregated_bar_view_contract(tmp_path: Path):
    """Q-04: Quote ticks preserve real ask_size across Parquet/mmap/arrays; on_aggregated_bar passes BarView."""
    t0 = 1_735_689_600_000_000_000
    ts = np.array([t0, t0 + 20_000_000_000, t0 + 60_000_000_000, t0 + 120_000_000_000], dtype=np.int64)
    bids = np.array([100.0, 100.2, 100.4, 100.6], dtype=np.float64)
    asks = np.array([100.5, 100.8, 101.0, 101.1], dtype=np.float64)
    bsz = np.array([11.25, 22.5, 33.75, 44.0], dtype=np.float64)
    asz = np.array([55.5, 66.25, 77.75, 88.5], dtype=np.float64)

    pq_snake = _write_quote_parquet(tmp_path / "q_snake.parquet", ts, bids, asks, bid_size=bsz, ask_size=asz)
    pq_camel = _write_quote_parquet(
        tmp_path / "q_camel.parquet", ts, bids, asks, bid_size=bsz, ask_size=asz, camel_case=True
    )
    spec = _perp_spec("BTCUSDT")

    def _run_capture(mode: str, source_obj):
        seen_sizes: list[tuple[float, float]] = []
        seen_bars: list[BarView] = []

        class CaptureStrat:
            def on_start(self, ctx):
                ctx.subscribe_bars(1, 60_000_000_000, price_basis="mid")

            def on_tick(self, ctx, tick):
                seen_sizes.append((float(tick.bid_size), float(tick.ask_size)))

            def on_aggregated_bar(self, ctx, rank, bar):
                assert isinstance(bar, BarView), f"Expected BarView, got {type(bar).__name__}"
                assert rank == 1
                seen_bars.append(bar)

        eng = RustClockEngine(
            None,
            CaptureStrat(),
            EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"),
            specs=[spec],
        )
        if mode == "parquet":
            eng.run_tick_parquet([(str(source_obj), 0)])
        elif mode == "mmap":
            eng.run_tick_mmap(str(source_obj))
        else:
            eng.run_tick_arrays(ts, bids, asks, bid_size=bsz, ask_size=asz)
        return seen_sizes, seen_bars

    mmap_meta = build_tick_mmap_workspace([(pq_snake, 0)], tmp_path / "mmap_q04")
    try:
        for mode, src in (
            ("parquet", pq_snake),
            ("parquet", pq_camel),
            ("mmap", mmap_meta["path"]),
            ("arrays", None),
        ):
            sizes, bars = _run_capture(mode, src)
            assert len(sizes) == 4
            for i, (b_got, a_got) in enumerate(sizes):
                assert b_got == pytest.approx(float(bsz[i]), rel=1e-6)
                assert a_got == pytest.approx(float(asz[i]), rel=1e-6)
            assert len(bars) == 2
            b0 = bars[0]
            assert isinstance(b0, BarView)
            assert b0.symbol == "BTCUSDT"
            assert b0.instrument_id == "CRYPTO_PERP:BTCUSDT"
            assert b0.open_time_ns == t0
            assert b0.close_time_ns == t0 + 60_000_000_000
            assert b0.open == pytest.approx(100.25, abs=1e-9)
            assert b0.close == pytest.approx(100.50, abs=1e-9)
            # Mean spread of first minute: avg(0.5, 0.6) = 0.55
            assert b0.spread == pytest.approx(0.55, abs=1e-9)
            assert b0.tick_count == 2
            assert b0.is_valid is True
    finally:
        import shutil

        shutil.rmtree(Path(mmap_meta["mmapDir"]), ignore_errors=True)

    # Verify standalone BarAggregator.on_quote dict uses unified "spread" key
    mod = load_rust_engine()
    agg = mod.BarAggregator(1, 60_000_000_000, "mid")
    assert agg.on_quote(0, t0, 100.0, 100.5, 1.0) is None
    closed = agg.on_quote(0, t0 + 60_000_000_000, 101.0, 101.5, 1.0)
    assert closed is not None
    assert "spread" in closed and "mean_spread" not in closed
    assert closed["spread"] == pytest.approx(0.5, abs=1e-9)


# ── 3. Q-06.1: Crossing Limit Taker Fee/Slippage & limit_through_ticks ───────


def test_q06_1_crossing_limit_taker_vs_passive_maker_and_limit_through_ticks():
    """Q-06.1: Crossing limit & immediate StopLimit fill as taker; resting limit honors limit_through_ticks as maker."""
    spec = _perp_spec(
        "BTCUSDT",
        price_tick=0.5,
        maker_fee=0.0002,
        taker_fee=0.0010,
        slippage_bps=10.0,  # 0.1%
        limit_through_ticks=2,  # 1.0 price buffer
    )

    class QuoteLimitStrat:
        def __init__(self):
            self.step = 0

        def on_tick(self, ctx, tick):
            self.step += 1
            if self.step == 1:
                # 1) Marketable crossing Buy Limit (105.0 >= ask 100.5) -> TAKER (fee=0.1%, slippage=10bps)
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 105.0, tag="aggr_wide")
                # 2) Crossing Buy Limit placed AT exact ask (100.5) -> fills at 100.5 (never violates limit!), still TAKER fee!
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 100.5, tag="aggr_at_ask")
                # 3) Passive Buy Limit (99.0 < ask 100.5) -> rests on book, requires ask <= 99.0 - 2*0.5 = 98.0 -> MAKER!
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 99.0, tag="passive")
                # 4) StopLimit Sell: triggers at bid <= 97.5, limit 96.0 -> when bid=97.0 crosses immediately -> TAKER!
                ctx.broker.stop_limit("BTCUSDT", "sell", 1.0, trigger_price=97.5, limit_price=96.0, tag="sl_aggr")

    ts = np.array([1_000, 2_000, 3_000, 4_000], dtype=np.int64)
    bids = np.array([100.0, 100.0, 97.5, 97.0], dtype=np.float64)
    asks = np.array([100.5, 100.5, 98.5, 98.0], dtype=np.float64)
    res = RustClockEngine(
        None,
        QuoteLimitStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"),
        specs=[spec],
    ).run_tick_arrays(ts, bids, asks)

    by_tag = {f.tag: f for f in res.fills}
    assert set(by_tag.keys()) == {"aggr_wide", "aggr_at_ask", "passive", "sl_aggr"}
    # Wide crossing limit paid 10bps slippage on top of ask=100.5 AND 0.1% taker fee
    assert by_tag["aggr_wide"].price == pytest.approx(100.5 * 1.001, rel=1e-9)
    assert by_tag["aggr_wide"].fee == pytest.approx(by_tag["aggr_wide"].price * 0.0010, rel=1e-9)
    # Crossing limit at exact ask was clamped to limit_price=100.5 AND still paid taker fee!
    assert by_tag["aggr_at_ask"].price == pytest.approx(100.5, abs=1e-9)
    assert by_tag["aggr_at_ask"].fee == pytest.approx(100.5 * 0.0010, rel=1e-9)
    # Passive limit did NOT fill on tick 3 (ask=98.5 > eff_limit=98.0); filled on tick 4 (ask=98.0) at resting 99.0 as MAKER!
    assert by_tag["passive"].fill_time_ns == 4_000
    assert by_tag["passive"].price == pytest.approx(99.0, abs=1e-9)
    assert by_tag["passive"].fee == pytest.approx(99.0 * 0.0002, rel=1e-9)
    # StopLimit triggered at tick 3 (bid=97.5 >= limit 96.0) -> immediate crossing taker sell with slippage!
    assert by_tag["sl_aggr"].fill_time_ns == 3_000
    assert by_tag["sl_aggr"].price == pytest.approx(97.5 * (1.0 - 0.001), rel=1e-9)
    assert by_tag["sl_aggr"].fee == pytest.approx(by_tag["sl_aggr"].price * 0.0010, rel=1e-9)

    # Trade-tick mode: aggressive crossing limit pays taker fee + half_spread_bps + slippage_bps
    tr_spec = _perp_spec(
        "BTCUSDT",
        price_tick=0.5,
        maker_fee=0.0002,
        taker_fee=0.0010,
        half_spread_bps=5.0,
        slippage_bps=5.0,
        limit_through_ticks=2,
    )

    class TradeLimitStrat:
        def __init__(self):
            self.n = 0

        def on_trade(self, ctx, trade):
            self.n += 1
            if self.n == 1:
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 105.0, tag="tr_aggr")
                ctx.broker.limit("BTCUSDT", "buy", 1.0, 99.0, tag="tr_pass")

    ts_t = np.array([1_000, 2_000, 3_000, 4_000], dtype=np.int64)
    px_t = np.array([100.0, 100.0, 98.5, 98.0], dtype=np.float64)
    sz_t = np.array([10.0, 10.0, 10.0, 10.0], dtype=np.float64)
    res_t = RustClockEngine(
        None,
        TradeLimitStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="trades"),
        specs=[tr_spec],
    ).run_tick_arrays(ts_t, px_t, sz_t, is_trade=True)
    t_by_tag = {f.tag: f for f in res_t.fills}
    assert t_by_tag["tr_aggr"].price == pytest.approx(100.0 * 1.001, rel=1e-9)  # 5bps spread + 5bps slip
    assert t_by_tag["tr_aggr"].fee == pytest.approx(t_by_tag["tr_aggr"].price * 0.0010, rel=1e-9)
    assert t_by_tag["tr_pass"].fill_time_ns == 4_000  # respected limit_through_ticks=2
    assert t_by_tag["tr_pass"].fee == pytest.approx(99.0 * 0.0002, rel=1e-9)


# ── 4. Q-06.2: Magnifier Partial-Fill Continuation & Mark/Index Triggers ─────


def test_q06_2_magnifier_partial_fill_continuation_and_mark_index_triggers():
    """Q-06.2: Magnifier continues partial fills across sub-bars inside same parent bar and honors Mark/Index stops."""
    spec = _perp_spec("BTCUSDT", min_qty=1.0, qty_step=1.0, volume_cap_pct=50.0)
    t0 = 1_735_689_600_000_000_000
    opens = np.array([t0 + i * HOUR_NS for i in range(4)], dtype=np.int64)
    closes = opens + HOUR_NS
    # Bar 0: submit Limit Buy 10 @ 98 + Mark SL @ 95 + Index SL @ 94
    # Bar 1: raw wick down to 90 (mark_low=98, index_low=97 -> NEITHER SL fires!), 3 sub-bars fill 2+3+5=10!
    # Bar 2: raw stays >= 97, mark_low=94 (MARK SL fires!), index_low=96 (INDEX SL does not fire)
    # Bar 3: index_low=93 (INDEX SL fires!)
    data = build_market_data(
        specs=[spec],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=np.array([[100.0], [100.0], [100.0], [100.0]]),
        raw_high=np.array([[101.0], [105.0], [102.0], [102.0]]),
        raw_low=np.array([[99.0], [90.0], [97.0], [97.0]]),
        raw_close=np.array([[100.0], [100.0], [100.0], [100.0]]),
        raw_volume=np.array([[100.0], [20.0], [100.0], [100.0]]),
        mark_ohlc=(
            np.array([[100.0], [100.0], [100.0], [100.0]]),
            np.array([[101.0], [102.0], [101.0], [101.0]]),
            np.array([[99.0], [98.0], [94.0], [99.0]]),
            np.array([[100.0], [100.0], [100.0], [100.0]]),
        ),
        index_ohlc=(
            np.array([[100.0], [100.0], [100.0], [100.0]]),
            np.array([[101.0], [102.0], [101.0], [101.0]]),
            np.array([[99.0], [97.0], [96.0], [93.0]]),
            np.array([[100.0], [100.0], [100.0], [100.0]]),
        ),
    )
    # Sub-bars for Bar 1, Bar 2, Bar 3
    mag_bars = {
        0: [
            # Bar 1: 3 sub-bars with volumes 4, 6, 10 (50% cap -> 2, 3, 5 = 10 total!)
            (int(opens[1]), int(opens[1] + 20 * MIN_NS), 100.0, 101.0, 90.0, 99.0, 4.0),
            (int(opens[1] + 20 * MIN_NS), int(opens[1] + 40 * MIN_NS), 99.0, 102.0, 96.0, 99.0, 6.0),
            (int(opens[1] + 40 * MIN_NS), int(closes[1]), 99.0, 105.0, 95.0, 100.0, 10.0),
            # Bar 2: dips to raw_low=97 -> mapped mark hits 94.0 <= 95.0!
            (int(opens[2]), int(closes[2]), 100.0, 102.0, 97.0, 100.0, 100.0),
            # Bar 3: dips to raw_low=97 -> mapped index hits 93.0 <= 94.0!
            (int(opens[3]), int(closes[3]), 100.0, 102.0, 97.0, 100.0, 100.0),
        ]
    }

    class MagStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("BTCUSDT", "buy", 10.0, 98.0, tag="entry_lim")
                ctx.broker.stop_market("BTCUSDT", "sell", 5.0, 95.0, trigger_basis=TriggerBasis.MARK, tag="mark_sl")
                ctx.broker.stop_market("BTCUSDT", "sell", 5.0, 94.0, trigger_basis=TriggerBasis.INDEX, tag="idx_sl")

    res = RustClockEngine(
        data,
        MagStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", intrabar="magnifier"),
        magnifier_bars=mag_bars,
    ).run()

    entry_fills = [f for f in res.fills if f.tag == "entry_lim"]
    assert len(entry_fills) == 3
    assert [f.qty for f in entry_fills] == [pytest.approx(2.0), pytest.approx(3.0), pytest.approx(5.0)]
    assert all(f.bar_idx == 1 for f in entry_fills)

    mark_fills = [f for f in res.fills if f.tag == "mark_sl"]
    idx_fills = [f for f in res.fills if f.tag == "idx_sl"]
    assert len(mark_fills) == 1 and mark_fills[0].bar_idx == 2
    assert len(idx_fills) == 1 and idx_fills[0].bar_idx == 3


# ── 5. Q-06.3: Single Run vs Lightweight Order Handle Parity ─────────────────


def test_q06_3_order_handle_parity_between_single_run_and_lightweight():
    """Q-06.3: Held Order handles update live in lightweight=True identically to Single Run without leaking unheld ones."""
    spec = _perp_spec("BTCUSDT", min_qty=0.1, qty_step=0.1)

    # Bar mode parity
    t0 = 1_735_689_600_000_000_000
    opens = np.array([t0 + i * DAY_NS for i in range(4)], dtype=np.int64)
    closes = opens + DAY_NS
    data = build_market_data(
        specs=[spec],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=np.array([[100.0], [100.0], [100.0], [100.0]]),
        raw_high=np.array([[101.0], [101.0], [101.0], [101.0]]),
        raw_low=np.array([[99.0], [95.0], [99.0], [99.0]]),
        raw_close=np.array([[100.0], [100.0], [100.0], [100.0]]),
        raw_volume=np.array([[1000.0], [1000.0], [1000.0], [1000.0]]),
    )

    def _run_bar(light: bool):
        trace: list[tuple[int, int, float, int, int]] = []
        handles: dict[str, object] = {}

        class HandleBarStrat:
            def on_bars(self, ctx, bars):
                if ctx.bar_index == 0:
                    handles["fill"] = ctx.broker.limit("BTCUSDT", "buy", 1.0, 96.0)
                    handles["cancel"] = ctx.broker.limit("BTCUSDT", "buy", 1.0, 50.0)
                    handles["end"] = ctx.broker.limit("BTCUSDT", "buy", 1.0, 40.0)
                elif ctx.bar_index == 1:
                    ctx.broker.cancel(handles["cancel"])
                if handles:
                    trace.append((
                        ctx.bar_index,
                        handles["fill"].status,
                        handles["fill"].filled_qty,
                        handles["cancel"].status,
                        handles["end"].status,
                    ))

        eng = RustClockEngine(data, HandleBarStrat(), EngineConfig(initial_capital=100_000.0, currency="USDT", lightweight=light))
        eng.run()
        return trace, (handles["fill"].status, handles["cancel"].status, handles["end"].status)

    bar_single_trace, bar_single_end = _run_bar(False)
    bar_light_trace, bar_light_end = _run_bar(True)
    assert bar_light_trace == bar_single_trace
    assert bar_light_end == bar_single_end == (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.UNFILLED_AT_END)

    # Tick mode parity + WeakValueDictionary zero-leak check
    ts = np.array([1_000, 2_000, 3_000, 4_000], dtype=np.int64)
    bids = np.array([100.0, 95.0, 100.0, 100.0], dtype=np.float64)
    asks = np.array([100.5, 95.5, 100.5, 100.5], dtype=np.float64)

    def _run_tick(light: bool):
        trace: list[tuple[int, int, float, int, int]] = []
        handles: dict[str, object] = {}

        class HandleTickStrat:
            def __init__(self):
                self.n = 0

            def on_tick(self, ctx, tick):
                self.n += 1
                if self.n == 1:
                    handles["fill"] = ctx.broker.limit("BTCUSDT", "buy", 1.0, 96.0)
                    handles["cancel"] = ctx.broker.limit("BTCUSDT", "buy", 1.0, 50.0)
                    handles["end"] = ctx.broker.limit("BTCUSDT", "buy", 1.0, 40.0)
                    # Unheld fire-and-forget orders should be GC'd cleanly from WeakValueDictionary
                    for _ in range(25):
                        ctx.broker.limit("BTCUSDT", "buy", 0.1, 10.0)
                elif self.n == 2:
                    ctx.broker.cancel(handles["cancel"])
                trace.append((
                    self.n,
                    handles["fill"].status,
                    handles["fill"].filled_qty,
                    handles["cancel"].status,
                    handles["end"].status,
                ))

        eng = RustClockEngine(
            None,
            HandleTickStrat(),
            EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes", lightweight=light),
            specs=[spec],
        )
        eng.run_tick_arrays(ts, bids, asks)
        live_weak_count = len(eng._order_handles)
        return trace, (handles["fill"].status, handles["cancel"].status, handles["end"].status), live_weak_count

    tk_single_trace, tk_single_end, _ = _run_tick(False)
    tk_light_trace, tk_light_end, weak_cnt = _run_tick(True)
    assert tk_light_trace == tk_single_trace
    assert tk_light_end == tk_single_end == (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.UNFILLED_AT_END)
    # 25 unheld orders were GC'd automatically (only <= 3 explicitly held handles could remain)
    assert weak_cnt <= 3


# ── 6. Q-06.4: Bar WF Warmup Portfolio Isolation ─────────────────────────────


def test_q06_4_bar_wf_warmup_portfolio_isolation():
    """Q-06.4: Bar WF warmup on [w_start, te_s) must NEVER expose future carried positions/cash/orders."""
    spec = InstrumentSpec(symbol="AAPL", instrument_id="US:AAPL", market="US", currency="USD", min_qty=1.0, qty_step=1.0)
    t0 = 1_735_689_600_000_000_000
    n_bars = 16
    opens = np.array([t0 + i * DAY_NS for i in range(n_bars)], dtype=np.int64)
    closes = opens + DAY_NS
    px = np.full((n_bars, 1), 100.0, dtype=np.float64)
    data = build_market_data(
        specs=[spec],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=px,
        raw_high=px + 1.0,
        raw_low=px - 1.0,
        raw_close=px,
        raw_volume=np.full((n_bars, 1), 10_000.0),
    )

    class Seg0Strat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 2:
                ctx.broker.bracket("AAPL", "buy", 10.0, stop_loss=80.0, take_profit=150.0)

    seg1_obs: list[tuple[int, bool, float, int, float, int]] = []

    class Seg1Strat:
        def on_bars(self, ctx, bars):
            seg1_obs.append((
                int(ctx.bar_index),
                bool(ctx.is_warmup),
                float(ctx.portfolio.position_qty("AAPL")),
                len(ctx.portfolio.positions()),
                float(ctx.portfolio.cash),
                len(ctx.broker.open_orders("AAPL")),
            ))

    eng = RustClockEngine(data, Seg0Strat(), EngineConfig(initial_capital=10_000.0, currency="USD"))
    res = eng.run_continuous_segments(
        [(0, 10, Seg0Strat(), {}, 0), (10, 16, Seg1Strat(), {}, 5)],
        warmup_bars=5,
        preserve_attached_protective=True,
    )
    warm_obs = [row for row in seg1_obs if row[1]]
    live_obs = [row for row in seg1_obs if not row[1]]
    assert [r[0] for r in warm_obs] == [5, 6, 7, 8, 9]
    for bar_i, _is_w, qty, n_pos, cash, n_ord in warm_obs:
        assert qty == 0.0, f"Leaked future carried position on warmup bar {bar_i}"
        assert n_pos == 0
        assert cash == pytest.approx(10_000.0, abs=1e-9)
        assert n_ord == 0
    # Immediately on first live bar 10: carried 10 shares, cash=9000, and 2 protective SL/TP orders are restored!
    assert live_obs[0][0] == 10
    assert live_obs[0][2] == pytest.approx(10.0, abs=1e-9)
    assert live_obs[0][3] == 1
    assert live_obs[0][4] == pytest.approx(9_000.0, abs=1e-9)
    assert live_obs[0][5] == 2
    assert res.final_equity == pytest.approx(10_000.0, abs=1e-9)


# ── 7. Q-06.5: MT5 cfd_margin_hedged MQL5 Semantics ──────────────────────────


def test_q06_5_mt5_cfd_margin_hedged_mql5_semantics():
    """Q-06.5: Verify MT5 cfd_margin_hedged wiring and MQL5 contract-size (initial==0) & fixed-amount (initial>0) math."""
    # Scenario B: cfd_margin_initial == 0 -> marginHedged is contract size per lot (50 oz out of 100 oz = 50% margin!)
    gold_b = cfd_spec_from_terms(
        "XAUUSD",
        cfd={
            "contractSize": 100.0,
            "point": 0.01,
            "tickSize": 0.01,
            "volumeMin": 0.01,
            "volumeStep": 0.01,
            "calcMode": "cfd",
            "marginRate": 0.05,
            "marginInitial": 0.0,
            "marginMaintenance": 0.0,
            "marginHedged": 50.0,
            "currencyProfit": "USD",
            "currencyMargin": "USD",
            "currencyBase": "XAU",
        },
        maintenance_margin_rate=0.025,
    )
    assert gold_b.cfd_margin_hedged == pytest.approx(50.0)

    t0 = 1_735_689_600_000_000_000
    ts = np.array([t0, t0 + 1_000, t0 + 2_000], dtype=np.int64)
    px = np.array([2000.0, 2000.0, 2000.0], dtype=np.float64)

    class HedgePairStrat:
        def __init__(self):
            self.done = False

        def on_tick(self, ctx, tick):
            if not self.done:
                ctx.broker.buy("XAUUSD", 1.0)
                ctx.broker.sell("XAUUSD", 1.0)
                self.done = True

    res_b = RustClockEngine(
        None,
        HedgePairStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", position_mode="ticket", max_position=10.0),
        specs=[gold_b],
    ).run_tick_arrays(ts, px, px)
    # 1 hedged lot * 50 oz * $2000 * 0.05 = $5,000 IM (50% of 1 unhedged lot $10,000), MM = $2,500
    assert float(res_b.margin_used[-1]) == pytest.approx(5_000.0, abs=1e-6)
    assert float(res_b.maint_margin[-1]) == pytest.approx(2_500.0, abs=1e-6)

    # Scenario A: cfd_margin_initial > 0 -> marginHedged is absolute margin currency per lot (* margin_fx)
    gold_a = cfd_spec_from_terms(
        "XAUUSD",
        cfd={
            "contractSize": 100.0,
            "point": 0.01,
            "tickSize": 0.01,
            "volumeMin": 0.01,
            "volumeStep": 0.01,
            "calcMode": "cfd",
            "marginInitial": 1000.0,
            "marginMaintenance": 500.0,
            "marginHedged": 300.0,
            "currencyProfit": "USD",
            "currencyMargin": "EUR",
            "currencyBase": "XAU",
        },
    )
    res_a = RustClockEngine(
        None,
        HedgePairStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", position_mode="ticket", max_position=10.0),
        specs=[gold_a],
        fx_events=[[{"time_ns": t0, "fx_rate": 1.0, "margin_fx_rate": 1.2}]],
    ).run_tick_arrays(ts, px, px)
    # 1 hedged lot * 300 * 1.2 = 360 IM; MM = 360 * (500/1000) = 180
    assert float(res_a.margin_used[-1]) == pytest.approx(360.0, abs=1e-6)
    assert float(res_a.maint_margin[-1]) == pytest.approx(180.0, abs=1e-6)


# ── 8. Q-06.6: Broker Limit Trigger Basis & OCO Position Forwarding ──────────


def test_q06_6_broker_limit_trigger_basis_and_oco_position_forwarding():
    """Q-06.6: broker.limit inherits default_trigger_basis for SL/TP; broker.oco forwards position_side & position_id."""
    spec = _perp_spec("BTCUSDT", min_qty=0.1, qty_step=0.1)
    t0 = 1_735_689_600_000_000_000
    ts = np.array([t0, t0 + 1_000, t0 + 2_000, t0 + 3_000], dtype=np.int64)
    bids = np.array([100.0, 100.0, 100.0, 100.0], dtype=np.float64)
    asks = np.array([100.0, 100.0, 100.0, 100.0], dtype=np.float64)

    class LimitBracketStrat:
        def __init__(self):
            self.n = 0

        def on_tick(self, ctx, tick):
            self.n += 1
            if self.n == 1:
                # Default trigger basis is MARK -> attached SL/TP must inherit MARK!
                ctx.broker.limit("BTCUSDT", "buy", 0.5, 100.0, stop_loss=90.0, take_profit=120.0, tag="b1")
                # Explicit override to INDEX
                ctx.broker.limit(
                    "BTCUSDT",
                    "buy",
                    0.5,
                    100.0,
                    stop_loss=85.0,
                    take_profit=125.0,
                    stop_trigger_basis="index",
                    tag="b2",
                )

    res = RustClockEngine(
        None,
        LimitBracketStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes", default_trigger_basis="mark"),
        specs=[spec],
    ).run_tick_arrays(ts, bids, asks)

    child_orders = [o for o in res.orders if o.parent_id != 0]
    assert len(child_orders) == 4
    by_trig = {round(o.trigger_price, 1): o.trigger_basis for o in child_orders}
    assert by_trig[90.0] == TriggerBasis.MARK
    assert by_trig[120.0] == TriggerBasis.MARK
    assert by_trig[85.0] == TriggerBasis.INDEX
    assert by_trig[125.0] == TriggerBasis.INDEX

    # OCO forwarding in DUAL_SIDE mode: open Long + Short, place OCO targeting ONLY Long leg!
    class DualOcoStrat:
        def __init__(self):
            self.n = 0
            self.oco_placed = False

        def on_tick(self, ctx, tick):
            self.n += 1
            if self.n == 1:
                ctx.broker.buy("BTCUSDT", 1.0, position_side=PositionSide.LONG, tag="open_l")
                ctx.broker.sell("BTCUSDT", 0.5, position_side=PositionSide.SHORT, tag="open_s")
            elif self.n == 2 and not self.oco_placed:
                long_pos = next(p for p in ctx.portfolio.positions_list() if p.position_side == PositionSide.LONG)
                sl, tp = ctx.broker.oco(
                    "BTCUSDT",
                    "sell",
                    1.0,
                    stop_price=95.0,
                    take_profit_price=110.0,
                    position_side=PositionSide.LONG,
                    position_id=long_pos.position_id,
                )
                assert sl is not None and tp is not None
                assert sl.position_side == PositionSide.LONG and sl.position_id == long_pos.position_id
                assert tp.position_side == PositionSide.LONG and tp.position_id == long_pos.position_id
                assert sl.oco_group == tp.oco_group and sl.oco_group > 0
                self.oco_placed = True

    ts_o = np.array([t0, t0 + 1_000, t0 + 2_000, t0 + 3_000], dtype=np.int64)
    bids_o = np.array([100.0, 100.0, 100.0, 94.0], dtype=np.float64)
    asks_o = np.array([100.0, 100.0, 100.0, 94.0], dtype=np.float64)
    eng_o = RustClockEngine(
        None,
        DualOcoStrat(),
        EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes", position_mode="dual_side"),
        specs=[spec],
    )
    res_o = eng_o.run_tick_arrays(ts_o, bids_o, asks_o)
    # Long leg closed by OCO SL @ 94, TP sibling cancelled, Short leg 0.5 STILL open!
    assert eng_o.position_qty(0, PositionSide.LONG) == pytest.approx(0.0, abs=1e-9)
    assert eng_o.position_qty(0, PositionSide.SHORT) == pytest.approx(-0.5, abs=1e-9)
    tp_orders = [o for o in res_o.orders if o.trigger_price == pytest.approx(110.0)]
    assert len(tp_orders) == 1 and tp_orders[0].status == OrderStatus.CANCELLED


# ── 9. Q-06.7: Tick Sweep Metrics, DSR, WF Efficiency, common_dir, Mmap, Subdaily ─


def test_q06_7_tick_sweep_metrics_dsr_rf_efficiency_common_dir_mmap_and_subdaily(tmp_path: Path):
    """Q-06.7: Metrics parity + RF, sub-daily DSR scaling, non-Sharpe WF efficiency, bar WF common_dir, mmap safety, subdaily stub/gap."""
    spec = _perp_spec("BTCUSDT", taker_fee=0.0005)
    t0 = 1_735_689_600_000_000_000
    # 10 hours of ticks every 30s (1200 ticks, strictly within 1 calendar day -> sub-daily 5m buckets!)
    n = 1200
    ts = np.array([t0 + i * 30_000_000_000 for i in range(n)], dtype=np.int64)
    rng = np.random.default_rng(42)
    rets_step = 0.00015 + rng.normal(0.0, 0.0008, size=n)
    mid = 1000.0 * np.cumprod(1.0 + rets_step)
    pq_path = _write_quote_parquet(tmp_path / "intraday.parquet", ts, mid, mid + 0.1)

    strat_src = """
class IntradayFlip:
    def __init__(self):
        self.stride = 40
        self.n = 0

    def on_start(self, ctx):
        self.stride = int(ctx.params.get("stride", 40))

    def on_tick(self, ctx, tick):
        self.n += 1
        if self.n % self.stride == 1:
            q = ctx.portfolio.position_qty("BTCUSDT")
            if q <= 0.0:
                ctx.broker.buy("BTCUSDT", 5.0 - q)
            else:
                ctx.broker.sell("BTCUSDT", q)
"""
    rf_daily = 0.0002  # ~5% annual daily RF
    bucket_ns = 300_000_000_000  # 5m -> 288 buckets/day
    cfg = EngineConfig(
        initial_capital=100_000.0,
        currency="USDT",
        event_mode="quotes",
        annualization=365,
        risk_free_per_day=rf_daily,
    )
    sw = run_tick_mmap_sweep(
        [spec],
        [{"name": "stride", "values": [30, 50, 80]}],
        cfg,
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "sw_scratch",
        source=strat_src,
        max_workers=2,
        subdaily_bucket_ns=bucket_ns,
    )
    # Single-run parity on stride=30
    cell0 = sw["cells"][0]
    m0 = cell0["metrics"]
    for req_key in ("sortino", "volatility", "probabilisticSharpe", "turnover", "costsAYear", "sharpe", "cagr", "calmar"):
        assert req_key in m0, f"Missing tick sweep metric {req_key}"
        assert m0[req_key] is not None and math.isfinite(m0[req_key])

    from dataclasses import replace as _dc_replace

    from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source

    single_strat = instantiate_strategy_from_source(strat_src, {"stride": 30})
    single_res = RustClockEngine(
        None,
        single_strat,
        _dc_replace(cfg, params={"stride": 30}),
        specs=[spec],
    ).run_tick_parquet([(str(pq_path), 0)], subdaily_bucket_ns=bucket_ns)
    for k in ("totalReturn", "cagr", "volatility", "maxDrawdown", "calmar", "sharpe", "sortino", "probabilisticSharpe", "turnover", "costsAYear"):
        assert m0[k] == pytest.approx(single_res.stats[k], rel=1e-7, abs=1e-9), f"Metric mismatch on {k}: {m0[k]} vs {single_res.stats[k]}"

    # Sub-daily DSR must use rf_daily / 288 (NOT raw rf_daily which would crush DSR to ~0.0!)
    assert sw["dsr"]["dsr"] is not None
    # Compare with raw unscaled rf_daily (which would produce a drastically lower DSR on 5m returns)
    raw_dsr_unscaled = M.sweep_deflated_sharpe(
        np.column_stack([single_res.subdaily_returns] * 3),
        0,
        trade_counts=np.array([10, 10, 10]),
        risk_free_per_bar=rf_daily,
    )["dsr"]
    scaled_dsr = M.sweep_deflated_sharpe(
        np.column_stack([single_res.subdaily_returns] * 3),
        0,
        trade_counts=np.array([10, 10, 10]),
        risk_free_per_bar=rf_daily / 288.0,
    )["dsr"]
    assert scaled_dsr > raw_dsr_unscaled + 0.05
    assert sw["dsr"]["dsr"] > raw_dsr_unscaled

    # Sub-test B: Tick WF with pick_by="cagr" populates sharpePicked and efficiency (never None!)
    wf_cagr = run_tick_walk_forward(
        [spec],
        [{"name": "stride", "values": [30, 50]}],
        cfg,
        parquet_files=[(pq_path, 0)],
        scratch_root=tmp_path / "wf_cagr_scratch",
        source=strat_src,
        unit="hour",
        train_length=4,
        test_length=2,
        pick_by="cagr",
        max_workers=2,
        subdaily_bucket_ns=bucket_ns,
    )
    assert len(wf_cagr["windows"]) == 3
    for w in wf_cagr["windows"]:
        assert w["sharpePicked"] is not None and math.isfinite(w["sharpePicked"])
    assert wf_cagr["efficiency"] is not None and math.isfinite(wf_cagr["efficiency"])

    # Sub-test C: Bar WF forwards common_dir cleanly
    common_dir = tmp_path / "user_common"
    common_dir.mkdir()
    (common_dir / "helper_wf.py").write_text("MULTIPLIER = 2.0\n", encoding="utf-8")
    n_b = 40
    b_opens = np.array([t0 + i * DAY_NS for i in range(n_b)], dtype=np.int64)
    b_closes = b_opens + DAY_NS
    b_px = np.linspace(100.0, 140.0, n_b).reshape(-1, 1)
    bar_data = build_market_data(
        specs=[InstrumentSpec(symbol="AAPL", market="US", currency="USD")],
        open_times_ns=b_opens,
        close_times_ns=b_closes,
        raw_open=b_px,
        raw_high=b_px + 1.0,
        raw_low=b_px - 1.0,
        raw_close=b_px,
        raw_volume=np.full((n_b, 1), 10_000.0),
    )
    bar_wf_src = """
from helper_wf import MULTIPLIER

class CommonDirStrat:
    def __init__(self):
        self.base_qty = MULTIPLIER
        self.bought = False

    def on_start(self, ctx):
        self.base_qty = float(ctx.params.get("q", 1.0)) * MULTIPLIER

    def on_bars(self, ctx, bars):
        if not self.bought and ctx.portfolio.position_qty("AAPL") == 0.0:
            ctx.broker.buy("AAPL", self.base_qty)
            self.bought = True
"""
    bar_wf = run_walk_forward(
        bar_data,
        [{"name": "q", "values": [2.0, 3.0]}],
        EngineConfig(initial_capital=100_000.0, currency="USD"),
        source=bar_wf_src,
        common_dir=common_dir,
        unit="day",
        train_length=15,
        test_length=10,
        pick_by="cagr",
        max_workers=1,
    )
    assert len(bar_wf["windows"]) >= 2

    # Sub-test D: Concurrent mmap workspace safety (live sibling preserved; dead PID orphan removed)
    conc_scratch = tmp_path / "conc_scratch"
    m1 = build_tick_mmap_workspace([(pq_path, 0)], conc_scratch, job_id="live_a")
    m2 = build_tick_mmap_workspace([(pq_path, 0)], conc_scratch, job_id="live_b")
    assert Path(m1["path"]).is_file(), "Building sibling mmap workspace deleted active job live_a!"
    assert Path(m2["path"]).is_file()
    dead_dir = conc_scratch / "mmap" / "dead_orphan"
    dead_dir.mkdir(parents=True, exist_ok=True)
    (dead_dir / "owner.pid").write_text("99999999\n0.0\n", encoding="utf-8")
    (dead_dir / "ticks.mmap").write_bytes(b"stale")
    removed = cleanup_orphan_mmap_dirs(conc_scratch)
    assert removed == 1
    assert not dead_dir.exists()
    assert Path(m1["path"]).is_file() and Path(m2["path"]).is_file()

    # Sub-test E: Sub-daily trailing stub merge & multi-bucket gap normalization
    # 1) Compare clean 4h stream vs 4h + 1s tiny trailing stub -> Sharpe must NOT blow up or collapse!
    ts_4h = np.array([t0 + i * 30_000_000_000 for i in range(481)], dtype=np.int64)  # exact 4h
    px_4h = 1000.0 * np.cumprod(1.0 + np.linspace(0.0001, 0.0003, 481) + 0.0004 * np.sin(np.arange(481)))
    ts_stub = np.append(ts_4h, ts_4h[-1] + 1_000_000_000)  # +1s tiny trailing stub!
    px_stub_flat = np.append(px_4h, px_4h[-1])
    px_stub_move = np.append(px_4h, px_4h[-1] * 1.0001)

    class BuyHold:
        def __init__(self):
            self.done = False

        def on_tick(self, ctx, tick):
            if not self.done:
                ctx.broker.buy("BTCUSDT", 10.0)
                self.done = True

    res_4h = RustClockEngine(None, BuyHold(), EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"), specs=[spec]).run_tick_arrays(ts_4h, px_4h, px_4h, subdaily_bucket_ns=bucket_ns)
    res_stub_flat = RustClockEngine(None, BuyHold(), EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"), specs=[spec]).run_tick_arrays(ts_stub, px_stub_flat, px_stub_flat, subdaily_bucket_ns=bucket_ns)
    res_stub = RustClockEngine(None, BuyHold(), EngineConfig(initial_capital=100_000.0, currency="USDT", event_mode="quotes"), specs=[spec]).run_tick_arrays(ts_stub, px_stub_move, px_stub_move, subdaily_bucket_ns=bucket_ns)
    # Trailing 1s stub was merged into the last 5m bucket (same bucket count, not an extra stub point!)
    assert len(res_stub_flat.subdaily_times_ns) == len(res_4h.subdaily_times_ns)
    assert res_stub_flat.stats["sharpe"] == pytest.approx(res_4h.stats["sharpe"], rel=1e-12)
    assert len(res_stub.subdaily_times_ns) == len(res_4h.subdaily_times_ns)
    assert res_stub.stats["sharpe"] == pytest.approx(res_4h.stats["sharpe"], rel=0.02)

    # 2) Multi-bucket gap normalization in compute_subdaily_stats: 6 buckets separated by 10m (2x bucket_ns=5m)
    gap_times = np.array([t0 + (i + 1) * 600_000_000_000 for i in range(6)], dtype=np.int64)  # 10m spacing
    gap_eq = np.array([100_000.0, 101_000.0, 100_500.0, 102_000.0, 101_200.0, 103_000.0, 104_000.0], dtype=np.float64)
    st_gap, _, ret_gap, _ = compute_subdaily_stats(
        daily_equity=np.array([100_000.0, 104_000.0]),
        daily_returns=np.array([0.04]),
        annualization=365,
        risk_free_per_day=0.0,
        closed_pnls=[4_000.0],
        total_trades=1,
        total_traded_notional=100_000.0,
        total_costs=0.0,
        subdaily_equity=gap_eq,
        subdaily_times_ns=gap_times,
        subdaily_bucket_ns=300_000_000_000,  # 5m bucket vs 10m actual spacing
    )
    # 5 interior 10m gaps expanded with 1 flat step each -> 11 returns instead of 6!
    assert ret_gap is not None and len(ret_gap) == 11
    # Compare CAGR against true 10m-bucket CAGR: (104/100)^(365*144 / 6) - 1 vs gap-expanded 5m CAGR
    st_true_10m, _, _, _ = compute_subdaily_stats(
        daily_equity=np.array([100_000.0, 104_000.0]),
        daily_returns=np.array([0.04]),
        annualization=365,
        risk_free_per_day=0.0,
        closed_pnls=[4_000.0],
        total_trades=1,
        total_traded_notional=100_000.0,
        total_costs=0.0,
        subdaily_equity=gap_eq,
        subdaily_times_ns=gap_times,
        subdaily_bucket_ns=600_000_000_000,
    )
    # Volatility with 5m gap-expansion matches true 10m volatility closely (NOT inflated by sqrt(2)!)
    assert st_gap["volatility"] == pytest.approx(st_true_10m["volatility"], rel=0.12)


# ── 10. Q-06.8: O(1) StreamingIndicatorEngine Accuracy & Scaling ─────────────


def test_q06_8_streaming_indicators_o1_accuracy_and_scaling():
    """Q-06.8: O(1) Sma/Atr/Donchian/Bollinger/ZScore match naive references and scale O(1) with window."""
    mod = load_rust_engine()
    win = 40
    eng = mod.StreamingIndicatorEngine(1)
    for name, kind in (
        ("sma", "sma"),
        ("atr", "atr"),
        ("dh", "donchian_high"),
        ("dl", "donchian_low"),
        ("bbm", "bb_mid"),
        ("bbu", "bb_upper"),
        ("bbl", "bb_lower"),
        ("zs", "zscore"),
    ):
        eng.register(name, kind, window=win, num_std=2.0)

    # Large-price stream (BTC ~100k) + flat constant plateau (tests catastrophic cancellation & exact zero std!)
    n_var = 6000
    n_flat = 100
    closes = [100_000.0 + math.sin(k * 0.17) * 80.0 + (k % 13) * 0.7 for k in range(n_var)] + [100_500.0] * n_flat
    highs = [c + 4.0 for c in closes]
    lows = [c - 3.5 for c in closes]

    for i in range(n_var):
        eng.update_bar(0, highs[i], lows[i], closes[i], 10.0)

    # Check exact numerical match at end of variable segment
    c_win = np.array(closes[n_var - win : n_var], dtype=np.float64)
    h_win = np.array(highs[n_var - win : n_var], dtype=np.float64)
    l_win = np.array(lows[n_var - win : n_var], dtype=np.float64)
    mu = float(c_win.mean())
    std = float(c_win.std(ddof=0))
    trs = [
        max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1]))
        for j in range(n_var - win, n_var)
    ]
    assert eng.value("sma", 0) == pytest.approx(mu, rel=1e-11, abs=1e-8)
    assert eng.value("atr", 0) == pytest.approx(float(np.mean(trs)), rel=1e-11, abs=1e-8)
    assert eng.value("dh", 0) == pytest.approx(float(h_win.max()), abs=1e-12)
    assert eng.value("dl", 0) == pytest.approx(float(l_win.min()), abs=1e-12)
    assert eng.value("bbm", 0) == pytest.approx(mu, rel=1e-11, abs=1e-8)
    assert eng.value("bbu", 0) == pytest.approx(mu + 2.0 * std, rel=1e-10, abs=1e-7)
    assert eng.value("bbl", 0) == pytest.approx(mu - 2.0 * std, rel=1e-10, abs=1e-7)
    assert eng.value("zs", 0) == pytest.approx((closes[n_var - 1] - mu) / std, rel=1e-9, abs=1e-7)

    # Now feed flat plateau -> std must become exact 0.0 and zscore must become NaN!
    for i in range(n_var, n_var + n_flat):
        eng.update_bar(0, highs[i], lows[i], closes[i], 10.0)
    assert eng.value("bbu", 0) == pytest.approx(100_500.0, abs=1e-9)
    assert eng.value("bbl", 0) == pytest.approx(100_500.0, abs=1e-9)
    assert math.isnan(eng.value("zs", 0))

    # Scaling check: window=2000 vs window=20 over 30,000 updates must remain O(1) (not 100x slower!)
    def _bench(w: int) -> float:
        e = mod.StreamingIndicatorEngine(1)
        for nm, kd in (("s", "sma"), ("a", "atr"), ("dh", "donchian_high"), ("bu", "bb_upper"), ("z", "zscore")):
            e.register(nm, kd, window=w)
        t_start = time.perf_counter()
        for k in range(30_000):
            p = 100.0 + (k % 97) * 0.1
            e.update_bar(0, p + 1.0, p - 1.0, p, 1.0)
        return time.perf_counter() - t_start

    t_small = _bench(20)
    t_large = _bench(2000)
    assert t_large < max(t_small * 4.0, 0.5), f"StreamingIndicatorEngine appears non-O(1): w=20 took {t_small:.3f}s, w=2000 took {t_large:.3f}s"


def test_review_loader_cross_project_common_dir_isolation_and_agg_bar_hook(tmp_path: Path):
    """Switching common_dir across projects evicts colliding helper modules; on_aggregated_bar-only classes discover cleanly."""
    import struct

    from modules.quant.native.strategy_engine._runtime_results import _read_mmap_ts_bounds
    from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source

    dir_a = tmp_path / "proj_a" / "common"
    dir_b = tmp_path / "proj_b" / "common"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    (dir_a / "helper_mod.py").write_text("VAL = 11\n", encoding="utf-8")
    (dir_b / "helper_mod.py").write_text("SCALE = 2.5\n", encoding="utf-8")

    src_a = "import helper_mod\nclass StratA:\n    val = helper_mod.VAL\n    def on_bars(self, ctx, bars): pass\n"
    src_b = "import helper_mod\nclass StratB:\n    scale = helper_mod.SCALE\n    def on_tick(self, ctx, tick): pass\n"

    inst_a = instantiate_strategy_from_source(src_a, common_dir=dir_a)
    assert inst_a.val == 11
    inst_b = instantiate_strategy_from_source(src_b, common_dir=dir_b)
    assert inst_b.scale == pytest.approx(2.5)
    inst_a2 = instantiate_strategy_from_source(src_a, common_dir=dir_a)
    assert inst_a2.val == 11

    agg_only = instantiate_strategy_from_source(
        "class AggOnly:\n    def on_aggregated_bar(self, ctx, bar): pass\n"
    )
    assert hasattr(agg_only, "on_aggregated_bar")

    bad_mmap = tmp_path / "bad_rec_size.mmap"
    hdr = b"TLXMMAP2" + struct.pack("<IIQqqII", 2, 0, 1, 100, 200, 1, 32) + b"\x00" * 16
    bad_mmap.write_bytes(hdr)
    with pytest.raises(ValueError, match="record size 32"):
        _read_mmap_ts_bounds(bad_mmap)


def test_review_streaming_bollinger_zscore_large_drift_and_flat_plateau():
    """Large anchor shift followed by flat plateau or tiny oscillation stays accurate and O(1)."""
    mod = load_rust_engine()
    eng = mod.StreamingIndicatorEngine(1)
    eng.register("bbu", "bb_upper", window=20, num_std=2.0)
    eng.register("bbl", "bb_lower", window=20, num_std=2.0)
    eng.register("zs", "zscore", window=20)
    eng.update_price(0, 1_000.0, 1.0)
    for _ in range(25):
        eng.update_price(0, 100_000.0, 1.0)
    assert eng.value("bbu", 0) == pytest.approx(100_000.0, abs=1e-12)
    assert eng.value("bbl", 0) == pytest.approx(100_000.0, abs=1e-12)
    assert math.isnan(eng.value("zs", 0))

    def _bench_flat(w: int) -> float:
        e = mod.StreamingIndicatorEngine(1)
        e.register("bu", "bb_upper", window=w)
        e.register("z", "zscore", window=w)
        t0 = time.perf_counter()
        for _ in range(30_000):
            e.update_price(0, 100_000.0, 1.0)
        return time.perf_counter() - t0

    t_small = _bench_flat(20)
    t_large = _bench_flat(2000)
    assert t_large < max(t_small * 4.0, 0.5), f"Flat plateau streaming non-O(1): w=20 took {t_small:.3f}s, w=2000 took {t_large:.3f}s"
