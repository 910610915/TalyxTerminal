"""Regression tests for Wave 1 Track 1B Quant fixes (real storage & real calculations)."""
from __future__ import annotations

import asyncio
import ctypes
import datetime as dt
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest
from talyx_sdk import ContractError


# --------------------------------------------------------------------------- Allocation Day-0, Brinson, cache key, sessionZones, Carino
def _make_bars_parquet(path: Path, dates: pd.DatetimeIndex, prices: dict[str, np.ndarray], *, hour_utc: int = 21) -> None:
    rows = []
    for col, series in prices.items():
        for day, px in zip(dates, series, strict=True):
            ts_ms = int((day + pd.Timedelta(hours=hour_utc)).value // 1_000_000)
            rows.append({"label": ts_ms, "column": col, "close": float(px), "volume": 1000.0})
    pd.DataFrame(rows).to_parquet(path, index=False)


def test_allocation_day0_alignment_eliminates_fake_drift_and_uninvested_cash(tmp_path, monkeypatch):
    quant_root = str(Path(__file__).resolve().parents[2] / "modules" / "quant")
    if quant_root not in sys.path:
        sys.path.insert(0, quant_root)
    from modules.quant.native import allocation_run as AR

    # Replace only skfolio solver entrypoints (skfolio lives in the research venv) so real returns_of,
    # composite_benchmark, W.backtest, Day-0 alignment, tracking error, growth_figure, and R.brinson all execute.
    def _fixed_fit(window, settings, previous=None, benchmark=None, pin=None):
        w = pd.Series([0.6, 0.4], index=list(window.columns), dtype=float)
        return {"weights": w, "riskShare": w.copy(), "status": "solved", "note": None, "bound": {}, "seconds": 0.0}

    monkeypatch.setattr(AR.W, "check_settings", lambda *_a, **_kw: None)
    monkeypatch.setattr(AR.W, "fit_period", _fixed_fit)
    monkeypatch.setattr(AR.W, "fitted_covariance", lambda window, _settings, model=None: window.cov().to_numpy(float))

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
    AR.RETURNS.clear()
    res = AR.run(job)
    assert res["ok"] is True
    # 100% invested portfolio fixed at exact benchmark weights (60/40) with zero costs:
    # Day 0 benchmark return is aligned to 0.0, tracking error is ~0, and Brinson must not invent "Uninvested cash".
    import json
    style_res = json.loads((out_dir / "results" / "style.json").read_text(encoding="utf-8"))
    summary_res = json.loads((out_dir / "results" / "summary.json").read_text(encoding="utf-8"))
    brinson = style_res["groups"]
    group_names = [row["group"] for row in brinson["rows"]]
    assert "Uninvested cash" not in group_names
    assert "Cash" not in group_names
    # Day 0 (buy-in day) is aligned to 0.0 on both Allocation and 60/40 benchmark (no Day-0 jump);
    # the only residual difference across the full 18-month run is the 1-trading-day rebalance cadence offset (~4 bps).
    assert abs(brinson["total"]["excess"]) < 0.002
    assert (summary_res["notes"]["trackingError"] or 0.0) < 0.005
    growth_traces = {tr["name"]: tr["y"] for tr in summary_res["growth"]["data"]}
    assert abs(growth_traces["Allocation"][0] - 1.0) < 1e-12
    assert abs(growth_traces["60/40"][0] - 1.0) < 1e-12


def test_allocation_cached_returns_distinguishes_benchmark_mode_and_missing_columns(tmp_path):
    from modules.quant.native import allocation_run as AR

    dates = pd.date_range("2024-01-02", periods=60, freq="B", tz="UTC")
    bars_path = tmp_path / "bars.parquet"
    _make_bars_parquet(bars_path, dates, {"SPY": np.linspace(100, 120, len(dates)), "IEF": np.linspace(90, 95, len(dates))})
    AR.RETURNS.clear()
    base_data = {"barsPath": str(bars_path), "info": {"annualization": 252}}
    pool = [{"ticker": "SPY", "group": "Equity"}, {"ticker": "IEF", "group": "Bonds"}]
    _, info_eq = AR.cached_returns({"data": base_data, "settings": {"pool": pool, "align": "daily", "benchmarkMode": "equal"}})
    _, info_sym = AR.cached_returns({"data": base_data, "settings": {"pool": pool, "align": "daily", "benchmarkMode": "symbols", "benchmarkColumns": {"SPY": 1.0}}})
    assert info_eq["benchmark"] is not None
    assert info_sym["benchmark"] is not None
    assert not np.allclose(info_eq["benchmark"].to_numpy(), info_sym["benchmark"].to_numpy())
    assert len(AR.RETURNS) == 2


def test_allocation_session_zones_normalize_bar_dates_by_exchange_timezone():
    from modules.quant.native.allocation_run import daily_returns

    # 2024-01-31 18:00 UTC is 2024-02-01 in Asia/Shanghai, but 2024-01-31 in America/New_York
    ts1 = int(dt.datetime(2024, 1, 31, 18, 0, tzinfo=dt.UTC).timestamp() * 1000)
    ts2 = int(dt.datetime(2024, 2, 1, 18, 0, tzinfo=dt.UTC).timestamp() * 1000)
    bars = pd.DataFrame([
        {"label": ts1, "column": "A", "close": 10.0},
        {"label": ts2, "column": "A", "close": 11.0},
    ])
    _, info_sh = daily_returns(bars, ["A"], {"align": "daily"}, zones={"A": "Asia/Shanghai"})
    _, info_ny = daily_returns(bars, ["A"], {"align": "daily"}, zones={"A": "America/New_York"})
    assert list(info_sh["closes"].index.strftime("%Y-%m-%d")) == ["2024-02-01", "2024-02-02"]
    assert list(info_ny["closes"].index.strftime("%Y-%m-%d")) == ["2024-01-31", "2024-02-01"]


def test_allocation_carino_factor_and_brinson_survive_total_loss_day():
    from modules.quant.native.allocation_results import _carino_factor, brinson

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


# --------------------------------------------------------------------------- CFD 3-tier executionMode + object_data strictness & cache invalidation
def test_cfd_execution_mode_three_tiers_and_hedge_oms():
    from modules.quant.backend import object_data, strategy_settings

    assert strategy_settings.EXECUTION_MODES == ("ticks", "m1", "bars")
    for mode in ("ticks", "m1", "bars"):
        checked = strategy_settings.check({"executionMode": mode})
        assert checked["executionMode"] == mode
        eff = strategy_settings.effective("cfd", checked, {})
        venue = strategy_settings.native_venue({"name": "MT5"}, eff, "cfd")
        assert venue["barExecution"] is (mode == "bars")

    with pytest.raises(ContractError):
        strategy_settings.check({"executionMode": "invalid"})

    terms_by_venue = {"MT5": [({"type": "cfd", "id": "EURUSD.MT5", "currency": "USD", "cfd": {"contractSize": 100_000.0}}, {}, "EURUSD")]}
    venue_hedge = object_data.venue_for(terms_by_venue, {"positionMode": "hedge", "currency": "USD"}, execution_mode="bars")[0]
    assert venue_hedge["omsType"] == "HEDGING"
    assert venue_hedge["barExecution"] is True

    venue_net = object_data.venue_for(terms_by_venue, {"positionMode": "net", "currency": "USD"}, execution_mode="ticks")[0]
    assert venue_net["omsType"] == "NETTING"
    assert venue_net["barExecution"] is False


def test_cfd_missing_quotes_or_m1_raises_no_data_instead_of_silent_fallback(tmp_path):
    from modules.quant.backend import object_data

    class FakeCtx:
        async def call(self, action, payload):
            if action in ("market.export", "market.fetch"):
                return {"taskId": f"task-{action}"}
            if action == "platform.tasks.get":
                return {"state": "completed", "result": {"failures": [], "gaps": [], "files": [], "manifest": {"selections": []}}}
            if action == "market.read_series":
                return {"columns": {"time": [], "open": [], "high": [], "low": [], "close": [], "volume": [], "spread": []},
                        "fill": {"problem": None}, "revision": "rev-m1-0", "source": {"sourceId": "mt5"}, "gaps": [], "nextCursor": None}
            raise AssertionError(f"Unexpected action {action}")

        def let_go(self, *_a, **_kw):
            return None

    since_ms = int(dt.datetime(2024, 1, 1, tzinfo=dt.UTC).timestamp() * 1000)
    until_ms = int(dt.datetime(2024, 1, 31, tzinfo=dt.UTC).timestamp() * 1000)
    from vocabulary.instruments import MarketInstrument

    inst = MarketInstrument(
        venueId="mt5:demo", symbol="EURUSD", displaySymbol="EURUSD",
        base="EUR", quote="USD", assetClass="fx", marketType="cfd",
    ).to_dict()
    source = {"instrument": inst, "nativeInstrument": "EURUSD.MT5"}
    with pytest.raises(ContractError) as exc_q:
        asyncio.run(object_data.freeze_quote_files(FakeCtx(), [source], since_ms, until_ms, tmp_path / "quotes"))
    assert exc_q.value.code == "no_data"
    assert "EURUSD" in exc_q.value.message
    assert "2024-01-01" in exc_q.value.message

    with pytest.raises(ContractError) as exc_m1:
        asyncio.run(object_data.freeze_m1_bars(FakeCtx(), [source], since_ms, until_ms, tmp_path / "m1", "run-1"))
    assert exc_m1.value.code == "no_data"
    assert "EURUSD" in exc_m1.value.message


def test_prepare_reusing_checks_cfd_revisions_and_settings(tmp_path, monkeypatch):
    import pickle

    from modules.quant.backend import object_data

    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "bars.parquet").write_bytes(b"bars")
    (kept / "prices.parquet").write_bytes(b"prices")
    (kept / "m1-bars.parquet").write_bytes(b"m1")
    (kept / "cfd-fx-rates.parquet").write_bytes(b"fx")
    qdir = kept / "quotes" / "EURUSD.MT5"
    qdir.mkdir(parents=True)
    qfile = qdir / "2024-01.parquet"
    qfile.write_bytes(b"quotes")

    frozen = {
        "until": 1_706_745_600_000,
        "executionMode": "ticks",
        "currency": "USD",
        "research": [],
        "selections": [
            {"series": {"seriesId": "bars:1h:raw"}},
            {"series": {"seriesId": "quotes"}},
            {"series": {"seriesId": "m1-bars"}},
            {"series": {"seriesId": "cfd-fx-rates"}},
        ],
        "revisions": {
            "bars:1h:raw": "rev-bars-1",
            "quotes": "rev-quotes-1",
            "m1-bars": "rev-m1-1",
            "cfd-fx-rates": "rev-fx-1",
        },
    }
    prepared = {
        "frozen": frozen,
        "stockSessions": None,
        "quoteFiles": {"EURUSD.MT5": [str(qfile)]},
        "m1BarsPath": str(kept / "m1-bars.parquet"),
        "fxRates": {"path": str(kept / "cfd-fx-rates.parquet")},
    }
    (kept / "prepared-v7.pickle").write_bytes(pickle.dumps(prepared))

    revs_state = dict(frozen["revisions"])
    prepare_calls = []

    async def fake_revisions(_ctx, selections, _until):
        return {sel["series"]["seriesId"]: {"revision": revs_state[sel["series"]["seriesId"]]} for sel in selections}

    async def fake_unchanged(_ctx, _research):
        return True

    async def fake_prepare(_ctx, settings, _rid, directory, *, report=None):
        prepare_calls.append(settings)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "bars.parquet").write_bytes(b"bars")
        (directory / "prices.parquet").write_bytes(b"prices")
        return {**prepared, "reused": False}

    monkeypatch.setattr(object_data.M, "revisions", fake_revisions)
    monkeypatch.setattr(object_data.research_inputs, "unchanged", fake_unchanged)
    monkeypatch.setattr(object_data, "prepare", fake_prepare)

    base_settings = {"run": {"executionMode": "ticks", "currency": "USD"}}
    out1 = asyncio.run(object_data._prepare_reusing(object(), base_settings, "r1", tmp_path / "run1", kept))
    assert out1["reused"] is True and len(prepare_calls) == 0

    # Changing executionMode or currency invalidates cache
    out2 = asyncio.run(object_data._prepare_reusing(object(), {"run": {"executionMode": "bars", "currency": "USD"}}, "r2", tmp_path / "run2", kept))
    assert out2["reused"] is False and len(prepare_calls) == 1
    out3 = asyncio.run(object_data._prepare_reusing(object(), {"run": {"executionMode": "ticks", "currency": "JPY"}}, "r3", tmp_path / "run3", kept))
    assert out3["reused"] is False and len(prepare_calls) == 2

    # Changing quotes or m1-bars revision invalidates cache
    revs_state["quotes"] = "rev-quotes-2"
    out4 = asyncio.run(object_data._prepare_reusing(object(), base_settings, "r4", tmp_path / "run4", kept))
    assert out4["reused"] is False and len(prepare_calls) == 3

    revs_state["quotes"] = "rev-quotes-1"
    revs_state["m1-bars"] = "rev-m1-2"
    out5 = asyncio.run(object_data._prepare_reusing(object(), base_settings, "r5", tmp_path / "run5", kept))
    assert out5["reused"] is False and len(prepare_calls) == 4


# --------------------------------------------------------------------------- Library users count, stopped warning, version list, republish prefill
def test_library_tracks_model_and_strategy_users_stopped_warnings_and_republish_prefill(tmp_path):
    from modules.quant.backend import model_prep
    from tests.fixtures.strategy.fakes import services, strategy
    from tests.unit.quant_library_fakes import factor_spec

    async def body():
        _ctx, records, shell = services(tmp_path)
        try:
            lib_store = shell.library.store
            # 1. Commit v1 and v2 of factor "AlphaMom" published from factor object "f-obj-1"
            s1 = {**factor_spec("AlphaMom", "v1", 10), "objectId": "f-obj-1", "workspaceId": shell.store.workspace()}
            s2 = {**factor_spec("AlphaMom", "v2", 12), "objectId": "f-obj-1", "workspaceId": shell.store.workspace()}
            lib_store.commit_versions([s1])
            lib_store.commit_versions([s2])

            # Republish name prefill: last_published_name remembers "AlphaMom"
            assert lib_store.last_published_name("f-obj-1", kind="factor") == "AlphaMom"
            assert lib_store.last_published_name("unknown-obj", kind="factor") is None

            # 2. Create a Model referencing v1 in params.inputs -> Library Users reflects Model
            model_obj = await shell.store.create({"kind": "model", "name": "Test Model"})
            await shell.store.update_settings(model_obj["id"], {"params": {"inputs": [{"source": "library", "name": "AlphaMom", "ref": "v1"}]}})
            users_v1 = lib_store.users("v1")
            assert any(u["owner_id"] == f"qobject:{model_obj['id']}" and u["kind"] == "model" for u in users_v1)

            # 3. Create a Strategy selecting AlphaMom via library_param -> pin to v2, then switch to v1
            strat_id = await strategy(
                shell,
                source='import talyx_quant as q\n\nclass S(q.Strategy):\n    def __init__(self):\n        super().__init__()\n        self.sig = q.library_param("sig", "AlphaMom")\n',
            )
            await shell.store.update_settings(strat_id, {"params": {"sig": "AlphaMom"}})
            shell.runs.pin_inputs(strat_id, {"library": {"sig": {"name": "AlphaMom", "versionId": "v2"}}, "models": {}})
            assert any(u["owner_id"] == f"qobject:{strat_id}" and u["kind"] == "strategy" for u in lib_store.users("v2"))
            shell.strategy.switch_input(strat_id, "AlphaMom", "v1")
            users_v1 = lib_store.users("v1")
            assert any(u["owner_id"] == f"qobject:{strat_id}" and u["kind"] == "strategy" for u in users_v1)
            assert any(u["owner_id"] == f"qobject:{model_obj['id']}" and u["kind"] == "model" for u in users_v1)

            # 4. Stop v1 only -> Strategy sees stopped=True, allStopped falsy, and availableVersions includes v2
            shell.library.stop("v1")
            s_inputs = shell.strategy.inputs(strat_id)
            assert len(s_inputs) == 1
            assert s_inputs[0]["stopped"] is True
            assert s_inputs[0]["retired"] is True
            assert not s_inputs[0].get("allStopped")
            assert [v["versionId"] for v in s_inputs[0]["availableVersions"]] == ["v2", "v1"]

            # Model offers also expose currently selected stopped v1 with stopped=True, allStopped falsy
            offers = await model_prep.offers(shell, shell.store.read(model_obj["id"]))
            o_v1 = next(item for item in offers if item.get("ref") == "v1")
            assert o_v1["stopped"] is True and not o_v1.get("allStopped")

            # 5. Stop v2 too -> all versions stopped -> allStopped=True on both Strategy and Model
            shell.library.stop("v2")
            s_inputs_all = shell.strategy.inputs(strat_id)
            assert s_inputs_all[0]["stopped"] is True and s_inputs_all[0]["allStopped"] is True
            offers_all = await model_prep.offers(shell, shell.store.read(model_obj["id"]))
            o_v1_all = next(item for item in offers_all if item.get("ref") == "v1")
            assert o_v1_all["stopped"] is True and o_v1_all["allStopped"] is True

            # 6. Clear references & reconcile_strategy_users restores both model and strategy occupancy
            lib_store.release("v1", f"qobject:{model_obj['id']}")
            lib_store.release("v1", f"qobject:{strat_id}")
            assert lib_store.users("v1") == []
            shell.library.reconcile_strategy_users(shell.store.records.list("qobject"))
            restored = {u["owner_id"] for u in lib_store.users("v1")}
            assert f"qobject:{model_obj['id']}" in restored and f"qobject:{strat_id}" in restored
        finally:
            records.close()

    asyncio.run(body())


# --------------------------------------------------------------------------- Notebook Windows Interrupt responsiveness
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 named-event interrupt watcher")
def test_notebook_windows_interrupt_wakes_time_sleep_immediately():
    from modules.quant.native.kernel_launch import (
        EVENT_MODIFY_STATE,
        SYNCHRONIZE,
        _bind_win32_event_api,
        start_interrupt_watcher,
    )

    kernel32 = _bind_win32_event_api()
    kernel32.CreateEventW.restype = ctypes.c_void_p
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    ev_name = f"Local\\TalyxTestInterrupt_{uuid4().hex}"
    host_handle = kernel32.CreateEventW(None, True, False, ev_name)
    assert host_handle
    watch_handle = kernel32.OpenEventW(EVENT_MODIFY_STATE | SYNCHRONIZE, False, ev_name)
    assert watch_handle
    try:
        start_interrupt_watcher(watch_handle, kernel32)

        def _fire():
            time.sleep(0.15)
            kernel32.SetEvent(host_handle)

        threading.Thread(target=_fire, daemon=True).start()
        t0 = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            time.sleep(30.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Interrupt took {elapsed:.3f}s to wake time.sleep(30)"

        # Subsequent sleep must not stay broken/pre-signaled
        t1 = time.monotonic()
        time.sleep(0.12)
        assert time.monotonic() - t1 >= 0.08
    finally:
        kernel32.CloseHandle(watch_handle)
        kernel32.CloseHandle(host_handle)


# --------------------------------------------------------------------------- Factor cold-start progress & Model work_figure
def test_factor_engine_keeps_environment_running_until_resident_ready(tmp_path):
    from modules.quant.backend.factor_engine import FactorEngine

    events = []

    class FakePackages:
        async def research_environment(self, publish):
            publish({"state": "running", "message": "Preparing packages…"})
            publish({"state": "completed", "message": "Packages ready"})
            return {"preparationId": "prep-1", "interpreterPath": sys.executable}

    class FakeProcs:
        def __init__(self):
            self.calls = 0

        async def start(self, _launch):
            return {"id": "lease-1"}

        async def receive(self, _lease, _timeout):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0.02)
                return {"state": "message", "message": {"ready": True}}
            return {"state": "closed"}

        async def stop(self, _lease, **_kw):
            return None

        async def close(self, _lease):
            return None

        async def wait(self, _lease):
            return None

    class FakeEnvs:
        def hold(self, *_a):
            return None

        def release(self, *_a):
            return None

    async def body():
        ctx = SimpleNamespace(processes=FakeProcs(), environments=FakeEnvs())
        eng = FactorEngine(ctx, FakePackages(), tmp_path / "eng")
        try:
            await eng.ensure(publish=lambda s: events.append(dict(s)))
            assert any(e.get("state") == "running" and "Starting the research process" in (e.get("message") or "") for e in events)
            assert events[-1]["state"] == "completed"
            completed_indices = [i for i, e in enumerate(events) if e.get("state") == "completed"]
            assert completed_indices == [len(events) - 1]
        finally:
            await eng.close()

    asyncio.run(body())


def test_model_work_figure_handles_empty_and_single_window():
    from modules.quant.backend.model_work_figure import work_figure

    empty_fig = work_figure({"windows": [], "state": "completed"})
    assert empty_fig.get("missing") == "No completed windows yet."
    assert empty_fig["data"] == []

    single = work_figure({
        "state": "completed",
        "windows": [{"k": 1, "trainIc": 0.12, "validIc": 0.08, "testIc": 0.05}],
        "baselines": {"bestInput": {"windows": [{"k": 1, "ic": 0.04}]}, "equalWeight": {"windows": [0.03]}},
    })
    scatter_modes = [tr["mode"] for tr in single["data"] if tr.get("type") == "scatter"]
    assert scatter_modes and all(m == "lines+markers" for m in scatter_modes)


# --------------------------------------------------------------------------- R1 #9: Strict CFD executionMode dispatch
def test_cfd_execute_stream_strict_exec_mode_dispatch(monkeypatch):
    quant_root = str(Path(__file__).resolve().parents[2] / "modules" / "quant")
    if quant_root not in sys.path:
        sys.path.insert(0, quant_root)
    from modules.quant.native import strategy_research as SR

    cfd_config = {
        "instruments": [{"id": "EURUSD.MT5", "type": "cfd", "pricePrecision": 5, "sizePrecision": 0, "priceIncrement": "0.00001"}],
        "venues": [{"name": "MT5", "barExecution": False}],
    }
    empty_frame = pd.DataFrame(columns=["instrument", "barType", "ts_event", "ts_init", "open", "high", "low", "close", "volume"])
    called: list[tuple[str, object]] = []
    monkeypatch.setattr(SR, "_StreamFeeder", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(SR, "_run_bars_streaming", lambda *_a, **kw: called.append(("bars", kw.get("synthesize_cfd_ask"))))
    monkeypatch.setattr(SR, "_run_cfd_quotes_single", lambda *_a, **_kw: called.append(("quotes", None)))

    # 1. exec_mode == "ticks" with empty quoteFiles -> MUST raise ValueError (never silently run bars)
    inv_ticks = {"runSettings": {"executionMode": "ticks"}, "quoteFiles": {}}
    with pytest.raises(ValueError, match="quoteFiles"):
        SR._execute_stream(SimpleNamespace(), cfd_config, inv_ticks, empty_frame, None, None, lambda *_: None, SimpleNamespace(stopped=False), SimpleNamespace(failure=None))
    assert called == []

    # 2. exec_mode == "m1" with stray quoteFiles and empty frame -> MUST ignore quoteFiles and enter _run_cfd_m1 (explicit missing M1 error)
    inv_m1 = {"runSettings": {"executionMode": "m1"}, "quoteFiles": {"EURUSD.MT5": ["stale.parquet"]}}
    with pytest.raises(ValueError, match="1-minute"):
        SR._execute_stream(SimpleNamespace(), cfd_config, inv_m1, empty_frame, None, None, lambda *_: None, SimpleNamespace(stopped=False), SimpleNamespace(failure=None))
    assert called == []

    # 3. exec_mode == "bars" -> enters _run_bars_streaming with synthesize_cfd_ask=True even if stray quoteFiles exist
    inv_bars = {"runSettings": {"executionMode": "bars"}, "quoteFiles": {"EURUSD.MT5": ["stale.parquet"]}}
    assert SR._execute_stream(SimpleNamespace(), cfd_config, inv_bars, empty_frame, None, None, lambda *_: None, SimpleNamespace(stopped=False), SimpleNamespace(failure=None)) is True
    assert called == [("bars", True)]


# --------------------------------------------------------------------------- R1 #10a & #10c: tickValueCurrency + USD triangular FX + Report early anchor
def test_resolve_cfd_fx_pairs_includes_tick_value_currency_and_usd_triangular_legs():
    from modules.quant.backend.object_data import resolve_cfd_fx_pairs

    catalog = {
        "EURUSD": {"instrumentId": "mt5:demo:EURUSD", "venueId": "mt5:demo", "symbol": "EURUSD", "displaySymbol": "EURUSD", "base": "EUR", "quote": "USD"},
        "USDJPY": {"instrumentId": "mt5:demo:USDJPY", "venueId": "mt5:demo", "symbol": "USDJPY", "displaySymbol": "USDJPY", "base": "USD", "quote": "JPY"},
        "USDCHF": {"instrumentId": "mt5:demo:USDCHF", "venueId": "mt5:demo", "symbol": "USDCHF", "displaySymbol": "USDCHF", "base": "USD", "quote": "CHF"},
    }

    class FakeCtx:
        async def call(self, action, payload):
            assert action == "market.instruments.search"
            q = payload["query"].split(":")[-1]
            hits = [item for sym, item in catalog.items() if sym == q]
            return {"results": [{"instrument": item} for item in hits]}

    # 1. tickValueCurrency="CHF" on USD account resolves USDCHF
    idx_inst = {"instrumentId": "mt5:demo:SMI", "venueId": "mt5:demo", "symbol": "SMI", "displaySymbol": "SMI", "marketType": "cfd", "assetClass": "index", "quote": "USD", "currency": "USD"}
    src_chf = [{"instrument": idx_inst, "nativeInstrument": "SMI.MT5", "cfd": {"currencyProfit": "USD", "currencyMargin": "USD", "tickValueCurrency": "CHF"}}]
    res_chf = asyncio.run(resolve_cfd_fx_pairs(FakeCtx(), src_chf, "USD"))
    assert ("mt5:demo", "CHF") in res_chf
    assert res_chf[("mt5:demo", "CHF")]["symbol"] == "USDCHF"

    # 2. EUR instrument on JPY account without direct EURJPY resolves triangular EURUSD + USDJPY legs
    dax_inst = {"instrumentId": "mt5:demo:DE40", "venueId": "mt5:demo", "symbol": "DE40", "displaySymbol": "DE40", "marketType": "cfd", "assetClass": "index", "quote": "EUR", "currency": "EUR"}
    src_eur = [{"instrument": dax_inst, "nativeInstrument": "DE40.MT5", "cfd": {"currencyProfit": "EUR", "currencyMargin": "EUR"}}]
    res_tri = asyncio.run(resolve_cfd_fx_pairs(FakeCtx(), src_eur, "JPY"))
    symbols = {info["symbol"] for info in res_tri.values()}
    assert symbols == {"EURUSD", "USDJPY"}


def test_report_equity_series_triangular_usd_fx_and_early_anchor(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    quant_root = str(Path(__file__).resolve().parents[2] / "modules" / "quant")
    if quant_root not in sys.path:
        sys.path.insert(0, quant_root)
    from modules.quant.native.strategy_report import Report

    d0 = pd.Timestamp("2024-05-01T00:00:00Z")
    d1 = pd.Timestamp("2024-05-02T00:00:00Z")
    d2 = pd.Timestamp("2024-05-03T00:00:00Z")
    # FX parquet starts at d2 (2 days AFTER backtest start d0!) and only has USD legs (EURUSD & USDJPY).
    fx_path = tmp_path / "cfd-fx-rates.parquet"
    pq.write_table(pa.table({
        "symbol": pa.array(["EURUSD", "USDJPY"], type=pa.string()),
        "ts_ns": pa.array([int(d2.value), int(d2.value)], type=pa.int64()),
        "rate": pa.array([1.10, 150.0], type=pa.float64()),
    }), fx_path)

    frame = pd.DataFrame({
        "instrument": ["DE40.MT5", "DE40.MT5", "DE40.MT5"],
        "ts_event": [
            int((d0 + pd.Timedelta(hours=12)).value),
            int((d1 + pd.Timedelta(hours=12)).value),
            int((d2 + pd.Timedelta(hours=12)).value),
        ],
        "close": [18000.0, 18100.0, 18200.0],
    })
    equity_df = pd.DataFrame({
        "timestampNs": [int((d0 + pd.Timedelta(hours=12)).value), int((d1 + pd.Timedelta(hours=12)).value), int((d2 + pd.Timedelta(hours=12)).value)],
        "account": ["MT5-001", "MT5-001", "MT5-001"],
        "currency": ["EUR", "EUR", "EUR"],
        "equityNumeric": [1000.0, 1010.0, 1020.0],
        "valuation": ["complete", "complete", "complete"],
    })
    config = {
        "instruments": [{"id": "DE40.MT5", "type": "cfd", "currency": "EUR", "cfd": {"currencyProfit": "EUR", "currencyMargin": "EUR"}}],
        "venues": [{"name": "MT5", "balances": ["1000 EUR"]}],
    }
    invocation = {
        "accounts": {"reportCurrency": "JPY"},
        "fxRates": {"path": str(fx_path), "first": {"EURUSD": 1.10, "USDJPY": 150.0}, "latest": {"EURUSD": 1.10, "USDJPY": 150.0}},
    }
    report = Report(SimpleNamespace(), None, config, invocation, frame, {"Account equity": equity_df}, SimpleNamespace(entries=[]), SimpleNamespace(by={}), 252, {})
    daily = report.equity_series()
    # 1 EUR = 1.10 * 150.0 = 165.0 JPY, anchored cleanly at days[0] (no Missing crash on d0 or d1!)
    assert report.rate("EUR", d0) == pytest.approx(165.0)
    assert report.capital == pytest.approx(165_000.0)
    assert float(daily.loc[d0]) == pytest.approx(165_000.0)
    assert float(daily.loc[d2]) == pytest.approx(1020.0 * 165.0)


# --------------------------------------------------------------------------- R1 #11: Per-position HEDGING CFD liquidation tracking
def test_cfd_liquidation_hedging_same_instrument_tracks_per_position_and_deducts_only_on_submit(monkeypatch):
    import types

    quant_root = str(Path(__file__).resolve().parents[2] / "modules" / "quant")
    if quant_root not in sys.path:
        sys.path.insert(0, quant_root)

    # Provide lightweight nautilus_trader package shims only if nautilus_trader is absent in base .venv.
    if "nautilus_trader" not in sys.modules:
        try:
            import nautilus_trader  # noqa: F401
        except ModuleNotFoundError:
            nt_pkg = types.ModuleType("nautilus_trader")
            nt_model = types.ModuleType("nautilus_trader.model")
            nt_model.StrategyId = lambda s: s
            nt_model.OrderSide = SimpleNamespace(BUY="BUY", SELL="SELL")
            nt_trading = types.ModuleType("nautilus_trader.trading")

            class _BaseStrategy:
                def __init__(self, _cfg=None):
                    pass

                @property
                def order_factory(self):
                    return self._fake_order_factory

            nt_trading.Strategy = _BaseStrategy
            nt_trading.StrategyConfig = lambda **kw: SimpleNamespace(**kw)
            monkeypatch.setitem(sys.modules, "nautilus_trader", nt_pkg)
            monkeypatch.setitem(sys.modules, "nautilus_trader.model", nt_model)
            monkeypatch.setitem(sys.modules, "nautilus_trader.trading", nt_trading)

    import modules.quant.talyx_quant as qmod
    from modules.quant.strategy_base import build_strategy_class

    TalyxStrategy = build_strategy_class(qmod)
    strat = object.__new__(TalyxStrategy)
    strat.instrument_ids = ["EURUSD.MT5"]
    strat._cfd_ids = (None, [])
    strat._liquidation_orders = {}
    strat._inflight_cfd_liq = {}
    strat._ledger = None
    strat.strategy_id = "TALYX-001"
    strat.clock = SimpleNamespace(timestamp_ns=lambda: 1_000_000)

    class Cfd:
        def __init__(self):
            self.id = SimpleNamespace(venue="MT5")
            self.quote_currency = "USD"
            self.raw_symbol = "EURUSD"
            self.info = {"cfd": {"calcMode": 0, "contractSize": 100_000.0, "currencyBase": "EUR", "currencyProfit": "USD", "currencyMargin": "EUR"}}

        def make_qty(self, val):
            return val

    inst = Cfd()
    pos1 = SimpleNamespace(id="EURUSD.MT5-H1", signed_qty="100000", avg_px_open=1.10)
    pos2 = SimpleNamespace(id="EURUSD.MT5-H2", signed_qty="100000", avg_px_open=1.099)
    # Existing in-flight liquidation order for pos1 with position_id=None (pre-accept state!)
    existing_liq_order = SimpleNamespace(
        client_order_id="O-LIQ-1",
        instrument_id="EURUSD.MT5",
        position_id=None,
        tags=["exit:liquidation"],
        is_closed=False,
    )
    strat._inflight_cfd_liq["EURUSD.MT5-H1"] = "O-LIQ-1"

    order_store = {"O-LIQ-1": existing_liq_order}
    account = SimpleNamespace(
        base_currency="USD",
        balance_total=lambda _c: SimpleNamespace(as_decimal=lambda: "1000.0"),
        is_margin_account=lambda: True,
        total_maintenance_margin=lambda _c: SimpleNamespace(as_double=lambda: 2000.0),
    )

    class FakeCache:
        def instrument(self, _iid):
            return inst

        def positions_open(self, instrument_id=None):
            return [pos1, pos2]

        def account_for_venue(self, _venue):
            return account

        def orders_inflight(self, **_kw):
            return list(order_store.values())

        def orders_open(self, **_kw):
            return []

        def order(self, cid):
            return order_store.get(cid)

        def quote(self, _iid):
            return None

    submitted: list[tuple[object, object]] = []
    next_id = [2]

    def fake_market(iid, side, qty, **_kw):
        cid = f"O-LIQ-{next_id[0]}"
        next_id[0] += 1
        order = SimpleNamespace(client_order_id=cid, instrument_id=iid, side=side, qty=qty, position_id=None, tags=["exit:liquidation"], is_closed=False)
        order_store[cid] = order
        return order

    strat.cache = FakeCache()
    strat._fake_order_factory = SimpleNamespace(market=fake_market)
    strat.last_bid = lambda _iid: 1.095  # pos1 pnl=-500, pos2 pnl=-400 -> equity = 1000 - 900 = 100 <= 2000*0.5 and <= 1000*0.5!
    strat.last_ask = lambda _iid: 1.0952
    strat.last_close = lambda _iid: 1.095
    strat.cancel_order = lambda _cid: None
    strat.warming_up = lambda: False
    strat.submit_order = lambda order, position_id=None: submitted.append((order.client_order_id, position_id))

    old_settings = qmod._run_settings
    qmod._run_settings = {"executionMode": "bars", "leverage": 100, "exchange": {"liquidation": True, "maintenancePct": 50}}
    try:
        # pos1 is already in-flight (with position_id=None!), yet equity=100 <= remaining_margin(1000)*0.5=500 -> MUST submit close for pos2!
        strat._sync_cfd_liquidation()
        assert submitted == [("O-LIQ-2", "EURUSD.MT5-H2")]
        assert set(strat._inflight_cfd_liq.keys()) == {"EURUSD.MT5-H1", "EURUSD.MT5-H2"}

        # Order filled/rejected/canceled cleans _inflight_cfd_liq immediately
        strat.on_order_rejected(SimpleNamespace(client_order_id="O-LIQ-2"))
        assert "EURUSD.MT5-H2" not in strat._inflight_cfd_liq
        order_store["O-LIQ-1"].is_closed = True
        strat._prune_inflight_cfd_liq()
        assert strat._inflight_cfd_liq == {}
    finally:
        qmod._run_settings = old_settings


# --------------------------------------------------------------------------- R1 #12: NETTING same-timestamp reversal swap attribution
def test_report_trade_rows_netting_reversal_same_timestamp_no_swap_double_count():
    quant_root = str(Path(__file__).resolve().parents[2] / "modules" / "quant")
    if quant_root not in sys.path:
        sys.path.insert(0, quant_root)
    from modules.quant.native.strategy_report import Report

    t1 = 1_714_521_600_000_000_000
    t_swap = t1 + 86_400_000_000_000
    t_end = t_swap + 3_600_000_000_000

    # Trade 1 (Long): opened at t1, reversed & closed at t_swap -> Nautilus snapshot UUID position_id
    # Trade 2 (Short): opened at t_swap via reversal, still open -> reuses base position_id!
    positions_df = pd.DataFrame([
        {
            "instrument_id": "EURUSD.MT5",
            "position_id": "EURUSD.MT5-TALYX-001-snap1",
            "ts_opened": t1,
            "ts_closed": t_swap,
            "avg_px_open": 1.1000,
            "avg_px_close": 1.1010,
            "peak_qty": 10000.0,
            "quantity": 0.0,
            "entry": "BUY",
            "realized_pnl": "10.0 USD",
            "opening_order_id": "O-1",
            "closing_order_id": "O-2",
            "events": [],
        },
        {
            "instrument_id": "EURUSD.MT5",
            "position_id": "EURUSD.MT5-TALYX-001",
            "ts_opened": t_swap,
            "ts_closed": None,
            "avg_px_open": 1.1010,
            "avg_px_close": None,
            "peak_qty": 10000.0,
            "quantity": 10000.0,
            "entry": "SELL",
            "realized_pnl": "0.0 USD",
            "opening_order_id": "O-2",
            "closing_order_id": None,
            "events": [],
        },
    ])
    fake_engine = SimpleNamespace(
        generate_positions_report=lambda: positions_df,
        generate_fills_report=lambda: pd.DataFrame(),
        cache=SimpleNamespace(orders=lambda: []),
    )
    frame = pd.DataFrame({"instrument": ["EURUSD.MT5", "EURUSD.MT5"], "ts_event": [t1, t_end], "close": [1.1000, 1.1010]})
    config = {"instruments": [{"id": "EURUSD.MT5", "type": "cfd", "currency": "USD"}]}
    # Swap charged at t_swap for Trade 1 (ts_opened=t1, base position_id="EURUSD.MT5-TALYX-001")
    ledger = SimpleNamespace(
        entries=[{
            "kind": "swap",
            "instrument": "EURUSD.MT5",
            "t": t_swap,
            "amount": 3.5,
            "currency": "USD",
            "position_id": "EURUSD.MT5-TALYX-001",
            "ts_opened": t1,
        }],
        order_costs=lambda _fills: [],
        moments={},
    )
    prices = SimpleNamespace(by={}, close=lambda *_a: 1.1010)
    report = Report(fake_engine, None, config, {"accounts": {"reportCurrency": "USD"}}, frame, {}, ledger, prices, 252, {})
    report.currency = "USD"
    rows = report.trade_rows()
    assert len(rows) == 2
    assert rows[0]["funding"] == pytest.approx(3.5)
    assert rows[1]["funding"] == pytest.approx(0.0)
