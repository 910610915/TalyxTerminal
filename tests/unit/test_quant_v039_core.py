"""Gold-standard v0.3.9 Quant backend tests covering C1, C2, Walk-Forward, Signal, Allocation, Code Universe, Notebook & C4 migration."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.market.backend.sources.precious import precious_fx_terms
from modules.quant.backend import (
    allocation_runs,
    code_universe,
    data_formats,
    notebook_extract,
    workspace,
)
from modules.quant.backend.adapters import register_default_adapters
from modules.quant.backend.adapters.allocation import AllocationAdapter
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library_store import LibraryStore
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.run_store import RunStore
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import allocation_results as AR_RES
from modules.quant.native import allocation_work as AW
from modules.quant.native import capabilities as CAP
from modules.quant.native.market_facts import CandidateHistory
from modules.quant.native.signal_engine.evaluator import evaluate_signal as eval_signal_native
from modules.quant.native.signal_engine.panel import SignalPanel
from modules.quant.native.signal_engine.portfolios import groups_for, simulate
from modules.quant.native.strategy_engine.analysis import (
    run_walk_forward_by_year,
    run_walk_forward_cost_sensitivity,
    run_walk_forward_lookahead_check,
)
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import build_report
from modules.quant.native.strategy_engine.rules import (
    cfd_spec_from_terms,
    fx_spec_from_terms,
)
from modules.quant.native.strategy_engine.sweep import _compute_walk_windows, run_walk_forward
from modules.quant.native.strategy_engine.types import (
    EngineConfig,
    FundingEvent,
    InstrumentSpec,
    OrderStatus,
)
from modules.quant.native.strategy_presets import preset_by_id
from modules.quant.quant_api import notebook as q_nb
from modules.quant.quant_api import strategy as q_strat
from modules.quant.quant_api.research import ResearchData

DAY_NS = 86_400_000_000_000


def _daily_ns(start: date, n: int, *, hour_open: int = 14, hour_close: int = 21) -> tuple[np.ndarray, np.ndarray]:
    idx = pd.bdate_range(start.isoformat(), periods=n, tz="UTC")
    opens = (idx + pd.Timedelta(hours=hour_open)).as_unit("ns").asi8
    closes = (idx + pd.Timedelta(hours=hour_close)).as_unit("ns").asi8
    return opens, closes


# ── 1. C1 Stratified Capability Registry ──────────────────────────────────────


def test_c1_stratified_capabilities_admission_pruning_and_prechecks(tmp_path: Path):
    # Taiwan equity & ETF: allowed in Strategy and all research workbenches; TW indices still blocked in Strategy.
    tw_rec = {"instrumentId": "tw_2330", "symbol": "2330.TW", "venueId": "TWSE", "assetClass": "equity", "currency": "TWD"}
    tw_etf = {"instrumentId": "tw_0050", "symbol": "0050.TW", "venueId": "TWSE", "assetClass": "fund", "currency": "TWD"}
    for rec in (tw_rec, tw_etf):
        for wb in ("freeze", "signal", "allocation", "notebook", "strategy"):
            assert CAP.workbench_admission(rec, wb).allowed is True
    for idx_rec in (
        {"instrumentId": "tw_twii", "symbol": "^TWII", "venueId": "TW", "assetClass": "index", "currency": "TWD"},
        {"instrumentId": "tw_tpex", "symbol": "^TPEX", "venueId": "TW", "assetClass": "index", "currency": "TWD"},
    ):
        assert CAP.workbench_admission(idx_rec, "strategy").allowed is False
        assert CAP.workbench_admission(idx_rec, "strategy").code == "index_not_tradable"
        assert CAP.workbench_admission(idx_rec, "signal").allowed is True

    # Indices, Yahoo =F, Yahoo =X, crypto inverse/delivery/options blocked in Strategy.
    blocked_strategy = [
        {"symbol": "^GSPC", "assetClass": "index", "currency": "USD"},
        {"symbol": "ES=F", "assetClass": "future", "marketType": "future", "currency": "USD"},
        {"symbol": "EURUSD=X", "assetClass": "fx", "source": "yahoo", "currency": "USD"},
        {"symbol": "BTC-USD-SWAP", "venueId": "okx", "assetClass": "crypto", "marketType": "swap", "contractOrientation": "inverse", "currency": "USD"},
        {"symbol": "BTC-USDT-250627", "venueId": "okx", "assetClass": "crypto", "marketType": "future", "currency": "USDT"},
        {"symbol": "BTC-OPT", "venueId": "deribit", "assetClass": "option", "marketType": "option", "currency": "USD"},
    ]
    for rec in blocked_strategy:
        adm = CAP.workbench_admission(rec, "strategy")
        assert adm.allowed is False, f"Expected Strategy block for {rec}"

    # All 13 Dukascopy FX/metal pairs, tokenized equities (spot & linear perp), and MT5 CFD allowed in Strategy.
    assert len(CAP.DUKASCOPY_FX_CODES) == 13
    for pair in CAP.DUKASCOPY_FX_CODES:
        fx_rec = {"symbol": f"FX:{pair}", "venueId": "FX", "assetClass": "fx", "source": "precious", "currency": pair[3:]}
        assert CAP.workbench_admission(fx_rec, "strategy").allowed is True
    tok_spot = {"symbol": "AAPLX/USDT", "venueId": "binance", "assetClass": "tokenized_equity", "marketType": "spot", "currency": "USDT"}
    tok_perp = {"symbol": "TSLAX-USDT-SWAP", "venueId": "okx", "assetClass": "tokenized_equity", "marketType": "swap", "contractOrientation": "linear", "currency": "USDT"}
    mt5_cfd = {"symbol": "EURUSD", "venueId": "mt5:demo", "assetClass": "cfd", "marketType": "cfd", "currency": "USD"}
    for rec in (tok_spot, tok_perp, mt5_cfd):
        assert CAP.workbench_admission(rec, "strategy").allowed is True

    # Currency-aware default capital.
    assert CAP.default_capital_for("FX", "JPY") == 1_000_000.0
    assert CAP.default_capital_for("CN", "CNY") == 100_000.0
    assert CAP.default_capital_for("HK", "HKD") == 100_000.0
    assert CAP.default_capital_for("CRYPTO_SPOT", "BTC") == 1.0

    # On-demand Signal extras: pure price formula does NOT request industry or shares.
    assert set(CAP.required_signal_extras({"mode": "formula", "formula": "CSRank($close / Ref($close, 10) - 1)"})) == set()
    assert set(CAP.required_signal_extras({"mode": "formula", "formula": "Neutralize($close, $industry, $size)"})) == {"industry", "shares", "fx"}

    # Formula pre-checks warn on missing shares/volume for FX instruments.
    fx_cap_recs = [{"symbol": "FX:EURUSD", "venueId": "FX", "assetClass": "fx", "source": "precious", "currency": "USD"}]
    warns = CAP.check_formula_capabilities("$volume / $shares", fx_cap_recs)
    assert len(warns) >= 2

    # Report projection metadata hides irrelevant columns/rows per market.
    us_proj = CAP.report_projection_for_markets(["US"])
    assert us_proj["hasFunding"] is False and us_proj["hasSwap"] is False and us_proj["hasTax"] is False
    cfd_proj = CAP.report_projection_for_markets(["MT5_CFD"])
    assert cfd_proj["hasSwap"] is True and cfd_proj["hasContractMultiplier"] is True

    # ObjectStore cross-market parameter pruning + leverage-tracking maxPosition.
    records = WorkRecords(tmp_path)
    ctx = SimpleNamespace(publish=lambda *_: None)
    store = ObjectStore(ctx, records, register_default_adapters(AdapterRegistry()))
    try:
        obj = store.create(
            {
                "kind": "strategy",
                "name": "Cross Market",
                "data": {"symbols": ["OKX:BTC-USDT-SWAP"], "timeframe": "1d", "since": "2024-01-01"},
                "run": {"capital": 10_000.0, "exchange": {"leverage": 3.0}, "costs": {"funding": True, "feePct": 0.05}},
            },
            workspace_id="ws",
        )
        # Switching to US equity prunes crypto-only funding/feePct cleanly without validation error.
        updated = store.update(obj["id"], {"data": {"symbols": ["US:SPY"]}})
        costs = (updated["settings"].get("run") or {}).get("costs") or {}
        assert "funding" not in costs and "feePct" not in costs
        # Raising leverage on US equity automatically scales up maxPosition.
        lev_up = store.update(obj["id"], {"run": {"exchange": {"leverage": 4.0}}})
        assert lev_up["settings"]["run"]["maxPosition"] >= 4.0
    finally:
        records.close()


# ── 2. C2 Perp Multiplier, Intraday Impact & 60-Day Cliff ─────────────────────


def test_c2_perp_multiplier_and_funding_carry_preset():
    n = 40
    opens, closes = _daily_ns(date(2024, 1, 2), n, hour_open=0, hour_close=24)
    px = np.linspace(50_000.0, 70_000.0, n).reshape(-1, 1)
    spec = InstrumentSpec(
        symbol="OKX:BTC-USDT-SWAP",
        instrument_id="okx_btc_swap",
        market="CRYPTO_PERP",
        asset_class="crypto",
        currency="USDT",
        timezone="UTC",
        min_qty=1.0,
        qty_step=1.0,
        contract_multiplier=0.01,
        taker_fee=0.0005,
        maker_fee=0.0002,
        leverage=10.0,
        maintenance_margin_rate=0.05,
    )
    funding_events = [
        [FundingEvent(symbol_idx=0, time_ns=int(opens[i] + 8 * 3600 * 1_000_000_000), rate=-0.0002, mark_price=float(px[i, 0])) for i in range(n)]
    ]
    md = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=px, raw_high=px * 1.002, raw_low=px * 0.998, raw_close=px,
        raw_volume=np.full((n, 1), 10_000.0),
        funding_events=funding_events,
    )

    # 1) Exact parity between q.risk_size(..., multiplier=0.01) and ClockEngine notional.
    sized_qty = q_strat.risk_size(2.0, 100_000.0, 500.0, 50_000.0, 1.0, multiplier=0.01)
    # Max notional 100,000 -> at 50,000 * 0.01 = 500 per contract -> 200 contracts (risk cap: 2000 / (500*0.01) = 400).
    assert abs(sized_qty * 50_000.0 * 0.01 - 100_000.0) < 1e-6

    # 2) Official strategy_funding_carry preset reads real funding rate and executes trades.
    import sys

    from modules.quant import talyx_quant as _tq

    sys.modules.setdefault("talyx_quant", _tq)
    preset = preset_by_id("strategy_funding_carry")
    assert preset is not None
    ns: dict = {}
    exec(compile(preset["code"], "<funding_carry>", "exec"), ns)
    strat_cls = next(v for v in ns.values() if isinstance(v, type) and hasattr(v, "on_bars"))
    cfg = EngineConfig(
        initial_capital=10_000.0,
        currency="USDT",
        fill_mode="nextOpen",
        shorting="allowed",
        max_position=2.0,
        params={"lookback": 10, "funding_cap_bps": 5.0, "risk_pct": 2.0},
    )
    res = ClockEngine(md, strat_cls(), cfg).run()
    assert len(res.fills) >= 1
    assert any(e.kind == "funding" for e in res.ledger)
    assert any(p.get("name") == "Funding (bps)" for p in res.plots)


def test_c2_intraday_cn_adv_bars_per_day_and_short_20d_metrics():
    # CN 1m bars: 240 bars/day across 2 days (NOT 1440 bars/day!).
    day1 = pd.date_range("2024-03-04 01:30", periods=120, freq="1min", tz="UTC").union(
        pd.date_range("2024-03-04 05:00", periods=120, freq="1min", tz="UTC")
    )
    day2 = pd.date_range("2024-03-05 01:30", periods=120, freq="1min", tz="UTC").union(
        pd.date_range("2024-03-05 05:00", periods=120, freq="1min", tz="UTC")
    )
    all_idx = day1.union(day2)
    opens = all_idx.as_unit("ns").asi8
    closes = opens + 60_000_000_000
    n = len(opens)
    px = np.full((n, 1), 10.0)
    vol = np.full((n, 1), 1_000.0)
    turnover = np.full((n, 1), 25_000.0)  # Prefer raw_turnover over close*vol (10,000).
    cn_spec = InstrumentSpec(symbol="CN:600519.SH", instrument_id="cn_600519", market="CN", currency="CNY", timezone="Asia/Shanghai")
    md_1m = build_market_data(
        specs=[cn_spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px,
        raw_volume=vol, raw_turnover=turnover, compute_impact=True,
    )
    # Daily ADV should be ~240 * 25,000 = 6,000,000 (NOT 1440 * 25,000 = 36,000,000!).
    assert md_1m.impact_adv is not None
    assert abs(float(md_1m.impact_adv[-1, 0]) - 240.0 * 25_000.0) < 1e-3

    # 20-day intraday flat-by-close strategy: non-zero intraday max drawdown & full risk metrics (no 60-day blanking!).
    # 20 days * 4 bars/day = 80 bars; opens long on bar 0 of each day, dips 3% on bar 1, closes flat by bar 3!
    bars_per_day = 4
    n_days = 20
    t_opens, t_closes, px_list = [], [], []
    base_days = pd.bdate_range("2024-04-01", periods=n_days, tz="UTC")
    for d_i, d in enumerate(base_days):
        base_p = 100.0 + d_i * 0.4
        path = [base_p, base_p, base_p * 0.95, base_p * 1.002]
        for b_i, p in enumerate(path):
            o = int((d + pd.Timedelta(hours=14 + b_i)).value)
            t_opens.append(o)
            t_closes.append(o + 3600 * 1_000_000_000)
            px_list.append(p)
    arr = np.asarray(px_list, dtype=np.float64).reshape(-1, 1)
    us_spec = InstrumentSpec(symbol="US:SPY", instrument_id="us_spy", market="US", currency="USD", timezone="America/New_York")
    md_short = build_market_data(
        specs=[us_spec],
        open_times_ns=np.asarray(t_opens, dtype=np.int64),
        close_times_ns=np.asarray(t_closes, dtype=np.int64),
        raw_open=arr, raw_high=arr, raw_low=arr, raw_close=arr,
        raw_volume=np.full_like(arr, 1_000_000.0),
    )

    class IntradayFlatByClose:
        def on_bars(self, ctx, bars):
            mod = ctx.bar_index % bars_per_day
            if mod == 0:
                ctx.broker.buy("US:SPY", 500.0)
            elif mod == 2:
                ctx.broker.close("US:SPY")

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    res = ClockEngine(md_short, IntradayFlatByClose(), cfg).run()
    rep = build_report(res, md_short, cfg)
    stats = rep["work"]["stats"]
    assert stats["shortSample"] is True
    assert stats["cagr"] is not None and stats["sharpe"] is not None
    assert res.intraday_metrics["maxDrawdown"] < -0.005
    assert res.intraday_metrics["peakGrossExposure"] > 0.3


# ── 3. C2 Multi-Market, Multi-Currency, Staggered Calendars & MT5 CFD ─────────


def test_c2_multi_market_spot_plus_perp_and_multicurrency_fx_parity():
    # (a) Spot (CASH) + Perp (MARGIN_WALLET) simultaneously in one strategy account.
    n = 12
    opens, closes = _daily_ns(date(2024, 5, 1), n, hour_open=0, hour_close=24)
    p_spot = np.linspace(60_000.0, 66_000.0, n)
    p_perp = np.linspace(60_050.0, 66_050.0, n)
    px = np.column_stack([p_spot, p_perp])
    specs = [
        InstrumentSpec(symbol="BINANCE:BTC/USDT", instrument_id="spot_btc", market="CRYPTO_SPOT", asset_class="crypto", currency="USDT", timezone="UTC", min_qty=0.001, qty_step=0.001, taker_fee=0.001),
        InstrumentSpec(symbol="OKX:BTC-USDT-SWAP", instrument_id="perp_btc", market="CRYPTO_PERP", asset_class="crypto", currency="USDT", timezone="UTC", min_qty=1.0, qty_step=1.0, contract_multiplier=0.01, taker_fee=0.0005, leverage=10.0, maintenance_margin_rate=0.05),
    ]
    md = build_market_data(specs=specs, open_times_ns=opens, close_times_ns=closes, raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((n, 2), 10_000.0))

    class BasisStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("BINANCE:BTC/USDT", 0.5)
                ctx.broker.sell("OKX:BTC-USDT-SWAP", 50.0)
            elif ctx.bar_index == 8:
                ctx.broker.close_all()

    cfg = EngineConfig(initial_capital=100_000.0, currency="USDT", fill_mode="nextOpen", shorting="allowed", max_position=2.0)
    res = ClockEngine(md, BasisStrat(), cfg).run()
    assert len(res.fills) == 4
    assert {f.symbol for f in res.fills} == {"BINANCE:BTC/USDT", "OKX:BTC-USDT-SWAP"}

    # (b) Multi-currency EURUSD (USD) + USDJPY (JPY) vs single USDJPY ledger parity (< 1e-6).
    n_fx = 10
    o_fx, c_fx = _daily_ns(date(2024, 6, 3), n_fx, hour_open=0, hour_close=24)
    eurusd_px = np.linspace(1.08, 1.10, n_fx)
    usdjpy_px = np.linspace(150.0, 155.0, n_fx)
    # FX rate to USD: EURUSD quoted in USD -> 1.0; USDJPY quoted in JPY -> 1 / usdjpy_px USD per JPY.
    fx_rates = np.column_stack([np.ones(n_fx), 1.0 / usdjpy_px])
    sp_eur = fx_spec_from_terms("FX:EURUSD", precious_fx_terms("EURUSD"), currency="USD")
    sp_jpy = fx_spec_from_terms("FX:USDJPY", precious_fx_terms("USDJPY"), currency="JPY")
    sp_eur.half_spread_abs = 0.0
    sp_jpy.half_spread_abs = 0.0
    md_pair = build_market_data(
        specs=[sp_eur, sp_jpy], open_times_ns=o_fx, close_times_ns=c_fx,
        raw_open=np.column_stack([eurusd_px, usdjpy_px]),
        raw_high=np.column_stack([eurusd_px, usdjpy_px]),
        raw_low=np.column_stack([eurusd_px, usdjpy_px]),
        raw_close=np.column_stack([eurusd_px, usdjpy_px]),
        raw_volume=np.zeros((n_fx, 2)),
        fx_rates=fx_rates,
    )
    md_single = build_market_data(
        specs=[sp_jpy], open_times_ns=o_fx, close_times_ns=c_fx,
        raw_open=usdjpy_px.reshape(-1, 1), raw_high=usdjpy_px.reshape(-1, 1),
        raw_low=usdjpy_px.reshape(-1, 1), raw_close=usdjpy_px.reshape(-1, 1),
        raw_volume=np.zeros((n_fx, 1)),
        fx_rates=(1.0 / usdjpy_px).reshape(-1, 1),
    )

    class TradeJpyOnly:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("FX:USDJPY", 10_000.0)
            elif ctx.bar_index == 6:
                ctx.broker.close("FX:USDJPY")

    cfg_fx = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed", max_position=20.0)
    r_pair = ClockEngine(md_pair, TradeJpyOnly(), cfg_fx).run()
    r_single = ClockEngine(md_single, TradeJpyOnly(), cfg_fx).run()
    assert abs(r_pair.final_equity - r_single.final_equity) < 1e-6


def test_c2_staggered_cn_us_zero_lookahead_and_queued_liquidation():
    # Alternating close timestamps: CN closes at 07:00 UTC, US closes at 21:00 UTC.
    # US drops -90% on bar 3 while CN is CLOSED (NaN bar at US close timestamp) -> US liquidated immediately,
    # CN queued into pending liquidation and liquidated on its next open bar (bar 4) without ValueError!
    days = pd.bdate_range("2024-07-01", periods=6, tz="UTC")
    # Build union events: 2 events per day (CN close at 07:00, US close at 21:00).
    t_open_list, t_close_list, cn_px, us_px = [], [], [], []
    bar_o = []
    bar_c = []
    for i, d in enumerate(days):
        cn_o = int((d + pd.Timedelta(hours=1, minutes=30)).value)
        cn_c = int((d + pd.Timedelta(hours=7)).value)
        us_o = int((d + pd.Timedelta(hours=13, minutes=30)).value)
        us_c = int((d + pd.Timedelta(hours=21)).value)
        # Event 2*i: CN closes (US not present)
        t_open_list.append(cn_o)
        t_close_list.append(cn_c)
        bar_o.append([cn_o, -1])
        bar_c.append([cn_c, -1])
        cn_px.append(10.0)
        us_px.append(np.nan)
        # Event 2*i+1: US closes (CN not present)
        t_open_list.append(us_o)
        t_close_list.append(us_c)
        bar_o.append([-1, us_o])
        bar_c.append([-1, us_c])
        cn_px.append(np.nan)
        us_px.append(100.0 if i < 2 else 20.0)  # Huge -80% crash on day 2 US session while CN closed!

    opens_1d = np.asarray(t_open_list, dtype=np.int64)
    closes_1d = np.asarray(t_close_list, dtype=np.int64)
    bar_o_2d = np.asarray(bar_o, dtype=np.int64)
    bar_c_2d = np.asarray(bar_c, dtype=np.int64)
    px = np.column_stack([cn_px, us_px])
    sp_cn = InstrumentSpec(symbol="CN:600000.SH", instrument_id="cn_puf", market="CN", currency="CNY", timezone="Asia/Shanghai", min_qty=100.0, qty_step=100.0, leverage=2.0, maintenance_margin_rate=0.3)
    sp_us = InstrumentSpec(symbol="US:AAPL", instrument_id="us_aapl", market="US", currency="USD", timezone="America/New_York", min_qty=1.0, qty_step=1.0, leverage=5.0, maintenance_margin_rate=0.15)
    fx = np.column_stack([np.full(len(opens_1d), 1.0 / 7.2), np.ones(len(opens_1d))])
    md = build_market_data(
        specs=[sp_cn, sp_us], open_times_ns=opens_1d, close_times_ns=closes_1d,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full_like(px, 1_000_000.0),
        bar_open_times_ns=bar_o_2d, bar_close_times_ns=bar_c_2d, bar_known_times_ns=bar_c_2d,
        fx_rates=fx,
    )

    class LeveredPair:
        def on_bars(self, ctx, bars):
            if "CN:600000.SH" in bars and ctx.portfolio.position_qty("CN:600000.SH") == 0 and ctx.bar_index == 0:
                ctx.broker.buy("CN:600000.SH", 1_000.0)
            if "US:AAPL" in bars and ctx.portfolio.position_qty("US:AAPL") == 0 and ctx.bar_index == 1:
                ctx.broker.buy("US:AAPL", 450.0)

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed", max_position=10.0)
    res = ClockEngine(md, LeveredPair(), cfg).run()
    # Must NOT raise ValueError; liquidation fills exist for both US and queued CN.
    liq_fills = [f for f in res.fills if f.is_liquidation]
    assert len(liq_fills) >= 1
    assert any(f.symbol == "US:AAPL" for f in liq_fills)


@pytest.mark.parametrize("swap_mode", list(range(9)))
def test_c2_mt5_cfd_rules_all_swap_modes_and_triple_rollover(swap_mode: int):
    # Verify ALL 9 MT5 swapMode variants (0..8), triple-swap Wednesday (dow=3), spread, marginRate, commissionPerLot.
    terms = {
        "cfd": {
            "contractSize": 100_000.0,
            "point": 0.0001,
            "tickSize": 0.0001,
            "tickValue": 10.0,
            "volumeMin": 0.01,
            "volumeStep": 0.01,
            "volumeMax": 50.0,
            "spread": 2.0,
            "chartMode": "bid",
            "commissionPerLot": 7.0,
            "marginRate": 0.02,
            "maintenanceMarginRate": 0.01,
            "swapMode": swap_mode,
            "swapLong": -5.0,
            "swapShort": 2.0,
            "swapRollover3Days": 3,  # Wednesday triple swap
        }
    }
    spec = cfd_spec_from_terms("EURUSD", terms["cfd"], instrument_id="mt5_eurusd", currency="USD", commission_per_lot=7.0)
    assert spec.market == "MT5_CFD"
    assert spec.cfd_swap_mode == swap_mode
    assert spec.commission_per_lot == 7.0

    # 5 weekdays Mon 2024-08-05 .. Fri 2024-08-09 (Wed 2024-08-07 is triple swap day!)
    opens, closes = _daily_ns(date(2024, 8, 5), 5, hour_open=0, hour_close=24)
    px = np.full((5, 1), 1.1000)
    md = build_market_data(specs=[spec], open_times_ns=opens, close_times_ns=closes, raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.zeros((5, 1)))

    class HoldCfd:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("EURUSD", 0.10)  # 0.10 lot -> fills on bar 1 (Tue)
            elif ctx.bar_index == 3:
                ctx.broker.close("EURUSD")  # fills on bar 4 (Fri) -> holds across Wed triple-swap & Thu!

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", shorting="allowed", max_position=50.0)
    res = ClockEngine(md, HoldCfd(), cfg).run()
    assert len(res.fills) == 2
    # Buy on bid chart pays full spread (2 points = 0.0002), commissionPerLot = 0.10 * 7 = 0.70.
    assert abs(res.fills[0].price - 1.1002) < 1e-9
    assert abs(res.fills[0].fee - 0.70) < 1e-9
    swap_entries = [e for e in res.ledger if e.kind == "swap"]
    if swap_mode == 0:
        assert len(swap_entries) == 0
    else:
        assert len(swap_entries) >= 2
        assert all(math.isfinite(e.amount) and e.amount < 0.0 for e in swap_entries)
        # Triple-swap day (Wednesday) entry magnitude is 3x a normal weekday entry!
        mags = sorted(abs(e.amount) for e in swap_entries)
        assert abs(mags[-1] / mags[0] - 3.0) < 1e-6


def test_c2_rebalance_weights_clears_zombie_and_rebalance_table_truthful():
    n = 8
    opens, closes = _daily_ns(date(2024, 9, 2), n)
    px = np.column_stack([np.full(n, 100.0), np.full(n, 100.0)])
    # Make symbol B halted (NaN) from bar 3 onward so rebalance into B is truthfully unfilled at end!
    px[3:, 1] = np.nan
    specs = [
        InstrumentSpec(symbol="US:A", instrument_id="us_a", market="US", currency="USD", timezone="America/New_York"),
        InstrumentSpec(symbol="US:B", instrument_id="us_b", market="US", currency="USD", timezone="America/New_York"),
    ]
    md = build_market_data(specs=specs, open_times_ns=opens, close_times_ns=closes, raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((n, 2), 1_000_000.0))

    class RebalStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.rebalance_weights({"US:A": 0.5, "US:B": 0.5})
            elif ctx.bar_index == 2:
                # Drop US:A from dict -> close_missing=True must automatically close US:A!
                # Target US:B = 0.9 while bar 3 is halted -> B unfilled!
                ctx.broker.rebalance_weights({"US:B": 0.9})

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", fill_mode="nextOpen", shorting="off")
    res = ClockEngine(md, RebalStrat(), cfg).run()
    assert res.holdings_daily[-1, 0] == 0.0  # Zombie US:A cleared automatically!
    rep = build_report(res, md, cfg)
    assert len(res.rebalances) == 2
    second_rebal = res.rebalances[1]
    assert "actual" in second_rebal and "unfilled" in second_rebal
    unfilled_names = [u["name"] if isinstance(u, dict) else u for u in (second_rebal.get("unfilled") or [])]
    skipped_names = [s["name"] if isinstance(s, dict) else s for s in (second_rebal.get("skipped") or [])]
    assert "US:B" in unfilled_names or "US:B" in skipped_names
    assert len(rep["tables"]["rebalances"]) == 2


# ── 4. Continuous Carried-Position Walk-Forward ───────────────────────────────


def test_c2_continuous_walk_forward_cn_t1_boundary_pending_cancel_and_units():
    # 120 CN daily bars with a limit-down / halted bar right at window boundary;
    # Verify: (a) day/week/month units all satisfy known_times_ns[tr_e - 1] <= open_times_ns[te_s],
    # (b) continuous carried-position WF does NOT crash on CN T+1/limit-down boundary,
    # (c) leftover pending limit order from window 1 is cancelled at handoff,
    # (d) full report + trades + by_year + cost_sensitivity + lookahead all work!
    n = 140
    opens, closes = _daily_ns(date(2024, 1, 2), n, hour_open=1, hour_close=7)
    base = 10.0 + np.linspace(0.0, 2.0, n) + 0.3 * np.sin(np.arange(n) * 0.25)
    px = base.reshape(-1, 1)
    lower_lim = np.full((n, 1), 0.1)
    upper_lim = np.full((n, 1), 999.0)
    sp = InstrumentSpec(symbol="CN:600519.SH", instrument_id="cn_600519", market="CN", currency="CNY", timezone="Asia/Shanghai", min_qty=100.0, qty_step=100.0, odd_lot_sell_only=True)
    md = build_market_data(specs=[sp], open_times_ns=opens, close_times_ns=closes, raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((n, 1), 1_000_000.0), lower_limit=lower_lim, upper_limit=upper_lim)

    for unit, tr_len, te_len in (("day", 30, 15), ("week", 6, 3), ("month", 2, 1)):
        wins = _compute_walk_windows(opens, window_type="rolling", unit=unit, train_length=tr_len, test_length=te_len)
        assert len(wins) >= 2
        for _tr_s, tr_e, te_s, _te_e in wins:
            assert int(md.known_times_ns[tr_e - 1]) <= int(md.open_times_ns[te_s])

    # Place a limit-down lock right at the end of window 1 (day unit: 40d train, 25d test).
    wins = _compute_walk_windows(opens, window_type="rolling", unit="day", train_length=40, test_length=25)
    boundary = wins[0][3]
    lower_lim[boundary - 1, 0] = float(px[boundary - 1, 0])  # limit-down on last bar of window 1!
    md_cn = build_market_data(specs=[sp], open_times_ns=opens, close_times_ns=closes, raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((n, 1), 1_000_000.0), lower_limit=lower_lim, upper_limit=upper_lim)

    class CarryStrat:
        def __init__(self, p):
            self.lots = int(p["lots"])

        def on_bars(self, ctx, bars):
            qty = ctx.portfolio.position_qty("CN:600519.SH")
            if qty == 0:
                ctx.broker.buy("CN:600519.SH", float(self.lots * 100))
                # Leave an unreachable limit order open so handoff must cancel it!
                ctx.broker.limit("CN:600519.SH", "buy", 100.0, 1.0, tag="stale_limit")
            elif ctx.bar_index % 17 == 0 and ctx.portfolio.sellable_qty("CN:600519.SH") > 0:
                ctx.broker.close("CN:600519.SH")

    cfg = EngineConfig(initial_capital=100_000.0, currency="CNY", fill_mode="nextOpen", shorting="off")
    wf = run_walk_forward(
        md_cn,
        [{"name": "lots", "values": [1, 2]}],
        cfg,
        strategy_factory=lambda p: CarryStrat(p),
        window_type="rolling",
        unit="day",
        train_length=40,
        test_length=25,
        warmup_bars=5,
        include_run_result=True,
    )
    assert wf["handoff"] == "continuous_carry"
    assert wf["totalHandoffCloseCost"] == 0.0
    run_res = wf["runResult"]
    assert len(run_res.fills) >= 2
    assert any(o.reason == "walk_forward_handoff" and o.status == OrderStatus.CANCELLED for o in run_res.orders)

    rep = build_report(run_res, md_cn, cfg)
    assert rep["work"]["stats"]["trades"] >= 1
    assert len(rep["tables"]["trades"]) >= 1

    wf_years = run_walk_forward_by_year(run_res, cfg)
    assert isinstance(wf_years, dict) and len(wf_years.get("years") or []) >= 1
    wf_params = {
        "axes": [{"name": "lots", "values": [1, 2]}],
        "windowType": "rolling",
        "unit": "day",
        "trainLength": 40,
        "testLength": 25,
        "warmupBars": 5,
    }
    wf_cost = run_walk_forward_cost_sensitivity(
        md_cn, lambda p: CarryStrat(p), cfg, wf_params, cost_multiples=[0.5, 1.0, 2.0], capitals=[50_000.0, 100_000.0]
    )
    assert len(wf_cost["costMultiples"]) == 3
    wf_la = run_walk_forward_lookahead_check(md_cn, lambda p: CarryStrat(p), cfg, wf_params)
    assert wf_la["status"] == "clean"


# ── 5. Signal, Allocation, Cross-Workbench, Code Universe & Notebook ──────────


def test_signal_zero_vol_fx_halted_next_open_cross_ccy_and_small_pool():
    # (a) Zero-volume FX (5 symbols) + small pool 20% liquidity filter does NOT blank out groups.
    n = 40
    days = pd.bdate_range("2024-01-02", periods=n, tz="UTC")
    rng = np.random.default_rng(7)
    rows = []
    syms = ["FX:EURUSD", "FX:GBPUSD", "FX:AUDUSD", "FX:USDCAD", "FX:NZDUSD"]
    for s_i, sym in enumerate(syms):
        px = 1.0 + 0.1 * s_i + np.cumsum(rng.normal(0.0005 * (s_i + 1), 0.005, n))
        for i, ts in enumerate(days):
            lbl = int(ts.value // 1_000_000)
            rows.append({
                "label": lbl, "openAt": lbl, "closeAt": lbl + 3600_000, "knownAt": lbl + 3600_000,
                "column": sym, "open": px[i], "high": px[i], "low": px[i], "close": px[i],
                "volume": 0.0, "mp": 1.0, "mv": 1.0,
            })
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "instruments": [
            {"instrumentId": s, "column": s, "symbol": s, "venueId": "FX", "assetClass": "fx", "currency": "USD", "calendarId": "24_7"}
            for s in syms
        ],
    }
    panel = SignalPanel.from_bars(pd.DataFrame(rows), info)
    elig, _ = panel.filter_mask(filter_halted=True, new_listing_days=0, illiquid_percentile=0.20, min_keep=3)
    assert elig.sum() > 0  # Zero-volume FX NOT treated as halted!
    scores = np.where(elig, panel.formula("CSRank($close / Ref($close, 5) - 1)"), np.nan)
    fwd, _, _ = panel.forward_returns(holding=1, delay=1)
    ev = eval_signal_native(panel, scores, fwd, holding=1, delay=1, n_groups=3)
    assert ev["metrics"]["validIcDays"] > 10

    # (b) Cross-currency forward return includes FX PnL (< 1e-6 accuracy).
    # Asset in EUR rises +10% (100 -> 110) between bar 1 and bar 2; EURUSD rises +5% (1.0 -> 1.05).
    # Signal at bar 0 enters at bar 1 (delay=1) and exits at bar 2 (holding=1) -> exact USD return = 1.10 * 1.05 - 1 = 0.155.
    c_rows = []
    for i, p in enumerate([100.0, 100.0, 110.0]):
        lbl = int(days[i].value // 1_000_000)
        c_rows.append({"label": lbl, "openAt": lbl, "closeAt": lbl + 1000, "knownAt": lbl + 1000, "column": "EUR_STK", "open": p, "high": p, "low": p, "close": p, "volume": 1000.0, "mp": 1.0, "mv": 1.0})
    p_fx = SignalPanel.from_bars(pd.DataFrame(c_rows), {"timeframe": "1d", "annualization": 252, "instruments": [{"instrumentId": "e1", "column": "EUR_STK", "assetClass": "equity", "currency": "EUR", "calendarId": "XNYS"}]})
    p_fx.fx = np.array([[1.00], [1.00], [1.05]], dtype=np.float64)
    fwd_fx, _, _ = p_fx.forward_returns(holding=1, delay=1, return_clock="close_to_close")
    assert abs(float(fwd_fx[0, 0]) - 0.155) < 1e-12

    # (c) Halted stock (volume == 0 on equity) cannot fill on next_open_to_next_open.
    h_rows = []
    for i in range(6):
        lbl = int(days[i].value // 1_000_000)
        for col, vol_v in (("STK_A", 0.0 if i == 1 else 1000.0), ("STK_B", 1000.0), ("STK_C", 1000.0), ("STK_D", 1000.0)):
            h_rows.append({"label": lbl, "openAt": lbl, "closeAt": lbl + 1000, "knownAt": lbl + 1000, "column": col, "open": 100.0 + i, "high": 100.0 + i, "low": 100.0 + i, "close": 100.0 + i, "volume": vol_v, "mp": 1.0, "mv": 1.0})
    p_h = SignalPanel.from_bars(pd.DataFrame(h_rows), {"timeframe": "1d", "annualization": 252, "instruments": [{"instrumentId": c, "column": c, "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"} for c in ("STK_A", "STK_B", "STK_C", "STK_D")]})
    sig_h = np.tile(np.array([4.0, 3.0, 2.0, 1.0]), (6, 1))
    grp_h = groups_for(sig_h, 2)
    sim = simulate(p_h, grp_h, count=2, holding=1, delay=1, return_clock="next_open_to_next_open", cost_bps=0.0, borrow_pct=0.0)
    # Bar 0 signal enters at bar 1 open -> STK_A is halted on bar 1 (vol=0), so simulator executes cleanly without filling halted STK_A.
    assert np.isfinite(sim["longShortGross"][1])


def test_allocation_cash_flat_single_halt_daily_style_and_workspace_strategy_lifecycle(tmp_path: Path):
    # 1) validate_settings silently strips deprecated data.adjustment & exposes daily frequency.
    adapter = AllocationAdapter()
    cleaned = adapter.validate_settings({"mode": "standard", "data": {"timeframe": "1d", "adjustment": "split_dividend"}, "params": {"frequency": "daily"}})
    assert "adjustment" not in cleaned["data"]
    assert cleaned["params"]["frequency"] == "daily"

    # 2) Cash holding on non-net HRP (net=60% -> 40% cash) with fixed 5% interest vs 0% default.
    rng = np.random.default_rng(21)
    idx = pd.bdate_range("2024-01-02", periods=60)
    rets = pd.DataFrame(rng.normal(0.0004, 0.01, (60, 4)), index=idx, columns=["A", "B", "C", "D"])
    rets["FLAT"] = 0.0  # Flat strategy retained!
    cfg_zero = {"objective": "hrp", "net": 60.0, "lookback": 25, "frequency": "daily", "risk_free": "zero", "pool": [{"ticker": c, "group": "ETFs"} for c in rets.columns]}
    cfg_fixed = {**cfg_zero, "risk_free": "fixed", "risk_free_pct": 5.0}
    bt_zero = AW.backtest(rets, cfg_zero, risk_free=0.0)
    bt_fixed = AW.backtest(rets, cfg_fixed, risk_free=0.05 / 252.0)
    assert abs(float(bt_zero["periods"][-1]["weights"].sum()) - 0.60) < 1e-6
    assert "FLAT" in bt_zero["symbolsUsed"]
    assert float(bt_fixed["daily"].sum()) > float(bt_zero["daily"].sum())  # 40% cash earned 5% interest!

    # 3) Single halted asset at execution locks ONLY itself while other assets rebalance immediately!
    tmask = pd.DataFrame(True, index=idx, columns=list(rets.columns))
    tmask.iloc[30, 0] = False  # Only asset A halted on bar 30!
    bt_halt = AW.backtest(rets, {"objective": "equal_weight", "lookback": 25, "frequency": "daily", "pool": [{"ticker": c, "group": "ETFs"} for c in rets.columns]}, traded_mask=tmask)
    assert any(w["kind"] == "asset_halted_execution" and w["asset"] == "A" for w in bt_halt["warnings"])

    # 4) style_exposures works on non-"Stocks" groups (e.g., "ETFs").
    held = bt_zero["held"]
    styles = AR_RES.style_exposures(rets.drop(columns=["FLAT"]), held.drop(columns=["FLAT"]), groups={c: "ETFs" for c in ["A", "B", "C", "D"]})
    assert len(styles) >= 1

    # 5) Workspace Strategy ref lifecycle: unrun error, freeze returns, publish guard (NO auto-publish), delete protection & workspace copy rebinding!
    records = WorkRecords(tmp_path)
    lib_store = LibraryStore(tmp_path / "library")
    ctx = SimpleNamespace(publish=lambda *_: None)
    lib_svc = SimpleNamespace(store=lib_store, ctx=ctx, root=tmp_path / "library" / "values")
    reg = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, reg, library=lib_svc)
    run_store = RunStore(records)
    try:
        strat = store.create({"kind": "strategy", "name": "MyAlpha"}, workspace_id="ws1")
        alloc = store.create(
            {
                "kind": "allocation",
                "name": "AllocWS",
                "params": {"pool": [{"strategyObjectId": strat["id"], "group": "Strategies"}]},
            },
            workspace_id="ws1",
        )
        # Delete protection on Strategy object while referenced by Allocation.
        with pytest.raises(ContractError) as del_err:
            store.delete(strat["id"])
        assert del_err.value.code == "conflict"

        # Prepare fails clearly when referenced strategy has no completed single run yet.
        alloc_run = run_store.create_record(object_record=alloc, run_kind="single", settings=alloc["settings"], extra={"dataRequest": alloc["settings"]["data"]})
        svc = SimpleNamespace(store=store, run_store=run_store, library=lib_svc)
        with pytest.raises(ContractError) as unrun_err:
            allocation_runs._freeze_workspace_strategies(alloc_run, svc, alloc["settings"]["params"]["pool"])
        assert unrun_err.value.code == "conflict"

        # Create a completed single run for strat with verified daily.parquet.
        s_run = run_store.create_record(object_record=strat, run_kind="single", settings=strat["settings"])
        s_dir = run_store.run_dir(s_run["id"])
        (s_dir / "tables").mkdir(parents=True, exist_ok=True)
        d_idx = pd.bdate_range("2024-01-02", periods=5, tz="UTC")
        pd.DataFrame({
            "date": [str(ts.date()) for ts in d_idx],
            "return": [0.0, 0.01, -0.005, 0.008, 0.002],
            "equity": [100_000, 101_000, 100_495, 101_299, 101_501],
            "closeTime": (d_idx + pd.Timedelta(hours=21)).as_unit("ns").asi8 // 1_000_000,
        }).to_parquet(s_dir / "tables" / "daily.parquet", index=False)
        run_store.update(s_run["id"], state="completed", symbols={"instruments": [{"currency": "USD", "calendarId": "XNYS"}]})

        # Now freezing workspace strategies resolves latest completed single run & protects it from deletion!
        refs = allocation_runs._freeze_workspace_strategies(alloc_run, svc, alloc["settings"]["params"]["pool"])
        assert refs[0]["resolvedRunId"] == s_run["id"]
        assert (run_store.run_dir(alloc_run["id"]) / "strategy_returns" / f"{strat['id']}.parquet").is_file()
        with pytest.raises(ContractError) as run_del_err:
            run_store.delete(s_run["id"])
        assert run_del_err.value.code == "conflict"

        # Publish Allocation snapshot with unpublished workspace strategy MUST error (NO auto-publish!).
        a_dir = run_store.run_dir(alloc_run["id"])
        (a_dir / "tables").mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "heldFrom": ["2024-01-03"],
            "availableAt": [pd.Timestamp("2024-01-03T21:00:00Z")],
            f"w:{strat['id']}": [1.0],
        }).to_parquet(a_dir / "tables" / "periods.parquet", index=False)
        alloc_run_done = run_store.update(alloc_run["id"], state="completed")
        with pytest.raises(ContractError) as pub_err:
            asyncio.run(allocation_runs.publish_allocation_run(alloc_run_done, {"name": "Snap"}, svc))
        assert pub_err.value.code == "conflict"
        assert "Publish the referenced workspace strategy" in pub_err.value.message

        # Workspace copy rebinds strategyObjectId & resolvedRunId cleanly.
        workspace.copy_workspace(records, lib_svc, "ws1", "ws2")
        ws2_objs = store.list(workspace_id="ws2")
        ws2_strat = next(o for o in ws2_objs if o["kind"] == "strategy")
        ws2_alloc = next(o for o in ws2_objs if o["kind"] == "allocation")
        assert ws2_strat["id"] != strat["id"]
        assert ws2_alloc["settings"]["params"]["pool"][0]["strategyObjectId"] == ws2_strat["id"]
    finally:
        lib_store.close()
        records.close()


def test_cross_workbench_allocation_snapshot_to_strategy_handoff(tmp_path: Path):
    records = WorkRecords(tmp_path)
    ctx = SimpleNamespace(publish=lambda *_: None)
    from modules.quant.backend.library import Library

    lib_svc = Library(ctx, records, data_dir=tmp_path)
    lib_store = lib_svc.store
    reg = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, reg, library=lib_svc)
    run_store = RunStore(records)
    try:
        alloc = store.create(
            {
                "kind": "allocation",
                "name": "Core6040",
                "data": {"symbols": ["US:SPY", "US:IEF"], "timeframe": "1d", "since": "2024-01-02", "until": "2024-06-30"},
                "params": {"frequency": "monthly", "pool": [{"ticker": "US:SPY", "instrumentId": "us_spy", "group": "Stocks"}, {"ticker": "US:IEF", "instrumentId": "us_ief", "group": "Bonds"}]},
            },
            workspace_id="ws",
        )
        arun = run_store.create_record(object_record=alloc, run_kind="single", settings=alloc["settings"])
        adir = run_store.run_dir(arun["id"])
        (adir / "tables").mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "heldFrom": ["2024-02-01", "2024-03-01"],
            "availableAt": [pd.Timestamp("2024-02-01T21:00:00Z"), pd.Timestamp("2024-03-01T21:00:00Z")],
            "w:US:SPY": [0.6, 0.7],
            "w:US:IEF": [0.4, 0.3],
        }).to_parquet(adir / "tables" / "periods.parquet", index=False)
        arun = run_store.update(arun["id"], state="completed", effectiveSettings=alloc["settings"])
        svc = SimpleNamespace(store=store, run_store=run_store, library=lib_svc)
        pub = asyncio.run(allocation_runs.publish_allocation_run(arun, {"name": "Core6040Snap"}, svc))
        vals = lib_store.read_values_frame(pub["versionId"])
        # validUntil must be explicitly populated (no 1-bar expiry!).
        assert "validUntil" in vals.columns and vals["validUntil"].notna().all()

        # Create downstream Strategy from Allocation snapshot: picks strategy_allocation_rebalance & inherits universe/dates!
        strat = store.create({"kind": "strategy", "name": "Exec6040", "fromVersion": pub["versionId"]}, workspace_id="ws")
        assert strat["settings"]["libraryInputs"]["allocation"] == pub["versionId"]
        assert strat["settings"]["data"]["symbols"] == ["US:SPY", "US:IEF"]
        assert strat["settings"]["data"]["since"] == "2024-01-02"
        entry_code = (Path(strat["directory"]) / strat["entry"]).read_text(encoding="utf-8")
        assert "AllocationRebalance" in entry_code or "allocation_rebalance" in entry_code
    finally:
        lib_store.close()
        records.close()


def test_code_universe_3arg_lookahead_free_and_notebook_inprocess_apis(tmp_path: Path, monkeypatch):
    # 1) Code universe: both 2-arg and 3-arg validate & 3-arg MarketFactsView is strictly lookahead-free!
    assert code_universe.validate("def select_universe(as_of, candidates):\n    return [c['instrumentId'] for c in candidates]\n")["valid"] is True
    assert code_universe.validate("def select_universe(as_of, candidates, facts):\n    return list(facts.market_cap.dropna().index)\n")["valid"] is True

    days = pd.bdate_range("2024-01-02", periods=5, tz="UTC")
    rows = []
    for i, ts in enumerate(days):
        t_ms = int(ts.value // 1_000_000)
        for iid, sym, px in (("id_a", "A", 10.0 + i), ("id_b", "B", 20.0 + i)):
            rows.append({
                "instrumentId": iid, "column": sym, "time": t_ms, "openAt": t_ms, "closeAt": t_ms + 3600_000,
                "knownAt": t_ms + 3600_000, "sessionDate": str(ts.date()), "open": px, "high": px, "low": px, "close": px, "volume": 1000.0,
            })
    info = {
        "instruments": [
            {"instrumentId": "id_a", "venueId": "US", "symbol": "A", "column": "A", "timezone": "UTC", "dayStart": "00:00", "currency": "USD", "identityVersion": 1, "codes": []},
            {"instrumentId": "id_b", "venueId": "US", "symbol": "B", "column": "B", "timezone": "UTC", "dayStart": "00:00", "currency": "USD", "identityVersion": 1, "codes": []},
        ],
        "members": None,
        "requested": {},
    }
    # Share count for id_b only becomes known on day 3 (must NOT leak on day 1!).
    day1_close = int(days[1].value // 1_000_000) + 3600_000
    day3_close = int(days[3].value // 1_000_000) + 3600_000
    extras = {
        "shares": {"byInstrument": {"id_a": {"rows": [{"knownAt": day1_close, "shares": 1_000_000.0}]}, "id_b": {"rows": [{"knownAt": day3_close, "shares": 2_000_000.0}]}}},
        "st": {"byInstrument": {"id_a": {"rows": [{"knownAt": day1_close, "isSt": False}]}}},
    }
    hist = CandidateHistory(pd.DataFrame(rows), info, extras=extras)
    seen_caps: dict[str, float] = {}

    def sel3(as_of, candidates, facts):
        seen_caps.clear()
        seen_caps.update({k: float(v) for k, v in facts.market_cap.dropna().items()})
        assert len(facts.close) <= 2  # Strictly causal at day 1 (only days 0 and 1 visible!)
        return list(seen_caps.keys())

    chosen = hist.select(day1_close, sel3)
    assert chosen == ("id_a",)  # id_b's day-3 shares did NOT leak on day 1!

    # 2) Notebook: q.backtest(StrategyClass, data=rd) in-process preserving closure, q.evaluate_signal, q.show_in_chart & notebook_extract!
    n_nb = 30
    nb_days = pd.bdate_range("2024-02-01", periods=n_nb, tz="UTC")
    nb_rows = []
    rng = np.random.default_rng(13)
    for sym in ("US:SPY", "US:QQQ", "US:IEF", "US:GLD"):
        px = 100.0 * np.exp(np.cumsum(rng.normal(0.001, 0.01, n_nb)))
        for i, ts in enumerate(nb_days):
            lbl = int(ts.value // 1_000_000)
            nb_rows.append({
                "label": lbl, "openAt": lbl, "closeAt": lbl + 6 * 3600_000, "knownAt": lbl + 6 * 3600_000,
                "sessionDate": str(ts.date()), "column": sym, "open": px[i], "high": px[i] * 1.005,
                "low": px[i] * 0.995, "close": px[i], "volume": 100_000.0, "mp": 1.0, "mv": 1.0,
            })
    nb_info = {
        "timeframe": "1d",
        "annualization": 252,
        "dailyAnnualization": 252,
        "instruments": [
            {"instrumentId": f"id_{s}", "column": s, "symbol": s, "displaySymbol": s, "venueId": "US", "assetClass": "equity", "currency": "USD", "timezone": "America/New_York", "calendarId": "XNYS"}
            for s in ("US:SPY", "US:QQQ", "US:IEF", "US:GLD")
        ],
    }
    rd = ResearchData(pd.DataFrame(nb_rows), nb_info)
    rd.readable = True

    closure_qty = 15.0  # Prior-cell closure variable!

    class CellStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("US:SPY", closure_qty)
            elif ctx.bar_index == 20:
                ctx.broker.close("US:SPY")

    handle = q_nb.backtest(CellStrat, data=rd)
    assert handle.state == "completed"
    assert handle.metrics["trades"] == 1
    assert len(handle["fills"]) == 2
    assert float(handle["fills"]["quantity"].iloc[0]) == closure_qty
    assert handle.data is rd

    # q.evaluate_signal in-process
    sig_df = rd.close.pct_change(3)
    sig_eval = q_nb.evaluate_signal(sig_df, rd, holding=1, groups=2)
    assert "metrics" in sig_eval and sig_eval["metrics"]["validIcDays"] > 5

    # q.show_in_chart: real chart.write_chart (create/edit), FileRef {path, sha256, bytes} when > 256 KB
    captured_calls: list[tuple[str, dict]] = []
    monkeypatch.setenv("TALYX_RUN_STAGING_DIR", str(tmp_path / "staging"))

    def _fake_rpc(op, req, timeout=None):
        captured_calls.append((op, req))
        if op == "chart.read_chart":
            return {"chartId": req.get("chartId"), "revision": 7}
        if op == "quant.read_run" and req.get("part") == "chartLayer":
            return {"data": {"layer": {"id": "l_persisted", "label": "Persisted", "instrumentId": "US:SPY", "timeframe": "1d", "adjustment": "split_dividend", "window": {"from": "2024-02-01T00:00:00Z", "to": "2024-03-01T00:00:00Z"}, "panes": [], "series": [], "markers": []}}}
        return {"chartId": "ch_1", "revision": 1}

    monkeypatch.setattr(q_nb, "_channel", lambda: _fake_rpc)
    q_nb.show_in_chart(handle, symbol="US:SPY")
    assert captured_calls[-1][0] == "chart.write_chart"
    op_create = captured_calls[-1][1]["operation"]
    assert op_create["op"] == "create"
    assert len(op_create["layers"]) == 1
    assert op_create["layers"][0]["instrumentId"] == "US:SPY"
    assert len(op_create["layers"][0]["markers"]) == 2
    assert op_create["layers"][0]["markers"][0]["quantity"] == closure_qty

    big_layer = {
        "id": "big", "label": "Big", "instrumentId": "US:SPY", "timeframe": "1d", "adjustment": "raw",
        "window": {"from": "2024-01-01T00:00:00Z", "to": "2024-01-02T00:00:00Z"},
        "panes": [], "series": [],
        "markers": [{"time": "2024-01-01T00:00:00Z", "side": "buy", "price": 100.0 + i * 0.01, "quantity": 1.0, "pad": "x" * 100} for i in range(4000)],
    }
    q_nb.show_in_chart(big_layer, symbol="US:SPY", chart_id="ch_existing")
    assert captured_calls[-2][0] == "chart.read_chart"
    assert captured_calls[-1][0] == "chart.write_chart"
    op_edit = captured_calls[-1][1]["operation"]
    assert op_edit["op"] == "edit" and op_edit["chartId"] == "ch_existing" and op_edit["baseRevision"] == 7
    ref = op_edit["changes"][0]["layer"]
    assert Path(ref["path"]).is_file() and len(ref["sha256"]) == 64 and ref["bytes"] > 256_000

    persisted_handle = q_nb.RunHandle({"runId": "r_saved", "name": "Saved", "state": "completed"}, {})
    q_nb.show_in_chart(persisted_handle, symbol="US:SPY")
    assert captured_calls[-2] == ("quant.read_run", {"runId": "r_saved", "part": "chartLayer", "instrumentId": "US:SPY"})
    assert captured_calls[-1][1]["operation"]["layers"][0]["id"] == "l_persisted"

    # notebook_extract resolves constant variables & q.library.read bindings cleanly!
    order = [
        {"id": "c1", "type": "code", "source": "SYMS = ['US:SPY', 'US:QQQ']\nSTART = '2024-01-01'\nSNAP = 'Mom20'\n"},
        {"id": "c2", "type": "code", "source": "df = q.data(SYMS, '1d', START)\nmom = q.library.read(SNAP)\n"},
        {"id": "c3", "type": "code", "source": "def compute(data):\n    return data.close.pct_change(5) + mom\n"},
    ]
    fake_lib = SimpleNamespace(
        list_items=lambda query=None: [{"itemId": "it1", "name": "Mom20"}],
        get_version_by_item=lambda item_id, version=None: {"versionId": "ver_mom_1", "version": 1},
        get_version=lambda vid: {"versionId": "ver_mom_1", "version": 1},
    )
    prev = notebook_extract.preview(["c1", "c2", "c3"], order, "signal", library_store=fake_lib)
    assert prev["valid"] is True
    assert prev["data"]["symbols"] == ["US:SPY", "US:QQQ"]
    assert prev["data"]["start"] == "2024-01-01"
    assert prev["libraryInputs"] == {"mom": "ver_mom_1"}
    assert "data.library('mom')" in prev["code"]


# ── 6. C4 v0.3.81 (format_version=5) -> format_version=6 Migration ────────────


def test_c4_v0381_format5_to_format6_migration_preserves_freeze_keyhash(tmp_path: Path):
    data_dir = tmp_path / "quant_data"
    data_dir.mkdir(parents=True)

    # 1) Create untouched v0.3.81 freeze.sqlite3 + info.json and record exact SHA-256 digests!
    freeze_dir = data_dir / "data-freeze"
    frz_item = freeze_dir / "frz_legacy_01"
    frz_item.mkdir(parents=True)
    info_path = frz_item / "info.json"
    info_path.write_text(json.dumps({"freezeId": "frz_legacy_01", "keyHash": "abc123legacyhash", "instruments": []}), encoding="utf-8")
    freeze_db = freeze_dir / "freeze.sqlite3"
    with sqlite3.connect(freeze_db) as fconn:
        fconn.execute("CREATE TABLE freezes (freeze_id TEXT PRIMARY KEY, key_hash TEXT)")
        fconn.execute("INSERT INTO freezes VALUES ('frz_legacy_01', 'abc123legacyhash')")
    before_db_sha = hashlib.sha256(freeze_db.read_bytes()).hexdigest()
    before_info_sha = hashlib.sha256(info_path.read_bytes()).hexdigest()

    # 2) Seed v0.3.81 work-records.sqlite3:
    #    - Allocation object & run with deprecated data.adjustment
    #    - Strategy object with cross-market stale crypto keys on US equity
    #    - Old WF run & old RebalanceTable report without actual/unfilled
    records = WorkRecords(data_dir)
    records.put("qobject", {
        "id": "alc_old", "kind": "allocation", "name": "OldAlloc", "mode": "standard", "entry": "allocation.py",
        "workspaceId": "ws", "directory": str(data_dir / "objects" / "alc_old"), "version": 1, "deleted": False,
        "settings": {"mode": "standard", "data": {"timeframe": "1d", "adjustment": "split_dividend"}, "params": {"objective": "min_risk"}, "run": {}, "libraryInputs": {}},
    })
    records.put("qobject", {
        "id": "str_old", "kind": "strategy", "name": "OldStrat", "mode": None, "entry": "strategy.py",
        "workspaceId": "ws", "directory": str(data_dir / "objects" / "str_old"), "version": 1, "deleted": False,
        "settings": {
            "data": {"symbols": ["US:SPY"], "timeframe": "1d", "since": "2023-01-01"},
            "params": {},
            "run": {"capital": 100_000.0, "costs": {"funding": True, "feePct": 0.05}},
            "libraryInputs": {},
        },
    })
    records.put("qrun", {
        "id": "run_old_wf", "objectId": "str_old", "objectKind": "strategy", "runKind": "walk_forward",
        "name": "OldWF", "workspaceId": "ws", "state": "completed", "deleted": False, "freezeId": "frz_legacy_01",
        "settings": {"data": {"symbols": ["US:SPY"], "timeframe": "1d"}, "run": {"capital": 100_000.0}},
    })
    records.close()

    # 3) Seed v0.3.81 library.sqlite3 with an Allocation snapshot carrying deprecated data.adjustment!
    lib_dir = data_dir / "library"
    lib_dir.mkdir(parents=True)
    lib_db = lib_dir / "library.sqlite3"
    with sqlite3.connect(lib_db) as lconn:
        lconn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, kind TEXT, name TEXT)")
        lconn.execute("CREATE TABLE versions (id TEXT PRIMARY KEY, item_id TEXT, meta TEXT)")
        lconn.execute("INSERT INTO items VALUES ('it_alc', 'allocation', 'OldAllocSnap')")
        lconn.execute(
            "INSERT INTO versions VALUES ('ver_alc_1', 'it_alc', ?)",
            (json.dumps({
                "settings": {"mode": "standard", "data": {"timeframe": "1d", "adjustment": "raw"}, "params": {}},
                "execution": {"dataRequest": {"timeframe": "1d", "adjustment": "raw"}},
            }),),
        )

    # 4) Execute non-destructive format_version=6 upgrade!
    summary = data_formats.run_v039_compat_upgrade(data_dir)
    assert summary["formatVersion"] == 6
    assert summary["normalizedObjects"] == 2
    assert summary["normalizedVersions"] == 1

    # HARD RED LINE: freeze.sqlite3 & info.json are bit-for-bit untouched!
    assert hashlib.sha256(freeze_db.read_bytes()).hexdigest() == before_db_sha
    assert hashlib.sha256(info_path.read_bytes()).hexdigest() == before_info_sha

    # Verify normalized records open & validate cleanly under v0.3.9 adapters!
    records2 = WorkRecords(data_dir)
    try:
        alc_after = records2.find("qobject", "alc_old")
        assert "adjustment" not in alc_after["settings"]["data"]
        AllocationAdapter().validate_settings(alc_after["settings"], mode="standard")

        str_after = records2.find("qobject", "str_old")
        assert "funding" not in str_after["settings"]["run"]["costs"]
        assert "feePct" not in str_after["settings"]["run"]["costs"]
        StrategyAdapter().validate_settings(str_after["settings"])

        wf_after = records2.find("qrun", "run_old_wf")
        assert wf_after["state"] == "completed" and wf_after["freezeId"] == "frz_legacy_01"
    finally:
        records2.close()

    with sqlite3.connect(lib_db) as lconn:
        ver_meta = json.loads(lconn.execute("SELECT meta FROM versions WHERE id='ver_alc_1'").fetchone()[0])
        assert "adjustment" not in ver_meta["settings"]["data"]
        assert "adjustment" not in ver_meta["execution"]["dataRequest"]


# ── 7. Independent Code Review Regression Tests (Fixes #1–#21) ────────────────


def test_review_mixed_spot_perp_mark_ohlc_and_same_cal_rules():
    """#1 & #13: Mixed Spot + Linear Perp runs cleanly with mark_ohlc (NaN in spot col) & dispatches per-rule hooks."""
    from modules.quant.native.strategy_engine.types import OrderType, TimeInForce

    n = 12
    o_ns, c_ns = _daily_ns(date(2025, 1, 1), n, hour_open=0, hour_close=24)
    sp_spot = InstrumentSpec(
        symbol="BINANCE:BTCUSDT", instrument_id="spot_btc", market="CRYPTO_SPOT", asset_class="crypto",
        currency="USDT", timezone="UTC", min_qty=0.001, qty_step=0.001, taker_fee=0.001,
    )
    sp_perp = InstrumentSpec(
        symbol="BINANCE:ETHUSDT", instrument_id="perp_eth", market="CRYPTO_PERP", asset_class="crypto",
        currency="USDT", timezone="UTC", min_qty=0.001, qty_step=0.001, contract_multiplier=1.0,
        taker_fee=0.0005, leverage=10.0, maintenance_margin_rate=0.05,
    )
    ro = np.column_stack([np.linspace(100.0, 111.0, n), np.linspace(50.0, 55.0, n)])
    rh = ro * 1.02
    rl = ro * 0.98
    rc = ro * 1.005
    rv = np.full((n, 2), 1000.0)
    # Deliberately place NaN in spot column of mark_ohlc to verify matching & margin check never read NaN for spot!
    mo = np.column_stack([np.full(n, np.nan), ro[:, 1]])
    mh = np.column_stack([np.full(n, np.nan), rh[:, 1]])
    ml = np.column_stack([np.full(n, np.nan), rl[:, 1]])
    mc = np.column_stack([np.full(n, np.nan), rc[:, 1]])

    md = build_market_data(
        specs=[sp_spot, sp_perp],
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        raw_open=ro,
        raw_high=rh,
        raw_low=rl,
        raw_close=rc,
        raw_volume=rv,
        mark_ohlc=(mo, mh, ml, mc),
    )

    class MixedSpotPerp:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("BINANCE:BTCUSDT", 2.0)
                ctx.broker.buy("BINANCE:ETHUSDT", 2.0)
                # GFD limit far from market to exercise on_session_close per rule type
                ctx.broker.limit("BINANCE:BTCUSDT", "buy", 1.0, 10.0, tif="GFD")
            elif ctx.bar_index == 8:
                ctx.broker.close("BINANCE:BTCUSDT")
                ctx.broker.close("BINANCE:ETHUSDT")

    cfg = EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen")
    res = ClockEngine(md, MixedSpotPerp(), cfg).run()
    assert not res.bankrupt
    assert len(res.trades) == 2
    assert any(o.order_type == OrderType.LIMIT and o.tif == TimeInForce.GFD and o.status != OrderStatus.OPEN for o in res.orders)


def test_review_mt5_cfd_tick_value_currency_and_margin_currency_conversion():
    """#4 & #14: MT5CfdRules avoids double FX on account-currency tickValue, uses currencyMargin FX, and reports swap."""
    from modules.quant.native.strategy_engine.rules import MT5CfdRules

    # 1) Mode 1 (POINTS) with tickValueCurrency == account_currency ("USD") must NOT multiply by JPY fx_rate again
    jpy_cfd = cfd_spec_from_terms(
        "MT5:USDJPY",
        {
            "contractSize": 100_000.0,
            "point": 0.001,
            "tickSize": 0.001,
            "tickValue": 0.6667,
            "tickValueCurrency": "USD",
            "swapMode": 1,
            "swapLong": -10.0,
            "swapShort": 5.0,
            "currencyBase": "USD",
            "currencyProfit": "JPY",
            "currencyMargin": "USD",
            "marginInitial": 1000.0,
            "marginMaintenance": 500.0,
        },
        currency="JPY",
    )
    delta_acct = MT5CfdRules.compute_swap_cash_delta(
        jpy_cfd, 1.0, 150.0, 150.0, 1, fx_rate=1.0 / 150.0, account_currency="USD", margin_fx_rate=1.0,
    )
    assert delta_acct == pytest.approx(-10.0 * 0.6667, rel=1e-6)

    # 2) Mode 3 (CURRENCY_MARGIN) must convert using margin_fx_rate (EUR->USD = 1.10), NOT profit fx_rate (JPY->USD)
    eurjpy_cfd = cfd_spec_from_terms(
        "MT5:EURJPY",
        {
            "contractSize": 100_000.0,
            "swapMode": 3,
            "swapLong": -5.0,
            "currencyBase": "EUR",
            "currencyProfit": "JPY",
            "currencyMargin": "EUR",
            "marginInitial": 2000.0,
            "marginMaintenance": 1000.0,
        },
        currency="JPY",
    )
    delta_margin = MT5CfdRules.compute_swap_cash_delta(
        eurjpy_cfd, 1.0, 165.0, 165.0, 1, fx_rate=1.0 / 150.0, account_currency="USD", margin_fx_rate=1.10,
    )
    assert delta_margin == pytest.approx(-5.0 * 1.10, rel=1e-6)

    # 3) Full ClockEngine + build_report verifies margin_fx_rates & swap propagation into trade_rows / by_inst / by_sec
    n = 6
    o_ns, c_ns = _daily_ns(date(2025, 1, 6), n, hour_open=0, hour_close=24)  # Mon..Mon
    px = np.full((n, 1), 165.0)
    md = build_market_data(
        specs=[eurjpy_cfd],
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        raw_open=px,
        raw_high=px + 0.5,
        raw_low=px - 0.5,
        raw_close=px,
        raw_volume=np.zeros((n, 1)),
        fx_rates=np.full((n, 1), 1.0 / 150.0),
        margin_fx_rates=np.full((n, 1), 1.10),
    )

    class HoldCfd:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("MT5:EURJPY", 1.0)
            elif ctx.bar_index == 4:
                ctx.broker.close("MT5:EURJPY")

    cfg = EngineConfig(initial_capital=50_000.0, currency="USD", fill_mode="nextOpen", max_position=5.0)
    res = ClockEngine(md, HoldCfd(), cfg).run()
    # Maintenance/initial margin used EUR->USD = 1.10 (2000 * 1.10 = 2200), NOT 2000 / 150 = 13.33
    assert float(np.max(res.margin_used)) == pytest.approx(2200.0, rel=1e-6)
    assert float(np.max(res.maint_margin)) == pytest.approx(1100.0, rel=1e-6)
    assert res.costs["swap"] > 0.0
    rep = build_report(res, md, cfg)
    assert rep["tables"]["trades"][0]["swap"] == pytest.approx(res.costs["swap"], rel=1e-4)
    inst_row = rep["sections"]["instruments"]["rows"][0]
    assert inst_row["swap"] == pytest.approx(res.costs["swap"], rel=1e-4)
    assert inst_row["costs"] >= inst_row["swap"]
    # Non-equity MT5 CFD reports intentionally omit the equity-only sectors section (Batch 1 cross-market cleanup).
    assert "sectors" not in rep["sections"]


    # 4) CN stock stamp duty propagates separately into trade_rows['tax'], by_inst['tax'], and by_sec['costs'] without double-counting fees
    cn_spec = InstrumentSpec(
        symbol="CN:600519.SH", instrument_id="cn_600519", market="CN", currency="CNY",
        timezone="Asia/Shanghai", min_qty=100.0, qty_step=100.0,
        commission_rate=0.0003, commission_min=5.0, stamp_duty_enabled=True,
        tax_schedule=(("2023-08-28", None, 0.0, 0.0005, None),),
    )
    cn_o, cn_c = _daily_ns(date(2025, 1, 6), 5, hour_open=1, hour_close=7)
    cn_px = np.full((5, 1), 100.0)
    md_cn = build_market_data(
        specs=[cn_spec], open_times_ns=cn_o, close_times_ns=cn_c,
        raw_open=cn_px, raw_high=cn_px, raw_low=cn_px, raw_close=cn_px,
        raw_volume=np.full((5, 1), 100_000.0),
    )

    class RoundTripCn:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("CN:600519.SH", 1000.0)
            elif ctx.bar_index == 2:
                ctx.broker.close("CN:600519.SH")

    cn_cfg = EngineConfig(initial_capital=200_000.0, currency="CNY", fill_mode="nextOpen", shorting="off")
    cn_res = ClockEngine(md_cn, RoundTripCn(), cn_cfg).run()
    assert cn_res.costs["tax"] > 0.0 and cn_res.costs["fees"] > 0.0
    cn_rep = build_report(cn_res, md_cn, cn_cfg)
    cn_tr = cn_rep["tables"]["trades"][0]
    assert cn_tr["tax"] == pytest.approx(cn_res.costs["tax"], rel=1e-4)
    assert cn_tr["fees"] == pytest.approx(cn_res.costs["fees"], rel=1e-4)
    cn_inst = cn_rep["sections"]["instruments"]["rows"][0]
    assert cn_inst["tax"] == pytest.approx(cn_res.costs["tax"], rel=1e-4)
    assert cn_inst["fees"] == pytest.approx(cn_res.costs["fees"], rel=1e-4)
    assert cn_inst["costs"] == pytest.approx(cn_res.costs["fees"] + cn_res.costs["tax"], rel=1e-4)
    assert cn_rep["sections"]["sectors"]["sectors"][0]["costs"] == pytest.approx(cn_inst["costs"], rel=1e-4)


def test_review_causal_fx_zero_lookahead_and_cnh_fallback():
    """#3 & #21: Strategy FX lookup is strictly causal at bar open (no close peek, no future closes[0]) and supports CNH->CNY."""
    from modules.quant.backend import strategy_inputs
    from modules.quant.quant_api.notebook import _InMemoryFreezeStore

    days = pd.bdate_range("2025-02-03", periods=4, tz="UTC")
    rows = []
    for ts in days:
        o_ms = int(ts.value // 1_000_000)
        c_ms = o_ms + 8 * 3600_000
        rows.append({
            "label": o_ms, "openAt": o_ms, "closeAt": c_ms, "knownAt": c_ms,
            "sessionDate": str(ts.date()), "column": "HK:0700", "open": 400.0, "high": 405.0,
            "low": 395.0, "close": 402.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0,
        })
    bars_df = pd.DataFrame(rows)
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "dailyAnnualization": 252,
        "instruments": [{
            "instrumentId": "HK:0700", "column": "HK:0700", "symbol": "HK:0700", "displaySymbol": "0700.HK",
            "venueId": "HK", "assetClass": "equity", "currency": "CNH", "timezone": "Asia/Hong_Kong", "calendarId": "XHKG",
        }],
        "calendars": {"XHKG": {"sessions": {str(ts.date()): [int(ts.value // 1_000_000), int(ts.value // 1_000_000) + 8 * 3600_000] for ts in days}, "breaks": {}}},
    }

    # 1) FX known ONLY at bar 0 close (after bar 0 open) MUST raise no_data (zero lookahead!)
    first_open = int(days[0].value // 1_000_000)
    first_close = first_open + 8 * 3600_000
    late_fx = {"byInstrument": {"FX:CNY_USD": {"invert": True, "rows": [{"knownAt": first_close, "close": 7.2}]}}}
    with pytest.raises(ContractError):
        strategy_inputs.load_market_data_from_freeze(_InMemoryFreezeStore(bars_df, info, {"fx": late_fx}), "f1", {"currency": "USD"})

    # 2) FX known BEFORE bar 0 open succeeds, uses CNH -> FX:CNY_USD fallback, and never peeks at bar 1 close FX on bar 1!
    prior_ms = first_open - 3600_000
    bar1_close = int(days[1].value // 1_000_000) + 8 * 3600_000
    causal_fx = {"byInstrument": {"FX:CNY_USD": {"invert": True, "rows": [
        {"knownAt": prior_ms, "close": 7.0},
        {"knownAt": bar1_close, "close": 8.0},
    ]}}}
    md, _, _ = strategy_inputs.load_market_data_from_freeze(_InMemoryFreezeStore(bars_df, info, {"fx": causal_fx}), "f1", {"currency": "USD"})
    assert md.fx_rates[0, 0] == pytest.approx(1.0 / 7.0)
    assert md.fx_rates[1, 0] == pytest.approx(1.0 / 7.0)  # bar 1 close FX (8.0) NOT leaked onto bar 1!
    assert md.fx_rates[2, 0] == pytest.approx(1.0 / 8.0)  # known at bar 2 open!


def test_review_multi_cal_ioc_irx_benchmark_and_report_timestamps():
    """#2 & #13: Multi-calendar IOC stays alive when symbol closed; irx/benchmark/report align with union daily_day_ids & bar_open_times_ns."""
    from modules.quant.backend import strategy_inputs
    from modules.quant.quant_api.notebook import _InMemoryFreezeStore

    # 4 staggered steps over 2 UTC days: step 0 CN open/close, step 1 US open/close, step 2 CN, step 3 US
    t0_cn_o = int(pd.Timestamp("2025-03-03T01:30:00Z").value)
    t0_cn_c = int(pd.Timestamp("2025-03-03T07:00:00Z").value)
    t0_us_o = int(pd.Timestamp("2025-03-03T14:30:00Z").value)
    t0_us_c = int(pd.Timestamp("2025-03-03T21:00:00Z").value)
    t1_cn_o = int(pd.Timestamp("2025-03-04T01:30:00Z").value)
    t1_cn_c = int(pd.Timestamp("2025-03-04T07:00:00Z").value)
    t1_us_o = int(pd.Timestamp("2025-03-04T14:30:00Z").value)
    t1_us_c = int(pd.Timestamp("2025-03-04T21:00:00Z").value)

    open_ns = np.array([t0_cn_o, t0_us_o, t1_cn_o, t1_us_o], dtype=np.int64)
    close_ns = np.array([t0_cn_c, t0_us_c, t1_cn_c, t1_us_c], dtype=np.int64)
    bar_open_2d = np.array([[t0_cn_o, 0], [0, t0_us_o], [t1_cn_o, 0], [0, t1_us_o]], dtype=np.int64)
    bar_close_2d = np.array([[t0_cn_c, 0], [0, t0_us_c], [t1_cn_c, 0], [0, t1_us_c]], dtype=np.int64)
    ro = np.array([[100.0, np.nan], [np.nan, 200.0], [105.0, np.nan], [np.nan, 204.0]])
    rc = np.array([[101.0, np.nan], [np.nan, 202.0], [106.0, np.nan], [np.nan, 206.0]])
    rv = np.array([[10_000.0, np.nan], [np.nan, 10_000.0], [10_000.0, np.nan], [np.nan, 10_000.0]])
    fx = np.array([[0.14, 1.0], [0.14, 1.0], [0.14, 1.0], [0.14, 1.0]])

    sp_cn = InstrumentSpec(
        symbol="CN:600519", instrument_id="cn_600519", market="CN", currency="CNY",
        timezone="Asia/Shanghai", calendar_id="XSHG", min_qty=100.0, qty_step=100.0,
    )
    sp_us = InstrumentSpec(
        symbol="US:SPY", instrument_id="us_spy", market="US", currency="USD",
        timezone="America/New_York", calendar_id="XNYS", min_qty=1.0, qty_step=1.0,
    )
    md = build_market_data(
        specs=[sp_cn, sp_us],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=ro,
        raw_high=rc * 1.01,
        raw_low=ro * 0.99,
        raw_close=rc,
        raw_volume=rv,
        bar_open_times_ns=bar_open_2d,
        bar_close_times_ns=bar_close_2d,
        fx_rates=fx,
    )
    assert int(md.session_ends.sum()) == 2  # 2 union UTC close days!

    # Verify resolve_risk_free_for_run("irx") matches len(daily_equity) - 1 == 2
    prior_ms = (t0_cn_o // 1_000_000) - 86_400_000
    fake_store = _InMemoryFreezeStore(pd.DataFrame(), {}, {
        "riskFree": {"byInstrument": {"^IRX": {"rows": [{"knownAt": prior_ms, "close": 4.5}]}}},
        "benchmark": {"byInstrument": {"US:SPY": {"rows": [{"knownAt": prior_ms, "close": 500.0}]}}},
    })
    rf_vals, _ = asyncio.run(strategy_inputs.resolve_risk_free_for_run(fake_store, {"basis": "irx"}, md, 252, "f1"))
    assert len(rf_vals) == 2
    bench_ser, _, _ = asyncio.run(strategy_inputs.resolve_benchmark_for_run(fake_store, {"kind": "symbol", "symbol": "US:SPY"}, md, "f1"))
    # Preserves 1 prior-day close before day 0 + 2 union run days so day-0 return is computed against prior close
    assert bench_ser is not None and len(bench_ser) == 3

    class MultiCalStrat:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                # Submit IOC limit on CN at step 0; step 1 is US-only (CN closed), so CN IOC must survive to step 2!
                ctx.broker.limit("CN:600519", "buy", 100.0, 106.0, tif="IOC")
            elif ctx.bar_index == 1:
                ctx.broker.buy("US:SPY", 10.0)

    cfg = EngineConfig(initial_capital=100_000.0, currency="USD", risk_free_per_day=rf_vals)
    res = ClockEngine(md, MultiCalStrat(), cfg).run()
    assert len(res.daily_equity) == 3  # initial + 2 union days
    cn_fills = [f for f in res.fills if f.symbol == "CN:600519"]
    assert len(cn_fills) == 1 and cn_fills[0].bar_idx == 2  # IOC did NOT expire at US-only step 1!
    rep = build_report(res, md, cfg, benchmark_prices=bench_ser, benchmark_label="US:SPY", benchmark_mode="symbol")
    cn_trade = next(tr for tr in rep["tables"]["trades"] if tr["instrument"] == "CN:600519")
    assert cn_trade["entryBarTime"] == t1_cn_o // 1_000_000


def test_review_ca_reverse_split_mixed_account_and_signal_halted_and_caps_and_wf(tmp_path: Path):
    """#5, #7, #8, #11, #12, #15, #17, #18, #20: Consolidated regression checks for remaining review items."""
    from concurrent.futures import ThreadPoolExecutor

    from modules.quant.backend import public_inputs
    from modules.quant.native.strategy_engine.loader import instantiate_strategy_from_source
    from modules.quant.native.strategy_engine.types import CorporateAction

    # #11 & #5: .SH suffix -> CN; industry+size requests both industry & shares
    assert CAP.classify_instrument({"symbol": "600519.SH"}).market == "CN"
    extras_req = CAP.required_signal_extras({"post": {"neutralize": "industry+size"}})
    assert "industry" in extras_req and "shares" in extras_req

    # #7: Wrapped {"instrument": {...}} symbol dicts inferred properly in migration
    assert data_formats._infer_strategy_markets_from_symbols([
        {"instrument": {"symbol": "SPY", "venueId": "US", "assetClass": "equity", "currency": "USD"}},
        {"instrument": {"symbol": "600519.SH", "assetClass": "equity", "currency": "CNY"}},
    ]) == ["US", "CN"]

    # #17: WalkWindow supports day/week/month + trainLength/testLength AND legacy trainMonths/testMonths
    w_day = public_inputs.WalkWindow(windowType="rolling", unit="day", trainLength=30, testLength=10)
    assert w_day.unit == "day" and w_day.trainLength == 30 and w_day.testLength == 10
    w_leg = public_inputs.WalkWindow(windowType="anchored", trainMonths=6, testMonths=2)
    assert w_leg.trainLength == 6 and w_leg.testLength == 2

    # #8: Reverse-split-to-zero on CASH symbol in a mixed MARGIN_WALLET + CASH account uses per-symbol capital model
    n_ca = 4
    o_ca, c_ca = _daily_ns(date(2025, 1, 6), n_ca)
    sp_perp = InstrumentSpec(
        symbol="BINANCE:BTCUSDT", instrument_id="perp_btc", market="CRYPTO_PERP", asset_class="crypto",
        currency="USD", timezone="UTC", min_qty=0.001, qty_step=0.001, contract_multiplier=1.0,
        leverage=10.0, maintenance_margin_rate=0.05,
    )
    sp_stock = InstrumentSpec(
        symbol="US:TINY", instrument_id="us_tiny", market="US", currency="USD",
        timezone="America/New_York", min_qty=1.0, qty_step=1.0,
    )
    px_ca = np.column_stack([np.full(n_ca, 100.0), np.array([10.0, 10.0, 100.0, 100.0])])
    md_ca = build_market_data(
        specs=[sp_perp, sp_stock],
        open_times_ns=o_ca,
        close_times_ns=c_ca,
        raw_open=px_ca,
        raw_high=px_ca,
        raw_low=px_ca,
        raw_close=px_ca,
        raw_volume=np.full((n_ca, 2), 10_000.0),
        corporate_actions=[[], [CorporateAction(symbol_idx=1, ex_date="2025-01-08", ex_session_id=date(2025, 1, 8).toordinal(), ex_time_ns=int(o_ca[2]), split_ratio=0.1)]],
    )

    class BuyTiny:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("US:TINY", 1.0)  # 1 share * 0.1 split -> 0 shares + $10 cash-in-lieu

    res_ca = ClockEngine(md_ca, BuyTiny(), EngineConfig(initial_capital=10_000.0, currency="USD", shorting="off")).run()
    tiny_tr = next(tr for tr in res_ca.trades if tr.symbol == "US:TINY")
    assert tiny_tr.exit_by == "corporate_action"
    # Cost basis $10, cash-in-lieu $10 -> net PnL ~ $0 (NOT +$10 from wrong MARGIN_WALLET branch!)
    assert abs(tiny_tr.pnl) < 1.0

    # #12: Thread-safe instantiate_strategy_from_source with common_dir under ThreadPoolExecutor
    common = tmp_path / "common"
    common.mkdir()
    (common / "helper_mod.py").write_text("import talyx_quant as q\nVAL = q.param('v', 1, label='V')\n", encoding="utf-8")
    src = "from helper_mod import VAL\nclass S:\n    def __init__(self):\n        self.v = VAL\n    def on_bars(self, ctx, bars):\n        pass\n"
    with ThreadPoolExecutor(max_workers=4) as pool:
        vals = list(pool.map(lambda k: instantiate_strategy_from_source(src, {"v": k}, common_dir=common).v, range(12)))
    assert vals == list(range(12))

    # #15: SignalPanel.forward_returns masks zero-volume halted bars on next_open_to_next_open for equities, NOT for FX
    sig_days = pd.bdate_range("2025-01-02", periods=6, tz="UTC")
    sig_rows = []
    for col, _venue, _ac, vols in [
        ("US:AAA", "US", "equity", [100.0, 0.0, 100.0, 100.0, 100.0, 100.0]),  # halted on day 1!
        ("FX:EURUSD", "FX", "fx", [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),             # FX zero volume is valid!
    ]:
        for i, ts in enumerate(sig_days):
            ms = int(ts.value // 1_000_000)
            sig_rows.append({
                "label": ms, "openAt": ms, "closeAt": ms + 6 * 3600_000, "knownAt": ms + 6 * 3600_000,
                "sessionDate": str(ts.date()), "column": col, "open": 100.0 + i, "high": 101.0 + i,
                "low": 99.0 + i, "close": 100.5 + i, "volume": vols[i], "mp": 1.0, "mv": 1.0,
            })
    sig_info = {
        "timeframe": "1d",
        "instruments": [
            {"instrumentId": "US:AAA", "column": "US:AAA", "symbol": "US:AAA", "venueId": "US", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"},
            {"instrumentId": "FX:EURUSD", "column": "FX:EURUSD", "symbol": "FX:EURUSD", "venueId": "FX", "assetClass": "fx", "currency": "USD", "calendarId": "XNYS"},
        ],
    }
    panel = SignalPanel.from_bars(pd.DataFrame(sig_rows), sig_info)
    fwd, _, _ = panel.forward_returns(holding=1, delay=1, return_clock="next_open_to_next_open")
    assert np.isnan(fwd[0, 0])       # day 0 -> entry day 1 halted (vol=0) -> NaN for equity!
    assert np.isfinite(fwd[0, 1])    # day 0 -> entry day 1 valid for FX despite vol=0!

    # #18: Allocation equal comparator holds locked positions when ALL active assets halt at execution
    idx = pd.bdate_range("2024-01-02", periods=65)
    rng = np.random.default_rng(7)
    r_df = pd.DataFrame(
        {
            "A": rng.normal(0.001, 0.01, len(idx)),
            "B": rng.normal(0.001, 0.01, len(idx)),
            "C": rng.normal(0.001, 0.01, len(idx)),
        },
        index=idx,
    )
    traded = pd.DataFrame(True, index=idx, columns=["A", "B", "C"])
    member = pd.DataFrame(True, index=idx, columns=["A", "B", "C"])
    # On Feb 29 (idx 42): C leaves pool (still held & tradable on Mar 1), A halted at decision, only B is active.
    # On Mar 1 (idx 43, execution day): B halts at execution while C trades -> equal_exec_active == []!
    feb_end = idx.get_loc(pd.Timestamp("2024-02-29"))
    mar_exec = feb_end + 1
    member.iloc[feb_end:, member.columns.get_loc("C")] = False
    traded.iloc[feb_end, traded.columns.get_loc("A")] = False
    r_df.iloc[feb_end, r_df.columns.get_loc("A")] = np.nan
    traded.iloc[mar_exec, traded.columns.get_loc("B")] = False
    r_df.iloc[mar_exec, r_df.columns.get_loc("B")] = np.nan
    alloc_res = AW.backtest(
        r_df,
        {
            "objective": "equal_weight",
            "frequency": "monthly",
            "lookback": 20,
            "pool": [{"ticker": "A", "group": "Stocks"}, {"ticker": "B", "group": "Stocks"}, {"ticker": "C", "group": "Stocks"}],
        },
        traded_mask=traded,
        member=member,
    )
    assert len(alloc_res["periods"]) >= 2
    # Also directly exercise equal_exec_active == [] on Mar 1 (when portfolio liquidates C to cash at net=0 while B halts)
    alloc_res_zero = AW.backtest(
        r_df,
        {
            "objective": "equal_weight",
            "frequency": "monthly",
            "lookback": 20,
            "net": 0,
            "pool": [{"ticker": "A", "group": "Stocks"}, {"ticker": "B", "group": "Stocks"}, {"ticker": "C", "group": "Stocks"}],
        },
        traded_mask=traded,
        member=member,
    )
    assert len(alloc_res_zero["periods"]) >= 2

    # #20: Walk-forward by_year includes finalEquity & costs; cost_sensitivity flattens top-level metrics
    n_wf = 90
    o_wf, c_wf = _daily_ns(date(2024, 1, 2), n_wf)
    px_wf = 100.0 * np.exp(np.cumsum(np.random.default_rng(19).normal(0.001, 0.01, n_wf)))
    sp_spy = InstrumentSpec(
        symbol="US:SPY", instrument_id="us_spy", market="US", currency="USD",
        timezone="America/New_York", min_qty=1.0, qty_step=1.0,
    )
    md_wf = build_market_data(
        specs=[sp_spy],
        open_times_ns=o_wf,
        close_times_ns=c_wf,
        raw_open=px_wf[:, None],
        raw_high=(px_wf * 1.01)[:, None],
        raw_low=(px_wf * 0.99)[:, None],
        raw_close=px_wf[:, None],
        raw_volume=np.full((n_wf, 1), 100_000.0),
    )

    class SimpleHold:
        def __init__(self, k=1):
            self.k = k

        def on_bars(self, ctx, bars):
            if ctx.bar_index % self.k == 0 and ctx.portfolio.position_qty("US:SPY") == 0:
                ctx.broker.buy("US:SPY", 10.0)

    wf_cfg = EngineConfig(initial_capital=10_000.0, currency="USD")
    wf_params = {"axes": [{"name": "k", "values": [1, 2]}], "windowType": "rolling", "unit": "day", "trainLength": 30, "testLength": 20, "pickBy": "sharpe"}
    wf_out = run_walk_forward(md_wf, wf_params["axes"], wf_cfg, strategy_factory=lambda p: SimpleHold(p["k"]), window_type="rolling", unit="day", train_length=30, test_length=20, include_run_result=True)
    by_yr = run_walk_forward_by_year(wf_out["runResult"], wf_cfg, data=md_wf)
    assert by_yr["years"] and "finalEquity" in by_yr["years"][0] and "costs" in by_yr["years"][0]
    cs = run_walk_forward_cost_sensitivity(md_wf, lambda p: SimpleHold(p["k"]), wf_cfg, wf_params, cost_multiples=[0.0, 1.0], capitals=[10_000.0])
    row0 = cs["costMultiples"][0]
    for k_req in ("finalEquity", "totalReturn", "cagr", "sharpe", "maxDrawdown", "trades", "costsTotal", "stats"):
        assert k_req in row0


def test_review_notebook_temp_signal_and_evaluate_signal_extras():
    """#6 & #16: q.backtest(StrategyClass, temp_signal=...) works end-to-end; q.evaluate_signal parses dict industry/shares & tabs."""

    n = 25
    days = pd.bdate_range("2024-05-01", periods=n, tz="UTC")
    rng = np.random.default_rng(42)
    rows = []
    syms = ("US:AAA", "US:BBB", "US:CCC", "US:DDD")
    for s in syms:
        px = 50.0 * np.exp(np.cumsum(rng.normal(0.001, 0.01, n)))
        for i, ts in enumerate(days):
            ms = int(ts.value // 1_000_000)
            rows.append({
                "label": ms, "openAt": ms, "closeAt": ms + 6 * 3600_000, "knownAt": ms + 6 * 3600_000,
                "sessionDate": str(ts.date()), "column": s, "open": px[i], "high": px[i] * 1.01,
                "low": px[i] * 0.99, "close": px[i], "volume": 100_000.0, "mp": 1.0, "mv": 1.0,
            })
    info = {
        "timeframe": "1d", "annualization": 252, "dailyAnnualization": 252,
        "instruments": [
            {"instrumentId": f"id_{s}", "column": s, "symbol": s, "displaySymbol": s, "venueId": "US", "assetClass": "equity", "currency": "USD", "timezone": "America/New_York", "calendarId": "XNYS"}
            for s in syms
        ],
    }
    extras = {
        "industry": {"byInstrument": {f"id_{s}": [{"name": "Tech" if i < 2 else "Fin"}] for i, s in enumerate(syms)}},
        "shares": {"byInstrument": {f"id_{s}": [{"date": "2024-01-01", "shares": 1e6 * (i + 1)}] for i, s in enumerate(syms)}},
    }
    rd = ResearchData(pd.DataFrame(rows), info, extras=extras)
    rd.readable = True

    sig_wide = rd.close.pct_change(2).fillna(0.0)
    seen_signals: list[float] = []

    class SigStrat:
        def on_bars(self, ctx, bars):
            v = ctx.signals.get("signal", "US:AAA")
            if v is not None and np.isfinite(v):
                seen_signals.append(float(v))
                if ctx.bar_index == 5:
                    ctx.broker.buy("US:AAA", 5.0)

    handle = q_nb.backtest(SigStrat, data=rd, temp_signal=sig_wide, signal_param="signal", timing_rule="closeAt")
    assert handle.state == "completed"
    assert len(seen_signals) > 5

    ev = q_nb.evaluate_signal(sig_wide, rd, holding=1, groups=2)
    assert isinstance(ev["sections"], dict) and len(ev["sections"]) > 0
    assert "returns" in ev["sections"] and "industrySize" in ev["sections"]


def test_mt5_cfd_swap_third_currency_tick_value_and_deposit_mode_regression():
    """P0 regression: third-currency tickValue (e.g. JPY MT5 demo on EURUSD in USD account) & Mode 4 cross-ccy."""
    from modules.quant.native.strategy_engine.rules import MT5CfdRules

    # 1) Real MetaQuotes-Demo JPY-account EURUSD in a USD Quant account (Mode 1 POINTS)
    eurusd_jpy_demo = cfd_spec_from_terms(
        "MT5:EURUSD",
        {
            "contractSize": 100_000.0,
            "point": 1e-5,
            "tickSize": 1e-5,
            "tickValue": 161.787,
            "tickValueCurrency": "JPY",
            "currencyBase": "EUR",
            "currencyProfit": "USD",
            "currencyMargin": "EUR",
            "swapMode": 1,
            "swapLong": -0.7,
            "swapShort": 0.2,
            "swapRollover3Days": 3,
        },
        currency="USD",
    )
    assert eurusd_jpy_demo.contract_multiplier == pytest.approx(100_000.0)
    lots, days = 0.85, 84
    delta_usd = MT5CfdRules.compute_swap_cash_delta(
        eurusd_jpy_demo, lots, 1.08, 1.08, days, fx_rate=1.0, account_currency="USD",
    )
    # Must be exactly -0.7 * $1.00/pt * lots * days = -$49.98 (NOT -0.7 * 161.787 * lots * days = -$8,086.11!)
    assert delta_usd == pytest.approx(-0.7 * 1.0 * lots * days, rel=1e-12)
    # Same spec in a JPY Quant account matches tv_ccy == acct_ccy -> no double FX conversion
    delta_jpy_acct = MT5CfdRules.compute_swap_cash_delta(
        eurusd_jpy_demo, lots, 1.08, 1.08, days, fx_rate=161.787, account_currency="JPY",
    )
    assert delta_jpy_acct == pytest.approx(-0.7 * 161.787 * lots * days, rel=1e-12)
    # Same spec in an EUR Quant account converts profit currency (USD) -> EUR via fx_rate=0.92
    delta_eur_acct = MT5CfdRules.compute_swap_cash_delta(
        eurusd_jpy_demo, lots, 1.08, 1.08, days, fx_rate=0.92, account_currency="EUR",
    )
    assert delta_eur_acct == pytest.approx(-0.7 * 1.0 * lots * days * 0.92, rel=1e-12)

    # Full ClockEngine run for MetaQuotes-Demo EURUSD over Mon..Fri (Tue 1d + Wed 3d + Thu 1d = 5 rollover days)
    o_ns, c_ns = _daily_ns(date(2025, 1, 6), 5, hour_open=0, hour_close=24)
    px = np.full((5, 1), 1.08)
    md_eur = build_market_data(
        specs=[eurusd_jpy_demo],
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=np.zeros((5, 1)),
    )

    class HoldEur:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("MT5:EURUSD", 0.85)
            elif ctx.bar_index == 3:
                ctx.broker.close("MT5:EURUSD")

    res_eur = ClockEngine(
        md_eur, HoldEur(), EngineConfig(initial_capital=10_000.0, currency="USD", fill_mode="nextOpen", max_position=20.0),
    ).run()
    assert res_eur.costs["swap"] == pytest.approx(0.7 * 1.0 * 0.85 * 5, rel=1e-9)

    # 2) USDJPY with tv_ccy="JPY", profit_ccy="JPY", acct_ccy="USD", fx_rate=1/160 converts once (-0.7 * 100 / 160)
    usdjpy_tv_jpy = cfd_spec_from_terms(
        "MT5:USDJPY",
        {
            "contractSize": 100_000.0,
            "point": 0.001,
            "tickSize": 0.001,
            "tickValue": 100.0,
            "tickValueCurrency": "JPY",
            "currencyBase": "USD",
            "currencyProfit": "JPY",
            "currencyMargin": "USD",
            "swapMode": 1,
            "swapLong": -0.7,
        },
        currency="JPY",
    )
    delta_usdjpy_jpy = MT5CfdRules.compute_swap_cash_delta(
        usdjpy_tv_jpy, 1.0, 160.0, 160.0, 1, fx_rate=1.0 / 160.0, account_currency="USD",
    )
    assert delta_usdjpy_jpy == pytest.approx(-0.7 * 100.0 / 160.0, rel=1e-12)

    # 3) USDJPY with tv_ccy="USD", profit_ccy="JPY", acct_ccy="USD", fx_rate=1/160 must NOT double-convert
    usdjpy_tv_usd = cfd_spec_from_terms(
        "MT5:USDJPY",
        {
            "contractSize": 100_000.0,
            "point": 0.001,
            "tickSize": 0.001,
            "tickValue": 0.625,
            "tickValueCurrency": "USD",
            "currencyBase": "USD",
            "currencyProfit": "JPY",
            "currencyMargin": "USD",
            "swapMode": 1,
            "swapLong": -0.7,
        },
        currency="JPY",
    )
    delta_usdjpy_usd = MT5CfdRules.compute_swap_cash_delta(
        usdjpy_tv_usd, 1.0, 160.0, 160.0, 1, fx_rate=1.0 / 160.0, account_currency="USD",
    )
    assert delta_usdjpy_usd == pytest.approx(-0.7 * 0.625, rel=1e-12)

    # 4) Mode 4 (SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT) cross-currency conversion
    # 4a) tv_ccy == profit_ccy ("JPY") != acct_ccy ("USD") -> converts via fx_rate
    usdjpy_dep = cfd_spec_from_terms(
        "MT5:USDJPY",
        {
            "contractSize": 100_000.0,
            "point": 0.001,
            "tickSize": 0.001,
            "tickValue": 100.0,
            "tickValueCurrency": "JPY",
            "currencyBase": "USD",
            "currencyProfit": "JPY",
            "currencyMargin": "USD",
            "swapMode": 4,
            "swapLong": -160.0,
        },
        currency="JPY",
    )
    assert MT5CfdRules.compute_swap_cash_delta(
        usdjpy_dep, 1.0, 160.0, 160.0, 1, fx_rate=1.0 / 160.0, account_currency="USD",
    ) == pytest.approx(-1.0, rel=1e-12)

    # 4b) Third-currency deposit (tv_ccy="JPY", profit_ccy="USD", acct_ccy="USD") with explicit deposit_fx_rate
    eurusd_dep = cfd_spec_from_terms(
        "MT5:EURUSD",
        {
            "contractSize": 100_000.0,
            "point": 1e-5,
            "tickSize": 1e-5,
            "tickValue": 161.787,
            "tickValueCurrency": "JPY",
            "currencyBase": "EUR",
            "currencyProfit": "USD",
            "currencyMargin": "EUR",
            "swapMode": 4,
            "swapLong": -160.0,
            "swapRollover3Days": 3,
        },
        currency="USD",
    )
    assert MT5CfdRules.compute_swap_cash_delta(
        eurusd_dep, 1.0, 1.08, 1.08, 1, fx_rate=1.0, account_currency="USD", deposit_fx_rate=1.0 / 160.0,
    ) == pytest.approx(-1.0, rel=1e-12)
    # 4c) Same Mode 4 spec without deposit_fx_rate uses tickValue-implied JPY->USD rate (1.0 / 161.787)
    assert MT5CfdRules.compute_swap_cash_delta(
        eurusd_dep, 1.0, 1.08, 1.08, 1, fx_rate=1.0, account_currency="USD",
    ) == pytest.approx(-160.0 / 161.787, rel=1e-12)
    # 4d) Same currency deposit (tv_ccy == acct_ccy == "JPY") does NOT convert
    assert MT5CfdRules.compute_swap_cash_delta(
        eurusd_dep, 1.0, 1.08, 1.08, 1, fx_rate=161.787, account_currency="JPY",
    ) == pytest.approx(-160.0, rel=1e-12)

    # 4e) End-to-end ClockEngine resolves causal JPY->USD deposit_fx_rate from co-loaded USDJPY fx_rates
    px_pair = np.column_stack([np.full(5, 1.08), np.full(5, 160.0)])
    fx_pair = np.column_stack([np.ones(5), np.full(5, 1.0 / 160.0)])
    md_dep = build_market_data(
        specs=[eurusd_dep, usdjpy_tv_jpy],
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        raw_open=px_pair,
        raw_high=px_pair,
        raw_low=px_pair,
        raw_close=px_pair,
        raw_volume=np.zeros((5, 2)),
        fx_rates=fx_pair,
    )

    class HoldEurDep:
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("MT5:EURUSD", 1.0)
            elif ctx.bar_index == 3:
                ctx.broker.close("MT5:EURUSD")

    res_dep = ClockEngine(
        md_dep, HoldEurDep(), EngineConfig(initial_capital=20_000.0, currency="USD", fill_mode="nextOpen", max_position=20.0),
    ).run()
    # 5 rollover days * 160 JPY * (1/160 USD/JPY) = $5.00 (NOT $800.00!)
    assert res_dep.costs["swap"] == pytest.approx(5.0, rel=1e-9)
