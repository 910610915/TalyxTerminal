"""Shared constants and pure helpers for live series sessions (zero circular imports)."""

from __future__ import annotations

import logging

import numpy as np

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import NS

GRACE = 10.0
APPEND_ROWS = 500
APPEND_BYTES = 1_000_000
ROW_BYTES = 120
BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
CATCH_UP_REQUESTS = 200
WRITE_EVERY = 2.0
SUB_MINUTE_WRITE_EVERY = 60.0
_MINUTE_NS = 60 * NS
log = logging.getLogger("modules.market.backend.live")
FATAL = {"not_found", "unsupported", "unauthorized", "forbidden", "payment_required"}


def is_sub_minute(timeframe: str | None) -> bool:
    if not timeframe:
        return False
    step = timeframe_nanoseconds(timeframe)
    return step is not None and step < _MINUTE_NS


def same_granularity_band(base: str, target: str) -> bool:
    """True iff ``base`` and ``target`` are both sub-minute (``< 1m``) or both ``>= 1m``."""
    return is_sub_minute(base) == is_sub_minute(target)


def _wire_row(rows: bars.Columns, index: int = -1) -> dict:
    wire = bars.to_wire(bars.take(rows, slice(index, None if index == -1 else index + 1)))
    return {name: values[0] for name, values in wire.items()}


def _row_columns(row: dict) -> bars.Columns:
    return {
        name: np.asarray([value], dtype=np.int64 if name in ("time", "close_time") else np.float64)
        for name, value in row.items()
    }


def live_periods(row: dict | None) -> list[str]:
    if not row:
        return []
    if row.get("livePeriods") is not None:
        return list(row["livePeriods"])
    return [period["timeframe"] for period in (row.get("periods") or ())]


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _same_rows(a: bars.Columns, b: bars.Columns) -> bool:
    if not b or bars.length(a) != bars.length(b) or not np.array_equal(a["time"], b["time"]):
        return False
    return all(np.array_equal(a[name], b[name], equal_nan=True) for name in bars.BAR_COLUMNS[2:])
