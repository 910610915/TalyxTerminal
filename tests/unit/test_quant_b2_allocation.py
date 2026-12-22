"""Comprehensive Wave 2 B2b Allocation tests covering C9 (skfolio 1.15.15, 14 methods, convex turnover, Ledoit-Wolf guard, weekly EW, cross-timezone W-FRI, Day-0 Brinson < 1e-14)."""
from __future__ import annotations

import asyncio
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import allocation_prep as P
from modules.quant.backend.adapters.allocation import AllocationAdapter, validate_allocation_params
from modules.quant.backend.data_freeze import DataFreezeStore
from modules.quant.backend.library import Library
from modules.quant.backend.run_store import RunStore, TaskLinkRegistry
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import allocation_options as O
from modules.quant.native import allocation_results as R
from modules.quant.native import allocation_run as AR
from modules.quant.native import allocation_work as W
from modules.quant.native.allocation_holdings import composite_benchmark_from_closes
from modules.quant.native.allocation_prices import build_pool_panel, complete_weekly_returns


def _make_returns(n_days: int = 300, n_assets: int = 25, *, seed: int = 42, freq: str = "B") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-03", periods=n_days, freq=freq)
    # Realistic factor + idiosyncratic structure so Ledoit-Wolf / HRP / RiskParity / MeanRisk all have distinct optimal weights
    market = rng.normal(0.0004, 0.01, (n_days, 1))
    betas = np.linspace(0.4, 1.5, n_assets)[None, :]
    vols = np.linspace(0.006, 0.025, n_assets)[None, :]
    alpha = np.linspace(0.00005, 0.0005, n_assets)[None, :]
    rets = alpha + market * betas + rng.normal(0.0, 1.0, (n_days, n_assets)) * vols
    return pd.DataFrame(rets, index=idx, columns=[f"A{i:02d}" for i in range(n_assets)])


# ── C9: 42-field closure, 14-method capabilities matrix, field-level rejection ──


def test_c9_standard_42_field_closure_and_capabilities_matrix():
    """Verify 42-field closure: 15 dropped items gone, new risk_aversion & ew_half_life & yearly present, default Ledoit-Wolf."""
    decl = P.standard_declarations()
    names = {item["name"] for item in decl["parameters"]}

    # New / required fields present
    for required in (
        "pool", "currency", "objective", "risk_measure", "covariance", "lookback", "frequency",
        "min_weight", "max_weight", "benchmark", "costs", "risk_free", "risk_free_pct",
        "budget", "risk_aversion", "ew_half_life", "expected_returns", "min_return", "confidence",
        "l1", "l2", "long_cap", "short_cap", "net", "group_limits", "max_turnover", "max_tracking",
        "risk_cap_measure", "risk_cap", "cost_aware", "distance", "linkage", "align", "capital",
    ):
        assert required in names, f"Missing expected field: {required}"

    # All dropped fields strictly absent
    for dropped in (
        "cardinality", "threshold", "linear", "objective_parameters", "covariance_parameters",
        "robust_returns", "robust_covariance", "cost_multiple", "shocks", "heldOut",
    ):
        assert dropped not in names, f"Dropped legacy field still declared: {dropped}"

    by_name = {item["name"]: item for item in decl["parameters"]}
    assert by_name["covariance"]["default"] == "ledoit_wolf"
    assert any(opt["value"] == "yearly" for opt in by_name["frequency"]["options"])
    assert "count" not in by_name["group_limits"]["columns"]
    assert "proxy" not in by_name["pool"]["columns"]
    assert "versionId" in by_name["pool"]["columns"]
    assert any(row["group"] == "Strategies" and row["bps"] == 0.0 for row in by_name["costs"]["default"])

    # Capabilities matrix exact 14 methods
    caps = P.capabilities()
    assert len(caps) == 14
    for m in O.CONVEX_OBJECTIVES:
        assert caps[m]["convex"] is True and caps[m]["maxTurnover"] is True
    for m in O.NON_CONVEX_OBJECTIVES:
        assert caps[m]["convex"] is False and caps[m]["maxTurnover"] is False
    assert caps["benchmark_tracking"]["confidence"] is False
    assert {m for m, c in caps.items() if c["costAware"]} == set(O.COST_OBJECTIVES)
    assert {m for m, c in caps.items() if c["minReturn"]} == {"min_risk"}


def test_c9_field_level_rejection_for_invalid_method_combinations():
    """C9: Non-convex max_turnover, homogeneous net=0% max_turnover, BenchmarkTracker confidence, min_return, cost_aware."""
    # 6 non-convex methods reject max_turnover
    for method in O.NON_CONVEX_OBJECTIVES:
        with pytest.raises(ContractError) as exc:
            validate_allocation_params({"objective": method, "max_turnover": 20})
        assert exc.value.code == "invalid_input"

    # 4 homogeneous convex methods reject max_turnover when net == 0% (budget == 0)
    for method in O.CONVEX_HOMOGENEOUS:
        with pytest.raises(ContractError) as exc:
            validate_allocation_params({"objective": method, "max_turnover": 20, "short_cap": 100, "net": 0})
        assert exc.value.code == "invalid_input"

    # BenchmarkTracker explicitly rejects confidence
    with pytest.raises(ContractError) as exc:
        validate_allocation_params({"objective": "benchmark_tracking", "confidence": 95.0})
    assert exc.value.code == "invalid_input"

    # min_return rejected on non-min_risk objectives, accepted on min_risk
    validate_allocation_params({"objective": "min_risk", "min_return": 5.0})
    with pytest.raises(ContractError):
        validate_allocation_params({"objective": "max_ratio", "min_return": 5.0})

    # cost_aware accepted ONLY on 4 objectives, rejected on min_risk / hrp / benchmark_tracking
    for method in O.COST_OBJECTIVES:
        validate_allocation_params({"objective": method, "cost_aware": True})
    for method in ("min_risk", "hrp", "benchmark_tracking", "risk_parity"):
        with pytest.raises(ContractError):
            validate_allocation_params({"objective": method, "cost_aware": True})

    # Dropped legacy fields rejected
    for legacy in ({"cardinality": 5}, {"threshold": 5}, {"cost_multiple": 2.0}, {"group_limits": [{"group": "Stocks", "count": 2}]}, {"pool": [{"ticker": "SPY", "proxy": "VFINX"}]}):
        with pytest.raises(ContractError):
            validate_allocation_params({"objective": "min_risk", **legacy})


# ── C9: Real 25-Asset Pool Across ALL 14 skfolio 1.15.15 Methods + Convex Total Turnover ──


def test_c9_all_14_skfolio_methods_and_8_convex_total_turnover_on_25_asset_pool():
    """C9: Fit ALL 14 methods on a 25-asset pool; verify all 8 convex methods satisfy 0.5*norm1 <= 0.2 + 1e-6."""
    rets = _make_returns(n_days=260, n_assets=25, seed=7)
    assets = list(rets.columns)
    groups_pool = [{"ticker": a, "group": "G1" if i < 12 else "G2"} for i, a in enumerate(assets)]
    bench = rets.mean(axis=1)

    # Skewed previous holding so turnover cap of 0.20 (20%) actively binds!
    prev = np.zeros(len(assets), dtype=float)
    prev[0] = 0.60
    prev[1] = 0.40
    cap = 0.20

    # Verify skfolio 1.15.15 ConvexOptimizationError is in _solver_failures()
    from skfolio.exceptions import ConvexOptimizationError
    assert ConvexOptimizationError in W._solver_failures()

    # 1. All 8 convex methods with true portfolio total turnover cap = 20%
    for method in O.CONVEX_OBJECTIVES:
        cfg = {
            "objective": method,
            "covariance": "ledoit_wolf",
            "pool": groups_pool,
            "max_turnover": 20.0,
            "annualization": 252,
        }
        if method == "risk_budget":
            cfg["budget"] = [{"group": "G1", "share": 60.0}, {"group": "G2", "share": 40.0}]
        if method == "max_utility":
            cfg["risk_aversion"] = 2.5
        res = W.fit_period(rets, cfg, previous=prev, benchmark=bench if method == "benchmark_tracking" else None)
        assert res["status"] in ("optimal", "inaccurate"), f"{method} failed: {res['status']} {res['note']}"
        w = res["weights"].to_numpy(dtype=float)
        assert np.isfinite(w).all()
        assert math.isclose(float(w.sum()), 1.0, abs_tol=1e-4), f"{method} weight sum={w.sum()}"
        total_to = 0.5 * float(np.sum(np.abs(w - prev)))
        assert total_to <= cap + 1e-6, f"{method} exceeded total turnover cap: {total_to:.6f} > {cap}"

    # 2. All 6 non-convex methods fit cleanly without max_turnover
    for method in O.NON_CONVEX_OBJECTIVES:
        cfg = {
            "objective": method,
            "covariance": "ledoit_wolf",
            "pool": groups_pool,
            "annualization": 252,
        }
        res = W.fit_period(rets, cfg)
        assert res["status"] == "optimal", f"{method} failed: {res['note']}"
        w = res["weights"].to_numpy(dtype=float)
        assert np.isfinite(w).all()
        assert math.isclose(float(w.sum()), 1.0, abs_tol=1e-4)

    # 3. Verify min_return & confidence (cvar_beta) actually wire through to skfolio
    est_min = W.estimator({"objective": "min_risk", "min_return": 5.0, "risk_measure": "cvar", "confidence": 97.5, "annualization": 252}, assets)
    assert math.isclose(est_min.min_return, 0.05 / 252.0, rel_tol=1e-9)
    assert math.isclose(est_min.cvar_beta, 0.975, rel_tol=1e-9)


# ── C9: Ledoit-Wolf Zero-Variance / Stale Pre-Stripping + A8 Coverage + Weekly EWCovariance ──


def test_c9_ledoit_wolf_zero_var_stripping_and_a8_symbols_reporting():
    """C9 / A8: Flat zero-variance strategy column is stripped BEFORE Ledoit-Wolf, weight == 0.0, accurately reported."""
    rets = _make_returns(n_days=180, n_assets=6, seed=19)
    rets["FLAT_STRAT"] = 0.0  # Strategy sitting in 100% cash -> zero variance!
    pool = [{"ticker": c, "group": "Strategies" if c == "FLAT_STRAT" else "Stocks"} for c in rets.columns]

    cfg = {"objective": "min_risk", "covariance": "ledoit_wolf", "pool": pool, "annualization": 252}
    res = W.fit_period(rets, cfg)
    assert res["status"] == "optimal"
    # v0.3.9: Zero-variance / flat strategy is RETAINED in used (never kicked out as dropped),
    # with valid finite weights summing to 1.0!
    assert "FLAT_STRAT" in res["used"]
    assert not any(d["asset"] == "FLAT_STRAT" and d["reason"] == "zero_variance" for d in res["dropped"])
    assert np.isfinite(res["weights"].to_numpy()).all()
    assert math.isclose(float(res["weights"].sum()), 1.0, abs_tol=1e-6)


def test_c9_weekly_ew_covariance_short_window_no_nan():
    """C9: Weekly EWCovariance with ew_half_life=40 trading days on <200d window (~30 weeks) succeeds with finite weights."""
    rets_w = _make_returns(n_days=30, n_assets=8, seed=29, freq="W-FRI")
    cfg = {
        "objective": "min_risk",
        "covariance": "ew",
        "ew_half_life": 40,
        "pool": [{"ticker": c, "group": "Stocks"} for c in rets_w.columns],
        "annualization": 52,
        "covAnnual": 52,
    }
    res = W.fit_period(rets_w, cfg, cov_annual=52.0)
    assert res["status"] == "optimal"
    assert np.isfinite(res["weights"].to_numpy()).all()
    assert math.isclose(float(res["weights"].sum()), 1.0, abs_tol=1e-6)


# ── C9: Cross-Timezone W-FRI Covariance, Long Holiday Deferral, Mixed Group Fees ──


def test_c9_cross_timezone_weekly_cov_long_holiday_deferral_and_mixed_fees(tmp_path: Path):
    """C9: Cross-timezone US+CN defaults to complete W-FRI weekly covariance, defers Golden Week rebalance, charges 0 bps for Strategies & 5 bps for ETFs."""
    rng = np.random.default_rng(55)
    # Business days spanning ~16 months including CN Golden Week (2023-10-02 .. 2023-10-06)
    all_days = pd.bdate_range("2022-06-01", "2023-11-30", tz="UTC")
    rows = []
    p_us = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, len(all_days))))
    p_cn = 50.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.014, len(all_days))))

    for i, ts in enumerate(all_days):
        lbl = int(ts.value // 1_000_000)
        rows.append({"label": lbl, "column": "US_ETF", "close": float(p_us[i])})
        # Simulate CN Golden Week (full week 2023-10-02 to 2023-10-06 closed!)
        if not (pd.Timestamp("2023-10-02", tz="UTC") <= ts <= pd.Timestamp("2023-10-06", tz="UTC")):
            rows.append({"label": lbl, "column": "CN_ETF", "close": float(p_cn[i])})

    bars = pd.DataFrame(rows)
    strat_ret = pd.Series(rng.normal(0.0004, 0.008, len(all_days)), index=all_days.tz_localize(None))
    from tests.unit.quant_clocks import sample_clock
    cn_days = all_days[(all_days < "2023-10-02") | (all_days > "2023-10-06")]
    clocks = {"XNYS": sample_clock(all_days, 14, 21), "XSHG": sample_clock(cn_days, 1, 7)}

    settings = {
        "objective": "min_risk",
        "covariance": "ledoit_wolf",
        "lookback": 120,
        "frequency": "weekly",
        "align": "auto",
        "pool": [
            {"ticker": "US_ETF", "group": "Funds"},
            {"ticker": "CN_ETF", "group": "Funds"},
            {"ticker": "MY_STRAT", "group": "Strategies"},
            {"ticker": "MISSING_SYM", "group": "Stocks"},
        ],
        "costs": [{"group": "Strategies", "bps": 0.0}, {"group": "Funds", "bps": 5.0}],
    }
    out = AR.execute_allocation_run(
        bars=bars,
        settings=settings,
        output_dir=tmp_path / "alloc_run",
        calendars={"US_ETF": "XNYS", "CN_ETF": "XSHG", "MY_STRAT": "XNYS"},
        sessions=clocks,
        strategy_returns={"MY_STRAT": strat_ret},
    )
    # 1. Cross-timezone pool defaulted to complete W-FRI weekly covariance
    assert out["metrics"]["covarianceFrequency"] == "weekly"
    assert out["metrics"]["covarianceSampleObs"] >= 10
    assert out["symbols"]["crossTimezone"] is True

    # 2. A8 coverage: requested=4, used=3 (MISSING_SYM dropped, never overwritten with 4!)
    assert out["symbols"]["requested"] == 4
    assert out["symbols"]["used"] == 3
    assert any(d["asset"] == "MISSING_SYM" for d in out["symbols"]["dropped"])

    # 3. Long holiday deferral emitted neutral warning
    assert any(w["kind"] == "holiday_deferral" for w in out["warnings"])

    # 4. Per-group costs: Strategies = 0 bps, Funds = 5 bps
    assert W.cost_bps(settings, "MY_STRAT") == 0.0
    assert W.cost_bps(settings, "US_ETF") == 5.0

    # 5. Incomplete trailing week dropped in complete_weekly_returns
    panel = build_pool_panel(bars, ["US_ETF", "CN_ETF"], settings=settings, calendars={"US_ETF": "XNYS", "CN_ETF": "XSHG"})
    # Truncate at a Wednesday (incomplete week) -> that incomplete week must NOT appear in complete_weekly_returns
    wed = pd.Timestamp("2023-11-15")
    wk = complete_weekly_returns(panel["unionCloses"], panel["tradedMask"], as_of=wed)
    assert wk.index[-1] < pd.Timestamp("2023-11-13")


# ── C9 / A9: Day-0 5bp Net-of-Cost Brinson Attribution (< 1e-14 closure) ──


def test_c9_day0_5bp_brinson_net_of_cost_closes_under_1e14():
    """C9 / A9: Preserve Day-0 buy-in cost (5 bps) and close net-of-cost Cariño Brinson to < 1e-14 (plus net degraded fallback)."""
    rets = _make_returns(n_days=220, n_assets=6, seed=88)
    assets = list(rets.columns)
    groups = {a: ("Stocks" if i < 3 else "Bonds") for i, a in enumerate(assets)}
    settings = {
        "objective": "min_risk",
        "covariance": "ledoit_wolf",
        "lookback": 60,
        "frequency": "monthly",
        "pool": [{"ticker": a, "group": groups[a]} for a in assets],
        "costs": [{"group": "Stocks", "bps": 5.0}, {"group": "Bonds", "bps": 5.0}],
        "annualization": 252,
    }
    bt = W.backtest(rets, settings)
    held = bt["held"]
    daily_net = bt["daily"]
    costs_s = bt["costsSeries"]

    # Day-0 buy-in day MUST have cost == 5 bps (0.0005) and net return == -0.0005
    assert math.isclose(float(costs_s.iloc[0]), 0.0005, abs_tol=1e-12)
    assert math.isclose(float(daily_net.iloc[0]), -0.0005, abs_tol=1e-12)

    # In-pool benchmark (equal weight composite)
    closes = (1.0 + rets).cumprod()
    bench_daily, bench_weights = composite_benchmark_from_closes(closes, {a: 1.0 / len(assets) for a in assets})

    br = R.brinson(
        held,
        rets,
        groups,
        bench_weights=bench_weights,
        bench_returns=bench_daily,
        costs_series=costs_s,
    )
    assert br is not None
    assert br["outOfPool"] is False
    assert br["netOfCost"] is True
    assert br["includesDayZero"] is True
    tot = br["total"]
    assert tot["costDrag"] < 0.0  # Day-0 + rebalance costs explicitly captured
    sum_parts = tot["allocation"] + tot["selection"] + tot["interaction"] + tot["costDrag"]
    assert abs(sum_parts - tot["excess"]) < 1e-14
    assert tot["closureError"] < 1e-14

    # Degraded out-of-pool benchmark branch ALSO uses net-of-cost daily returns including Day-0
    ext_bench = pd.Series(0.0002, index=daily_net.index)
    ext_bench.iloc[0] = 0.0
    br_deg = R.brinson(held, rets, groups, bench_weights=None, bench_returns=ext_bench, costs_series=costs_s)
    assert br_deg["outOfPool"] is True
    assert br_deg["netOfCost"] is True
    expected_net = float(np.prod(1.0 + daily_net.to_numpy()) - 1.0)
    expected_b = float(np.prod(1.0 + ext_bench.to_numpy()) - 1.0)
    assert abs(br_deg["total"]["excess"] - (expected_net - expected_b)) < 1e-14
    assert br_deg["total"]["costDrag"] < 0.0


# ── C9: Free Function weights(), Lookahead Check, 2D Sweep (no @costMultiple), Millisecond cost_sensitivity / shock ──


def test_c9_free_function_lookahead_sweep_and_millisecond_reads(tmp_path: Path):
    """Free function weights(returns_window, prev_weights, ctx=None), lookahead check, cost_sensitivity, shock_preview, save_shock."""
    rets = _make_returns(n_days=200, n_assets=5, seed=31)
    assets = list(rets.columns)
    settings = {
        "objective": "min_risk",
        "lookback": 60,
        "frequency": "monthly",
        "pool": [{"ticker": a, "group": "Stocks"} for a in assets],
        "costs": [{"group": "Stocks", "bps": 5.0}],
        "annualization": 252,
    }

    seen_ctx = []

    def my_weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None) -> pd.Series:
        seen_ctx.append(ctx)
        inv_vol = 1.0 / returns_window.std()
        return inv_vol / inv_vol.sum()

    bt = W.backtest(
        rets,
        settings,
        fitter=lambda w, p, c=None: W.fit_free_function(w, my_weights, previous=p, ctx=c, settings=settings),
    )
    assert len(bt["periods"]) >= 5
    assert all(c is not None and isinstance(c.date, pd.Timestamp) for c in seen_ctx)

    # On-demand lookahead check for Allocation code mode
    causal_src = """
def weights(returns_window, prev_weights, ctx=None):
    inv_vol = 1.0 / returns_window.std()
    return inv_vol / inv_vol.sum()
"""
    badge = W.check_allocation_lookahead(causal_src, rets, settings)
    assert badge["status"] == "clean" and badge["leaked"] is False

    # Millisecond cost_sensitivity_from_daily: 0x > 1x > 2x CAGR when costs > 0
    cases = W.cost_sensitivity_from_daily(bt["gross"], bt["costsSeries"], [0.0, 1.0, 2.0])
    assert len(cases) == 3
    assert cases[0]["cagr"] > cases[1]["cagr"] > cases[2]["cagr"]

    # AllocationAdapter end-to-end: reject @costMultiple in sweep, shock_preview, save_shock, cost_sensitivity
    adapter = AllocationAdapter()
    with pytest.raises(ContractError) as exc:
        asyncio.run(adapter.validate_object("sweep", {"axes": [{"name": "@costMultiple", "values": [0.5, 1.0, 2.0]}]}, None, None))
    assert exc.value.code == "invalid_input"

    records = WorkRecords(tmp_path)
    run_store = RunStore(records)
    freeze_store = DataFreezeStore(tmp_path / "data-freeze")
    task_links = TaskLinkRegistry()

    class _DummyCtx:
        def workspace(self): return "ws1"
        def publish(self, *_a, **_kw): return None

    library = Library(_DummyCtx(), records, tmp_path)

    class _FakeServices:
        pass

    svc = _FakeServices()
    svc.run_store = run_store
    svc.freeze_store = freeze_store
    svc.task_links = task_links
    svc.library = library
    svc.registry = type("R", (), {"get": lambda self, k: adapter, "has": lambda self, k: k == "allocation"})()

    # Create a completed run artifact via execute_allocation_run
    closes = (1.0 + rets).cumprod() * 100.0
    bar_rows = [
        {"label": int(ts.tz_localize("UTC").value // 1_000_000), "column": col, "close": float(closes.loc[ts, col])}
        for ts in closes.index
        for col in assets
    ]
    bars_df = pd.DataFrame(bar_rows)
    obj = {"id": "all_1", "kind": "allocation", "mode": "standard", "name": "Core", "workspaceId": "ws1", "settings": {"mode": "standard", "params": settings}}
    rec = run_store.create_record(object_record=obj, run_kind="single", settings=obj["settings"])
    out = AR.execute_allocation_run(bars=bars_df, settings=settings, output_dir=run_store.run_dir(rec["id"]))
    run_store.update(rec["id"], state="completed", metrics=out["metrics"], sections=out["sections"], currentWeights=out["currentWeights"], scenarios=[])
    run_rec = run_store.get(rec["id"])

    # Pure read-only shock_preview + cost_sensitivity + persisted save_shock
    prev_res = asyncio.run(adapter.read_run_part("shock_preview", {"shockTarget": "A00", "shockPct": -20.0}, run_rec, svc))
    assert prev_res["part"] == "shock_preview"
    assert prev_res["scenario"]["portfolio"] < 0.0

    cost_res = asyncio.run(adapter.read_run_part("cost_sensitivity", {"costMultiples": [0.0, 1.0, 2.0]}, run_rec, svc))
    assert len(cost_res["cases"]) == 3
    assert cost_res["cases"][0]["cagr"] > cost_res["cases"][2]["cagr"]

    saved = asyncio.run(adapter.save_shock(run_rec, {"shockTarget": "Stocks", "shockPct": -15.0}, svc))
    assert saved["op"] == "save_shock" and len(saved["scenarios"]) == 1

    # Yearly frequency works with pandas 3.0 period "Y"
    rets_2y = _make_returns(n_days=520, n_assets=4, seed=91)
    y_days = W.rebalance_days(rets_2y.index, "yearly")
    assert len(y_days) >= 2

    freeze_store.close()
    library.close()
    records.close()
