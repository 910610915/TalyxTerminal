"""Unit tests for v0.3.2 Market watchlist fixes (GitHub Issue #3 Market side)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from talyx_sdk.errors import ContractError

from modules.market.backend.watchlists import Watchlists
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
        self.workspace_store = WorkspaceStore(root / "workspace.sqlite")
        self.watchlists = Watchlists(self, self.workspace_store)
        self.public = self._Public(known)

    class _Public:
        def __init__(self, known: dict[str, dict]):
            self.known = known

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
            # 1. Create list with an explicit empty named section and verify it persists.
            created = await market.watchlists.write_action(
                {"operation": {"op": "create", "name": "Core", "sections": [{"name": "Macro"}]}},
                "ws1",
            )
            wl_id = created["watchlist"]["id"]
            stored = market.watchlists.get("ws1", wl_id)
            assert [(s["id"], s["name"], len(s["members"])) for s in stored["sections"]] == [("s1", "Macro", 0)]

            # 2. Rename watchlist and add a second section omitting id while existing id is "s2" (collision-free).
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

            # Clean back to two distinct sections: unnamed "" and named "Alts".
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

            # 3. Explicitly adding with section="" targets the unnamed section (not the last section "Alts").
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

            # 4. Omitting section (or section=None) keeps legacy default: appends to the last section ("Alts").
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

            # 5. Adding a duplicate instrument is rejected cleanly without mutating stored watchlist.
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

            # 6. Cross-section reorder & drag into renamed section persists exact order.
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
