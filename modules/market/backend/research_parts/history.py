"""Pure history transforms for index membership, weights, and classification snapshots."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from ..common import ns_of_date

_INDEXES: dict[int, tuple[dict, dict]] = {}


def weighted_members(members, weights, as_of):
    """Split each membership at observed weight changes; keep members even when no weight is available."""
    by_code = {}
    for row in weights:
        if as_of is None or int(row["knownAt"]) <= as_of:
            by_code.setdefault(row["code"], []).append(row)
    for member in members:
        cursor = int(member["from"])
        end = int(member["until"]) if member["until"] is not None else None
        for weight in by_code.get(member["code"], ()):
            start = max(cursor, int(weight["from"]))
            stop = int(weight["until"])
            if end is not None:
                stop = min(end, stop)
            if start >= stop:
                continue
            if cursor < start:
                yield {**member, "from": str(cursor), "until": str(start)}
            yield {
                **member,
                "from": str(start),
                "until": str(stop),
                "weight": weight["weight"],
                "knownAt": str(max(int(member["knownAt"]), int(weight["knownAt"]))),
            }
            cursor = stop
        if end is None or cursor < end:
            yield {**member, "from": str(cursor)}


def member_periods(rows):
    """Coalesce adjacent snapshots so an unchanged member has one holding period."""
    periods = []
    for row in sorted(rows, key=lambda r: (r["code"], int(r["from"]))):
        if (
            periods
            and periods[-1]["code"] == row["code"]
            and (periods[-1]["until"] is None or int(periods[-1]["until"]) >= int(row["from"]))
            and periods[-1].get("weight") == row.get("weight")
        ):
            ends = periods[-1]["until"], row["until"]
            periods[-1] = {**periods[-1], "until": None if None in ends else max(ends, key=int)}
        else:
            periods.append(row)
    return periods


def snapshot_days(start: int, end: int) -> list[int]:
    """UTC midnights: the day of ``start`` and every quarter end (Mar 31, Jun 30, Sep 30, Dec 31) after it, up to ``end``."""
    first = datetime.fromtimestamp(start // 10**9, UTC).date()
    last = datetime.fromtimestamp(max(start, end) // 10**9, UTC).date()
    days = [first]
    year, quarter = first.year, (first.month - 1) // 3 + 1
    while True:
        following = date(year + (quarter == 4), quarter % 4 * 3 + 1, 1)
        close = following - timedelta(days=1)
        if close > last:
            break
        if close > first:
            days.append(close)
        year, quarter = following.year, (following.month - 1) // 3 + 1
    return [ns_of_date(day) for day in days]


def code_at(codes: list[dict], moment: int) -> str | None:
    """The code an instrument held at ``moment`` (its ``codes`` periods), or None."""
    for item in codes:
        if (item["from"] is None or int(item["from"]) <= moment) and (
            item["until"] is None or moment < int(item["until"])
        ):
            return item["code"]
    return None


def _snapshot_index(doc: dict) -> dict[str, dict]:
    index = _INDEXES.get(id(doc))
    if index is None or index[0] is not doc:
        index = (doc, {row["stock"]: row for row in doc["rows"]})
        _INDEXES[id(doc)] = index
        while len(_INDEXES) > 400:
            _INDEXES.pop(next(iter(_INDEXES)))
    return index[1]


def _snapshot_known(doc: dict) -> str | None:
    return min((row["knownAt"] for row in doc["rows"]), key=int, default=None)


def classification_history(snapshots: list[tuple[str | None, dict | None]]) -> list[dict]:
    out: list[dict] = []
    current = None
    for known, row in snapshots:
        if row is None:
            if current is not None and known is not None:
                current["until"] = known
            current = None
            continue
        value = {key: row[key] for key in ("scheme", "level", "code", "name")}
        if current is not None and all(current[key] == value[key] for key in value):
            continue
        if current is not None:
            current["until"] = row["knownAt"]
        current = {**value, "from": row["knownAt"], "until": None, "knownAt": row["knownAt"]}
        out.append(current)
    return out


def merged_classification(old: list[dict], new: list[dict]) -> list[dict]:
    out = [dict(row) for row in old]
    for row in new:
        open_rows = [
            item
            for item in out
            if (item["scheme"], item["level"]) == (row["scheme"], row["level"]) and item["until"] is None
        ]
        latest = max(open_rows, key=lambda item: int(item["knownAt"]), default=None)
        if latest is not None and (latest["code"], latest["name"]) == (row["code"], row["name"]):
            continue
        begins = row["from"] if row["from"] is not None else (row["knownAt"] if latest is not None else None)
        if latest is not None:
            latest["until"] = begins
        out.append({**row, "from": begins})
    return out


def _day(moment: int) -> str:
    return datetime.fromtimestamp(moment // 10**9, UTC).strftime("%Y-%m-%d")


def _text(value: float) -> str:
    text = format(Decimal(str(round(value, 12))), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))
