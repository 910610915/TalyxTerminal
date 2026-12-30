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

import errno
import hashlib
import json
import os
import shutil
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import numpy as np
import orjson
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk.atomic import read_bytes_shared, read_text_shared, write_json_atomic
from talyx_sdk.i18n import t

_ORIG_OS_REPLACE = os.replace
_PART_SEQ_LOCK = threading.Lock()
_PART_SEQ = 0
_HARDLINK_FALLBACK_ERRNOS = frozenset(
    code
    for name in ("EXDEV", "EPERM", "EACCES", "ENOTSUP", "EOPNOTSUPP", "EMLINK", "ENOSYS", "EINVAL")
    if (code := getattr(errno, name, None)) is not None
)
_HARDLINK_FALLBACK_WINERRORS = frozenset({1, 17, 50})


def _next_part_seq() -> int:
    global _PART_SEQ
    with _PART_SEQ_LOCK:
        _PART_SEQ += 1
        return _PART_SEQ


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Copy ``src`` to a fresh unique temporary file and atomically replace ``dst`` without touching existing inodes."""
    tmp = dst.parent / f".{dst.name}.{uuid4().hex[:12]}.tmp"
    try:
        shutil.copy2(src, tmp)
        _patiently(lambda: os.replace(tmp, dst))
    finally:
        with suppress(OSError):
            if tmp.exists():
                tmp.unlink()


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

from vocabulary.identity import is_sub_minute_timeframe, timeframe_nanoseconds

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


def is_tick_series(capability: str, timeframe: str | None) -> bool:
    """True for tick-level series (quotes, trades, and tick-granularity liquidations with timeframe=None)."""
    return capability in _TICK_CAPABILITIES or (capability == "liquidations" and timeframe is None)


def _is_multi_source_exempt(capability: str, timeframe: str | None) -> bool:
    """Tick liquidations (like trades/order_book) allow multi-source merges; periodic liquidations stay single-source."""
    return capability in ("trades", "order_book") or (capability == "liquidations" and timeframe is None)


def _canonical_columns(key: SeriesKey, columns: bars.Columns) -> bars.Columns:
    """Validate required columns and reject illegal NaN/Inf before writing to disk."""
    if not columns or not bars.length(columns):
        return columns
    if key.capability == "liquidations":
        is_tick = key.timeframe is None
        expected = bars.LIQUIDATION_TICK_COLUMNS if is_tick else bars.LIQUIDATION_PERIODIC_COLUMNS
        if is_tick and "eventId" not in columns:
            columns = {**columns, "eventId": np.full(bars.length(columns), "", dtype=object)}
    else:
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
        if name in ("time", "close_time", "flags", "side", "trade_id", "id", "levels", "eventId"):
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
    elif key.capability == "liquidations":
        times = np.asarray(columns["time"], dtype=np.int64)
        if key.timeframe is None:
            price = np.asarray(columns["price"], dtype=np.float64)
            size = np.asarray(columns["size"], dtype=np.float64)
            notional = np.asarray(columns["notionalUsd"], dtype=np.float64)
            for col_name, arr in (("price", price), ("size", size), ("notionalUsd", notional)):
                if np.isnan(arr).any() or np.isinf(arr).any() or (arr < 0).any():
                    raise MarketError("source_unavailable", t("Illegal value in liquidation column {name}", name=col_name))
            raw_sides = [str(v).strip().lower() for v in np.asarray(columns["side"]).tolist()]
            if any(s not in ("long", "short") for s in raw_sides):
                raise MarketError("source_unavailable", t("Illegal side value in liquidations"))
            raw_eids = ["" if v is None else str(v) for v in np.asarray(columns["eventId"]).tolist()]
            columns = {
                "time": times,
                "price": price,
                "size": size,
                "notionalUsd": notional,
                "side": np.asarray(raw_sides, dtype=object),
                "eventId": np.asarray(raw_eids, dtype=object),
            }
        else:
            long_usd = np.asarray(columns["longUsd"], dtype=np.float64)
            short_usd = np.asarray(columns["shortUsd"], dtype=np.float64)
            for col_name, arr in (("longUsd", long_usd), ("shortUsd", short_usd)):
                if np.isnan(arr).any() or np.isinf(arr).any() or (arr < 0).any():
                    raise MarketError("source_unavailable", t("Illegal value in liquidation column {name}", name=col_name))
            columns = {
                "time": times,
                "longUsd": long_usd,
                "shortUsd": short_usd,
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


# Decoded parts kept in memory (about 60 MB of one-minute bars); large/tick/sub-minute parts are never cached.
TABLE_CACHE_ROWS = 1_000_000
TABLE_CACHE_MAX_PART_ROWS = 200_000
_UNCACHED_CAPABILITIES = frozenset({"trades", "quotes", "order_book"})


def _should_cache_series(capability: str, timeframe: str | None) -> bool:
    """Exclude tick series (including tick liquidations) and sub-minute (< 1m) bars from the hot-table LRU cache."""
    if capability in _UNCACHED_CAPABILITIES or is_tick_series(capability, timeframe):
        return False
    return not (timeframe is not None and is_sub_minute_timeframe(timeframe))


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
    if capability in ("trades", "quotes", "order_book") or (capability == "liquidations" and timeframe is None):
        return "day"
    step = None if timeframe is None else timeframe_nanoseconds(timeframe)
    if step is None or step >= DAY_NS:
        return "all"
    if step < 60 * NS:
        return "day"
    return "month" if step <= 60 * NS else "year"


def _dedupe_ticks(columns: bars.Columns, capability: str) -> bars.Columns:
    """Sort tick/trade/liquidation columns by time and drop exact duplicates while preserving distinct same-ns events."""
    n = bars.length(columns)
    if n == 0:
        return columns
    order = np.argsort(columns["time"], kind="mergesort")
    sorted_cols = {name: np.asarray(arr)[order] for name, arr in columns.items()}
    if n <= 1:
        return sorted_cols
    t_arr = sorted_cols["time"]
    if capability == "liquidations":
        p_arr = sorted_cols["price"]
        s_arr = sorted_cols["size"]
        side_arr = sorted_cols["side"]
        id_arr = sorted_cols.get("eventId")
        keep = np.ones(n, dtype=bool)
        seen_eids: set[str] = set()
        seen_tups: set[tuple[int, str, float, float]] = set()
        for k in range(n):
            raw_eid = id_arr[k] if id_arr is not None else None
            eid = "" if raw_eid is None else str(raw_eid).strip()
            has_eid = bool(eid and eid.lower() != "none")
            tup = (int(t_arr[k]), str(side_arr[k]), float(p_arr[k]), float(s_arr[k]))
            if (has_eid and eid in seen_eids) or tup in seen_tups:
                keep[k] = False
                continue
            if has_eid:
                seen_eids.add(eid)
            seen_tups.add(tup)
        return {name: arr[keep] for name, arr in sorted_cols.items()}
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


def _strip_spans(columns: bars.Columns, spans: Sequence[tuple[int, int]]) -> bars.Columns:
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
    replace_spans: Sequence[tuple[int, int]] = (),
) -> bars.Columns:
    """Merge tick/trade columns: drop stale rows inside authoritative ``replace_spans``, then deduplicate exact matches."""
    if capability in ("trades", "liquidations") and replace_spans:
        previous = _strip_spans(previous, list(replace_spans))
    if not bars.length(previous):
        return _dedupe_ticks(incoming, capability)
    if not bars.length(incoming):
        return _dedupe_ticks(previous, capability)
    names = [name for name in incoming if name in previous]
    for opt_col in ("trade_id", "id", "eventId"):
        if (opt_col in incoming or opt_col in previous) and opt_col not in names:
            names.append(opt_col)
    prev_n = bars.length(previous)
    inc_n = bars.length(incoming)
    merged: dict[str, np.ndarray] = {}
    for name in names:
        p_arr = np.asarray(previous[name]) if name in previous else np.full(prev_n, "", dtype=object)
        i_arr = np.asarray(incoming[name]) if name in incoming else np.full(inc_n, "", dtype=object)
        if name in ("trade_id", "id", "eventId"):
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


class ReplaceTransaction:
    """Streaming, disk-staged series replacement transaction.

    Chunks are written directly to immutable Parquet parts on disk as they arrive (never buffering the whole
    series in RAM), then atomically installed via ``pointer.json`` on ``commit()`` or deleted on ``abort()``.
    """

    def __init__(self, store: SeriesStore, key: SeriesKey, source: str):
        self.store = store
        self.key = key
        self.source = source
        self.directory = store.directory(key)
        self._tx_id = uuid4().hex[:12]
        self._seq = 0
        self._unit = partition_unit(key.timeframe, key.capability)
        self._is_tick = is_tick_series(key.capability, key.timeframe)
        self._parts: dict[str, str] = {}
        self._part_hashes: dict[str, str] = {}
        self._spans: list[list] = []
        self._repaired: dict[int, dict] = {}
        self._staged_days: set[int] = set()
        self._created_paths: set[Path] = set()
        self._closed = False

    @property
    def has_rows(self) -> bool:
        return bool(self._parts)

    def __enter__(self) -> ReplaceTransaction:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if not self._closed:
            self.abort()

    def _next_part_name(self, label: str) -> str:
        self._seq += 1
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        return f"{label}.{stamp}.tx{self._tx_id}_{self._seq}.parquet"

    def _register_staged(self, path: Path) -> None:
        self._created_paths.add(path)
        with self.store._pins:
            self.store._staged.add(path)

    def _drop_staged(self, path: Path) -> None:
        self._created_paths.discard(path)
        with self.store._pins:
            self.store._staged.discard(path)
        _patiently(lambda p=path: p.unlink(missing_ok=True))

    def write_staged(
        self,
        columns: bars.Columns | None = None,
        *,
        fetched: list[tuple[int, int]] = (),
        none: list[tuple[int, int]] = (),
        repaired: list[dict] = (),
    ) -> None:
        if self._closed:
            raise RuntimeError("ReplaceTransaction is already closed")
        self.directory.mkdir(parents=True, exist_ok=True)
        compression_level = 3 if self._unit == "day" else 6
        if columns and bars.length(columns):
            columns = _canonical_columns(self.key, columns)
            times = np.asarray(columns["time"], dtype=np.int64)
            self._staged_days.update(int(day) for day in np.unique(times // DAY_NS).tolist())
            labels = partition_of(self._unit, times)
            for value in np.unique(labels):
                label = partition_label(self._unit, int(value))
                part = bars.take(columns, labels == value)
                prev_name = self._parts.get(label)
                if prev_name is not None:
                    previous = _canonical_columns(self.key, self.store._read_part(self.directory / prev_name))
                    part = (
                        _merge_ticks(previous, part, self.key.capability)
                        if self._is_tick
                        else bars.merge(previous, part)
                    )
                else:
                    part = _dedupe_ticks(part, self.key.capability) if self._is_tick else bars.sort_unique(part)
                name = self._next_part_name(label)
                target_path = self.directory / name
                self._register_staged(target_path)
                self._part_hashes[name] = self.store._write_part(
                    target_path, part, compression_level=compression_level
                )
                self._parts[label] = name
                if prev_name is not None:
                    self._part_hashes.pop(prev_name, None)
                    self._drop_staged(self.directory / prev_name)
        for item in repaired:
            self._repaired[int(item["time"])] = item
        for start, end in fetched:
            self._spans = Spans.add(self._spans, start, end, "have")
        for start, end in none:
            self._spans = Spans.add(self._spans, start, end, "none")

    def staged_times(self) -> np.ndarray:
        """Read all ``time`` values currently staged on disk (used lazily on out-of-order bar imports)."""
        if not self._parts:
            return np.empty(0, dtype=np.int64)
        chunks: list[np.ndarray] = []
        for name in self._parts.values():
            table = pq.read_table(self.directory / name, columns=["time"])
            if table.num_rows:
                chunks.append(table.column("time").to_numpy(zero_copy_only=False).astype(np.int64, copy=False))
        if not chunks:
            return np.empty(0, dtype=np.int64)
        return chunks[0] if len(chunks) == 1 else np.concatenate(chunks)

    def _existing_held_days(self, pointer: dict | None) -> set[int]:
        if pointer is None or not pointer.get("parts"):
            return set()
        held_days: set[int] = set()
        for name in pointer["parts"].values():
            table = pq.read_table(self.directory / name, columns=["time"])
            if table.num_rows:
                times = table.column("time").to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
                held_days.update(int(day) for day in np.unique(times // DAY_NS).tolist())
        return held_days

    def commit(self, *, min_overlap: float | None = None, spans: list[list] | None = None) -> dict | None:
        if self._closed:
            raise RuntimeError("ReplaceTransaction is already closed")
        with self.store.lock(self.key):
            old = self.store.pointer(self.key)
            if min_overlap is not None:
                held_days = self._existing_held_days(old)
                if held_days:
                    if not self._staged_days or (len(held_days & self._staged_days) / len(held_days)) < min_overlap:
                        self.abort()
                        return None
            self.directory.mkdir(parents=True, exist_ok=True)
            old_meta = old or {"revision": 0, "parts": {}}
            final_spans = list(spans) if spans is not None else list(self._spans)
            pointer: dict = {
                "revision": old_meta["revision"] + 1,
                "source": self.source,
                "spans": final_spans,
                "parts": dict(self._parts),
            }
            active_names = set(self._parts.values())
            hashes = {k: v for k, v in self._part_hashes.items() if k in active_names}
            if hashes:
                pointer["partHashes"] = hashes
            if self._repaired:
                pointer["repaired"] = sorted(self._repaired.values(), key=lambda item: int(item["time"]))
            self.store._summarize(self.directory, pointer)
            self.store._commit(self.key, self.directory, pointer, list(old_meta["parts"].values()))
            with self.store._pins:
                self.store._staged.difference_update(self._created_paths)
            self._created_paths.clear()
            self._closed = True
            if self.store.on_delete and old_meta.get("first") is not None and old_meta.get("last") is not None:
                self.store.on_delete(self.key, old_meta)
            if self.store.on_commit:
                self.store.on_commit(self.key, pointer)
            return pointer

    def abort(self) -> None:
        if self._closed:
            return
        self._closed = True
        paths = list(self._created_paths)
        self._created_paths.clear()
        with self.store._pins:
            self.store._staged.difference_update(paths)
        for path in paths:
            _patiently(lambda p=path: p.unlink(missing_ok=True))
        if self.directory.is_dir() and not (self.directory / "pointer.json").exists():
            with suppress(OSError):
                if not any(self.directory.iterdir()):
                    self.directory.rmdir()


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
        self._staged: set[Path] = set()

    @staticmethod
    def _new_part_name(label: str) -> str:
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        return f"{label}.{stamp}.{_next_part_seq()}.parquet"

    def directory(self, key: SeriesKey) -> Path:
        return self.root / key.instrument_id / key.name

    def lock(self, key: SeriesKey) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    @contextmanager
    def lock_many(self, *keys: SeriesKey):
        """Acquire locks for all ``keys`` in canonical order to prevent AB-BA deadlocks."""
        ordered = sorted(
            set(keys),
            key=lambda k: (str(self.directory(k)), k.instrument_id, k.name),
        )
        with ExitStack() as stack:
            for key in ordered:
                stack.enter_context(self.lock(key))
            yield

    @contextmanager
    def pin(self, key: SeriesKey):
        """Pin ``key``'s current pointer and part files for safe concurrent reading/linking."""
        pointer, paths = self._pinned(key)
        try:
            yield pointer, paths
        finally:
            self._unpin(paths)

    def begin_replace(self, key: SeriesKey, source: str) -> ReplaceTransaction:
        """Start a streaming, disk-staged replacement transaction for ``key``."""
        return ReplaceTransaction(self, key, source)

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
            parent = path.parent
            if parent.is_dir() and not (parent / "pointer.json").exists():
                with suppress(OSError):
                    if not any(parent.iterdir()):
                        parent.rmdir()

    def _invalidate_tables(self, paths: list[Path]) -> None:
        if not paths:
            return
        with self._tables_lock:
            for path in paths:
                old = self._tables.pop(path, None)
                if old is not None:
                    self._table_rows -= old.num_rows

    def _invalidate_tables_in(self, directory: Path) -> None:
        with self._tables_lock:
            stale = [p for p in self._tables if p.parent == directory]
            for path in stale:
                old = self._tables.pop(path, None)
                if old is not None:
                    self._table_rows -= old.num_rows

    def _cleanup_series_dir(self, s_dir: Path) -> int:
        removed = 0
        ptr_path = s_dir / "pointer.json"
        if not ptr_path.is_file():
            for child in list(s_dir.iterdir()):
                if not child.is_file():
                    continue
                with self._pins:
                    if child in self._reading or child in self._staged:
                        continue
                with suppress(OSError):
                    child.unlink(missing_ok=True)
                    removed += 1
            with suppress(OSError):
                if not any(s_dir.iterdir()):
                    s_dir.rmdir()
            return removed
        try:
            pointer = orjson.loads(read_bytes_shared(ptr_path))
        except (OSError, ValueError):
            return 0
        active = set((pointer.get("parts") or {}).values())
        for child in list(s_dir.iterdir()):
            if not child.is_file() or child.name == "pointer.json":
                continue
            if child.suffix == ".parquet" and child.name not in active:
                with self._pins:
                    if child in self._reading or child in self._staged:
                        continue
                with suppress(OSError):
                    child.unlink(missing_ok=True)
                    removed += 1
            elif child.suffix == ".tmp":
                with suppress(OSError):
                    child.unlink(missing_ok=True)
                    removed += 1
        return removed

    def cleanup_orphans(self) -> int:
        """Remove crash-orphan unreferenced Parquet/tmp files and pointerless empty series directories."""
        removed = 0
        if not self.root.is_dir():
            return 0
        try:
            inst_dirs = [entry for entry in os.scandir(self.root) if entry.is_dir()]
        except FileNotFoundError:
            return 0
        for inst_entry in inst_dirs:
            try:
                series_dirs = [entry for entry in os.scandir(inst_entry.path) if entry.is_dir()]
            except FileNotFoundError:
                continue
            for s_entry in series_dirs:
                removed += self._cleanup_series_dir(Path(s_entry.path))
        return removed

    def part_sha256(self, key: SeriesKey, label: str, path: Path | None = None) -> str:
        """Return cached SHA-256 of an immutable part; lazily backfill into ``pointer.json`` under ``lock(key)``
        WITHOUT incrementing ``revision`` (preserving downstream freeze consistency)."""
        pointer = self.pointer(key)
        if pointer is None:
            if path is not None:
                return _file_sha256(path)
            raise MarketError("not_found", t("Series pointer not found"))
        filename = (pointer.get("parts") or {}).get(label)
        if filename is None:
            if path is not None:
                return _file_sha256(path)
            raise MarketError("not_found", t("Series part {label} not found", label=label))
        hashes = pointer.get("partHashes")
        if isinstance(hashes, dict) and isinstance(hashes.get(filename), str) and len(hashes[filename]) == 64:
            return hashes[filename]
        target = path if path is not None else (self.directory(key) / filename)
        sha = _file_sha256(target)
        with self.lock(key):
            cur = self.pointer(key)
            if cur is not None and (cur.get("parts") or {}).get(label) == filename:
                cur_hashes = dict(cur.get("partHashes") or {})
                if cur_hashes.get(filename) != sha:
                    active_names = set((cur.get("parts") or {}).values())
                    cur_hashes = {k: v for k, v in cur_hashes.items() if k in active_names}
                    cur_hashes[filename] = sha
                    updated = {**cur, "partHashes": cur_hashes}
                    _write_json_safe(self.directory(key) / "pointer.json", updated)
                    with self._pins:
                        self._pointers[key] = updated
        return sha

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
        cacheable = _should_cache_series(key.capability, key.timeframe)
        with self.pin(key) as (pointer, _pinned):
            if pointer is None or not pointer["parts"]:
                return {}
            unit = partition_unit(key.timeframe, key.capability)
            directory = self.directory(key)
            tables = []
            for label in sorted(pointer["parts"]):
                lo, hi = partition_bounds(unit, label)
                if (end is not None and lo >= end) or (start is not None and hi <= start):
                    continue
                part_path = directory / pointer["parts"][label]
                part_table = self._table(part_path) if cacheable else pq.read_table(part_path)
                tables.append(_between(part_table, start, end))
        if not tables:
            return {}
        table = pa.concat_tables(tables, promote_options="default")
        return {name: table.column(name).to_numpy(zero_copy_only=False) for name in table.column_names}

    def last_rows(self, key: SeriesKey, before: int | None, limit: int) -> bars.Columns:
        """The newest ``limit`` rows strictly before ``before``, reading parts newest first."""
        cacheable = _should_cache_series(key.capability, key.timeframe)
        with self.pin(key) as (pointer, _pinned):
            if pointer is None or not pointer["parts"]:
                return {}
            unit = partition_unit(key.timeframe, key.capability)
            collected, count = [], 0
            for label in sorted(pointer["parts"], reverse=True):
                lo, _hi = partition_bounds(unit, label)
                if before is not None and lo >= before:
                    continue
                part_path = self.directory(key) / pointer["parts"][label]
                part_table = self._table(part_path) if cacheable else pq.read_table(part_path)
                table = _between(part_table, None, before)
                if table.num_rows:
                    collected.append(table)
                    count += table.num_rows
                if count >= limit:
                    break
        if not collected:
            return {}
        table = pa.concat_tables(collected[::-1], promote_options="default").sort_by("time")
        table = table.slice(max(table.num_rows - limit, 0))
        return {name: table.column(name).to_numpy(zero_copy_only=False) for name in table.column_names}

    def write(self, key: SeriesKey, columns: bars.Columns | None, *, fetched: Sequence[tuple[int, int]] = (),
              none: Sequence[tuple[int, int]] = (), unavailable: Sequence[tuple[int, int, int, dict]] = (),
              provisional_spans: Sequence[tuple[int, int]] = (),
              source: str | None = None, revision: int | None = None, repaired: Sequence[dict] = ()) -> dict:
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
                and not _is_multi_source_exempt(key.capability, key.timeframe)
            ):
                raise MarketError("invalid_input", t("A series holds one source's rows; switch sources by replacing it"))
            pointer = json.loads(json.dumps(old))
            part_hashes: dict[str, str] = dict(pointer.get("partHashes") or {})
            if source is not None and old["source"] != source and not old["parts"]:
                pointer.update(spans=[], unavailable=[])
                pointer.pop("provisionalSpans", None)
            changed = False
            stale = []
            written_labels: set[str] = set()
            unit = partition_unit(key.timeframe, key.capability)
            is_tick = is_tick_series(key.capability, key.timeframe)
            existing_have = [span for span in old.get("spans", ()) if span[2] == "have"]
            replace_spans = (
                [
                    span
                    for a, b in fetched
                    if b > a
                    for span in Spans.missing(existing_have, a, b)
                ]
                if (key.capability == "trades" or (key.capability == "liquidations" and is_tick))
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
                    name = self._new_part_name(label)
                    part_hashes[name] = self._write_part(directory / name, part, compression_level=compression_level)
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
                        name = self._new_part_name(label)
                        part_hashes[name] = self._write_part(directory / name, stripped, compression_level=compression_level)
                        pointer["parts"][label] = name
                    else:
                        del pointer["parts"][label]
                    changed = True
            active_names = set(pointer["parts"].values())
            pruned_hashes = {k: v for k, v in part_hashes.items() if k in active_names}
            if pruned_hashes:
                pointer["partHashes"] = pruned_hashes
            else:
                pointer.pop("partHashes", None)
            for start, end in fetched:
                pointer["spans"] = Spans.add(pointer["spans"], start, end, "have")
            for start, end in none:
                pointer["spans"] = Spans.add(pointer["spans"], start, end, "none")
            prov = list(pointer.get("provisionalSpans") or [])
            if provisional_spans:
                for p_start, p_end in provisional_spans:
                    if p_end > p_start:
                        prov = Spans.add(prov, p_start, p_end, "have")
            authoritative = [*fetched, *none]
            if prov and authoritative:
                trimmed: list[list] = []
                for p_start, p_end, p_kind in prov:
                    for rem_a, rem_b in _outside(p_start, p_end, authoritative):
                        trimmed = Spans.add(trimmed, rem_a, rem_b, p_kind)
                prov = trimmed
            if prov:
                pointer["provisionalSpans"] = prov
            else:
                pointer.pop("provisionalSpans", None)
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

    def switch_source(
        self,
        key: SeriesKey,
        columns: bars.Columns,
        spans: list[list],
        source: str,
        *,
        min_overlap: float = 0.98,
    ) -> bool:
        """Keep the current series unless at least ``min_overlap`` (default 98%) of stored trading days are covered."""
        with self.begin_replace(key, source) as tx:
            if columns and bars.length(columns):
                tx.write_staged(columns)
            return tx.commit(min_overlap=min_overlap, spans=spans) is not None

    def replace(self, key: SeriesKey, columns: bars.Columns, spans: list[list], source: str) -> dict:
        """Swap the whole series to another source's rows in one pointer replace."""
        with self.begin_replace(key, source) as tx:
            if columns and bars.length(columns):
                tx.write_staged(columns)
            committed = tx.commit(spans=spans)
            assert committed is not None
            return committed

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
            directory = self.directory(key)
            stale_paths = [directory / name for name in (old.get("parts") or {}).values()] if old else []
            self._invalidate_tables_in(directory)
            unused: list[Path] = []
            pinned_any = False
            with self._pins:
                self._pointers.pop(key, None)
                self.version += 1
                for path in stale_paths:
                    if path in self._reading:
                        self._doomed.add(path)
                        pinned_any = True
                    else:
                        unused.append(path)
            ptr_path = directory / "pointer.json"
            if ptr_path.exists():
                _patiently(lambda: ptr_path.unlink(missing_ok=True))
            for path in unused:
                _patiently(lambda path=path: path.unlink(missing_ok=True))
            if not pinned_any:
                shutil.rmtree(directory, ignore_errors=True)
            if self.on_delete and old is not None:
                self.on_delete(key, old)

    def _allocate_unique_part_path(self, destination: Path, original_name: str) -> tuple[str, Path]:
        stem = Path(original_name).stem
        while True:
            candidate_name = f"{stem}.mv{_next_part_seq()}_{uuid4().hex[:8]}.parquet"
            candidate = destination / candidate_name
            with self._pins:
                in_use = candidate in self._reading or candidate in self._staged
            if not in_use and not candidate.exists():
                return candidate_name, candidate

    def _link_or_copy_part(self, src_file: Path, destination: Path, preferred_name: str) -> str:
        """Install ``src_file`` into ``destination`` without ever overwriting an existing or pinned file."""
        dst_name = preferred_name
        dst_file = destination / dst_name
        with self._pins:
            is_pinned = dst_file in self._reading or dst_file in self._staged
            if dst_file in self._reading:
                self._doomed.add(dst_file)
        if is_pinned or dst_file.exists():
            if not is_pinned:
                with suppress(OSError):
                    _patiently(lambda p=dst_file: p.unlink(missing_ok=True))
            if is_pinned or dst_file.exists():
                dst_name, dst_file = self._allocate_unique_part_path(destination, preferred_name)
        while True:
            try:
                os.link(src_file, dst_file)
                return dst_name
            except FileExistsError:
                dst_name, dst_file = self._allocate_unique_part_path(destination, preferred_name)
            except OSError as exc:
                winerr = getattr(exc, "winerror", None)
                if exc.errno not in _HARDLINK_FALLBACK_ERRNOS and winerr not in _HARDLINK_FALLBACK_WINERRORS:
                    raise
                if dst_file.exists():
                    dst_name, dst_file = self._allocate_unique_part_path(destination, preferred_name)
                _atomic_copy_file(src_file, dst_file)
                return dst_name

    def _copy_series_files_into(self, src_dir: Path, destination: Path, pointer: dict | None) -> None:
        """Copy/hardlink active part files and atomically install ``pointer.json`` into ``destination``.

        Never overwrites an existing or pinned destination file: allocates a fresh part filename on
        collision and updates the target ``pointer.json`` ``parts`` / ``partHashes`` maps accordingly.
        """
        destination.mkdir(parents=True, exist_ok=True)
        src_ptr = src_dir / "pointer.json"
        ptr_data = orjson.loads(read_bytes_shared(src_ptr)) if src_ptr.is_file() else None
        effective_ptr = ptr_data if isinstance(ptr_data, dict) else pointer
        active = set((effective_ptr.get("parts") or {}).values()) if effective_ptr else set()
        renamed: dict[str, str] = {}
        for child in src_dir.iterdir():
            if not child.is_file() or child.name == "pointer.json":
                continue
            if child.suffix == ".parquet" and active and child.name not in active:
                continue
            if child.suffix == ".parquet":
                installed_name = self._link_or_copy_part(child, destination, child.name)
                if installed_name != child.name:
                    renamed[child.name] = installed_name
            else:
                _atomic_copy_file(child, destination / child.name)
        if isinstance(ptr_data, dict):
            if renamed:
                ptr_data = dict(ptr_data)
                ptr_data["parts"] = {
                    label: renamed.get(name, name)
                    for label, name in (ptr_data.get("parts") or {}).items()
                }
                if isinstance(ptr_data.get("partHashes"), dict):
                    ptr_data["partHashes"] = {
                        renamed.get(name, name): digest
                        for name, digest in ptr_data["partHashes"].items()
                    }
            _write_json_safe(destination / "pointer.json", ptr_data)

    def _retire_moved_source(self, key: SeriesKey, src_dir: Path, stale_paths: list[Path]) -> None:
        unused: list[Path] = []
        pinned_any = False
        with self._pins:
            self._pointers.pop(key, None)
            for path in stale_paths:
                if path in self._reading:
                    self._doomed.add(path)
                    pinned_any = True
                else:
                    unused.append(path)
        ptr_path = src_dir / "pointer.json"
        if ptr_path.exists():
            _patiently(lambda: ptr_path.unlink(missing_ok=True))
        for path in unused:
            _patiently(lambda p=path: p.unlink(missing_ok=True))
        if not pinned_any and src_dir.is_dir():
            for child in list(src_dir.iterdir()):
                if not child.is_file():
                    continue
                with self._pins:
                    if child in self._reading or child in self._staged:
                        continue
                with suppress(OSError):
                    child.unlink(missing_ok=True)
        if src_dir.is_dir() and not any(src_dir.iterdir()):
            with suppress(OSError):
                src_dir.rmdir()

    def move(self, key: SeriesKey, target: SeriesKey) -> None:
        """Another instrument's copy of the same series becomes ``target`` (instruments merged)."""
        if key == target:
            return
        with self.lock_many(key, target):
            self.delete(target)
            old = self.pointer(key)
            src_dir = self.directory(key)
            destination = self.directory(target)
            stale_paths = [src_dir / name for name in (old.get("parts") or {}).values()] if old else []
            self._invalidate_tables_in(src_dir)
            self._invalidate_tables_in(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if src_dir.is_dir():
                # Always hardlink/copy into destination then atomically retire src_dir under _pins so
                # concurrent readers pinning key never race against a directory rename.
                self._copy_series_files_into(src_dir, destination, old)
                self._retire_moved_source(key, src_dir, stale_paths)
            else:
                with self._pins:
                    self._pointers.pop(key, None)
            with self._pins:
                self._pointers.pop(target, None)
            moved = self.pointer(target)
            with self._pins:
                self.version += 1
            if self.on_delete and old is not None:
                self.on_delete(key, old)
            if self.on_commit and moved is not None:
                self.on_commit(target, moved)
        source_root = self.root / key.instrument_id
        if source_root.is_dir() and not any(source_root.iterdir()):
            with suppress(OSError):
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
        stale_paths = [directory / name for name in stale if name not in pointer["parts"].values()]
        self._invalidate_tables(stale_paths)
        with self._pins:
            self._pointers[key] = pointer
            self.version += 1
            for path in stale_paths:
                # A reader that took the old pointer reads it to the end; the last one deletes it.
                (self._doomed.add if path in self._reading else unused.append)(path)
        for path in unused:
            _patiently(lambda path=path: path.unlink(missing_ok=True))

    def _table(self, path: Path, *, cacheable: bool = True) -> pa.Table:
        if not cacheable:
            with pq.ParquetFile(path) as part:
                return part.read(use_threads=False)
        with self._tables_lock:
            table = self._tables.get(path)
            if table is not None:
                self._tables.move_to_end(path)
                return table
        with pq.ParquetFile(path) as part:
            table = part.read(use_threads=False)
        if table.num_rows > TABLE_CACHE_MAX_PART_ROWS:
            return table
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
    def _write_part(path: Path, columns: bars.Columns, *, compression_level: int = 6) -> str:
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
        return _file_sha256(path)


class DocumentStore:
    """Small JSON documents per instrument (corporate actions, factors, research).

    Market is the only writer. By default (``max_cached=None``) documents read once stay cached in
    memory so high-frequency readers (e.g. live bar adjustment via ``actions``) touch no file.
    Callers storing bulk research documents (``financials``, ``shares``, ``financials_raw``) pass a
    small ``max_cached`` LRU bound (or ``0`` to disable caching) to bound resident memory.
    Callers treat what ``read`` returns as read-only and ``write`` a new value.
    """

    def __init__(self, root: Path, name: str, *, max_cached: int | None = None):
        from collections import OrderedDict

        self.root = root / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_cached = max_cached
        self._documents: dict[str, dict | None] = OrderedDict() if max_cached is not None else {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.version: int = 0

    # One document's file steps share its lock: on Windows a file being replaced cannot be opened, and a file
    # open for reading cannot be replaced (both fail with PermissionError). A virus scanner or the search
    # indexer holds a new file the same way for a moment, so each step is tried a few times (_patiently).

    def _lock(self, instrument_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(instrument_id, threading.Lock())

    def _cache_put_locked(self, instrument_id: str, value: dict | None) -> None:
        if self.max_cached is None:
            self._documents[instrument_id] = value
            return
        if self.max_cached <= 0:
            return
        if value is None:
            self._documents.pop(instrument_id, None)
            return
        docs = self._documents
        docs[instrument_id] = value
        docs.move_to_end(instrument_id)  # type: ignore[attr-defined]
        while len(docs) > self.max_cached:
            docs.popitem(last=False)  # type: ignore[call-arg]

    def read_uncached(self, instrument_id: str) -> dict | None:
        """Read directly from disk under the document lock without populating ``_documents``."""
        path = self.root / f"{instrument_id}.json"
        with self._lock(instrument_id):
            try:
                return json.loads(_patiently(lambda: read_text_shared(path, encoding="utf-8")))
            except FileNotFoundError:
                return None

    def read(self, instrument_id: str) -> dict | None:
        if self.max_cached is None:
            if instrument_id in self._documents:
                return self._documents[instrument_id]
        elif self.max_cached > 0:
            with self._guard:
                if instrument_id in self._documents:
                    self._documents.move_to_end(instrument_id)  # type: ignore[attr-defined]
                    return self._documents[instrument_id]
        else:
            return self.read_uncached(instrument_id)
        path = self.root / f"{instrument_id}.json"
        with self._lock(instrument_id):
            with self._guard:
                if instrument_id in self._documents:
                    if self.max_cached is not None:
                        self._documents.move_to_end(instrument_id)  # type: ignore[attr-defined]
                    return self._documents[instrument_id]
            try:
                value = json.loads(_patiently(lambda: read_text_shared(path, encoding="utf-8")))
            except FileNotFoundError:
                value = None
            with self._guard:
                self._cache_put_locked(instrument_id, value)
            return value

    def write(self, instrument_id: str, value: dict) -> None:
        with self._lock(instrument_id):
            _write_json_safe(self.root / f"{instrument_id}.json", value)
            with self._guard:
                self._cache_put_locked(instrument_id, value)
                self.version += 1

    def delete(self, instrument_id: str) -> None:
        with self._lock(instrument_id):
            (self.root / f"{instrument_id}.json").unlink(missing_ok=True)
            with self._guard:
                if self.max_cached is None:
                    self._documents[instrument_id] = None
                else:
                    self._documents.pop(instrument_id, None)
                self.version += 1

    def clear_cache(self) -> None:
        with self._guard:
            self._documents.clear()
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
