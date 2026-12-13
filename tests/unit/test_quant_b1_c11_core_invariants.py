"""B1 C11 & shared foundation tests: A12 Parquet export, pandas 3.0 tables, untilLatest,
undo anti-dangling-refs, workspace-isolated shared_memory pool,
data_format(3) archival/idempotency, freeze E6 & GC, chart non-stock normalization,
packages host .venv, DomainAdapter single-track, task cancellation, and host/ai summaryPaths.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import time
from multiprocessing import shared_memory
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from host.ai import ANSWER_LIMIT, summary_paths
from modules.quant.backend import changes, data_formats, public_pages, run_flow
from modules.quant.backend.adapters import register_default_adapters
from modules.quant.backend.chart_layers import resolve_chart_adjustment
from modules.quant.backend.common_code import CommonCode
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.library import Library
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.packages import UserPackages
from modules.quant.backend.result_tables import read_result_table
from modules.quant.backend.run_queue import RunQueue
from modules.quant.backend.run_store import RunStore, TaskLinkRegistry, compact_progress
from modules.quant.backend.strategy_chart_layer import build_strategy_chart_layer
from modules.quant.backend.triggers import TriggerFeed
from modules.quant.backend.work_records import WorkRecords
from modules.quant.backend.worker_pool import WorkspacePoolManager, load_user_module


# Helper top-level function importable by spawned multiprocessing worker processes.
def _pool_sum_worker(payload: dict, arrays: dict) -> dict:
    delay = float(payload.get("sleep", 0.0))
    if delay > 0:
        time.sleep(delay)
    arr = arrays["prices"]
    return {"sum": float(np.sum(arr)), "tag": payload.get("tag")}


# ── A12 public_pages Parquet export & exception preservation ───────────────────

def test_c11_a12_public_pages_empty_dict_parquet_and_exception_preservation(tmp_path):
    asyncio.run(_test_c11_a12(tmp_path))


async def _test_c11_a12(tmp_path):
    handoff = tmp_path / "handoff"
    handoff.mkdir()

    class _Ctx:
        def __init__(self, fail_hand_over: bool = False):
            self.handoff = handoff
            self.fail_hand_over = fail_hand_over

        async def hand_over(self, path: Path, name: str, *, move: bool = False) -> dict:
            if self.fail_hand_over:
                raise RuntimeError("boom_original_error")
            dst = handoff / name
            dst.write_bytes(path.read_bytes())
            if move:
                path.unlink(missing_ok=True)
            return {"path": str(dst), "sha256": "0" * 64, "bytes": dst.stat().st_size}

    rows = [
        {"id": 1, "bound": {}, "meta": {"a": 1}},
        {"id": 2, "bound": {"min": 0, "max": 10}, "meta": None},
    ]
    res = await public_pages.table(_Ctx(), rows, {"format": "file"})
    out_df = pd.read_parquet(res["file"]["path"])
    assert list(out_df["bound"]) == ["{}", '{"max": 10, "min": 0}']

    # Original exception MUST NOT be swallowed even if unlink fails in finally.
    failing_ctx = _Ctx(fail_hand_over=True)
    with pytest.raises(RuntimeError, match="boom_original_error"):
        await public_pages.table(failing_ctx, rows, {"format": "file"})


# ── pandas 3.0 result_tables.py regression ───────────────────────────────────

def test_c11_result_tables_pandas3_datetime64_us_and_date_unit_ns(tmp_path):
    path = tmp_path / "us_table.parquet"
    df = pd.DataFrame({
        "date": pd.to_datetime(["2024-06-14T07:00:00.123456Z", "2024-06-15T07:00:00Z"], format="ISO8601", utc=True),
        "score": [0.42, 0.84],
    })
    assert str(df["date"].dtype) == "datetime64[us, UTC]"
    df.to_parquet(path, index=False)

    exact = read_result_table(path, {"observation": "2024-06-14T15:00:00.123456+08:00"})
    assert exact["total"] == 1
    assert exact["rows"][0]["date"] == "2024-06-14T07:00:00.123456Z"
    assert exact["rows"][0]["score"] == 0.42

    ranged = read_result_table(
        path,
        {"filters": [{"column": "date", "operator": "gte", "value": "2024-06-15T00:00:00Z"}]},
    )
    assert ranged["total"] == 1 and ranged["rows"][0]["score"] == 0.84


# ── untilLatest vs resolvedUntil + concurrent (runId, cell) lock ─────────────

def test_c11_until_latest_separation(tmp_path):
    records = WorkRecords(tmp_path)
    try:
        run_store = RunStore(records)
        obj = {"id": "str_1", "kind": "strategy", "name": "MA", "workspaceId": "ws1"}
        r_latest = run_store.create_record(
            object_record=obj,
            run_kind="single",
            settings={"data": {"start": "2024-01-01", "until": "latest"}},
            traded_coverage_end="2024-06-14",
        )
        assert r_latest["untilLatest"] is True
        assert r_latest["resolvedUntil"] == "2024-06-14"

        r_fixed = run_store.create_record(
            object_record=obj,
            run_kind="single",
            settings={"data": {"start": "2024-01-01", "end": "2024-05-01"}},
            traded_coverage_end="2024-06-14",
        )
        assert r_fixed["untilLatest"] is False
        assert r_fixed["resolvedUntil"] == "2024-05-01"

    finally:
        records.close()


# ── delete_object backup + changes.listed kind='deleted' + undo dangling refs ─

def test_c11_undo_delete_object_and_switch_refs_dangling_conflict(tmp_path):
    asyncio.run(_test_c11_undo(tmp_path))


async def _test_c11_undo(tmp_path):
    class _Ctx:
        def __init__(self):
            self.events = []

        def publish(self, event, payload):
            self.events.append((event, payload))

        async def call(self, name, payload, *, workspace=None):
            return []

    ctx = _Ctx()
    records = WorkRecords(tmp_path)
    lib = Library(ctx, records, tmp_path)
    reg = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, reg, lib)
    app = SimpleNamespace(store=store, library=lib, lists=None)
    try:
        df = pd.DataFrame({
            "date": ["2024-06-14"],
            "instrument": ["vi2_" + "a" * 32],
            "field": ["value"],
            "value": [1.0],
            "availableAt": ["2024-06-14T07:00:00Z"],
        })
        v1 = lib.publish_from_frame(kind="signal", name="sig_x", values=df, source_kind="run", workspace_id="ws1")
        v2 = lib.publish_from_frame(kind="signal", item_id=v1["itemId"], values=df, source_kind="run", workspace_id="ws1")

        # Create strategy referencing v1.
        strat = store.create(
            {"kind": "strategy", "name": "MyStrat", "libraryInputs": {"alpha": v1["versionId"]}, "code": "# v1 code\n"},
            workspace_id="ws1",
        )
        assert len(lib.store.version_refs(v1["versionId"])) == 1

        # 1) switch_refs v1 -> v2 under non-user call, physically delete v1, then undo -> conflict!
        call_sw = SimpleNamespace(call_id="call-switch", workspace_id="ws1", caller=SimpleNamespace(origin="agent", run=None))
        with changes.recording(records, call_sw, "manage_library"):
            store.switch_library_refs(
                from_version_id=v1["versionId"],
                to_version_id=v2["versionId"],
                workspace_id="ws1",
                call=call_sw,
            )
        assert lib.store.version_refs(v1["versionId"]) == []
        lib.delete_version(v1["versionId"])  # physically delete v1 (0 refs)

        with pytest.raises(ContractError) as err_sw:
            await changes.revert(app, "call-switch", "undo")
        assert err_sw.value.code == "conflict"
        assert v1["versionId"] in err_sw.value.details["missingVersionIds"]
        # Zero dangling refs written!
        assert lib.store.owner_refs(strat["id"])[0]["versionId"] == v2["versionId"]

        # 2) delete_object backs up source dir and changes.listed returns kind='deleted'.
        call_del = SimpleNamespace(call_id="call-del", workspace_id="ws1", caller=SimpleNamespace(origin="agent", run=None))
        with changes.recording(records, call_del, "delete_object"):
            store.delete(strat["id"], call=call_del)
        assert (tmp_path / "change-sources" / "call-del" / strat["id"] / "strategy.py").is_file()
        listed = await changes.listed(app, ["call-del"], None)
        assert any(item["callId"] == "call-del" and item["kind"] == "deleted" for item in listed)

        # Physically delete v2 now that strat was deleted -> undo delete_object MUST raise conflict & write 0 dangling refs!
        lib.delete_version(v2["versionId"])
        with pytest.raises(ContractError) as err_del:
            await changes.revert(app, "call-del", "undo")
        assert err_del.value.code == "conflict"
        assert v2["versionId"] in err_del.value.details["missingVersionIds"]
        assert lib.store.owner_refs(strat["id"]) == []
    finally:
        lib.close()
        records.close()


# ── Workspace-isolated shared_memory pool + safe reload ──────────────────────

def test_c11_workspace_isolated_pool_shutdown_5s_zero_leak_and_reload(tmp_path):
    asyncio.run(_test_c11_pool(tmp_path))


async def _test_c11_pool(tmp_path):
    q = RunQueue(memory=16 * 1024**3, cpus=4)
    mgr = WorkspacePoolManager(q, default_workers=1)
    try:
        pool_a = mgr.pool_for("ws-a")
        pool_b = mgr.pool_for("ws-b")

        blocks_a = pool_a.create_shared_arrays({"prices": np.arange(100, dtype=np.float64)})
        blocks_b = pool_b.create_shared_arrays({"prices": np.ones(50, dtype=np.float64) * 2.0})
        shm_name_a = blocks_a["prices"].name

        # Warm both pools.
        res_a = await pool_a.submit(__name__, "_pool_sum_worker", {"tag": "a"}, shared_blocks=blocks_a)
        res_b = await pool_b.submit(__name__, "_pool_sum_worker", {"tag": "b"}, shared_blocks=blocks_b)
        assert res_a["sum"] == pytest.approx(4950.0)
        assert res_b["sum"] == pytest.approx(100.0)

        # Start slow work in ws-a, then shut down ws-a -> must finish in <= 5 s, unlink shm, NOT affect ws-b!
        slow_task = asyncio.create_task(
            pool_a.submit(__name__, "_pool_sum_worker", {"tag": "slow", "sleep": 10.0}, shared_blocks=blocks_a)
        )
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        await mgr.shutdown_workspace("ws-a", timeout_s=4.0)
        elapsed = time.monotonic() - t0
        assert elapsed <= 5.0
        assert pool_a.alive_pids() == []
        assert pool_a.active_block_names() == []
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await slow_task

        # Verify zero SharedMemory leak for ws-a.
        with pytest.raises(FileNotFoundError):
            leaked = shared_memory.SharedMemory(name=shm_name_a)
            leaked.close()

        # Verify ws-b is completely unaffected and still runs cleanly!
        res_b2 = await pool_b.submit(__name__, "_pool_sum_worker", {"tag": "b2"}, shared_blocks=blocks_b)
        assert res_b2["sum"] == pytest.approx(100.0) and res_b2["tag"] == "b2"
    finally:
        await mgr.shutdown_all()

    # Verify load_user_module avoids stale sys.modules caching across edits.
    user_py = tmp_path / "user_strat.py"
    user_py.write_text("VALUE = 1\n", encoding="utf-8")
    mod1 = load_user_module(user_py)
    assert mod1.VALUE == 1
    user_py.write_text("VALUE = 99\n", encoding="utf-8")
    mod2 = load_user_module(user_py)
    assert mod2.VALUE == 99


# ── host/ai.py summaryPaths + 20,000 char budget ─────────────────────────────

def test_c11_host_ai_summary_paths_and_progress_budget():
    contract = json.loads(Path("modules/quant/public/contract.json").read_text(encoding="utf-8"))
    defs = contract["$defs"]
    for action_name in ("start_run", "analyze_run", "read_run", "publish_snapshot"):
        paths = list(dict.fromkeys(summary_paths(contract["actions"][action_name]["output"], defs)))
        assert ("summary",) in paths, f"{action_name} missing top-level Summary in summaryPaths"

    # compact_progress drops curves/arrays and stays well under 500 bytes (progress+result <= 20,000 chars).
    prog = compact_progress({
        "runId": "run-1234",
        "number": 7,
        "stage": "sweep",
        "progress": 0.5,
        "done": 50,
        "total": 100,
        "equityCurve": [1.0] * 10000,
    })
    assert "equityCurve" not in prog
    encoded = json.dumps(prog)
    assert len(encoded) < 500
    assert len(encoded) + 18_000 <= ANSWER_LIMIT


# ── data_format(3) realistic v0.3.4 fixture archival & idempotent rerun ──────

def test_c11_data_format_3_archival_corrupt_skip_and_idempotency(tmp_path):
    asyncio.run(_test_c11_data_format_3(tmp_path))


async def _test_c11_data_format_3(tmp_path):
    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    data_dir.mkdir()
    user_dir.mkdir()

    # Create all 13 legacy dirs.
    for name in data_formats.LEGACY_DATA_DIRS:
        (data_dir / name).mkdir(parents=True, exist_ok=True)

    # Populate realistic v0.3.4 objects: .py, .ipynb, SQLite-only formula factor, and corrupt JSON row + preserved qlist.
    strat_dir = data_dir / "objects" / "obj-strat"
    strat_dir.mkdir(parents=True)
    (strat_dir / "strategy.py").write_text("print('my strategy')\n", encoding="utf-8")

    nb_dir = data_dir / "objects" / "obj-nb"
    nb_dir.mkdir(parents=True)
    (nb_dir / "notebook.ipynb").write_text('{"cells":[],"nbformat":4,"nbformat_minor":5}', encoding="utf-8")

    wdb = sqlite3.connect(data_dir / "work-records.sqlite3")
    wdb.execute("CREATE TABLE records (kind TEXT, id TEXT, content TEXT, PRIMARY KEY(kind, id))")
    wdb.execute(
        "INSERT INTO records VALUES (?,?,?)",
        ("qobject", "obj-strat", json.dumps({"id": "obj-strat", "kind": "strategy", "name": "Alpha Strat", "directory": str(strat_dir)})),
    )
    wdb.execute(
        "INSERT INTO records VALUES (?,?,?)",
        ("qobject", "obj-nb", json.dumps({"id": "obj-nb", "kind": "notebook", "name": "My Research", "directory": str(nb_dir)})),
    )
    wdb.execute(
        "INSERT INTO records VALUES (?,?,?)",
        ("qobject", "obj-formula", json.dumps({"id": "obj-formula", "kind": "factor", "name": "Mom20", "settings": {"formula": "Ref($close, 20)"}})),
    )
    wdb.execute("INSERT INTO records VALUES (?,?,?)", ("qobject", "obj-corrupt", "{not valid json"))
    wdb.execute(
        "INSERT INTO records VALUES (?,?,?)",
        ("qlist", "list-1", json.dumps({"id": "list-1", "name": "Keep List", "members": []})),
    )
    wdb.commit()
    wdb.close()

    # Populate library2 with 1 active version (sharded Parquet + frozen source) and 1 archived version (excluded).
    ldb = sqlite3.connect(data_dir / "library2" / "library.sqlite3")
    ldb.execute("CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT, kind TEXT)")
    ldb.execute("CREATE TABLE versions (id TEXT PRIMARY KEY, item_id TEXT, version INTEGER, archived_at INTEGER, meta TEXT)")
    ldb.execute("INSERT INTO items VALUES ('i1', 'Alpha Signal', 'factor')")
    ldb.execute("INSERT INTO versions VALUES ('v1', 'i1', 1, NULL, '{\"note\": \"active\"}')")
    ldb.execute("INSERT INTO versions VALUES ('v2', 'i1', 2, 1700000000, '{\"note\": \"archived\"}')")
    ldb.commit()
    ldb.close()

    val_dir = data_dir / "library2" / "values" / "v1"
    val_dir.mkdir(parents=True)
    pd.DataFrame({"x": [1.0, 2.0]}).to_parquet(val_dir / "part-0.parquet")
    pd.DataFrame({"x": [3.0, 4.0]}).to_parquet(val_dir / "part-1.parquet")
    frz_dir = data_dir / "library2" / "versions" / "v1"
    frz_dir.mkdir(parents=True)
    (frz_dir / "source.py").write_text("# frozen source\n", encoding="utf-8")

    fake_ctx = SimpleNamespace(
        platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(data_dir), "userDir": str(user_dir)}))
    )
    res1 = await data_formats.archive_v03_and_reset(fake_ctx)
    assert res1["alreadyArchived"] is False

    archive_dir = user_dir / "archive-v0.3"
    manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["formatVersion"] == 3
    assert manifest["formulasCount"] == 1
    formulas = json.loads((archive_dir / "formulas.json").read_text(encoding="utf-8"))
    assert formulas[0]["formula"] == "Ref($close, 20)"
    # Active version exported with both shards + frozen source; archived version excluded!
    assert len(manifest["libraryVersions"]) == 1
    assert manifest["libraryVersions"][0]["versionId"] == "v1"
    assert any("part-0.parquet" in f for f in manifest["libraryVersions"][0]["files"])
    assert any("part-1.parquet" in f for f in manifest["libraryVersions"][0]["files"])
    assert any("source.py" in f for f in manifest["libraryVersions"][0]["files"])
    # Corrupt JSON row was recorded in skipped without aborting!
    assert any("obj-corrupt" in item["source"] for item in manifest["skipped"])

    # All 13 legacy dirs deleted!
    for name in data_formats.LEGACY_DATA_DIRS:
        assert not (data_dir / name).exists(), f"{name} should have been cleaned"

    # Legacy DB rows cleared, qlist preserved!
    wdb2 = sqlite3.connect(data_dir / "work-records.sqlite3")
    remaining = wdb2.execute("SELECT kind, id FROM records").fetchall()
    wdb2.close()
    assert remaining == [("qlist", "list-1")]

    # Simulate partial crash rerun: recreate a legacy dir while manifest.json already exists -> idempotent cleanup!
    (data_dir / "qruns").mkdir()
    (data_dir / "qruns" / "leftover.txt").write_text("stale", encoding="utf-8")
    res2 = await data_formats.archive_v03_and_reset(fake_ctx)
    assert res2["alreadyArchived"] is True
    assert not (data_dir / "qruns").exists()
    assert (archive_dir / "manifest.json").is_file()
    assert data_formats.legacy_archive_info(user_dir)["hasLegacyArchive"] is True


# ── Freeze Layer E6 order + lease GC + Chart non-stock + Packages + Tasks ────

def test_b1_freeze_e6_ordering_and_lease_gc(tmp_path):
    asyncio.run(_test_b1_freeze(tmp_path))


async def _test_b1_freeze(tmp_path):
    call_order: list[str] = []

    class _FreezeCtx:
        def __init__(self):
            self.handoff = tmp_path / "handoff"
            self.handoff.mkdir()

        async def call(self, name: str, payload: dict):
            call_order.append(f"{name}:{payload.get('data') or (payload.get('series') or {}).get('timeframe') or ''}")
            if name == "market.instruments.get":
                return {
                    "items": [
                        {
                            "status": "found",
                            "codes": [],
                            "symbol": "US:AAPL",
                            "instrument": {
                                "instrumentId": "vi2_" + "1" * 32,
                                "displaySymbol": "US:AAPL",
                                "symbol": "AAPL",
                                "venueId": "US",
                                "identityVersion": 2,
                                "marketType": "spot",
                                "assetClass": "equity",
                                "calendarId": "XNYS",
                                "currency": "USD",
                                "adjustmentEligible": True,
                            },
                        }
                    ],
                    "nextCursor": None,
                }
            if name == "market.calendar.sessions":
                from modules.market.backend.public_actions import PublicActions

                return await PublicActions.sessions(None, payload)
            if name == "market.read_series":
                # Verify real SeriesId & TimestampNs wire schema!
                assert payload["series"]["seriesId"].startswith("vs1_")
                assert payload["series"]["capability"] == "ohlcv"
                assert payload["series"]["adjustment"] == "raw"
                assert str(payload["start"]).isdigit()
                return {
                    "instrumentId": "vi2_" + "1" * 32,
                    "seriesId": payload["series"]["seriesId"],
                    "revision": 1, "source": None, "gaps": [],
                    "range": {"start": "1718251200000000000", "end": "1718337600000000001", "bounds": "[)", "unit": "ns"},
                    "hasMoreBefore": False,
                    "nextBefore": None,
                    "columns": {
                        "time": ["1718251200000000000", "1718337600000000000"],
                        "closeTime": ["1718308800000000000", "1718395200000000000"],
                        "open": [100.0, 50.0],
                        "high": [102.0, 52.0],
                        "low": [99.0, 49.0],
                        "close": [101.0, 51.0],
                        "volume": [1000.0, 2000.0],
                        "turnover": [101000.0, 102000.0],
                    },
                }
            if name == "market.read_research":
                return {
                    "data": "factors",
                    "columns": [
                        {"name": "instrumentId"},
                        {"name": "exDate"},
                        {"name": "splitFactor"},
                        {"name": "dividendFactor"},
                        {"name": "knownAt"},
                        {"name": "basis"},
                    ],
                    "rows": [
                        ["vi2_" + "1" * 32, "2024-06-14", "2", "0.98", "2024-06-14T04:00:00Z", "computed"],
                    ],
                    "meta": [{"instrumentId": "vi2_" + "1" * 32, "revision": 1}],
                    "total": 1,
                    "nextCursor": None,
                    "unmapped": 0,
                    "note": None,
                }
            raise AssertionError(name)

        async def hand_over(self, path: Path, name: str, *, move: bool = False):
            import hashlib

            data = path.read_bytes()
            return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    store = DataFreezeStore(tmp_path / "data-freeze")
    try:
        svc = FreezeService(_FreezeCtx(), store, lists=None)
        res = await svc.freeze_bars(symbols=["US:AAPL"], timeframe="1d", start="2024-06-13", end="2024-06-14")
        # E6 invariant: read_series (daily bars) strictly precedes read_research(data='factors')!
        idx_bars = next(i for i, c in enumerate(call_order) if c.startswith("market.read_series"))
        idx_factors = next(i for i, c in enumerate(call_order) if c == "market.read_research:factors")
        assert idx_bars < idx_factors

        bars_df = pq.read_table(res["bars"]["path"]).to_pandas()
        # First bar before 2:1 split + 0.98 div has mp = 0.98/2 = 0.49, mv = 0.5; second bar has 1.0, 1.0!
        assert bars_df["mp"].tolist() == pytest.approx([0.49, 1.0])
        assert bars_df["mv"].tolist() == pytest.approx([0.5, 1.0])
        assert bars_df["turnover"].tolist() == pytest.approx([101000.0, 102000.0])

        # Lease protects freeze dir from GC even when cooldown elapsed and zero DB refs!
        fid = res["freezeId"]
        future_ms = int(time.time() * 1000) + 10_000_000
        with store.lease(fid):
            assert store.sweep_unused(cooldown_seconds=0, now_ms=future_ms) == []
            assert store.bars_path(fid).is_file()
        # Once lease released & still unreferenced, sweep removes it cleanly!
        assert fid in store.sweep_unused(cooldown_seconds=0, now_ms=future_ms)
        assert not store.freeze_dir(fid).exists()
    finally:
        store.close()


def test_b1_chart_adjustment_non_stock_normalization_and_packages_host_venv(tmp_path):
    asyncio.run(_test_b1_chart_and_packages(tmp_path))


async def _test_b1_chart_and_packages(tmp_path):
    # Non-stock defaults to raw and normalizes explicit split_dividend to raw with marker.
    assert resolve_chart_adjustment(None, "crypto") == ("raw", False, None)
    adj, norm, note = resolve_chart_adjustment("split_dividend", "crypto")
    assert adj == "raw" and norm is True and note is not None
    assert resolve_chart_adjustment(None, "equity") == ("split_dividend", False, None)

    run = {"id": "run-1", "name": "BTC", "number": 1, "objectKind": "strategy", "assetClass": "crypto", "settings": {"data": {"timeframe": "1h"}}}
    with pytest.raises(ContractError):
        await build_strategy_chart_layer(run, {"instrumentId": "missing"}, services=None)
    run["symbols"] = {"instruments": [{"instrumentId": "BTC", "symbol": "BTC", "assetClass": "crypto"}]}
    section = await build_strategy_chart_layer(run, {"chartAdjustment": "split_dividend"}, services=None)
    assert section["data"]["adjustment"] == "raw"
    assert section["data"]["adjustmentNormalized"] is True
    assert section["data"]["layer"]["adjustment"] == "raw"

    # packages.py: zero overlay packages -> point_vscode() points directly to host .venv!
    class _PkgCtx:
        def __init__(self):
            self.user_dir = tmp_path / "user"
            self.environments = SimpleNamespace(hold=lambda *a: None, release=lambda *a: None)

        async def developer(self, name, payload):
            return None

    records = WorkRecords(tmp_path / "data")
    try:
        pctx = _PkgCtx()
        common = CommonCode(pctx, records)
        reg = register_default_adapters(AdapterRegistry())
        store = ObjectStore(SimpleNamespace(publish=lambda *a: None, developer=pctx.developer), records, reg)
        nb = store.create({"kind": "notebook", "name": "NB"}, workspace_id="ws1")
        pkgs = UserPackages(pctx, records, common, store)
        interp = await pkgs.point_vscode()
        assert Path(interp).resolve() == Path(sys.executable).resolve()
        vscode_cfg = json.loads((Path(nb["directory"]) / ".vscode" / "settings.json").read_text(encoding="utf-8"))
        assert Path(vscode_cfg["python.defaultInterpreterPath"]).resolve() == Path(sys.executable).resolve()
    finally:
        records.close()


def test_b1_single_track_task_cancellation_interrupted_and_decoupled_triggers(tmp_path):
    asyncio.run(_test_b1_single_track(tmp_path))


async def _test_b1_single_track(tmp_path):
    events: list[tuple[str, dict]] = []
    cancelled_tasks: list[str] = []

    class _Ctx:
        def publish(self, event, payload):
            events.append((event, payload))

        async def call(self, name, payload, *, workspace=None):
            if name == "platform.tasks.cancel":
                cancelled_tasks.append(payload["taskId"])
                return {"cancelled": True}
            return {}

    ctx = _Ctx()
    records = WorkRecords(tmp_path)
    reg = register_default_adapters(AdapterRegistry())
    store = ObjectStore(ctx, records, reg)
    run_store = RunStore(records)
    links = TaskLinkRegistry()
    feed = TriggerFeed(ctx, records)
    try:
        # Single-track rule: fromRun rejected for strategy, allowed for notebook!
        with pytest.raises(ContractError) as err_from_run:
            store.create({"kind": "strategy", "fromRun": {"runId": "run-x"}}, workspace_id="ws1")
        assert err_from_run.value.code == "invalid_input"
        nb = store.create({"kind": "notebook", "fromRun": {"runId": "run-x"}}, workspace_id="ws1")
        assert nb["kind"] == "notebook"

        # A task cancellation acknowledgement alone cannot commit the run's terminal state.
        strat = store.create({"kind": "strategy", "name": "S"}, workspace_id="ws1")
        run = run_store.create_record(object_record=strat, run_kind="single", settings={"data": {}})
        links.bind_run(run_id=run["id"], task_id="task-999")
        await links.cancel_run(run["id"], ctx, run_store)
        assert "task-999" in cancelled_tasks
        assert run_store.get(run["id"])["state"] == "preparing"
        links.bind_run(run_id=run["id"], cancel_hook=lambda: run_store.update(run["id"], state="cancelled"))
        await links.cancel_run(run["id"], ctx, run_store)
        assert run_store.get(run["id"])["state"] == "cancelled"

        # Notebook interrupt cancels linked run_cell taskId.
        links.bind_notebook_cell(nb["id"], "task-cell-7")
        assert await links.cancel_notebook_cells(nb["id"], "ws1", ctx) == ["task-cell-7"]
        assert "task-cell-7" in cancelled_tasks

        # Decoupled trigger forwarding: snapshot_published maps to declared library_changed (never undeclared event).
        fact = records.triggers.record_snapshot_published(
            records.db,
            workspace_id="ws1",
            item={"itemId": "si_1", "name": "S1", "kind": "signal"},
            version={"versionId": "sv_1", "version": 1},
        )
        assert fact is not None
        feed.committed(fact)
        assert ("library_changed", fact["payload"]) in events
        assert all(ev != "snapshot_published" for ev, _ in events)

        # on_start interrupted marks leftover active runs as interrupted.
        active_run = run_store.create_record(object_record=strat, run_kind="single", settings={"data": {}})
        assert active_run["state"] == "preparing"
        assert run_flow.interrupted(records) == 1
        assert run_store.get(active_run["id"])["state"] == "interrupted"
    finally:
        records.close()
