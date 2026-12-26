"""3-table global immutable snapshot library store (`items`, `versions`, `refs`).

Design invariants:
- Exactly 3 SQLite tables: ``items``, ``versions``, ``refs`` (shared across all workspaces).
- Versions are strictly immutable: values live in static Parquet files under ``values/<version_id>/values.parquet``;
  publishing again always creates ``v(N+1)``, never appends in place.
- Single anti-lookahead filter (A1 / C1): history queries (``start``/``end``) and cross-section queries (``date``)
  BOTH pass through ``filter_snapshot_values`` enforcing ``availableAt <= asOf``; ``end`` NEVER overrides ``asOf``.
- ``refs`` protects any version referenced by any workspace from physical deletion.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

PUBLICATION = ContextVar("quant_publication", default=None)
SNAPSHOT_KINDS = ("signal", "strategy_returns", "allocation")


def _parse_utc_instant(value: str) -> pd.Timestamp:
    try:
        ts = pd.Timestamp(value)
    except (ValueError, TypeError) as error:
        raise ContractError("invalid_input", t("Unparseable timestamp: {value}", value=str(value))) from error
    if not isinstance(ts, pd.Timestamp) or pd.isna(ts):
        raise ContractError("invalid_input", t("Unparseable timestamp: {value}", value=str(value)))
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts


def _col_series(frame: pd.DataFrame, column: str) -> pd.Series:
    series = frame[column]
    if not isinstance(series, pd.Series):
        raise ContractError("invalid_input", t("Duplicate column in snapshot values: {column}", column=column))
    return series


def _parse_utc_series(series: pd.Series) -> pd.Series:
    if pd.api.types.is_datetime64_any_dtype(series):
        if series.dt.tz is None:
            return series.dt.tz_localize("UTC")
        return series.dt.tz_convert("UTC")
    return pd.to_datetime(series, format="ISO8601", utc=True)


def _to_date_str(series: pd.Series) -> pd.Series:
    if pd.api.types.is_datetime64_any_dtype(series):
        return series.dt.strftime("%Y-%m-%d")
    if pd.api.types.is_string_dtype(series):
        return series.astype("string").str.slice(0, 10)
    return pd.to_datetime(series, utc=True).dt.strftime("%Y-%m-%d")


def filter_snapshot_values(
    frame: pd.DataFrame,
    *,
    start: str | None = None,
    end: str | None = None,
    date: str | None = None,
    as_of: str | None = None,
    symbols: list[str] | None = None,
    field: str | None = None,
    order: str | None = None,
) -> pd.DataFrame:
    """Single canonical anti-lookahead filter shared by history and cross-section snapshot reads (A1 / C1).

    Invariants:
    - ``availableAt <= asOf`` is ALWAYS enforced when ``as_of`` is supplied.
    - ``end`` filters observation ``date`` only and NEVER relaxes or overrides ``as_of``.
    """
    if frame.empty:
        return frame.copy()

    out = frame.copy()
    if "availableAt" not in out.columns:
        raise ContractError("invalid_input", t("Snapshot values are missing required availableAt timestamps."))

    avail = _parse_utc_series(_col_series(out, "availableAt"))
    out["availableAt"] = avail

    # A1 / C1: single anti-lookahead boundary shared by history and cross-section queries.
    if as_of is not None:
        cutoff = _parse_utc_instant(as_of)
        out = out.loc[out["availableAt"] <= cutoff]

    if out.empty:
        return out

    date_col = "date" if "date" in out.columns else "datetime"
    date_keys = _to_date_str(_col_series(out, date_col))

    keep = pd.Series(True, index=out.index)
    for point, compare in ((date, "eq"), (start, "ge"), (end, "le")):
        if point is None:
            continue
        parsed = _parse_utc_instant(point)
        if len(str(point)) <= 10:
            observed, bound = date_keys, parsed.date().isoformat()
        else:
            observed = _parse_utc_series(_col_series(out, "eventAt" if "eventAt" in out else date_col))
            bound = parsed
        keep &= {"eq": observed.eq, "ge": observed.ge, "le": observed.le}[compare](bound)
    out = out.loc[keep]

    if out.empty:
        return out

    if field is not None:
        out = out.loc[out["field"] == field] if "field" in out else out.iloc[:0]

    if symbols is not None:
        allowed = set(symbols)
        if "instrument" in out.columns and "symbol" in out.columns:
            out = out.loc[out["instrument"].isin(allowed) | out["symbol"].isin(allowed)]
        elif "instrument" in out.columns:
            out = out.loc[out["instrument"].isin(allowed)]
        elif "symbol" in out.columns:
            out = out.loc[out["symbol"].isin(allowed)]
        else:
            out = out.iloc[:0]

    if order == "top" and "value" in out.columns:
        out = out.sort_values("value", ascending=False, na_position="last")
    elif order == "bottom" and "value" in out.columns:
        out = out.sort_values("value", ascending=True, na_position="last")
    elif order == "missing" and "value" in out.columns:
        out = out.loc[out["value"].isna()]

    return out.reset_index(drop=True)


class LibraryStore:
    """3-table global snapshot library repository (`items`, `versions`, `refs`)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.values_root = self.root / "values"
        self.values_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "library.sqlite3"
        self._lock = threading.RLock()
        self._conn = self._open_db()

    def _open_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS items (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL CHECK (kind IN ('signal', 'strategy_returns', 'allocation')),
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_version INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS versions (
                    id TEXT PRIMARY KEY,
                    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    object_id TEXT,
                    run_id TEXT,
                    workspace_id TEXT,
                    freeze_id TEXT,
                    source_kind TEXT NOT NULL,
                    currency TEXT,
                    calendar_id TEXT,
                    net_of_cost INTEGER,
                    meta TEXT NOT NULL,
                    values_path TEXT NOT NULL,
                    row_count INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    UNIQUE(item_id, version)
                );
                CREATE TABLE IF NOT EXISTS refs (
                    version_id TEXT NOT NULL REFERENCES versions(id),
                    owner_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    owner_kind TEXT NOT NULL,
                    owner_name TEXT NOT NULL,
                    binding_kind TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY(version_id, owner_id, binding_kind)
                );
                CREATE INDEX IF NOT EXISTS versions_item ON versions(item_id, version DESC);
                CREATE INDEX IF NOT EXISTS versions_run ON versions(run_id);
                CREATE INDEX IF NOT EXISTS refs_owner ON refs(owner_id);
                CREATE INDEX IF NOT EXISTS refs_workspace ON refs(workspace_id);
                """
            )
        return conn

    @contextmanager
    def enlist(self, db):
        """Share WorkRecords' transaction for reference and object changes."""
        with self._lock:
            db.execute("ATTACH DATABASE ? AS snapshots", (str(self.db_path),))
            standalone = self._conn
            self._conn = db
            try:
                yield
            finally:
                self._conn = standalone
                db.execute("DETACH DATABASE snapshots")

    @contextmanager
    def _write(self):
        with self._lock:
            if self._conn.in_transaction:
                yield
            else:
                with self._conn:
                    self._conn.execute("BEGIN IMMEDIATE")
                    yield

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def table_names(self) -> list[str]:
        """Return non-internal SQLite tables (used by governance/schema assertions)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        return [row["name"] for row in rows]

    # ── items & versions ────────────────────────────────────────────────────────

    def _item_dict(self, row: sqlite3.Row) -> dict:
        return {
            "itemId": row["id"],
            "name": row["name"],
            "kind": row["kind"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def _version_dict(self, row: sqlite3.Row) -> dict:
        return {
            "versionId": row["id"],
            "itemId": row["item_id"],
            "version": row["version"],
            "objectId": row["object_id"],
            "runId": row["run_id"],
            "workspaceId": row["workspace_id"],
            "freezeId": row["freeze_id"],
            "sourceKind": row["source_kind"],
            "currency": row["currency"],
            "calendarId": row["calendar_id"],
            "netOfCost": None if row["net_of_cost"] is None else bool(row["net_of_cost"]),
            "meta": json.loads(row["meta"]),
            "valuesPath": row["values_path"],
            "rowCount": row["row_count"],
            "createdAt": row["created_at"],
        }

    def get_item(self, *, item_id: str | None = None, name: str | None = None) -> dict | None:
        with self._lock:
            if item_id is not None:
                row = self._conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            elif name is not None:
                row = self._conn.execute("SELECT * FROM items WHERE name=?", (name,)).fetchone()
            else:
                return None
        return self._item_dict(row) if row is not None else None

    def list_items(self, *, kind: str | None = None, query: str | None = None) -> list[dict]:
        sql = "SELECT * FROM items"
        params: list = []
        clauses: list[str] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if query:
            clauses.append("LOWER(name) LIKE ?")
            params.append(f"%{query.strip().lower()}%")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, name ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._item_dict(r) for r in rows]

    def get_version(self, version_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
        return self._version_dict(row) if row is not None else None

    def get_version_by_item(self, item_id: str, version: int | None = None) -> dict | None:
        with self._lock:
            if version is None:
                row = self._conn.execute(
                    "SELECT * FROM versions WHERE item_id=? ORDER BY version DESC LIMIT 1", (item_id,)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM versions WHERE item_id=? AND version=?", (item_id, version)
                ).fetchone()
        return self._version_dict(row) if row is not None else None

    def list_versions(self, item_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM versions WHERE item_id=? ORDER BY version DESC", (item_id,)
            ).fetchall()
        return [self._version_dict(r) for r in rows]

    def versions_for_run(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM versions WHERE run_id=? ORDER BY created_at DESC", (run_id,)
            ).fetchall()
        return [self._version_dict(r) for r in rows]

    def versions_for_object(self, object_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM versions WHERE object_id=? ORDER BY version DESC, created_at DESC", (object_id,)
            ).fetchall()
        return [self._version_dict(r) for r in rows]

    def published_request(self, request):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM versions WHERE json_extract(meta,'$.publication.key')=?", (request["key"],)
            ).fetchone()
        if row is None:
            return None
        version = self._version_dict(row)
        if version["meta"]["publication"] != request:
            raise ContractError("conflict", t("This publication request was already used for different inputs."))
        return version

    def publish_version(
        self,
        *,
        kind: str,
        name: str | None = None,
        item_id: str | None = None,
        values: pd.DataFrame,
        source_kind: str,
        object_id: str | None = None,
        run_id: str | None = None,
        workspace_id: str | None = None,
        freeze_id: str | None = None,
        currency: str | None = None,
        calendar_id: str | None = None,
        net_of_cost: bool | None = None,
        meta: dict | None = None,
        source_dir: Path | None = None,
        report: dict | None = None,
    ) -> tuple[dict, dict]:
        """Atomically create a new immutable snapshot version ``v(N+1)``."""
        if kind not in SNAPSHOT_KINDS:
            raise ContractError("invalid_input", t("Unsupported snapshot kind: {kind}", kind=kind))
        if "availableAt" not in values.columns:
            raise ContractError("invalid_input", t("Snapshot values require an availableAt column."))

        if kind == "strategy_returns" and (not currency or not calendar_id or net_of_cost is None):
            raise ContractError("invalid_input", t("Strategy returns require currency, calendar and cost information."))
        if values.empty or "value" not in values or not ({"date", "datetime"} & set(values)):
            raise ContractError("invalid_input", t("Cannot publish an empty or incomplete snapshot."))
        dates = _to_date_str(_col_series(values, "date" if "date" in values else "datetime"))
        normalized = values.copy()
        avail_col = _parse_utc_series(_col_series(normalized, "availableAt"))
        normalized["availableAt"] = avail_col
        if bool(avail_col.isna().any()) or bool(dates.isna().any()):
            raise ContractError("invalid_input", t("Snapshot values require an availableAt column."))
        now = int(time.time() * 1000)
        request = PUBLICATION.get()
        if request:
            meta = {**(meta or {}), "publication": request}
        version_id = f"sv_{uuid4().hex[:16]}"
        version_dir = self.values_root / version_id
        version_dir.mkdir(parents=True, exist_ok=True)
        values_file = version_dir / "values.parquet"

        try:
            pq.write_table(pa.Table.from_pandas(normalized, preserve_index=False), values_file)
            with values_file.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            meta = {**(meta or {}), "start": dates.min(), "end": dates.max(), "sha256": checksum,
                    "unit": {"signal": "score", "strategy_returns": "return", "allocation": "weight"}[kind]}
            execution = meta.get("execution")
            if execution:
                if source_dir is None:
                    raise ContractError("invalid_input", t("The project files for this run are no longer available."))
                from .project_snapshots import capture, common_identity

                capture(source_dir, version_dir / "source", execution["sourceIdentity"])
                capture(source_dir.parent / "common", version_dir / "common",
                        common_identity(execution["commonCodeSnapshot"]))
            elif source_dir is not None and source_dir.is_dir():
                shutil.copytree(source_dir, version_dir / "source")
            if report is not None:
                (version_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

            with self._write():
                if item_id is not None:
                    item_row = self._conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
                    if item_row is None:
                        raise ContractError("not_found", t("Library item {item_id} does not exist.", item_id=item_id))
                    if item_row["kind"] != kind:
                        raise ContractError(
                            "conflict",
                            t("Library item {name} has kind {existing}, not {asked}.", name=item_row["name"], existing=item_row["kind"], asked=kind),
                        )
                    target_item_id = item_row["id"]
                    self._conn.execute("UPDATE items SET updated_at=? WHERE id=?", (now, target_item_id))
                else:
                    clean = (name or "").strip()
                    if not clean or len(clean) > 120:
                        raise ContractError("invalid_input", t("Choose a snapshot name of 1 to 120 characters."))
                    existing = self._conn.execute("SELECT * FROM items WHERE name=?", (clean,)).fetchone()
                    if existing is not None:
                        if existing["kind"] != kind:
                            raise ContractError(
                                "conflict",
                                t("Library item {name} already exists with kind {existing}.", name=clean, existing=existing["kind"]),
                            )
                        target_item_id = existing["id"]
                        self._conn.execute("UPDATE items SET updated_at=? WHERE id=?", (now, target_item_id))
                    else:
                        target_item_id = f"si_{uuid4().hex[:12]}"
                        self._conn.execute(
                            "INSERT INTO items(id, name, kind, created_at, updated_at) VALUES (?,?,?,?,?)",
                            (target_item_id, clean, kind, now, now),
                        )

                next_version = self._conn.execute(
                    "UPDATE items SET last_version=last_version+1 WHERE id=? RETURNING last_version", (target_item_id,)
                ).fetchone()[0]
                self._conn.execute(
                    "INSERT INTO versions(id, item_id, version, object_id, run_id, workspace_id, freeze_id, source_kind, "
                    "currency, calendar_id, net_of_cost, meta, values_path, row_count, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        version_id,
                        target_item_id,
                        next_version,
                        object_id,
                        run_id,
                        workspace_id,
                        freeze_id,
                        source_kind,
                        currency,
                        calendar_id,
                        None if net_of_cost is None else (1 if net_of_cost else 0),
                        json.dumps(meta or {}, ensure_ascii=False, sort_keys=True),
                        str(values_file),
                        int(len(normalized)),
                        now,
                    ),
                )
                item_out = self._item_dict(self._conn.execute("SELECT * FROM items WHERE id=?", (target_item_id,)).fetchone())
                if execution:
                    self.sync_owner_refs(owner_id=version_id, owner_kind="snapshot", workspace_id="",
                                         owner_name=item_out["name"], bindings=execution["bindings"])
                ver_out = self._version_dict(self._conn.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone())
            return item_out, ver_out
        except BaseException:
            shutil.rmtree(version_dir, ignore_errors=True)
            raise

    def require_kind(self, version_id, expected):
        version = self.get_version(version_id)
        if not version:
            raise ContractError("not_found", t("Snapshot version {version_id} does not exist.", version_id=version_id))
        item = self.get_item(item_id=version["itemId"])
        if item is None:
            raise ContractError("not_found", t("Snapshot item does not exist."))
        if item["kind"] not in expected:
            raise ContractError("invalid_input", t("Snapshot {name} is incompatible with this input.", name=item["name"]))
        if item["kind"] == "strategy_returns" and not (
                version["currency"] and version["calendarId"] and version["netOfCost"] is not None):
            raise ContractError("invalid_input", t("Strategy returns require currency, calendar and cost information."))
        return item, version

    def read_values_frame(self, version_id: str) -> pd.DataFrame:
        version = self.get_version(version_id)
        if version is None:
            raise ContractError("not_found", t("Snapshot version {version_id} does not exist.", version_id=version_id))
        path = Path(version["valuesPath"])
        if not path.is_file():
            raise ContractError("not_found", t("Snapshot values file for {version_id} is missing.", version_id=version_id))
        if checksum := version["meta"].get("sha256"):
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                    raise ContractError("conflict", t("Snapshot values have changed on disk."))
        return pd.read_parquet(path)

    def release_run_refs(self, version_id: str):
        with self._write():
            self._conn.execute("DELETE FROM refs WHERE version_id=? AND owner_kind='run'", (version_id,))

    def cleanup_orphaned_values(self) -> list[str]:
        """Remove unrecorded ``values/sv_*`` directories left behind by interrupted or cancelled publishes."""
        removed: list[str] = []
        with self._lock:
            live_ids = {row["id"] for row in self._conn.execute("SELECT id FROM versions").fetchall()}
            if not self.values_root.is_dir():
                return removed
            for child in list(self.values_root.iterdir()):
                if child.is_dir() and child.name.startswith("sv_") and child.name not in live_ids:
                    shutil.rmtree(child, ignore_errors=True)
                    removed.append(child.name)
        return removed

    def release_interrupted_tasks(self):
        """No worker from the previous Host can still own a transient library reference."""
        with self._write():
            self._conn.execute("DELETE FROM refs WHERE owner_kind='run_pending'")
        self.cleanup_orphaned_values()

    def delete_version(self, version_id: str, *, remove_files: bool = True) -> dict:
        """Physically delete a version only when ZERO refs exist across ALL workspaces."""
        with self._write():
            version = self.get_version(version_id)
            if version is None:
                raise ContractError("not_found", t("Snapshot version {version_id} does not exist.", version_id=version_id))
            active_refs = self.version_refs(version_id)
            if active_refs:
                raise ContractError(
                    "conflict",
                    t("This snapshot version is still referenced by {count} object(s); switch or remove those references first.", count=len(active_refs)),
                    {"refs": active_refs},
                )
            self.delete_owner_refs(version_id)
            self._conn.execute("DELETE FROM versions WHERE id=?", (version_id,))
            left = self._conn.execute(
                "SELECT COUNT(*) AS c FROM versions WHERE item_id=?", (version["itemId"],)
            ).fetchone()["c"]
            item_deleted = False
            if int(left) == 0:
                self._conn.execute("DELETE FROM items WHERE id=?", (version["itemId"],))
                item_deleted = True
        if remove_files:
            shutil.rmtree(self.values_root / version_id)
        return {"versionId": version_id, "itemId": version["itemId"], "deleted": True, "itemDeleted": item_deleted}

    # ── refs ────────────────────────────────────────────────────────────────────

    def missing_versions(self, version_ids: list[str]) -> list[str]:
        unique = sorted({vid for vid in version_ids if vid})
        if not unique:
            return []
        placeholders = ",".join("?" for _ in unique)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT id FROM versions WHERE id IN ({placeholders})", unique
            ).fetchall()
        present = {row["id"] for row in rows}
        return [vid for vid in unique if vid not in present]

    def sync_owner_refs(
        self,
        *,
        owner_id: str,
        workspace_id: str,
        owner_kind: str,
        owner_name: str,
        bindings: list[tuple[str, str]],
    ) -> list[dict]:
        """Replace all ``refs`` rows owned by ``owner_id`` with ``[(version_id, binding_kind), ...]``."""
        with self._write():
            missing = self.missing_versions([vid for vid, _ in bindings])
            if missing:
                raise ContractError(
                    "conflict",
                    t("Referenced snapshot version(s) no longer exist: {ids}", ids=", ".join(missing)),
                    {"missingVersionIds": missing},
                )
            now = int(time.time() * 1000)
            deduped = list(dict.fromkeys((vid, bkind) for vid, bkind in bindings if vid))
            self._conn.execute("DELETE FROM refs WHERE owner_id=?", (owner_id,))
            for vid, bkind in deduped:
                self._conn.execute(
                    "INSERT INTO refs(version_id, owner_id, workspace_id, owner_kind, owner_name, binding_kind, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (vid, owner_id, workspace_id, owner_kind, owner_name, bkind, now),
                )
            return self.owner_refs(owner_id)

    def delete_owner_refs(self, owner_id: str) -> list[dict]:
        with self._write():
            previous = self.owner_refs(owner_id)
            self._conn.execute("DELETE FROM refs WHERE owner_id=?", (owner_id,))
        return previous

    def delete_workspace_refs(self, workspace_id: str) -> int:
        """Delete only this workspace's refs; never delete global snapshots referenced elsewhere."""
        with self._write():
            cursor = self._conn.execute("DELETE FROM refs WHERE workspace_id=?", (workspace_id,))
        return int(cursor.rowcount)

    def copy_workspace_refs(self, from_workspace: str, to_workspace: str, owner_id_map: dict[str, str]) -> int:
        """Copy refs for copied objects into ``to_workspace``."""
        if not owner_id_map:
            return 0
        now = int(time.time() * 1000)
        copied = 0
        with self._write():
            rows = self._conn.execute(
                "SELECT version_id, owner_id, owner_kind, owner_name, binding_kind FROM refs WHERE workspace_id=? AND owner_kind != 'run_pending'",
                (from_workspace,),
            ).fetchall()
            for row in rows:
                new_owner = owner_id_map.get(row["owner_id"])
                if not new_owner:
                    continue
                self._conn.execute(
                    "INSERT OR REPLACE INTO refs(version_id, owner_id, workspace_id, owner_kind, owner_name, binding_kind, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (row["version_id"], new_owner, to_workspace, row["owner_kind"], row["owner_name"], row["binding_kind"], now),
                )
                copied += 1
        return copied

    def owner_refs(self, owner_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.version_id, r.owner_id, r.workspace_id, r.owner_kind, r.owner_name, r.binding_kind, "
                "v.item_id, v.version, i.name AS item_name, i.kind AS item_kind, "
                "newest.id AS latest_id, newest.version AS latest_version "
                "FROM refs r JOIN versions v ON v.id=r.version_id JOIN items i ON i.id=v.item_id "
                "JOIN versions newest ON newest.id=(SELECT id FROM versions WHERE item_id=i.id ORDER BY version DESC LIMIT 1) "
                "WHERE r.owner_id=? ORDER BY r.binding_kind, i.name",
                (owner_id,),
            ).fetchall()
        return [
            {
                "versionId": row["version_id"],
                "itemId": row["item_id"],
                "itemName": row["item_name"],
                "itemKind": row["item_kind"],
                "latestVersionId": row["latest_id"],
                "latestVersion": row["latest_version"],
                "version": row["version"],
                "ownerId": row["owner_id"],
                "workspaceId": row["workspace_id"],
                "ownerKind": row["owner_kind"],
                "ownerName": row["owner_name"],
                "bindingKind": row["binding_kind"],
            }
            for row in rows
        ]

    def version_refs(self, version_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT version_id, owner_id, workspace_id, owner_kind, owner_name, binding_kind "
                "FROM refs WHERE version_id=? ORDER BY workspace_id, owner_name",
                (version_id,),
            ).fetchall()
        return [
            {
                "versionId": row["version_id"],
                "ownerId": row["owner_id"],
                "workspaceId": row["workspace_id"],
                "ownerKind": row["owner_kind"],
                "ownerName": row["owner_name"],
                "bindingKind": row["binding_kind"],
            }
            for row in rows
        ]

    def item_refs(self, item_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.version_id, v.version, r.owner_id, r.workspace_id, r.owner_kind, r.owner_name, r.binding_kind "
                "FROM refs r JOIN versions v ON v.id=r.version_id "
                "WHERE v.item_id=? ORDER BY v.version DESC, r.owner_name",
                (item_id,),
            ).fetchall()
        return [
            {
                "versionId": row["version_id"],
                "version": row["version"],
                "ownerId": row["owner_id"],
                "workspaceId": row["workspace_id"],
                "ownerKind": row["owner_kind"],
                "ownerName": row["owner_name"],
                "bindingKind": row["binding_kind"],
            }
            for row in rows
        ]
