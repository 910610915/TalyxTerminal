"""Cross-module statutory trading rules SSOT & legacy-freeze hydration tests (M2 / DES-15 + S5).

Feeds real Market ``instruments.terms`` payloads (validated through Market's public Pydantic
``InstrumentTerms`` contract) directly into Quant ``strategy_specs`` / ``strategy_settings``
and into the compiled Rust ``rules.rs`` engine to prove single-source-of-truth parity with
zero duplicated hardcoded tables.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.market.backend import terms as market_terms
from modules.market.backend.app import Market
from modules.market.backend.public_results import InstrumentTerms
from modules.market.backend.sources.precious import DUKASCOPY_LISTINGS
from modules.quant.backend import strategy_compute, strategy_settings, strategy_specs
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.run_store import RunFiles
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.rules import (
    CNStockRules,
    HKStockRules,
    USStockRules,
    rules_for_market,
)
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec, OrderSide
from modules.quant.quant_api.strategy import Strategy

DAY_NS = 86_400_000_000_000
HOUR_NS = 3_600_000_000_000


def _ts_ns(day_iso: str, hour_utc: int = 1) -> int:
    d = date.fromisoformat(day_iso)
    return int(datetime(d.year, d.month, d.day, hour_utc, 0, tzinfo=UTC).timestamp()) * 1_000_000_000


def _seed_market_instruments(root: Path) -> tuple[Market, dict[str, str]]:
    """Create a real local Market instance seeded with CN/HK/US/REIT/Fund/Dukascopy FX listings."""
    market = Market(None, root / "market", sources=[])
    asyncio.run(market.start(load_catalogs=False))
    cn_main = market.identity.upsert_listings(
        "CN",
        [{"code": "600519.SH", "name": "Moutai", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
        source="baostock",
    )[0]
    cn_star = market.identity.upsert_listings(
        "CN",
        [{"code": "688001.SH", "name": "STAR Sample", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
        source="baostock",
    )[0]
    cn_star_689 = market.identity.upsert_listings(
        "CN",
        [{"code": "689009.SH", "name": "CDR Sample", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
        source="baostock",
    )[0]
    cn_bse = market.identity.upsert_listings(
        "CN",
        [{"code": "430047.BJ", "name": "BSE Sample", "assetClass": "equity", "currency": "CNY", "calendarId": "XSHG"}],
        source="baostock",
    )[0]
    cn_fund = market.identity.upsert_listings(
        "CN",
        [{"code": "510300.SH", "name": "CSI300 ETF", "assetClass": "fund", "currency": "CNY", "calendarId": "XSHG"}],
        source="baostock",
    )[0]
    us_aapl = market.identity.upsert_listings(
        "US",
        [{"code": "AAPL", "name": "Apple", "assetClass": "equity", "currency": "USD", "calendarId": "XNYS"}],
        source="yfinance",
    )[0]
    hk_a = market.identity.upsert_listings(
        "HK",
        [{"code": "00700.HK", "name": "Tencent", "assetClass": "equity", "securityType": "common_stock", "currency": "HKD", "calendarId": "XHKG"}],
        source="hkex",
    )[0]
    hk_reit = market.identity.upsert_listings(
        "HK",
        [{"code": "00823.HK", "name": "Link REIT", "assetClass": "fund", "securityType": "reit", "currency": "HKD", "calendarId": "XHKG"}],
        source="hkex",
    )[0]
    hk_cef = market.identity.upsert_listings(
        "HK",
        [{"code": "00133.HK", "name": "Closed End Fund", "assetClass": "fund", "securityType": "closed_end_fund", "currency": "HKD", "calendarId": "XHKG"}],
        source="hkex",
    )[0]
    hk_etf = market.identity.upsert_listings(
        "HK",
        [{"code": "02800.HK", "name": "Tracker Fund", "assetClass": "fund", "securityType": "etf", "currency": "HKD", "calendarId": "XHKG"}],
        source="hkex",
    )[0]
    hk_bond = market.identity.upsert_listings(
        "HK",
        [{"code": "04200.HK", "name": "HK Part B Bond", "assetClass": "equity", "securityType": "common_stock", "currency": "HKD", "calendarId": "XHKG"}],
        source="hkex",
    )[0]
    # Deliberately omit spreadTable on 00823.HK (REIT) and 00133.HK (closed-end fund)
    # to test the regression fix where hk_terms() previously fell back to Part D ("05") instead of Part A ("01").
    market.terms.board_lots.write(
        "HK",
        {
            "date": "2026-01-01",
            "listings": {
                "00700.HK": {"size": 100, "stampDuty": True, "spreadTable": "01"},
                "00823.HK": {"size": 100, "stampDuty": True},
                "00133.HK": {"size": 200, "stampDuty": True},
                "02800.HK": {"size": 500, "stampDuty": False, "spreadTable": "05"},
                "04200.HK": {"size": 100, "stampDuty": False, "spreadTable": "03"},
            },
        },
    )
    ids: dict[str, str] = {
        "CN:600519.SH": cn_main,
        "CN:688001.SH": cn_star,
        "CN:689009.SH": cn_star_689,
        "CN:430047.BJ": cn_bse,
        "CN:510300.SH": cn_fund,
        "US:AAPL": us_aapl,
        "HK:00700.HK": hk_a,
        "HK:00823.HK": hk_reit,
        "HK:00133.HK": hk_cef,
        "HK:02800.HK": hk_etf,
        "HK:04200.HK": hk_bond,
    }
    for entry in DUKASCOPY_LISTINGS:
        code = entry["code"]
        iid = market.identity.find_code("FX", code)
        if iid is None:
            iid = market.identity.upsert_listings(
                "FX",
                [
                    {
                        "code": code,
                        "name": entry["name"],
                        "assetClass": entry["assetClass"],
                        "currency": entry["currency"],
                        "calendarId": entry["calendarId"],
                    }
                ],
                source="dukascopy",
            )[0]
        ids[f"FX:{code}"] = iid
    return market, ids


@pytest.fixture(scope="module")
def seeded_market(tmp_path_factory: pytest.TempPathFactory):
    market, ids = _seed_market_instruments(tmp_path_factory.mktemp("m2_ssot_market"))
    try:
        yield market, ids
    finally:
        asyncio.run(market.close())


def _fetch_validated_terms(market: Market, instrument_ids: list[str]) -> dict[str, dict[str, Any]]:
    res = asyncio.run(market.public.terms({"symbols": instrument_ids}))
    out: dict[str, dict[str, Any]] = {}
    for item in res["items"]:
        validated = InstrumentTerms.model_validate(item)
        out[validated.instrumentId] = item
    return out


def _spec_from_market(market: Market, iid: str, column: str, run_override: dict[str, Any] | None = None) -> tuple[InstrumentSpec, dict[str, Any]]:
    rec = dict(market.identity.record(iid))
    rec["column"] = column
    terms_by_id = _fetch_validated_terms(market, [iid])
    _, eff_run = strategy_settings.resolve([rec], run_override or {}, terms_by_id=terms_by_id)
    explicit_costs = set(((run_override or {}).get("costs") or {}).keys())
    spec = strategy_specs._spec_from_instrument(
        rec, eff_run, terms_by_id[iid], explicit_costs=explicit_costs, terms_checked=True,
    )
    return spec, terms_by_id[iid]


# ── 1. US Open-Upper-Bound Tick Schedule (< $1.00 vs >= $1.00) ────────────────


@pytest.mark.parametrize(
    ("price", "expected_tick"),
    [
        (0.0001, 0.0001),
        (0.50, 0.0001),
        (0.9999, 0.0001),
        (1.0000, 0.01),
        (1.0001, 0.01),
        (250.0, 0.01),
    ],
)
def test_m2_us_tick_open_upper_bound_ssot(seeded_market, price: float, expected_tick: float) -> None:
    market, ids = seeded_market
    spec, item = _spec_from_market(market, ids["US:AAPL"], "US:AAPL")
    assert item["stock"]["tickSchedule"][0]["inclusiveUpper"] is False
    assert USStockRules().tick_size(spec, price, "2025-06-01") == pytest.approx(expected_tick)
    assert float(market_terms.tick("US", price, "2025-06-01")) == pytest.approx(expected_tick)


# ── 2. HK Closed-Upper-Bound Tick Schedule (Part A/B/D + 3 Cutover Dates + REIT) ──


@pytest.mark.parametrize(
    ("key", "day", "price", "expected_tick"),
    [
        # Part A (00700.HK) boundary prices & Phase 0 -> Phase 1 (2025-08-03 vs 2025-08-04) & Phase 1 -> Phase 2 (2026-08-02 vs 2026-08-03)
        ("HK:00700.HK", "2025-08-03", 0.25, 0.001),
        ("HK:00700.HK", "2025-08-03", 0.251, 0.005),
        ("HK:00700.HK", "2025-08-03", 0.50, 0.005),
        ("HK:00700.HK", "2025-08-03", 10.00, 0.01),
        ("HK:00700.HK", "2025-08-03", 10.01, 0.02),
        ("HK:00700.HK", "2025-08-03", 20.00, 0.02),
        ("HK:00700.HK", "2025-08-03", 50.00, 0.05),
        ("HK:00700.HK", "2025-08-03", 100.00, 0.05),
        ("HK:00700.HK", "2025-08-03", 100.10, 0.1),
        ("HK:00700.HK", "2025-08-04", 10.01, 0.01),
        ("HK:00700.HK", "2025-08-04", 20.00, 0.01),
        ("HK:00700.HK", "2025-08-04", 20.02, 0.02),
        ("HK:00700.HK", "2025-08-04", 50.00, 0.02),
        ("HK:00700.HK", "2025-08-04", 50.05, 0.05),
        ("HK:00700.HK", "2025-08-04", 100.00, 0.05),
        ("HK:00700.HK", "2026-08-02", 0.50, 0.005),
        ("HK:00700.HK", "2026-08-02", 5.00, 0.01),
        ("HK:00700.HK", "2026-08-02", 10.00, 0.01),
        ("HK:00700.HK", "2026-08-03", 0.25, 0.001),
        ("HK:00700.HK", "2026-08-03", 0.50, 0.005),
        ("HK:00700.HK", "2026-08-03", 5.00, 0.005),
        ("HK:00700.HK", "2026-08-03", 10.00, 0.005),
        ("HK:00700.HK", "2026-08-03", 10.01, 0.01),
        ("HK:00700.HK", "2026-08-03", 20.00, 0.01),
        ("HK:00700.HK", "2026-08-03", 50.00, 0.02),
        ("HK:00700.HK", "2026-08-03", 100.00, 0.05),
        # Part D (02800.HK ETF): pre-2020-06-01 uses Part A Pre, from 2020-06-01 uses Part D
        ("HK:02800.HK", "2020-05-31", 15.00, 0.02),
        ("HK:02800.HK", "2020-06-01", 15.00, 0.01),
        ("HK:02800.HK", "2020-06-01", 1.00, 0.001),
        ("HK:02800.HK", "2020-06-01", 5.00, 0.002),
        ("HK:02800.HK", "2020-06-01", 10.00, 0.005),
        ("HK:02800.HK", "2020-06-01", 20.00, 0.01),
        ("HK:02800.HK", "2020-06-01", 100.00, 0.02),
        # Part B (04200.HK): uniform 0.05 across all prices & dates
        ("HK:04200.HK", "2020-05-31", 0.25, 0.05),
        ("HK:04200.HK", "2026-08-03", 150.00, 0.05),
        # HK REIT (00823.HK) and closed-end fund (00133.HK): MUST resolve to Part A ("01"), NEVER Part D ("05")!
        ("HK:00823.HK", "2025-08-03", 35.00, 0.05),
        ("HK:00823.HK", "2025-08-04", 35.00, 0.02),
        ("HK:00823.HK", "2026-08-03", 5.00, 0.005),
        ("HK:00133.HK", "2025-08-03", 35.00, 0.05),
        ("HK:00133.HK", "2025-08-04", 35.00, 0.02),
    ],
)
def test_m2_hk_tick_closed_upper_bound_phases_and_reit_drift_fix(
    seeded_market,
    key: str,
    day: str,
    price: float,
    expected_tick: float,
) -> None:
    market, ids = seeded_market
    spec, item = _spec_from_market(market, ids[key], key)
    if key in ("HK:00823.HK", "HK:00133.HK"):
        assert item["stock"]["spreadTable"] == "01"
        assert spec.spread_table == "01"
        rec = market.identity.record(ids[key])
        assert market.terms._hk_spread_table(rec) == "01"
    assert all(p["inclusiveUpper"] is True for p in item["stock"]["tickSchedule"])
    rust_tick = HKStockRules().tick_size(spec, price, day)
    market_tick = float(market_terms.tick("HK", price, day, item["stock"]["spreadTable"]))
    assert rust_tick == pytest.approx(expected_tick)
    assert rust_tick == pytest.approx(market_tick)


# ── 3. CN & HK Stamp Duty Cutover Dates, Lot Sizes, Commission & sellAfterTradingDays ──


@pytest.mark.parametrize(
    ("key", "day", "side", "qty", "price", "expected_tax"),
    [
        # CN mainboard stamp duty cutover 2023-08-27 (0.1% sell) vs 2023-08-28 (0.05% sell), buy always 0
        ("CN:600519.SH", "2023-08-27", OrderSide.BUY, 100.0, 100.0, 0.0),
        ("CN:600519.SH", "2023-08-27", OrderSide.SELL, 100.0, 100.0, 10.0),
        ("CN:600519.SH", "2023-08-28", OrderSide.SELL, 100.0, 100.0, 5.0),
        # CN fund (510300.SH) is exempt from stamp duty
        ("CN:510300.SH", "2023-08-27", OrderSide.SELL, 1000.0, 4.0, 0.0),
        ("CN:510300.SH", "2023-08-28", OrderSide.SELL, 1000.0, 4.0, 0.0),
        # HK stamp duty cutovers (2021-07-31/08-01 and 2023-11-16/11-17) + ceil to 1 HKD on both sides
        ("HK:00700.HK", "2021-07-31", OrderSide.BUY, 100.0, 10.50, 2.0),   # 1050 * 0.001 = 1.05 -> ceil 2
        ("HK:00700.HK", "2021-08-01", OrderSide.BUY, 100.0, 10.50, 2.0),   # 1050 * 0.0013 = 1.365 -> ceil 2
        ("HK:00700.HK", "2021-07-31", OrderSide.SELL, 100.0, 20.00, 2.0),  # 2000 * 0.001 = 2.0 -> 2
        ("HK:00700.HK", "2021-08-01", OrderSide.SELL, 100.0, 20.00, 3.0),  # 2000 * 0.0013 = 2.6 -> ceil 3
        ("HK:00700.HK", "2023-11-16", OrderSide.SELL, 100.0, 20.00, 3.0),  # last day of 0.13% -> ceil 3
        ("HK:00700.HK", "2023-11-17", OrderSide.SELL, 100.0, 20.00, 2.0),  # cut back to 0.10% -> 2
        # HK ETF (02800.HK, stampDuty=False) is exempt
        ("HK:02800.HK", "2022-06-01", OrderSide.BUY, 500.0, 20.00, 0.0),
    ],
)
def test_m2_cn_hk_stamp_duty_cutover_and_fund_exemption_ssot(
    seeded_market,
    key: str,
    day: str,
    side: int,
    qty: float,
    price: float,
    expected_tax: float,
) -> None:
    market, ids = seeded_market
    spec, _ = _spec_from_market(market, ids[key], key)
    rules = rules_for_market(spec.market)
    _, tax = rules.commission_and_tax(spec, side, qty, price, day)
    assert tax == pytest.approx(expected_tax)


def test_m2_cn_star_bse_lots_commission_passthrough_and_t_plus_1_driven_by_settlement(seeded_market) -> None:
    market, ids = seeded_market
    # 1) STAR 688/689 (min=200, step=1), BSE .BJ (min=100, step=1), Mainboard (min=100, step=100)
    for key, exp_min, exp_step, exp_tick in (
        ("CN:600519.SH", 100.0, 100.0, 0.01),
        ("CN:688001.SH", 200.0, 1.0, 0.01),
        ("CN:689009.SH", 200.0, 1.0, 0.01),
        ("CN:430047.BJ", 100.0, 1.0, 0.01),
        ("CN:510300.SH", 100.0, 100.0, 0.001),
    ):
        spec, _ = _spec_from_market(market, ids[key], key)
        assert spec.min_qty == exp_min
        assert spec.qty_step == exp_step
        assert spec.sell_after_trading_days == 1
        assert CNStockRules().tick_size(spec, 12.34, "2025-05-01") == pytest.approx(exp_tick)

    # 2) stock.commission pass-through is NOT blindly overwritten by strategy_settings.resolve()
    rec = dict(market.identity.record(ids["CN:600519.SH"]))
    rec["column"] = "CN:600519.SH"
    custom_terms = _fetch_validated_terms(market, [ids["CN:600519.SH"]])
    custom_terms[ids["CN:600519.SH"]]["stock"]["commission"] = {
        "rate": "0.00015",
        "perShare": "0",
        "minimum": "2.5",
        "maximumRate": None,
        "assumption": "Custom Market broker schedule",
        "evidence": "test",
    }
    _, eff_default = strategy_settings.resolve([rec], {}, terms_by_id=custom_terms)
    assert eff_default["costs"]["commissionBps"] == pytest.approx(1.5)
    sp_custom = strategy_specs._spec_from_instrument(
        rec, eff_default, custom_terms[ids["CN:600519.SH"]], explicit_costs=set(),
    )
    assert sp_custom.commission_rate == pytest.approx(0.00015)
    assert sp_custom.commission_min == pytest.approx(2.5)

    # Explicit user override still wins over stock.commission
    _, eff_override = strategy_settings.resolve([rec], {"costs": {"commissionBps": 6.0}}, terms_by_id=custom_terms)
    sp_override = strategy_specs._spec_from_instrument(
        rec, eff_override, custom_terms[ids["CN:600519.SH"]], explicit_costs={"commissionBps"},
    )
    assert sp_override.commission_rate == pytest.approx(0.0006)
    assert sp_override.commission_min == pytest.approx(2.5)

    # 3) T+1 is driven strictly by settlement.sellAfterTradingDays (NOT hardcoded MarketKind::Cn!)
    min15 = 15 * 60 * 1_000_000_000
    d1_base = _ts_ns("2025-04-07", 1) + 30 * 60 * 1_000_000_000
    open_ns = np.array([d1_base + i * min15 for i in range(4)], dtype=np.int64)
    close_ns = open_ns + min15
    px = np.full((4, 1), 10.0, dtype=np.float64)

    class SameDayFlip(Strategy):
        def on_bars(self, ctx, bars):
            if ctx.bar_index == 0:
                ctx.broker.buy("CN:600519.SH", 100.0)
            elif ctx.bar_index == 1:
                ctx.broker.close("CN:600519.SH")

    cn_t1, _ = _spec_from_market(market, ids["CN:600519.SH"], "CN:600519.SH")
    cn_t0 = InstrumentSpec(**{f.name: getattr(cn_t1, f.name) for f in cn_t1.__dataclass_fields__.values()})
    cn_t0.sell_after_trading_days = 0

    res_t1 = ClockEngine(
        build_market_data(
            specs=[cn_t1], open_times_ns=open_ns, close_times_ns=close_ns,
            raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((4, 1), 1e6),
        ),
        SameDayFlip(),
        EngineConfig(initial_capital=50_000.0, currency="CNY", shorting="off"),
    ).run()
    res_t0 = ClockEngine(
        build_market_data(
            specs=[cn_t0], open_times_ns=open_ns, close_times_ns=close_ns,
            raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=np.full((4, 1), 1e6),
        ),
        SameDayFlip(),
        EngineConfig(initial_capital=50_000.0, currency="CNY", shorting="off"),
    ).run()
    # With sellAfterTradingDays=1, same-day sell is blocked (only buy fill)
    assert len(res_t1.fills) == 1
    # With sellAfterTradingDays=0 on the exact same MarketKind::Cn spec, same-day sell succeeds!
    assert len(res_t0.fills) == 2

    # 4) S5: InstrumentSpec.tax_schedule type annotation is accurately a 5-tuple
    assert "float | None" in str(InstrumentSpec.__annotations__["tax_schedule"])


# ── 4. All 13 Dukascopy FX & Precious-Metal Pairs from Market terms.fx ────────


@pytest.mark.parametrize(
    ("code", "exp_tick", "exp_min_qty", "exp_spread", "exp_lev", "exp_mmr"),
    [
        ("XAUUSD", 0.01, 0.01, 0.15, 20.0, 0.01),
        ("XAGUSD", 0.001, 0.1, 0.015, 20.0, 0.01),
        ("EURUSD", 0.00001, 1.0, 0.00005, 30.0, 0.01),
        ("USDJPY", 0.001, 1.0, 0.005, 30.0, 0.01),
        ("GBPUSD", 0.00001, 1.0, 0.00006, 30.0, 0.01),
        ("AUDUSD", 0.00001, 1.0, 0.00005, 30.0, 0.01),
        ("USDCAD", 0.00001, 1.0, 0.00007, 30.0, 0.01),
        ("USDCHF", 0.00001, 1.0, 0.00007, 30.0, 0.01),
        ("NZDUSD", 0.00001, 1.0, 0.00007, 30.0, 0.01),
        ("EURGBP", 0.00001, 1.0, 0.00006, 30.0, 0.01),
        ("EURJPY", 0.001, 1.0, 0.008, 30.0, 0.01),
        ("GBPJPY", 0.001, 1.0, 0.012, 30.0, 0.01),
        ("USDCNH", 0.00001, 1.0, 0.0005, 20.0, 0.01),
    ],
)
def test_m2_all_13_dukascopy_fx_and_precious_metals_ssot(
    seeded_market,
    code: str,
    exp_tick: float,
    exp_min_qty: float,
    exp_spread: float,
    exp_lev: float,
    exp_mmr: float,
) -> None:
    market, ids = seeded_market
    key = f"FX:{code}"
    spec, item = _spec_from_market(market, ids[key], key)
    assert item["fx"] is not None
    assert item["contractMultiplier"] == "1"
    assert item["quantityUnit"] == "base"
    assert spec.price_tick == pytest.approx(exp_tick)
    assert spec.min_qty == pytest.approx(exp_min_qty)
    assert spec.qty_step == pytest.approx(exp_min_qty)
    assert spec.half_spread_abs == pytest.approx(exp_spread)
    assert spec.leverage == pytest.approx(exp_lev)
    assert spec.maintenance_margin_rate == pytest.approx(exp_mmr)
    assert spec.contract_multiplier == pytest.approx(1.0)


# ── 5. Legacy Freeze Snapshot Zero-Mutation Hydration + Deleted Instrument 1A ─


class _MarketCtx:
    """Thin public-action dispatcher forwarding ``market.instruments.terms`` to a real Market instance."""

    def __init__(self, market: Market) -> None:
        self.market = market
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((action, dict(payload)))
        if action == "market.instruments.terms":
            return await self.market.public.terms(payload)
        raise ContractError("unknown_action", f"Unexpected action {action}")


def _dir_sha256_snapshot(directory: Path) -> dict[str, str]:
    files = sorted(p for p in directory.rglob("*") if p.is_file())
    assert files, f"Expected freeze files in {directory}"
    return {str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def test_m2_legacy_freeze_in_memory_hydration_zero_disk_mutation_and_deleted_symbol_error(
    seeded_market,
    tmp_path: Path,
) -> None:
    market, ids = seeded_market
    hk_id = ids["HK:00700.HK"]
    xau_id = ids["FX:XAUUSD"]
    hk_rec = {**market.identity.record(hk_id), "column": "HK:00700.HK"}
    xau_rec = {**market.identity.record(xau_id), "column": "FX:XAUUSD"}

    # Construct realistic LEGACY limits.json (HK stock WITHOUT tickSchedule; FX WITHOUT fx/minQuantity)
    full_terms = _fetch_validated_terms(market, [hk_id, xau_id])
    legacy_hk = json.loads(json.dumps(full_terms[hk_id]))
    legacy_hk["stock"].pop("tickSchedule", None)
    legacy_xau = {
        "instrumentId": xau_id,
        "symbol": "FX:XAUUSD",
        "timezone": "America/New_York",
        "dayStart": "17:00",
        "fees": None,
        "minQuantity": None,
        "quantityIncrement": None,
        "quantityUnit": None,
        "contractMultiplier": None,
        "priceIncrement": "0.01",
        "unavailable": {"minQuantity": "legacy snapshot"},
    }

    store = DataFreezeStore(tmp_path / "freezes")
    d1 = _ts_ns("2025-08-01", 1) // 1_000_000
    d2 = _ts_ns("2025-08-04", 1) // 1_000_000
    d3 = _ts_ns("2025-08-05", 1) // 1_000_000

    def _make_legacy_freeze(inst: dict[str, Any], legacy_term: dict[str, Any], name: str, cal: str, tz: str) -> str:
        bars_df = pd.DataFrame([
            {"time": d1, "label": d1, "instrumentId": inst["instrumentId"], "column": inst["column"], "openAt": d1, "closeAt": d1 + 6 * 3_600_000, "knownAt": d1 + 6 * 3_600_000,
             "sessionDate": "2025-08-01", "open": 15.0, "high": 15.5, "low": 14.8, "close": 15.2, "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
            {"time": d2, "label": d2, "instrumentId": inst["instrumentId"], "column": inst["column"], "openAt": d2, "closeAt": d2 + 6 * 3_600_000, "knownAt": d2 + 6 * 3_600_000,
             "sessionDate": "2025-08-04", "open": 15.2, "high": 15.8, "low": 15.0, "close": 15.6, "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
            {"time": d3, "label": d3, "instrumentId": inst["instrumentId"], "column": inst["column"], "openAt": d3, "closeAt": d3 + 6 * 3_600_000, "knownAt": d3 + 6 * 3_600_000,
             "sessionDate": "2025-08-05", "open": 15.6, "high": 16.0, "low": 15.4, "close": 15.9, "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
        ])
        row = store.write_freeze(
            fingerprint_payload={"legacy_test": name},
            timeframe="1d",
            start_date="2025-08-01",
            end_date="2025-08-05",
            bars=bars_df,
            info={
                "timeframe": "1d",
                "annualization": 252,
                "start": "2025-08-01",
                "end": "2025-08-05",
                "instruments": [inst],
                "calendars": {
                    cal: {
                        "timezone": tz,
                        "dayStart": "00:00",
                        "sessions": {
                            "2025-08-01": [d1, d1 + 6 * 3_600_000],
                            "2025-08-04": [d2, d2 + 6 * 3_600_000],
                            "2025-08-05": [d3, d3 + 6 * 3_600_000],
                        },
                    }
                },
            },
            extras={
                "limits": {"kind": "limits", "byInstrument": {inst["instrumentId"]: legacy_term}},
                "corporate_actions": {"kind": "corporate_actions", "byInstrument": {}},
            },
        )
        return row["freezeId"]

    hk_fid = _make_legacy_freeze(hk_rec, legacy_hk, "hk", "XHKG", "Asia/Hong_Kong")
    xau_fid = _make_legacy_freeze(xau_rec, legacy_xau, "xau", "FX_24_5", "America/New_York")

    # Snapshot EVERY disk file SHA-256 + keyHash BEFORE rerun
    hk_dir = store.root / hk_fid
    xau_dir = store.root / xau_fid
    before = {
        "hk_files": _dir_sha256_snapshot(hk_dir),
        "hk_keyHash": store.get(hk_fid)["keyHash"],
        "xau_files": _dir_sha256_snapshot(xau_dir),
        "xau_keyHash": store.get(xau_fid)["keyHash"],
    }
    assert any("info.json" in k for k in before["hk_files"])
    assert any("limits" in k for k in before["hk_files"])
    assert any("limits" in k for k in before["xau_files"])

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (tmp_path / "common").mkdir()
    (src_dir / "strategy.py").write_text(
        "class HoldOne:\n"
        "    def on_bars(self, ctx, bars):\n"
        "        if ctx.bar_index == 0:\n"
        "            ctx.broker.buy(ctx.instruments[0], 100.0 if ctx.instruments[0].startswith('HK:') else 1.0)\n",
        encoding="utf-8",
    )
    ctx = _MarketCtx(market)
    services = SimpleNamespace(
        ctx=ctx,
        run_store=RunFiles(tmp_path / "runs"),
        freeze_store=store,
        source=src_dir,
        common=tmp_path / "common",
        root=tmp_path,
        entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        progress=lambda _p: None,
    )

    # 1) Rerun legacy HK freeze -> hydrates tickSchedule in memory via windowless terms call
    md_hk, _, _, _ = asyncio.run(
        strategy_compute._load_run_inputs(
            freeze_id=hk_fid,
            settings={"data": {"timeframe": "1d"}, "run": {"capital": 100_000.0}, "params": {}},
            bindings=[],
            services=services,
        )
    )
    assert len(md_hk.specs[0].tick_schedule) == 3
    assert HKStockRules().tick_size(md_hk.specs[0], 15.0, "2025-08-01") == pytest.approx(0.02)
    assert HKStockRules().tick_size(md_hk.specs[0], 15.0, "2025-08-04") == pytest.approx(0.01)

    # 2) Rerun legacy FX freeze -> hydrates fx defaults in memory via windowless terms call
    md_xau, _, _, eff_xau = asyncio.run(
        strategy_compute._load_run_inputs(
            freeze_id=xau_fid,
            settings={"data": {"timeframe": "1d"}, "run": {"capital": 100_000.0}, "params": {}},
            bindings=[],
            services=services,
        )
    )
    assert md_xau.specs[0].half_spread_abs == pytest.approx(0.15)
    assert md_xau.specs[0].min_qty == pytest.approx(0.01)
    assert md_xau.specs[0].leverage == pytest.approx(20.0)
    assert eff_xau["costs"]["halfSpreadAbs"] == pytest.approx(0.15)

    # Verify every hydration call was strictly windowless (no start/end/series -> zero bar I/O)
    assert len(ctx.calls) == 2
    for action, req in ctx.calls:
        assert action == "market.instruments.terms"
        assert "start" not in req and "end" not in req and "series" not in req

    # 3) Disk files & keyHash MUST remain 100% byte-identical!
    assert _dir_sha256_snapshot(hk_dir) == before["hk_files"]
    assert store.get(hk_fid)["keyHash"] == before["hk_keyHash"]
    assert _dir_sha256_snapshot(xau_dir) == before["xau_files"]
    assert store.get(xau_fid)["keyHash"] == before["xau_keyHash"]

    # 4) Decision 1A: instrument completely deleted from Market -> explicit ContractError asking to re-freeze!
    deleted_inst = {
        "instrumentId": "vi2_0000000000000000000000000000dead",
        "symbol": "99999.HK",
        "displaySymbol": "HK:99999.HK",
        "column": "HK:99999.HK",
        "venueId": "HK",
        "assetClass": "equity",
        "marketType": "spot",
        "currency": "HKD",
        "calendarId": "XHKG",
    }
    del_fid = _make_legacy_freeze(deleted_inst, {**legacy_hk, "instrumentId": deleted_inst["instrumentId"]}, "del", "XHKG", "Asia/Hong_Kong")
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(
            strategy_compute._load_run_inputs(
                freeze_id=del_fid,
                settings={"data": {"timeframe": "1d"}, "run": {"capital": 100_000.0}, "params": {}},
                bindings=[],
                services=services,
            )
        )
    assert exc_info.value.code == "not_found"
    assert exc_info.value.details["code"] == "legacy_freeze_terms_unavailable"
    assert "HK:99999.HK" in exc_info.value.message


# ── 6. Review Regressions: Yahoo =X Isolation, Legacy REIT SpreadTable, US Override & Capabilities Parity ──


def test_m2_yahoo_fx_isolation_legacy_reit_hydration_us_override_and_capabilities_parity(
    seeded_market,
) -> None:
    from modules.quant.backend import strategy_capabilities
    from modules.quant.native import capabilities as CAP

    market, ids = seeded_market

    # 1) Yahoo =X listing MUST NOT receive Dukascopy fx execution terms from Market
    yahoo_id = market.identity.upsert_listings(
        "FX",
        [{"code": "EURUSD=X", "name": "EUR/USD Yahoo", "assetClass": "fx", "currency": "USD", "calendarId": "24_7"}],
        source="yfinance",
    )[0]
    yahoo_terms = _fetch_validated_terms(market, [yahoo_id])[yahoo_id]
    assert yahoo_terms.get("fx") is None
    assert yahoo_terms.get("priceIncrement") is None

    # Even if a caller passes a synthetic terms dict with `fx`, Yahoo =X is still blocked from Strategy admission
    yahoo_rec = dict(market.identity.record(yahoo_id))
    decision = CAP.workbench_admission(
        yahoo_rec,
        "strategy",
        terms={"fx": {"defaultHalfSpreadAbs": "0.00005", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01"}},
    )
    assert decision.allowed is False
    assert decision.code == "unsupported_yahoo_fx"

    # 2) Legacy HK REIT freeze with stale buggy spreadTable="05" & missing tickSchedule -> hydration repairs BOTH!
    reit_id = ids["HK:00823.HK"]
    reit_rec = {**market.identity.record(reit_id), "column": "HK:00823.HK"}
    reit_full = _fetch_validated_terms(market, [reit_id])[reit_id]
    legacy_reit = json.loads(json.dumps(reit_full))
    legacy_reit["stock"]["spreadTable"] = "05"
    legacy_reit["stock"].pop("tickSchedule", None)
    ctx = _MarketCtx(market)
    hydrated_reit = asyncio.run(
        strategy_specs.hydrate_terms_by_id(ctx, [reit_rec], {reit_id: legacy_reit})
    )
    assert hydrated_reit is not None
    assert hydrated_reit[reit_id]["stock"]["spreadTable"] == "01"
    assert len(hydrated_reit[reit_id]["stock"]["tickSchedule"]) == 3

    # 3) Multi-symbol legacy freeze with 1 valid + 1 deleted instrument -> 1A error names ONLY the deleted symbol!
    hk_id = ids["HK:00700.HK"]
    hk_rec = {**market.identity.record(hk_id), "column": "HK:00700.HK"}
    deleted_rec = {
        "instrumentId": "vi2_0000000000000000000000000000beef",
        "symbol": "99998.HK",
        "displaySymbol": "HK:99998.HK",
        "column": "HK:99998.HK",
        "venueId": "HK",
        "assetClass": "equity",
        "marketType": "spot",
        "currency": "HKD",
        "calendarId": "XHKG",
    }
    with pytest.raises(ContractError) as exc_multi:
        asyncio.run(strategy_specs.hydrate_terms_by_id(ctx, [hk_rec, deleted_rec], {}))
    assert exc_multi.value.code == "not_found"
    assert exc_multi.value.details["symbols"] == ["HK:99998.HK"]
    assert "HK:00700.HK" not in exc_multi.value.message

    # 4) US explicit commissionBps override works with real Market terms even when explicit_costs=None
    us_id = ids["US:AAPL"]
    us_rec = {**market.identity.record(us_id), "column": "US:AAPL"}
    us_terms = _fetch_validated_terms(market, [us_id])[us_id]
    us_spec_override = strategy_specs._spec_from_instrument(
        us_rec,
        strategy_settings.effective("US", {"costs": {"commissionBps": 5.0}}),
        us_terms,
    )
    assert USStockRules().commission_and_tax(us_spec_override, OrderSide.BUY, 400.0, 100.0, "2025-05-01")[0] == pytest.approx(20.0)

    # 5) data_defaults passes Market terms to classify_instrument (CN/HK ETF hasStampDuty=False)
    #    and capabilities_for_instruments agrees with data_defaults on homogeneous vs heterogeneous FX pools
    class _LookupCtx(_MarketCtx):
        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.get":
                items = []
                for sym in payload.get("symbols") or ():
                    iid = ids.get(sym, sym)
                    rec = market.identity.record(iid)
                    items.append({"status": "found", "symbol": sym, "instrument": rec} if rec else {"status": "not_found", "symbol": sym})
                return {"items": items, "nextCursor": None}
            if action == "market.read_coverage":
                return {"columns": [], "rows": [], "total": 0, "nextCursor": None, "capabilities": {}}
            return await super().call(action, payload)

    svc = SimpleNamespace(ctx=_LookupCtx(market), freeze_store=None, lists=None, store=None)
    etf_obj = {"settings": {"data": {"symbols": ["CN:510300.SH"], "timeframe": "1d"}}}
    etf_defaults = asyncio.run(strategy_settings.data_defaults(etf_obj, svc))
    assert etf_defaults["capabilities"][0]["hasStampDuty"] is False

    eur_rec = dict(market.identity.record(ids["FX:EURUSD"]))
    aud_rec = dict(market.identity.record(ids["FX:AUDUSD"]))
    xau_rec = dict(market.identity.record(ids["FX:XAUUSD"]))
    hom_caps = asyncio.run(strategy_capabilities.capabilities_for_instruments([eur_rec, aud_rec], svc))
    het_caps = asyncio.run(strategy_capabilities.capabilities_for_instruments([eur_rec, xau_rec], svc))
    assert hom_caps["spreadControl"]["isHeterogeneousFxPool"] is False
    assert hom_caps["spreadControl"]["halfSpreadAbsEnabled"] is True
    assert het_caps["spreadControl"]["isHeterogeneousFxPool"] is True
    assert het_caps["spreadControl"]["halfSpreadAbsEnabled"] is False


# ── 7. Real Subprocess End-to-End Hydration (engine_worker.py via RunController) ──


def test_m2_real_subprocess_legacy_freeze_hydration_single_sweep_wf_and_analyses(
    seeded_market,
    tmp_path: Path,
) -> None:
    """Prove real isolated ``engine_worker.py`` subprocesses (which have NO host ``ctx``) receive
    host-hydrated ``hydratedTermsById`` across single, sweep, walk_forward, by_year, and verify_on_ticks,
    leaving frozen disk files & ``keyHash`` byte-identical and surfacing 1A errors before spawn."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from modules.quant.backend.object_routes import Services
    from modules.quant.backend.work_records import WorkRecords
    from tests.unit.test_quant_b3_ui_projections import _LocalCtx

    market, ids = seeded_market
    xau_id = ids["FX:XAUUSD"]
    hk_id = ids["HK:00700.HK"]
    xau_rec = {**market.identity.record(xau_id), "column": "FX:XAUUSD"}
    hk_rec = {**market.identity.record(hk_id), "column": "HK:00700.HK"}
    full_terms = _fetch_validated_terms(market, [hk_id, xau_id])

    class _HostMarketCtx(_LocalCtx):
        def __init__(self, root: Path) -> None:
            super().__init__(root, "ws-m2-subproc")
            self.terms_calls: list[dict[str, Any]] = []

        async def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            if action == "market.instruments.terms":
                self.terms_calls.append(dict(payload))
                return await market.public.terms(payload)
            if action == "market.estimate_fetch":
                return {"paidRequired": False, "conflicts": [], "estimatedBytes": 0, "estimatedSeconds": 0.0}
            if action == "market.read_coverage":
                return {
                    "columns": [
                        {"name": "instrumentId"},
                        {"name": "data"},
                        {"name": "start"},
                        {"name": "end"},
                    ],
                    "rows": [[xau_id, "quotes", "2024-10-01T00:00:00Z", "2025-03-01T00:00:00Z"]],
                    "total": 1,
                    "nextCursor": None,
                    "capabilities": {
                        xau_id: {
                            "supportsSubMinute": True,
                            "supportsQuotesHistory": True,
                            "supportsTradesHistory": False,
                            "supportsFootprint": False,
                            "barTimeframes": ["1m", "1h", "1d"],
                            "subMinuteTimeframes": ["1s"],
                        }
                    },
                }
            raise ContractError("unknown_action", f"Unexpected action {action}")

    ctx = _HostMarketCtx(tmp_path)
    records = WorkRecords(ctx.data_dir)
    services = Services(ctx, records)
    try:
        # Build a 40-session legacy FX:XAUUSD freeze across 2024-11..2025-02 (spans 2 calendar years for by_year & WF)
        # WITHOUT `fx` / `minQuantity` in extras/limits.json so without host hydration spread would be 0.0 instead of 0.15!
        bar_days = [d.date() for d in pd.bdate_range("2024-11-01", "2025-02-28")]
        rows_xau: list[dict[str, Any]] = []
        sessions_xau: dict[str, list[int]] = {}
        for idx, d_obj in enumerate(bar_days):
            day_s = d_obj.isoformat()
            o_ms = int(datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, tzinfo=UTC).timestamp()) * 1000
            c_ms = o_ms + 23 * 3_600_000
            sessions_xau[day_s] = [o_ms, c_ms]
            px = 2600.0 + idx * 1.5
            rows_xau.append({
                "time": o_ms, "label": o_ms, "instrumentId": xau_id, "column": "FX:XAUUSD",
                "openAt": o_ms, "closeAt": c_ms, "knownAt": c_ms, "sessionDate": day_s,
                "open": px, "high": px + 2.0, "low": px - 2.0, "close": px + 0.5,
                "volume": 50_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0,
            })
        legacy_xau_term = {
            "instrumentId": xau_id,
            "symbol": "FX:XAUUSD",
            "timezone": "America/New_York",
            "dayStart": "17:00",
            "fees": None,
            "minQuantity": None,
            "quantityIncrement": None,
            "quantityUnit": None,
            "contractMultiplier": None,
            "priceIncrement": "0.01",
            "unavailable": {"minQuantity": "legacy snapshot"},
        }
        xau_row = services.freeze_store.write_freeze(
            fingerprint_payload={"subproc_legacy": "xau"},
            timeframe="1d",
            start_date=bar_days[0].isoformat(),
            end_date=bar_days[-1].isoformat(),
            bars=pd.DataFrame(rows_xau),
            info={
                "timeframe": "1d",
                "annualization": 252,
                "dailyAnnualization": 252,
                "start": bar_days[0].isoformat(),
                "end": bar_days[-1].isoformat(),
                "instruments": [xau_rec],
                "calendars": {"FX_24_5": {"timezone": "America/New_York", "dayStart": "17:00", "sessions": sessions_xau}},
            },
            extras={"limits": {"kind": "limits", "byInstrument": {xau_id: legacy_xau_term}}},
        )
        xau_fid = xau_row["freezeId"]
        xau_dir = services.freeze_store.root / xau_fid
        xau_before_sha = _dir_sha256_snapshot(xau_dir)
        xau_before_hash = services.freeze_store.get(xau_fid)["keyHash"]

        # Strategy that places a small fractional 0.05 oz XAUUSD market order (only valid if minQuantity=0.01 hydrated!)
        # and verifies the execution fill price incurred the hydrated 0.15 half-spread.
        strat_code = (
            "import talyx_quant as q\n"
            "QTY = q.param('qty', 0.05)\n"
            "class LegacyFxSubprocStrategy:\n"
            "    def on_bars(self, ctx, bars):\n"
            "        if ctx.bar_index == 0:\n"
            "            ctx.broker.buy('FX:XAUUSD', QTY)\n"
            "        elif ctx.bar_index == 2:\n"
            "            ctx.broker.close('FX:XAUUSD')\n"
        )
        obj = services.store.create(
            {
                "kind": "strategy",
                "name": "Legacy FX Subprocess Hydration",
                "code": strat_code,
                "data": {"freezeId": xau_fid, "timeframe": "1d"},
                "run": {"capital": 50_000.0, "currency": "USD"},
                "params": {"qty": 0.05},
            },
            workspace_id="ws-m2-subproc",
        )
        adapter = services.registry.get("strategy")
        jobs = services.run_store.jobs

        # 1) Single run in REAL isolated engine_worker.py subprocess
        single_summary = asyncio.run(jobs.start(adapter, "single", {}, obj, services, None))
        assert single_summary["state"] == "completed"
        single_run = services.run_store.get(single_summary["runId"])
        # Hydration payload MUST NOT be persisted into qrun invocation on disk!
        assert "hydratedTermsById" not in (single_run.get("invocation") or {})
        fills_df = pq.read_table(services.run_store.run_dir(single_run["id"]) / "tables" / "fills.parquet").to_pandas()
        assert len(fills_df) == 2
        # Qty 0.05 oz only passes round_qty because minQuantity=0.01 was hydrated; without hydration min_qty=1.0 would reject!
        assert float(fills_df.iloc[0]["quantity"]) == pytest.approx(0.05)
        # Buy fill incurs hydrated defaultHalfSpreadAbs = 0.15 on bar 1 open (2601.5 -> 2601.65)!
        assert float(fills_df.iloc[0]["price"]) == pytest.approx(2601.5 + 0.15)
        assert float(fills_df.iloc[0]["spread"]) == pytest.approx(0.05 * 0.15)

        # 2) Sweep via ofRunId in REAL subprocess
        sweep_summary = asyncio.run(
            jobs.start(
                adapter,
                "sweep",
                {"ofRunId": single_run["id"], "axes": [{"name": "qty", "values": [0.05, 0.10]}]},
                obj,
                services,
                None,
            )
        )
        assert sweep_summary["state"] == "completed"
        assert sweep_summary["metrics"]["completed"] == 2

        # 3) Walk-Forward in REAL subprocess
        wf_summary = asyncio.run(
            jobs.start(
                adapter,
                "walk_forward",
                {
                    "axes": [{"name": "qty", "values": [0.05, 0.10]}],
                    "unit": "month",
                    "trainLength": 1,
                    "testLength": 1,
                },
                obj,
                services,
                None,
            )
        )
        assert wf_summary["state"] == "completed"

        # 4) Follow-up analysis `by_year` in REAL subprocess
        by_year_res = asyncio.run(jobs.analyze("by_year", {}, single_run, services, None))
        assert [row["year"] for row in by_year_res["data"]["years"]] == [2024, 2025]

        # 5) Follow-up analysis `verify_on_ticks` in REAL subprocess (reusing a pre-built real tick freeze)
        quote_path = tmp_path / "xau_quotes.parquet"
        q_ts: list[int] = []
        q_bid: list[float] = []
        q_ask: list[float] = []
        for row in rows_xau:
            o_ns = int(row["openAt"]) * 1_000_000
            c_ns = int(row["closeAt"]) * 1_000_000
            mid_ns = (o_ns + c_ns) // 2
            for ts_ns, px_val in (
                (o_ns, float(row["open"])),
                (mid_ns, float(row["high"])),
                (c_ns, float(row["close"])),
            ):
                q_ts.append(ts_ns)
                q_bid.append(px_val - 0.10)
                q_ask.append(px_val + 0.10)
        pq.write_table(
            pa.table({
                "time": pa.array(q_ts, type=pa.int64()),
                "bid": pa.array(q_bid, type=pa.float64()),
                "ask": pa.array(q_ask, type=pa.float64()),
            }),
            quote_path,
        )
        verify_row = services.freeze_store.write_freeze_v3(
            fingerprint_payload={"verify_xau": "legacy_subproc"},
            timeframe="quotes",
            start_date=bar_days[0].isoformat(),
            end_date=bar_days[-1].isoformat(),
            bars=None,
            info={
                "timeframe": "quotes",
                "eventMode": "quotes",
                "annualization": 252,
                "dailyAnnualization": 252,
                "start": bar_days[0].isoformat(),
                "end": bar_days[-1].isoformat(),
                "instruments": [xau_rec],
                "calendars": {"FX_24_5": {"timezone": "America/New_York", "dayStart": "17:00", "sessions": sessions_xau}},
            },
            streams={
                "quotes": [{
                    "srcPath": str(quote_path),
                    "instrumentId": xau_id,
                    "kind": "quotes",
                    "rows": len(q_ts),
                    "startNs": q_ts[0],
                    "endNs": q_ts[-1],
                    "timeUnit": "ns",
                }]
            },
        )
        vt_res = asyncio.run(
            jobs.analyze(
                "verify_on_ticks",
                {"verifyFreezeId": verify_row["freezeId"], "tickKind": "quotes"},
                single_run,
                services,
                None,
            )
        )
        assert vt_res["data"]["computed"] is True
        assert vt_res["data"]["ticksProcessed"] > 0
        # 0.05 oz XAUUSD round-trip trade filled during real tick replay (requires hydrated minQuantity=0.01)
        assert vt_res["data"]["verifiedMetrics"]["trades"] == 1

        # Every hydration call was strictly windowless and disk freeze files remained 100% byte-identical!
        assert len(ctx.terms_calls) >= 5
        for req in ctx.terms_calls:
            assert "start" not in req and "end" not in req and "series" not in req
        assert _dir_sha256_snapshot(xau_dir) == xau_before_sha
        assert services.freeze_store.get(xau_fid)["keyHash"] == xau_before_hash

        # 6) Legacy HK freeze (missing tickSchedule, stale priceIncrement="0.01") in REAL subprocess:
        #    limitThroughTicks=1 @ limit=15.00 with low=14.99 MUST NOT fill on 2025-08-01 (Phase 0 tick=0.02 -> 14.98)
        #    and MUST fill on 2025-08-04 (Phase 1 tick=0.01 -> 14.99)!
        d0_ms = _ts_ns("2025-07-31", 1) // 1_000_000
        d1_ms = _ts_ns("2025-08-01", 1) // 1_000_000
        d2_ms = _ts_ns("2025-08-04", 1) // 1_000_000
        legacy_hk = json.loads(json.dumps(full_terms[hk_id]))
        legacy_hk["stock"].pop("tickSchedule", None)
        legacy_hk["priceIncrement"] = "0.01"
        legacy_hk_row = services.freeze_store.write_freeze(
            fingerprint_payload={"subproc_legacy_hk_tick": "hk"},
            timeframe="1d",
            start_date="2025-07-31",
            end_date="2025-08-04",
            bars=pd.DataFrame([
                {"time": d0_ms, "label": d0_ms, "instrumentId": hk_id, "column": "HK:00700.HK",
                 "openAt": d0_ms, "closeAt": d0_ms + 6 * 3_600_000, "knownAt": d0_ms + 6 * 3_600_000,
                 "sessionDate": "2025-07-31", "open": 15.20, "high": 15.40, "low": 15.10, "close": 15.20,
                 "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
                {"time": d1_ms, "label": d1_ms, "instrumentId": hk_id, "column": "HK:00700.HK",
                 "openAt": d1_ms, "closeAt": d1_ms + 6 * 3_600_000, "knownAt": d1_ms + 6 * 3_600_000,
                 "sessionDate": "2025-08-01", "open": 15.10, "high": 15.20, "low": 14.99, "close": 15.10,
                 "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
                {"time": d2_ms, "label": d2_ms, "instrumentId": hk_id, "column": "HK:00700.HK",
                 "openAt": d2_ms, "closeAt": d2_ms + 6 * 3_600_000, "knownAt": d2_ms + 6 * 3_600_000,
                 "sessionDate": "2025-08-04", "open": 15.10, "high": 15.20, "low": 14.99, "close": 15.10,
                 "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
            ]),
            info={
                "timeframe": "1d",
                "annualization": 252,
                "start": "2025-07-31",
                "end": "2025-08-04",
                "instruments": [hk_rec],
                "calendars": {"XHKG": {"timezone": "Asia/Hong_Kong", "dayStart": "00:00", "sessions": {
                    "2025-07-31": [d0_ms, d0_ms + 6 * 3_600_000],
                    "2025-08-01": [d1_ms, d1_ms + 6 * 3_600_000],
                    "2025-08-04": [d2_ms, d2_ms + 6 * 3_600_000],
                }}},
            },
            extras={
                "limits": {"kind": "limits", "byInstrument": {hk_id: legacy_hk}},
                "corporate_actions": {"kind": "corporate_actions", "byInstrument": {}},
            },
        )
        legacy_hk_fid = legacy_hk_row["freezeId"]
        legacy_hk_dir = services.freeze_store.root / legacy_hk_fid
        legacy_hk_sha_before = _dir_sha256_snapshot(legacy_hk_dir)
        legacy_hk_hash_before = services.freeze_store.get(legacy_hk_fid)["keyHash"]
        hk_tick_obj = services.store.create(
            {
                "kind": "strategy",
                "name": "Legacy HK Phase0-Phase1 Subprocess",
                "code": (
                    "class LimitCutover:\n"
                    "    def on_bars(self, ctx, bars):\n"
                    "        if ctx.bar_index == 0:\n"
                    "            ctx.broker.limit('HK:00700.HK', 'buy', 100.0, 15.00)\n"
                ),
                "data": {"freezeId": legacy_hk_fid, "timeframe": "1d"},
                "run": {"capital": 50_000.0, "currency": "HKD", "limitThroughTicks": 1},
            },
            workspace_id="ws-m2-subproc",
        )
        hk_tick_summary = asyncio.run(jobs.start(adapter, "single", {}, hk_tick_obj, services, None))
        assert hk_tick_summary["state"] == "completed"
        hk_fills_df = pq.read_table(services.run_store.run_dir(hk_tick_summary["runId"]) / "tables" / "fills.parquet").to_pandas()
        assert len(hk_fills_df) == 1
        assert int(hk_fills_df.iloc[0]["barIdx"]) == 2  # Filled on 2025-08-04 (Phase 1), NOT 2025-08-01 (Phase 0)!
        assert _dir_sha256_snapshot(legacy_hk_dir) == legacy_hk_sha_before
        assert services.freeze_store.get(legacy_hk_fid)["keyHash"] == legacy_hk_hash_before

        # 7) Modern freeze (already carrying tickSchedule) triggers ZERO Market hydration calls!
        modern_hk_row = services.freeze_store.write_freeze(
            fingerprint_payload={"subproc_modern": "hk"},
            timeframe="1d",
            start_date="2025-08-01",
            end_date="2025-08-04",
            bars=pd.DataFrame([
                {"time": d1_ms, "label": d1_ms, "instrumentId": hk_id, "column": "HK:00700.HK",
                 "openAt": d1_ms, "closeAt": d1_ms + 6 * 3_600_000, "knownAt": d1_ms + 6 * 3_600_000,
                 "sessionDate": "2025-08-01", "open": 15.0, "high": 15.5, "low": 14.8, "close": 15.2,
                 "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
                {"time": d2_ms, "label": d2_ms, "instrumentId": hk_id, "column": "HK:00700.HK",
                 "openAt": d2_ms, "closeAt": d2_ms + 6 * 3_600_000, "knownAt": d2_ms + 6 * 3_600_000,
                 "sessionDate": "2025-08-04", "open": 15.2, "high": 15.8, "low": 15.0, "close": 15.6,
                 "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
            ]),
            info={
                "timeframe": "1d",
                "annualization": 252,
                "start": "2025-08-01",
                "end": "2025-08-04",
                "instruments": [hk_rec],
                "calendars": {"XHKG": {"timezone": "Asia/Hong_Kong", "dayStart": "00:00", "sessions": {
                    "2025-08-01": [d1_ms, d1_ms + 6 * 3_600_000],
                    "2025-08-04": [d2_ms, d2_ms + 6 * 3_600_000],
                }}},
            },
            extras={
                "limits": {"kind": "limits", "byInstrument": {hk_id: full_terms[hk_id]}},
                "corporate_actions": {"kind": "corporate_actions", "byInstrument": {}},
            },
        )
        modern_obj = services.store.create(
            {
                "kind": "strategy",
                "name": "Modern HK Zero Hydration",
                "code": "class Hold:\n    def on_bars(self, ctx, bars):\n        if ctx.bar_index == 0:\n            ctx.broker.buy('HK:00700.HK', 100.0)\n",
                "data": {"freezeId": modern_hk_row["freezeId"], "timeframe": "1d"},
                "run": {"capital": 50_000.0, "currency": "HKD"},
            },
            workspace_id="ws-m2-subproc",
        )
        calls_before_modern = len(ctx.terms_calls)
        modern_summary = asyncio.run(jobs.start(adapter, "single", {}, modern_obj, services, None))
        assert modern_summary["state"] == "completed"
        assert len(ctx.terms_calls) == calls_before_modern

        # 8) Decision 1A in REAL RunController pipeline: deleted instrument fails BEFORE spawning subprocess!
        deleted_inst = {
            "instrumentId": "vi2_0000000000000000000000000000cafe",
            "symbol": "99997.HK",
            "displaySymbol": "HK:99997.HK",
            "column": "HK:99997.HK",
            "venueId": "HK",
            "assetClass": "equity",
            "marketType": "spot",
            "currency": "HKD",
            "calendarId": "XHKG",
        }
        del_row = services.freeze_store.write_freeze(
            fingerprint_payload={"subproc_deleted": "hk"},
            timeframe="1d",
            start_date="2025-08-01",
            end_date="2025-08-04",
            bars=pd.DataFrame([
                {"time": d1_ms, "label": d1_ms, "instrumentId": deleted_inst["instrumentId"], "column": "HK:99997.HK",
                 "openAt": d1_ms, "closeAt": d1_ms + 6 * 3_600_000, "knownAt": d1_ms + 6 * 3_600_000,
                 "sessionDate": "2025-08-01", "open": 15.0, "high": 15.5, "low": 14.8, "close": 15.2,
                 "volume": 100_000.0, "turnover": np.nan, "mp": 1.0, "mv": 1.0},
            ]),
            info={
                "timeframe": "1d",
                "annualization": 252,
                "start": "2025-08-01",
                "end": "2025-08-04",
                "instruments": [deleted_inst],
                "calendars": {"XHKG": {"timezone": "Asia/Hong_Kong", "dayStart": "00:00", "sessions": {
                    "2025-08-01": [d1_ms, d1_ms + 6 * 3_600_000],
                }}},
            },
            extras={
                "limits": {"kind": "limits", "byInstrument": {deleted_inst["instrumentId"]: {**legacy_hk, "instrumentId": deleted_inst["instrumentId"]}}},
                "corporate_actions": {"kind": "corporate_actions", "byInstrument": {}},
            },
        )
        del_obj = services.store.create(
            {
                "kind": "strategy",
                "name": "Deleted Instrument 1A",
                "code": "class Hold:\n    def on_bars(self, ctx, bars):\n        pass\n",
                "data": {"freezeId": del_row["freezeId"], "timeframe": "1d"},
                "run": {"capital": 50_000.0, "currency": "HKD"},
            },
            workspace_id="ws-m2-subproc",
        )
        with pytest.raises(ContractError) as exc_del:
            asyncio.run(jobs.start(adapter, "single", {}, del_obj, services, None))
        assert exc_del.value.code == "not_found"
        assert exc_del.value.details["code"] == "legacy_freeze_terms_unavailable"
        assert exc_del.value.details["symbols"] == ["HK:99997.HK"]
    finally:
        services.library.close()
        services.freeze_store.close()
        records.close()
