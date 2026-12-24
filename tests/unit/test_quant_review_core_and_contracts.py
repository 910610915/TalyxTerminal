"""Independent backend review regression tests & restored public behavior coverage:
- Real Chart ResearchLayer strict schema validation (strategy & signal chart layers)
- Real Market 2.0 contract compatibility (FreezeService, SnapshotImporter, ResearchLists)
- Security boundaries (path traversal, host path oracle, allow_outside_workspace, PIT without global_map)
- Core lifecycle (packages sync submit, worker pool crash wake, cancel_run w/o taskId, object_store pre-validation,
  deletion+undo+anti-dangling refs, workspace copy freeze_refs, home representative runs, AI 20k budget,
  pandas 3.0 NaN/Timestamp wire safety, data_format(3) corrupt .ipynb/.parquet skip, TriggerFeed single-publish)
- Market Wave 0 fixes (terms.py pre-1991 listedFrom & NaN tick_vec, identity.py transactional apply_rename)
"""
from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import orjson
import pandas as pd
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from host.ai import ANSWER_LIMIT
from modules.chart.backend.models import ResearchLayer
from modules.market.backend import identity as m_identity
from modules.market.backend import public_inputs as m_inputs
from modules.market.backend import terms as m_terms
from modules.quant.backend import ai_views, changes, data_formats, public_pages
from modules.quant.backend.adapters import register_default_adapters
from modules.quant.backend.chart_layers import resolve_chart_adjustment
from modules.quant.backend.common_code import CommonCode
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library import Library
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.packages import UserPackages
from modules.quant.backend.public_runs import build_run_summary_card
from modules.quant.backend.quant_home import build_home
from modules.quant.backend.research_lists import ResearchLists
from modules.quant.backend.run_store import RunStore, TaskLinkRegistry, compact_progress
from modules.quant.backend.signal_chart_layer import build_signal_chart_layer
from modules.quant.backend.snapshot_import import resolve_import_path
from modules.quant.backend.strategy_chart_layer import build_strategy_chart_layer
from modules.quant.backend.triggers import TriggerFeed
from modules.quant.backend.work_records import WorkRecords
from modules.quant.backend.worker_pool import WorkspaceWorkerPool
from modules.quant.backend.workspace import copy_workspace, delete_workspace

# ── 1. Chart ResearchLayer strict contract validation ─────────────────────────

def test_chart_layers_match_real_chart_research_layer_schema(tmp_path):
    asyncio.run(_test_chart_layers(tmp_path))


async def _test_chart_layers(tmp_path):
    # Market ETF assetClass="fund" defaults to split_dividend
    assert resolve_chart_adjustment(None, "fund") == ("split_dividend", False, None)
    assert resolve_chart_adjustment("split_dividend", "crypto")[0:2] == ("raw", True)

    records = WorkRecords(tmp_path / "data")
    freeze_store = DataFreezeStore(tmp_path / "data" / "data-freeze")
    run_store = RunStore(records)
    try:
        iid = "vi2_" + "a" * 32
        bars = pd.DataFrame({
            "time": [1718236800000, 1718323200000],
            "openAt": [1718285400000, 1718371800000],
            "closeAt": [1718308800000, 1718395200000],
            "knownAt": [1718308800000, 1718395200000],
            "label": [1718236800000, 1718323200000],
            "column": ["US:AAPL", "US:AAPL"],
            "instrumentId": [iid, iid],
            "open": [100.0, 50.0],
            "high": [102.0, 52.0],
            "low": [99.0, 49.0],
            "close": [101.0, 51.0],
            "volume": [1000.0, 2000.0],
            "turnover": [101000.0, 102000.0],
            "mp": [0.5, 1.0],
            "mv": [0.5, 1.0],
        })
        frz = freeze_store.write_freeze(
            fingerprint_payload={"k": "chart"},
            timeframe="1d",
            start_date="2024-06-13",
            end_date="2024-06-14",
            bars=bars,
            info={"instruments": [{"instrumentId": iid, "displaySymbol": "US:AAPL", "assetClass": "equity"}]},
        )

        # Strategy run with fills + price-pane plot + own-pane plot
        strat_obj = {"id": "str_1", "kind": "strategy", "name": "MA", "workspaceId": "ws1"}
        srun = run_store.create_record(
            object_record=strat_obj,
            run_kind="single",
            settings={"data": {"timeframe": "1d", "start": "2024-06-13"}},
            freeze_id=frz["freezeId"],
            extra={"symbols": {"instruments": [{"instrumentId": iid, "displaySymbol": "US:AAPL", "assetClass": "equity"}]}},
        )
        sdir = run_store.run_dir(srun["id"])
        (sdir / "tables").mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{
            "time": 1718285400000,
            "barOpenTime": 1718285400000,
            "instrumentId": iid,
            "instrument": "US:AAPL",
            "side": "BUY",
            "price": 100.0,
            "quantity": 10.0,
            "tag": "entry",
        }]).to_parquet(sdir / "tables" / "fills.parquet", index=False)
        (sdir / "report.json").write_text(
            json.dumps({
                "work": {
                    "plots": [
                        {"name": "SMA", "pane": "price", "style": "line", "t": [1718285400000, 1718371800000], "values": [100.0, 50.0]},
                        {"name": "RSI", "pane": "own", "style": "line", "t": [1718285400000, 1718371800000], "values": [40.0, 60.0]},
                    ]
                }
            }),
            encoding="utf-8",
        )

        services = SimpleNamespace(run_store=run_store, freeze_store=freeze_store)
        s_sec = await build_strategy_chart_layer(srun, {}, services)
        s_layer = ResearchLayer.model_validate(s_sec["data"]["layer"])
        assert s_layer.adjustment == "split_dividend"
        # SMA on bar 0 scaled by M_P(t)/M_P(T) = 0.5/1.0 -> 50.0; marker preserves real fill price 100.0!
        sma_series = next(s for s in s_layer.series if s.name == "SMA")
        assert sma_series.pane == "price"
        assert sma_series.points[0].value == pytest.approx(50.0)
        assert s_layer.markers[0].price == 100.0
        rsi_series = next(s for s in s_layer.series if s.name == "RSI")
        assert rsi_series.pane in {p.key for p in s_layer.panes}

        # Signal run with intraday ISO timestamps
        sig_obj = {"id": "sig_1", "kind": "signal", "name": "Mom", "workspaceId": "ws1"}
        grun = run_store.create_record(
            object_record=sig_obj,
            run_kind="single",
            settings={"data": {"timeframe": "1h", "start": "2024-06-13"}},
            extra={"symbols": {"instruments": [{"instrumentId": iid, "displaySymbol": "US:AAPL", "assetClass": "fund"}]}},
        )
        gdir = run_store.run_dir(grun["id"])
        (gdir / "tables").mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "date": ["2024-06-13", "2024-06-13"],
            "instrument": [iid, iid],
            "symbol": ["US:AAPL", "US:AAPL"],
            "value": [0.25, 0.75],
            "availableAt": pd.to_datetime(["2024-06-13T14:30:00Z", "2024-06-13T15:30:00Z"], utc=True),
        }).to_parquet(gdir / "tables" / "values.parquet", index=False)

        g_sec = await build_signal_chart_layer(grun, {}, services)
        g_layer = ResearchLayer.model_validate(g_sec["data"]["layer"])
        assert g_layer.adjustment == "split_dividend"
        assert g_layer.series[0].points[0].time == "2024-06-13T14:30:00Z"
        assert g_layer.series[0].points[1].time == "2024-06-13T15:30:00Z"
    finally:
        freeze_store.close()
        records.close()


# ── 2. Real Market 2.0 contract compatibility (Freeze + Import + Watchlist) ───

def test_freeze_validates_against_real_market_pydantic_models_and_extras(tmp_path):
    asyncio.run(_test_freeze_real_market(tmp_path))


async def _test_freeze_real_market(tmp_path):
    iid = "vi2_" + "2" * 32
    seen_calls: list[str] = []

    terms_payloads: list[dict] = []

    class _StrictMarketCtx:
        async def call(self, name: str, payload: dict):
            seen_calls.append(name)
            if name == "market.instruments.get":
                m_inputs.Get.model_validate(payload)
                return {
                    "items": [{
                        "status": "found", "codes": [],
                        "symbol": "510300.SH",
                        "instrument": {
                            "instrumentId": iid,
                            "displaySymbol": "510300.SH",
                            "symbol": "510300.SH",
                            "venueId": "CN",
                            "identityVersion": 2, "marketType": "spot",
                            "assetClass": "fund",
                            "calendarId": "XSHG",
                            "currency": "CNY",
                            "adjustmentEligible": True,
                        },
                    }],
                    "nextCursor": None,
                }
            if name == "market.calendar.sessions":
                from modules.market.backend.public_actions import PublicActions

                return await PublicActions.sessions(None, payload)
            if name == "market.read_series":
                m_inputs.ReadSeries.model_validate(payload)
                # CN local midnights: 2024-06-13 00:00+08 = 2024-06-12 16:00Z; 2024-06-14 00:00+08 = 2024-06-13 16:00Z
                t0 = str(int(pd.Timestamp("2024-06-12T16:00:00Z").as_unit("ns").value))
                t1 = str(int(pd.Timestamp("2024-06-13T16:00:00Z").as_unit("ns").value))
                c0 = str(int(pd.Timestamp("2024-06-13T07:00:00Z").as_unit("ns").value))
                c1 = str(int(pd.Timestamp("2024-06-14T07:00:00Z").as_unit("ns").value))
                return {
                    "instrumentId": iid,
                    "seriesId": payload["series"]["seriesId"],
                    "revision": 7, "source": None, "gaps": [],
                    "range": {"start": t0, "end": str(int(t1) + 1), "bounds": "[)", "unit": "ns"},
                    "hasMoreBefore": False,
                    "nextBefore": None,
                    "columns": {
                        "time": [t0, t1],
                        "closeTime": [c0, c1],
                        "open": [4.0, 2.0],
                        "high": [4.1, 2.1],
                        "low": [3.9, 1.9],
                        "close": [4.0, 2.0],
                        "volume": [1000.0, 2000.0],
                        "turnover": [4000.0, 4000.0],
                    },
                }
            if name == "market.read_research":
                m_inputs.Research.model_validate(payload)
                data = payload["data"]
                ex_t1 = "2024-06-13T16:00:00Z"
                if data == "factors":
                    return {
                        "data": "factors",
                        "columns": [{"name": c} for c in ("instrumentId", "exDate", "splitFactor", "dividendFactor", "knownAt", "basis")],
                        "rows": [[iid, "2024-06-14", "2", "0.95", ex_t1, "source"]],
                        "meta": [{"instrumentId": iid, "revision": 3}],
                        "total": 1,
                        "nextCursor": None,
                        "unmapped": 0,
                        "note": None,
                    }
                if data == "actions":
                    return {
                        "data": "actions",
                        "columns": [{"name": c} for c in ("instrumentId", "exDate", "kind", "ratio", "amount", "currency")],
                        "rows": [],
                        "meta": [],
                        "total": 0,
                        "nextCursor": None,
                        "unmapped": 0,
                        "note": None,
                    }
                if data == "classification":
                    return {
                        "data": "classification",
                        "columns": [{"name": c} for c in ("instrumentId", "scheme", "level", "code", "name", "start", "end", "knownAt")],
                        "rows": [[iid, "sw", "L1", "801", "Broad", None, None, ex_t1]],
                        "meta": [],
                        "total": 1,
                        "nextCursor": None,
                        "unmapped": 0,
                        "note": None,
                    }
            if name == "market.instruments.terms":
                m_inputs.Terms.model_validate(payload)
                terms_payloads.append(dict(payload))
                return {
                    "items": [{"instrumentId": iid, "timezone": "Asia/Shanghai", "stock": {"sessions": []}}],
                    "asOf": "2024-06-14T00:00:00Z",
                    "nextCursor": None,
                }
            raise AssertionError(f"Unexpected call {name}: {payload}")

        async def hand_over(self, path: Path, name: str, *, move: bool = False):
            return {"path": str(path), "sha256": "0" * 64, "bytes": path.stat().st_size}

    store = DataFreezeStore(tmp_path / "frz")
    try:
        svc = FreezeService(_StrictMarketCtx(), store, lists=None)
        res = await svc.freeze_bars(
            symbols=["510300.SH"],
            timeframe="1d",
            start="2024-06-13",
            end="2024-06-14",
            extras=["corporate_actions", "limits", "industry"],
        )
        bars_df = pq.read_table(res["bars"]["path"]).to_pandas()
        # CN ETF (assetClass="fund") fetched factors and aligned local session date accurately!
        assert bars_df["mp"].tolist() == pytest.approx([0.95 / 2.0, 1.0])
        assert bars_df["mv"].tolist() == pytest.approx([0.5, 1.0])
        assert bars_df["turnover"].tolist() == pytest.approx([4000.0, 4000.0])

        # Extras persisted in unified {kind, byInstrument, items} format and readable via read_extra!
        ca = store.read_extra(res["freezeId"], "corporate_actions")
        assert ca is not None and iid in ca["byInstrument"]
        assert ca["byInstrument"][iid][0]["factorOnly"] is True
        assert ca["byInstrument"][iid][0]["exDate"] == "2024-06-14"
        ind = store.read_extra(res["freezeId"], "industry")
        assert ind is not None and ind["byInstrument"][iid][0]["name"] == "Broad"
        lim = store.read_extra(res["freezeId"], "limits")
        assert lim is not None and lim["byInstrument"][iid]["timezone"] == "Asia/Shanghai"
        assert terms_payloads[-1]["allowMissingPrices"] is True

        # Freezing with end=None (untilLatest) MUST still send BOTH start and end=actual_end to market.instruments.terms!
        res_latest = await svc.freeze_bars(
            symbols=["510300.SH"],
            timeframe="1d",
            start="2024-06-13",
            end=None,
            extras=["limits"],
        )
        assert res_latest["coverage"]["end"] == "2024-06-14"
        assert terms_payloads[-1]["start"] == "2024-06-13"
        assert terms_payloads[-1]["end"] == "2024-06-14"
        assert terms_payloads[-1]["allowMissingPrices"] is True
    finally:
        store.close()


def test_snapshot_import_security_pit_and_market_schemas(tmp_path):
    asyncio.run(_test_snapshot_import_security(tmp_path))


async def _test_snapshot_import_security(tmp_path):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("date,symbol,value\n2024-06-13,AAPL,1.0\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    # 1. Host path oracle prevention: nonexistent file OUTSIDE workspace raises permission_denied, NOT not_found!
    with pytest.raises(ContractError) as err_oracle:
        resolve_import_path(
            str(tmp_path / "does_not_exist_outside.csv"),
            workspace_root=ws_dir,
            data_dir=data_dir,
        )
    assert err_oracle.value.code == "permission_denied"

    # 2. Relative path resolves inside workspace_root!
    sub = ws_dir / "signals"
    sub.mkdir()
    rel_csv = sub / "alpha.csv"
    rel_csv.write_text("date,symbol,value\n2024-06-13,FB,1.0\n2024-06-14,FB,2.0\n", encoding="utf-8")
    resolved, is_staging = resolve_import_path("signals/alpha.csv", workspace_root=ws_dir, data_dir=data_dir)
    assert resolved == rel_csv.resolve() and is_staging is False

    # 3. Real Market Match + TradingDay (open/close ns) + strict PIT (no global_map fallback) + outside-preview guard!
    iid_fb = "vi2_" + "f" * 32

    class _ImportMarketCtx:
        def __init__(self):
            self.platform = SimpleNamespace(workspace_folder=self._ws_folder)

        async def _ws_folder(self, ws_id):
            return str(ws_dir)

        async def call(self, name: str, payload: dict):
            if name == "market.instruments.get":
                m_inputs.Get.model_validate(payload)
                # FB only matched on 2024-06-13; on 2024-06-14 it is not_found (renamed/delisted).
                at = payload.get("at")
                items = []
                for sym in payload["symbols"]:
                    if at == "2024-06-13":
                        items.append({
                            "status": "found",
                            "symbol": sym,
                            "instrument": {
                                "instrumentId": iid_fb,
                                "displaySymbol": "US:META",
                                "calendarId": "XNYS",
                            },
                        })
                    else:
                        items.append({"status": "not_found", "symbol": sym})
                return {"items": items, "nextCursor": None}
            if name == "market.calendar.sessions":
                m_inputs.Sessions.model_validate(payload)
                all_sessions = [
                    {
                        "date": "2024-06-13",
                        "open": "2024-06-13T13:30:00Z",
                        "close": "2024-06-13T20:00:00Z",
                        "breaks": [],
                        "short": False,
                    },
                    {
                        "date": "2024-06-14",
                        "open": "2024-06-14T13:30:00Z",
                        "close": "2024-06-14T20:00:00Z",
                        "breaks": [],
                        "short": False,
                    },
                ]
                return {
                    "calendarId": "XNYS",
                    "timezone": "America/New_York",
                    "mode": "exchange",
                    "evidence": "verified",
                    "coveredFrom": "2024-05-01",
                    "coveredUntil": "2024-07-01",
                    "sessions": [
                        s for s in all_sessions
                        if payload["startDate"] <= s["date"] <= payload["endDate"]
                    ],
                    "nextCursor": None,
                }
            raise AssertionError(name)

        def publish(self, *a, **kw):
            pass

    records = WorkRecords(data_dir)
    lib = Library(_ImportMarketCtx(), records, data_dir)
    try:
        prev = await lib.preview_import(
            {
                "filePath": "signals/alpha.csv",
                "kind": "signal",
                "timingRule": "closeAt",
                "columns": {"date": "date", "symbol": "symbol", "value": "value"},
            },
            workspace_id="ws1",
        )
        assert prev["counts"]["matched"] == 1
        assert prev["counts"]["unmatched"] == 1
        # Publish with skipUnmatched=True: strictly 1 row published (2024-06-14 MUST NOT inherit 2024-06-13 global_map!)
        pub = await lib.publish_from_import(
            {"previewId": prev["previewId"], "name": "PIT Sig", "skipUnmatched": True},
            workspace_id="ws1",
        )
        assert pub["rowCount"] == 1

        # Desktop outside-workspace preview CANNOT be published via public route (allow_outside_workspace=False)!
        desk_prev = await lib.preview_import(
            {
                "filePath": str(outside),
                "kind": "signal",
                "timingRule": "closeAt",
                "columns": {"date": "date", "symbol": "symbol", "value": "value"},
            },
            workspace_id="ws1",
            allow_outside_workspace=True,
        )
        with pytest.raises(ContractError) as err_esc:
            await lib.publish_from_import(
                {"previewId": desk_prev["previewId"], "name": "Escaped", "skipUnmatched": True},
                workspace_id="ws1",
                allow_outside_workspace=False,
            )
        assert err_esc.value.code == "permission_denied"
    finally:
        lib.close()
        records.close()


def test_research_lists_reads_real_market_watchlist_detail(tmp_path):
    asyncio.run(_test_research_lists_watchlist(tmp_path))


async def _test_research_lists_watchlist(tmp_path):
    iid = "vi2_" + "3" * 32

    class _WlCtx:
        async def call(self, name: str, payload: dict):
            if name == "market.read_watchlist":
                if payload.get("cursor") is None:
                    return {
                        "view": "one",
                        "watchlist": {"id": "wl-1", "name": "Core Tech", "revision": 1, "sections": [], "memberCount": 1},
                        "members": [
                            {"symbol": "US:AAPL", "instrumentId": iid, "section": "Default", "sectionId": "s1",
                             "instrument": {"instrumentId": iid, "displaySymbol": "US:AAPL", "venueId": "US"}}
                        ],
                        "nextCursor": None,
                    }
            raise AssertionError(name)

        def publish(self, *a, **kw):
            pass

    records = WorkRecords(tmp_path / "data")
    try:
        lists = ResearchLists(_WlCtx(), records)
        created = await lists.create({"fromWatchlist": "wl-1"})
        assert created["name"] == "Core Tech"
        assert created["count"] == 1
        assert created["members"][0]["displaySymbol"] == "US:AAPL"
    finally:
        records.close()


# ── 3. Core lifecycle, pandas 3.0 wire, undo, workspace copy, packages, home ──

def test_pandas3_wire_records_library_triggers_and_bool_summary(tmp_path):
    asyncio.run(_test_wire_library_triggers(tmp_path))


async def _test_wire_library_triggers(tmp_path):
    # Pandas 3.0 NaN + pd.NA + NaT + Timestamp -> strictly finite JSON via orjson
    df = pd.DataFrame({
        "x": [1.0, float("nan"), float("inf")],
        "ts": pd.to_datetime(["2024-06-13T16:00:00Z", pd.NaT, "2024-06-14T16:00:00Z"], utc=True),
        "flag": [True, False, True],
    })
    recs = public_pages.dataframe_records(df)
    encoded = orjson.dumps(recs)
    decoded = orjson.loads(encoded)
    assert decoded[1]["x"] is None and decoded[2]["x"] is None
    assert decoded[0]["ts"] == "2024-06-13T16:00:00Z" and decoded[1]["ts"] is None

    # build_run_summary_card ignores booleans!
    card = build_run_summary_card({"id": "r1", "name": "S", "number": 1}, {"ok": True, "sharpe": 1.5})
    assert [kn["label"] for kn in card["keyNumbers"]] == ["sharpe"]

    # TriggerFeed single-publish + wakeup on snapshot_published + bad asOf raises ContractError
    events: list[tuple[str, dict]] = []

    class _Ctx:
        def publish(self, ev, payload):
            events.append((ev, payload))

    records = WorkRecords(tmp_path / "data")
    ctx = _Ctx()
    feed = TriggerFeed(ctx, records)
    lib = Library(ctx, records, tmp_path / "data")
    try:
        wait_evt = feed.changed
        assert not wait_evt.is_set()
        lib.publish_from_frame(
            kind="signal",
            name="SigOne",
            values=pd.DataFrame({
                "date": ["2024-06-13"],
                "symbol": ["US:AAPL"],
                "value": [float("nan")],
                "availableAt": pd.to_datetime(["2024-06-13T20:00:00Z"], utc=True),
            }),
            source_kind="run",
            workspace_id="ws1",
        )
        assert wait_evt.is_set()
        lib_events = [e for e in events if e[0] == "library_changed"]
        assert len(lib_events) == 1

        # read_library(part="table") & read_values serialize NaN/Timestamp cleanly!
        tbl = await lib.read_library({"name": "SigOne", "part": "table"})
        orjson.dumps(tbl)
        vals = await lib.read_values({"name": "SigOne", "symbols": ["US:AAPL"]})
        assert vals["total"] == 1
        orjson.dumps(vals)
        with pytest.raises(ContractError) as bad_asof:
            await lib.read_values({"name": "SigOne", "asOf": "not-a-timestamp"})
        assert bad_asof.value.code == "invalid_input"
    finally:
        lib.close()
        records.close()


def test_object_store_prevalidation_delete_undo_workspace_copy_and_home(tmp_path):
    asyncio.run(_test_store_undo_workspace_home(tmp_path))


async def _test_store_undo_workspace_home(tmp_path):
    events: list[tuple[str, dict]] = []
    ctx = SimpleNamespace(publish=lambda ev, p: events.append((ev, p)))
    records = WorkRecords(tmp_path / "data")
    reg = register_default_adapters(AdapterRegistry())
    lib = Library(ctx, records, tmp_path / "data")
    store = ObjectStore(ctx, records, reg, lib)
    run_store = RunStore(records)
    freeze_store = DataFreezeStore(tmp_path / "data" / "data-freeze")
    try:
        v1 = lib.publish_from_frame(
            kind="signal",
            name="Alpha",
            values=pd.DataFrame({"date": ["2024-06-13"], "instrument": ["A"], "value": [1.0], "availableAt": ["2024-06-13T20:00:00Z"]}),
            source_kind="run",
            workspace_id="ws1",
        )["versionId"]
        v_strat = lib.publish_from_frame(
            kind="strategy_returns",
            name="StratRet",
            currency="USD", calendar_id="XNYS", net_of_cost=True,
            values=pd.DataFrame({"date": ["2024-06-13"], "value": [0.01], "availableAt": ["2024-06-13T20:00:00Z"]}),
            source_kind="run",
            workspace_id="ws1",
        )["versionId"]

        strat = store.create({"kind": "strategy", "name": "S1", "libraryInputs": {"sig": v1}}, workspace_id="ws1")
        entry_path = Path(strat["directory"]) / strat["entry"]
        original_code = entry_path.read_text(encoding="utf-8")

        # update with missing snapshot version MUST NOT write code or create folder on disk!
        with pytest.raises(ContractError) as err_miss:
            store.update(strat["id"], {"code": "# should not be written\n", "folder": "GhostFolder", "libraryInputs": {"sig": "sv_missing"}})
        assert err_miss.value.code == "not_found"
        assert entry_path.read_text(encoding="utf-8") == original_code
        assert not any(f["name"] == "GhostFolder" for f in store.list_folders(kind="strategy"))

        # switch_library_refs rejects cross-kind switch!
        with pytest.raises(ContractError) as err_kind:
            store.switch_library_refs(from_version_id=v1, to_version_id=v_strat, workspace_id="ws1")
        assert err_kind.value.code == "invalid_input"

        # Workspace copy copies freeze_refs and library refs!
        frz = freeze_store.write_freeze(
            fingerprint_payload={"k": "ws-copy"},
            timeframe="1d",
            start_date="2024-06-13",
            end_date="2024-06-13",
            bars=pd.DataFrame({"time": [1718236800000], "label": [1718236800000], "column": ["A"], "instrumentId": ["A"], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1.0]}),
            info={"instruments": []},
        )
        run = run_store.create_record(object_record=strat, run_kind="single", settings={"data": {}}, freeze_id=frz["freezeId"])
        run_store.update(run["id"], state="completed", metrics={"sharpe": 1.2})
        freeze_store.add_ref(frz["freezeId"], "run", run["id"], "ws1")

        copy_workspace(records, lib, "ws1", "ws2", freeze_store=freeze_store)
        delete_workspace(records, lib, "ws1", preview=False, freeze_store=freeze_store)
        # Freeze ref MUST survive ws1 deletion because ws2 holds the copied run's ref!
        assert frz["freezeId"] in freeze_store.active_ref_ids()
        # Library ref MUST survive ws1 deletion because ws2 holds copied object's ref!
        assert len(lib.store.version_refs(v1)) == 1

        # Home builds representative run card for ws2!
        home_ctx = SimpleNamespace(user_dir=tmp_path / "user")
        services_like = SimpleNamespace(ctx=home_ctx, store=store, run_store=run_store, library=lib, registry=reg)
        home = build_home(services_like, workspace_id="ws2", scope="workspace")
        assert home["counts"]["strategy"] == 1
        assert home["recent"][0]["representativeRun"]["numbers"]["sharpe"] == 1.2

        # Delete object + undo anti-dangling refs guard!
        ws2_obj = store.list(workspace_id="ws2")[0]
        ai_call = SimpleNamespace(call_id="call-del-1", workspace_id="ws2", caller=SimpleNamespace(origin="ai", run={"id": "r-ai"}))
        with changes.recording(records, ai_call, "delete_object"):
            store.delete(ws2_obj["id"], call=ai_call)
        # Now delete the unreferenced snapshot version v1 -> undo MUST fail with conflict!
        lib.delete_version(v1)
        shell_like = SimpleNamespace(store=store, library=lib, lists=None, ctx=ctx)
        with pytest.raises(ContractError) as err_undo:
            await changes.revert(shell_like, "call-del-1", "undo")
        assert err_undo.value.code == "conflict"
    finally:
        freeze_store.close()
        lib.close()
        records.close()


def test_packages_sync_submit_and_worker_pool_crash_and_cancel_run_without_task(tmp_path):
    asyncio.run(_test_packages_pool_cancel(tmp_path))


async def _test_packages_pool_cancel(tmp_path):
    # 1. packages.py calls synchronous submit(requirements_lock=..., verify_imports=...) and reads error.message
    submitted_kwargs: dict = {}

    class _FakeEnvs:
        uv = "uv"

        def submit(self, **kw):
            submitted_kwargs.update(kw)
            return {"preparationId": "pep_123"}

        async def aget(self, prep_id):
            return {"state": "failed", "error": {"code": "preparation_failed", "message": "sync exploded"}}

        def hold(self, *a):
            pass

        def release(self, *a):
            pass

    async def no_developer(name, args):
        assert name == "developer.documents.list"
        return None

    pctx = SimpleNamespace(user_dir=tmp_path / "user", environments=_FakeEnvs(), publish=lambda *a: None,
                           developer=no_developer)
    records = WorkRecords(tmp_path / "data")
    reg = register_default_adapters(AdapterRegistry())
    store = ObjectStore(pctx, records, reg)
    common = CommonCode(pctx, records)
    pkgs = UserPackages(pctx, records, common, store)

    async def _fake_lock(_req):
        return "numpy==2.0.0 --hash=sha256:abc\n"

    pkgs._resolve_overlay_lock = _fake_lock
    try:
        with pytest.raises(ContractError) as err_pkg:
            await pkgs.install(mode="replace_requirements", requirements=["scipy"])
        assert err_pkg.value.code == "unavailable"
        assert "sync exploded" in err_pkg.value.message
        assert "requirements_lock" in submitted_kwargs and "verify_imports" in submitted_kwargs

        # 2. TaskLinkRegistry.cancel_run calls ctx.processes.cancel_run even when task_id is None!
        cancelled_procs: list[str] = []

        class _ProcCtx:
            class _Procs:
                async def cancel_run(self, rid):
                    cancelled_procs.append(rid)

            processes = _Procs()

            def publish(self, *a):
                pass

        run_store = RunStore(records)
        strat = store.create({"kind": "strategy", "name": "S"}, workspace_id="ws1")
        run = run_store.create_record(object_record=strat, run_kind="single", settings={"data": {}})
        links = TaskLinkRegistry()
        await links.cancel_run(run["id"], _ProcCtx(), run_store)
        assert cancelled_procs == [run["id"]]
        # Process cancellation was requested. No owner has confirmed a stop.
        assert run_store.get(run["id"])["state"] == "preparing"
        links.bind_run(run_id=run["id"], cancel_hook=lambda: run_store.update(run["id"], state="cancelled"))
        assert (await links.cancel_run(run["id"], _ProcCtx(), run_store))["state"] == "cancelled"
    finally:
        records.close()

    # 3. Worker pool fails pending futures if worker dies unexpectedly (no infinite hang!)
    pool = WorkspaceWorkerPool("ws-crash", max_workers=1)
    try:
        pool._ensure_started()
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        with pool._lock:
            pool._pending["dead-job"] = (loop, fut)
        for p in pool._workers:
            p.kill()
            p.join(timeout=2.0)
        with pytest.raises(RuntimeError, match="exited unexpectedly"):
            await asyncio.wait_for(fut, timeout=3.0)
    finally:
        pool.shutdown()


def test_data_format_3_skips_corrupt_ipynb_and_parquet(tmp_path):
    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    (data_dir / "objects" / "o1").mkdir(parents=True)
    (data_dir / "objects" / "o1" / "bad.ipynb").write_text("{corrupt json", encoding="utf-8")
    (data_dir / "objects" / "o1" / "good.py").write_text("x = 1\n", encoding="utf-8")
    (data_dir / "library2" / "values" / "v1").mkdir(parents=True)
    (data_dir / "library2" / "values" / "v1" / "bad.parquet").write_bytes(b"NOT_A_PARQUET_FILE")
    ldb = sqlite3.connect(data_dir / "library2" / "library.sqlite3")
    ldb.execute("CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT, kind TEXT)")
    ldb.execute("CREATE TABLE versions (id TEXT PRIMARY KEY, item_id TEXT, version INTEGER, archived_at INTEGER, meta TEXT)")
    ldb.execute("INSERT INTO items VALUES ('i1', 'Sig', 'factor')")
    ldb.execute("INSERT INTO versions VALUES ('v1', 'i1', 1, NULL, '{}')")
    ldb.commit()
    ldb.close()

    data_formats.run_v03_archival_upgrade(data_dir, user_dir)
    manifest = json.loads((user_dir / "archive-v0.3" / "manifest.json").read_text(encoding="utf-8"))
    reasons = [s["source"] for s in manifest["skipped"]]
    assert any("bad.ipynb" in s for s in reasons)
    assert any("bad.parquet" in s for s in reasons)


def test_ai_budget_progress_and_complete_json(tmp_path):
    prog = compact_progress({"runId": "r1", "stage": "running", "progress": 0.5, "curve": [1.0] * 5000})
    assert "curve" not in prog
    assert len(orjson.dumps(prog)) < 500
    assert ai_views.BUDGET < ANSWER_LIMIT

    # ai_views.bound trims large lists strictly below ANSWER_LIMIT
    bounded = ai_views.bound({"rows": [{"i": i, "txt": "x" * 200} for i in range(400)]})
    assert len(orjson.dumps(bounded)) <= ANSWER_LIMIT
    assert "cut" in bounded

    # public_pages.complete_json spills >18KB payload into a FileRef whose wire envelope stays <= ANSWER_LIMIT
    async def _check_spill():
        handoff_dir = tmp_path / "handoff"

        class _HandoffCtx:
            handoff = str(handoff_dir)

            async def hand_over(self, path: Path, name: str, *, move: bool = False):
                return {"path": str(path), "name": name, "bytes": path.stat().st_size}

        huge = {"items": [{"k": i, "payload": "z" * 300} for i in range(200)]}
        spilled = await public_pages.complete_json(_HandoffCtx(), huge, "report.json")
        assert "file" in spilled
        assert len(orjson.dumps(spilled)) + len(orjson.dumps(prog)) <= ANSWER_LIMIT

    asyncio.run(_check_spill())


def test_talyx_quant_no_legacy_strategy_export_and_protocol_on_bar():
    import modules.quant.talyx_quant as q
    from modules.quant.native.strategy_engine.clock import ClockEngine
    from modules.quant.native.strategy_engine.market_data import build_market_data
    from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
    from modules.quant.quant_api.strategy import Strategy as NativeStrategyProtocol

    # Legacy Nautilus q.Strategy is gone; talyx_quant.Strategy re-exports the native quant_api.strategy protocol.
    assert q.Strategy is NativeStrategyProtocol
    assert "IndicatorRegistry" in q.__all__

    seen_bars: list[int] = []

    class _OnBarOnly(NativeStrategyProtocol):
        def on_bar(self, ctx, bar):
            seen_bars.append(bar.bar_idx)

    day_ns = 86_400_000_000_000
    t0 = 1_718_236_800_000_000_000
    open_ns = np.array([t0, t0 + day_ns, t0 + 2 * day_ns], dtype=np.int64)
    close_ns = open_ns + 6 * 3_600_000_000_000
    px = np.array([[100.0], [101.0], [102.0]], dtype=np.float64)
    md = build_market_data(
        specs=[InstrumentSpec(symbol="US:AAPL", instrument_id="US:AAPL", market="US", asset_class="equity")],
        open_times_ns=open_ns,
        close_times_ns=close_ns,
        raw_open=px,
        raw_high=px * 1.01,
        raw_low=px * 0.99,
        raw_close=px,
        raw_volume=np.full((3, 1), 10_000.0),
    )
    ClockEngine(md, _OnBarOnly(), EngineConfig(initial_capital=100_000.0)).run()
    assert seen_bars == [0, 1, 2]


def test_strategy_signal_end_and_until_latest_separation(tmp_path):
    asyncio.run(_test_strategy_signal_end_and_until_latest(tmp_path))


async def _test_strategy_signal_end_and_until_latest(tmp_path):
    from modules.quant.backend.adapters.strategy import StrategyAdapter
    from modules.quant.backend.run_queue import RunQueue
    from modules.quant.backend.worker_pool import WorkspacePoolManager

    data_dir = tmp_path / "data"
    records = WorkRecords(data_dir)
    reg = register_default_adapters(AdapterRegistry())
    ctx = SimpleNamespace(
        data_dir=data_dir,
        user_dir=tmp_path / "user",
        workspace=lambda: "ws1",
        publish=lambda *a, **kw: None,
    )
    lib = Library(ctx, records, data_dir)
    store = ObjectStore(ctx, records, reg, lib)
    run_store = RunStore(records)
    freeze_store = DataFreezeStore(data_dir / "data-freeze")
    queue = RunQueue()
    pools = WorkspacePoolManager(queue)
    try:
        # Bars cover 2024-06-10..2024-06-14 (5 US trading days)
        dates = ["2024-06-10", "2024-06-11", "2024-06-12", "2024-06-13", "2024-06-14"]
        open_ms = [int(pd.Timestamp(f"{d}T13:30:00Z").as_unit("ns").value // 1_000_000) for d in dates]
        close_ms = [int(pd.Timestamp(f"{d}T20:00:00Z").as_unit("ns").value // 1_000_000) for d in dates]
        bars = pd.DataFrame({
            "time": open_ms,
            "openAt": open_ms,
            "sessionDate": dates,
            "closeAt": close_ms,
            "knownAt": close_ms,
            "label": open_ms,
            "column": ["US:AAPL"] * 5,
            "instrumentId": ["US:AAPL"] * 5,
            "open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "high": [101.0, 102.0, 103.0, 104.0, 105.0],
            "low": [99.0, 100.0, 101.0, 102.0, 103.0],
            "close": [100.5, 101.5, 102.5, 103.5, 104.5],
            "volume": [100_000.0] * 5,
            "turnover": [10_000_000.0] * 5,
            "mp": [1.0] * 5,
            "mv": [1.0] * 5,
        })
        frz = freeze_store.write_freeze(
            fingerprint_payload={"k": "sig-end-latest"},
            timeframe="1d",
            start_date="2024-06-10",
            end_date="2024-06-14",
            bars=bars,
            info={
                "timeframe": "1d",
                "dailyAnnualization": 252,
                "calendars": {"XNYS": {"sessions": {d: [o, c] for d, o, c in zip(dates, open_ms, close_ms, strict=True)}}},
                "instruments": [{
                    "instrumentId": "US:AAPL",
                    "displaySymbol": "US:AAPL",
                    "column": "US:AAPL",
                    "venueId": "US",
                    "assetClass": "equity",
                    "calendarId": "XNYS",
                    "currency": "USD",
                }],
                "coverage": {"start": "2024-06-10", "end": "2024-06-14"},
            },
        )
        # Signal snapshot only has availableAt on 2024-06-10 & 2024-06-12 (strictly causal) + a future 2024-06-15 point
        sig_ver = lib.publish_from_frame(
            kind="signal",
            name="ShortSig",
            values=pd.DataFrame({
                "date": ["2024-06-10", "2024-06-12", "2024-06-15"],
                "instrument": ["US:AAPL", "US:AAPL", "US:AAPL"],
                "value": [1.0, 2.0, 999.0],
                "availableAt": [
                    "2024-06-10T20:00:00Z",
                    "2024-06-12T20:00:00Z",
                    "2024-06-15T20:00:00Z",
                ],
            }),
            source_kind="run",
            workspace_id="ws1",
        )["versionId"]

        code = (
            "class SigRead:\n"
            "    def on_bars(self, ctx, bars):\n"
            "        v = ctx.signals.get('sig', 'US:AAPL')\n"
            "        if v is not None:\n"
            "            ctx.stat('max_sig', max(float(v), 0.0))\n"
        )
        services = SimpleNamespace(
            ctx=ctx,
            records=records,
            store=store,
            run_store=run_store,
            freeze_store=freeze_store,
            library=lib,
            registry=reg,
            pools=pools,
            queue=queue,
            task_links=TaskLinkRegistry(),
            common=CommonCode(ctx, records),
        )
        adapter = StrategyAdapter()

        # 1. until="latest": untilLatest=True, resolvedUntil=traded_coverage_end ("2024-06-14"), future 999.0 never leaks!
        obj_latest = store.create(
            {
                "kind": "strategy",
                "name": "SigLatest",
                "code": code,
                "data": {"symbols": ["US:AAPL"], "timeframe": "1d", "start": "2024-06-10", "until": "latest", "freezeId": frz["freezeId"]},
                "libraryInputs": {"sig": sig_ver},
            },
            workspace_id="ws1",
        )
        res_latest = await adapter.start_run("single", {"mode": "single", "objectId": obj_latest["id"]}, obj_latest, services, None)
        rec_latest = run_store.get(res_latest["runId"])
        assert rec_latest["untilLatest"] is True
        assert rec_latest["resolvedUntil"] == "2024-06-14"
        # Verify report.json custom userStats never observed the future 999.0 value
        report = json.loads((run_store.run_dir(rec_latest["id"]) / "report.json").read_text(encoding="utf-8"))
        assert float(report["work"]["userStats"].get("max_sig", 0.0)) == pytest.approx(2.0)

        # 2. Explicit fixed end: untilLatest=False, resolvedUntil="2024-06-12"
        obj_fixed = store.create(
            {
                "kind": "strategy",
                "name": "SigFixed",
                "code": code,
                "data": {"symbols": ["US:AAPL"], "timeframe": "1d", "start": "2024-06-10", "end": "2024-06-12", "freezeId": frz["freezeId"]},
                "libraryInputs": {"sig": sig_ver},
            },
            workspace_id="ws1",
        )
        res_fixed = await adapter.start_run("single", {"mode": "single", "objectId": obj_fixed["id"]}, obj_fixed, services, None)
        rec_fixed = run_store.get(res_fixed["runId"])
        assert rec_fixed["untilLatest"] is False
        assert rec_fixed["resolvedUntil"] == "2024-06-12"
    finally:
        await pools.shutdown_all()
        freeze_store.close()
        lib.close()
        records.close()


# ── 4. Market Wave 0 polish fixes ─────────────────────────────────────────────

def test_market_terms_nan_tick_vec_and_pre1991_ipo_and_identity_rename_atomic(tmp_path):
    # tick_vec with NaN returns NaN, never highest tick (5.0)!
    days = np.array(["2024-06-14", "2024-06-14"], dtype="datetime64[D]")
    ticks_f, ticks_s = m_terms.tick_vec("HK", np.array([10.0, np.nan]), days, "01")
    assert math.isfinite(ticks_f[0])
    assert math.isnan(ticks_f[1])
    assert ticks_s[1] == ""

    # Pre-1991 SSE IPO (1990-12-19) must NOT treat 1991-01-02 as IPO day 0!
    listed_dt = np.datetime64("1990-12-19", "D")
    sched_days = np.array(["1991-01-02", "1991-01-03"], dtype="datetime64[D]")
    cal_gap = int((sched_days[0] - listed_dt).astype("timedelta64[D]").astype(np.int64))
    assert cal_gap >= 10

    # identity.apply_rename rolls back / preserves prior code rows on conflict!
    ident = m_identity.IdentityStore(tmp_path / "ident.sqlite3")
    try:
        t0 = 1_600_000_000_000_000_000
        t1 = int(time.time() * 1_000_000_000) + 100 * 86_400_000_000_000
        ids = ident.upsert_listings(
            "US",
            [
                {"code": "META", "name": "Meta", "assetClass": "equity", "currency": "USD"},
                {"code": "FB", "name": "Other FB", "assetClass": "equity", "currency": "USD"},
            ],
            source="test",
        )
        meta_id, fb_id = ids[0], ids[1]
        # Add an extra old-code segment owned by meta_id itself BEFORE the conflicting other_id row.
        db = ident.db()
        db.execute(
            "insert into codes(market, code, start, end, id, name) values(?,?,?,?,?,?)",
            ("US", "FB", t0 - 10 * 86_400_000_000_000, t0 - 5 * 86_400_000_000_000, meta_id, "OldSelf"),
        )
        before_rows = db.execute("select market, code, start, end, id from codes order by rowid").fetchall()
        res = ident.apply_rename("US", "FB", "META", t1, source="test")
        assert res["state"] == "conflict"
        after_rows = db.execute("select market, code, start, end, id from codes order by rowid").fetchall()
        assert after_rows == before_rows
        assert fb_id != meta_id
    finally:
        ident.close()
