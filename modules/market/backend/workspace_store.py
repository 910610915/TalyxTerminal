"""SQLite persistence for Market's workspace-scoped objects: watchlists, saved screens, and AI change records."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t


def now_ms() -> int:
    return int(time.time() * 1000)


class WorkspaceStore:
    """Thread-safe SQLite store for workspace-isolated watchlists, saved screens, meta flags, and change history."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self._install()

    def _install(self) -> None:
        with self._lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS watchlists (
                    id TEXT PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    name TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    sections TEXT NOT NULL,
                    position INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_watchlists_workspace ON watchlists(workspace, position, id);

                CREATE TABLE IF NOT EXISTS watchlist_seeded (
                    workspace TEXT PRIMARY KEY,
                    seeded_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS screens (
                    id TEXT PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    name TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    record TEXT NOT NULL,
                    position INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_screens_workspace ON screens(workspace, position, id);

                CREATE TABLE IF NOT EXISTS workspace_changes (
                    call_id TEXT NOT NULL,
                    run_id TEXT,
                    workspace TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    object_id TEXT NOT NULL,
                    original TEXT,
                    changed TEXT,
                    PRIMARY KEY(call_id, kind, object_id)
                );
                CREATE INDEX IF NOT EXISTS idx_workspace_changes_ws ON workspace_changes(workspace);
            """)
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    # ── meta ────────────────────────────────────────────────────────────────

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row is not None else None

    def set_meta(self, key: str, value: str | None) -> None:
        with self.transaction():
            if value is None:
                self.db.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                self.db.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

    # ── watchlists ──────────────────────────────────────────────────────────

    def list_watchlists(self, workspace: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id, name, revision, sections FROM watchlists WHERE workspace = ? ORDER BY position, rowid",
                (workspace,),
            ).fetchall()
        return [
            {"id": row[0], "name": row[1], "revision": row[2], "sections": json.loads(row[3])}
            for row in rows
        ]

    def get_watchlist(self, workspace: str, watchlist_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT id, name, revision, sections FROM watchlists WHERE id = ? AND workspace = ?",
                (watchlist_id, workspace),
            ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "name": row[1], "revision": row[2], "sections": json.loads(row[3])}

    def watchlist_exists(self, watchlist_id: str) -> bool:
        with self._lock:
            row = self.db.execute("SELECT 1 FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone()
            return row is not None

    def put_watchlist(self, workspace: str, value: dict[str, Any], *, position: int | None = None,
                      call=None) -> dict[str, Any]:
        with self.transaction():
            before = self.get_watchlist(workspace, value["id"])
            if position is None:
                existing_pos = self.db.execute(
                    "SELECT position FROM watchlists WHERE id = ?", (value["id"],)
                ).fetchone()
                if existing_pos is not None:
                    position = existing_pos[0]
                else:
                    max_pos = self.db.execute(
                        "SELECT COALESCE(MAX(position), -1) FROM watchlists WHERE workspace = ?",
                        (workspace,),
                    ).fetchone()[0]
                    position = max_pos + 1
            self.db.execute(
                "INSERT INTO watchlists(id, workspace, name, revision, sections, position, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET workspace=excluded.workspace, name=excluded.name, "
                "revision=excluded.revision, sections=excluded.sections, position=excluded.position, "
                "updated_at=excluded.updated_at",
                (value["id"], workspace, value["name"], value["revision"],
                 json.dumps(value["sections"], separators=(",", ":")), position, now_ms()),
            )
            self._record_change(call, workspace, "watchlist", value["id"], before, value)
        return value

    def delete_watchlist(self, workspace: str, watchlist_id: str, *, call=None) -> bool:
        with self.transaction():
            before = self.get_watchlist(workspace, watchlist_id)
            if before is None:
                return False
            self.db.execute("DELETE FROM watchlists WHERE id = ? AND workspace = ?", (watchlist_id, workspace))
            self._record_change(call, workspace, "watchlist", watchlist_id, before, None)
            return True

    def is_seeded(self, workspace: str) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM watchlist_seeded WHERE workspace = ?", (workspace,)
            ).fetchone()
            return row is not None

    def mark_seeded(self, workspace: str) -> None:
        with self.transaction():
            self.db.execute(
                "INSERT OR IGNORE INTO watchlist_seeded(workspace, seeded_at) VALUES(?, ?)",
                (workspace, now_ms()),
            )

    # ── screens ─────────────────────────────────────────────────────────────

    def list_screens(self, workspace: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT record FROM screens WHERE workspace = ? ORDER BY position, rowid",
                (workspace,),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def get_screen(self, workspace: str, screen_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT record FROM screens WHERE id = ? AND workspace = ?",
                (screen_id, workspace),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def screen_exists(self, screen_id: str) -> bool:
        with self._lock:
            row = self.db.execute("SELECT 1 FROM screens WHERE id = ?", (screen_id,)).fetchone()
            return row is not None

    def put_screen(self, workspace: str, value: dict[str, Any], *, position: int | None = None,
                   call=None) -> dict[str, Any]:
        with self.transaction():
            before = self.get_screen(workspace, value["id"])
            if position is None:
                existing_pos = self.db.execute(
                    "SELECT position FROM screens WHERE id = ?", (value["id"],)
                ).fetchone()
                if existing_pos is not None:
                    position = existing_pos[0]
                else:
                    max_pos = self.db.execute(
                        "SELECT COALESCE(MAX(position), -1) FROM screens WHERE workspace = ?",
                        (workspace,),
                    ).fetchone()[0]
                    position = max_pos + 1
            self.db.execute(
                "INSERT INTO screens(id, workspace, name, revision, record, position, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET workspace=excluded.workspace, name=excluded.name, "
                "revision=excluded.revision, record=excluded.record, position=excluded.position, "
                "updated_at=excluded.updated_at",
                (value["id"], workspace, value["name"], value["revision"],
                 json.dumps(value, separators=(",", ":")), position, now_ms()),
            )
            self._record_change(call, workspace, "screen", value["id"], before, value)
        return value

    def delete_screen(self, workspace: str, screen_id: str, *, call=None) -> bool:
        with self.transaction():
            before = self.get_screen(workspace, screen_id)
            if before is None:
                return False
            self.db.execute("DELETE FROM screens WHERE id = ? AND workspace = ?", (screen_id, workspace))
            self._record_change(call, workspace, "screen", screen_id, before, None)
            return True

    # ── workspace cleanup & changes ─────────────────────────────────────────

    def clear_workspace(self, workspace: str) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM watchlists WHERE workspace = ?", (workspace,))
            self.db.execute("DELETE FROM watchlist_seeded WHERE workspace = ?", (workspace,))
            self.db.execute("DELETE FROM screens WHERE workspace = ?", (workspace,))
            self.db.execute("DELETE FROM workspace_changes WHERE workspace = ?", (workspace,))

    def _record_change(self, call, workspace: str, kind: str, object_id: str,
                       before: dict | None, after: dict | None) -> None:
        call_id = getattr(call, "call_id", None) if call is not None else None
        if not call_id:
            return
        run_id = getattr(call, "run_id", None)
        before_json = None if before is None else json.dumps(before, separators=(",", ":"))
        after_json = None if after is None else json.dumps(after, separators=(",", ":"))
        existing = self.db.execute(
            "SELECT original FROM workspace_changes WHERE call_id = ? AND kind = ? AND object_id = ?",
            (call_id, kind, object_id),
        ).fetchone()
        if existing is not None:
            self.db.execute(
                "UPDATE workspace_changes SET changed = ? WHERE call_id = ? AND kind = ? AND object_id = ?",
                (after_json, call_id, kind, object_id),
            )
        else:
            self.db.execute(
                "INSERT INTO workspace_changes(call_id, run_id, workspace, kind, object_id, original, changed) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (call_id, run_id, workspace, kind, object_id, before_json, after_json),
            )

    def has_change(self, call_id: str) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM workspace_changes WHERE call_id = ? LIMIT 1", (call_id,)
            ).fetchone()
            return row is not None

    def list_changes(self, call_ids: list[str], run_id: str | None) -> list[dict[str, Any]]:
        if not call_ids:
            return []
        with self._lock:
            rows = self.db.execute(
                "SELECT call_id, kind, object_id, original, changed FROM workspace_changes "
                "WHERE call_id IN (SELECT value FROM json_each(?)) AND (? IS NULL OR run_id = ?) ORDER BY rowid",
                (json.dumps(call_ids), run_id, run_id),
            ).fetchall()
        items = []
        for call_id, kind, object_id, original, changed in rows:
            if original == changed:
                continue
            value = json.loads(changed or original)
            label = value.get("name") or kind.capitalize()
            items.append({
                "callId": call_id,
                "objectId": object_id,
                "label": label,
                "openTarget": {"module": "market", "panelType": "main", "objectId": f"{kind}:{object_id}"},
                "kind": "created" if original is None else "deleted" if changed is None else "updated",
            })
        return items

    def revert_change(self, call_id: str, direction: str) -> list[tuple[str, str, str, dict | None]]:
        with self.transaction():
            rows = self.db.execute(
                "SELECT workspace, kind, object_id, original, changed FROM workspace_changes "
                "WHERE call_id = ? ORDER BY rowid",
                (call_id,),
            ).fetchall()
            if not rows:
                raise ContractError("not_found", t("Market has no recorded changes for that call"))
            applied: list[tuple[str, str, str, dict | None]] = []
            for workspace, kind, object_id, original_raw, changed_raw in rows:
                snapshot = original_raw if direction == "undo" else changed_raw
                value = json.loads(snapshot) if snapshot is not None else None
                if kind == "watchlist":
                    if value is None:
                        self.db.execute("DELETE FROM watchlists WHERE id = ? AND workspace = ?", (object_id, workspace))
                    else:
                        self.put_watchlist(workspace, value)
                elif kind == "screen":
                    if value is None:
                        self.db.execute("DELETE FROM screens WHERE id = ? AND workspace = ?", (object_id, workspace))
                    else:
                        self.put_screen(workspace, value)
                applied.append((workspace, kind, object_id, value))
            return applied
