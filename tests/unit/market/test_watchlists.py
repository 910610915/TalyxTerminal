"""Market watchlist & screen migration, section targeting/reordering, and migration timeout tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from talyx_sdk.errors import ContractError

from modules.chart.backend import changes as chart_changes
from modules.chart.backend.migration import convert_legacy_screen, migrate_to_market
from modules.chart.backend.store import Store as ChartStore
from modules.market.backend.app import Market
from modules.market.backend.entry import upgrade_v6_watchlist_migration
from modules.market.backend.screens import Screens as MarketScreens
from modules.market.backend.watchlists import Watchlists as MarketWatchlists
from modules.market.backend.workspace_store import WorkspaceStore
from vocabulary.identity import instrument_id


def _make_inst(sym: str, venue: str = "okx") -> dict:
    base, quote = sym.split("/")
    raw = {
        "identityVersion": 1,
        "venueId": venue,
        "symbol": sym,
        "displaySymbol": sym,
        "marketType": "spot",
        "assetClass": "crypto",
        "base": base,
        "quote": quote,
        "contractOrientation": "none",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }
    return {**raw, "instrumentId": instrument_id(raw)}


class _StubMarket:
    def __init__(self, root: Path, known: dict[str, dict]):
        self.root = root
        self.known = known
        self.workspace_store = WorkspaceStore(root / "workspace.sqlite")
        self.watchlists = MarketWatchlists(self, self.workspace_store)
        self.screens = MarketScreens(self, self.workspace_store)
        self.public = self._Public(known)

    class _Public:
        def __init__(self, known: dict[str, dict]):
            self.known = known

        async def match(self, text: str, _opts: dict):
            inst = self.known.get(text)
            return {"status": "found", "instrument": inst} if inst else {"status": "not_found"}

        async def record(self, text: str) -> dict:
            inst = self.known.get(text)
            if inst is None:
                raise ContractError("not_found", f"No instrument matches {text}")
            return inst

        def spelling(self, inst: dict) -> str:
            return f"{inst['venueId']}:{inst['symbol']}"

        async def quotes(self, value: dict) -> dict:
            return {"items": [{"instrumentId": sym, "quote": None} for sym in value["symbols"]]}

    def instrument_record(self, value: dict) -> dict:
        return value


async def _coro(val):
    return val


def test_fresh_install_seeds_default_watchlist_in_market_without_chart(tmp_path):
    async def scenario():
        data_dir = tmp_path / "fresh_market"
        data_dir.mkdir()
        ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: _coro({"dataDir": str(data_dir)})))
        await upgrade_v6_watchlist_migration(ctx)

        btc = _make_inst("BTC/USDT")
        market = _StubMarket(data_dir, {"okx:BTC/USDT": btc, btc["instrumentId"]: btc})
        try:
            assert not market.watchlists.migration_pending()
            await market.watchlists.ensure_seeded("ws1")
            lists = market.watchlists.all("ws1")
            assert len(lists) == 1
            assert lists[0]["sections"][0]["members"][0]["instrument"]["instrumentId"] == btc["instrumentId"]
        finally:
            await market.watchlists.close()
            market.workspace_store.close()

    asyncio.run(scenario())


def test_v5_to_v6_upgrade_migrates_chart_watchlists_and_screens_idempotently(tmp_path):
    async def scenario():
        market_dir = tmp_path / "market_data"
        market_dir.mkdir()
        (market_dir / "identity.sqlite").write_bytes(b"SQLite format 3\x00")
        ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: _coro({"dataDir": str(market_dir)})))
        await upgrade_v6_watchlist_migration(ctx)

        btc = _make_inst("BTC/USDT")
        eth = _make_inst("ETH/USDT")
        market = _StubMarket(market_dir, {"okx:BTC/USDT": btc, "okx:ETH/USDT": eth})

        assert market.watchlists.migration_pending()
        await market.watchlists.ensure_seeded("ws1")
        assert market.watchlists.all("ws1") == []

        chart_store = ChartStore(tmp_path / "chart.db")
        legacy_wl = {
            "id": "wl-legacy001",
            "name": "My Old List",
            "revision": 4,
            "sections": [{"id": "s1", "name": "Core", "members": [{"instrument": btc}, {"instrument": eth}]}],
        }
        chart_store.put_object("watchlist", {"id": legacy_wl["id"], "value": legacy_wl}, "ws1")
        chart_store.put_object("seeded", {"id": "ws1"}, "ws1")

        builtin_screen = {
            "id": "sc-builtin01",
            "name": "RSI Oversold",
            "revision": 2,
            "scope": {"kind": "watchlist", "watchlistId": "wl-legacy001"},
            "timeframe": "1d",
            "conditions": [
                {
                    "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "rsi"}, "params": {"length": 14}, "output": "rsi"},
                    "op": "less",
                    "right": {"kind": "value", "value": 30},
                },
                {
                    "left": {"kind": "price", "field": "close"},
                    "op": "greater",
                    "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "sma"}, "params": {"length": 200}, "output": "sma"},
                },
            ],
        }
        custom_screen = {
            "id": "sc-custom01",
            "name": "My Pyne Signal",
            "revision": 1,
            "scope": {"kind": "watchlist", "watchlistId": "wl-legacy001"},
            "timeframe": "1h",
            "conditions": [
                {
                    "left": {"kind": "indicator", "definition": {"source": "user", "id": "my_custom.py"}, "params": {"n": 5}, "output": "sig"},
                    "op": "greater",
                    "right": {"kind": "value", "value": 0},
                },
            ],
        }
        chart_store.put_object("screen", {"id": builtin_screen["id"], "value": builtin_screen}, "ws1")
        chart_store.put_object("screen", {"id": custom_screen["id"], "value": custom_screen}, "ws1")

        async def rpc(name: str, payload: dict, *, workspace=None):
            if name == "market.write_watchlist":
                return await market.watchlists.write_action(payload, workspace)
            if name == "market.write_screen":
                return await market.screens.write_action(payload, workspace)
            raise AssertionError(f"Unexpected call {name}")

        fake_chart = SimpleNamespace(store=chart_store, ctx=SimpleNamespace(call=rpc))

        assert await migrate_to_market(fake_chart) is True
        assert await migrate_to_market(fake_chart) is False

        dup = market.watchlists.migrate([{"workspaceId": "ws1", "seeded": True, "watchlists": [legacy_wl]}], done=True)
        assert dup["migrated"] == 0 and dup["skipped"] == 1

        assert not market.watchlists.migration_pending()
        await market.watchlists.ensure_seeded("ws1")
        wls = market.watchlists.all("ws1")
        assert [w["id"] for w in wls] == ["wl-legacy001"]
        assert wls[0]["name"] == "My Old List"
        assert wls[0]["revision"] == 4
        assert [m["instrument"]["instrumentId"] for m in wls[0]["sections"][0]["members"]] == [
            btc["instrumentId"],
            eth["instrumentId"],
        ]

        screens = {s["id"]: s for s in market.screens.all("ws1")}
        assert set(screens) == {"sc-builtin01", "sc-custom01"}
        assert screens["sc-builtin01"]["mode"] == "formula"
        assert "rsi(close, 14)" in screens["sc-builtin01"]["formula"]
        assert "sma(close, 200)" in screens["sc-builtin01"]["formula"]
        assert screens["sc-custom01"]["mode"] == "draft"
        assert screens["sc-custom01"]["name"] == "My Pyne Signal"
        assert screens["sc-custom01"]["draftNote"]
        assert any("my_custom.py" in line for line in screens["sc-custom01"]["legacyConditions"])

        many = [{"instrument": _make_inst(f"COIN{i}/USDT")} for i in range(250)]
        big = market.watchlists.create("ws1", "Big 250", [{"id": "s1", "name": "All", "members": many}])
        assert sum(len(s["members"]) for s in big["sections"]) == 250

        wl_map = market.watchlists.copy_workspace("ws1", "ws2")
        sc_map = market.screens.copy_workspace("ws1", "ws2", wl_map)
        # Global watchlists are shared (never duplicated on copy_workspace); copied screens keep the same watchlistId.
        assert wl_map == {} and len(sc_map) == 2
        ws2_screens = {s["name"]: s for s in market.screens.all("ws2")}
        assert ws2_screens["RSI Oversold"]["scope"]["watchlistId"] == "wl-legacy001"

        preview = [*market.watchlists.delete_workspace("ws2", preview=True), *market.screens.delete_workspace("ws2", preview=True)]
        assert not any("My Old List" in line for line in preview)
        assert any("RSI Oversold" in line for line in preview)
        market.watchlists.delete_workspace("ws2", preview=False)
        market.screens.delete_workspace("ws2", preview=False)
        market.workspace_store.clear_workspace("ws2")
        # Deleting a workspace removes its screens ONLY; global watchlists stay intact.
        assert len(market.watchlists.all()) == 2 and market.screens.all("ws2") == []

        chart_store.close()
        await market.watchlists.close()
        market.workspace_store.close()

    asyncio.run(scenario())


def test_chart_changes_safely_skips_historical_watchlist_and_screen_reverts(tmp_path):
    store = ChartStore(tmp_path / "chart.db")
    try:
        wl_obj = json.dumps({"id": "wl-old", "value": {"id": "wl-old", "name": "Old List"}})
        sc_obj = json.dumps({"id": "sc-old", "value": {"id": "sc-old", "name": "Old Screen"}})
        with store.transaction():
            store.write(
                "INSERT INTO changes(call_id, run_id, workspace, kind, object_id, original, changed) VALUES(?,?,?,?,?,?,?)",
                ("call-hist-1", "run-1", "ws1", "watchlist", "wl-old", None, wl_obj),
            )
            store.write(
                "INSERT INTO changes(call_id, run_id, workspace, kind, object_id, original, changed) VALUES(?,?,?,?,?,?,?)",
                ("call-hist-2", "run-1", "ws1", "screen", "sc-old", None, sc_obj),
            )
        listed = chart_changes.listed(store, ["call-hist-1", "call-hist-2"], "run-1")
        assert len(listed) == 2
        assert all(item["openTarget"]["module"] == "market" for item in listed)

        dummy_app = SimpleNamespace(store=store)
        chart_changes.revert(dummy_app, "call-hist-1", "undo")
        chart_changes.revert(dummy_app, "call-hist-2", "undo")
    finally:
        store.close()


def test_convert_legacy_screen_preserves_custom_and_converts_builtin():
    converted = convert_legacy_screen(
        {
            "id": "sc-1",
            "name": "Cross",
            "scope": {"kind": "market", "market": "US"},
            "timeframe": "1d",
            "conditions": [
                {
                    "left": {"kind": "price", "field": "close"},
                    "op": "crossing_up",
                    "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "ema"}, "params": {"period": 50}, "output": "ema"},
                }
            ],
        }
    )
    assert converted["mode"] == "formula"
    assert converted["formula"] == "cross_above(close, ema(close, 50))"

    draft = convert_legacy_screen(
        {
            "id": "sc-2",
            "name": "Custom",
            "scope": {"kind": "market", "market": "US"},
            "timeframe": "1d",
            "conditions": [
                {
                    "left": {"kind": "indicator", "definition": {"source": "user", "id": "chan.py"}, "params": {}, "output": "bi"},
                    "op": "greater",
                    "right": {"kind": "value", "value": 1},
                }
            ],
        }
    )
    assert draft["mode"] == "draft"
    assert draft["formula"] is None
    assert draft["draftNote"] and "chan.py" in draft["draftNote"]


def test_watchlist_sections_targeted_add_empty_sections_and_reorder(tmp_path: Path) -> None:
    async def scenario() -> None:
        btc = _make_inst("BTC/USDT")
        eth = _make_inst("ETH/USDT")
        sol = _make_inst("SOL/USDT")
        known = {
            "okx:BTC/USDT": btc,
            "okx:ETH/USDT": eth,
            "okx:SOL/USDT": sol,
            btc["instrumentId"]: btc,
            eth["instrumentId"]: eth,
            sol["instrumentId"]: sol,
        }
        market = _StubMarket(tmp_path, known)
        try:
            created = await market.watchlists.write_action(
                {"operation": {"op": "create", "name": "Core", "sections": [{"name": "Macro"}]}},
                "ws1",
            )
            wl_id = created["watchlist"]["id"]
            stored = market.watchlists.get("ws1", wl_id)
            assert [(s["id"], s["name"], len(s["members"])) for s in stored["sections"]] == [("s1", "Macro", 0)]

            await market.watchlists.write_action(
                {
                    "operation": {
                        "op": "update",
                        "watchlistId": wl_id,
                        "revision": stored["revision"],
                        "name": "Core Renamed",
                        "sections": [
                            {"id": "s2", "name": "", "members": [{"instrument": btc}]},
                            {"name": "Alts", "members": []},
                            {"name": None, "members": []},
                        ],
                    }
                },
                "ws1",
            )
            stored = market.watchlists.get("ws1", wl_id)
            assert stored["name"] == "Core Renamed"
            assert [s["id"] for s in stored["sections"]] == ["s2", "s1", "s3"]
            assert [s["name"] for s in stored["sections"]] == ["", "Alts", ""]

            await market.watchlists.write_action(
                {
                    "operation": {
                        "op": "update",
                        "watchlistId": wl_id,
                        "revision": stored["revision"],
                        "sections": [
                            {"id": "s1", "name": "", "members": [{"instrument": btc}]},
                            {"id": "s2", "name": "Alts", "members": []},
                        ],
                    }
                },
                "ws1",
            )
            stored = market.watchlists.get("ws1", wl_id)

            await market.watchlists.write_action(
                {
                    "operation": {
                        "op": "update",
                        "watchlistId": wl_id,
                        "revision": stored["revision"],
                        "add": [{"instrument": eth, "section": ""}],
                    }
                },
                "ws1",
            )
            stored = market.watchlists.get("ws1", wl_id)
            assert [m["instrument"]["instrumentId"] for m in stored["sections"][0]["members"]] == [
                btc["instrumentId"],
                eth["instrumentId"],
            ]
            assert stored["sections"][1]["members"] == []

            await market.watchlists.write_action(
                {
                    "operation": {
                        "op": "update",
                        "watchlistId": wl_id,
                        "revision": stored["revision"],
                        "add": [{"symbol": "okx:SOL/USDT", "section": None}],
                    }
                },
                "ws1",
            )
            stored = market.watchlists.get("ws1", wl_id)
            assert [m["instrument"]["instrumentId"] for m in stored["sections"][1]["members"]] == [sol["instrumentId"]]

            with pytest.raises(ContractError) as exc_info:
                await market.watchlists.write_action(
                    {
                        "operation": {
                            "op": "update",
                            "watchlistId": wl_id,
                            "revision": stored["revision"],
                            "add": [{"instrument": btc, "section": "Alts"}],
                        }
                    },
                    "ws1",
                )
            assert exc_info.value.code == "invalid_input"
            assert market.watchlists.get("ws1", wl_id)["revision"] == stored["revision"]

            await market.watchlists.write_action(
                {
                    "operation": {
                        "op": "update",
                        "watchlistId": wl_id,
                        "revision": stored["revision"],
                        "sections": [
                            {"id": "s1", "name": "Majors", "members": [{"instrument": eth}]},
                            {"id": "s2", "name": "Alts", "members": [{"instrument": sol}, {"instrument": btc}]},
                        ],
                    }
                },
                "ws1",
            )
            reloaded = market.watchlists.get("ws1", wl_id)
            assert [(s["id"], s["name"], [m["instrument"]["instrumentId"] for m in s["members"]]) for s in reloaded["sections"]] == [
                ("s1", "Majors", [eth["instrumentId"]]),
                ("s2", "Alts", [sol["instrumentId"], btc["instrumentId"]]),
            ]
        finally:
            await market.watchlists.close()
            market.workspace_store.close()

    asyncio.run(scenario())


def test_watchlists_no_chart_db_probe_timeout_and_migrate_done_clears_pending(tmp_path: Path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        try:
            assert not hasattr(market.watchlists, "has_legacy_chart_db")
            assert market.watchlists.migration_timeout_s == pytest.approx(60.0)

            # With migration pending, check_migration_pending MUST NOT probe ../chart/chart.db or clear immediately
            market.watchlists.set_migration_pending(True)
            market.watchlists.migration_timeout_s = 0.05
            market.watchlists.check_migration_pending()
            assert market.watchlists.migration_pending() is True
            assert market.watchlists._migration_timer is not None

            # Queued workspace waits while pending, then timeout unlocks and clears _pending_seed_workspaces
            market.watchlists.seed_if_needed("ws-timeout")
            assert "ws-timeout" in market.watchlists._pending_seed_workspaces
            await asyncio.sleep(0.12)
            assert market.watchlists.migration_pending() is False
            assert "ws-timeout" not in market.watchlists._pending_seed_workspaces

            # migrate(done=True) MUST call _seed_pending_workspaces() and clear _pending_seed_workspaces
            seeded_calls: list[str] = []
            orig_seed = market.watchlists.seed_if_needed

            def _record_seed(ws: str) -> None:
                seeded_calls.append(ws)
                orig_seed(ws)

            market.watchlists.seed_if_needed = _record_seed  # type: ignore[method-assign]
            market.watchlists.set_migration_pending(True)
            market.watchlists.migration_timeout_s = 60.0
            market.watchlists._pending_seed_workspaces.add("ws-queued-only")
            market.watchlists.migrate([], done=True)
            assert market.watchlists.migration_pending() is False
            assert market.watchlists._pending_seed_workspaces == set()
            assert "ws-queued-only" in seeded_calls
        finally:
            await market.close()

    asyncio.run(scenario())
