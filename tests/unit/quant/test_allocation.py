"""Quant asset allocation tests: benchmarks, Brinson attribution, Day-0 alignment, FX conversion, and shocks."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import random
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

ROOT = Path(__file__).resolve().parents[3]
QUANT = ROOT / "modules" / "quant"
if str(QUANT) not in sys.path:
    sys.path.insert(0, str(QUANT))

from modules.quant.backend import allocation_prep, allocation_runs
from modules.quant.backend.allocation_prep import default_benchmark, resolved_benchmark
from modules.quant.backend.library_after import allocation as library_after_allocation
from modules.quant.backend.library_after import benchmark_of
from modules.quant.native import (
    allocation_prices,
    allocation_run,
    allocation_shock,
    allocation_work,
    reports,
)
from modules.quant.native.allocation_holdings import (
    composite_benchmark,
    composite_benchmark_from_closes,
)
from modules.quant.native.allocation_results import _carino_factor, brinson


def _make_bars_parquet(path: Path, dates: pd.DatetimeIndex, prices: dict[str, np.ndarray], *, hour_utc: int = 21) -> None:
    rows = []
    for col, series in prices.items():
        for day, px in zip(dates, series, strict=True):
            ts_ms = int((day + pd.Timedelta(hours=hour_utc)).value // 1_000_000)
            rows.append({"label": ts_ms, "column": col, "close": float(px), "volume": 1000.0})
    pd.DataFrame(rows).to_parquet(path, index=False)


def test_allocation_group_shock_is_bounded_and_realistic():
    names = ["BTC", "ETH", "SPY", "TLT"]
    weights = {"BTC": 0.25, "ETH": 0.25, "SPY": 0.25, "TLT": 0.25}
    cov = np.array([
        [0.0016, 0.0012, 0.0003, -0.0001],
        [0.0012, 0.0020, 0.0003, -0.0001],
        [0.0003, 0.0003, 0.0002, -0.00005],
        [-0.0001, -0.0001, -0.00005, 0.0001],
    ])
    groups = {"BTC": "Crypto", "ETH": "Crypto", "SPY": "Equity", "TLT": "Bond"}
    row = allocation_shock.shock_row(names, weights, cov, groups, "Crypto", -30)
    assert row is not None
    assert -1.0 <= row["portfolio"] <= 0.0


def test_allocation_weekly_monthly_lag_and_weekend_period_trimming():
    dates = pd.date_range("2024-01-01", "2024-02-03", freq="D", tz="UTC")
    stock_dates = dates[dates.dayofweek < 5]
    bars = pd.concat([
        pd.DataFrame({"label": (stock_dates.asi8 // 10**6), "column": "SPY", "close": 100.0}),
        pd.DataFrame({"label": (dates.asi8 // 10**6), "column": "BTC", "close": 50_000.0}),
    ], ignore_index=True)
    _returns, info = allocation_prices.daily_returns(bars, ["SPY", "BTC"], settings={"align": "weekly", "currency": "USD"})
    assert pd.notna(info["closes"]["SPY"].iloc[-1])
    assert "SPY" not in info["ended"]

    rng = np.random.default_rng(7)
    idx = pd.date_range("2022-01-07", periods=60, freq="W-FRI")
    rets = pd.DataFrame(rng.normal(0.002, 0.02, size=(60, 2)), index=idx, columns=["A", "B"])
    settings = {
        "objective": "equal_weight",
        "frequency": "monthly",
        "lookback": 12,
        "align": "weekly",
        "cost_bps": 0.0,
        "pool": [{"ticker": "A", "group": "G"}, {"ticker": "B", "group": "G"}],
        "annualization": 52,
    }
    fitter = lambda window, prev: {  # noqa: E731
        "weights": pd.Series([0.5, 0.5], index=window.columns),
        "status": "solved",
        "note": None,
        "bound": {},
        "riskShare": {"A": 0.5, "B": 0.5},
        "cov": np.eye(2) * 0.01,
        "seconds": 0.01,
    }
    res = allocation_work.backtest(rets, settings, fitter=fitter)
    assert len(res["periods"]) >= 1
    first_weights = res["periods"][0]["weights"]
    assert float(first_weights.sum()) == pytest.approx(1.0)


def test_allocation_fx_validation_and_short_history_error_names_asset():
    idx = pd.date_range("2024-01-02", periods=5, freq="B", tz="UTC")
    ms = (idx.asi8 // 10**6).tolist()
    bars = pd.DataFrame({"label": ms, "column": ["A"] * 5, "close": [10.0, 11.0, 12.0, 13.0, 14.0]})
    settings = {"currency": "USD", "align": "common", "pool": [{"ticker": "A", "currency": "EUR"}]}
    with pytest.raises(ValueError, match="EUR"):
        allocation_prices.daily_returns(bars, ["A"], settings=settings)

    msg = allocation_run.too_few_periods(
        pd.DataFrame({"SPY": [0.01] * 30, "NEW_ETF": [0.01] * 30}, index=pd.bdate_range("2024-09-01", periods=30)),
        {"lookback": 252, "frequency": "monthly", "align": "common"},
        252,
        pd.Timestamp("2024-11-01"),
        {"first": {"SPY": pd.Timestamp("2018-01-02"), "NEW_ETF": pd.Timestamp("2024-09-01")}},
    )
    assert "NEW_ETF" in msg and "Sep 1, 2024" in msg


def test_allocation_prep_prefers_display_symbol_and_changes_of_prunes_empty_groups():
    obj = {"settings": {"data": {"symbols": [{"instrument": {"instrumentId": "US:SPY", "symbol": "SPY.US", "displaySymbol": "SPY"}}]}, "params": {}}}
    pool = allocation_prep.pool_of(obj, {})
    assert pool[0]["ticker"] == "SPY"

    diff = allocation_runs.changes_of(
        {"group_limits": [{"group": "Equity", "min": 0.2, "max": 0.8}]},
        {"group_limits": [{"group": "", "min": 0, "max": 1}, {"group": "Equity", "min": 0.2, "max": 0.8}]},
    )
    assert diff == []


def test_reports_allocation_uses_unified_annualized_metrics_and_negative_drawdown():
    idx = pd.date_range("2024-01-02", periods=80, freq="B")
    rets = np.full(80, 0.002)
    rets[40] = -0.05
    portfolio = SimpleNamespace(returns=rets, observations=idx)
    publisher = SimpleNamespace(
        table=lambda df, slug, title: {"slug": slug, "title": title, "rows": len(df)},
        section=lambda slug, title, items: {"slug": slug, "title": title, "items": items},
        write=lambda: None,
        index={"units": [], "metrics": {}},
    )
    nums = reports.allocation(publisher, portfolio, annualization=252)
    assert nums["maxDrawdown"] < 0
    assert nums["sharpe"] is not None and abs(nums["sharpe"]) > 0.5


def test_allocation_auto_benchmark_gracefully_degrades_when_missing_prices(monkeypatch):
    """An auto-matched benchmark whose ETF lacks Market prices degrades to equal weight with a note."""
    aapl = {"instrumentId": "us:AAPL", "displaySymbol": "AAPL", "symbol": "AAPL", "assetClass": "equity", "venueId": "US", "currency": "USD"}
    msft = {"instrumentId": "us:MSFT", "displaySymbol": "MSFT", "symbol": "MSFT", "assetClass": "equity", "venueId": "US", "currency": "USD"}
    spy = {"instrumentId": "us:SPY", "displaySymbol": "SPY", "symbol": "SPY", "assetClass": "fund", "venueId": "US", "currency": "USD"}
    ief = {"instrumentId": "us:IEF", "displaySymbol": "IEF", "symbol": "IEF", "assetClass": "fund", "venueId": "US", "currency": "USD"}

    async def fake_resolve(_ctx, text):
        mapping = {"SPY": spy, "IEF": ief}
        if text in mapping:
            return mapping[text]
        raise ContractError("not_found", f"No {text}")

    async def fake_prepare(data):
        kept = [item["instrument"] for item in data["symbols"] if item["instrument"]["instrumentId"] != "us:IEF"]
        return {"info": {"instruments": [{"instrumentId": inst["instrumentId"], "column": inst["displaySymbol"]} for inst in kept]}}

    monkeypatch.setattr(allocation_runs, "resolve_text", fake_resolve)

    mixed_data = {"symbols": [{"instrument": aapl}, {"instrument": spy}]}
    mixed_pool = [
        {"instrumentId": "us:AAPL", "ticker": "AAPL", "currency": "USD"},
        {"instrumentId": "us:SPY", "ticker": "SPY", "currency": "USD"},
    ]
    _ready, extras = asyncio.run(allocation_runs.with_pool_market(
        None, mixed_data, {"benchmark": "", "objective": "min_risk", "currency": "USD"}, mixed_pool, fake_prepare,
    ))
    assert extras["benchmarkMode"] == "equal"
    assert extras["benchmarkColumns"] == {}
    assert "IEF" in extras["benchmarkUnavailable"]

    us_data = {"symbols": [{"instrument": aapl}, {"instrument": msft}]}
    us_pool = [
        {"instrumentId": "us:AAPL", "ticker": "AAPL", "currency": "USD"},
        {"instrumentId": "us:MSFT", "ticker": "MSFT", "currency": "USD"},
    ]
    _ready2, extras2 = asyncio.run(allocation_runs.with_pool_market(
        None, us_data, {"benchmark": "", "objective": "min_risk", "currency": "USD"}, us_pool, fake_prepare,
    ))
    assert extras2["benchmarkMode"] == "symbols"
    assert extras2["benchmarkColumns"] == {"SPY": 100.0}
    assert "benchmarkUnavailable" not in extras2

    with pytest.raises(ContractError) as exc_info:
        asyncio.run(allocation_runs.with_pool_market(
            None, us_data, {"benchmark": "IEF 100%", "objective": "min_risk", "currency": "USD"}, us_pool, fake_prepare,
        ))
    assert exc_info.value.code == "invalid_input"
    assert (exc_info.value.details or {}).get("fields") == ["benchmark"]


def test_allocation_day0_alignment_eliminates_fake_drift_and_uninvested_cash(tmp_path, monkeypatch):
    def _fixed_fit(window, settings, previous=None, benchmark=None, pin=None):
        w = pd.Series([0.6, 0.4], index=list(window.columns), dtype=float)
        return {"weights": w, "riskShare": w.copy(), "status": "solved", "note": None, "bound": {}, "seconds": 0.0}

    monkeypatch.setattr(allocation_run.W, "check_settings", lambda *_a, **_kw: None)
    monkeypatch.setattr(allocation_run.W, "fit_period", _fixed_fit)
    monkeypatch.setattr(allocation_run.W, "fitted_covariance", lambda window, _settings, model=None: window.cov().to_numpy(float))

    dates = pd.date_range("2022-01-03", periods=420, freq="B", tz="UTC")
    rng = np.random.default_rng(7)
    spy = 100.0 * np.cumprod(1.0 + rng.normal(0.0004, 0.008, len(dates)))
    ief = 100.0 * np.cumprod(1.0 + rng.normal(0.0001, 0.004, len(dates)))
    bars_path = tmp_path / "bars.parquet"
    _make_bars_parquet(bars_path, dates, {"SPY": spy, "IEF": ief})

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    settings = {
        "pool": [
            {"ticker": "SPY", "group": "Equity"},
            {"ticker": "IEF", "group": "Bonds"},
        ],
        "frequency": "monthly",
        "lookback": 60,
        "align": "daily",
        "costs": [{"group": "Equity", "bps": 0.0}, {"group": "Bonds", "bps": 0.0}],
        "benchmarkMode": "symbols",
        "benchmarkLabel": "60/40",
        "benchmarkColumns": {"SPY": 0.6, "IEF": 0.4},
    }
    job = {
        "output": str(out_dir),
        "kind": "backtest",
        "data": {"barsPath": str(bars_path), "info": {"annualization": 252, "sessionZones": {"SPY": "America/New_York", "IEF": "America/New_York"}}},
        "settings": settings,
        "riskFree": {"basis": "zero", "rates": []},
    }
    allocation_run.RETURNS.clear()
    res = allocation_run.run(job)
    assert res["ok"] is True
    style_res = json.loads((out_dir / "results" / "style.json").read_text(encoding="utf-8"))
    summary_res = json.loads((out_dir / "results" / "summary.json").read_text(encoding="utf-8"))
    brinson_res = style_res["groups"]
    group_names = [row["group"] for row in brinson_res["rows"]]
    assert "Uninvested cash" not in group_names
    assert "Cash" not in group_names
    assert abs(brinson_res["total"]["excess"]) < 0.002
    assert (summary_res["notes"]["trackingError"] or 0.0) < 0.005
    growth_traces = {tr["name"]: tr["y"] for tr in summary_res["growth"]["data"]}
    assert abs(growth_traces["Allocation"][0] - 1.0) < 1e-12
    assert abs(growth_traces["60/40"][0] - 1.0) < 1e-12


def test_allocation_cached_returns_distinguishes_benchmark_mode_and_missing_columns(tmp_path):
    dates = pd.date_range("2024-01-02", periods=60, freq="B", tz="UTC")
    bars_path = tmp_path / "bars.parquet"
    _make_bars_parquet(bars_path, dates, {"SPY": np.linspace(100, 120, len(dates)), "IEF": np.linspace(90, 95, len(dates))})
    allocation_run.RETURNS.clear()
    base_data = {"barsPath": str(bars_path), "info": {"annualization": 252}}
    pool = [{"ticker": "SPY", "group": "Equity"}, {"ticker": "IEF", "group": "Bonds"}]
    _, info_eq = allocation_run.cached_returns({"data": base_data, "settings": {"pool": pool, "align": "daily", "benchmarkMode": "equal"}})
    _, info_sym = allocation_run.cached_returns({"data": base_data, "settings": {"pool": pool, "align": "daily", "benchmarkMode": "symbols", "benchmarkColumns": {"SPY": 1.0}}})
    assert info_eq["benchmark"] is not None
    assert info_sym["benchmark"] is not None
    assert not np.allclose(info_eq["benchmark"].to_numpy(), info_sym["benchmark"].to_numpy())
    assert len(allocation_run.RETURNS) == 2


def test_allocation_session_zones_normalize_bar_dates_by_exchange_timezone():
    ts1 = int(dt.datetime(2024, 1, 31, 18, 0, tzinfo=dt.UTC).timestamp() * 1000)
    ts2 = int(dt.datetime(2024, 2, 1, 18, 0, tzinfo=dt.UTC).timestamp() * 1000)
    bars = pd.DataFrame([
        {"label": ts1, "column": "A", "close": 10.0},
        {"label": ts2, "column": "A", "close": 11.0},
    ])
    _, info_sh = allocation_run.daily_returns(bars, ["A"], {"align": "daily"}, zones={"A": "Asia/Shanghai"})
    _, info_ny = allocation_run.daily_returns(bars, ["A"], {"align": "daily"}, zones={"A": "America/New_York"})
    assert list(info_sh["closes"].index.strftime("%Y-%m-%d")) == ["2024-02-01", "2024-02-02"]
    assert list(info_ny["closes"].index.strftime("%Y-%m-%d")) == ["2024-01-31", "2024-02-01"]


def test_allocation_carino_factor_and_brinson_survive_total_loss_day():
    for rp, rb in [(-1.0, 0.05), (-1.2, -1.0), (0.05, -1.0), (-1.0, -1.0), (0.0, 0.0)]:
        val = _carino_factor(rp, rb)
        assert np.isfinite(val)

    idx = pd.date_range("2024-01-02", periods=3, freq="B")
    held = pd.DataFrame({"A": [1.0, 0.5, 0.5], "B": [0.0, 0.5, 0.5]}, index=idx)
    rets = pd.DataFrame({"A": [-1.0, 0.02, 0.01], "B": [0.01, 0.01, 0.01]}, index=idx)
    bw = pd.DataFrame({"A": [0.5, 0.5, 0.5], "B": [0.5, 0.5, 0.5]}, index=idx)
    res = brinson(held, rets, {"A": "Stocks", "B": "Bonds"}, bench_weights=bw)
    assert res is not None
    assert np.isfinite(res["total"]["excess"])
    for key in ("allocation", "selection", "interaction"):
        assert np.isfinite(res["total"][key])
    for row in res["rows"]:
        for key in ("allocation", "selection", "interaction", "total"):
            assert row[key] is not None and np.isfinite(row[key])


def test_default_benchmark_matching_and_user_override_preserved():
    cn_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "CN", "calendarId": "XSHG", "currency": "CNY"}},
        {"instrument": {"assetClass": "equity", "venueId": "CN", "calendarId": "XSHE", "currency": "CNY"}},
    ]}
    bm_cn = default_benchmark(cn_source)
    assert bm_cn["mode"] == "symbols"
    assert bm_cn["parts"] == [("CN:000300.SH", 100.0)]

    crypto_source = {"symbols": [
        {"instrument": {"assetClass": "crypto", "venueId": "BINANCE", "currency": "USDT"}},
        {"instrument": {"assetClass": "crypto", "venueId": "BINANCE", "currency": "USDT"}},
    ]}
    assert default_benchmark(crypto_source)["mode"] == "equal"

    us_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "US", "currency": "USD"}},
        {"instrument": {"assetClass": "equity", "venueId": "US", "currency": "USD"}},
    ]}
    strat_pool = [{"ticker": "SPY", "kind": ""}, {"ticker": "Momentum", "kind": "run", "runId": "r1"}]
    assert default_benchmark(us_source, strat_pool)["mode"] == "equal"

    bm_us = default_benchmark(us_source)
    assert bm_us["mode"] == "symbols"
    assert bm_us["parts"] == [("SPY", 100.0)]

    hk_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "HK", "currency": "HKD"}},
        {"instrument": {"assetClass": "equity", "venueId": "HK", "currency": "HKD"}},
    ]}
    bm_hk = default_benchmark(hk_source)
    assert bm_hk["mode"] == "symbols"
    assert bm_hk["parts"] == [("HK:2800.HK", 100.0)]

    mixed_source = {"symbols": [
        {"instrument": {"assetClass": "equity", "venueId": "US", "currency": "USD"}},
        {"instrument": {"assetClass": "fund", "venueId": "US", "currency": "USD"}},
    ]}
    bm_mixed = default_benchmark(mixed_source)
    assert bm_mixed["mode"] == "symbols"
    assert bm_mixed["parts"] == [("SPY", 60.0), ("IEF", 40.0)]

    custom = resolved_benchmark(cn_source, {"benchmark": "US:QQQ 50%, US:TLT 50%"})
    assert custom["mode"] == "symbols"
    assert custom["auto"] is False
    assert custom["parts"] == [("US:QQQ", 50.0), ("US:TLT", 50.0)]


def test_composite_benchmark_month_end_reset_and_intra_month_drift_exact():
    dates = pd.to_datetime([
        "2024-01-29", "2024-01-30", "2024-01-31",
        "2024-02-01", "2024-02-15", "2024-02-29",
        "2024-03-01", "2024-03-04",
    ])
    spy = [100.0, 110.0, 121.0, 121.0, 133.1, 146.41, 131.769, 144.9459]
    ief = [100.0, 100.0, 95.0, 96.9, 96.9, 92.055, 92.055, 96.65775]
    closes = pd.DataFrame({"SPY": spy, "IEF": ief}, index=dates)

    w = {"SPY": 0.6, "IEF": 0.4}
    expected = []
    for i in range(1, len(dates)):
        r_spy = spy[i] / spy[i - 1] - 1.0
        r_ief = ief[i] / ief[i - 1] - 1.0
        r_p = w["SPY"] * r_spy + w["IEF"] * r_ief
        expected.append(r_p)
        g_spy = w["SPY"] * (1.0 + r_spy)
        g_ief = w["IEF"] * (1.0 + r_ief)
        tot = g_spy + g_ief
        w = {"SPY": g_spy / tot, "IEF": g_ief / tot}
        if i + 1 < len(dates) and dates[i].month != dates[i + 1].month:
            w = {"SPY": 0.6, "IEF": 0.4}

    daily, opening = composite_benchmark_from_closes(closes, {"SPY": 0.6, "IEF": 0.4})
    assert daily is not None and opening is not None
    got = daily.to_list()
    assert len(got) == len(expected)
    for g, e in zip(got, expected, strict=True):
        assert abs(g - e) < 1e-12
    assert abs(opening.loc[pd.Timestamp("2024-02-01"), "SPY"] - 0.6) < 1e-12
    assert abs(opening.loc[pd.Timestamp("2024-03-01"), "SPY"] - 0.6) < 1e-12


def test_composite_benchmark_late_start_and_fx_conversion():
    dates = pd.date_range("2024-01-02", periods=10, freq="B")
    bm = [np.nan] * 4 + [100.0, 102.0, 101.0, 105.0, 104.0, 108.0]
    closes = pd.DataFrame({"BM": bm}, index=dates)
    daily, _opening = composite_benchmark_from_closes(closes, {"BM": 1.0})
    valid = daily.dropna()
    assert len(valid) == 5
    assert abs(valid.iloc[0] - 0.02) < 1e-12

    fx = pd.Series([7.0, 7.07, 7.14, 7.07, 7.14, 7.21], index=dates[4:])
    bm_usd = pd.Series(bm[4:], index=dates[4:])
    bm_cny = (bm_usd * fx).to_frame("BM")
    daily_cny, _ = composite_benchmark_from_closes(bm_cny, {"BM": 1.0})
    expected_r0 = (102.0 * 7.07) / (100.0 * 7.0) - 1.0
    assert abs(daily_cny.dropna().iloc[0] - expected_r0) < 1e-12


def test_brinson_daily_drifted_fixed_and_random_multi_period_closure():
    dates = pd.date_range("2024-01-02", periods=5, freq="B")
    asset_r = pd.DataFrame({
        "A": [0.02, -0.01, 0.03, 0.01, -0.02],
        "B": [0.01, 0.02, -0.01, 0.02, 0.01],
        "C": [-0.01, 0.01, 0.02, -0.01, 0.03],
    }, index=dates)
    p_w = pd.DataFrame({
        "A": [0.50, 0.51, 0.50, 0.52, 0.51],
        "B": [0.30, 0.29, 0.30, 0.28, 0.29],
        "C": [0.20, 0.20, 0.20, 0.20, 0.20],
    }, index=dates)
    b_w = pd.DataFrame({
        "A": [0.30, 0.31, 0.30, 0.32, 0.31],
        "B": [0.30, 0.29, 0.30, 0.28, 0.29],
        "C": [0.40, 0.40, 0.40, 0.40, 0.40],
    }, index=dates)
    classes = {"A": "Equity", "B": "Equity", "C": "Bond"}

    port_r = (p_w * asset_r).sum(axis=1)
    bench_r = (b_w * asset_r).sum(axis=1)
    expected_excess = float((1.0 + port_r).prod() - (1.0 + bench_r).prod())

    out = brinson(p_w, asset_r, classes, bench_weights=b_w, bench_returns=bench_r)
    assert out["outOfPool"] is False
    assert abs(out["total"]["excess"] - expected_excess) < 1e-12
    sum_effects = out["total"]["allocation"] + out["total"]["selection"] + out["total"]["interaction"]
    assert abs(sum_effects - expected_excess) < 1e-9
    row_sum = sum(r["allocation"] + r["selection"] + r["interaction"] for r in out["rows"])
    assert abs(row_sum - expected_excess) < 1e-9

    rng = random.Random(20240301)
    for trial in range(20):
        n_days = rng.randint(15, 65)
        idx = pd.date_range("2024-01-02", periods=n_days, freq="B")
        syms = [f"S{k}" for k in range(rng.randint(3, 6))]
        cls_map = {s: f"G{k % 3}" for k, s in enumerate(syms)}
        r_mat = pd.DataFrame(
            [[rng.uniform(-0.04, 0.045) for _ in syms] for _ in range(n_days)],
            index=idx, columns=syms,
        )
        p_init = [rng.uniform(0.1, 1.0) for _ in syms]
        p_init = [x / sum(p_init) for x in p_init]
        b_init = [rng.uniform(0.1, 1.0) for _ in syms]
        b_init = [x / sum(b_init) for x in b_init]
        pw_rows, bw_rows = [], []
        wp, wb = list(p_init), list(b_init)
        for i in range(n_days):
            pw_rows.append(list(wp))
            bw_rows.append(list(wb))
            row_r = r_mat.iloc[i].to_list()
            wp = [w * (1.0 + r) for w, r in zip(wp, row_r, strict=True)]
            wp = [w / sum(wp) for w in wp]
            wb = [w * (1.0 + r) for w, r in zip(wb, row_r, strict=True)]
            wb = [w / sum(wb) for w in wb]
            if i % 20 == 19:
                wp = list(p_init)
            if i + 1 < n_days and idx[i].month != idx[i + 1].month:
                wb = list(b_init)
        pw_df = pd.DataFrame(pw_rows, index=idx, columns=syms)
        bw_df = pd.DataFrame(bw_rows, index=idx, columns=syms)
        pr = (pw_df * r_mat).sum(axis=1)
        br = (bw_df * r_mat).sum(axis=1)
        tot_excess = float((1.0 + pr).prod() - (1.0 + br).prod())
        res = brinson(pw_df, r_mat, cls_map, bench_weights=bw_df, bench_returns=br)
        got_sum = res["total"]["allocation"] + res["total"]["selection"] + res["total"]["interaction"]
        assert abs(got_sum - tot_excess) < 1e-9, f"Trial {trial}: {got_sum} vs {tot_excess}"

    out_ext = brinson(p_w, asset_r, classes, bench_weights=None, bench_returns=bench_r)
    assert out_ext["outOfPool"] is True
    assert out_ext["rows"] == []
    assert abs(out_ext["total"]["excess"] - expected_excess) < 1e-12


def test_library_after_benchmark_of_and_allocation_parity():
    meta = {"allocation": {"benchmark": {"mode": "symbols", "label": "SPY 60%, IEF 40%", "weights": {"US:SPY": 0.6, "US:IEF": 0.4}}}}
    bm = benchmark_of(meta)
    assert bm["mode"] == "symbols" and bm["key"] == "vsBenchmark"
    assert bm["weights"] == {"US:SPY": 0.6, "US:IEF": 0.4}

    dates = pd.to_datetime([
        "2024-01-29", "2024-01-30", "2024-01-31",
        "2024-02-01", "2024-02-02", "2024-02-29", "2024-03-01",
    ])
    ms = [int(ts.value // 1_000_000) for ts in dates]
    closes = pd.DataFrame({
        "US:SPY": [100.0, 102.0, 105.0, 104.0, 106.0, 110.0, 112.0],
        "US:IEF": [100.0, 99.0, 98.0, 99.5, 99.0, 97.0, 98.0],
    }, index=ms)
    values = pd.DataFrame([
        {"datetime": t, "instrument": sym, "value": w}
        for t in ms for sym, w in (("US:SPY", 0.6), ("US:IEF", 0.4))
    ])
    fig, _pts = library_after_allocation(
        values, closes, scheduled=set(ms[1:]), published_through=ms[0],
        published={"value": 0.1, "riskShares": {}}, annualization=252, shares={}, every="month",
        risk_free=0.0, benchmark=bm, settings={},
    )
    assert fig is not None
    core_daily, _ = composite_benchmark_from_closes(closes, {"US:SPY": 0.6, "US:IEF": 0.4})
    assert core_daily is not None
    assert abs(fig["benchmark"]["since"]) < 1e-2


def test_brinson_with_user_cash_group_and_uninvested_cash_closes_exactly():
    dates = pd.date_range("2024-01-02", periods=5, freq="B")
    asset_r = pd.DataFrame({
        "SPY": [0.02, -0.01, 0.03, 0.01, -0.02],
        "SGOV": [0.0002, 0.0002, 0.0002, 0.0002, 0.0002],
    }, index=dates)
    p_w = pd.DataFrame({"SPY": [0.50] * 5, "SGOV": [0.30] * 5}, index=dates)
    b_w = pd.DataFrame({"SPY": [0.60] * 5, "SGOV": [0.40] * 5}, index=dates)
    groups = {"SPY": "Stocks", "SGOV": "Cash"}

    port_r = (p_w * asset_r).sum(axis=1)
    bench_r = (b_w * asset_r).sum(axis=1)
    expected_excess = float((1.0 + port_r).prod() - (1.0 + bench_r).prod())

    out = brinson(p_w, asset_r, groups, bench_weights=b_w, bench_returns=bench_r)
    assert out["outOfPool"] is False
    row_names = [row["group"] for row in out["rows"]]
    assert "Cash" in row_names and "Uninvested cash" in row_names
    total = out["total"]
    assert abs((total["allocation"] + total["selection"] + total["interaction"]) - expected_excess) < 1e-12
    assert abs(sum(r["total"] for r in out["rows"]) - expected_excess) < 1e-12


def test_brinson_long_short_net_zero_group_and_fx_ffill_before_conversion():
    dates = pd.date_range("2024-01-02", periods=4, freq="B")
    r = pd.DataFrame({
        "A": [0.05, -0.02, 0.03, 0.01],
        "B": [-0.01, 0.04, -0.02, 0.02],
        "C": [0.01, 0.01, 0.01, 0.01],
    }, index=dates)
    p_w = pd.DataFrame({"A": [0.5] * 4, "B": [-0.5] * 4, "C": [1.0] * 4}, index=dates)
    b_w = pd.DataFrame({"A": [0.3] * 4, "B": [0.3] * 4, "C": [0.4] * 4}, index=dates)
    groups = {"A": "Tech", "B": "Tech", "C": "Bonds"}
    port_r = (p_w * r).sum(axis=1)
    bench_r = (b_w * r).sum(axis=1)
    expected_excess = float((1.0 + port_r).prod() - (1.0 + bench_r).prod())

    out = brinson(p_w, r, groups, bench_weights=b_w, bench_returns=bench_r)
    total = out["total"]
    assert abs((total["allocation"] + total["selection"] + total["interaction"]) - expected_excess) < 1e-12
    assert abs(sum(row["total"] for row in out["rows"]) - expected_excess) < 1e-12

    d1, d2 = pd.Timestamp("2024-01-02T00:00:00Z"), pd.Timestamp("2024-01-03T00:00:00Z")
    bars = pd.DataFrame({
        "column": ["ASSET", "ASSET", "FX"],
        "label": [int(d1.value // 1_000_000), int(d2.value // 1_000_000), int(d1.value // 1_000_000)],
        "close": [100.0, 110.0, 2.0],
    })
    days_idx = pd.DatetimeIndex([pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")])
    bench_series, _ = composite_benchmark(bars, {"ASSET": 1.0}, days_idx, fx_columns={"ASSET": {"column": "FX", "invert": False}})
    assert float(bench_series.iloc[-1]) == pytest.approx(0.10, rel=1e-6)


def test_allocation_runs_inverse_fx_fallback(monkeypatch):
    cny_asset = {"instrumentId": "cn:000001", "displaySymbol": "000001", "currency": "CNY"}
    usdcny = {"instrumentId": "fx:USDCNY", "displaySymbol": "USDCNY=X", "symbol": "USDCNY=X", "currency": "CNY"}

    async def fake_resolve(_ctx, text):
        if text == "CNYUSD=X":
            raise ContractError("not_found", "CNYUSD=X not found")
        if text == "USDCNY=X":
            return usdcny
        raise AssertionError(f"Unexpected resolve {text}")

    async def fake_prepare(data):
        return {
            "info": {
                "instruments": [
                    {"instrumentId": item["instrument"]["instrumentId"], "column": item["instrument"]["displaySymbol"]}
                    for item in data["symbols"]
                ]
            }
        }

    monkeypatch.setattr(allocation_runs, "resolve_text", fake_resolve)
    ready, extras = asyncio.run(allocation_runs.with_pool_market(
        None,
        {"symbols": [{"instrument": cny_asset}]},
        {"currency": "USD"},
        [{"instrumentId": "cn:000001", "ticker": "000001", "currency": "CNY"}],
        fake_prepare,
    ))
    assert ready is not None
    assert extras["fxColumns"]["000001"] == {"column": "USDCNY=X", "invert": True}
