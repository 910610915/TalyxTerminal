"""Taiwan stock (TW) Phase 1 Quant strategy rules, Rust parity, and freeze boundary tests.

Covers Taiwan Phase 1 Quant strategy rules and verification cases:
- Python ``terms.py`` <-> Rust ``rules.rs`` parity on TW 2-phase ticks (pre/post 2027-07-05) & ETF ticks
- Exact integer-cent cross-band daily price limits (6488.TWO, 2330.TW, 1101.TW, 9.10, 0.05, pre-2015 7%, IPO 5d, safety valve, ETF unlimited)
- Rust ``can_fill_bar`` limit_up / limit_down rejection, ETF non-gating, same-day buy+sell (no T+1 lock), 1,000-share lot + odd-lot full sell
- Statutory STT (0.3% equity vs 0.1% ETF & TDR), currency-aware min commission & default capital (2330.TW vs 00687C.TWO vs CNY counter)
- ``StockMargin`` borrow fee and margin loan interest accrual on TW
- ``_freeze_financials_extra()`` raising ``ContractError("unsupported")`` when requesting financials on TW
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.market.backend import terms as market_terms
from modules.market.backend.app import Market
from modules.market.backend.public_results import InstrumentTerms
from modules.quant.backend import freeze_extras, strategy_settings, strategy_specs
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.run_data_plan import build_run_data_plan, required_market_specs
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import allocation_prices
from modules.quant.native import capabilities as CAP
from modules.quant.native.fundamentals import FundamentalsCursor, build_fundamentals_dataset
from modules.quant.native.strategy_engine import TWStockRules, rules_for_market
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.types import (
    EngineConfig,
    InstrumentSpec,
    OrderSide,
    OrderStatus,
)
from modules.quant.quant_api.strategy import Strategy

DAY_NS = 86_400_000_000_000


def _ts_ns(day_iso: str, hour_utc: int = 1, minute_utc: int = 0) -> int:
    d = date.fromisoformat(day_iso)
    return int(datetime(d.year, d.month, d.day, hour_utc, minute_utc, tzinfo=UTC).timestamp()) * 1_000_000_000


def _seed_tw_market(root: Path) -> tuple[Market, dict[str, str]]:
    market = Market(None, root / "market", sources=[])
    asyncio.run(market.start(load_catalogs=False))
    rows = [
        ("TW:2330.TW", {"code": "2330.TW", "name": "TSMC", "assetClass": "equity", "securityType": "common_stock", "currency": "TWD", "calendarId": "XTAI"}),
        ("TW:6488.TWO", {"code": "6488.TWO", "name": "GlobalWafers", "assetClass": "equity", "securityType": "common_stock", "currency": "TWD", "calendarId": "XTAI"}),
        ("TW:1101.TW", {"code": "1101.TW", "name": "TCC", "assetClass": "equity", "securityType": "common_stock", "currency": "TWD", "calendarId": "XTAI"}),
        ("TW:910322.TW", {"code": "910322.TW", "name": "Kangshifu TDR", "assetClass": "equity", "securityType": "depositary_receipt", "currency": "TWD", "calendarId": "XTAI"}),
        ("TW:0050.TW", {"code": "0050.TW", "name": "Yuanta Taiwan 50", "assetClass": "fund", "securityType": "etf", "currency": "TWD", "calendarId": "XTAI"}),
        ("TW:00662.TW", {"code": "00662.TW", "name": "Fubon NASDAQ", "assetClass": "fund", "securityType": "etf", "currency": "TWD", "calendarId": "XTAI"}),
        ("TW:00687C.TWO", {"code": "00687C.TWO", "name": "Cathay 20Y UST USD", "assetClass": "fund", "securityType": "etf", "currency": "USD", "calendarId": "XTAI"}),
        ("TW:00636K.TW", {"code": "00636K.TW", "name": "Cathay China A50 CNY", "assetClass": "fund", "securityType": "etf", "currency": "CNY", "calendarId": "XTAI"}),
    ]
    ids: dict[str, str] = {}
    for key, rec in rows:
        ids[key] = market.identity.upsert_listings("TW", [rec], source="twse")[0]
    return market, ids


@pytest.fixture(scope="module")
def tw_market(tmp_path_factory: pytest.TempPathFactory):
    market, ids = _seed_tw_market(tmp_path_factory.mktemp("tw_strategy_rules_market"))
    try:
        yield market, ids
    finally:
        asyncio.run(market.close())


def _validated_tw_terms(market: Market, instrument_ids: list[str]) -> dict[str, dict[str, Any]]:
    res = asyncio.run(market.public.terms({"symbols": instrument_ids}))
    out: dict[str, dict[str, Any]] = {}
    for item in res["items"]:
        validated = InstrumentTerms.model_validate(item)
        out[validated.instrumentId] = item
    return out


def _tw_spec_from_market(
    market: Market,
    iid: str,
    column: str,
    run_override: dict[str, Any] | None = None,
) -> tuple[InstrumentSpec, dict[str, Any], dict[str, Any]]:
    rec = dict(market.identity.record(iid))
    rec["column"] = column
    terms_by_id = _validated_tw_terms(market, [iid])
    _, eff_run = strategy_settings.resolve([rec], run_override or {}, terms_by_id=terms_by_id)
    explicit_costs = set(((run_override or {}).get("costs") or {}).keys())
    spec = strategy_specs._spec_from_instrument(
        rec,
        eff_run,
        terms_by_id[iid],
        explicit_costs=explicit_costs,
        terms_checked=True,
    )
    return spec, terms_by_id[iid], eff_run


# ── 1. Python terms.py <-> Rust rules.rs Tick Parity (2-Phase & ETF) ─────────


@pytest.mark.parametrize(
    ("key", "day", "price", "expected_tick"),
    [
        # Stock Phase 1 (through 2027-07-04), left-closed right-open [lo, hi)
        ("TW:2330.TW", "2026-12-24", 9.99, 0.01),
        ("TW:2330.TW", "2026-12-24", 10.00, 0.05),
        ("TW:2330.TW", "2026-12-24", 49.95, 0.05),
        ("TW:2330.TW", "2026-12-24", 50.00, 0.1),
        ("TW:2330.TW", "2026-12-24", 99.90, 0.1),
        ("TW:2330.TW", "2026-12-24", 100.00, 0.5),
        ("TW:2330.TW", "2026-12-24", 499.50, 0.5),
        ("TW:2330.TW", "2026-12-24", 500.00, 1.0),
        ("TW:2330.TW", "2026-12-24", 999.00, 1.0),
        ("TW:2330.TW", "2026-12-24", 1000.00, 5.0),
        ("TW:2330.TW", "2027-07-04", 1000.00, 5.0),
        # Stock Phase 2 (from 2027-07-05: >= 500 -> 1.0)
        ("TW:2330.TW", "2027-07-05", 499.50, 0.5),
        ("TW:2330.TW", "2027-07-05", 500.00, 1.0),
        ("TW:2330.TW", "2027-07-05", 1000.00, 1.0),
        ("TW:2330.TW", "2027-07-05", 2120.00, 1.0),
        # TDR uses stock 6-band tick schedule
        ("TW:910322.TW", "2026-12-24", 1000.00, 5.0),
        ("TW:910322.TW", "2027-07-05", 1000.00, 1.0),
        # ETF / fund 2-band tick schedule (<50: 0.01, >=50: 0.05)
        ("TW:0050.TW", "2026-12-24", 49.99, 0.01),
        ("TW:0050.TW", "2026-12-24", 50.00, 0.05),
        ("TW:0050.TW", "2026-12-24", 87.05, 0.05),
        ("TW:00687C.TWO", "2026-12-24", 31.25, 0.01),
        ("TW:00687C.TWO", "2026-12-24", 50.00, 0.05),
    ],
)
def test_tw_tick_schedule_python_rust_parity(tw_market, key: str, day: str, price: float, expected_tick: float) -> None:
    market, ids = tw_market
    spec, item, _ = _tw_spec_from_market(market, ids[key], key)
    assert all(phase["inclusiveUpper"] is False for phase in item["stock"]["tickSchedule"])
    rust_tick = TWStockRules().tick_size(spec, price, day)
    spread_table = market_terms.resolve_tw_spread_table(market.identity.record(ids[key]))
    py_tick = float(market_terms.tick("TW", price, day, spread_table))
    assert rust_tick == pytest.approx(expected_tick)
    assert rust_tick == pytest.approx(py_tick)


# ── 2. Exact Integer-Cent Cross-Band Daily Price Limits ──────────────────────


@pytest.mark.parametrize(
    ("day", "ref_close", "exp_lower", "exp_upper"),
    [
        # 6488.TWO cross-band (516 -> 567.00 / 464.50)
        ("2026-12-24", 516.00, "464.50", "567.00"),
        # 2330.TW pre- vs post-2027-07-05 tick reform
        ("2026-12-24", 2065.00, "1860.00", "2270.00"),
        ("2027-07-05", 2065.00, "1859.00", "2271.00"),
        # 1101.TW 0.05 band
        ("2026-12-24", 23.45, "21.15", "25.75"),
        # Cross 10.00 boundary: 9.10 * 1.1 = 10.01 -> floor to 0.05 = 10.00; 9.10 * 0.9 = 8.19 -> 8.19
        ("2026-12-24", 9.10, "8.19", "10.00"),
        # Minimum 1-tick protection
        ("2026-12-24", 0.05, "0.04", "0.06"),
        # Pre-2015-06-01 7% regime
        ("2015-05-29", 100.00, "93.00", "107.00"),
    ],
)
def test_tw_cross_band_price_limits_oracles(day: str, ref_close: float, exp_lower: str, exp_upper: str) -> None:
    days = np.asarray(["2015-05-28", day], dtype="datetime64[D]")
    rc = np.asarray([ref_close, ref_close], dtype=np.float64)
    rh = np.asarray([ref_close, ref_close], dtype=np.float64)
    rl = np.asarray([ref_close, ref_close], dtype=np.float64)
    steps = np.ones(2, dtype=np.float64)
    _, raw_lo, raw_hi, _, _, _, _, _ = market_terms.tw_price_limits_vec(days, rc, rh, rl, steps)
    assert raw_lo[0] is None and raw_hi[0] is None
    assert raw_lo[1] == exp_lower
    assert raw_hi[1] == exp_upper


def test_tw_price_limits_ipo_safety_valve_and_fund_unlimited() -> None:
    # IPO first 5 trading days (days_since_listing 0..4) have no limit; day 5 enforces ±10%.
    days = np.asarray([f"2026-12-0{i}" for i in range(1, 7)], dtype="datetime64[D]")
    px = np.full(6, 100.0, dtype=np.float64)
    steps = np.ones(6, dtype=np.float64)
    dsl = np.arange(6, dtype=np.int64)
    _, raw_lo, raw_hi, _, _, _, _, _ = market_terms.tw_price_limits_vec(
        days, px, px, px, steps, days_since_listing=dsl
    )
    assert all(raw_lo[i] is None and raw_hi[i] is None for i in range(5))
    assert raw_lo[5] == "90.00" and raw_hi[5] == "110.00"

    # Safety valve: traded raw high > raw upper degrades that session to unlimited.
    rh_exceeded = np.array([100.0, 125.0], dtype=np.float64)
    rl_ok = np.array([100.0, 99.0], dtype=np.float64)
    rc_ok = np.array([100.0, 115.0], dtype=np.float64)
    _, lo_sv, hi_sv, _, _, _, _, ev_sv = market_terms.tw_price_limits_vec(
        np.asarray(["2026-12-23", "2026-12-24"], dtype="datetime64[D]"),
        rc_ok,
        rh_exceeded,
        rl_ok,
        np.ones(2, dtype=np.float64),
    )
    assert lo_sv[1] is None and hi_sv[1] is None
    assert "no-limit" in ev_sv[1]


# ── 3. Tax, Commission, Multi-Currency Capital, Lots, Same-Day & Limit Gating ─


def test_tw_commission_stt_multicurrency_capital_and_defaults(tw_market) -> None:
    market, ids = tw_market

    # 2330.TW (common_stock, TWD): 5,000,000 TWD capital, TW:0050.TW benchmark, 14.25 bps, 20 TWD min, 0.3% sell STT
    sp_2330, _, run_2330 = _tw_spec_from_market(market, ids["TW:2330.TW"], "TW:2330.TW")
    assert run_2330["capital"] == pytest.approx(5_000_000.0)
    assert run_2330["currency"] == "TWD"
    assert run_2330["benchmark"] == {"kind": "symbol", "symbol": "TW:0050.TW"}
    assert run_2330["costs"]["commissionBps"] == pytest.approx(14.25)
    assert sp_2330.min_qty == 1000.0 and sp_2330.qty_step == 1000.0
    assert sp_2330.odd_lot_sell_only is True and sp_2330.odd_lot_sell_all is True
    assert sp_2330.sell_after_trading_days == 0
    assert sp_2330.timezone == "Asia/Taipei"

    rules = rules_for_market("TW")
    assert isinstance(rules, TWStockRules)
    assert rules.is_t_plus_1(sp_2330) is False
    buy_fee, buy_tax = rules.commission_and_tax(sp_2330, OrderSide.BUY, 1000.0, 2000.0, "2026-12-24")
    sell_fee, sell_tax = rules.commission_and_tax(sp_2330, OrderSide.SELL, 1000.0, 2000.0, "2026-12-24")
    assert buy_fee == pytest.approx(2850.0) and buy_tax == 0.0
    assert sell_fee == pytest.approx(2850.0) and sell_tax == pytest.approx(6000.0)
    small_fee, _ = rules.commission_and_tax(sp_2330, OrderSide.BUY, 1000.0, 10.0, "2026-12-24")
    assert small_fee == pytest.approx(20.0)

    # 910322.TW (TDR, TWD): 0.1% sell STT (NOT 0.3%)
    sp_tdr, _, _ = _tw_spec_from_market(market, ids["TW:910322.TW"], "TW:910322.TW")
    _, tdr_buy_tax = rules.commission_and_tax(sp_tdr, OrderSide.BUY, 1000.0, 100.0, "2026-12-24")
    _, tdr_sell_tax = rules.commission_and_tax(sp_tdr, OrderSide.SELL, 1000.0, 100.0, "2026-12-24")
    assert tdr_buy_tax == 0.0
    assert tdr_sell_tax == pytest.approx(100.0)  # 100,000 * 0.001

    # 0050.TW (ETF, TWD): 0.1% sell STT, 5,000,000 TWD capital
    sp_0050, _, run_0050 = _tw_spec_from_market(market, ids["TW:0050.TW"], "TW:0050.TW")
    assert run_0050["capital"] == pytest.approx(5_000_000.0)
    _, etf_sell_tax = rules.commission_and_tax(sp_0050, OrderSide.SELL, 1000.0, 200.0, "2026-12-24")
    assert etf_sell_tax == pytest.approx(200.0)  # 200,000 * 0.001

    # 00687C.TWO (ETF, USD): 1 USD min commission (NOT 20 USD), 10,000 USD capital (NOT 5,000,000 USD), 0.1% sell STT
    sp_usd, _, run_usd = _tw_spec_from_market(market, ids["TW:00687C.TWO"], "TW:00687C.TWO")
    assert run_usd["currency"] == "USD"
    assert run_usd["capital"] == pytest.approx(10_000.0)
    assert sp_usd.commission_min == pytest.approx(1.0)
    usd_small_fee, usd_sell_tax = rules.commission_and_tax(sp_usd, OrderSide.SELL, 1000.0, 0.2, "2026-12-24")
    assert usd_small_fee == pytest.approx(1.0)
    assert usd_sell_tax == pytest.approx(0.2)  # 200 * 0.001

    # 00636K.TW (ETF, CNY): 5 CNY min commission, 100,000 CNY capital
    sp_cny, _, run_cny = _tw_spec_from_market(market, ids["TW:00636K.TW"], "TW:00636K.TW")
    assert run_cny["currency"] == "CNY"
    assert run_cny["capital"] == pytest.approx(100_000.0)
    assert sp_cny.commission_min == pytest.approx(5.0)

    # Non-equity TWD default capital remains 1,000,000 TWD
    assert CAP.default_capital_for("FX", "TWD") == pytest.approx(1_000_000.0)
    assert CAP.default_capital_for("TW", "TWD") == pytest.approx(5_000_000.0)
    assert CAP.default_capital_for("TW", "USD") == pytest.approx(10_000.0)
    assert CAP.default_capital_for("TW", "CNY") == pytest.approx(100_000.0)

    # Missing-terms fallback: 1,000-share lot, currency-aware min commission, Asia/Taipei tz, and specFootnotes
    rec_fallback = {
        "instrumentId": ids["TW:2330.TW"],
        "symbol": "2330.TW",
        "column": "TW:2330.TW",
        "venueId": "TW",
        "assetClass": "equity",
        "currency": "TWD",
        "calendarId": "XTAI",
    }
    footnotes: list[dict[str, Any]] = []
    sp_fb = strategy_specs._spec_from_instrument(
        rec_fallback,
        strategy_settings.defaults_for_market("TW", currency="TWD"),
        {"unavailable": {"orderSize": "missing"}},
        footnotes=footnotes,
    )
    assert sp_fb.min_qty == 1000.0 and sp_fb.qty_step == 1000.0
    assert sp_fb.commission_min == pytest.approx(20.0)
    assert sp_fb.timezone == "Asia/Taipei"
    assert any(fn["field"] == "orderSize" and fn["fallback"] == 1000 for fn in footnotes)


def test_tw_rust_engine_limits_etf_nongating_same_day_and_odd_lot_sell(tw_market) -> None:
    market, ids = tw_market
    sp_2330, _, _ = _tw_spec_from_market(market, ids["TW:2330.TW"], "TW:2330.TW")
    sp_0050, _, _ = _tw_spec_from_market(market, ids["TW:0050.TW"], "TW:0050.TW")

    # 1) Limit-up rejects Buy on 2330.TW; limit-down rejects Sell on 2330.TW; ETF 0050.TW (NaN limits) fills freely!
    days = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]
    opens = np.asarray([_ts_ns(d, 1, 0) for d in days], dtype=np.int64)
    closes = np.asarray([_ts_ns(d, 5, 30) for d in days], dtype=np.int64)
    # Bar 1: 2330 locked limit-up at 2270; Bar 2: normal at 2000; Bar 3: locked limit-down at 1800
    px_2330 = np.array([2065.0, 2270.0, 2000.0, 1800.0], dtype=np.float64)
    px_0050 = np.array([100.0, 118.0, 100.0, 82.0], dtype=np.float64)
    px = np.column_stack([px_2330, px_0050])
    lower = np.column_stack([np.array([np.nan, 1860.0, 2045.0, 1800.0]), np.full(4, np.nan)])
    upper = np.column_stack([np.array([np.nan, 2270.0, 2495.0, 2200.0]), np.full(4, np.nan)])
    md = build_market_data(
        specs=[sp_2330, sp_0050],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=np.full((4, 2), 10_000_000.0),
        lower_limit=lower,
        upper_limit=upper,
    )

    class LimitProbe(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("TW:2330.TW", 1000.0, tag="try_lim_up")
                ctx.broker.buy("TW:0050.TW", 1000.0, tag="etf_buy_jump")
            elif ctx.bar_index == 1:
                ctx.broker.buy("TW:2330.TW", 1000.0, tag="normal_buy")
            elif ctx.bar_index == 2:
                ctx.broker.sell("TW:2330.TW", 1000.0, tag="try_lim_down")
                ctx.broker.sell("TW:0050.TW", 1000.0, tag="etf_sell_drop")

    res = ClockEngine(
        md,
        LimitProbe(),
        EngineConfig(initial_capital=5_000_000.0, currency="TWD", fill_mode="nextOpen", shorting="off"),
    ).run()
    by_tag = {o.tag: o for o in res.orders}
    assert by_tag["try_lim_up"].status == OrderStatus.REJECTED and by_tag["try_lim_up"].reason == "limit_up"
    assert by_tag["normal_buy"].status == OrderStatus.FILLED
    assert by_tag["try_lim_down"].status == OrderStatus.REJECTED and by_tag["try_lim_down"].reason == "limit_down"
    assert by_tag["etf_buy_jump"].status == OrderStatus.FILLED
    assert by_tag["etf_sell_drop"].status == OrderStatus.FILLED

    # 2) Same-day buy + sell on TW intraday bars is NOT blocked by T+1
    step15 = 15 * 60 * 1_000_000_000
    base_ns = _ts_ns("2026-12-24", 1, 0)
    intra_o = np.asarray([base_ns + i * step15 for i in range(4)], dtype=np.int64)
    intra_c = intra_o + step15
    intra_px = np.full((4, 1), 1000.0, dtype=np.float64)

    class SameDayTW(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("TW:2330.TW", 1000.0)
            elif ctx.bar_index == 1:
                ctx.broker.close("TW:2330.TW")

    res_sd = ClockEngine(
        build_market_data(
            specs=[sp_2330],
            open_times_ns=intra_o,
            close_times_ns=intra_c,
            raw_open=intra_px,
            raw_high=intra_px,
            raw_low=intra_px,
            raw_close=intra_px,
            raw_volume=np.full((4, 1), 10_000_000.0),
        ),
        SameDayTW(),
        EngineConfig(initial_capital=5_000_000.0, currency="TWD", fill_mode="nextOpen", shorting="off"),
    ).run()
    assert len(res_sd.fills) == 2
    assert res_sd.holdings_daily[-1, 0] == 0.0

    # 3) 1,000-share board lot + odd-lot residual 20-share full sell
    rules = TWStockRules()
    assert rules.round_qty(sp_2330, 500.0, side=OrderSide.BUY) == (0.0, "below_min_lot")
    assert rules.round_qty(sp_2330, 2500.0, side=OrderSide.BUY) == (2000.0, "")
    assert rules.round_qty(sp_2330, 20.0, is_full_close=False, current_pos_qty=20.0, side=OrderSide.SELL) == (20.0, "")


def test_tw_stock_margin_borrow_and_interest_accrual(tw_market) -> None:
    market, ids = tw_market
    sp_2330, _, _ = _tw_spec_from_market(
        market,
        ids["TW:2330.TW"],
        "TW:2330.TW",
        {"shorting": "allowed", "exchange": {"leverage": 2.0}, "costs": {"borrowPct": 3.65, "marginInterestPct": 7.3}},
    )
    days = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"]
    opens = np.asarray([_ts_ns(d, 1, 0) for d in days], dtype=np.int64)
    closes = np.asarray([_ts_ns(d, 5, 30) for d in days], dtype=np.int64)
    px = np.full((5, 1), 1000.0, dtype=np.float64)
    md = build_market_data(
        specs=[sp_2330],
        open_times_ns=opens,
        close_times_ns=closes,
        raw_open=px,
        raw_high=px,
        raw_low=px,
        raw_close=px,
        raw_volume=np.full((5, 1), 10_000_000.0),
    )

    # Short position -> StockMargin borrow fee accrual
    class ShortHold(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.sell("TW:2330.TW", 1000.0)
            elif ctx.bar_index == 3:
                ctx.broker.close("TW:2330.TW")

    res_short = ClockEngine(
        md,
        ShortHold(),
        EngineConfig(initial_capital=5_000_000.0, currency="TWD", fill_mode="nextOpen", shorting="allowed", max_position=2.0),
    ).run()
    borrow_entries = [e for e in res_short.ledger if e.kind == "borrow"]
    assert len(borrow_entries) >= 1
    assert all(e.amount < 0.0 for e in borrow_entries)

    # Leveraged long position (cost > initial cash) -> StockMargin loan interest accrual
    class LeveredLong(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("TW:2330.TW", 7000.0)  # 7M TWD on 5M TWD cash -> 2M loan
            elif ctx.bar_index == 3:
                ctx.broker.close("TW:2330.TW")

    res_long = ClockEngine(
        md,
        LeveredLong(),
        EngineConfig(initial_capital=5_000_000.0, currency="TWD", fill_mode="nextOpen", shorting="allowed", max_position=2.0),
    ).run()
    interest_entries = [e for e in res_long.ledger if e.kind == "margin_interest"]
    assert len(interest_entries) >= 1
    assert all(e.amount < 0.0 for e in interest_entries)


# ── 4. Capabilities, Allocation Calendar Family, ObjectStore & Freeze Guard ──


def test_tw_capabilities_allocation_calendar_and_index_market() -> None:
    rec = {"instrumentId": "tw_2330", "symbol": "2330.TW", "venueId": "TW", "assetClass": "equity", "currency": "TWD"}
    cap = CAP.classify_instrument(rec)
    assert cap.market == "TW"
    assert cap.has_corporate_actions is True
    assert cap.has_stamp_duty is True
    assert cap.has_borrow_fee is True
    assert cap.has_t_plus_one is False

    adm = CAP.strategy_admission_rules()["strategy"]
    assert "TW" in adm["markets"]
    assert {"XTAI", "ROCO", "TWSE", "TPEX", "TW"} <= set(adm["twVenues"])

    proj = CAP.report_projection_for_markets(["TW"], has_shorting=True)
    assert proj["hasTax"] is True
    assert proj["hasBorrow"] is True
    assert proj["hasTPlusOne"] is False

    for token in ("XTAI", "ROCO", "TWSE", "TPEX", "TW", "Asia/Taipei"):
        assert allocation_prices._calendar_family(token) == "TW"
    assert allocation_prices.is_cross_timezone_pool({"US:SPY": "XNYS", "TW:2330.TW": "XTAI"}) is True
    assert allocation_prices.is_cross_timezone_pool({"TW:2330.TW": "XTAI", "TW:6488.TWO": "ROCO"}) is False

    assert ObjectStore._infer_index_market({"symbol": "^TWII", "venueId": "TW"}) == ["TW"]
    assert ObjectStore._infer_index_market({"symbol": "^TPEX"}) == ["TW"]


def test_tw_freeze_financials_extra_raises_unsupported_on_missing_source(tmp_path: Path) -> None:
    parquet_path = tmp_path / "empty_tw_financials.parquet"
    meta = {
        "coverage": [
            {
                "instrumentId": "vi2_tw_2330",
                "source": None,
                "sourceId": None,
                "revision": 0,
                "problem": {
                    "code": "unsupported",
                    "message": "No financials source for 2330.TW",
                },
            }
        ]
    }
    schema = pa.schema(
        [("instrumentId", pa.string()), ("currency", pa.string())],
        metadata={b"talyx.research.meta": json.dumps(meta).encode("utf-8")},
    )
    pq.write_table(pa.Table.from_arrays([pa.array([], type=pa.string()), pa.array([], type=pa.string())], schema=schema), parquet_path)

    async def _fake_call(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert action == "market.read_research"
        assert payload["data"] == "financials"
        return {"file": {"path": str(parquet_path), "sha256": "deadbeef"}}

    ctx = SimpleNamespace(call=_fake_call)
    info = {
        "instruments": [
            {
                "instrumentId": "vi2_tw_2330",
                "symbol": "2330.TW",
                "displaySymbol": "2330.TW",
                "venueId": "TW",
                "currency": "TWD",
            }
        ],
        "revisions": {},
    }
    window = {"start": "2024-01-01", "end": "2026-12-24", "asOf": "2026-12-25T00:00:00Z"}

    with pytest.raises(ContractError) as exc:
        asyncio.run(freeze_extras._freeze_financials_extra(ctx, ["vi2_tw_2330"], info, window))
    assert exc.value.code == "unsupported"
    assert "2330.TW" in exc.value.message
    assert exc.value.details and exc.value.details.get("code") == "financials_unsupported"


# ── 5. Market Default Capital SSOT & Universe Switch Integration ──────────────


def test_strategy_default_capital_ssot_creation_switch_and_custom_override(tw_market, tmp_path: Path) -> None:
    """StrategyAdapter.create_defaults + ObjectStore + strategy_settings.resolve never clobber market defaults."""
    market, ids = tw_market
    tw_2330_rec = dict(market.identity.record(ids["TW:2330.TW"]))
    tw_usd_etf_rec = dict(market.identity.record(ids["TW:00687C.TWO"]))
    us_spy_rec = {"instrumentId": "vi2_us_spy", "symbol": "SPY", "venueId": "US", "assetClass": "fund", "currency": "USD"}
    cn_rec = {"instrumentId": "vi2_cn_600519", "symbol": "600519.SH", "venueId": "CN", "assetClass": "equity", "currency": "CNY"}
    hk_rec = {"instrumentId": "vi2_hk_00700", "symbol": "00700.HK", "venueId": "HK", "assetClass": "equity", "currency": "HKD"}

    records = WorkRecords(tmp_path / "cap_ssot")
    registry = AdapterRegistry()
    registry.register(StrategyAdapter())
    store = ObjectStore(SimpleNamespace(publish=lambda *_: None), records, registry)
    try:
        # (a) New TW strategy with strategy_ma_cross preset resolves 5,000,000 TWD (and USD counter resolves 10,000 USD)
        tw_obj = store.create(
            {
                "kind": "strategy",
                "name": "TW MA Cross",
                "preset": "strategy_ma_cross",
                "data": {"symbols": ["TW:2330.TW"]},
            },
            workspace_id="ws",
        )
        assert "capital" not in (tw_obj["settings"].get("run") or {})
        _, tw_run = strategy_settings.resolve([tw_2330_rec], tw_obj["settings"]["run"])
        assert tw_run["capital"] == pytest.approx(5_000_000.0)
        assert tw_run["currency"] == "TWD"

        _, tw_usd_run = strategy_settings.resolve([tw_usd_etf_rec], tw_obj["settings"]["run"])
        assert tw_usd_run["capital"] == pytest.approx(10_000.0)
        assert tw_usd_run["currency"] == "USD"

        # (b) US strategy created from default preset and switched to TW:2330.TW resolves 5,000,000 TWD
        us_obj = store.create(
            {
                "kind": "strategy",
                "name": "US To TW",
                "preset": "strategy_ma_cross",
            },
            workspace_id="ws",
        )
        assert "capital" not in (us_obj["settings"].get("run") or {})
        _, us_run = strategy_settings.resolve([us_spy_rec], us_obj["settings"]["run"])
        assert us_run["capital"] == pytest.approx(100_000.0)

        # Editing a non-capital run setting before switching markets must not freeze capital
        us_edited = store.update(us_obj["id"], {"run": {"fill": "nextClose"}})
        assert "capital" not in (us_edited["settings"].get("run") or {})
        switched = store.update(us_obj["id"], {"data": {"symbols": ["TW:2330.TW"]}})
        assert "capital" not in (switched["settings"].get("run") or {})
        _, switched_run = strategy_settings.resolve([tw_2330_rec], switched["settings"]["run"])
        assert switched_run["capital"] == pytest.approx(5_000_000.0)
        assert switched_run["fill"] == "nextClose"

        # (c) Explicit user custom capital is preserved both on creation and across US -> TW universe switch
        custom_obj = store.create(
            {
                "kind": "strategy",
                "name": "Custom Capital",
                "preset": "strategy_ma_cross",
                "run": {"capital": 250_000.0},
            },
            workspace_id="ws",
        )
        assert custom_obj["settings"]["run"]["capital"] == pytest.approx(250_000.0)
        custom_switched = store.update(custom_obj["id"], {"data": {"symbols": ["TW:2330.TW"]}})
        _, custom_tw_run = strategy_settings.resolve([tw_2330_rec], custom_switched["settings"]["run"])
        assert custom_tw_run["capital"] == pytest.approx(250_000.0)

        # Clearing explicit capital (capital=None) restores dynamic market-default resolution
        custom_cleared = store.update(custom_obj["id"], {"run": {"capital": None}})
        _, cleared_tw_run = strategy_settings.resolve([tw_2330_rec], custom_cleared["settings"]["run"])
        assert cleared_tw_run["capital"] == pytest.approx(5_000_000.0)

        # (d) US / CN / HK presets still resolve to 100,000.0
        for market_sym, rec, expected_ccy in (
            ("US:SPY", us_spy_rec, "USD"),
            ("CN:600519.SH", cn_rec, "CNY"),
            ("HK:00700.HK", hk_rec, "HKD"),
        ):
            obj = store.create(
                {
                    "kind": "strategy",
                    "name": f"Default {expected_ccy}",
                    "preset": "strategy_ma_cross",
                    "data": {"symbols": [market_sym]},
                },
                workspace_id="ws",
            )
            _, eff = strategy_settings.resolve([rec], obj["settings"]["run"])
            assert eff["capital"] == pytest.approx(100_000.0)
            assert eff["currency"] == expected_ccy
    finally:
        records.close()


# ── 6. Financials Equity Partitioning & cacheOnly=True Unsupported Guard ────


def test_freeze_financials_mixed_equity_etf_succeeds_and_etf_only_fails(tmp_path: Path) -> None:
    """Mixed US:AAPL + US:SPY populates AAPL and leaves SPY NaN; ETF-only TW:0050.TW fails unsupported."""
    fin_pq = tmp_path / "us_aapl_fin.parquet"
    known_ns = _ts_ns("2025-05-01", 20, 0)
    period_ns = _ts_ns("2025-03-31", 0, 0)
    meta = {
        "coverage": [
            {
                "instrumentId": "vi2_us_aapl",
                "source": {"sourceId": "sec", "name": "SEC EDGAR"},
                "sourceId": "sec",
                "revision": 1,
                "pointInTime": True,
                "filingDateMode": "strict",
                "functionalCurrency": "USD",
            }
        ]
    }
    tbl = pa.table(
        {
            "instrumentId": pa.array(["vi2_us_aapl"], type=pa.string()),
            "sourceId": pa.array(["sec"], type=pa.string()),
            "metric": pa.array(["roe_ttm"], type=pa.string()),
            "periodEnd": pa.array([period_ns], type=pa.int64()),
            "periodKind": pa.array(["TTM"], type=pa.string()),
            "value": pa.array([0.42], type=pa.float64()),
            "unit": pa.array(["ratio"], type=pa.string()),
            "currency": pa.array(["USD"], type=pa.string()),
            "knownAt": pa.array([known_ns], type=pa.int64()),
            "revision": pa.array([0], type=pa.int64()),
            "scope": pa.array(["standard"], type=pa.string()),
        }
    ).replace_schema_metadata({b"talyx.research.meta": json.dumps(meta).encode("utf-8")})
    pq.write_table(tbl, fin_pq)

    seen_fin_symbols: list[list[str]] = []

    async def _fake_call(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert action == "market.read_research"
        if payload["data"] == "financials":
            seen_fin_symbols.append(list(payload["symbols"]))
            return {"file": {"path": str(fin_pq), "sha256": "aapl123"}}
        return {"columns": [], "rows": [], "meta": [], "unmapped": 0, "total": 0, "note": None, "nextCursor": None}

    ctx = SimpleNamespace(call=_fake_call)
    aapl_inst = {
        "instrumentId": "vi2_us_aapl",
        "symbol": "AAPL",
        "displaySymbol": "AAPL",
        "column": "US:AAPL",
        "venueId": "US",
        "assetClass": "equity",
        "securityType": "common_stock",
        "marketType": "spot",
        "currency": "USD",
        "adjustmentEligible": True,
    }
    spy_inst = {
        "instrumentId": "vi2_us_spy",
        "symbol": "SPY",
        "displaySymbol": "SPY",
        "column": "US:SPY",
        "venueId": "US",
        "assetClass": "fund",
        "securityType": "etf",
        "marketType": "spot",
        "currency": "USD",
        "adjustmentEligible": True,
    }
    info = {
        "instruments": [aapl_inst, spy_inst],
        "coverage": {"start": "2025-01-02", "end": "2025-06-01"},
        "revisions": {"vi2_us_aapl": {}, "vi2_us_spy": {}},
        "factors": {},
        "calendars": {},
    }
    window = {"start": "2025-01-02", "end": "2025-06-01", "asOf": "2025-06-02T00:00:00Z"}

    # 1) Mixed US:AAPL + US:SPY succeeds: only AAPL is requested for financials, SPY yields NaN
    out = asyncio.run(
        freeze_extras.freeze_auxiliaries(
            ctx,
            ["financials"],
            info,
            window,
            "1d",
            strategy=None,
            allocation=None,
        )
    )
    assert seen_fin_symbols == [["vi2_us_aapl"]]
    assert out["financials"]["__parquet_extra__"] is True
    ds = build_fundamentals_dataset(financials_table=pq.read_table(out["financials"]["srcPath"]), info=info)
    cur = FundamentalsCursor(ds)
    assert cur.get("US:AAPL", "roe_ttm", _ts_ns("2025-05-15", 20, 0), 200.0) == pytest.approx(0.42)
    assert np.isnan(cur.get("US:SPY", "roe_ttm", _ts_ns("2025-05-15", 20, 0), 500.0))

    # Precheck data plan also scopes financials strictly to equities while keeping ETFs for actions
    plan = build_run_data_plan(
        data_cfg={"symbols": ["vi2_us_aapl", "vi2_us_spy"], "start": "2025-01-02", "extras": ["financials", "corporate_actions"]},
        run_cfg={},
        object_kind="signal",
        instruments=[aapl_inst, spy_inst],
    )
    assert plan.equity_symbols == ("vi2_us_aapl", "vi2_us_spy")
    assert plan.financials_symbols == ("vi2_us_aapl",)
    specs = required_market_specs(plan)
    fin_req = next(r for r in specs if any(d["kind"] == "financials" for d in r["data"]))
    act_req = next(r for r in specs if any(d["kind"] == "actions" for d in r["data"]))
    assert fin_req["symbols"] == ["vi2_us_aapl"]
    assert act_req["symbols"] == ["vi2_us_aapl", "vi2_us_spy"]

    # 2) ETF-only TW:0050.TW (and US:SPY) requesting financials raises ContractError("unsupported")
    tw_etf_inst = {
        "instrumentId": "vi2_tw_0050",
        "symbol": "0050.TW",
        "displaySymbol": "0050.TW",
        "venueId": "TW",
        "assetClass": "fund",
        "securityType": "etf",
        "marketType": "spot",
        "currency": "TWD",
        "adjustmentEligible": True,
    }
    for etf_inst, expected_sym in ((tw_etf_inst, "0050.TW"), (spy_inst, "SPY")):
        for cache_only in (False, True):
            etf_info = {
                "instruments": [etf_inst],
                "coverage": {"start": "2025-01-02", "end": "2025-06-01"},
                "revisions": {etf_inst["instrumentId"]: {}},
                "factors": {},
                "calendars": {},
            }
            with pytest.raises(ContractError) as exc_etf:
                asyncio.run(
                    freeze_extras.freeze_auxiliaries(
                        ctx,
                        ["financials"],
                        etf_info,
                        window,
                        "1d",
                        strategy=None,
                        allocation=None,
                        cache_only=cache_only,
                    )
                )
            assert exc_etf.value.code == "unsupported"
            assert expected_sym in exc_etf.value.message
            assert exc_etf.value.details and exc_etf.value.details.get("code") == "financials_unsupported"


@pytest.mark.parametrize("cache_only", [False, True])
def test_tw_2330_financials_raises_unsupported_via_real_market_for_both_cache_modes(
    tw_market,
    cache_only: bool,
) -> None:
    """TW:2330.TW requesting financials fails with ContractError('unsupported') for BOTH cache_only=False and cache_only=True."""
    market, ids = tw_market
    tw_iid = ids["TW:2330.TW"]
    tw_rec = dict(market.identity.record(tw_iid))
    calls: list[str] = []

    async def _real_market_call(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(action)
        if action == "market.read_research":
            return await market.public.research(payload)
        if action == "market.read_coverage":
            return await market.public.coverage(payload)
        raise AssertionError(f"Unexpected action: {action}")

    ctx = SimpleNamespace(call=_real_market_call)
    info = {
        "instruments": [tw_rec],
        "coverage": {"start": "2024-01-01", "end": "2026-12-24"},
        "revisions": {tw_iid: {}},
        "factors": {},
        "calendars": {},
    }
    window = {"start": "2024-01-01", "end": "2026-12-24", "asOf": "2026-12-25T00:00:00Z"}

    with pytest.raises(ContractError) as exc:
        asyncio.run(
            freeze_extras._freeze_financials_extra(
                ctx,
                [tw_iid],
                info,
                window,
                cache_only=cache_only,
            )
        )
    assert exc.value.code == "unsupported"
    assert "2330.TW" in exc.value.message
    assert exc.value.details and exc.value.details.get("code") == "financials_unsupported"
    assert "market.read_research" in calls
    if cache_only:
        assert "market.read_coverage" in calls


def test_uncached_supported_equity_cache_only_preserves_us_cn_semantics(tmp_path: Path) -> None:
    """Supported equity (e.g. US:AAPL with SEC source) that is uncached locally under cache_only=True does NOT raise unsupported."""
    empty_pq = tmp_path / "empty_us_fin.parquet"
    meta = {
        "coverage": [
            {
                "instrumentId": "vi2_us_aapl",
                "source": None,
                "sourceId": None,
                "revision": 0,
                "problem": None,
            }
        ]
    }
    pq.write_table(
        pa.table({"instrumentId": pa.array([], type=pa.string()), "currency": pa.array([], type=pa.string())})
        .replace_schema_metadata({b"talyx.research.meta": json.dumps(meta).encode("utf-8")}),
        empty_pq,
    )

    async def _supported_call(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "market.read_research":
            assert payload["fill"] == "none"
            return {"file": {"path": str(empty_pq), "sha256": "empty1"}}
        if action == "market.read_coverage":
            assert payload["data"] == "financials"
            return {
                "columns": [{"name": "instrumentId"}, {"name": "data"}, {"name": "source"}],
                "rows": [["vi2_us_aapl", "financials", {"sourceId": "sec", "name": "SEC EDGAR"}]],
                "total": 1,
                "nextCursor": None,
            }
        raise AssertionError(f"Unexpected action: {action}")

    ctx = SimpleNamespace(call=_supported_call)
    info = {
        "instruments": [
            {
                "instrumentId": "vi2_us_aapl",
                "symbol": "AAPL",
                "displaySymbol": "AAPL",
                "venueId": "US",
                "assetClass": "equity",
                "currency": "USD",
                "adjustmentEligible": True,
            }
        ],
        "revisions": {"vi2_us_aapl": {}},
    }
    window = {"start": "2024-01-01", "end": "2026-12-24", "asOf": "2026-12-25T00:00:00Z"}
    extra, _ = asyncio.run(
        freeze_extras._freeze_financials_extra(ctx, ["vi2_us_aapl"], info, window, cache_only=True)
    )
    assert extra["__parquet_extra__"] is True


def test_mixed_us_tw_equity_pool_still_fails_unsupported_for_tw_equity(tmp_path: Path) -> None:
    """Mixed US+TW equity pools must fail explicitly with ContractError('unsupported') for unsupported equities."""
    fin_pq = tmp_path / "mixed_us_tw_fin.parquet"
    meta = {
        "coverage": [
            {
                "instrumentId": "vi2_us_aapl",
                "source": {"sourceId": "sec", "name": "SEC EDGAR"},
                "sourceId": "sec",
                "revision": 1,
                "pointInTime": True,
                "filingDateMode": "strict",
            },
            {
                "instrumentId": "vi2_tw_2330",
                "source": None,
                "sourceId": None,
                "revision": 0,
                "problem": {"code": "unsupported", "message": "No financials source for 2330.TW"},
            },
        ]
    }
    pq.write_table(
        pa.table({"instrumentId": pa.array([], type=pa.string()), "currency": pa.array([], type=pa.string())})
        .replace_schema_metadata({b"talyx.research.meta": json.dumps(meta).encode("utf-8")}),
        fin_pq,
    )

    async def _mixed_call(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert action == "market.read_research"
        assert set(payload["symbols"]) == {"vi2_us_aapl", "vi2_tw_2330"}
        return {"file": {"path": str(fin_pq), "sha256": "mixed1"}}

    ctx = SimpleNamespace(call=_mixed_call)
    info = {
        "instruments": [
            {
                "instrumentId": "vi2_us_aapl",
                "symbol": "AAPL",
                "displaySymbol": "AAPL",
                "venueId": "US",
                "assetClass": "equity",
                "currency": "USD",
                "adjustmentEligible": True,
            },
            {
                "instrumentId": "vi2_tw_2330",
                "symbol": "2330.TW",
                "displaySymbol": "2330.TW",
                "venueId": "TW",
                "assetClass": "equity",
                "currency": "TWD",
                "adjustmentEligible": True,
            },
        ],
        "revisions": {"vi2_us_aapl": {}, "vi2_tw_2330": {}},
    }
    window = {"start": "2024-01-01", "end": "2026-12-24", "asOf": "2026-12-25T00:00:00Z"}
    with pytest.raises(ContractError) as exc:
        asyncio.run(freeze_extras._freeze_financials_extra(ctx, ["vi2_us_aapl", "vi2_tw_2330"], info, window))
    assert exc.value.code == "unsupported"
    assert "2330.TW" in exc.value.message
    assert "AAPL" not in exc.value.message
