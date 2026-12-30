"""Quant signal oracles based on cash movements, point-in-time changes and independent observations."""
from __future__ import annotations

import asyncio
import importlib.util

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend.execution import _memory
from modules.quant.backend.signal_runs import _align_library_version_to_panel
from modules.quant.native import formula
from modules.quant.native.signal_engine import (
    SignalPanel,
    check_signal_lookahead,
    evaluate_signal,
    execute_signal_code,
    generate_formula,
    generate_tabular_ml,
    preprocess_cross_section,
)
from modules.quant.native.signal_engine.portfolios import groups_for, simulate
from modules.quant.native.signal_values import align_signal_values, expiry_ms
from tests.unit.test_quant_edit_protection import research
from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info


def _panel(prices):
    px = np.array(prices, dtype=float)
    bars, info = _make_bars_and_info(n_days=len(px), cols=[str(i) for i in range(px.shape[1])], freq="D")
    bars["close"] = px.ravel()
    return SignalPanel.from_bars(bars, info)


def _book(panel, scores, holding=1, delay=0, fees=0, borrow=0):
    return simulate(panel, groups_for(np.asarray(scores, dtype=float), 2), count=2, holding=holding,
                    delay=delay, return_clock="close_to_close", cost_bps=fees, borrow_pct=borrow)


def test_path_not_endpoint_ties_and_drift():
    panel = _panel([[100, 100], [100, 50], [100, 100]])
    signal = np.array([[1., 2.], [1., 1.], [1., 1.]])
    forward, *_ = panel.forward_returns(delay=0, holding=2)
    assert forward[0, 1] == 0
    book = _book(panel, signal, holding=2)
    # First of two sleeves, 25% on each side, no second cohort because tied.
    np.testing.assert_allclose(book["longShortNet"], [0., -.125, .125/.875])
    np.testing.assert_allclose(book["groupReturns"][:, 1], [0., -.25, .25/.75])
    assert book["dailyTurnover"][0] == .5
    full = _panel([[100, 100], [100, 100], [100, 50], [100, 100]])
    full_book = _book(full, [[0, 1]] * 4, holding=2)
    assert full_book["groupReturns"][2, 1] == -.5
    panel = _panel([[100, 100, 100], [100, 150, 50], [100, 300, 50]])
    signal = [[0, 1, 1], [1, 1, 1], [1, 1, 1]]
    # 0.125 dollars per long, the winner doubles again with no daily reset.
    np.testing.assert_allclose(_book(panel, signal, holding=2)["longShortNet"], [0., 0., .1875])
    tied = np.ones((3, 3))
    assert np.isnan(_book(panel, tied)["longShortNet"]).all()
    assert np.isnan(_book(panel, tied[:, ::-1])["longShortNet"]).all()


def test_charges_net_replacements_and_event_path():
    panel = _panel([[100, 100], [101, 103]])
    s = np.array([[0., 1.], [1., 0.]])
    forward, *_ = panel.forward_returns(delay=0, holding=1)
    result = evaluate_signal(panel, s, forward, holding=1, delay=0, n_groups=2, cost_bps=0, borrow_pct=0)
    returns = result["tabs"]["returns"]
    assert returns["diagnostics"]["spread"] == pytest.approx(.02)
    assert [e["offset"] for e in returns["diagnostics"]["eventPath"]] == list(range(-5, 21))
    assert returns["diagnostics"]["eventPath"][6]["G2"] == pytest.approx(.03)
    assert returns["longShortGross"][-1] == pytest.approx(.01)
    flat = _panel([[100, 100], [100, 100]])
    assert 100 * _book(flat, s, holding=2, fees=10)["tradingCost"][0] == pytest.approx(.05)
    traded = _book(flat, s)["dailyTurnover"]
    np.testing.assert_allclose(traded, [1., 2.])
    keep = _book(flat, [[1, 0], [1, 0]])
    np.testing.assert_allclose(keep["dailyTurnover"], [1., 0.])
    borrowed = _book(flat, s, borrow=36.5)
    np.testing.assert_allclose(borrowed["borrowCost"], [0., .0005])
    # Missing labels do not change a group or the portfolio established at the event.
    forward[:, 1] = np.nan
    missing = evaluate_signal(panel, s, forward, holding=1, delay=0, n_groups=2, cost_bps=0, borrow_pct=0)
    assert missing["tabs"]["returns"]["longShortGross"][-1] == pytest.approx(.01)


def test_formula_adjustment_mask_industry_and_vwap_are_causal():
    bars, info = _make_bars_and_info(n_days=40)
    bars["close"] = 100.
    bars.loc[bars.index >= 20 * 6, "close"] = 50.
    bars.loc[bars.index >= 20 * 6, ["mp", "mv"]] = 2.
    panel = SignalPanel.from_bars(bars, info)
    raw = SignalPanel.from_bars(bars, info, adjustment="raw")
    expr = "Mean($close, 5)"
    original = panel.formula(expr)
    assert np.isfinite(original).sum() == 216
    assert original[4, 0] == 100 and original[20, 0] == 50 and raw.formula(expr)[20, 0] == 90
    assert raw.forward_returns(holding=1, delay=0)[0][19, 0] == 0
    for text in (expr, "(Ref($volume, 2) > 1) & ($close > 5)", "CSRank(Mean($close, 4))"):
        np.testing.assert_allclose(panel.formula(text), execute_signal_code(formula.to_code(text), panel))
    valid = np.ones(panel.shape, dtype=bool)
    valid[:, -1] = False
    panel.fields["close"][:, -1] = .1
    sig = generate_formula(panel, "CSRank($close)", valid, scale="none", extremes="none")
    assert sig["signal"][0, 0] == .6
    with pytest.raises(ValueError, match="industry"):
        preprocess_cross_section(original, valid, neutralize_mode="industry", panel=panel)
    with pytest.raises(ValueError, match="shares"):
        preprocess_cross_section(original, valid, neutralize_mode="size", panel=panel)
    prices = np.array([10., 11., 12., 13., 14., 15.])
    amount = prices * 20
    amount[-1] += 2
    got = formula.compute_real_vwap(amount, np.full_like(prices, 20), prices, prices-1, prices+1, prices)
    assert np.isnan(got[:-1]).all() and got[-1] == pytest.approx(15.1)
    assert formula.op_mean(np.array([5., 7., 9., 1e18]), 3)[2] == 7


def test_observation_calendar_and_expiry():
    bars, info = _make_bars_and_info(n_days=3, start="2022-01-07", cols=["A", "B"])
    bars.loc[bars.column == "A", ["knownAt", "closeAt"]] -= 9 * 3600000
    panel = SignalPanel.from_bars(bars, info)
    assert panel.close_times[0] == bars.knownAt[1]
    assert panel.trade_schedule("close_to_close", 0, 1)[0][0].tolist() == [1, 0]
    info["calendars"] = {"XNYS": {"sessions": {d[:10]: [o, c] for d, o, c in
        zip(pd.to_datetime(bars.label[1::2], unit="ms").astype(str), bars.time[1::2], bars.closeAt[1::2], strict=True)}}}
    panel = SignalPanel.from_bars(bars, info)
    until = expiry_ms(panel, 1)
    assert until[0] == panel.close_times[1]
    frame = pd.DataFrame({"availableAt": pd.to_datetime(panel.close_times, unit="ms", utc=True),
                          "validUntil": pd.to_datetime(until, unit="ms", utc=True), "instrument": "B",
                          "value": [17., np.nan, 99.]})
    at = np.array([panel.close_times[0]-1, panel.close_times[0], panel.close_times[0]+1,
                   panel.close_times[1], panel.close_times[2], until[-1]]) * 1_000_000
    aligned = align_signal_values(frame, at, {"B": 0}, 1)
    np.testing.assert_allclose(aligned.ravel(), [np.nan, 17, 17, np.nan, 99, np.nan])
    once = align_signal_values(frame.drop(columns="validUntil"), at, {"B": 0}, 1)
    assert np.isnan(once[2, 0])
    bars, info = _make_bars_and_info(n_days=72, timeframe="1h", listed_at={"S00": "2022-01-03"})
    panel = SignalPanel.from_bars(bars, info)
    assert not panel.filter_mask(new_listing_days=60)[0][:, 0].any()
    assert np.isnan(panel.styles()["Volatility"]).all()


@pytest.mark.parametrize(
    "model",
    [
        "linear",
        "ridge",
        "lasso",
        "lightgbm",
        pytest.param(
            "catboost",
            marks=pytest.mark.skipif(
                importlib.util.find_spec("catboost") is None,
                reason="optional ml-extra 'catboost' not installed",
            ),
        ),
        pytest.param(
            "xgboost",
            marks=pytest.mark.skipif(
                importlib.util.find_spec("xgboost") is None,
                reason="optional ml-extra 'xgboost' not installed",
            ),
        ),
    ],
)
def test_six_models_rolling_labels_and_source_windows(model):
    panel = SignalPanel.from_bars(*_make_bars_and_info(n_days=43))
    labels = panel.forward_returns(holding=4, delay=1)
    result = generate_tabular_ml(panel, *labels, panel.member, algorithm=model, only_columns=["KMID", "ROC5"],
        train_bars=15, val_bars=4, test_bars=8, step_bars=5,
        hyperparams={"n_estimators": 2, "iterations": 2, "n_jobs": 1}, label_formula="Ref($close,-4)/$close-1")
    first = result["splits"][0]
    assert len(first.train_bars) == 15 and first.train_max_settlement <= first.val_first_decision
    assert first.val_max_settlement <= first.test_first_decision
    assert result["windows"][0]["predictionSamples"] == 30
    assert np.isfinite(result["signal"][first.test_bars]).all()
    assert result["sourceWindow"][first.test_bars[5]] == 2


def test_validation_refuses_zero_fits_and_tiny_truncations(tmp_path):
    bars, info = _make_bars_and_info(n_days=18, cols=["A", "B", "C"])
    panel = SignalPanel.from_bars(bars, info)
    assert check_signal_lookahead("def compute(data): return data.close.shift(-1)", panel.truncate(5))["status"] == "inconclusive"
    assert check_signal_lookahead("def compute(data): return data.close.shift(-1)", panel)["leaked"]
    assert check_signal_lookahead("import random\ndef compute(data): return data.close * random.random()", panel)["status"] == "inconclusive"
    assert _memory({"objectKind": "signal", "settings": {"mode": "tabular_ml"}},
                   {"panelRows": 2520, "instruments": [None] * 500}) >= 4 * 2520 * 500 * 157 * 8
    with research(tmp_path) as app:
        fid = app.freeze_store.write_freeze(fingerprint_payload={}, timeframe="1d",
             start_date="2022-01-03", end_date="2022-01-31", bars=bars, info=info)["freezeId"]
        obj = app.store.create({"kind": "signal", "mode": "tabular_ml", "data": {"freezeId": fid},
            "params": {"trainBars": 5, "valBars": 0, "testBars": 5, "onlyColumns": ["KMID"], "algorithm": "ridge"},
            "run": {"holding": 1, "delay": 0}}, workspace_id="A")
        result = asyncio.run(app.ctx.handlers["validate_object"]({"objectId": obj["id"], "mode": "signal_inputs"}, None))
        assert not result["valid"] and result["rollingSplitCount"] == 0
        assert result["windows"][0]["trainSamples"] == 15
        with pytest.raises(ContractError, match="20"):
            asyncio.run(app.ctx.handlers["start_run"]({"objectId": obj["id"]}, None))
        assert app.run_store.list_for_object(obj["id"])[0]["state"] == "failed"


def test_real_historical_pages_and_finite_version_lifetime(tmp_path):
    bars, info = _make_bars_and_info(n_days=8, cols=[f"S{i:03d}" for i in range(225)])
    with research(tmp_path) as app:
        fid = app.freeze_store.write_freeze(fingerprint_payload={}, timeframe="1d",
             start_date="2022-01-03", end_date="2022-01-31", bars=bars, info=info)["freezeId"]
        obj = app.store.create({"kind": "signal", "mode": "formula", "formula": "$close", "data": {"freezeId": fid},
            "run": {"holding": 1, "delay": 0, "extremes": "none", "scale": "none",
                    "filters": {"illiquidPercentile": 0, "newListingDays": 0}}}, workspace_id="A")
        run = asyncio.run(app.ctx.handlers["start_run"]({"objectId": obj["id"]}, None))
        args = {"runId": run["runId"], "table": "crossSection", "date": "2022-01-03", "cursor": "200"}
        page = asyncio.run(app.ctx.handlers["read_run_table"](args, None))
        assert page["total"] == 225 and len(page["rows"]) == 25
        row = dict(zip([c["name"] for c in page["columns"]], page["rows"][-1], strict=True))
        prices = bars[bars.instrumentId == row["instrument"]].close.to_list()
        assert row["value"] == prices[0] and row["forwardReturn"] == pytest.approx(prices[1]/prices[0]-1)
        snap = asyncio.run(app.ctx.handlers["publish_snapshot"]({"source": "from_run", "runId": run["runId"]}, None))
        values = app.library.store.read_values_frame(snap["versionId"])
        assert "forwardReturn" not in values and "validUntil" in values
        later = SignalPanel.from_bars(*_make_bars_and_info(n_days=12, cols=["S000", "S001"]))
        _, aligned = _align_library_version_to_panel(app, snap["versionId"], later)
        assert np.isfinite(aligned[0]).all() and np.isnan(aligned[-1]).all()
        with pytest.raises(ContractError):
            asyncio.run(app.ctx.handlers["read_run"]({"runId": run["runId"], "part": "chartLayer", "instrumentId": "NOPE"}, None))


@pytest.mark.parametrize("offset", [0., 1e6])
def test_independent_operator_oracle(offset):
    from scipy.stats import kurtosis, rankdata, skew

    rng = np.random.default_rng(76)
    prices, volumes = (rng.normal(5., 1., size=(80, 6)) + offset for _ in range(2))
    dates = pd.bdate_range("2024-01-01", periods=len(prices), tz="UTC")
    cols = list("ABCDEF")
    context = formula.Context({"$close": pd.DataFrame(prices, index=dates, columns=cols),
                               "$volume": pd.DataFrame(volumes, index=dates, columns=cols)},
                              industry=pd.Series(["x"] * 3 + ["y"] * 3, index=cols))
    x, y = prices[-5:, 0], volumes[-5:, 0]
    row, current, other = prices[-1], x[-1], y[-1]
    centered = x - x[0]
    trend = np.arange(5.)
    slope = (trend - trend.mean()) @ centered / 10
    ema = prices[0, 0]
    for price in prices[1:, 0]:
        ema += (price - ema) / 3
    expected = {
        "Mean": x.mean(), "Sum": x.sum(), "Std": x.std(ddof=1), "Var": x.var(ddof=1),
        "Skew": skew(centered, bias=False), "Kurt": kurtosis(centered, bias=False),
        "Max": x.max(), "Min": x.min(), "Med": np.median(x), "Mad": abs(x - x.mean()).mean(),
        "Slope": slope, "Rsquare": np.corrcoef(centered, trend)[0, 1] ** 2,
        "Resi": centered[-1] - centered.mean() - 2 * slope, "Rank": (rankdata(x)[-1] - 1) / 4,
        "Count": 5., "EMA": ema, "WMA": x @ (trend + 1) / 15,
        "IdxMax": 4-x.argmax(), "IdxMin": 4-x.argmin(),
        "Delta": current - prices[-6, 0], "Ref": prices[-6, 0],
    }
    checks = {f"{name}($close,5)": value for name, value in expected.items()}
    checks.update({
        "Quantile($close,5,0.2)": np.quantile(x, .2),
        "Corr($close,$volume,5)": np.corrcoef(x, y)[0, 1],
        "Cov($close,$volume,5)": np.cov(x, y)[0, 1],
        "CSRank($close)": rankdata(row)[0] / 6, "CSZScore($close)": (current-row.mean()) / row.std(ddof=1),
        "CSDemean($close)": current - row.mean(), "IndRank($close)": rankdata(row[:3])[0] / 3,
        "Neutralize($close)": current-row[:3].mean(), "Abs($close)": abs(current),
        "Log($close)": np.log(current), "Sign($close)": np.sign(current), "Power($close,0.5)": np.sqrt(current),
        "If($close>$volume,$close,$volume)": max(current, other),
        "Greater($close,$volume)": max(current, other), "Less($close,$volume)": min(current, other),
        "Gt($close,$volume)": current > other, "Ge($close,$volume)": current >= other,
        "Lt($close,$volume)": current < other, "Le($close,$volume)": current <= other,
        "Eq($close,$volume)": current == other, "Ne($close,$volume)": current != other,
        "And($close,$volume)": 1., "Or($close,$volume)": 1., "Not($close)": 0.,
        'ChangeInstrument("B",$close)': row[1], 'TResample($close,"1w")': prices[-6, 0],
    })
    assert {expr.split("(")[0] for expr in checks} == set(formula.OPERATORS)
    for expr, value in checks.items():
        got = formula.evaluate(expr, context).iloc[-1, 0]
        assert abs(got - float(value)) < 1e-9, (expr, got, value)


def test_independent_alpha158_oracle():
    from scipy.stats import rankdata

    from modules.quant.native.signal_engine import compute_alpha158

    rng = np.random.default_rng(617)
    close = rng.lognormal(4, .18, size=90)
    opened = close * rng.uniform(.9, 1.1, size=90)
    high = np.maximum(opened, close) + .5
    low = np.minimum(opened, close) - .5
    volume = rng.lognormal(8, .2, size=90)
    features = compute_alpha158(*(v[:, None] for v in (opened, high, low, close, volume)))
    o, h, l, c = opened[-1], high[-1], low[-1], close[-1]
    eps = 1e-12
    r = h-l + eps
    expected = {
        "KMID": (c-o)/(o+eps), "KLEN": (h-l)/(o+eps), "KMID2": (c-o)/r,
        "KUP": (h-max(o,c))/(o+eps), "KUP2": (h-max(o,c))/r,
        "KLOW": (min(o,c)-l)/(o+eps), "KLOW2": (min(o,c)-l)/r,
        "KSFT": (2*c-h-l)/(o+eps), "KSFT2": (2*c-h-l)/r,
        "OPEN0": o/(c+eps), "HIGH0": h/(c+eps), "LOW0": l/(c+eps),
    }
    for n in (5, 10, 20, 30, 60):
        x, y = close[-n:], volume[-n:]
        hi, lo, trend = high[-n:], low[-n:], np.arange(n)
        dx, dy = np.diff(close[-n-1:]), np.diff(volume[-n-1:])
        price_ratio = x/(close[-n-1:-1]+eps)
        weighted = y * abs(price_ratio-1)
        pos = lambda change: np.maximum(change, 0).sum() / (abs(change).sum()+eps)
        slope, intercept = np.polyfit(trend, x, 1)
        corr = lambda a, b: np.corrcoef(a, b)[0, 1]
        imax, imin = n - 1 - hi.argmax(), n - 1 - lo.argmin()
        values = {
            "ROC": close[-n-1]/(c+eps), "MA": x.mean()/(c+eps), "STD": x.std(ddof=1)/(c+eps),
            "BETA": slope/(c+eps), "RSQR": corr(trend, x)**2,
            "RESI": (c - intercept - slope*(n-1))/(c+eps),
            "MAX": hi.max()/(c+eps), "MIN": lo.min()/(c+eps), "QTLU": np.quantile(x,.8)/(c+eps),
            "QTLD": np.quantile(x,.2)/(c+eps), "RANK": (rankdata(x)[-1]-1)/(n-1),
            "RSV": (c-lo.min())/(hi.max()-lo.min()+eps), "IMAX": imax/n, "IMIN": imin/n, "IMXD": (imax-imin)/n,
            "CORR": corr(x,np.log1p(y)), "CORD": corr(price_ratio, np.log1p(y/(volume[-n-1:-1]+eps))),
            "CNTP": (dx>0).mean(), "CNTN": (dx<0).mean(), "CNTD": np.sign(dx).mean(),
            "SUMP": pos(dx), "SUMN": pos(-dx), "SUMD": pos(dx)-pos(-dx),
            "VMA": y.mean()/(y[-1]+eps), "VSTD": y.std(ddof=1)/(y[-1]+eps),
            "WVMA": weighted.std(ddof=1)/(weighted.mean()+eps), "VSUMP": pos(dy),
            "VSUMN": pos(-dy), "VSUMD": pos(dy)-pos(-dy),
        }
        expected.update({key + str(n): value for key, value in values.items()})
    assert set(expected) == set(features)
    for key, value in expected.items():
        assert abs(features[key][-1,0] - value) < 1e-9, key
    close[2] = np.nan
    short = compute_alpha158(*(v[:5,None] for v in (opened, high, low, close, volume)))
    assert np.isnan(short["ROC5"]).all() and np.isfinite(short["IMXD5"][0,0])
    assert abs(short["MA5"][3,0] - np.nanmean(close[:4])/(close[3]+eps)) < 1e-9


def test_mode_change_isolates_parameters_including_same_name(tmp_path):
    from tests.unit.test_quant_edit_protection import snapshot

    with research(tmp_path) as app:
        vid = snapshot(app)
        obj = app.store.create({"kind": "signal", "mode": "multi_factor",
            "params": {"inputs": [{"versionId": vid}], "window": 37}}, workspace_id="A")
        code = app.store.update(obj["id"], {"mode": "code", "params": {"window": 91}})
        assert code["settings"]["params"] == {"window": 91}
        assert vid in {v["versionId"] for v in app.library.store.owner_refs(obj["id"])}
        model = app.store.update(obj["id"], {"mode": "tabular_ml"})
        assert model["settings"]["params"]["trainBars"] == 120
        assert "window" not in model["settings"]["params"]
        assert app.store.update(obj["id"], {"mode": "multi_factor"})["settings"]["params"]["window"] == 37
        assert app.store.update(obj["id"], {"mode": "code"})["settings"]["params"] == {"window": 91}


def test_published_import_expiry_does_not_hide_history(tmp_path):
    from contextlib import closing

    from modules.quant.backend.library import Library
    from modules.quant.backend.work_records import WorkRecords
    from tests.unit.test_quant_b1_c1_snapshot_library import _FakeCtx

    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = _FakeCtx(tmp_path / "data", {"A": ws})
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": "2024-06-17", "open": "2024-06-17T01:30:00Z", "close": "2024-06-17T07:00:00Z"},
    ]
    iid = "vi2_" + "1" * 32
    ctx.instruments_by_date[("", "000001")] = [
        {"instrumentId": iid, "calendarId": "XSHG", "displaySymbol": "000001"}]
    path = ws / "score.csv"
    path.write_text("day,ticker,score,expiry\n20240617,000001,0.25,2024-06-18T07:00:00Z\n", encoding="utf-8")
    args = {"kind": "signal", "filePath": path.name, "timingRule": "closeAt", "timezone": "Asia/Shanghai",
            "columns": {"date": "day", "symbol": "ticker", "value": "score", "validUntil": "expiry"}}
    with closing(WorkRecords(tmp_path / "data")) as store, closing(Library(ctx, store, tmp_path / "data")) as lib:
        preview = asyncio.run(lib.preview_import(args, workspace_id="A"))
        published = asyncio.run(lib.publish_from_import({"previewId": preview["previewId"], "name": "Daily"},
                                                         workspace_id="A"))
        version = published["versionId"]
        hist = asyncio.run(lib.read_values({"versionId": version, "asOf": "2024-06-19T07:00:00Z", "date": "2024-06-17"}))
        assert hist["total"] == 1
        decisions = pd.date_range("2024-06-17 07:00", periods=5, freq="12h", tz="UTC").as_unit("ns").asi8
        when = np.empty((5, 1), dtype=np.int64)
        aligned = align_signal_values(lib.store.read_values_frame(version), decisions, {iid: 0}, 1, available_ns=when)
        np.testing.assert_allclose(aligned[:, 0], [.25, .25, np.nan, np.nan, np.nan])
        np.testing.assert_array_equal(when[:, 0], [decisions[0], decisions[0], 0, 0, 0])


def test_known_at_dividends_and_research_units(tmp_path):
    from modules.quant.backend.signal_runs import _load_freeze_panel
    bars, info = _make_bars_and_info(n_days=3, cols=["USD", "CNY"], currencies={"CNY": "CNY"})
    bars.loc[bars.column == "USD", "close"] = [100., 49., 50.]
    bars.loc[bars.column == "USD", "mp"] = [.49, 1., 1.]
    bars.loc[bars.column == "USD", "mv"] = [.5, 1., 1.]
    bars["turnover"] = 1000.
    bars.loc[0, "knownAt"] += 5_000
    with research(tmp_path) as app:
        fx = {"byInstrument": {"FX:CNY_USD": {"invert": True, "rows": [
            {"knownAt": int(bars.time[0]), "close": 5.},
            {"knownAt": int(bars.closeAt[2]+1), "close": 10.},
        ]}}}
        fid = app.freeze_store.write_freeze(fingerprint_payload={}, timeframe="1d", start_date="2022-01-03",
            end_date="2022-01-05", bars=bars, info=info, extras={"fx": fx})["freezeId"]
        panel = _load_freeze_panel(app, fid)
        assert panel.close_times[0] == bars.knownAt[0]
        assert panel.trade_schedule("close_to_close", 0, 1)[0][0,0] == 1
        np.testing.assert_allclose(panel.derived("amount")[:, 1], [200., 200., 100.])
        close, _, cash, _ = panel.economic_prices()
        np.testing.assert_allclose(close[:, 0] + cash[:, 0], [100., 100., 102.])


def test_inactive_code_picks_stay_bound_but_do_not_become_execution_inputs(tmp_path):
    from modules.quant.backend.object_params import pick_bindings, read_parameters
    from tests.unit.test_quant_edit_protection import snapshot

    code = 'import talyx_quant as q\nsignal=q.pick("signal", None, kinds=("signal",))\n'
    assert not read_parameters(code)["errors"]
    assert not read_parameters(code.replace(" None,", " default=None,"))["errors"]
    assert read_parameters(code.replace(" None,", " None, default=None,"))["errors"]
    with research(tmp_path) as app:
        version = snapshot(app)
        obj = app.store.create({"kind": "signal", "mode": "code", "code": code,
            "params": {"signal": {"versionId": version}}}, workspace_id="A")
        off = app.store.update(obj["id"], {"mode": "formula", "formula": "$close"})
        assert app.store.bindings(off) == [(version, "pick:signal")]
        active = {k: v for k, v in off["settings"].items() if k != "inactiveParams"}
        assert pick_bindings(off["directory"], off["entry"], active, app.library.store)[0] == []
        latest = app.store.update(obj["id"], {"mode": "code"})
        assert latest["settings"]["params"] == {"signal": {"versionId": version}}


def test_market_to_published_scores_to_combination(tmp_path):
    from tests.unit.test_quant_freeze_repair import LocalMarket

    async def scenario():
        market = LocalMarket(tmp_path / "market")
        try:
            times = pd.date_range("2025-02-03", periods=6, freq="D", tz="UTC").as_unit("ns").asi8
            ids = []
            for venue, opening in (("binance", 100), ("okx", 111)):
                inst = market.spot(venue)
                market.seed(inst, times, "1d", price=opening)
                ids.append(inst.instrumentId)
            with research(tmp_path) as app:
                app.ctx.call = market.call
                data = {"symbols": ids, "start": "2025-02-03", "end": "2025-02-08",
                        "timeframe": "1d", "adjustment": "raw"}
                run = {"groups": 2, "delay": 0, "holding": 1, "scale": "none", "extremes": "none",
                       "filters": {"newListingDays": 0, "illiquidPercentile": 0}}
                first = app.store.create({"kind": "signal", "mode": "formula", "data": data, "run": run,
                    "formula": "If($close>112, Log(-$close), $close)"}, workspace_id="A")
                start = app.ctx.handlers["start_run"]
                report = await start({"objectId": first["id"]}, None)
                snap = await app.ctx.handlers["publish_snapshot"]({"source": "from_run", "runId": report["runId"]}, None)
                second = app.store.create({"kind": "signal", "mode": "multi_factor", "data": data, "run": run,
                    "fromVersion": snap["versionId"]}, workspace_id="A")
                follow = await start({"objectId": second["id"]}, None)
                frame = pd.read_parquet(app.run_store.run_dir(follow["runId"]) / "tables" / "values.parquet")
                assert frame[frame.instrument == ids[0]].value.tolist() == [100,101,102,103,104,105]
                assert frame[frame.instrument == ids[1]].value.tolist() == [111,112]
                assert frame.symbol.nunique() == 2
        finally:
            await market.market.close()

    asyncio.run(scenario())


def test_mixed_timezone_portfolio_budgeting_is_symmetric_for_h1_and_h2():
    # 4 assets: CN0, CN1 close at 07:00 UTC; US0, US1 close at 20:00 UTC.
    bars, info = _make_bars_and_info(n_days=6, start="2024-01-02", cols=["CN0", "CN1", "US0", "US1"], freq="D")
    bars.loc[bars["column"].isin(["CN0", "CN1"]), ["closeAt", "knownAt"]] -= 13 * 3_600_000
    for inst in info["instruments"]:
        inst["calendarId"] = "XSHG" if inst["column"].startswith("CN") else "XNYS"
    info["calendars"] = {
        cal: {
            "sessions": {
                str(pd.Timestamp(t, unit="ms", tz="UTC").date()): [int(o), int(c)]
                for t, o, c in zip(sub["label"], sub["openAt"], sub["closeAt"], strict=True)
            }
        }
        for cal, col in (("XSHG", "CN0"), ("XNYS", "US0"))
        for sub in [bars[bars["column"] == col]]
    }

    # (a) holding=1, delay=1: Day 1 enters Cohort 0 @ 100; Day 2 rolls @ 100; Day 3 CN1 +10%, US1 +20%.
    # Both initial entry (Day 1) and steady-state roll (Day 2->Day 3) MUST give exact 50/50 split (G1=+15%, L/S=+7.5%).
    px_h1 = np.array([
        [100., 100., 100., 100.],  # Day 0 (signal)
        [100., 100., 100., 100.],  # Day 1 (Cohort 0 enters: CN1=0.5, US1=0.5)
        [100., 100., 100., 100.],  # Day 2 (Cohort 0 exits, Cohort 1 enters: CN1=0.5, US1=0.5)
        [100., 110., 100., 120.],  # Day 3 (Cohort 1 exits: G1 = 0.5*10% + 0.5*20% = 15%, LS = 7.5%)
        [100., 110., 100., 120.],  # Day 4
        [100., 110., 100., 120.],  # Day 5
    ])
    bars_h1 = bars.copy()
    bars_h1["close"] = px_h1.ravel()
    panel_h1 = SignalPanel.from_bars(bars_h1, info)
    scores = np.tile([0.0, 1.0, 0.0, 1.0], (6, 1))
    book_h1 = simulate(panel_h1, groups_for(scores, 2), count=2, holding=1, delay=1,
                       return_clock="close_to_close", cost_bps=0.0, borrow_pct=0.0)
    assert book_h1["groupReturns"][3, 1] == pytest.approx(0.15, abs=1e-12)
    assert book_h1["longShortNet"][3] == pytest.approx(0.075, abs=1e-12)
    assert book_h1["dailyTurnover"][1] == pytest.approx(1.0, abs=1e-12)

    # (b) holding=2, delay=1: Day 1 enters Cohort 0 (0.25 each), Day 2 enters Cohort 1 (0.25 each -> 0.50 each total).
    # Day 3 CN1 +10%, US1 +20% -> exact G1 = +15%, L/S = +7.5%!
    book_h2 = simulate(panel_h1, groups_for(scores, 2), count=2, holding=2, delay=1,
                       return_clock="close_to_close", cost_bps=0.0, borrow_pct=0.0)
    assert book_h2["dailyTurnover"][1] == pytest.approx(0.5, abs=1e-12)
    assert book_h2["dailyTurnover"][2] == pytest.approx(0.5, abs=1e-12)
    assert book_h2["groupReturns"][3, 1] == pytest.approx(0.15, abs=1e-12)
    assert book_h2["longShortNet"][3] == pytest.approx(0.075, abs=1e-12)


def test_cross_timezone_daily_signal_expiry_visible_on_earlier_market_and_negative_pos_safe():
    # Mixed US (21:00Z) + CN (07:00Z) daily panel over 5 trading days
    days = pd.bdate_range("2025-01-02", periods=5, tz="UTC")
    day_ms = days.as_unit("ns").asi8 // 1_000_000
    hour_ms = 3_600_000
    rows = []
    for d_ms, d in zip(day_ms, days, strict=True):
        iso = d.strftime("%Y-%m-%d")
        rows.append({"label": d_ms, "time": d_ms, "sessionDate": iso, "column": "CN", "instrumentId": "CN",
                     "openAt": d_ms + 1 * hour_ms, "closeAt": d_ms + 7 * hour_ms, "knownAt": d_ms + 7 * hour_ms,
                     "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0})
        rows.append({"label": d_ms, "time": d_ms, "sessionDate": iso, "column": "US", "instrumentId": "US",
                     "openAt": d_ms + 14 * hour_ms, "closeAt": d_ms + 21 * hour_ms, "knownAt": d_ms + 21 * hour_ms,
                     "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0})
    bars = pd.DataFrame(rows)
    info = {
        "timeframe": "1d",
        "instruments": [
            {"column": "CN", "instrumentId": "CN", "calendarId": "XSHG"},
            {"column": "US", "instrumentId": "US", "calendarId": "XNYS"},
        ],
        "calendars": {
            "XSHG": {"sessions": {d.strftime("%Y-%m-%d"): [int(m + 1 * hour_ms), int(m + 7 * hour_ms)] for m, d in zip(day_ms, days, strict=True)}},
            "XNYS": {"sessions": {d.strftime("%Y-%m-%d"): [int(m + 14 * hour_ms), int(m + 21 * hour_ms)] for m, d in zip(day_ms, days, strict=True)}},
        },
    }
    panel = SignalPanel.from_bars(bars, info)
    cn_exp = expiry_ms(panel, 0)
    us_exp = expiry_ms(panel, 1)
    # Day 0 signal becomes available at D0 21:00Z:
    # - US: usable at D0 21:00Z, expires at D1 21:00Z
    # - CN: usable at D1 07:00Z, expires at D2 07:00Z
    assert us_exp[0] == day_ms[1] + 21 * hour_ms
    assert cn_exp[0] == day_ms[2] + 7 * hour_ms

    # Publish Day 0 (score=10), omit Day 1 (missing score), publish Day 2 (score=30)
    pub = pd.DataFrame({
        "instrument": ["CN", "CN"],
        "availableAt": pd.to_datetime([panel.close_times[0], panel.close_times[2]], unit="ms", utc=True),
        "validUntil": pd.to_datetime([cn_exp[0], cn_exp[2]], unit="ms", utc=True),
        "value": [10.0, 30.0],
    })
    cn_decisions_ns = (day_ms[:4] + 7 * hour_ms) * 1_000_000
    avail_out = np.zeros((4, 1), dtype=np.int64)
    aligned = align_signal_values(pub, cn_decisions_ns, {"CN": 0}, 1, available_ns=avail_out)
    # D0: NaN (not yet known); D1: 10.0 (from D0); D2: NaN (D0 expired & D1 missing); D3: 30.0 (from D2)
    np.testing.assert_allclose(aligned[:, 0], [np.nan, 10.0, np.nan, 30.0], equal_nan=True)
    assert avail_out[0, 0] == 0

    # Intraday 1h panel where knownAt lags bar_close by 5 minutes: usable at next 1h bar close, expires at the one after
    h_start = pd.Timestamp("2025-01-02T14:00:00Z").as_unit("ns").value // 1_000_000
    h_rows = [
        {"label": h_start + k * hour_ms, "time": h_start + k * hour_ms, "sessionDate": "2025-01-02",
         "column": "US", "instrumentId": "US",
         "openAt": h_start + k * hour_ms, "closeAt": h_start + (k + 1) * hour_ms,
         "knownAt": h_start + (k + 1) * hour_ms + 300_000,
         "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 100.0, "mp": 1.0, "mv": 1.0}
        for k in range(4)
    ]
    h_info = {
        "timeframe": "1h",
        "instruments": [{"column": "US", "instrumentId": "US", "calendarId": "XNYS"}],
        "calendars": {"XNYS": {"sessions": {"2025-01-02": [int(h_start), int(h_start + 4 * hour_ms)]}}},
    }
    h_panel = SignalPanel.from_bars(pd.DataFrame(h_rows), h_info)
    h_exp = expiry_ms(h_panel, 0)
    # Bar 0 closes at 15:00, knownAt 15:05 -> first usable bar close is 16:00, expires at 17:00
    assert h_exp[0] == h_start + 3 * hour_ms


def test_panel_formula_optimized_exact_parity_with_staggered_actions():
    rng = np.random.default_rng(42)
    n_days, n_cols = 80, 12
    cols = [f"S{i:02d}" for i in range(n_cols)]
    bars, info = _make_bars_and_info(n_days=n_days, cols=cols, freq="D")
    # Inject staggered splits & dividends on distinct dates across columns plus NaN gaps and real turnover
    close_mat = 50.0 + np.cumsum(rng.normal(0.0, 0.8, (n_days, n_cols)), axis=0)
    vol_mat = rng.uniform(500.0, 2000.0, (n_days, n_cols))
    mp_mat = np.ones((n_days, n_cols))
    mv_mat = np.ones((n_days, n_cols))
    for j in range(1, n_cols):
        ex1 = 10 + j * 3
        ex2 = min(n_days - 5, ex1 + 25)
        mp_mat[:ex1, j] *= 0.5
        mv_mat[:ex1, j] *= 0.5
        mp_mat[:ex2, j] *= 0.96
    # Inject NaN gaps (including at lookback boundary!)
    close_mat[15, 2] = np.nan
    close_mat[30:32, 5] = np.nan
    bars["close"] = close_mat.ravel()
    bars["open"] = (close_mat * 0.995).ravel()
    bars["high"] = (close_mat * 1.015).ravel()
    bars["low"] = (close_mat * 0.985).ravel()
    bars["volume"] = vol_mat.ravel()
    bars["turnover"] = (close_mat * vol_mat * 1.002).ravel()
    bars["mp"] = mp_mat.ravel()
    bars["mv"] = mv_mat.ravel()

    industry = {c: f"G{i % 3}" for i, c in enumerate(cols)}
    shares = np.full((n_days, n_cols), 1_000_000.0)
    panel = SignalPanel.from_bars(bars, info, industry=industry, shares=shares, adjustment="split_dividend")

    def naive(expr: str) -> np.ndarray:
        return panel.on_prices(
            lambda b: formula.evaluate(expr, formula.Context(b.tables(), industry=b.industry, eligible=b.eligible)).to_numpy(dtype=float)
        )

    for expr in (
        "Mean($close, 10)",
        "Slope($close, 10)",
        "Corr($close, $volume, 10)",
        "Mean($vwap, 5)",
        "EMA($close, 8)",
        "CSRank(Mean($close, 10))",
        "Mean(CSRank($close), 5)",
        "Neutralize(Mean($close, 5), $industry, $size)",
        'ChangeInstrument("S01", Mean($close, 5))',
    ):
        np.testing.assert_allclose(panel.formula(expr), naive(expr), rtol=1e-11, atol=1e-11, equal_nan=True, err_msg=expr)


def test_parse_shares_extra_accepts_market_outstanding_and_ignores_float():
    from modules.quant.native.signal_engine.panel import parse_shares_extra

    dates = pd.date_range("2024-06-10", periods=3, freq="B", tz="UTC")
    extra = {
        "kind": "shares",
        "byInstrument": {
            "AAPL": [
                {"date": "2024-06-01", "knownAt": "2024-06-01", "shares": "15000000000", "kind": "outstanding"},
                {"date": "2024-06-01", "knownAt": "2024-06-01", "shares": "12000000000", "kind": "float"},
            ],
            "MSFT": [
                {"date": "2024-06-01", "knownAt": "2024-06-01", "shares": "7400000000", "kind": "total"},
            ],
        },
    }
    grid = parse_shares_extra(extra, dates, ["AAPL", "MSFT"])
    assert grid is not None
    assert grid.shape == (3, 2)
    np.testing.assert_allclose(grid[:, 0], 15_000_000_000.0)
    np.testing.assert_allclose(grid[:, 1], 7_400_000_000.0)
