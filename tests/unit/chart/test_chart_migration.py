"""Unit tests for Chart configuration migration hooks (v0.3.6 Batch 2)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from talyx_sdk import ContractError, upgrade
from talyx_sdk.migration import PostImportContext

from modules.chart.backend import entry
from modules.chart.backend import profile_migration as migration
from modules.chart.backend.store import Store
from vocabulary.identity import series_id


def _instrument(inst_id: str, symbol: str = "AAPL", display: str = "US:AAPL") -> dict[str, Any]:
    return {
        "identityVersion": 2,
        "instrumentId": inst_id,
        "venueId": "US",
        "symbol": symbol,
        "displaySymbol": display,
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XNYS",
        "adjustmentEligible": True,
    }


def _series(inst_id: str, timeframe: str = "1d", price_basis: str = "last") -> dict[str, Any]:
    base = {
        "instrumentId": inst_id,
        "capability": "ohlcv",
        "timeframe": timeframe,
        "priceBasis": price_basis,
        "sessionScope": "regular",
        "adjustment": "split_dividend",
    }
    return {**base, "seriesId": series_id(base)}


def _chart_doc(chart_id: str, main_id: str, comp_id: str, layer_id: str) -> dict[str, Any]:
    return {
        "id": chart_id,
        "instrument": _instrument(main_id, "AAPL", "US:AAPL"),
        "series": _series(main_id, "1d"),
        "chartType": "candles",
        "panes": [{"id": "price", "height": 3.0}],
        "indicators": [],
        "drawings": {
            f"{main_id}:last": [
                {"id": "dr-1", "tool": "horizontal", "paneId": "price", "points": [{"time": 1700000000000, "price": 180.0}]}
            ]
        },
        "comparisons": [
            {
                "id": "cmp-1",
                "instrument": _instrument(comp_id, "MSFT", "US:MSFT"),
                "series": _series(comp_id, "1d"),
                "scale": "same_percent",
                "visible": True,
            }
        ],
        "display": {},
        "layers": [
            {
                "id": "lay-1",
                "label": "Backtest",
                "instrumentId": layer_id,
                "timeframe": "1d",
                "adjustment": "split_dividend",
                "window": {"from": "2024-01-01T00:00:00Z", "to": "2024-06-01T00:00:00Z"},
                "panes": [],
                "visible": True,
                "version": "v1",
                "symbol": "US:AAPL",
                "digest": "a" * 64,
            }
        ],
    }


class _FakePlatform:
    def __init__(self, data_dir: Path, user_dir: Path):
        self._dirs = {
            "dataDir": str(data_dir),
            "userDir": str(user_dir),
            "environmentsDir": str(data_dir / "_envs"),
            "modulesDir": str(user_dir / "_mods"),
        }

    async def storage(self) -> dict[str, str]:
        return dict(self._dirs)


class _FakeCtx:
    def __init__(self, data_dir: Path, user_dir: Path, redirects_map: dict[str, dict[str, Any]] | None = None, *, fail_market: bool = False):
        self.platform = _FakePlatform(data_dir, user_dir)
        self.redirects_map = redirects_map or {}
        self.fail_market = fail_market
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, payload: dict[str, Any], *, workspace: str | None = None) -> dict[str, Any]:
        self.calls.append((name, dict(payload)))
        if name != "market.instruments.get":
            raise AssertionError(f"Unexpected capability call: {name}")
        if self.fail_market:
            raise ContractError("unavailable", "Market is temporarily unavailable")
        items = []
        for sym in payload.get("symbols") or ():
            if sym in self.redirects_map:
                items.append({
                    "symbol": sym,
                    "status": "redirect",
                    "previousId": sym,
                    "instrument": self.redirects_map[sym],
                })
            else:
                items.append({"symbol": sym, "status": "not_found"})
        return {"items": items, "nextCursor": None}


def test_chart_migration_declaration_paths():
    spec = entry.module.migration
    assert spec is not None
    assert entry.module.format_version == 3
    assert spec.replace_paths == (
        "data/chart.db",
        "data/pinned_code",
        "user/indicators",
        "user/sounds",
        "user/module-files/chart/sounds",
    )
    assert spec.extra_replace_paths == {
        "research_layers": ("data/research_layers",),
    }
    assert spec.preserve_paths == (
        "data/feeds",
        "data/logs",
        "data/pycache",
    )


def test_chart_export_clears_fired_and_copies_pinned_indicators_and_both_sound_paths(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "chart"
    user_dir = tmp_path / "user" / "module-files" / "chart"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    store = Store(data_dir / "chart.db")
    try:
        doc = _chart_doc("ch-1", "vi2_11111111111111111111111111111111", "vi2_22222222222222222222222222222222", "vi2_11111111111111111111111111111111")
        store.put_chart("ch-1", "ws-1", 1, doc)
        store.save_chart("ch-1")
        store.put_object("template", {"id": "tp-1", "value": {"id": "tp-1", "kind": "chart", "name": "Dark", "content": {}}}, None)
        store.put_object(
            "alert",
            {
                "id": "al-1",
                "value": {
                    "id": "al-1",
                    "revision": 1,
                    "state": "active",
                    "target": {
                        "kind": "series",
                        "instrument": _instrument("vi2_11111111111111111111111111111111"),
                        "series": _series("vi2_11111111111111111111111111111111"),
                    },
                    "conditions": [],
                    "frequency": "once",
                    "expiresAt": None,
                    "channels": {},
                },
            },
            "ws-1",
        )
        store.add_fired(
            "ws-1",
            {
                "id": "fi-1",
                "alertId": "al-1",
                "at": 1700000000000,
                "barTime": 1700000000000,
                "instrumentId": "vi2_11111111111111111111111111111111",
                "symbol": "US:AAPL",
                "message": "Triggered",
                "value": 185.0,
                "delivered": {},
            },
            "close > 180",
        )
        store.db.execute(
            "INSERT INTO changes(call_id, run_id, workspace, kind, object_id, original, changed) VALUES (?,?,?,?,?,?,?)",
            ("call-1", "run-1", "ws-1", "chart", "ch-1", "{}", "{}"),
        )
    finally:
        store.close()

    # Migrated trees: pinned_code, indicators, canonical sounds, legacy entry.py:95 sounds
    (data_dir / "pinned_code").mkdir()
    (data_dir / "pinned_code" / "pin1.py").write_text("# pinned\n", encoding="utf-8")
    (user_dir / "indicators").mkdir()
    (user_dir / "indicators" / "my_ind.py").write_text("# ind\n", encoding="utf-8")
    (user_dir / "sounds").mkdir()
    (user_dir / "sounds" / "canon.wav").write_bytes(b"RIFFcanon")
    legacy_sounds = user_dir / "module-files" / "chart" / "sounds"
    legacy_sounds.mkdir(parents=True)
    (legacy_sounds / "legacy.wav").write_bytes(b"RIFFlegacy")
    (legacy_sounds / "index.json").write_text('[{"id":"custom:1","file":"legacy.wav","name":"Legacy"}]', encoding="utf-8")

    # Preserved / excluded caches
    for cache_dir in ("feeds", "logs", "pycache", "research_layers"):
        (data_dir / cache_dir).mkdir()
        (data_dir / cache_dir / "cache.bin").write_bytes(b"x" * 1024)

    ctx = _FakeCtx(data_dir, user_dir)
    inspected = asyncio.run(migration.inspect_export(ctx))
    assert inspected.formatVersion == 3
    assert inspected.estimatedBytes > 0
    assert len(inspected.extras) == 1
    assert inspected.extras[0].id == "research_layers"
    assert inspected.extras[0].defaultSelected is False
    assert inspected.extras[0].estimatedBytes > 0

    dest = tmp_path / "bundle"
    meta = asyncio.run(migration.export_bundle(ctx, dest, []))
    assert meta.formatVersion == 3
    assert meta.includedExtras == []

    # Exported DB keeps charts, templates, alerts, clears fired/changes, and strips layers when unselected
    exported_db = dest / "data" / "chart.db"
    assert exported_db.is_file()
    conn = sqlite3.connect(exported_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM charts").fetchone()[0] == 1
        raw_doc, raw_saved = conn.execute("SELECT document, saved_document FROM charts WHERE id='ch-1'").fetchone()
        assert json.loads(raw_doc)["layers"] == []
        assert json.loads(raw_saved)["layers"] == []
        assert conn.execute("SELECT COUNT(*) FROM objects WHERE kind='template'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM objects WHERE kind='alert'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM fired").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM changes").fetchone()[0] == 0
    finally:
        conn.close()

    # Source DB keeps its layers intact
    src_store = Store(data_dir / "chart.db")
    try:
        src_chart = src_store.chart("ch-1")
        assert len(src_chart["document"]["layers"]) == 1
        assert len(src_chart["savedDocument"]["layers"]) == 1
    finally:
        src_store.close()

    assert (dest / "data" / "pinned_code" / "pin1.py").read_text(encoding="utf-8") == "# pinned\n"
    assert (dest / "user" / "indicators" / "my_ind.py").read_text(encoding="utf-8") == "# ind\n"
    assert (dest / "user" / "sounds" / "canon.wav").read_bytes() == b"RIFFcanon"
    assert (dest / "user" / "module-files" / "chart" / "sounds" / "legacy.wav").read_bytes() == b"RIFFlegacy"
    for excluded in ("feeds", "logs", "pycache", "research_layers"):
        assert not (dest / "data" / excluded).exists()

    # When research_layers extra IS selected, files are bundled and chart document/saved_document preserve layers
    dest_with_layers = tmp_path / "bundle_layers"
    meta_layers = asyncio.run(migration.export_bundle(ctx, dest_with_layers, ["research_layers"]))
    assert meta_layers.includedExtras == ["research_layers"]
    assert (dest_with_layers / "data" / "research_layers" / "cache.bin").read_bytes() == b"x" * 1024
    conn2 = sqlite3.connect(dest_with_layers / "data" / "chart.db")
    try:
        raw_doc2, raw_saved2 = conn2.execute("SELECT document, saved_document FROM charts WHERE id='ch-1'").fetchone()
        assert len(json.loads(raw_doc2)["layers"]) == 1
        assert len(json.loads(raw_saved2)["layers"]) == 1
    finally:
        conn2.close()


def test_chart_inspect_import_and_v1_to_v2_upgrade(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "chart"
    user_dir = tmp_path / "user" / "module-files" / "chart"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)
    ctx = _FakeCtx(data_dir, user_dir)

    v1_preview = asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 1}))
    assert v1_preview.compatible is True
    assert v1_preview.willUpgrade is True
    assert v1_preview.currentFormatVersion == 3

    v2_preview = asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 2}))
    assert v2_preview.compatible is True
    assert v2_preview.willUpgrade is True
    assert v2_preview.currentFormatVersion == 3

    v3_preview = asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 3}))
    assert v3_preview.compatible is True
    assert v3_preview.willUpgrade is False
    assert v3_preview.currentFormatVersion == 3

    with pytest.raises(ContractError) as exc_info:
        asyncio.run(migration.inspect_import(ctx, tmp_path / "stage", {"formatVersion": 4}))
    assert exc_info.value.code == "data_too_new"

    # Simulate an older v1 chart.db with an inline ResearchLayer upgraded to v2 on Host boot
    old_id = "vi2_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    store = Store(data_dir / "chart.db")
    try:
        v1_doc = _chart_doc("ch-v1", old_id, old_id, old_id)
        v1_doc["layers"] = [
            {
                "id": "lay-inline",
                "label": "Inline v1",
                "instrumentId": old_id,
                "timeframe": "1d",
                "adjustment": "split_dividend",
                "window": {"from": "2024-01-01T00:00:00Z", "to": "2024-02-01T00:00:00Z"},
                "panes": [],
                "series": [],
                "markers": [],
                "visible": True,
                "version": "v1",
                "symbol": "US:AAPL",
            }
        ]
        store.put_chart("ch-v1", "ws-1", 1, v1_doc)
        store.save_chart("ch-v1")
    finally:
        store.close()
    (data_dir / "format.json").write_text(json.dumps({"version": 1}), encoding="utf-8")

    steps = {ver: (lambda s=step: s(ctx)) for ver, step in entry.module.format_steps.items()}
    reached = asyncio.run(upgrade.bring_up_to_date(data_dir, entry.module.format_version, steps))
    assert reached == [2, 3]

    upgraded_store = Store(data_dir / "chart.db")
    try:
        upgraded_doc = upgraded_store.chart("ch-v1")["document"]
        assert "digest" in upgraded_doc["layers"][0]
        assert "series" not in upgraded_doc["layers"][0]
        assert (data_dir / "research_layers" / f"{upgraded_doc['layers'][0]['digest']}.json").is_file()
    finally:
        upgraded_store.close()


def test_chart_post_import_redirects_recomputes_series_id_and_pauses_alerts(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "chart"
    user_dir = tmp_path / "user" / "module-files" / "chart"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    old_aapl = "vi2_11111111111111111111111111111111"
    new_aapl = "vi2_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    old_msft = "vi2_22222222222222222222222222222222"
    new_msft = "vi2_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    store = Store(data_dir / "chart.db")
    try:
        doc = _chart_doc("ch-1", old_aapl, old_msft, old_aapl)
        store.put_chart("ch-1", "ws-1", 3, doc)
        store.save_chart("ch-1")
        # Active series alert (must redirect + recompute seriesId + pause)
        store.put_object(
            "alert",
            {
                "id": "al-series",
                "value": {
                    "id": "al-series",
                    "revision": 2,
                    "state": "active",
                    "target": {
                        "kind": "series",
                        "instrument": _instrument(old_aapl, "AAPL", "US:AAPL"),
                        "series": _series(old_aapl, "1h"),
                    },
                    "conditions": [],
                    "frequency": "once_per_bar",
                    "expiresAt": None,
                    "channels": {},
                },
            },
            "ws-1",
        )
        store.put_object("alert_fired_bar", {"id": "al-series", "bars": {old_aapl: 1700000000000}}, "ws-1")
        # Active watchlist alert in another workspace (must also pause)
        store.put_object(
            "alert",
            {
                "id": "al-wl",
                "value": {
                    "id": "al-wl",
                    "revision": 1,
                    "state": "active",
                    "target": {"kind": "watchlist", "watchlistId": "wl-1", "timeframe": "1d"},
                    "conditions": [],
                    "frequency": "once",
                    "expiresAt": None,
                    "channels": {},
                },
            },
            "ws-2",
        )
        # Already paused alert (must not be counted again)
        store.put_object(
            "alert",
            {
                "id": "al-paused",
                "value": {
                    "id": "al-paused",
                    "revision": 4,
                    "state": "paused",
                    "target": {"kind": "watchlist", "watchlistId": "wl-1", "timeframe": "1d"},
                    "conditions": [],
                    "frequency": "once",
                    "expiresAt": None,
                    "channels": {},
                },
            },
            "ws-2",
        )
    finally:
        store.close()

    ctx = _FakeCtx(
        data_dir,
        user_dir,
        redirects_map={
            old_aapl: _instrument(new_aapl, "AAPL", "US:AAPL"),
            old_msft: _instrument(new_msft, "MSFT", "US:MSFT"),
        },
    )
    report = asyncio.run(migration.post_import(ctx, PostImportContext()))

    assert any(name == "market.instruments.get" for name, _ in ctx.calls)
    assert report.warnings == []
    assert len(report.pausedItems) == 1
    assert report.pausedItems[0].owner == "chart"
    assert report.pausedItems[0].count == 2

    check_store = Store(data_dir / "chart.db")
    try:
        chart = check_store.chart("ch-1")
        expected_main_sid = _series(new_aapl, "1d")["seriesId"]
        expected_comp_sid = _series(new_msft, "1d")["seriesId"]
        for variant in (chart["document"], chart["savedDocument"]):
            assert variant["instrument"]["instrumentId"] == new_aapl
            assert variant["series"]["instrumentId"] == new_aapl
            assert variant["series"]["seriesId"] == expected_main_sid
            assert variant["comparisons"][0]["instrument"]["instrumentId"] == new_msft
            assert variant["comparisons"][0]["series"]["seriesId"] == expected_comp_sid
            assert f"{new_aapl}:last" in variant["drawings"]
            assert f"{old_aapl}:last" not in variant["drawings"]
            assert variant["layers"][0]["instrumentId"] == new_aapl

        al_series = check_store.object("alert", "al-series")["value"]
        assert al_series["target"]["instrument"]["instrumentId"] == new_aapl
        assert al_series["target"]["series"]["instrumentId"] == new_aapl
        assert al_series["target"]["series"]["seriesId"] == _series(new_aapl, "1h")["seriesId"]
        assert al_series["state"] == "paused"
        assert al_series["reason"]["code"] == "migration_paused"

        al_wl = check_store.object("alert", "al-wl")["value"]
        assert al_wl["state"] == "paused"

        al_paused = check_store.object("alert", "al-paused")["value"]
        assert al_paused["revision"] == 4

        fired_bar = check_store.object("alert_fired_bar", "al-series")
        assert fired_bar["bars"] == {new_aapl: 1700000000000}
    finally:
        check_store.close()


def test_chart_post_import_syncs_live_alerts_and_tolerates_market_error(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "chart"
    user_dir = tmp_path / "user" / "module-files" / "chart"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    store = Store(data_dir / "chart.db")
    alert_val = {
        "id": "al-live",
        "revision": 1,
        "state": "active",
        "target": {
            "kind": "series",
            "instrument": _instrument("vi2_11111111111111111111111111111111"),
            "series": _series("vi2_11111111111111111111111111111111"),
        },
        "conditions": [],
        "frequency": "once",
        "expiresAt": None,
        "channels": {},
    }
    store.put_object("alert", {"id": "al-live", "value": alert_val}, "ws-1")

    class _FakeAlerts:
        def __init__(self, s: Store):
            self.store = s
            self.loaded = {"ws-1"}
            self.records = {"al-live": ("ws-1", alert_val)}
            self.stopped: list[str] = []

        def stop(self, alert_id: str) -> None:
            self.stopped.append(alert_id)

        def put(self, workspace: str, alert: dict) -> dict:
            self.records[alert["id"]] = (workspace, alert)
            self.store.put_object("alert", {"id": alert["id"], "value": alert}, workspace)
            return alert

    class _FakeCharts:
        entries: dict[str, Any] = {}

    class _FakeApp:
        def __init__(self, s: Store):
            self.store = s
            self.alerts = _FakeAlerts(s)
            self.charts = _FakeCharts()

    fake_app = _FakeApp(store)
    ctx = _FakeCtx(data_dir, user_dir, fail_market=True)
    try:
        report = asyncio.run(migration.post_import(ctx, PostImportContext(), app=fake_app))
        assert len(report.warnings) == 1
        assert len(report.pausedItems) == 1
        assert report.pausedItems[0].count == 1
        assert fake_app.alerts.stopped == ["al-live"]
        assert fake_app.alerts.records["al-live"][1]["state"] == "paused"
        assert isinstance(fake_app.alerts.records["al-live"][1].get("updatedAt"), int)
    finally:
        store.close()


def test_chart_redirects_apply_workspace_scope_parity(tmp_path: Path):
    from modules.chart.backend import redirects

    old_id = "vi2_11111111111111111111111111111111"
    new_id = "vi2_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    store = Store(tmp_path / "chart.db")
    try:
        store.put_chart("ch-ws1", "ws-1", 1, _chart_doc("ch-ws1", old_id, old_id, old_id))
        store.save_chart("ch-ws1")
        store.put_chart("ch-ws2", "ws-2", 1, _chart_doc("ch-ws2", old_id, old_id, old_id))
        store.save_chart("ch-ws2")

        class _FakeMarket:
            async def matches(self, syms: list[str]) -> list[dict[str, Any]]:
                return [
                    {"symbol": s, "status": "redirect", "previousId": s, "instrument": _instrument(new_id)}
                    for s in syms
                    if s == old_id
                ]

        class _FakeAlerts:
            loaded: set[str] = set()
            records: dict[str, Any] = {}

            def load(self, ws: str) -> None:
                self.loaded.add(ws)

            def put(self, ws: str, alert: dict) -> dict:
                self.records[alert["id"]] = (ws, alert)
                store.put_object("alert", {"id": alert["id"], "value": alert}, ws)
                return alert

        class _FakeCharts:
            entries: dict[str, Any] = {"ch-ws1": object(), "ch-ws2": object()}

        fake_app = type("_App", (), {"store": store, "market": _FakeMarket(), "alerts": _FakeAlerts(), "charts": _FakeCharts()})()
        asyncio.run(redirects.apply("ws-1", fake_app))

        assert store.chart("ch-ws1")["document"]["instrument"]["instrumentId"] == new_id
        assert store.chart("ch-ws2")["document"]["instrument"]["instrumentId"] == old_id
        assert "ch-ws1" not in fake_app.charts.entries
        assert "ch-ws2" in fake_app.charts.entries
    finally:
        store.close()


def test_chart_post_import_prunes_unreferenced_research_layers_while_preserving_referenced_digests(tmp_path: Path):
    data_dir = tmp_path / "data" / "modules" / "chart"
    user_dir = tmp_path / "user" / "module-files" / "chart"
    layers_dir = data_dir / "research_layers"
    layers_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    kept_digest = "a" * 64
    stale_digest = "b" * 64
    (layers_dir / f"{kept_digest}.json").write_text('{"id":"lay-1"}', encoding="utf-8")
    (layers_dir / f"{stale_digest}.json").write_text('{"id":"stale"}', encoding="utf-8")

    # 1. Chart DB still references kept_digest (e.g. from v1->v2 upgrade) -> prune removes ONLY stale_digest
    store = Store(data_dir / "chart.db")
    try:
        doc = _chart_doc("ch-1", "vi2_11111111111111111111111111111111", "vi2_11111111111111111111111111111111", "vi2_11111111111111111111111111111111")
        store.put_chart("ch-1", "ws-1", 1, doc)
        store.save_chart("ch-1")
    finally:
        store.close()

    ctx = _FakeCtx(data_dir, user_dir)
    asyncio.run(migration.post_import(ctx, PostImportContext(includedExtras=[])))
    assert (layers_dir / f"{kept_digest}.json").is_file()
    assert not (layers_dir / f"{stale_digest}.json").exists()

    # 2. When chart.db has stripped layers=[] (normal import without research_layers extra), all orphans are removed
    (layers_dir / f"{stale_digest}.json").write_text('{"id":"stale"}', encoding="utf-8")
    store2 = Store(data_dir / "chart.db")
    try:
        empty_doc = {**_chart_doc("ch-1", "vi2_11111111111111111111111111111111", "vi2_11111111111111111111111111111111", "vi2_11111111111111111111111111111111"), "layers": []}
        store2.put_chart("ch-1", "ws-1", 2, empty_doc)
        store2.save_chart("ch-1")
    finally:
        store2.close()

    asyncio.run(migration.post_import(ctx, PostImportContext(includedExtras=[])))
    assert list(layers_dir.iterdir()) == []


def test_chart_v2_to_v3_backfills_null_alert_fired_condition_idempotently_and_enforces_required_str(tmp_path: Path):
    """Genuine v2 chart.db with condition IS NULL alert firing rows upgrades cleanly to v3, satisfies required AlertFired.condition: str, and is idempotent."""
    from pydantic import ValidationError

    from modules.chart.backend import models
    from modules.chart.backend.store import migrate_v2_to_v3

    data_dir = tmp_path / "data" / "modules" / "chart"
    user_dir = tmp_path / "user" / "module-files" / "chart"
    data_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    # AlertFired.condition is strictly required str (None is rejected)
    with pytest.raises(ValidationError):
        models.AlertFired.model_validate({
            "alertId": "al-1",
            "instrumentId": "vi2_11111111111111111111111111111111",
            "triggeredAt": "1700000000000000000",
            "barOpen": "1700000000000000000",
            "condition": None,
            "openTarget": {"module": "chart", "panelType": "main", "objectId": "alert:al-1"},
        })

    # Construct genuine v2 chart.db where fired.condition allows NULL and has legacy NULL rows
    db_path = data_dir / "chart.db"
    raw = sqlite3.connect(db_path)
    try:
        raw.execute(
            "CREATE TABLE fired (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, "
            "alert TEXT NOT NULL, workspace TEXT NOT NULL, at INTEGER NOT NULL, condition TEXT, "
            "record TEXT NOT NULL, cleared INTEGER NOT NULL DEFAULT 0)"
        )
        rec_null = {"id": "fi-null", "alertId": "al-1", "at": 1700000001000, "barTime": 1700000000000,
                    "instrumentId": "vi2_11111111111111111111111111111111", "symbol": "US:AAPL", "message": "Old", "delivered": {}}
        rec_text = {**rec_null, "id": "fi-text", "at": 1700000002000}
        rec_empty = {**rec_null, "id": "fi-empty", "at": 1700000003000}
        raw.execute("INSERT INTO fired (id, alert, workspace, at, condition, record) VALUES (?,?,?,?,?,?)",
                    ("fi-null", "al-1", "ws-1", rec_null["at"], None, json.dumps(rec_null)))
        raw.execute("INSERT INTO fired (id, alert, workspace, at, condition, record) VALUES (?,?,?,?,?,?)",
                    ("fi-text", "al-1", "ws-1", rec_text["at"], "Price crossed 180", json.dumps(rec_text)))
        raw.execute("INSERT INTO fired (id, alert, workspace, at, condition, record) VALUES (?,?,?,?,?,?)",
                    ("fi-empty", "al-1", "ws-1", rec_empty["at"], "", json.dumps(rec_empty)))
        raw.commit()
    finally:
        raw.close()
    (data_dir / "format.json").write_text(json.dumps({"version": 2}), encoding="utf-8")

    ctx = _FakeCtx(data_dir, user_dir)
    steps = {ver: (lambda s=step: s(ctx)) for ver, step in entry.module.format_steps.items()}
    reached = asyncio.run(upgrade.bring_up_to_date(data_dir, entry.module.format_version, steps))
    assert reached == [3]
    assert json.loads((data_dir / "format.json").read_text(encoding="utf-8")) == {"version": 3}

    # Verify NULL -> '' backfill, non-null untouched, and follow_firings validates cleanly against AlertFired
    store = Store(db_path)
    try:
        rows = dict(store.db.execute("SELECT id, condition FROM fired").fetchall())
        assert rows == {"fi-null": "", "fi-text": "Price crossed 180", "fi-empty": ""}

        async def read_all():
            stream = store.follow_firings("ws-1", None, None, 0)
            out = []
            try:
                for _ in range(3):
                    ev, _cursor = await anext(stream)
                    parsed = models.AlertFired.model_validate(ev)
                    out.append(parsed.condition)
            finally:
                await stream.aclose()
            return out

        assert asyncio.run(read_all()) == ["", "Price crossed 180", ""]
    finally:
        store.close()

    # Repeated startup and direct re-execution are 100% idempotent
    assert asyncio.run(upgrade.bring_up_to_date(data_dir, entry.module.format_version, steps)) == []
    migrate_v2_to_v3(data_dir)
    migrate_v2_to_v3(tmp_path / "nonexistent_chart_dir")

    # Offline post_import of a legacy v2 dump with condition IS NULL also backfills cleanly
    dump_dir = tmp_path / "v2_dump" / "data"
    dump_user = tmp_path / "v2_dump" / "user"
    dump_dir.mkdir(parents=True)
    dump_user.mkdir(parents=True)
    raw2 = sqlite3.connect(dump_dir / "chart.db")
    try:
        raw2.execute(
            "CREATE TABLE fired (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, "
            "alert TEXT NOT NULL, workspace TEXT NOT NULL, at INTEGER NOT NULL, condition TEXT, "
            "record TEXT NOT NULL, cleared INTEGER NOT NULL DEFAULT 0)"
        )
        raw2.execute("INSERT INTO fired (id, alert, workspace, at, condition, record) VALUES (?,?,?,?,?,?)",
                     ("fi-dump-null", "al-1", "ws-1", 1700000001000, None, json.dumps(rec_null)))
        raw2.commit()
    finally:
        raw2.close()
    asyncio.run(migration.post_import(_FakeCtx(dump_dir, dump_user), PostImportContext(archiveFormatVersion=2, currentFormatVersion=3)))
    check = sqlite3.connect(dump_dir / "chart.db")
    try:
        assert check.execute("SELECT condition FROM fired WHERE id='fi-dump-null'").fetchone()[0] == ""
    finally:
        check.close()

