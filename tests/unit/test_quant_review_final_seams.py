"""Targeted regression tests for cross-layer Quant seams fixed during independent final review."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from talyx_sdk import ContractError

from modules.quant.backend.library_routes import mount_library
from modules.quant.native import allocation_results
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.report import build_report
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api.strategy import Strategy
from tests.unit.test_quant_b3_ui_projections import _build_test_app, _close_all


def test_mode_switch_to_code_seeds_missing_entry_without_overwriting_existing(tmp_path: Path) -> None:
    _ctx, services, records, _client = _build_test_app(tmp_path)
    try:
        # 1. Signal: formula -> code seeds signal.py; toggling back & forth preserves user edits.
        sig = services.store.create(
            {
                "kind": "signal",
                "mode": "formula",
                "name": "Momentum",
                "formula": "CSRank($close / Ref($close, 10) - 1)",
            },
            workspace_id="ws-ui",
        )
        sig_entry = Path(sig["directory"]) / "signal.py"
        assert not sig_entry.is_file()

        services.store.update(sig["id"], {"mode": "code"})
        assert sig_entry.is_file()
        seeded_text = sig_entry.read_text(encoding="utf-8")
        assert "def " in seeded_text

        custom_sig = "# custom signal code\ndef signal(panel, ctx=None):\n    return panel['close']\n"
        sig_entry.write_text(custom_sig, encoding="utf-8")
        services.store.update(sig["id"], {"mode": "formula"})
        services.store.update(sig["id"], {"mode": "code"})
        assert sig_entry.read_text(encoding="utf-8") == custom_sig

        # 2. Allocation: standard -> code seeds allocation.py; toggling preserves user edits.
        alloc = services.store.create({"kind": "allocation", "mode": "standard", "name": "Core Alloc"}, workspace_id="ws-ui")
        alloc_entry = Path(alloc["directory"]) / "allocation.py"
        assert not alloc_entry.is_file()

        services.store.update(alloc["id"], {"mode": "code"})
        assert alloc_entry.is_file()
        assert "def weights(" in alloc_entry.read_text(encoding="utf-8")

        custom_alloc = "# custom allocation code\ndef weights(returns_window, prev_weights, ctx=None):\n    return prev_weights\n"
        alloc_entry.write_text(custom_alloc, encoding="utf-8")
        services.store.update(alloc["id"], {"mode": "standard"})
        services.store.update(alloc["id"], {"mode": "code"})
        assert alloc_entry.read_text(encoding="utf-8") == custom_alloc
    finally:
        _close_all(services, records)


def test_allocation_period_table_preserves_deferral_notice() -> None:
    periods = [
        {
            "heldFrom": pd.Timestamp("2024-02-05"),
            "date": pd.Timestamp("2024-02-02"),
            "plannedTurnover": 0.15, "turnoverReason": None, "plannedCost": 0.0004,
            "initial": False, "buys": 0.15, "sales": 0.15,
            "covFreq": "daily", "covSampleObs": 60,
            "used": ["A", "B"], "dropped": [], "locked": [],
            "turnover": 0.15,
            "cost": 0.0004,
            "bound": {},
            "left": [],
            "status": "solved",
            "note": "",
            "fix": None,
            "deferralNotice": "Rebalance deferred across holiday to 2024-02-05.",
        },
    ]
    rows = allocation_results.period_table(periods)
    assert len(rows) == 1
    assert rows[0]["deferralNotice"] == "Rebalance deferred across holiday to 2024-02-05."
    assert (rows[0]["decisionDate"], rows[0]["date"]) == ("2024-02-02", "2024-02-05")


def test_library_ui_route_returns_uncompacted_report_over_18kb(tmp_path: Path) -> None:
    ctx, services, records, _base_client = _build_test_app(tmp_path)
    try:
        lib_router = APIRouter()
        mount_library(lib_router, services)
        app = FastAPI()
        app.include_router(lib_router)

        @app.exception_handler(ContractError)
        async def _on_err(_req, error: ContractError):
            return JSONResponse({"error": error.to_dict()}, status_code=404 if error.code == "not_found" else 400)

        client = TestClient(app)

        df = pd.DataFrame({
            "date": ["2024-01-02", "2024-01-03"],
            "availableAt": ["2024-01-02T21:00:00Z", "2024-01-03T21:00:00Z"],
            "instrumentId": ["US:SPY", "US:SPY"],
            "value": [0.5, 0.8],
        })
        big_report = {
            "metrics": {"rankIc": 0.04},
            "series": [{"date": f"2024-01-{(i % 28) + 1:02d}", "payload": "x" * 100} for i in range(300)],
        }
        _item, pub = services.library.store.publish_version(
            name="Large Report Signal",
            kind="signal",
            source_kind="object_run",
            values=df,
            report=big_report,
        )
        vid = pub["versionId"]

        # Public read_library compacts (> 18 KB) via hand_over file.
        pub_res = asyncio.run(ctx.handlers["read_library"]({"versionId": vid, "part": "report"}, None))
        assert "file" in pub_res and "report" not in pub_res

        # Private UI route returns full inline uncompacted report.
        resp = client.get(f"/library/versions/{vid}", params={"part": "report"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["versionId"] == vid
        assert body["report"]["metrics"]["rankIc"] == 0.04
        assert len(body["report"]["series"]) == 300
    finally:
        _close_all(services, records)


def test_strategy_work_by_instrument_and_results_compare_to(tmp_path: Path) -> None:
    _ctx, services, records, client = _build_test_app(tmp_path)
    try:
        obj = services.store.create(
            {
                "kind": "strategy",
                "name": "Dual Strat",
                "data": {"symbols": ["US:SPY", "US:IEF"], "timeframe": "1d", "start": "2024-01-01", "end": "2024-06-30"},
            },
            workspace_id="ws-ui",
        )
        r1 = services.run_store.create_record(
            object_record=obj,
            run_kind="single",
            settings={
                "data": {"symbols": ["US:SPY", "US:IEF"], "timeframe": "1d", "start": "2024-01-01", "end": "2024-06-30"},
                "params": {"lookback": 10},
                "run": {"capital": 100_000},
            },
        )
        services.run_store.update(r1["id"], state="completed", stage="completed")
        r2 = services.run_store.create_record(
            object_record=obj,
            run_kind="single",
            settings={
                "data": {"symbols": ["US:SPY", "US:IEF"], "timeframe": "1d", "start": "2024-01-01", "end": "2024-06-30"},
                "params": {"lookback": 20},
                "run": {"capital": 200_000},
            },
        )
        services.run_store.update(r2["id"], state="completed", stage="completed")

        report_r1 = {
            "toc": [{"id": "summary", "title": "Summary"}],
            "work": {"kind": "multi", "currency": "USD", "capital": 100_000, "stats": {"cagr": 0.11, "sharpe": 1.1}},
            "sections": {
                "summary": {
                    "returnStatistics": [{"name": "CAGR", "run": 0.11, "benchmark": 0.08}],
                    "againstBenchmark": {"alpha": 0.03, "beta": 0.8},
                },
                "trades": {"split": {"all": {"trades": 12, "winRate": 0.58}}},
                "instruments": {"rows": [{"instrument": "SPY", "instrumentId": "US:SPY", "pnl": 4000, "fees": 20, "gross": 4020, "trades": 6}]},
            },
        }
        report_r2 = {
            "toc": [{"id": "summary", "title": "Summary"}],
            "work": {"kind": "multi", "currency": "USD", "capital": 200_000, "stats": {"cagr": 0.15, "sharpe": 1.4}},
            "sections": {
                "summary": {
                    "returnStatistics": [{"name": "CAGR", "run": 0.15, "benchmark": 0.08}],
                    "againstBenchmark": {"alpha": 0.06, "beta": 0.75},
                },
                "trades": {"split": {"all": {"trades": 15, "winRate": 0.60}}},
                "instruments": {"rows": [{"instrument": "SPY", "instrumentId": "US:SPY", "pnl": 9000, "fees": 35, "gross": 9035, "trades": 8}]},
            },
        }
        (services.run_store.run_dir(r1["id"]) / "report.json").write_text(json.dumps(report_r1), encoding="utf-8")
        (services.run_store.run_dir(r2["id"]) / "report.json").write_text(json.dumps(report_r2), encoding="utf-8")

        # Work projection attaches byInstrument from sections.instruments.rows
        work_resp = client.get(f"/runs/{r2['id']}", params={"part": "work"})
        assert work_resp.status_code == 200
        work_data = work_resp.json()["data"]
        assert len(work_data["byInstrument"]) == 1
        assert work_data["byInstrument"][0]["instrument"] == "SPY"

        # Results projection resolves compareTo into data.compared
        res_resp = client.get(f"/runs/{r2['id']}", params={"part": "results", "compareTo": r1["id"]})
        assert res_resp.status_code == 200
        compared = res_resp.json()["data"]["compared"]
        assert len(compared) == 1
        assert compared[0]["runId"] == r1["id"]
        assert compared[0]["rows"]["CAGR"] == 0.11
        assert compared[0]["against"]["alpha"] == 0.03
        assert compared[0]["tradeStats"]["trades"] == 12
        assert len(compared[0]["whatDiffers"]) >= 1
    finally:
        _close_all(services, records)


def test_strategy_report_liquidation_order_status_matches_counts() -> None:
    """When a leveraged position hits liquidation stop, order_rows status matches order_counts."""
    n = 10
    dates = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC")
    open_ns = dates.as_unit("ns").asi8
    close_ns = open_ns + 86_400_000_000_000
    closes = np.array([100.0, 100.0, 90.0, 70.0, 60.0, 55.0, 55.0, 55.0, 55.0, 55.0], dtype=np.float64).reshape(n, 1)
    spec = InstrumentSpec(
        symbol="BTC-USDT-SWAP",
        instrument_id="OKX:BTC-USDT-SWAP",
        market="CRYPTO_PERP",
        asset_class="crypto",
        currency="USDT",
        leverage=10.0,
        maintenance_margin_rate=0.05,
        liquidation_enabled=True,
    )
    md = build_market_data(
        specs=[spec],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=closes,
        raw_high=closes + 1.0,
        raw_low=closes - 1.0,
        raw_close=closes,
        raw_volume=np.full((n, 1), 1_000_000.0),
    )

    class _OverLeveraged(Strategy):
        def on_bar(self, ctx, bar):
            if bar.bar_idx == 0:
                ctx.broker.buy("BTC-USDT-SWAP", 900.0)

    cfg = EngineConfig(
        initial_capital=10_000.0,
        currency="USDT",
        max_position=10.0,
        liquidation_enabled=True,
    )
    result = ClockEngine(md, _OverLeveraged(), cfg).run()
    built = build_report(result, md, cfg)
    order_counts = built["sections"]["orders"]["counts"]
    assert order_counts.get("Liquidation stop", 0) >= 1
    liq_rows = [row for row in built["tables"]["orders"] if row["status"] == "Liquidation stop"]
    assert len(liq_rows) == order_counts["Liquidation stop"]


def test_d1_d2_symbol_normalization_universe_exclusivity_and_allocation_pool_freeze(tmp_path: Path) -> None:
    """D1/D2: {instrument} dicts normalize to string IDs, universe switches drop sibling keys, and Allocation freezes all pool Market symbols."""
    from modules.quant.backend.allocation_prep import pool_of
    from modules.quant.backend.allocation_runs import (
        _allocation_data,
        _freeze_for_allocation,
        _reconcile_pool_rows_with_bars,
    )
    from modules.quant.backend.data_freeze import (
        FreezeService,
        normalize_index_spec,
        normalize_symbol_list,
    )

    aapl = {"instrument": {"instrumentId": "vi2_aapl", "symbol": "AAPL", "displaySymbol": "AAPL", "venueId": "US", "assetClass": "equity", "currency": "USD"}}
    msft = {"instrument": {"instrumentId": "vi2_msft", "symbol": "MSFT", "displaySymbol": "MSFT", "venueId": "US", "assetClass": "equity", "currency": "USD"}}
    assert normalize_symbol_list([aapl, msft, "US:NVDA", aapl]) == ["vi2_aapl", "vi2_msft", "US:NVDA"]
    assert normalize_index_spec({"instrument": {"instrumentId": "vi2_spx", "symbol": "^GSPC"}, "asOf": "2024-01-01"}) == {
        "symbol": "vi2_spx",
        "at": "2024-01-01",
    }

    _ctx, services, records, _client = _build_test_app(tmp_path)
    try:
        # 1. ObjectStore.update removes sibling universe keys and clears stale freezeId
        sig = services.store.create(
            {"kind": "signal", "name": "Switch Test", "data": {"list": "list_old", "freezeId": "frz_stale", "timeframe": "1d"}},
            workspace_id="ws-ui",
        )
        updated = services.store.update(sig["id"], {"data": {"symbols": [aapl, msft]}})
        data_after = updated["settings"]["data"]
        assert "list" not in data_after and "listId" not in data_after and "index" not in data_after
        assert "freezeId" not in data_after
        assert len(data_after["symbols"]) == 2

        updated2 = services.store.update(sig["id"], {"data": {"list": "list_new"}})
        data_after2 = updated2["settings"]["data"]
        assert data_after2.get("list") == "list_new"
        assert "symbols" not in data_after2

        # 2. FreezeService._universe sends string IDs (never raw dicts) to market.instruments.get
        seen_batches: list[list[str]] = []

        class _FakeMarketCtx:
            async def call(self, action: str, req: dict):
                if action == "market.instruments.get":
                    assert all(isinstance(s, str) for s in req["symbols"])
                    seen_batches.append(list(req["symbols"]))
                    return {
                        "items": [
                            {"status": "found", "codes": [], "instrument": {"instrumentId": s, "venueId": "US", "assetClass": "equity",
                             "marketType": "spot", "displaySymbol": s.split("_")[-1].upper(), "symbol": s.split("_")[-1].upper()}}
                            for s in req["symbols"]
                        ],
                        "nextCursor": None,
                    }
                raise AssertionError(f"unexpected call {action}")

        fsvc = FreezeService(_FakeMarketCtx(), services.freeze_store, services.lists)
        resolved, _ = asyncio.run(fsvc._universe(symbols=[aapl, msft], list_id=None, index=None, window={}))
        assert seen_batches == [["vi2_aapl", "vi2_msft"]]
        assert len(resolved) == 2

        # 3. Allocation pool_of + _freeze_for_allocation freezes ALL Market symbols in pool + data.symbols
        strat_df = pd.DataFrame({
            "date": ["2024-01-02", "2024-01-03"],
            "availableAt": ["2024-01-02T21:00:00Z", "2024-01-03T21:00:00Z"],
            "value": [0.01, -0.005],
        })
        _item, strat_ver = services.library.store.publish_version(
            name="Strat A",
            kind="strategy_returns",
            source_kind="run",
            values=strat_df,
            currency="USD",
            calendar_id="XNYS",
            net_of_cost=True,
        )
        alloc_obj = services.store.create(
            {
                "kind": "allocation",
                "name": "Mixed Pool",
                "data": {"symbols": [aapl], "timeframe": "1d", "start": "2024-01-01"},
                "params": {
                    "objective": "risk_parity",
                    "pool": [
                        {"ticker": "AAPL", "instrumentId": "vi2_aapl", "group": "Stocks", "currency": "USD"},
                        {"ticker": "US:MSFT", "instrumentId": "vi2_msft", "group": "Stocks", "currency": "USD"},
                        {"ticker": "Strat A", "versionId": strat_ver["versionId"], "group": "Strategies", "currency": "USD"},
                    ],
                },
            },
            workspace_id="ws-ui",
        )
        rows = pool_of(alloc_obj, alloc_obj["settings"]["params"])
        assert [r["ticker"] for r in rows] == ["AAPL", "US:MSFT", "Strat A"]

        captured_freeze_args: dict = {}

        class _StubFreeze:
            async def freeze_bars(self, **kwargs):
                captured_freeze_args.update(kwargs)
                df_bars = pd.DataFrame({
                    "label": [1704153600000, 1704240000000, 1704153600000, 1704240000000],
                    "column": ["AAPL", "AAPL", "MSFT", "MSFT"],
                    "close": [180.0, 182.0, 370.0, 375.0],
                    "instrumentId": ["vi2_aapl", "vi2_aapl", "vi2_msft", "vi2_msft"],
                })
                df_bars["time"] = df_bars["label"]
                df_bars["openAt"] = df_bars["label"] + 14 * 3600000 + 1800000
                df_bars["closeAt"] = df_bars["knownAt"] = df_bars["label"] + 21 * 3600000
                df_bars["sessionDate"] = pd.to_datetime(df_bars["label"], unit="ms").dt.strftime("%Y-%m-%d")
                from tests.unit.quant_clocks import clock_from_bars
                info = {
                    "calendars": {"XNYS": clock_from_bars(df_bars, "America/New_York")},
                    "instruments": [{**x["instrument"], "column": x["instrument"]["symbol"],
                                     "calendarId": "XNYS", "timezone": "America/New_York"} for x in (aapl, msft)],
                    "coverage": {"start": "2024-01-02", "end": "2024-01-03"},
                }
                return services.freeze_store.write_freeze(fingerprint_payload={"symbols": kwargs["symbols"]},
                                                          timeframe="1d", start_date="2024-01-02", end_date="2024-01-03",
                                                          bars=df_bars, info=info)

        services.freeze = _StubFreeze()
        fid = asyncio.run(_freeze_for_allocation(services, alloc_obj["settings"], rows, None))
        bars, info, _cals, _zones, _delisted = asyncio.run(_allocation_data(services, fid))
        assert captured_freeze_args["symbols"] == ["vi2_aapl", "vi2_msft"]
        assert captured_freeze_args["list_id"] is None
        reconciled = _reconcile_pool_rows_with_bars(rows, bars, info)
        assert [r["ticker"] for r in reconciled] == ["AAPL", "MSFT", "Strat A"]
    finally:
        _close_all(services, records)


def test_d3_real_py313_kernel_execute_and_restart_while_starting(tmp_path: Path) -> None:
    """D3: Real Py3.13 ipykernel starts under sdk Activity, evaluates 1+1 -> 2, and cleanly restarts mid-startup."""
    import sys
    from types import SimpleNamespace

    from talyx_sdk.process import _TASK_ACTIVITY, Activity

    from modules.quant.backend.kernels import Kernels
    from modules.quant.backend.runtime import Processes

    run_counter = 0
    ended_runs: list[str] = []

    class _FakeSdk:
        async def run_token(self, *_args, **_kwargs):
            nonlocal run_counter
            run_counter += 1
            return {"runId": f"run_k_{run_counter}", "token": f"tok_{run_counter}", "url": "http://127.0.0.1:0"}

        async def call(self, name: str, args: dict):
            if name == "platform.runs.end":
                ended_runs.append(args["runId"])
                return {}
            return {}

    async def _run() -> None:
        sdk = _FakeSdk()
        nb_dir = tmp_path / "nb"
        common_dir = tmp_path / "common"
        nb_dir.mkdir(parents=True, exist_ok=True)
        common_dir.mkdir(parents=True, exist_ok=True)
        (nb_dir / "notebook.ipynb").write_text(json.dumps({"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}), encoding="utf-8")

        quant_ctx = SimpleNamespace(
            sdk=sdk,
            data_dir=tmp_path,
            user_dir=tmp_path,
            socket_path=None,
            workspace=lambda: "ws",
            publish=lambda *_a, **_kw: None,
            start=lambda coro: asyncio.create_task(coro),
            processes=None,
        )
        procs = Processes(quant_ctx)
        quant_ctx.processes = procs

        class _PackagesStub:
            kernels = None

            def active_environment(self):
                return {
                    "mode": "host",
                    "preparationId": None,
                    "lockDigest": None,
                    "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                    "interpreterPath": sys.executable,
                    "environmentPath": None,
                }

            async def point_vscode(self, _records):
                return None

        manager = Kernels(
            quant_ctx,
            SimpleNamespace(root=tmp_path),
            SimpleNamespace(root=common_dir),
            _PackagesStub(),
        )
        obj = {"id": "nb_d3", "name": "D3 Kernel", "workspaceId": "ws", "directory": str(nb_dir)}

        proc_stub = SimpleNamespace(next_id=lambda: "act_1", activities={}, send=lambda *_a, **_kw: None)
        activity = Activity(proc_stub, "ws", "test_kernel_task", "test")
        tok = _TASK_ACTIVITY.set(activity)
        try:
            try:
                # 1. Cold start + import talyx_quant as q + execute 1 + 1 -> (True, 2)
                session = manager.ensure(obj)
                res1 = await (
                    await session.execute(
                        "c1",
                        "import talyx_quant as q\n(all(hasattr(q, a) for a in ('data', 'run', 'backtest', 'library', 'param', 'StrategyContext')), 1 + 1)",
                        wait=True,
                    )
                )
                assert res1["status"] == "ok"
                assert any(out.get("data", {}).get("text/plain") == "(True, 2)" for out in res1["outputs"])
                assert session.state == "idle"
                assert len(activity.jobs) >= 1
                await session.stop()

                # 2. Trigger restart() while state == "starting" (must NOT throw "The kernel is already starting.")
                session2 = manager.ensure(obj)
                for _ in range(100):
                    if session2.state == "starting":
                        break
                    await asyncio.sleep(0.02)
                await session2.restart()
                res2 = await (await session2.execute("c2", "2 + 3", wait=True))
                assert res2["status"] == "ok"
                assert any(out.get("data", {}).get("text/plain") == "5" for out in res2["outputs"])
                await session2.stop()
            finally:
                for sess in list(manager.sessions.values()):
                    await sess.stop()
        finally:
            _TASK_ACTIVITY.reset(tok)
        assert len(ended_runs) >= 2

    asyncio.run(_run())


def test_d5_list_objects_exposes_published_library_version(tmp_path: Path) -> None:
    """D5: list_objects and build_home expose representativeRun.version='v1' and library.text='v1' for published objects."""
    from modules.quant.backend.quant_home import build_home

    ctx, services, records, _client = _build_test_app(tmp_path)
    try:
        sig = services.store.create(
            {"kind": "signal", "mode": "formula", "name": "Published Mom", "formula": "CSRank($close / Ref($close, 5) - 1)"},
            workspace_id="ws-ui",
        )
        run = services.run_store.create_record(object_record=sig, run_kind="single", settings=sig["settings"])
        services.run_store.update(run["id"], state="completed", stage="completed", metrics={"rankIc": 0.05})
        df = pd.DataFrame({
            "date": ["2024-01-02"],
            "availableAt": ["2024-01-02T21:00:00Z"],
            "instrumentId": ["US:SPY"],
            "value": [1.0],
        })
        services.library.store.publish_version(
            name="Published Mom",
            kind="signal",
            source_kind="run",
            object_id=sig["id"],
            run_id=run["id"],
            workspace_id="ws-ui",
            values=df,
        )

        listed = asyncio.run(ctx.handlers["list_objects"]({"scope": "workspace"}, None))
        row = next(item for item in listed["items"] if item["objectId"] == sig["id"])
        assert row["representativeRun"]["version"] == "v1"
        assert row["representativeRun"]["published"] is True
        assert row["library"]["text"] == "v1"
        assert row["runsCount"] == 1

        home = build_home(services, workspace_id="ws-ui")
        hrow = next(item for item in home["recent"] if item["objectId"] == sig["id"])
        assert hrow["representativeRun"]["version"] == "v1"
        assert hrow["library"]["text"] == "v1"
    finally:
        _close_all(services, records)


def test_d9_signal_borrow_pct_respects_explicit_zero_and_default() -> None:
    """D9: Signal defaults align on 0.3% borrow, while explicit borrowPct=0 runs and reports 0.0%."""
    from modules.quant.backend.adapters.signal import SignalAdapter
    from modules.quant.backend.signal_runs import _execute_signal_pipeline
    from modules.quant.native.signal_engine import SignalPanel

    adapter = SignalAdapter()
    defaults = adapter.create_defaults({"kind": "signal", "mode": "formula"})
    assert defaults["settings"]["run"]["borrowPct"] == 0.3

    rng = np.random.default_rng(7)
    n_days, n_names = 80, 6
    dates = pd.date_range("2024-01-02", periods=n_days, freq="B", tz="UTC")
    rows = []
    for j in range(n_names):
        prices = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.015, size=n_days))
        for i, dt in enumerate(dates):
            rows.append({
                "label": int(dt.value // 1_000_000),
                "column": f"S{j}",
                "open": float(prices[i]),
                "high": float(prices[i] * 1.01),
                "low": float(prices[i] * 0.99),
                "close": float(prices[i]),
                "volume": 100_000.0,
                "turnover": float(prices[i] * 100_000.0),
            })
    bars = pd.DataFrame(rows)
    info = {"instruments": [{"instrumentId": f"US:S{j}", "displaySymbol": f"S{j}", "column": f"S{j}"} for j in range(n_names)]}
    panel = SignalPanel.from_bars(bars, info)
    out = _execute_signal_pipeline(
        panel,
        mode="formula",
        settings={
            "formula": "CSRank($close / Ref($close, 5) - 1)",
            "run": {"returnClock": "close_to_close", "holding": 5, "delay": 1, "costBps": 5.0, "borrowPct": 0},
        },
        code_source=None,
        upstream_factors={},
    )
    assert out["evaluation"]["tabs"]["turnover"]["borrowPct"] == 0.0


def test_n1_talyx_quant_top_level_import_without_repo_root(tmp_path: Path) -> None:
    """N1: `import talyx_quant as q` works in a clean subprocess with PYTHONPATH=modules/quant only (no repo root)."""
    import os
    import subprocess
    import sys

    quant_root = Path(__file__).resolve().parents[2] / "modules" / "quant"
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() != "PYTHONPATH"
    }
    env["PYTHONPATH"] = str(quant_root)
    code = (
        "import talyx_quant as q\n"
        "from quant_api.strategy import Strategy\n"
        "for attr in ('data', 'run', 'backtest', 'library', 'param', 'choice', 'pick', 'table', 'ops', 'alpha158', 'allocate', 'StrategyContext', 'ResearchData'):\n"
        "    assert hasattr(q, attr), f'missing {attr}'\n"
        "assert q.param('win', 20) == 20\n"
        "class _S(Strategy):\n"
        "    pass\n"
        "assert issubclass(_S, Strategy)\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(quant_root)!r});\n{code}"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "OK" in proc.stdout
