"""Unit tests for v0.4.0 Block 2B: Chart sub-minute bars, silent 402 remedy passthrough,
footprint < 1m blocking, and large marker Parquet sidecar persistence & viewport slicing."""
from __future__ import annotations

import ast
import asyncio
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from talyx_sdk import ContractError

from modules.chart.backend import feeds, orderflow_alerts, profile_migration, research, routes
from modules.chart.backend.app import ChartApp
from modules.chart.backend.charts import Charts
from modules.chart.backend.document import ChartTypeSet, SelectionSet
from modules.chart.backend.feeds import Feed, FeedMode, Hub
from modules.chart.backend.feeds import empty as empty_columns
from modules.chart.backend.flows import ChartFlow
from modules.chart.backend.marketdata import Market
from modules.chart.backend.models import ResearchLayer, ResearchWindow
from modules.chart.backend.orderflow_alerts import supports_footprint_timeframe
from modules.chart.backend.store import Store
from vocabulary.python.types import FileRef


def _sha256_ref(path: Path) -> FileRef:
    raw = path.read_bytes()
    return FileRef(path=str(path), sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))


def _write_marker_parquet(
    path: Path,
    count: int,
    *,
    start_ms: int = 1_700_000_000_000,
    step_ms: int = 1_000,
    as_ns: bool = True,
    row_group_size: int = 50_000,
) -> FileRef:
    times_ms = start_ms + np.arange(count, dtype=np.int64) * step_ms
    times = times_ms * 1_000_000 if as_ns else times_ms
    sides = np.where((np.arange(count) % 2) == 0, "buy", "sell")
    prices = 100.0 + np.sin(np.arange(count, dtype=np.float64) * 0.01) * 5.0
    quantities = np.full(count, 1.5, dtype=np.float64)
    pos_ids = [f"pos-{i // 2}" for i in range(count)]
    labels = ["entry" if i % 2 == 0 else "exit" for i in range(count)]
    table = pa.table({
        "time": pa.array(times, type=pa.int64()),
        "side": pa.array(sides),
        "price": pa.array(prices, type=pa.float64()),
        "quantity": pa.array(quantities, type=pa.float64()),
        "positionId": pa.array(pos_ids),
        "label": pa.array(labels),
    })
    pq.write_table(table, path, row_group_size=row_group_size)
    return _sha256_ref(path)


def _sample_instrument(inst_id: str = "inst-fx-eurusd", display: str = "EUR/USD") -> dict:
    return {
        "instrumentId": inst_id,
        "identityVersion": 2,
        "venueId": "FX",
        "symbol": display,
        "displaySymbol": display,
        "marketType": "spot",
        "assetClass": "fx",
        "contractOrientation": "none",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }


def _fake_market(inst: dict | None = None):
    record = inst or _sample_instrument()
    market = SimpleNamespace()
    market.instrument = AsyncMock(return_value=(record, None))
    market.records = AsyncMock(return_value=[record])

    def _default_series(instrument: dict, timeframe: str, **choice) -> dict:
        return {
            "seriesId": f"ser:{instrument['instrumentId']}:{timeframe}",
            "identityVersion": 1,
            "instrumentId": instrument["instrumentId"],
            "capability": "ohlcv",
            "timeframe": timeframe,
            "priceBasis": choice.get("price_basis") or "last",
            "sessionScope": "continuous",
            "adjustment": choice.get("adjustment") or "not_applicable",
        }

    market.default_series = _default_series
    market.older = AsyncMock()
    market.newer = AsyncMock()
    market.subscribe = AsyncMock()
    return market


# ── 1. Footprint < 1m blocking ───────────────────────────────────────────────


def test_supports_footprint_timeframe_blocks_sub_minute_and_multi_day():
    for tf in ("1s", "5s", "15s", "30s", "1w", "1M", ""):
        assert supports_footprint_timeframe(tf) is False, f"{tf} must not support footprint"
    for tf in ("1m", "5m", "15m", "1h", "4h", "1d"):
        assert supports_footprint_timeframe(tf) is True, f"{tf} should support footprint"


def test_charts_reject_footprint_on_sub_minute_and_revert_when_switching_down(tmp_path: Path):
    store = Store(tmp_path / "chart.db")
    market = _fake_market()
    charts = Charts(store, market, lambda _ws, _ev: None)

    async def run():
        # Creating a footprint chart on 1s is rejected
        with pytest.raises(ContractError) as exc_info:
            await charts.create("ws-1", "inst-fx-eurusd", "1s", None, None, chart_type="footprint")
        assert exc_info.value.code == "unsupported"

        # Creating a footprint chart on 1m succeeds
        created = await charts.create("ws-1", "inst-fx-eurusd", "1m", None, None, chart_type="footprint")
        chart_id = created["chartId"]
        assert created["document"]["chartType"] == "footprint"

        # Switching timeframe from 1m -> 5s gracefully reverts chartType to candles
        switched = await charts.commit("ws-1", chart_id, created["revision"], [SelectionSet(type="selection.set", timeframe="5s")])
        assert switched["document"]["series"]["timeframe"] == "5s"
        assert switched["document"]["chartType"] == "candles"

        # Explicitly requesting footprint while on 5s is rejected
        with pytest.raises(ContractError) as exc_info2:
            await charts.commit("ws-1", chart_id, switched["revision"], [ChartTypeSet(type="chart_type.set", chartType="footprint")])
        assert exc_info2.value.code == "unsupported"

    asyncio.run(run())
    store.close()


# ── 2. Sub-minute _fetch_forward floor, 1s 1-day backfill cap, bar_times cap ──


def test_sub_minute_fetch_forward_drops_one_day_floor_and_extend_caps_one_day():
    inst = _sample_instrument()
    market = _fake_market(inst)
    series = market.default_series(inst, "1s")
    hub = Hub(market)
    feed = Feed(hub, "k-1s", inst, series, None)

    # 2a. Verify _fetch_forward does not force an 86_400_000 ms floor for 1s with desired=500
    captured_spans: list[int] = []

    async def fake_newer(_inst, _ser, start_ms: int, end_ms: int, _limit: int) -> dict:
        captured_spans.append(end_ms - start_ms)
        return {
            "revision": 1,
            "columns": {
                "time": [str((start_ms + i * 1000) * 1_000_000) for i in range(500)],
                "closeTime": [str((start_ms + (i + 1) * 1000) * 1_000_000) for i in range(500)],
                "open": [1.1] * 500,
                "high": [1.2] * 500,
                "low": [1.0] * 500,
                "close": [1.15] * 500,
                "volume": [10.0] * 500,
            },
        }

    market.newer = AsyncMock(side_effect=fake_newer)
    base_ms = 1_700_000_000_000
    cols, _more = asyncio.run(feed._fetch_forward(base_ms, desired=500, end_ms=base_ms + 7 * 86_400_000))
    assert len(cols["time"]) == 500
    assert captured_spans[0] < 86_400_000  # must be ~1_000_000 ms, NOT 1 full day

    # 2b. Verify 1s interactive extend() pulls at most 1 page / <= 1 day per call
    anchor = 1_700_500_000_000
    feed.columns = {
        **empty_columns(),
        "time": [anchor],
        "closeTime": [anchor + 1_000],
        "open": [1.1],
        "high": [1.2],
        "low": [1.0],
        "close": [1.15],
        "volume": [10.0],
    }
    feed.has_more_before = True
    older_calls: list[int] = []

    async def fake_older(_inst, _ser, before_ms: int, limit: int) -> dict:
        older_calls.append(limit)
        n = min(limit, 3600)
        ts = [before_ms - (n - i) * 1_000 for i in range(n)]
        return {
            "revision": 2,
            "hasMoreBefore": True,
            "gaps": [],
            "fill": {"state": "complete", "problem": None},
            "columns": {
                "time": [str(t * 1_000_000) for t in ts],
                "closeTime": [str((t + 1_000) * 1_000_000) for t in ts],
                "open": [1.1] * n,
                "high": [1.2] * n,
                "low": [1.0] * n,
                "close": [1.15] * n,
                "volume": [1.0] * n,
            },
        }

    market.older = AsyncMock(side_effect=fake_older)
    res = asyncio.run(feed.extend(to=anchor - 5 * 86_400_000, bars=50_000, slide=True))
    assert len(older_calls) == 1  # strictly 1 backward package per sub-minute interactive drag
    assert res["loaded"] == 3600
    assert anchor - feed.columns["time"][0] <= 86_400_000


def test_marketdata_bar_times_caps_sub_minute_span_under_100k_rows():
    ctx = SimpleNamespace()
    market = Market(ctx)
    captured_queries: list[dict] = []

    async def fake_bar_times(query: dict) -> dict:
        captured_queries.append(query)
        return {"open": [], "close": [], "coveredUntil": None, "timezone": "UTC", "next": None}

    market.client = SimpleNamespace(calendar_bar_times=AsyncMock(side_effect=fake_bar_times))
    inst = _sample_instrument()
    series = {"timeframe": "1s", "sessionScope": "continuous"}
    start_ms = 1_700_000_000_000
    end_ms = start_ms + 30 * 86_400_000  # caller asks for 30 days
    asyncio.run(market.bar_times(inst, series, start_ms, end_ms))
    assert len(captured_queries) == 1
    q_start = int(captured_queries[0]["start"]) // 1_000_000
    q_end = (int(captured_queries[0]["end"]) + 1) // 1_000_000
    # 1s capped at <= 1 day (86,400 rows < Market 100k limit)
    assert q_end - q_start <= 86_400_000


# ── 3. Silent 402 & remedy passthrough ───────────────────────────────────────


def test_routes_map_payment_required_to_402_with_remedy_and_feed_extend_surfaces_402():
    remedy = {
        "label": "Check cost and fetch",
        "action": "market.estimate_fetch",
        "input": {"symbols": ["AAPL"], "data": [{"kind": "bars", "timeframe": "1s"}], "billing": "paid"},
        "view": "market.fetch_confirm",
        "props": {"request": {"symbols": ["AAPL"], "data": [{"kind": "bars", "timeframe": "1s"}], "billing": "paid"}, "sourceId": "databento"},
    }

    # 3a. Feed.extend surfaces payment_required ContractError with remedy when fill fails
    inst = _sample_instrument("inst-us-aapl", "AAPL")
    market = _fake_market(inst)
    series = market.default_series(inst, "1s")
    hub = Hub(market)
    feed = Feed(hub, "k-paid", inst, series, None)
    feed.columns = {
        **empty_columns(),
        "time": [1_700_000_000_000], "closeTime": [1_700_000_001_000],
        "open": [180.0], "high": [181.0], "low": [179.0], "close": [180.5], "volume": [100.0],
    }
    feed.has_more_before = True
    market.older = AsyncMock(return_value={
        "revision": 1,
        "hasMoreBefore": True,
        "gaps": [],
        "columns": {"time": [], "closeTime": [], "open": [], "high": [], "low": [], "close": [], "volume": []},
        "fill": {
            "state": "failed",
            "problem": {"code": "payment_required", "message": "Usage-billed data requires confirmation", "remedy": remedy},
        },
    })
    with pytest.raises(ContractError) as exc_info:
        asyncio.run(feed.extend(bars=1000, slide=True))
    assert exc_info.value.code == "payment_required"
    assert exc_info.value.details["remedy"]["view"] == "market.fetch_confirm"
    assert exc_info.value.details["remedy"]["props"]["sourceId"] == "databento"

    # 3b. Routes maps payment_required -> HTTP 402 and cost_exceeded -> HTTP 409
    dummy_handlers = {path: AsyncMock(return_value={}) for path in routes.ROUTES}
    dummy_handlers["/charts/backfill"] = AsyncMock(
        side_effect=ContractError("payment_required", "Paid data required", {"remedy": remedy}),
    )
    dummy_handlers["/charts/refresh"] = AsyncMock(
        side_effect=ContractError("cost_exceeded", "Cost exceeded ceiling", {"estimatedCostUsd": 2.5}),
    )
    fake_app = SimpleNamespace(
        handlers=lambda: dummy_handlers,
        export_download=lambda *_a: None,
    )
    client = TestClient(routes.router(fake_app))
    resp_402 = client.post(
        "/charts/backfill",
        json={"chartId": "chart-1", "bars": 1000},
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert resp_402.status_code == 402
    body_402 = resp_402.json()["error"]
    assert body_402["code"] == "payment_required"
    assert body_402["details"]["remedy"]["view"] == "market.fetch_confirm"
    assert body_402["details"]["remedy"]["props"]["sourceId"] == "databento"

    resp_409 = client.post(
        "/charts/refresh",
        json={"chartId": "chart-1"},
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert resp_409.status_code == 409
    assert resp_409.json()["error"]["code"] == "cost_exceeded"

    # 3c. ChartFlow.failed preserves remedy on emitted status event
    flow = ChartFlow.__new__(ChartFlow)
    flow.feed = None
    flow.failure = None
    emitted: list[dict] = []
    flow.out = SimpleNamespace(put=emitted.append)
    flow.failed("payment_required", "Needs confirmation", remedy=remedy)
    assert emitted[-1]["type"] == "status"
    assert emitted[-1]["problem"]["code"] == "payment_required"
    assert emitted[-1]["problem"]["remedy"]["view"] == "market.fetch_confirm"

    # 3d. Feed.replace surfaces payment_required remedy even when partial cached bars exist
    feed_partial = Feed(hub, "k-partial", inst, series, None)
    status_notified: list[dict | None] = []

    class _Listener:
        def on_replaced(self, _f): pass
        def on_format(self, _f): pass
        def on_status(self, f): status_notified.append(f.status)

    feed_partial.listeners.append(_Listener())
    asyncio.run(feed_partial.replace({
        "revision": 2,
        "hasMoreBefore": True,
        "forming": None,
        "gaps": [],
        "fill": {
            "state": "failed",
            "problem": {"code": "payment_required", "message": "Usage-billed data requires confirmation", "remedy": remedy},
        },
        "columns": {
            "time": [str(1_700_000_000_000 * 1_000_000)],
            "closeTime": [str(1_700_000_001_000 * 1_000_000)],
            "open": [180.0], "high": [181.0], "low": [179.0], "close": [180.5], "volume": [100.0],
        },
    }))
    assert len(feed_partial.columns["time"]) == 1
    assert feed_partial.status is not None
    assert feed_partial.status["state"] == "history_only"
    assert feed_partial.status["problem"]["code"] == "payment_required"
    assert feed_partial.status["problem"]["remedy"]["view"] == "market.fetch_confirm"
    assert len(status_notified) >= 1


# ── 4. Large Marker Parquet Sidecar (500k rows) & Viewport Slicing ───────────


def test_large_marker_file_500k_persists_independently_and_slices_fast(tmp_path: Path):
    module_data = tmp_path / "modules"
    quant_exports = module_data / "quant" / "exports"
    chart_data = module_data / "chart"
    quant_exports.mkdir(parents=True)
    chart_data.mkdir(parents=True)

    start_ms = 1_700_000_000_000
    marker_src = quant_exports / "run_500k_markers.parquet"
    ref = _write_marker_parquet(marker_src, 500_000, start_ms=start_ms, step_ms=1_000, as_ns=True, row_group_size=50_000)

    layer = ResearchLayer(
        id="bt-run-500k",
        label="Tick Backtest 500k",
        instrumentId="inst-fx-eurusd",
        timeframe="1s",
        adjustment="raw",
        window=ResearchWindow(**{"from": "2023-11-14T22:13:20Z", "to": "2023-11-20T17:06:40Z"}),
        panes=[],
        series=[],
        markers=[],
        markerFile=ref,
    )

    # check_layer allows 500k markerFile without triggering inline MARKER_LIMIT = 20_000
    research.check_layer(layer)

    layer_store = research.LayerStore(chart_data / "research_layers")
    digest = layer_store.write(layer, module_data=module_data)
    stored = layer_store.read(digest)
    assert stored["markerCount"] == 500_000
    sidecar = layer_store.markers_path_for(digest)
    assert sidecar.is_file()

    # Delete original Quant export file -> Chart's persisted sidecar stays 100% readable (zero reverse dependency)
    marker_src.unlink()
    assert not marker_src.exists()
    assert sidecar.is_file()

    # Narrow viewport slice (1000 seconds = 1001 rows, under limit 2000)
    t0 = time.perf_counter()
    narrow = layer_store.slice_markers(digest, start_ms=start_ms + 250_000_000, end_ms=start_ms + 251_000_000, limit=2000)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert narrow["total"] == 1001
    assert narrow["sampled"] is False
    assert len(narrow["markers"]) == 1001
    assert narrow["markers"][0]["timeMs"] == start_ms + 250_000_000
    assert narrow["markers"][-1]["timeMs"] == start_ms + 251_000_000
    assert narrow["markers"][0]["positionId"] == "pos-125000"
    assert narrow["markers"][0]["label"] == "entry"
    assert elapsed_ms < 2000  # row-group pruned slice should be sub-second

    # Wide viewport slice across all 500k rows with limit=500 -> downsampled, chronological, bounded
    wide = layer_store.slice_markers(digest, start_ms=start_ms, end_ms=start_ms + 500_000_000, limit=500)
    assert wide["total"] == 500_000
    assert wide["sampled"] is True
    assert 0 < len(wide["markers"]) <= 500
    times = [m["timeMs"] for m in wide["markers"]]
    assert times == sorted(times)

    # Unsorted input timestamps + null/NaN prices slice chronologically without TypeError
    messy_path = tmp_path / "messy_markers.parquet"
    messy_table = pa.table({
        "time": pa.array([1_700_000_030_000, 1_700_000_010_000, 1_700_000_020_000, 1_700_000_040_000], type=pa.int64()),
        "side": pa.array(["sell", "buy", "buy", "sell"]),
        "price": pa.array([103.0, 101.0, None, float("nan")], type=pa.float64()),
        "quantity": pa.array([1.0, 2.0, 1.0, 1.0], type=pa.float64()),
    })
    pq.write_table(messy_table, messy_path)
    messy_res = research.slice_marker_parquet(messy_path, limit=3)
    assert [m["timeMs"] for m in messy_res["markers"]] == sorted(m["timeMs"] for m in messy_res["markers"])
    assert all(np.isfinite(m["price"]) for m in messy_res["markers"])

    # Post-import pruning preserves referenced .markers.parquet and removes unreferenced ones
    stale_digest = "b" * 64
    (chart_data / "research_layers" / f"{stale_digest}.json").write_text("{}", encoding="utf-8")
    (chart_data / "research_layers" / f"{stale_digest}.markers.parquet").write_bytes(b"stale")
    removed = profile_migration._prune_unreferenced_research_layers(chart_data, {digest})
    assert removed == 2
    assert sidecar.is_file()
    assert not (chart_data / "research_layers" / f"{stale_digest}.markers.parquet").exists()


def test_marker_file_validation_and_routes_get_and_post(tmp_path: Path):
    module_data = tmp_path / "modules"
    quant_dir = module_data / "quant"
    chart_dir = module_data / "chart"
    quant_dir.mkdir(parents=True)
    chart_dir.mkdir(parents=True)

    # Millisecond timestamps also supported
    ms_parquet = quant_dir / "ms_markers.parquet"
    start_ms = 1_700_000_000_000
    ref = _write_marker_parquet(ms_parquet, 200, start_ms=start_ms, step_ms=60_000, as_ns=False, row_group_size=100)

    # Tampered sha256 rejected
    bad_ref = FileRef(path=ref.path, sha256="0" * 64, bytes=ref.bytes)
    with pytest.raises(ContractError) as exc_bad:
        research.resolve_marker_file(bad_ref, module_data)
    assert exc_bad.value.code == "invalid_input"

    # Path outside module_data rejected
    outside = tmp_path / "outside.parquet"
    _write_marker_parquet(outside, 10, as_ns=False)
    outside_ref = _sha256_ref(outside)
    with pytest.raises(ContractError) as exc_out:
        research.resolve_marker_file(outside_ref, module_data)
    assert exc_out.value.code == "invalid_input"

    # Unified route integration: POST /layers/markers for persisted chart layers & embedded markerFile
    inst = _sample_instrument()
    store = Store(chart_dir / "chart.db")
    layer_store = research.LayerStore(chart_dir / "research_layers")
    market = _fake_market(inst)
    charts = Charts(store, market, lambda _ws, _ev: None, layer_store=layer_store, module_data=module_data)

    layer = ResearchLayer(
        id="lay-ms",
        label="MS Layer",
        instrumentId=inst["instrumentId"],
        timeframe="1m",
        adjustment="raw",
        window=ResearchWindow(**{"from": "2023-11-14T22:13:20Z", "to": "2023-11-15T01:40:00Z"}),
        panes=[],
        series=[],
        markers=[],
        markerFile=ref,
    )
    created = asyncio.run(charts.create("ws-1", inst["instrumentId"], "1m", None, None, layers=[layer]))
    chart_id = created["chartId"]
    digest = charts.entry("ws-1", chart_id).document.layers[0].digest

    app = ChartApp.__new__(ChartApp)
    app.charts = charts
    app.layer_store = layer_store
    app.module_data = module_data

    # Test unified POST /layers/markers via real FastAPI router
    dummy_handlers = {path: AsyncMock(return_value={}) for path in routes.ROUTES}
    dummy_handlers["/layers/stored"] = app.stored_layer
    dummy_handlers["/layers/markers"] = app.slice_layer_markers
    app.handlers = lambda: dummy_handlers  # type: ignore[method-assign]
    app.export_download = lambda *_a: None  # type: ignore[method-assign]

    client = TestClient(routes.router(app))

    # /layers/stored returns digest, hasMarkerFile, markerCount and no stale external markerFile path
    stored_resp = client.post(
        "/layers/stored",
        json={"chartId": chart_id, "id": "lay-ms"},
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert stored_resp.status_code == 200
    stored_body = stored_resp.json()
    assert stored_body["digest"] == digest
    assert stored_body["hasMarkerFile"] is True
    assert stored_body["markerCount"] == 200
    assert "markerFile" not in stored_body

    # Duplicate GET route was removed in favor of unified POST /layers/markers
    legacy_get = client.get(
        f"/charts/{chart_id}/layers/{digest}/markers",
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert legacy_get.status_code == 404

    # Unified POST /layers/markers with chartId + digest
    chart_post = client.post(
        "/layers/markers",
        json={"chartId": chart_id, "digest": digest, "start": start_ms + 10 * 60_000, "end": start_ms + 29 * 60_000, "limit": 100},
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert chart_post.status_code == 200
    slice_data = chart_post.json()
    assert slice_data["total"] == 20
    assert slice_data["sampled"] is False
    assert len(slice_data["markers"]) == 20

    # Unknown digest or cross-workspace chart rejected with 404
    bad_ws = client.post(
        "/layers/markers",
        json={"chartId": chart_id, "digest": digest},
        headers={"x-talyx-workspace": "ws-other"},
    )
    assert bad_ws.status_code == 404
    bad_digest = client.post(
        "/layers/markers",
        json={"chartId": chart_id, "digest": "f" * 64},
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert bad_digest.status_code == 404

    # POST /layers/markers for embedded layer_chart using markerFile directly
    post_resp = client.post(
        "/layers/markers",
        json={"markerFile": ref.model_dump(), "start": start_ms, "end": start_ms + 9 * 60_000, "limit": 50},
        headers={"x-talyx-workspace": "ws-1"},
    )
    assert post_resp.status_code == 200
    post_body = post_resp.json()
    assert post_body["total"] == 10
    assert post_body["sampled"] is False
    assert len(post_body["markers"]) == 10

    store.close()


# ── 5. Acyclic dependency guard ──────────────────────────────────────────────


def test_chart_backend_has_no_reverse_dependency_on_quant_or_market_backend():
    chart_backend = Path("modules/chart/backend")
    forbidden_prefixes = ("modules.quant", "modules.market.backend")
    violations: list[str] = []
    for py_file in chart_backend.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(forbidden_prefixes):
                        violations.append(f"{py_file}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith(forbidden_prefixes):
                    violations.append(f"{py_file}:{node.lineno}: from {node.module}")
    assert violations == []


# ── 6. W1-C Architecture Convergence Regressions ─────────────────────────────


def test_timeframe_ms_monthly_1M_vs_minute_1m_regression():
    """Verify '1M' resolves to 30 days (not 1 minute) via vocabulary.identity across feeds and orderflow_alerts."""
    assert feeds.timeframe_ms("1M") == 30 * 86_400_000
    assert feeds.timeframe_ms("1mo") == 30 * 86_400_000
    assert feeds.timeframe_ms("3M") == 90 * 86_400_000
    assert feeds.timeframe_ms("1m") == 60_000
    assert feeds.timeframe_ms("1s") == 1_000
    assert feeds.timeframe_ms("1y") == 365 * 86_400_000

    assert orderflow_alerts.timeframe_ms("1M") == 30 * 86_400_000
    assert orderflow_alerts.timeframe_ms("1mo") == 30 * 86_400_000
    assert orderflow_alerts.timeframe_ms("1m") == 60_000
    assert orderflow_alerts.timeframe_ms("5s") == 5_000
    assert orderflow_alerts.timeframe_ms("bad") is None


def test_layer_store_content_addressed_without_path_and_resolve_cache(tmp_path: Path, monkeypatch):
    """Identical Parquet content at two different temp paths produces the exact same digest with no stale markerFile,
    and resolve_marker_file caches SHA-256 verification by (resolved_path, st_mtime_ns, st_size, expected_sha256)."""
    module_data = tmp_path / "modules"
    q_dir = module_data / "quant"
    c_dir = module_data / "chart"
    q_dir.mkdir(parents=True)
    c_dir.mkdir(parents=True)

    path_a = q_dir / "temp_a" / "markers.parquet"
    path_b = q_dir / "temp_b" / "markers.parquet"
    path_a.parent.mkdir()
    path_b.parent.mkdir()
    ref_a = _write_marker_parquet(path_a, 50, as_ns=False)
    path_b.write_bytes(path_a.read_bytes())
    ref_b = FileRef(path=str(path_b), sha256=ref_a.sha256, bytes=ref_a.bytes)

    def _make_layer(ref: FileRef) -> ResearchLayer:
        return ResearchLayer(
            id="run-same",
            label="Same Content",
            instrumentId="inst-fx-eurusd",
            timeframe="1m",
            adjustment="raw",
            window=ResearchWindow(**{"from": "2023-11-14T22:13:20Z", "to": "2023-11-14T23:13:20Z"}),
            panes=[],
            series=[],
            markers=[],
            markerFile=ref,
        )

    store = research.LayerStore(c_dir / "research_layers")
    digest_a = store.write(_make_layer(ref_a), module_data=module_data)
    digest_b = store.write(_make_layer(ref_b), module_data=module_data)
    assert digest_a == digest_b

    stored = store.read(digest_a)
    assert "markerFile" not in stored
    assert stored["hasMarkerFile"] is True
    assert stored["markerCount"] == 50

    # Different Parquet content must yield a different digest
    path_c = q_dir / "temp_c" / "markers.parquet"
    path_c.parent.mkdir()
    ref_c = _write_marker_parquet(path_c, 60, as_ns=False)
    digest_c = store.write(_make_layer(ref_c), module_data=module_data)
    assert digest_c != digest_a

    # Verify resolve_marker_file LRU cache avoids repeated SHA-256 hashing on unchanged file
    research._validate_marker_file_cached.cache_clear()
    hash_calls = 0
    orig_sha = research._sha256_file

    def _counting_sha(p: Path):
        nonlocal hash_calls
        hash_calls += 1
        return orig_sha(p)

    monkeypatch.setattr(research, "_sha256_file", _counting_sha)
    for _ in range(5):
        resolved = research.resolve_marker_file(ref_a, module_data)
        assert resolved == path_a.resolve()
    assert hash_calls == 1

    # Rewriting file with new content/size misses cache and rejects mismatched sha256
    _write_marker_parquet(path_a, 55, as_ns=False)
    with pytest.raises(ContractError) as exc_mod:
        research.resolve_marker_file(ref_a, module_data)
    assert exc_mod.value.code == "invalid_input"


def test_chart_app_prunes_orphan_research_layers_across_lifecycle(tmp_path: Path):
    """Startup, chart delete, unsaved workspace close, and workspace delete all prune orphaned research_layers."""
    module_data = tmp_path / "modules"
    chart_data = module_data / "chart"
    quant_dir = module_data / "quant"
    chart_data.mkdir(parents=True)
    quant_dir.mkdir(parents=True)

    # Pre-seed an orphan before ChartApp startup
    layers_dir = chart_data / "research_layers"
    layers_dir.mkdir(parents=True)
    orphan = "a" * 64
    (layers_dir / f"{orphan}.json").write_text("{}", encoding="utf-8")
    (layers_dir / f"{orphan}.markers.parquet").write_bytes(b"orphan")

    inst = _sample_instrument()
    ctx = SimpleNamespace()
    app = ChartApp(ctx, chart_data, tmp_path / "indicators")
    app.market = _fake_market(inst)
    app.charts.market = app.market
    app.charts.module_data = module_data

    # Startup initialization pruned the pre-existing orphan
    assert not (layers_dir / f"{orphan}.json").exists()
    assert not (layers_dir / f"{orphan}.markers.parquet").exists()

    def _make_layer(layer_id: str, count: int) -> ResearchLayer:
        pq_path = quant_dir / f"{layer_id}.parquet"
        ref = _write_marker_parquet(pq_path, count, as_ns=False)
        return ResearchLayer(
            id=layer_id,
            label=layer_id,
            instrumentId=inst["instrumentId"],
            timeframe="1m",
            adjustment="raw",
            window=ResearchWindow(**{"from": "2023-11-14T22:13:20Z", "to": "2023-11-14T23:13:20Z"}),
            panes=[],
            series=[],
            markers=[],
            markerFile=ref,
        )

    async def scenario():
        # 1. Create two charts in ws-1, delete one -> deleted chart's sidecars pruned, survivor kept
        c1 = await app.charts.create("ws-1", inst["instrumentId"], "1m", None, None, layers=[_make_layer("l1", 10)])
        c2 = await app.charts.create("ws-1", inst["instrumentId"], "1m", None, None, layers=[_make_layer("l2", 20)])
        d1 = app.charts.entry("ws-1", c1["chartId"]).document.layers[0].digest
        d2 = app.charts.entry("ws-1", c2["chartId"]).document.layers[0].digest
        assert (layers_dir / f"{d1}.json").is_file() and (layers_dir / f"{d1}.markers.parquet").is_file()
        assert (layers_dir / f"{d2}.json").is_file() and (layers_dir / f"{d2}.markers.parquet").is_file()

        await app.delete_chart("ws-1", c1["chartId"])
        assert not (layers_dir / f"{d1}.json").exists()
        assert not (layers_dir / f"{d1}.markers.parquet").exists()
        assert (layers_dir / f"{d2}.json").is_file() and (layers_dir / f"{d2}.markers.parquet").is_file()

        # 2. Save c2, create unsaved c3 in ws-1, close ws-1 -> c3's sidecar pruned, saved c2's kept
        app.charts.save("ws-1", [{"chartId": c2["chartId"], "revision": c2["revision"]}])
        c3 = await app.charts.create("ws-1", inst["instrumentId"], "1m", None, None, layers=[_make_layer("l3", 30)])
        d3 = app.charts.entry("ws-1", c3["chartId"]).document.layers[0].digest
        assert (layers_dir / f"{d3}.markers.parquet").is_file()
        app.workspace_closed("ws-1")
        assert not (layers_dir / f"{d3}.json").exists()
        assert not (layers_dir / f"{d3}.markers.parquet").exists()
        assert (layers_dir / f"{d2}.json").is_file() and (layers_dir / f"{d2}.markers.parquet").is_file()

        # 3. delete_workspace removes ws-1's saved chart and prunes d2
        await app.delete_workspace("ws-1", preview=False)
        assert not (layers_dir / f"{d2}.json").exists()
        assert not (layers_dir / f"{d2}.markers.parquet").exists()
        await app.close()

    asyncio.run(scenario())


def test_feed_mode_transitions_and_hub_pin_cleanup():
    """Verify FeedMode explicit state machine transitions and Hub.pin cancellation-safe release."""
    inst = _sample_instrument()
    market = _fake_market(inst)
    series = market.default_series(inst, "1m")
    hub = Hub(market)

    feed = Feed(hub, "k-mode", inst, series, None)
    assert feed.mode is FeedMode.LIVE_SYNCING
    assert not feed.is_historical and not feed.is_reattaching and not feed.is_ended

    feed.mark_live_ready()
    assert feed.mode is FeedMode.LIVE_READY
    assert feed.ready.is_set() and feed.whole.is_set()

    feed.enter_historical()
    assert feed.mode is FeedMode.HISTORICAL_WINDOW
    assert feed.is_historical and feed._historical
    assert not feed.is_reattaching and not feed.is_ended

    feed.enter_reattaching()
    assert feed.mode is FeedMode.REATTACHING
    assert feed.is_reattaching and feed._reattaching
    assert not feed.is_historical

    feed.mark_ended()
    assert feed.mode is FeedMode.ENDED
    assert feed.is_ended and feed._ended

    # Hub.pin increments on entry and safely releases on normal exit and error exit
    async def check_pin():
        feed.users = 1
        hub.feeds[feed.key] = feed
        async with hub.pin(feed):
            assert feed.users == 2
        assert feed.users == 1

        with pytest.raises(ValueError, match="boom"):
            async with hub.pin(feed):
                assert feed.users == 2
                raise ValueError("boom")
        assert feed.users == 1

    asyncio.run(check_pin())
