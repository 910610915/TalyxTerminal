"""Comprehensive v0.4.0 Block 2A backend pipeline unit & integration tests."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError
from talyx_sdk.migration import PostImportContext

from modules.quant.backend import (
    data_formats,
    freeze_store,
    market_capture,
    market_precheck,
    migration,
    strategy_capabilities,
    strategy_compute,
    strategy_inputs,
    strategy_settings,
)
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.data_freeze import DataFreezeStore, validate_real_tick_coverage
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.run_queue import RunQueue
from modules.quant.backend.run_store import RunStore
from modules.quant.backend.signal_runs import _load_freeze_panel
from modules.quant.backend.strategy_chart_layer import (
    INLINE_MARKER_LIMIT,
    build_chart_viewport_slice,
    build_strategy_chart_layer,
)
from modules.quant.backend.work_records import WorkRecords
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.sweep import (
    estimate_tick_callbacks,
    parse_duration_ns,
    run_tick_walk_forward,
    run_walk_forward,
)
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from modules.quant.quant_api.research import ResearchData

NS_SEC = 1_000_000_000
NS_HOUR = 3_600 * NS_SEC
NS_DAY = 86_400 * NS_SEC


def _write_quote_parquet(path: Path, start_ns: int, n_ticks: int, *, step_ns: int = 10 * NS_SEC, base_px: float = 100.0) -> Path:
    times = start_ns + np.arange(n_ticks, dtype=np.int64) * step_ns
    wave = np.sin(np.linspace(0.0, 12.0, n_ticks)) * 2.0
    bid = base_px + wave
    ask = bid + 0.05
    tbl = pa.table({
        "time": pa.array(times, type=pa.int64()),
        "bid": pa.array(bid, type=pa.float64()),
        "ask": pa.array(ask, type=pa.float64()),
        "bidSize": pa.array(np.full(n_ticks, 10.0), type=pa.float64()),
        "askSize": pa.array(np.full(n_ticks, 10.0), type=pa.float64()),
    })
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, path)
    return path


# ── 1. DataFreezeStore v3 + Zero Re-hash on Read + v2 Backward Compat ────────


def test_freeze_store_v3_hardlink_fast_read_and_v2_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        # Write legacy v2 freeze
        bars = pd.DataFrame({
            "time": [1_704_067_200_000, 1_704_153_600_000],
            "openAt": [1_704_067_200_000, 1_704_153_600_000],
            "closeAt": [1_704_092_400_000, 1_704_178_800_000],
            "knownAt": [1_704_092_400_000, 1_704_178_800_000],
            "sessionDate": ["2024-01-01", "2024-01-02"],
            "label": [1_704_067_200_000, 1_704_153_600_000],
            "instrumentId": ["vi2_a", "vi2_a"],
            "column": ["US:AAPL", "US:AAPL"],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [1000.0, 1100.0],
            "turnover": [101_000.0, 112_200.0],
            "mp": [1.0, 1.0],
            "mv": [1.0, 1.0],
        })
        v2 = store.write_freeze(
            fingerprint_payload={"symbols": ["US:AAPL"]},
            timeframe="1d",
            start_date="2024-01-01",
            end_date="2024-01-02",
            bars=bars,
            info={"instruments": [{"instrumentId": "vi2_a", "column": "US:AAPL"}]},
        )
        assert v2["info"]["schemaVersion"] == 2
        v2_df, v2_info = store.read_bars(v2["freezeId"])
        assert len(v2_df) == 2 and v2_info["schemaVersion"] == 2

        # Write v3 multi-stream ns freeze with direct hardlinked quote partitions
        base_ns = 1_704_067_200 * NS_SEC
        p1 = _write_quote_parquet(tmp_path / "src" / "q1.parquet", base_ns, 50)
        p2 = _write_quote_parquet(tmp_path / "src" / "q2.parquet", base_ns + 500 * NS_SEC, 50)
        v3 = store.write_freeze_v3(
            fingerprint_payload={"symbols": ["FX:EURUSD"], "eventMode": "quotes"},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "instruments": [{"instrumentId": "vi2_fx", "column": "FX:EURUSD"}]},
            streams={
                "quotes": [
                    {"srcPath": p2, "instrumentId": "vi2_fx", "rows": 50, "startNs": base_ns + 500 * NS_SEC, "endNs": base_ns + 990 * NS_SEC},
                    {"srcPath": p1, "instrumentId": "vi2_fx", "rows": 50, "startNs": base_ns, "endNs": base_ns + 490 * NS_SEC},
                ]
            },
        )
        assert v3["info"]["schemaVersion"] == 3
        assert v3["info"]["timeUnit"] == "ns"
        # Verify hardlink into blocks/<sha256>
        part0 = v3["info"]["streams"]["quotes"][0]
        block_path = store.blocks / part0["sha256"]
        linked_path = store.freeze_dir(v3["freezeId"]) / part0["file"]
        assert block_path.is_file() and linked_path.is_file()
        assert os.stat(block_path).st_ino == os.stat(linked_path).st_ino

        # Reading v3 stream files MUST NOT re-hash full files!
        def _forbid_digest(_path):
            raise AssertionError("Must not re-hash full block file on v3 read")

        monkeypatch.setattr(freeze_store, "_file_digest", _forbid_digest)
        stream_files, info = store.read_stream_files(v3["freezeId"], "quotes", instrument_id="vi2_fx")
        assert len(stream_files) == 2
        assert stream_files[0]["startNs"] < stream_files[1]["startNs"]
        assert info["schemaVersion"] == 3
    finally:
        store.close()


# ── 2. market_capture.py 3 Bug Fixes ─────────────────────────────────────────


def test_market_capture_partitioned_quotes_footer_only_and_no_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_ns = 1_704_067_200 * NS_SEC
    day1 = _write_quote_parquet(tmp_path / "handoff" / "d1.parquet", base_ns, 30)
    day2 = _write_quote_parquet(tmp_path / "handoff" / "d2.parquet", base_ns + NS_DAY, 40)

    # Assert pq.read_table is NEVER called on partitioned quotes lacking instrumentId (zero OOM / zero crash)
    def _forbid_read_table(*args, **kwargs):
        raise AssertionError("file_inventory must inspect Parquet footer metadata, not read_table()")

    monkeypatch.setattr(pq, "read_table", _forbid_read_table)
    inv = market_capture.file_inventory(
        [
            {"path": str(day1), "content": "quotes:vi2_fx:2024-01-01", "series": ["s1"]},
            {"path": str(day2), "content": "quotes:vi2_fx:2024-01-02", "series": ["s1"]},
        ],
        series_to_instrument={"s1": "vi2_fx"},
    )
    assert inv[("quotes:vi2_fx:2024-01-01", "vi2_fx")]["rows"] == 30
    assert inv[("quotes:vi2_fx:2024-01-02", "vi2_fx")]["rows"] == 40

    # End-to-end capture_window preserves BOTH day partitions and ingests directly into DataFreezeStore.blocks
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        inst = {"instrumentId": "vi2_fx", "displaySymbol": "FX:EURUSD"}
        series = {"seriesId": "s1", "capability": "quotes", "timeframe": None, "priceBasis": "last"}

        class _FakeCtx:
            async def call(self, action, payload):
                if action == "market.read_series":
                    return {"revision": 1, "source": {"sourceId": "dukascopy"}}
                raise AssertionError(f"Unexpected call: {action}")

        async def _fake_run_task(_ctx, action, _payload, _progress=None):
            assert action == "market.export"
            return {
                "files": [
                    {"content": "quotes:vi2_fx:2024-01-02", "series": ["s1"], "rows": 40, "artifact": {"path": str(day2), "bytes": day2.stat().st_size}},
                    {"content": "quotes:vi2_fx:2024-01-01", "series": ["s1"], "rows": 30, "artifact": {"path": str(day1), "bytes": day1.stat().st_size}},
                ],
                "failures": [],
                "gaps": [],
            }

        monkeypatch.setattr(market_capture, "run_task", _fake_run_task)

        captured = asyncio.run(
            market_capture.capture_window(
                _FakeCtx(),
                {"selections": [{"instrument": inst, "series": series}], "since": base_ns // 1_000_000, "until": (base_ns + 2 * NS_DAY) // 1_000_000, "fill": "none"},
                owner="test",
                freeze_store=store,
            )
        )
        sel = captured["manifest"]["selections"][0]
        assert sel["coverage"]["exportedRows"] == 70
        assert len(sel["files"]) == 2
        assert sel["files"][0]["startNs"] < sel["files"][1]["startNs"]
        # Both files live inside DataFreezeStore.blocks (unified storage, zero runtime.keep)
        assert all(Path(f["path"]).parent == store.blocks for f in sel["files"])
    finally:
        store.close()


# ── 3. migration.py 50 MiB High-Frequency Freeze Skip + Post-Import Notice ───


def test_migration_skips_large_hf_freezes_and_warns_on_post_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "src_data"
    user_dir = tmp_path / "src_user"
    (data_dir / "objects").mkdir(parents=True)
    (user_dir / "common").mkdir(parents=True)
    store = DataFreezeStore(data_dir / "data-freeze")
    try:
        p_big = _write_quote_parquet(tmp_path / "big.parquet", 1_704_067_200 * NS_SEC, 500)
        v3 = store.write_freeze_v3(
            fingerprint_payload={"symbols": ["FX:EURUSD"], "eventMode": "quotes"},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "instruments": [{"instrumentId": "vi2_fx", "column": "FX:EURUSD"}]},
            streams={"quotes": [{"srcPath": p_big, "instrumentId": "vi2_fx", "rows": 500, "startNs": 1, "endNs": 2}]},
        )
    finally:
        store.close()

    # Lower threshold to 512 bytes for fast deterministic testing
    monkeypatch.setattr(migration, "HF_FREEZE_SKIP_BYTES", 512)
    dest = tmp_path / "export_bundle"
    skipped = migration._export_quant_files(data_dir, user_dir, dest, include_library=True)
    assert len(skipped) == 1
    assert skipped[0]["freezeId"] == v3["freezeId"]
    # info.json is preserved while large stream parquet is omitted
    exported_frz = dest / "data" / "data-freeze" / v3["freezeId"]
    assert (exported_frz / "info.json").is_file()
    assert not list(exported_frz.glob("stream-*.parquet"))

    # post_import emits clear re-fetch warning
    class _MigCtx:
        class platform:
            @staticmethod
            async def storage():
                return {"dataDir": str(dest / "data"), "userDir": str(dest / "user")}

    ctx = PostImportContext(
        sourceModuleDataDir=str(data_dir),
        sourceModuleUserDir=str(user_dir),
        includedExtras=["library_snapshots"],
        moduleMetadata={"skippedHighFreqFreezes": skipped},
    )
    part = asyncio.run(migration.post_import(_MigCtx(), ctx))
    assert any("50 MiB" in w or "skipped during migration" in w for w in part.warnings)


# ── 4. Zero .pyd Loading in Quant Main Process ───────────────────────────────


def test_quant_main_process_never_loads_rust_pyd():
    code = """
import sys
from modules.quant.backend import (
    data_formats,
    data_freeze,
    entry,
    execution,
    market_capture,
    market_precheck,
    migration,
    object_routes,
    strategy_capabilities,
    strategy_chart_layer,
    strategy_inputs,
    strategy_read,
    strategy_settings,
)
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.native.strategy_engine.native_bridge import is_rust_engine_loaded

adapter = StrategyAdapter()
strategy_settings.resolve([{"instrumentId": "vi2_us", "symbol": "US:SPY", "venueId": "US", "assetClass": "equity", "currency": "USD"}], {})
caps = strategy_capabilities.build_strategy_capabilities()
assert caps["schemaVersion"] == 1
assert not is_rust_engine_loaded(), "Rust .pyd MUST NOT be loaded in Quant main process"
assert "_talyx_quant_engine" not in sys.modules
print("OK_ZERO_PYD")
"""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, env=env, check=False)
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OK_ZERO_PYD" in proc.stdout


# ── 5. Two-Stage Paid Precheck (0 Junk Runs) + Source Depth Conflict ─────────


def test_two_stage_paid_precheck_blocks_with_402_and_zero_run_records(tmp_path: Path):
    records = WorkRecords(tmp_path)
    try:
        reg = AdapterRegistry()
        adapter = StrategyAdapter()
        reg.register(adapter)
        run_store = RunStore(records, queue=RunQueue(), packages=None, common_root=tmp_path / "common")
        (tmp_path / "common").mkdir()
        obj_store = ObjectStore(SimpleNamespace(publish=lambda *_: None), records, reg)
        obj = obj_store.create(
            {
                "kind": "strategy",
                "name": "Paid Test",
                "data": {"symbols": ["US:AAPL", "US:MSFT"], "timeframe": "1m", "since": "2024-01-01", "until": "2024-02-01"},
            },
            workspace_id="ws",
        )

        class _PaidCtx:
            def __init__(self):
                self.calls = []

            async def call(self, action, payload):
                self.calls.append((action, payload))
                assert action == "market.estimate_fetch"
                assert payload["includeCost"] is False
                return {
                    "estimatedBytes": 5_000_000,
                    "estimatedSeconds": 3.2,
                    "paidRequired": True,
                    "paidSources": ["databento"],
                    "conflicts": [],
                }

        services = SimpleNamespace(
            ctx=_PaidCtx(),
            lists=None,
            run_store=run_store,
            freeze_store=DataFreezeStore(tmp_path / "freeze"),
            library=SimpleNamespace(store=SimpleNamespace(sync_owner_refs=lambda **_: None)),
            registry=reg,
        )
        try:
            with pytest.raises(ContractError) as exc_info:
                asyncio.run(run_store.jobs.start(adapter, "single", {"mode": "single", "objectId": obj["id"]}, obj, services, None))
            err = exc_info.value
            assert err.code == "payment_required"
            assert err.execution == "not_started"
            assert err.effects == "none"
            # ZERO junk qrun records created!
            assert records.list("qrun") == []
            remedy = err.details["remedy"]
            assert remedy["action"] == "market.fetch"
            assert remedy["view"] == "market.fetch_confirm"
            assert remedy["input"]["billing"] == "paid"
            assert remedy["props"]["paidSources"] == ["databento"]
            assert err.details["paidSources"] == ["databento"]
            assert "databento" in str(err)
            # Strictly conforms to market.fetch_confirm props schema (additionalProperties: false)
            allowed_props = {"request", "requests", "freeRequests", "jobId", "sourceId", "paidSources", "title"}
            assert set(remedy["props"]) <= allowed_props
            assert ("request" in remedy["props"]) or ("requests" in remedy["props"])
        finally:
            services.freeze_store.close()
    finally:
        records.close()


def test_source_depth_conflict_interactive_vs_headless():
    class _ConflictCtx:
        async def call(self, action, payload):
            return {
                "estimatedBytes": 1000,
                "estimatedSeconds": 0.1,
                "paidRequired": False,
                "paidSources": [],
                "conflicts": [{"symbol": "US:AAPL", "preferredStart": "2022-01-01", "freeStart": "2010-01-01"}],
            }

    # Interactive caller gets structured 2-choice conflict
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(
            market_precheck.precheck_market_fetch(
                _ConflictCtx(),
                symbols=["US:AAPL"],
                data_cfg={"timeframe": "1d"},
                run_cfg={},
                object_kind="strategy",
                start="2015-01-01",
                end="2024-01-01",
                interactive=True,
            )
        )
    assert exc_info.value.code == "conflict"
    assert exc_info.value.details["code"] == "source_depth_conflict"
    assert [c["id"] for c in exc_info.value.details["choices"]] == ["shrink_start_keep_preferred", "use_deeper_free_source"]

    # Non-interactive (AI/script) proceeds with default full-depth + metadata note
    res = asyncio.run(
        market_precheck.precheck_market_fetch(
            _ConflictCtx(),
            symbols=["US:AAPL"],
            data_cfg={"timeframe": "1d"},
            run_cfg={},
            object_kind="strategy",
            start="2015-01-01",
            end="2024-01-01",
            interactive=False,
        )
    )
    assert res["paidRequired"] is False
    assert res["depthConflictNote"]


# ── 6. Real Tick Coverage Gap Interception (3 Exits) ─────────────────────────


def test_real_tick_coverage_gap_blocks_with_three_exits():
    inst = {
        "instrumentId": "vi2_" + "0" * 32,
        "identityVersion": 2,
        "venueId": "FX",
        "symbol": "FX:EURUSD",
        "displaySymbol": "FX:EURUSD",
        "assetClass": "fx",
        "marketType": "spot",
        "currency": "USD",
    }

    class _GapCtx:
        def __init__(self):
            self.payloads: list[dict[str, Any]] = []

        async def call(self, action, payload):
            assert action == "market.read_coverage"
            self.payloads.append(payload)
            assert payload["symbols"] == ["vi2_" + "0" * 32]
            assert payload["data"] == "quotes"
            return {
                "columns": [
                    {"name": "symbol"},
                    {"name": "instrumentId"},
                    {"name": "data"},
                    {"name": "local"},
                ],
                "rows": [[
                    "FX:EURUSD",
                    "vi2_" + "0" * 32,
                    "quotes",
                    {
                        "range": {
                            "start": "2024-06-01T00:00:00Z",
                            "end": "2024-12-31T23:59:59Z",
                            "bounds": "[]",
                        },
                        "rows": 5000,
                    },
                ]],
                "total": 1,
                "nextCursor": None,
            }

    gap_ctx = _GapCtx()
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(
            validate_real_tick_coverage(gap_ctx, [inst], tick_kind="quotes", start="2024-01-01", end="2024-12-31")
        )
    assert len(gap_ctx.payloads) == 1
    err = exc_info.value
    assert err.code == "no_data"
    assert err.details["code"] == "tick_coverage_gap"
    assert err.details["suggestedStart"] == "2024-06-01"
    assert [e["id"] for e in err.details["exits"]] == [
        "fill_missing_ticks",
        "shrink_start",
        "switch_to_bars_or_magnifier",
    ]

    # Intrabar='tick' on bars MUST also invoke validate_real_tick_coverage in StrategyAdapter.prepare()
    adapter = StrategyAdapter()

    class _FakeFreezeSvc:
        async def _universe(self, symbols, list_id, index, window):
            return [inst], None

    prep_services = SimpleNamespace(ctx=gap_ctx, freeze=_FakeFreezeSvc())
    bar_intrabar_tick_run = {
        "settings": {
            "data": {"symbols": ["FX:EURUSD"], "timeframe": "1m", "start": "2024-01-01", "end": "2024-12-31"},
            "run": {"eventMode": "bars", "intrabar": "tick", "tickKind": "quotes"},
        }
    }
    with pytest.raises(ContractError) as intrabar_err:
        asyncio.run(adapter.prepare(bar_intrabar_tick_run, {}, prep_services, None))
    assert intrabar_err.value.details["code"] == "tick_coverage_gap"


# ── 7. verify_on_ticks Independent Output (Never Overwrites report.json) ─────


def test_verify_on_ticks_writes_independent_analysis_without_overwriting_report(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        base_ns = 1_704_067_200 * NS_SEC
        q_file = _write_quote_parquet(tmp_path / "q.parquet", base_ns, 60)
        inst = {
            "instrumentId": "vi2_fx",
            "column": "FX:EURUSD",
            "symbol": "FX:EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "24_7",
        }
        v3 = store.write_freeze_v3(
            fingerprint_payload={"symbols": ["FX:EURUSD"], "eventMode": "quotes"},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "annualization": 252, "instruments": [inst]},
            streams={"quotes": [{"srcPath": q_file, "instrumentId": "vi2_fx", "rows": 60, "startNs": base_ns, "endNs": base_ns + 590 * NS_SEC}]},
        )

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        strat_code = """
class Strategy:
    def on_start(self, ctx):
        self.sym = ctx.instruments[0]
        self.done = False
    def on_tick(self, ctx, tick):
        if not self.done:
            ctx.broker.buy(self.sym, 1000)
            self.done = True
"""
        (src_dir / "strategy.py").write_text(strat_code, encoding="utf-8")
        out_root = tmp_path / "outputs"
        run_dir = out_root / "run-1"
        run_dir.mkdir(parents=True)
        sentinel_report = {"sentinel": "original_bar_report_untouched"}
        (run_dir / "report.json").write_text(json.dumps(sentinel_report), encoding="utf-8")

        from modules.quant.backend.run_store import RunFiles

        run = {
            "id": "run-1",
            "name": "Tick Verify",
            "number": 1,
            "objectKind": "strategy",
            "runKind": "single",
            "freezeId": v3["freezeId"],
            "entry": "strategy.py",
            "bindings": [],
            "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1m"}, "run": {"capital": 100_000.0}, "params": {}},
            "metrics": {"totalReturn": 0.01, "trades": 1},
        }
        services = SimpleNamespace(
            run_store=RunFiles(out_root),
            freeze_store=store,
            source=src_dir,
            common=tmp_path / "common",
            root=tmp_path,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
        )
        (tmp_path / "common").mkdir()

        res = asyncio.run(
            strategy_compute.analyze_strategy_run(
                "verify_on_ticks",
                {"verifyFreezeId": v3["freezeId"], "tickKind": "quotes"},
                run,
                services,
            )
        )
        assert res["kind"] == "verify_on_ticks"
        assert res["data"]["computed"] is True
        assert res["data"]["ticksProcessed"] == 60
        assert (run_dir / "analyses" / "verify_on_ticks.json").is_file()
        # Original report.json MUST remain untouched!
        assert json.loads((run_dir / "report.json").read_text(encoding="utf-8")) == sentinel_report
    finally:
        store.close()


# ── 8. Memory Estimate (30M Ticks), Multiprocess WF, Pure Tick WF & AST ──────


def test_memory_bytes_30m_ticks_not_rejected_and_tick_callback_estimator():
    # Single streaming run over 30,000,000 ticks MUST NOT be miscalculated as 15 GB!
    single_mem = strategy_settings.memory_bytes(
        {"run": {"eventMode": "quotes"}, "data": {"timeframe": "quotes"}},
        symbols=1,
        panel_rows=30_000_000,
    )
    assert single_mem < 512 * 1024**2

    # 100-combo shared mmap tick sweep over 30M ticks stays well below 2 GB
    sweep_mem = strategy_settings.memory_bytes(
        {"run": {"eventMode": "quotes"}, "axes": [{"name": "a", "values": list(range(100))}]},
        symbols=1,
        panel_rows=30_000_000,
    )
    assert sweep_mem < 2 * 1024**3

    est = estimate_tick_callbacks(5_000_000, duration_seconds=86_400, throttle_ms=0, combos=10)
    assert est["overload"] is True
    assert est["recommendedThrottleMs"] in (500, 1000)
    assert parse_duration_ns("2h") == 2 * NS_HOUR


def test_multiprocess_wf_hour_unit_and_tick_walk_forward(tmp_path: Path):
    # Bar WF with unit="hour", warmup_duration="2h", and multiprocess source execution
    n = 192
    start_ns = 1_704_067_200 * NS_SEC
    opens = start_ns + np.arange(n, dtype=np.int64) * NS_HOUR
    closes = opens + NS_HOUR
    px = 100.0 + np.sin(np.linspace(0.0, 20.0, n)) * 5.0 + np.linspace(0.0, 4.0, n)
    spec = InstrumentSpec(symbol="OKX:BTC-USDT", instrument_id="okx_btc", market="CRYPTO_SPOT", asset_class="crypto", currency="USDT")
    md = build_market_data(
        specs=[spec], open_times_ns=opens, close_times_ns=closes,
        raw_open=px[:, None], raw_high=(px * 1.005)[:, None], raw_low=(px * 0.995)[:, None],
        raw_close=px[:, None], raw_volume=np.full((n, 1), 100.0),
    )
    source = """
class Strategy:
    def on_start(self, ctx):
        self.sym = ctx.instruments[0]
        self.fast = int(ctx.params["fast"])
        ctx.indicators.sma("f", self.fast)
        ctx.indicators.sma("s", 10)
    def on_bars(self, ctx, bars):
        if ctx.bar_index < 10:
            return
        if ctx.indicator("f", self.sym) > ctx.indicator("s", self.sym):
            ctx.broker.target_weight(self.sym, 0.8)
        else:
            ctx.broker.close(self.sym)
"""
    cfg = EngineConfig(initial_capital=10_000.0, currency="USDT", annualization=365)
    wf = run_walk_forward(
        md,
        [{"name": "fast", "values": [2, 4]}],
        cfg,
        source=source,
        window_type="rolling",
        unit="hour",
        train_length=72,
        test_length=24,
        warmup_duration="2h",
        max_workers=2,
    )
    assert wf["unit"] == "hour"
    assert len(wf["windows"]) >= 2

    # Pure Tick Walk-Forward over synthetic quotes (12 hours total, train 4h, test 2h, warmup 1h)
    q_path = _write_quote_parquet(tmp_path / "wf_quotes.parquet", start_ns, 720, step_ns=60 * NS_SEC, base_px=100.0)
    tick_src = """
class Strategy:
    def on_start(self, ctx):
        self.sym = ctx.instruments[0]
        self.thresh = float(ctx.params["thresh"])
    def on_tick(self, ctx, tick):
        qty = ctx.portfolio.position(self.sym).qty
        if qty <= 0.0 and tick.ask > self.thresh:
            ctx.broker.buy(self.sym, 10.0)
        elif qty > 0.0 and tick.bid < self.thresh:
            ctx.broker.close(self.sym)
"""
    tick_spec = InstrumentSpec(symbol="FX:EURUSD", instrument_id="vi2_fx", market="FX", asset_class="fx", currency="USD")
    twf = run_tick_walk_forward(
        [tick_spec],
        [{"name": "thresh", "values": [99.5, 100.0]}],
        EngineConfig(initial_capital=100_000.0, currency="USD", event_mode="quotes", intrabar="tick"),
        parquet_files=[(q_path, 0)],
        scratch_root=tmp_path / "scratch",
        source=tick_src,
        is_trade=False,
        window_type="rolling",
        unit="hour",
        train_length=4,
        test_length=2,
        warmup_duration="1h",
        max_workers=2,
    )
    assert twf["unit"] == "hour"
    assert twf["eventMode"] == "quotes"
    assert len(twf["windows"]) >= 2


def test_strategy_ast_validation_accepts_on_tick_on_trade_and_rejects_on_quote():
    adapter = StrategyAdapter()
    for good_method in ("on_bars", "on_bar", "on_tick", "on_trade", "on_timer"):
        code = f"class MyStrat:\n    def {good_method}(self, ctx, ev=None): pass\n"
        res = asyncio.run(adapter.validate_object("code", {"code": code}, None, None))
        assert res["valid"] is True, f"Expected {good_method} to validate"

    bad_res = asyncio.run(
        adapter.validate_object("code", {"code": "class Old:\n    def on_quote(self, ctx, q): pass\n"}, None, None)
    )
    assert bad_res["valid"] is False
    assert any("on_tick" in e["message"] for e in bad_res["errors"])


# ── 9. New Market Data Plumbing & Unified Capability Registry ────────────────


def test_new_market_data_plumbing_strategy_and_signal_and_capabilities(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        inst = {
            "instrumentId": "vi2_btc_swap",
            "column": "OKX:BTC-USDT-SWAP",
            "symbol": "OKX:BTC-USDT-SWAP",
            "venueId": "okx",
            "assetClass": "crypto",
            "marketType": "swap",
            "contractOrientation": "linear",
            "currency": "USDT",
            "calendarId": "24_7",
            "timezone": "UTC",
            "dayStart": "00:00",
        }
        t0 = 1_704_067_200_000
        times = [t0 + i * 86_400_000 for i in range(4)]
        bars = pd.DataFrame({
            "time": times,
            "openAt": times,
            "closeAt": [t + 86_400_000 for t in times],
            "knownAt": [t + 86_400_000 for t in times],
            "sessionDate": ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"],
            "label": times,
            "instrumentId": ["vi2_btc_swap"] * 4,
            "column": ["OKX:BTC-USDT-SWAP"] * 4,
            "open": [40_000.0, 41_000.0, 42_000.0, 43_000.0],
            "high": [41_500.0, 42_500.0, 43_500.0, 44_500.0],
            "low": [39_500.0, 40_500.0, 41_500.0, 42_500.0],
            "close": [41_000.0, 42_000.0, 43_000.0, 44_000.0],
            "volume": [100.0, 120.0, 110.0, 130.0],
            "turnover": [4_100_000.0, 5_040_000.0, 4_730_000.0, 5_720_000.0],
            "buyVolume": [65.0, 70.0, 50.0, 80.0],
            "sellVolume": [35.0, 50.0, 60.0, 50.0],
            "mp": [1.0] * 4,
            "mv": [1.0] * 4,
        })
        info = {
            "annualization": 365,
            "dailyAnnualization": 365,
            "instruments": [inst],
            "calendars": {
                "24_7": {
                    "timezone": "UTC",
                    "dayStart": "00:00",
                    "sessions": {
                        f"2024-01-0{i + 1}": [times[i], times[i] + 86_400_000]
                        for i in range(4)
                    },
                }
            },
        }
        extras = {
            "open_interest": {"kind": "open_interest", "byInstrument": {"vi2_btc_swap": [{"time": times[0], "knownAt": times[0], "openInterest": 9500.0}]}},
            "long_short_account_ratio": {"kind": "long_short_account_ratio", "byInstrument": {"vi2_btc_swap": [{"time": times[0], "knownAt": times[0], "longShortRatio": 1.35}]}},
            "taker_volume": {"kind": "taker_volume", "byInstrument": {"vi2_btc_swap": [{"time": times[0], "knownAt": times[0], "buySellRatio": 1.42}]}},
            "derived_value": {
                "kind": "derived_value",
                "byInstrument": {
                    "demo.alpha": {
                        "provider": "demo",
                        "key": "alpha",
                        "byInstrument": {"vi2_btc_swap": [{"time": times[0], "knownAt": times[0], "value": 0.77}]},
                    }
                },
            },
        }
        fid = store.write_freeze(
            fingerprint_payload={"symbols": ["OKX:BTC-USDT-SWAP"]},
            timeframe="1d",
            start_date="2024-01-01",
            end_date="2024-01-04",
            bars=bars,
            info=info,
            extras=extras,
        )["freezeId"]

        # Strategy path
        md, cfg, _ = strategy_inputs.load_market_data_from_freeze(
            store, fid, {"positionMode": "dual_side", "exchange": {"liquidation": False}}
        )
        assert cfg.position_mode == "dual_side"
        observed: dict[str, Any] = {}

        class _ProbeStrat:
            def on_bars(self, ctx, b):
                bv = b["OKX:BTC-USDT-SWAP"]
                observed["buy_volume"] = bv.buy_volume
                observed["sell_volume"] = bv.sell_volume
                observed["delta"] = bv.delta
                observed["hist_buy"] = ctx.history.buy_volumes("OKX:BTC-USDT-SWAP", 2).tolist()
                observed["oi"] = ctx.open_interest("OKX:BTC-USDT-SWAP")
                observed["ls"] = ctx.long_short_ratio("OKX:BTC-USDT-SWAP")
                observed["taker"] = ctx.taker_volume("OKX:BTC-USDT-SWAP")
                observed["derived"] = ctx.derived("demo", "alpha", "OKX:BTC-USDT-SWAP")

        ClockEngine(md, _ProbeStrat(), cfg).run()
        assert observed["buy_volume"] == 80.0
        assert observed["sell_volume"] == 50.0
        assert observed["delta"] == 30.0
        assert observed["hist_buy"] == [50.0, 80.0]
        assert observed["oi"] == 9500.0
        assert observed["ls"]["longShortRatio"] == pytest.approx(1.35)
        assert observed["taker"]["buySellRatio"] == pytest.approx(1.42)
        assert observed["derived"] == pytest.approx(0.77)

        # Signal path + ResearchData
        panel = _load_freeze_panel(SimpleNamespace(freeze_store=store), fid)
        assert np.allclose(panel.formula("$buy_volume - $sell_volume")[:, 0], [30.0, 20.0, -10.0, 30.0])
        assert np.allclose(panel.formula("$open_interest")[:, 0], [9500.0] * 4)
        assert np.allclose(panel.formula("$derived.demo.alpha")[:, 0], [0.77] * 4)

        rd = ResearchData(bars, info, extras=extras)
        assert rd.buy_volume.iloc[-1, 0] == 80.0
        assert rd.delta.iloc[-1, 0] == 30.0
        assert rd.extra("open_interest") is not None

        # Strategy Capability Registry per-market positionMode & CN free-source tick gating
        cn_caps = strategy_capabilities.build_strategy_capabilities([
            {"instrumentId": "vi2_cn", "symbol": "CN:600519.SH", "venueId": "CN", "assetClass": "equity", "currency": "CNY"}
        ])
        assert cn_caps["allowedPositionModes"] == ["net"]
        assert next(t for t in cn_caps["timeframes"] if t["id"] == "1s")["enabled"] is False
        assert next(e for e in cn_caps["eventModes"] if e["id"] == "quotes")["enabled"] is False

        perp_caps = strategy_capabilities.build_strategy_capabilities([inst])
        assert perp_caps["allowedPositionModes"] == ["net", "dual_side"]

        cfd_caps = strategy_capabilities.build_strategy_capabilities([
            {"instrumentId": "vi2_cfd", "symbol": "EURUSD", "venueId": "mt5:demo", "assetClass": "cfd", "marketType": "cfd", "currency": "USD"}
        ])
        assert cfd_caps["allowedPositionModes"] == ["net", "ticket"]

        with pytest.raises(ContractError) as pm_err:
            strategy_settings.effective("CN", {"positionMode": "dual_side"})
        assert pm_err.value.code == "unsupported"
    finally:
        store.close()


# ── 10. Chart Option A Large Markers + Pure-Tick Base TF + Viewport Slice ────


def test_chart_option_a_large_markers_and_viewport_slice(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        n_bars = 20_000
        t0 = 1_704_067_200_000
        times = t0 + np.arange(n_bars, dtype=np.int64) * 60_000
        close = 100.0 + np.sin(np.linspace(0.0, 50.0, n_bars)) * 10.0
        bars = pd.DataFrame({
            "time": times,
            "openAt": times,
            "closeAt": times + 60_000,
            "knownAt": times + 60_000,
            "sessionDate": pd.to_datetime(times, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "label": times,
            "instrumentId": ["vi2_us"] * n_bars,
            "column": ["US:SPY"] * n_bars,
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": np.full(n_bars, 1000.0),
            "mp": np.ones(n_bars),
            "mv": np.ones(n_bars),
        })
        fid = store.write_freeze(
            fingerprint_payload={"symbols": ["US:SPY"]},
            timeframe="1m",
            start_date="2024-01-01",
            end_date="2024-01-15",
            bars=bars,
            info={"instruments": [{"instrumentId": "vi2_us", "column": "US:SPY"}]},
        )["freezeId"]

        run_dir = tmp_path / "runs" / "run-big"
        (run_dir / "tables").mkdir(parents=True)
        n_fills = INLINE_MARKER_LIMIT + 500
        fills_df = pd.DataFrame({
            "instrumentId": ["vi2_us"] * n_fills,
            "barOpenTime": times[:n_fills],
            "time": times[:n_fills],
            "side": ["buy" if i % 2 == 0 else "sell" for i in range(n_fills)],
            "price": close[:n_fills],
            "quantity": np.ones(n_fills),
            "positionId": [str((i // 2) + 1) for i in range(n_fills)],
            "tag": ["entry" if i % 2 == 0 else "exit" for i in range(n_fills)],
        })
        fills_df.to_parquet(run_dir / "tables" / "fills.parquet", index=False)

        run = {
            "id": "run-big",
            "name": "High Freq",
            "number": 1,
            "freezeId": fid,
            "settings": {"data": {"timeframe": "quotes", "eventMode": "quotes"}, "run": {"eventMode": "quotes"}},
            "symbols": {"instruments": [{"instrumentId": "vi2_us", "symbol": "US:SPY", "assetClass": "equity"}]},
        }

        class _HandOverCtx:
            async def hand_over(self, path, name, *, move=False):
                raw = Path(path).read_bytes()
                import hashlib

                return {"path": str(path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

        services = SimpleNamespace(
            ctx=_HandOverCtx(),
            freeze_store=store,
            run_store=SimpleNamespace(run_dir=lambda rid: run_dir),
        )
        chart_res = asyncio.run(build_strategy_chart_layer(run, {"instrumentId": "vi2_us"}, services))
        layer = chart_res["data"]["layer"]
        assert layer["markers"] == []
        assert layer["markerCount"] == n_fills
        assert layer["markerFile"]["bytes"] > 0
        # Pure-tick backtest > 7 days auto-selects "1m" display base chart
        assert layer["timeframe"] == "1m"
        marker_tbl = pq.read_table(layer["markerFile"]["path"])
        assert {"time", "side", "price", "quantity", "positionId", "label"} <= set(marker_tbl.column_names)

        # Fast viewport slice endpoint aggregates 20,000 bars -> <= 500 buckets preserving global high/low
        sliced = build_chart_viewport_slice(
            run, services=services, instrument_id="vi2_us", max_bars=500, max_markers=300
        )
        assert sliced["totalBars"] == n_bars
        assert sliced["returnedBars"] == 500
        assert sliced["totalMarkers"] == n_fills
        assert sliced["truncatedMarkers"] is True
        assert len(sliced["markers"]) == 300
        assert max(b[2] for b in sliced["bars"]) == pytest.approx(float(bars["high"].max()))
        assert min(b[3] for b in sliced["bars"]) == pytest.approx(float(bars["low"].min()))
    finally:
        store.close()


# ── 11. Quant Data Format 6 -> 7 Migration & 25 Public Actions Contract ──────


def test_quant_format_6_to_7_migration_and_25_actions_contract(tmp_path: Path):
    db_path = tmp_path / "work-records.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE records (kind TEXT, id TEXT, content TEXT, PRIMARY KEY(kind, id))")
    legacy_strat = {"id": "str_old", "kind": "strategy", "settings": {"data": {"symbols": ["US:SPY"]}, "run": {"capital": 50_000}}}
    legacy_sig = {"id": "sig_old", "kind": "signal", "settings": {"data": {"symbols": ["US:SPY"]}, "run": {}}}
    conn.execute("INSERT INTO records VALUES ('qobject', 'str_old', ?)", (json.dumps(legacy_strat),))
    conn.execute("INSERT INTO records VALUES ('qobject', 'sig_old', ?)", (json.dumps(legacy_sig),))
    conn.commit()
    conn.close()

    # Place an existing v2 freeze and assert it is NEVER modified by format 6 -> 7 upgrade
    store = DataFreezeStore(tmp_path / "data-freeze")
    try:
        bars = pd.DataFrame({"instrumentId": ["i"], "column": ["s"], "label": [1], "time": [1]})
        fid = store.write_freeze(fingerprint_payload={"k": 1}, timeframe="1d", start_date="2024-01-01", end_date="2024-01-01", bars=bars, info={})["freezeId"]
        before_info_bytes = store.info_path(fid).read_bytes()
    finally:
        store.close()

    res1 = data_formats.run_v040_compat_upgrade(tmp_path)
    res2 = data_formats.run_v040_compat_upgrade(tmp_path)  # idempotent
    assert res1 == {"formatVersion": 7, "updatedStrategyObjects": 1}
    assert res2 == {"formatVersion": 7, "updatedStrategyObjects": 0}

    conn = sqlite3.connect(db_path)
    strat_after = json.loads(conn.execute("SELECT content FROM records WHERE id='str_old'").fetchone()[0])
    sig_after = json.loads(conn.execute("SELECT content FROM records WHERE id='sig_old'").fetchone()[0])
    conn.close()
    assert strat_after["settings"]["run"]["eventMode"] == "bars"
    assert strat_after["settings"]["run"]["intrabar"] == "ohlc"
    assert strat_after["settings"]["run"]["positionMode"] == "net"
    assert strat_after["settings"]["run"]["latencyMs"] == 0
    assert strat_after["settings"]["run"]["capital"] == 50_000
    assert sig_after["settings"]["run"] == {}
    assert (tmp_path / "data-freeze" / fid / "info.json").read_bytes() == before_info_bytes

    # Public contract invariant: exact 30 actions (27 AI-callable + 3 user-only actions),
    # format_version=7, payment_required declared on start_run & analyze_run.
    from modules.quant.backend.entry import module

    assert module.format_version == 7
    assert len(module.actions) == 30
    contract = json.loads((Path(__file__).parents[2] / "modules/quant/public/contract.json").read_text(encoding="utf-8"))
    assert len(contract["actions"]) == 30
    assert "payment_required" in contract["actions"]["start_run"]["errors"]
    assert "payment_required" in contract["actions"]["analyze_run"]["errors"]


# ── 12. Regression Locks: Stream Indicator, Sub-Minute Bars, Intrabar Wiring & Bar Verify-on-Ticks ──


def test_stream_indicator_works_with_default_record_history_false(tmp_path: Path):
    from modules.quant.native.strategy_engine.runtime import RustClockEngine

    base_ns = 1_704_067_200 * NS_SEC
    q_path = _write_quote_parquet(tmp_path / "stream_ind.parquet", base_ns, 40, step_ns=NS_SEC, base_px=100.0)
    spec = InstrumentSpec(symbol="FX:EURUSD", instrument_id="vi2_fx_ind", market="FX", asset_class="fx", currency="USD")

    class _StreamIndStrat:
        def __init__(self):
            self.ema_values: list[float] = []
            self.bought = False

        def on_start(self, ctx):
            ctx.register_stream_indicator("ema5", "ema", window=5)

        def on_tick(self, ctx, tick):
            val = ctx.stream_indicator("ema5", tick.symbol)
            if np.isfinite(val):
                self.ema_values.append(val)
                if not self.bought:
                    ctx.broker.buy(tick.symbol, 10.0)
                    self.bought = True

    strat = _StreamIndStrat()
    eng = RustClockEngine(None, strat, EngineConfig(initial_capital=100_000.0, event_mode="quotes"), specs=[spec])
    try:
        # Explicitly exercise default record_history=False
        res = eng.run_tick_parquet([(str(q_path), 0)], is_trade=False)
    finally:
        eng.dispose()
    assert len(strat.ema_values) >= 30
    assert all(np.isfinite(v) for v in strat.ema_values)
    assert len(res.fills) == 1


def test_subminute_stream_bars_freeze_read_backtest_and_chart_slice(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        base_ns = 1_704_067_200 * NS_SEC
        n = 12
        times_ns = base_ns + np.arange(n, dtype=np.int64) * NS_SEC
        px = 100.0 + np.arange(n, dtype=np.float64) * 0.5
        part_pq = tmp_path / "src" / "ohlcv_1s_part.parquet"
        part_pq.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(
            pa.table({
                "time": pa.array(times_ns, type=pa.int64()),
                "close_time": pa.array(times_ns + NS_SEC, type=pa.int64()),
                "open": pa.array(px, type=pa.float64()),
                "high": pa.array(px + 0.3, type=pa.float64()),
                "low": pa.array(px - 0.2, type=pa.float64()),
                "close": pa.array(px + 0.1, type=pa.float64()),
                "volume": pa.array(np.full(n, 50.0), type=pa.float64()),
                "buyVolume": pa.array(np.full(n, 35.0), type=pa.float64()),
                "sellVolume": pa.array(np.full(n, 15.0), type=pa.float64()),
                "delta": pa.array(np.full(n, 20.0), type=pa.float64()),
                "spread": pa.array(np.full(n, 0.05), type=pa.float64()),
            }),
            part_pq,
        )
        inst = {
            "instrumentId": "vi2_btc_1s",
            "column": "BTCUSDT",
            "symbol": "BTCUSDT",
            "venueId": "binance",
            "assetClass": "crypto",
            "marketType": "spot",
            "currency": "USDT",
            "calendarId": "24_7",
            "timezone": "UTC",
            "dayStart": "00:00",
        }
        v3 = store.write_freeze_v3(
            fingerprint_payload={"symbols": ["BTCUSDT"], "timeframe": "1s"},
            timeframe="1s",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={
                "annualization": 365,
                "dailyAnnualization": 365,
                "instruments": [inst],
                "calendars": {"24_7": {"timezone": "UTC", "dayStart": "00:00", "breaks": {}, "sessions": {"2024-01-01": [base_ns // 1_000_000, (base_ns + NS_DAY) // 1_000_000]}}},
            },
            streams={"bars": [{"srcPath": part_pq, "instrumentId": "vi2_btc_1s", "kind": "bars", "timeframe": "1s", "rows": n, "startNs": int(times_ns[0]), "endNs": int(times_ns[-1])}]},
        )
        fid = v3["freezeId"]
        assert v3["info"]["partitions"] == []

        df, _ = store.read_bars(fid)
        assert len(df) == n
        assert float(df["buyVolume"].iloc[0]) == pytest.approx(35.0)
        assert store.bars_path(fid).is_file()

        md, cfg, _ = strategy_inputs.load_market_data_from_freeze(store, fid, {})
        assert md.n_bars == n
        assert md.buy_volume is not None and float(md.buy_volume[0, 0]) == pytest.approx(35.0)

        run_stub = {
            "id": "run-1s",
            "freezeId": fid,
            "settings": {"data": {"timeframe": "1s"}, "run": {}},
            "symbols": {"instruments": [inst]},
        }
        sliced = build_chart_viewport_slice(
            run_stub,
            services=SimpleNamespace(freeze_store=store, run_store=None),
            instrument_id="vi2_btc_1s",
        )
        assert sliced["totalBars"] == n
        assert sliced["returnedBars"] == n
    finally:
        store.close()


def test_intrabar_wiring_and_verify_on_ticks_for_bar_strategy(tmp_path: Path):
    store = DataFreezeStore(tmp_path / "freeze")
    try:
        t0_ms = 1_704_067_200_000
        t0_ns = t0_ms * 1_000_000
        bar_ms = [t0_ms + i * 3_600_000 for i in range(4)]
        inst = {
            "instrumentId": "vi2_fx_bar",
            "column": "FX:EURUSD",
            "symbol": "FX:EURUSD",
            "venueId": "FX",
            "assetClass": "fx",
            "marketType": "spot",
            "currency": "USD",
            "calendarId": "24_7",
            "timezone": "UTC",
            "dayStart": "00:00",
        }
        bars = pd.DataFrame({
            "time": bar_ms,
            "openAt": bar_ms,
            "closeAt": [t + 3_600_000 for t in bar_ms],
            "knownAt": [t + 3_600_000 for t in bar_ms],
            "sessionDate": ["2024-01-01"] * 4,
            "label": bar_ms,
            "instrumentId": ["vi2_fx_bar"] * 4,
            "column": ["FX:EURUSD"] * 4,
            "open": [100.0, 100.0, 100.0, 100.0],
            "high": [105.0, 105.0, 105.0, 105.0],
            "low": [95.0, 95.0, 95.0, 95.0],
            "close": [102.0, 101.0, 103.0, 104.0],
            "volume": [1000.0] * 4,
            "mp": [1.0] * 4,
            "mv": [1.0] * 4,
        })
        # Lower-timeframe magnifier bars (15m) where bar 1 rises to TP=104 BEFORE dropping to SL=96
        mag_ns = np.array([t0_ns + i * 900 * NS_SEC for i in range(16)], dtype=np.int64)
        mag_open = np.full(16, 100.0)
        mag_high = np.full(16, 101.0)
        mag_low = np.full(16, 99.0)
        mag_close = np.full(16, 100.5)
        # During bar 1 (indices 4..7): hit TP (104.5) in sub-bar 5, then SL (95.5) in sub-bar 6
        mag_high[5] = 104.5
        mag_low[6] = 95.5
        mag_pq = tmp_path / "mag.parquet"
        pq.write_table(
            pa.table({
                "time": pa.array(mag_ns, type=pa.int64()),
                "close_time": pa.array(mag_ns + 900 * NS_SEC, type=pa.int64()),
                "open": pa.array(mag_open, type=pa.float64()),
                "high": pa.array(mag_high, type=pa.float64()),
                "low": pa.array(mag_low, type=pa.float64()),
                "close": pa.array(mag_close, type=pa.float64()),
                "volume": pa.array(np.full(16, 100.0), type=pa.float64()),
            }),
            mag_pq,
        )
        # Real quote stream covering the full 4-hour window (bid hits TP=104.5 first on bar 1!)
        q_ns = np.array([
            t0_ns + 60 * NS_SEC,
            t0_ns + 3600 * NS_SEC + 60 * NS_SEC,
            t0_ns + 3600 * NS_SEC + 600 * NS_SEC,
            t0_ns + 3600 * NS_SEC + 1200 * NS_SEC,
            t0_ns + 2 * 3600 * NS_SEC + 60 * NS_SEC,
            t0_ns + 3 * 3600 * NS_SEC + 60 * NS_SEC,
        ], dtype=np.int64)
        q_bid = np.array([100.0, 100.0, 104.6, 95.4, 103.0, 104.0], dtype=np.float64)
        q_pq = tmp_path / "quotes.parquet"
        pq.write_table(
            pa.table({
                "time": pa.array(q_ns, type=pa.int64()),
                "bid": pa.array(q_bid, type=pa.float64()),
                "ask": pa.array(q_bid + 0.05, type=pa.float64()),
            }),
            q_pq,
        )
        info = {
            "annualization": 252,
            "dailyAnnualization": 252,
            "instruments": [inst],
            "calendars": {"24_7": {"timezone": "UTC", "dayStart": "00:00", "breaks": {}, "sessions": {"2024-01-01": [t0_ms, t0_ms + 86_400_000]}}},
        }
        v3_bar = store.write_freeze_v3(
            fingerprint_payload={"symbols": ["FX:EURUSD"], "tf": "1h", "intrabar": "both"},
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=bars,
            info=info,
            streams={
                "magnifier": [{"srcPath": mag_pq, "instrumentId": "vi2_fx_bar", "kind": "magnifier", "timeframe": "15m", "rows": 16, "startNs": int(mag_ns[0]), "endNs": int(mag_ns[-1])}],
                "quotes": [{"srcPath": q_pq, "instrumentId": "vi2_fx_bar", "kind": "quotes", "rows": len(q_ns), "startNs": int(q_ns[0]), "endNs": int(q_ns[-1])}],
            },
        )
        v3_tick = store.write_freeze_v3(
            fingerprint_payload={"symbols": ["FX:EURUSD"], "eventMode": "quotes", "verify": True},
            timeframe="quotes",
            start_date="2024-01-01",
            end_date="2024-01-01",
            bars=None,
            info={"eventMode": "quotes", "annualization": 252, "instruments": [inst]},
            streams={"quotes": [{"srcPath": q_pq, "instrumentId": "vi2_fx_bar", "kind": "quotes", "rows": len(q_ns), "startNs": int(q_ns[0]), "endNs": int(q_ns[-1])}]},
        )

        # Pure bar strategy (ONLY defines on_bars — NO on_tick!)
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (tmp_path / "common").mkdir()
        bar_strat_code = """
class BarBracketStrat:
    def on_start(self, ctx):
        self.entered = False
        self.tp = float(ctx.params.get("tp", 104.0))
    def on_bars(self, ctx, bars):
        sym = ctx.instruments[0]
        if not self.entered:
            ctx.broker.bracket(sym, "buy", 10.0, stop_loss=96.0, take_profit=self.tp)
            self.entered = True
"""
        (src_dir / "strategy.py").write_text(bar_strat_code, encoding="utf-8")

        from modules.quant.backend.run_store import RunFiles

        out_root = tmp_path / "outputs"
        services = SimpleNamespace(
            run_store=RunFiles(out_root),
            freeze_store=store,
            source=src_dir,
            common=tmp_path / "common",
            root=tmp_path,
            entry=lambda r: (src_dir / r["entry"]).read_text(encoding="utf-8"),
            progress=lambda _p: None,
        )

        # 1) compute_strategy_run with intrabar="magnifier" hits TP (+40) instead of adverse OHLC SL (-40)
        mag_rec = {
            "id": "run-mag", "number": 1, "name": "Mag", "objectKind": "strategy", "runKind": "single",
            "freezeId": v3_bar["freezeId"], "entry": "strategy.py", "bindings": [],
            "untilLatest": False, "resolvedUntil": "2024-01-01",
            "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1h"}, "run": {"capital": 10_000.0, "intrabar": "magnifier", "magnifierTimeframe": "15m"}, "params": {}},
        }
        mag_out = asyncio.run(strategy_compute.compute_strategy_run(mag_rec, {}, services))
        assert mag_out["metrics"]["totalReturn"] > 0.0

        # 2) compute_strategy_run with intrabar="tick" wires tick_parquet_files and fills cleanly
        tick_rec = {**mag_rec, "id": "run-itick", "number": 2, "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1h"}, "run": {"capital": 10_000.0, "intrabar": "tick", "tickKind": "quotes"}, "params": {}}}
        tick_out = asyncio.run(strategy_compute.compute_strategy_run(tick_rec, {}, services))
        assert tick_out["metrics"]["totalReturn"] > 0.0

        # 3) verify_on_ticks on a pure bar strategy (on_bars only!) replays on real ticks, merges cell params, & reads cell baseline from sweep.json
        sweep_dir = out_root / "run-sweep"
        (sweep_dir / "cells" / "1").mkdir(parents=True)
        (sweep_dir / "sweep.json").write_text(
            json.dumps({"cells": [{"index": 0, "params": {"tp": 999.0}, "metrics": {"totalReturn": -0.5, "trades": 0}}, {"index": 1, "params": {"tp": 104.0}, "metrics": {"totalReturn": -0.004, "trades": 1}}]}),
            encoding="utf-8",
        )
        sweep_run = {
            "id": "run-sweep", "name": "Sweep Bar", "number": 3, "objectKind": "strategy", "runKind": "sweep",
            "directory": str(sweep_dir), "freezeId": v3_bar["freezeId"], "entry": "strategy.py", "bindings": [],
            "settings": {"data": {"symbols": ["FX:EURUSD"], "timeframe": "1h"}, "run": {"capital": 10_000.0, "intrabar": "ohlc"}, "params": {"tp": 999.0}},
            "metrics": {"totalReturn": -0.5, "trades": 0},
        }
        vot_res = asyncio.run(
            strategy_compute.analyze_strategy_run(
                "verify_on_ticks",
                {"verifyFreezeId": v3_tick["freezeId"], "tickKind": "quotes", "cell": 1},
                sweep_run,
                services,
            )
        )
        assert vot_res["data"]["verifiedMetrics"]["trades"] >= 1
        assert vot_res["data"]["verifiedMetrics"]["totalReturn"] > 0.0
        assert vot_res["data"]["baselineMetrics"]["totalReturn"] == pytest.approx(-0.004)
        assert (sweep_dir / "cells" / "1" / "analyses" / "verify_on_ticks.json").is_file()
    finally:
        store.close()
