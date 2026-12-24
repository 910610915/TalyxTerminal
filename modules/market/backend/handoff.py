"""Handing files to callers as file references: written once under Market's data directory, kept 24 hours.

A file is named by its content digest, never rewritten, and deleted 24 hours after it was handed over. A caller that
keeps it longer hard-links it into its own directory first; Market deleting its copy then breaks nothing.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import time
import uuid
from contextlib import suppress
from pathlib import Path

import numpy as np
import orjson
import pyarrow as pa
import pyarrow.parquet as pq

from .routing import in_worker

HOLD_SECONDS = 24 * 3600
_TTL_SUFFIX = ".ttl"


def _ttl_sidecar(target: Path) -> Path:
    return target.with_name(target.name + _TTL_SUFFIX)


def _touch_ttl(target: Path, now: float | None = None) -> None:
    """Write independent TTL metadata sidecar instead of ``os.utime`` so hard-linked store parts keep their mtime."""
    stamp = time.time() if now is None else now
    sidecar = _ttl_sidecar(target)
    tmp = target.parent / f".{uuid.uuid4().hex}.ttl.tmp"
    try:
        tmp.write_text(f"{stamp:.6f}", encoding="ascii")
        os.replace(tmp, sidecar)
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def _read_ttl(target: Path) -> float:
    sidecar = _ttl_sidecar(target)
    if sidecar.is_file():
        with suppress(OSError, ValueError):
            return float(sidecar.read_text(encoding="ascii").strip())
    return target.stat().st_mtime


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            value.update(chunk)
    return value.hexdigest()


def bars_table(columns: dict[str, np.ndarray]) -> pa.Table:
    arrays, names = [], []
    for name, values in columns.items():
        if name in ("time", "close_time"):
            arrays.append(pa.array(values.astype("datetime64[ns]"), type=pa.timestamp("ns", tz="UTC")))
        else:
            arrays.append(pa.array(values, type=pa.float64()))
        names.append("closeTime" if name == "close_time" else name)
    return pa.Table.from_arrays(arrays, names=names)


class Handoff:
    def __init__(self, market):
        self.market = market
        self.folder = market.root / "handoff"

    async def publish(
        self,
        path: Path,
        kind: str,
        name: str,
        *,
        sha256: str | None = None,
        link_source: bool = False,
    ) -> dict:
        """Publish a finished file into the hand-over folder; returns its ``FileRef``.

        Accepts precomputed ``sha256`` to avoid re-hashing immutable store parts, and writes an independent
        ``.ttl`` sidecar rather than calling ``os.utime`` (never mutating a hard-linked source part's mtime).
        """
        sha = sha256 if (isinstance(sha256, str) and len(sha256) == 64) else await in_worker(digest, path)
        self.folder.mkdir(parents=True, exist_ok=True)
        raw_name = Path(name)
        safe_name = raw_name.name if len(raw_name.name) <= 64 else f"{raw_name.stem[:48]}{raw_name.suffix}"
        target = self.folder / f"{sha[:32]}-{safe_name}"
        if link_source:
            if not target.exists():
                try:
                    os.link(path, target)
                except OSError:
                    tmp = self.folder / f".{uuid.uuid4().hex}.tmp"
                    try:
                        await in_worker(shutil.copyfile, path, tmp)
                        os.replace(tmp, target)
                    finally:
                        with suppress(OSError):
                            tmp.unlink(missing_ok=True)
        elif target.exists():
            path.unlink(missing_ok=True)
        else:
            os.replace(path, target)
        _touch_ttl(target)
        return {"path": str(target), "sha256": sha, "bytes": target.stat().st_size}

    async def parquet(self, columns: dict[str, np.ndarray], name: str) -> dict:
        return await self.table(bars_table(columns), name)

    async def research(self, columns: dict[str, list], name: str) -> dict:
        return await self.table(pa.table(columns), name)

    async def json(self, value, name):
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f".{uuid.uuid4().hex}.json"
        try:
            await in_worker(path.write_bytes, orjson.dumps(value))
            return await self.publish(path, "market-data", name + ".json")
        finally:
            path.unlink(missing_ok=True)

    async def table(self, table: pa.Table, name: str) -> dict:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f".{uuid.uuid4().hex}.parquet"
        rows = table.num_rows
        await in_worker(pq.write_table, table, path)
        reference = await self.publish(path, "market-data", f"{name}.parquet")
        return {**reference, "rows": rows}

    async def sweep(self) -> None:
        """Delete hand-over files older than 24 hours (by independent TTL sidecar) and orphan sidecars."""
        if not self.folder.exists():
            return
        cutoff = time.time() - HOLD_SECONDS
        entries = list(self.folder.iterdir())
        for path in entries:
            if path.name.endswith(_TTL_SUFFIX):
                data_path = path.with_name(path.name[:-len(_TTL_SUFFIX)])
                if not data_path.exists():
                    path.unlink(missing_ok=True)
                continue
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                with suppress(OSError):
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                continue
            try:
                ts = _read_ttl(path)
            except OSError:
                continue
            if ts < cutoff:
                path.unlink(missing_ok=True)
                _ttl_sidecar(path).unlink(missing_ok=True)
