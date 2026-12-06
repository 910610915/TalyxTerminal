"""Regression tests for v0.3.0 Block C Chart rework:
- P0-1: Legacy Chart -> Market migration startup retry with backoff, corrupt screen isolation, real built-in formula mappings.
- Batch 2.2 / P1-5: Seamless Auto CVD/Delta lower-TF fallback + Ticks-only mode + legacy cumulative_volume_delta compat.
- P1-8: Native built-in order-flow indicators authoring.read returns read-only doc instead of not_found.
- P1-9: Footprint alerts reject/pause cleanly on unsupported timeframes (1w/1mo) or missing trades + Tap dedup.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import alerting, authoring, migration, orderflow
from modules.chart.backend.feeds import Feed
from modules.chart.backend.pine.indicators import Catalog
from modules.chart.backend.store import Store
from tests.unit.chart.fake_market import BTC, FakeMarket, series_of
from tests.unit.chart.test_alerts import make as make_alerts_app


def _legacy_screen(screen_id: str, name: str, conditions: list[dict], timeframe: str = "1d") -> dict:
    return {
        "id": screen_id,
        "name": name,
        "revision": 1,
        "scope": {"kind": "market", "market": "US"},
        "timeframe": timeframe,
        "conditions": conditions,
    }


def test_p0_1_migration_formula_mappings_and_corrupt_screen_isolation(tmp_path):
    """Real built-in IDs (boll, momentum, stddev, macd) map to valid Market formulas; unsupported ops/indicators become drafts."""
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

    # entering_channel must become draft instead of invalid cross_inside(...)
    ch_screen = migration.convert_legacy_screen(_legacy_screen("sc-ch", "Enter", [{
        "left": {"kind": "price", "field": "close"},
        "op": "entering_channel",
        "right": {"kind": "value", "value": 100},
        "right2": {"kind": "value", "value": 110},
    }]))
    assert ch_screen["mode"] == "draft"
    assert ch_screen["formula"] is None

    # Condition missing `left` must NOT crash convert_legacy_screen; falls back to draft cleanly.
    missing_left = migration.convert_legacy_screen(_legacy_screen("sc-bad-cond", "NoLeft", [{"op": "greater"}]))
    assert missing_left["mode"] == "draft"

    # Corrupt rows in SQLite do not block valid watchlists or valid screens.
    store = Store(tmp_path / "chart.db")
    try:
        store.put_object("watchlist", {"id": "wl-1", "value": {"id": "wl-1", "name": "Main", "revision": 1, "sections": []}}, "w1")
        store.put_object("screen", {"id": "sc-good", "value": _legacy_screen("sc-good", "Good", [{
            "left": {"kind": "price", "field": "close"}, "op": "greater", "right": {"kind": "value", "value": 10},
        }])}, "w1")
        # Insert corrupt JSON row and structurally broken screen row directly into objects table.
        store.db.execute("INSERT INTO objects (kind, id, workspace, record) VALUES (?, ?, ?, ?)", ("screen", "sc-corrupt-json", "w1", "{bad json"))
        store.db.execute("INSERT INTO objects (kind, id, workspace, record) VALUES (?, ?, ?, ?)", ("screen", "sc-no-scope", "w1", json.dumps({"value": {"id": "sc-no-scope", "name": "Broken"}})))
        store.db.commit()

        wl_payload, screen_payload = migration.collect_legacy_objects(store)
        assert len(wl_payload) == 1 and wl_payload[0]["watchlists"][0]["id"] == "wl-1"
        assert len(screen_payload) == 1 and [s["id"] for s in screen_payload[0]["screens"]] == ["sc-good"]
    finally:
        store.close()


def test_p0_1_migration_retries_when_market_unavailable_and_isolates_overlong_screen(tmp_path):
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


def test_auto_cvd_and_delta_seamless_lower_tf_and_ticks_only_mode(tmp_path):
    """Auto mode mixes real trade delta with lower-TF read_data fallback (zero None gaps); Ticks-only keeps None."""
    async def scenario():
        t0 = 1_700_000_000_000
        hour = 3_600_000
        read_data_calls: list[dict] = []

        class FakeClient:
            async def read_data(self, params: dict):
                read_data_calls.append(params)
                # Return two 5m sub-bars inside bar 0 [t0, t0+hour): +30 and -10 => net delta = +20
                return {
                    "columns": [
                        {"name": "time", "unit": None},
                        {"name": "open", "unit": None},
                        {"name": "close", "unit": None},
                        {"name": "volume", "unit": None},
                    ],
                    "rows": [
                        [t0 + 60_000, 100.0, 101.0, 30.0],
                        [t0 + 360_000, 101.0, 100.5, 10.0],
                    ],
                }

        hub = SimpleNamespace(market=SimpleNamespace(client=FakeClient()))
        feed = Feed(hub, "s:btc:1h", BTC, {"seriesId": "s:btc:1h", "timeframe": "1h"}, None)
        feed.syminfo = {"timezone": "UTC"}
        # Bar 0 lacks buyVolume/sellVolume (historical); Bar 1 has real trade buy/sell volume (buy=80, sell=30 => +50).
        feed.columns = {
            "time": [t0, t0 + hour],
            "closeTime": [t0 + hour, t0 + 2 * hour],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [40.0, 110.0],
            "buyVolume": [None, 80.0],
            "sellVolume": [None, 30.0],
            "delta": [None, 50.0],
        }
        feed.ready.set()

        mgr = orderflow.NativeOrderFlowManager()
        auto_msgs: list[dict] = []
        inst_auto = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "auto", "reset": "none"}, auto_msgs.append)
        # Immediate replace uses bar polarity fallback (+40) + real bar (+50) -> no None gap even before lower-TF returns!
        assert auto_msgs[0]["values"]["cvd"] == [40.0, 90.0]

        # Wait for background lower-TF read_data to upgrade bar 0 to +20 (+50 => 70.0)
        assert inst_auto._lower_tf_task is not None
        await inst_auto._lower_tf_task
        assert read_data_calls and read_data_calls[0]["timeframe"] == "5m"
        assert auto_msgs[-1]["values"]["cvd"] == [20.0, 70.0]

        # Forming bar without buyVolume/sellVolume still updates seamlessly in Auto mode
        feed.forming = {
            "time": t0 + 2 * hour, "closeTime": t0 + 3 * hour,
            "open": 102.0, "high": 102.0, "low": 100.0, "close": 100.5, "volume": 15.0,
            "buyVolume": None, "sellVolume": None, "delta": None,
        }
        inst_auto.on_forming(feed)
        assert auto_msgs[-1]["op"] == "update"
        assert auto_msgs[-1]["values"]["cvd"] == [55.0]

        # Ticks-only mode preserves None for bar 0 and computes bar 1 from real trade delta only
        ticks_msgs: list[dict] = []
        inst_ticks = await mgr.attach(feed, {"source": "builtin", "id": "cvd"}, {"mode": "ticks", "reset": "none"}, ticks_msgs.append)
        assert ticks_msgs[0]["values"]["cvd"] == [None, 50.0]

        mgr.detach(inst_auto, auto_msgs.append)
        mgr.detach(inst_ticks, ticks_msgs.append)

        # Backward compatibility: old builtin:cumulative_volume_delta still resolves cleanly in Catalog
        catalog = Catalog(SimpleNamespace(), tmp_path / "user_ind")
        legacy_def = catalog.definition({"source": "builtin", "id": "cumulative_volume_delta"})
        assert legacy_def.path.name == "cumulative_volume_delta.py"

        # #11 #11: read_indicator(view="list") hides the duplicate legacy cumulative_volume_delta alias
        from modules.chart.backend import actions as chart_actions

        fake_app = SimpleNamespace(
            catalog=SimpleNamespace(
                entries=lambda: asyncio.sleep(
                    0,
                    result=[
                        {"id": "cvd", "source": "builtin", "title": "Cumulative Volume Delta", "shortTitle": "CVD", "category": "Volume", "overlay": False},
                        {"id": "cumulative_volume_delta", "source": "builtin", "title": "Cumulative Volume Delta", "shortTitle": "CVD", "category": "Volume", "overlay": False},
                    ],
                )
            )
        )
        listed = await chart_actions.read_indicator(fake_app, {"view": "list"}, SimpleNamespace(workspace_id="w1"))
        assert [item["name"] for item in listed["indicators"]] == ["cvd"]

    asyncio.run(scenario())


def test_p1_8_authoring_read_returns_readonly_doc_for_native_orderflow():
    """Clicking {} on native cvd/delta/liquidity_heatmap/footprint returns read-only docs instead of not_found."""
    async def scenario():
        for ind_id in ("cvd", "delta", "liquidity_heatmap", "footprint"):
            doc = await authoring.read({"sourceKey": f"builtin/{ind_id}"})
            assert doc["readOnly"] is True
            assert doc["sourceKey"] == f"builtin/{ind_id}"
            assert doc["content"].strip()

        with pytest.raises(ContractError) as exc:
            await authoring.read({"sourceKey": "builtin/does_not_exist"})
        assert exc.value.code == "not_found"

    asyncio.run(scenario())


def test_p1_9_footprint_alert_rejects_weekly_pauses_on_unsupported_and_tap_deduplicates(tmp_path):
    """Footprint alerts reject 1w/1mo, pause with reason on footprint_session error, and Tap deduplicates same-ts appends."""
    async def scenario():
        # 1. Tap deduplicates same-timestamp appends in place
        observed: list[tuple[int, bool]] = []
        watching = SimpleNamespace(
            rebase=lambda: None,
            observe=lambda ts, closed, seq=None: observed.append((ts, closed)),
            on_indicator_error=lambda code, msg: None,
            alerts=SimpleNamespace(source_changed_for=lambda *_: None),
            alert_id="a1",
        )
        tap = alerting.Tap(watching, {"kind": "indicator", "definition": {"source": "builtin", "id": "delta"}, "output": "delta"})
        tap({"op": "replace", "time": [1000, 2000], "values": {"delta": [10.0, 20.0]}})
        tap({"op": "append", "time": [2000], "values": {"delta": [25.0]}})
        assert tap.times == [1000, 2000]
        assert tap.value("delta", 2000, True) == 25.0

        # 2. Alert creation rejects unsupported timeframe (1w) for footprint
        market = FakeMarket()
        app = make_alerts_app(tmp_path, market)
        app.alerts.open.add("w1")
        try:
            weekly_spec = {
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1w")},
                "conditions": [{
                    "left": {
                        "kind": "alertcondition",
                        "definition": {"source": "builtin", "id": "footprint"},
                        "params": {"priceStep": 0, "imbalanceRatio": 3.0, "minImbalanceRun": 3},
                        "condition": "stacked_buy",
                    },
                    "op": "triggered",
                }],
                "frequency": "once",
                "expiresAt": None,
                "message": "fp",
                "name": None,
                "channels": {"toast": True, "sound": False, "mobile": False},
            }
            with pytest.raises(ContractError) as exc:
                await app.alerts.create("w1", weekly_spec)
            assert exc.value.code == "invalid_input"

            # 3. Footprint alert on an instrument whose market.footprint_session fails pauses with clear reason
            orig_subscribe = market.subscribe

            async def failing_fp_subscribe(name: str, params: dict):
                if name == "market.footprint_session":
                    raise ContractError("unsupported", "No trades available for this instrument")
                return await orig_subscribe(name, params)

            market.subscribe = failing_fp_subscribe
            intraday_spec = {
                **weekly_spec,
                "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC, "1m")},
            }
            created = await app.alerts.create("w1", intraday_spec)
            session = await market.session(BTC["instrumentId"])
            now = 1_700_000_000_000
            session.replace([
                {"time": now, "closeTime": now + 60_000, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
            ])
            for _ in range(50):
                cur = app.alerts.get("w1", created["id"])
                if cur["state"] == "paused":
                    break
                await asyncio.sleep(0.02)
            paused = app.alerts.get("w1", created["id"])
            assert paused["state"] == "paused", paused
            assert paused["reason"]["code"] == "unsupported"
            assert "No trades" in paused["reason"]["message"]
        finally:
            await app.close()

    asyncio.run(scenario())
