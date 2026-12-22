"""An in-process stand-in for Market's public services and session stream (Chart tests)."""
from __future__ import annotations

import asyncio

from talyx_sdk import ContractError

from vocabulary.identity import instrument_id
from vocabulary.instruments import MarketInstrument, ohlcv_series

BTC = {"identityVersion": 1, "venueId": "okx", "symbol": "BTC/USDT",
       "displaySymbol": "BTC/USDT", "marketType": "spot", "assetClass": "crypto", "base": "BTC", "quote": "USDT",
       "contractOrientation": "none", "calendarId": "24_7", "adjustmentEligible": False}
ETH = {**BTC, "symbol": "ETH/USDT", "displaySymbol": "ETH/USDT", "base": "ETH"}
BTC["instrumentId"], ETH["instrumentId"] = instrument_id(BTC), instrument_id(ETH)


def ns(ms: int) -> str:
    return str(ms * 1_000_000)


def market_columns(rows: list[dict]) -> dict:
    return {"time": [ns(row["time"]) for row in rows], "closeTime": [ns(row["time"] + 60_000) for row in rows],
            **{key: [repr(row[key]) for row in rows] for key in ("open", "high", "low", "close")},
            "volume": [None if row["volume"] is None else repr(row["volume"]) for row in rows]}


def market_row(row: dict) -> dict:
    return {"time": ns(row["time"]), "closeTime": ns(row["time"] + 60_000),
            **{key: repr(row[key]) for key in ("open", "high", "low", "close", "volume")}}


def points_columns(columns: dict) -> dict:
    return {key: [ns(value) if key == "time" else repr(value) for value in values] for key, values in columns.items()}


class Session:
    def __init__(self, market: FakeMarket, params: dict):
        self.market, self.params = market, params
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.sequence = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        self.sequence += 1
        return item

    async def close(self):
        self.closed = True
        self.queue.put_nowait(None)

    async def drained(self):
        """Until Chart has handled every item sent so far: a feed takes each item at once (no
        waiting), and a notification it starts gets its first step."""
        while not self.queue.empty():
            await asyncio.sleep(0)
        for _ in range(2):
            await asyncio.sleep(0)

    # what Market sends
    def replace(self, rows: list[dict], forming: dict | None = None, has_more_before: bool = False,
                fill: str = "done", fill_problem: dict | None = None):
        self.queue.put_nowait({"type": "replace", "page": {
            "instrumentId": self.params["instrument"]["instrumentId"], "seriesId": self.params["series"]["seriesId"],
            "columns": market_columns(rows), "forming": market_row(forming) if forming else None, "range": None,
            "gaps": [], "hasMoreBefore": has_more_before, "nextBefore": None, "source": None,
            "fill": {"state": fill, "problem": fill_problem}, "revision": 1}})

    def append(self, rows: list[dict]):
        self.queue.put_nowait({"type": "append", "columns": market_columns(rows), "revision": 1})

    def update(self, row: dict):
        self.queue.put_nowait({"type": "update", "row": market_row(row), "receivedAt": "0"})

    # a point series (open interest, funding, derived_value): stored points, then the latest live observation
    def replace_points(self, columns: dict, *, has_more_before: bool = False,
                       fill: str = "done", fill_problem: dict | None = None):
        self.queue.put_nowait({"type": "replace", "page": {
            "instrumentId": self.params["instrument"]["instrumentId"], "seriesId": self.params["series"]["seriesId"],
            "columns": points_columns(columns), "forming": None, "range": None, "gaps": [], "hasMoreBefore": has_more_before,
            "nextBefore": None, "source": None, "fill": {"state": fill, "problem": fill_problem}, "revision": 1}})

    def append_points(self, columns: dict):
        self.queue.put_nowait({"type": "append", "columns": points_columns(columns), "revision": 1})

    def observe(self, row: dict):
        self.queue.put_nowait({"type": "update", "row": {key: ns(value) if key == "time" else repr(value)
                                                         for key, value in row.items()}, "receivedAt": "0"})

    def status(self, state: str, problem: dict | None = None):
        self.queue.put_nowait({"type": "status", "state": state, "problem": problem, "since": "1000000"})


class WatchlistStream:
    def __init__(self, market: FakeMarket, workspace: str):
        self.market, self.workspace = market, workspace
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self):
        if not self.closed:
            self.closed = True
            subs = self.market._wl_subs.get(self.workspace)
            if subs:
                subs.discard(self)
            self.queue.put_nowait(None)


class ModulesStream:
    def __init__(self, market: FakeMarket):
        self.market = market
        self.name = "platform.modules.changes"
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self):
        if not self.closed:
            self.closed = True
            self.market._module_subs.discard(self)
            self.queue.put_nowait(None)


class FakeMarket:
    """The ``ctx`` Chart's marketdata.py calls Market through; ``sessions`` lists every subscription made."""

    def __init__(self, instruments=(BTC, ETH), increment: str | None = "0.1"):
        self.known = {item["instrumentId"]: item for item in instruments}
        self.increment = increment
        self.terms_gate: asyncio.Event | None = None  # set to hold terms back (a source request)
        self.sessions: list[Session] = []
        self.older: list[dict] = []
        self.histories: dict[str, list[dict]] = {}  # per instrument, where a test gives one (screens)
        self.read_gate: asyncio.Event | None = None  # set to hold older-history reads back
        # [start, end) spans (ms) the source cannot give until a time (ms): withheld, reported as unavailable gaps
        self.unavailable: list[tuple[int, int, int]] = []
        self.reads: list[dict] = []
        self.redirects: dict[str, str] = {}
        self.settings = {"alertPopup": True, "alertSound": True, "alertMobile": True, "alertSoundId": "default",
                         "alertSoundDuration": 0, "alertSoundVolume": 80}  # Chart's, as the platform answers them
        self.notification_channels: list[dict] = []
        self.watchlists: dict[str, dict[str, dict]] = {}
        self._wl_subs: dict[str, set[WatchlistStream]] = {}
        self.derived_catalog_items: list[dict] = []
        self.derived_histories: dict[tuple[str, str], list[dict]] = {}
        self.sources: list[dict] = []
        self.module_definitions: list[dict] = []
        self._module_subs: set[ModulesStream] = set()
        self._module_version = 0

    def emit_modules_changed(self) -> None:
        self._module_version += 1
        for sub in list(self._module_subs):
            sub.queue.put_nowait({"version": self._module_version})

    def add_watchlist(self, workspace: str, name: str, sections: list[dict], *, wl_id: str | None = None) -> dict:
        import uuid
        record = {
            "id": wl_id or ("wl-" + uuid.uuid4().hex[:12]),
            "name": name,
            "revision": 1,
            "sections": sections,
        }
        self.watchlists.setdefault(workspace, {})[record["id"]] = record
        for sub in list(self._wl_subs.get(workspace, ())):
            sub.queue.put_nowait({"type": "watchlist", "value": record})
        return record

    def update_watchlist(self, workspace: str, wl_id: str, sections: list[dict], name: str | None = None) -> dict:
        cur = self.watchlists[workspace][wl_id]
        record = {**cur, "revision": cur["revision"] + 1, "name": cur["name"] if name is None else name, "sections": sections}
        self.watchlists[workspace][wl_id] = record
        for sub in list(self._wl_subs.get(workspace, ())):
            sub.queue.put_nowait({"type": "watchlist", "value": record})
        return record

    def delete_watchlist(self, workspace: str, wl_id: str) -> None:
        self.watchlists.get(workspace, {}).pop(wl_id, None)
        for sub in list(self._wl_subs.get(workspace, ())):
            sub.queue.put_nowait({"type": "watchlist_removed", "id": wl_id})

    async def subscribe(self, name, params=None, *, workspace=None, cursor=None):
        if name == "platform.modules.changes":
            sub = ModulesStream(self)
            self._module_subs.add(sub)
            return sub
        if name == "market.watchlists":
            ws = workspace or "w1"
            sub = WatchlistStream(self, ws)
            self._wl_subs.setdefault(ws, set()).add(sub)
            sub.queue.put_nowait({"type": "snapshot", "watchlists": list(self.watchlists.get(ws, {}).values())})
            return sub
        assert name == "market.session"
        session = Session(self, params)
        self.sessions.append(session)
        return session

    async def call(self, name, value, *, workspace=None):
        if name == "market.read_watchlist":
            return await self.read_watchlist(value, workspace=workspace or "w1")
        if name == "market.write_watchlist":
            return {"watchlist": None, "migrated": 0, "skipped": 0}
        if name == "market.write_screen":
            return {"screen": None, "migrated": 0, "skipped": 0}
        if name == "market.read_derived_catalog":
            return await self.read_derived_catalog(value)
        if name == "market.read_source":
            return {"sources": list(self.sources), "nextCursor": None}
        if name == "platform.modules.definitions":
            return list(self.module_definitions)
        if name == "platform.notifications.channels":
            return list(self.notification_channels)
        handler = {"market.instruments.get": self.get, "market.instruments.terms": self.terms,
                   "market.read_series": self.read,
                   "market.calendar.sessions": self.calendar_sessions, "market.calendar.bar_times": self.bar_times,
                   "market.read_quotes": self.quotes, "platform.settings.read": self.read_settings}[name]
        return await handler(value)

    async def read_derived_catalog(self, value):
        inst_id = value.get("instrumentId")
        symbol = value.get("symbol")
        inst = None
        if inst_id:
            inst = self.known.get(inst_id)
        elif symbol:
            inst = self.known.get(symbol) or next(
                (r for r in self.known.values() if f"{r['venueId']}:{r['symbol']}" == symbol), None
            )
        provider_filter = value.get("provider")
        binding_filter = value.get("binding")
        query = (value.get("query") or "").strip().lower()
        items = []
        for item in self.derived_catalog_items:
            if provider_filter and item.get("provider") != provider_filter:
                continue
            if binding_filter and item.get("binding") != binding_filter:
                continue
            if query:
                hay = " ".join(str(item.get(k) or "") for k in ("label", "key", "provider", "sourceName", "description")).lower()
                if query not in hay:
                    continue
            if inst is not None:
                binding = item.get("binding") or "instrument"
                if binding == "global":
                    pass
                elif binding == "asset":
                    asset_classes = item.get("assetClasses")
                    assets = item.get("assets")
                    base = inst.get("base") or inst.get("symbol")
                    if asset_classes and inst.get("assetClass") not in asset_classes:
                        continue
                    if assets and base not in assets:
                        continue
                else:
                    covered = item.get("_instruments")
                    if covered is not None and inst["instrumentId"] not in covered:
                        continue
                    if item.get("instrumentId") and item["instrumentId"] != inst["instrumentId"]:
                        continue
            items.append({k: v for k, v in item.items() if not k.startswith("_")})
        return {"instrumentId": inst["instrumentId"] if inst else inst_id, "items": items, "total": len(items), "nextCursor": None}

    async def read_watchlist(self, value, *, workspace="w1"):
        lists = self.watchlists.get(workspace, {})
        if value.get("view", "list") == "list":
            return {
                "view": "list",
                "watchlists": [
                    {
                        "id": w["id"],
                        "name": w["name"],
                        "revision": w["revision"],
                        "sections": [{"id": s["id"], "name": s["name"], "members": len(s["members"])} for s in w["sections"]],
                        "memberCount": sum(len(s["members"]) for s in w["sections"]),
                    }
                    for w in lists.values()
                ],
                "nextCursor": None,
            }
        wl_id = value["watchlistId"]
        if wl_id not in lists:
            raise ContractError("not_found", f"No watchlist {wl_id}")
        w = lists[wl_id]
        members = [
            {
                "symbol": f"{m['instrument']['venueId']}:{m['instrument']['symbol']}",
                "instrumentId": m["instrument"]["instrumentId"],
                "section": s["name"],
                "sectionId": s["id"],
                "name": m["instrument"].get("name"),
                "instrument": m["instrument"],
                "quote": None,
            }
            for s in w["sections"]
            for m in s["members"]
        ]
        return {
            "view": "one",
            "watchlist": {
                "id": w["id"],
                "name": w["name"],
                "revision": w["revision"],
                "sections": [{"id": s["id"], "name": s["name"], "members": len(s["members"])} for s in w["sections"]],
                "memberCount": len(members),
            },
            "members": members,
            "nextCursor": None,
        }

    async def read_settings(self, value):
        return {"module": "chart", "workspaceId": value["workspaceId"],
                "values": {key: {"value": self.settings[key], "source": "default", "globalOnly": False}
                           for key in value["keys"]}}

    async def quotes(self, value):
        return {"items": []}

    async def get(self, value):
        items = []
        for symbol in value["symbols"]:
            target = self.redirects.get(symbol, symbol)
            item = self.known.get(target) or next((r for r in self.known.values() if f"{r['venueId']}:{r['symbol']}" == symbol), None)
            items.append({"symbol": symbol, "instrument": item, "previousId": symbol if target != symbol else None,
                          "status": "redirect" if target != symbol else "found" if item else "not_found"})
        return {"items": items, "nextCursor": None}

    async def terms(self, value):
        if self.terms_gate is not None:
            await self.terms_gate.wait()
        return {"items": [{"instrumentId": item, "priceIncrement": self.increment}
                          for item in value["symbols"]]}

    async def resolve(self, value):
        """The exact texts Chart types (the default chart, the default watchlist); Market's own
        resolve is in test_default_chart."""
        known = {f"okx:{item['symbol']}": item for item in self.known.values() if item["venueId"] == "okx"}
        if value["text"] not in known:
            raise ContractError("not_found", f"No instrument {value['text']}")
        return {"instrument": known[value["text"]], "matched": "contract"}

    async def read(self, value):
        if self.read_gate is not None:
            await self.read_gate.wait()
        self.reads.append(value)
        series = value.get("series") or {}
        if series.get("capability") == "derived_value":
            provider = series.get("provider") or ""
            key = series.get("key") or ""
            history = self.derived_histories.get((provider, key), [])
            if value.get("before"):
                cutoff = int(value["before"]) // 1_000_000
                rows = [row for row in history if row["time"] < cutoff][-value["limit"]:]
            else:
                start, end = int(value["start"]) // 1_000_000, (int(value["end"]) + 1) // 1_000_000
                rows = [row for row in history if start <= row["time"] < end][:value["limit"]]
            cols = points_columns({
                "time": [row["time"] for row in rows],
                "value": [row["value"] for row in rows],
            })
            has_more = bool(rows) and bool(history) and rows[0]["time"] > history[0]["time"]
            return {"columns": cols, "hasMoreBefore": has_more, "gaps": [], "fill": {"state": "done", "problem": None}}
        history = self.histories.get(value["instrumentId"], self.older)
        now = int(asyncio.get_running_loop().time() * 1000)
        withheld = [(start, end, retry) for start, end, retry in self.unavailable if now < retry]
        rows = [row for row in history if not any(start <= row["time"] < end for start, end, _retry in withheld)]
        if value.get("before"):
            rows = [row for row in rows if row["time"] < int(value["before"]) // 1_000_000][-value["limit"]:]
        else:
            start, end = int(value["start"]) // 1_000_000, (int(value["end"]) + 1) // 1_000_000
            rows = [row for row in rows if start <= row["time"] < end][:value["limit"]]
        low = rows[0]["time"] if rows else 0
        gaps = [{"start": ns(start), "end": ns(end), "reason": "unavailable", "retryAt": ns(self.retry_wall(retry)),
                 "problem": None} for start, end, retry in withheld if end > low]
        return {"columns": market_columns(rows), "hasMoreBefore": bool(rows) and rows[0]["time"] > history[0]["time"],
                "gaps": gaps, "fill": {"state": "partial" if gaps else "done", "problem": None}}

    @staticmethod
    def retry_wall(loop_ms: int) -> int:
        """A retry time on the loop's clock as wall-clock ms (what Market sends)."""
        import time
        return int(time.time() * 1000) + loop_ms - int(asyncio.get_running_loop().time() * 1000)

    async def bar_times(self, value):
        """A 24/7 calendar of minute, hour, or daily bars, opening from the start asked for."""
        tf = value["timeframe"]
        if tf.endswith("m"):
            step = int(tf[:-1]) * 60_000
        elif tf.endswith("h"):
            step = int(tf[:-1]) * 3_600_000
        elif tf.endswith("d"):
            step = int(tf[:-1]) * 86_400_000
        else:
            raise AssertionError(f"Unsupported fake bar_times timeframe: {tf}")
        start, end = int(value["start"]) // 1_000_000, (int(value["end"]) + 1) // 1_000_000
        opens = list(range(start, end, step))  # the stand-in bars sit off the minute grid
        return {"timezone": "UTC", "evidence": "verified", "coveredFrom": None, "coveredUntil": None,
                "open": [ns(time) for time in opens], "close": [ns(time + step) for time in opens], "next": None,
                "reason": None}

    async def calendar_sessions(self, value):
        return {"timezone": "UTC"}

    async def derived_session(self, provider: str, key: str, *, instrument_id: str | None = None) -> Session:
        """The open derived_value subscription for ``provider:key``, once Chart has made it."""
        for _ in range(500):
            open_ = [
                item for item in self.sessions
                if not item.closed
                and item.params["series"].get("capability") == "derived_value"
                and item.params["series"].get("provider") == provider
                and item.params["series"].get("key") == key
                and (instrument_id is None or item.params["instrument"]["instrumentId"] == instrument_id)
            ]
            if open_:
                return open_[-1]
            await asyncio.sleep(0.01)
        raise AssertionError(f"Chart never subscribed to derived_value {provider}:{key}")

    async def session(self, wanted: str) -> Session:
        """The open OHLCV subscription of an instrument, once Chart has made it."""
        for _ in range(500):
            open_ = [item for item in self.sessions if item.params["instrument"]["instrumentId"] == wanted
                     and item.params["series"].get("capability", "ohlcv") == "ohlcv"
                     and not item.closed]
            if open_:
                return open_[-1]
            await asyncio.sleep(0.01)
        raise AssertionError(f"Chart never subscribed to {wanted}")


def series_of(instrument: dict, timeframe: str = "1m") -> dict:
    return ohlcv_series(MarketInstrument.from_wire(instrument), timeframe).to_dict()
