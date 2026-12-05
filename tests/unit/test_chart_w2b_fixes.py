"""Wave 2 Track 2B Chart backend regression tests covering P0/P1/P2 fixes with real SQLite and real operators."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend.charts import normalize_price_basis, supports_price_basis
from modules.chart.backend.feeds import Feed
from modules.chart.backend.flows import ChartFlow
from modules.chart.backend.migration import (
    MIGRATION_ID,
    _formula_operand,
    convert_legacy_screen,
    start_migration,
)
from modules.chart.backend.orderflow import (
    NativeOrderFlowManager,
    native_catalog_entry,
)
from modules.chart.backend.orderflow_alerts import FootprintAlertSession
from modules.chart.backend.pine.engine import Definition, Instance, PineEngine
from modules.chart.backend.pine.indicators import Catalog
from modules.chart.backend.research import LayerStore, migrate_v1_to_v2
from modules.chart.backend.store import Store


def _sample_v1_layer(layer_id: str = "layer-1") -> dict:
    return {
        "id": layer_id,
        "label": "Strategy Equity",
        "instrumentId": "vi2_aapl",
        "timeframe": "1d",
        "adjustment": "split",
        "window": {"from": "2025-01-01T00:00:00Z", "to": "2025-01-10T00:00:00Z"},
        "panes": [],
        "series": [
            {
                "key": "equity",
                "name": "Equity",
                "pane": "price",
                "role": "main",
                "style": "line",
                "points": [{"time": "2025-01-02T00:00:00Z", "value": 100.0}],
            }
        ],
        "markers": [],
    }


# ── P0 #1: migrate_v1_to_v2 corrupt changes isolation ────────────────────────


def test_p0_1_migrate_v1_to_v2_isolates_corrupt_changes_rows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = tmp_path / "chart.db"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE charts (id TEXT PRIMARY KEY, document TEXT, saved_document TEXT)")
    db.execute("CREATE TABLE changes (kind TEXT, original TEXT, changed TEXT)")

    valid_chart_doc = json.dumps({"id": "c1", "layers": [_sample_v1_layer("l-chart")]})
    valid_change_doc = json.dumps({"id": "c1", "layers": [_sample_v1_layer("l-undo")]})
    corrupt_layer_doc = json.dumps({
        "id": "c-old",
        "layers": [{"id": "broken-layer", "label": "Missing required v2 fields"}],
    })

    db.execute("INSERT INTO charts (id, document, saved_document) VALUES (?, ?, ?)", ("c1", valid_chart_doc, valid_chart_doc))
    # Row 1: broken JSON in historical undo table
    db.execute("INSERT INTO changes (kind, original, changed) VALUES ('chart', ?, ?)", ("{truncated-json", None))
    # Row 2: legacy invalid ResearchLayer missing timeframe/window/instrumentId
    db.execute("INSERT INTO changes (kind, original, changed) VALUES ('chart', ?, ?)", (corrupt_layer_doc, corrupt_layer_doc))
    # Row 3: valid historical undo row that MUST still be externalized
    db.execute("INSERT INTO changes (kind, original, changed) VALUES ('chart', ?, ?)", (valid_change_doc, valid_change_doc))
    db.commit()
    db.close()

    with caplog.at_level("WARNING"):
        migrate_v1_to_v2(tmp_path)

    check = sqlite3.connect(db_path)
    doc_raw, saved_raw = check.execute("SELECT document, saved_document FROM charts WHERE id = 'c1'").fetchone()
    migrated_doc = json.loads(doc_raw)
    migrated_saved = json.loads(saved_raw)
    assert "digest" in migrated_doc["layers"][0]
    assert "series" not in migrated_doc["layers"][0]
    assert migrated_doc["layers"][0]["digest"] == migrated_saved["layers"][0]["digest"]

    layer_store = LayerStore(tmp_path / "research_layers")
    loaded = layer_store.read(migrated_doc["layers"][0]["digest"])
    assert loaded["id"] == "l-chart"

    change_rows = check.execute("SELECT rowid, original FROM changes ORDER BY rowid").fetchall()
    check.close()
    assert change_rows[0][1] == "{truncated-json"
    migrated_undo = json.loads(change_rows[2][1])
    assert "digest" in migrated_undo["layers"][0]
    assert "series" not in migrated_undo["layers"][0]
    assert any("v1->v2 migration" in rec.message for rec in caplog.records)


# ── P0 #2: Legacy migration formula conversion & transient retries ─────────


def test_p0_2_migration_formula_operand_expands_composite_sources_and_empty_conditions() -> None:
    expr_hlc3, err = _formula_operand({
        "kind": "indicator",
        "definition": {"source": "builtin", "id": "sma"},
        "params": {"length": 20, "source": "hlc3"},
    })
    assert err is None
    assert expr_hlc3 == "sma((high + low + close) / 3, 20)"

    expr_hl2, err = _formula_operand({
        "kind": "indicator",
        "definition": {"source": "builtin", "id": "ema"},
        "params": {"length": 10, "source": "hl2"},
    })
    assert err is None
    assert expr_hl2 == "ema((high + low) / 2, 10)"

    expr_ohlc4, err = _formula_operand({
        "kind": "indicator",
        "definition": {"source": "builtin", "id": "rsi"},
        "params": {"length": 14, "source": "ohlc4"},
    })
    assert err is None
    assert expr_ohlc4 == "rsi((open + high + low + close) / 4, 14)"

    expr_macd, err = _formula_operand({
        "kind": "indicator",
        "definition": {"source": "builtin", "id": "macd"},
        "params": {"fast": 12, "slow": 26, "signal": 9, "source": "hlc3"},
        "output": "hist",
    })
    assert err is None
    assert expr_macd == "macd_hist((high + low + close) / 3, 12, 26, 9)"

    expr_boll, err = _formula_operand({
        "kind": "indicator",
        "definition": {"source": "builtin", "id": "bbands"},
        "params": {"length": 20, "mult": 2, "source": "hl2"},
        "output": "upper",
    })
    assert err is None
    assert expr_boll == "bb_upper((high + low) / 2, 20, 2)"

    bad_src_expr, bad_reason = _formula_operand({
        "kind": "indicator",
        "definition": {"source": "builtin", "id": "sma"},
        "params": {"length": 20, "source": "unknown_field"},
    })
    assert bad_src_expr is None
    assert "unsupported price field" in (bad_reason or "")

    empty_screen = convert_legacy_screen({
        "id": "scr-empty",
        "name": "Empty Screen",
        "scope": {"kind": "market", "market": "US"},
        "conditions": [],
    })
    assert empty_screen["mode"] == "draft"
    assert empty_screen["formula"] is None
    assert empty_screen["draftNote"]
    assert "()" not in empty_screen["draftNote"]


def test_p0_2_migration_retries_provider_restarted_and_transport_errors(tmp_path: Path) -> None:
    async def _run() -> None:
        store = Store(tmp_path / "chart.db")
        try:
            store.put_object(
                "watchlist",
                {"id": "wl-1", "name": "My List", "revision": 1, "sections": [{"id": "s1", "name": "", "members": []}]},
                "ws-1",
            )
            attempts = {"count": 0}

            async def fake_call(action: str, payload: dict):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise ContractError("provider_restarted", "Market restarted mid-call")
                if attempts["count"] == 2:
                    raise TimeoutError("Market transport timed out")
                return {"ok": True}

            app = SimpleNamespace(
                store=store,
                ctx=SimpleNamespace(call=fake_call),
                migration_task=None,
            )
            done_immediately = await start_migration(app, delays=(0.01, 0.01))
            assert done_immediately is False
            assert app.migration_task is not None
            await asyncio.wait_for(app.migration_task, timeout=2.0)

            assert attempts["count"] >= 3
            assert store.object("migration", MIGRATION_ID) is not None
        finally:
            store.close()

    asyncio.run(_run())


# ── P1 #5: Orderflow pagination, ProjectedFeed, on_appended, dedup, attach, Catalog ──


class _FakeFeed:
    def __init__(self, key: str, times: list[int], closes: list[float], *, projected: bool = False,
                 source_times: list[int] | None = None, timeframe: str = "1h", client=None):
        self.key = key
        self.projected = projected
        self.raw = self
        self.instrument = {"instrumentId": "vi1_okx_btc"}
        self.series = {"timeframe": timeframe}
        self.syminfo = {"timezone": "UTC"}
        self.ready = asyncio.Event()
        self.ready.set()
        self.listeners: list = []
        self.forming: dict | None = None
        self.forming_seq = 1
        step = 3_600_000 if timeframe == "1h" else 60_000
        self.columns: dict = {
            "time": list(times),
            "closeTime": [t + step for t in times],
            "open": list(closes),
            "high": [c + 1.0 for c in closes],
            "low": [c - 1.0 for c in closes],
            "close": list(closes),
            "volume": [10.0 for _ in closes],
        }
        if source_times is not None:
            self.columns["sourceTime"] = list(source_times)
        self.hub = SimpleNamespace(market=SimpleNamespace(client=client))


def test_p1_5_orderflow_cvd_lower_tf_follows_next_cursor_and_on_appended() -> None:
    async def _run() -> None:
        t0 = 1_700_000_000_000
        t1 = t0 + 3_600_000
        t2 = t1 + 3_600_000
        cursors_seen: list[str | None] = []

        async def fake_read_data(req: dict):
            cursors_seen.append(req.get("cursor"))
            if req.get("cursor") is None:
                return {
                    "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                    "rows": [
                        [t0 + 60_000, 100.0, 101.0, 10.0, 8.0, 2.0],  # +6
                    ],
                    "nextCursor": "page-2",
                }
            return {
                "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                "rows": [
                    [t1 + 60_000, 101.0, 102.0, 10.0, 3.0, 7.0],  # -4
                    [t2 + 60_000, 102.0, 103.0, 10.0, 9.0, 1.0],  # +8 (used after on_appended)
                ],
                "nextCursor": None,
            }

        feed = _FakeFeed("s1", [t0, t1], [100.0, 101.0], client=SimpleNamespace(read_data=fake_read_data))
        mgr = NativeOrderFlowManager()
        events: list[dict] = []
        inst = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, events.append)
        assert inst._lower_tf_task is not None
        await inst._lower_tf_task

        assert cursors_seen[:2] == [None, "page-2"]
        assert inst.output is not None
        # Bar 0: +6, Bar 1: +6 + (-4) = +2 (from page 2!)
        assert inst.output["values"]["cvd"] == [6.0, 2.0]

        # Trigger on_appended with a new bar missing direct trade delta -> must schedule lower-TF refinement!
        feed.columns["time"].append(t2)
        feed.columns["closeTime"].append(t2 + 3_600_000)
        feed.columns["open"].append(102.0)
        feed.columns["high"].append(103.0)
        feed.columns["low"].append(101.0)
        feed.columns["close"].append(102.0)
        feed.columns["volume"].append(10.0)
        inst.on_appended(feed, 1)
        assert inst._lower_tf_task is not None
        await inst._lower_tf_task
        assert inst.output["values"]["cvd"] == [6.0, 2.0, 10.0]

        # Late attacher receives BOTH replace AND forming update
        feed.forming = {"time": t2 + 3_600_000, "open": 102.0, "close": 104.0, "volume": 5.0, "buyVolume": 4.0, "sellVolume": 1.0}
        inst.on_forming(feed)
        late_events: list[dict] = []
        await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, late_events.append)
        assert [ev["op"] for ev in late_events] == ["replace", "update"]
        assert late_events[1]["values"]["cvd"] == [13.0]
        mgr.detach(inst, late_events.append)
        mgr.detach(inst, events.append)

    asyncio.run(_run())


def test_p1_5_orderflow_projected_feed_source_time_and_brick_skip() -> None:
    async def _run() -> None:
        t0 = 1_700_000_000_000
        t1 = t0 + 3_600_000
        calls = {"ha": 0, "renko": 0}

        async def ha_read_data(_req):
            calls["ha"] += 1
            return {
                "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                "rows": [[t0 + 60_000, 10.0, 11.0, 10.0, 7.0, 2.0]],
            }

        # Heikin Ashi: projected=True with strictly increasing sourceTime -> aligns via sourceTime
        ha_feed = _FakeFeed(
            "ha", [t0 + 1, t1 + 1], [10.0, 11.0],
            projected=True, source_times=[t0, t1],
            client=SimpleNamespace(read_data=ha_read_data),
        )
        mgr = NativeOrderFlowManager()
        inst_ha = await mgr.attach(ha_feed, {"source": "builtin", "id": "delta"}, {"mode": "auto"}, lambda _: None)
        assert inst_ha._lower_tf_task is not None
        await inst_ha._lower_tf_task
        assert calls["ha"] == 1
        assert inst_ha.output is not None
        assert inst_ha.output["values"]["delta"][0] == 5.0

        # Renko: projected=True with repeated sourceTime -> skips lower-TF alignment instead of corrupting bricks
        async def renko_read_data(_req):
            calls["renko"] += 1
            return {"columns": [], "rows": []}

        renko_feed = _FakeFeed(
            "renko", [t0, t0 + 1], [10.0, 12.0],
            projected=True, source_times=[t0, t0],
            client=SimpleNamespace(read_data=renko_read_data),
        )
        inst_renko = await mgr.attach(renko_feed, {"source": "builtin", "id": "delta"}, {"mode": "auto"}, lambda _: None)
        assert inst_renko._lower_tf_task is None
        assert calls["renko"] == 0
        inst_ha.close()
        inst_renko.close()

    asyncio.run(_run())


def test_p1_5_footprint_alert_session_deduplicates_closed_and_forming_frames() -> None:
    feed = _FakeFeed("fp", [1_700_000_000_000], [100.0], timeframe="5m")
    out: list[dict] = []
    session = FootprintAlertSession(feed, feed, {}, out.append)
    bar = {
        "time": 1_700_000_000_000,
        "buyImbalanceRuns": [{"fromPrice": 100, "toPrice": 102, "count": 3}],
        "sellImbalanceRuns": [],
        "poc": 101.0,
        "delta": 25.0,
    }
    # Duplicate forming updates produce only one broadcast
    session.handle_item({"type": "bar", "bar": bar, "closed": False})
    session.handle_item({"type": "bar", "bar": bar, "closed": False})
    assert len(out) == 1
    assert out[0]["op"] == "update"

    # Duplicate closed bar events on same timestamp & condition state produce only one append
    session.handle_item({"type": "bar", "bar": bar, "closed": True})
    session.handle_item({"type": "bar", "bar": bar, "closed": True})
    assert len(out) == 2
    assert out[1]["op"] == "append"


def test_p1_5_catalog_refs_hides_duplicate_cvd_and_native_i18n(tmp_path: Path) -> None:
    catalog = Catalog(SimpleNamespace(), tmp_path / "indicators")
    refs = catalog.refs()
    builtin_ids = [r["id"] for r in refs if r["source"] == "builtin"]
    assert builtin_ids.count("cvd") == 1
    assert "cumulative_volume_delta" not in builtin_ids
    # Saved old charts referencing cumulative_volume_delta still resolve cleanly
    legacy_def = catalog.definition({"source": "builtin", "id": "cumulative_volume_delta"})
    assert legacy_def.path.name == "cumulative_volume_delta.py"

    entry = native_catalog_entry({"source": "builtin", "id": "liquidity_heatmap"})
    assert entry["description"]
    assert entry["category"]
    assert entry["inputs"][0]["tooltip"]


def test_p1_5_pine_engine_attach_replays_forming_frame(tmp_path: Path) -> None:
    async def _run() -> None:
        engine = PineEngine(tmp_path / "logs")
        defn = Definition(digest="d1", path=tmp_path / "vol.py")
        params: dict = {}
        share = ("feed-1", defn, json.dumps(params, sort_keys=True))
        inst = Instance("inst-1", "feed-1", defn, params)
        inst.output = {
            "meta": [{"id": "volume", "kind": "plot"}],
            "behindChart": False,
            "noScale": True,
            "time": [1000, 2000],
            "values": {"volume": [10.0, 20.0]},
            "colors": {},
            "drawings": None,
            "forming": {"op": "update", "time": [3000], "values": {"volume": [42.0]}, "colors": {}},
        }
        engine.instances[share] = inst

        received: list[dict] = []
        await engine.attach("feed-1", defn, params, received.append)
        assert [msg["op"] for msg in received] == ["replace", "update"]
        assert received[1]["values"]["volume"] == [42.0]

    asyncio.run(_run())


# ── P1 #6: ChartFlow.backfill releases self.lock during network/disk I/O ────


def test_p1_6_flows_backfill_releases_lock_during_io_and_revalidates_generation() -> None:
    async def _run() -> None:
        io_entered = asyncio.Event()
        io_release = asyncio.Event()

        class _SlowBaseFeed:
            def __init__(self) -> None:
                self.key = "s1@chart-1"
                self.raw = self
                self.users = 1
                self.has_more_before = True
                self.limit_reached = False

            async def wait_whole(self, *, latest_rows: int | None = None) -> None:
                return

            async def backfill(self, *, to: int | None, bars: int | None) -> dict:
                io_entered.set()
                await io_release.wait()
                return {"loaded": 50, "reachedStart": False, "limitReached": False}

        class _FakeHub:
            def __init__(self) -> None:
                self.released: list = []

            async def release(self, feed) -> None:
                feed.users -= 1
                self.released.append(feed)

        base = _SlowBaseFeed()
        hub = _FakeHub()
        flow = ChartFlow.__new__(ChartFlow)
        flow.lock = asyncio.Lock()
        flow.hub = hub
        flow._closed = False
        flow.failure = None
        flow.extended = True
        flow.feed = base
        flow.feed_revision = 3
        flow.wanted_revision = 3
        flow.feed_spec = ("s1", "candles", None)
        flow.wanted_spec = ("s1", "candles", None)

        task = asyncio.create_task(flow.backfill(to=None, bars=50))
        await asyncio.wait_for(io_entered.wait(), timeout=1.0)

        # Lock MUST NOT be held while base.backfill() is performing network/disk I/O!
        assert not flow.lock.locked()
        async with flow.lock:
            pass

        io_release.set()
        result = await asyncio.wait_for(task, timeout=1.0)
        assert result["loaded"] == 50
        assert base.users == 1  # pinned +1 then released -1

        # Now verify generation re-validation: if feed_revision changes during I/O, backfill rejects stale result.
        io_entered.clear()
        io_release.clear()
        stale_task = asyncio.create_task(flow.backfill(to=None, bars=50))
        await asyncio.wait_for(io_entered.wait(), timeout=1.0)
        async with flow.lock:
            flow.feed_revision = 4
        io_release.set()
        with pytest.raises(ContractError) as exc_info:
            await stale_task
        assert exc_info.value.code == "unavailable"
        assert base.users == 1

    asyncio.run(_run())


# ── P1 #11: priceBasis derivative vs spot normalization ─────────────────────


def test_p1_11_price_basis_derivative_vs_spot_normalization() -> None:
    swap = {"instrumentId": "vi1_btc_swap", "marketType": "swap"}
    future = {"instrumentId": "vi1_btc_fut", "marketType": "future"}
    spot = {"instrumentId": "vi2_aapl", "marketType": "spot"}

    assert supports_price_basis(swap) is True
    assert supports_price_basis(future) is True
    assert supports_price_basis(spot) is False

    assert normalize_price_basis(swap, "mark") == "mark"
    assert normalize_price_basis(future, "index") == "index"
    assert normalize_price_basis(spot, "mark") == "last"
    assert normalize_price_basis(spot, "index") == "last"
    assert normalize_price_basis(spot, None) is None


# ── P2 #15: NVDA cold equity precision & terms retry ────────────────────────


def test_p2_15_nvda_cold_equity_precision_and_terms_retry() -> None:
    async def _run() -> None:
        terms_calls = {"count": 0}

        async def fake_price_increment(_inst):
            terms_calls["count"] += 1
            return None if terms_calls["count"] == 1 else "0.01"

        market = SimpleNamespace(price_increment=fake_price_increment)
        hub = SimpleNamespace(market=market)
        nvda = {"instrumentId": "vi2_nvda", "assetClass": "equity", "venueId": "US", "displaySymbol": "NVDA"}
        feed = Feed(hub, "nvda:1d", nvda, {"seriesId": "nvda:1d", "timeframe": "1d"}, None, 1000)
        feed.terms = asyncio.create_task(feed.read_increment())
        await feed.terms
        assert feed.increment is None
        assert terms_calls["count"] == 1

        # Cold split-adjusted NVDA bars arrive with 4-decimal adjusted closes before Market caches terms
        page = {
            "columns": {
                "time": ["1700000000000000000", "1700086400000000000"],
                "closeTime": ["1700086400000000000", "1700172800000000000"],
                "open": ["134.1234", "135.2345"],
                "high": ["136.5678", "137.1111"],
                "low": ["133.9876", "134.5555"],
                "close": ["135.4275", "136.8125"],
                "volume": ["50000000", "51000000"],
            },
            "forming": None,
            "hasMoreBefore": False,
            "fill": {"state": "complete"},
        }
        await feed.replace(page)
        # Must format as 2-decimal equity tick (NOT 4 decimals) immediately
        assert feed.price_format == {"precision": 2, "minMove": 0.01}
        # And must retry read_increment() after whole replace completes
        assert feed.terms is not None
        await feed.terms
        assert terms_calls["count"] == 2
        assert feed.increment == "0.01"

    asyncio.run(_run())


# ── R1 #14: migrate_v1_to_v2 isolates corrupt rows in `charts` table ────────


def test_r1_14_migrate_v1_to_v2_isolates_corrupt_charts_rows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = tmp_path / "chart.db"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE charts (id TEXT PRIMARY KEY, document TEXT, saved_document TEXT)")
    db.execute("CREATE TABLE changes (kind TEXT, original TEXT, changed TEXT)")

    valid_doc = json.dumps({"id": "c-good", "layers": [_sample_v1_layer("l-good")]})
    invalid_layer_doc = json.dumps({"id": "c-bad-layer", "layers": [{"id": "broken", "label": "Missing fields"}]})
    db.execute("INSERT INTO charts (id, document, saved_document) VALUES (?, ?, ?)", ("c-bad-json", "{truncated", "{truncated"))
    db.execute("INSERT INTO charts (id, document, saved_document) VALUES (?, ?, ?)", ("c-bad-layer", invalid_layer_doc, invalid_layer_doc))
    db.execute("INSERT INTO charts (id, document, saved_document) VALUES (?, ?, ?)", ("c-good", valid_doc, valid_doc))
    db.commit()
    db.close()

    with caplog.at_level("WARNING"):
        migrate_v1_to_v2(tmp_path)

    check = sqlite3.connect(db_path)
    bad_json_doc = check.execute("SELECT document FROM charts WHERE id = 'c-bad-json'").fetchone()[0]
    good_doc_raw, good_saved_raw = check.execute("SELECT document, saved_document FROM charts WHERE id = 'c-good'").fetchone()
    check.close()
    assert bad_json_doc == "{truncated"
    good_doc = json.loads(good_doc_raw)
    good_saved = json.loads(good_saved_raw)
    assert "digest" in good_doc["layers"][0] and "series" not in good_doc["layers"][0]
    assert good_doc["layers"][0]["digest"] == good_saved["layers"][0]["digest"]
    assert any("v1->v2 migration" in rec.message for rec in caplog.records)


# ── R1 #15: Charts.resolve normalizes priceBasis even on same instrument ────


def test_r1_15_charts_resolve_normalizes_price_basis_on_same_instrument(tmp_path: Path) -> None:
    from modules.chart.backend.charts import Charts
    from modules.chart.backend.document import ChartDocument, Pane, SelectionSet

    async def _run() -> None:
        captured_choices: list[dict] = []

        def fake_default_series(inst, timeframe, **kwargs):
            captured_choices.append({"marketType": inst["marketType"], "timeframe": timeframe, **kwargs})
            return {
                "identityVersion": 1,
                "seriesId": f"ser-{inst['instrumentId']}-{timeframe}-{kwargs.get('price_basis', 'last')}",
                "instrumentId": inst["instrumentId"],
                "capability": "ohlcv",
                "timeframe": timeframe,
                "priceBasis": kwargs.get("price_basis") or "last",
                "sessionScope": "regular",
                "adjustment": kwargs.get("adjustment") or "raw",
                "adjustmentAnchor": None,
                "importId": None,
            }

        store = Store(tmp_path / "chart.db")
        try:
            charts = Charts(store, SimpleNamespace(default_series=fake_default_series), lambda *_a: None)
            spot_inst = {"instrumentId": "vi2_aapl", "venueId": "US", "symbol": "AAPL", "displaySymbol": "AAPL",
                         "marketType": "spot", "assetClass": "equity", "calendarId": "XNYS"}
            swap_inst = {"instrumentId": "vi1_btc_swap", "venueId": "okx", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTCUSDT.P",
                         "marketType": "swap", "assetClass": "crypto", "calendarId": "24_7"}

            spot_doc = ChartDocument(id="c1", instrument=spot_inst, series=fake_default_series(spot_inst, "1d"), panes=[Pane(id="price", height=3.0)])
            swap_doc = ChartDocument(id="c2", instrument=swap_inst, series=fake_default_series(swap_inst, "1d"), panes=[Pane(id="price", height=3.0)])
            captured_choices.clear()

            # Same-instrument SelectionSet trying to write priceBasis="mark" / "index" on spot equity -> normalized to "last"
            resolved_spot = await charts.resolve(spot_doc, [SelectionSet(type="selection.set", priceBasis="mark")])
            assert resolved_spot[0]["series"]["priceBasis"] == "last"
            resolved_spot_idx = await charts.resolve(spot_doc, [SelectionSet(type="selection.set", priceBasis="index")])
            assert resolved_spot_idx[0]["series"]["priceBasis"] == "last"

            # Same-instrument SelectionSet on perpetual swap preserves priceBasis="mark"
            resolved_swap = await charts.resolve(swap_doc, [SelectionSet(type="selection.set", priceBasis="mark")])
            assert resolved_swap[0]["series"]["priceBasis"] == "mark"
        finally:
            store.close()

    asyncio.run(_run())


# ── R1 #16: ChartFlow.backfill isolated release & re-entrant close ──────────


def test_r1_16_flows_backfill_releases_all_pinned_feeds_on_error_and_close_is_reentrant() -> None:
    async def _run() -> None:
        class _BaseFeed:
            def __init__(self, key: str) -> None:
                self.key = key
                self.raw = self
                self.users = 1
                self.has_more_before = True
                self.limit_reached = False
                self.listeners: list = []
                self.ready = asyncio.Event()
                self.ready.set()

            async def wait_whole(self, *, latest_rows: int | None = None) -> None:
                return

            async def backfill(self, *, to: int | None, bars: int | None) -> dict:
                return {"loaded": 10, "reachedStart": False, "limitReached": False}

        base = _BaseFeed("base")
        extended = _BaseFeed("extended")
        released: list[str] = []

        class _FlakyHub:
            async def release(self, feed) -> None:
                released.append(feed.key)
                feed.users -= 1
                if feed is base:
                    raise RuntimeError("base release failed")

        flow = ChartFlow.__new__(ChartFlow)
        flow.lock = asyncio.Lock()
        flow.hub = _FlakyHub()
        flow._closed = False
        flow.failure = None
        flow.extended = False
        flow.document = SimpleNamespace()
        flow.feed = base
        flow.feed_revision = 1
        flow.wanted_revision = 1
        flow.feed_spec = ("s1", "standard", None)
        flow.wanted_spec = ("s1", "standard", None)

        async def fake_switch(_doc, _spec, _rev):
            flow.feed = extended
            return True

        async def fake_follow_indicators(_doc):
            return None

        flow.switch_feed = fake_switch
        flow.follow_indicators = fake_follow_indicators

        with pytest.raises(RuntimeError, match="base release failed"):
            await flow.backfill(to=None, bars=50)
        # Even though releasing `base` failed, `extended` MUST still have been released (users back to 1)!
        assert released == ["base", "extended"]
        assert base.users == 1
        assert extended.users == 1

        # Re-entrant ChartFlow.close() clears self.feed before awaiting release so double-close releases once!
        release_count = {"n": 0}
        release_started = asyncio.Event()
        release_gate = asyncio.Event()

        class _SlowHub:
            async def release(self, feed) -> None:
                release_count["n"] += 1
                release_started.set()
                await release_gate.wait()
                feed.users -= 1

        close_feed = _BaseFeed("close-feed")
        flow2 = ChartFlow.__new__(ChartFlow)
        flow2.lock = asyncio.Lock()
        flow2.hub = _SlowHub()
        flow2._closed = False
        flow2._tasks = set()
        flow2.viewing = None
        flow2._acquire_task = None
        flow2.unlisten = None
        flow2.replay = None
        flow2.replay_bindings = {}
        flow2.bindings = {}
        flow2.comparisons = {}
        flow2.feed = close_feed
        close_feed.listeners.append(flow2)

        t1 = asyncio.create_task(flow2.close())
        await asyncio.wait_for(release_started.wait(), timeout=1.0)
        assert flow2.feed is None
        t2 = asyncio.create_task(flow2.close())
        release_gate.set()
        await asyncio.gather(t1, t2)
        assert release_count["n"] == 1
        assert close_feed.users == 0

    asyncio.run(_run())


# ── R1 #19: Orderflow LTF bounded_start_ms matches multi-page capability ────


def test_r1_19_orderflow_ltf_bounded_start_reaches_multi_page_window() -> None:
    from datetime import UTC, datetime

    async def _run() -> None:
        # 500 hourly bars = 30,000 1-minute sub-bars (3 pages of 10,000; far beyond old 9,500 cap!).
        hour_ms = 3_600_000
        t0 = 1_700_000_000_000
        times = [t0 + i * hour_ms for i in range(500)]
        seen_starts: list[int] = []

        async def fake_read_data(req: dict):
            dt_start = datetime.fromisoformat(req["start"].replace("Z", "+00:00"))
            seen_starts.append(int(dt_start.astimezone(UTC).timestamp() * 1000))
            return {
                "columns": [{"name": "time"}, {"name": "open"}, {"name": "close"}, {"name": "volume"}, {"name": "buyVolume"}, {"name": "sellVolume"}],
                "rows": [[t0 + 60_000, 100.0, 101.0, 10.0, 7.0, 3.0]],
                "nextCursor": None,
            }

        feed = _FakeFeed("s-multipage", times, [100.0] * len(times), timeframe="1h", client=SimpleNamespace(read_data=fake_read_data))
        mgr = NativeOrderFlowManager()
        inst = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, lambda _: None)
        assert inst._lower_tf_task is not None
        await inst._lower_tf_task
        # Lookback MUST reach all the way back to t0 (30,000 sub-bars < 99,500 multi-page cap, NOT truncated to 9,500)!
        assert seen_starts and seen_starts[0] == t0
        inst.close()

    asyncio.run(_run())
