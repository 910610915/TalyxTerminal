"""Unit tests for Quant Q2, Q3, Q4, Q5, Q7, Q8, and Part B.3 (ratio derivation)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from modules.quant.backend.adapters.allocation import AllocationAdapter
from modules.quant.backend.adapters.signal import (
    SIGNAL_FIELDS,
    SignalAdapter,
    _check_formula_syntax,
)
from modules.quant.backend.adapters.signal_fields import signal_field_specs
from modules.quant.backend.freeze_extras import _freeze_derivative_series
from modules.quant.backend.run_data_plan import (
    DERIVATIVE_CANONICAL_COLUMNS,
    DERIVATIVE_SIGNAL_FIELDS,
)
from modules.quant.backend.strategy_specs import load_extra_series_from_freeze
from modules.quant.native import capabilities as CAP
from modules.quant.native.allocation_run import execute_allocation_run
from modules.quant.native.signal_engine.evaluator import evaluate_signal
from modules.quant.native.signal_engine.generators import SignalCodeData
from modules.quant.native.signal_engine.panel import SignalPanel, align_extras_to_grid
from modules.quant.native.strategy_engine.context import StrategyContext
from modules.quant.native.strategy_engine.market_data import MarketData
from modules.quant.native.strategy_engine.report import build_strategy_report
from modules.quant.native.strategy_engine.report_sections import CRISES, crisis_bucket_for_markets
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec, RunResult


def test_part_b3_ratio_subcolumns_derived_from_ratio_and_dead_taker_vol_removed() -> None:
    assert "buyVol" not in DERIVATIVE_CANONICAL_COLUMNS["taker_volume"]
    assert dict(DERIVATIVE_SIGNAL_FIELDS["taker_volume"]) == {"taker_volume": ("ratio", "buySellRatio")}

    # 1. Panel alignment derives exact r/(1+r) and 1/(1+r) from Market ratio-only freeze rows
    t0 = 1_704_067_200_000
    t1 = t0 + 86_400_000
    close_times = np.asarray([t0, t1], dtype=np.int64)
    columns = ["binance:BTC/USDT:USDT"]
    info = {
        "instruments": [{
            "instrumentId": "perp1",
            "column": "binance:BTC/USDT:USDT",
            "symbol": "BTC/USDT:USDT",
            "venueId": "binance",
            "marketType": "swap",
            "assetClass": "crypto",
        }]
    }
    extras = {
        "long_short_account_ratio": {"byInstrument": {"perp1": [{"time": t0, "ratio": 3.0}, {"time": t1, "ratio": 1.0}]}},
        "top_trader_account_ratio": {"byInstrument": {"perp1": [{"time": t0, "ratio": 4.0}]}},
        "top_trader_position_ratio": {"byInstrument": {"perp1": [{"time": t0, "ratio": 0.25}]}},
        "taker_volume": {"byInstrument": {"perp1": [{"time": t0, "ratio": 1.5}]}},
    }
    aligned = align_extras_to_grid(extras, close_times=close_times, columns=columns, info=info)["fields"]

    assert aligned["long_short_account_ratio"][0, 0] == pytest.approx(3.0)
    assert aligned["long_account_ratio"][0, 0] == pytest.approx(0.75)
    assert aligned["short_account_ratio"][0, 0] == pytest.approx(0.25)
    assert aligned["long_account_ratio"][1, 0] == pytest.approx(0.5)
    assert aligned["short_account_ratio"][1, 0] == pytest.approx(0.5)

    assert aligned["top_trader_long_account"][0, 0] == pytest.approx(0.8)
    assert aligned["top_trader_short_account"][0, 0] == pytest.approx(0.2)
    assert aligned["top_trader_long_position"][0, 0] == pytest.approx(0.2)
    assert aligned["top_trader_short_position"][0, 0] == pytest.approx(0.8)
    assert aligned["taker_volume"][0, 0] == pytest.approx(1.5)
    assert "taker_buy_volume" not in aligned
    assert "taker_sell_volume" not in aligned
    assert "$taker_buy_volume" not in SIGNAL_FIELDS
    assert "$taker_sell_volume" not in SIGNAL_FIELDS
    assert _check_formula_syntax("$taker_buy_volume")["valid"] is False
    assert _check_formula_syntax("$taker_sell_volume")["valid"] is False
    assert _check_formula_syntax("$taker_volume")["valid"] is True
    assert not hasattr(SignalCodeData, "taker_buy_volume")
    assert not hasattr(SignalCodeData, "taker_sell_volume")

    # 1b. StrategyContext.long_short_ratio derives long/short shares from ratio-only freezes
    class _FakeFreezeStore:
        def read_extra(self, freeze_id: str, kind: str):
            if kind == "long_short_account_ratio":
                return {"byInstrument": {"perp1": [{"time": t0, "ratio": 3.0}]}}
            if kind == "top_trader_position_ratio":
                return {"byInstrument": {"perp1": [{"time": t0, "ratio": 0.25}]}}
            return None

    loaded_extra = load_extra_series_from_freeze(_FakeFreezeStore(), "frz-1")
    stub_spec = InstrumentSpec(symbol="binance:BTC/USDT:USDT", instrument_id="perp1", market="CRYPTO_PERP", currency="USDT")
    stub_engine = SimpleNamespace(
        data=None,
        specs=[stub_spec],
        symbol_to_idx={"binance:BTC/USDT:USDT": 0},
        extra_series=loaded_extra,
        signals_tables={},
        config=EngineConfig(),
        current_bar=0,
        visible_bar=0,
        event_ns=t0 * 1_000_000,
        is_warmup=False,
    )
    strat_ctx = StrategyContext(stub_engine, {})  # type: ignore[arg-type]
    ls_row = strat_ctx.long_short_account_ratio("binance:BTC/USDT:USDT")
    assert ls_row is not None
    assert ls_row["ratio"] == pytest.approx(3.0)
    assert ls_row["longAccount"] == pytest.approx(0.75)
    assert ls_row["shortAccount"] == pytest.approx(0.25)
    tp_row = strat_ctx.long_short_ratio("binance:BTC/USDT:USDT", kind="top_trader_position_ratio")
    assert tp_row is not None
    assert tp_row["longPosition"] == pytest.approx(0.2)
    assert tp_row["shortPosition"] == pytest.approx(0.8)

    # 2. _freeze_derivative_series also writes derived long/short shares directly into freeze rows
    async def _check_freeze():
        from modules.quant.backend import freeze_extras as fe

        orig_read_window = fe.M.read_window

        async def _fake_read_window(ctx, series, start, end, fill="await", source=None):
            return pd.DataFrame([{"time": t0 * 1_000_000, "ratio": 1.5}]), {"revision": 1}

        fe.M.read_window = _fake_read_window
        try:
            from vocabulary.instruments import MarketInstrument

            inst = MarketInstrument(
                venueId="binance",
                symbol="BTC/USDT:USDT",
                displaySymbol="BTC/USDT:USDT",
                marketType="swap",
                assetClass="crypto",
                base="BTC",
                quote="USDT",
                settle="USDT",
                contractOrientation="linear",
                calendarId="24_7",
                currency="USDT",
            ).wire_dict()
            revs: dict = {}
            rows = await _freeze_derivative_series(None, inst, (t0 * 1_000_000, t1 * 1_000_000), "long_short_account_ratio", "1h", revs)
            assert len(rows) == 1
            assert rows[0]["ratio"] == pytest.approx(1.5)
            assert rows[0]["longAccount"] == pytest.approx(0.6)
            assert rows[0]["shortAccount"] == pytest.approx(0.4)
        finally:
            fe.M.read_window = orig_read_window

    asyncio.run(_check_freeze())


def test_q2_signal_field_specs_filtered_by_market() -> None:
    us_specs = signal_field_specs(markets=["US"])
    us_groups = {s["group"] for s in us_specs}
    us_names = {s["name"] for s in us_specs}
    assert "fundamentals" in us_groups
    assert "perpetual" not in us_groups
    assert "cn_equity" not in us_groups
    assert "$industry" in us_names

    perp_specs = signal_field_specs(markets=["CRYPTO_PERP"])
    perp_groups = {s["group"] for s in perp_specs}
    perp_names = {s["name"] for s in perp_specs}
    assert "perpetual" in perp_groups
    assert "fundamentals" not in perp_groups
    assert "cn_equity" not in perp_groups
    assert "$industry" not in perp_names
    assert "$shares" not in perp_names
    assert "$taker_buy_volume" not in perp_names

    fx_specs = signal_field_specs(markets=["FX"])
    fx_groups = {s["group"] for s in fx_specs}
    assert fx_groups == {"market"}

    unresolved_groups = {s["group"] for s in signal_field_specs(markets=None)}
    assert {"market", "perpetual", "cn_equity", "fundamentals"} <= unresolved_groups


def _make_alloc_bars(dates: pd.DatetimeIndex, prices: dict[str, np.ndarray]) -> pd.DataFrame:
    rows = []
    for i, dt in enumerate(dates):
        lbl = int(dt.value // 1_000_000)
        close_ms = lbl + 24 * 3600 * 1000
        for col, series in prices.items():
            rows.append({
                "label": lbl,
                "sessionDate": dt.strftime("%Y-%m-%d"),
                "openAt": lbl,
                "closeAt": close_ms,
                "knownAt": close_ms,
                "column": col,
                "close": float(series[i]),
                "mp": 1.0,
            })
    return pd.DataFrame(rows)


def test_q3_q5_allocation_snapshot_omits_inapplicable_funding_and_borrow(tmp_path: Path) -> None:
    dates = pd.date_range("2024-01-02", periods=60, freq="B", tz="UTC")
    rng = np.random.default_rng(7)
    r1 = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, len(dates)))
    r2 = 50.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.012, len(dates)))
    bars = _make_alloc_bars(dates, {"US:SPY": r1, "US:IEF": r2})

    # Long-only US equity pool -> neither include_funding nor borrow_pct persisted in settings snapshot
    out_eq = execute_allocation_run(
        bars=bars,
        settings={
            "objective": "equal_weight",
            "currency": "USD",
            "lookback": 20,
            "frequency": "monthly",
            "risk_free": "zero",
            "short_cap": 0,
            "pool": [
                {"ticker": "US:SPY", "group": "Stocks", "currency": "USD", "assetClass": "equity"},
                {"ticker": "US:IEF", "group": "Bonds", "currency": "USD", "assetClass": "equity"},
            ],
        },
        output_dir=tmp_path / "eq_long_only",
    )
    snap_eq = out_eq["sections"]["settings"]["settings"]
    assert "include_funding" not in snap_eq
    assert "borrow_pct" not in snap_eq

    # Pure perpetual pool with short_cap > 0 -> include_funding kept, borrow_pct omitted (perps settle via funding)
    bars_perp = _make_alloc_bars(dates, {"binance:BTC/USDT:USDT": r1, "binance:ETH/USDT:USDT": r2})
    out_perp = execute_allocation_run(
        bars=bars_perp,
        settings={
            "objective": "min_risk",
            "currency": "USD",
            "lookback": 20,
            "frequency": "monthly",
            "risk_free": "zero",
            "short_cap": 30,
            "long_cap": 130,
            "net": 100,
            "borrow_pct": 1.0,
            "include_funding": True,
            "pool": [
                {"ticker": "binance:BTC/USDT:USDT", "group": "Crypto", "currency": "USDT", "marketType": "swap", "assetClass": "crypto"},
                {"ticker": "binance:ETH/USDT:USDT", "group": "Crypto", "currency": "USDT", "marketType": "swap", "assetClass": "crypto"},
            ],
        },
        output_dir=tmp_path / "perp_short",
    )
    snap_perp = out_perp["sections"]["settings"]["settings"]
    assert snap_perp["include_funding"] is True
    assert "borrow_pct" not in snap_perp


def test_q4_signal_and_allocation_read_options_resolve_research_list_markets() -> None:
    us_insts = [
        {"instrumentId": "us:AAPL", "symbol": "AAPL", "venueId": "US", "assetClass": "equity", "marketType": "spot"},
        {"instrumentId": "us:MSFT", "symbol": "MSFT", "venueId": "US", "assetClass": "equity", "marketType": "spot"},
    ]
    perp_insts = [
        {"instrumentId": "binance:BTC/USDT:USDT", "symbol": "BTC/USDT:USDT", "venueId": "binance", "assetClass": "crypto", "marketType": "swap"},
    ]

    class FakeLists:
        def read(self, list_id: str) -> dict:
            if list_id == "rl-us":
                return {"id": "rl-us", "members": us_insts}
            if list_id == "rl-perp":
                return {"id": "rl-perp", "members": perp_insts}
            raise AssertionError(f"Unexpected list_id: {list_id}")

    services = SimpleNamespace(lists=FakeLists(), ctx=None)

    sig_adapter = SignalAdapter()
    sig_obj = {
        "id": "sig-1",
        "kind": "signal",
        "mode": "formula",
        "settings": {"mode": "formula", "data": {"list": "rl-us", "timeframe": "1d"}},
    }
    sig_opts = asyncio.run(sig_adapter.read_options(sig_obj, services))
    assert sig_opts["markets"] == ["US"]
    assert sig_opts["universeResolved"] is True
    assert all(s["group"] not in ("perpetual", "cn_equity") for s in sig_opts["fieldSpecs"])

    alloc_adapter = AllocationAdapter()
    alloc_obj = {
        "id": "al-1",
        "kind": "allocation",
        "mode": "standard",
        "settings": {"mode": "standard", "data": {"list": "rl-us"}, "params": {"pool": []}},
    }
    alloc_opts = asyncio.run(alloc_adapter.read_options(alloc_obj, services))
    assert alloc_opts["markets"] == ["US"]
    assert alloc_opts["universeResolved"] is True
    assert alloc_opts["hasPerpetuals"] is False
    assert alloc_opts["hasBorrowEligible"] is True

    # Mixed Research List (pure perpetual) + Strategy snapshot -> still resolves perp & no borrow-eligible assets
    alloc_mixed_perp = {
        "id": "al-2",
        "kind": "allocation",
        "mode": "standard",
        "settings": {
            "mode": "standard",
            "data": {"list": "rl-perp"},
            "params": {"pool": [{"versionId": "ver-1", "group": "Strategies"}]},
        },
    }
    opts_mixed_perp = asyncio.run(alloc_adapter.read_options(alloc_mixed_perp, services))
    assert opts_mixed_perp["markets"] == ["CRYPTO_PERP"]
    assert opts_mixed_perp["universeResolved"] is True
    assert opts_mixed_perp["hasPerpetuals"] is True
    assert opts_mixed_perp["hasBorrowEligible"] is False

    # Mixed data.symbols (perp) + params.pool (equity) -> detects BOTH perpetual and borrow-eligible
    alloc_mixed_both = {
        "id": "al-3",
        "kind": "allocation",
        "mode": "standard",
        "settings": {
            "mode": "standard",
            "data": {"symbols": perp_insts},
            "params": {"pool": [{"ticker": "US:SPY", "group": "Stocks", "assetClass": "equity"}]},
        },
    }
    opts_mixed_both = asyncio.run(alloc_adapter.read_options(alloc_mixed_both, services))
    assert set(opts_mixed_both["markets"]) == {"CRYPTO_PERP", "US"}
    assert opts_mixed_both["universeResolved"] is True
    assert opts_mixed_both["hasPerpetuals"] is True
    assert opts_mixed_both["hasBorrowEligible"] is True

    # Strategy-only pool (no dynamic universe) -> resolved, no perps, no borrow-eligible
    alloc_strat_only = {
        "id": "al-4",
        "kind": "allocation",
        "mode": "standard",
        "settings": {
            "mode": "standard",
            "data": {},
            "params": {"pool": [{"versionId": "ver-1", "group": "Strategies"}]},
        },
    }
    opts_strat_only = asyncio.run(alloc_adapter.read_options(alloc_strat_only, services))
    assert opts_strat_only["universeResolved"] is True
    assert opts_strat_only["hasPerpetuals"] is False
    assert opts_strat_only["hasBorrowEligible"] is False

    # Index universe -> resolved as US/HK/TW/CN equity constituents (never misclassified as INDEX by leading "^")
    for idx_sym, expected_mkt in (("^GSPC", "US"), ("^HSI", "HK"), ("^TWII", "TW"), ("000300.SH", "CN")):
        sig_idx_opts = asyncio.run(sig_adapter.read_options(
            {"id": "sig-idx", "kind": "signal", "mode": "formula", "settings": {"mode": "formula", "data": {"index": {"symbol": idx_sym}, "timeframe": "1d"}}},
            services,
        ))
        assert sig_idx_opts["markets"] == [expected_mkt]
        assert any(s["group"] == "fundamentals" for s in sig_idx_opts["fieldSpecs"])

    alloc_index = {
        "id": "al-5",
        "kind": "allocation",
        "mode": "standard",
        "settings": {"mode": "standard", "data": {"index": {"symbol": "^GSPC"}}, "params": {"pool": []}},
    }
    opts_index = asyncio.run(alloc_adapter.read_options(alloc_index, services))
    assert opts_index["markets"] == ["US"]
    assert opts_index["universeResolved"] is True
    assert opts_index["hasPerpetuals"] is False
    assert opts_index["hasBorrowEligible"] is True


def test_q4_signal_evaluator_persists_resolved_markets_on_overlay() -> None:
    dates = pd.date_range("2024-01-01", periods=10, freq="D", tz="UTC")
    rows = []
    cols = ["binance:BTC/USDT:USDT", "binance:ETH/USDT:USDT", "binance:SOL/USDT:USDT"]
    for i, dt in enumerate(dates):
        o_ms = int(dt.value // 1_000_000)
        c_ms = o_ms + 86_400_000
        for j, col in enumerate(cols):
            px = 100.0 + i * (j + 1)
            rows.append({
                "label": o_ms, "openAt": o_ms, "closeAt": c_ms, "knownAt": c_ms,
                "sessionDate": dt.strftime("%Y-%m-%d"), "column": col,
                "open": px, "high": px * 1.01, "low": px * 0.99, "close": px,
                "volume": 1_000.0, "mp": 1.0, "mv": 1.0, "isMember": True,
            })
    info = {
        "timeframe": "1d",
        "annualization": 365,
        "instruments": [
            {"instrumentId": f"id-{j}", "column": col, "symbol": col.split(":", 1)[1], "venueId": "binance",
             "assetClass": "crypto", "marketType": "swap", "calendarId": "24_7", "currency": "USDT"}
            for j, col in enumerate(cols)
        ],
    }
    panel = SignalPanel.from_bars(pd.DataFrame(rows), info)
    sig = np.tile(np.array([1.0, 0.0, -1.0]), (len(dates), 1))
    fwd, _, _ = panel.forward_returns(holding=1, delay=1)
    ev = evaluate_signal(panel, sig, fwd, holding=1, delay=1, n_groups=3, settings_snapshot={"data": {"list": "rl-perp"}})
    assert ev["tabs"]["overlay"]["markets"] == ["CRYPTO_PERP"]


def test_q7_q8_strategy_report_sectors_omission_and_market_crises() -> None:
    # Crisis bucket selection
    assert crisis_bucket_for_markets(["US"]) == "US"
    assert crisis_bucket_for_markets(["CN"]) == "CN"
    assert crisis_bucket_for_markets(["HK"]) == "HK"
    assert crisis_bucket_for_markets(["TW"]) == "TW"
    assert crisis_bucket_for_markets(["CRYPTO_PERP"]) == "crypto"
    assert crisis_bucket_for_markets(["CRYPTO_SPOT", "CRYPTO_PERP"]) == "crypto"
    assert crisis_bucket_for_markets(["FX"]) == "GLOBAL"
    assert crisis_bucket_for_markets(["MT5_CFD"]) == "GLOBAL"
    assert crisis_bucket_for_markets(["US", "CN"]) == "GLOBAL"

    for non_us_bucket in ("CN", "HK", "TW", "GLOBAL", "crypto"):
        names = {name for name, _, _ in CRISES[non_us_bucket]}
        assert "2023 regional banks" not in names
        assert "2018 Q4 sell-off" not in names

    # Report projection & TOC omission for non-equity runs
    proj_fx = CAP.report_projection_for_markets(["FX"])
    assert proj_fx["hasSectors"] is False
    proj_us = CAP.report_projection_for_markets(["US"])
    assert proj_us["hasSectors"] is True

    # Build minimal Strategy report on FX -> sectors omitted from TOC and sections
    n = 5
    dates = pd.date_range("2024-07-15", periods=n, freq="D", tz="UTC")
    times_ns = dates.asi8
    close_ns = times_ns + 86_400_000_000_000
    spec = InstrumentSpec(symbol="FX:EURUSD", instrument_id="fx:eurusd", market="FX", currency="USD")
    arr = np.full((n, 1), 1.1, dtype=np.float64)
    ones = np.ones((n, 1), dtype=np.float64)
    sess = np.asarray([[d.toordinal()] for d in dates], dtype=np.int32)
    md = MarketData(
        specs=[spec],
        open_times_ns=times_ns,
        close_times_ns=close_ns,
        session_ids=sess,
        raw_open=arr, raw_high=arr, raw_low=arr, raw_close=arr,
        raw_volume=ones, raw_turnover=ones,
        valid=np.ones((n, 1), dtype=bool),
        mp=ones, mv=ones,
        bwd_open=arr, bwd_high=arr, bwd_low=arr, bwd_close=arr,
        bwd_volume=ones,
    )
    res = RunResult(
        initial_capital=10_000.0,
        final_equity=10_000.0,
        currency="USD",
        annualization=252,
        bankrupt=False,
        bankruptcy_deficit=0.0,
        bankrupt_bar=None,
        bar_open_times_ns=times_ns,
        equity_curve=np.full(n, 10_000.0, dtype=np.float64),
        daily_times_ns=times_ns,
        daily_close_times_ns=close_ns,
        daily_session_ids=md.daily_day_ids,
        daily_equity=np.full(n + 1, 10_000.0, dtype=np.float64),
        daily_returns=np.zeros(n, dtype=np.float64),
        cash_series=np.full(n, 10_000.0, dtype=np.float64),
        margin_used=np.zeros(n, dtype=np.float64),
        maint_margin=np.zeros(n, dtype=np.float64),
        gross_exposure=np.zeros(n, dtype=np.float64),
        net_exposure=np.zeros(n, dtype=np.float64),
        stats={},
        costs={"gross": 0.0, "fees": 0.0, "tax": 0.0, "spread": 0.0, "impact": 0.0, "borrow": 0.0, "funding": 0.0, "swap": 0.0, "net": 0.0},
        warnings=[],
    )
    report = build_strategy_report(res, md, EngineConfig())
    assert "sectors" not in report["sections"]
    assert all(item["id"] != "sectors" for item in report["toc"])
    crisis_names = {p["name"] for p in report["sections"]["crisis"]["periods"]}
    assert "2023 regional banks" not in crisis_names
    assert "Aug 2024 yen carry unwind" in crisis_names
