"""Only today's verified catalog and memberships. Never persist credentials or quotes."""

import json
import logging
import sqlite3
from contextlib import closing

from .fuyao import Context, stamp

LOG = logging.getLogger(__name__)


def store(path, rows):
    if path is None or not rows:
        return
    try:
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS boards (key TEXT PRIMARY KEY, received INTEGER, data TEXT)"
            )
            db.executemany(
                "INSERT OR REPLACE INTO boards VALUES(?,?,?)",
                [
                    (k, t, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                    for k, t, data in rows
                ],
            )
    except (OSError, sqlite3.Error):
        LOG.warning("Fuyao cache unavailable for writing")


def restore(path, now):
    ctx = Context()
    if path is None or not path.exists():
        return ctx
    try:
        with closing(sqlite3.connect(path, timeout=2)) as db:
            for k, t, value in db.execute("SELECT key,received,data FROM boards"):
                try:
                    if t > now or stamp(t).date() != stamp(now).date():
                        continue
                    if k not in ("industry", "cn_concept") and not (
                        len(k) == 7 and k.startswith("m") and k[1:].isdigit()
                    ):
                        continue
                    data = json.loads(value)
                    if data["item"]:
                        ctx.add(k, data, t)
                except (ValueError, KeyError, TypeError, OverflowError, OSError):
                    LOG.warning("Skipping invalid cached board")
    except (OSError, sqlite3.Error):
        LOG.warning("Fuyao cache unavailable for reading")
    return ctx
