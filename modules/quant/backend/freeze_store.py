"""Immutable Quant manifests. Content-addressed blocks are linked into each frozen directory."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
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


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _column_to_ms(series: pd.Series) -> np.ndarray:
    """Normalize an Arrow/pandas timestamp, ISO string, or epoch integer column (ns or ms) to int64 milliseconds."""
    if (
        pd.api.types.is_datetime64_any_dtype(series)
        or pd.api.types.is_string_dtype(series)
        or pd.api.types.is_object_dtype(series)
    ):
        ns = pd.to_datetime(series, utc=True).dt.as_unit("ns").astype("int64").to_numpy(dtype=np.int64, copy=False)
        return ns // 1_000_000
    arr = series.to_numpy(dtype=np.int64, copy=False)
    if arr.size and int(np.max(np.abs(arr))) > 10**14:
        return arr // 1_000_000
    return arr


def compute_membership_mask(frame: pd.DataFrame, intervals: list[dict[str, Any]]) -> np.ndarray:
    """Compute point-in-time index membership boolean mask (strictly causal on ``knownAt``)."""
    from .public_settings import milliseconds

    days = frame["sessionDate"].to_numpy()
    closes = frame["closeAt"].to_numpy()
    mask = np.zeros(len(frame), dtype=bool)
    for row in intervals:
        active = (days >= row["start"]) & (closes >= milliseconds(row["knownAt"]))
        if row.get("end") is not None:
            active &= days <= row["end"]
        mask |= active
    return mask


def _apply_info_membership_to_frame(frame: pd.DataFrame, info: dict[str, Any]) -> pd.DataFrame:
    """Materialize historical PIT index ``isMember`` onto sub-minute stream bars identically to standard bar freezes."""
    members = info.get("members")
    if frame.empty or not isinstance(members, dict):
        return frame
    requested_index = (info.get("requested") or {}).get("index")
    if isinstance(requested_index, dict) and requested_index.get("at"):
        return frame
    rows = members.get("rows")
    if not rows:
        return frame
    by_iid: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        iid = row.get("instrumentId")
        if iid:
            by_iid.setdefault(str(iid), []).append(row)
    iids = frame["instrumentId"].astype(str)
    unique_iids = iids.unique().tolist()
    if len(unique_iids) == 1:
        frame["isMember"] = compute_membership_mask(frame, by_iid.get(unique_iids[0], []))
        return frame
    mask = np.zeros(len(frame), dtype=bool)
    for iid in unique_iids:
        sel = (iids == iid).to_numpy()
        if np.any(sel):
            mask[sel] = compute_membership_mask(frame.loc[sel], by_iid.get(iid, []))
    frame["isMember"] = mask
    return frame


def _timeframe_step_ms(timeframe: str | None) -> int:
    """Resolve exact bar duration in milliseconds via ``vocabulary.identity.timeframe_ms``."""
    if timeframe:
        from vocabulary.identity import timeframe_ms

        try:
            ms_val = timeframe_ms(str(timeframe), approximate_calendar=True)
            if ms_val > 0:
                return int(ms_val)
        except ValueError:
            pass
    return 1_000


def apply_adjustment_factors(
    frame: pd.DataFrame,
    factors: list[dict[str, Any]],
    *,
    freeze_end_date: str | None = None,
    freeze_end_ms: int | None = None,
) -> None:
    """Apply known, effective corporate-action adjustment factors onto ``mp`` and ``mv`` columns.

    When ``freeze_end_date`` / ``freeze_end_ms`` are supplied (e.g. reading a sliced viewport of
    sub-minute partitions), actions effective later within the same freeze still adjust earlier bars
    so backward-adjusted coordinates stay bit-for-bit identical to a full-window read.
    """
    if frame.empty or not factors:
        return
    from .public_settings import milliseconds

    days = frame["sessionDate"].to_numpy()
    closes = frame["closeAt"].to_numpy()
    eff_end_date = freeze_end_date if freeze_end_date is not None else str(days[-1])
    eff_end_ms = freeze_end_ms if freeze_end_ms is not None else int(closes[-1])
    mp = np.ones(len(days), dtype=np.float64)
    mv = np.ones(len(days), dtype=np.float64)
    for row in factors:
        split = float(row["splitFactor"])
        price = float(row["dividendFactor"])
        if not (np.isfinite(split) and split > 0 and np.isfinite(price) and price > 0):
            raise ContractError(
                "invalid_input",
                t("Invalid corporate action adjustment factor on {date}.", date=row["exDate"]),
            )
        known_ms = milliseconds(row["knownAt"]) if row.get("knownAt") is not None else 0
        if str(row["exDate"]) > eff_end_date or known_ms > eff_end_ms:
            continue
        before = (days < row["exDate"]) | (closes < known_ms)
        if np.any(before):
            mp[before] *= price / split
            mv[before] /= split
    frame["mp"] = mp
    frame["mv"] = mv


def _normalize_stream_bar_part(
    raw: pd.DataFrame,
    part_iid: str,
    inst_by_id: dict[str, dict[str, Any]],
    clocks: dict[str, Any],
    *,
    timeframe: str | None = None,
) -> pd.DataFrame:
    """Convert one raw Market sub-minute bar Parquet partition into the canonical Quant bar schema."""
    from .research_data import labels_of

    open_ms = _column_to_ms(raw["time"])
    close_col = "close_time" if "close_time" in raw.columns else ("closeTime" if "closeTime" in raw.columns else None)
    close_ms = _column_to_ms(raw[close_col]) if close_col else (open_ms + _timeframe_step_ms(timeframe))
    known_ms = _column_to_ms(raw["knownAt"]) if "knownAt" in raw.columns else close_ms

    if "instrumentId" in raw.columns:
        iids = raw["instrumentId"].astype(str)
        cols_series = iids.map(lambda k: (inst_by_id.get(k) or {}).get("column") or k)
        inst_meta = inst_by_id.get(str(iids.iat[0])) or inst_by_id.get(part_iid) or {}
    else:
        inst_meta = inst_by_id.get(part_iid) or {}
        col_label = inst_meta.get("column") or inst_meta.get("displaySymbol") or inst_meta.get("symbol") or part_iid
        iids = pd.Series([part_iid] * len(raw), dtype="object")
        cols_series = pd.Series([col_label] * len(raw), dtype="object")

    cal_info = clocks.get(inst_meta.get("calendarId") or "") or {}
    tz = inst_meta.get("timezone") or cal_info.get("timezone") or "UTC"
    day_start = inst_meta.get("dayStart") or cal_info.get("dayStart") or "00:00"
    dates_ms = labels_of(pd.Series(open_ms), "1d", tz, day_start)
    session_dates = pd.to_datetime(dates_ms, unit="ms").dt.strftime("%Y-%m-%d").to_numpy()

    out_cols: dict[str, Any] = {
        "time": open_ms,
        "openAt": open_ms,
        "closeAt": close_ms,
        "knownAt": known_ms,
        "sessionDate": session_dates,
        "label": open_ms,
        "instrumentId": iids.to_numpy(),
        "column": cols_series.to_numpy(),
        "open": raw["open"].to_numpy(dtype=np.float64, copy=False),
        "high": raw["high"].to_numpy(dtype=np.float64, copy=False),
        "low": raw["low"].to_numpy(dtype=np.float64, copy=False),
        "close": raw["close"].to_numpy(dtype=np.float64, copy=False),
        "volume": raw["volume"].to_numpy(dtype=np.float64, copy=False),
        "turnover": raw["turnover"].to_numpy(dtype=np.float64, copy=False) if "turnover" in raw.columns else np.full(len(raw), np.nan),
        "mp": np.ones(len(raw), dtype=np.float64),
        "mv": np.ones(len(raw), dtype=np.float64),
    }
    for opt in ("buyVolume", "sellVolume", "delta", "spread"):
        if opt in raw.columns:
            out_cols[opt] = raw[opt].to_numpy(dtype=np.float64, copy=False)
    return pd.DataFrame(out_cols)


def _freeze_end_bounds_for_stream(info: dict[str, Any], parts: list[dict[str, Any]]) -> tuple[str | None, int | None]:
    end_date = info.get("end") or (info.get("coverage") or {}).get("end")
    end_ns_vals = [int(p["endNs"]) for p in parts if p.get("endNs")]
    step_ms = _timeframe_step_ms(info.get("timeframe"))
    end_ms = (max(end_ns_vals) // 1_000_000 + step_ms) if end_ns_vals else None
    if end_date is None and end_ms is not None:
        end_date = pd.Timestamp(end_ms, unit="ms", tz="UTC").strftime("%Y-%m-%d")
    return (str(end_date)[:10] if end_date else None), end_ms


def _apply_info_factors_to_frame(
    frame: pd.DataFrame,
    info: dict[str, Any],
    *,
    freeze_end_date: str | None = None,
    freeze_end_ms: int | None = None,
) -> pd.DataFrame:
    factors_map = info.get("factors") or {}
    if frame.empty or not factors_map:
        return frame
    iids = frame["instrumentId"].unique().tolist()
    if len(iids) == 1:
        rows = factors_map.get(str(iids[0]))
        if rows:
            apply_adjustment_factors(frame, rows, freeze_end_date=freeze_end_date, freeze_end_ms=freeze_end_ms)
        return frame
    chunks: list[pd.DataFrame] = []
    for iid in iids:
        sub = frame[frame["instrumentId"] == iid].copy()
        rows = factors_map.get(str(iid))
        if rows:
            apply_adjustment_factors(sub, rows, freeze_end_date=freeze_end_date, freeze_end_ms=freeze_end_ms)
        chunks.append(sub)
    return pd.concat(chunks, ignore_index=True).sort_values(["label", "column"], ignore_index=True)


def _select_stream_bar_parts(
    all_parts: list[dict[str, Any]],
    instrument_id: str | None,
    from_ms: int | None,
    to_ms: int | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    inst_parts = [p for p in all_parts if instrument_id is None or p.get("instrumentId") == instrument_id]
    if not inst_parts:
        return [], []
    from_ns = int(from_ms) * 1_000_000 if from_ms is not None else None
    to_ns = int(to_ms) * 1_000_000 if to_ms is not None else None
    selected: list[dict[str, Any]] = []
    for part in inst_parts:
        p_start = part.get("startNs")
        p_end = part.get("endNs")
        if p_start is not None and p_end is not None and int(p_end) >= int(p_start):
            if (from_ns is not None and int(p_end) < from_ns) or (to_ns is not None and int(p_start) > to_ns):
                continue
        selected.append(part)
    return inst_parts, selected


def _materialize_stream_bars(
    root: Path,
    info: dict[str, Any],
    *,
    instrument_id: str | None = None,
    from_ms: int | None = None,
    to_ms: int | None = None,
) -> pd.DataFrame:
    """Materialize v3 ``streams['bars']`` sub-minute Parquet partitions with optional range pruning & factors."""
    all_parts = list((info.get("streams") or {}).get("bars") or ())
    inst_parts, selected_parts = _select_stream_bar_parts(all_parts, instrument_id, from_ms, to_ms)
    if not selected_parts:
        return pd.DataFrame()

    inst_by_id = {
        str(inst["instrumentId"]): inst
        for inst in (info.get("instruments") or ())
        if isinstance(inst, dict) and inst.get("instrumentId")
    }
    clocks = info.get("calendars") or {}
    default_tf = info.get("timeframe")
    frames = [
        _normalize_stream_bar_part(
            raw,
            str(part.get("instrumentId") or ""),
            inst_by_id,
            clocks,
            timeframe=part.get("timeframe") or default_tf,
        )
        for part in selected_parts
        if not (raw := pq.read_table(root / part["file"]).to_pandas()).empty
    ]
    if not frames:
        return pd.DataFrame()
    merged = (
        pd.concat(frames, ignore_index=True)
        .drop_duplicates(subset=["label", "column"], keep="last")
        .sort_values(["label", "column"], ignore_index=True)
    )
    if from_ms is not None:
        merged = merged[merged["time"] >= int(from_ms)]
    if to_ms is not None:
        merged = merged[merged["time"] <= int(to_ms)]
    merged = merged.reset_index(drop=True)
    if merged.empty:
        return merged
    has_slice = from_ms is not None or to_ms is not None
    end_date, end_ms = _freeze_end_bounds_for_stream(info, inst_parts) if has_slice else (None, None)
    merged = _apply_info_factors_to_frame(merged, info, freeze_end_date=end_date, freeze_end_ms=end_ms)
    return _apply_info_membership_to_frame(merged, info)


def _check_file(path: Path, expected: str) -> None:
    if _file_digest(path) != expected:
        raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=path.name))


def _check_file_metadata(path: Path, expected_bytes: int) -> None:
    """Fast O(1) read-time metadata check without re-hashing multi-GB immutable blocks."""
    stat = path.stat()
    if stat.st_size != int(expected_bytes):
        raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=path.name))


def _link_or_copy(src: Path, dst: Path) -> None:
    """Hardlink ``src`` to ``dst`` when on the same volume, falling back to an atomic copy."""
    try:
        os.link(src, dst)
    except OSError:
        tmp = dst.parent / f".copy-{uuid4().hex}.tmp"
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)


def _iter_manifest_parts(manifest: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield from manifest.get("partitions") or ()
    yield from (manifest.get("extras") or {}).values()
    streams = manifest.get("streams") or {}
    if isinstance(streams, dict):
        for entries in streams.values():
            if isinstance(entries, list):
                yield from entries
            elif isinstance(entries, dict):
                for sub in entries.values():
                    if isinstance(sub, list):
                        yield from sub
                    elif isinstance(sub, dict) and "file" in sub:
                        yield sub


_VOLATILE_META_KEYS = frozenset({"fetchedAt", "asOf", "retrievedAt"})


def strip_volatile_meta(value: Any) -> Any:
    """Recursively strip volatile request/fetch timestamps so manifest ``keyHash`` stays deterministic."""
    if isinstance(value, dict):
        return {k: strip_volatile_meta(v) for k, v in value.items() if k not in _VOLATILE_META_KEYS}
    if isinstance(value, list):
        return [strip_volatile_meta(item) for item in value]
    return value


def _sanitize_manifest_info(info: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(info, dict):
        return info
    revs = info.get("revisions")
    if not isinstance(revs, dict):
        return info
    return {**info, "revisions": strip_volatile_meta(revs)}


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
        _link_or_copy(block, stage / name)
        return {"file": name, "sha256": checksum, "bytes": len(data)}

    def ingest_block(
        self,
        src_path: Path | str,
        *,
        expected_sha256: str | None = None,
        expected_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Atomically ingest a file into ``blocks/<sha256>`` under ``self._guard`` with a single SHA-256 pass."""
        src = Path(src_path)
        size = src.stat().st_size
        if expected_bytes is not None and size != int(expected_bytes):
            raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=src.name))
        checksum = _file_digest(src)
        if expected_sha256 is not None and checksum != expected_sha256:
            raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=src.name))
        with self._guard:
            block = self.blocks / checksum
            if block.exists():
                _check_file_metadata(block, size)
                with contextlib.suppress(OSError):
                    os.utime(block, None)
            else:
                _link_or_copy(src, block)
        return {"path": str(block), "sha256": checksum, "bytes": size}

    def link_file_block(
        self,
        stage: Path,
        name: str,
        src_path: Path | str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Link an immutable file into ``blocks/<sha256>`` and ``stage/name``, skipping re-hash if already ingested."""
        src = Path(src_path)
        size = src.stat().st_size
        already_in_blocks = (
            expected_sha256 is not None
            and src.name == expected_sha256
            and src.parent.resolve() == self.blocks.resolve()
        )
        if already_in_blocks:
            checksum = expected_sha256
            block = src
            _check_file_metadata(block, size)
        else:
            checksum = _file_digest(src)
            if expected_sha256 is not None and checksum != expected_sha256:
                raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=src.name))
            block = self.blocks / checksum
            if block.exists():
                _check_file_metadata(block, size)
            else:
                _link_or_copy(src, block)
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy(block, target)
        return {"file": name, "sha256": checksum, "bytes": size}

    def _stage_bars_parts(self, stage: Path, bars: pd.DataFrame | None) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        if bars is None or bars.empty:
            return parts
        years = pd.to_datetime(bars["time"], unit="ms", utc=True).dt.year
        groups = bars.groupby(["instrumentId", years], sort=False).indices.items()
        table = pa.Table.from_pandas(bars, preserve_index=False)
        for (iid, year), indices in groups:
            sink = pa.BufferOutputStream()
            contiguous = indices[-1] - indices[0] + 1 == len(indices)
            part_table = table.slice(int(indices[0]), len(indices)) if contiguous else table.take(indices)
            pq.write_table(part_table, sink)
            part = self._link(stage, f"bars-{len(parts)}.parquet", sink.getvalue().to_pybytes())
            parts.append({**part, "instrumentId": iid, "year": int(year), "count": len(indices)})
        return parts

    def _stage_extras(self, stage: Path, extras: dict[str, Any] | None) -> dict[str, Any]:
        extra_files: dict[str, Any] = {}
        for kind, value in (extras or {}).items():
            if isinstance(value, dict) and value.get("__parquet_extra__"):
                if "bytes" in value:
                    linked = self._link(stage, f"{kind}.parquet", value["bytes"])
                else:
                    linked = self.link_file_block(
                        stage,
                        f"{kind}.parquet",
                        value["srcPath"],
                        expected_sha256=value.get("sha256"),
                    )
                extra_meta = strip_volatile_meta(dict(value.get("meta") or {}))
                extra_files[kind] = {**linked, "format": "parquet", **extra_meta}
            else:
                extra_files[kind] = self._link(stage, kind + ".json", encoded(value))
        return extra_files

    def write_freeze(
        self, *, fingerprint_payload: dict, timeframe: str, start_date: str | None, end_date: str | None,
        bars: pd.DataFrame, info: dict, extras: dict | None = None, export: bool = False,
    ) -> dict:
        """A manifest is visible only once every referenced part has been committed."""
        stage = self.root / f".staging-{uuid4().hex}"
        with self._guard:
            stage.mkdir()
            try:
                parts = self._stage_bars_parts(stage, bars)
                extra_files = self._stage_extras(stage, extras)
                clean_info = _sanitize_manifest_info(info)
                manifest = {**clean_info, "schemaVersion": 2, "timeUnit": "ms", "requested": fingerprint_payload,
                            "timeframe": timeframe, "start": start_date, "end": end_date,
                            "panelRows": int(bars["label"].nunique()) if not bars.empty else 0,
                            "partitions": parts, "extras": extra_files}
                return self._commit_stage(stage, manifest, timeframe=timeframe, start_date=start_date,
                                          end_date=end_date, bars=bars, export=export, verify_checksums=True)
            finally:
                if stage.exists():
                    _remove_tree_safe(stage)

    def write_freeze_v3(
        self,
        *,
        fingerprint_payload: dict[str, Any],
        timeframe: str,
        start_date: str | None,
        end_date: str | None,
        bars: pd.DataFrame | None = None,
        info: dict[str, Any],
        extras: dict[str, Any] | None = None,
        streams: dict[str, list[dict[str, Any]]] | None = None,
        time_unit: str = "ns",
        export: bool = False,
    ) -> dict[str, Any]:
        """Write a schemaVersion=3 multi-stream freeze with direct hardlinked Parquet blocks."""
        stage = self.root / f".staging-{uuid4().hex}"
        with self._guard:
            stage.mkdir()
            try:
                parts = self._stage_bars_parts(stage, bars)
                extra_files = self._stage_extras(stage, extras)
                linked_streams: dict[str, list[dict[str, Any]]] = {}
                total_stream_rows = 0
                for stream_kind, items in sorted((streams or {}).items()):
                    if not items:
                        continue
                    linked_list: list[dict[str, Any]] = []
                    for idx, item in enumerate(items):
                        src_path = Path(item["srcPath"])
                        safe_kind = re.sub(r"[^A-Za-z0-9_-]+", "_", str(stream_kind))
                        name = f"stream-{safe_kind}-{idx}.parquet"
                        linked = self.link_file_block(
                            stage,
                            name,
                            src_path,
                            expected_sha256=item.get("sha256"),
                        )
                        rows = int(item.get("rows") or 0)
                        total_stream_rows += rows
                        entry: dict[str, Any] = {
                            **linked,
                            "instrumentId": item.get("instrumentId"),
                            "kind": item.get("kind") or stream_kind,
                            "rows": rows,
                            "startNs": item.get("startNs"),
                            "endNs": item.get("endNs"),
                            "timeUnit": item.get("timeUnit") or time_unit,
                        }
                        if item.get("timeframe") is not None:
                            entry["timeframe"] = item["timeframe"]
                        if item.get("label") is not None:
                            entry["label"] = item["label"]
                        linked_list.append(entry)
                    linked_streams[stream_kind] = linked_list

                panel_rows = (
                    int(bars["label"].nunique())
                    if bars is not None and not bars.empty and "label" in bars.columns
                    else total_stream_rows
                )
                clean_info = _sanitize_manifest_info(info)
                manifest = {
                    **clean_info,
                    "schemaVersion": 3,
                    "timeUnit": time_unit,
                    "requested": fingerprint_payload,
                    "timeframe": timeframe,
                    "start": start_date,
                    "end": end_date,
                    "panelRows": panel_rows,
                    "partitions": parts,
                    "extras": extra_files,
                    "streams": linked_streams,
                }
                return self._commit_stage(
                    stage,
                    manifest,
                    timeframe=timeframe,
                    start_date=start_date,
                    end_date=end_date,
                    bars=bars if bars is not None else pd.DataFrame(),
                    export=export,
                    verify_checksums=False,
                )
            finally:
                if stage.exists():
                    _remove_tree_safe(stage)

    def _commit_stage(
        self,
        stage: Path,
        manifest: dict[str, Any],
        *,
        timeframe: str,
        start_date: str | None,
        end_date: str | None,
        bars: pd.DataFrame,
        export: bool,
        verify_checksums: bool,
    ) -> dict[str, Any]:
        key = digest(encoded(manifest))
        fid = "frz_" + key[:32]
        manifest["freezeId"] = fid
        target = self.freeze_dir(fid)
        raw = encoded(manifest)
        (stage / "info.json").write_bytes(raw)
        if target.exists():
            self._verify_manifest(fid, manifest, verify_checksums=verify_checksums)
        else:
            if export and len(manifest.get("partitions") or []) > 1 and not bars.empty:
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

    def _verify_manifest(self, fid: str, manifest: dict[str, Any], *, verify_checksums: bool = False) -> None:
        if self.info_path(fid).read_bytes() != encoded(manifest):
            raise ContractError("conflict", t("The frozen input manifest failed verification."))
        root = self.freeze_dir(fid)
        for part in _iter_manifest_parts(manifest):
            path = root / part["file"]
            if verify_checksums:
                _check_file(path, part["sha256"])
            else:
                _check_file_metadata(path, part["bytes"])

    def _load_verified_info(self, freeze_id: str, *, verify_checksums: bool = False) -> dict[str, Any]:
        row = self.get(freeze_id)
        if row is None:
            raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
        info = row["meta"]
        version = info.get("schemaVersion")
        if version not in (2, 3):
            raise ContractError("unavailable", t("This historical freeze lacks the metadata required to rerun."))
        if digest(encoded({k: v for k, v in info.items() if k != "freezeId"})) != row["keyHash"]:
            raise ContractError("conflict", t("The frozen input manifest failed verification."))
        try:
            self._verify_manifest(
                freeze_id,
                info,
                verify_checksums=verify_checksums or (version == 2),
            )
        except FileNotFoundError as exc:
            raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc
        return info

    def read_bars(self, freeze_id: str) -> tuple[pd.DataFrame, dict]:
        """Read shared partitions (or v3 sub-minute ``streams['bars']``) directly."""
        with self.lease(freeze_id):
            info = self._load_verified_info(freeze_id)
            root = self.freeze_dir(freeze_id)
            try:
                paths = [root / part["file"] for part in (info.get("partitions") or [])]
                if not paths:
                    if (info.get("streams") or {}).get("bars"):
                        return _materialize_stream_bars(root, info), info
                    return pd.DataFrame(), info
                frame = pq.read_table(paths).to_pandas()
            except FileNotFoundError as exc:
                raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc
            return frame.sort_values(["label", "column"], ignore_index=True), info

    def read_stream_bars(
        self,
        freeze_id: str,
        instrument_id: str | None = None,
        *,
        from_ms: int | None = None,
        to_ms: int | None = None,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        """Read v3 ``streams['bars']`` reading ONLY Parquet partitions overlapping ``[from_ms, to_ms]``."""
        with self.lease(freeze_id):
            info = self._load_verified_info(freeze_id, verify_checksums=False)
            root = self.freeze_dir(freeze_id)
            try:
                frame = _materialize_stream_bars(
                    root,
                    info,
                    instrument_id=instrument_id,
                    from_ms=from_ms,
                    to_ms=to_ms,
                )
            except FileNotFoundError as exc:
                raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc
            return frame, info

    def read_stream_files(
        self,
        freeze_id: str,
        stream_kind: str,
        *,
        instrument_id: str | None = None,
        timeframe: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return verified file descriptors for a v3 stream without reading or re-hashing multi-GB payloads."""
        with self.lease(freeze_id):
            info = self._load_verified_info(freeze_id, verify_checksums=False)
            streams = info.get("streams") or {}
            raw_parts = list(streams.get(stream_kind) or [])
            root = self.freeze_dir(freeze_id)
            out: list[dict[str, Any]] = []
            for part in raw_parts:
                if instrument_id is not None and part.get("instrumentId") != instrument_id:
                    continue
                if timeframe is not None and part.get("timeframe") != timeframe:
                    continue
                path = root / part["file"]
                if not path.is_file():
                    raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id))
                out.append({**part, "path": str(path)})
            out.sort(key=lambda item: (item.get("startNs") or 0, item.get("file") or ""))
            return out, info

    def _export_bars(self, directory, frame):
        sink = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pandas(frame, preserve_index=False), sink)
        self._link(directory, "bars.parquet", sink.getvalue().to_pybytes())

    def bars_path(self, freeze_id: str) -> Path:
        """Materialize a single file only for artifact handoff, charts or notebook exports."""
        target = self.freeze_dir(freeze_id) / "bars.parquet"
        with self._guard:
            row = self.get(freeze_id)
            if row is None or row["meta"].get("schemaVersion") not in (2, 3):
                return target
            if not target.exists():
                parts = row["meta"].get("partitions") or []
                if not parts:
                    if (row["meta"].get("streams") or {}).get("bars"):
                        frame, _ = self.read_bars(freeze_id)
                        if not frame.empty:
                            self._export_bars(target.parent, frame)
                    return target
                if len(parts) == 1:
                    part = parts[0]
                    path = self.freeze_dir(freeze_id) / part["file"]
                    _check_file_metadata(path, part["bytes"])
                    os.link(path, target)
                else:
                    frame, _ = self.read_bars(freeze_id)
                    self._export_bars(target.parent, frame)
            return target

    def read_extra(self, freeze_id: str, kind: str) -> dict | None:
        with self.lease(freeze_id):
            row = self.get(freeze_id)
            if row is None or row["meta"].get("schemaVersion") not in (2, 3):
                return None
            part = (row["meta"].get("extras") or {}).get(kind)
            if part is None:
                return None
            if part.get("format") == "parquet" or str(part.get("file") or "").endswith(".parquet"):
                return None
            try:
                value = (self.freeze_dir(freeze_id) / part["file"]).read_bytes()
            except FileNotFoundError as exc:
                raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc
            if digest(value) != part["sha256"]:
                raise ContractError("conflict", t("The frozen file {name} failed its checksum.", name=part["file"]))
            return orjson.loads(value)

    def read_extra_table(self, freeze_id: str, kind: str) -> pa.Table | None:
        """Read a zero-copy hardlinked Parquet extra (e.g. ``financials`` or ``shares``) as an Arrow table."""
        with self.lease(freeze_id):
            row = self.get(freeze_id)
            if row is None or row["meta"].get("schemaVersion") not in (2, 3):
                return None
            part = (row["meta"].get("extras") or {}).get(kind)
            if part is None:
                return None
            if part.get("format") != "parquet" and not str(part.get("file") or "").endswith(".parquet"):
                return None
            path = self.freeze_dir(freeze_id) / part["file"]
            try:
                if row["meta"].get("schemaVersion") == 2:
                    _check_file(path, part["sha256"])
                else:
                    _check_file_metadata(path, part["bytes"])
                return pq.read_table(path)
            except FileNotFoundError as exc:
                raise ContractError("not_found", t("Frozen data {freeze_id} is missing.", freeze_id=freeze_id)) from exc

    def read_liquidations_extra(self, freeze_id: str) -> dict[str, Any] | None:
        """Read frozen ``liquidations`` Parquet sidecar (or JSON fallback) preserving coveredSpans even when rows == []."""
        from ..native.signal_engine.panel import normalize_liquidations_extra

        tbl = self.read_extra_table(freeze_id, "liquidations")
        if tbl is not None:
            return normalize_liquidations_extra(tbl)
        raw = self.read_extra(freeze_id, "liquidations")
        if raw is not None:
            return normalize_liquidations_extra(raw)
        return None

    def read_shares_extra(
        self,
        freeze_id: str,
        *,
        info: dict[str, Any] | None = None,
    ) -> pa.Table | dict[str, Any] | None:
        """Unified ``shares`` reader: reads new Parquet freezes and retains read-only legacy ``shares.json`` support."""
        extras_meta = (info or {}).get("extras") if isinstance(info, dict) else None
        if extras_meta is None:
            row = self.get(freeze_id)
            if row is None or row["meta"].get("schemaVersion") not in (2, 3):
                return None
            extras_meta = row["meta"].get("extras") or {}
        part = extras_meta.get("shares")
        if part is None:
            return None
        if isinstance(part, dict) and (
            part.get("format") == "parquet" or str(part.get("file") or "").endswith(".parquet")
        ):
            return self.read_extra_table(freeze_id, "shares")
        return self.read_extra(freeze_id, "shares")

    @staticmethod
    def shares_extra_to_dict(shares_extra: Any) -> dict[str, Any] | None:
        """Normalize a Parquet ``pa.Table`` or legacy JSON dict ``shares`` extra into ``{"kind": "shares", "byInstrument": ...}``."""
        if shares_extra is None:
            return None
        if isinstance(shares_extra, dict):
            return shares_extra
        if hasattr(shares_extra, "column_names") and hasattr(shares_extra, "to_pydict"):
            cols = shares_extra.to_pydict()
            iids = cols.get("instrumentId") or []
            n = len(iids)
            dates = cols.get("date") or [None] * n
            vals = cols.get("shares") or [None] * n
            kinds = cols.get("kind") or ["total"] * n
            knowns = cols.get("knownAt") or [None] * n
            by_inst: dict[str, list[dict[str, Any]]] = {}
            for iid, dt_v, sh_v, kind_v, k_v in zip(iids, dates, vals, kinds, knowns, strict=True):
                if iid is None or sh_v is None:
                    continue
                row_d: dict[str, Any] = {
                    "instrumentId": str(iid),
                    "shares": float(sh_v),
                    "kind": str(kind_v or "total"),
                }
                if dt_v is not None:
                    row_d["date"] = dt_v
                if k_v is not None:
                    row_d["knownAt"] = k_v
                by_inst.setdefault(str(iid), []).append(row_d)
            return {"kind": "shares", "byInstrument": by_inst}
        return None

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
                st = block.stat()
                if st.st_nlink == 1 and (cooldown_seconds <= 0 or int(st.st_mtime * 1000) <= cutoff):
                    block.unlink()
        return removed
