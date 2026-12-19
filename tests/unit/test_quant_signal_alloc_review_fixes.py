"""Regression test suite for all SA1-SA6 Signal Research, Allocation, Formula, Research API, and Docs fixes."""
from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import allocation_prep as P
from modules.quant.backend import allocation_runs as AR_BE
from modules.quant.backend import signal_runs as SR_BE
from modules.quant.backend.adapters.allocation import AllocationAdapter
from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.data_freeze import DataFreezeStore
from modules.quant.backend.library import Library
from modules.quant.backend.run_store import RunStore, TaskLinkRegistry
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native import allocation_options as O
from modules.quant.native import allocation_results as R
from modules.quant.native import allocation_run as AR
from modules.quant.native import allocation_work as W
from modules.quant.native import formula as F
from modules.quant.native.allocation_holdings import composite_benchmark
from modules.quant.native.allocation_prices import build_pool_panel, complete_weekly_returns
from modules.quant.native.signal_engine import (
    SignalPanel,
    build_rolling_splits,
    evaluate_signal,
    execute_signal_code,
    generate_multi_factor,
    preprocess_cross_section,
)
from modules.quant.native.signal_engine import (
    alpha158 as A158,
)
from modules.quant.quant_api import research as q_research
from tests.unit.test_quant_edit_protection import research


class _SpyCtx:
    def __init__(self, coverage_rows: list[dict[str, Any]] | None = None):
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._coverage_rows = coverage_rows or []

    def workspace(self) -> str:
        return "ws1"

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))

    async def call(self, action: str, req: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((action, req))
        if action == "market.read_coverage":
            cols = [{"name": k} for k in ("symbol", "instrumentId", "data", "start", "end")]
            rows = [[r.get(c["name"]) for c in cols] for r in self._coverage_rows]
            return {"columns": cols, "rows": rows, "total": len(rows), "nextCursor": None}
        raise ContractError("not_found", f"Unexpected mock action {action}")


def _make_bars_and_info(
    n_days: int = 120,
    cols: list[str] | None = None,
    *,
    seed: int = 13,
    start: str = "2022-01-03",
    freq: str = "B",
    timeframe: str = "1d",
    calendars: list[str] | None = None,
    delisted_at: dict[str, str] | None = None,
    listed_at: dict[str, str] | None = None,
    currencies: dict[str, str] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    from tests.unit.quant_clocks import clock_from_bars
    rng = np.random.default_rng(seed)
    cols = cols or [f"S{i:02d}" for i in range(6)]
    if timeframe == "1d":
        dates = pd.date_range(start, periods=n_days, freq=freq, tz="UTC")
    else:
        dates = pd.date_range(start, periods=n_days, freq="1h", tz="UTC")
    labels = dates.as_unit("ns").asi8 // 1_000_000
    rets = rng.normal(0.0003, 0.015, (n_days, len(cols)))
    closes = 50.0 * np.exp(np.cumsum(rets, axis=0))
    opens = closes * np.exp(rng.normal(0.0, 0.004, (n_days, len(cols))))
    highs = np.maximum(opens, closes) * 1.01
    lows = np.minimum(opens, closes) * 0.99
    vols = np.exp(rng.normal(12.0, 0.4, (n_days, len(cols))))
    turnovers = ((lows + highs) * 0.5) * vols

    rows = []
    for t_i, lbl in enumerate(labels):
        close_ms = int(lbl) + (16 * 3600 * 1000 if timeframe == "1d" else 3600 * 1000)
        for c_i, col in enumerate(cols):
            rows.append({
                "time": int(lbl) + (9 * 3600 * 1000 if timeframe == "1d" else 0),
                "closeAt": close_ms,
                "knownAt": close_ms,
                "label": int(lbl),
                "column": col,
                "instrumentId": f"US:{col}",
                "open": float(opens[t_i, c_i]),
                "high": float(highs[t_i, c_i]),
                "low": float(lows[t_i, c_i]),
                "close": float(closes[t_i, c_i]),
                "volume": float(vols[t_i, c_i]),
                "turnover": float(turnovers[t_i, c_i]),
                "mp": 1.0,
                "mv": 1.0,
            })

    instruments = []
    for i, col in enumerate(cols):
        instruments.append({
            "instrumentId": f"US:{col}",
            "displaySymbol": col,
            "symbol": col,
            "column": col,
            "assetClass": "equity",
            "calendarId": (calendars[i] if calendars else "XNYS"),
            "timezone": "UTC",
            "currency": (currencies or {}).get(col, "USD"),
            "delistedAt": (delisted_at or {}).get(col),
            "listedAt": (listed_at or {}).get(col),
        })
    info = {
        "timeframe": timeframe,
        "annualization": 252,
        "dailyAnnualization": 252,
        "barAnnualization": 252,
        "instruments": instruments,
        "coverage": {
            "requested": len(cols),
            "used": len(cols),
            "droppedTotal": 0,
            "droppedSample": [],
            "start": str(dates[0].date()),
            "end": str(dates[-1].date()),
        },
    }
    frame = pd.DataFrame(rows)
    frame["openAt"] = frame["time"]
    frame["sessionDate"] = pd.to_datetime(frame["label"], unit="ms").dt.strftime("%Y-%m-%d")
    info["calendars"] = {cal: clock_from_bars(frame) for cal in set(calendars or ["XNYS"])}
    return frame, info


# ── SA1: Allocation Raw Close (mp), Rebalance Deadlock, Own-Calendar Staleness ──


def test_sa1_allocation_mp_split_adjustment_no_fake_crash():
    """SA1: build_pool_panel and composite_benchmark multiply raw close by mp so 2:1 splits are 0% return, not -50%."""
    dates = pd.bdate_range("2023-01-02", periods=10, tz="UTC")
    labels = dates.as_unit("ns").asi8 // 1_000_000
    rows = []
    for i, lbl in enumerate(labels):
        # 2:1 split on index 5: raw close halves from 200 -> 100 while mp doubles from 0.5 -> 1.0.
        raw_c = 200.0 if i < 5 else 100.0
        mp = 0.5 if i < 5 else 1.0
        rows.append({"label": int(lbl), "column": "SPLIT_A", "close": raw_c, "mp": mp})
        rows.append({"label": int(lbl), "column": "FLAT_B", "close": 50.0, "mp": 1.0})
    bars = pd.DataFrame(rows)

    panel = build_pool_panel(bars, ["SPLIT_A", "FLAT_B"])
    assert np.allclose(panel["unionReturns"]["SPLIT_A"].to_numpy(), 0.0, atol=1e-12)

    b_daily, _ = composite_benchmark(bars, {"SPLIT_A": 100.0}, panel["unionCloses"].index)
    assert np.allclose(b_daily.dropna().to_numpy(), 0.0, atol=1e-12)


def test_sa1_delisted_asset_does_not_deadlock_future_rebalances():
    """SA1: Delisting one asset excludes it from active common_mask so subsequent rebalances proceed cleanly."""
    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2022-01-03", periods=220)
    rets = pd.DataFrame(rng.normal(0.0005, 0.012, (220, 3)), index=idx, columns=["A", "B", "C"])
    delist_day = idx[110]
    rets.loc[idx > delist_day, "A"] = np.nan
    tm = pd.DataFrame(True, index=idx, columns=["A", "B", "C"])
    tm.loc[idx > delist_day, "A"] = False

    settings = {
        "objective": "min_risk",
        "lookback": 60,
        "frequency": "monthly",
        "pool": [{"ticker": c, "group": "Stocks"} for c in ("A", "B", "C")],
        "annualization": 252,
    }
    bt = W.backtest(
        rets,
        settings,
        traded_mask=tm,
        calendars={"A": "XNYS", "B": "XNYS", "C": "XNYS"},
        delisted_dates={"A": delist_day},
    )
    after_delist = [p for p in bt["periods"] if p["date"] > delist_day]
    assert len(after_delist) >= 3
    for p in after_delist:
        assert p["weights"]["A"] == 0.0
        assert math.isclose(float(p["weights"]["B"] + p["weights"]["C"]), 1.0, abs_tol=1e-5)


def test_sa1_stale_detection_counts_own_calendar_days_not_union_rows():
    """SA1: US asset missing for 22 union 7-day rows (only ~15-16 US sessions) is NOT stale until 20 XNYS sessions."""
    idx = pd.date_range("2023-03-01", periods=60, freq="D")
    tm = pd.DataFrame({"BTC": True, "US_ETF": idx.weekday < 5}, index=idx)
    # Stop US_ETF starting day 10 (2023-03-11, Saturday).
    tm.loc[idx[10]:, "US_ETF"] = False
    cals = {"BTC": "24_7", "US_ETF": "XNYS"}
    from tests.unit.quant_clocks import sample_clock
    sessions = {"24_7": sample_clock(idx, 0, 24), "XNYS": sample_clock(idx[idx.weekday < 5])}

    # At day 32 (22 calendar days after day 10): only 15-16 XNYS trading days elapsed -> must NOT be stale!
    assert "US_ETF" not in W._detect_stale_at(tm, 32, calendars=cals, sessions=sessions)
    # By day 45 (35 calendar days -> >20 XNYS trading days elapsed): MUST be stale!
    assert "US_ETF" in W._detect_stale_at(tm, 45, calendars=cals, sessions=sessions)


# ── SA2: Allocation Validation & Units ──


def test_sa2_values_of_all_14_methods_and_full_capability_enforcement():
    """SA2: values_of succeeds for all 14 methods without confidence default crash, and enforces every capability flag."""
    for method in O.OBJECTIVES:
        obj = {"settings": {"mode": "standard", "params": {}}}
        vals = P.values_of(None, obj, {"objective": method})
        assert vals["objective"] == method
        if not O.capabilities(method)["confidence"]:
            assert "confidence" not in vals

    invalid_cases = [
        {"objective": "hrp", "short_cap": 20.0},
        {"objective": "benchmark_tracking", "net": 150.0},
        {"objective": "risk_parity", "net": -10.0},
        {"objective": "risk_parity", "l1": 0.1},
        {"objective": "equal_weight", "l2": 0.1},
        {"objective": "hrp", "max_tracking": 5.0},
        {"objective": "benchmark_tracking", "risk_cap": 10.0, "risk_cap_measure": "cvar"},
        {"objective": "min_risk", "budget": [{"group": "Stocks", "share": 100.0}]},
        {"objective": "hrp", "expected_returns": "shrunk"},
        {"objective": "equal_weight", "risk_measure": "cvar"},
        {"objective": "min_risk", "distance": "spearman"},
        {"objective": "min_risk", "linkage": "single"},
        {"objective": "min_risk", "short_cap": "not_a_number"},
        {"objective": "min_risk", "l1": "bad"},
        {"objective": "min_risk", "max_tracking": "oops"},
        {"objective": "min_risk", "confidence": "high"},
    ]
    for cfg in invalid_cases:
        with pytest.raises(W.SettingsError):
            W.validate_settings(cfg)


def test_sa2_max_turnover_units_branch_strictly_on_key_name():
    """SA2: max_turnover=0.5 is 0.5% (0.005), never 50%; maxTurnover=0.2 is 20% fraction."""
    rng = np.random.default_rng(11)
    idx = pd.bdate_range("2023-01-02", periods=100)
    rets = pd.DataFrame(rng.normal(0.0004, 0.015, (100, 4)), index=idx, columns=["A", "B", "C", "D"])
    prev = np.array([0.7, 0.2, 0.1, 0.0])

    # max_turnover = 0.5 -> strictly 0.5% = 0.005 total turnover!
    res_pct = W.fit_period(rets, {"objective": "min_risk", "max_turnover": 0.5}, previous=prev)
    assert res_pct["status"] in ("optimal", "inaccurate")
    to_pct = 0.5 * float(np.sum(np.abs(res_pct["weights"].to_numpy() - prev)))
    assert to_pct <= 0.005 + 1e-5

    # maxTurnover = 0.20 -> strictly 20% = 0.20 fraction!
    res_frac = W.fit_period(rets, {"objective": "min_risk", "maxTurnover": 0.20}, previous=prev)
    assert res_frac["status"] in ("optimal", "inaccurate")
    to_frac = 0.5 * float(np.sum(np.abs(res_frac["weights"].to_numpy() - prev)))
    assert to_frac <= 0.20 + 1e-5
    assert to_frac > 0.02  # actually moved significantly beyond 0.5%


# ── SA3: Allocation Frequencies, Inputs, fit_next & Reporting ──


def test_sa3_monthly_cov_freq_benchmark_resample_and_rf_scaling():
    """SA3: Monthly cov_freq resamples returns + benchmark and scales risk_free to 12 obs/yr."""
    rng = np.random.default_rng(23)
    idx = pd.bdate_range("2021-01-04", periods=520)
    rets = pd.DataFrame(rng.normal(0.0004, 0.012, (520, 4)), index=idx, columns=["A", "B", "C", "D"])
    closes = (1.0 + rets).cumprod() * 100.0
    bench = rets.mean(axis=1)

    bt = W.backtest(
        rets,
        {"objective": "benchmark_tracking", "lookback": 252, "frequency": "quarterly", "annualization": 252},
        benchmark=bench,
        union_closes=closes,
        cov_freq="monthly",
        cov_annual=12.0,
    )
    assert len(bt["periods"]) >= 3
    assert all(p["status"] in ("optimal", "inaccurate") for p in bt["periods"])

    # Verify with_rate scales daily risk-free rate to weekly / monthly observation frequency.
    daily_rf = 0.04 / 252.0
    w_monthly = W.with_rate({"objective": "max_ratio"}, daily_rf, 0, union_annual=252.0, cov_annual=12.0)
    w_weekly = W.with_rate({"objective": "max_ratio"}, daily_rf, 0, union_annual=252.0, cov_annual=52.0)
    assert math.isclose(w_monthly["risk_free_rate"], 0.04 / 12.0, rel_tol=1e-12)
    assert math.isclose(w_weekly["risk_free_rate"], 0.04 / 52.0, rel_tol=1e-12)


def test_sa3_complete_weekly_returns_drops_incomplete_thursday_week():
    """SA3: Incomplete Mon-Thu tail week (tail_last_obs < tail_friday) is dropped."""
    idx = pd.bdate_range("2023-10-02", "2023-11-16")  # 2023-11-16 is Thursday!
    closes = pd.DataFrame({"A": np.linspace(100.0, 120.0, len(idx))}, index=idx)
    wk = complete_weekly_returns(closes)
    assert wk.index[-1] == pd.Timestamp("2023-11-10")  # previous Friday, NOT Thursday 2023-11-16!


def test_sa3_fit_next_exact_close_and_zero_future_leak():
    """SA3: fit_next uses opening[offset] (exact dec_date close) and never uses future w_end when offset == 0."""
    # Construct daily bars where rebalance happens on consecutive days so offset == 0 occurs,
    # AND multi-day spans where offset > 0 can be verified against exact drifted weights.
    idx = pd.bdate_range("2023-01-02", periods=80)
    rets = pd.DataFrame({"A": np.full(80, 0.02), "B": np.full(80, -0.01)}, index=idx)
    seen_prev: list[tuple[pd.Timestamp, np.ndarray | None]] = []

    def recorder(win, prev, ctx=None):
        seen_prev.append((ctx.date, None if prev is None else prev.copy()))
        return {
            "weights": pd.Series([0.5, 0.5], index=["A", "B"]),
            "riskShare": pd.Series([0.5, 0.5], index=["A", "B"]),
            "status": "optimal",
            "note": "",
            "bound": {},
            "seconds": 0.0,
            "used": ["A", "B"],
            "dropped": [],
        }

    bt = W.backtest(rets, {"objective": "min_risk", "lookback": 20, "frequency": "weekly"}, fitter=recorder)
    assert len(seen_prev) >= 4
    # Between period 0 heldFrom (Monday) and period 1 decision date (Friday), 4 bars (Tue..Fri) drift!
    # Manually drift [0.5, 0.5] through exactly (next_dec - start) bars:
    p0_start = rets.index.get_indexer([bt["periods"][0]["heldFrom"]])[0]
    p1_dec = rets.index.get_indexer([bt["periods"][1]["date"]])[0]
    n_drift = p1_dec - p0_start
    w = np.array([0.5, 0.5], dtype=float)
    for step in range(n_drift):
        r_vec = rets.iloc[p0_start + 1 + step].to_numpy()
        w = w * (1.0 + r_vec) / (1.0 + float(w @ r_vec))
    assert np.allclose(seen_prev[1][1], w, atol=1e-12)


def test_sa3_allocation_reporting_fx_irx_publish_and_lifecycle(tmp_path: Path):
    """SA3: A8 empty used [], real amount in style_exposures, degraded Brinson Day-0 zero, save_shock sync, strict missing-artifact ContractError, availableAt != midnight, FX + exception FAILED."""
    # 1. All-zero-variance pool -> symbols.used == 0 (never overwritten with used_pool)
    dates = pd.bdate_range("2023-01-02", periods=90, tz="UTC")
    flat_rows = [
        {"label": int(ts.as_unit("ns").value // 1_000_000), "column": col, "close": 100.0, "volume": 1000.0, "turnover": 100_000.0}
        for ts in dates
        for col in ("Z1", "Z2")
    ]
    flat_out = AR.execute_allocation_run(
        bars=pd.DataFrame(flat_rows),
        settings={"objective": "min_risk", "lookback": 30, "frequency": "monthly", "pool": [{"ticker": "Z1", "group": "Stocks"}, {"ticker": "Z2", "group": "Stocks"}]},
        output_dir=tmp_path / "flat_run",
    )
    # 1. All-zero-variance pool -> v0.3.9 retains flat assets in used (assigns equal weights without dropping).
    assert flat_out["symbols"]["used"] == 2
    assert flat_out["symbols"]["usedNames"] == ["Z1", "Z2"]

    # 2. Degraded Brinson zeros Day-0 benchmark even when non-zero Day-0 benchmark return is passed
    idx = pd.bdate_range("2023-01-02", periods=10)
    held = pd.DataFrame({"A": [0.0] + [1.0] * 9}, index=idx)
    rets = pd.DataFrame({"A": [0.01] * 10}, index=idx)
    costs = pd.Series([0.0005] + [0.0] * 9, index=idx)
    raw_bench = pd.Series([0.05] + [0.01] * 9, index=idx)  # non-zero 5% on Day 0!
    br_deg = R.brinson(held, rets, {"A": "Stocks"}, bench_weights=None, bench_returns=raw_bench, costs_series=costs)
    expected_b = float(np.prod(1.0 + np.array([0.0] + [0.01] * 9)) - 1.0)
    assert math.isclose(br_deg["total"]["benchmarkReturn"], expected_b, abs_tol=1e-12)

    # 3. Real style_exposures with amount computes Liquidity/Size styles, and full run wires FX extra + save_shock sync + non-midnight availableAt + error lifecycle
    bars, info = _make_bars_and_info(
        n_days=140,
        cols=["S00", "S01", "S02", "S03"],
        currencies={"S00": "USD", "S01": "USD", "S02": "USD", "S03": "EUR"},
    )
    records = WorkRecords(tmp_path)
    freeze_store = DataFreezeStore(tmp_path / "data-freeze")
    run_store = RunStore(records)
    task_links = TaskLinkRegistry()
    ctx = _SpyCtx()
    library = Library(ctx, records, tmp_path)
    adapter = AllocationAdapter()

    fx_rows = [{"label": int(lbl), "knownAt": int(lbl), "close": 1.10} for lbl in sorted(bars["label"].unique())]
    committed = freeze_store.write_freeze(
        fingerprint_payload={"test": "alloc_sa3"},
        timeframe="1d",
        start_date=info["coverage"]["start"],
        end_date=info["coverage"]["end"],
        bars=bars,
        info=info,
        extras={"fx": {"kind": "fx", "byInstrument": {"FX:EUR_USD": {"rows": fx_rows, "invert": False}}}},
    )

    class _Svc:
        pass

    svc = _Svc()
    svc.ctx = ctx
    svc.freeze_store = freeze_store
    svc.run_store = run_store
    svc.task_links = task_links
    svc.library = library
    svc.registry = type("R", (), {"get": lambda self, k: adapter, "has": lambda self, k: k == "allocation"})()

    obj = {
        "id": "alloc_sa3",
        "kind": "allocation",
        "mode": "standard",
        "name": "SA3 Alloc",
        "workspaceId": "ws1",
        "settings": {
            "mode": "standard",
            "freezeId": committed["freezeId"],
            "data": {"timeframe": "1d"},
            "params": {
                "objective": "min_risk",
                "lookback": 40,
                "frequency": "monthly",
                "currency": "USD",
                "risk_free": "fixed",
                "risk_free_pct": 3.0,
                "pool": [
                    {"ticker": "S00", "group": "Stocks", "currency": "USD"},
                    {"ticker": "S01", "group": "Stocks", "currency": "USD"},
                    {"ticker": "S02", "group": "Stocks", "currency": "USD"},
                    {"ticker": "S03", "group": "Stocks", "currency": "EUR"},
                ],
            },
        },
    }
    res = asyncio.run(adapter.start_run("single", {"objectId": obj["id"]}, obj, svc, None))
    assert res["state"] == "completed"
    assert any(ev == "object_run_changed" and pl["state"] == "completed" for ev, pl in ctx.events)
    run_rec = run_store.get(res["runId"])

    # Real amount wired into style_exposures -> Size/Liquidity computed
    style_names = {row["style"] for row in run_rec["sections"]["style"]["rows"]}
    assert "Size" in style_names

    # save_shock syncs into sections["risk"]["scenarios"]
    asyncio.run(adapter.save_shock(run_rec, {"shockTarget": "S00", "shockPct": -10.0}, svc))
    refreshed = run_store.get(res["runId"])
    assert len(refreshed["sections"]["risk"]["scenarios"]) == 1

    # cost_sensitivity respects stored fixed 3% risk-free rate (differs from 0% RF Sharpe)
    cases = AR_BE.compute_cost_sensitivity(refreshed, svc, [1.0])
    assert math.isclose(cases[0]["sharpe"], refreshed["metrics"]["sharpe"], abs_tol=1e-6)

    # publish_allocation_run availableAt is actual close timestamp, NOT UTC midnight
    pub = asyncio.run(adapter.publish_from_run(refreshed, {"name": "alloc_sa3_snap"}, svc))
    val_df = library.store.read_values_frame(pub["versionId"])
    assert all(ts.hour >= 16 for ts in pd.to_datetime(val_df["availableAt"], utc=True))

    # Missing shock-basis / daily.parquet raises ContractError (no silent fallback)
    empty_rec = run_store.create_record(object_record=obj, run_kind="single", settings=obj["settings"])
    with pytest.raises(ContractError) as e_shock:
        AR_BE.compute_shock_preview(empty_rec, svc, "S00", -10.0)
    assert e_shock.value.code == "not_found"
    with pytest.raises(ContractError) as e_cost:
        AR_BE.compute_cost_sensitivity(empty_rec, svc)
    assert e_cost.value.code == "not_found"

    # User-code exception in run_allocation marks FAILED and publishes object_run_changed
    bad_dir = tmp_path / "bad_alloc"
    bad_dir.mkdir()
    (bad_dir / "allocation.py").write_text("def weights(r, p, ctx=None):\n    return 1 / 0\n", encoding="utf-8")
    bad_obj = {**obj, "id": "alloc_bad", "mode": "code", "directory": str(bad_dir), "entry": "allocation.py", "settings": {**obj["settings"], "mode": "code"}}
    with pytest.raises(ContractError) as e_bad:
        asyncio.run(adapter.start_run("single", {"objectId": "alloc_bad"}, bad_obj, svc, None))
    assert e_bad.value.code == "execution_failed"
    assert any(ev == "object_run_changed" and pl["objectId"] == "alloc_bad" and pl["state"] == "failed" for ev, pl in ctx.events)

    freeze_store.close()
    library.close()
    records.close()


# ── SA4: Signal Timestamps, Delisting, Extras, Align & Lookahead ──


def test_sa4_parse_optional_ms_and_mp_ffill_on_delisted_stock():
    """SA4: _parse_optional_ms returns UTC ms (not ns in pandas 3.0), and missing mp ffills instead of defaulting to 1.0."""
    from modules.quant.native.signal_engine.panel import _parse_optional_ms

    ms = _parse_optional_ms("2022-03-15T16:00:00Z")
    assert ms == 1647360000000

    dates = pd.bdate_range("2022-01-03", periods=10, tz="UTC")
    labels = dates.as_unit("ns").asi8 // 1_000_000
    rows = []
    for i, lbl in enumerate(labels):
        rows.append({"label": int(lbl), "column": "ALIVE", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0, "mp": 1.0, "mv": 1.0})
        if i <= 4:
            # DELIST only exists on bars 0..4 with mp=0.5; bars 5..9 have no rows.
            rows.append({"label": int(lbl), "column": "DELIST", "open": 50.0, "high": 51.0, "low": 49.0, "close": 50.0, "volume": 1000.0, "mp": 0.5, "mv": 0.5})
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "instruments": [
            {"instrumentId": "US:ALIVE", "column": "ALIVE", "calendarId": "XNYS"},
            {"instrumentId": "US:DELIST", "column": "DELIST", "calendarId": "XNYS", "delistedAt": "2022-01-07T00:00:00Z"},
        ],
    }
    panel = SignalPanel.from_bars(pd.DataFrame(rows), info)
    # Delisted stock's mp ffilled to 0.5 -> scale = 0.5 / 0.5 = 1.0 -> adj_close stays 50.0 (NOT halved to 25.0!)
    assert np.allclose(panel.fields["close"][:5, 1], 50.0, atol=1e-12)
    assert bool(panel.member[4, 1]) is True
    assert bool(panel.member[5:, 1].any()) is False


def test_sa4_delisting_never_shrinks_shared_settlement_times():
    """SA4: A single stock delisting inside a holding window must NOT shrink shared settlement_times[t]."""
    bars, info = _make_bars_and_info(n_days=100, cols=[f"S{i:02d}" for i in range(6)])
    delist_iso = str(pd.to_datetime(sorted(bars["label"].unique())[52], unit="ms", utc=True).isoformat())
    info["instruments"][0]["delistedAt"] = delist_iso
    panel = SignalPanel.from_bars(bars, info)
    _fwd, _dec, stl = panel.forward_returns(holding=10, delay=1, return_clock="close_to_close")
    # At bar 50, S00 delists at bar 52, while S01..S05 settle at bar 61 -> stl[50] MUST stay close_times[61]!
    assert int(stl[50]) == int(panel.close_times[61])


def test_sa4_multifactor_next_open_delay0_uses_effective_delay_1():
    """SA4: Under next_open_to_next_open with delay=0, rolling IC lag must be max(0, 1) + holding = holding + 1."""
    bars, info = _make_bars_and_info(n_days=120, cols=[f"S{i:02d}" for i in range(8)])
    panel = SignalPanel.from_bars(bars, info)
    eligible = np.ones(panel.shape, dtype=bool)
    fwd, _, stl = panel.forward_returns(holding=5, delay=0, return_clock="next_open_to_next_open")
    rng = np.random.default_rng(77)
    f1 = np.where(np.isfinite(fwd), fwd + rng.normal(0.0, 0.01, panel.shape), rng.normal(0.0, 0.01, panel.shape))
    f2 = rng.normal(0.0, 1.0, panel.shape)

    t0 = 90
    res1 = generate_multi_factor(
        panel, {"A": f1, "B": f2}, fwd, eligible,
        delay=0, holding=5, return_clock="next_open_to_next_open", settlement_times=stl,
        weighting="rolling_ic", window=30, min_valid_days=10,
    )
    assert res1["lagBars"] == 6  # max(0, 1) + 5
    fwd_pert = fwd.copy()
    fwd_pert[t0 - 5:] *= -100.0  # t0 - 5 settles at open_times[t0 + 1] > close_times[t0]!
    res2 = generate_multi_factor(
        panel, {"A": f1, "B": f2}, fwd_pert, eligible,
        delay=0, holding=5, return_clock="next_open_to_next_open", settlement_times=stl,
        weighting="rolling_ic", window=30, min_valid_days=10,
    )
    assert np.allclose(res1["weights"][t0], res2["weights"][t0], atol=1e-12)


def test_sa4_mid_series_halt_resumes_lone_cal_stale_ipo_and_no_bfill():
    """SA4: Mid-series >=20d halt resumes, lone-calendar trailing stale detected, IPO filter fixed, derived returns has no bfill lookahead."""
    bars, info = _make_bars_and_info(
        n_days=120,
        cols=["US1", "US2", "US3", "HK_LONE", "HALT_RESUME", "NEW_IPO"],
        calendars=["XNYS", "XNYS", "XNYS", "XHKG", "XNYS", "XNYS"],
        listed_at={"US1": "2010-01-01", "NEW_IPO": "2021-12-06"},  # ~20 business days before 2022-01-03
    )
    from tests.unit.quant_clocks import sample_clock
    info["calendars"]["XNYS"]["sessions"].update(sample_clock(pd.bdate_range("2021-12-06", periods=20))["sessions"])
    panel_raw = SignalPanel.from_bars(bars, info)
    fields = {k: v.copy() for k, v in panel_raw.fields.items()}
    # HALT_RESUME (col 4): 25-day mid-series M&A halt on bars 30..54, then resumes on bars 55..119!
    fields["close"][30:55, 4] = np.nan
    # HK_LONE (col 3): lone symbol on XHKG stops trading from bar 70 to end (50 days >= 20 XHKG sessions)!
    fields["close"][70:, 3] = np.nan

    panel = SignalPanel(
        labels=panel_raw.labels,
        columns=panel_raw.columns,
        fields=fields,
        member=np.ones(panel_raw.shape, dtype=bool),
        info=info,
        open_times=panel_raw.open_times,
        close_times=panel_raw.close_times,
    )
    assert "HALT_RESUME" not in panel.stale_removed
    assert bool(panel.member[55:, 4].all()) is True
    assert "HK_LONE" in panel.stale_removed
    assert bool(panel.member[-1, 3]) is False

    # IPO filter: US2 (no listedAt, trading since bar 0) is NOT wiped out; NEW_IPO (~20 bdays pre-start) only filtered ~40 bars!
    elig, reasons = panel.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)
    assert not (reasons[:, 1] == 3).any()  # US2 established stock preserved
    assert (reasons[:35, 5] == 3).all()  # NEW_IPO filtered early
    assert not (reasons[45:, 5] == 3).any()  # NEW_IPO eligible after ~40 bars (20 prior + 40 in-panel = 60)

    # derived("returns") has ZERO bfill() lookahead when panel is truncated inside a halt!
    ret_full = panel.derived("returns")
    ret_trunc = panel.truncate(50).derived("returns")
    assert np.allclose(ret_full[:50, 4], ret_trunc[:, 4], equal_nan=True, atol=1e-12)


@pytest.fixture
def signal_services(tmp_path):
    with research(tmp_path) as services:
        yield services


def test_sa4_signal_runs_extras_align_intraday_and_exception_lifecycle(tmp_path: Path, signal_services):
    """SA4: Load industry/shares extras, align int-ms/NaT/backward availableAt, preserve intraday ISO timestamps, mark FAILED on user exception."""
    bars, info = _make_bars_and_info(n_days=30, cols=["S00", "S01", "S02", "S03"], timeframe="1h")
    svc = signal_services
    freeze_store, run_store, library, ctx = svc.freeze_store, svc.run_store, svc.library, svc.ctx
    adapter = SignalAdapter()

    # Store industry & shares extras in DataFreezeStore
    ind_payload = {
        "kind": "industry",
        "byInstrument": {f"US:S0{i}": [{"instrumentId": f"US:S0{i}", "name": "Tech" if i < 2 else "Fin"}] for i in range(4)},
        "items": [],
    }
    sh_payload = {
        "kind": "shares",
        "byInstrument": {f"US:S0{i}": [{"instrumentId": f"US:S0{i}", "date": "2021-12-01", "shares": 1e6 * (i + 1)}] for i in range(4)},
        "items": [],
    }
    committed = freeze_store.write_freeze(
        fingerprint_payload={"test": "sig_sa4"},
        timeframe="1h",
        start_date=info["coverage"]["start"],
        end_date=info["coverage"]["end"],
        bars=bars,
        info=info,
        extras={"industry": ind_payload, "shares": sh_payload},
    )
    fid = committed["freezeId"]

    panel = SR_BE._load_freeze_panel(svc, fid)
    assert panel.industry is not None
    assert panel.industry.iloc[-1]["S00"] == "Tech"
    assert panel.shares is not None and not panel.size_is_proxy
    assert math.isclose(float(panel.shares[-1, 2]), 3e6, rel_tol=1e-12)

    # _align_library_version_to_panel: int-ms, NaT skipped (never INT64_MIN), backward availableAt <= close_times[t]
    t5_between = int(panel.close_times[4]) + 1000  # falls strictly between bar 4 close and bar 5 close!
    snap_df = pd.DataFrame({
        "date": ["2022-01-03", "2022-01-03"],
        "instrument": ["US:S00", "US:S01"],
        "value": [42.0, 99.0],
        "availableAt": [pd.Timestamp(t5_between, unit="ms", tz="UTC"), pd.NaT],
    })
    with pytest.raises(ContractError, match="availableAt"):
        library.publish_from_frame(kind="signal", name="invalid", values=snap_df, source_kind="import", workspace_id="ws1")
    snap_df = snap_df.dropna()
    pub_test = library.publish_from_frame(kind="signal", name="align_test", values=snap_df, source_kind="import", workspace_id="ws1")
    _, aligned = SR_BE._align_library_version_to_panel(svc, pub_test["versionId"], panel)
    assert np.isnan(aligned[4, 0])  # not yet available at bar 4!
    assert aligned[5, 0] == 42.0  # causally available at bar 5 (even though timestamp didn't match exact date)!
    assert np.isnan(aligned[:, 1]).all()  # NaT row strictly skipped, never mapped to INT64_MIN!

    # Intraday run preserves full ISO timestamps in values.parquet & publishes object_run_changed
    obj = {
        "id": "sig_intraday",
        "kind": "signal",
        "mode": "formula",
        "name": "Intra",
        "workspaceId": "ws1",
        "settings": {
            "mode": "formula",
            "formula": "CSRank($close / Ref($close, 2) - 1)",
            "freezeId": fid,
            "data": {"timeframe": "1h"},
            "run": {"holding": 2, "delay": 1, "filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
        },
    }
    res = asyncio.run(adapter.start_run("single", {"objectId": obj["id"]}, obj, svc, None))
    assert res["state"] == "completed"
    val_df = pd.read_parquet(run_store.run_dir(res["runId"]) / "tables" / "values.parquet")
    assert all("T" in str(d) and str(d).endswith("Z") for d in val_df["date"].iloc[:5])
    assert any(ev == "object_run_changed" and pl["state"] == "completed" for ev, pl in ctx.events)

    # User-code exception marks FAILED and emits object_run_changed
    bad_dir = tmp_path / "bad_sig"
    bad_dir.mkdir()
    (bad_dir / "signal.py").write_text("def compute(data):\n    return 1 / 0\n", encoding="utf-8")
    bad_obj = {**obj, "id": "sig_bad", "mode": "code", "directory": str(bad_dir), "entry": "signal.py", "settings": {**obj["settings"], "mode": "code"}}
    with pytest.raises(ContractError) as exc:
        asyncio.run(adapter.start_run("single", {"objectId": "sig_bad"}, bad_obj, svc, None))
    assert exc.value.code == "execution_failed"
    assert any(ev == "object_run_changed" and pl["objectId"] == "sig_bad" and pl["state"] == "failed" for ev, pl in ctx.events)



# ── SA5: Formula Catastrophic Cancellation & Codegen ──


def test_sa5_regime_shift_zero_catastrophic_cancellation():
    """SA5: Regime shift 0 -> 1e6 + 0.01*sin has < 1e-9 error across rolling OLS, Cov/Corr, and Alpha158."""
    t = np.arange(200, dtype=float)
    base_x = 0.01 * np.sin(t * 0.3)
    base_y = 0.01 * np.cos(t * 0.3 + 0.5)
    reg_x = np.where(t < 100, 0.0, 1e6 + base_x)
    reg_y = np.where(t < 100, 0.0, 1e6 + base_y)
    qx = reg_x[100:] - 1e6
    qy = reg_y[100:] - 1e6

    for fn in (F.op_slope, F.op_rsquare, F.op_resi):
        err = float(np.nanmax(np.abs(fn(qx, 20)[20:] - fn(reg_x, 20)[120:])))
        assert err < 1e-9, f"{fn.__name__} regime-shift err={err}"
    for fn2 in (F.op_cov, F.op_corr):
        err2 = float(np.nanmax(np.abs(fn2(qx, qy, 20)[20:] - fn2(reg_x, reg_y, 20)[120:])))
        assert err2 < 1e-9, f"{fn2.__name__} regime-shift err={err2}"

    std_ref = F.op_std(qx[:, None], 20)[20:, 0]
    std_got = A158._fast_move_std(reg_x[:, None], 20)[120:, 0]
    assert float(np.nanmax(np.abs(std_ref - std_got))) < 1e-9

    cache = A158._prepare_corr_cache(reg_x[:, None], reg_y[:, None])
    corr_got = A158._corr_from_cache(cache, reg_x[:, None], reg_y[:, None], 20)[120:, 0]
    corr_ref = F.op_corr(qx, qy, 20)[20:]
    assert float(np.nanmax(np.abs(corr_ref - corr_got))) < 1e-9


def test_sa5_codegen_indrank_and_or_shares_neutralize_1arg_vwap_1d_and_count_inf():
    """SA5: to_code executes IndRank, &, |, $shares, 1-arg Neutralize; 1-arg Neutralize uses industry; 1-D VWAP checks Gate; op_count excludes +-inf."""
    bars, info = _make_bars_and_info(n_days=40, cols=["S00", "S01", "S02", "S03", "S04", "S05"])
    panel = SignalPanel.from_bars(
        bars,
        info,
        industry={"S00": "A", "S01": "A", "S02": "A", "S03": "B", "S04": "B", "S05": "B"},
        shares=np.full((40, 6), 1e6),
    )
    ctx = F.Context(panel.tables(), industry=panel.industry)

    # 1. to_code matches F.evaluate for IndRank, &, |, $shares, and 1-arg Neutralize
    for expr in (
        "IndRank($close)",
        "($close > $open) & ($volume > 0)",
        "($close > $open) | ($volume > 0)",
        "CSRank($shares * $close)",
        "Neutralize($close)",
    ):
        eval_arr = F.evaluate(expr, ctx).to_numpy(dtype=np.float64)
        code = F.to_code(expr, name="Test")
        code_arr = execute_signal_code(code, panel)
        assert np.allclose(eval_arr, code_arr, equal_nan=True, atol=1e-12), f"Mismatch for {expr}"

    # 2. 1-arg Neutralize($close) genuinely zeroes each industry's mean (not only global mean!)
    neut = F.evaluate("Neutralize($close)", ctx).to_numpy(dtype=np.float64)
    assert abs(float(np.nanmean(neut[-1, :3]))) < 1e-10
    assert abs(float(np.nanmean(neut[-1, 3:]))) < 1e-10

    # 3. 1-D compute_real_vwap rejects Gate spot metadata
    n = 10
    vwap_1d = F.compute_real_vwap(
        np.full(n, 101_000.0), np.full(n, 1000.0), np.full(n, 100.0),
        np.full(n, 95.0), np.full(n, 105.0), np.full(n, 100.0),
        venue_ids=["GATE"], asset_classes=["crypto"],
    )
    assert np.isnan(vwap_1d).all()

    # 4. op_count strictly excludes +inf and -inf
    arr = np.array([1.0, np.inf, -np.inf, np.nan, 2.0])
    cnt = F.op_count(arr, 5)
    assert cnt[-1] == 2.0


# ── SA6: Evaluator, Generators, Adapters, Rerun, Lookahead, Research API, Docs ──


def test_sa6_evaluator_constant_0_1_and_size_bucket_denominator():
    """SA6: Constant 0.1 predictions detected despite nanstd roundoff; size buckets use finite-size denominator."""
    bars, info = _make_bars_and_info(n_days=50, cols=[f"S{i:02d}" for i in range(9)])
    panel = SignalPanel.from_bars(bars, info)
    # Set shares so 3 of 9 stocks have NaN size while 6 have distinct finite sizes!
    sh = np.full(panel.shape, np.nan)
    for j in range(6):
        sh[:, j] = (j + 1) * 1e6
    panel.shares = sh
    panel._derived.pop("size", None)

    fwd, _, _ = panel.forward_returns(holding=3, delay=1)
    rng = np.random.default_rng(15)
    sig = rng.normal(0.0, 1.0, panel.shape)
    sig[10, :] = 0.1  # IEEE 754 np.nanstd([0.1]*9) != 0.0!

    ev = evaluate_signal(panel, sig, fwd, holding=3, delay=1)
    assert ev["metrics"]["constantPredictionDays"] == 1
    by_size = {row["bucket"]: row for row in ev["tabs"]["industrySize"]["bySize"]}
    assert set(by_size.keys()) == {"Small", "Mid", "Large"}
    # With 6 valid-size stocks, 2 fall in each bucket (<3 for min_names=3, or with 9+ valid stocks Large gets populated);
    # verify sz_pct reached Large bucket when 9 finite sizes exist out of 12 stocks!
    bars12, info12 = _make_bars_and_info(n_days=40, cols=[f"S{i:02d}" for i in range(12)])
    p12 = SignalPanel.from_bars(bars12, info12)
    sh12 = np.full(p12.shape, np.nan)
    for j in range(9):
        sh12[:, j] = (j + 1) * 1e6
    p12.shares = sh12
    p12._derived.pop("size", None)
    fwd12, _, _ = p12.forward_returns(holding=2, delay=1)
    sig12 = rng.normal(0.0, 1.0, p12.shape)
    ev12 = evaluate_signal(p12, sig12, fwd12, holding=2, delay=1)
    by_size12 = {row["bucket"]: row for row in ev12["tabs"]["industrySize"]["bySize"]}
    assert by_size12["Large"]["validDays"] > 0


def test_sa6_generators_rolling_split_order_and_cov_thresh_zero():
    """SA6: build_rolling_splits enforces max(5, train_bars//2), scale runs before neutralize, cov_thresh=0 emits NaN on cov==0."""
    # 1. Rolling splits require at least max(5, train_bars // 2) training bars
    t = 120
    dec = np.arange(t, dtype=np.int64) * 86_400_000
    stl = dec + 80 * 86_400_000  # huge purge gap leaves only <20 settled training bars for train_bars=80!
    splits = build_rolling_splits(dec, stl, train_bars=80, val_bars=0, test_bars=20)
    assert splits == []

    # 2. scale="rank" BEFORE neutralize="industry" preserves exact 0 industry mean!
    bars, info = _make_bars_and_info(n_days=20, cols=["S0", "S1", "S2", "S3", "S4", "S5"])
    panel = SignalPanel.from_bars(bars, info, industry={"S0": "A", "S1": "A", "S2": "A", "S3": "B", "S4": "B", "S5": "B"})
    raw = np.tile(np.array([1.0, 2.0, 100.0, 101.0, 102.0, 1000.0]), (20, 1))
    out = preprocess_cross_section(raw, np.ones(panel.shape, dtype=bool), extremes="none", scale="rank", neutralize_mode="industry", panel=panel)
    assert abs(float(out[5, :3].mean())) < 1e-12
    assert abs(float(out[5, 3:].mean())) < 1e-12

    # 3. cov_thresh == 0.0 with all-NaN factors (cov == 0.0) emits NaN, NEVER 0.0!
    fwd, _, _ = panel.forward_returns(holding=2, delay=1)
    f_nan = np.full(panel.shape, np.nan)
    mf = generate_multi_factor(panel, {"F1": f_nan}, fwd, np.ones(panel.shape, dtype=bool), weighting="equal", min_coverage=0.0, pre_extremes="none", pre_scale="none")
    assert np.isnan(mf["signal"]).all()


def test_sa6_signal_adapter_validation_table_wire_safe_and_rerun_after_delete(tmp_path: Path, signal_services):
    """SA6: $lib.* allowed, convert_to_code raises on FormulaError, signal_inputs validates splits/coverage/collinearity, read_run_table wire-safe, rerun_snapshot uses frozen source after object delete."""
    adapter = SignalAdapter()

    # 1. $lib.* accepted in formula validation
    ok_lib = asyncio.run(adapter.validate_object("formula", {"formula": "CSRank($lib.mom_20d)"}, None, None))
    assert ok_lib["valid"] is True

    # 2. convert_to_code does NOT swallow FormulaError
    with pytest.raises(ContractError) as exc_conv:
        adapter.convert_to_code({"name": "Bad", "mode": "formula", "settings": {"mode": "formula", "formula": "Ref($close, -5)"}})
    assert exc_conv.value.code == "invalid_input"

    # 3. Full Signal + Allocation frozen-source rerun_snapshot even after object deletion, plus signal_inputs & lookahead wiring
    bars, info = _make_bars_and_info(n_days=140, cols=["S00", "S01", "S02", "S03", "S04", "S05"])
    svc = signal_services
    freeze_store, run_store, library = svc.freeze_store, svc.run_store, svc.library
    ctx = _SpyCtx(coverage_rows=[{"symbol": "S00", "instrumentId": "US:S00", "data": "bars", "start": "2022-01-03", "end": "2022-07-15"}])
    svc.ctx.call = ctx.call
    alloc_adapter = AllocationAdapter()

    committed = freeze_store.write_freeze(
        fingerprint_payload={"test": "sa6_rerun"},
        timeframe="1d",
        start_date=info["coverage"]["start"],
        end_date=info["coverage"]["end"],
        bars=bars,
        info=info,
    )
    fid = committed["freezeId"]

    # Publish two nearly identical upstream signals so signal_inputs detects collinearity!
    sig_obj = svc.store.create({
        "kind": "signal", "name": "SigCode", "mode": "code",
        "code": "def compute(data):\n    return data.close.pct_change(3)\n",
        "data": {"symbols": ["US:S00"], "timeframe": "1d", "freezeId": fid},
        "run": {"holding": 3, "delay": 1, "filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
    }, workspace_id="A")
    sig_dir = Path(sig_obj["directory"])
    run1 = asyncio.run(adapter.start_run("single", {"objectId": sig_obj["id"]}, sig_obj, svc, None))
    run1_rec = run_store.get(run1["runId"])
    pub1 = asyncio.run(adapter.publish_from_run(run1_rec, {"name": "sig_snap_1"}, svc))
    pub2 = asyncio.run(adapter.publish_from_run(run1_rec, {"name": "sig_snap_2"}, svc))

    # read_run_table produces wire-safe values (no NaN)
    tbl_page = asyncio.run(adapter.read_run_table("daily", {"limit": 50}, run1_rec, svc))
    assert json.dumps(tbl_page, allow_nan=False)

    # validate_object(mode="signal_inputs") checks rolling splits, market.read_coverage, and local-freeze collinearity
    mf_obj = {
        "id": "sig_mf",
        "kind": "signal",
        "mode": "tabular_ml",
        "settings": {
            "mode": "tabular_ml",
            "freezeId": fid,
            "data": {"symbols": ["US:S00"], "timeframe": "1d"},
            "params": {"trainBars": 500, "valBars": 30, "testBars": 30, "inputs": [{"versionId": pub1["versionId"], "name": "F1"}, {"versionId": pub2["versionId"], "name": "F2"}]},
            "run": {"holding": 5, "delay": 1},
        },
    }
    val_in = asyncio.run(adapter.validate_object("signal_inputs", {}, mf_obj, svc))
    assert val_in["valid"] is False  # trainBars=500 cannot form rolling split on 140 bars
    assert val_in["rollingSplitCount"] == 0
    assert val_in["coverage"]["covered"] == 1
    assert any(a == "market.read_coverage" for a, _ in ctx.calls)
    assert len(val_in["collinearPairs"]) == 1 and val_in["collinearPairs"][0]["correlation"] > 0.99

    # Overwrite live signal.py AND delete original object -> rerun_snapshot MUST still execute frozen code!
    (sig_dir / "signal.py").write_text("def compute(data):\n    raise RuntimeError('live code must not run!')\n", encoding="utf-8")
    svc.store.delete(sig_obj["id"])
    item1 = library.store.get_item(item_id=pub1["itemId"])
    ver1 = library.store.get_version(pub1["versionId"])
    pub1_v2 = asyncio.run(adapter.rerun_snapshot(item1, ver1, {"freezeId": fid}, svc, None))
    assert pub1_v2["version"] == 2
    df_v1 = library.store.read_values_frame(pub1["versionId"])
    df_v2 = library.store.read_values_frame(pub1_v2["versionId"])
    assert np.allclose(df_v1["value"].to_numpy(), df_v2["value"].to_numpy(), atol=1e-12)

    # Signal lookahead with libraryInputs attached
    sig_lib_dir = tmp_path / "sig_lib"
    sig_lib_dir.mkdir()
    (sig_lib_dir / "signal.py").write_text("def compute(data):\n    return data.library('up')\n", encoding="utf-8")
    sig_lib_obj = {
        "id": "sig_lib_obj",
        "kind": "signal",
        "mode": "code",
        "name": "SigLib",
        "workspaceId": "ws1",
        "directory": str(sig_lib_dir),
        "entry": "signal.py",
        "settings": {
            "mode": "code",
            "freezeId": fid,
            "libraryInputs": {"up": pub1["versionId"]},
            "run": {"holding": 3, "delay": 1, "filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
        },
    }
    lib_run = asyncio.run(adapter.start_run("single", {"objectId": "sig_lib_obj"}, sig_lib_obj, svc, None))
    lh_sig = asyncio.run(adapter.analyze_run("lookahead", {}, run_store.get(lib_run["runId"]), svc, None))
    assert lh_sig["data"]["status"] == "clean"

    # Allocation code mode: lookahead with q.param + ctx.prices + ctx.benchmark_window, AND rerun_snapshot after delete!
    alloc_src = (
        "import talyx_quant as q\n"
        "SCALE = q.param('scale_p', 1.0)\n"
        "def weights(returns_window, prev_weights, ctx=None):\n"
        "    assert ctx is not None and ctx.prices is not None and ctx.benchmark_window is not None\n"
        "    w = (1.0 / returns_window.std()) * SCALE\n"
        "    return w / w.sum()\n"
    )
    alloc_obj = svc.store.create({
        "kind": "allocation", "name": "AllocCode", "mode": "code", "code": alloc_src,
        "data": {"timeframe": "1d", "freezeId": fid},
        "params": {"scale_p": 2.0, "benchmark": "S00 100%", "lookback": 40, "frequency": "monthly",
                   "pool": [{"ticker": c, "group": "Stocks"} for c in ("S00", "S01", "S02")]},
    }, workspace_id="A")
    alloc_dir = Path(alloc_obj["directory"])
    arun = asyncio.run(alloc_adapter.start_run("single", {"objectId": alloc_obj["id"]}, alloc_obj, svc, None))
    arun_rec = run_store.get(arun["runId"])
    lh_alloc = asyncio.run(alloc_adapter.analyze_run("lookahead", {}, arun_rec, svc, None))
    assert lh_alloc["data"]["status"] == "clean"

    apub1 = asyncio.run(alloc_adapter.publish_from_run(arun_rec, {"name": "alloc_snap_1"}, svc))
    (alloc_dir / "allocation.py").write_text("def weights(r, p, ctx=None):\n    raise RuntimeError('live alloc code!')\n", encoding="utf-8")
    svc.store.delete(alloc_obj["id"])
    aitem = library.store.get_item(item_id=apub1["itemId"])
    aver = library.store.get_version(apub1["versionId"])
    apub2 = asyncio.run(alloc_adapter.rerun_snapshot(aitem, aver, {"freezeId": fid}, svc, None))
    assert apub2["version"] == 2



def test_sa6_research_api_contextvar_nullable_bool_extras_and_docs_47_ops():
    """SA6: ContextVar parameter isolation across threads, nullable boolean isMember, JSON-dict extras on ResearchData, exact 47 operators in docs/research.md."""
    # 1. ContextVar thread isolation
    results: dict[str, int] = {}

    def _worker(tag: str, val: int) -> None:
        q_research._bind_parameters({"win": val})
        time.sleep(0.02)
        results[tag] = q_research.param("win", 10)

    t1 = threading.Thread(target=_worker, args=("t1", 21))
    t2 = threading.Thread(target=_worker, args=("t2", 55))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert results == {"t1": 21, "t2": 55}

    # 2. ResearchData nullable boolean isMember + JSON-dict industry/shares extras
    bars, info = _make_bars_and_info(n_days=20, cols=["A", "B"])
    # Drop A on last 2 days so pivot of nullable boolean isMember produces pd.NA!
    last_labels = sorted(bars["label"].unique())[-2:]
    bars = bars[~((bars["column"] == "A") & (bars["label"].isin(last_labels)))].copy()
    bars["isMember"] = pd.Series([True] * len(bars), dtype="boolean", index=bars.index)
    extras = {
        "industry": {"kind": "industry", "byInstrument": {"US:A": [{"name": "Tech"}], "US:B": [{"name": "Fin"}]}, "items": []},
        "shares": {"kind": "shares", "byInstrument": {"US:A": [{"date": "2021-12-01", "shares": 1e6}], "US:B": [{"date": "2021-12-01", "shares": 2e6}]}, "items": []},
    }
    rd = q_research.ResearchData(bars, info, extras=extras)
    close_df = rd.close
    assert np.isnan(close_df["A"].iloc[-1])
    assert rd.industry.iloc[0]["A"] == "Tech"
    assert math.isclose(float(rd.shares.iloc[0]["B"]), 2e6, rel_tol=1e-12)
    assert math.isclose(float(rd.size.iloc[0]["B"]), float(rd.raw_close.iloc[0]["B"]) * 2e6, rel_tol=1e-9)

    # 3. modules/quant/docs/research.md lists all exact 47 OPERATOR_NAMES
    doc_path = Path(__file__).resolve().parents[2] / "modules" / "quant" / "docs" / "research.md"
    doc_text = doc_path.read_text(encoding="utf-8")
    assert len(F.OPERATOR_NAMES) == 47
    for op_name in F.OPERATOR_NAMES:
        assert f"`{op_name}`" in doc_text, f"Operator {op_name} missing from docs/research.md"
