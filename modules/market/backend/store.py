"""Local series storage: raw rows in time-partitioned Parquet plus one pointer.

Each stored series is (instrument, capability, price basis, session scope, base
period[, imported dataset]). Its directory holds Parquet parts (one-minute bars by
month, daily and longer in one file, other intraday periods by year) and
``pointer.json``: which parts are current, which time spans were fetched ("have")
or confirmed empty by the source ("none"), which spans no layer of the source could give
when last asked ("unavailable": until when not to ask again, and why), the source of the
rows and the revision.
A write lands new part files first and then replaces the pointer atomically; there
are no receipts or per-read checksums (Parquet pages carry their own).
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import orjson
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk.atomic import read_bytes_shared, read_text_shared, write_json_atomic
from talyx_sdk.i18n import t

_ORIG_OS_REPLACE = os.replace


def _write_json_safe(path: Path, value: dict) -> None:
    """Write JSON atomically via talyx_sdk, honoring tests that monkeypatch ``store.os.replace``."""
    if os.replace is _ORIG_OS_REPLACE:
        write_json_atomic(path, value)
        return
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(value), encoding="utf-8")
    try:
        _patiently(lambda: os.replace(tmp, path))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

from vocabulary.identity import timeframe_nanoseconds

from . import bars
from .common import DAY_NS, NS, MarketError

_RATIO_CAPABILITIES = frozenset({
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "long_short_account_ratio",
    "taker_volume",
})

_CANONICAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "ohlcv": bars.BAR_COLUMNS,
    "funding_rate": bars.FUNDING_COLUMNS,
    "open_interest": bars.OPEN_INTEREST_COLUMNS,
    "quotes": ("time", "bid", "ask", "flags"),
    "trades": ("time", "price", "size", "side"),
    "derived_value": bars.DERIVED_VALUE_COLUMNS,
    **{cap: ("time", "ratio") for cap in _RATIO_CAPABILITIES},
}
_TICK_CAPABILITIES = frozenset({"quotes", "trades"})


def _canonical_columns(key: SeriesKey, columns: bars.Columns) -> bars.Columns:
    """Validate required columns and reject illegal NaN/Inf before writing to disk."""
    if not columns or not bars.length(columns):
        return columns
    expected = _CANONICAL_COLUMNS.get(key.capability)
    if expected is not None:
        missing = [name for name in expected if name not in columns]
        if missing:
            raise MarketError("source_unavailable", t("Missing columns for {capability}: {missing}", capability=key.capability, missing=", ".join(missing)))
        ordered = {name: columns[name] for name in expected}
        for name, values in columns.items():
            if name not in ordered:
                ordered[name] = values
        columns = ordered
    for name, values in columns.items():
        if name in ("time", "close_time", "flags", "side", "trade_id", "id", "levels"):
            continue
        arr = np.asarray(values, dtype=np.float64)
        if np.isinf(arr).any():
            raise MarketError("source_unavailable", t("Illegal non-finite value in column {name}", name=name))
    if key.capability == "quotes":
        columns = {
            "time": np.asarray(columns["time"], dtype=np.int64),
            "bid": np.asarray(columns["bid"], dtype=np.float64),
            "ask": np.asarray(columns["ask"], dtype=np.float64),
            "flags": np.asarray(columns["flags"], dtype=np.int32),
        }
    elif key.capability == "ohlcv":
        for name in bars.PRICE_COLUMNS:
            arr = np.asarray(columns[name], dtype=np.float64)
            if np.isnan(arr).any():
                raise MarketError("source_unavailable", t("Illegal NaN price in column {name}", name=name))
    elif key.capability == "funding_rate":
        for name in ("rate", "intervalHours"):
            arr = np.asarray(columns[name], dtype=np.float64)
            if np.isnan(arr).any():
                raise MarketError("source_unavailable", t("Illegal NaN in funding column {name}", name=name))
    elif key.capability == "open_interest":
        val = np.asarray(columns["value"], dtype=np.float64)
        quote = np.asarray(columns["valueQuote"], dtype=np.float64)
        if (np.isnan(val) & np.isnan(quote)).any():
            raise MarketError("source_unavailable", t("Illegal all-NaN row in open_interest"))
    elif key.capability in _RATIO_CAPABILITIES:
        ratio = np.asarray(columns["ratio"], dtype=np.float64)
        if np.isnan(ratio).any():
            raise MarketError("source_unavailable", t("Illegal NaN in ratio column {name}", name="ratio"))
    elif key.capability == "derived_value":
        times = np.asarray(columns["time"], dtype=np.int64)
        if (times < 0).any():
            raise MarketError("source_unavailable", t("Illegal negative timestamp in derived_value"))
        if len(times) > 1 and not bool(np.all(times[1:] > times[:-1])):
            raise MarketError("source_unavailable", t("Timestamps in derived_value must be strictly increasing"))
        vals = np.asarray(columns["value"], dtype=np.float64)
        if np.isnan(vals).any() or np.isinf(vals).any():
            raise MarketError("source_unavailable", t("Illegal non-finite value in derived_value"))
        columns = {"time": times, "value": vals}
    return columns

ROW_BYTES = {"1m": 25, "1d": 40}


# Decoded parts kept in memory (about 60 MB of one-minute bars).
TABLE_CACHE_ROWS = 1_000_000


def _between(table: pa.Table, start: int | None, end: int | None) -> pa.Table:
    """Rows with start <= time < end."""
    if start is None and end is None:
        return table
    # Each immutable part is sorted and deduplicated when it is written.
    times = table.column("time").to_numpy()
    first = 0 if start is None else int(times.searchsorted(start))
    last = len(times) if end is None else int(times.searchsorted(end))
    return table.slice(first, max(0, last - first))


@dataclass(frozen=True, slots=True)
class SeriesKey:
    instrument_id: str
    capability: str
    price_basis: str
    session_scope: str
    timeframe: str | None
    import_id: str | None = None
    environment: str = "production"
    provider: str | None = None
    key: str | None = None

    @property
    def name(self) -> str:
        if self.capability == "derived_value":
            from .derived import validate_derived_id

            provider = validate_derived_id(self.provider, "provider")
            derived_key = validate_derived_id(self.key, "key")
            if ":" in self.instrument_id or "/" in self.instrument_id or "\\" in self.instrument_id:
                raise MarketError("invalid_input", t("Invalid storage instrument id for derived_value"))
            base = f"derived_value.{self.timeframe or 'none'}.p-{provider}.k-{derived_key}"
            return base if self.environment == "production" else f"{base}@{self.environment}"
        text = f"{self.capability}.{self.price_basis}.{self.session_scope}.{self.timeframe or 'none'}"
        name = text + (f".import-{self.import_id}" if self.import_id else "")
        return name if self.environment == "production" else f"{name}@{self.environment}"

    @classmethod
    def parse(cls, instrument_id: str, name: str) -> SeriesKey:
        name, _, environment = name.partition("@")
        parts = name.split(".")
        if parts[0] == "derived_value" and len(parts) == 4 and parts[2].startswith("p-") and parts[3].startswith("k-"):
            return cls(
                instrument_id,
                "derived_value",
                "last",
                "all",
                None if parts[1] == "none" else parts[1],
                None,
                environment or "production",
                provider=parts[2][2:],
                key=parts[3][2:],
            )
        import_id = parts[4][len("import-"):] if len(parts) > 4 else None
        return cls(instrument_id, parts[0], parts[1], parts[2], None if parts[3] == "none" else parts[3], import_id,
                   environment or "production")


def partition_unit(timeframe: str | None, capability: str | None = None) -> str:
    if capability in ("trades", "order_book"):
        return "day"
    if capability == "quotes":
        return "month"
    step = None if timeframe is None else timeframe_nanoseconds(timeframe)
    if step is None or step >= DAY_NS:
        return "all"
    return "month" if step <= 60 * NS else "year"


def _dedupe_ticks(columns: bars.Columns, capability: str) -> bars.Columns:
    """Sort tick/trade columns by time and drop exact duplicates while preserving distinct same-ns events."""
    n = bars.length(columns)
    if n == 0:
        return columns
    order = np.argsort(columns["time"], kind="mergesort")
    sorted_cols = {name: np.asarray(arr)[order] for name, arr in columns.items()}
    if n <= 1:
        return sorted_cols
    t_arr = sorted_cols["time"]
    dup_next = t_arr[1:] == t_arr[:-1]
    if not dup_next.any():
        return sorted_cols
    keep = np.ones(n, dtype=bool)
    if capability == "quotes":
        b_arr, a_arr, f_arr = sorted_cols["bid"], sorted_cols["ask"], sorted_cols["flags"]
        i = 0
        while i < n:
            if i + 1 >= n or t_arr[i] != t_arr[i + 1]:
                i += 1
                continue
            j = i + 1
            while j < n and t_arr[j] == t_arr[i]:
                j += 1
            seen_q: set[tuple[float, float, int]] = set()
            for k in range(i, j):
                key = (float(b_arr[k]), float(a_arr[k]), int(f_arr[k]))
                if key in seen_q:
                    keep[k] = False
                else:
                    seen_q.add(key)
            i = j
    elif capability == "trades":
        p_arr = sorted_cols["price"]
        s_arr = sorted_cols["size"]
        d_arr = sorted_cols["side"]
        id_arr = sorted_cols.get("trade_id")
        if id_arr is None:
            id_arr = sorted_cols.get("id")
        i = 0
        while i < n:
            if i + 1 >= n or t_arr[i] != t_arr[i + 1]:
                i += 1
                continue
            j = i + 1
            while j < n and t_arr[j] == t_arr[i]:
                j += 1
            seen_ids: set[str] = set()
            seen_tuples: set[tuple[float, float, int]] = set()
            for k in range(i, j):
                raw_id = id_arr[k] if id_arr is not None else None
                tid = "" if raw_id is None else str(raw_id).strip()
                if tid and tid.lower() != "none":
                    if tid in seen_ids:
                        keep[k] = False
                    else:
                        seen_ids.add(tid)
                else:
                    tup = (float(p_arr[k]), float(s_arr[k]), int(d_arr[k]))
                    if tup in seen_tuples:
                        keep[k] = False
                    else:
                        seen_tuples.add(tup)
            i = j
    return {name: arr[keep] for name, arr in sorted_cols.items()}


def _strip_spans(columns: bars.Columns, spans: list[tuple[int, int]]) -> bars.Columns:
    """Drop rows whose time falls inside any authoritative [a, b) replacement span."""
    n = bars.length(columns)
    if not n or not spans:
        return columns
    times = columns["time"]
    keep = np.ones(n, dtype=bool)
    for a, b in spans:
        if b > a:
            keep &= ~((times >= a) & (times < b))
    if keep.all():
        return columns
    return {name: np.asarray(arr)[keep] for name, arr in columns.items()}


def _merge_ticks(
    previous: bars.Columns,
    incoming: bars.Columns,
    capability: str,
    *,
    replace_spans: list[tuple[int, int]] = (),
) -> bars.Columns:
    """Merge tick/trade columns: drop stale rows inside authoritative ``replace_spans``, then deduplicate exact matches."""
    if capability == "trades" and replace_spans:
        previous = _strip_spans(previous, list(replace_spans))
    if not bars.length(previous):
        return _dedupe_ticks(incoming, capability)
    if not bars.length(incoming):
        return _dedupe_ticks(previous, capability)
    names = [name for name in incoming if name in previous]
    for opt_col in ("trade_id", "id"):
        if (opt_col in incoming or opt_col in previous) and opt_col not in names:
            names.append(opt_col)
    prev_n = bars.length(previous)
    inc_n = bars.length(incoming)
    merged: dict[str, np.ndarray] = {}
    for name in names:
        p_arr = np.asarray(previous[name]) if name in previous else np.full(prev_n, "", dtype=object)
        i_arr = np.asarray(incoming[name]) if name in incoming else np.full(inc_n, "", dtype=object)
        if name in ("trade_id", "id"):
            p_arr = np.asarray(["" if x is None else str(x) for x in p_arr.tolist()], dtype=object)
            i_arr = np.asarray(["" if x is None else str(x) for x in i_arr.tolist()], dtype=object)
        merged[name] = np.concatenate([p_arr, i_arr])
    return _dedupe_ticks(merged, capability)


def partition_of(unit: str, times: np.ndarray) -> np.ndarray:
    if unit == "all":
        return np.zeros(len(times), dtype=np.int64)
    as_dates = times.astype("datetime64[ns]")
    if unit == "day":
        return as_dates.astype("datetime64[D]").astype(np.int64)
    return (as_dates.astype("datetime64[M]") if unit == "month" else as_dates.astype("datetime64[Y]")).astype(np.int64)


def partition_label(unit: str, value: int) -> str:
    if unit == "all":
        return "all"
    if unit == "day":
        return str(np.datetime64(value, "D"))
    return str(np.datetime64(value, "M" if unit == "month" else "Y"))


def partition_bounds(unit: str, label: str) -> tuple[int, int]:
    if unit == "all" or label == "all":
        return -(2**62), 2**62
    if len(label) == 10 and label[4] == "-" and label[7] == "-":
        step = "D"
    elif len(label) == 7 and label[4] == "-":
        step = "M"
    elif len(label) == 4 and label.isdigit():
        step = "Y"
    else:
        step = "D" if unit == "day" else "M" if unit == "month" else "Y"
    start = np.datetime64(label, step)
    end = start + np.timedelta64(1, step)
    return int(start.astype("datetime64[ns]").astype(np.int64)), int(end.astype("datetime64[ns]").astype(np.int64))


class Spans:
    """Sorted, non-overlapping [start, end) spans with a state ("have" or "none")."""

    @staticmethod
    def add(spans: list[list], start: int, end: int, state: str) -> list[list]:
        if end <= start:
            return spans
        out = []
        for a, b, s in spans:
            if b <= start or a >= end:
                out.append([a, b, s])
                continue
            if a < start:
                out.append([a, start, s])
            if b > end:
                out.append([end, b, s])
        out.append([start, end, state])
        out.sort()
        merged = []
        for a, b, s in out:
            if merged and merged[-1][2] == s and merged[-1][1] >= a:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b, s])
        return merged

    @staticmethod
    def missing(spans: list[list], start: int, end: int) -> list[tuple[int, int]]:
        gaps, cursor = [], start
        for a, b, _s in spans:
            if b <= cursor:
                continue
            if a >= end:
                break
            if a > cursor:
                gaps.append((cursor, min(a, end)))
            cursor = max(cursor, b)
            if cursor >= end:
                break
        if cursor < end:
            gaps.append((cursor, end))
        return gaps


class SeriesStore:
    def __init__(self, root: Path):
        self.root = root / "series"
        self.root.mkdir(parents=True, exist_ok=True)
        self._pointers: dict[SeriesKey, dict] = {}
        self._locks: dict[SeriesKey, threading.RLock] = {}
        self._guard = threading.Lock()
        self.version: int = 0
        self.on_commit = None
        self.on_delete = None
        # Parts never change once written (a write makes a new file), so their decoded tables are kept by name.
        self._tables: OrderedDict[Path, pa.Table] = OrderedDict()
        self._table_rows = 0
        self._tables_lock = threading.Lock()
        # Parts a reader is reading (path -> readers): a write that replaces one leaves the file until the last of
        # them is done (``_doomed``), then deletes it. Taking a pointer's parts and swapping a pointer share ``_pins``.
        self._pins = threading.Lock()
        self._reading: dict[Path, int] = {}
        self._doomed: set[Path] = set()

    def directory(self, key: SeriesKey) -> Path:
        return self.root / key.instrument_id / key.name

    def lock(self, key: SeriesKey) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    def pointer(self, key: SeriesKey) -> dict | None:
        cached = self._pointers.get(key)
        if cached is not None:
            return cached
        path = self.directory(key) / "pointer.json"
        with self.lock(key):
            cached = self._pointers.get(key)    # a write may have landed while this waited for the lock
            if cached is not None:
                return cached
            try:
                value = orjson.loads(_patiently(lambda: read_bytes_shared(path)))
            except FileNotFoundError:
                return None
            self._pointers[key] = value
        return value

    def pointers_batch(self, keys: list[SeriesKey]) -> dict[SeriesKey, dict | None]:
        """Load pointers for many keys, reading cold ``pointer.json`` files concurrently in I/O threads."""
        result: dict[SeriesKey, dict | None] = {}
        missing: list[SeriesKey] = []
        for key in keys:
            cached = self._pointers.get(key)
            if cached is not None:
                result[key] = cached
            else:
                missing.append(key)
        if not missing:
            return result
        if len(missing) <= 32:
            for key in missing:
                result[key] = self.pointer(key)
            return result

        def _load(key: SeriesKey) -> tuple[SeriesKey, dict | None]:
            return key, self.pointer(key)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for key, ptr in pool.map(_load, missing):
                result[key] = ptr
        return result

    def _pinned(self, key: SeriesKey) -> tuple[dict | None, list[Path]]:
        """The current pointer and its part files, held for reading until ``_unpin``."""
        while True:
            pointer = self.pointer(key)
            with self._pins:
                if pointer is not None and self._pointers.get(key) is not pointer:
                    continue                    # replaced meanwhile: take the new one
                paths = [self.directory(key) / name for name in (pointer or {"parts": {}})["parts"].values()]
                for path in paths:
                    self._reading[path] = self._reading.get(path, 0) + 1
                return pointer, paths

    def _unpin(self, paths: list[Path]) -> None:
        done = []
        with self._pins:
            for path in paths:
                self._reading[path] -= 1
                if not self._reading[path]:
                    del self._reading[path]
                    if path in self._doomed:
                        self._doomed.discard(path)
                        done.append(path)
        for path in done:
            _patiently(lambda path=path: path.unlink(missing_ok=True))

    def keys(self, instrument_id: str | None = None, *, environment: str | None = "production") -> list[SeriesKey]:
        if instrument_id is not None:
            root_path = str(self.root / instrument_id)
            if not os.path.isdir(root_path):
                return []
            roots = [(instrument_id, root_path)]
        else:
            try:
                with os.scandir(self.root) as it:
                    roots = [(entry.name, entry.path) for entry in it if entry.is_dir()]
            except FileNotFoundError:
                return []
        found = []
        for inst_name, root_path in roots:
            try:
                with os.scandir(root_path) as it:
                    for child in it:
                        if child.is_dir() and os.path.isfile(os.path.join(child.path, "pointer.json")):
                            key = SeriesKey.parse(inst_name, child.name)
                            if environment is None or key.environment == environment:
                                found.append(key)
            except FileNotFoundError:
                continue
        return found

    def part_paths(self, key: SeriesKey, start: int | None = None, end: int | None = None) -> list[tuple[str, Path]]:
        """Return ``(label, path)`` for stored parts overlapping ``[start, end)`` in chronological order."""
        pointer = self.pointer(key)
        if pointer is None or not pointer["parts"]:
            return []
        unit = partition_unit(key.timeframe, key.capability)
        directory = self.directory(key)
        out = []
        for label in sorted(pointer["parts"]):
            lo, hi = partition_bounds(unit, label)
            if (end is not None and lo >= end) or (start is not None and hi <= start):
                continue
            out.append((label, directory / pointer["parts"][label]))
        return out

    def read(self, key: SeriesKey, start: int | None = None, end: int | None = None) -> bars.Columns:
        pointer, pinned = self._pinned(key)
        try:
            if pointer is None or not pointer["parts"]:
                return {}
            unit = partition_unit(key.timeframe, key.capability)
            directory = self.directory(key)
            tables = []
            for label in sorted(pointer["parts"]):
                lo, hi = partition_bounds(unit, label)
                if (end is not None and lo >= end) or (start is not None and hi <= start):
                    continue
                tables.append(_between(self._table(directory / pointer["parts"][label]), start, end))
        finally:
            self._unpin(pinned)
        if not tables:
            return {}
        table = pa.concat_tables(tables, promote_options="default")
        return {name: table.column(name).to_numpy(zero_copy_only=False) for name in table.column_names}

    def last_rows(self, key: SeriesKey, before: int | None, limit: int) -> bars.Columns:
        """The newest ``limit`` rows strictly before ``before``, reading parts newest first."""
        pointer, pinned = self._pinned(key)
        try:
            if pointer is None or not pointer["parts"]:
                return {}
            unit = partition_unit(key.timeframe, key.capability)
            collected, count = [], 0
            for label in sorted(pointer["parts"], reverse=True):
                lo, _hi = partition_bounds(unit, label)
                if before is not None and lo >= before:
                    continue
                table = _between(self._table(self.directory(key) / pointer["parts"][label]), None, before)
                if table.num_rows:
                    collected.append(table)
                    count += table.num_rows
                if count >= limit:
                    break
        finally:
            self._unpin(pinned)
        if not collected:
            return {}
        table = pa.concat_tables(collected[::-1], promote_options="default").sort_by("time")
        table = table.slice(max(table.num_rows - limit, 0))
        return {name: table.column(name).to_numpy(zero_copy_only=False) for name in table.column_names}

    def write(self, key: SeriesKey, columns: bars.Columns | None, *, fetched: list[tuple[int, int]] = (),
              none: list[tuple[int, int]] = (), unavailable: list[tuple[int, int, int, dict]] = (),
              source: str | None = None, revision: int | None = None, repaired: list[dict] = ()) -> dict:
        """Merge rows and spans into the stored series; returns the new pointer. ``repaired`` holds the source's
        original values of rows written with high and low widened; a row written again replaces its record.
        ``unavailable`` (start, end, retry at, problem) are spans the source could not give; a later answer for any
        part of them replaces that part."""
        with self.lock(key):
            directory = self.directory(key)
            directory.mkdir(parents=True, exist_ok=True)
            old = self.pointer(key) or {"revision": 0, "source": None, "spans": [], "parts": {}, "rows": 0,
                                        "bytes": 0, "first": None, "last": None}
            if (
                source is not None
                and old["source"] is not None
                and old["source"] != source
                and old["parts"]
                and key.capability not in ("trades", "order_book")
            ):
                raise MarketError("invalid_input", t("A series holds one source's rows; switch sources by replacing it"))
            pointer = json.loads(json.dumps(old))
            if source is not None and old["source"] != source and not old["parts"]:
                pointer.update(spans=[], unavailable=[])
            changed = False
            stale = []
            written_labels: set[str] = set()
            unit = partition_unit(key.timeframe, key.capability)
            is_tick = key.capability in _TICK_CAPABILITIES
            existing_have = [span for span in old.get("spans", ()) if span[2] == "have"]
            replace_spans = (
                [
                    span
                    for a, b in fetched
                    if b > a
                    for span in Spans.missing(existing_have, a, b)
                ]
                if key.capability == "trades"
                else []
            )
            compression_level = 3 if unit == "day" else 6
            if columns and bars.length(columns):
                columns = _canonical_columns(key, columns)
                labels = partition_of(unit, columns["time"])
                for value in np.unique(labels):
                    label = partition_label(unit, int(value))
                    written_labels.add(label)
                    part = bars.take(columns, labels == value)
                    if label in pointer["parts"]:
                        previous = self._read_part(directory / pointer["parts"][label])
                        previous = _canonical_columns(key, previous)
                        part = (
                            _merge_ticks(previous, part, key.capability, replace_spans=replace_spans)
                            if is_tick
                            else bars.merge(previous, part)
                        )
                        stale.append(pointer["parts"][label])
                    elif is_tick:
                        part = _dedupe_ticks(part, key.capability)
                    else:
                        part = bars.sort_unique(part)
                    name = f"{label}.{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}.parquet"
                    self._write_part(directory / name, part, compression_level=compression_level)
                    pointer["parts"][label] = name
                changed = True
                written = set(columns["time"].tolist())
                kept = [item for item in pointer.get("repaired", []) if int(item["time"]) not in written]
                pointer["repaired"] = sorted(kept + list(repaired), key=lambda item: int(item["time"]))
            if replace_spans and pointer["parts"]:
                for label in list(pointer["parts"]):
                    if label in written_labels:
                        continue
                    lo, hi = partition_bounds(unit, label)
                    if not any(a < hi and b > lo for a, b in replace_spans):
                        continue
                    previous = self._read_part(directory / pointer["parts"][label])
                    previous = _canonical_columns(key, previous)
                    stripped = _strip_spans(previous, replace_spans)
                    if bars.length(stripped) == bars.length(previous):
                        continue
                    stale.append(pointer["parts"][label])
                    if bars.length(stripped):
                        name = f"{label}.{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}.parquet"
                        self._write_part(directory / name, stripped, compression_level=compression_level)
                        pointer["parts"][label] = name
                    else:
                        del pointer["parts"][label]
                    changed = True
            for start, end in fetched:
                pointer["spans"] = Spans.add(pointer["spans"], start, end, "have")
            for start, end in none:
                pointer["spans"] = Spans.add(pointer["spans"], start, end, "none")
            answered = [*fetched, *none, *((a, b) for a, b, _retry, _problem in unavailable)]
            if answered:
                pointer["unavailable"] = sorted(
                    [[a, b, retry, problem] for start, end, retry, problem in pointer.get("unavailable", [])
                     for a, b in _outside(start, end, answered)]
                    + [[a, b, retry, problem] for a, b, retry, problem in unavailable if b > a])
            if source is not None:
                pointer["source"] = source
            if changed:
                pointer["revision"] = max(pointer["revision"] + 1, revision or 0)
                self._summarize(directory, pointer)
            self._commit(key, directory, pointer, stale)
            if changed and self.on_commit:
                self.on_commit(key, pointer)
            return pointer

    def clear_region_refusals(self, keys=None) -> int:
        """Forget 451/403 refusals (asked again at once): every series' when the route changes, one series' when it is
        opened anew (the user's retry after switching the node inside a proxy client, which changes no route).
        Returns the number of series whose refusal spans were actually cleared."""
        cleared = 0
        for key in self.keys(environment=None) if keys is None else keys:
            with self.lock(key):
                pointer = self.pointer(key)
                if pointer is None:
                    continue
                waiting = pointer.get("unavailable", [])
                kept = [span for span in waiting if span[3].get("status") not in (403, 451)]
                if len(kept) != len(waiting):
                    self._commit(key, self.directory(key), {**pointer, "unavailable": kept}, [])
                    cleared += 1
        return cleared

    def switch_source(self, key: SeriesKey, columns: bars.Columns, spans: list[list], source: str) -> bool:
        """Keep the current series unless every stored timestamp has a replacement."""
        with self.lock(key):
            held = self.read(key)["time"]
            if not np.isin(held, columns["time"], assume_unique=True).all():
                return False
            self.replace(key, columns, spans, source)
            return True

    def replace(self, key: SeriesKey, columns: bars.Columns, spans: list[list], source: str) -> dict:
        """Swap the whole series to another source's rows in one pointer replace."""
        with self.lock(key):
            directory = self.directory(key)
            directory.mkdir(parents=True, exist_ok=True)
            old = self.pointer(key) or {"revision": 0, "parts": {}}
            unit = partition_unit(key.timeframe, key.capability)
            is_tick = key.capability in _TICK_CAPABILITIES
            parts = {}
            if bars.length(columns):
                columns = _canonical_columns(key, columns)
                labels = partition_of(unit, columns["time"])
                stamp = datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')
                for value in np.unique(labels):
                    label = partition_label(unit, int(value))
                    name = f"{label}.{stamp}.parquet"
                    part = bars.take(columns, labels == value)
                    part = _dedupe_ticks(part, key.capability) if is_tick else bars.sort_unique(part)
                    self._write_part(directory / name, part, compression_level=3 if unit == "day" else 6)
                    parts[label] = name
            pointer = {"revision": old["revision"] + 1, "source": source, "spans": spans, "parts": parts}
            self._summarize(directory, pointer)
            self._commit(key, directory, pointer, list(old["parts"].values()))
            if self.on_delete and old.get("first") is not None and old.get("last") is not None:
                self.on_delete(key, old)
            if self.on_commit:
                self.on_commit(key, pointer)
            return pointer

    def bump(self, key: SeriesKey, revision: int) -> None:
        """Raise the revision (adjustment factors changed) without touching rows."""
        with self.lock(key):
            pointer = self.pointer(key)
            if pointer is None or pointer["revision"] >= revision:
                return
            pointer = {**pointer, "revision": revision}
            self._commit(key, self.directory(key), pointer, [])
            if self.on_commit:
                self.on_commit(key, pointer)

    def delete(self, key: SeriesKey) -> None:
        with self.lock(key):
            old = self.pointer(key)
            self._pointers.pop(key, None)
            shutil.rmtree(self.directory(key), ignore_errors=True)
            with self._pins:
                self.version += 1
            if self.on_delete and old is not None:
                self.on_delete(key, old)

    def move(self, key: SeriesKey, target: SeriesKey) -> None:
        """Another instrument's copy of the same series becomes ``target`` (instruments merged)."""
        self.delete(target)
        with self.lock(key), self.lock(target):
            old = self.pointer(key)
            self._pointers.pop(key, None)
            destination = self.directory(target)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(self.directory(key), destination)
            moved = self.pointer(target)
            with self._pins:
                self.version += 1
            if self.on_delete and old is not None:
                self.on_delete(key, old)
            if self.on_commit and moved is not None:
                self.on_commit(target, moved)
        source_root = self.root / key.instrument_id
        if source_root.is_dir() and not any(source_root.iterdir()):
            source_root.rmdir()

    def _summarize(self, directory: Path, pointer: dict) -> None:
        rows = size = 0
        first = last = None
        for name in pointer["parts"].values():
            metadata = pq.read_metadata(directory / name)
            rows += metadata.num_rows
            size += (directory / name).stat().st_size
            stats = metadata.row_group(0).column(0).statistics if metadata.num_row_groups else None
            if stats is not None and stats.has_min_max:
                first = stats.min if first is None else min(first, stats.min)
            if metadata.num_row_groups:
                tail = metadata.row_group(metadata.num_row_groups - 1).column(0).statistics
                if tail is not None and tail.has_min_max:
                    last = tail.max if last is None else max(last, tail.max)
        pointer.update(rows=rows, bytes=size, first=first, last=last)

    def _commit(self, key: SeriesKey, directory: Path, pointer: dict, stale: list[str]) -> None:
        _write_json_safe(directory / "pointer.json", pointer)
        unused = []
        with self._pins:
            self._pointers[key] = pointer
            self.version += 1
            for name in stale:
                if name not in pointer["parts"].values():
                    path = directory / name
                    # A reader that took the old pointer reads it to the end; the last one deletes it.
                    (self._doomed.add if path in self._reading else unused.append)(path)
        for path in unused:
            _patiently(lambda path=path: path.unlink(missing_ok=True))

    def _table(self, path: Path) -> pa.Table:
        with self._tables_lock:
            table = self._tables.get(path)
            if table is not None:
                self._tables.move_to_end(path)
                return table
        with pq.ParquetFile(path) as part:
            table = part.read(use_threads=False)
        with self._tables_lock:
            if path not in self._tables:
                self._tables[path] = table
                self._table_rows += table.num_rows
            while self._table_rows > TABLE_CACHE_ROWS and len(self._tables) > 1:
                _, old = self._tables.popitem(last=False)
                self._table_rows -= old.num_rows
        return table

    @staticmethod
    def _read_part(path: Path) -> bars.Columns:
        table = pq.read_table(path)
        return {name: table.column(name).to_numpy(zero_copy_only=False) for name in table.column_names}

    @staticmethod
    def _write_part(path: Path, columns: bars.Columns, *, compression_level: int = 6) -> None:
        arrays = {}
        for name, values in columns.items():
            arr = np.asarray(values)
            if arr.dtype == np.int32:
                arrays[name] = pa.array(arr, type=pa.int32())
            elif arr.dtype == np.int8:
                arrays[name] = pa.array(arr, type=pa.int8())
            elif np.issubdtype(arr.dtype, np.integer):
                arrays[name] = pa.array(arr.astype(np.int64, copy=False), type=pa.int64())
            elif arr.dtype.kind in ("U", "S", "O"):
                arrays[name] = pa.array(arr.tolist(), type=pa.string())
            else:
                arrays[name] = pa.array(arr.astype(np.float64, copy=False), type=pa.float64(), from_pandas=True)
        table = pa.table(arrays)
        try:
            pq.write_table(table, path, compression="zstd", compression_level=compression_level)
        except OSError as exc:
            if (
                getattr(exc, "errno", None) == 28
                or getattr(exc, "winerror", None) == 112
                or "No space" in str(exc)
                or "not enough space" in str(exc)
            ):
                raise MarketError("disk_full", t("The disk is full; Market stopped writing")) from exc
            raise


class DocumentStore:
    """Small JSON documents per instrument (corporate actions, factors).

    Market is the only writer, so a document read once is kept: a later read (a live bar's adjustment, on the
    event loop) touches no file. Callers treat what ``read`` returns as read-only and ``write`` a new value.
    """

    def __init__(self, root: Path, name: str):
        self.root = root / name
        self.root.mkdir(parents=True, exist_ok=True)
        self._documents: dict[str, dict | None] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.version: int = 0

    # One document's file steps share its lock: on Windows a file being replaced cannot be opened, and a file
    # open for reading cannot be replaced (both fail with PermissionError). A virus scanner or the search
    # indexer holds a new file the same way for a moment, so each step is tried a few times (_patiently).

    def _lock(self, instrument_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(instrument_id, threading.Lock())

    def read(self, instrument_id: str) -> dict | None:
        if instrument_id in self._documents:
            return self._documents[instrument_id]
        path = self.root / f"{instrument_id}.json"
        with self._lock(instrument_id):
            if instrument_id not in self._documents:
                try:
                    value = json.loads(_patiently(lambda: read_text_shared(path, encoding="utf-8")))
                except FileNotFoundError:
                    value = None
                self._documents[instrument_id] = value
            return self._documents[instrument_id]

    def write(self, instrument_id: str, value: dict) -> None:
        with self._lock(instrument_id):
            _write_json_safe(self.root / f"{instrument_id}.json", value)
            self._documents[instrument_id] = value
            with self._guard:
                self.version += 1

    def delete(self, instrument_id: str) -> None:
        with self._lock(instrument_id):
            (self.root / f"{instrument_id}.json").unlink(missing_ok=True)
            self._documents[instrument_id] = None
            with self._guard:
                self.version += 1

    def ids(self) -> list[str]:
        return [path.stem for path in self.root.glob("*.json")]


def _outside(start: int, end: int, spans) -> list[tuple[int, int]]:
    """The parts of [start, end) none of ``spans`` covers."""
    parts = [(start, end)]
    for a, b in spans:
        parts = [piece for lo, hi in parts for piece in ((lo, min(hi, a)), (max(lo, b), hi)) if piece[1] > piece[0]]
    return parts


def _patiently(step, tries: int = 8):
    """Run a file step again while Windows refuses it because another handle (a reader, a virus scanner,
    the search indexer) holds the file; about 1.4 s in all before the refusal stands."""
    for attempt in range(tries):
        try:
            return step()
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(0.05 * (attempt + 1))
