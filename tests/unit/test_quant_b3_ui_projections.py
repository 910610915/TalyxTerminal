"""Unit tests for Wave 3 backend UI read-projection seams (b3-seam):
1. `summarize_object` exposes `directory` (when present) and `entry` while staying compact.
2. `list_runs` and `format_run_summary` expose persisted run metadata (`createdAt`, `endedAt`,
   `stage`, `message`, `error`, `settings`, `sweepSummary`, `selectedCell` including `0`) while
   keeping public actions strictly <= 18 KB.
3. Private HTTP route `GET /runs/{run_id}` delivers uncompacted UI projections (full Plotly
   figures, `work` curves, sweep cells, walk-forward stitched series, signal tabs, allocation
   weights/sweep/daily) across strategy, signal, and allocation, while public `quant.read_run`
   remains strictly <= 18 KB and identity-neutral.
4. `GET /home` and `GET /objects/{missing_id}` expose `legacyArchive` cleanly.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import orjson
import pandas as pd
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from talyx_sdk import ContractError

from modules.quant.backend import ai_views
from modules.quant.backend.object_routes import Services, handle_actions, mount
from modules.quant.backend.public_results import ObjectSummary, RunListItem, RunSummary
from modules.quant.backend.public_settings import summarize_object
from modules.quant.backend.work_records import WorkRecords


class _LocalCtx:
    """Minimal self-contained Quant context for testing public handlers + mounted FastAPI routes."""

    def __init__(self, root: Path, workspace_id: str = "ws-ui") -> None:
        self.data_dir = root / "data"
        self.user_dir = root / "user"
        self.handoff = root / "handoff"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.user_dir.mkdir(parents=True, exist_ok=True)
        self.handoff.mkdir(parents=True, exist_ok=True)
        self._ws = workspace_id
        self.handlers: dict[str, Any] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._closers: list[Any] = []

    def workspace(self) -> str:
        return self._ws

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))

    def register_workspace_closer(self, fn: Any) -> None:
        self._closers.append(fn)

    async def hand_over(self, path: Path, name: str, *, move: bool = False) -> dict[str, Any]:
        dst = self.handoff / name
        dst.write_bytes(path.read_bytes())
        if move:
            path.unlink(missing_ok=True)
        return {"path": str(dst), "name": name, "bytes": dst.stat().st_size}


def _build_test_app(tmp_path: Path) -> tuple[_LocalCtx, Services, WorkRecords, TestClient]:
    ctx = _LocalCtx(tmp_path)
    records = WorkRecords(ctx.data_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)

    router = APIRouter()
    mount(ctx, records, router, services)
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(ContractError)
    async def _on_contract_error(_request, error: ContractError):
        status = 404 if error.code == "not_found" else 400
        return JSONResponse({"error": error.to_dict()}, status_code=status)

    client = TestClient(app)
    return ctx, services, records, client


def _make_big_plotly_figure(n_points: int = 800) -> dict[str, Any]:
    return {
        "data": [
            {
                "type": "scatter",
                "mode": "lines",
                "name": "Equity",
                "x": [f"2023-01-{(i % 28) + 1:02d}T{i:04d}" for i in range(n_points)],
                "y": [round(100_000.0 + i * 12.5, 2) for i in range(n_points)],
            }
        ],
        "layout": {"title": "Strategy Equity Curve"},
    }


def _close_all(services: Services, records: WorkRecords) -> None:
    asyncio.run(services.close())
    records.close()


# ── 1. summarize_object exposes directory & entry ─────────────────────────────

def test_summarize_object_includes_directory_and_entry(tmp_path: Path):
    ctx, services, records, client = _build_test_app(tmp_path)
    try:
        created = services.store.create(
            {"kind": "strategy", "name": "Editor Strat", "preset": "strategy_ma_cross"},
            workspace_id=ctx.workspace(),
        )
        summary = summarize_object(created, registry=services.registry)
        assert summary["directory"] == created["directory"]
        assert summary["entry"] == "strategy.py"
        assert len(orjson.dumps(summary)) < ai_views.BUDGET
        # Extra field passes Pydantic ObjectSummary validation cleanly
        ObjectSummary.model_validate(summary)

        # Objects without directory omit the key cleanly
        bare = {k: v for k, v in created.items() if k != "directory"}
        bare_summary = summarize_object(bare, registry=services.registry)
        assert "directory" not in bare_summary
        assert bare_summary["entry"] == "strategy.py"

        # HTTP GET /objects/{id} and GET /objects both expose directory & entry
        r_one = client.get(f"/objects/{created['id']}")
        assert r_one.status_code == 200
        body_one = r_one.json()
        assert body_one["directory"] == created["directory"]
        assert body_one["entry"] == "strategy.py"

        r_list = client.get("/objects")
        assert r_list.status_code == 200
        listed = r_list.json()["items"][0]
        assert listed["directory"] == created["directory"]
        assert listed["entry"] == "strategy.py"
    finally:
        _close_all(services, records)


# ── 2. list_runs & format_run_summary expose persisted metadata within 18 KB ──

def test_list_runs_and_summary_expose_metadata_and_respect_ai_budget(tmp_path: Path):
    ctx, services, records, client = _build_test_app(tmp_path)
    try:
        obj = services.store.create(
            {"kind": "strategy", "name": "Meta Strat", "preset": "strategy_ma_cross"},
            workspace_id=ctx.workspace(),
        )
        # Normal sweep run with selectedCell=0 (falsy int must NOT be omitted!)
        r1 = services.run_store.create_record(
            object_record=obj,
            run_kind="sweep",
            settings={"data": {"timeframe": "1d"}, "params": {"fast": 5, "slow": 20}},
        )
        services.run_store.update(
            r1["id"],
            state="completed",
            stage="completed",
            message="",
            endedAt=r1["createdAt"] + 2500,
            sweepSummary={"axes": [{"name": "fast", "values": [5, 10]}], "totalCombos": 2, "bestCell": 0},
            selectedCell=0,
        )

        # Failed run with huge settings (300 full instrument dicts) + huge error message
        big_symbols = [
            {
                "instrument": {
                    "instrumentId": f"vi2_{i:032d}",
                    "displaySymbol": f"US:SYM{i}",
                    "symbol": f"SYM{i}",
                    "venueId": "US",
                    "description": "Large synthetic instrument payload " * 10,
                }
            }
            for i in range(300)
        ]
        r2 = services.run_store.create_record(
            object_record=obj,
            run_kind="single",
            settings={"data": {"timeframe": "1d", "symbols": big_symbols}, "params": {"fast": 9}},
        )
        long_err_msg = "Traceback boom: " + ("x" * 25_000)
        services.run_store.update(
            r2["id"],
            state="failed",
            stage="simulating",
            message=long_err_msg,
            error={"code": "execution_failed", "message": long_err_msg},
            endedAt=r2["createdAt"] + 900,
        )

        # Public list_runs stays strictly <= 18 KB and exposes all metadata
        pub_list = asyncio.run(ctx.handlers["list_runs"]({"objectId": obj["id"]}, None))
        assert ai_views.size(pub_list) <= ai_views.BUDGET
        by_id = {item["runId"]: item for item in pub_list["items"]}
        for item in pub_list["items"]:
            RunListItem.model_validate(item)

        assert r1["id"] in by_id
        s1 = by_id[r1["id"]]
        assert s1["createdAt"] == r1["createdAt"]
        assert s1["endedAt"] == r1["createdAt"] + 2500
        assert s1["stage"] == "completed"
        assert "message" not in s1  # empty message omitted cleanly
        assert "error" not in s1
        assert s1["settings"]["params"] == {"fast": 5, "slow": 20}
        assert s1["sweepSummary"]["totalCombos"] == 2
        assert s1["selectedCell"] == 0

        assert r2["id"] in by_id
        s2 = by_id[r2["id"]]
        assert s2["state"] == "failed"
        assert s2["stage"] == "simulating"
        assert s2["endedAt"] == r2["createdAt"] + 900
        assert s2["message"].startswith("Traceback boom:")
        assert len(s2["message"]) < 1_100
        assert s2["error"]["code"] == "execution_failed"
        assert "settings" in s2

        # Public read_run(part="summary") stays strictly <= 18 KB even on huge failed run
        pub_sum_r2 = asyncio.run(ctx.handlers["read_run"]({"runId": r2["id"], "part": "summary"}, None))
        assert ai_views.size(pub_sum_r2) <= ai_views.BUDGET
        RunSummary.model_validate(pub_sum_r2)
        assert pub_sum_r2["createdAt"] == r2["createdAt"]
        assert pub_sum_r2["endedAt"] == r2["createdAt"] + 900
        assert pub_sum_r2["stage"] == "simulating"
        assert pub_sum_r2["error"]["code"] == "execution_failed"

        # Private UI route GET /runs/{run_id}?part=summary delivers full uncompacted error/message/settings
        ui_sum_r2 = client.get(f"/runs/{r2['id']}", params={"part": "summary"})
        assert ui_sum_r2.status_code == 200
        ui_body = ui_sum_r2.json()
        assert ui_body["message"] == long_err_msg
        assert ui_body["error"]["message"] == long_err_msg
        assert len(ui_body["settings"]["data"]["symbols"]) == 300
    finally:
        _close_all(services, records)


# ── 3. Uncompacted UI projections vs <=18 KB public read_run across ALL 3 domains

def test_strategy_ui_uncompacted_vs_public_read_run_budget(tmp_path: Path):
    ctx, services, records, client = _build_test_app(tmp_path)
    try:
        obj = services.store.create(
            {"kind": "strategy", "name": "Strat Proj", "preset": "strategy_ma_cross"},
            workspace_id=ctx.workspace(),
        )
        run = services.run_store.create_record(object_record=obj, run_kind="single", settings={"data": {"timeframe": "1d"}})
        run_dir = services.run_store.run_dir(run["id"])

        # Write a realistic >40 KB report.json with Plotly figures + long equity/drawdown/benchmark/plots series
        big_fig = _make_big_plotly_figure(600)
        equity_pts = [[1700000000000 + i * 86_400_000, round(100_000.0 + i * 25.0, 2)] for i in range(600)]
        dd_pts = [[1700000000000 + i * 86_400_000, round(-0.001 * (i % 40), 5)] for i in range(600)]
        bench_pts = [[1700000000000 + i * 86_400_000, round(100_000.0 + i * 18.0, 2)] for i in range(600)]
        report_doc = {
            "toc": [{"id": "summary", "title": "Summary"}, {"id": "equity", "title": "Equity"}],
            "work": {
                "currency": "USD",
                "capital": 100_000.0,
                "stats": {"sharpe": 1.65, "cagr": 0.14, "maxDrawdown": -0.08},
                "warnings": [],
                "equity": equity_pts,
                "drawdown": dd_pts,
                "benchmark": bench_pts,
                "plots": [{"name": "FastSMA", "pane": "price", "style": "line", "t": [p[0] for p in equity_pts], "values": [p[1] for p in equity_pts]}],
            },
            "sections": {
                "summary": {"headline": {"sharpe": 1.65}, "figures": {"equity": big_fig}},
                "equity": {"stats": {"cagr": 0.14}, "figures": {"curve": big_fig, "drawdown": big_fig}},
            },
            "closedPnls": [100.0, -50.0, 200.0],
        }
        (run_dir / "report.json").write_text(json.dumps(report_doc), encoding="utf-8")

        # Write >30 KB sweep.json, walk_forward.json, and analyses/*.json
        sweep_doc = {
            "axes": [{"name": "fast", "values": list(range(1, 201))}],
            "total": 200,
            "completed": 200,
            "failed": 0,
            "best": {"index": 42},
            "cells": [
                {"index": i, "state": "completed", "params": {"fast": i + 1}, "metrics": {"sharpe": round(0.5 + i * 0.01, 4), "cagr": 0.12, "maxDrawdown": -0.09}, "reportBuilt": False}
                for i in range(200)
            ],
        }
        (run_dir / "sweep.json").write_text(json.dumps(sweep_doc), encoding="utf-8")

        wf_doc = {
            "windowType": "rolling",
            "efficiency": 0.72,
            "totalHandoffCloseCost": 45.2,
            "windows": [{"window": i, "trainSharpe": 1.4, "testSharpe": 1.0, "params": {"fast": 5 + i}} for i in range(12)],
            "stitched": equity_pts,
            "stitchedDates": [f"2023-01-{(i % 28) + 1:02d}" for i in range(600)],
            "stitchedCloseTimes": [p[0] + 21_600_000 for p in equity_pts],
            "stitchedStats": {"sharpe": 1.1, "cagr": 0.11},
        }
        (run_dir / "walk_forward.json").write_text(json.dumps(wf_doc), encoding="utf-8")

        analyses_dir = run_dir / "analyses"
        analyses_dir.mkdir(parents=True, exist_ok=True)
        for aname in ("by_year", "strategy_cost_sensitivity", "lookahead"):
            (analyses_dir / f"{aname}.json").write_text(
                json.dumps({"status": "clean", "rows": [{"k": i, "v": i * 1.5} for i in range(250)], "figure": big_fig}),
                encoding="utf-8",
            )

        # 1) results: UI gets full Plotly figures + full work series; public read_run <= 18 KB & strips figures
        ui_res = client.get(f"/runs/{run['id']}", params={"part": "results"}).json()
        assert ai_views.size(ui_res) > ai_views.BUDGET
        assert ui_res["data"]["sections"]["equity"]["figures"]["curve"]["layout"]["title"] == "Strategy Equity Curve"
        assert len(ui_res["data"]["work"]["equity"]) == 600
        assert len(ui_res["data"]["work"]["plots"][0]["values"]) == 600

        pub_res = asyncio.run(ctx.handlers["read_run"]({"runId": run["id"], "part": "results"}, None))
        assert ai_views.size(pub_res) <= ai_views.BUDGET
        assert pub_res.get("compact") is True
        assert "figures" not in (pub_res["data"]["sections"].get("equity") or {})

        # 2) work: UI gets full equity/drawdown/benchmark/plots; public read_run <= 18 KB
        ui_work = client.get(f"/runs/{run['id']}", params={"part": "work"}).json()
        assert len(ui_work["data"]["equity"]) == 600
        assert len(ui_work["data"]["drawdown"]) == 600
        assert len(ui_work["data"]["benchmark"]) == 600
        assert len(ui_work["data"]["plots"][0]["values"]) == 600

        pub_work = asyncio.run(ctx.handlers["read_run"]({"runId": run["id"], "part": "work"}, None))
        assert ai_views.size(pub_work) <= ai_views.BUDGET
        assert pub_work["data"]["equitySummary"]["points"] == 600

        # 3) equity section: UI keeps full figures; public <= 18 KB
        ui_eq = client.get(f"/runs/{run['id']}", params={"part": "equity"}).json()
        assert "figures" in ui_eq["data"]
        pub_eq = asyncio.run(ctx.handlers["read_run"]({"runId": run["id"], "part": "equity"}, None))
        assert ai_views.size(pub_eq) <= ai_views.BUDGET
        assert "figures" not in pub_eq["data"]

        # 4) sweep: UI gets all 200 cells; public <= 18 KB with cellsTruncated
        ui_sw = client.get(f"/runs/{run['id']}", params={"part": "sweep"}).json()
        assert len(ui_sw["data"]["cells"]) == 200
        pub_sw = asyncio.run(ctx.handlers["read_run"]({"runId": run["id"], "part": "sweep"}, None))
        assert ai_views.size(pub_sw) <= ai_views.BUDGET
        assert pub_sw["data"]["cellsTruncated"] is True
        assert pub_sw["data"]["cellsTotal"] == 200

        # 5) walk_forward: UI gets full 600-point stitched curve; public <= 18 KB with stitchedSummary
        ui_wf = client.get(f"/runs/{run['id']}", params={"part": "walk_forward"}).json()
        assert len(ui_wf["data"]["stitched"]) == 600
        assert len(ui_wf["data"]["stitchedDates"]) == 600
        pub_wf = asyncio.run(ctx.handlers["read_run"]({"runId": run["id"], "part": "walk_forward"}, None))
        assert ai_views.size(pub_wf) <= ai_views.BUDGET
        assert pub_wf["data"]["stitchedSummary"]["points"] == 600

        # 6) analyses (by_year, strategy_cost_sensitivity, lookahead): UI gets full figure & rows; public <= 18 KB
        for aname in ("by_year", "strategy_cost_sensitivity", "lookahead"):
            ui_a = client.get(f"/runs/{run['id']}", params={"part": aname}).json()
            assert len(ui_a["data"]["rows"]) == 250
            assert "figure" in ui_a["data"]
            pub_a = asyncio.run(ctx.handlers["read_run"]({"runId": run["id"], "part": aname}, None))
            assert ai_views.size(pub_a) <= ai_views.BUDGET
            assert "figure" not in pub_a["data"]
    finally:
        _close_all(services, records)


def test_signal_and_allocation_ui_uncompacted_vs_public_read_run_budget(tmp_path: Path):
    ctx, services, records, client = _build_test_app(tmp_path)
    try:
        # ── Signal run with >40 KB tabs + daily.parquet + lookaheadBadge ──────
        sig_obj = services.store.create(
            {"kind": "signal", "mode": "formula", "name": "Sig Proj"},
            workspace_id=ctx.workspace(),
        )
        sig_run = services.run_store.create_record(object_record=sig_obj, run_kind="single", settings={"mode": "formula"})
        n_days = 700
        dates = [f"2023-{(i // 28) % 12 + 1:02d}-{(i % 28) + 1:02d}" for i in range(n_days)]
        sig_sections = {
            "returns": {
                "dates": dates,
                "groups": {f"G{g}": [round(1.0 + i * 0.001 * g, 5) for i in range(n_days)] for g in range(1, 6)},
                "longShortGross": [round(1.0 + i * 0.002, 5) for i in range(n_days)],
                "longShortNet": [round(1.0 + i * 0.0018, 5) for i in range(n_days)],
            },
            "ic": {
                "dates": dates,
                "dailyIc": [round(0.05 + (i % 7) * 0.002, 5) for i in range(n_days)],
                "cumulativeIc": [round(i * 0.05, 4) for i in range(n_days)],
            },
        }
        services.run_store.update(
            sig_run["id"],
            state="completed",
            metrics={"rankIc": 0.055, "icir": 0.92, "longShortNet": 0.14, "turnover": 1.2},
            sections=sig_sections,
            lookaheadBadge={"status": "clean", "leaked": False},
        )
        sig_tables = services.run_store.run_dir(sig_run["id"]) / "tables"
        sig_tables.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"date": dates, "rankIc": [0.05] * n_days, "longShortNet": [0.001] * n_days}).to_parquet(
            sig_tables / "daily.parquet", index=False
        )

        # Signal UI gets full uncompacted results/returns/work/lookahead
        ui_sig_res = client.get(f"/runs/{sig_run['id']}", params={"part": "results"}).json()
        assert ai_views.size(ui_sig_res) > ai_views.BUDGET
        assert len(ui_sig_res["data"]["sections"]["returns"]["dates"]) == n_days
        assert len(ui_sig_res["data"]["sections"]["ic"]["dailyIc"]) == n_days
        assert len(ui_sig_res["data"]["work"]["daily"]) == n_days

        ui_sig_ret = client.get(f"/runs/{sig_run['id']}", params={"part": "returns"}).json()
        assert len(ui_sig_ret["data"]["dates"]) == n_days

        ui_sig_la = client.get(f"/runs/{sig_run['id']}", params={"part": "lookahead"}).json()
        assert ui_sig_la["data"]["status"] == "clean"

        # Signal public read_run stays strictly <= 18 KB
        for part in ("results", "returns", "work"):
            pub_sig = asyncio.run(ctx.handlers["read_run"]({"runId": sig_run["id"], "part": part}, None))
            assert ai_views.size(pub_sig) <= ai_views.BUDGET, f"signal public read_run(part={part}) exceeded 18 KB"

        # ── Allocation run with >40 KB weights + daily.parquet + sweep ────────
        alloc_obj = services.store.create(
            {"kind": "allocation", "mode": "standard", "name": "Alloc Proj"},
            workspace_id=ctx.workspace(),
        )
        alloc_run = services.run_store.create_record(object_record=alloc_obj, run_kind="single", settings={"mode": "standard"})
        alloc_sections = {
            "summary": {"metrics": {"cagr": 0.11, "sharpe": 1.35}},
            "weights": {
                "periodDates": dates[:250],
                "weights": {f"2023-P{i:03d}": {f"A{j:02d}": round(1.0 / 10, 4) for j in range(10)} for i in range(250)},
            },
            "sweep": {
                "axes": ["lookback"],
                "cells": [
                    {"cell": i, "row": i, "col": 0, "state": "completed", "lookback": 60 + i, "sharpe": 1.0 + i * 0.001, "cagr": 0.1}
                    for i in range(220)
                ],
            },
        }
        services.run_store.update(
            alloc_run["id"],
            state="completed",
            metrics={"cagr": 0.11, "sharpe": 1.35, "vol": 0.09, "maxDrawdown": -0.07, "turnover": 0.4},
            currentWeights={"A00": 0.5, "A01": 0.5},
            sections=alloc_sections,
            lookaheadBadge={"status": "clean", "leaked": False},
        )
        alloc_tables = services.run_store.run_dir(alloc_run["id"]) / "tables"
        alloc_tables.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "date": dates,
            "net": [0.0004] * n_days,
            "gross": [0.0005] * n_days,
            "cost": [0.0001] * n_days,
            "equity": [round(1.0 + i * 0.0004, 6) for i in range(n_days)],
        }).to_parquet(alloc_tables / "daily.parquet", index=False)

        # Allocation UI gets full uncompacted results/work/weights/sweep/lookahead + cost_sensitivity query param
        ui_al_res = client.get(f"/runs/{alloc_run['id']}", params={"part": "results"}).json()
        assert ai_views.size(ui_al_res) > ai_views.BUDGET
        assert len(ui_al_res["data"]["sections"]["weights"]["weights"]) == 250
        assert len(ui_al_res["data"]["work"]["daily"]) == n_days

        ui_al_sw = client.get(f"/runs/{alloc_run['id']}", params={"part": "sweep"}).json()
        assert len(ui_al_sw["data"]["cells"]) == 220

        ui_al_la = client.get(f"/runs/{alloc_run['id']}", params={"part": "lookahead"}).json()
        assert ui_al_la["data"]["status"] == "clean"

        ui_al_cs = client.get(f"/runs/{alloc_run['id']}", params={"part": "cost_sensitivity", "costMultiples": "0,1,2"})
        assert ui_al_cs.status_code == 200
        assert len(ui_al_cs.json()["cases"]) == 3

        # Allocation public read_run stays strictly <= 18 KB
        for part in ("results", "work", "weights", "sweep"):
            pub_al = asyncio.run(ctx.handlers["read_run"]({"runId": alloc_run["id"], "part": part}, None))
            assert ai_views.size(pub_al) <= ai_views.BUDGET, f"allocation public read_run(part={part}) exceeded 18 KB"
    finally:
        _close_all(services, records)


# ── 4. GET /home and GET /objects/{legacy_id} expose legacyArchive cleanly ────

def test_home_and_missing_object_expose_legacy_archive(tmp_path: Path):
    ctx, services, records, client = _build_test_app(tmp_path)
    try:
        # Before archive exists: legacyArchive.hasLegacyArchive is False
        r_before = client.get("/home")
        assert r_before.status_code == 200
        assert r_before.json()["legacyArchive"] == {
            "hasLegacyArchive": False,
            "archivePath": None,
            "manifestPath": None,
        }

        # Create <userDir>/archive-v0.3/manifest.json
        archive_dir = ctx.user_dir / "archive-v0.3"
        archive_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = archive_dir / "manifest.json"
        manifest_path.write_text(json.dumps({"formatVersion": 3, "objects": []}), encoding="utf-8")

        r_after = client.get("/home")
        assert r_after.status_code == 200
        la = r_after.json()["legacyArchive"]
        assert la["hasLegacyArchive"] is True
        assert la["archivePath"] == str(archive_dir)
        assert la["manifestPath"] == str(manifest_path)

        # Opening a deleted legacy v0.3 objectId returns 404 with legacyArchive details
        r_missing = client.get("/objects/legacy_deleted_obj")
        assert r_missing.status_code == 404
        err_details = r_missing.json()["error"]["details"]
        assert err_details["legacyArchive"]["hasLegacyArchive"] is True
        assert err_details["legacyArchive"]["archivePath"] == str(archive_dir)
    finally:
        _close_all(services, records)
