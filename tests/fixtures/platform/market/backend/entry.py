"""Stands in for Market where a platform test needs the real Chart: what Chart calls, one instrument (OKX BTC/USDT),
and a session stream whose bars the test pushes (``push``). A restarted process starts with the same history."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from talyx_sdk.declare import Model, Module
from talyx_sdk.process import Call, Context

from modules.market.backend.screens import Screens
from modules.market.backend.watchlists import Watchlists
from modules.market.backend.workspace_store import WorkspaceStore
from vocabulary.identity import instrument_id

module = Module("market")
Json = dict[str, Any]
BTC = {"identityVersion": 1, "venueId": "okx", "symbol": "BTC/USDT", "displaySymbol": "BTC/USDT", "marketType": "spot",
       "assetClass": "crypto", "base": "BTC", "quote": "USDT", "contractOrientation": "none", "calendarId": "24_7",
       "adjustmentEligible": False}
BTC["instrumentId"] = instrument_id(BTC)
MINUTE = 60_000
START = int(time.time() * 1000) // MINUTE * MINUTE - 50 * MINUTE   # the last hour, as Market would send it
HISTORY = [{"time": START + i * MINUTE, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1.0}
           for i in range(50)]
SESSIONS: list[asyncio.Queue] = []


class _FixturePublic:
    async def match(self, text: str, _opts: dict) -> dict:
        if text in ("okx:BTC/USDT", BTC["instrumentId"]):
            return {"status": "found", "instrument": BTC}
        return {"status": "not_found"}

    async def record(self, text: str) -> dict:
        if text in ("okx:BTC/USDT", BTC["instrumentId"]):
            return BTC
        from talyx_sdk.errors import ContractError
        raise ContractError("not_found", f"Unknown symbol {text}")

    def spelling(self, inst: dict) -> str:
        return f"{inst['venueId']}:{inst['symbol']}"

    async def quotes(self, value: dict) -> dict:
        return {"items": [{"instrumentId": sym, "quote": None} for sym in value.get("symbols", [])]}


class _FixtureMarket:
    public = _FixturePublic()

    def instrument_record(self, value: dict) -> dict:
        return value if value.get("instrumentId") else BTC


workspace_store: WorkspaceStore | None = None
watchlists_svc: Watchlists | None = None
screens_svc: Screens | None = None


@module.on_start
async def start(ctx: Context) -> None:
    global workspace_store, watchlists_svc, screens_svc
    root = Path((await ctx.platform.storage())["dataDir"])
    workspace_store = WorkspaceStore(root / "workspace.sqlite")
    stub = _FixtureMarket()
    stub.root = root
    watchlists_svc = Watchlists(stub, workspace_store)
    screens_svc = Screens(stub, workspace_store)
    stub.watchlists = watchlists_svc


@module.changes
class FixtureChanges:
    @staticmethod
    async def list(call_ids, run_id):
        return workspace_store.list_changes(call_ids, run_id)

    @staticmethod
    async def revert(call_id, direction):
        applied = workspace_store.revert_change(call_id, direction)
        for workspace, kind, object_id, value in applied:
            if kind == "watchlist":
                if value is None:
                    watchlists_svc.publish(workspace, {"type": "watchlist_removed", "id": object_id})
                else:
                    watchlists_svc.publish(workspace, {"type": "watchlist", "value": value})


@module.on_copy_workspace
async def copy_workspace(source: str, copy: str) -> None:
    wl_map = watchlists_svc.copy_workspace(source, copy)
    screens_svc.copy_workspace(source, copy, wl_map)


@module.on_delete_workspace
async def delete_workspace(workspace: str, *, preview: bool) -> list[str]:
    if preview:
        return [*watchlists_svc.delete_workspace(workspace, preview=True),
                *screens_svc.delete_workspace(workspace, preview=True)]
    watchlists_svc.delete_workspace(workspace, preview=False)
    screens_svc.delete_workspace(workspace, preview=False)
    workspace_store.clear_workspace(workspace)
    return []


class Empty(Model):
    pass


class Bar(Model):
    close: float


def ns(ms: int) -> str:
    return str(ms * 1_000_000)


def columns(rows: list[dict]) -> dict:
    return {"time": [ns(row["time"]) for row in rows], "closeTime": [ns(row["time"] + MINUTE) for row in rows],
            **{key: [repr(row[key]) for row in rows] for key in ("open", "high", "low", "close", "volume")}}


@module.action("instruments.get", effects=["read"])
async def get(input: Json, call: Call) -> Json:
    """Match each requested symbol or ID."""
    return {"items": [
        {"instrument": BTC, "status": "found", "symbol": "okx:BTC/USDT"} if symbol in ("okx:BTC/USDT", BTC["instrumentId"])
        else {"status": "not_found", "symbol": symbol} for symbol in input["symbols"]], "nextCursor": None}


@module.action("instruments.terms", effects=["read"])
async def terms(input: Json, call: Call) -> Json:
    """Trading terms."""
    return {"items": [{"instrumentId": item, "priceIncrement": "0.1"} for item in input["symbols"]]}


@module.action("read_series", effects=["read"])
async def read(input: Json, call: Call) -> Json:
    """Older bars."""
    before = int(input["before"]) // 1_000_000
    rows = [row for row in HISTORY if row["time"] < before][-input["limit"]:]
    return {"columns": columns(rows), "hasMoreBefore": False}


@module.action("calendar.sessions", effects=["read"])
async def sessions(input: Json, call: Call) -> Json:
    """A 24/7 calendar."""
    return {"timezone": "UTC"}


@module.action("calendar.bar_times", effects=["read"])
async def bar_times(input: Json, call: Call) -> Json:
    """Minute bars around the clock."""
    step = int(input["timeframe"][:-1]) * MINUTE
    start, end = int(input["start"]) // 1_000_000, int(input["end"]) // 1_000_000
    opens = list(range(start, end, step))[:5000]
    return {"timezone": "UTC", "evidence": "verified", "coveredFrom": None, "coveredUntil": None,
            "open": [ns(time) for time in opens], "close": [ns(time + step) for time in opens], "next": None,
            "reason": None}


@module.action("read_quotes", effects=["read"])
async def quotes(input: Json, call: Call) -> Json:
    """No quotes."""
    return {"items": []}


@module.action(effects=["read"])
async def subscribers(input: Empty, call: Call) -> Json:
    """How many session streams are open in this process."""
    return {"sessions": len(SESSIONS)}


@module.action(effects=["write"])
async def push(input: Bar, call: Call) -> Json:
    """The next minute bar, closed at ``close``, to every open session."""
    last = HISTORY[-1]
    row = {"time": last["time"] + MINUTE, "open": last["close"], "high": max(last["close"], input.close),
           "low": min(last["close"], input.close), "close": input.close, "volume": 1.0}
    HISTORY.append(row)
    for queue in SESSIONS:
        queue.put_nowait({"type": "append", "columns": columns([row]), "revision": 1})
    return {"sessions": len(SESSIONS)}


@module.action("read_watchlist", effects=["read"])
async def read_watchlist(input: Json, call: Call) -> Json:
    """Read workspace watchlists."""
    return await watchlists_svc.read_action(input, call.workspace_id)


@module.action("write_watchlist", effects=["write"])
async def write_watchlist(input: Json, call: Call) -> Json:
    """Write workspace watchlists."""
    return await watchlists_svc.write_action(input, call.workspace_id, call=call)


@module.action("read_screen", effects=["read"])
async def read_screen(input: Json, call: Call) -> Json:
    """Read workspace saved screens."""
    return await screens_svc.read_action(input, call.workspace_id)


@module.action("write_screen", effects=["write"])
async def write_screen(input: Json, call: Call) -> Json:
    """Write workspace saved screens."""
    return await screens_svc.write_action(input, call.workspace_id, call=call)


@module.stream()
async def watchlists(params: Json, call: Call) -> AsyncIterator[Json]:
    """Workspace watchlists stream."""
    async for item in watchlists_svc.stream(call.workspace_id):
        yield item


@module.stream()
async def session(params: Json, call: Call) -> AsyncIterator[Json]:
    """The window, then live minute bars as they are pushed."""
    queue: asyncio.Queue = asyncio.Queue()
    SESSIONS.append(queue)
    try:
        yield {"type": "replace", "page": {
            "instrumentId": BTC["instrumentId"], "seriesId": params["series"]["seriesId"], "columns": columns(HISTORY),
            "forming": None, "range": None, "gaps": [], "hasMoreBefore": False, "nextBefore": None, "source": None,
            "fill": {"state": "done", "problem": None}, "revision": 1}}
        yield {"type": "status", "state": "live", "problem": None, "since": ns(HISTORY[-1]["time"])}
        while True:
            yield await queue.get()
    finally:
        SESSIONS.remove(queue)
