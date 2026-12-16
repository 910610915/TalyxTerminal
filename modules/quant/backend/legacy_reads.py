"""Read verified pre-0.3.5 results by explicit ID. Never execute archived code."""
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from .data_formats import ARCHIVE_DIR_NAME, _sha256


def _day(timestamp):
    return datetime.fromtimestamp(timestamp / 1000, UTC).date().isoformat()


def lookup(user_dir, args):
    identity = args["runId"]
    if not user_dir or not re.fullmatch(r"run-[a-f0-9]{32}", identity):
        return None
    root = Path(user_dir).resolve() / ARCHIVE_DIR_NAME
    manifest = root / "manifest.json"
    if not manifest.is_file() or manifest.resolve() != manifest:
        return None
    hashes = json.loads(manifest.read_bytes())["copies"]

    def checked(key):
        path = root / key
        if key not in hashes or path.resolve() != path or not path.is_file() or _sha256(path) != hashes[key]:
            raise ValueError("Missing or damaged archive file")
        return path

    db = checked("work-records.sqlite3")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        result = conn.execute("SELECT content FROM records WHERE kind='qrun' AND id=?", (identity,)).fetchone()
    if not result:
        return None
    run = json.loads(result[0])
    if run["id"] != identity or run.get("deleted") or run["objectKind"] not in {"factor", "strategy"}:
        return None
    if any(args.get(k) is not None for k in ("cell", "compareTo", "instrumentId", "around", "filter", "start", "end")):
        return None
    data = run.get("data") or {}
    factor = run["objectKind"] == "factor"
    table = args.get("table")
    if table is None and args.get("part", "summary") == "summary":
        tested = data.get("tested")
        if not tested and data.get("dataTo") and data.get("dataFrom"):
            tested = {"start": _day(data["dataFrom"]), "end": _day(data["dataTo"])}
        return dict(runId=identity, workspaceId=run["workspaceId"], editableObjectId=None,
                    objectId=run["objectId"], number=run["number"], state=run["state"],
                    objectKind="signal" if factor else "strategy", name=run["name"],
                    runKind=run["runKind"], metrics=run.get("metrics") or {}, tested=tested,
                    untilLatest=False, reportBuilt=False, note="v0.3.4 or earlier · read-only archive")
    if run["state"] != "completed" or args.get("format") == "file":
        return None
    prefix = f"originals/qruns/{identity}/output/"
    if not factor and table == "trades" and not args.get("date"):
        import pyarrow.parquet as pq

        rows = pq.read_table(checked(prefix + "strategy/trades.parquet"),
                             columns=["instrument", "entry", "exit", "pnl"]).to_pylist()
        for row in rows:
            row["symbol"] = row.pop("instrument")
            if row["exit"] is not None and not math.isfinite(row["exit"]):
                row["exit"] = None
        return rows
    if factor and table == "crossSection" and args.get("date"):
        import numpy as np

        meta = json.loads(checked(prefix + "cross/meta.json").read_bytes())
        cutoff = date.fromisoformat(args["date"][:10]).isoformat()
        idx = max((i for i, stamp in enumerate(meta["labels"]) if _day(stamp) == cutoff), default=-1)
        if idx < 0:
            return []
        values = np.load(checked(prefix + "cross/after.npy"), mmap_mode="r", allow_pickle=False)[idx]
        if len(values) != len(meta["columns"]):
            raise ValueError("Inconsistent cross-section")
        day = _day(meta["labels"][idx])
        order = np.argsort(-values, kind="stable")
        return [dict(date=day, symbol=meta["columns"][i], rank=rank, value=float(values[i]))
                for rank, i in enumerate((i for i in order if np.isfinite(values[i])), 1)]
    return None
