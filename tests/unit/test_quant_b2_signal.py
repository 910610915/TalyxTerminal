"""Comprehensive Wave 2 B2b Signal Research tests covering C7, C8, Price Styles v1, and SignalAdapter."""
from __future__ import annotations

import asyncio
import math
from pathlib import Path

import numpy as np
import pandas as pd

from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.native import formula as F
from modules.quant.native import styles as S
from modules.quant.native.signal_engine import (
    ALPHA158_NAMES,
    MIN_NAMES,
    SignalPanel,
    WindowPreprocessor,
    assert_no_split_leakage,
    build_rolling_splits,
    check_signal_lookahead,
    compute_alpha158,
    evaluate_signal,
    generate_multi_factor,
    generate_tabular_ml,
)
from modules.quant.quant_api.research import ResearchData, alpha158
from tests.unit.test_quant_edit_protection import research


def _make_synthetic_panel(
    n_days: int = 260,
    n_stocks: int = 12,
    *,
    seed: int = 17,
    calendar_ids: list[str] | None = None,
    delisted_ms: list[int | None] | None = None,
    with_turnover: bool = True,
    with_industry: bool = True,
) -> SignalPanel:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2022-01-03", periods=n_days, tz="UTC")
    labels = dates.as_unit("ms").asi8
    open_times = labels + 9 * 3600 * 1000
    close_times = labels + 16 * 3600 * 1000
    cols = [f"S{i:02d}" for i in range(n_stocks)]
    rets = rng.normal(0.0004, 0.018, (n_days, n_stocks))
    close = 40.0 * np.exp(np.cumsum(rets, axis=0))
    open_ = close * np.exp(rng.normal(0.0, 0.004, (n_days, n_stocks)))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.008, (n_days, n_stocks))))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.008, (n_days, n_stocks))))
    volume = np.exp(rng.normal(13.0, 0.6, (n_days, n_stocks)))
    # Real turnover giving raw_vwap inside [low, high] and != close
    frac = rng.uniform(0.25, 0.75, (n_days, n_stocks))
    real_vwap = low + frac * (high - low)
    turnover = real_vwap * volume if with_turnover else np.full((n_days, n_stocks), np.nan)

    fields = {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "raw_open": open_.copy(),
        "raw_high": high.copy(),
        "raw_low": low.copy(),
        "raw_close": close.copy(),
        "raw_volume": volume.copy(),
        "turnover": turnover,
        "mp": np.ones((n_days, n_stocks)),
        "mv": np.ones((n_days, n_stocks)),
    }
    member = np.ones((n_days, n_stocks), dtype=bool)
    instruments = [
        {
            "instrumentId": f"US:{col}",
            "displaySymbol": col,
            "column": col,
            "assetClass": "equity",
            "calendarId": (calendar_ids[i] if calendar_ids else "XNYS"),
        }
        for i, col in enumerate(cols)
    ]
    info = {"timeframe": "1d", "annualization": 252, "instruments": instruments}
    industry = (
        pd.Series([["Tech", "Finance", "Health"][i % 3] for i in range(n_stocks)], index=cols)
        if with_industry
        else None
    )
    return SignalPanel(
        labels=labels,
        columns=cols,
        fields=fields,
        member=member,
        info=info,
        industry=industry,
        open_times=open_times,
        close_times=close_times,
        calendar_ids=calendar_ids,
        delisted_ms=delisted_ms,
    )


# ── C7: 47 Operators, Zero Catastrophic Cancellation, Alpha158 (157 cols), Real $vwap ──


def test_c7_47_operators_count_and_shifted_precision():
    """C7: Exact 47 operators, < 1e-9 accuracy on 1e6-shifted series, and explicit NaN/Rank/IdxMax semantics."""
    assert len(F.OPERATORS) == 47
    assert len(F.OPERATOR_NAMES) == 47

    rng = np.random.default_rng(7)
    base_x = rng.normal(0.0, 2.0, (90, 5))
    base_y = 0.7 * base_x + rng.normal(0.0, 1.2, (90, 5))
    shift_x = base_x + 1e6
    shift_y = base_y + 1e6

    # Verify shift-invariant rolling operators against exact unshifted reference (< 1e-9)
    for n in (5, 20):
        for fn in (F.op_std, F.op_var, F.op_skew, F.op_kurt, F.op_mad, F.op_slope, F.op_rsquare, F.op_resi):
            ref = fn(base_x, n)
            got = fn(shift_x, n)
            err = float(np.nanmax(np.abs(ref - got)))
            assert err < 1e-9, f"{fn.__name__}(n={n}) failed 1e6 shift: err={err}"
        for fn2 in (F.op_cov, F.op_corr):
            ref2 = fn2(base_x, base_y, n)
            got2 = fn2(shift_x, shift_y, n)
            err2 = float(np.nanmax(np.abs(ref2 - got2)))
            assert err2 < 1e-9, f"{fn2.__name__}(n={n}) failed 1e6 shift: err={err2}"

    # Verify shift-equivariant operators: Mean, Sum, Max, Min, Med, Quantile, EMA, WMA
    for n in (5, 15):
        assert np.nanmax(np.abs((F.op_mean(shift_x, n) - 1e6) - F.op_mean(base_x, n))) < 1e-9
        assert np.nanmax(np.abs((F.op_max(shift_x, n) - 1e6) - F.op_max(base_x, n))) < 1e-9
        assert np.nanmax(np.abs((F.op_min(shift_x, n) - 1e6) - F.op_min(base_x, n))) < 1e-9
        assert np.nanmax(np.abs((F.op_med(shift_x, n) - 1e6) - F.op_med(base_x, n))) < 1e-9
        assert np.nanmax(np.abs((F.op_quantile(shift_x, n, 0.8) - 1e6) - F.op_quantile(base_x, n, 0.8))) < 1e-9
        assert np.nanmax(np.abs((F.op_ema(shift_x, n) - 1e6) - F.op_ema(base_x, n))) < 1e-9
        assert np.nanmax(np.abs((F.op_wma(shift_x, n) - 1e6) - F.op_wma(base_x, n))) < 1e-9
        # Verify WMA fixes Qlib double-division bug: WMA of constant c == c!
        const_arr = np.full((30, 2), 42.5)
        assert np.allclose(F.op_wma(const_arr, n), 42.5, atol=1e-12)

    # Verify Delta, Ref, Count & min_periods
    assert np.nanmax(np.abs(F.op_delta(shift_x, 5) - F.op_delta(base_x, 5))) < 1e-9
    assert np.nanmax(np.abs((F.op_ref(shift_x, 3) - 1e6) - F.op_ref(base_x, 3))) < 1e-9
    with_nan = base_x.copy()
    with_nan[10, 0] = np.nan
    assert F.op_count(with_nan, 5)[10, 0] == 4.0
    assert np.isnan(F.op_std(base_x, 5, min_periods=2)[0, 0])
    assert np.isfinite(F.op_std(base_x, 5, min_periods=2)[1, 0])
    assert np.isnan(F.op_skew(base_x, 5)[1, 0])
    assert np.isnan(F.op_kurt(base_x, 5)[2, 0])

    # Verify Rank in [0, 1], IdxMax/IdxMin 0-based offset from today, and NaN when today is NaN
    seq = np.array([[10.0], [30.0], [20.0], [np.nan], [25.0], [5.0]])
    rk = F.op_rank(seq, 3)
    assert np.all((rk[np.isfinite(rk)] >= 0.0) & (rk[np.isfinite(rk)] <= 1.0))
    assert np.isnan(rk[3, 0])
    imax = F.op_idxmax(seq, 3)
    imin = F.op_idxmin(seq, 3)
    assert imax[1, 0] == 0.0  # today (30) is max -> offset 0
    assert imax[2, 0] == 1.0  # yesterday (30) was max -> offset 1
    assert np.isnan(imax[3, 0])  # today is NaN -> MUST be NaN
    assert np.isnan(imin[3, 0])
    assert imin[5, 0] == 0.0  # today (5) is min -> offset 0

    # Verify future negative lag is rejected
    err = F.check("Ref($close, -1)")
    assert err is not None and err["kind"] == "future"


def test_c7_alpha158_fixed_157_columns_no_vwap0():
    """C7: Alpha158 permanently has 157 columns (VWAP0 excluded) and matches ResearchData wrapper."""
    assert len(ALPHA158_NAMES) == 157
    assert "VWAP0" not in ALPHA158_NAMES

    panel = _make_synthetic_panel(n_days=90, n_stocks=6)
    feats = compute_alpha158(
        panel.fields["open"],
        panel.fields["high"],
        panel.fields["low"],
        panel.fields["close"],
        panel.fields["volume"],
    )
    assert len(feats) == 157
    assert "VWAP0" not in feats
    assert tuple(feats.keys()) == ALPHA158_NAMES
    # After 60-day warmup, features should be finite
    for name, arr in feats.items():
        assert arr.shape == (90, 6), name
        assert np.isfinite(arr[-1]).all(), f"{name} had non-finite tail values"


def test_c7_real_vwap_guards_and_never_hlc3():
    """C7: Real $vwap formula + strict NaN guards for missing turnover, Gate spot degenerate, and out-of-[low,high]."""
    n_days, n_cols = 20, 4
    low = np.full((n_days, n_cols), 95.0)
    high = np.full((n_days, n_cols), 105.0)
    close = np.full((n_days, n_cols), 100.0)
    adj_close = close * 0.5  # e.g. 2:1 adjustment multiplier
    volume = np.full((n_days, n_cols), 1000.0)
    turnover = np.full((n_days, n_cols), np.nan)

    # Col 0: valid real turnover (raw_vwap = 101.25 inside [95, 105], distinct from close=100)
    turnover[:, 0] = 101.25 * volume[:, 0]
    # Col 1: missing turnover (e.g. Sina / Yahoo / crypto REST) -> MUST be NaN, NEVER (H+L+C)/3 = 100
    turnover[:, 1] = np.nan
    # Col 2: Gate spot degenerate (turnover == volume * close exactly on every bar with high > low) -> MUST be NaN
    turnover[:, 2] = 100.0 * volume[:, 2]
    # Col 3: corrupt turnover implying raw_vwap = 120.0 > raw_high=105.0 -> MUST be NaN
    turnover[:, 3] = 120.0 * volume[:, 3]

    vwap = F.compute_real_vwap(
        turnover,
        volume,
        close,
        low,
        high,
        adj_close,
        venue_ids=["CN", "CN", "GATE", "US"],
        asset_classes=["equity", "equity", "crypto", "equity"],
    )
    assert np.allclose(vwap[:, 0], 101.25 * 0.5, atol=1e-12)
    assert np.isnan(vwap[:, 1]).all()
    assert np.isnan(vwap[:, 2]).all()
    assert np.isnan(vwap[:, 3]).all()


def test_unified_price_styles_v1_no_financial_stubs_and_member_masked():
    """Price Styles v1: 7 styles only (5 financial stubs removed), member-masked, zero-cancellation."""
    defs_no_shares = S.definitions(shares=False)
    assert len(defs_no_shares) == 7
    assert all(d["family"] == "price" for d in defs_no_shares)
    size_def = next(d for d in defs_no_shares if d["style"] == "Size")
    assert size_def.get("proxy") is True
    assert "proxy" in size_def["measuredAs"].lower()

    panel = _make_synthetic_panel(n_days=280, n_stocks=8)
    # Mask stock 7 out of member on last 20 days; verify its styles are NaN there
    panel.member[-20:, 7] = False
    st = S.price_styles(panel)
    assert set(st.keys()) == set(S.STYLE_NAMES)
    for arr in st.values():
        assert np.isnan(arr[-20:, 7]).all()
    assert np.isfinite(st["Momentum"][-1, :7]).all()
    assert np.isfinite(st["Beta"][-1, :7]).all()


# ── C8: Multi-Factor 4 Rules, Return Clock, min_names=3 & 3 Day Counts, Tabular ML Splits ──


def test_c8_multifactor_4_rules_strict_lag_negative_ic_l1_and_coverage():
    """C8: Multi-factor strict lag t-(delay+holding), negative IC flip vs max(0), sum(|w|)=1, partial missingness."""
    panel = _make_synthetic_panel(n_days=140, n_stocks=10, seed=99)
    eligible = np.ones(panel.shape, dtype=bool)
    delay, holding = 1, 5
    fwd, _, _ = panel.forward_returns(holding=holding, delay=delay, return_clock="close_to_close")

    rng = np.random.default_rng(101)
    # Factor A: positively correlated with fwd; Factor B: negatively correlated with fwd
    noise_a = rng.normal(0.0, 0.02, panel.shape)
    noise_b = rng.normal(0.0, 0.02, panel.shape)
    f_pos = np.where(np.isfinite(fwd), fwd + noise_a, noise_a)
    f_neg = np.where(np.isfinite(fwd), -fwd + noise_b, noise_b)
    f_mid = rng.normal(0.0, 1.0, panel.shape)

    # 1. Verify strict anti-leakage lag t - (delay + holding):
    # Perturbing forward returns at s > t0 - (delay + holding) must NOT change weights or signal at t0!
    t0 = 100
    res_orig = generate_multi_factor(
        panel,
        {"A": f_pos, "B": f_neg, "C": f_mid},
        fwd,
        eligible,
        delay=delay,
        holding=holding,
        weighting="rolling_ic",
        window=40,
        min_valid_days=15,
        negative_ic="allow_flip",
        min_coverage=0.5,
    )
    fwd_perturbed = fwd.copy()
    # Corrupt returns inside the unsettled gap (t0 - lag + 1 .. t0) and future (> t0)
    fwd_perturbed[t0 - (delay + holding) + 1:] *= -50.0
    res_pert = generate_multi_factor(
        panel,
        {"A": f_pos, "B": f_neg, "C": f_mid},
        fwd_perturbed,
        eligible,
        delay=delay,
        holding=holding,
        weighting="rolling_ic",
        window=40,
        min_valid_days=15,
        negative_ic="allow_flip",
        min_coverage=0.5,
    )
    assert np.allclose(res_orig["weights"][t0], res_pert["weights"][t0], atol=1e-12)
    assert np.allclose(res_orig["signal"][t0], res_pert["signal"][t0], equal_nan=True, atol=1e-12)

    # 2. Verify allow_flip keeps negative weight for f_neg and L1 normalization sum(|w|) == 1
    w_t0 = res_orig["weights"][t0]
    assert w_t0[0] > 0.0 and w_t0[1] < 0.0
    assert math.isclose(float(np.abs(w_t0).sum()), 1.0, abs_tol=1e-12)

    # 3. Verify clip_zero sets negative IC weight to 0.0 and still L1-normalizes to 1.0
    res_clip = generate_multi_factor(
        panel,
        {"A": f_pos, "B": f_neg},
        fwd,
        eligible,
        delay=delay,
        holding=holding,
        weighting="rolling_ic",
        window=40,
        min_valid_days=15,
        negative_ic="clip_zero",
        min_coverage=0.5,
    )
    assert res_clip["weights"][t0, 1] == 0.0
    assert math.isclose(res_clip["weights"][t0, 0], 1.0, abs_tol=1e-12)

    # 4. Verify partial missingness re-normalization and NaN below min_coverage threshold
    # Give distinct cross-sectional values so zscore is well-defined; turn off pre_scale to check exact arithmetic
    f1_raw = np.tile(np.arange(10, dtype=float), (panel.shape[0], 1))
    f2_raw = np.tile(np.arange(10, dtype=float) * 2.0, (panel.shape[0], 1))
    f3_raw = np.tile(np.arange(10, dtype=float) * 3.0, (panel.shape[0], 1))
    # On bar 80, stock 0 misses f3 (2/3 = 0.667 >= 0.6 -> re-normalized mean of f1 & f2)
    f3_raw[80, 0] = np.nan
    # On bar 80, stock 1 misses f2 and f3 (1/3 = 0.333 < 0.6 -> MUST be NaN)
    f2_raw[80, 1] = np.nan
    f3_raw[80, 1] = np.nan
    res_cov = generate_multi_factor(
        panel,
        {"F1": f1_raw, "F2": f2_raw, "F3": f3_raw},
        fwd,
        eligible,
        weighting="equal",
        min_coverage=0.6,
        pre_extremes="none",
        pre_scale="none",
    )
    assert math.isclose(res_cov["signal"][80, 0], 0.5 * (f1_raw[80, 0] + f2_raw[80, 0]), abs_tol=1e-12)
    assert np.isnan(res_cov["signal"][80, 1])
    assert len(res_cov["correlationMatrix"]["names"]) == 3


def test_c8_return_clocks_min_names_3_day_counts_and_constant_notice():
    """C8: close_to_close vs next_open_to_next_open, min_names=3 shared by chart & table, 3 day counts + constant notice."""
    panel = _make_synthetic_panel(n_days=80, n_stocks=8, seed=21)
    fwd_c2c, _, _ = panel.forward_returns(holding=5, delay=1, return_clock="close_to_close")
    fwd_o2o, _, _ = panel.forward_returns(holding=5, delay=1, return_clock="next_open_to_next_open")
    # Distinct clocks produce distinct returns
    assert not np.allclose(fwd_c2c[:50], fwd_o2o[:50], equal_nan=True)

    # Craft a signal with:
    # - day 10: only 2 valid names (< min_names=3 -> IC must be NaN)
    # - day 11: 8 valid names, ALL identical constant value 1.0 -> constantPredictionDays == 1 + notice
    # - days 20..59: normal distinct cross-sectional signals (40 valid IC days)
    sig = np.full(panel.shape, np.nan)
    sig[10, :2] = [1.0, 2.0]
    sig[11, :] = 1.0
    rng = np.random.default_rng(5)
    sig[20:60, :] = rng.normal(0.0, 1.0, (40, 8))

    ev = evaluate_signal(panel, sig, fwd_c2c, holding=5, delay=1, return_clock="close_to_close")
    m = ev["metrics"]
    ic_tab = ev["tabs"]["ic"]

    assert m["minNames"] == MIN_NAMES == 3
    assert ic_tab["minNames"] == 3
    assert m["predictedDays"] == 42
    assert m["labelledDays"] == 74  # 80 - (delay=1 + holding=5)
    assert m["validIcDays"] == 40
    assert m["constantPredictionDays"] == 1
    assert ic_tab["constantDayNotice"] is not None
    # IC chart and table share the exact same daily series with NaN on day 10 (<3 names) and day 11 (constant)
    assert ic_tab["dailyIc"][10] is None
    assert ic_tab["dailyIc"][11] is None
    assert sum(1 for v in ic_tab["dailyIc"] if v is not None) == m["validIcDays"] == 40
    # Formula/plain mode has exact 6 common tabs (no 7th 'windows' tab)
    assert set(ev["tabs"].keys()) == {"returns", "ic", "turnover", "industrySize", "styles", "overlay"}


def test_c8_calendar_isolation_delisting_and_stale_removal():
    """Per-symbol calendarId suspension isolation, delisting last-close settlement, >=20d stale removal."""
    cals = ["XNYS", "XNYS", "XNYS", "XSHG", "XSHG", "XSHG"]
    base = _make_synthetic_panel(n_days=60, n_stocks=6, calendar_ids=cals, seed=33)
    # Day 15: US market holiday -> all XNYS stocks have NaN close, XSHG trades normally
    base.fields["close"][15, :3] = np.nan
    # Stock 3 (XSHG) delists at bar 30
    delist_ts = int(base.close_times[30])
    # Stock 4 (XSHG) permanently stops updating for >= 20 trading days starting bar 25 (no delistedAt)
    base.fields["close"][25:, 4] = np.nan

    panel = SignalPanel(
        labels=base.labels,
        columns=base.columns,
        fields=base.fields,
        member=np.ones(base.shape, dtype=bool),
        info=base.info,
        open_times=base.open_times,
        close_times=base.close_times,
        calendar_ids=cals,
        delisted_ms=[None, None, None, delist_ts, None, None],
    )
    # Delisted stock 3 immediately removed from member after bar 30
    assert bool(panel.member[30, 3]) is True
    assert bool(panel.member[31:, 3].any()) is False
    # Stale stock 4 removed after 20 missing trading days on its own calendar
    assert "S04" in panel.stale_removed
    assert bool(panel.member[-1, 4]) is False

    # On day 15 (US holiday), XNYS stocks must NOT be flagged reason=2 (halted on own calendar)
    _, reasons = panel.filter_mask(filter_halted=True, new_listing_days=0, illiquid_percentile=0.0)
    assert not (reasons[15, :3] == 2).any()


def test_c8_tabular_ml_timestamp_split_and_training_only_preprocessing():
    """C8: Timestamp-enforced rolling split & preprocessing strictly fit on training window only (native LightGBM/Ridge)."""
    panel = _make_synthetic_panel(n_days=220, n_stocks=10, seed=77)
    eligible = np.ones(panel.shape, dtype=bool)
    fwd, dec, stl = panel.forward_returns(holding=5, delay=1, return_clock="close_to_close")

    splits = build_rolling_splits(dec, stl, train_bars=80, val_bars=20, test_bars=20, step_bars=20)
    assert len(splits) >= 4
    for sp in splits:
        assert_no_split_leakage(sp, dec, stl)
        assert sp.train_max_settlement <= sp.val_first_decision
        assert sp.val_max_settlement <= sp.test_first_decision

    # Verify WindowPreprocessor strictly ignores test-set outliers
    rng = np.random.default_rng(11)
    x_tr = rng.normal(0.0, 1.0, (200, 4))
    x_te = rng.normal(0.0, 1.0, (50, 4))
    prep = WindowPreprocessor().fit(x_tr)
    med_before = prep.medians_.copy()
    x_te_out = prep.transform(x_te)
    x_te_wild = x_te.copy()
    x_te_wild[0, :] = 1e9
    x_te_wild_out = prep.transform(x_te_wild)
    assert np.allclose(prep.medians_, med_before)
    assert np.allclose(x_te_out[1:], x_te_wild_out[1:], atol=1e-12)

    # End-to-end native LightGBM + conditional 7th 'windows' tab
    ml = generate_tabular_ml(
        panel,
        fwd,
        dec,
        stl,
        eligible,
        algorithm="lightgbm",
        feature_set="alpha158",
        only_columns=["KMID", "KLEN", "ROC5", "MA5", "STD5", "RANK5"],
        train_bars=80,
        val_bars=20,
        test_bars=20,
        hyperparams={"n_estimators": 20, "n_jobs": 2},
    )
    assert len(ml["windows"]) >= 4
    assert len(ml["featureImportance"]) == 6
    ev = evaluate_signal(panel, ml["signal"], fwd, holding=5, delay=1, generator_extra=ml)
    assert "windows" in ev["tabs"]
    assert len(ev["tabs"]["windows"]["windows"]) == len(ml["windows"])


def test_signal_code_lookahead_check_and_adapter_end_to_end(tmp_path: Path):
    """Signal code on-demand lookahead check + SignalAdapter end-to-end start_run / analyze_run / chartLayer."""
    panel = _make_synthetic_panel(n_days=100, n_stocks=6, seed=12)

    causal_code = """
def compute(data):
    return data.close.pct_change(5)
"""
    leaking_code = """
def compute(data):
    # Deliberate lookahead: subtracts full-sample mean and peeks forward 1 bar
    return data.close.shift(-1) / data.close - 1.0
"""
    clean_badge = check_signal_lookahead(causal_code, panel)
    assert clean_badge["status"] == "clean" and clean_badge["leaked"] is False

    leak_badge = check_signal_lookahead(leaking_code, panel)
    assert leak_badge["status"] == "leak_detected" and leak_badge["leaked"] is True
    assert len(leak_badge["offendingDays"]) > 0

    # Verify SignalAdapter options, formula validation, and non-stock chartLayer normalization
    adapter = SignalAdapter()
    opts = asyncio.run(adapter.read_options({"mode": "formula"}, None))
    assert len(opts["operators"]) == 47
    assert opts["alpha158Count"] == 157
    assert opts["minNames"] == 3

    bad_mode = asyncio.run(adapter.validate_object("formula", {"formula": "Ref($close, -2)"}, None, None))
    assert bad_mode["valid"] is False

    # End-to-end SignalAdapter run using local frozen bars in DataFreezeStore
    with research(tmp_path) as svc:
        _exercise_signal_run(panel, svc, adapter)


def _exercise_signal_run(panel, svc, adapter):
    run_store, freeze_store = svc.run_store, svc.freeze_store
    # Materialize frozen bars directly
    rows = []
    for t_i, lbl in enumerate(panel.labels):
        for c_i, col in enumerate(panel.columns):
            rows.append({
                "time": int(panel.open_times[t_i]),
                "closeAt": int(panel.close_times[t_i]),
                "knownAt": int(panel.close_times[t_i]),
                "label": int(lbl),
                "column": col,
                "instrumentId": f"US:{col}",
                "open": float(panel.fields["open"][t_i, c_i]),
                "high": float(panel.fields["high"][t_i, c_i]),
                "low": float(panel.fields["low"][t_i, c_i]),
                "close": float(panel.fields["close"][t_i, c_i]),
                "volume": float(panel.fields["volume"][t_i, c_i]),
                "turnover": float(panel.fields["turnover"][t_i, c_i]),
                "mp": 1.0,
                "mv": 1.0,
            })
    bars_df = pd.DataFrame(rows)
    from tests.unit.quant_clocks import clock_from_bars
    bars_df["openAt"] = bars_df["time"]
    bars_df["sessionDate"] = pd.to_datetime(bars_df["label"], unit="ms").dt.strftime("%Y-%m-%d")
    panel.info["calendars"] = {cal: clock_from_bars(bars_df) for cal in panel.calendar_ids}
    committed = freeze_store.write_freeze(
        fingerprint_payload={"test": "sig_e2e"},
        timeframe="1d",
        start_date="2022-01-03",
        end_date="2022-05-20",
        bars=bars_df,
        info={**panel.info, "coverage": {"requested": 6, "used": 6, "droppedTotal": 0, "droppedSample": [], "start": "2022-01-03", "end": "2022-05-20"}},
    )

    obj = {
        "id": "sig_test1",
        "kind": "signal",
        "mode": "formula",
        "name": "Mom5",
        "workspaceId": "ws1",
        "settings": {
            "mode": "formula",
            "formula": "CSRank($close / Ref($close, 5) - 1)",
            "freezeId": committed["freezeId"],
            "data": {"timeframe": "1d", "start": "2022-01-03"},
            "run": {"returnClock": "close_to_close", "holding": 5, "delay": 1, "filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
        },
    }
    res = asyncio.run(adapter.start_run("single", {"objectId": obj["id"]}, obj, svc, None))
    assert res["state"] == "completed"
    assert "rankIc" in res["metrics"]
    assert res["summary"] is not None

    # Publish snapshot from run
    pub = asyncio.run(adapter.publish_from_run(run_store.get(res["runId"]), {"name": "mom5_snap"}, svc))
    assert pub["kind"] == "signal" and pub["rowCount"] > 0

    # Chart layer for crypto instrument normalizes adjustment to "raw"
    crypto_run = {
        **run_store.get(res["runId"]),
        "symbols": {"instruments": [{"instrumentId": "CRYPTO:BTCUSDT", "displaySymbol": "BTCUSDT", "column": "S00", "assetClass": "crypto"}]},
    }
    chart = asyncio.run(adapter.build_chart_layer(crypto_run, {"chartAdjustment": "split_dividend"}, svc))
    assert chart["data"]["adjustment"] == "raw"
    assert chart["data"]["adjustmentNormalized"] is True

    # ResearchData alpha158 helper check
    rd = ResearchData(bars_df, panel.info)
    a158_frames = alpha158(rd, only=["KMID", "ROC5"])
    assert set(a158_frames.keys()) == {"KMID", "ROC5"}
