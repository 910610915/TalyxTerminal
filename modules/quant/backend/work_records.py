"""Thin work/run SQLite index shared by Quant services."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import changes, edit_files
from .run_store import compact_progress
from .runtime import ACTIVITY_RUN, call_attribution, current_task_activity


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


class WorkRecords:
    def __init__(self, root: Path):
        self.on_change = None
        self.on_trigger = None
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._owner = threading.get_ident()
        self._local = threading.local()
        self._opened = []
        self._main = self._connect()
        # Rollback journals allow SQLite to commit an attached snapshot library and
        # work records as a unit even if the process dies during COMMIT.
        self._main.execute("PRAGMA journal_mode=DELETE")
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quant-records")
        self._writer_db = None
        self._reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quant-observations")
        self._reader_db = None
        self._write_lock = asyncio.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, content TEXT, PRIMARY KEY(kind,id))")
        self.db.execute("CREATE TABLE IF NOT EXISTS workspace_copies (workspace TEXT, original TEXT, copy TEXT, PRIMARY KEY(workspace,original))")
        changes.install(self.db)
        edit_files.install(self.db)
        self.db.execute("CREATE INDEX IF NOT EXISTS record_created ON records(kind, json_extract(content,'$.createdAt'), id)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS record_runs ON records(kind, json_extract(content,'$.objectId'), "
            "json_extract(content,'$.runKind'), json_extract(content,'$.createdAt'), id)"
        )
        from .triggers import QuantTriggers

        self.triggers = QuantTriggers(self.db)
        from .run_flow import interrupted

        interrupted(self)

    def _connect(self):
        found = sqlite3.connect(self.root / "work-records.sqlite3", timeout=30, check_same_thread=False)
        found.row_factory = sqlite3.Row
        found.execute("PRAGMA foreign_keys=ON")
        self._opened.append(found)
        return found

    @property
    def db(self):
        if threading.get_ident() == self._owner:
            return self._main
        found = getattr(self._local, "db", None)
        if found is None:
            found = self._local.db = self._connect()
        return found

    @contextmanager
    def edit(self, library_store=None, *, freeze_store=None):
        """A synchronous transaction. Never hold SQLite locks over an await."""
        db = self.db
        events = []
        with ExitStack() as attached:
            if library_store is not None:
                attached.enter_context(library_store.enlist(db))
            if freeze_store is not None:
                attached.enter_context(freeze_store.enlist(db))
            db.execute("BEGIN IMMEDIATE")
            self._local.events = events
            try:
                with db:
                    yield db
            finally:
                del self._local.events
        for event in events:
            self._notify(*event)

    def put(self, kind, record):
        record = {**record, "updatedAt": int(time.time() * 1000)}
        if self.db.in_transaction:
            previous, facts = self._persist_record(self.db, kind, record)
            self._local.events.append((kind, record, previous, facts))
        else:
            with self.db:
                previous, facts = self._persist_record(self.db, kind, record)
            self._notify(kind, record, previous, facts)
        return record

    def _notify(self, kind, record, previous, facts):
        if self.on_change:
            self.on_change(kind, record, previous)
        self.publish_facts(facts)
        if kind == "qrun" and ACTIVITY_RUN.get() == record["id"]:
            activity = current_task_activity()
            if activity is not None:
                if previous is None or previous.get("progress") != record.get("progress") or previous.get("stage") != record.get("stage"):
                    raw_prog = record.get("progress") if isinstance(record.get("progress"), dict) else {}
                    payload = compact_progress({
                        "runId": record["id"],
                        "number": record.get("number"),
                        "stage": record.get("stage"),
                        "progress": raw_prog.get("progress"),
                        "done": raw_prog.get("done"),
                        "total": raw_prog.get("total"),
                    })
                    activity.progress(payload)
                if record["state"] in ("cancelled", "interrupted", "failed"):
                    activity.outcome = "failed" if record["state"] == "failed" else "stopped"

    def _persist_record(self, db, kind, record):
        previous = db.execute("SELECT content FROM records WHERE kind=? AND id=?", (kind, record["id"])).fetchone()
        previous = json.loads(previous[0]) if previous is not None else None
        if kind == "qrun" and "callId" not in record:
            record.update(
                call_attribution()
                if previous is None
                else {"callId": previous.get("callId"), "callOrigin": previous.get("callOrigin")}
            )
        if kind == "qrun" and record.get("failure") and (record.get("error") or {}).get("code") == "internal_error":
            record["failure"] = {**record["failure"], "internalDetails": record["error"]["details"]}
        changes.remember(db, kind, previous, record)
        db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?)", (kind, record["id"], encoded(record)))
        return previous, self.triggers.record(db, kind, record, previous)

    def publish_facts(self, facts):
        if self.on_trigger is not None:
            for fact in facts:
                self.on_trigger(fact)

    def get(self, kind, identity):
        record = self.find(kind, identity)
        if record is None:
            raise ContractError("not_found", t("The selected research record is unavailable."))
        return record

    def _write(self, operation, args):
        if self._writer_db is None:
            self._writer_db = sqlite3.connect(self.root / "work-records.sqlite3")
            self._writer_db.row_factory = sqlite3.Row
        return operation(self._writer_db, *args)

    async def write(self, operation, *args):
        async with self._write_lock:
            writing = asyncio.get_running_loop().run_in_executor(self._writer, self._write, operation, args)
            try:
                return await asyncio.shield(writing)
            except asyncio.CancelledError:
                await writing
                raise

    def _read(self, operation):
        if self._reader_db is None:
            self._reader_db = sqlite3.connect(self.root / "work-records.sqlite3")
            self._reader_db.row_factory = sqlite3.Row
            self._reader_db.execute("PRAGMA query_only=ON")
        self._reader_db.execute("BEGIN")
        try:
            return operation(RecordReadView(self._reader_db))
        finally:
            self._reader_db.rollback()

    async def read(self, operation):
        return await asyncio.get_running_loop().run_in_executor(
            self._reader, contextvars.copy_context().run, self._read, operation
        )

    def list(self, kind, *, all_workspaces=False):
        rows = self.db.execute("SELECT content FROM records WHERE kind=?", (kind,))
        records = (json.loads(row["content"]) for row in rows)
        return sorted(records, key=lambda item: item["updatedAt"], reverse=True)

    def find(self, kind, identity):
        row = self.db.execute("SELECT content FROM records WHERE kind=? AND id=?", (kind, identity)).fetchone()
        return json.loads(row[0]) if row else None

    def close(self):
        if self._reader_db is not None:
            self._reader.submit(self._reader_db.close).result()
        self._reader.shutdown()
        if self._writer_db is not None:
            self._writer.submit(self._writer_db.close).result()
        self._writer.shutdown()
        for found in self._opened:
            found.close()


class RecordReadView:
    """One consistent read-only SQLite view on the observation reader thread."""

    def __init__(self, db):
        self.db = db

    get = WorkRecords.get
    find = WorkRecords.find
    list = WorkRecords.list
