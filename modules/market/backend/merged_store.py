"""Yearly merged daily Parquet + ``factors.parquet`` + ``financials.parquet`` + ``shares.parquet`` write-path views.

Maintains fast columnar snapshots under ``<market.root>/merged/``:
- ``merged/daily/<YYYY>.parquet``: all instruments' raw daily bars for calendar year ``YYYY``.
- ``merged/factors.parquet``: corporate-action adjustment factors AND raw ``cash_dividend`` rows
  (distinguished by ``kind``: ``"factor"`` vs ``"cash_dividend"``), carrying ``amount``, ``currency``,
  and ``knownAt`` so both price adjustment and split-adjusted 365-day ``dividend_yield`` read one file.
- ``merged/financials.parquet``: ONLY ``scope == "standard"`` canonical financial facts across all
  stored ``(instrumentId, sourceId)`` documents, with ``sourceId``, ``filingDateMode``,
  ``reportingCadence``, ``scope``, and Parquet KV metadata ``talyx.financials.adr_guards``.
- ``merged/shares.parquet``: all stored multi-source ``shares`` documents with ``sourceId`` and
  Parquet KV metadata ``talyx.shares.meta``.

Hooked into ``SeriesStore.on_commit``, ``Actions.on_commit``, ``Research.on_financials_commit``,
and ``Research.on_shares_commit`` via dirty tracking so deleting ``merged/`` + calling ``rebuild()``
reproduces an identical copy.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .common import NS, MarketError, default_session_scope_for
from .financials_norm import STANDARD_STORED_SET, market_timezone
from .research_parts.storage import apply_recomputed_eps_yoy, doc_filing_date_mode, parse_doc_key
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
    ("kind", pa.string()),
    ("amount", pa.float64()),
    ("currency", pa.string()),
    ("knownAt", pa.int64()),
])

FINANCIALS_SCHEMA = pa.schema([
    ("instrumentId", pa.string()),
    ("sourceId", pa.string()),
    ("filingDateMode", pa.string()),
    ("reportingCadence", pa.string()),
    ("metric", pa.string()),
    ("periodEnd", pa.int64()),
    ("periodKind", pa.string()),
    ("value", pa.float64()),
    ("unit", pa.string()),
    ("currency", pa.string()),
    ("knownAt", pa.int64()),
    ("revision", pa.int64()),
    ("scope", pa.string()),
])

SHARES_SCHEMA = pa.schema([
    ("instrumentId", pa.string()),
    ("sourceId", pa.string()),
    ("date", pa.int64()),
    ("shares", pa.float64()),
    ("kind", pa.string()),
    ("knownAt", pa.int64()),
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
    """Write-path maintained yearly merged daily Parquet + ``factors/financials/shares.parquet``."""

    def __init__(self, market):
        self.market = market
        self.root = market.root / "merged"
        self.daily_dir = self.root / "daily"
        self.factors_path = self.root / "factors.parquet"
        self.financials_path = self.root / "financials.parquet"
        self.shares_path = self.root / "shares.parquet"
        self._dirty_path = self.root / "_dirty.json"
        self._lock = threading.RLock()
        self._io_lock = threading.RLock()
        self._dirty_years: set[int] = set()
        self._factors_dirty: bool = False
        self._financials_dirty: bool = False
        self._shares_dirty: bool = False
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
            self._shares_dirty = bool(data.get("shares", False))

    def _save_dirty_state(self) -> None:
        with self._lock:
            has_dirty = bool(self._dirty_years or self._factors_dirty or self._financials_dirty or self._shares_dirty)
            if not has_dirty:
                self._dirty_path.unlink(missing_ok=True)
                return
            payload = {
                "years": sorted(self._dirty_years),
                "factors": self._factors_dirty,
                "financials": self._financials_dirty,
                "shares": self._shares_dirty,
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
        """Called synchronously whenever corporate actions / factors change (also invalidates merged financials for eps_yoy)."""
        del instrument_id
        with self._lock:
            self._factors_dirty = True
            self._financials_dirty = True
        self._save_dirty_state()

    def on_financials_commit(self, instrument_id: str) -> None:
        """Called synchronously whenever a financials research document changes."""
        del instrument_id
        with self._lock:
            self._financials_dirty = True
        self._save_dirty_state()

    def on_shares_commit(self, instrument_id: str) -> None:
        """Called synchronously whenever a shares research document changes."""
        del instrument_id
        with self._lock:
            self._shares_dirty = True
        self._save_dirty_state()

    def has_daily_files(self) -> bool:
        return self.daily_dir.is_dir() and any(self.daily_dir.glob("*.parquet"))

    def sync(self) -> dict[str, Any]:
        """Flush all dirty yearly daily Parquet files, ``factors.parquet``, ``financials.parquet``, and ``shares.parquet``."""
        with self._io_lock:
            with self._lock:
                years = sorted(self._dirty_years)
                factors_dirty = self._factors_dirty
                financials_dirty = self._financials_dirty
                shares_dirty = self._shares_dirty
                self._dirty_years.clear()
                self._factors_dirty = False
                self._financials_dirty = False
                self._shares_dirty = False
            rebuilt_years = [self._write_year(y) for y in years]
            if factors_dirty or not self.factors_path.is_file():
                self._write_factors()
            if financials_dirty or not self.financials_path.is_file():
                self._write_financials()
            if shares_dirty or not self.shares_path.is_file():
                self._write_shares()
            self._save_dirty_state()
            return {
                "years": rebuilt_years,
                "factors": factors_dirty,
                "financials": financials_dirty,
                "shares": shares_dirty,
            }

    def ensure_synced(self) -> dict[str, Any]:
        """Ensure merged files exist and all dirty writes are flushed."""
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
        """Rebuild every yearly daily Parquet, ``factors.parquet``, ``financials.parquet``, and ``shares.parquet``."""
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
                self._shares_dirty = False
            self.daily_dir.mkdir(parents=True, exist_ok=True)
            for old in self.daily_dir.glob("*.parquet"):
                if old.stem.isdigit() and int(old.stem) not in all_years:
                    old.unlink(missing_ok=True)
            rebuilt = [self._write_year(y) for y in sorted(all_years)]
            self._write_factors()
            self._write_financials()
            self._write_shares()
            self._save_dirty_state()
            return {"years": rebuilt, "factors": True, "financials": True, "shares": True}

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
        kinds: list[str] = []
        amounts: list[float] = []
        currencies: list[str] = []
        known_ats: list[int] = []

        for inst_id in sorted(self.market.actions.documents.ids()):
            doc = self.market.actions.documents.read(inst_id)
            if not doc or not doc.get("rows"):
                continue
            rec = self.market.identity.record(inst_id) or {}
            cal = str(rec.get("calendarId") or "24_7")
            session_scope = default_session_scope_for(rec)
            daily_key = SeriesKey(inst_id, "ohlcv", "last", session_scope, "1d")
            given = {int(row["exDate"]) for row in doc["rows"] if row.get("kind") == "factor" and row.get("exDate") is not None}
            known_by_ex: dict[int, int] = {}
            for row in doc["rows"]:
                if row.get("exDate") is None:
                    continue
                ex_int = int(row["exDate"])
                k_int = int(row.get("knownAt") or ex_int)
                known_by_ex[ex_int] = max(known_by_ex.get(ex_int, k_int), k_int)

            try:
                times, split_ratios, div_vals = self.market.actions.factors(inst_id, daily_key, cal)
            except MarketError:
                times, split_ratios, div_vals = self.market.actions.factors(inst_id, None, cal)
            for ex, ratio, dfac in zip(times.tolist(), split_ratios.tolist(), div_vals.tolist(), strict=True):
                ex_i = int(ex)
                inst_ids.append(inst_id)
                ex_dates.append(ex_i)
                ratios.append(float(ratio))
                div_factors.append(float(dfac))
                bases.append("source" if ex_i in given else "computed")
                kinds.append("factor")
                amounts.append(math.nan)
                currencies.append("")
                known_ats.append(known_by_ex.get(ex_i, ex_i))

            for row in doc["rows"]:
                if row.get("kind") != "cash_dividend" or row.get("exDate") is None:
                    continue
                raw_amt = row.get("amount")
                if raw_amt is None:
                    continue
                try:
                    amt = float(raw_amt)
                    ex_i = int(row["exDate"])
                    k_i = int(row.get("knownAt") or ex_i)
                except (ValueError, TypeError):
                    continue
                if not math.isfinite(amt) or amt <= 0.0:
                    continue
                inst_ids.append(inst_id)
                ex_dates.append(ex_i)
                ratios.append(1.0)
                div_factors.append(1.0)
                bases.append("cash_dividend")
                kinds.append("cash_dividend")
                amounts.append(amt)
                currencies.append(str(row.get("currency") or ""))
                known_ats.append(k_i)

        if inst_ids:
            tbl = pa.table({
                "instrumentId": pa.array(inst_ids, type=pa.string()),
                "exDate": pa.array(ex_dates, type=pa.int64()),
                "ratio": pa.array(ratios, type=pa.float64()),
                "dividendFactor": pa.array(div_factors, type=pa.float64()),
                "basis": pa.array(bases, type=pa.string()),
                "kind": pa.array(kinds, type=pa.string()),
                "amount": pa.array(np.asarray(amounts, dtype=np.float64), type=pa.float64(), from_pandas=True),
                "currency": pa.array(currencies, type=pa.string()),
                "knownAt": pa.array(known_ats, type=pa.int64()),
            }, schema=FACTORS_SCHEMA)
        else:
            tbl = FACTORS_SCHEMA.empty_table()
        _atomic_write_parquet(self.factors_path, tbl)

    def _write_financials(self) -> None:
        inst_ids: list[str] = []
        source_ids: list[str] = []
        filing_modes: list[str] = []
        cadences: list[str] = []
        metrics: list[str] = []
        period_ends: list[int] = []
        period_kinds: list[str] = []
        values: list[float] = []
        units: list[str] = []
        currencies: list[str] = []
        known_ats: list[int] = []
        revisions: list[int] = []
        scopes: list[str] = []
        adr_guards: list[list[str]] = []

        fin_docs = self.market.research.documents["financials"]
        for raw_doc_id in sorted(fin_docs.ids()):
            # Stream directly from disk bypassing DocumentStore's memory cache to keep RSS flat across 5,000+ stocks.
            doc = fin_docs.read_uncached(raw_doc_id)
            if not doc or (not doc.get("rows") and not doc.get("epsQuarterBase")):
                continue
            inst_id, key_src = parse_doc_key(raw_doc_id)
            src_id = str(doc.get("source") or key_src or "")
            f_mode = doc_filing_date_mode(doc, kind="financials", registry=self.market.registry)
            cadence = str(doc.get("reportingCadence") or "quarterly")
            if doc.get("adrGuard"):
                adr_guards.append([inst_id, src_id])
            doc_rows: list[dict[str, Any]] = list(doc.get("rows") or ())
            if doc.get("epsQuarterBase"):
                rec = self.market.identity.record(inst_id) or {}
                tz_name = market_timezone(str(rec.get("venueId") or ""))
                doc_rows = apply_recomputed_eps_yoy(
                    doc_rows, doc, market=self.market, instrument_id=inst_id, tz_name=tz_name
                )
            for item in doc_rows:
                metric = item.get("metric")
                if not metric:
                    continue
                row_scope = item.get("scope") or ("standard" if str(metric) in STANDARD_STORED_SET else "raw")
                if row_scope != "standard":
                    continue
                period_end = item.get("periodEnd")
                known_at = item.get("knownAt")
                raw_val = item.get("value")
                if period_end is None or known_at is None or raw_val is None:
                    continue
                try:
                    val = float(raw_val)
                    p_end = int(period_end)
                    k_at = int(known_at)
                except (ValueError, TypeError):
                    continue
                if not math.isfinite(val):
                    continue
                inst_ids.append(inst_id)
                source_ids.append(src_id)
                filing_modes.append(f_mode)
                cadences.append(cadence)
                metrics.append(str(metric))
                period_ends.append(p_end)
                period_kinds.append(str(item.get("periodKind") or "FQ"))
                values.append(val)
                units.append(str(item.get("unit") or ""))
                currencies.append(str(item.get("currency") or ""))
                known_ats.append(k_at)
                raw_rev = item.get("revision") if item.get("revision") is not None else doc.get("revision")
                revisions.append(int(raw_rev) if raw_rev is not None else 1)
                scopes.append("standard")

        if inst_ids:
            tbl = pa.table({
                "instrumentId": pa.array(inst_ids, type=pa.string()),
                "sourceId": pa.array(source_ids, type=pa.string()),
                "filingDateMode": pa.array(filing_modes, type=pa.string()),
                "reportingCadence": pa.array(cadences, type=pa.string()),
                "metric": pa.array(metrics, type=pa.string()),
                "periodEnd": pa.array(period_ends, type=pa.int64()),
                "periodKind": pa.array(period_kinds, type=pa.string()),
                "value": pa.array(values, type=pa.float64()),
                "unit": pa.array(units, type=pa.string()),
                "currency": pa.array(currencies, type=pa.string()),
                "knownAt": pa.array(known_ats, type=pa.int64()),
                "revision": pa.array(revisions, type=pa.int64()),
                "scope": pa.array(scopes, type=pa.string()),
            }, schema=FINANCIALS_SCHEMA)
        else:
            tbl = FINANCIALS_SCHEMA.empty_table()
        if adr_guards:
            meta = {
                **(tbl.schema.metadata or {}),
                b"talyx.financials.adr_guards": json.dumps(sorted(adr_guards), separators=(",", ":")).encode("utf-8"),
            }
            tbl = tbl.replace_schema_metadata(meta)
        _atomic_write_parquet(self.financials_path, tbl)

    def _write_shares(self) -> None:
        inst_ids: list[str] = []
        source_ids: list[str] = []
        dates: list[int] = []
        share_vals: list[float] = []
        kinds: list[str] = []
        known_ats: list[int] = []
        mode_map: dict[str, str] = {}

        sh_docs = self.market.research.documents["shares"]
        for raw_doc_id in sorted(sh_docs.ids()):
            # Stream directly from disk bypassing DocumentStore's memory cache.
            doc = sh_docs.read_uncached(raw_doc_id)
            if not doc or not doc.get("rows"):
                continue
            inst_id, key_src = parse_doc_key(raw_doc_id)
            src_id = str(doc.get("source") or key_src or "")
            mode_map[f"{inst_id}__{src_id}"] = doc_filing_date_mode(
                doc, kind="shares", registry=self.market.registry
            )
            for item in doc["rows"]:
                dt = item.get("date")
                raw_sh = item.get("shares")
                known_at = item.get("knownAt")
                if dt is None or raw_sh is None or known_at is None:
                    continue
                try:
                    dt_i = int(dt)
                    sh_f = float(raw_sh)
                    k_i = int(known_at)
                except (ValueError, TypeError):
                    continue
                if not math.isfinite(sh_f) or sh_f <= 0.0:
                    continue
                inst_ids.append(inst_id)
                source_ids.append(src_id)
                dates.append(dt_i)
                share_vals.append(sh_f)
                kinds.append(str(item.get("kind") or "total"))
                known_ats.append(k_i)

        if inst_ids:
            tbl = pa.table({
                "instrumentId": pa.array(inst_ids, type=pa.string()),
                "sourceId": pa.array(source_ids, type=pa.string()),
                "date": pa.array(dates, type=pa.int64()),
                "shares": pa.array(share_vals, type=pa.float64()),
                "kind": pa.array(kinds, type=pa.string()),
                "knownAt": pa.array(known_ats, type=pa.int64()),
            }, schema=SHARES_SCHEMA)
        else:
            tbl = SHARES_SCHEMA.empty_table()
        if mode_map:
            meta = {
                **(tbl.schema.metadata or {}),
                b"talyx.shares.meta": json.dumps(mode_map, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            }
            tbl = tbl.replace_schema_metadata(meta)
        _atomic_write_parquet(self.shares_path, tbl)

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

    def read_shares(self) -> pa.Table:
        self.sync()
        if not self.shares_path.is_file():
            return SHARES_SCHEMA.empty_table()
        return pq.read_table(self.shares_path)
