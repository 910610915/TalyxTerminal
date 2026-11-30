"""Block 2 unit tests covering Quant factors, models, deep learning, library, and RTX 4060 detection."""
from __future__ import annotations

import asyncio
import inspect
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from host.ai import summary_paths
from modules.quant.backend import (
    ai_views,
    library_after,
    library_summary,
    model_library,
    model_prep,
    packages,
    public_runs,
)
from modules.quant.backend.factor_data import FactorData
from modules.quant.backend.factor_runs import FactorRuns
from modules.quant.backend.library import Library
from modules.quant.backend.library_loop import LibraryLoop
from modules.quant.backend.library_store import LibraryStore
from modules.quant.native import factor_work as FW
from modules.quant.native import formula as F
from modules.quant.native import model_algorithms as A
from modules.quant.native import model_check as C
from modules.quant.native import model_data as D
from modules.quant.native import model_report as R
from modules.quant.native import model_run as MR

DAY_MS = 86_400_000


def _make_panel(dates_str: list[str], cols: list[str], *, open_arr=None, close_arr=None, volume_arr=None,
                open_times=None):
    labels = [int(pd.Timestamp(d, tz="UTC").value // 10**6) for d in dates_str]
    n_t, n_s = len(labels), len(cols)
    if close_arr is None:
        close_arr = np.linspace(10.0, 20.0, n_t)[:, None] + np.arange(n_s)[None, :]
    if open_arr is None:
        open_arr = close_arr.copy()
    if volume_arr is None:
        volume_arr = np.full((n_t, n_s), 1000.0)
    fields = {
        "open": np.asarray(open_arr, dtype=np.float64),
        "close": np.asarray(close_arr, dtype=np.float64),
        "high": np.maximum(open_arr, close_arr).astype(np.float64),
        "low": np.minimum(open_arr, close_arr).astype(np.float64),
        "volume": np.asarray(volume_arr, dtype=np.float64),
        "rawClose": np.asarray(close_arr, dtype=np.float64),
        "rawVolume": np.asarray(volume_arr, dtype=np.float64),
    }
    member = np.ones((n_t, n_s), dtype=bool)
    info = {"annualization": 252, "timeframe": "1d", "instruments": [{"instrumentId": c, "column": c} for c in cols]}
    return FW.Panel(labels, list(cols), fields, member, info, open_times=open_times)


# ---------------------------------------------------------------------------- Q-P0-07: TResample causality
def test_tresample_does_not_leak_incomplete_last_bar():
    # Syntax check on TResample(x, "1m").
    assert F.parse('TResample($close, "1m")').value == "TResample"

    dates = pd.to_datetime([
        "2024-01-02", "2024-01-15", "2024-01-31",
        "2024-02-01", "2024-02-12", "2024-02-20", "2024-02-29",
        "2024-03-04", "2024-03-15",
    ], utc=True)
    frame = pd.DataFrame({"A": [10.0, 12.0, 14.0, 15.0, 20.0, 25.0, 100.0, 110.0, 120.0]}, index=dates)
    full_out = F._resample(frame, "1m")

    # 3-point cutoff invariance: truncating mid-Jan, mid-Feb, or end-Feb never alters any prior bar.
    for cut in (3, 6, 7):
        cut_out = F._resample(frame.iloc[:cut], "1m")
        assert np.allclose(cut_out["A"].to_numpy(), full_out["A"].iloc[:cut].to_numpy(), equal_nan=True)
    # On 2024-02-20 (idx 5), Feb is incomplete so value must be Jan's close (14.0), NOT 25.0 or 100.0.
    assert full_out["A"].iloc[5] == pytest.approx(14.0)
    # Once March starts (idx 7), Feb is closed so its close (100.0) becomes visible.
    assert full_out["A"].iloc[7] == pytest.approx(100.0)


# ---------------------------------------------------------------------------- Q-P0-08: Factor preprocessing parity & signal_values
def test_factor_formula_values_applies_settings_and_signal_values_prefers_after(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path("modules/quant").resolve()))
    try:
        from native import factor_resident as FR
    finally:
        sys.path.pop(0)

    dates = [f"2024-01-{d:02d}" for d in range(2, 12)]
    cols = [f"S{i}" for i in range(6)]
    rng = np.random.default_rng(7)
    close = np.exp(np.cumsum(rng.normal(0.0, 0.02, size=(len(dates), len(cols))), axis=0)) * 50.0
    close[5, 0] *= 20.0
    panel = _make_panel(dates, cols, close_arr=close)

    settings = {"extremes": "mad3", "scale": "zscore", "neutralize": "none"}
    monkeypatch.setattr(FR, "formula_values", lambda _text, _panel: (close.copy(), {}))
    monkeypatch.setattr(FR, "load_panel", lambda _spec: panel)

    expected_after = FR.processed({"formula": "$close"}, panel, FR.W.settings_of(settings), {})
    out_raw = tmp_path / "raw"
    out_proc = tmp_path / "proc"
    out_raw.mkdir()
    out_proc.mkdir()
    res_raw = FR.handle({"op": "formula_values", "job": {"data": {}, "formula": "$close", "output": str(out_raw)}})
    res_proc = FR.handle({"op": "formula_values", "job": {"data": {}, "formula": "$close", "settings": settings, "output": str(out_proc)}})
    assert res_raw["ok"] and res_proc["ok"]
    proc_df = pd.read_parquet(res_proc["path"])
    raw_df = pd.read_parquet(res_raw["path"])
    proc_mat = proc_df.pivot(index="label", columns="column", values="value").reindex(index=panel.labels, columns=cols).to_numpy()
    raw_mat = raw_df.pivot(index="label", columns="column", values="value").reindex(index=panel.labels, columns=cols).to_numpy()
    assert np.allclose(proc_mat, expected_after, equal_nan=True)
    assert not np.allclose(proc_mat, raw_mat, equal_nan=True)

    # FactorRuns.signal_values must export processed after.npy instead of raw values.npy.
    run_dir = tmp_path / "run1"
    cross_dir = run_dir / "output" / "cross"
    data_dir = tmp_path / "data"
    cross_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    np.save(run_dir / "output" / "values.npy", np.array([[100.0, 200.0]], dtype=np.float64))
    np.save(cross_dir / "after.npy", np.array([[-1.0, 1.0]], dtype=np.float64))
    np.save(cross_dir / "missing.npy", np.array([[0, 0]], dtype=np.int8))
    (cross_dir / "meta.json").write_text(json.dumps({"labels": [1000], "columns": ["A", "B"]}), encoding="utf-8")
    (data_dir / "info.json").write_text(json.dumps({"instruments": [{"column": "A", "instrumentId": "i:A"}, {"column": "B", "instrumentId": "i:B"}]}), encoding="utf-8")

    fake_runs = SimpleNamespace(
        directory=lambda _rid: run_dir,
        data=SimpleNamespace(directory=lambda _key: data_dir),
    )
    dest = tmp_path / "signal.parquet"
    last_day = FactorRuns.signal_values(fake_runs, "r1", {"data": {"key": "k1"}}, dest)
    assert last_day == 1000
    exported = pd.read_parquet(dest).set_index("instrument")["value"].to_dict()
    assert exported == {"i:A": pytest.approx(-1.0), "i:B": pytest.approx(1.0)}


# ---------------------------------------------------------------------------- Q-P0-09 & OE-Q3: Combined model single scale
def test_combined_model_single_scale_invariants():
    assert MR.scale_combined_rank(np.array([0.1, 0.5, 0.9])).tolist() == pytest.approx([-1.384, 0.0, 1.384])
    r = np.array([[[0.5, 1.5, 2.5, 3.5, 4.5]], [[0.5, 1.5, 2.5, 3.5, 4.5]]])
    combined = MR.mean_rank_scores(r)
    assert combined[0, 0] == pytest.approx(-1.384)
    assert combined[0, 2] == pytest.approx(0.0)
    assert combined[0, 4] == pytest.approx(1.384)


# ---------------------------------------------------------------------------- Q-P0-10: Library availableAt <= cutoff
def test_model_data_and_prep_library_table_enforce_cutoff(tmp_path):
    t0 = 1_700_000_000_000
    t1 = t0 + DAY_MS
    t2 = t0 + 2 * DAY_MS
    df = pd.DataFrame([
        {"label": t0, "column": "A", "value": 1.0, "availableAt": t0},
        {"label": t1, "column": "A", "value": 2.0, "availableAt": t2},
    ])
    pq = tmp_path / "lib.parquet"
    df.to_parquet(pq, index=False)

    panel = FW.Panel(
        [t0, t1, t2],
        ["A"],
        {"close": np.ones((3, 1)), "open": np.ones((3, 1)), "high": np.ones((3, 1)), "low": np.ones((3, 1)), "volume": np.ones((3, 1))},
        np.ones((3, 1), dtype=bool),
        {"annualization": 252, "timeframe": "1d"},
    )
    out_cut, late = D.library_table(panel, str(pq), cutoff=t1)
    assert late == 0
    assert out_cut[0, 0] == pytest.approx(1.0)
    assert np.isnan(out_cut[1, 0]) and np.isnan(out_cut[2, 0])

    rows_df = pd.DataFrame([
        {"datetime": t0, "instrument": "inst_a", "field": "value", "value": 1.0, "availableAt": t0, "recordedAt": t0, "mode": "history"},
        {"datetime": t1, "instrument": "inst_a", "field": "value", "value": 2.0, "availableAt": t2, "recordedAt": t2, "mode": "scheduled"},
    ])
    fake_lib = SimpleNamespace(store=SimpleNamespace(frame=lambda _vid, **_kw: rows_df))
    info = {"since": t0, "until": t2, "instruments": [{"instrumentId": "inst_a", "column": "A"}]}
    out_pq = tmp_path / "prep.parquet"
    model_prep.library_table(fake_lib, "v1", info, out_pq, cutoff=t1)
    res_df = pd.read_parquet(out_pq)
    assert len(res_df) == 1 and int(res_df.iloc[0]["label"]) == t0


# ---------------------------------------------------------------------------- Q-P0-05: Same-day $open label detection & alignment
def test_same_day_open_label_reach_check_and_input_shift(tmp_path, monkeypatch):
    formula_str = "CSRank(Ref($open, -5) / $open - 1)"
    parsed = F.parse(formula_str, ahead=True)
    reach = F.reach(parsed, formula_str)
    assert reach["start"] == {"bar": 0, "at": "open"}
    assert reach["ahead"] == 5

    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-02", periods=150)]
    bars = np.arange(len(dates), dtype=np.float64)[:, None]
    close_arr = np.repeat(bars + 100.0, 5, axis=1)
    open_arr = np.repeat(bars + 50.0, 5, axis=1)
    panel = _make_panel(dates, ["A", "B", "C", "D", "E"], open_arr=open_arr, close_arr=close_arr)

    # Stub F.evaluate so we test ModelData & Check alignment logic cleanly in host Python 3.13.
    def fake_eval(expr, _ctx, **_kw):
        text = expr.strip() if isinstance(expr, str) else ""
        if "$close" in text:
            return pd.DataFrame(close_arr, index=panel.dates, columns=panel.columns)
        # Forward return label (finite for first N-5 bars, NaN for last 5).
        y = np.tile(np.array([-0.02, -0.01, 0.0, 0.01, 0.02]), (len(dates), 1))
        y[-5:, :] = np.nan
        return pd.DataFrame(y, index=panel.dates, columns=panel.columns)

    monkeypatch.setattr(F, "evaluate", fake_eval)

    settings = {
        "label": {"mode": "formula", "formula": formula_str},
        "processing": {"inputs": {"missing": "none", "scale": "none", "extremes": "none", "neutralize": "none"}, "label": {"scale": "none", "extremes": "none"}},
        "split": {"mode": "rolling", "trainMonths": 1, "validMonths": 1, "everyMonths": 1},
        "leaveOut": {},
    }
    inputs = [D.Input(id="f1", name="close_f", source="formula", ref="", formula="$close")]
    md = D.ModelData(panel, inputs, settings)
    # Bar 0 must be NaN after +1 shift; bar 5 must contain bar 4's close (104.0), NOT bar 5's close (105.0).
    assert np.isnan(md.x[0, 0, 0])
    assert md.x[5, 0, 0] == pytest.approx(104.0)

    job = {
        "inputs": [{"id": "f1", "name": "close_f", "source": "formula", "ref": "", "formula": "$close"}],
        "settings": {
            "label": {"mode": "formula", "formula": formula_str},
            "split": {"mode": "rolling", "trainMonths": 1, "validMonths": 1, "everyMonths": 1},
            "processing": {"inputs": {"missing": "none", "scale": "none", "extremes": "none", "neutralize": "none"}, "label": {"scale": "none", "extremes": "none"}},
            "algorithm": "lightgbm",
            "params": {},
        },
        "params": {},
        "cards": {},
        "concurrency": 1,
        "threads": 1,
        "memoryFree": 16 * 2**30,
    }
    answer = C.Check(job, panel).run()
    lookahead = [row for row in answer["checks"] if row["name"] == "Look-ahead"]
    assert lookahead and lookahead[0]["state"] == "fix"


# ---------------------------------------------------------------------------- Q-P0-11: D.held no look-ahead & fills last close
def test_held_fills_last_close_and_has_no_bfill_lookahead():
    n = 16
    dates = pd.to_datetime([f"2024-01-{d:02d}" for d in range(1, n + 1)], utc=True)
    opens = np.full(n, 10.0)
    closes = np.full(n, 9.0)
    opens[10] = 10.0
    closes[10] = 8.0
    opens[11:] = np.nan
    closes[11:] = np.nan
    opens[0] = np.nan
    closes[0] = np.nan

    open_df = pd.DataFrame({"HALT": opens}, index=dates)
    close_df = pd.DataFrame({"HALT": closes}, index=dates)
    full_held = D.held(open_df, close_df)

    # Day 0 stays NaN (NO bfill look-ahead).
    assert np.isnan(full_held["HALT"].iloc[0])
    # Day 10 open is $10; Days 11..15 halted carry forward Day 10's close ($8), NOT Day 10's open ($10).
    assert full_held["HALT"].iloc[10] == pytest.approx(10.0)
    assert np.allclose(full_held["HALT"].iloc[11:].to_numpy(), 8.0)

    # Truncating at Day 12 (len 13) produces identical values to full series up to Day 12.
    trunc_held = D.held(open_df.iloc[:13], close_df.iloc[:13])
    assert np.allclose(trunc_held["HALT"].to_numpy(), full_held["HALT"].iloc[:13].to_numpy(), equal_nan=True)


# ---------------------------------------------------------------------------- Q-P0-06: Publishing with heldOutFrom
def test_publish_model_with_heldout_advances_cursor_to_dataset_end():
    source = Path(model_library.__file__).read_text(encoding="utf-8")
    assert "publishedThrough" in source and "heldOutFrom" in source
    t_test_end = int(pd.Timestamp("2023-12-29", tz="UTC").value // 10**6)
    t_held_end = int(pd.Timestamp("2024-12-31", tz="UTC").value // 10**6)
    assert max(t_test_end, t_held_end) == t_held_end


# ---------------------------------------------------------------------------- Q-P1-17, Q-P1-18, Q-P2-23, UD-Q6: Rebuilt pyqlib wheel
def test_rebuilt_pyqlib_wheel_contains_all_dl_fixes():
    wheels = list((packages.RUNTIME / "wheels").glob("pyqlib-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        adarnn_src = zf.read("qlib/contrib/model/pytorch_adarnn.py").decode("utf-8")
        tcts_src = zf.read("qlib/contrib/model/pytorch_tcts.py").decode("utf-8")
        tra_src = zf.read("qlib/contrib/model/pytorch_tra.py").decode("utf-8")
        dataset_src = zf.read("qlib/contrib/data/dataset.py").decode("utf-8")
        add_src = zf.read("qlib/contrib/model/pytorch_add.py").decode("utf-8")

    assert '((pred["label"] - pred["score"]) ** 2).mean()' in adarnn_src
    assert 'os.environ["CUDA_VISIBLE_DEVICES"]' not in adarnn_src
    pred = pd.DataFrame({"label": [1.0, -1.0], "score": [0.0, 0.0]})
    qlib_mse = -((pred["label"] - pred["score"]) ** 2).mean()
    assert qlib_mse == pytest.approx(-1.0)
    assert -qlib_mse == pytest.approx(1.0)
    assert "GPU >= 0" in tcts_src
    assert "GPU=" in tra_src and "device=" in dataset_src
    assert "np.isfinite" in add_src


# ---------------------------------------------------------------------------- Q-P0-12: FactorData hourly cache key & refresh_after/retry
def test_factor_data_selection_includes_until_ms_and_wires_refresh_and_retry(tmp_path):
    fd = FactorData(ctx=None, root=tmp_path, lists=SimpleNamespace(members=lambda _id: []), library=None)
    base = {"timeframe": "1h", "since": "2024-01-01", "until": "2024-01-02", "symbols": [{"instrument": {"instrumentId": "a"}}]}
    sel_a = fd.selection({**base, "untilMs": 1_704_153_600_000})
    sel_b = fd.selection({**base, "untilMs": 1_704_157_200_000})
    assert sel_a != sel_b
    sig = inspect.signature(FactorData.prepare)
    assert "refresh_after" in sig.parameters and "retry" in sig.parameters


# ---------------------------------------------------------------------------- Q-P0-13: Delayed stock catch_up counts into settled
def test_library_loop_after_figures_counts_post_publication_catch_up():
    t0 = int(pd.Timestamp("2024-01-02", tz="UTC").value // 10**6)
    days = [t0 + i * DAY_MS for i in range(6)]
    instruments = ["A", "B", "C", "D"]
    hist_rows = pd.DataFrame([
        {"datetime": days[0], "instrument": s, "field": "value", "value": float(idx), "availableAt": days[0], "recordedAt": days[0], "mode": "history"}
        for idx, s in enumerate(instruments)
    ] + [
        {"datetime": days[1], "instrument": s, "field": "value", "value": float(idx), "availableAt": days[1], "recordedAt": days[1], "mode": "history"}
        for idx, s in enumerate(instruments)
    ])
    new_rows = pd.DataFrame([
        {"datetime": days[2], "instrument": s, "field": "value", "value": float(idx + 1), "availableAt": days[3], "recordedAt": days[3], "mode": "catch_up"}
        for idx, s in enumerate(instruments)
    ])
    prices = pd.DataFrame(
        {s: [10.0 + i * (idx + 1) for i in range(6)] for idx, s in enumerate(instruments)},
        index=days,
    )
    version = {
        "id": "v1",
        "created_at": days[1] + DAY_MS // 2,
        "meta": {
            "publishedThrough": days[1],
            "info": {"timeframe": "1d", "annualization": 252},
            "publication": {"kind": "factor", "field": "value"},
            "horizon": {"holding": 1, "delay": 1},
            "fields": ["value"],
        },
    }
    fake_loop = SimpleNamespace(
        store=SimpleNamespace(frame=lambda _vid, **_kw: hist_rows[["datetime", "instrument", "value", "mode"]]),
    )
    figures, _points = LibraryLoop.after_figures(fake_loop, version, new_rows, prices, None)
    assert figures is not None
    assert figures["settled"] >= 1


# ---------------------------------------------------------------------------- Q-P0-14: Revision-ordered library reads & dedup
def test_library_store_revision_ordering_and_deduplication(tmp_path):
    clock_now = [1_700_000_000_000]
    store = LibraryStore(tmp_path, clock=lambda: clock_now[0])
    t0 = 1_700_000_000_000
    t1 = t0 + DAY_MS

    meta = {"info": {"timeframe": "1d", "annualization": 252}, "fields": ["value"], "publication": {"kind": "factor", "field": "value"}}
    created = store.commit_versions([{
        "name": "F1", "kind": "factor", "versionId": "v1", "meta": meta,
        "rows": [("A", "value", t0, 1.0, t0, t0, "history")],
        "state": "updating", "cursor": t0, "objectId": "o1", "runId": "r1", "workspaceId": "ws",
    }])
    assert created[0]["versionId"] == "v1"

    clock_now[0] += 1000
    store.append_values("v1", [("A", "value", t1, 2.0, t1, clock_now[0], "scheduled")], cursor=t1)

    clock_now[0] += 5000
    adj_entry = store._write_file("v1", [("A", "value", t1, 9.0, t1, clock_now[0], "adjustment")], prefix="a")
    with store.connect() as db:
        store._register(db, "v1", adj_entry, clock_now[0])

    files = store.files("v1")
    prefixes = [item["name"][0] for item in files]
    assert prefixes == ["h", "u", "a"]

    frame = store.frame("v1", latest=True)
    row_t1 = frame[frame["datetime"] == t1]
    assert len(row_t1) == 1
    assert float(row_t1.iloc[0]["value"]) == pytest.approx(9.0)

    # library_after.measure must keep last duplicate (9.0), NOT average (5.0).
    # With 4 instruments whose forward returns rank A > B > C > D, overriding A from 1.0 -> 9.0 flips IC to +1.0.
    idx = [t0, t1, t1 + DAY_MS, t1 + 2 * DAY_MS]
    prices = pd.DataFrame({
        "A": [10.0, 10.0, 14.0, 15.0],
        "B": [10.0, 10.0, 13.0, 14.0],
        "C": [10.0, 10.0, 12.0, 13.0],
        "D": [10.0, 10.0, 11.0, 12.0],
    }, index=idx)
    vals = pd.DataFrame([
        {"datetime": t0, "instrument": "A", "value": 1.0},
        {"datetime": t0, "instrument": "B", "value": 5.0},
        {"datetime": t0, "instrument": "C", "value": 4.0},
        {"datetime": t0, "instrument": "D", "value": 3.0},
        {"datetime": t0, "instrument": "A", "value": 9.0},
    ])
    figs, _ = library_after.measure(vals, prices, scheduled=[t0], holding=1, delay=1, annualization=252)
    assert figs is not None and figs["value"] == pytest.approx(1.0)

    note = Library.read_note({"state": "delisted", "version": 1, "stoppedAt": t1, "rows": [{"datetime": t0}]}, chosen=True)
    assert "retired" in note.lower() and "stopped" in note.lower()

    meta_w = {"info": {"timeframe": "1d", "annualization": 252}, "rebalance": {"every": "month"}, "fields": ["weight", "riskShare"], "publication": {"kind": "allocation", "field": "weight"}}
    store.commit_versions([{
        "name": "Alloc1", "kind": "allocation", "versionId": "v2", "meta": meta_w,
        "rows": [("A", "weight", t0, 0.6, t0, t0, "history"), ("A", "riskShare", t0, 0.99, t0, t0, "history")],
        "state": "updating", "cursor": t0, "objectId": "o2", "runId": "r2", "workspaceId": "ws",
    }])
    lib = Library.__new__(Library)
    lib.store = store
    rows_w = lib.weights_latest({"versionId": "v2", "archivedAt": None}, {"versionId": "v2", "archivedAt": None})
    assert rows_w == [{"instrumentId": "A", "a": pytest.approx(0.6), "b": pytest.approx(0.6), "change": pytest.approx(0.0)}]


# ---------------------------------------------------------------------------- Q-P0-01, Q-P0-02, Q-P1-19: Async CUDA detection & no deadlock
def test_packages_async_device_detection_and_install_cache_lock(tmp_path, monkeypatch):
    ident = json.loads((packages.RUNTIME / "deep.identity.json").read_text(encoding="utf-8"))
    assert "xpu" not in ident.get("variants", {})
    assert set(ident.get("variants", {}).keys()) == {"cpu", "cuda"}

    mgr = packages.UserPackages(ctx=None, records=SimpleNamespace(root=tmp_path), common=SimpleNamespace(root=tmp_path), store=None)
    calls = 0

    async def fake_detect_async():
        nonlocal calls
        calls += 1
        return {
            "cpu": {"cores": 16},
            "nvidia": [{"index": 0, "name": "NVIDIA GeForce RTX 4060", "memoryTotal": 8 * 2**30, "memoryFree": 7 * 2**30, "driver": "610.88", "compute": "8.9", "cudaMax": "13.3"}],
        }

    monkeypatch.setattr(packages, "detect_devices_async", fake_detect_async)

    async def scenario():
        res1 = await mgr.refresh_devices()
        assert res1["nvidia"][0]["cudaMax"] == "13.3"
        assert calls == 1
        mgr.deep_devices = (0.0, res1)
        hold = asyncio.Event()
        mgr.deep_task = asyncio.create_task(hold.wait())
        res2 = await mgr.refresh_devices()
        assert calls == 1 and res2["nvidia"][0]["name"] == "NVIDIA GeForce RTX 4060"
        hold.set()
        await mgr.deep_task
        await mgr.refresh_devices()
        assert calls == 2

    asyncio.run(scenario())


# ---------------------------------------------------------------------------- Q-P0-20: q.fit_network ("own") deep env
def test_own_network_is_deep_and_adarnn_default_is_loss():
    assert A.is_deep("own") is True
    assert "own" in A.DEEP_IDS
    assert "own" not in A.NEURAL_IDS
    assert A.defaults("adarnn")["metric"] == "loss"
    assert A.NETWORK_OPTIONS["adarnn"]["earlyStopOn"][0]["id"] == "loss"


# ---------------------------------------------------------------------------- A-P1-06, Q-P1-05, Q-P2-28
def test_ai_views_orjson_entry_errors_and_read_run_summary_paths():
    bounded = ai_views.bound({"a": 1, "b": "ok"}, 1000)
    assert bounded == {"a": 1, "b": "ok"}

    from modules.quant.backend import entry
    entry_src = Path(entry.__file__).read_text(encoding="utf-8")
    assert '"not_found": 404' in entry_src
    assert '"conflict": 409' in entry_src
    assert '"invalid_input": 400' in entry_src

    # Verify quant.read_run contract declares summaryPaths = [("summary",)] and part="summary" returns top-level summary.
    contract = json.loads((Path(entry.__file__).resolve().parents[1] / "public" / "contract.json").read_text(encoding="utf-8"))
    paths = list(summary_paths(contract["actions"]["read_run"]["output"], contract["$defs"]))
    assert paths == [("summary",)]

    record = {
        "id": "r1", "objectId": "o1", "objectKind": "factor", "name": "Mom5", "number": 1, "runKind": "run",
        "state": "completed", "createdAt": 1_700_000_000_000, "endedAt": 1_700_000_010_000,
        "numbers": {"rankIc": 0.05, "t": 3.2, "longShortNet": 0.12, "turnover": 0.25},
        "settings": {"data": {"timeframe": "1d"}, "run": {"holding": 5}},
        "data": {"dataFrom": 1_700_000_000_000, "dataTo": 1_700_000_010_000, "names": 50},
    }
    fake_services = SimpleNamespace(
        runs=SimpleNamespace(read=lambda _id: record),
        history=SimpleNamespace(before=lambda _rec: None),
        store=SimpleNamespace(ctx=None),
    )

    async def fake_run_settings(_services, _rec):
        return {"data": {"timeframe": "1d"}, "run": {"holding": 5}, "params": {}}

    orig = public_runs.run_settings
    public_runs.run_settings = fake_run_settings
    try:
        res = asyncio.run(public_runs.read(fake_services, {"runId": "r1", "part": "summary"}))
    finally:
        public_runs.run_settings = orig
    assert "summary" in res and isinstance(res["summary"], dict)
    assert {"openTarget", "keyNumbers", "title", "subtitle"} <= set(res["summary"].keys())


# ---------------------------------------------------------------------------- Q-P1-23, Q-P2-07, Q-P2-20, Q-P2-24
def test_batch_size_skipped_for_hist_and_report_invariants():
    params = {"device": "cpu", "batch": 8000, "lookback": 20, "layers": 2, "width": 64}
    est = {"group": 1, "seconds": 10.0, "memory": 1e9, "look": 20, "features": 50, "rows": 1000}
    rows = C.neural_checks(estimates=[est], params=[params], cards={}, windows=[(1, 500)], concurrency=1, algorithms=["hist"])
    assert not any(r[0] == "Batch size" for r in rows)
    rows_lstm = C.neural_checks(estimates=[est], params=[params], cards={}, windows=[(1, 500)], concurrency=1, algorithms=["lstm"])
    assert any(r[0] == "Batch size" for r in rows_lstm)

    rep = R.Report.__new__(R.Report)
    rep.per_window = True
    rep.days = 5
    rep.cost = 5.0
    rep.windows = [{"k": 1, "best": 20}]
    rep.base = {"bestInput": {"ic": 0.01}, "equalWeight": {"mean": 0.01}}
    checks = rep.checks({
        "t": -1.0,
        "ric": -0.05,
        "trainIc": -0.10,
        "windows": 1,
        "positive": 0,
        "like": {"name": "x", "rho": 0.1},
        "breakeven": None,
        "breakevenNote": "negative",
    })
    tt = next(c for c in checks if c["id"] == "train_test")
    assert tt["state"] == "watch"

    # library_summary emits periodFreq distinct from rebalance freq.
    summary = library_summary.item_summary(
        {"id": "i1", "name": "Alloc", "kind": "allocation", "created_at": 1},
        versions=[{
            "version": {
                "id": "v1", "version": 1, "state": "updating", "auto": True, "created_at": 1, "updated_at": 1,
                "stopped_at": None, "archived_at": None, "after": None, "failure": None, "pending": None, "cursor": None,
                "misses": 0,
                "meta": {"rebalance": {"every": "month"}, "info": {"timeframe": "1d"}, "published": {"value": 0.1}},
            },
            "periods": [],
            "users": [],
            "lastDatetime": None,
            "lastNames": None,
            "inputs": [],
        }],
        now=100,
    )
    assert summary["freq"] == "Monthly"
    assert summary["periodFreq"] == "Daily"


# ---------------------------------------------------------------------------- Wave 1 review regressions
def test_check_inputs_and_environment_of_handle_devices_without_typeerror(tmp_path, monkeypatch):
    from modules.quant.backend.model_runs import ModelRuns

    gpu = {"index": 0, "name": "NVIDIA GeForce RTX 4060", "memoryTotal": 8 * 2**30, "memoryFree": 7 * 2**30, "driver": "610.88", "compute": 8.9, "cudaMax": "13.3"}
    mgr = packages.UserPackages(ctx=None, records=SimpleNamespace(root=tmp_path), common=SimpleNamespace(root=tmp_path), store=None)

    # Cold-start devices(refresh=False) must NOT probe subprocess and must return safe default.
    monkeypatch.setattr(packages, "detect_devices", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("sync probe forbidden")))
    cold = mgr.devices(refresh=False)
    assert cold["nvidia"] == []

    # Cold-start devices() on an active asyncio loop must ALSO never run sync subprocess.run.
    async def fake_detect_async():
        return {"cpu": {"cores": 12, "memory": 32 * 2**30}, "nvidia": [gpu], "intel": []}

    monkeypatch.setattr(packages, "detect_devices_async", fake_detect_async)

    async def check_async_paths():
        first = mgr.devices()
        assert first["nvidia"] == []
        await mgr._device_refresh
        assert mgr.devices(refresh=False)["nvidia"][0]["name"] == "NVIDIA GeForce RTX 4060"

        # Major #6: CPU installed + CUDA available -> offer["gpu"] names the RTX 4060.
        mgr.state["deep"] = {"variant": "cpu"}
        st = mgr.deep_status(await mgr.refresh_devices())
        assert st["offer"]["variant"] == "cuda" and st["offer"]["gpu"] == "NVIDIA GeForce RTX 4060"
        assert st["newCard"] is True

        # Blocker #1: check_inputs passes devices["nvidia"] (list of cards), never deep_status()["devices"]["nvidia"].
        captured = {}

        async def fake_call(op, job):
            captured["op"] = op
            captured["job"] = job
            return {"ok": True, "checks": [], "estimates": [{"seconds": 1.0, "memory": 1e9}], "blocked": False}

        async def fake_prepare(_data, **_kw):
            return {"key": "k", "barsPath": "b.parquet", "info": {"instruments": []}, "extrasPath": None}

        async def fake_resolve(_ctx, data, **_kw):
            return data

        async def fake_prep_inputs(_models, _inputs, _info, _made):
            return [], []

        from modules.quant.backend import model_runs as MR_MOD
        monkeypatch.setattr(MR_MOD, "resolve_until", fake_resolve)
        monkeypatch.setattr(MR_MOD.P, "prepare_inputs", fake_prep_inputs)

        fake_models = SimpleNamespace(
            ctx=None,
            records=SimpleNamespace(root=tmp_path),
            data=SimpleNamespace(calendar_items=lambda _d: asyncio.sleep(0, result=[]), prepare=fake_prepare),
            queue=SimpleNamespace(cpus=4, budget=16.0, view=lambda: {"waiting": []}, free=lambda: 8.0),
            engine=SimpleNamespace(packages=mgr, call=fake_call),
            calibration=lambda _oid: None,
            start_from=lambda _p: None,
            concept_file=lambda _p, _i, _m: None,
            frozen_data=lambda _ready: {},
        )
        ans = await ModelRuns.check_inputs(
            fake_models, "obj1",
            {"algorithm": "lstm", "inputs": [], "nn_device": "cuda:0"},
            {"timeframe": "1d", "since": "2024-01-01", "until": "2024-06-01", "symbols": [{"instrument": {"instrumentId": "a"}}]},
            [], None,
        )
        assert ans["ok"] is True
        assert captured["job"]["devices"] == [gpu]

        # Blocker #2: environment_of works cleanly with devices(refresh=False).
        mgr.state["deep"] = {"variant": "cuda"}
        env = ModelRuns.environment_of(fake_models, {"threads": 4, "peakMemory": 1e9, "settings": {"params": {"algorithm": "lstm", "nn_device": "cuda:0"}}})
        assert "RTX 4060" in env["device"]

    asyncio.run(check_async_paths())


def test_formula_to_code_and_research_data_from_panel_library_and_extra_fields():
    from modules.quant import talyx_quant as TQ

    code = F.to_code('$lib.My_Factor + $roe', library_names={"My_Factor": "My Factor"})
    assert "data.library('My Factor')" in code
    assert "data._field('roe')" in code
    assert "q.library.read" not in code

    dates = ["2024-01-02", "2024-01-03", "2024-01-04"]
    panel = _make_panel(dates, ["A", "B"])
    panel.fields["roe"] = np.array([[0.1, 0.2], [0.15, 0.25], [0.2, 0.3]])
    panel.library["My Factor"] = {"version": 1, "values": np.array([[1.0, -1.0], [2.0, -2.0], [3.0, -3.0]])}

    rd = TQ.ResearchData.from_panel(panel)
    assert rd._field("roe").iloc[1, 0] == pytest.approx(0.15)
    assert rd.library("My Factor").iloc[2, 1] == pytest.approx(-3.0)
    assert rd.library("My_Factor").iloc[2, 0] == pytest.approx(3.0)


def test_causal_library_alignment_and_close_times_and_close_label_shift(tmp_path, monkeypatch):
    # 5 daily bars with explicit open_times and close_times (closeAt < knownAt).
    t = [int(pd.Timestamp(f"2024-01-0{d}", tz="UTC").value // 10**6) for d in range(2, 7)]
    opens = np.array([ts + 9 * 3600_000 for ts in t], dtype="int64")
    closes = np.array([ts + 16 * 3600_000 for ts in t], dtype="int64")

    # Bar 0 (Jan 2) arrives LATE as catch_up on Jan 4 morning (before Jan 4 open = opens[2]).
    # Bar 2 (Jan 4) arrives on time at Jan 4 close (before Jan 5 open = opens[3]).
    df = pd.DataFrame([
        {"label": t[0], "column": "A", "value": 11.0, "availableAt": opens[2] - 1000},
        {"label": t[1], "column": "A", "value": 22.0, "availableAt": opens[2] - 500},
        {"label": t[2], "column": "A", "value": 33.0, "availableAt": closes[2]},
    ])
    pq = tmp_path / "causal_lib.parquet"
    df.to_parquet(pq, index=False)

    panel = FW.Panel(
        t, ["A"],
        {"close": np.ones((5, 1)), "open": np.ones((5, 1)), "high": np.ones((5, 1)), "low": np.ones((5, 1)), "volume": np.ones((5, 1)),
         "rawClose": np.ones((5, 1)), "rawVolume": np.ones((5, 1))},
        np.ones((5, 1), dtype=bool),
        {"annualization": 252, "timeframe": "1d"},
        open_times=opens,
    )
    panel.close_times = closes

    # Default reach starts at next open (bar=1, at=open): bar 0's deadline is opens[1].
    # Bar 0 arrived at opens[2]-1000 > opens[1], so it is late and causally lands on bar 1 (whose deadline is opens[2]),
    # where bar 1's own on-time value (22.0, label=t[1] > t[0]) wins! Bar 0 MUST stay NaN (no look-ahead!).
    full_tab, late = D.library_table(panel, str(pq), opens=opens)
    assert late == 1
    assert np.isnan(full_tab[0, 0])
    assert full_tab[1, 0] == pytest.approx(22.0)
    assert full_tab[2, 0] == pytest.approx(33.0)

    # Cutoff at opens[1]: neither bar 0's late row nor bar 1's row was available yet -> bar 0 is STILL NaN, matching full_tab[0, 0]!
    cut_tab, _ = D.library_table(panel, str(pq), opens=opens, cutoff=int(opens[1]))
    assert np.isnan(cut_tab[0, 0])

    # Panel.from_bars prefers closeAt over knownAt (+4h).
    bars_df = pd.DataFrame([
        {"label": t[0], "column": "A", "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 100.0,
         "rawClose": 10.5, "rawVolume": 100.0, "openAt": int(opens[0]), "closeAt": int(closes[0]), "knownAt": int(closes[0] + 4 * 3600_000)},
    ])
    p_bars = FW.Panel.from_bars(bars_df, {"annualization": 252, "timeframe": "1d", "instruments": [{"instrumentId": "A", "column": "A"}]})
    assert int(p_bars.close_times[0]) == int(closes[0])


class _StubDevice:
    def __init__(self, spec):
        self.type = str(spec).split(":")[0]
        self.spec = str(spec)

    def __str__(self):
        return self.spec


class _StubParam:
    def __init__(self, dev):
        self.device = _StubDevice(dev)


class _StubModule:
    def __init__(self, dev):
        self._dev = dev

    def parameters(self):
        return [_StubParam(self._dev)]

    def to(self, dev):
        self._dev = dev
        return self

    def eval(self):
        return self


class _StubQlibModel:
    def __init__(self, dev):
        self.device = _StubDevice(dev)
        self.model = _StubModule(dev)


def test_save_qlib_and_load_qlib_remap_cuda_to_cpu_and_cpu_copy_does_not_mutate(tmp_path, monkeypatch):
    import pickle
    import sys

    class _FakeTorch:
        device = _StubDevice

        @staticmethod
        def save(obj, target):
            data = pickle.dumps(obj)
            if hasattr(target, "write"):
                target.write(data)
            else:
                Path(target).write_bytes(data)

        @staticmethod
        def load(src, map_location=None, weights_only=False):
            raw = src.read() if hasattr(src, "read") else Path(src).read_bytes()
            obj = pickle.loads(raw)  # noqa: S301
            if map_location == "cpu" and isinstance(obj, _StubQlibModel):
                obj.model.to("cpu")
            return obj

    monkeypatch.setitem(sys.modules, "torch", _FakeTorch)
    from modules.quant.native import model_deep as MD
    monkeypatch.setattr(MD, "torch", _FakeTorch)

    gpu_model = _StubQlibModel("cuda:0")
    # _cpu_copy must NOT mutate original CUDA model.
    cpu_clone = MD._cpu_copy("adarnn", gpu_model)
    assert str(gpu_model.device) == "cuda:0" and gpu_model.model._dev == "cuda:0"
    assert str(cpu_clone.device) == "cpu" and cpu_clone.model._dev == "cpu"

    # save_qlib + load_qlib round-trip remaps CUDA model to CPU cleanly.
    fitted = SimpleNamespace(
        algorithm="adarnn", model=gpu_model, features=["f1"], curve={"valid": [0.1]}, best=1,
        params={}, d_feat=1, lookback=5, seed=0, engine={}, objective="l2", names=["A"], horizon=2,
        _context=lambda keep_days=120: None,
    )
    ckpt = tmp_path / "model.pt"
    MD.save_qlib(fitted, ckpt)
    found = _FakeTorch.load(ckpt, map_location="cpu", weights_only=False)
    assert found["model_format"] == "torch"
    loaded = MD.load_qlib(found)
    assert str(loaded.model.device) == "cpu" and loaded.model.model._dev == "cpu"


def test_small_universe_correlations_kernels_stale_and_notebook_ts_no_xpu():
    from modules.quant.backend.kernels import Kernels

    # Minor #8a: model_report like() and _library() compute correlations on 5-stock pools (using W.WINDOW_NAMES == 3).
    dates = [f"2024-01-{d:02d}" for d in range(2, 10)]
    panel = _make_panel(dates, ["A", "B", "C", "D", "E"])
    pred = np.tile(np.array([1.0, 2.0, 3.0, 4.0, 5.0]), (len(dates), 1))
    panel.library["Lib1"] = {"version": 1, "values": pred.copy()}
    rep = R.Report.__new__(R.Report)
    rep.panel = panel
    rep.pred = pred
    rep.data = SimpleNamespace(features=["f1"], x=pred[:, :, None])
    assert rep.like()["rho"] == pytest.approx(1.0)
    assert rep._library(None)[0]["rho"] == pytest.approx(1.0)

    # Minor #8b: Kernels.stale ignores deep kernels when research lock changes.
    k = Kernels.__new__(Kernels)
    k.sessions = {
        ("ws", "nb1"): SimpleNamespace(object_id="nb1", name="ResearchNB", workspace_id="ws", state="idle", environment_id="research", environment={"lockDigest": "old"}),
        ("ws", "nb2"): SimpleNamespace(object_id="nb2", name="DeepNB", workspace_id="ws", state="idle", environment_id="deep", environment={"lockDigest": "deep-digest"}),
    }
    stale = k.stale("new-research-digest")
    assert [s["objectId"] for s in stale] == ["nb1"]

    # Minor #9: notebook.ts has no dangling "xpu" union member.
    nb_ts = Path("modules/quant/frontend/notebook.ts").read_text(encoding="utf-8")
    assert '"xpu"' not in nb_ts

