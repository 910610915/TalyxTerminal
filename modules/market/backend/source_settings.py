"""Persist source preferences together with the fields changed by each recorded call."""
import json
import sqlite3
from contextlib import closing

from talyx_sdk.i18n import t

from .common import MarketError

FILE = "source-settings.sqlite3"
VALID_ROLES = frozenset({"preferred", "supplement", "disabled"})


class SourceSettings:
    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / FILE
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, settings TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS changes (
                call_id TEXT PRIMARY KEY, workspace TEXT, run_id TEXT, source TEXT NOT NULL,
                section TEXT NOT NULL, original TEXT NOT NULL, changed TEXT NOT NULL)""")
            self.saved = {key: json.loads(raw) for key, raw in db.execute("SELECT id, settings FROM sources")}

    def write(self, source, section, fields, values, call=None):
        record = dict(self.saved.get(source, {}))
        previous = record.get(section, {}) if section in ("settings", "network") else record
        old = {key: previous[key] for key in fields if key in previous}
        if old == values:
            return
        updated = {**{k: v for k, v in previous.items() if k not in fields}, **values}
        result = {**record, section: updated} if section in ("settings", "network") else updated
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO sources VALUES (?,?)", (source, json.dumps(result)))
            if call is not None and call.caller.origin != "user":
                db.execute("INSERT INTO changes VALUES (?,?,?,?,?,?,?)", (
                    call.call_id, call.workspace_id, call.caller.run["id"] if call.caller.run else None, source,
                    section, json.dumps(old), json.dumps(values)))
        self.saved[source] = result

    def list(self, call_ids, run_id):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT call_id,source FROM changes WHERE call_id IN
                (SELECT value FROM json_each(?)) AND (? IS NULL OR run_id=?)""", (json.dumps(call_ids), run_id, run_id))
            return [{"callId": identity, "objectId": source, "label": t("{source} source settings", source=source), "kind": "updated",
                     "openTarget": {"module":"market","panelType":"main","objectId":"source:"+source}}
                    for identity, source in rows]

    def change(self, call_id, direction):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT source,section,original,changed FROM changes WHERE call_id=?", (call_id,)).fetchone()
        if not row:
            raise MarketError("not_found", t("No source settings were changed by this call."))
        before, after = json.loads(row[2]), json.loads(row[3])
        return row[0], row[1], before.keys() | after.keys(), before if direction == "undo" else after

    def forget(self, workspace):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM changes WHERE workspace=?", (workspace,))



def rename_choice(root, source, name, old, new):
    """Data format step: a choice value the source no longer offers becomes its successor, in the saved settings and
    in the recorded changes an undo or redo would put back. Runs again without harm; no settings file, nothing to do."""
    path = root / FILE
    if not path.exists():
        return

    def rename(fields: dict) -> None:
        if fields.get(name) == old:
            fields[name] = new

    with closing(sqlite3.connect(path)) as db, db:
        for key, raw in db.execute("SELECT id, settings FROM sources WHERE id=?", (source,)).fetchall():
            record = json.loads(raw)
            rename(record.get("settings", {}))
            db.execute("UPDATE sources SET settings=? WHERE id=?", (json.dumps(record), key))
        rows = db.execute("SELECT call_id, original, changed FROM changes WHERE source=? AND section='settings'",
                          (source,)).fetchall()
        for call_id, *raw in rows:
            original, changed = (json.loads(text) for text in raw)
            rename(original)
            rename(changed)
            db.execute("UPDATE changes SET original=?, changed=? WHERE call_id=?",
                       (json.dumps(original), json.dumps(changed), call_id))


def migrate_enabled_to_role(
    root,
    *,
    usage_billed_ids: frozenset[str] = frozenset({"databento"}),
) -> int:
    """Data format 7 -> 8 step: migrate legacy boolean ``enabled`` preferences to single-source ``role``.

    Idempotent: preserves ``enabled`` alongside ``role`` for bidirectional backup compatibility.
    Returns the number of source records updated.
    """
    path = root / FILE
    if not path.is_file():
        return 0
    updated = 0
    with closing(sqlite3.connect(path)) as db, db:
        rows = db.execute("SELECT id, settings FROM sources").fetchall()
        for source_id, raw in rows:
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            changed = False
            role = record.get("role")
            if role in VALID_ROLES:
                expected_enabled = role != "disabled"
                if record.get("enabled") is not expected_enabled:
                    record["enabled"] = expected_enabled
                    changed = True
            elif "enabled" in record:
                if record["enabled"] is False:
                    record["role"] = "disabled"
                elif source_id in usage_billed_ids:
                    record["role"] = "supplement"
                else:
                    record["role"] = "preferred"
                changed = True
            if changed:
                db.execute("UPDATE sources SET settings=? WHERE id=?", (json.dumps(record), source_id))
                updated += 1
    return updated
