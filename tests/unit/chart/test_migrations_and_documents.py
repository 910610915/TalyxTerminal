"""Chart storage migrations, document commands, flow lifecycle, research layers, and route framing."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import (
    actions,
    bars,
    changes,
    entry,
    flows,
    migration,
    models,
    object_actions,
    research,
    routes,
    wire,
)
from modules.chart.backend.app import ChartApp
from modules.chart.backend.charts import Charts, normalize_price_basis, supports_price_basis
from modules.chart.backend.commands import apply as apply_commands
from modules.chart.backend.document import (
    COMMANDS,
    PRICE_PANE,
    ChartDocument,
    DrawingAdd,
    Pane,
    SelectionSet,
)
from modules.chart.backend.feeds import Feed, Hub, ProjectedFeed
from modules.chart.backend.flows import ChartFlow
from modules.chart.backend.migration import (
    MIGRATION_ID,
    _formula_operand,
    convert_legacy_screen,
    start_migration,
)
from modules.chart.backend.models import ResearchLayer
from modules.chart.backend.pine import visible
from modules.chart.backend.pine.engine import Instance
from modules.chart.backend.pine.indicators import constants_of
from modules.chart.backend.research import LayerStore, migrate_v1_to_v2
from modules.chart.backend.store import Store
from modules.chart.backend.wire import ChartCreate, ChartSave
from tests.unit.chart.fake_market import BTC, ETH, FakeMarket, series_of
from tests.unit.chart.test_chart_flow import commit
from tests.unit.chart.test_public_actions import AI, opened


def _legacy_screen(screen_id: str, name: str, conditions: list[dict], timeframe: str = "1d") -> dict:
    return {
        "id": screen_id,
        "name": name,
        "revision": 1,
        "scope": {"kind": "market", "market": "US"},
        "timeframe": timeframe,
        "conditions": conditions,
    }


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


def _sample_btc_layer(layer_id: str = "run:mig") -> dict:
    return {
        "id": layer_id,
        "label": "Backtest #1",
        "instrumentId": BTC["instrumentId"],
        "timeframe": "1d",
        "adjustment": "raw",
        "window": {"from": "2025-06-02T00:00:00Z", "to": "2025-06-03T21:00:00Z"},
        "panes": [{"key": "equity", "title": "Equity", "position": "above"}],
        "series": [{
            "key": "nav",
            "name": "NAV",
            "pane": "equity",
            "role": "main",
            "style": "line",
            "points": [
                {"time": "2025-06-02T20:00:00Z", "value": 100.0},
                {"time": "2025-06-03T20:00:00Z", "value": 105.5},
            ],
        }],
        "markers": [
            {"time": "2025-06-02T13:30:00Z", "side": "buy", "price": 104.25, "quantity": 3.0},
        ],
    }


def test_migration_formula_mappings_and_corrupt_screen_isolation(tmp_path):
    """Built-in IDs map to Market formulas; unsupported ops become drafts; corrupt SQLite rows are isolated."""
    boll_screen = migration.convert_legacy_screen(_legacy_screen("sc-boll", "BB Upper", [{
        "left": {"kind": "price", "field": "close"},
        "op": "greater",
        "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "boll"}, "params": {"period": 20, "mult": 2}, "output": "Upper"},
    }]))
    assert boll_screen["mode"] == "formula"
    assert boll_screen["formula"] == "(close > bb_upper(close, 20, 2))"

    mom_screen = migration.convert_legacy_screen(_legacy_screen("sc-mom", "Momentum", [{
        "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "momentum"}, "params": {"period": 10}, "output": "momentum"},
        "op": "greater",
        "right": {"kind": "value", "value": 0.05},
    }]))
    assert mom_screen["mode"] == "formula"
    assert mom_screen["formula"] == "(pct_change(close, 10) > 0.05)"

    ch_screen = migration.convert_legacy_screen(_legacy_screen("sc-ch", "Enter", [{
        "left": {"kind": "price", "field": "close"},
        "op": "entering_channel",
        "right": {"kind": "value", "value": 100},
        "right2": {"kind": "value", "value": 110},
    }]))
    assert ch_screen["mode"] == "draft"
    assert ch_screen["formula"] is None

    missing_left = migration.convert_legacy_screen(_legacy_screen("sc-bad-cond", "NoLeft", [{"op": "greater"}]))
    assert missing_left["mode"] == "draft"

    store = Store(tmp_path / "chart.db")
    try:
        store.put_object("watchlist", {"id": "wl-1", "value": {"id": "wl-1", "name": "Main", "revision": 1, "sections": []}}, "w1")
        store.put_object("screen", {"id": "sc-good", "value": _legacy_screen("sc-good", "Good", [{
            "left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 10},
        }])}, "w1")
        store.db.execute("INSERT INTO objects (kind, id, workspace, record) VALUES (?, ?, ?, ?)", ("screen", "sc-corrupt-json", "w1", "{bad json"))
        store.db.execute("INSERT INTO objects (kind, id, workspace, record) VALUES (?, ?, ?, ?)", ("screen", "sc-no-scope", "w1", json.dumps({"value": {"id": "sc-no-scope", "name": "Broken"}})))
        store.db.commit()

        wl_payload, screen_payload = migration.collect_legacy_objects(store)
        assert len(wl_payload) == 1 and wl_payload[0]["watchlists"][0]["id"] == "wl-1"
        assert len(screen_payload) == 1 and [s["id"] for s in screen_payload[0]["screens"]] == ["sc-good"]
    finally:
        store.close()


def test_migration_retries_when_market_unavailable_and_isolates_overlong_screen(tmp_path):
    """start_migration retries with backoff until Market is ready, and per-screen fallback skips invalid_input screens."""
    async def scenario():
        store = Store(tmp_path / "chart.db")
        try:
            store.put_object("watchlist", {"id": "wl-1", "value": {"id": "wl-1", "name": "Favs", "revision": 1, "sections": []}}, "w1")
            store.put_object("screen", {"id": "sc-overlong", "value": _legacy_screen("sc-overlong", "X" * 200, [{
                "left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 1},
            }])}, "w1")
            store.put_object("screen", {"id": "sc-valid", "value": _legacy_screen("sc-valid", "Valid", [{
                "left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 5},
            }])}, "w1")

            wl_calls = 0
            migrated_screens: list[str] = []

            async def fake_call(action: str, payload: dict):
                nonlocal wl_calls
                if action == "market.write_watchlist":
                    wl_calls += 1
                    if wl_calls < 3:
                        raise ContractError("unavailable", "Market is still starting")
                    return {"migrated": 1}
                if action == "market.write_screen":
                    screens = [s for ws in payload["operation"]["workspaces"] for s in ws["screens"]]
                    if any(len(s["name"]) > 120 for s in screens):
                        raise ContractError("invalid_input", "name exceeds max_length 120")
                    migrated_screens.extend(s["id"] for s in screens)
                    return {"migrated": len(screens)}
                raise AssertionError(f"Unexpected action {action}")

            fake_app = SimpleNamespace(
                store=store,
                ctx=SimpleNamespace(call=fake_call),
                migration_task=None,
            )

            started = await migration.start_migration(fake_app, delays=(0.01, 0.01))
            assert started is False
            assert fake_app.migration_task is not None
            await asyncio.wait_for(fake_app.migration_task, timeout=2.0)

            assert wl_calls == 3
            assert migrated_screens == ["sc-valid"]
            assert store.object("migration", migration.MIGRATION_ID) is not None
        finally:
            store.close()

    asyncio.run(scenario())


def test_migrate_v1_to_v2_isolates_corrupt_changes_rows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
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
    db.execute("INSERT INTO changes (kind, original, changed) VALUES ('chart', ?, ?)", ("{truncated-json", None))
    db.execute("INSERT INTO changes (kind, original, changed) VALUES ('chart', ?, ?)", (corrupt_layer_doc, corrupt_layer_doc))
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


def test_migrate_v1_to_v2_isolates_corrupt_charts_rows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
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


def test_migration_formula_operand_expands_composite_sources_and_empty_conditions() -> None:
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


def test_migration_retries_provider_restarted_and_transport_errors(tmp_path: Path) -> None:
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


def test_flows_backfill_releases_lock_during_io_and_revalidates_generation() -> None:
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
            pin = Hub.pin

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

        assert not flow.lock.locked()
        async with flow.lock:
            pass

        io_release.set()
        result = await asyncio.wait_for(task, timeout=1.0)
        assert result["loaded"] == 50
        assert base.users == 1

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


def test_flows_backfill_releases_all_pinned_feeds_on_error_and_close_is_reentrant() -> None:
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
            pin = Hub.pin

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
        assert set(released) == {"base", "extended"}
        assert base.users == 1
        assert extended.users == 1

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


def test_price_basis_derivative_vs_spot_normalization() -> None:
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


def test_charts_resolve_normalizes_price_basis_on_same_instrument(tmp_path: Path) -> None:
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
            spot_inst = {
                "instrumentId": "vi2_aapl", "venueId": "US", "symbol": "AAPL", "displaySymbol": "AAPL",
                "marketType": "spot", "assetClass": "equity", "calendarId": "XNYS",
            }
            swap_inst = {
                "instrumentId": "vi1_btc_swap", "venueId": "okx", "symbol": "BTC/USDT:USDT", "displaySymbol": "BTCUSDT.P",
                "marketType": "swap", "assetClass": "crypto", "calendarId": "24_7",
            }

            spot_doc = ChartDocument(id="c1", instrument=spot_inst, series=fake_default_series(spot_inst, "1d"), panes=[Pane(id="price", height=3.0)])
            swap_doc = ChartDocument(id="c2", instrument=swap_inst, series=fake_default_series(swap_inst, "1d"), panes=[Pane(id="price", height=3.0)])
            captured_choices.clear()

            resolved_spot = await charts.resolve(spot_doc, [SelectionSet(type="selection.set", priceBasis="mark")])
            assert resolved_spot[0]["series"]["priceBasis"] == "last"
            resolved_spot_idx = await charts.resolve(spot_doc, [SelectionSet(type="selection.set", priceBasis="index")])
            assert resolved_spot_idx[0]["series"]["priceBasis"] == "last"

            resolved_swap = await charts.resolve(swap_doc, [SelectionSet(type="selection.set", priceBasis="mark")])
            assert resolved_swap[0]["series"]["priceBasis"] == "mark"
        finally:
            store.close()

    asyncio.run(_run())


def test_nvda_cold_equity_precision_and_terms_retry() -> None:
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
        assert feed.price_format == {"precision": 2, "minMove": 0.01}
        assert feed.terms is not None
        await feed.terms
        assert terms_calls["count"] == 2
        assert feed.increment == "0.01"

    asyncio.run(_run())


def test_data_format_v1_to_v2_externalizes_inline_research_layers(tmp_path):
    """v1 chart.db with inline research layers migrates cleanly to v2 sidecar references without losing data."""
    assert entry.module.format_version == 3
    assert 2 in entry.module.format_steps
    assert 3 in entry.module.format_steps

    data_dir = tmp_path / "chart"
    data_dir.mkdir(parents=True)
    store = Store(data_dir / "chart.db")

    v1_layer = {**_sample_btc_layer(), "visible": True, "version": "v1-ver", "symbol": "BTC/USDT"}
    v1_doc = {
        "id": "chart-v1",
        "instrument": BTC,
        "series": {
            "seriesId": "s:btc:1d",
            "instrumentId": BTC["instrumentId"],
            "timeframe": "1d",
            "priceBasis": "last",
            "adjustment": "raw",
            "sessionScope": "continuous",
        },
        "chartType": "candles",
        "projection": {"source": "close", "boxSize": None, "reversalBoxes": 3, "lineCount": 3, "rangeTicks": None},
        "panes": [{"id": "price", "height": 3.0, "collapsed": False}],
        "indicators": [],
        "drawings": {},
        "comparisons": [],
        "display": {},
        "layers": [v1_layer],
    }
    raw_v1 = json.dumps(v1_doc, separators=(",", ":"))
    store.db.execute(
        "INSERT INTO charts (id, workspace, revision, document, saved_revision, saved_document) VALUES (?, ?, ?, ?, ?, ?)",
        ("chart-v1", "w1", 2, raw_v1, 2, raw_v1),
    )
    store.db.execute(
        "INSERT INTO changes (call_id, run_id, workspace, kind, object_id, original, changed) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("call-1", "run-1", "w1", "chart", "chart-v1", None, raw_v1),
    )
    store.close()

    research.migrate_v1_to_v2(data_dir)
    research.migrate_v1_to_v2(data_dir)

    db = sqlite3.connect(data_dir / "chart.db")
    doc_row = json.loads(db.execute("SELECT document FROM charts WHERE id='chart-v1'").fetchone()[0])
    saved_row = json.loads(db.execute("SELECT saved_document FROM charts WHERE id='chart-v1'").fetchone()[0])
    chg_row = json.loads(db.execute("SELECT changed FROM changes WHERE call_id='call-1'").fetchone()[0])
    db.close()

    for container in (doc_row, saved_row, chg_row):
        layer_ref = container["layers"][0]
        assert "series" not in layer_ref and "markers" not in layer_ref
        assert len(layer_ref["digest"]) == 64
        assert (data_dir / "research_layers" / f"{layer_ref['digest']}.json").is_file()

    async def check_loaded():
        _, app = opened(tmp_path)
        app.store.close()
        app.store = Store(data_dir / "chart.db")
        app.layer_store = research.LayerStore(data_dir / "research_layers")
        app.charts.store = app.store
        app.charts.layer_store = app.layer_store

        loaded_doc = app.charts.entry("w1", "chart-v1").document
        assert len(loaded_doc.layers) == 1
        assert loaded_doc.layers[0].id == "run:mig"
        stored = await app.stored_layer("w1", wire.LayerRead(chartId="chart-v1", id="run:mig"))
        assert stored == _sample_btc_layer()
        read_res = await actions.read_chart(app, {"view": "layer", "chartId": "chart-v1", "layerId": "run:mig"}, AI)
        assert read_res == {"layer": _sample_btc_layer()}

        await app.charts.commit("w1", "chart-v1", 2, COMMANDS.validate_python([{"type": "layer.visible", "id": "run:mig", "visible": False}]))
        after = app.store.chart("chart-v1")["document"]
        assert "series" not in after["layers"][0] and "markers" not in after["layers"][0]
        await app.close()

    asyncio.run(check_loaded())


def test_write_chart_edit_layer_accepts_fileref(tmp_path):
    """write_chart(op='edit', changes=[{kind:'layer', layer: FileRef}]) resolves sidecar file without hitting body limit."""
    async def main():
        _, app = opened(tmp_path)
        created = await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, AI)
        snapshot = _sample_btc_layer("run:file")
        file = tmp_path / "layer.json"
        raw = ResearchLayer.model_validate(snapshot).model_dump_json(by_alias=True).encode("utf-8")
        file.write_bytes(raw)
        ref = {"path": str(file), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        edited = await actions.write_chart(app, {
            "operation": {
                "op": "edit",
                "chartId": created["chartId"],
                "baseRevision": created["revision"],
                "changes": [{"kind": "layer", "layer": ref}],
            },
        }, AI)
        assert edited["revision"] == created["revision"] + 1
        stored = await app.stored_layer("w1", wire.LayerRead(chartId=created["chartId"], id="run:file"))
        assert stored == snapshot
        await app.close()

    asyncio.run(main())


def test_projected_feed_isolates_projection_limit_errors():
    """BarProjectionLimitError fails only the ProjectedFeed without killing the shared raw Feed or other listeners."""
    async def main():
        hub = SimpleNamespace(market=None)
        raw = Feed(hub, "s:1", BTC, {"seriesId": "s:1", "timeframe": "1m"}, None)
        raw.columns = {
            "time": [1000, 2000],
            "closeTime": [2000, 3000],
            "open": [100.0, 100.0],
            "high": [100.0, 100000.0],
            "low": [100.0, 100.0],
            "close": [100.0, 100000.0],
            "volume": [1.0, 1.0],
        }
        raw.ready.set()

        other_events = []

        class HealthyListener:
            def on_replaced(self, feed): other_events.append("replaced")
            def on_appended(self, feed, count): other_events.append(("appended", count))
            def on_forming(self, feed): other_events.append("forming")
            def on_status(self, feed): other_events.append("status")
            def on_format(self, feed): other_events.append("format")

        raw.listeners.append(HealthyListener())

        projected_statuses = []

        class ProjectedListener:
            def on_replaced(self, feed): pass
            def on_spliced(self, feed, start): pass
            def on_status(self, feed): projected_statuses.append(feed.status)
            def on_format(self, feed): pass

        proj = ProjectedFeed(hub, "s:1|renko", raw, "renko", {
            "source": "close", "boxSize": 0.001, "reversalBoxes": 3, "lineCount": 3, "rangeTicks": None,
        })
        proj.listeners.append(ProjectedListener())
        await proj.open()

        assert proj.status is not None and proj.status["state"] == "failed"
        assert projected_statuses and projected_statuses[-1]["state"] == "failed"
        assert raw.status is None
        raw.append_columns({
            "time": [3000], "closeTime": [4000],
            "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [1.0],
        })
        assert ("appended", 1) in other_events

    asyncio.run(main())


def test_decimals_scientific_notation_and_bom_and_edge_guards(tmp_path):
    """Decimal formatting, UTF-8 BOM indicator constants, drawingChanges init, empty Range.left, and feed spec sharing."""
    assert bars.decimals("1e-05") == 5
    assert bars.decimals(0.00001) == 5
    assert bars.decimals("0.00012300") == 6
    assert bars.price_format(None, [0.00001, 0.00002]) == {"precision": 5, "minMove": 1e-5}

    bom_script = tmp_path / "bom_ind.py"
    bom_script.write_bytes(b'\xef\xbb\xbf"""@pyne"""\nDESCRIPTION = "Hello"\nCATEGORY = "Trend"\n')
    assert constants_of(bom_script) == {"description": "Hello", "category": "Trend", "alertConditions": []}

    inst = Instance("i1", "k1", SimpleNamespace(), {})
    inst.apply({"op": "replace", "meta": [], "behindChart": True, "noScale": False, "time": [1], "values": {}, "colors": {}})
    assert inst.output["drawings"] is None
    inst.apply({"op": "update", "time": [1], "values": {}, "colors": {}, "drawingChanges": {"lines": {"set": [{"id": "l1"}], "drop": ["missing"]}}})
    assert inst.output["drawings"]["lines"]["l1"] == {"id": "l1"}

    orig_lib = visible._lib
    try:
        visible._lib = SimpleNamespace(last_bar_time=12345)
        assert visible.Range({"bars": 50}, []).left() == 12345
    finally:
        visible._lib = orig_lib

    base_doc = ChartDocument(
        id="c1", instrument=BTC,
        series={"seriesId": "s:1", "instrumentId": BTC["instrumentId"], "timeframe": "1d", "priceBasis": "last", "adjustment": "raw"},
    )
    assert flows.series_spec(base_doc) == flows.series_spec(base_doc.model_copy(update={"chartType": "hlc_area"}))
    assert flows.series_spec(base_doc) == flows.series_spec(base_doc.model_copy(update={"chartType": "line"}))
    assert flows.series_spec(base_doc) != flows.series_spec(base_doc.model_copy(update={"chartType": "renko"}))


def test_changes_revert_preserves_manual_edits_and_undo_clears_dirty_and_8_chart_save_cap(tmp_path):
    """Agent undo preserves manual edits on undo stack, restores saved dirty state, validates keys, and enforces 8-chart save cap."""
    async def main():
        _, app = opened(tmp_path)
        call = SimpleNamespace(caller=AI.caller, workspace_id="w1", call_id="ai-1")
        created = await app.create_chart("w1", wire.ChartCreate(instrumentId=BTC["instrumentId"], timeframe="1d"))
        chart_id = created["chartId"]
        app.charts.save("w1", [{"chartId": chart_id, "revision": 1}])

        with changes.recording(call):
            await actions.write_chart(app, {
                "operation": {
                    "op": "edit", "chartId": chart_id, "baseRevision": 1,
                    "changes": [{"kind": "chart_type", "chartType": "line"}],
                },
            }, call)
        assert app.charts.entry("w1", chart_id).document.chartType == "line"

        await app.charts.commit("w1", chart_id, 2, COMMANDS.validate_python([{"type": "chart_type.set", "chartType": "hlc_area"}]))
        assert app.charts.entry("w1", chart_id).document.chartType == "hlc_area"

        changes.revert(app, "ai-1", "undo")
        entry_after = app.charts.entry("w1", chart_id)
        assert entry_after.document.chartType == "candles"
        assert entry_after.undo[-1].chartType == "hlc_area"
        assert app.charts.is_saved(entry_after) is True

        with pytest.raises(ContractError) as exc:
            await object_actions.read_alert(app, {"view": "one"}, AI)
        assert exc.value.code == "invalid_input"

        with pytest.raises(ContractError) as cap_exc:
            app.charts.save("w1", [{"chartId": f"c{i}", "revision": 1} for i in range(9)])
        assert cap_exc.value.code == "invalid_input"

        await app.close()

    asyncio.run(main())


def test_write_chart_create_enforces_8_chart_workspace_cap(tmp_path):
    """write_chart(op='create') enforces max 8 active/saved charts per workspace while allowing in-place layer updates."""
    async def main():
        _, app = opened(tmp_path)
        saved = []
        for _ in range(7):
            res = await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, AI)
            saved.append({"chartId": res["chartId"], "revision": res["revision"]})
        layer_res = await actions.write_chart(app, {"operation": {"op": "create", "layers": [_sample_btc_layer("run:cap")]}}, AI)
        saved.append({"chartId": layer_res["chartId"], "revision": layer_res["revision"]})
        app.charts.save("w1", saved)

        with pytest.raises(ContractError) as exc:
            await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, AI)
        assert exc.value.code == "invalid_input"
        assert "8" in exc.value.message

        updated = await actions.write_chart(app, {"operation": {"op": "create", "layers": [_sample_btc_layer("run:cap")]}}, AI)
        assert updated["chartId"] == layer_res["chartId"]
        assert updated["revision"] == layer_res["revision"] + 1

        w2_ai = SimpleNamespace(caller=AI.caller, workspace_id="w2")
        unlistens = []
        for _ in range(8):
            res = await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, w2_ai)
            unlistens.append(app.charts.listen(res["chartId"], lambda _e, _p: None))
        with pytest.raises(ContractError) as exc2:
            await actions.write_chart(app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, w2_ai)
        assert exc2.value.code == "invalid_input"

        unlistens.pop()()
        created_after_close = await actions.write_chart(
            app, {"operation": {"op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1d"}}, w2_ai,
        )
        assert created_after_close["chartId"]

        await app.close()

    asyncio.run(main())


def test_pane_move_above_price_and_same_pane_indicator_reorder():
    doc = ChartDocument.model_validate({
        "id": "c1",
        "instrument": BTC,
        "series": series_of(BTC),
        "panes": [
            {"id": PRICE_PANE, "height": 3.0, "collapsed": False},
            {"id": "p1", "height": 1.0, "collapsed": False},
            {"id": "p2", "height": 1.0, "collapsed": False},
        ],
        "indicators": [
            {"id": "ma1", "definition": {"source": "builtin", "id": "sma"}, "paneId": PRICE_PANE},
            {"id": "rsi1", "definition": {"source": "builtin", "id": "rsi"}, "paneId": "p1"},
            {"id": "ma2", "definition": {"source": "builtin", "id": "ema"}, "paneId": PRICE_PANE},
            {"id": "macd1", "definition": {"source": "builtin", "id": "macd"}, "paneId": "p2"},
        ],
    })
    moved = apply_commands(doc, [{"type": "pane.move", "id": "p1", "direction": -1}])
    assert [p.id for p in moved.panes] == ["p1", PRICE_PANE, "p2"]

    reordered = apply_commands(moved, [{"type": "indicator.reorder", "id": "ma2", "direction": -1}])
    price_order = [ind.id for ind in reordered.indicators if ind.paneId == PRICE_PANE]
    assert price_order == ["ma2", "ma1"]
    assert [ind.paneId for ind in reordered.indicators if ind.id == "rsi1"] == ["p1"]
    same = apply_commands(reordered, [{"type": "indicator.reorder", "id": "rsi1", "direction": -1}])
    assert [ind.id for ind in same.indicators] == [ind.id for ind in reordered.indicators]


def test_copy_workspace_copies_saved_state_only_and_skips_unsaved_orphans(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        saved_chart = await app.create_chart("A", ChartCreate(instrumentId=BTC["instrumentId"]))
        orphan_chart = await app.create_chart("A", ChartCreate(instrumentId=ETH["instrumentId"]))
        await app.save("A", ChartSave(charts=[{"chartId": saved_chart["chartId"], "revision": 1}]))
        await app.commit("A", commit(saved_chart["chartId"], 1, {"type": "display.update", "patch": {"dirty": True}}))

        app.copy_workspace("A", "B")
        copied_ids = app.store.charts("B")
        assert len(copied_ids) == 1
        copied = app.store.chart(copied_ids[0])
        assert copied["revision"] == 1 and copied["savedRevision"] == 1
        assert copied["document"]["display"] == {}
        adopted = (await app.adopt("B", SimpleNamespace(chartIds=[saved_chart["chartId"], orphan_chart["chartId"]])))["charts"]
        assert adopted[saved_chart["chartId"]] == copied_ids[0]
        assert adopted[orphan_chart["chartId"]] == orphan_chart["chartId"]
        await app.close()

    asyncio.run(main())


@pytest.mark.slow
def test_ai_write_chart_persists_indicator_default_params(tmp_path):
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        entry_orig = entry.app
        entry.app = app
        try:
            call = SimpleNamespace(caller=SimpleNamespace(kind="ai", run=None), workspace_id="w1", call_id="c1")
            created = await entry.write_chart(models.WriteChartInput(operation={
                "op": "create", "symbol": "okx:BTC/USDT", "timeframe": "1h",
                "indicators": [{"name": "rsi"}],
            }), call)
            doc1 = app.charts.entry("w1", created["chartId"]).document
            assert len(doc1.indicators) == 1
            assert doc1.indicators[0].params

            call.call_id = "c2"
            await entry.write_chart(models.WriteChartInput(operation={
                "op": "edit", "chartId": created["chartId"], "baseRevision": created["revision"],
                "changes": [{"kind": "indicator", "name": "sma"}],
            }), call)
            doc2 = app.charts.entry("w1", created["chartId"]).document
            sma = next(ind for ind in doc2.indicators if ind.definition.id == "sma")
            assert sma.params
        finally:
            entry.app = entry_orig
        await app.close()

    asyncio.run(main())


def test_charts_undo_redo_notifies_listeners_with_updated_can_undo_and_can_redo(tmp_path):
    """Charts.commit_resolved and Charts.step update undo/redo stacks before notifying stream listeners."""
    async def main():
        app = ChartApp(FakeMarket(), tmp_path / "data", tmp_path / "indicators")
        created = await app.charts.create("w1", BTC["instrumentId"], "1h", None, None)
        chart_id = created["chartId"]

        seen: list[tuple[int, bool, bool]] = []
        app.charts.listen(chart_id, lambda entry, _prev: seen.append((entry.revision, bool(entry.undo), bool(entry.redo))))

        await app.charts.commit("w1", chart_id, created["revision"], [
            DrawingAdd.model_validate({
                "type": "drawing.add",
                "value": {
                    "id": "d1", "tool": "hline", "paneId": "price",
                    "points": [{"time": 1000, "price": 100.0}],
                    "style": {}, "visible": True, "locked": False,
                },
            }),
        ])
        assert seen[-1] == (2, True, False)

        undone = app.charts.step("w1", chart_id, back=True)
        assert undone["canUndo"] is False and undone["canRedo"] is True
        assert seen[-1] == (3, False, True)

        redone = app.charts.step("w1", chart_id, back=False)
        assert redone["canUndo"] is True and redone["canRedo"] is False
        assert seen[-1] == (4, True, False)

        await app.close()

    asyncio.run(main())


def test_routes_serve_reports_unexpected_exception_as_handler_error():
    """_serve() logs non-ContractError exceptions and sends {'end': handler_error} to the client."""
    async def main():
        sent: list[bytes] = []
        closed_flag = {"closed": False}

        class FakeWS:
            async def accept(self):
                pass

            async def send_bytes(self, payload: bytes):
                sent.append(payload)

            async def receive(self):
                await asyncio.sleep(10)
                return {"type": "websocket.disconnect"}

            async def close(self):
                closed_flag["closed"] = True

        async def broken_stream():
            raise RuntimeError("boom stream")

        await routes._serve(FakeWS(), broken_stream)
        assert closed_flag["closed"] is True
        assert len(sent) == 1
        frame = json.loads(sent[0])
        assert frame["end"]["code"] == "handler_error"
        assert "boom stream" in frame["end"]["message"]

    asyncio.run(main())
