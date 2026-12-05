"""Yearly merged daily Parquet + ``factors.parquet`` + ``financials.parquet`` write-path maintenance view.

Maintains fast columnar snapshots under ``<market.root>/merged/``:
- ``merged/daily/<YYYY>.parquet``: all instruments' raw daily bars for calendar year ``YYYY``,
  columns ``instrumentId, symbol, venueId, time, close_time, open, high, low, close, volume,
  turnover, buyVolume, sellVolume`` (the last three nullable float64).
- ``merged/factors.parquet``: all instruments' corporate-action adjustment factors,
  columns ``instrumentId, exDate, ratio, dividendFactor, basis``.
- ``merged/financials.parquet``: all instruments' point-in-time financial facts,
  columns ``instrumentId, metric, periodEnd, periodKind, value, unit, currency, knownAt, revision``.

Hooked into ``SeriesStore.on_commit``, ``Actions.on_commit``, and ``Research.on_financials_commit``
via dirty tracking so any single-instrument daily write, trade backfill, corporate action, or
financials update is reflected immediately on the next read/sync, and deleting ``merged/`` +
calling ``rebuild()`` reproduces an identical copy.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .common import NS, MarketError
from .store import SeriesKey

DAILY_SCHEMA = pa.schema([
    ("instrumentId", pa.string()),
    ("symbol", pa.string()),
    ("venueId", pa.string()),
    ("time", pa.int64()),
    ("close_time", pa.int64()),
    ("open", pa.float64()),
    ("high", pa.float64()),
    ("low", pa.float64()),
    ("close", pa.float64()),
    ("volume", pa.float64()),
    ("turnover", pa.float64()),
    ("buyVolume", pa.float64()),
    ("sellVolume", pa.float64()),
])

FACTORS_SCHEMA = pa.schema([
    ("instrumentId", pa.string()),
    ("exDate", pa.int64()),
    ("ratio", pa.float64()),
    ("dividendFactor", pa.float64()),
    ("basis", pa.string()),
])

FINANCIALS_SCHEMA = pa.schema([
    ("instrumentId", pa.string()),
    ("metric", pa.string()),
    ("periodEnd", pa.int64()),
    ("periodKind", pa.string()),
    ("value", pa.float64()),
    ("unit", pa.string()),
    ("currency", pa.string()),
    ("knownAt", pa.int64()),
    ("revision", pa.int64()),
])


def _years_of(first_ns: int | None, last_ns: int | None) -> list[int]:
    if first_ns is None or last_ns is None:
        return []
    y0 = datetime.fromtimestamp(max(first_ns, 0) // NS, UTC).year
    y1 = datetime.fromtimestamp(max(last_ns, 0) // NS, UTC).year
    return list(range(y0, y1 + 1))


def _replace_with_retry(tmp: Path, path: Path) -> None:
    delays = (0.02, 0.05, 0.1, 0.2, 0.4)
    for attempt in range(len(delays) + 1):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt >= len(delays):
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(delays[attempt])


def _atomic_write_parquet(path: Path, table: pa.Table) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        pq.write_table(table, tmp, compression="zstd", compression_level=6)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _replace_with_retry(tmp, path)


class MergedStore:
    """Write-path maintained yearly merged daily Parquet + ``factors.parquet`` + ``financials.parquet``."""

    def __init__(self, market):
        self.market = market
        self.root = market.root / "merged"
        self.daily_dir = self.root / "daily"
        self.factors_path = self.root / "factors.parquet"
        self.financials_path = self.root / "financials.parquet"
        self._dirty_path = self.root / "_dirty.json"
        self._lock = threading.RLock()
        self._io_lock = threading.RLock()
        self._dirty_years: set[int] = set()
        self._factors_dirty: bool = False
        self._financials_dirty: bool = False
        self._load_dirty_state()

    def _load_dirty_state(self) -> None:
        if not self._dirty_path.is_file():
            return
        try:
            data = json.loads(self._dirty_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._dirty_years.update(int(y) for y in (data.get("years") or []) if str(y).isdigit())
            self._factors_dirty = bool(data.get("factors", False))
            self._financials_dirty = bool(data.get("financials", False))

    def _save_dirty_state(self) -> None:
        with self._lock:
            has_dirty = bool(self._dirty_years or self._factors_dirty or self._financials_dirty)
            if not has_dirty:
                self._dirty_path.unlink(missing_ok=True)
                return
            payload = {
                "years": sorted(self._dirty_years),
                "factors": self._factors_dirty,
                "financials": self._financials_dirty,
            }
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / f"._dirty.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            _replace_with_retry(tmp, self._dirty_path)

    def _eligible(self, key: SeriesKey) -> bool:
        return (
            key.environment == "production"
            and key.capability == "ohlcv"
            and key.timeframe == "1d"
            and key.price_basis == "last"
            and key.import_id is None
        )

    def on_series_commit(self, key: SeriesKey, pointer: dict[str, Any]) -> None:
        """Called synchronously by ``SeriesStore.on_commit`` on every write/replace."""
        if not self._eligible(key):
            return
        years = _years_of(pointer.get("first"), pointer.get("last"))
        with self._lock:
            self._dirty_years.update(years)
            # Daily closes can affect computed cash-dividend reference factors.
            if self.market.actions.documents.read(key.instrument_id):
                self._factors_dirty = True
        self._save_dirty_state()

    def on_series_delete(self, key: SeriesKey, pointer: dict[str, Any] | None) -> None:
        """Called synchronously by ``SeriesStore.on_delete`` when a series is deleted."""
        if not self._eligible(key) or not pointer:
            return
        years = _years_of(pointer.get("first"), pointer.get("last"))
        with self._lock:
            self._dirty_years.update(years)
        self._save_dirty_state()

    def on_actions_commit(self, instrument_id: str) -> None:
        """Called synchronously whenever corporate actions / factors change."""
        with self._lock:
            self._factors_dirty = True
        self._save_dirty_state()

    def on_financials_commit(self, instrument_id: str) -> None:
        """Called synchronously whenever a financials research document changes."""
        with self._lock:
            self._financials_dirty = True
        self._save_dirty_state()

    def has_daily_files(self) -> bool:
        return self.daily_dir.is_dir() and any(self.daily_dir.glob("*.parquet"))

    def sync(self) -> dict[str, Any]:
        """Flush all dirty yearly daily Parquet files, ``factors.parquet``, and ``financials.parquet`` atomically."""
        with self._io_lock:
            with self._lock:
                years = sorted(self._dirty_years)
                factors_dirty = self._factors_dirty
                financials_dirty = self._financials_dirty
                self._dirty_years.clear()
                self._factors_dirty = False
                self._financials_dirty = False
            rebuilt_years = [self._write_year(y) for y in years]
            if factors_dirty or not self.factors_path.is_file():
                self._write_factors()
            if financials_dirty or not self.financials_path.is_file():
                self._write_financials()
            self._save_dirty_state()
            return {"years": rebuilt_years, "factors": factors_dirty, "financials": financials_dirty}

    def ensure_synced(self) -> dict[str, Any]:
        """Ensure merged files exist and all dirty writes are flushed.

        If ``merged/daily`` is missing/empty while raw daily series exist in ``SeriesStore``,
        performs a full rebuild automatically (e.g. after a user deletes ``merged/``).
        """
        with self._io_lock:
            if not self.has_daily_files():
                has_raw = any(
                    self._eligible(k) and (self.market.store.pointer(k) or {}).get("rows")
                    for k in self.market.store.keys(environment="production")
                )
                if has_raw:
                    return self.rebuild()
            return self.sync()

    def rebuild(self) -> dict[str, Any]:
        """Rebuild every yearly daily Parquet, ``factors.parquet``, and ``financials.parquet`` from scratch."""
        with self._io_lock:
            all_years: set[int] = set()
            for key in self.market.store.keys(environment="production"):
                if self._eligible(key):
                    ptr = self.market.store.pointer(key)
                    if ptr and ptr.get("rows"):
                        all_years.update(_years_of(ptr.get("first"), ptr.get("last")))
            with self._lock:
                self._dirty_years.clear()
                self._factors_dirty = False
                self._financials_dirty = False
            self.daily_dir.mkdir(parents=True, exist_ok=True)
            for old in self.daily_dir.glob("*.parquet"):
                if old.stem.isdigit() and int(old.stem) not in all_years:
                    old.unlink(missing_ok=True)
            rebuilt = [self._write_year(y) for y in sorted(all_years)]
            self._write_factors()
            self._write_financials()
            self._save_dirty_state()
            return {"years": rebuilt, "factors": True, "financials": True}

    def _write_year(self, year: int) -> int:
        start_ns = int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) * NS
        end_ns = int(datetime(year + 1, 1, 1, tzinfo=UTC).timestamp()) * NS
        tables: list[pa.Table] = []
        for key in sorted(self.market.store.keys(environment="production"), key=lambda k: k.instrument_id):
            if not self._eligible(key):
                continue
            ptr = self.market.store.pointer(key)
            if not ptr or not ptr.get("rows"):
                continue
            if int(ptr["last"]) < start_ns or int(ptr["first"]) >= end_ns:
                continue
            cols = self.market.store.read(key, start_ns, end_ns)
            if not cols or len(cols.get("time", ())) == 0:
                continue
            n = len(cols["time"])
            rec = self.market.identity.record(key.instrument_id) or {}
            symbol = str(rec.get("symbol") or key.instrument_id)
            venue = str(rec.get("venueId") or "")
            nan_col = np.full(n, np.nan, dtype=np.float64)
            tbl = pa.table({
                "instrumentId": pa.repeat(key.instrument_id, n),
                "symbol": pa.repeat(symbol, n),
                "venueId": pa.repeat(venue, n),
                "time": pa.array(np.asarray(cols["time"], dtype=np.int64), type=pa.int64()),
                "close_time": pa.array(np.asarray(cols["close_time"], dtype=np.int64), type=pa.int64()),
                "open": pa.array(np.asarray(cols["open"], dtype=np.float64), type=pa.float64(), from_pandas=True),
                "high": pa.array(np.asarray(cols["high"], dtype=np.float64), type=pa.float64(), from_pandas=True),
                "low": pa.array(np.asarray(cols["low"], dtype=np.float64), type=pa.float64(), from_pandas=True),
                "close": pa.array(np.asarray(cols["close"], dtype=np.float64), type=pa.float64(), from_pandas=True),
                "volume": pa.array(np.asarray(cols["volume"], dtype=np.float64), type=pa.float64(), from_pandas=True),
                "turnover": pa.array(np.asarray(cols.get("turnover", nan_col), dtype=np.float64),
                                     type=pa.float64(), from_pandas=True),
                "buyVolume": pa.array(np.asarray(cols.get("buyVolume", nan_col), dtype=np.float64),
                                      type=pa.float64(), from_pandas=True),
                "sellVolume": pa.array(np.asarray(cols.get("sellVolume", nan_col), dtype=np.float64),
                                       type=pa.float64(), from_pandas=True),
            }, schema=DAILY_SCHEMA)
            tables.append(tbl)
        combined = pa.concat_tables(tables) if tables else DAILY_SCHEMA.empty_table()
        _atomic_write_parquet(self.daily_dir / f"{year}.parquet", combined)
        return year

    def _write_factors(self) -> None:
        inst_ids: list[str] = []
        ex_dates: list[int] = []
        ratios: list[float] = []
        div_factors: list[float] = []
        bases: list[str] = []
        for inst_id in sorted(self.market.actions.documents.ids()):
            doc = self.market.actions.documents.read(inst_id)
            if not doc or not doc.get("rows"):
                continue
            rec = self.market.identity.record(inst_id) or {}
            cal = str(rec.get("calendarId") or "24_7")
            session_scope = "continuous" if rec.get("identityVersion") == 1 else "regular"
            daily_key = SeriesKey(inst_id, "ohlcv", "last", session_scope, "1d")
            given = {int(row["exDate"]) for row in doc["rows"] if row.get("kind") == "factor" and row.get("exDate") is not None}
            try:
                times, split_ratios, div_vals = self.market.actions.factors(inst_id, daily_key, cal)
            except MarketError:
                times, split_ratios, div_vals = self.market.actions.factors(inst_id, None, cal)
            for ex, ratio, dfac in zip(times.tolist(), split_ratios.tolist(), div_vals.tolist(), strict=True):
                inst_ids.append(inst_id)
                ex_dates.append(int(ex))
                ratios.append(float(ratio))
                div_factors.append(float(dfac))
                bases.append("source" if int(ex) in given else "computed")
        if inst_ids:
            tbl = pa.table({
                "instrumentId": pa.array(inst_ids, type=pa.string()),
                "exDate": pa.array(ex_dates, type=pa.int64()),
                "ratio": pa.array(ratios, type=pa.float64()),
                "dividendFactor": pa.array(div_factors, type=pa.float64()),
                "basis": pa.array(bases, type=pa.string()),
            }, schema=FACTORS_SCHEMA)
        else:
            tbl = FACTORS_SCHEMA.empty_table()
        _atomic_write_parquet(self.factors_path, tbl)

    def _write_financials(self) -> None:
        inst_ids: list[str] = []
        metrics: list[str] = []
        period_ends: list[int] = []
        period_kinds: list[str] = []
        values: list[float] = []
        units: list[str] = []
        currencies: list[str] = []
        known_ats: list[int] = []
        revisions: list[int] = []
        fin_docs = self.market.research.documents["financials"]
        for inst_id in sorted(fin_docs.ids()):
            doc = fin_docs.read(inst_id)
            if not doc or not doc.get("rows"):
                continue
            for item in doc["rows"]:
                metric = item.get("metric")
                period_end = item.get("periodEnd")
                known_at = item.get("knownAt")
                raw_val = item.get("value")
                if not metric or period_end is None or known_at is None or raw_val is None:
                    continue
                try:
                    val = float(raw_val)
                    p_end = int(period_end)
                    k_at = int(known_at)
                except (ValueError, TypeError):
                    continue
                inst_ids.append(inst_id)
                metrics.append(str(metric))
                period_ends.append(p_end)
                period_kinds.append(str(item.get("periodKind") or "FQ"))
                values.append(val)
                units.append(str(item.get("unit") or ""))
                currencies.append(str(item.get("currency") or ""))
                known_ats.append(k_at)
                revisions.append(int(item.get("revision") or doc.get("revision") or 1))
        if inst_ids:
            tbl = pa.table({
                "instrumentId": pa.array(inst_ids, type=pa.string()),
                "metric": pa.array(metrics, type=pa.string()),
                "periodEnd": pa.array(period_ends, type=pa.int64()),
                "periodKind": pa.array(period_kinds, type=pa.string()),
                "value": pa.array(values, type=pa.float64()),
                "unit": pa.array(units, type=pa.string()),
                "currency": pa.array(currencies, type=pa.string()),
                "knownAt": pa.array(known_ats, type=pa.int64()),
                "revision": pa.array(revisions, type=pa.int64()),
            }, schema=FINANCIALS_SCHEMA)
        else:
            tbl = FINANCIALS_SCHEMA.empty_table()
        _atomic_write_parquet(self.financials_path, tbl)

    def read_year(self, year: int) -> pa.Table:
        self.sync()
        path = self.daily_dir / f"{year}.parquet"
        if not path.is_file():
            return DAILY_SCHEMA.empty_table()
        return pq.read_table(path)

    def read_factors(self) -> pa.Table:
        self.sync()
        if not self.factors_path.is_file():
            return FACTORS_SCHEMA.empty_table()
        return pq.read_table(self.factors_path)

    def read_financials(self) -> pa.Table:
        self.sync()
        if not self.financials_path.is_file():
            return FINANCIALS_SCHEMA.empty_table()
        return pq.read_table(self.financials_path)
