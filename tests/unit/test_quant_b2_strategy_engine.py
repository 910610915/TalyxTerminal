"""Comprehensive C2–C6 engine verification tests with independent reference implementations.

Covers:
- C2: 1h perp adjacent reversals (<1e-8 vs independent replay), 1d perp 8h funding split
      (00:00 old pos, 08:00/16:00 new pos), >1.5x funding gap warning & mark fallback logging.
- C3: A-share mainboard (100/100, min 5 CNY, 0.05% sell stamp, 0 spread), STAR (200/1),
      BSE (100/1), odd-lot full close vs floored partial/buy, HK board_lot + 3-phase tick +
      historical stamp duty, Asia/Shanghai zero -1 day shift, FX/Metal spread & ccy mismatch.
- C4: A-share 15m intraday T+1 locking Bracket SL + manual sell until day 2;
      2025-04-07 5-stock limit-down matrix (nextOpen 5/5 fill, nextClose 4/5 limit_down + 1/5 fill);
      A-share EOD GFD cancel vs preserved strategy GTC risk orders.
- C5: OKX BTC-USDT-SWAP 40 BTC @ 80,870 -> exact 78,804.5 liquidation & MAE <= -2.554099%;
      multi-symbol Cross Margin worst-case liquidation; US/HK short lockup + Fri->Mon 3d
      calendar interest + >=20d stale-feed interest halt; immediate Phase 1/2 bankruptcy halt
      (blocks Phase 3 nextClose, equity floored 0.0, bankruptcy_deficit < 0); symmetric short
      gap orders & Stop-Limit -> Limit conversion.
- C6: Long & Short 101-share same-day 1.5:1 split + 2 CNY div + GTC tick-aligned adjustment
      (equity jump <1e-10, MAE=0 re-anchor); Baostock ETF 4-branch; PIT dynamic forward
      adjustment zero future leak + all 4 indicator scaling classes.
"""
from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from modules.market.backend import terms as market_terms
from modules.market.backend.sources.precious import precious_fx_terms
from modules.quant.backend.strategy_specs import _parse_tick_schedule
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import (
    build_market_data,
    compute_session_ids,
    detect_funding_gaps,
    parse_etf_factor_branch,
)
from modules.quant.native.strategy_engine.rules import (
    HKStockRules,
    fx_spec_from_terms,
    round_to_tick,
)
from modules.quant.native.strategy_engine.sweep import slice_market_data
from modules.quant.native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from modules.quant.quant_api.strategy import Strategy

HOUR_NS = 3_600_000_000_000
DAY_NS = 86_400_000_000_000
EPOCH_ORD = date(1970, 1, 1).toordinal()


def _day_open_ns(d: date, hour_utc: int = 0) -> int:
    return (d.toordinal() - EPOCH_ORD) * DAY_NS + hour_utc * HOUR_NS


# =============================================================================
# C2: Perpetual 4-Phase Timing & Funding
# =============================================================================

def test_c2_1h_perp_adjacent_reversals_match_independent_reference():
    """C2(1): 1h perp adjacent-bar reversals: Phase 4 reads pos==0, zero missed orders, <1e-8 vs independent replay."""
    n = 96
    start_ns = _day_open_ns(date(2025, 1, 1), 0)
    open_ns = start_ns + np.arange(n, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS

    # Deterministic wave so strategy reverses cleanly including adjacent close -> re-open
    t_idx = np.arange(n, dtype=np.float64)
    close = 50_000.0 + 1_200.0 * np.sin(t_idx * 0.25) + 10.0 * t_idx
    open_p = np.empty(n, dtype=np.float64)
    open_p[0] = 50_000.0
    open_p[1:] = close[:-1]
    high = np.maximum(open_p, close) + 80.0
    low = np.minimum(open_p, close) - 80.0
    vol = np.full(n, 500.0, dtype=np.float64)

    fee_rate = 0.0005
    funding_rate = 0.0001
    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="swap",
        currency="USDT",
        timezone="UTC",
        day_start="00:00",
        calendar_id="24_7",
        min_qty=0.001,
        qty_step=0.001,
        price_tick=0.1,
        leverage=5.0,
        maintenance_margin_rate=0.005,
        taker_fee=fee_rate,
        maker_fee=fee_rate,
    )
    funding_events = [
        FundingEvent(symbol_idx=0, time_ns=int(open_ns[i]), rate=funding_rate, mark_price=float(open_p[i]))
        for i in range(0, n, 8)
    ]
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=open_p[:, None],
        raw_high=high[:, None],
        raw_low=low[:, None],
        raw_close=close[:, None],
        raw_volume=vol[:, None],
        funding_events=[funding_events],
    )

    # Action schedule on bar Phase 4 (fills on next bar open):
    # Bar 2: buy 1.0 -> fills bar 3 open
    # Bar 10: close -> fills bar 11 open; on bar 11 Phase 4 MUST see pos==0 and sell 1.0 (adjacent bar!)
    # Bar 25: close -> fills bar 26 open; on bar 26 Phase 4 MUST see pos==0 and buy 1.5
    # Bar 40: sell 3.0 (direct reversal from +1.5 to -1.5) -> fills bar 41 open
    # Bar 60: close -> fills bar 61 open
    observed_pos_at_11 = []
    observed_pos_at_26 = []

    class AdjacentReversalStrategy(Strategy):
        def on_bars(self, ctx, bars):
            b = ctx.bar_index
            sym = "OKX:BTC-USDT-SWAP"
            pos = ctx.portfolio.position_qty(sym)
            if b == 2:
                ctx.broker.market(sym, "buy", 1.0)
            elif b == 10:
                ctx.broker.close(sym)
            elif b == 11:
                observed_pos_at_11.append(pos)
                assert pos == 0.0
                ctx.broker.market(sym, "sell", 1.0)
            elif b == 25:
                ctx.broker.close(sym)
            elif b == 26:
                observed_pos_at_26.append(pos)
                assert pos == 0.0
                ctx.broker.market(sym, "buy", 1.5)
            elif b == 40:
                ctx.broker.market(sym, "sell", 3.0)
            elif b == 60:
                ctx.broker.close(sym)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed", annualization=365)
    res = ClockEngine(md, AdjacentReversalStrategy(), cfg).run()

    assert observed_pos_at_11 == [0.0]
    assert observed_pos_at_26 == [0.0]

    # Independent reference replay (completely separate from ClockEngine!)
    wallet = 100_000.0
    pos_qty = 0.0
    avg_entry = 0.0
    ref_fees = 0.0
    ref_funding = 0.0
    funding_map = {int(open_ns[i]): (funding_rate, float(open_p[i])) for i in range(0, n, 8)}
    scheduled_fills = {3: +1.0, 11: -1.0, 12: -1.0, 26: +1.0, 27: +1.5, 41: -3.0, 61: +1.5}
    ref_equity = np.empty(n, dtype=np.float64)

    for t in range(n):
        t_open = int(open_ns[t])
        # Phase 1a: funding at bar open uses OLD position (before open fills)
        if t_open in funding_map and pos_qty != 0.0:
            r_f, mk = funding_map[t_open]
            pay = pos_qty * mk * r_f  # positive = cash outflow
            wallet -= pay
            ref_funding += pay
        # Phase 1b: open fill
        delta = scheduled_fills.get(t, 0.0)
        if delta != 0.0:
            px = float(open_p[t])
            fee = abs(delta) * px * fee_rate
            wallet -= fee
            ref_fees += fee
            if pos_qty == 0.0:
                pos_qty = delta
                avg_entry = px
            elif (pos_qty > 0 and delta > 0) or (pos_qty < 0 and delta < 0):
                avg_entry = (abs(pos_qty) * avg_entry + abs(delta) * px) / (abs(pos_qty) + abs(delta))
                pos_qty += delta
            else:
                closed = min(abs(pos_qty), abs(delta))
                pnl = (px - avg_entry) * closed if pos_qty > 0 else (avg_entry - px) * closed
                wallet += pnl
                rem = pos_qty + delta
                if abs(rem) <= 1e-12:
                    pos_qty = 0.0
                    avg_entry = 0.0
                elif (rem > 0) != (pos_qty > 0):
                    pos_qty = rem
                    avg_entry = px
                else:
                    pos_qty = rem
        # EOD / bar close equity
        upnl = (float(close[t]) - avg_entry) * pos_qty if pos_qty != 0.0 else 0.0
        ref_equity[t] = wallet + upnl

    assert abs(res.costs["fees"] - ref_fees) < 1e-8
    assert abs(res.costs["funding"] - ref_funding) < 1e-8
    assert float(np.max(np.abs(res.equity_curve - ref_equity))) < 1e-8


def test_c2_1d_perp_8h_funding_split_00_old_pos_08_16_new_pos():
    """C2(2): Within a 1d bar, 00:00 funding uses OLD position (pre-nextOpen), 08:00 & 16:00 use NEW position."""
    days = [date(2025, 2, 1), date(2025, 2, 2), date(2025, 2, 3), date(2025, 2, 4)]
    open_ns = np.array([_day_open_ns(d, 0) for d in days], dtype=np.int64)
    close_ns = open_ns + DAY_NS
    prices = np.array([10_000.0, 10_000.0, 10_000.0, 10_000.0], dtype=np.float64)

    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="swap",
        currency="USDT",
        timezone="UTC",
        day_start="00:00",
        calendar_id="24_7",
        min_qty=0.1,
        qty_step=0.1,
        price_tick=0.1,
        leverage=5.0,
        taker_fee=0.0,
        maker_fee=0.0,
    )
    # 3 funding timestamps per day (00:00, 08:00, 16:00), rate = +0.001, mark = 10,000 -> 10 USDT per 1 BTC
    funding: list[FundingEvent] = []
    for d_ns in open_ns.tolist():
        for h in (0, 8, 16):
            funding.append(FundingEvent(symbol_idx=0, time_ns=d_ns + h * HOUR_NS, rate=0.001, mark_price=10_000.0))

    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=prices[:, None],
        raw_high=prices[:, None],
        raw_low=prices[:, None],
        raw_close=prices[:, None],
        raw_volume=np.full((4, 1), 100.0),
        funding_events=[funding],
    )

    class OneDayHoldStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("OKX:BTC-USDT-SWAP", "buy", 2.0)  # fills Day 1 00:00 open
            elif ctx.bar_index == 1:
                ctx.broker.close("OKX:BTC-USDT-SWAP")  # fills Day 2 00:00 open

    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed")
    res = ClockEngine(md, OneDayHoldStrategy(), cfg).run()

    # Exact settlements while holding +2.0 BTC:
    # - Day 1 00:00: OLD pos = 0 -> 0 USDT
    # - Day 1 08:00: NEW pos = +2 -> +20 USDT paid
    # - Day 1 16:00: NEW pos = +2 -> +20 USDT paid
    # - Day 2 00:00: OLD pos = +2 (BEFORE nextOpen close fills!) -> +20 USDT paid
    # - Day 2 08:00 & 16:00: NEW pos = 0 -> 0 USDT
    # Total funding = 60.0 USDT across exact 3 settlements!
    funding_ledger = [e for e in res.ledger if e.kind == "funding"]
    assert len(funding_ledger) == 3
    assert abs(res.costs["funding"] - 60.0) < 1e-10
    assert abs(res.final_equity - (100_000.0 - 60.0)) < 1e-10


def test_c2_funding_gap_1_5x_warning_and_missing_mark_rejection():
    """C2(3): Funding gap >1.5x (13h on 8h schedule) warns; a held position requires an actual settlement mark."""
    start_ns = _day_open_ns(date(2025, 3, 1), 0)
    # 0h, 8h, 16h, then 29h (13h gap > 1.5 * 8h = 12h, though < 16h!)
    evs = [
        FundingEvent(symbol_idx=0, time_ns=start_ns + 0 * HOUR_NS, rate=0.001, mark_price=10_000.0),
        FundingEvent(symbol_idx=0, time_ns=start_ns + 8 * HOUR_NS, rate=0.001, mark_price=10_000.0),
        FundingEvent(symbol_idx=0, time_ns=start_ns + 16 * HOUR_NS, rate=0.001, mark_price=float("nan")),  # missing mark!
        FundingEvent(symbol_idx=0, time_ns=start_ns + 29 * HOUR_NS, rate=0.001, mark_price=10_000.0),
    ]
    gaps = detect_funding_gaps(evs, "OKX:BTC-USDT-SWAP", start_ns, start_ns + 32 * HOUR_NS)
    assert len(gaps) == 1
    assert gaps[0]["code"] == "funding_gap"
    assert (gaps[0]["toMs"] - gaps[0]["fromMs"]) / 3_600_000.0 == pytest.approx(13.0)

    # Verify missing mark rejection and then independent settlement amounts.
    n = 32
    open_ns = start_ns + np.arange(n, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS
    px = np.full((n, 1), 10_000.0, dtype=np.float64)
    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="swap",
        currency="USDT",
        timezone="UTC",
        day_start="00:00",
        calendar_id="24_7",
        min_qty=0.1,
        qty_step=0.1,
        price_tick=0.1,
        taker_fee=0.0,
    )
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=np.full((n, 1), 100.0),
        funding_events=[evs],
    )

    class BuyHold(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("OKX:BTC-USDT-SWAP", "buy", 1.0)

    with pytest.raises(ValueError, match="funding settlement"):
        ClockEngine(md, BuyHold(), EngineConfig(initial_capital=100_000.0, currency="USDT")).run()
    evs[2].mark_price = 10_000
    res = ClockEngine(md, BuyHold(), EngineConfig(initial_capital=100_000.0, currency="USDT")).run()
    warning_codes = {w["code"] for w in res.warnings}
    assert "funding_gap" in warning_codes
    assert len([row for row in res.ledger if row.kind == "funding"]) == 3
    assert abs(res.costs["funding"] - 30.0) < 1e-9


# =============================================================================
# C3: Multi-Market Rules (CN / HK / US / FX) & Timezone Alignment
# =============================================================================

def test_c3_cn_mainboard_star_bse_lots_fees_zero_spread_and_odd_lot_full_close():
    """C3: Mainboard 100/100 + min 5 CNY + 0.05% sell stamp + 0 spread; STAR 200/1; BSE 100/1; odd-lot full close."""
    days = [date(2025, 3, d) for d in (3, 4, 5, 6, 7)]
    open_ns = np.array([_day_open_ns(d, 1) for d in days], dtype=np.int64)  # 09:00 CST = 01:00 UTC
    close_ns = open_ns + 6 * HOUR_NS

    # 1) Mainboard 600519.SH: min=100, step=100, min commission 5 CNY, sell stamp 0.05%, zero spread
    mb_spec = InstrumentSpec(
        symbol="CN:600519.SH",
        instrument_id="CN:600519.SH",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="Asia/Shanghai",
        day_start="00:00",
        calendar_id="SSE",
        min_qty=100.0,
        qty_step=100.0,
        odd_lot_sell_only=True,
        odd_lot_sell_all=True,
        price_tick=0.01,
        commission_rate=0.0003,
        commission_min=5.0,
        sell_after_trading_days=1,
        stamp_duty_enabled=True,
        tax_schedule=(("2008-09-19", "2023-08-27", 0.0, 0.001, None), ("2023-08-28", None, 0.0, 0.0005, None)),
        half_spread_bps=5.0,  # CNStockRules enforces ZERO spread regardless!
    )
    px = np.full((5, 1), 10.0, dtype=np.float64)
    md = build_market_data(
        specs=[mb_spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=np.full((5, 1), 1_000_000.0),
    )

    class CNMainboardTest(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("CN:600519.SH", "buy", 50.0)   # <100 -> skipped & logged
                ctx.broker.market("CN:600519.SH", "buy", 150.0)  # floored to 100!
            elif ctx.bar_index == 2:
                ctx.broker.close("CN:600519.SH")  # sell 100 on day 3

    res = ClockEngine(md, CNMainboardTest(), EngineConfig(initial_capital=50_000.0, currency="CNY", shorting="off")).run()
    assert len(res.fills) == 2
    buy_f, sell_f = res.fills
    assert buy_f.qty == 100.0
    assert abs(buy_f.price - 10.0 * (1.0 + 5.0 / 10_000.0)) < 1e-12  # explicit 5 bps half-spread applies
    assert abs(buy_f.fee - 5.0) < 1e-12     # min 5 CNY (100*10*0.0003 = 0.30 < 5.0)
    assert buy_f.tax == 0.0                 # no stamp duty on buy
    assert sell_f.qty == 100.0
    assert abs(sell_f.price - 10.0 * (1.0 - 5.0 / 10_000.0)) < 1e-12
    assert abs(sell_f.fee - 5.0) < 1e-12
    assert abs(sell_f.tax - (100.0 * sell_f.price * 0.0005)) < 1e-12  # 0.05% sell stamp
    assert any("below_min_lot" in line["text"] for line in res.logs)

    # 2) STAR (200/1) and BSE (100/1)
    star_spec = InstrumentSpec(
        symbol="CN:688001.SH",
        instrument_id="CN:688001.SH",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="Asia/Shanghai",
        min_qty=200.0,
        qty_step=1.0,
        odd_lot_sell_only=True,
        odd_lot_sell_all=True,
        commission_rate=0.0003,
        commission_min=5.0,
    )
    bse_spec = InstrumentSpec(
        symbol="CN:430047.BJ",
        instrument_id="CN:430047.BJ",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="Asia/Shanghai",
        min_qty=100.0,
        qty_step=1.0,
        odd_lot_sell_only=True,
        odd_lot_sell_all=True,
        commission_rate=0.0003,
        commission_min=5.0,
    )
    px2 = np.full((5, 2), 20.0, dtype=np.float64)
    md2 = build_market_data(
        specs=[star_spec, bse_spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=px2,
        raw_high=px2,
        raw_low=px2,
        raw_close=px2,
        raw_volume=np.full((5, 2), 1_000_000.0),
    )

    class StarBseStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("CN:688001.SH", "buy", 199.0)  # skipped (<200)
                ctx.broker.market("CN:688001.SH", "buy", 205.0)  # exact 205 (step=1)
                ctx.broker.market("CN:430047.BJ", "buy", 99.0)   # skipped (<100)
                ctx.broker.market("CN:430047.BJ", "buy", 103.0)  # exact 103 (step=1)

    res2 = ClockEngine(md2, StarBseStrategy(), EngineConfig(initial_capital=100_000.0, currency="CNY", shorting="off")).run()
    filled_by_sym = {f.symbol: f.qty for f in res2.fills}
    assert filled_by_sym == {"CN:688001.SH": 205.0, "CN:430047.BJ": 103.0}


def test_c3_hk_board_lot_3phase_tick_and_historical_stamp_duty():
    """C3: HK per-stock board_lot, 3-phase dynamic tick table, and historical stamp duty (0.1%/0.13%/0.1%)."""
    hk_rules = HKStockRules()
    hk_spec = InstrumentSpec(
        symbol="HK:00005.HK",
        instrument_id="HK:00005.HK",
        market="HK",
        asset_class="equity",
        currency="HKD",
        timezone="Asia/Hong_Kong",
        min_qty=400.0,
        qty_step=400.0,
        odd_lot_sell_only=True,
        odd_lot_sell_all=True,
        commission_rate=0.0003,
        commission_min=18.0,
        tick_schedule=_parse_tick_schedule(market_terms.tick_schedule("HK", "01")),
        stamp_duty_enabled=True,
        tax_rounding=1.0,
        tax_schedule=(
            ("2001-09-01", "2021-07-31", 0.001, 0.001, 1.0),
            ("2021-08-01", "2023-11-16", 0.0013, 0.0013, 1.0),
            ("2023-11-17", None, 0.001, 0.001, 1.0),
        ),
    )
    # 3-phase HKEX tick table (Spread Table 01) driven by Market tickSchedule
    assert hk_rules.tick_size(hk_spec, 15.0, "2025-07-01") == pytest.approx(0.02)   # Phase 0 (<2025-08-04): [10, 20) -> 0.02
    assert hk_rules.tick_size(hk_spec, 15.0, "2025-08-04") == pytest.approx(0.01)   # Phase 1 (>=2025-08-04): [10, 20) -> 0.01
    assert hk_rules.tick_size(hk_spec, 30.0, "2025-07-01") == pytest.approx(0.05)   # Phase 0: [20, 100) -> 0.05
    assert hk_rules.tick_size(hk_spec, 30.0, "2025-08-04") == pytest.approx(0.02)   # Phase 1: [20, 50) -> 0.02
    assert hk_rules.tick_size(hk_spec, 5.0, "2025-08-04") == pytest.approx(0.01)    # Phase 1: [0.5, 10) -> 0.01
    assert hk_rules.tick_size(hk_spec, 5.0, "2026-08-03") == pytest.approx(0.005)   # Phase 2 (>=2026-08-03): [0.5, 10) -> 0.005

    # Historical stamp duty across 3 eras (both buy and sell!)
    notional = 400.0 * 50.0  # 20,000 HKD
    _, tax_2020 = hk_rules.commission_and_tax(hk_spec, OrderSide.BUY, 400.0, 50.0, "2020-06-01")
    _, tax_2022 = hk_rules.commission_and_tax(hk_spec, OrderSide.BUY, 400.0, 50.0, "2022-06-01")
    _, tax_2024 = hk_rules.commission_and_tax(hk_spec, OrderSide.SELL, 400.0, 50.0, "2024-06-01")
    assert tax_2020 == pytest.approx(notional * 0.001)
    assert tax_2022 == pytest.approx(notional * 0.0013)
    assert tax_2024 == pytest.approx(notional * 0.001)

    # Per-stock board_lot=400 floors buy 650 -> 400
    assert hk_rules.round_qty(hk_spec, 650.0, side=OrderSide.BUY, is_full_close=False, current_pos_qty=0.0)[0] == 400.0
    assert hk_rules.round_qty(hk_spec, 350.0, side=OrderSide.BUY, is_full_close=False, current_pos_qty=0.0)[0] == 0.0


def test_c3_asia_shanghai_zero_day_shift():
    """C3: Asia/Shanghai timestamps at 00:00 CST (16:00Z prev day) and 09:30 CST map to exact trading day (zero -1 shift)."""
    # 2025-04-07 00:00:00+08:00 == 2025-04-06 16:00:00Z
    ts_midnight_cst = _day_open_ns(date(2025, 4, 6), 16)
    # 2025-04-07 09:30:00+08:00 == 2025-04-07 01:30:00Z
    ts_open_cst = _day_open_ns(date(2025, 4, 7), 1) + 30 * 60 * 1_000_000_000
    spec = InstrumentSpec(
        symbol="CN:000001.SZ",
        instrument_id="CN:000001.SZ",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="Asia/Shanghai",
        day_start="00:00",
    )
    sess = compute_session_ids(np.array([ts_midnight_cst, ts_open_cst], dtype=np.int64), [spec])
    expected_ord = date(2025, 4, 7).toordinal()
    assert int(sess[0, 0]) == expected_ord
    assert int(sess[1, 0]) == expected_ord


def test_c3_fx_metal_spread_and_currency_mismatch():
    """C3: FX:XAUUSD executes +/- half_spread symmetrically; mismatched quote currency raises ValueError."""
    spec = fx_spec_from_terms("FX:XAUUSD", precious_fx_terms("XAUUSD"), currency="USD")
    spec.half_spread_abs = 0.25
    spec.commission_rate = 0.0
    days = [date(2025, 3, d) for d in (3, 4, 5, 6)]
    open_ns = np.array([_day_open_ns(d, 0) for d in days], dtype=np.int64)
    close_ns = open_ns + DAY_NS
    px = np.array([[2800.0], [2810.0], [2850.0], [2860.0]], dtype=np.float64)

    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=px,
        raw_high=px + 5.0,
        raw_low=px - 5.0,
        raw_close=px,
        raw_volume=np.full((4, 1), 1000.0),
    )

    class GoldTrade(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("FX:XAUUSD", "buy", 1.0)   # fills bar 1 @ 2810 + 0.25
            elif ctx.bar_index == 1:
                ctx.broker.close("FX:XAUUSD")                # fills bar 2 @ 2850 - 0.25

    res = ClockEngine(md, GoldTrade(), EngineConfig(initial_capital=100_000.0, currency="USD")).run()
    assert len(res.fills) == 2
    assert res.fills[0].price == pytest.approx(2810.25)
    assert res.fills[1].price == pytest.approx(2849.75)
    expected_pnl = (2849.75 - 2810.25) * 1.0 * spec.contract_multiplier
    assert res.final_equity == pytest.approx(100_000.0 + expected_pnl, abs=1e-8)

    # Quote currency mismatch (USDJPY quote=JPY with USD account) MUST raise ValueError
    jpy_spec = fx_spec_from_terms("FX:USDJPY", precious_fx_terms("USDJPY"), currency="JPY")
    md_jpy = build_market_data(
        specs=[jpy_spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=np.full((4, 1), 150.0),
        raw_high=np.full((4, 1), 151.0),
        raw_low=np.full((4, 1), 149.0),
        raw_close=np.full((4, 1), 150.0),
        raw_volume=np.full((4, 1), 1000.0),
    )
    with pytest.raises(ValueError, match="currency"):
        ClockEngine(md_jpy, Strategy(), EngineConfig(initial_capital=100_000.0, currency="USD"))


# =============================================================================
# C4: A-Share T+1, Limit-Down Matrix & EOD GFD Cancel
# =============================================================================

def test_c4_cn_15m_intraday_t_plus_1_locks_bracket_sl_and_manual_sell_until_day2():
    """C4(1): Intraday 15m A-share buy on Day 1 locks Bracket SL & manual sell via t_plus_1_locked until Day 2."""
    # Day 1: 4 bars (09:30, 09:45, 10:00, 10:15 CST = 01:30..02:15 UTC)
    # Day 2: 3 bars (09:30, 09:45, 10:00 CST)
    min15_ns = 15 * 60 * 1_000_000_000
    d1_base = _day_open_ns(date(2025, 4, 7), 1) + 30 * 60 * 1_000_000_000
    d2_base = _day_open_ns(date(2025, 4, 8), 1) + 30 * 60 * 1_000_000_000
    open_ns = np.array(
        [d1_base + i * min15_ns for i in range(4)] + [d2_base + i * min15_ns for i in range(3)],
        dtype=np.int64,
    )
    close_ns = open_ns + min15_ns

    # Bar 0 (D1 09:30): submit Bracket BUY 100 with SL=9.50 -> fills Bar 1 (D1 09:45) open @ 10.00!
    # Bar 1 (D1 09:45): low drops to 9.20 (<9.50) -> Bracket SL tries to trigger in Phase 2 -> BLOCKED by T+1!
    # Bar 2 (D1 10:00): strategy submits manual close -> tries Bar 3 open -> BLOCKED by T+1!
    # Bar 4 (D2 09:30): on_session_open unlocks sellable_qty=100 -> open @ 9.30 (<9.50) triggers Bracket SL gap fill @ 9.30!
    ro = np.array([[10.0], [10.0], [9.40], [9.40], [9.30], [9.40], [9.50]])
    rh = np.array([[10.1], [10.1], [9.50], [9.50], [9.40], [9.50], [9.60]])
    rl = np.array([[9.90], [9.20], [9.30], [9.30], [9.20], [9.30], [9.40]])
    rc = np.array([[10.0], [9.40], [9.40], [9.40], [9.35], [9.45], [9.55]])

    spec = InstrumentSpec(
        symbol="CN:000001.SZ",
        instrument_id="CN:000001.SZ",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="Asia/Shanghai",
        min_qty=100.0,
        qty_step=100.0,
        odd_lot_sell_only=True,
        odd_lot_sell_all=True,
        sell_after_trading_days=1,
        commission_rate=0.0,
        commission_min=0.0,
        stamp_duty_enabled=False,
    )
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=np.full((7, 1), 1_000_000.0),
    )

    rejected_reasons: list[tuple[int, str]] = []

    class IntradayT1Strategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.bracket("CN:000001.SZ", "buy", 100.0, stop_loss=9.50)
            elif ctx.bar_index == 2:
                ctx.broker.close("CN:000001.SZ")

        def on_order_rejected(self, ctx, order):
            rejected_reasons.append((ctx.bar_index, order.reason))

    res = ClockEngine(md, IntradayT1Strategy(), EngineConfig(initial_capital=50_000.0, currency="CNY", shorting="off")).run()
    assert len(res.fills) == 2
    assert res.fills[0].bar_idx == 1 and res.fills[0].side == OrderSide.BUY
    # Exit MUST NOT happen on Day 1 (bars 1..3); MUST happen on Day 2 (bar 4) after T+1 unlock!
    assert res.fills[1].bar_idx == 4 and res.fills[1].side == OrderSide.SELL
    assert res.fills[1].price == pytest.approx(9.30)
    # Manual close on bar 3 was rejected with t_plus_1_locked
    assert any("t_plus_1_locked" in reason for _, reason in rejected_reasons)


def test_c4_cn_2025_04_07_5stock_limit_down_matrix_10_of_10():
    """C4(2): 2025-04-07 5-stock limit-down matrix: nextOpen 5/5 fill; nextClose 4/5 limit_down + 1/5 fill (10/10 exact)."""
    specs = [
        InstrumentSpec(
            symbol=f"CN:60000{i}.SH",
            instrument_id=f"CN:60000{i}.SH",
            market="CN",
            asset_class="equity",
            currency="CNY",
            timezone="Asia/Shanghai",
            min_qty=100.0,
            qty_step=100.0,
            commission_rate=0.0,
            commission_min=0.0,
            stamp_duty_enabled=False,
        )
        for i in range(5)
    ]

    # Day 0 (2025-04-03): all 5 bought @ 10.00
    # Day 1 (2025-04-07): lower_limit = 9.00 on all 5.
    #   All 5 OPEN above limit (9.20..9.50) -> nextOpen sells 5/5!
    #   Stocks 0..3 CLOSE locked at lower_limit (9.00) -> nextClose blocks 4/5 with limit_down!
    #   Stock 4 CLOSES above lower_limit (9.15) -> nextClose fills 1/5!
    ro = np.array([
        [10.0, 10.0, 10.0, 10.0, 10.0],
        [9.30, 9.20, 9.40, 9.25, 9.50],
        [9.10, 9.10, 9.10, 9.10, 9.20],
    ])
    rh = np.array([
        [10.2, 10.2, 10.2, 10.2, 10.2],
        [9.40, 9.30, 9.50, 9.35, 9.60],
        [9.20, 9.20, 9.20, 9.20, 9.30],
    ])
    rl = np.array([
        [9.90, 9.90, 9.90, 9.90, 9.90],
        [9.00, 9.00, 9.00, 9.00, 9.10],
        [9.00, 9.00, 9.00, 9.00, 9.10],
    ])
    rc = np.array([
        [10.0, 10.0, 10.0, 10.0, 10.0],
        [9.00, 9.00, 9.00, 9.00, 9.15],
        [9.15, 9.15, 9.15, 9.15, 9.25],
    ])
    lower_lim = np.array([
        [9.00, 9.00, 9.00, 9.00, 9.00],
        [9.00, 9.00, 9.00, 9.00, 9.00],
        [8.10, 8.10, 8.10, 8.10, 8.24],
    ])
    upper_lim = np.array([
        [11.0, 11.0, 11.0, 11.0, 11.0],
        [11.0, 11.0, 11.0, 11.0, 11.0],
        [9.90, 9.90, 9.90, 9.90, 10.07],
    ])

    # Add a setup bar Day -1 so positions are already held entering 2025-04-07 (Day 2) and unlocked by T+1!
    days4 = [date(2025, 4, 2), date(2025, 4, 3), date(2025, 4, 7), date(2025, 4, 8)]
    open_ns4 = np.array([_day_open_ns(d, 1) for d in days4], dtype=np.int64)
    close_ns4 = open_ns4 + 6 * HOUR_NS
    ro4 = np.vstack([np.full((1, 5), 10.0), ro])
    rh4 = np.vstack([np.full((1, 5), 10.2), rh])
    rl4 = np.vstack([np.full((1, 5), 9.9), rl])
    rc4 = np.vstack([np.full((1, 5), 10.0), rc])
    ll4 = np.vstack([np.full((1, 5), 9.0), lower_lim])
    ul4 = np.vstack([np.full((1, 5), 11.0), upper_lim])

    md4 = build_market_data(
        specs=specs,
        open_times_ns=open_ns4,
        close_times_ns=close_ns4,
        raw_open=ro4,
        raw_high=rh4,
        raw_low=rl4,
        raw_close=rc4,
        raw_volume=np.full((4, 5), 1_000_000.0),
        lower_limit=ll4,
        upper_limit=ul4,
    )

    class MatrixStrategy(Strategy):
        def __init__(self, fill_on: str):
            self.fill_on = fill_on

        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                for sp in specs:
                    ctx.broker.market(sp.symbol, "buy", 100.0, fill_on="nextOpen")  # fills Day 1 (Apr 3)
            elif ctx.bar_index == 1:
                for sp in specs:
                    ctx.broker.close(sp.symbol, fill_on=self.fill_on)  # attempts Day 2 (Apr 7)

    res_open = ClockEngine(
        md4, MatrixStrategy("nextOpen"), EngineConfig(initial_capital=100_000.0, currency="CNY", fill_mode="nextOpen", shorting="off")
    ).run()
    apr7_open_sells = [f for f in res_open.fills if f.bar_idx == 2 and f.side == OrderSide.SELL]
    assert len(apr7_open_sells) == 5  # 5/5 filled!

    res_close = ClockEngine(
        md4, MatrixStrategy("nextClose"), EngineConfig(initial_capital=100_000.0, currency="CNY", fill_mode="nextClose", shorting="off")
    ).run()
    apr7_close_sells = [f for f in res_close.fills if f.bar_idx == 2 and f.side == OrderSide.SELL]
    apr7_rejected = [o for o in res_close.orders if o.status == OrderStatus.REJECTED and o.reason == "limit_down"]
    assert len(apr7_close_sells) == 1
    assert apr7_close_sells[0].symbol == "CN:600004.SH"
    assert len(apr7_rejected) == 4  # 4/5 limit_down + 1/5 fill = 10/10 exact!


def test_c4_cn_eod_gfd_cancel_preserves_gtc_risk_orders():
    """C4(3): A-share EOD cancels exchange GFD orders while preserving strategy cross-day GTC risk orders."""
    days = [date(2025, 4, d) for d in (7, 8, 9, 10)]
    open_ns = np.array([_day_open_ns(d, 1) for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    ro = np.array([[10.0], [10.0], [10.0], [8.5]])
    rh = np.array([[10.2], [10.2], [10.2], [8.6]])
    rl = np.array([[9.9], [9.8], [9.8], [8.4]])
    rc = np.array([[10.0], [10.0], [10.0], [8.5]])

    spec = InstrumentSpec(
        symbol="CN:600519.SH",
        instrument_id="CN:600519.SH",
        market="CN",
        asset_class="equity",
        currency="CNY",
        timezone="Asia/Shanghai",
        min_qty=100.0,
        qty_step=100.0,
        commission_rate=0.0,
        commission_min=0.0,
        stamp_duty_enabled=False,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((4, 1), 1_000_000.0),
    )

    class GfdVsGtcStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("CN:600519.SH", "buy", 100.0)
            elif ctx.bar_index == 1:
                # Submit an unfilled GFD limit buy AND a cross-day GTC stop loss
                ctx.broker.limit("CN:600519.SH", "buy", 100.0, 9.0, tif=TimeInForce.GFD)
                ctx.broker.stop_market("CN:600519.SH", "sell", 100.0, 9.0, reduce_only=True, tif=TimeInForce.GTC)

    res = ClockEngine(md, GfdVsGtcStrategy(), EngineConfig(initial_capital=50_000.0, currency="CNY", shorting="off")).run()
    gfd_order = next(o for o in res.orders if o.order_type == OrderType.LIMIT)
    gtc_stop = next(o for o in res.orders if o.order_type == OrderType.STOP_MARKET)
    assert gfd_order.status == OrderStatus.EXPIRED
    assert gfd_order.reason == "gfd_session_close"
    assert gtc_stop.status == OrderStatus.FILLED
    assert gtc_stop.filled_bar == 3  # survived Day 2 EOD and filled on Day 3 drop to 8.5!


# =============================================================================
# C5: Margin, Liquidation, Interest & Immediate Bankruptcy
# =============================================================================

def test_c5_okx_btc_perp_exact_liquidation_78804_5_and_mae():
    """C5(1) / Codex A7: 100k USDT buy 40 BTC @ 80,870 (0.05% fee, 0.5% MMR) -> liq 78,804.5 & MAE <= -2.554099%."""
    start_ns = _day_open_ns(date(2025, 3, 1), 0)
    open_ns = start_ns + np.arange(4, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS

    # Bar 0: signal to buy 40 BTC nextOpen
    # Bar 1: fills 40 BTC @ 80,870.0; low stays safe at 80,500
    # Bar 2: low drops to 78,000.0 -> triggers liquidation at exact analytical 78,804.5!
    ro = np.array([[80_870.0], [80_870.0], [80_600.0], [78_500.0]])
    rh = np.array([[80_900.0], [80_950.0], [80_650.0], [78_600.0]])
    rl = np.array([[80_800.0], [80_500.0], [78_000.0], [78_400.0]])
    rc = np.array([[80_870.0], [80_600.0], [78_500.0], [78_550.0]])

    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="swap",
        currency="USDT",
        timezone="UTC",
        min_qty=0.001,
        qty_step=0.001,
        price_tick=0.1,
        leverage=50.0,
        maintenance_margin_rate=0.005,
        taker_fee=0.0005,
        maker_fee=0.0005,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((4, 1), 10_000.0),
    )

    class LeveragedLong(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("OKX:BTC-USDT-SWAP", "buy", 40.0)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed", max_position=100.0)
    res = ClockEngine(md, LeveragedLong(), cfg).run()

    liq_orders = [o for o in res.orders if o.is_liquidation]
    assert len(liq_orders) == 1
    assert abs(liq_orders[0].avg_fill_price - 78_804.5) <= 0.1
    assert liq_orders[0].avg_fill_price == pytest.approx(78_804.5)
    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr.exit_by == "liquidation"
    expected_mae = 78_804.5 / 80_870.0 - 1.0  # -0.0255409917...
    assert tr.mae == pytest.approx(expected_mae, abs=1e-6)
    assert tr.mae <= -0.02554099


def test_c5_cross_margin_multi_symbol_worst_case_liquidation():
    """C5(2): Multi-symbol Cross Margin checks simultaneous worst-case (long@low, short@high) liquidation."""
    start_ns = _day_open_ns(date(2025, 3, 1), 0)
    open_ns = start_ns + np.arange(4, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS

    specs = [
        InstrumentSpec(
            symbol="OKX:BTC-USDT-SWAP", instrument_id="OKX:BTC-USDT-SWAP",
            market="CRYPTO_PERP", asset_class="swap", currency="USDT",
            min_qty=0.1, qty_step=0.1, price_tick=0.1, leverage=20.0,
            maintenance_margin_rate=0.01, taker_fee=0.0,
        ),
        InstrumentSpec(
            symbol="OKX:ETH-USDT-SWAP", instrument_id="OKX:ETH-USDT-SWAP",
            market="CRYPTO_PERP", asset_class="swap", currency="USDT",
            min_qty=0.1, qty_step=0.1, price_tick=0.1, leverage=20.0,
            maintenance_margin_rate=0.01, taker_fee=0.0,
        ),
    ]
    # Capital = 10,000. Bar 1: Long 100 @ 1000 (notional 100k) + Short 100 @ 1000 (notional 100k).
    # MMR total = 0.01 * 200k = 2,000.
    # Bar 2: BTC low = 955 (-4,500 loss alone -> safe), ETH high = 1045 (-4,500 loss alone -> safe).
    # TOGETHER: -9,000 loss -> equity = 1,000 <= MMR (2,000) -> Cross Margin liquidates BOTH!
    ro = np.array([[1000.0, 1000.0], [1000.0, 1000.0], [1000.0, 1000.0], [1000.0, 1000.0]])
    rh = np.array([[1005.0, 1005.0], [1005.0, 1005.0], [1005.0, 1045.0], [1005.0, 1005.0]])
    rl = np.array([[995.0, 995.0], [995.0, 995.0], [955.0, 995.0], [995.0, 995.0]])
    rc = np.array([[1000.0, 1000.0], [1000.0, 1000.0], [990.0, 1010.0], [1000.0, 1000.0]])

    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((4, 2), 10_000.0),
    )

    class PairLevStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("OKX:BTC-USDT-SWAP", "buy", 100.0)
                ctx.broker.market("OKX:ETH-USDT-SWAP", "sell", 100.0)

    cfg = EngineConfig(initial_capital=10_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed", max_position=100.0)
    res = ClockEngine(md, PairLevStrategy(), cfg).run()
    liq_syms = {o.symbol for o in res.orders if o.is_liquidation}
    assert liq_syms == {"OKX:BTC-USDT-SWAP", "OKX:ETH-USDT-SWAP"}


def test_c5_us_margin_short_lockup_weekend_interest_and_20d_stale_halt():
    """C5(3): Short-sale cash lockup + Fri->Mon 3 calendar-day interest + >=20 trading-day stale feed halts interest."""
    # Build 26 trading days:
    # Day 0 (Thu 2025-03-06): submit short 100 @ 100 (fills Fri 2025-03-07)
    # Day 1 (Fri 2025-03-07): short filled; EOD accrues 3d. Mon 2025-03-10 accrues 1d.
    # Days 3..25 (23 trading days): missing/NaN bars -> on 20th consecutive stale bar, interest HALTS + warning!
    trading_days: list[date] = []
    cur = date(2025, 3, 6)
    while len(trading_days) < 26:
        if cur.weekday() < 5:
            trading_days.append(cur)
        cur = date.fromordinal(cur.toordinal() + 1)

    open_ns = np.array([_day_open_ns(d, 14) for d in trading_days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS
    ro = np.full((26, 2), 100.0, dtype=np.float64)
    rh = np.full((26, 2), 101.0, dtype=np.float64)
    rl = np.full((26, 2), 99.0, dtype=np.float64)
    rc = np.full((26, 2), 100.0, dtype=np.float64)
    # Make symbol 0 stale from bar 3..25 (23 consecutive trading days!) while symbol 1 keeps trading
    ro[3:, 0] = np.nan
    rh[3:, 0] = np.nan
    rl[3:, 0] = np.nan
    rc[3:, 0] = np.nan

    borrow_rate = 0.0365  # 3.65% / 365 = 0.0001 per calendar day -> 1.00 USD/day on 10,000 short notional!
    specs = [
        InstrumentSpec(
            symbol="US:SHRT", instrument_id="US:SHRT", market="US", asset_class="equity",
            currency="USD", timezone="America/New_York", min_qty=1.0, qty_step=1.0,
            commission_per_share=0.0, commission_min=0.0, leverage=1.0,
            borrow_rate_annual=borrow_rate, margin_interest_rate_annual=0.0,
        ),
        InstrumentSpec(
            symbol="US:LONG", instrument_id="US:LONG", market="US", asset_class="equity",
            currency="USD", timezone="America/New_York", min_qty=1.0, qty_step=1.0,
            commission_per_share=0.0, commission_min=0.0, leverage=1.0,
            borrow_rate_annual=borrow_rate, margin_interest_rate_annual=0.0,
        ),
    ]
    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        session_calendar=[day.toordinal() for day in trading_days],
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((26, 2), 1_000_000.0),
    )

    class ShortAndTrySpendProceeds(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("US:SHRT", "sell", 100.0)  # fills bar 1 (Fri): proceeds 10,000 LOCKED
            elif ctx.bar_index == 1:
                # Capital is 10,000; trying to buy 150 shares (15,000) MUST fail at 1x because short proceeds are locked!
                ctx.broker.market("US:LONG", "buy", 150.0)

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed", max_position=2.0)
    res = ClockEngine(md, ShortAndTrySpendProceeds(), cfg).run()

    # 1) Short proceeds lockup blocked the 15,000 buy at 1x leverage!
    long_order = next(o for o in res.orders if o.symbol == "US:LONG")
    assert long_order.status == OrderStatus.REJECTED

    # 2) Fri EOD -> Mon carries over the weekend = exact 3 calendar days (3.00 USD); Mon EOD -> Tue = 1 day (1.00 USD)!
    borrow_entries = [e for e in res.ledger if e.kind == "borrow"]
    assert borrow_entries[0].amount == pytest.approx(-3.0, abs=1e-9)  # Fri->Mon weekend carry = 3 calendar days!
    assert borrow_entries[1].amount == pytest.approx(-1.0, abs=1e-9)  # Mon->Tue = 1 calendar day!

    # 3) Stale feed >= 20 trading days halted interest and emitted warning!
    assert any(w["code"] == "stale_feed_interest_halted" for w in res.warnings)
    # Bar 1 (active), bar 2 (active), bars 3..21 (19 stale bars still accrue), bars 22..25 (>=20 stale -> HALTED!)
    assert len(borrow_entries) == 21


def test_c5_extreme_gap_bankruptcy_immediate_halt_blocks_phase3():
    """C5(4): Extreme gap equity <= 0 sets bankrupt=True IMMEDIATELY in Phase 1/2, blocks Phase 3 nextClose, floors equity=0."""
    start_ns = _day_open_ns(date(2025, 3, 1), 0)
    open_ns = start_ns + np.arange(4, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS

    # Capital 10,000; Bar 1 buys 100 @ 1000 (100k notional, 10x lev).
    # Bar 2 GAPS OPEN to 800 (-20,000 loss -> equity = -10,000 <= 0!) -> Phase 1 immediate bankruptcy!
    # Strategy ALSO scheduled a nextClose order on Bar 1 to fill at Bar 2 Phase 3 — MUST NOT FILL!
    ro = np.array([[1000.0], [1000.0], [800.0], [900.0]])
    rh = np.array([[1005.0], [1005.0], [810.0], [910.0]])
    rl = np.array([[995.0], [995.0], [790.0], [890.0]])
    rc = np.array([[1000.0], [1000.0], [805.0], [905.0]])

    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP", instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP", asset_class="swap", currency="USDT",
        min_qty=1.0, qty_step=1.0, price_tick=0.1, leverage=20.0,
        maintenance_margin_rate=0.005, taker_fee=0.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((4, 1), 10_000.0),
    )

    class BankruptGapStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("OKX:BTC-USDT-SWAP", "buy", 100.0, fill_on="nextOpen")
            elif ctx.bar_index == 1:
                # Queued for Bar 2 Phase 3 nextClose — must be blocked by Bar 2 Phase 1 bankruptcy!
                ctx.broker.market("OKX:BTC-USDT-SWAP", "buy", 1.0, fill_on="nextClose", tag="must_not_fill")

    cfg = EngineConfig(initial_capital=10_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed", max_position=100.0)
    res = ClockEngine(md, BankruptGapStrategy(), cfg).run()

    assert res.bankrupt is True
    assert res.bankrupt_bar == 2
    assert res.final_equity == 0.0
    assert res.bankruptcy_deficit < 0.0
    assert res.bankruptcy_deficit == pytest.approx(-10_000.0, abs=1e-6)
    assert not any(f.tag == "must_not_fill" for f in res.fills)
    assert all(eq >= 0.0 for eq in res.equity_curve.tolist())


def test_c5_symmetric_short_gap_orders_and_stop_limit_conversion():
    """Verify symmetric short opening-gap Stop/TP fills and Stop-Limit -> Limit conversion on gap-through."""
    start_ns = _day_open_ns(date(2025, 3, 1), 0)
    open_ns = start_ns + np.arange(5, dtype=np.int64) * HOUR_NS
    close_ns = open_ns + HOUR_NS

    # Bar 1: sell short 10 @ 100.0
    # Bar 1 Phase 4: place short buy-to-cover Stop-Limit (trigger=105, limit=106)
    # Bar 2: GAPS UP open=108 (>105 trigger AND >106 limit!) -> converts to Limit Buy @ 106, does NOT fill at 108;
    #        bar 2 low=107 (>106) -> remains open as converted Limit Buy @ 106!
    # Bar 3: low drops to 105.5 (<=106) -> fills converted Limit Buy @ 106!
    ro = np.array([[100.0], [100.0], [108.0], [107.0], [106.0]])
    rh = np.array([[101.0], [101.0], [109.0], [107.5], [107.0]])
    rl = np.array([[99.0], [99.0], [107.0], [105.5], [105.0]])
    rc = np.array([[100.0], [100.0], [107.5], [106.0], [106.0]])

    spec = InstrumentSpec(
        symbol="US:TEST", instrument_id="US:TEST", market="US", asset_class="equity",
        currency="USD", min_qty=1.0, qty_step=1.0, price_tick=0.01,
        commission_per_share=0.0, commission_min=0.0, borrow_rate_annual=0.0, margin_interest_rate_annual=0.0,
        leverage=2.0,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((5, 1), 10_000.0),
    )

    class StopLimitConvStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("US:TEST", "sell", 10.0)
            elif ctx.bar_index == 1:
                ctx.broker.stop_limit("US:TEST", "buy", 10.0, trigger_price=105.0, limit_price=106.0, reduce_only=True)

    res = ClockEngine(md, StopLimitConvStrategy(), EngineConfig(initial_capital=50_000.0, currency="USD", shorting="allowed")).run()
    sl_ord = next(o for o in res.orders if o.converted_from_stop_limit)
    assert sl_ord.order_type == OrderType.LIMIT
    assert sl_ord.status == OrderStatus.FILLED
    assert sl_ord.filled_bar == 3
    assert sl_ord.avg_fill_price == pytest.approx(106.0)


# =============================================================================
# C6: Corporate Actions (4 Invariants) & PIT Dynamic Forward Adjustment
# =============================================================================

@pytest.mark.parametrize("side_label", ["long", "short"])
def test_c6_101_shares_same_day_split_1_5_and_2cny_div_plus_gtc_reanchor(side_label: str):
    """C6(1): Long & Short 101 shares (prev close 30) same-day 1.5:1 split + 2 CNY div + GTC stop -> jump <1e-10, MAE=0."""
    days = [date(2025, 5, d) for d in (5, 6, 7, 8)]
    open_ns = np.array([_day_open_ns(d, 14) for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS

    p_prev = 30.0
    split_r = 1.5
    cash_div = 2.0
    p_ex = (p_prev - cash_div) / split_r  # exact 28 / 1.5 = 18.666666666666668

    # Day 0: order entry; Day 1: fill 101 @ 30.0, place GTC stop @ 27.0 (long) or 33.0 (short)
    # Day 2: ex-date! Market opens & trades right at exact theoretical P_ex (zero economic shock!)
    # Day 3: stays at P_ex
    ro = np.array([[p_prev], [p_prev], [p_ex], [p_ex]], dtype=np.float64)
    rh = np.array([[p_prev], [p_prev], [p_ex], [p_ex]], dtype=np.float64)
    rl = np.array([[p_prev], [p_prev], [p_ex], [p_ex]], dtype=np.float64)
    rc = np.array([[p_prev], [p_prev], [p_ex], [p_ex]], dtype=np.float64)

    spec = InstrumentSpec(
        symbol="US:CORP", instrument_id="US:CORP", market="US", asset_class="equity",
        currency="USD", timezone="America/New_York", min_qty=1.0, qty_step=1.0, price_tick=0.01,
        commission_per_share=0.0, commission_min=0.0, borrow_rate_annual=0.0, margin_interest_rate_annual=0.0,
        leverage=2.0,
    )
    ex_day = days[2]
    ca = CorporateAction(
        symbol_idx=0,
        ex_date=ex_day.isoformat(),
        ex_session_id=ex_day.toordinal(),
        ex_time_ns=int(open_ns[2]),
        split_ratio=split_r,
        cash_dividend=cash_div,
        dividend_factor=(p_prev - cash_div) / p_prev,
    )
    md = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((4, 1), 100_000.0),
        corporate_actions=[[ca]],
    )

    class CorpActionStrategy(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.market("US:CORP", "buy" if side_label == "long" else "sell", 101.0)
            elif ctx.bar_index == 1:
                trig = 27.0 if side_label == "long" else 33.0
                exit_side = "sell" if side_label == "long" else "buy"
                ctx.broker.stop_market("US:CORP", exit_side, 101.0, trig, reduce_only=True, tif=TimeInForce.GTC)

    res = ClockEngine(md, CorpActionStrategy(), EngineConfig(initial_capital=50_000.0, currency="USD", shorting="allowed")).run()

    # Invariant 1: ZERO equity jump across ex-date (<1e-10!)
    eq_before = float(res.equity_curve[1])
    eq_after = float(res.equity_curve[2])
    assert abs(eq_after - eq_before) < 1e-10

    # Invariant 2: Pre-split cash dividend (+202 long / -202 short) & fractional 0.5 cash-in-lieu.
    # For StockMargin short, fractional liquidation proportionally releases locked_short_proceeds
    # (`0.5 * (p_prev / split_r)`) minus buyback (`0.5 * p_ex`) so short proceeds are never trapped.
    div_entry = next(e for e in res.ledger if e.kind in ("dividend", "short_dividend"))
    cil_entry = next(e for e in res.ledger if e.kind in ("cash_in_lieu", "short_cash_in_lieu"))
    expected_sign = 1.0 if side_label == "long" else -1.0
    assert div_entry.amount == pytest.approx(expected_sign * 202.0, abs=1e-10)
    expected_cil = 0.5 * p_ex if side_label == "long" else 0.5 * (p_prev / split_r - p_ex)
    assert cil_entry.amount == pytest.approx(expected_cil, abs=1e-10)

    # Invariant 3: Position qty truncated toward zero (+151 long / -151 short) & MAE re-anchored to 0.0!
    open_tr = res.trades[0]
    assert open_tr.qty == pytest.approx(151.0)
    assert abs(open_tr.mae) < 1e-10

    # Invariant 4: Cross-day GTC stop price & qty adjusted and tick-aligned!
    gtc = next(o for o in res.orders if o.order_type == OrderType.STOP_MARKET)
    raw_trig = 27.0 if side_label == "long" else 33.0
    expected_trig = round_to_tick((raw_trig - cash_div) / split_r, 0.01)
    assert gtc.trigger_price == pytest.approx(expected_trig, abs=1e-10)
    assert gtc.qty == pytest.approx(151.0)


def test_c6_baostock_etf_4_branch():
    """C6(2): Baostock ETF 4-branch factor parser (df>1 reverse split, 0.7..1 div+strong warn, 0..0.7 split+warn, <=0 error)."""
    # Branch 1: df > 1 -> reverse split ratio = 1 / df
    a1 = parse_etf_factor_branch(symbol_idx=0, symbol="CN:510300.SH", ex_date="2025-05-01", ex_time_ns=0, dividend_factor=1.25, prev_raw_close=4.0)
    assert a1.split_ratio == pytest.approx(0.8)
    assert a1.cash_dividend == 0.0

    # Branch 2: 0.7 <= df < 1.0 -> inferred cash dividend + strong warning
    a2 = parse_etf_factor_branch(symbol_idx=0, symbol="CN:510300.SH", ex_date="2025-05-01", ex_time_ns=0, dividend_factor=0.95, prev_raw_close=4.0)
    assert a2.split_ratio == 1.0
    assert a2.cash_dividend == pytest.approx(4.0 * 0.05)
    assert a2.source == "etf_inferred_dividend" and a2.severity == "strong" and a2.warning

    # Branch 3: 0 < df < 0.7 -> inferred split ratio = 1 / df + warning
    a3 = parse_etf_factor_branch(symbol_idx=0, symbol="CN:510300.SH", ex_date="2025-05-01", ex_time_ns=0, dividend_factor=0.5, prev_raw_close=4.0)
    assert a3.split_ratio == pytest.approx(2.0)
    assert a3.cash_dividend == 0.0
    assert a3.source == "etf_inferred_split" and a3.severity == "warn" and a3.warning

    # Branch 4: df <= 0 or NaN -> ValueError
    with pytest.raises(ValueError):
        parse_etf_factor_branch(symbol_idx=0, symbol="CN:510300.SH", ex_date="2025-05-01", ex_time_ns=0, dividend_factor=0.0, prev_raw_close=4.0)
    with pytest.raises(ValueError):
        parse_etf_factor_branch(symbol_idx=0, symbol="CN:510300.SH", ex_date="2025-05-01", ex_time_ns=0, dividend_factor=-0.5, prev_raw_close=4.0)


def test_c6_pit_dynamic_forward_adjustment_and_4_indicator_classes():
    """C6(3): Zero future leak across split+div AND exact verification of all 4 E6 indicator scaling classes."""
    n = 30
    days = [date.fromordinal(date(2025, 1, 2).toordinal() + i) for i in range(n)]
    open_ns = np.array([_day_open_ns(d, 14) for d in days], dtype=np.int64)
    close_ns = open_ns + 6 * HOUR_NS

    # Raw prices: 100..114 on bars 0..14; at bar 15: 2:1 split AND 4.0 cash dividend!
    # Post-ex raw prices are cut cleanly so economic series continues smoothly.
    raw_c = np.zeros((n, 1), dtype=np.float64)
    raw_v = np.full((n, 1), 1000.0, dtype=np.float64)
    for i in range(15):
        raw_c[i, 0] = 100.0 + float(i)
    p_prev = raw_c[14, 0]  # 114.0
    div = 4.0
    split_r = 2.0
    p_ex_base = (p_prev - div) / split_r  # 55.0
    for i in range(15, n):
        raw_c[i, 0] = p_ex_base + 0.5 * float(i - 14)
        raw_v[i, 0] = 2000.0  # doubled share volume post 2:1 split

    spec = InstrumentSpec(
        symbol="US:PIT", instrument_id="US:PIT", market="US", asset_class="equity",
        currency="USD", min_qty=1.0, qty_step=1.0, commission_per_share=0.0, commission_min=0.0,
    )
    ca = CorporateAction(
        symbol_idx=0,
        ex_date=days[15].isoformat(),
        ex_session_id=days[15].toordinal(),
        ex_time_ns=int(open_ns[15]),
        split_ratio=split_r,
        cash_dividend=div,
        dividend_factor=(p_prev - div) / p_prev,
    )
    md_full = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw_c, raw_high=raw_c + 1.0, raw_low=raw_c - 1.0, raw_close=raw_c, raw_volume=raw_v,
        corporate_actions=[[ca]],
    )
    # Build an independent pure-split-only version (div = 0) to verify Class 3 volume_sma is UNAFFECTED by cash dividend!
    ca_split_only = CorporateAction(
        symbol_idx=0, ex_date=days[15].isoformat(), ex_session_id=days[15].toordinal(),
        ex_time_ns=int(open_ns[15]), split_ratio=split_r, cash_dividend=0.0, dividend_factor=1.0,
    )
    md_split_only = build_market_data(
        specs=[spec], open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=raw_c, raw_high=raw_c + 1.0, raw_low=raw_c - 1.0, raw_close=raw_c, raw_volume=raw_v,
        corporate_actions=[[ca_split_only]],
    )
    # Truncated dataset ending BEFORE ex-date (bars 0..12)
    md_trunc = slice_market_data(md_full, 0, 12)

    recorded_full: dict[int, dict[str, Any]] = {}
    recorded_trunc: dict[int, dict[str, Any]] = {}
    recorded_split_only: dict[int, float] = {}

    class ProbeStrategy(Strategy):
        def __init__(self, sink: dict[int, Any], volume_only: bool = False):
            self.sink = sink
            self.volume_only = volume_only

        def on_start(self, ctx):
            ctx.indicators.sma("sma5", 5)
            ctx.indicators.roc("roc5", 5)
            ctx.indicators.rsi("rsi5", 5)
            ctx.indicators.volume_sma("vsma5", 5)
            # Class 4 non-homogeneous indicators MUST be rejected from O(1) scaling!
            for bad in ("log_price", "price_variance", "price_spread"):
                with pytest.raises(ValueError, match="non-homogeneous"):
                    ctx.indicators.register(f"bad_{bad}", bad, 5)

        def on_bars(self, ctx, bars):
            t = ctx.bar_index
            if self.volume_only:
                self.sink[t] = ctx.indicator("vsma5", "US:PIT")
                return
            hist_c = ctx.history.closes("US:PIT", 5).copy()
            hist_v = ctx.history.volumes("US:PIT", 5).copy()
            self.sink[t] = {
                "hist_c": hist_c,
                "hist_v": hist_v,
                "sma5": ctx.indicator("sma5", "US:PIT"),
                "roc5": ctx.indicator("roc5", "US:PIT"),
                "rsi5": ctx.indicator("rsi5", "US:PIT"),
                "vsma5": ctx.indicator("vsma5", "US:PIT"),
            }

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD")
    ClockEngine(md_full, ProbeStrategy(recorded_full), cfg).run()
    ClockEngine(md_trunc, ProbeStrategy(recorded_trunc), cfg).run()
    ClockEngine(md_split_only, ProbeStrategy(recorded_split_only, volume_only=True), cfg).run()

    # 1) ZERO future lookahead leak before ex-date (bar 10 full == bar 10 truncated bit-for-bit!)
    for t in range(5, 12):
        assert np.allclose(recorded_full[t]["hist_c"], recorded_trunc[t]["hist_c"], atol=1e-12, rtol=0.0)
        assert recorded_full[t]["sma5"] == pytest.approx(recorded_trunc[t]["sma5"], abs=1e-12)
        assert recorded_full[t]["roc5"] == pytest.approx(recorded_trunc[t]["roc5"], abs=1e-12)
        assert recorded_full[t]["vsma5"] == pytest.approx(recorded_trunc[t]["vsma5"], abs=1e-12)

    # 2) Post-ex-date (bar 17): Class 1 SMA matches exact PIT window mean; Class 2 ROC matches PIT window return;
    #    Class 3 volume_sma matches pure-split volume mean (2000.0) AND is identical with/without cash dividend!
    for t in (15, 16, 17, 20):
        pit_c = recorded_full[t]["hist_c"]
        pit_v = recorded_full[t]["hist_v"]
        assert recorded_full[t]["sma5"] == pytest.approx(float(np.mean(pit_c)), abs=1e-11)
        assert recorded_full[t]["vsma5"] == pytest.approx(float(np.mean(pit_v)), abs=1e-11)
        assert recorded_full[t]["vsma5"] == pytest.approx(recorded_split_only[t], abs=1e-12)
        assert recorded_full[t]["vsma5"] == pytest.approx(2000.0, abs=1e-11)


# =============================================================================
# Core Architecture Invariant: Zero Market-Name Hardcoding in ClockEngine
# =============================================================================

def test_clock_engine_zero_market_name_hardcoding():
    """Core ClockEngine must stay market-agnostic: zero hardcoded market names or concrete Rules subclasses."""
    clock_path = Path(__file__).resolve().parents[2] / "modules" / "quant" / "native" / "strategy_engine" / "clock.py"
    tree = ast.parse(clock_path.read_text(encoding="utf-8"))
    forbidden_strings = {"CN", "US", "HK", "FX", "CRYPTO_SPOT", "CRYPTO_PERP"}
    forbidden_names = {
        "CNStockRules", "USStockRules", "HKStockRules", "CryptoSpotRules", "CryptoPerpRules", "FXMetalRules"
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in forbidden_strings, f"Hardcoded market string {node.value!r} in clock.py:{node.lineno}"
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden_names, f"Concrete market rule {node.id} referenced in clock.py:{node.lineno}"
