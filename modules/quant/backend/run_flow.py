"""Shared run lifecycle states, numbering, and startup interruption recovery."""
from __future__ import annotations

import time

RUN = "qrun"

PREPARING, QUEUED, RUNNING = "preparing", "queued", "running"
CANCEL_REQUESTED = "cancel_requested"
COMPLETED, FAILED, CANCELLED, INTERRUPTED = "completed", "failed", "cancelled", "interrupted"
ACTIVE = frozenset({PREPARING, QUEUED, RUNNING, CANCEL_REQUESTED})
TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED, INTERRUPTED})
LABELS = {
    PREPARING: "Preparing",
    QUEUED: "In the queue",
    RUNNING: "Running",
    CANCEL_REQUESTED: "Stopping",
    COMPLETED: "Completed",
    FAILED: "Failed",
    CANCELLED: "Stopped",
    INTERRUPTED: "Interrupted",
}
INTERRUPTED_MESSAGE = "The application stopped while this ran."


def next_number(records, object_id: str, workspace_id: str) -> int:
    """Next sequential run number for an object."""
    row = records.db.execute(
        "SELECT MAX(json_extract(content,'$.number')) FROM records WHERE kind=? "
        "AND json_extract(content,'$.objectId')=? AND json_extract(content,'$.workspaceId')=? "
        "AND COALESCE(json_extract(content,'$.runKind'),'') != 'publish'",
        (RUN, object_id, workspace_id),
    ).fetchone()
    return int(row[0] or 0) + 1


def _label(value):
    if isinstance(value, dict) and isinstance(value.get("instrument"), dict):
        return (
            value["instrument"].get("displaySymbol")
            or value["instrument"].get("symbol")
            or value["instrument"].get("instrumentId")
        )
    if isinstance(value, dict) and "displaySymbol" in value:
        return value["displaySymbol"]
    if isinstance(value, list):
        return [_label(item) for item in value]
    return value


def _flat(value, prefix: str) -> dict:
    if isinstance(value, dict) and not isinstance(value.get("instrument"), dict):
        out = {}
        for name, part in value.items():
            out.update(_flat(part, f"{prefix}.{name}" if prefix else str(name)))
        return out
    return {prefix: _label(value)}


def changes(before, after) -> list[dict]:
    if before is None:
        return []
    old, new = _flat(before, ""), _flat(after, "")
    return [
        {"what": key, "from": old.get(key), "to": new.get(key)}
        for key in sorted(old.keys() | new.keys())
        if old.get(key) != new.get(key)
    ]


def terminal_state(record: dict, state: str, message: str, **details) -> dict:
    updates = {"state": state, "stage": state, "endedAt": int(time.time() * 1000), "message": message, **details}
    if record.get("runKind") in {"sweep", "walk_forward"} and isinstance(record.get("sweep"), dict):
        sweep = record["sweep"]
        stopped = CANCELLED if state == CANCELLED else INTERRUPTED
        updates["sweep"] = {
            **sweep,
            "cases": [
                {**cell, "state": stopped, "message": message} if cell.get("state") in ACTIVE else cell
                for cell in sweep.get("cases", [])
            ],
        }
    return updates


def interrupted(records) -> int:
    """At module startup (`on_start`): mark every leftover non-terminal run as ``interrupted``."""
    marked = 0
    for record in records.list(RUN):
        if record.get("deleted"):
            continue
        if record.get("state") not in TERMINAL:
            records.put(RUN, {**record, **terminal_state(record, INTERRUPTED, INTERRUPTED_MESSAGE)})
            marked += 1
    return marked
