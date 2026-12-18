"""SQLite persistence for external signal channels, signal records, and audit log."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import orjson
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from ..secrets import redact_text
from .models import (
    AI_PAGE_BUDGET_CHARS,
    AI_SINGLE_PAYLOAD_CHARS,
    MAX_AUDIT_ENTRIES,
    MAX_RECORDS_PER_CHANNEL,
    MODULE_PAGE_BUDGET_BYTES,
    RETENTION_DAYS,
    generate_channel_id,
    now_iso,
    now_ms,
)

_SWEEP_WRITE_INTERVAL = 200
_AUDIT_FOLD_WINDOW_MS = 60_000
_FOLDABLE_AUDIT_OUTCOMES = frozenset({"rejected", "error", "reconnecting"})

_SENSITIVE_HEADER_NAME_RE = re.compile(
    r"(?:^|[-_])(?:authorization|auth|token|secret|apikey|api[-_]?key|access[-_]?key|private[-_]?key|"
    r"password|passwd|pwd|credential|credentials|cookie|session|signature)(?:$|[-_])|"
    r"(?:token|secret|apikey|password|passwd|credential)$",
    re.IGNORECASE,
)
_AUTH_SCHEME_VALUE_RE = re.compile(r"^(?:Bearer|Basic|Token|ApiKey)\s+\S+", re.IGNORECASE)


def _redact_export_config_json(config_json: str) -> str:
    """Redact sensitive custom outbound header values before writing a portable migration skeleton."""
    try:
        config = json.loads(config_json)
    except ValueError:
        return config_json
    if not isinstance(config, dict):
        return config_json
    headers = config.get("headers")
    if not isinstance(headers, dict) or not headers:
        return config_json
    sanitized: dict[str, Any] = {}
    changed = False
    for raw_key, raw_value in headers.items():
        if not isinstance(raw_key, str) or not isinstance(raw_value, str):
            sanitized[raw_key] = raw_value
            continue
        if raw_value and (_SENSITIVE_HEADER_NAME_RE.search(raw_key) or _AUTH_SCHEME_VALUE_RE.match(raw_value.strip())):
            sanitized[raw_key] = "[REDACTED]"
            changed = True
        else:
            redacted = redact_text(raw_value)
            if redacted != raw_value:
                changed = True
            sanitized[raw_key] = redacted
    if not changed:
        return config_json
    return json.dumps({**config, "headers": sanitized}, ensure_ascii=False)


_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS signal_channels (
        channel_id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        kind TEXT NOT NULL,
        enabled INTEGER NOT NULL,
        config_json TEXT NOT NULL,
        last_event_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS signal_records (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id TEXT NOT NULL,
        channel_id TEXT NOT NULL,
        dedup_key TEXT,
        received_at INTEGER NOT NULL,
        event_time INTEGER NOT NULL,
        expires_at INTEGER,
        content_type TEXT NOT NULL,
        payload_text TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_signal_records_channel_seq
        ON signal_records(channel_id, seq);
    CREATE INDEX IF NOT EXISTS idx_signal_records_channel_time
        ON signal_records(channel_id, event_time, seq);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_signal_records_dedup
        ON signal_records(channel_id, dedup_key) WHERE dedup_key IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_signal_records_received
        ON signal_records(received_at);
    CREATE TABLE IF NOT EXISTS signal_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp INTEGER NOT NULL,
        channel_id TEXT,
        channel_name TEXT,
        direction TEXT NOT NULL,
        outcome TEXT NOT NULL,
        code TEXT NOT NULL,
        detail TEXT NOT NULL,
        status_code INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_signal_audit_channel
        ON signal_audit(channel_id, id DESC);
"""


class SignalStore:
    """Single-thread WAL SQLite store for external signal channels, records, and audit entries."""

    def __init__(self, root: Path | str, *, retention_days: int = RETENTION_DAYS, max_per_channel: int = MAX_RECORDS_PER_CHANNEL):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "signals.sqlite"
        self.retention_days = retention_days
        self.max_per_channel = max_per_channel
        self._writes_per_channel: dict[str, int] = {}
        self._audit_fold: dict[tuple[str | None, str, str, str, int | None], tuple[int, int, int, str]] = {}
        self._closed = False
        self.thread = ThreadPoolExecutor(1, thread_name_prefix="signals-db")
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.executescript("PRAGMA journal_mode=WAL;\nPRAGMA busy_timeout=5000;\n" + _SCHEMA_SQL)

    async def io(self, fn, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(self.thread, lambda: fn(*args, **kwargs))

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.io(self.db.close)
        self.thread.shutdown(wait=True)

    def export_skeleton(self, dst: Path) -> None:
        """Write a clean standalone SQLite DB with channel definitions only (no records, audit history, or SSE cursor)."""
        rows = [
            (
                row["channel_id"],
                row["name"],
                row["kind"],
                int(bool(row["enabled"])),
                _redact_export_config_json(row["config_json"]),
                row["created_at"],
                row["updated_at"],
                int(row["revision"]),
            )
            for row in self.db.execute("SELECT * FROM signal_channels ORDER BY created_at, channel_id")
        ]
        dst.parent.mkdir(parents=True, exist_ok=True)
        for target in (dst, *(Path(str(dst) + suffix) for suffix in ("-wal", "-shm", "-journal"))):
            if target.exists():
                target.unlink()
        conn = sqlite3.connect(str(dst))
        try:
            conn.executescript(_SCHEMA_SQL)
            with conn:
                conn.executemany(
                    "INSERT INTO signal_channels "
                    "(channel_id, name, kind, enabled, config_json, last_event_id, created_at, updated_at, revision) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                    rows,
                )
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.commit()
        finally:
            conn.close()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(dst) + suffix)
            if sidecar.exists():
                sidecar.unlink()

    # ── channels ─────────────────────────────────────────────────────────

    def list_channels(self) -> list[dict[str, Any]]:
        rows = list(self.db.execute("SELECT * FROM signal_channels ORDER BY created_at, channel_id"))
        last_map = {
            row["channel_id"]: row["last_received"]
            for row in self.db.execute(
                "SELECT channel_id, MAX(received_at) AS last_received FROM signal_records GROUP BY channel_id"
            )
        }
        return [self._channel_row(row, last_map.get(row["channel_id"])) for row in rows]

    def get_channel(self, channel_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM signal_channels WHERE channel_id = ?", (channel_id,)).fetchone()
        if row is None:
            return None
        last = self.db.execute(
            "SELECT MAX(received_at) AS last_received FROM signal_records WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
        return self._channel_row(row, last["last_received"] if last else None)

    @staticmethod
    def _channel_row(row: sqlite3.Row, last_received_at: int | None) -> dict[str, Any]:
        return {
            "channelId": row["channel_id"],
            "name": row["name"],
            "kind": row["kind"],
            "enabled": bool(row["enabled"]),
            "config": json.loads(row["config_json"]),
            "lastEventId": row["last_event_id"],
            "lastReceivedAt": last_received_at,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "revision": row["revision"],
        }

    def create_channel(self, *, name: str, kind: str, enabled: bool, config: dict[str, Any]) -> dict[str, Any]:
        channel_id = generate_channel_id()
        while self.db.execute("SELECT 1 FROM signal_channels WHERE channel_id = ?", (channel_id,)).fetchone():
            channel_id = generate_channel_id()
        ts = now_iso()
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO signal_channels (channel_id, name, kind, enabled, config_json, last_event_id, created_at, updated_at, revision) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 1)",
                    (channel_id, name, kind, int(enabled), json.dumps(config, ensure_ascii=False), ts, ts),
                )
        except sqlite3.IntegrityError as exc:
            raise ContractError("already_exists", t("A signal channel named {name} already exists", name=name)) from exc
        return self.get_channel(channel_id)

    def update_channel(
        self,
        channel_id: str,
        *,
        name: str,
        enabled: bool,
        config: dict[str, Any],
        reset_last_event_id: bool = False,
    ) -> dict[str, Any]:
        ts = now_iso()
        try:
            with self.db:
                if reset_last_event_id:
                    cursor = self.db.execute(
                        "UPDATE signal_channels SET name = ?, enabled = ?, config_json = ?, last_event_id = NULL, "
                        "updated_at = ?, revision = revision + 1 WHERE channel_id = ?",
                        (name, int(enabled), json.dumps(config, ensure_ascii=False), ts, channel_id),
                    )
                else:
                    cursor = self.db.execute(
                        "UPDATE signal_channels SET name = ?, enabled = ?, config_json = ?, "
                        "updated_at = ?, revision = revision + 1 WHERE channel_id = ?",
                        (name, int(enabled), json.dumps(config, ensure_ascii=False), ts, channel_id),
                    )
        except sqlite3.IntegrityError as exc:
            raise ContractError("already_exists", t("A signal channel named {name} already exists", name=name)) from exc
        if cursor.rowcount == 0:
            raise ContractError("not_found", t("Signal channel was not found"))
        return self.get_channel(channel_id)

    def bump_revision(self, channel_id: str) -> dict[str, Any]:
        ts = now_iso()
        with self.db:
            cursor = self.db.execute(
                "UPDATE signal_channels SET updated_at = ?, revision = revision + 1 WHERE channel_id = ?",
                (ts, channel_id),
            )
        if cursor.rowcount == 0:
            raise ContractError("not_found", t("Signal channel was not found"))
        return self.get_channel(channel_id)

    def set_last_event_id(self, channel_id: str, last_event_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE signal_channels SET last_event_id = ? WHERE channel_id = ?",
                (last_event_id, channel_id),
            )

    def restore_channel(self, snapshot: dict[str, Any]) -> None:
        with self.db:
            self.db.execute(
                "UPDATE signal_channels SET name = ?, enabled = ?, config_json = ?, last_event_id = ?, "
                "updated_at = ?, revision = ? WHERE channel_id = ?",
                (
                    snapshot["name"],
                    int(snapshot["enabled"]),
                    json.dumps(snapshot["config"], ensure_ascii=False),
                    snapshot["lastEventId"],
                    snapshot["updatedAt"],
                    snapshot["revision"],
                    snapshot["channelId"],
                ),
            )

    def delete_channel(self, channel_id: str) -> dict[str, Any] | None:
        existing = self.get_channel(channel_id)
        if existing is None:
            return None
        with self.db:
            self.db.execute("DELETE FROM signal_channels WHERE channel_id = ?", (channel_id,))
            self.db.execute("DELETE FROM signal_records WHERE channel_id = ?", (channel_id,))
        self._writes_per_channel.pop(channel_id, None)
        return existing

    def clear_channel_records(self, channel_id: str) -> int:
        with self.db:
            cursor = self.db.execute("DELETE FROM signal_records WHERE channel_id = ?", (channel_id,))
        self._writes_per_channel.pop(channel_id, None)
        return int(cursor.rowcount)

    # ── records ──────────────────────────────────────────────────────────

    def latest_seq(self, channel_id: str | None = None) -> int:
        if channel_id:
            row = self.db.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM signal_records WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        else:
            row = self.db.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM signal_records").fetchone()
        return int(row["max_seq"]) if row else 0

    def sequence_high_water_mark(self) -> int:
        max_rec = self.latest_seq(None)
        seq_row = self.db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'signal_records'"
        ).fetchone()
        max_auto = int(seq_row["seq"]) if seq_row and seq_row["seq"] is not None else 0
        return max(max_rec, max_auto)

    def insert_records(
        self,
        channel_id: str,
        channel_name: str,
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Insert prepared signal items atomically, skipping duplicates on (channel_id, dedup_key).

        Returns (accepted_records, duplicate_count).
        """
        accepted: list[dict[str, Any]] = []
        duplicates = 0
        with self.db:
            for item in items:
                signal_id = uuid4().hex
                cursor = self.db.execute(
                    "INSERT OR IGNORE INTO signal_records "
                    "(signal_id, channel_id, dedup_key, received_at, event_time, expires_at, content_type, payload_text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        signal_id,
                        channel_id,
                        item["dedup_key"],
                        item["received_at"],
                        item["event_time"],
                        item["expires_at"],
                        item["content_type"],
                        item["payload_text"],
                    ),
                )
                if cursor.rowcount == 0:
                    duplicates += 1
                    continue
                seq = int(cursor.lastrowid)
                accepted.append({
                    "seq": seq,
                    "signalId": signal_id,
                    "channelId": channel_id,
                    "channelName": channel_name,
                    "dedupKey": item["dedup_key"],
                    "receivedAt": item["received_at"],
                    "eventTime": item["event_time"],
                    "expiresAt": item["expires_at"],
                    "contentType": item["content_type"],
                    "payload": item["payload"],
                    "payloadTruncated": False,
                })
        if accepted:
            count = self._writes_per_channel.get(channel_id, 0) + len(accepted)
            if count >= _SWEEP_WRITE_INTERVAL:
                self._writes_per_channel[channel_id] = 0
                self.sweep_channel(channel_id)
            else:
                self._writes_per_channel[channel_id] = count
        return accepted, duplicates

    def sweep_channel(self, channel_id: str, *, now: int | None = None) -> None:
        cutoff_ms = (now if now is not None else now_ms()) - self.retention_days * 86_400_000
        with self.db:
            self.db.execute(
                "DELETE FROM signal_records WHERE channel_id = ? AND received_at < ?",
                (channel_id, cutoff_ms),
            )
            cutoff_row = self.db.execute(
                "SELECT seq FROM signal_records WHERE channel_id = ? ORDER BY seq DESC LIMIT 1 OFFSET ?",
                (channel_id, self.max_per_channel),
            ).fetchone()
            if cutoff_row is not None:
                self.db.execute(
                    "DELETE FROM signal_records WHERE channel_id = ? AND seq <= ?",
                    (channel_id, cutoff_row["seq"]),
                )

    def sweep_all(self, *, now: int | None = None) -> None:
        cutoff_ms = (now if now is not None else now_ms()) - self.retention_days * 86_400_000
        channel_ids = [
            row["channel_id"]
            for row in self.db.execute("SELECT DISTINCT channel_id FROM signal_records")
        ]
        with self.db:
            self.db.execute("DELETE FROM signal_records WHERE received_at < ?", (cutoff_ms,))
            for channel_id in channel_ids:
                cutoff_row = self.db.execute(
                    "SELECT seq FROM signal_records WHERE channel_id = ? ORDER BY seq DESC LIMIT 1 OFFSET ?",
                    (channel_id, self.max_per_channel),
                ).fetchone()
                if cutoff_row is not None:
                    self.db.execute(
                        "DELETE FROM signal_records WHERE channel_id = ? AND seq <= ?",
                        (channel_id, cutoff_row["seq"]),
                    )
            audit_cutoff = self.db.execute(
                "SELECT id FROM signal_audit ORDER BY id DESC LIMIT 1 OFFSET ?",
                (MAX_AUDIT_ENTRIES,),
            ).fetchone()
            if audit_cutoff is not None:
                self.db.execute("DELETE FROM signal_audit WHERE id <= ?", (audit_cutoff["id"],))

    def _channel_name_map(self) -> dict[str, str]:
        return {
            row["channel_id"]: row["name"]
            for row in self.db.execute("SELECT channel_id, name FROM signal_channels")
        }

    @staticmethod
    def _decode_record(
        row: sqlite3.Row,
        names: dict[str, str],
        *,
        is_ai: bool = False,
        single_seq: bool = False,
        payload_offset: int = 0,
    ) -> dict[str, Any]:
        raw_text = row["payload_text"]
        total_chars = len(raw_text)
        content_type = row["content_type"]
        truncated = False
        out_offset: int | None = None
        out_total: int | None = None
        out_next_offset: int | None = None

        def _build_sliced_record(raw_offset: int) -> dict[str, Any]:
            start = min(max(0, raw_offset), total_chars)
            max_slice = min(AI_SINGLE_PAYLOAD_CHARS, total_chars - start)
            slice_text = raw_text[start : start + max_slice]
            sliced = {
                "seq": int(row["seq"]),
                "signalId": row["signal_id"],
                "channelId": row["channel_id"],
                "channelName": names.get(row["channel_id"], row["channel_id"]),
                "dedupKey": row["dedup_key"],
                "receivedAt": int(row["received_at"]),
                "eventTime": int(row["event_time"]),
                "expiresAt": int(row["expires_at"]) if row["expires_at"] is not None else None,
                "contentType": content_type,
                "payload": slice_text,
                "payloadTruncated": False,
                "payloadOffset": start,
                "totalPayloadChars": total_chars,
                "nextPayloadOffset": (start + len(slice_text)) if (start + len(slice_text) < total_chars) else None,
            }
            if is_ai:
                max_record_chars = AI_PAGE_BUDGET_CHARS - 384
                if len(orjson.dumps(sliced).decode("utf-8")) > max_record_chars:
                    lo, hi = 0, len(slice_text)
                    best_len = 0
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        sliced["payload"] = slice_text[:mid]
                        sliced["nextPayloadOffset"] = (start + mid) if (start + mid < total_chars) else None
                        if len(orjson.dumps(sliced).decode("utf-8")) <= max_record_chars:
                            best_len = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    sliced["payload"] = slice_text[:best_len]
                    sliced["nextPayloadOffset"] = (start + best_len) if (start + best_len < total_chars) else None
            sliced["payloadTruncated"] = sliced["nextPayloadOffset"] is not None or start > 0
            return sliced

        use_slice = single_seq and (payload_offset > 0 or (is_ai and total_chars > AI_SINGLE_PAYLOAD_CHARS))
        if use_slice:
            return _build_sliced_record(payload_offset)

        if is_ai and total_chars > AI_SINGLE_PAYLOAD_CHARS:
            payload: Any = raw_text[:AI_SINGLE_PAYLOAD_CHARS] + "… [truncated]"
            truncated = True
            out_total = total_chars
        elif content_type == "json":
            payload = orjson.loads(raw_text)
        else:
            payload = raw_text
        record = {
            "seq": int(row["seq"]),
            "signalId": row["signal_id"],
            "channelId": row["channel_id"],
            "channelName": names.get(row["channel_id"], row["channel_id"]),
            "dedupKey": row["dedup_key"],
            "receivedAt": int(row["received_at"]),
            "eventTime": int(row["event_time"]),
            "expiresAt": int(row["expires_at"]) if row["expires_at"] is not None else None,
            "contentType": content_type,
            "payload": payload,
            "payloadTruncated": truncated,
            "payloadOffset": out_offset,
            "totalPayloadChars": out_total,
            "nextPayloadOffset": out_next_offset,
        }
        if is_ai:
            max_record_chars = AI_PAGE_BUDGET_CHARS - 256
            if len(orjson.dumps(record).decode("utf-8")) > max_record_chars:
                if single_seq:
                    return _build_sliced_record(0)
                record["payloadTruncated"] = True
                record["totalPayloadChars"] = total_chars
                suffix = "… [truncated]"
                lo, hi = 0, min(total_chars, AI_SINGLE_PAYLOAD_CHARS)
                best = suffix
                while lo <= hi:
                    mid = (lo + hi) // 2
                    candidate = raw_text[:mid] + suffix
                    record["payload"] = candidate
                    if len(orjson.dumps(record).decode("utf-8")) <= max_record_chars:
                        best = candidate
                        lo = mid + 1
                    else:
                        hi = mid - 1
                record["payload"] = best
        return record

    def read_records(
        self,
        *,
        channel_id: str | None = None,
        since: int | None = None,
        until: int | None = None,
        after_seq: int | None = None,
        before_seq: int | None = None,
        seq: int | None = None,
        order: str = "asc",
        payload_offset: int = 0,
        limit: int = 100,
        is_ai: bool = False,
    ) -> dict[str, Any]:
        names = self._channel_name_map()
        if seq is not None:
            clauses = ["seq = ?"]
            params: list[Any] = [seq]
            if channel_id is not None:
                clauses.append("channel_id = ?")
                params.append(channel_id)
            row = self.db.execute(
                f"SELECT * FROM signal_records WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                return {"items": [], "nextCursor": None, "truncated": False}
            rec = self._decode_record(
                row,
                names,
                is_ai=is_ai,
                single_seq=True,
                payload_offset=payload_offset,
            )
            return {"items": [rec], "nextCursor": None, "truncated": bool(rec.get("nextPayloadOffset") is not None)}

        clauses = []
        params = []
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        if since is not None:
            clauses.append("event_time >= ?")
            params.append(since)
        if until is not None:
            clauses.append("event_time <= ?")
            params.append(until)
        if after_seq is not None:
            clauses.append("seq > ?")
            params.append(after_seq)
        if before_seq is not None:
            clauses.append("seq < ?")
            params.append(before_seq)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        direction = "DESC" if order == "desc" else "ASC"
        fetch_limit = limit + 1
        rows = list(
            self.db.execute(
                f"SELECT * FROM signal_records {where} ORDER BY seq {direction} LIMIT ?",
                (*params, fetch_limit),
            )
        )
        budget = AI_PAGE_BUDGET_CHARS if is_ai else MODULE_PAGE_BUDGET_BYTES
        used = 128  # envelope overhead
        items: list[dict[str, Any]] = []
        truncated = False
        has_more_rows = len(rows) > limit
        candidates = rows[:limit]
        for row in candidates:
            rec = self._decode_record(row, names, is_ai=is_ai)
            item_size = (
                len(orjson.dumps(rec).decode("utf-8"))
                if is_ai
                else len(orjson.dumps(rec))
            )
            if items and used + item_size + 2 > budget:
                truncated = True
                break
            items.append(rec)
            used += item_size + 2
        next_cursor = str(items[-1]["seq"]) if (items and (truncated or has_more_rows)) else None
        return {"items": items, "nextCursor": next_cursor, "truncated": truncated}

    def read_after_seq(self, *, channel_id: str | None, after_seq: int, limit: int = 500) -> list[dict[str, Any]]:
        if channel_id is not None:
            rows = list(
                self.db.execute(
                    "SELECT * FROM signal_records WHERE channel_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (channel_id, after_seq, limit),
                )
            )
        else:
            rows = list(
                self.db.execute(
                    "SELECT * FROM signal_records WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (after_seq, limit),
                )
            )
        names = self._channel_name_map()
        return [self._decode_record(row, names, is_ai=False) for row in rows]

    # ── audit ────────────────────────────────────────────────────────────

    def append_audit(
        self,
        *,
        channel_id: str | None,
        channel_name: str | None,
        direction: str,
        outcome: str,
        code: str,
        detail: str,
        status_code: int | None = None,
        timestamp: int | None = None,
    ) -> dict[str, Any]:
        ts = timestamp if timestamp is not None else now_ms()
        base_detail = detail[:960]
        fold_key = (channel_id, direction, outcome, code, status_code)
        if outcome in _FOLDABLE_AUDIT_OUTCOMES:
            prev = self._audit_fold.get(fold_key)
            if prev is not None:
                prev_id, window_start_ts, prev_count, prev_base = prev
                if 0 <= ts - window_start_ts <= _AUDIT_FOLD_WINDOW_MS and prev_base == base_detail:
                    next_count = prev_count + 1
                    folded_detail = f"{base_detail} (×{next_count})"[:1000]
                    with self.db:
                        cur = self.db.execute(
                            "UPDATE signal_audit SET timestamp = ?, channel_name = ?, detail = ? WHERE id = ?",
                            (ts, channel_name, folded_detail, prev_id),
                        )
                    if cur.rowcount > 0:
                        self._audit_fold[fold_key] = (prev_id, window_start_ts, next_count, prev_base)
                        return {
                            "id": prev_id,
                            "timestamp": ts,
                            "channelId": channel_id,
                            "channelName": channel_name,
                            "direction": direction,
                            "outcome": outcome,
                            "code": code,
                            "detail": folded_detail,
                            "statusCode": status_code,
                        }
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO signal_audit (timestamp, channel_id, channel_name, direction, outcome, code, detail, status_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, channel_id, channel_name, direction, outcome, code, detail[:1000], status_code),
            )
            entry_id = int(cursor.lastrowid)
            if entry_id % 100 == 0:
                cutoff = self.db.execute(
                    "SELECT id FROM signal_audit ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (MAX_AUDIT_ENTRIES,),
                ).fetchone()
                if cutoff is not None:
                    self.db.execute("DELETE FROM signal_audit WHERE id <= ?", (cutoff["id"],))
        if outcome in _FOLDABLE_AUDIT_OUTCOMES:
            self._audit_fold[fold_key] = (entry_id, ts, 1, base_detail)
            if len(self._audit_fold) > 256:
                oldest = sorted(self._audit_fold.items(), key=lambda kv: kv[1][1])[:128]
                for key, _ in oldest:
                    self._audit_fold.pop(key, None)
        return {
            "id": entry_id,
            "timestamp": ts,
            "channelId": channel_id,
            "channelName": channel_name,
            "direction": direction,
            "outcome": outcome,
            "code": code,
            "detail": detail[:1000],
            "statusCode": status_code,
        }

    def read_audit(
        self,
        *,
        channel_id: str | None = None,
        outcome: str | None = None,
        before_id: int | None = None,
        limit: int = 50,
        is_ai: bool = False,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        if outcome is not None:
            clauses.append("outcome = ?")
            params.append(outcome)
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = list(
            self.db.execute(
                f"SELECT * FROM signal_audit {where} ORDER BY id DESC LIMIT ?",
                (*params, limit + 1),
            )
        )
        names = self._channel_name_map()
        budget = AI_PAGE_BUDGET_CHARS if is_ai else MODULE_PAGE_BUDGET_BYTES
        used = 128
        entries: list[dict[str, Any]] = []
        truncated = False
        has_more = len(rows) > limit
        for row in rows[:limit]:
            entry = {
                "id": int(row["id"]),
                "timestamp": int(row["timestamp"]),
                "channelId": row["channel_id"],
                "channelName": names.get(row["channel_id"], row["channel_name"]) if row["channel_id"] else row["channel_name"],
                "direction": row["direction"],
                "outcome": row["outcome"],
                "code": row["code"],
                "detail": row["detail"],
                "statusCode": int(row["status_code"]) if row["status_code"] is not None else None,
            }
            item_size = (
                len(orjson.dumps(entry).decode("utf-8"))
                if is_ai
                else len(orjson.dumps(entry))
            )
            if entries and used + item_size + 2 > budget:
                truncated = True
                break
            entries.append(entry)
            used += item_size + 2
        next_cursor = str(entries[-1]["id"]) if (entries and (truncated or has_more)) else None
        return {"entries": entries, "nextCursor": next_cursor}
