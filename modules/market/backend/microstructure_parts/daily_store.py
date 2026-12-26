"""Daily-partitioned high-frequency storage helpers under the unified ``SeriesStore`` layout.

All ``trades`` and ``order_book`` data lives under ``SeriesStore``'s canonical ``SeriesKey`` +
``pointer.json`` layout using the ``"day"`` (``YYYY-MM-DD``) partition unit. This module provides:
- Trade column canonicalization with ``trade_id`` preservation and dedupe.
- Throttled order-book snapshot buffering so 10-100Hz WS feeds flush once per minute rollover
  (or periodic interval) instead of rewriting Parquet on every frame.
- Idempotent monthly (``YYYY-MM``) to daily (``YYYY-MM-DD``) part migration safe against mixed
  v6/v7 states (such as importing an older v6 Profile backup into an existing v7 ``data/series/``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

from .. import bars
from ..common import NS
from ..microstructure_calc import bin_order_book
from ..store import (
    SeriesKey,
    SeriesStore,
    _dedupe_ticks,
    _merge_ticks,
    partition_label,
    partition_of,
)

DAILY_CAPABILITIES = frozenset({"trades", "quotes", "order_book"})
TRADE_FLUSH_ROWS = 2000
TRADE_FLUSH_INTERVAL_S = 5.0
ORDERBOOK_FLUSH_INTERVAL_S = 15.0


def is_daily_label(label: str) -> bool:
    return len(label) == 10 and label[4] == "-" and label[7] == "-"


def is_monthly_label(label: str) -> bool:
    return len(label) == 7 and label[4] == "-"


def normalize_trade_columns(trades: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Canonicalize trade arrays and preserve ``trade_id`` as an object/string column when present."""
    normalized: dict[str, np.ndarray] = {
        "time": np.asarray(trades["time"], dtype=np.int64),
        "price": np.asarray(trades["price"], dtype=np.float64),
        "size": np.asarray(trades["size"], dtype=np.float64),
        "side": np.asarray(trades["side"], dtype=np.int8),
    }
    raw_ids = trades.get("trade_id")
    if raw_ids is None:
        raw_ids = trades.get("id")
    if raw_ids is not None:
        arr = np.asarray(raw_ids)
        normalized["trade_id"] = np.asarray(
            ["" if x is None else str(x) for x in arr.tolist()],
            dtype=object,
        )
    return normalized


def write_daily_trades(
    store: SeriesStore,
    key: SeriesKey,
    trades: dict[str, np.ndarray],
    *,
    source: str,
    fetched: list[tuple[int, int]] = (),
    revision: int | None = None,
) -> dict[str, Any]:
    """Write trades into daily-partitioned ``SeriesStore`` preserving ``trade_id`` and spans."""
    normalized = normalize_trade_columns(trades)
    return store.write(key, normalized, fetched=fetched, source=source, revision=revision)


def write_daily_order_book_batch(
    store: SeriesStore,
    key: SeriesKey,
    buckets: dict[int, str],
    *,
    source: str,
) -> dict[str, Any] | None:
    """Persist one or more 1-minute binned order-book snapshots in a single daily-partition write."""
    if not buckets:
        return None
    ordered_ts = sorted(buckets)
    cols: bars.Columns = {
        "time": np.asarray(ordered_ts, dtype=np.int64),
        "levels": np.asarray([buckets[t] for t in ordered_ts], dtype=object),
    }
    fetched = [(t, t + 60 * NS) for t in ordered_ts]
    return store.write(key, cols, fetched=fetched, source=source)


@dataclass
class OrderBookThrottleBuffer:
    """Coalesces high-frequency WS order-book frames into 1-minute buckets before disk flush."""

    flush_interval_s: float = ORDERBOOK_FLUSH_INTERVAL_S
    pending: dict[int, str] = field(default_factory=dict)
    active_bucket: int | None = None
    last_flush_mono: float = 0.0
    last_event_ts: int | None = None

    def update(self, ts_ns: int, bids: list, asks: list, price_step: float, now_mono: float) -> bool:
        """Record latest frame for ``ts_ns``'s minute bucket; returns True when ready to flush."""
        bucket = ts_ns - (ts_ns % (60 * NS))
        binned = bin_order_book(bids, asks, price_step)
        payload = json.dumps(binned, separators=(",", ":"))
        rolled = self.active_bucket is not None and bucket != self.active_bucket
        self.pending[bucket] = payload
        self.active_bucket = bucket
        self.last_event_ts = ts_ns
        if rolled:
            return True
        if self.last_flush_mono <= 0.0:
            self.last_flush_mono = now_mono
            return True
        return (now_mono - self.last_flush_mono) >= self.flush_interval_s

    def drain(self, now_mono: float) -> dict[int, str]:
        if not self.pending:
            return {}
        out = dict(self.pending)
        self.pending.clear()
        self.last_flush_mono = now_mono
        return out


def migrate_monthly_to_daily(store: SeriesStore) -> dict[str, int]:
    """Idempotently split legacy ``YYYY-MM`` parts of ``trades``/``order_book`` into ``YYYY-MM-DD`` parts.

    Safe to re-run and safe on mixed monthly+daily directories (e.g. importing a v6 Profile backup
    into an already-v7 ``data/series/`` directory).
    """
    stats = {"series_migrated": 0, "series_skipped": 0, "parts_split": 0}
    for key in list(store.keys(environment=None)):
        if key.capability not in DAILY_CAPABILITIES:
            continue
        with store.lock(key):
            pointer = store.pointer(key)
            if pointer is None or not pointer.get("parts"):
                stats["series_skipped"] += 1
                continue
            parts: dict[str, str] = dict(pointer["parts"])
            monthly_labels = [label for label in parts if is_monthly_label(label)]
            if not monthly_labels:
                stats["series_skipped"] += 1
                continue

            directory = store.directory(key)
            new_parts: dict[str, str] = {
                label: name for label, name in parts.items() if not is_monthly_label(label)
            }
            part_hashes: dict[str, str] = dict(pointer.get("partHashes") or {})
            stale: list[str] = []
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
            part_seq = 0
            is_tick = key.capability in ("trades", "quotes")

            for m_label in sorted(monthly_labels):
                old_name = parts[m_label]
                old_path = directory / old_name
                if not old_path.is_file():
                    continue
                cols = store._read_part(old_path)
                stale.append(old_name)
                if not cols or not bars.length(cols):
                    stats["parts_split"] += 1
                    continue
                day_values = partition_of("day", cols["time"])
                for val in np.unique(day_values):
                    d_label = partition_label("day", int(val))
                    part = bars.take(cols, day_values == val)
                    if d_label in new_parts:
                        existing = store._read_part(directory / new_parts[d_label])
                        stale.append(new_parts[d_label])
                        part = (
                            _merge_ticks(existing, part, key.capability)
                            if is_tick
                            else bars.merge(existing, part)
                        )
                    else:
                        part = _dedupe_ticks(part, key.capability) if is_tick else bars.sort_unique(part)
                    part_seq += 1
                    new_name = f"{d_label}.{stamp}.{part_seq}.parquet"
                    part_hashes[new_name] = store._write_part(directory / new_name, part, compression_level=3)
                    new_parts[d_label] = new_name
                stats["parts_split"] += 1

            updated = json.loads(json.dumps(pointer))
            updated["parts"] = new_parts
            active_names = set(new_parts.values())
            pruned_hashes = {k: v for k, v in part_hashes.items() if k in active_names}
            if pruned_hashes:
                updated["partHashes"] = pruned_hashes
            updated["revision"] = int(updated.get("revision") or 0) + 1
            store._summarize(directory, updated)
            store._commit(key, directory, updated, stale)
            stats["series_migrated"] += 1
    return stats
