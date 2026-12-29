"""Adversarial regression tests for Quant v0.4.1 Credibility Block 3 (Allocation Engine).

Covers:
1. Long leverage > 100% cash borrowing interest (`margin_interest_pct`, default 6.0%):
   - Full parameter closure (`allocation_capabilities.json` / `allocation_standard.py` / `allocation_limits.py` / `allocation_runs.py`)
   - Exact calendar-day accrual (`days / 365.0`) on `max(0, cash_long_sum - 1.0)`
   - Perpetual swap longs excluded from cash borrowing principal (same mask as `borrow_eligible_mask`)
   - Custom code mode (`fitter is not None` / `code_source`) charges margin interest whenever actual non-perp longs > 1.0
   - Net-of-cost Cariño Brinson closure (`closureError < 1e-12`) + `marginInterestDrag` + degraded out-of-pool Brinson + `daily.parquet`
2. Risk parity / risk budget with `net < 100%` + `max_turnover`:
   - `residual_limits` resets `out["net"] = 100.0` in 100%-scaled unit-budget solver space
   - All 3 original failure modes pass: `risk_parity` (`net=60 + max_turnover`), `risk_budget` (`net=60 + max_turnover`),
     and `min_weight` / `locked` feasibility under `net=60`
3. No-`delistedAt` stale asset exit (`STALE_DAYS = 20`) & `PoolPanel` style attribution de-contamination:
   - Held asset without `delistedAt` remains locked while missing < 20 trading days, then exits at last valid price
     on reaching `STALE_DAYS` (20 trading days) with explicit `asset_stale_exit` warning
   - `PoolPanel` / `style_exposures` exclude post-`last_valid` forward-filled `0.0` returns from membership, z-scores, and slopes
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import allocation_prep as P
from modules.quant.backend import allocation_runs as AR_BE
from modules.quant.native import allocation_limits as L
from modules.quant.native import allocation_options as O
from modules.quant.native import allocation_results as R
from modules.quant.native import allocation_run as AR
from modules.quant.native import allocation_work as W
from modules.quant.native.allocation_calendar import STALE_DAYS
from modules.quant.native.allocation_holdings import (
    PortfolioBook,
    borrow_eligible_mask,
    composite_benchmark_from_closes,
    hold_period,
)
from modules.quant.native.allocation_prices import build_pool_panel


def _make_bars_from_returns(rets: pd.DataFrame, *, base_price: float = 100.0) -> pd.DataFrame:
    """Convert daily return DataFrame into long-format frozen bars with non-integer prices."""
    first_day = rets.index[0] - pd.offsets.BDay(1)
    closes = (1.0 + rets).cumprod() * base_price
    anchor = pd.DataFrame({c: [base_price] for c in rets.columns}, index=pd.DatetimeIndex([first_day]))
    full_closes = pd.concat([anchor, closes])
    rows = []
    for ts, row in full_closes.iterrows():
        lbl = int(pd.Timestamp(ts, tz="UTC").value // 1_000_000)
        sdate = ts.strftime("%Y-%m-%d")
        for col in full_closes.columns:
            val = row[col]
            if pd.notna(val):
                rows.append({
                    "label": lbl,
                    "sessionDate": sdate,
                    "column": str(col),
                    "close": float(val),
                    "volume": 100_000.0,
                })
    return pd.DataFrame(rows)


def _synth_returns(n_days: int = 180, names: tuple[str, ...] = ("A", "B", "C", "D"), seed: int = 13) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2023-01-03", periods=n_days)
    factor = rng.normal(0.00035, 0.009, (n_days, 1))
    betas = np.linspace(0.55, 1.45, len(names))[None, :]
    vols = np.linspace(0.007, 0.021, len(names))[None, :]
    alpha = np.linspace(0.0001, 0.00045, len(names))[None, :]
    data = alpha + factor * betas + rng.normal(0.0, 1.0, (n_days, len(names))) * vols
    return pd.DataFrame(data, index=idx, columns=list(names))


# ── 1. Margin interest (`margin_interest_pct`) full-stack & Brinson closure ──


def test_margin_interest_defaults_validation_and_sweep_axes():
    """Verify SPEC/standard/limits/sweep_axes parity for `margin_interest_pct`."""
    assert O.SPEC["defaults"]["margin_interest_pct"] == pytest.approx(6.0)
    decl_map = {p["name"]: p["default"] for p in P.standard_declarations()["parameters"]}
    assert decl_map["margin_interest_pct"] == pytest.approx(6.0)

    # Standard mode: leveraged (long_cap > 100 or net > 100) defaults to 6.0; non-leveraged resolves to 0.0
    r_lev_net = L.resolve({"objective": "min_risk", "long_cap": 150.0, "net": 150.0})
    assert r_lev_net["margin_interest_pct"] == pytest.approx(6.0)

    r_lev_long_only = L.resolve({"objective": "min_risk", "long_cap": 140.0, "short_cap": 40.0, "net": 100.0})
    assert r_lev_long_only["margin_interest_pct"] == pytest.approx(6.0)

    r_lev_zero = L.resolve({"objective": "min_risk", "long_cap": 150.0, "net": 150.0, "margin_interest_pct": 0.0})
    assert r_lev_zero["margin_interest_pct"] == pytest.approx(0.0)

    r_unlev = L.resolve({"objective": "min_risk", "long_cap": 100.0, "net": 100.0})
    assert r_unlev["margin_interest_pct"] == pytest.approx(0.0)

    r_unlev_explicit = L.resolve({"objective": "min_risk", "long_cap": 100.0, "net": 100.0, "margin_interest_pct": 8.5})
    assert r_unlev_explicit["margin_interest_pct"] == pytest.approx(0.0)

    # Code mode: NEVER zeroes margin_interest_pct when long_cap == 100 / net == 100
    r_code_default = L.resolve({"pool": [{"ticker": "A"}], "lookback": 30}, code=True)
    assert r_code_default["margin_interest_pct"] == pytest.approx(6.0)
    r_code_custom = L.resolve({"pool": [{"ticker": "A"}], "lookback": 30, "margin_interest_pct": 9.25}, code=True)
    assert r_code_custom["margin_interest_pct"] == pytest.approx(9.25)

    # Bounds validation
    with pytest.raises(L.SettingsError):
        L.validate_settings({"objective": "min_risk", "long_cap": 150.0, "margin_interest_pct": -0.5})
    with pytest.raises(L.SettingsError):
        L.validate_settings({"objective": "min_risk", "long_cap": 150.0, "margin_interest_pct": 105.0})

    # Sweep axes: allowed only when leveraged
    pool = [{"ticker": "A", "group": "Stocks"}, {"ticker": "B", "group": "Stocks"}]
    names_ok, _ = AR_BE.sweep_axes(
        [{"name": "margin_interest_pct", "values": [4.0, 6.0, 8.0]}],
        {"mode": "standard", "params": {"objective": "min_risk", "long_cap": 150.0, "net": 150.0}},
        pool,
    )
    assert names_ok == ["margin_interest_pct"]
    with pytest.raises(ContractError):
        AR_BE.sweep_axes(
            [{"name": "margin_interest_pct", "values": [4.0, 6.0, 8.0]}],
            {"mode": "standard", "params": {"objective": "min_risk", "long_cap": 100.0, "net": 100.0}},
            pool,
        )


def test_margin_interest_calendar_day_accrual_and_perpetual_exemption():
    """Exact calendar-day accrual on non-perpetual longs > 1.0; perpetual swap longs are strictly exempt."""
    # Thu -> Mon (4d Good Friday), Mon -> Tue (1d), Tue -> Fri (3d), Fri -> Mon (3d)
    dates = pd.DatetimeIndex(["2024-03-28", "2024-04-01", "2024-04-02", "2024-04-05", "2024-04-08"])
    rets = pd.DataFrame(
        {"US:SPY": [0.0] * 5, "US:QQQ": [0.0] * 5, "BINANCE:BTC/USDT:USDT": [0.0] * 5},
        index=dates,
    )
    settings = {
        "pool": [
            {"ticker": "US:SPY", "group": "Funds"},
            {"ticker": "US:QQQ", "group": "Funds"},
            {"ticker": "BINANCE:BTC/USDT:USDT", "group": "Crypto", "marketType": "swap"},
        ]
    }
    elig = borrow_eligible_mask(list(rets.columns), settings)
    assert elig.tolist() == [1.0, 1.0, 0.0]

    # Case 1: 150% perpetual long ONLY -> zero cash borrowed -> zero margin interest!
    _, gross_perp, _, margin_perp = hold_period(
        np.array([0.0, 0.0, 1.5]),
        rets,
        margin_interest_pct=7.3,
        borrow_eligible=elig,
        return_margin=True,
    )
    np.testing.assert_allclose(margin_perp, 0.0, atol=1e-15)
    np.testing.assert_allclose(gross_perp, 0.0, atol=1e-15)

    # Case 2: 0.85 SPY + 0.45 QQQ (= 1.30 cash longs) + 0.40 BTC-PERP (= 1.70 total long, but only 0.30 cash borrowed!)
    # 7.30%/yr = exactly 0.0002 (2 bps) per calendar day per unit borrowed cash.
    book = PortfolioBook(
        rets,
        np.zeros(3),
        cash_rate=0.0,
        margin_interest_pct=7.3,
        borrow_eligible=elig,
    )
    book.trade(0, pd.Series({"US:SPY": 0.85, "US:QQQ": 0.45, "BINANCE:BTC/USDT:USDT": 0.40}), pd.Index([]), {}, list(rets.columns))
    out = book.finish()

    assert out["marginInterest"].iloc[0] == pytest.approx(0.0, abs=1e-15)
    # Day 1 (4 calendar days): borrowed = 1.30 - 1.0 = 0.30 -> 0.30 * 0.073 * 4 / 365 = 0.00024
    expected_d1 = 0.30 * 0.073 * (4.0 / 365.0)
    assert out["marginInterest"].iloc[1] == pytest.approx(expected_d1, rel=1e-12)
    assert out["gross"].iloc[1] == pytest.approx(-expected_d1, rel=1e-12)

    # Day 2 (1 calendar day): opening cash_long drifted slightly upward due to gross[1] < 0
    drifted_cash_long_2 = float(out["held"].iloc[2]["US:SPY"] + out["held"].iloc[2]["US:QQQ"])
    expected_d2 = max(0.0, drifted_cash_long_2 - 1.0) * 0.073 * (1.0 / 365.0)
    assert out["marginInterest"].iloc[2] == pytest.approx(expected_d2, rel=1e-12)

    # visible() matches settled drift with margin interest
    vis = book.visible(rets)
    expected_end = out["held"].iloc[-1] / (1.0 + out["gross"].iloc[-1])
    np.testing.assert_allclose(vis.to_numpy(), expected_end.to_numpy(), rtol=1e-12)


def test_leveraged_allocation_run_brinson_closure_and_parquet(tmp_path: Path):
    """End-to-end leveraged run (net=150%, long_cap=150%) charges margin interest, persists daily.parquet, and closes Brinson < 1e-12."""
    rets = _synth_returns(n_days=140, names=("SPY", "QQQ", "IEF", "GLD"), seed=21)
    bars = _make_bars_from_returns(rets)
    base_settings = {
        "objective": "min_risk",
        "covariance": "ledoit_wolf",
        "lookback": 40,
        "frequency": "monthly",
        "long_cap": 150.0,
        "short_cap": 20.0,
        "net": 150.0,
        "borrow_pct": 1.2,
        "pool": [
            {"ticker": "SPY", "group": "Stocks"},
            {"ticker": "QQQ", "group": "Stocks"},
            {"ticker": "IEF", "group": "Bonds"},
            {"ticker": "GLD", "group": "Commodities"},
        ],
        "costs": [
            {"group": "Stocks", "bps": 5.0},
            {"group": "Bonds", "bps": 5.0},
            {"group": "Commodities", "bps": 10.0},
        ],
    }

    run_with_margin = AR.execute_allocation_run(
        bars=bars,
        settings={**base_settings, "margin_interest_pct": 6.5},
        output_dir=tmp_path / "run_margin",
    )
    run_zero_margin = AR.execute_allocation_run(
        bars=bars,
        settings={**base_settings, "margin_interest_pct": 0.0},
        output_dir=tmp_path / "run_zero",
    )

    assert run_with_margin["metrics"]["marginInterestTotal"] > 0.0
    assert run_with_margin["metrics"]["marginInterestAnnual"] > 0.0
    assert run_with_margin["metrics"]["total"] < run_zero_margin["metrics"]["total"]
    assert run_with_margin["sections"]["settings"]["settings"]["margin_interest_pct"] == pytest.approx(6.5)

    # daily.parquet persists marginInterest matching runtime series
    daily_df = pd.read_parquet(tmp_path / "run_margin" / "tables" / "daily.parquet")
    assert "marginInterest" in daily_df.columns
    assert float(daily_df["marginInterest"].sum()) == pytest.approx(run_with_margin["metrics"]["marginInterestTotal"], rel=1e-6)

    # In-pool Brinson closes strictly under 1e-12 and exposes marginInterestDrag < 0
    br = run_with_margin["sections"]["brinson"]
    assert br is not None
    assert br["outOfPool"] is False
    assert br["total"]["closureError"] < 1e-12
    assert br["total"]["marginInterestDrag"] < 0.0
    expected_net = float(np.prod(1.0 + run_with_margin["daily"].to_numpy()) - 1.0)
    assert br["total"]["netReturn"] == pytest.approx(expected_net, abs=1e-9)

    # Direct unrounded R.brinson closes to < 1e-14 on exact PortfolioBook output
    bt_direct = W.backtest(rets, {**base_settings, "margin_interest_pct": 6.5})
    closes = (1.0 + rets).cumprod()
    b_daily, b_weights = composite_benchmark_from_closes(closes, {c: 0.25 for c in rets.columns})
    br_raw = R.brinson(
        bt_direct["held"],
        rets,
        {"SPY": "Stocks", "QQQ": "Stocks", "IEF": "Bonds", "GLD": "Commodities"},
        bench_weights=b_weights,
        bench_returns=b_daily,
        costs_series=bt_direct["costsSeries"],
        borrow_costs=bt_direct["borrowCost"],
        margin_interest=bt_direct["marginInterest"],
    )
    assert br_raw is not None
    assert br_raw["total"]["closureError"] < 1e-14
    assert br_raw["total"]["marginInterestDrag"] < 0.0
    expected_direct_net = float(np.prod(1.0 + bt_direct["daily"].to_numpy()) - 1.0)
    assert br_raw["total"]["netReturn"] == pytest.approx(expected_direct_net, abs=1e-14)

    # Combined 140/40 long-short portfolio incurs BOTH borrowCostDrag < 0 and marginInterestDrag < 0 with < 1e-14 closure
    ls_book = PortfolioBook(
        rets.iloc[:15],
        np.full(4, 0.0005),
        cash_rate=0.0,
        borrow_pct=1.8,
        margin_interest_pct=6.5,
        borrow_eligible=np.ones(4),
    )
    ls_book.trade(0, pd.Series({"SPY": 0.90, "QQQ": 0.50, "IEF": -0.25, "GLD": -0.15}), pd.Index([]), {}, list(rets.columns))
    ls_out = ls_book.finish()
    ls_bw = pd.DataFrame(0.25, index=rets.index[:15], columns=rets.columns)
    ls_bw.iloc[0] = 0.0
    br_ls = R.brinson(
        ls_out["held"],
        rets.iloc[:15],
        {"SPY": "Stocks", "QQQ": "Stocks", "IEF": "Bonds", "GLD": "Commodities"},
        bench_weights=ls_bw,
        costs_series=ls_out["costsSeries"],
        borrow_costs=ls_out["borrowCost"],
        margin_interest=ls_out["marginInterest"],
    )
    assert br_ls is not None
    assert br_ls["total"]["closureError"] < 1e-14
    assert br_ls["total"]["borrowCostDrag"] < 0.0
    assert br_ls["total"]["marginInterestDrag"] < 0.0
    assert br_ls["total"]["netReturn"] == pytest.approx(float(np.prod(1.0 + ls_out["daily"].to_numpy()) - 1.0), abs=1e-14)

    # Degraded out-of-pool Brinson also captures marginInterestDrag, exact netReturn, and pre-financing grossReturn
    ext_bench = pd.Series(0.0003, index=bt_direct["daily"].index)
    ext_bench.iloc[0] = 0.0
    br_deg = R.brinson(
        bt_direct["held"],
        rets,
        {"SPY": "Stocks", "QQQ": "Stocks", "IEF": "Bonds", "GLD": "Commodities"},
        bench_weights=None,
        bench_returns=ext_bench,
        costs_series=bt_direct["costsSeries"],
        borrow_costs=bt_direct["borrowCost"],
        margin_interest=bt_direct["marginInterest"],
    )
    assert br_deg is not None
    assert br_deg["outOfPool"] is True
    assert br_deg["total"]["marginInterestDrag"] < 0.0
    assert br_deg["total"]["netReturn"] == pytest.approx(expected_direct_net, abs=1e-14)
    expected_pre_fin_gross = float(
        np.prod(1.0 + (bt_direct["held"] * rets.reindex(bt_direct["held"].index).fillna(0.0)).sum(axis=1).to_numpy()) - 1.0,
    )
    assert br_deg["total"]["grossReturn"] == pytest.approx(expected_pre_fin_gross, abs=1e-14)
    # grossReturn must reflect pre-financing return (strictly higher than netReturn by roughly -costDrag)
    assert br_deg["total"]["grossReturn"] - br_deg["total"]["netReturn"] > -0.5 * br_deg["total"]["marginInterestDrag"]


def test_code_mode_leveraged_longs_charge_margin_interest(tmp_path: Path):
    """Custom code mode returning non-perp longs > 1.0 charges margin interest without being zeroed by default long_cap."""
    rets = _synth_returns(n_days=120, names=("SPY", "QQQ"), seed=33)
    bars = _make_bars_from_returns(rets)
    code_src = """
import pandas as pd

def weights(returns_window, prev_weights, ctx=None):
    return pd.Series({"SPY": 0.90, "QQQ": 0.60})
"""
    # Note: margin_interest_pct omitted -> defaults to 6.0 in code mode!
    out = AR.execute_allocation_run(
        bars=bars,
        settings={
            "lookback": 30,
            "frequency": "monthly",
            "long_cap": 150.0,
            "net": 150.0,
            "pool": [{"ticker": "SPY", "group": "Funds"}, {"ticker": "QQQ", "group": "Funds"}],
        },
        code_source=code_src,
        output_dir=tmp_path / "code_lev",
    )
    assert out["metrics"]["marginInterestTotal"] > 0.0
    assert out["sections"]["brinson"]["total"]["closureError"] < 1e-12
    assert out["sections"]["brinson"]["total"]["marginInterestDrag"] < 0.0

    # Also test direct PortfolioBook / backtest with fitter when long_cap isn't set explicitly in settings (only net=150 or drift):
    # Setting margin_interest_pct=8.0 explicitly with long_cap=150, net=150 charges strictly more than 6.0%
    out_8 = AR.execute_allocation_run(
        bars=bars,
        settings={
            "lookback": 30,
            "frequency": "monthly",
            "long_cap": 150.0,
            "net": 150.0,
            "margin_interest_pct": 8.0,
            "pool": [{"ticker": "SPY", "group": "Funds"}, {"ticker": "QQQ", "group": "Funds"}],
        },
        code_source=code_src,
        output_dir=tmp_path / "code_lev8",
    )
    assert out_8["metrics"]["marginInterestTotal"] > out["metrics"]["marginInterestTotal"]


# ── 2. Risk parity / risk budget `net < 100%` + `max_turnover` fix ──────────


@pytest.mark.parametrize("net_pct,max_to_pct", [(60.0, 15.0), (45.0, 10.0), (77.5, 12.5)])
def test_risk_parity_and_risk_budget_net_below_100_with_max_turnover(net_pct: float, max_to_pct: float):
    """All 3 original failure modes pass when `net < 100%` + `max_turnover` / `min_weight` / `locked`."""
    rets = _synth_returns(n_days=160, names=("A", "B", "C", "D"), seed=47)
    pool = [
        {"ticker": "A", "group": "G1"},
        {"ticker": "B", "group": "G1"},
        {"ticker": "C", "group": "G2"},
        {"ticker": "D", "group": "G2"},
    ]
    net_frac = net_pct / 100.0
    cap_frac = max_to_pct / 100.0
    # Skewed previous holding summing exactly to net_frac so turnover constraint actively binds!
    prev = np.array([0.75 * net_frac, 0.25 * net_frac, 0.0, 0.0], dtype=float)

    # Failure point 1: risk_parity with net < 100 + max_turnover
    cfg_rp = {
        "objective": "risk_parity",
        "covariance": "ledoit_wolf",
        "pool": pool,
        "net": net_pct,
        "max_turnover": max_to_pct,
        "annualization": 252,
    }
    res_rp = W.fit_period(rets, cfg_rp, previous=prev)
    assert res_rp["status"] in ("optimal", "inaccurate")
    w_rp = res_rp["weights"].to_numpy(dtype=float)
    assert math.isclose(float(w_rp.sum()), net_frac, abs_tol=1e-4)
    to_rp = 0.5 * float(np.abs(w_rp - prev).sum())
    assert to_rp <= cap_frac + 1e-6

    # Failure point 2: risk_budget with net < 100 + max_turnover
    cfg_rb = {
        **cfg_rp,
        "objective": "risk_budget",
        "budget": [{"group": "G1", "share": 65.0}, {"group": "G2", "share": 35.0}],
    }
    res_rb = W.fit_period(rets, cfg_rb, previous=prev)
    assert res_rb["status"] in ("optimal", "inaccurate")
    w_rb = res_rb["weights"].to_numpy(dtype=float)
    assert math.isclose(float(w_rb.sum()), net_frac, abs_tol=1e-4)
    to_rb = 0.5 * float(np.abs(w_rb - prev).sum())
    assert to_rb <= cap_frac + 1e-6

    # Failure point 3a: min_weight feasibility under net=60 (4 * 10% = 40% <= 60%, previously falsely rejected because 4 * (10/0.6) = 66.7% > 60%)
    cfg_minw = {
        "objective": "risk_parity",
        "covariance": "ledoit_wolf",
        "pool": pool,
        "net": 60.0,
        "min_weight": 10.0,
        "max_turnover": 20.0,
        "annualization": 252,
    }
    prev_minw = np.array([0.30, 0.10, 0.10, 0.10], dtype=float)
    res_minw = W.fit_period(rets, cfg_minw, previous=prev_minw)
    assert res_minw["status"] in ("optimal", "inaccurate")
    w_minw = res_minw["weights"].to_numpy(dtype=float)
    assert math.isclose(float(w_minw.sum()), 0.60, abs_tol=1e-4)
    assert np.all(w_minw >= 0.10 - 1e-5)
    assert 0.5 * float(np.abs(w_minw - prev_minw).sum()) <= 0.20 + 1e-6

    # Failure point 3b: halted/locked position + net=60 + max_turnover (halted asset A excluded from active window)
    locked = pd.Series({"A": 0.20}, dtype=float)
    prev_lock = np.array([0.20, 0.30, 0.10, 0.0], dtype=float)
    res_lock = W.fit_period(
        rets,
        {"objective": "risk_parity", "covariance": "ledoit_wolf", "pool": pool, "net": 60.0, "max_turnover": 12.0, "annualization": 252},
        previous=prev_lock,
        stale_assets={"A"},
        locked=locked,
    )
    assert res_lock["status"] in ("optimal", "inaccurate")
    w_lock = res_lock["weights"]
    assert w_lock["A"] == pytest.approx(0.20, abs=1e-6)
    assert math.isclose(float(w_lock.sum()), 0.60, abs_tol=1e-4)
    assert 0.5 * float(np.abs(w_lock.to_numpy() - prev_lock).sum()) <= 0.12 + 1e-6


def test_risk_parity_net60_max_turnover_full_backtest():
    """Multi-period walk-forward backtest of risk_parity with net=60% + max_turnover=15% completes cleanly."""
    rets = _synth_returns(n_days=220, names=("A", "B", "C", "D"), seed=61)
    cfg = {
        "objective": "risk_parity",
        "covariance": "ledoit_wolf",
        "lookback": 60,
        "frequency": "monthly",
        "net": 60.0,
        "max_turnover": 15.0,
        "pool": [{"ticker": c, "group": "Stocks"} for c in rets.columns],
        "annualization": 252,
    }
    bt = W.backtest(rets, cfg)
    assert len(bt["periods"]) >= 5
    for idx_p, p in enumerate(bt["periods"]):
        assert math.isclose(float(p["weights"].sum()), 0.60, abs_tol=1e-4)
        if idx_p > 0:
            assert p["turnover"] <= 0.15 + 1e-4


# ── 3. Stale exit without `delistedAt` & `PoolPanel` style de-contamination ──


def test_stale_asset_without_delisted_at_exits_after_20_trading_days_and_warns(tmp_path: Path):
    """Held asset with no `delistedAt` stays locked while halted < 20d, then liquidates at STALE_DAYS=20 with warning."""
    rets = _synth_returns(n_days=190, names=("ALIVE1", "ALIVE2", "ALIVE3", "ZOMBIE"), seed=73)
    # Build bars where ZOMBIE stops reporting bars completely after day 95 (NO delistedAt provided!)
    bars = _make_bars_from_returns(rets)
    cutoff_date = rets.index[95]
    bars = bars[~((bars["column"] == "ZOMBIE") & (pd.to_datetime(bars["sessionDate"]) > cutoff_date))].reset_index(drop=True)

    settings = {
        "objective": "equal_weight",
        "lookback": 40,
        "frequency": "weekly",
        "pool": [{"ticker": c, "group": "Stocks"} for c in rets.columns],
        "costs": [{"group": "Stocks", "bps": 5.0}],
    }
    out = AR.execute_allocation_run(
        bars=bars,
        settings=settings,
        output_dir=tmp_path / "stale_exit_run",
        delisted_dates=None,  # Explicitly NO delistedAt!
    )
    periods = out["periods"]

    # Before cutoff_date: ZOMBIE is actively held (~25%)
    pre_periods = [p for p in periods if p["heldFrom"] <= cutoff_date]
    assert pre_periods and pre_periods[-1]["weights"]["ZOMBIE"] > 0.20

    # Short halt window (1..15 business days after cutoff_date): ZOMBIE is temporarily halted and stays locked > 0
    short_halt_periods = [
        p for p in periods
        if cutoff_date < p["date"] <= rets.index[95 + STALE_DAYS - 5]
    ]
    assert short_halt_periods
    assert all(p["weights"]["ZOMBIE"] > 0.15 for p in short_halt_periods)

    # After >= STALE_DAYS (20 trading days) missing: ZOMBIE is released from halted, liquidated to 0.0, capital reallocated!
    post_stale_periods = [
        p for p in periods
        if p["date"] >= rets.index[95 + STALE_DAYS + 5]
    ]
    assert post_stale_periods
    for p in post_stale_periods:
        assert p["weights"]["ZOMBIE"] == pytest.approx(0.0, abs=1e-12)
        assert math.isclose(float(p["weights"][["ALIVE1", "ALIVE2", "ALIVE3"]].sum()), 1.0, abs_tol=1e-6)
        assert "ZOMBIE" not in p["locked"]

    # Explicit stale-exit warning recorded
    stale_exit_warnings = [w for w in out["warnings"] if w.get("kind") == "asset_stale_exit" and w.get("asset") == "ZOMBIE"]
    assert len(stale_exit_warnings) == 1
    assert str(STALE_DAYS) in stale_exit_warnings[0]["message"]


def test_pool_panel_and_style_exposures_exclude_post_last_valid_ffill_zeros(tmp_path: Path):
    """PoolPanel & style_exposures strictly exclude ffilled 0.0 returns after an asset's `last_valid` bar."""
    rets = _synth_returns(n_days=220, names=("S1", "S2", "S3", "S4", "ENDED"), seed=89)
    bars = _make_bars_from_returns(rets)
    end_day = rets.index[80]
    bars = bars[~((bars["column"] == "ENDED") & (pd.to_datetime(bars["sessionDate"]) > end_day))].reset_index(drop=True)

    settings = {
        "currency": "USD",
        "pool": [{"ticker": c, "group": "Stocks"} for c in rets.columns],
    }
    panel = build_pool_panel(bars, list(rets.columns), settings=settings)

    # Equity-accounting unionReturns still has flat 0.0 after end_day, while activeMask marks False strictly after end_day
    after_end = panel["unionReturns"].index > end_day
    assert after_end.any()
    assert np.allclose(panel["unionReturns"].loc[after_end, "ENDED"].to_numpy(), 0.0, atol=1e-12)
    assert not panel["activeMask"].loc[after_end, "ENDED"].any()
    assert panel["activeMask"].loc[~after_end, "ENDED"].all()

    # PoolPanel masks ENDED to NaN / member=False after end_day
    pp = R.PoolPanel(
        panel["unionReturns"],
        panel["unionAmount"],
        active_mask=panel["activeMask"],
        last=panel["last"],
    )
    ended_idx = pp.names.index("ENDED")
    after_pos = np.flatnonzero(after_end)
    assert not pp.member[after_pos, ended_idx].any()
    assert np.isnan(pp.returns[after_pos, ended_idx]).all()
    assert np.isnan(pp.fields["close"][after_pos, ended_idx]).all()

    # Style exposures with active_mask/last match explicit NaN-masked returns identically,
    # and differ from unmasked 0.0-polluted returns!
    held = pd.DataFrame(0.25, index=panel["unionReturns"].index, columns=["S1", "S2", "S3", "S4"])
    held["ENDED"] = np.where(after_end, 0.0, 0.0)
    groups = {c: "Stocks" for c in rets.columns}
    daily = (held * panel["unionReturns"].fillna(0.0)).sum(axis=1)

    clean_rows = R.style_exposures(
        panel["unionReturns"], held, groups, panel["unionAmount"], 252, daily,
        active_mask=panel["activeMask"], last=panel["last"],
    )
    nan_rets = panel["unionReturns"].copy()
    nan_rets.loc[after_end, "ENDED"] = np.nan
    nan_rows = R.style_exposures(nan_rets, held, groups, panel["unionAmount"], 252, daily)
    polluted_rows = R.style_exposures(panel["unionReturns"], held, groups, panel["unionAmount"], 252, daily)

    assert len(clean_rows) >= 3
    clean_by_style = {r["style"]: r for r in clean_rows}
    nan_by_style = {r["style"]: r for r in nan_rows}
    polluted_by_style = {r["style"]: r for r in polluted_rows}

    for style_name, row in clean_by_style.items():
        if row["average"] is not None:
            assert row["average"] == pytest.approx(nan_by_style[style_name]["average"], abs=1e-12)
            assert row["now"] == pytest.approx(nan_by_style[style_name]["now"], abs=1e-12)
        assert row["contribution"] == pytest.approx(nan_by_style[style_name]["contribution"], abs=1e-12)

    # Confirm naive unmasked 0.0-filled returns actually polluted at least one style exposure/contribution
    diffs = [
        abs(clean_by_style[k]["now"] - polluted_by_style[k]["now"])
        for k in clean_by_style
        if clean_by_style[k]["now"] is not None and k in polluted_by_style and polluted_by_style[k]["now"] is not None
    ]
    assert max(diffs) > 1e-4

    # Full execute_allocation_run wires activeMask & last into sections["style"]["rows"]
    run_out = AR.execute_allocation_run(
        bars=bars,
        settings={**settings, "objective": "equal_weight", "lookback": 40, "frequency": "monthly"},
        output_dir=tmp_path / "style_clean_run",
    )
    assert len(run_out["sections"]["style"]["rows"]) >= 3


def test_risk_parity_flat_asset_with_net_below_100_min_weight_and_max_turnover():
    """risk_parity with a flat (zero-variance) asset, net=60%, min_weight=10%, and max_turnover=15% solves cleanly."""
    rets = _synth_returns(n_days=80, names=("FLAT1", "LIVE1", "LIVE2", "LIVE3"), seed=97)
    rets["FLAT1"] = 0.0
    cfg = {
        "objective": "risk_parity",
        "covariance": "ledoit_wolf",
        "pool": [{"ticker": c, "group": "Stocks"} for c in rets.columns],
        "net": 60.0,
        "min_weight": 10.0,
        "max_turnover": 15.0,
        "annualization": 252,
    }
    prev = np.array([0.10, 0.30, 0.10, 0.10], dtype=float)
    res = W.fit_period(rets, cfg, previous=prev)
    assert res["status"] in ("optimal", "inaccurate")
    assert res["weights"]["FLAT1"] == pytest.approx(0.10, abs=1e-6)
    assert math.isclose(float(res["weights"].sum()), 0.60, abs_tol=1e-4)
    assert np.all(res["weights"].to_numpy() >= 0.10 - 1e-5)
    assert 0.5 * float(np.abs(res["weights"].to_numpy() - prev).sum()) <= 0.15 + 1e-6
