"""Comprehensive unit tests for Wave 2 B2c (Notebook q.* SDK, notebook_extract, Py3.13 kernel cleanup, and AI docs)."""
from __future__ import annotations

import ast
import asyncio
import json
import math
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest
from fastapi import APIRouter, FastAPI
from starlette.testclient import TestClient
from talyx_sdk import ContractError

from modules.quant import talyx_quant as q
from modules.quant.backend.adapters import register_default_adapters
from modules.quant.backend.adapters.notebook import NotebookAdapter, empty_notebook_doc, make_cell
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.kernels import KernelSession
from modules.quant.backend.library import Library
from modules.quant.backend.notebook_routes import NotebookServices, mount_notebooks
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.run_store import TaskLinkRegistry
from modules.quant.backend.snapshot_import import (
    resolve_import_path,
    run_staging_dir,
)
from modules.quant.backend.work_records import WorkRecords
from modules.quant.quant_api import notebook as nb_api

QUANT_ROOT = Path(__file__).resolve().parents[2] / "modules" / "quant"


# ── 1. q.* Notebook SDK: obsolete APIs gone, zero mutable global state ────────

def test_obsolete_apis_removed_and_zero_module_global_state():
    from modules.quant.quant_api.strategy import Strategy as NativeStrategyProtocol

    for banned in ("qlib", "fit_network", "model", "publish_model", "library_data_type", "_loaded", "_Run"):
        assert not hasattr(q, banned), f"Obsolete API {banned!r} still exposed on talyx_quant"
        assert not hasattr(nb_api, banned), f"Obsolete API {banned!r} still exposed on quant_api.notebook"
    # Native v0.4 Strategy protocol is exported on talyx_quant (not legacy Nautilus Strategy) and never on notebook module.
    assert q.Strategy is NativeStrategyProtocol
    assert not hasattr(nb_api, "Strategy")

    # q.pick drops pinned="run" and defaults to unified signal kind.
    import inspect

    sig = inspect.signature(q.pick)
    assert "pinned" not in sig.parameters
    assert sig.parameters["kinds"].default == ("signal",)


# ── 2. q.data(): local mp/mv adjustment, turnover/raw_close/raw_volume, real vwap

def test_q_data_local_mp_mv_adjustment_turnover_raw_and_real_vwap(tmp_path, monkeypatch):
    # 2-for-1 split on day 2 (2024-01-03): day 1 has mp=0.5, mv=0.5; day 2 has mp=1.0, mv=1.0.
    t1 = int(pd.Timestamp("2024-01-02T00:00:00Z").as_unit("ms").value)
    t2 = int(pd.Timestamp("2024-01-03T00:00:00Z").as_unit("ms").value)
    bars = pd.DataFrame({
        "time": [t1, t2, t1, t2],
        "closeAt": [t1, t2, t1, t2],
        "knownAt": [t1, t2, t1, t2],
        "label": [t1, t2, t1, t2],
        "column": ["US:AAPL", "US:AAPL", "US:MSFT", "US:MSFT"],
        "instrumentId": ["inst_aapl", "inst_aapl", "inst_msft", "inst_msft"],
        "open": [100.0, 50.0, 200.0, 210.0],
        "high": [104.0, 52.0, 205.0, 215.0],
        "low": [98.0, 49.0, 198.0, 208.0],
        "close": [100.0, 50.0, 200.0, 210.0],
        "volume": [1000.0, 2000.0, 500.0, 600.0],
        # AAPL has real turnover inside [low, high]; MSFT has no turnover (NaN -> real vwap stays NaN).
        "turnover": [101_000.0, 102_000.0, float("nan"), float("nan")],
        "mp": [0.5, 1.0, 1.0, 1.0],
        "mv": [0.5, 1.0, 1.0, 1.0],
    })
    bars_path = tmp_path / "bars.parquet"
    bars.to_parquet(bars_path, index=False)
    info = {
        "timeframe": "1d",
        "annualization": 252,
        "instruments": [
            {"column": "US:AAPL", "instrumentId": "inst_aapl", "displaySymbol": "AAPL"},
            {"column": "US:MSFT", "instrumentId": "inst_msft", "displaySymbol": "MSFT"},
        ],
    }
    info_path = tmp_path / "info.json"
    info_path.write_text(json.dumps(info), encoding="utf-8")

    calls = []

    def fake_call(name, payload, timeout=None):
        calls.append((name, payload))
        if name == "quant.freeze_research_bars":
            return {"taskId": "task-frz-1"}
        if name == "platform.tasks.get":
            return {
                "state": "completed",
                "result": {
                    "freezeId": "frz_abc",
                    "bars": {"path": str(bars_path)},
                    "info": {"path": str(info_path)},
                    "extras": None,
                },
            }
        raise AssertionError(f"Unexpected call {name}")

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)

    # Split+dividend adjusted view
    rd = q.data(["US:AAPL", "US:MSFT"], "1d", "2024-01-02", "2024-01-03", poll_interval=0)
    assert calls[0][0] == "quant.freeze_research_bars"
    assert list(rd.close.columns) == ["AAPL", "MSFT"]
    assert rd.close.attrs["instruments"] == {"AAPL": "inst_aapl", "MSFT": "inst_msft"}

    # Raw unadjusted values preserved exactly
    assert rd.raw_close["AAPL"].tolist() == pytest.approx([100.0, 50.0])
    assert rd.raw_volume["AAPL"].tolist() == pytest.approx([1000.0, 2000.0])
    assert rd.turnover["AAPL"].tolist() == pytest.approx([101_000.0, 102_000.0])

    # Local float64 mp/mv adjustment: day 1 price halved, day 1 volume doubled
    assert rd.close["AAPL"].tolist() == pytest.approx([50.0, 50.0])
    assert rd.volume["AAPL"].tolist() == pytest.approx([2000.0, 2000.0])

    # Real turnover-based vwap: day 1 raw vwap = 101 -> adjusted = 50.5; day 2 = 51.0; MSFT stays NaN (no fake (H+L+C)/3)
    assert rd.vwap["AAPL"].tolist() == pytest.approx([50.5, 51.0])
    assert rd.vwap["MSFT"].isna().all()

    # Raw view leaves prices and volumes untouched
    rd_raw = q.data(symbols=["US:AAPL"], timeframe="1d", start="2024-01-02", adjustment="raw", poll_interval=0)
    assert rd_raw.close["AAPL"].tolist() == pytest.approx([100.0, 50.0])
    assert rd_raw.volume["AAPL"].tolist() == pytest.approx([1000.0, 2000.0])


def test_q_data_cancels_task_on_keyboard_interrupt(monkeypatch):
    calls = []

    def fake_call(name, payload, timeout=None):
        calls.append((name, payload))
        if name == "quant.freeze_research_bars":
            return {"taskId": "task-frz-int"}
        if name == "platform.tasks.get":
            raise KeyboardInterrupt
        return {}

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)
    with pytest.raises(KeyboardInterrupt):
        q.data(index={"symbol": "^GSPC"}, timeframe="1d", start="2024-01-01", poll_interval=0)
    assert [c[0] for c in calls] == ["quant.freeze_research_bars", "platform.tasks.get", "platform.tasks.cancel"]
    assert calls[-1][1] == {"taskId": "task-frz-int"}


# ── 3. q.run() & q.backtest(): taskId polling, KeyboardInterrupt cancel, per-run staging

def test_q_backtest_polls_task_stages_temp_signal_in_private_dir_and_cleans_up(tmp_path, monkeypatch):
    # pytest's default tmp_path itself lives under the system temp directory.
    # Keep the simulated system temp and the private run directory disjoint.
    system_temp = tmp_path / "system-temp"
    system_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_temp))
    staging = tmp_path / "data" / "run-staging" / "rtok-99"
    monkeypatch.setenv("TALYX_RUN_STAGING_DIR", str(staging))

    bars_path = tmp_path / "bars.parquet"
    info_path = tmp_path / "info.json"
    pd.DataFrame({"label": [1704153600000], "column": ["US:AAPL"], "close": [100.0], "mp": [1.0], "mv": [1.0]}).to_parquet(bars_path)
    info_path.write_text(json.dumps({"timeframe": "1d", "annualization": 252, "instruments": [{"column": "US:AAPL", "instrumentId": "i1", "displaySymbol": "AAPL"}]}), encoding="utf-8")

    staged_seen: list[Path] = []
    poll_count = {"n": 0}
    calls = []

    def fake_call(name, payload, timeout=None):
        calls.append((name, payload))
        if name == "quant.start_run":
            sig_path = Path(payload["tempSignal"]["path"])
            staged_seen.append(sig_path)
            assert sig_path.is_file()
            assert sig_path.resolve().is_relative_to(staging.resolve())
            assert not sig_path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
            df = pd.read_parquet(sig_path)
            assert set(["date", "symbol", "value"]).issubset(df.columns)
            return {"taskId": "task-bt-1"}
        if name == "platform.tasks.get":
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return {"state": "running", "progress": {"runId": "run-bt-1", "number": 7, "stage": "running", "progress": 0.5}}
            return {"state": "completed", "progress": {"runId": "run-bt-1", "number": 7}, "result": {"runId": "run-bt-1", "number": 7}}
        if name == "quant.read_run" and payload.get("part") == "summary":
            return {"runId": "run-bt-1", "objectId": "str_1", "objectKind": "strategy", "number": 7, "state": "completed", "metrics": {"sharpe": 1.25}}
        if name == "quant.read_run" and payload.get("part") == "materials":
            return {"runId": "run-bt-1", "part": "materials", "data": {"runId": "run-bt-1", "barsPath": str(bars_path), "infoPath": str(info_path), "files": []}}
        if name == "quant.read_run_table":
            return {"columns": [{"name": "symbol"}, {"name": "pnl"}], "rows": [["AAPL", 120.5]]}
        raise AssertionError(f"Unexpected call {name}")

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)

    signal_wide = pd.DataFrame(
        {"US:AAPL": [0.8, 0.9]},
        index=pd.DatetimeIndex(["2024-01-02", "2024-01-03"], tz="UTC", name="date"),
    )
    handle = q.backtest("str_1", {"fast": 5}, temp_signal=signal_wide, timing_rule="closeAt", poll_interval=0)
    assert handle.run_id == "run-bt-1"
    assert handle.number == 7
    assert handle.metrics["sharpe"] == 1.25
    assert handle.data.close["AAPL"].iloc[0] == 100.0
    trades = handle.table("trades")
    assert trades["pnl"].tolist() == [120.5]
    # Rich mimebundle works with zero global state.
    bundle = handle._repr_mimebundle_()
    assert "application/vnd.talyx.runsummary+json" in bundle

    # Staging file MUST be cleaned up after completion!
    assert len(staged_seen) == 1
    assert not staged_seen[0].exists()


def test_q_backtest_keyboard_interrupt_cancels_task_and_cleans_staging(tmp_path, monkeypatch):
    staging = tmp_path / "data" / "run-staging" / "rtok-100"
    monkeypatch.setenv("TALYX_RUN_STAGING_DIR", str(staging))

    calls = []
    staged_path_holder: list[Path] = []

    def fake_call(name, payload, timeout=None):
        calls.append((name, payload))
        if name == "quant.start_run":
            staged_path_holder.append(Path(payload["tempSignal"]["path"]))
            return {"taskId": "task-bt-cancel"}
        if name == "platform.tasks.get":
            raise KeyboardInterrupt
        return {}

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)
    sig_df = pd.DataFrame({"date": ["2024-01-02"], "symbol": ["US:AAPL"], "value": [1.0]})

    with pytest.raises(KeyboardInterrupt):
        q.backtest("str_1", temp_signal=sig_df, poll_interval=0)

    assert [c[0] for c in calls] == ["quant.start_run", "platform.tasks.get", "platform.tasks.cancel"]
    assert calls[-1][1] == {"taskId": "task-bt-cancel"}
    assert staged_path_holder and not staged_path_holder[0].exists()


def test_q_backtest_refuses_missing_staging_dir_without_using_system_temp(monkeypatch):
    monkeypatch.delenv("TALYX_RUN_STAGING_DIR", raising=False)
    sig_df = pd.DataFrame({"date": ["2024-01-02"], "symbol": ["US:AAPL"], "value": [1.0]})
    with pytest.raises(RuntimeError, match="TALYX_RUN_STAGING_DIR"):
        q.backtest("str_1", temp_signal=sig_df, poll_interval=0)


# ── 4. q.library.read & q.library.publish: staging Parquet, cleanup, availableAt enforcement

def test_q_library_publish_enforces_available_at_and_strategy_returns_metadata(tmp_path, monkeypatch):
    staging = tmp_path / "data" / "run-staging" / "rtok-pub"
    monkeypatch.setenv("TALYX_RUN_STAGING_DIR", str(staging))

    sig_df = pd.DataFrame({"date": ["2024-06-14"], "symbol": ["US:AAPL"], "value": [0.75]})
    # Must refuse missing availableAt AND missing timing_rule BEFORE writing any staging file.
    with pytest.raises(ValueError, match="availableAt"):
        q.library.publish(sig_df, name="my_sig")
    assert not staging.exists()

    # strategy_returns requires currency, calendar_id, net_of_cost
    ret_series = pd.Series([0.01, -0.005], index=pd.DatetimeIndex(["2024-06-13", "2024-06-14"], name="date"))
    with pytest.raises(ValueError, match="currency"):
        q.library.publish(ret_series, name="my_ret", kind="strategy_returns", timing_rule="closeAt")
    with pytest.raises(ValueError, match="calendar_id"):
        q.library.publish(ret_series, name="my_ret", kind="strategy_returns", currency="USD", timing_rule="closeAt")
    with pytest.raises(ValueError, match="net_of_cost"):
        q.library.publish(ret_series, name="my_ret", kind="strategy_returns", currency="USD", calendar_id="XNYS", timing_rule="closeAt")


def test_q_library_publish_stages_parquet_polls_task_and_cleans_on_error(tmp_path, monkeypatch):
    staging = tmp_path / "data" / "run-staging" / "rtok-pub2"
    monkeypatch.setenv("TALYX_RUN_STAGING_DIR", str(staging))

    seen_paths: list[Path] = []
    calls = []

    def fake_call(name, payload, timeout=None):
        calls.append((name, payload))
        if name == "quant.publish_snapshot":
            p = Path(payload["filePath"])
            seen_paths.append(p)
            assert p.is_file() and p.suffix == ".parquet"
            assert p.resolve().is_relative_to(staging.resolve())
            assert payload["source"] == "from_import"
            return {"taskId": "task-pub-1"}
        if name == "platform.tasks.get":
            return {"state": "completed", "result": {"itemId": "si_1", "versionId": "sv_1", "version": 1}}
        raise AssertionError(name)

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)
    sig_df = pd.DataFrame({
        "date": ["2024-06-14"],
        "symbol": ["US:AAPL"],
        "value": [1.23],
        "availableAt": ["2024-06-14T20:00:00Z"],
    })
    res = q.library.publish(sig_df, name="alpha_1", poll_interval=0)
    assert res["versionId"] == "sv_1"
    assert not seen_paths[0].exists()

    # Error during task polling STILL cleans staging file!
    def failing_call(name, payload, timeout=None):
        if name == "quant.publish_snapshot":
            seen_paths.append(Path(payload["filePath"]))
            return {"taskId": "task-pub-fail"}
        return {"state": "failed", "error": {"message": "Import failed"}}

    monkeypatch.setattr(nb_api, "_channel", lambda: failing_call)
    with pytest.raises(RuntimeError, match="Import failed"):
        q.library.publish(sig_df, name="alpha_2", poll_interval=0)
    assert not seen_paths[1].exists()


def test_q_library_publish_staging_integrates_with_snapshot_importer_boundary(tmp_path):
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True)
    run_id = "rtok_live_1"
    staging_dir = data_dir / "run-staging" / run_id
    staging_dir.mkdir(parents=True)
    staged_file = staging_dir / "publish-test.parquet"
    pd.DataFrame({
        "date": ["2024-06-14"],
        "value": [0.015],
        "availableAt": ["2024-06-14T20:00:00Z"],
    }).to_parquet(staged_file, index=False)

    fake_call = SimpleNamespace(caller=SimpleNamespace(run={"id": run_id}))
    resolved, is_staging = resolve_import_path(
        str(staged_file),
        workspace_root=ws_dir,
        data_dir=data_dir,
        run_staging_root=run_staging_dir(data_dir, fake_call),
        allow_outside_workspace=False,
    )
    assert resolved == staged_file.resolve()
    assert is_staging is True

    # Different run_id cannot access another run's private staging file!
    other_call = SimpleNamespace(caller=SimpleNamespace(run={"id": "rtok_other"}))
    with pytest.raises(ContractError) as err:
        resolve_import_path(
            str(staged_file),
            workspace_root=ws_dir,
            data_dir=data_dir,
            run_staging_root=run_staging_dir(data_dir, other_call),
            allow_outside_workspace=False,
        )
    assert err.value.code == "permission_denied"

    # Full SnapshotImporter publish consumes and deletes staging file immediately.
    fake_ctx = SimpleNamespace(
        platform=SimpleNamespace(workspace_folder=AsyncMock(return_value=str(ws_dir))),
        call=AsyncMock(return_value={
            "calendarId": "XNYS",
            "timezone": "America/New_York",
            "dayStart": "00:00",
            "evidence": "verified",
            "sessions": [
                {"date": "2024-06-14", "open": "2024-06-14T13:30:00Z", "close": "2024-06-14T20:00:00Z"},
            ],
            "nextCursor": None,
        }),
        hand_over=AsyncMock(),
        publish=lambda *args: None,
    )
    from modules.quant.backend.library import Library
    from modules.quant.backend.work_records import WorkRecords

    records = WorkRecords(data_dir)
    library = Library(fake_ctx, records)
    try:
        receipt = asyncio.run(
            library.publish_from_import(
                {
                    "filePath": str(staged_file),
                    "kind": "strategy_returns",
                    "columns": {"date": "date", "value": "value", "availableAt": "availableAt"},
                    "currency": "USD",
                    "calendarId": "XNYS",
                    "netOfCost": True,
                    "name": "staged_strat",
                },
                workspace_id="ws-1",
                call=fake_call,
            )
        )
        assert receipt["name"] == "staged_strat" and receipt["version"] == 1
        assert records.db.execute("SELECT count(*) FROM quant_trigger_facts WHERE event_id LIKE 'snapshot:%'").fetchone()[0] == 1
        assert not staged_file.exists()
    finally:
        library.close()
        records.close()


def test_q_library_read_validates_dates_and_returns_library_values_frame(tmp_path, monkeypatch):
    pq_path = tmp_path / "vals.parquet"
    pd.DataFrame({
        "date": ["2024-06-14"],
        "instrument": ["US:AAPL"],
        "symbol": ["AAPL"],
        "field": ["value"],
        "value": [2.5],
        "availableAt": ["2024-06-14T20:00:00Z"],
    }).to_parquet(pq_path, index=False)

    seen = []

    def fake_call(name, payload, timeout=None):
        seen.append((name, payload))
        return {
            "file": {"path": str(pq_path)},
            "meta": {"itemId": "si_1", "versionId": "sv_1", "version": 3, "kind": "signal"},
        }

    monkeypatch.setattr(nb_api, "_channel", lambda: fake_call)
    df = q.library.read("mom_20d", version=3, start="2024-06-01", as_of="2024-06-14T20:00:00Z")
    assert isinstance(df, pd.DataFrame)
    assert df.meta["versionId"] == "sv_1" and df.meta["version"] == 3
    assert df["availableAt"].iloc[0] == pd.Timestamp("2024-06-14T20:00:00Z")
    assert "application/vnd.talyx.runsummary+json" in df._repr_mimebundle_()

    for bad in ("not-a-date", True, 1704067200000, "2024-06-14 08:00"):
        with pytest.raises((TypeError, ValueError)):
            q.library.read("mom_20d", start=bad)


# ── 5. notebook_extract + NotebookAdapter + ObjectStore.update survival test ──

def test_extracted_object_has_valid_library_inputs_and_survives_update_object(tmp_path):
    records = WorkRecords(tmp_path)
    ctx = SimpleNamespace(publish=lambda *a, **k: None, workspace=lambda: "ws-1")
    lib = Library(ctx, records, tmp_path)
    registry = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, registry, lib)
    try:
        # Publish a real snapshot version.
        val_df = pd.DataFrame({
            "date": ["2024-06-14"],
            "instrument": ["US:AAPL"],
            "symbol": ["AAPL"],
            "field": ["value"],
            "value": [1.0],
            "availableAt": ["2024-06-14T20:00:00Z"],
        })
        pub = lib.publish_from_frame(kind="signal", values=val_df, source_kind="run", workspace_id="ws-1", name="Mom20")
        vid = pub["versionId"]

        # Create a notebook containing cells referencing q.library.read and q.data.
        nb = store.create({"kind": "notebook", "name": "Research NB"}, workspace_id="ws-1")
        nb_adapter = registry.get("notebook")
        assert isinstance(nb_adapter, NotebookAdapter)
        nb_path = Path(nb["directory"]) / nb["entry"]
        doc = empty_notebook_doc([
            make_cell("code", "helper_scale = 2.0", cell_id="c1"),
            make_cell("code", 'mom = q.library.read("Mom20", version=1)\nbars = q.data(["US:AAPL"], "1d", "2024-01-02", "2024-06-14")', cell_id="c2"),
            make_cell("code", "score = mom['value'] * helper_scale", cell_id="c3"),
            make_cell("code", "def compute(data): return data.close * helper_scale", cell_id="signal"),
            make_cell("code", "def weights(returns, prev): return prev * helper_scale", cell_id="allocation"),
            make_cell("code", "class Strategy:\n    def on_bar(self, ctx, bar): print(helper_scale)", cell_id="strategy"),
        ])
        nb_path.write_text(json.dumps(doc), encoding="utf-8")

        # Validate extraction preview for all 3 formal research kinds.
        services = SimpleNamespace(library=lib)
        for target_kind in ("signal", "allocation", "strategy"):
            preview = asyncio.run(
                nb_adapter.validate_object(
                    "notebook_extract",
                    {"cells": ["c2", "c3"], "targetKind": target_kind},
                    nb,
                    services,
                )
            )
            assert preview["valid"] is False
            assert "helper_scale" in str(preview["conflicts"])
            assert preview["libraryInputs"] == {"mom": vid}
            assert any("helper_scale" in line for line in preview["notTaken"])
            assert "heldOutFrom" not in json.dumps(preview)

            # Extract & create formal object, then verify update_object succeeds cleanly!
            extracted = nb_adapter.extract_for_create(nb, target_kind=target_kind, cells=["c1", "c2", target_kind], library_store=lib.store)
            assert extracted["valid"]
            created = store.create(
                {
                    "kind": target_kind,
                    "name": f"Extracted {target_kind}",
                    **({"mode": extracted["mode"]} if extracted["mode"] else {}),
                    "code": extracted["code"],
                    "data": extracted["data"],
                    "libraryInputs": extracted["libraryInputs"],
                },
                workspace_id="ws-1",
            )
            refs = lib.store.owner_refs(created["id"])
            assert [r["versionId"] for r in refs] == [vid]

            # Subsequent update_object MUST succeed (old list-of-dicts bug used to crash here!).
            updated = store.update(created["id"], {"expectedVersion": 1, "name": f"Updated {target_kind}"})
            assert updated["version"] == 2
            assert updated["settings"]["libraryInputs"] == {"mom": vid}
    finally:
        lib.close()
        records.close()


def test_notebook_extract_http_route_end_to_end(tmp_path):
    records = WorkRecords(tmp_path)
    ctx = SimpleNamespace(publish=lambda *a, **k: None, workspace=lambda: "ws-1", handlers={})
    lib = Library(ctx, records, tmp_path)
    registry = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, registry, lib)
    try:
        nb = store.create({"kind": "notebook", "name": "Route NB"}, workspace_id="ws-1")
        nb_path = Path(nb["directory"]) / nb["entry"]
        doc = empty_notebook_doc([
            make_cell("code", "base = 10\nbars = q.data(['US:SPY'], '1d', '2024-01-01')", cell_id="c1"),
            make_cell("code", "def compute(data): return data.close + base", cell_id="c2"),
        ])
        nb_path.write_text(json.dumps(doc), encoding="utf-8")

        async def create_handler(args, call):
            return store.create(args, workspace_id="ws-1")

        ctx.handlers["create_object"] = create_handler

        nb_svc = NotebookServices.__new__(NotebookServices)
        nb_svc.ctx = ctx
        nb_svc.store = store
        nb_svc.records = records

        router = APIRouter()
        mount_notebooks(router, nb_svc)
        app = FastAPI()
        app.include_router(router)

        adapter = registry.get("notebook")
        invalid = adapter.extract_for_create(nb, target_kind="signal", cells=["c2"])
        assert not invalid["valid"] and any("base" in line for line in invalid["notTaken"])
        selected = ["c1", "c2"]
        preview = adapter.extract_for_create(nb, target_kind="signal", cells=selected)
        assert preview["valid"] and preview["data"]["symbols"] == ["US:SPY"]
        baseline = {k: preview[k] for k in ("expectedVersion", "expectedProjectDigest", "previewDigest")}
        resp = TestClient(app).post(f"/notebooks/{nb['id']}/extract", json={
            "targetKind": "signal", "cells": selected, "name": "From Route", **baseline,
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "signal" and body["mode"] == "code"
        assert not body["notTaken"]
    finally:
        lib.close()
        records.close()


# ── 6. Single Py3.13 kernel & ipywidgets removal + run_cell / kernel_info ────

def test_kernel_ignores_ipywidgets_comms_and_preserves_rich_outputs():
    session = KernelSession(SimpleNamespace(), "ws-1", {"id": "nb-1", "name": "NB", "directory": "."})
    assert not hasattr(session, "comms")
    assert not hasattr(session, "comm_to_kernel")

    panel = session.attach("p1")
    panel.queue.get_nowait()  # initial state
    session.cells["m1"] = {"cell": "c1", "outputs": [], "replied": False, "idle": False, "waiter": None, "status": None, "executionCount": None}

    # ipywidgets comm messages are silently ignored (never broadcast, never capture outputs).
    for kind in ("comm_open", "comm_msg", "comm_close"):
        session.heard({"msg_type": kind, "parent_header": {"msg_id": "m1"}, "content": {"comm_id": "w1", "data": {}}})
    assert panel.queue.empty()

    # Plotly, matplotlib PNG, HTML table, Markdown, and plain stream outputs are all preserved.
    session.heard({"msg_type": "stream", "parent_header": {"msg_id": "m1"}, "content": {"name": "stdout", "text": "ok\n"}})
    session.heard({"msg_type": "display_data", "parent_header": {"msg_id": "m1"}, "content": {"data": {"application/vnd.plotly.v1+json": {"data": []}, "image/png": "abc", "text/html": "<table/>", "text/markdown": "# Hi"}, "metadata": {}}})
    assert len(session.cells["m1"]["outputs"]) == 2
    mimes = set(session.cells["m1"]["outputs"][1]["data"])
    assert {"application/vnd.plotly.v1+json", "image/png", "text/html", "text/markdown"} == mimes


def test_kernel_info_pagination_fileref_and_run_cell_cancel_integration(tmp_path):
    async def scenario():
        ws_closers = []
        handed_over = []

        async def hand_over(path, name, *, move=False):
            handed_over.append((Path(path), name, move))
            return {"path": str(path), "sha256": "abc", "bytes": Path(path).stat().st_size}

        ctx = SimpleNamespace(
            workspace=lambda: "ws-1",
            data_dir=tmp_path, handoff=tmp_path / "handoff",
            hand_over=hand_over,
            register_workspace_closer=ws_closers.append,
            call=AsyncMock(),
        )
        records = WorkRecords(tmp_path)
        common = SimpleNamespace(root=tmp_path / "common")
        common.root.mkdir()
        packages = SimpleNamespace(
            active_environment=lambda: {
                "mode": "host",
                "preparationId": None,
                "interpreterPath": sys.executable,
                "environmentPath": str(Path(sys.executable).parent.parent),
                "pythonVersion": "3.13.14",
                "packages": [],
            }
        )
        nb_dir = tmp_path / "nb1"
        nb_dir.mkdir()
        nb_obj = {"version": 1, "id": "nb1", "kind": "notebook", "name": "NB1", "directory": str(nb_dir), "entry": "notebook.ipynb", "workspaceId": "ws-1"}
        (nb_dir / "notebook.ipynb").write_text(
            json.dumps(empty_notebook_doc([make_cell("code", "x = 1", cell_id="c1")])),
            encoding="utf-8",
        )
        store = SimpleNamespace(get=lambda oid: nb_obj)

        svc = NotebookServices(ctx, records, store, common, packages)
        assert svc.close_workspace in ws_closers

        # Stopped kernel status
        stopped = await svc.kernel_info("nb1")
        assert stopped["state"] == "stopped" and stopped["pythonVersion"] == "3.13.14" and stopped["mode"] == "host"

        # Running session with large variable table -> triggers FileRef handoff under budget
        interrupted = {"flag": False}
        waiter = asyncio.get_running_loop().create_future()

        class FakeSession:
            state = "idle"
            memory = 12345
            started_at = 1000
            variables = [{"name": f"v{i}", "type": "int"} for i in range(40)]
            loaded = []
            event = object()

            def view(self):
                return {"state": self.state, "sessionId": "s1", "message": None, "busy": False, "running": [], "panels": 0, "environment": packages.active_environment()}

            epoch = "s1"
            execution = asyncio.Lock()
            stopping = restarting = False
            cells = {"e1": {"replied": False, "idle": False}}

            async def running_client(self):
                return self

            async def variable_table(self, name, offset, limit):
                return {
                    "shape": [300, 2],
                    "columns": [{"name": "a", "type": "text", "missing": 0}, {"name": "b", "type": "text", "missing": 0}],
                    "rows": [[f"row-{i}", "x" * 120] for i in range(300)][offset:offset+limit if limit else None],
                    "size": 50_000,
                }

            async def execute(self, cell_id, code, **kwargs):
                return "e1", waiter

            def broadcast(self, result):
                assert result["type"] == "reply"

            async def cancel_children(self):
                assert interrupted["flag"]

            def interrupt(self, epoch, execution_id):
                assert (epoch, execution_id) == ("s1", "e1")
                interrupted["flag"] = True
                waiter.set_result({"status": "error", "executionCount": 1, "outputs": [
                    {"output_type": "error", "ename": "KeyboardInterrupt", "evalue": "", "traceback": []},
                ]})

            def settle_managed(self, epoch, execution_id):
                if epoch == self.epoch and not self.cells and self.state == "busy":
                    self.state = "idle"

            async def stop(self):
                self.state = "stopped"

        fake_session = FakeSession()
        svc.kernels.sessions[("ws-1", "nb1")] = fake_session
        svc.kernels.ensure = lambda rec: fake_session

        # Paginated variable list
        info = await svc.kernel_info("nb1", args={"limit": 10})
        assert len(info["variables"]) == 10 and info["total"] == 40 and info["nextCursor"] == "10"

        # Huge variable table triggers FileRef handoff
        var_info = await svc.kernel_info("nb1", variable_name="big_df", args={"limit": 200})
        assert var_info["found"] is True and var_info["tableFile"] is not None
        assert len(var_info["rows"]) < 200

        # Bidirectional task cancellation: cancelling run_cell interrupts kernel
        links = TaskLinkRegistry()
        links.bind_notebook_cell("nb1", "task-cell-1")
        task = asyncio.create_task(svc.run_cell(nb_obj, "c1"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert interrupted["flag"] is True

        cancelled = await links.cancel_notebook_cells("nb1", "ws-1", ctx)
        assert cancelled == ["task-cell-1"]

        # Workspace teardown stops sessions
        await svc.close_workspace("ws-1")
        assert fake_session.state == "stopped"
        records.close()

    asyncio.run(scenario())


def test_kernel_startup_has_no_qlib_tempdir_or_broad_except():
    src = (QUANT_ROOT / "native" / "kernel_startup.py").read_text(encoding="utf-8")
    assert "qlib" not in src.lower()
    assert "mkdtemp" not in src
    assert "_Run.invocation" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if node.type is None:
                raise AssertionError(f"Bare except at line {node.lineno}")
            if isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"}:
                raise AssertionError(f"Broad except {node.type.id} at line {node.lineno}")


# ── 7. AI Documentation Manifest Sanity ──────────────────────────────────────

BANNED_DOC_TOKENS = (
    "nautilus",
    "q.qlib",
    "pyqlib",
    "alphalens",
    "quantlib",
    "pyscipopt",
    "heldoutfrom",
    "docs/mql5.md",
    "trial_allocation",
    "q.fit_network",
    "q.model(",
    "q.publish_model",
    "q.library_data_type",
    "set_notebook_kernel",
    "python 3.12",
    "start_sweep",
    "validate_factor_formula",
    "check_model",
    "save_notebook",
    "read_notebook_variables",
    "linearmodels",
)


def test_ai_docs_manifest_and_zero_banned_legacy_references():
    # mql5.md MUST be deleted.
    assert not (QUANT_ROOT / "docs" / "mql5.md").exists()

    manifest = json.loads((QUANT_ROOT / "talyx.module.json").read_text(encoding="utf-8"))
    assert manifest["ai"]["guide"] == "GUIDE.md"
    assert [d["topic"] for d in manifest["ai"]["docs"]] == ["strategy", "market-rules", "research", "migration"]

    guide_text = (QUANT_ROOT / "GUIDE.md").read_text(encoding="utf-8")
    strategy_text = (QUANT_ROOT / "docs" / "strategy.md").read_text(encoding="utf-8")
    market_rules_text = (QUANT_ROOT / "docs" / "market_rules.md").read_text(encoding="utf-8")
    research_text = (QUANT_ROOT / "docs" / "research.md").read_text(encoding="utf-8")
    migration_text = (QUANT_ROOT / "docs" / "migration_pine_mql5.md").read_text(encoding="utf-8")

    for doc_name, content in (
        ("GUIDE.md", guide_text),
        ("strategy.md", strategy_text),
        ("market_rules.md", market_rules_text),
        ("research.md", research_text),
        ("migration_pine_mql5.md", migration_text),
    ):
        lower = content.lower()
        for token in BANNED_DOC_TOKENS:
            assert token not in lower, f"Banned legacy token {token!r} found in {doc_name}"

    # All 26 public actions must appear in GUIDE.md.
    actions_26 = (
        "list_objects", "read_object", "create_object", "update_object", "delete_object", "validate_object",
        "start_run", "analyze_run", "list_runs", "read_run", "read_run_table", "manage_run",
        "read_library", "read_library_values", "preview_snapshot_import", "publish_snapshot", "manage_library",
        "write_cell", "run_cell", "control_notebook_kernel",
        "freeze_research_bars", "write_research_list", "manage_folders", "read_resources", "install_packages",
        "evaluate_formulas",
    )
    for action in actions_26:
        assert action in guide_text, f"Action {action!r} missing from GUIDE.md"
    assert "chart.write_chart" in guide_text
    guide_body = guide_text.split("---", 2)[2].strip()
    assert len(guide_body) <= 2500, f"GUIDE.md body too long ({len(guide_body)} > 2500)"

    # Strategy + market-rules docs must cover native protocol hooks, ctx.*, 4-phase clock, 7 market rules, 3 capital models.
    strategy_combined = strategy_text + "\n" + market_rules_text
    for required in (
        "on_start", "on_bars", "on_bar", "on_tick", "on_trade", "on_timer",
        "on_fill", "on_order_status", "on_order_rejected", "on_corporate_action",
        "ctx.broker", "ctx.portfolio", "ctx.history", "ctx.signals", "ctx.plot", "ctx.stat", "ctx.log",
        "Phase 1", "Phase 2", "Phase 3", "Phase 4", "cash", "margin_wallet", "stock_margin",
    ):
        assert required in strategy_combined, f"{required!r} missing from docs/strategy.md + docs/market_rules.md"

    # Research doc must cover Py3.13, 47 ops, Alpha158 157 cols, real $vwap, weights(...), and q.* notebook SDK.
    for required in (
        "Python 3.13", "Alpha158", "157", "$vwap",
        "weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None)",
        "q.data(", "q.run(", "q.backtest(", "q.library.read(", "q.library.publish(",
    ):
        assert required in research_text, f"{required!r} missing from docs/research.md"
    assert math.isfinite(1.0)


def test_create_object_from_notebook_extracts_all_three_kinds(tmp_path):
    from modules.quant.backend.adapters.allocation import AllocationAdapter
    from modules.quant.backend.adapters.signal import SignalAdapter
    from modules.quant.backend.adapters.strategy import StrategyAdapter
    from modules.quant.backend.domain_registry import AdapterRegistry
    from modules.quant.backend.library_store import LibraryStore
    from modules.quant.backend.object_store import ObjectStore
    from modules.quant.backend.work_records import WorkRecords

    records = WorkRecords(tmp_path / "data")
    lib_store = LibraryStore(tmp_path / "data" / "library")
    try:
        item, ver = lib_store.publish_version(
            kind="signal",
            name="nb_mom_sig",
            values=pd.DataFrame({
                "date": ["2024-06-14"],
                "instrument": ["US:AAPL"],
                "symbol": ["AAPL"],
                "field": ["value"],
                "value": [1.5],
                "availableAt": ["2024-06-14T20:00:00Z"],
            }),
            source_kind="import",
            meta={},
        )
        registry = AdapterRegistry()
        registry.register(SignalAdapter())
        registry.register(AllocationAdapter())
        registry.register(StrategyAdapter())
        registry.register(NotebookAdapter())

        fake_ctx = SimpleNamespace(publish=lambda *_a, **_kw: None, developer=AsyncMock(return_value=None))
        fake_lib = SimpleNamespace(store=lib_store)
        store = ObjectStore(fake_ctx, records, registry, library=fake_lib)

        nb = store.create({"kind": "notebook", "name": "Research NB"}, workspace_id="ws-1")
        nb_adapter = registry.get("notebook")
        async def edit(args):
            latest = store.get(nb["id"])
            read = await nb_adapter.read_cells(latest, {}, fake_ctx)
            return await nb_adapter.write_cell(latest, {
                "expectedVersion": read["version"], "expectedProjectDigest": read["projectDigest"], **args,
            }, store)

        cell0_id = asyncio.run(nb_adapter.read_cells(nb, {}, fake_ctx))["cells"][0]["cellId"]
        asyncio.run(edit({"op": "replace", "cellId": cell0_id, "source": "WINDOW = 20\n"}))
        cell1_id = asyncio.run(edit({"op": "add", "source": (
            "import talyx_quant as q\n"
            "data = q.data(['US:AAPL', 'US:MSFT'], '1d', '2023-01-01', '2024-06-14')\n"
            "sig = q.library.read('nb_mom_sig')\n"
        )}))["cellId"]
        entries = {
            "signal": "def compute(data):\n    score = data.close.pct_change(WINDOW)\n    return score",
            "allocation": "def weights(returns, prev): return prev * WINDOW",
            "strategy": "class Strategy:\n    def on_bar(self, ctx, bar): print(WINDOW)",
        }
        for target_kind, expected_mode in (("signal", "code"), ("allocation", "code"), ("strategy", None)):
            entry = asyncio.run(edit({"op": "add", "source": entries[target_kind]}))["cellId"]
            latest = store.get(nb["id"])
            partial = nb_adapter.extract_for_create(latest, target_kind=target_kind, cells=[cell1_id, entry], library_store=lib_store)
            assert not partial["valid"] and len(partial["notTaken"]) == 1 and "WINDOW" in partial["notTaken"][0]
            cells = [cell0_id, cell1_id, entry]
            extracted = nb_adapter.extract_for_create(latest, target_kind=target_kind, cells=cells, library_store=lib_store)
            assert extracted["valid"]
            baseline = {k: extracted[k] for k in ("expectedVersion", "expectedProjectDigest", "previewDigest")}
            created = store.create({
                "kind": target_kind, "name": f"Extracted {target_kind}",
                "fromNotebook": {"objectId": nb["id"], "cells": cells, **baseline},
            }, workspace_id="ws-1")
            assert created["kind"] == target_kind
            assert created["mode"] == expected_mode
            assert created["notTaken"] == []
            assert created["settings"]["libraryInputs"] == {"sig": ver["versionId"]}
            assert created["settings"]["data"]["timeframe"] == "1d"
            assert created["settings"]["data"]["start"] == "2023-01-01"
            assert created["settings"]["data"]["symbols"] == ["US:AAPL", "US:MSFT"]
            entry_file = Path(created["directory"]) / created["entry"]
            code_text = entry_file.read_text(encoding="utf-8")
            assert "WINDOW = 20" in code_text and "q.data(" not in code_text
            if target_kind == "signal":
                assert "score = data.close.pct_change(WINDOW)" in code_text
            # Verify subsequent update_object succeeds cleanly with extracted libraryInputs
            updated = store.update(created["id"], {"name": f"Renamed {target_kind}"})
            assert updated["name"] == f"Renamed {target_kind}"
            assert any(r["versionId"] == ver["versionId"] for r in updated["refs"])
    finally:
        lib_store.close()
        records.close()


def test_panel_and_cell_edits_share_baseline_and_keep_external_fields(tmp_path):
    records = WorkRecords(tmp_path)
    ctx = SimpleNamespace(publish=lambda *_: None, developer=AsyncMock(return_value=None),
                          register_workspace_closer=lambda *_: None)
    registry = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, registry)
    try:
        obj = store.create({"kind": "notebook"}, workspace_id="ws")
        path = Path(obj["directory"]) / obj["entry"]
        original = empty_notebook_doc([make_cell("markdown", "text", cell_id="m")])
        original["vendor"] = {"property": "value"}
        original["metadata"]["kernelspec"]["vendor"] = "keep"
        original["cells"][0].update(attachments={"img": {"image/png": "AA=="}}, extra_field=23, metadata={"v": 1})
        path.write_text(json.dumps(original), encoding="utf-8")
        app, router = FastAPI(), APIRouter()
        mount_notebooks(router, NotebookServices(ctx, records, store, None, None))
        app.include_router(router)
        uri = f"/notebooks/{obj['id']}"
        adapter = registry.get("notebook")
        with TestClient(app) as client:
            first = client.get(uri).json()
            baseline = {"expectedVersion": first["version"], "expectedProjectDigest": first["projectDigest"]}
            saved = asyncio.run(adapter.write_cell(store.get(obj["id"]), {
                "op": "add", "cellId": "new", "source": "alpha=223", **baseline,
            }, store))
            assert saved["version"] == 2
            actual = path.read_bytes()
            first["notebook"]["cells"][0]["source"] = "alpha=11"
            with pytest.raises(ContractError, match="edited"):
                client.put(uri, json={"notebook": first["notebook"], **baseline})
            assert path.read_bytes() == actual and store.get(obj["id"])["version"] == 2
            second = client.get(uri).json()
            current = {"expectedVersion": second["version"], "expectedProjectDigest": second["projectDigest"]}
            with pytest.raises(ContractError, match="unique"):
                asyncio.run(adapter.write_cell(store.get(obj["id"]), {"op": "add", "cellId": "new", **current}, store))
            assert path.read_bytes() == actual
            doc = second["notebook"]
            doc["cells"][0]["source"] = "edited"
            response = client.put(uri, json={"notebook": doc, **current}).json()
            assert response["version"] == 3 and response["projectDigest"] != second["projectDigest"]
            reread = json.loads(path.read_bytes())
            assert reread["metadata"] == original["metadata"] and reread["vendor"] == original["vendor"]
            assert reread["cells"][0] == {**original["cells"][0], "source": ["edited"]}
            assert reread["cells"][1]["source"] == ["alpha=223"]
            reread["cells"][1]["id"] = "m"
            path.write_text(json.dumps(reread), encoding="utf-8")
            damaged = path.read_bytes()
            with pytest.raises(ContractError, match="unique"):
                client.get(uri)
            assert path.read_bytes() == damaged
    finally:
        records.close()


def test_extraction_rechecks_the_source_and_excludes_exploratory_calls(tmp_path):
    records = WorkRecords(tmp_path)
    registry = register_default_adapters(AdapterRegistry())
    store = ObjectStore(SimpleNamespace(publish=lambda *_: None), records, registry)
    try:
        nb = store.create({"kind": "notebook"}, workspace_id="ws")
        path = Path(nb["directory"]) / nb["entry"]
        cells = [
            make_cell("code", "bars = q.data(['US:SPY'], '1d', '2025-01-01', '2025-02-28', adjustment='raw', extras=['industry'])", cell_id="data"),
            make_cell("code", "def scale(x): return x * 2", cell_id="helper"),
            make_cell("code", "bars.close.plot()", cell_id="plot"),
            make_cell("code", "def compute(data): return scale(bars.close)", cell_id="entry"),
        ]
        path.write_text(json.dumps(empty_notebook_doc(cells)), encoding="utf-8")
        adapter = registry.get("notebook")
        chosen = [cell["id"] for cell in cells]
        result = adapter.extract_for_create(nb, target_kind="signal", cells=chosen)
        assert result["valid"] and result["data"]["extras"] == ["industry"] and result["data"]["adjustment"] == "raw"
        assert "q.data" not in result["code"] and ".plot(" not in result["code"]
        namespace = {}
        exec(result["code"], namespace)
        assert namespace["compute"](SimpleNamespace(close=4)) == 8
        assert not adapter.extract_for_create(nb, target_kind="signal", cells=["data", "entry"])["valid"]
        assert not adapter.extract_for_create(nb, target_kind="allocation", cells=chosen)["valid"]
        assert not adapter.extract_for_create(nb, target_kind="signal", cells=[*chosen, "absent"])["valid"]
        source = {key: result[key] for key in ("expectedVersion", "expectedProjectDigest", "previewDigest")}
        path.write_text(path.read_text(encoding="utf-8").replace("x * 2", "x * 3"), encoding="utf-8")
        with pytest.raises(ContractError) as err:
            store.create({"kind": "signal", "fromNotebook": {"objectId": nb["id"], "cells": chosen, **source}}, workspace_id="ws")
        assert err.value.code == "conflict" and len(store.list(workspace_id="ws")) == 1
    finally:
        records.close()


def test_dirty_developer_notebook_and_requirements_are_not_overwritten(tmp_path):
    from tests.unit.test_quant_edit_protection import research

    async def scenario():
        with research(tmp_path, True) as app:
            nb = app.store.create({"kind": "notebook"}, workspace_id="A")
            doc = await app.ctx.handlers["read_object"]({"objectId": nb["id"], "part": "notebook"}, None)
            args = {"objectId": nb["id"], "op": "add", "source": "new", "expectedVersion": doc["version"],
                    "expectedProjectDigest": doc["projectDigest"]}
            docs = app.ctx.documents
            path = Path(nb["directory"]) / nb["entry"]
            opened = await docs.open({"source": {"kind": "file", "uri": path.as_uri()}})
            record = docs.record(opened["documentId"])
            docs.set_content(record, "dirty notebook draft", "user")
            original, edited = path.read_bytes(), docs.snapshot(record)
            with pytest.raises(ContractError) as conflict:
                await app.ctx.handlers["write_cell"](args, None)
            assert conflict.value.code == "conflict"
            assert path.read_bytes() == original and docs.snapshot(record) == edited
            assert app.store.get(nb["id"])["version"] == 1
            requirements = app.packages.requirements_path
            requirements.write_text("package_a", encoding="utf-8")
            opened = await docs.open({"source": {"kind": "file", "uri": requirements.as_uri()}})
            record = docs.record(opened["documentId"])
            docs.set_content(record, "package_b", "user")
            edited = docs.snapshot(record)
            with pytest.raises(ContractError) as conflict:
                await app.packages.write_requirements(["package_c"], replace=False)
            assert conflict.value.code == "conflict"
            assert requirements.read_text(encoding="utf-8") == "package_a" and docs.snapshot(record) == edited

    asyncio.run(scenario())


@pytest.mark.slow
def test_language_materials_follow_the_installed_overlay_and_return_to_host(tmp_path):
    from talyx_sdk.uv import Environments

    from modules.quant.backend.development_support import SourceLanguage
    from tests.unit.test_quant_edit_protection import research
    from tests.unit.test_quant_execution import _wheel

    async def scenario():
        with research(tmp_path) as app:
            app.ctx.environments = Environments(tmp_path / "environments")
            nb = app.store.create({"kind": "notebook"}, workspace_id="A")
            language = SourceLanguage(app.ctx, app.records, app.store, app.common, app.packages)
            request = {"capability": "language", "project": {"projectId": "demo", "rootPath": nb["directory"]}}
            base = await language.invoke(request, None)
            installed = await app.packages.install(mode="replace_requirements", requirements=[_wheel(tmp_path)])
            resolved = await language.invoke(request, None)
            assert installed["installing"] is False
            assert resolved["environment"]["python"]["interpreterPath"] == installed["interpreterPath"]
            assert resolved["environment"] != base["environment"]
            paths = [item["path"] for item in resolved["languageMaterials"] if item["kind"] == "python-path"]
            assert nb["directory"] in paths and str(app.common.root) in paths
            await app.packages.install(mode="replace_requirements", requirements=[])
            assert await language.invoke(request, None) == base

    asyncio.run(scenario())


def test_run_handle_preserves_the_selected_cell_for_materials_tables_and_parts(tmp_path, monkeypatch):
    path = tmp_path / "materials.json"
    path.write_text(json.dumps({"runId": "sw", "files": []}), encoding="utf-8")

    def channel(name, args, timeout=None):
        assert args["runId"] == "sw" and args["cell"] == 0
        if name == "quant.read_run_table":
            return {"columns": ["value"], "rows": [[4]]}
        if args["part"] == "materials":
            return {"data": {"file": {"path": str(path)}}}
        return {"runId": "sw", "part": args["part"], "cell": 0}

    monkeypatch.setattr(nb_api, "_channel", lambda: channel)
    run = q.run("sw", cell=0)
    assert run.materials["runId"] == "sw"
    assert run["daily"]["value"].tolist() == [4]
    assert run.part("report")["cell"] == 0


def test_review_auto_run_requires_the_original_cell_and_source(tmp_path):
    records = WorkRecords(tmp_path)
    ctx = SimpleNamespace(publish=lambda *_: None, register_workspace_closer=lambda *_: None)
    store = ObjectStore(ctx, records, register_default_adapters(AdapterRegistry()))
    try:
        obj = store.create({"kind": "notebook", "fromRun": {"runId": "run-review", "cell": 3}}, workspace_id="ws")
        app, router = FastAPI(), APIRouter()
        mount_notebooks(router, NotebookServices(ctx, records, store, None, None))
        app.include_router(router)
        uri = f"/notebooks/{obj['id']}"
        with TestClient(app) as client:
            doc = client.get(uri).json()
            assert doc["autoRunCellId"] == obj["settings"]["reviewCellId"]
            path = Path(obj["directory"]) / obj["entry"]
            raw = json.loads(path.read_bytes())
            raw["cells"].insert(0, make_cell("code", "print('user')"))
            path.write_text(json.dumps(raw), encoding="utf-8")
            assert client.get(uri).json()["autoRunCellId"] == obj["settings"]["reviewCellId"]
            raw["cells"][1]["source"] = "print('changed')"
            path.write_text(json.dumps(raw), encoding="utf-8")
            assert client.get(uri).json()["autoRunCellId"] is None
    finally:
        records.close()


def test_run_cell_double_cancel_and_early_error_return_kernel_to_idle(tmp_path):
    async def scenario():
        ctx = SimpleNamespace(
            workspace=lambda: "ws-1",
            data_dir=tmp_path,
            register_workspace_closer=lambda *_: None,
            developer=AsyncMock(return_value=None),
        )
        records = WorkRecords(tmp_path)
        common = SimpleNamespace(root=tmp_path / "common")
        common.root.mkdir()
        nb_dir = tmp_path / "nb_busy"
        nb_dir.mkdir()
        nb_obj = {
            "version": 1, "id": "nb_busy", "kind": "notebook", "name": "BusyNB",
            "directory": str(nb_dir), "entry": "notebook.ipynb", "workspaceId": "ws-1",
        }
        (nb_dir / "notebook.ipynb").write_text(
            json.dumps(empty_notebook_doc([make_cell("code", "x = 1", cell_id="c1")])),
            encoding="utf-8",
        )
        store = SimpleNamespace(get=lambda oid: nb_obj, records=records, ctx=ctx)
        svc = NotebookServices(ctx, records, store, common, None)
        svc.task_links = TaskLinkRegistry()

        msg_counter = 0

        class StubClient:
            def execute(self, code, **kwargs):
                nonlocal msg_counter
                msg_counter += 1
                return f"msg-{msg_counter}"

        class StubEvent:
            def __init__(self):
                self.set_calls = 0

            def set(self):
                self.set_calls += 1

        def make_session():
            sess = KernelSession(svc.kernels, "ws-1", nb_obj)
            sess.epoch = "ep-1"
            sess.state = "idle"
            sess.client = StubClient()
            sess.event = StubEvent()
            sess.ready.set()
            sess.ask_variables = lambda: None
            svc.kernels.sessions[("ws-1", "nb_busy")] = sess
            return sess

        try:
            # 1. Double CancelledError while cell is still running in kernel -> finish() later releases busy -> idle.
            sess = make_session()
            task = asyncio.create_task(svc.run_cell(nb_obj, "c1"))
            await asyncio.sleep(0)
            assert sess.state == "busy" and list(sess.cells) == ["msg-1"]
            task.cancel()
            await asyncio.sleep(0)
            assert sess.cells["msg-1"]["interruptRequested"] is True
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert sess.state == "busy" and sess.cells["msg-1"]["managed"] is False
            sess.finish("msg-1", "error", 1)
            assert sess.state == "idle" and not sess.cells

            # 2. Double CancelledError AFTER finish() already removed msg from session.cells -> immediately idle.
            sess2 = make_session()
            orig_complete = svc._complete
            entered_complete = asyncio.Event()
            block_complete = asyncio.Event()

            async def slow_complete(*args, **kwargs):
                entered_complete.set()
                await block_complete.wait()
                return await orig_complete(*args, **kwargs)

            svc._complete = slow_complete
            task2 = asyncio.create_task(svc.run_cell(nb_obj, "c1"))
            await asyncio.sleep(0)
            mid2 = next(iter(sess2.cells))
            sess2.finish(mid2, "ok", 1)
            await entered_complete.wait()
            assert sess2.state == "busy" and not sess2.cells
            task2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task2
            assert sess2.state == "idle"
            svc._complete = orig_complete

            # 3. Early error right after execute (before _complete) returns kernel to idle once cell finishes.
            sess3 = make_session()

            def boom(progress):
                if progress.get("stage") == "running":
                    raise RuntimeError("progress sink failed")

            bad_call = SimpleNamespace(task_id="t-early", progress=boom)
            with pytest.raises(RuntimeError, match="progress sink failed"):
                await svc.run_cell(nb_obj, "c1", call=bad_call)
            mid3 = next(iter(sess3.cells))
            assert sess3.cells[mid3]["managed"] is False
            sess3.finish(mid3, "ok", 1)
            assert sess3.state == "idle"

            # 4. Another unmanaged cell still active keeps session busy until it finishes.
            sess4 = make_session()
            other_id = await sess4.execute("c_other", "y = 2")
            with pytest.raises(RuntimeError, match="progress sink failed"):
                await svc.run_cell(nb_obj, "c1", call=bad_call)
            managed_id = next(mid for mid in sess4.cells if mid != other_id)
            sess4.finish(managed_id, "ok", 1)
            assert sess4.state == "busy"
            sess4.finish(other_id, "ok", 2)
            assert sess4.state == "idle"
        finally:
            records.close()

    asyncio.run(scenario())


def test_notebook_extract_blocks_nested_q_allocate_and_q_library_list():
    from modules.quant.backend import notebook_extract

    base = [make_cell("code", "bars = q.data(['US:SPY'], '1d', '2024-01-01')", cell_id="d")]
    for forbidden in ("q.allocate(returns)", "q.library.list()", "q.library.publish(df, name='x')"):
        cells = [
            *base,
            make_cell("code", f"def compute(data):\n    _ = {forbidden}\n    return data.close", cell_id="e"),
        ]
        order = [{"id": c["id"], "type": c["cell_type"], "source": c["source"]} for c in cells]
        result = notebook_extract.preview(["d", "e"], order, "signal")
        assert not result["valid"], forbidden
        assert any("move the notebook call out of the formal code" in msg for msg in result["conflicts"]), forbidden


@pytest.mark.slow
def test_real_kernel_wait_expired_808_targeted_interrupt_and_edit_refusal(tmp_path):
    from talyx_sdk.process import _TASK_ACTIVITY, Activity

    from modules.quant.backend import notebook_file
    from modules.quant.backend.runtime import Processes
    from tests.unit.test_quant_edit_protection import research

    run_counter = 0

    class _FakeSdk:
        async def run_token(self, *_args, **_kwargs):
            nonlocal run_counter
            run_counter += 1
            return {"runId": f"run_nb_{run_counter}", "token": f"tok_{run_counter}", "url": "http://127.0.0.1:0"}

        async def call(self, name: str, args: dict):
            return {}

    async def scenario():
        with research(tmp_path) as app:
            app.ctx.sdk = _FakeSdk()
            app.ctx.socket_path = None
            app.ctx.start = lambda coro: asyncio.create_task(coro)
            app.ctx.register_workspace_closer = lambda _fn: None
            app.ctx.handoff = app.ctx.data_dir / "handoff"
            app.ctx.processes = Processes(app.ctx)
            app.notebooks = NotebookServices(app.ctx, app.records, app.store, app.common, app.packages)
            app.notebooks.runs = app.run_store
            app.notebooks.task_links = app.task_links
            proc_stub = SimpleNamespace(next_id=lambda: "act_nb", activities={}, send=lambda *_a, **_kw: None)
            activity = Activity(proc_stub, "A", "test_real_kernel", "test")
            tok = _TASK_ACTIVITY.set(activity)
            try:
                nb = app.store.create({"kind": "notebook", "name": "RealKernel"}, workspace_id="A")
                nb_path = Path(nb["directory"]) / nb["entry"]
                doc = empty_notebook_doc([
                    make_cell(
                        "code",
                        "import time\nruns = globals().get('runs', 0) + 1\ntime.sleep(2.2)\nval = 808\n(runs, val)",
                        cell_id="c1",
                    ),
                    make_cell("code", "import time\ntime.sleep(60)\nnever = 1", cell_id="c2"),
                    make_cell("code", "import time\ntime.sleep(0.8)\n'stale_output'", cell_id="c_edit"),
                    make_cell("code", "after_int = 42\nafter_int", cell_id="c3"),
                ])
                nb_path.write_text(json.dumps(doc), encoding="utf-8")

                # 1. run_cell(timeoutSeconds=1) -> waitExpired emitted, executes once, assigns 808.
                events: list[dict] = []
                call = SimpleNamespace(task_id="task-808", progress=events.append)
                ans = await asyncio.wait_for(
                    app.notebooks.run_cell(app.store.get(nb["id"]), "c1", timeout_seconds=1, call=call),
                    timeout=20,
                )
                assert ans["status"] == "ok" and ans["saved"] is True
                assert any(ev.get("waitExpired") is True for ev in events)
                assert any("(1, 808)" in str(o.get("text", "")) for o in ans["outputs"])
                assert app.notebooks.kernels.status(nb["id"])["state"] == "idle"

                # 2. Targeted interrupt + edit-during-execution refusal.
                run_events: list[dict] = []
                started_exec = asyncio.Event()

                def track(ev):
                    run_events.append(ev)
                    if ev.get("stage") == "running" and ev.get("executionId"):
                        started_exec.set()

                call2 = SimpleNamespace(task_id="task-long", progress=track)
                long_task = asyncio.create_task(app.notebooks.run_cell(app.store.get(nb["id"]), "c2", call=call2))
                await asyncio.wait_for(started_exec.wait(), timeout=30)
                running_ev = next(ev for ev in run_events if ev.get("executionId"))
                session_id = running_ev["sessionId"]
                exec_id = running_ev["executionId"]
                session = app.notebooks.kernels.session(nb["id"])
                for _ in range(100):
                    if exec_id in session.cells and session.cells[exec_id]["started"]:
                        break
                    await asyncio.sleep(0.05)

                # Edit cell while executing -> notebook version advances, stale output must not overwrite edited source.
                nb_now = app.store.get(nb["id"])
                _, base_now = notebook_file.read(nb_now)
                nb_adapter = app.registry.get("notebook")
                edited = await nb_adapter.write_cell(
                    nb_now,
                    {
                        "op": "replace",
                        "cellId": "c2",
                        "source": "edited_while_running = True",
                        "expectedVersion": base_now["version"],
                        "expectedProjectDigest": base_now["projectDigest"],
                    },
                    app.store,
                )
                assert edited["version"] == base_now["version"] + 1

                # Wrong executionId is refused cleanly.
                with pytest.raises(ContractError) as bad_int:
                    await app.notebooks.control(nb["id"], {"op": "interrupt", "sessionId": session_id, "executionId": "wrong-id"})
                assert bad_int.value.code == "conflict"

                # Targeted interrupt succeeds and returns kernel to idle without overwriting edited cell.
                ctrl = await app.notebooks.control(nb["id"], {"op": "interrupt", "sessionId": session_id, "executionId": exec_id})
                assert ctrl["op"] == "interrupt"
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(long_task, timeout=10)
                assert app.notebooks.kernels.status(nb["id"])["state"] == "idle"
                model_after, _ = notebook_file.read(app.store.get(nb["id"]))
                c2_after = next(c for c in model_after["cells"] if c["id"] == "c2")
                assert c2_after["source"] == "edited_while_running = True"
                assert c2_after["outputs"] == []

                # Follow-up cell runs cleanly without spurious interrupt.
                ans3 = await asyncio.wait_for(app.notebooks.run_cell(app.store.get(nb["id"]), "c3"), timeout=15)
                assert ans3["status"] == "ok" and ans3["saved"] is True
                assert any("42" in str(o.get("text", "")) for o in ans3["outputs"])
                assert app.notebooks.kernels.status(nb["id"])["state"] == "idle"

                # 3. Edit-during-execution refusal when the running cell completes normally:
                # late output must NOT overwrite the edited cell on disk (saved=False, saveError present).
                edit_started = asyncio.Event()

                def track_edit(ev):
                    if ev.get("stage") == "running" and ev.get("executionId"):
                        edit_started.set()

                edit_task = asyncio.create_task(
                    app.notebooks.run_cell(
                        app.store.get(nb["id"]),
                        "c_edit",
                        call=SimpleNamespace(task_id="task-edit", progress=track_edit),
                    )
                )
                await asyncio.wait_for(edit_started.wait(), timeout=10)
                nb_cur = app.store.get(nb["id"])
                _, base_cur = notebook_file.read(nb_cur)
                await nb_adapter.write_cell(
                    nb_cur,
                    {
                        "op": "replace",
                        "cellId": "c_edit",
                        "source": "'fresh_source'",
                        "expectedVersion": base_cur["version"],
                        "expectedProjectDigest": base_cur["projectDigest"],
                    },
                    app.store,
                )
                stale_ans = await asyncio.wait_for(edit_task, timeout=15)
                assert stale_ans["status"] == "ok" and stale_ans["saved"] is False and stale_ans.get("saveError")
                model_final, _ = notebook_file.read(app.store.get(nb["id"]))
                c_edit_final = next(c for c in model_final["cells"] if c["id"] == "c_edit")
                assert c_edit_final["source"] == "'fresh_source'" and c_edit_final["outputs"] == []
                assert app.notebooks.kernels.status(nb["id"])["state"] == "idle"
            finally:
                await app.notebooks.close_all()
                for pid in list(app.ctx.processes.running):
                    await app.ctx.processes.cancel(pid)
                _TASK_ACTIVITY.reset(tok)

    asyncio.run(scenario())


@pytest.mark.slow
def test_extracted_formal_object_executes_cleanly_after_closing_kernel(tmp_path):
    from talyx_sdk.process import _TASK_ACTIVITY, Activity

    from modules.quant.backend.runtime import Processes
    from tests.unit.test_quant_edit_protection import research
    from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

    class _FakeSdk:
        async def run_token(self, *_args, **_kwargs):
            return {"runId": "run_extract_1", "token": "tok_extract_1", "url": "http://127.0.0.1:0"}

        async def call(self, name: str, args: dict):
            return {}

    async def scenario():
        with research(tmp_path) as app:
            app.ctx.sdk = _FakeSdk()
            app.ctx.socket_path = None
            app.ctx.start = lambda coro: asyncio.create_task(coro)
            app.ctx.register_workspace_closer = lambda _fn: None
            app.ctx.handoff = app.ctx.data_dir / "handoff"
            app.ctx.processes = Processes(app.ctx)
            app.notebooks = NotebookServices(app.ctx, app.records, app.store, app.common, app.packages)
            app.notebooks.runs = app.run_store
            app.notebooks.task_links = app.task_links
            proc_stub = SimpleNamespace(next_id=lambda: "act_ext", activities={}, send=lambda *_a, **_kw: None)
            activity = Activity(proc_stub, "A", "test_extract_run", "test")
            tok = _TASK_ACTIVITY.set(activity)
            try:
                nb = app.store.create({"kind": "notebook", "name": "ExtractLive"}, workspace_id="A")
                nb_path = Path(nb["directory"]) / nb["entry"]
                cells = [
                    make_cell("code", "bars = q.data(['US:S00', 'US:S01', 'US:S02', 'US:S03'], '1d', '2022-01-03', '2022-06-01')", cell_id="data"),
                    make_cell("code", "def mom(frame):\n    return frame.pct_change(5)", cell_id="helper"),
                    make_cell("code", "bars.close.plot()", cell_id="plot"),
                    make_cell("code", "def compute(data):\n    return mom(bars.close)", cell_id="entry"),
                    make_cell("code", "check_kernel = 123\ncheck_kernel", cell_id="probe"),
                ]
                nb_path.write_text(json.dumps(empty_notebook_doc(cells)), encoding="utf-8")

                # Start real kernel and run a cell, then extract formal signal object.
                probe = await app.notebooks.run_cell(app.store.get(nb["id"]), "probe")
                assert probe["status"] == "ok"
                assert app.notebooks.kernels.status(nb["id"])["state"] == "idle"

                nb_adapter = app.registry.get("notebook")
                chosen = ["data", "helper", "plot", "entry"]
                extracted = nb_adapter.extract_for_create(
                    app.store.get(nb["id"]), target_kind="signal", cells=chosen, library_store=app.library.store,
                )
                assert extracted["valid"]
                baseline = {k: extracted[k] for k in ("expectedVersion", "expectedProjectDigest", "previewDigest")}
                created = await app.ctx.handlers["create_object"]({
                    "kind": "signal", "name": "ExtractedSignal",
                    "fromNotebook": {"objectId": nb["id"], "cells": chosen, **baseline},
                }, None)
                assert created["kind"] == "signal" and created["mode"] == "code"

                # Stop and close the notebook kernel completely before running the formal object.
                await app.notebooks.close_all()
                for pid in list(app.ctx.processes.running):
                    await app.ctx.processes.cancel(pid)
                assert app.notebooks.kernels.status(nb["id"])["state"] == "stopped"

                # Bind a local freeze and execute the extracted formal signal object with zero kernel running.
                bars, info = _make_bars_and_info(n_days=90, cols=["S00", "S01", "S02", "S03"])
                fid = app.freeze_store.write_freeze(
                    fingerprint_payload={"extracted_signal": True}, timeframe="1d",
                    start_date=info["coverage"]["start"], end_date=info["coverage"]["end"], bars=bars, info=info,
                )["freezeId"]
                app.store.update(
                    created["objectId"],
                    {
                        "data": {"freezeId": fid},
                        "run": {"filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
                    },
                )
                result = await app.ctx.handlers["start_run"]({"objectId": created["objectId"]}, None)
                assert result["state"] == "completed"
                assert app.notebooks.kernels.status(nb["id"])["state"] == "stopped"
            finally:
                await app.notebooks.close_all()
                for pid in list(app.ctx.processes.running):
                    await app.ctx.processes.cancel(pid)
                _TASK_ACTIVITY.reset(tok)

    asyncio.run(scenario())
