"""The shared buffer and its saved text at either end of a public edit or save."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t


class DocumentChanges:
    def __init__(self, root, checkpoints):
        self.path = root / "document-changes.sqlite3"
        self.checkpoints = checkpoints
        root.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS changes (
                call_id TEXT PRIMARY KEY, workspace TEXT, run_id TEXT, document TEXT NOT NULL,
                uri TEXT NOT NULL, name TEXT NOT NULL, operation TEXT NOT NULL,
                original TEXT NOT NULL, changed TEXT NOT NULL)""")

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5.0)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=5000")
        return db

    def remember(self, call, before, after, operation):
        if call is None or call.caller.workspace_id is None or call.caller.origin == "user":
            return
        refs = []
        for label, record in (("before", before), ("after", after)):
            snapshot = {key: record[key] for key in ("source", "name", "version", "content", "baseContent")}
            snapshot.update(capturedDocumentId=record["documentId"], sourceVersion=record["baseVersion"])
            # A journal entry stays on disk. Only checkpoint documents handed to another caller have a wire budget.
            checkpoint = self.checkpoints.create(call.call_id + "/" + label, [], [snapshot], max_bytes=None)["checkpoint"]
            refs.append(json.dumps(checkpoint))
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO changes VALUES (?,?,?,?,?,?,?,?,?)",
                       (call.call_id, call.workspace_id, call.caller.run["id"] if call.caller.run else None,
                        after["documentId"], after["uri"], after["name"], operation, *refs))

    def list(self, call_ids, run_id):
        with closing(self._connect()) as db:
            rows = db.execute("""SELECT call_id,document,uri,name,operation FROM changes
                WHERE call_id IN (SELECT value FROM json_each(?)) AND (? IS NULL OR run_id=?)""",
                              (json.dumps(call_ids), run_id, run_id))
            return [{"callId": cid, "objectId": doc, "kind": "created" if op == "create" else "updated", "label": name,
                     "openTarget": {"module": "developer", "panelType": "main", "objectId": "file:" + uri}
                     if uri.startswith("file:") else None} for cid, doc, uri, name, op in rows]

    def read(self, call_id, direction):
        writes_source, original, changed = self.read_pair(call_id)
        return writes_source, original if direction == "undo" else changed

    def read_pair(self, call_id):
        with closing(self._connect()) as db:
            row = db.execute("SELECT operation,original,changed FROM changes WHERE call_id=?", (call_id,)).fetchone()
        if row is None:
            raise ContractError("not_found", t("No shared-document change was recorded for this call."))
        original = self.checkpoints.read(json.loads(row[1]))["documents"][0]
        changed = self.checkpoints.read(json.loads(row[2]))["documents"][0]
        return row[0] != "edit", original, changed

    def update_redo(self, call_id, snapshot):
        """Update the redo target checkpoint for ``call_id`` (e.g. preserving post-AI user edits before Undo)."""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT changed FROM changes WHERE call_id=?", (call_id,)).fetchone()
            if row is None:
                return
            old_ref = json.loads(row[0])
            suffix = f"{call_id}/after-user/{uuid4().hex}"
            new_ref = self.checkpoints.create(suffix, [], [snapshot], max_bytes=None)["checkpoint"]
            db.execute("UPDATE changes SET changed=? WHERE call_id=?", (json.dumps(new_ref), call_id))
        if old_ref != new_ref:
            try:
                self.checkpoints.release(old_ref)
            except ContractError:
                pass

    def forget_workspace(self, workspace):
        with closing(self._connect()) as db, db:
            for row in db.execute("SELECT original,changed FROM changes WHERE workspace=?", (workspace,)):
                for reference in row:
                    self.checkpoints.release(json.loads(reference))
            db.execute("DELETE FROM changes WHERE workspace=?", (workspace,))
