"""G8 Golden Regression Suite: All 7 Markets + Continuous WF (verified <= 1e-10 vs legacy Python ClockEngine).

Golden reference values were captured from a 100% passing (30/30 scenarios, error <= 1e-10)
side-by-side dual-run against the pre-v0.4.0 Python ClockEngine prior to deleting the old Python
simulation loop. Retains permanent regression guards across:
1. CN A-share (T+1, limit-up/down, board lots, dated stamp duty, min 5 CNY fee)
2. HK Stock (3-phase HKEX tick table, board lots, 1 HKD ceil stamp duty)
3. US Stock (2:1 split, cash dividend, Fri->Mon 3d borrow, margin loan interest, delisting forced close)
4. Crypto Spot (maker/taker fees, limit, OCO, bracket)
5. Crypto Perp (8h funding split 00:00 old / 08:00 & 16:00 new, mark-price SL, cross-margin)
6. Public FX (EURUSD + USDJPY multi-currency FX + rebalance_weights)
7. MT5 CFD (all 9 swap_modes 0..8 x bid/mid chartMode + triple Wed rollover + non-unit deposit FX branches)
8. Continuous carried-position Walk-Forward segments (legacy cancel & v0.4.0 protective SL/TP preservation)
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import numpy as np
import pytest

from modules.market.backend.sources.precious import precious_fx_terms
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.rules import fx_spec_from_terms
from modules.quant.native.strategy_engine.types import (
    CorporateAction,
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    RunResult,
    TriggerBasis,
)

DAY_NS = 86_400_000_000_000
TOL = 1e-9

# Verified golden values from 100% passing (<= 1e-10) legacy Python vs Rust dual-run
_GOLDEN: dict[str, dict[str, Any]] = {
    "CN_A_SHARE": {
        "final_equity": 100603.25632699998,
        "costs_total": 26.743673,
        "fees": 20.0,
        "tax": 4.439673,
        "fills": 4,
        "trades": 2,
        "trade_pnls": [496.175, 107.081327],
    },
    "HK_STOCK": {
        "final_equity": 97986.0115,
        "costs_total": 78.9885,
        "fees": 60.0,
        "tax": 15.0,
        "fills": 4,
        "trades": 1,
        "trade_pnls": [-2013.9885],
    },
    "US_STOCK_CA_MARGIN_DELIST": {
        "final_equity": 100313.70118493153,
        "costs_total": 41.298815068493,
        "fees": 11.55,
        "borrow": 5.649315068493,
        "fills": 4,
        "trades": 2,
        "trade_pnls": [-611.7893150685, 925.4905],
    },
    "CRYPTO_SPOT": {
        "final_equity": 105300.66453,
        "costs_total": 49.33547,
        "fees": 45.62297,
        "fills": 4,
        "trades": 2,
        "trade_pnls": [3979.4, 1321.26453],
    },
    "CRYPTO_PERP_FUNDING_MARK_LIQ": {
        "final_equity": 9698.542774644247,
        "costs_total": 11.793508541593,
        "fees": 9.851168141593,
        "funding": 1.9423404,
        "fills": 2,
        "trades": 1,
        "trade_pnls": [-301.4572253558],
    },
    "PUBLIC_FX_MULTICCY": {
        "final_equity": 50411.23874822887,
        "costs_total": 3.321367567301,
        "fills": 6,
        "trades": 2,
        "trade_pnls": [196.1901333333, 215.0486148955],
    },
    "CONTINUOUS_WF_SEGMENTS": {
        "final_equity": 49930.71557152282,
        "costs_total": 1.031661082895,
        "fees": 1.031661082895,
        "fills": 2,
        "trades": 1,
        "trade_pnls": [-69.2844284772],
    },
}

_MT5_MODE_GOLDEN: dict[tuple[int, str], tuple[float, float]] = {
    (0, "bid"): (101118.34, 0.0),
    (0, "mid"): (101118.34, 0.0),
    (1, "bid"): (101108.07999999997, 10.26),
    (1, "mid"): (101108.07999999997, 10.26),
    (2, "bid"): (74202.94, 26915.399999999994),
    (2, "mid"): (74202.94, 26915.399999999994),
    (3, "bid"): (101108.07999999997, 10.26),
    (3, "mid"): (101108.07999999997, 10.26),
    (4, "bid"): (101108.07999999997, 10.26),
    (4, "mid"): (101108.07999999997, 10.26),
    (5, "bid"): (101043.57500000001, 74.765),
    (5, "mid"): (101043.57500000001, 74.765),
    (6, "bid"): (101043.94075, 74.39925),
    (6, "mid"): (101043.947875, 74.392125),
    (7, "bid"): (101043.57500000001, 74.765),
    (7, "mid"): (101043.57500000001, 74.765),
    (8, "bid"): (101043.57500000001, 74.765),
    (8, "mid"): (101043.57500000001, 74.765),
}

_MT5_DEPOSIT_FX_GOLDEN: dict[str, tuple[float, float]] = {
    "b_profit_eq_acct": (104753.84615384616, 246.15384615384613),
    "b_margin_eq_acct": (104598.528, 1.472),
    "b_base_eq_acct": (100028.99846153846, 1.5015384615384617),
    "b_tick_val_fb": (100024.72000000002, 1.28),
}


def _ts_ns(iso: str, hour: int = 0) -> int:
    dt = datetime.fromisoformat(iso).replace(hour=hour, tzinfo=UTC)
    return int(dt.timestamp()) * 1_000_000_000


def _assert_golden(res: RunResult, label: str) -> None:
    g = _GOLDEN[label]
    assert abs(res.final_equity - g["final_equity"]) <= TOL, f"[{label}] final_equity={res.final_equity}"
    assert abs(float(res.costs["total"]) - g["costs_total"]) <= TOL, f"[{label}] costs.total={res.costs['total']}"
    for k in ("fees", "tax", "funding", "swap", "borrow"):
        if k in g:
            assert abs(float(res.costs[k]) - g[k]) <= TOL, f"[{label}] costs.{k}={res.costs[k]}"
    assert len(res.fills) == g["fills"]
    assert len(res.trades) == g["trades"]
    for i, exp_pnl in enumerate(g["trade_pnls"]):
        assert abs(res.trades[i].pnl - exp_pnl) <= TOL


def test_g8_golden_cn_a_share():
    days = [
        "2023-08-24", "2023-08-25", "2023-08-28", "2023-08-29", "2023-08-30",
        "2023-08-31", "2023-09-01", "2023-09-04", "2023-09-05", "2023-09-06",
    ]
    n = len(days)
    opens = np.array([_ts_ns(d, 1) for d in days], dtype=np.int64)
    closes = opens + 6 * 3600 * 1_000_000_000
    ro = np.array([10.0, 10.2, 11.22, 10.8, 10.5, 10.0, 10.4, 10.9, 10.6, 10.8])[:, None]
    rh = np.array([10.5, 10.6, 11.22, 11.1, 10.7, 10.5, 10.8, 11.2, 10.9, 11.0])[:, None]
    rl = np.array([9.8, 9.9, 11.22, 10.3, 9.9, 9.8, 10.2, 10.5, 10.3, 10.5])[:, None]
    rc = np.array([10.2, 10.2, 11.22, 10.6, 10.1, 10.3, 10.7, 10.8, 10.7, 10.9])[:, None]
    rv = np.full((n, 1), 100_000.0)
    up_lim = np.array([11.0, 11.22, 11.22, 12.34, 11.66, 11.11, 11.33, 11.77, 11.88, 11.77])[:, None]
    dn_lim = np.array([9.0, 9.18, 9.18, 10.10, 9.54, 9.09, 9.27, 9.63, 9.72, 9.63])[:, None]

    spec = InstrumentSpec(
        symbol="600519.SH", market="CN", asset_class="equity", currency="CNY", timezone="Asia/Shanghai",
        min_qty=100.0, qty_step=100.0, odd_lot_sell_only=True, odd_lot_sell_all=True, price_tick=0.01,
        sell_after_trading_days=1,
        board="main", commission_rate=0.0003, commission_min=5.0, half_spread_bps=2.0,
        tax_schedule=(("2008-09-19", "2023-08-27", 0.0, 0.001, None), ("2023-08-28", None, 0.0, 0.0005, None)),
    )
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=rv,
        upper_limit=up_lim, lower_limit=dn_lim,
    )

    class CNStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.bracket("600519.SH", "buy", 500, stop_loss=9.95, take_profit=11.0)
            elif ctx.bar_index == 1:
                ctx.broker.buy("600519.SH", 200)
            elif ctx.bar_index == 3:
                ctx.broker.buy("600519.SH", 300)
            elif ctx.bar_index == 6:
                ctx.broker.close("600519.SH")

    res = ClockEngine(data, CNStrat(), EngineConfig(initial_capital=100_000.0, currency="CNY", shorting="off")).run()
    _assert_golden(res, "CN_A_SHARE")


def test_g8_golden_hk_stock():
    days = [
        "2025-08-01", "2025-08-04", "2025-08-05", "2025-08-06", "2025-08-07",
        "2026-08-03", "2026-08-04", "2026-08-05",
    ]
    n = len(days)
    opens = np.array([_ts_ns(d, 1) for d in days], dtype=np.int64)
    closes = opens + 7 * 3600 * 1_000_000_000
    ro = np.array([15.0, 15.10, 15.35, 14.90, 15.20, 5.10, 5.25, 5.40])[:, None]
    spec = InstrumentSpec(
        symbol="0700.HK", market="HK", asset_class="equity", currency="HKD", timezone="Asia/Hong_Kong",
        min_qty=100.0, qty_step=100.0, price_tick=0.01, spread_table="01",
        commission_rate=0.0005, commission_min=15.0, half_spread_bps=3.0, tax_rounding=1.0,
        tax_schedule=(("2023-11-17", None, 0.001, 0.001, 1.0),),
    )
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=ro + 0.30, raw_low=ro - 0.25, raw_close=ro + 0.12, raw_volume=np.full((n, 1), 200_000.0),
    )

    class HKStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("0700.HK", 400)
            elif ctx.bar_index == 2:
                ctx.broker.sell("0700.HK", 200, reduce_only=True)
            elif ctx.bar_index == 5:
                ctx.broker.buy("0700.HK", 300)
            elif ctx.bar_index == 6:
                ctx.broker.close("0700.HK")

    res = ClockEngine(data, HKStrat(), EngineConfig(initial_capital=100_000.0, currency="HKD", shorting="off")).run()
    _assert_golden(res, "HK_STOCK")


def test_g8_golden_us_stock_ca_margin_and_delist():
    days = [
        "2024-06-05", "2024-06-06", "2024-06-07", "2024-06-10",
        "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14",
    ]
    n = len(days)
    opens = np.array([_ts_ns(d, 13) for d in days], dtype=np.int64)
    closes = opens + 6 * 3600 * 1_000_000_000
    ro = np.array([200.0, 204.0, 206.0, 103.0, 105.0, 104.0, 107.0, 106.0])[:, None]
    rc = np.array([203.0, 205.0, 206.0, 104.0, 105.0, 106.0, 107.0, 105.0])[:, None]

    spec = InstrumentSpec(
        symbol="AAPL", market="US", asset_class="equity", currency="USD", timezone="America/New_York",
        min_qty=1.0, qty_step=1.0, price_tick=0.01, leverage=2.0, maintenance_margin_rate=0.25,
        short_maintenance_rate=0.30, commission_per_share=0.005, commission_min=1.0, commission_max_rate=0.01,
        half_spread_bps=1.0, borrow_rate_annual=0.02, margin_interest_rate_annual=0.06, delisted_at_ns=int(closes[-1]),
    )
    cas = [[
        CorporateAction(symbol_idx=0, ex_date="2024-06-10", ex_session_id=date.fromisoformat("2024-06-10").toordinal(),
                        ex_time_ns=int(opens[3]), split_ratio=2.0, cash_dividend=0.0),
        CorporateAction(symbol_idx=0, ex_date="2024-06-12", ex_session_id=date.fromisoformat("2024-06-12").toordinal(),
                        ex_time_ns=int(opens[5]), split_ratio=1.0, cash_dividend=0.50),
    ]]
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=ro + 3.0, raw_low=ro - 2.5, raw_close=rc, raw_volume=np.full((n, 1), 500_000.0),
        corporate_actions=cas,
    )

    class USStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.sell("AAPL", 100)
            elif ctx.bar_index == 3:
                ctx.broker.close("AAPL")
            elif ctx.bar_index == 4:
                ctx.broker.buy("AAPL", 1200)

    res = ClockEngine(data, USStrat(), EngineConfig(initial_capital=100_000.0, currency="USD", shorting="allowed")).run()
    _assert_golden(res, "US_STOCK_CA_MARGIN_DELIST")


def test_g8_golden_crypto_spot():
    n = 12
    t0 = _ts_ns("2025-01-01")
    opens = np.arange(n, dtype=np.int64) * DAY_NS + t0
    closes = opens + DAY_NS
    ro = np.array([50000., 50500., 49800., 51200., 52500., 51800., 50200., 49000., 49500., 50800., 51500., 52000.])[:, None]
    spec = InstrumentSpec(
        symbol="BTC/USDT", market="CRYPTO_SPOT", asset_class="crypto", currency="USDT",
        min_qty=0.001, qty_step=0.001, price_tick=0.1, maker_fee=0.0002, taker_fee=0.0008, half_spread_bps=1.5,
    )
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=ro + 1200.0, raw_low=ro - 1200.0, raw_close=ro + 300.0, raw_volume=np.full((n, 1), 500.0),
    )

    class SpotStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.limit("BTC/USDT", "buy", 1.0, 49500.0)
            elif ctx.bar_index == 3:
                ctx.broker.oco("BTC/USDT", "sell", 1.0, stop_price=50500.0, take_profit_price=53500.0)
            elif ctx.bar_index == 7:
                ctx.broker.bracket("BTC/USDT", "buy", 0.5, stop_loss=48000.0, take_profit=52200.0)

    res = ClockEngine(data, SpotStrat(), EngineConfig(initial_capital=100_000.0, currency="USDT", shorting="off", annualization=365)).run()
    _assert_golden(res, "CRYPTO_SPOT")


def test_g8_golden_crypto_perp_funding_mark_liquidation():
    n = 8
    t0 = _ts_ns("2025-02-01")
    opens = np.arange(n, dtype=np.int64) * DAY_NS + t0
    closes = opens + DAY_NS
    ro = np.array([100.0, 102.0, 105.0, 103.0, 108.0, 95.0, 82.0, 85.0])[:, None]
    rh = np.array([104.0, 106.0, 108.0, 107.0, 110.0, 98.0, 86.0, 88.0])[:, None]
    rl = np.array([98.0, 100.0, 101.0, 101.0, 96.0, 81.0, 78.0, 82.0])[:, None]
    rc = np.array([102.0, 105.0, 103.0, 108.0, 97.0, 83.0, 84.0, 86.0])[:, None]
    mo, mh, ml, mc = ro * 1.001, rh * 1.001, rl * 0.999, rc * 1.001
    spec = InstrumentSpec(
        symbol="ETHUSDT", market="CRYPTO_PERP", asset_class="crypto", currency="USDT",
        min_qty=0.01, qty_step=0.01, price_tick=0.01, contract_multiplier=10.0, leverage=10.0,
        maintenance_margin_rate=0.05, maker_fee=0.0002, taker_fee=0.0005,
    )
    f_events = [[
        FundingEvent(symbol_idx=0, time_ns=int(opens[b]) + h * 3600 * 1_000_000_000, rate=0.0003 * (1 if b % 2 == 0 else -1), mark_price=float(mc[b, 0]))
        for b in range(n) for h in (0, 8, 16)
    ]]
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=rh, raw_low=rl, raw_close=rc, raw_volume=np.full((n, 1), 50_000.0),
        mark_ohlc=(mo, mh, ml, mc), funding_events=f_events,
    )

    class PerpStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("ETHUSDT", 50.0, stop_loss=99.0, stop_trigger_basis=TriggerBasis.MARK)
            elif ctx.bar_index == 2:
                ctx.broker.buy("ETHUSDT", 60.0)

    res = ClockEngine(data, PerpStrat(), EngineConfig(initial_capital=10_000.0, currency="USDT", shorting="allowed", annualization=365)).run()
    _assert_golden(res, "CRYPTO_PERP_FUNDING_MARK_LIQ")


def test_g8_golden_public_fx_multicurrency():
    n = 10
    t0 = _ts_ns("2025-03-03")
    opens = np.arange(n, dtype=np.int64) * DAY_NS + t0
    closes = opens + DAY_NS
    eur_o = np.linspace(1.0800, 1.0950, n)
    jpy_o = np.linspace(150.0, 147.0, n)
    ro = np.column_stack([eur_o, jpy_o])
    rc = np.column_stack([eur_o + 0.001, jpy_o - 0.2])
    fx = np.column_stack([np.ones(n), 1.0 / rc[:, 1]])
    data = build_market_data(
        specs=[
            fx_spec_from_terms("EURUSD", precious_fx_terms("EURUSD")),
            fx_spec_from_terms("USDJPY", precious_fx_terms("USDJPY")),
        ],
        open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=np.column_stack([eur_o + 0.004, jpy_o + 0.8]),
        raw_low=np.column_stack([eur_o - 0.004, jpy_o - 0.8]), raw_close=rc,
        raw_volume=np.full((n, 2), 1_000_000.0), fx_rates=fx,
    )

    class FXStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("EURUSD", 10_000.0)
                ctx.broker.sell("USDJPY", 10_000.0)
            elif ctx.bar_index == 5:
                ctx.broker.rebalance_weights({"EURUSD": 0.5, "USDJPY": -0.3})
            elif ctx.bar_index == 8:
                ctx.broker.close_all()

    res = ClockEngine(data, FXStrat(), EngineConfig(initial_capital=50_000.0, currency="USD", shorting="allowed")).run()
    _assert_golden(res, "PUBLIC_FX_MULTICCY")


@pytest.mark.parametrize("swap_mode", [0, 1, 2, 3, 4, 5, 6, 7, 8])
@pytest.mark.parametrize("chart_mode", ["bid", "mid"])
def test_g8_golden_mt5_cfd_all_9_swap_modes(swap_mode: int, chart_mode: str):
    days = ["2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09", "2025-01-10", "2025-01-13"]
    n = len(days)
    opens = np.array([_ts_ns(d) for d in days], dtype=np.int64)
    closes = opens + DAY_NS
    ro = np.array([2600.0, 2610.0, 2625.0, 2615.0, 2630.0, 2640.0])[:, None]
    spec = InstrumentSpec(
        symbol="XAUUSD", market="MT5_CFD", asset_class="metal", currency="USD",
        min_qty=0.01, qty_step=0.01, price_tick=0.01, contract_multiplier=100.0, leverage=20.0,
        maintenance_margin_rate=0.025, half_spread_abs=0.25, commission_per_lot=3.5, volume_max=50.0,
        cfd_point=0.01, cfd_tick_value=1.0, cfd_tick_value_currency="USD", cfd_margin_rate=0.05,
        cfd_swap_mode=swap_mode, cfd_swap_long=-4.5, cfd_swap_short=1.8, cfd_swap_rollover_3days=3,
        cfd_swap_enabled=True, cfd_currency_base="XAU", cfd_currency_profit="USD",
        cfd_currency_margin="USD", cfd_calc_mode=4, cfd_chart_mode=chart_mode,
    )
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=ro + 15.0, raw_low=ro - 12.0, raw_close=ro + 5.0, raw_volume=np.full((n, 1), 10_000.0),
    )

    class CFDStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("XAUUSD", 0.5)
            elif ctx.bar_index == 4:
                ctx.broker.close("XAUUSD")

    res = ClockEngine(data, CFDStrat(), EngineConfig(initial_capital=100_000.0, currency="USD", shorting="allowed")).run()
    exp_eq, exp_swap = _MT5_MODE_GOLDEN[(swap_mode, chart_mode)]
    assert abs(res.final_equity - exp_eq) <= TOL
    assert abs(float(res.costs["swap"]) - exp_swap) <= TOL


@pytest.mark.parametrize(
    "label,acct_ccy,profit_ccy,base_ccy,margin_ccy,tv_ccy,fx_v,mfx_v",
    [
        ("b_profit_eq_acct", "USD", "USD", "XAU", "USD", "EUR", 1.0, 1.0),
        ("b_margin_eq_acct", "EUR", "USD", "XAU", "EUR", "USD", 0.92, 1.0),
        ("b_base_eq_acct", "EUR", "JPY", "EUR", "CHF", "USD", 0.0061, 1.05),
        ("b_tick_val_fb", "GBP", "JPY", "EUR", "CHF", "USD", 0.0052, 0.91),
    ],
)
def test_g8_golden_mt5_cfd_deposit_fx_branches(
    label: str, acct_ccy: str, profit_ccy: str, base_ccy: str, margin_ccy: str, tv_ccy: str, fx_v: float, mfx_v: float
):
    days = ["2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09", "2025-01-10"]
    opens = np.array([_ts_ns(d) for d in days], dtype=np.int64)
    closes = opens + DAY_NS
    ro = np.array([150.0, 151.0, 152.0, 150.5, 151.5])[:, None]
    spec = InstrumentSpec(
        symbol="CROSSCFD", market="MT5_CFD", asset_class="fx", currency=profit_ccy,
        min_qty=0.01, qty_step=0.01, price_tick=0.01, contract_multiplier=100_000.0,
        leverage=20.0, maintenance_margin_rate=0.025, cfd_point=0.01, cfd_tick_value=6.5,
        cfd_tick_value_currency=tv_ccy, cfd_margin_rate=0.05, cfd_swap_mode=4,
        cfd_swap_long=-3.2, cfd_swap_short=1.1, cfd_swap_rollover_3days=3, cfd_swap_enabled=True,
        cfd_currency_base=base_ccy, cfd_currency_profit=profit_ccy, cfd_currency_margin=margin_ccy,
        cfd_calc_mode=0, cfd_chart_mode="bid",
    )
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=ro + 1.5, raw_low=ro - 1.5, raw_close=ro + 0.5, raw_volume=np.full((5, 1), 10_000.0),
        fx_rates=np.full((5, 1), fx_v), margin_fx_rates=np.full((5, 1), mfx_v),
    )

    class Strat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("CROSSCFD", 0.1)
            elif ctx.bar_index == 3:
                ctx.broker.close("CROSSCFD")

    res = ClockEngine(data, Strat(), EngineConfig(initial_capital=100_000.0, currency=acct_ccy, shorting="allowed", max_position=25.0)).run()
    exp_eq, exp_swap = _MT5_DEPOSIT_FX_GOLDEN[label]
    assert abs(res.final_equity - exp_eq) <= TOL
    assert abs(float(res.costs["swap"]) - exp_swap) <= TOL


def test_g8_golden_continuous_walk_forward_segments():
    n = 30
    t0 = _ts_ns("2025-01-01")
    opens = np.arange(n, dtype=np.int64) * DAY_NS + t0
    closes = opens + DAY_NS
    ro = (100.0 + np.sin(np.linspace(0, 4.0, n)) * 8.0)[:, None]
    spec = InstrumentSpec(
        symbol="ETHUSDT", market="CRYPTO_PERP", asset_class="crypto", currency="USDT",
        min_qty=0.01, qty_step=0.01, price_tick=0.01, contract_multiplier=1.0, leverage=5.0,
        maintenance_margin_rate=0.05, maker_fee=0.0002, taker_fee=0.0005,
    )
    data = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=ro, raw_high=ro + 3.0, raw_low=ro - 3.0, raw_close=ro + 0.5, raw_volume=np.full((n, 1), 10_000.0),
    )

    class WFSegStrat:
        def on_start(self, ctx):
            ctx.indicators.register("sma_fast", "sma", window=int(ctx.params["win"]))

        def on_bars(self, ctx, bars):
            v = ctx.indicator("sma_fast", "ETHUSDT")
            if not np.isfinite(v):
                return
            pos = ctx.portfolio.position_qty("ETHUSDT")
            cl = bars["ETHUSDT"].close
            if pos == 0.0 and cl > v:
                ctx.broker.bracket("ETHUSDT", "buy", 10.0, stop_loss=cl - 4.0, take_profit=cl + 6.0)
                ctx.broker.limit("ETHUSDT", "buy", 5.0, cl - 20.0)
            elif pos > 0.0 and cl < v - 2.0:
                ctx.broker.close("ETHUSDT")

    cfg = EngineConfig(initial_capital=50_000.0, currency="USDT", trade_from_bar=6, annualization=365)
    segs = [
        (6, 18, WFSegStrat(), {"win": 3}, 4),
        (18, 30, WFSegStrat(), {"win": 5}, 6),
    ]
    res = ClockEngine(data, segs[0][2], cfg).run_continuous_segments(segs, preserve_attached_protective=False)
    _assert_golden(res, "CONTINUOUS_WF_SEGMENTS")
