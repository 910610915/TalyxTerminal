"""Immutable Quant manifests. Content-addressed blocks are linked into each frozen directory."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import orjson
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from filelock import FileLock, Timeout
from talyx_sdk import ContractError
from talyx_sdk.i18n import t


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value) -> bytes:
    return orjson.dumps(value, option=orjson.OPT_SORT_KEYS | orjson.OPT_SERIALIZE_NUMPY)


def _check_file(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=path.name))


def _remove_tree_safe(path: Path) -> bool:
    """Delete a directory tree item-by-item, returning False if Windows holds an open handle."""
    if not path.exists():
        return True
    try:
        for child in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if child.is_file() or child.is_symlink():
                child.unlink(missing_ok=True)
            elif child.is_dir():
                child.rmdir()
        path.rmdir()
        return True
    except OSError:
        return False


class DataFreezeStore:
    """Global read-only freeze repository under ``<dataDir>/data-freeze/``."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.extras_root = self.root / "extras"
        self.extras_root.mkdir(parents=True, exist_ok=True)
        self.locks_root = self.root / ".locks"
        self.locks_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "freeze.sqlite3"
        self.blocks = self.root / "blocks"
        self.blocks.mkdir(exist_ok=True)
        self._guard = FileLock(self.locks_root / "repository.lock")
        self._conn = self._open_db()

    def _open_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS freezes (
                    freeze_id TEXT PRIMARY KEY,
                    key_hash TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    start_date TEXT,
                    end_date TEXT,
                    meta TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    last_used_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS extras (
                    extra_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    freeze_id TEXT NOT NULL,
                    meta TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    last_used_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS freeze_refs (
                    freeze_id TEXT NOT NULL,
                    owner_kind TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    workspace_id TEXT,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY(freeze_id, owner_kind, owner_id)
                );
                CREATE INDEX IF NOT EXISTS freeze_refs_ws ON freeze_refs(workspace_id);
                CREATE INDEX IF NOT EXISTS freeze_refs_owner ON freeze_refs(owner_kind, owner_id);
                """
            )
        return conn

    @contextlib.contextmanager
    def enlist(self, db):
        """Hold the same exclusion as GC across the caller's workspace transaction."""
        with self._guard:
            db.execute("ATTACH DATABASE ? AS frozen", (str(self.db_path),))
            standalone = self._conn
            self._conn = db
            try:
                yield
            finally:
                self._conn = standalone
                db.execute("DETACH DATABASE frozen")

    @contextlib.contextmanager
    def _write(self):
        with self._guard:
            if self._conn.in_transaction:
                yield
            else:
                with self._conn:
                    self._conn.execute("BEGIN IMMEDIATE")
                    yield

    def close(self) -> None:
        with self._guard:
            self._conn.close()

    def freeze_dir(self, freeze_id: str) -> Path:
        if not re.fullmatch(r"frz_[A-Za-z0-9_-]+", freeze_id):
            raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
        return self.root / freeze_id

    def info_path(self, freeze_id: str) -> Path:
        return self.freeze_dir(freeze_id) / "info.json"

    @contextlib.contextmanager
    def lease(self, freeze_id: str) -> Iterator[Path]:
        """A held lock survives other store instances and is released by the OS after a crash."""
        directory = self.freeze_dir(freeze_id)
        token = self.locks_root / f"{freeze_id}.{uuid4().hex}.lease"
        lock = FileLock(token)
        with self._guard:
            self.touch(freeze_id)
            lock.acquire()
        try:
            yield directory
        finally:
            with self._guard:
                lock.release()
                token.unlink(missing_ok=True)
                self.touch(freeze_id)

    def leased_ids(self) -> set[str]:
        active = set()
        with self._guard:
            for token in self.locks_root.glob("*.lease"):
                try:
                    with FileLock(token, timeout=0):
                        pass
                except Timeout:
                    active.add(token.name.split(".")[0])
                else:
                    token.unlink(missing_ok=True)
        return active

    def touch(self, freeze_id: str) -> None:
        now = int(time.time() * 1000)
        with self._write():
            self._conn.execute("UPDATE freezes SET last_used_at=? WHERE freeze_id=?", (now, freeze_id))

    def get(self, freeze_id: str) -> dict | None:
        with self._guard:
            row = self._conn.execute("SELECT * FROM freezes WHERE freeze_id=?", (freeze_id,)).fetchone()
        if row is None:
            return None
        return {
            "freezeId": row["freeze_id"],
            "keyHash": row["key_hash"],
            "timeframe": row["timeframe"],
            "start": row["start_date"],
            "end": row["end_date"],
            "meta": json.loads(row["meta"]),
            "createdAt": row["created_at"],
            "lastUsedAt": row["last_used_at"],
        }

    def add_ref(self, freeze_id: str, owner_kind: str, owner_id: str, workspace_id: str | None = None) -> None:
        now = int(time.time() * 1000)
        with self._write():
            if not self.get(freeze_id):
                raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
            self._conn.execute(
                "INSERT OR REPLACE INTO freeze_refs(freeze_id, owner_kind, owner_id, workspace_id, created_at) VALUES (?,?,?,?,?)",
                (freeze_id, owner_kind, owner_id, workspace_id, now),
            )
            self._conn.execute("UPDATE freezes SET last_used_at=? WHERE freeze_id=?", (now, freeze_id))

    def remove_ref(self, owner_kind: str, owner_id: str) -> None:
        with self._write():
            self._conn.execute(
                "UPDATE freezes SET last_used_at=? WHERE freeze_id IN "
                "(SELECT freeze_id FROM freeze_refs WHERE owner_kind=? AND owner_id=?)",
                (int(time.time() * 1000), owner_kind, owner_id),
            )
            self._conn.execute("DELETE FROM freeze_refs WHERE owner_kind=? AND owner_id=?", (owner_kind, owner_id))

    def remove_workspace_refs(self, workspace_id: str) -> None:
        with self._write():
            self._conn.execute(
                "UPDATE freezes SET last_used_at=? WHERE freeze_id IN "
                "(SELECT freeze_id FROM freeze_refs WHERE workspace_id=?)",
                (int(time.time() * 1000), workspace_id),
            )
            self._conn.execute("DELETE FROM freeze_refs WHERE workspace_id=?", (workspace_id,))

    def active_ref_ids(self) -> set[str]:
        with self._guard:
            rows = self._conn.execute("SELECT DISTINCT freeze_id FROM freeze_refs").fetchall()
        return {row["freeze_id"] for row in rows}

    def _link(self, stage: Path, name: str, data: bytes) -> dict:
        """The OS links themselves are the durable manifest -> block references."""
        checksum = digest(data)
        block = self.blocks / checksum
        if block.exists():
            _check_file(block, checksum)
        else:
            temporary = stage / f"{checksum}.tmp"
            temporary.write_bytes(data)
            os.replace(temporary, block)
        os.link(block, stage / name)
        return {"file": name, "sha256": checksum, "bytes": len(data)}

    def write_freeze(
        self, *, fingerprint_payload: dict, timeframe: str, start_date: str | None, end_date: str | None,
        bars: pd.DataFrame, info: dict, extras: dict | None = None, export: bool = False,
    ) -> dict:
        """A manifest is visible only once every referenced part has been committed."""
        stage = self.root / f".staging-{uuid4().hex}"
        with self._guard:
            stage.mkdir()
            try:
                parts = []
                if not bars.empty:
                    years = pd.to_datetime(bars["time"], unit="ms", utc=True).dt.year
                    groups = bars.groupby(["instrumentId", years], sort=False).indices.items()
                    table = pa.Table.from_pandas(bars, preserve_index=False)
                else:
                    groups = ()
                for (iid, year), indices in groups:
                    sink = pa.BufferOutputStream()
                    # Service frames are contiguous by instrument. Arrow take()
                    # would combine every string chunk on each annual partition.
                    contiguous = indices[-1] - indices[0] + 1 == len(indices)
                    part_table = table.slice(int(indices[0]), len(indices)) if contiguous else table.take(indices)
                    pq.write_table(part_table, sink)
                    part = self._link(stage, f"bars-{len(parts)}.parquet", sink.getvalue().to_pybytes())
                    parts.append({**part, "instrumentId": iid, "year": year, "count": len(indices)})
                extra_files = {kind: self._link(stage, kind + ".json", encoded(value))
                               for kind, value in (extras or {}).items()}
                manifest = {**info, "schemaVersion": 2, "timeUnit": "ms", "requested": fingerprint_payload,
                            "timeframe": timeframe, "start": start_date, "end": end_date,
                            "panelRows": int(bars["label"].nunique()) if not bars.empty else 0,
                            "partitions": parts, "extras": extra_files}
                key = digest(encoded(manifest))
                fid = "frz_" + key[:32]
                manifest["freezeId"] = fid
                target = self.freeze_dir(fid)
                raw = encoded(manifest)
                (stage / "info.json").write_bytes(raw)
                if target.exists():
                    self._verify_manifest(fid, manifest)
                else:
                    if export and len(parts) > 1:
                        self._export_bars(stage, bars.sort_values(["label", "column"], ignore_index=True))
                    os.replace(stage, target)
                now = int(time.time() * 1000)
                with self._conn:
                    self._conn.execute(
                        """INSERT INTO freezes VALUES (?,?,?,?,?,?,?,?)
                           ON CONFLICT(freeze_id) DO UPDATE SET last_used_at=excluded.last_used_at,
                           meta=excluded.meta, key_hash=excluded.key_hash, timeframe=excluded.timeframe,
                           start_date=excluded.start_date, end_date=excluded.end_date""",
                        (fid, key, timeframe, start_date, end_date, raw.decode(), now, now),
                    )
                return {"freezeId": fid, "infoPath": self.info_path(fid), "info": manifest}
            finally:
                if stage.exists():
                    _remove_tree_safe(stage)

    def _verify_manifest(self, fid, manifest):
        if self.info_path(fid).read_bytes() != encoded(manifest):
            raise ContractError("conflict", t("The frozen input manifest failed verification."))
        for part in (*manifest["partitions"], *manifest["extras"].values()):
            _check_file(self.freeze_dir(fid) / part["file"], part["sha256"])

    def read_bars(self, freeze_id: str) -> tuple[pd.DataFrame, dict]:
        """Read shared partitions directly. Old reports remain readable, old inputs cannot be rerun."""
        with self.lease(freeze_id):
            row = self.get(freeze_id)
            if row is None:
                raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
            info = row["meta"]
            if info.get("schemaVersion") != 2:
                raise ContractError("unavailable", t("This historical freeze lacks the metadata required to rerun."))
            if digest(encoded({k: v for k, v in info.items() if k != "freezeId"})) != row["keyHash"]:
                raise ContractError("conflict", t("The frozen input manifest failed verification."))
            try:
                self._verify_manifest(freeze_id, info)
                paths = [self.freeze_dir(freeze_id) / part["file"] for part in info["partitions"]]
                if not paths:
                    return pd.DataFrame(), info
                frame = pq.read_table(paths).to_pandas()
            except FileNotFoundError as exc:
                raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc
            return frame.sort_values(["label", "column"], ignore_index=True), info

    def _export_bars(self, directory, frame):
        sink = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pandas(frame, preserve_index=False), sink)
        self._link(directory, "bars.parquet", sink.getvalue().to_pybytes())

    def bars_path(self, freeze_id: str) -> Path:
        """Materialize a single file only for artifact handoff, charts or notebook exports."""
        target = self.freeze_dir(freeze_id) / "bars.parquet"
        with self._guard:
            row = self.get(freeze_id)
            if row is None or row["meta"].get("schemaVersion") != 2:
                return target
            if not target.exists():
                parts = row["meta"]["partitions"]
                if not parts:
                    return target
                if len(parts) == 1:
                    part = parts[0]
                    path = self.freeze_dir(freeze_id) / part["file"]
                    _check_file(path, part["sha256"])
                    os.link(path, target)
                else:
                    frame, _ = self.read_bars(freeze_id)
                    self._export_bars(target.parent, frame)
            return target

    def read_extra(self, freeze_id: str, kind: str) -> dict | None:
        with self.lease(freeze_id):
            row = self.get(freeze_id)
            if row is None or row["meta"].get("schemaVersion") != 2:
                return None
            part = row["meta"]["extras"].get(kind)
            if part is None:
                return None
            try:
                value = (self.freeze_dir(freeze_id) / part["file"]).read_bytes()
            except FileNotFoundError as exc:
                raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc
            if digest(value) != part["sha256"]:
                raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=part["file"]))
            return orjson.loads(value)

    def sweep_unused(self, *, cooldown_seconds: float = 3600.0, now_ms: int | None = None) -> list[str]:
        """Revalidate each candidate while excluding new readers, references, commits and touches."""
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = now - int(cooldown_seconds * 1000)
        removed = []
        with self._guard:
            candidates = [row[0] for row in self._conn.execute("SELECT freeze_id FROM freezes WHERE last_used_at<=?", (cutoff,))]
        for fid in candidates:
            with self._write():
                row = self.get(fid)
                if (row is None or row["lastUsedAt"] > cutoff or fid in self.active_ref_ids()
                        or fid in self.leased_ids()):
                    continue
                if not _remove_tree_safe(self.freeze_dir(fid)):
                    continue
                for extra in self._conn.execute("SELECT extra_id FROM extras WHERE freeze_id=?", (fid,)):
                    _remove_tree_safe(self.extras_root / extra[0])
                self._conn.execute("DELETE FROM extras WHERE freeze_id=?", (fid,))
                self._conn.execute("DELETE FROM freezes WHERE freeze_id=?", (fid,))
                removed.append(fid)
        with self._guard:
            for entry in self.root.iterdir():
                if not entry.is_dir() or int(entry.stat().st_mtime * 1000) > cutoff:
                    continue
                if entry.name.startswith(".staging-"):
                    _remove_tree_safe(entry)
                elif (entry.name.startswith("frz_") and self.get(entry.name) is None
                      and entry.name not in self.active_ref_ids() and entry.name not in self.leased_ids()
                      and _remove_tree_safe(entry)):
                    removed.append(entry.name)
            for block in self.blocks.iterdir():
                if block.stat().st_nlink == 1:
                    block.unlink()
        return removed
