"""Research lists: named sets of exact Market instruments shared across all workspaces."""
from __future__ import annotations

import time
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import market_inputs as market

LIST = "qlist"


def clean_name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
        raise ContractError("invalid_input", t("Choose a list name of 1 to 120 characters."))
    return value.strip()


class ResearchLists:
    def __init__(self, ctx, records):
        self.ctx, self.records = ctx, records
        self.used_by = None  # callback: list_id -> list[str] of object names referencing it

    def read(self, identity):
        record = self.records.find(LIST, identity)
        if record is None or record.get("deleted"):
            raise ContractError("not_found", t("This research list does not exist."))
        return record

    def summary(self, record):
        return {
            "id": record["id"],
            "name": record["name"],
            "count": len(record["members"]),
            "createdAt": record["createdAt"],
            "updatedAt": record["updatedAt"],
        }

    def detail(self, record):
        return {
            **self.summary(record),
            "members": [
                {
                    "instrument": member,
                    "displaySymbol": member["displaySymbol"],
                    "venue": member.get("venueId", ""),
                }
                for member in record["members"]
            ],
        }

    def list(self):
        return {
            "items": [
                self.summary(item)
                for item in sorted(self.records.list(LIST), key=lambda item: item["name"].casefold())
                if not item.get("deleted")
            ]
        }

    def members(self, identity):
        """The list's instruments in data-settings shape."""
        return [{"instrument": member} for member in self.read(identity)["members"]]

    async def exact(self, symbols):
        """Resolve each member from exact Market instrument dict, ``{"symbol": ...}``, or plain symbol string."""
        members, seen = [], set()
        for item in symbols:
            if isinstance(item, str):
                instrument = await market.resolve(self.ctx, item)
            elif isinstance(item, dict) and set(item) == {"instrument"}:
                instrument = item["instrument"]
            elif isinstance(item, dict) and set(item) == {"symbol"}:
                instrument = await market.resolve(self.ctx, item["symbol"])
            elif isinstance(item, dict) and item.get("instrumentId"):
                instrument = item
            else:
                instrument = None
            if not isinstance(instrument, dict) or not instrument.get("instrumentId"):
                raise ContractError(
                    "invalid_input",
                    t('Each member is {"instrument": <the Market instrument>} copied from a Market search, or {"symbol": "US:AAPL"}.'),
                )
            instrument = await market.current(self.ctx, instrument)
            if instrument["instrumentId"] not in seen:
                seen.add(instrument["instrumentId"])
                members.append(instrument)
        return members

    async def _watchlist_members(self, watchlist_id: str) -> tuple[str | None, list[dict]]:
        found: list[dict] = []
        seen: set[str] = set()
        wl_name: str | None = None
        cursor: str | None = None
        while True:
            req = {
                "view": "one",
                "watchlistId": watchlist_id,
                "includeQuotes": False,
                **({"cursor": cursor} if cursor else {}),
            }
            wl = await self.ctx.call("market.read_watchlist", req)
            if wl_name is None:
                wl_meta = wl.get("watchlist")
                wl_name = wl_meta.get("name") if isinstance(wl_meta, dict) else wl.get("name")
            for entry in wl.get("members") or []:
                inst = entry.get("instrument") if isinstance(entry, dict) else None
                if isinstance(inst, dict) and inst.get("instrumentId") and inst["instrumentId"] not in seen:
                    seen.add(inst["instrumentId"])
                    found.append(inst)
            cursor = wl.get("nextCursor")
            if not cursor:
                break
        return wl_name, found

    def publish(self, record):
        self.ctx.publish("research_lists_changed", {"listId": record["id"]})

    async def create(self, args):
        now = int(time.time() * 1000)
        wl_name: str | None = None
        if args.get("fromWatchlist"):
            wl_name, members = await self._watchlist_members(args["fromWatchlist"])
        else:
            raw = args["symbols"] if "symbols" in args and args["symbols"] is not None else args.get("members", [])
            members = await self.exact(raw)
        name = clean_name(args.get("name") or wl_name or "")
        record = self.records.put(
            LIST,
            {"id": str(uuid4()), "name": name, "members": members, "createdAt": now},
        )
        self.publish(record)
        return self.detail(record)

    async def update(self, identity, args):
        record = self.read(identity)
        updates: dict = {}
        if args.get("name") is not None:
            updates["name"] = clean_name(args["name"])
        if args.get("fromWatchlist"):
            _, updates["members"] = await self._watchlist_members(args["fromWatchlist"])
        elif args.get("symbols") is not None:
            updates["members"] = await self.exact(args["symbols"])
        elif "members" in args and args["members"] is not None:
            updates["members"] = await self.exact(args["members"])
        else:
            current_members = list(record["members"])
            changed = False
            if args.get("add"):
                added = await self.exact(args["add"])
                seen = {m["instrumentId"] for m in current_members}
                for inst in added:
                    if inst["instrumentId"] not in seen:
                        seen.add(inst["instrumentId"])
                        current_members.append(inst)
                        changed = True
            if args.get("remove"):
                drop_tokens = set(args["remove"])
                resolved_drop = {m["instrumentId"] for m in await self.exact([s for s in args["remove"] if ":" in str(s) or not str(s).startswith("vi2_")])} if any(":" in str(s) for s in args["remove"]) else set()
                drop_ids = drop_tokens | resolved_drop
                kept = [
                    m
                    for m in current_members
                    if m["instrumentId"] not in drop_ids and m.get("displaySymbol") not in drop_tokens
                ]
                if len(kept) != len(current_members):
                    current_members = kept
                    changed = True
            if changed:
                updates["members"] = current_members

        record = self.records.put(LIST, {**record, **updates})
        self.publish(record)
        return self.detail(record)

    def deletable(self, identity):
        """Return the list if no object's data settings reference it; else raise conflict."""
        record = self.read(identity)
        users = self.used_by(identity) if self.used_by is not None else []
        if users:
            raise ContractError(
                "conflict",
                t(
                    "{name} is selected in the data settings of {users}; choose other data there first.",
                    name=record["name"],
                    users=", ".join(users),
                ),
                {"objects": users},
            )
        return record

    def delete(self, identity):
        record = self.deletable(identity)
        self.records.put(LIST, {**record, "deleted": True})
        self.publish(record)
        return {"listId": identity, "deleted": True}
