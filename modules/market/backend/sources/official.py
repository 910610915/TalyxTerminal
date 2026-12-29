"""Official sources exposed through ``market.data_source`` exactly like third-party ones.

Market calls its own sources directly (in process); this adapter publishes the
same objects on the extension point, converting columns to vocabulary text.
"""

from __future__ import annotations

import numpy as np
from talyx_sdk.i18n import t

from .. import bars
from ..common import MarketError, time_range
from . import crypto_live
from .base import Target


def _target_from_wire(target: dict) -> Target:
    return Target(
        target["instrument"],
        target.get("codes") or [],
        target.get("sourceKey"),
        target.get("key"),
        target.get("environment") or "production",
    )


def to_wire_event(event: dict) -> dict:
    """Market's internal live event → the extension point's SourceLiveItem."""
    kind = event["type"]
    if kind == "bar":
        row = event["row"]
        bar = {"time": str(row["time"]), "closeTime": str(row["close_time"])}
        for name in ("open", "high", "low", "close", "volume"):
            bar[name] = bars.decimal_text(np.asarray([row[name]], dtype=float))[0]
        return {"type": "bar", "bar": bar, "closed": event["closed"]}
    if kind == "ticker":
        return {"type": "quote", "quote": event["quote"]}
    if kind == "subscribed":
        return {"type": "status", "state": "subscribed", "problem": None}
    if kind == "gap":
        return {"type": "status", "state": "reconnecting", "problem": event.get("problem")}
    if kind == "observation":
        item = {"type": "observation", "row": event["row"]}
        if "closed" in event and event["closed"] is not None:
            item["closed"] = bool(event["closed"])
        return item
    if kind == "liquidation":
        item = {
            "type": "liquidation",
            "time": str(event["time"]),
            "price": crypto_live.text(event["price"]) or str(event["price"]),
            "size": crypto_live.text(event["size"]) or str(event["size"]),
            "notionalUsd": crypto_live.text(event["notionalUsd"]) or str(event["notionalUsd"]),
            "side": str(event["side"]),
        }
        if event.get("eventId") is not None:
            item["eventId"] = str(event["eventId"])
        return item
    return event


def from_wire_event(item: dict) -> dict | None:
    """The extension point's SourceLiveItem → Market's internal live event."""
    kind = item["type"]
    if kind == "bar":
        bar = item["bar"]
        row = {"time": int(bar["time"]), "close_time": int(bar.get("closeTime") or bar["time"])}
        for name in ("open", "high", "low", "close", "volume"):
            value = bar.get(name)
            row[name] = float("nan") if value in (None, "") else float(value)
        if not isinstance(item["closed"], bool):
            raise MarketError("invalid_output", t("A bar event requires a boolean closed flag"))
        return {"type": "bar", "row": row, "closed": item["closed"]}
    if kind == "trade":
        size = item.get("size") if item.get("size") is not None else item.get("amount")
        return {
            "type": "trades",
            "rows": [{
                "time": str(item["time"]),
                "price": item["price"],
                "amount": size,
                "side": item.get("side"),
                "id": item.get("id"),
            }],
        }
    if kind == "liquidation":
        return {
            "type": "liquidations",
            "rows": [{
                "time": str(item["time"]),
                "price": item["price"],
                "size": item["size"],
                "notionalUsd": item["notionalUsd"],
                "side": item["side"],
                "eventId": item.get("eventId"),
            }],
        }
    if kind == "book":
        return {
            "type": "observation",
            "row": {
                "time": str(item["time"]),
                "bids": item.get("bids") or [],
                "asks": item.get("asks") or [],
            },
        }
    if kind == "quote":
        return {"type": "ticker", "quote": item["quote"]}
    if kind == "status":
        if item["state"] == "subscribed":
            return {"type": "subscribed", "mode": "live"}
        if item["state"] in ("reconnecting", "degraded"):
            return {"type": "gap", "problem": item.get("problem")}
        return None
    if kind == "observation":
        out = {"type": "observation", "row": item["row"]}
        if "closed" in item and item["closed"] is not None:
            out["closed"] = bool(item["closed"])
        return out
    return {"type": kind, **{k: v for k, v in item.items() if k != "type"}}


def handlers(source) -> dict:
    async def describe(value, _ctx):
        return await source.describe(value["sourceId"])

    async def search(value, _ctx):
        return {"candidates": await source.search(value["sourceId"], value["query"], value.get("scope") or {},
                                                  value["limit"])}

    async def catalog(value, _ctx):
        candidates, cursor = await source.catalog(value["sourceId"], value.get("scope") or {},
                                                  value.get("environment") or "production", value.get("cursor"))
        return {"candidates": candidates, "nextCursor": cursor}

    async def history(value, _ctx):
        archive = value.get("archive")
        result = await source.history(
            value["sourceId"],
            _target_from_wire(value["target"]),
            value["kind"],
            value.get("timeframe"),
            value.get("priceBasis") or "last",
            int(value["start"]),
            int(value["end"]),
            (archive["unit"], int(archive["start"])) if archive is not None else None,
        )
        return {"columns": bars.to_wire(result.columns), "next": None if result.next is None else str(result.next),
                "emptyReason": "missing" if result.missing else result.empty_reason,
                "none": [time_range(a, b) for a, b in result.none]}

    async def bulk(value, _ctx):
        return await source.bulk_artifact(value)

    async def quotes(value, _ctx):
        targets = [_target_from_wire(item) for item in value["targets"]]
        result = await source.quotes(value["sourceId"], targets, value.get("basis") or "rolling_24h")
        return {
            "items": [
                {
                    "instrumentId": target.instrument["instrumentId"],
                    "quote": (result.get(target.instrument["instrumentId"]) or {}).get("quote"),
                    "problem": (result.get(target.instrument["instrumentId"]) or {}).get("problem"),
                }
                for target in targets
            ]
        }

    async def research(value, _ctx):
        from ..financials_norm import ResearchPayload

        returned = await source.research(value["sourceId"], _target_from_wire(value["target"]), value["kind"])
        rows = returned.rows if isinstance(returned, ResearchPayload) else returned
        return {"rows": rows}

    async def configure(value, _ctx):
        return await source.configure(value["sourceId"], value["values"])

    async def live(params, _subscription):
        events = source.live(
            params["sourceId"],
            _target_from_wire(params["target"]),
            params["kind"],
            params.get("timeframe"),
            params.get("priceBasis") or "last",
            params.get("depth"),
        )
        async for event in events:
            if event["type"] == "trades":
                for row in event.get("rows") or ():
                    size = row.get("amount") if row.get("amount") is not None else row.get("size")
                    yield {
                        "type": "trade",
                        "time": str(row["time"]),
                        "price": str(row["price"]),
                        "size": str(size),
                        "side": row.get("side"),
                        "id": row.get("id"),
                    }
            elif event["type"] == "liquidations":
                for row in event.get("rows") or ():
                    yield to_wire_event({"type": "liquidation", **row})
            elif (
                event["type"] == "observation"
                and params["kind"] == "order_book"
                and isinstance(event.get("row"), dict)
                and "bids" in event["row"]
                and "asks" in event["row"]
            ):
                row = event["row"]
                yield {
                    "type": "book",
                    "time": str(row["time"]),
                    "bids": row["bids"],
                    "asks": row["asks"],
                }
            else:
                yield to_wire_event(event)

    actions = {"describe": describe, "search": search, "catalog": catalog, "history": history, "bulk": bulk,
               "quotes": quotes, "research": research, "configure": configure}
    return {"actions": actions, "streams": {"live": live} if "live" in source.descriptor["supports"] else {}}
