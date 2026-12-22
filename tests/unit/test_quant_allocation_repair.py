"""Allocation decisions, settlement, and actual research record round trips."""
from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import allocation_prep as prep
from modules.quant.backend import allocation_runs, edit_files
from modules.quant.backend.adapters.allocation import AllocationAdapter
from modules.quant.native import allocation_options as options
from modules.quant.native import allocation_work as work
from modules.quant.native.allocation_holdings import PortfolioBook
from modules.quant.native.allocation_results import brinson
from modules.quant.native.allocation_run import execute_allocation_run
from modules.quant.native.allocation_shock import shock_row
from tests.unit.test_quant_edit_protection import research, snapshot


def sample(n=145):
    rng = np.random.default_rng(78)
    return pd.DataFrame(rng.normal(.0005, [.009, .014, .016, .018], (n, 4)),
                        index=pd.bdate_range("2024-01-01", periods=n), columns=list("ABCD"))


POOL = [{"ticker": name, "group": "Large group" if name != "D" else "Small"} for name in "ABCD"]
CONFIG = {"pool": POOL, "frequency": "weekly", "lookback": 40}


def test_capabilities_match_the_model_and_declarations():
    assert options.SPEC["methods"] == options.all_capabilities()
    assert options.SPEC["defaults"] == {p["name"]: p["default"] for p in prep.standard_declarations()["parameters"]}
    for method in options.OBJECTIVES:
        expected = method not in {"equal_weight", "inverse_volatility", "nco"}
        assert prep.capabilities()[method]["assetBounds"] == expected
        assert prep.capabilities()[method]["groupBounds"] == (method in options.CONVEX_OBJECTIVES)
        for key, value, supported in (("max_weight", 40, expected),
                                      ("group_limits", [{"group": "A", "max": 40}], method in options.CONVEX_OBJECTIVES)):
            if supported:
                prep.validate_allocation_settings({"objective": method, key: value})
            else:
                with pytest.raises(ContractError):
                    prep.validate_allocation_settings({"objective": method, key: value})
    with pytest.raises(ContractError):
        AllocationAdapter().create_defaults({"params": {"costs": [{"group": "Other", "bps": -100}]}})
    defaults = prep.values_of(None, {"settings": {"mode": "standard", "params": CONFIG}})
    assert defaults["risk_free"] == "zero" and defaults["risk_cap_measure"] == "cvar"
    assert defaults["costs"] == [{"group": "Large group", "bps": 10}, {"group": "Small", "bps": 10}]
    assert work.prior({"covariance": "ew"}, cov_annual=52, window_obs=30).covariance_estimator.half_life == 8


def test_no_hidden_fallback_and_exposure_limits():
    frame = sample()
    with pytest.raises(work.SettingsError):
        work.fit_period(frame[["A", "B"]], {"max_weight": 40})
    with pytest.raises(work.SettingsError):
        work.fit_period(frame, {"min_return": 300})
    result = work.fit_period(frame, {"net": 50, "max_weight": 20})
    assert result["weights"].sum() == pytest.approx(.5)
    result = work.fit_period(frame, {"objective": "max_return", "min_weight": -50, "short_cap": 0})
    assert result["weights"].min() >= -1e-6
    with pytest.raises(work.SettingsError):
        work.fit_period(frame, {"max_turnover": 0}, previous=np.array([1., 0., 0., 0.]), delisted_assets={"A"})
    with pytest.raises(work.SettingsError):
        work.fit_free_function(frame.drop(columns="A"), lambda w, p: [2, -.5, -.5])


@pytest.mark.parametrize("measure", ["cvar", "cdar"])
def test_same_tail_confidence_in_fit_and_risk_shares(measure):
    from skfolio import Portfolio, RiskMeasure

    frame = sample()
    out = work.fit_period(frame, {**CONFIG, "risk_measure": measure, "confidence": 80})
    expected = Portfolio(X=frame, weights=out["weights"].to_numpy(), cvar_beta=.8, cdar_beta=.8).contribution(
        measure=RiskMeasure[measure.upper()], spacing=1e-4)
    np.testing.assert_allclose(out["riskShare"], expected / expected.sum())


def test_risk_budget_defaults_and_explicit_budget_match():
    frame = sample()
    cfg = {**CONFIG, "objective": "risk_budget"}
    default = work.fit_period(frame, cfg)
    explicit = work.fit_period(frame, {**cfg, "budget": [{"group": g, "share": 50} for g in ("Large group", "Small")]})
    assert default["riskShare"]["D"] == pytest.approx(.5, abs=.001)
    np.testing.assert_allclose(explicit["weights"], default["weights"])


def test_locked_budget_group_and_removal_turnover():
    frame = sample()
    previous = np.array([.15, .25, .30, .30])
    fixed = pd.Series({"D": .30})
    cfg = {**CONFIG, "group_limits": [{"group": "Large group", "max": 70}]}
    result = work.fit_period(frame, cfg, previous, locked=fixed, stale_assets={"D"})
    assert result["weights"]["D"] == .30
    assert result["weights"].drop("D").sum() == pytest.approx(.70)
    with pytest.raises(work.SettingsError):
        work.fit_period(frame, {**CONFIG, "group_limits": [{"group": "Small", "max": 25}]},
                        previous, locked=fixed, stale_assets={"D"})
    with pytest.raises(work.SettingsError):
        work.fit_period(frame, {**CONFIG, "max_turnover": 20}, previous, stale_assets={"D"})
    with pytest.raises(work.SettingsError):
        work.fit_period(frame, {**CONFIG, "max_turnover": 20}, np.zeros(4))


def test_planned_turnover_differs_from_drifted_trade_and_fee():
    events = pd.DataFrame({"A": [0., -.04], "B": [0., .04]})
    account = PortfolioBook(events, np.array([.001, .001]), {"A": .5, "B": .5})
    visible = account.visible(events.iloc[:1])
    target = pd.Series({"A": .6, "B": .4})
    assert (target - visible).abs().sum() / 2 == pytest.approx(.10)
    executed = account.trade(1, target, [], {}, ["A", "B"])
    assert executed["turnover"] == pytest.approx(.12)
    assert executed["buys"] == pytest.approx(.12) and executed["sales"] == pytest.approx(.12)
    assert executed["cost"] * 100000 == pytest.approx(24)


def test_late_returns_cannot_leak_through_settled_fees_or_locked_weights():
    prices = pd.DataFrame({"A": [0., .1, 0., 0.], "B": [0., 0., 0., 0.]})
    visible = prices.copy()
    visible.iloc[1, 0] = np.nan
    target = pd.Series({"A": .5, "B": .5})
    account = PortfolioBook(prices, np.array([.001, .001]))
    account.trade(0, target, [], {}, ["A", "B"])
    account.trade(2, target, ["A"], {}, ["B"])
    assert account.visible(prices)["A"] > .5
    assert account.visible(visible)["A"] == pytest.approx(.5)
    assert account.visible_returns(visible, ["A", "B"]).tolist() == pytest.approx([-.001, 0., 0., 0.])


def test_equal_benchmark_and_compound_attribution(tmp_path):
    frame = sample()
    result = execute_allocation_run(bars=None, settings={**CONFIG, "objective": "equal_weight",
        "costs": [{"group": g, "bps": 20} for g in ["Large group", "Small"]]},
        strategy_returns=dict(frame.items()), output_dir=tmp_path)
    daily = pd.read_parquet(tmp_path / "tables/daily.parquet")
    np.testing.assert_allclose(daily["equity"], daily["benchmark"], atol=1e-14)
    assert daily["equity"].iloc[0] == pytest.approx(.998)
    assert result["metrics"]["vsBenchmark"] == result["metrics"]["vsEqualWeight"] == 0
    assert result["sections"]["brinson"]["total"]["excess"] == 0
    attribution = brinson(pd.DataFrame({"A": [0., 1., 1.]}), pd.DataFrame({"A": [0., .1, .1]}),
                          {"A": "G"}, bench_returns=pd.Series([0., 0., 0.]), costs_series=pd.Series([.001, 0., 0.]))
    assert attribution["total"]["netReturn"] == pytest.approx(.20879)
    assert attribution["assetContributions"]["A"] + attribution["total"]["costDrag"] == pytest.approx(.20879)
    with pytest.raises(ValueError):
        shock_row(["A", "B"], {"A": .5, "B": .5}, [[1, -.7], [-.7, .5]], {"A": "A", "B": "A"}, "group:A", -20)
    assert shock_row(["A", "B"], {"A": .5, "B": .5}, [[1, 0], [0, 1]], {"A": "A", "B": "A"}, "asset:A", -20)["portfolio"] == -.1


def test_late_returns_never_affect_decision_drift_or_planned_cost(tmp_path):
    from tests.unit.quant_clocks import sample_clock

    frame = sample()
    known = {a: pd.Series(frame.index.as_unit("ms").asi8 + 19 * 3600000, index=frame.index) for a in frame}
    known["A"].loc["2024-04-12"] = pd.Timestamp("2024-04-16T19:00Z").as_unit("ms").value // 1_000_000
    def run(late):
        frame.loc["2024-04-12", "A"] = late
        result = execute_allocation_run(bars=None, settings=CONFIG, strategy_returns=dict(frame.items()),
                                        calendars={name: "XNYS" for name in frame},
                                        sessions={"XNYS": sample_clock(frame.index, 14, 20)},
                                        strategy_known=known, output_dir=tmp_path,
                                        since="2024-04-01", until="2024-05-31")
        assert str(result["daily"].index[0].date()) == "2024-04-01"
        assert str(result["daily"].index[-1].date()) == "2024-05-31"
        return next(p for p in result["periods"] if p["date"] == pd.Timestamp("2024-04-12"))
    a, b = run(.0), run(.1)
    assert a["heldFrom"] == b["heldFrom"] == pd.Timestamp("2024-04-15")
    pd.testing.assert_series_equal(a["previous"], b["previous"])
    pd.testing.assert_series_equal(a["weights"], b["weights"])
    assert a["plannedCost"] == b["plannedCost"]
    assert a["turnover"] != b["turnover"]


def test_no_daily_substitution_and_no_retroactive_suspension():
    frame = sample(61)
    assert not work.backtest(frame, {**CONFIG, "lookback": 20}, cov_freq="monthly")["periods"]
    frame = sample()
    mask = pd.DataFrame(True, index=frame.index, columns=frame.columns)
    mask.loc["2024-03-15":, "B"] = False
    def history(n):
        return work.backtest(frame.iloc[:n].where(mask.iloc[:n], 0), CONFIG, traded_mask=mask.iloc[:n])["periods"]
    a, b = history(65), history(145)
    past = [p for p in b if p["heldFrom"] <= frame.index[64]]
    assert [p["date"] for p in a] == [p["date"] for p in past]
    for p, q in zip(a, past, strict=True):
        pd.testing.assert_series_equal(p["weights"], q["weights"])
    halt = next(p for p in b if p["date"] == pd.Timestamp("2024-03-15"))
    assert halt["locked"] == ["B"] and halt["weights"]["B"] > 0
    assert halt["weights"].sum() == pytest.approx(1)


def test_code_replay_isolated_state_and_causal_prices(tmp_path):
    frame = sample()
    source = """count = 0
def weights(w, p, ctx):
    global count
    count += 1
    return {w.columns[count % 3]: 1}
"""
    assert work.check_allocation_lookahead(source, frame, CONFIG)["status"] == "clean"
    assert work.check_allocation_lookahead(source, frame.iloc[:42], CONFIG)["status"] == "inconclusive"
    random = "import numpy as np\ndef weights(w,p): return np.random.dirichlet(np.ones(len(p)))"
    assert work.check_allocation_lookahead(random, frame, CONFIG)["status"] == "inconclusive"
    bars = pd.concat([pd.DataFrame({"label": frame.index.as_unit("ms").asi8, "column": a,
                                     "close": 100 * (1 + frame[a]).cumprod(), "mp": 1.}) for a in frame], ignore_index=True)
    def first():
        result = execute_allocation_run(bars=bars, settings=CONFIG, output_dir=tmp_path,
            code_source="def weights(w,p,ctx): return {'A' if ctx.prices.iloc[-1,0]>75 else 'B': 1.}")
        return result["periods"][0]["weights"]["A"]
    assert first() == 1
    future = bars["label"] >= pd.Timestamp("2024-06-17").value // 1_000_000
    bars.loc[future & bars["column"].eq("A"), "close"] /= 2
    bars.loc[~future & bars["column"].eq("A"), "mp"] = .5
    assert first() == 1


def test_strategy_pool_real_worker_sweep_apply_publish_and_mode_switch(tmp_path):
    from modules.quant.backend.research_calendar import trading_sessions
    from tests.unit.test_quant_freeze_repair import LocalMarket

    async def run():
        market = LocalMarket(tmp_path / "calendar")
        try:
            await exercise(market)
        finally:
            await market.market.close()

    async def exercise(market):
        with research(tmp_path) as app:
            app.freeze.ctx = market
            clock = await trading_sessions(market, "XNYS", "2024-01-01", "2024-07-19")
            frame = sample().loc[lambda df: df.index.isin(pd.to_datetime(list(clock["sessions"])))]
            pool = []
            for i, col in enumerate(frame):
                values = pd.DataFrame({"date": frame.index.strftime("%Y-%m-%d"), "value": frame[col],
                                       "availableAt": frame.index.tz_localize("UTC") + pd.Timedelta(hours=19)})
                vid = app.library.publish_from_frame(kind="strategy_returns", name="Same name", values=values,
                    source_kind="run", workspace_id="A", currency="USD", calendar_id="XNYS", net_of_cost=True)["versionId"]
                pool.append({"group": "G0" if i < 2 else "G1", "versionId": vid})
            with pytest.raises(ContractError):
                app.store.create({"kind": "allocation", "fromVersion": snapshot(app)}, workspace_id="A")
            obj = app.store.create({"kind": "allocation", "params": {**CONFIG, "pool": pool},
                "data": {"since": "2024-04-01", "until": "2024-05-31"}}, workspace_id="A")
            adapter = AllocationAdapter()
            with pytest.raises(ContractError):
                await adapter.validate_object("sweep", {"axes": [{"name": "unknown", "values": [2, 4]}]}, obj, app)
            axis = {"name": "group_max:G0", "values": [50, 20]}
            sweep = await adapter.start_run("sweep", {"axes": [axis]}, obj, app, None)
            assert app.run_store.get(sweep["runId"])["metrics"]["completed"] == 2
            selection = {"runId": sweep["runId"], "cell": 0}
            selected = await app.ctx.handlers["read_run"]({**selection, "part": "results"}, None)
            assert "weights" in selected["data"]["sections"] and "sweep" not in selected["data"]["sections"]
            sensitivity = await app.ctx.handlers["read_run"]({**selection, "part": "cost_sensitivity"}, None)
            assert sensitivity["cases"][2]["totalReturn"] == pytest.approx(selected["data"]["metrics"]["total"])
            result = await app.ctx.handlers["publish_snapshot"]({**selection, "source": "from_run", "name": "cell"}, None)
            meta = app.library.store.get_version(result["versionId"])["meta"]
            assert meta["cell"] == 0 and meta["metrics"] == selected["data"]["metrics"]
            await app.ctx.handlers["manage_run"]({"op": "apply", "cell": 0, "runId": sweep["runId"],
                "expectedVersion": obj["version"], "expectedProjectDigest": edit_files.project_digest(obj)}, None)
            restored = app.store.get(obj["id"])
            assert restored["settings"]["params"]["group_limits"][0]["max"] == "20"
            result = await adapter.start_run("single", {}, restored, app, None)
            record = app.run_store.get(result["runId"])
            assert len(record["currentWeights"]) == 4
            assert sum(record["currentWeights"][r["versionId"]] for r in pool[:2]) <= .200001
            published = await adapter.publish_from_run(record, {"name": "weights"}, app)
            values = app.library.store.read_values_frame(published["versionId"])
            assert set(pd.to_datetime(values["availableAt"], utc=True).dt.hour) == {20}
            assert values["date"].min() == "2024-04-01" and values["date"].max() <= "2024-05-31"
            code = app.store.update(obj["id"], {"mode": "code", "params": {"n": 2}})
            assert "group_limits" not in code["settings"]["params"] and len(code["settings"]["params"]["pool"]) == 4
            (Path(code["directory"]) / code["entry"]).unlink()
            with pytest.raises(ContractError):
                await adapter.start_run("single", {}, code, app, None)
            standard = app.store.update(obj["id"], {"mode": "standard"})
            assert "n" not in standard["settings"]["params"]
            assert standard["settings"]["params"]["group_limits"] == restored["settings"]["params"]["group_limits"]
    asyncio.run(run())

def test_strategy_and_market_identity_selection_and_recomputed_benchmark(tmp_path):
    from modules.quant.backend.code_universe import membership
    from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

    bars, info = _make_bars_and_info(125, list("ABCD"))
    settings = {"data": {"symbols": ["US:A", "US:B", "US:C", "US:D"]}, "params": {}}
    pool = allocation_runs._reconcile_pool_rows_with_bars(allocation_runs.allocation_pool(settings), bars, info)
    assert [r["group"] for r in pool] == ["Stocks"] * 4
    _, prepared = allocation_runs._wire_fx_and_benchmark({}, {"benchmark": "US:A"}, pool, bars, info)
    assert prepared["benchmarkColumns"] == {"A": 100.}
    _, changed = allocation_runs._wire_fx_and_benchmark({}, {**prepared, "benchmark": "US:C"}, pool, bars, info)
    assert changed["benchmarkColumns"] == {"C": 100.}
    assert "benchmarkColumns" not in prep.validate_allocation_settings(changed)

    ids = [row["instrumentId"] for row in pool]
    times = bars["closeAt"].unique()
    mask = np.zeros((len(times), 4), dtype=bool)
    mask[:75, 0] = True
    mask[75:, 1] = True
    np.savez(tmp_path / "membership.npz", times=times, ids=ids, mask=mask)
    def select(stamps):
        return dict(zip("ABCD", membership(tmp_path, stamps, ids).T, strict=True))
    out = execute_allocation_run(bars=bars, settings={**CONFIG, "pool": pool, "objective": "equal_weight"},
                                 membership=select, output_dir=tmp_path)
    assert out["periods"][0]["weights"]["A"] == 1.
    assert out["periods"][-1]["weights"]["B"] == 1.
    rotation = next(p for p in out["periods"] if p["weights"]["B"] == 1.)
    assert rotation["turnover"] == pytest.approx(1)
    assert rotation["cost"] == pytest.approx(.001)


def test_auxiliary_end_and_holiday_fx_revaluation():
    from modules.quant.native.allocation_prices import build_pool_panel
    dates = pd.bdate_range("2024-04-01", periods=5)
    bars = pd.DataFrame([{"label": int(d.value // 1000000), "column": name, "close": price}
                         for name, values in {"A": [100, None, 100], "B": [100, 102, 101],
                                              "FX:EUR_USD": [1, 1.1, 1.2, 1.3, 1.4]}.items()
                         for d, price in zip(dates, values) if price is not None])
    panel = build_pool_panel(bars, ["A", "B"], {"pool": [{"ticker": "A", "currency": "EUR"}]})
    assert panel["unionReturns"].index[-1] == dates[2]
    assert panel["unionReturns"]["A"].iat[0] == pytest.approx(.1)
    assert not panel["tradedMask"]["A"].iat[0]

def test_notebook_allocation_obeys_method_frequency_and_custom_weights():
    from modules.quant.quant_api.research import allocate

    returns = sample()
    result = allocate({**CONFIG, "align": "weekly", "risk_free": "fixed", "risk_free_pct": 0.},
                      returns, weights_fn=lambda w, p: {w.columns[0]: 1.})
    assert result["periods"][0]["covFreq"] == "weekly"
    assert result["periods"][0]["covSampleObs"] == 8
    with pytest.raises(ValueError):
        allocate({**CONFIG, "benchmark": "SPY"}, returns)
    with pytest.raises(work.SettingsError):
        allocate(CONFIG, returns, weights_fn=lambda w, p: {w.columns[0]: 2.})


def test_execution_day_locked_redistribution_respects_caps_and_zero_net():
    # (a) net=100%, max_weight=60%, A=60%, B=20%, C(locked)=20%. A & B rise +10%, C flat -> C drifts to 20/108.
    # Naive rescaling pushes A over 60% and crashes; constrained redistribution sets A=60%, B=21.4815%, C=18.5185%.
    events = pd.DataFrame({"A": [0.0, 0.10], "B": [0.0, 0.10], "C": [0.0, 0.0]})
    book = PortfolioBook(events, np.zeros(3), {"A": 0.60, "B": 0.20, "C": 0.20})
    target = pd.Series({"A": 0.60, "B": 0.20, "C": 0.20})
    settings = {"net": 100, "max_weight": 60, "long_cap": 100, "short_cap": 0}
    res = book.trade(1, target, ["C"], settings, ["A", "B"])
    expected_c = 0.20 / 1.08
    assert res["weights"]["A"] == pytest.approx(0.60, abs=1e-9)
    assert res["weights"]["C"] == pytest.approx(expected_c, abs=1e-9)
    assert res["weights"]["B"] == pytest.approx(1.0 - 0.60 - expected_c, abs=1e-9)

    # Truly infeasible capped case (max_weight=40%, A=40%, B=40%, C(locked)=20% drifts down to 20/108 -> required 0.8148 > 0.80)
    infeasible_book = PortfolioBook(events, np.zeros(3), {"A": 0.40, "B": 0.40, "C": 0.20})
    with pytest.raises(ValueError, match="No feasible allocation"):
        infeasible_book.trade(1, pd.Series({"A": 0.40, "B": 0.40, "C": 0.20}), ["C"],
                              {"net": 100, "max_weight": 40, "long_cap": 100, "short_cap": 0}, ["A", "B"])

    # (b) net=0% long-short with locked positions drifting -> stays feasible without division-by-zero or sign flip
    ls_events = pd.DataFrame({"A": [0.0, 0.0], "B": [0.0, 0.0], "C": [0.0, 0.10], "D": [0.0, -0.10]})
    ls_init = {"A": 0.50, "B": -0.50, "C": 0.20, "D": -0.20}
    ls_book = PortfolioBook(ls_events, np.zeros(4), ls_init)
    ls_cfg = {"net": 0, "long_cap": 100, "short_cap": 100, "max_weight": 60, "min_weight": -60}
    ls_res = ls_book.trade(1, pd.Series(ls_init), ["C", "D"], ls_cfg, ["A", "B"])
    w = ls_res["weights"]
    assert w.sum() == pytest.approx(0.0, abs=1e-7)
    assert w["C"] == pytest.approx(0.22 / 1.04, abs=1e-9)
    assert w["D"] == pytest.approx(-0.18 / 1.04, abs=1e-9)
    assert w["A"] == pytest.approx(0.50 - 0.02 / 1.04, abs=1e-6)
    assert w["B"] == pytest.approx(-0.50 - 0.02 / 1.04, abs=1e-6)

    # (c) Tight multi-group constrained locked projection (30 assets, group + long/short + box bounds) stays within EPS
    n = 30
    names = [f"A{i}" for i in range(n)]
    pool = [{"ticker": f"A{i}", "group": f"G{i % 5}"} for i in range(n)]
    tight_cfg = {
        "pool": pool,
        "net": 100.0,
        "long_cap": 130.0,
        "short_cap": 30.0,
        "min_weight": -10.0,
        "max_weight": 10.0,
        "group_limits": [{"group": f"G{g}", "min": "19.999", "max": "20.001"} for g in range(5)],
    }
    rets = pd.DataFrame(0.01, index=pd.bdate_range("2024-01-01", periods=3), columns=names)
    rets.iloc[1, 0] = 0.08
    rets.iloc[1, 1] = -0.06
    rets.iloc[1, 5] = 0.05
    rng = np.random.default_rng(11)
    for _ in range(10):
        t_vec = rng.uniform(-0.08, 0.09, n)
        t_vec /= t_vec.sum()
        w0 = dict.fromkeys(names, 0.0)
        w0["A0"], w0["A1"], w0["A5"] = 0.08, -0.02, 0.09
        w0["A2"] = 1.0 - 0.15
        tight_book = PortfolioBook(rets, np.zeros(n), w0)
        out = tight_book.trade(1, pd.Series(t_vec, index=names), ["A0", "A1", "A5"], tight_cfg, [a for a in names if a not in ("A0", "A1", "A5")])
        assert out["weights"].sum() == pytest.approx(1.0, abs=1e-6)

    # (d) None long_cap / short_cap in settings falls back cleanly without TypeError
    w_none = dict.fromkeys(names, 0.0)
    w_none["A0"], w_none["A1"] = 0.2, 0.8
    none_book = PortfolioBook(rets, np.zeros(n), w_none)
    none_out = none_book.trade(1, pd.Series(w_none), ["A0"], {"pool": pool, "net": 100.0, "long_cap": None, "short_cap": None}, [a for a in names if a != "A0"])
    assert none_out["weights"].sum() == pytest.approx(1.0, abs=1e-6)


def test_residual_limits_benchmark_tracking_short_cap_and_out_of_pool_locked():
    from modules.quant.native.allocation_limits import residual_limits

    frame = sample()
    bench = frame.mean(axis=1)
    cfg = {
        **CONFIG,
        "objective": "benchmark_tracking",
        "long_cap": 130,
        "short_cap": 30,
        "group_limits": [{"group": "Large group", "max": 130}],
    }
    locked = pd.Series({"D": -0.20})
    residual, scale = residual_limits(cfg, locked)
    assert scale == pytest.approx(1.20)
    assert residual["short_cap"] == pytest.approx(10.0 / 1.20)
    assert residual["long_cap"] == pytest.approx(130.0 / 1.20)

    out = work.fit_period(frame, cfg, previous=np.array([0.4, 0.4, 0.4, -0.2]),
                          benchmark=bench, locked=locked, stale_assets={"D"})
    w = out["weights"]
    assert w["D"] == pytest.approx(-0.20)
    assert w.sum() == pytest.approx(1.0, abs=1e-6)
    assert (-w.clip(upper=0.0)).sum() <= 0.30 + 1e-6
    assert w.clip(lower=0.0).sum() <= 1.30 + 1e-6

    # Out-of-pool locked ticker must not raise KeyError on group_limits
    res_out, _ = residual_limits(cfg, pd.Series({"OUTSIDE": 0.10}))
    assert res_out["group_limits"][0]["max"] == pytest.approx(130.0 / 0.90)


def test_allocation_cleanups_flat_code_fitter_tbill_and_equal_fixed():
    # Constant-series code weights() function succeeds without failing in fit_free_function
    idx = pd.bdate_range("2024-01-01", periods=60)
    flat = pd.DataFrame({"A": np.full(60, 0.001), "B": np.full(60, 0.002)}, index=idx)
    res = work.fit_free_function(flat, lambda w, p: pd.Series([0.6, 0.4], index=w.columns))
    assert res["weights"]["A"] == pytest.approx(0.6)
    assert (res["covariance"] == 0.0).all()
    assert (res["riskShare"] == 0.0).all()

    code_src = "def weights(w, p):\n    return {c: 1.0 / len(w.columns) for c in w.columns}\n"
    bt = work.backtest(flat, {"pool": [{"ticker": "A"}, {"ticker": "B"}], "lookback": 20, "frequency": "monthly"},
                       fitter=work.code_fitter(code_src, {"pool": [{"ticker": "A"}, {"ticker": "B"}]}))
    assert len(bt["periods"]) >= 1
    assert bt["periods"][0]["weights"]["A"] == pytest.approx(0.5)

    # _risk_free_spec accepts only "tbill", not legacy "irx"
    info = {"rates": [{"knownAt": 1000, "close": 4.5}]}
    assert allocation_runs._risk_free_spec({"risk_free": "tbill"}, info)["basis"] == "irx"
    assert allocation_runs._risk_free_spec({"risk_free": "irx"}, info)["basis"] == "zero"

    # build_pool_panel no longer returns dead weeklyReturns / monthlyReturns keys
    from modules.quant.native.allocation_prices import build_pool_panel
    panel = build_pool_panel(None, ["A", "B"], {"align": "weekly"}, strategy_returns={"A": flat["A"], "B": flat["B"]})
    assert "weeklyReturns" not in panel and "monthlyReturns" not in panel
