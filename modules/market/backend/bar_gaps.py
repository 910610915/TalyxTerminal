"""Calendar-aware bar gap detection and bounded lazy-sync partial-gap tracking.

Shared by:
- ``sources/mt5.py`` (live multi-bar jump detection and lazy-sync partial history holes)
- ``live.py`` (generic ``Upstream.on_bar`` calendar-aware missed trading bar detection)
- ``data.py`` (short-cooldown recheck with strict attempt cap before confirming ``none``)
"""

from __future__ import annotations

import threading
from collections import OrderedDict

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from . import calendars
from .common import DAY_NS, NS, MarketError

# Bounded recheck schedule for lazy-syncing sources (e.g. MT5 copy_rates_range):
# 1st missing observation -> retry after 5 s; 2nd -> retry after 15 s; 3rd -> confirm "none".
LAZY_SYNC_COOLDOWNS_NS: tuple[int, ...] = (5 * NS, 15 * NS)
MAX_LAZY_SYNC_RECHECKS: int = len(LAZY_SYNC_COOLDOWNS_NS)
# Cap live gap scanning so a stale stored pointer never evaluates years of minute grids on one bar.
MAX_LIVE_GAP_SPAN_NS: int = 30 * DAY_NS
_MAX_TRACKED_SPANS_PER_SERIES = 512
_MAX_TRACKED_SERIES = 2048
_TRACKER_ENTRY_TTL_NS = 10 * 60 * NS


def missed_live_span(
    calendar_id: str,
    timeframe: str,
    session_scope: str,
    prev_open: int,
    curr_open: int,
) -> tuple[int, int] | None:
    """Return the exact missing trading span ``(start, end)`` strictly between ``prev_open`` and ``curr_open``.

    Returns ``None`` when ``prev_open`` and ``curr_open`` are adjacent trading bars on ``calendar_id``
    (including across weekends, holidays, lunch breaks, half-days, and overnight closures).
    """
    if curr_open <= prev_open:
        return None
    step = timeframe_nanoseconds(timeframe)
    cid = calendars.canonical(calendar_id)
    if step is not None and step < DAY_NS:
        if curr_open - prev_open <= step:
            return None
        if cid == calendars.CONTINUOUS:
            return prev_open + step, curr_open
    lo = max(prev_open + 1, curr_open - MAX_LIVE_GAP_SPAN_NS)
    first_bar = calendars.first_bar_opening_in(calendar_id, timeframe, lo, curr_open, session_scope)
    if first_bar is None:
        return None
    last_bar = calendars.last_bar_opening_before(calendar_id, timeframe, lo, curr_open, session_scope)
    gap_start = first_bar[0]
    gap_end = min(last_bar[1], curr_open) if last_bar is not None else curr_open
    if gap_end <= gap_start:
        gap_end = curr_open
    return (gap_start, gap_end) if gap_end > gap_start else None


def classify_mt5_poll(
    current_open: int | None,
    times: np.ndarray,
) -> tuple[str, int | None]:
    """Classify an MT5 ``rates_last`` poll against the previous ``current_open``.

    Returns:
    - ``("same", None)``: initial poll or still on the same bar.
    - ``("closed", idx)``: ``current_open`` is present in ``times[:-1]`` (normal single-bar rollover,
      including across weekends/holidays/breaks when MT5 produced no intervening bar).
    - ``("gap", last_closed_idx)``: ``latest_open > current_open`` and ``current_open`` is not in
      ``times[:-1]`` because one or more bars were skipped (sleep, stall, or terminal sync lag).
    """
    if current_open is None or len(times) == 0:
        return "same", None
    latest_open = int(times[-1])
    if latest_open <= current_open:
        return "same", None
    prev_count = len(times) - 1
    for idx in range(prev_count):
        if int(times[idx]) == current_open:
            return "closed", idx
    if prev_count >= 1:
        last_prev = int(times[-2])
        if last_prev > current_open:
            return "gap", prev_count - 1
        # Rare broker history correction where current_open was removed and prev bar precedes it:
        return "same", None
    # Only 1 bar returned while latest_open advanced past current_open: current_open was never finalized.
    return "gap", None


def find_missing_bar_spans(
    calendar_id: str,
    timeframe: str,
    session_scope: str,
    start: int,
    end: int,
    times: np.ndarray,
) -> list[tuple[int, int]]:
    """Find contiguous missing expected trading-bar spans inside ``[start, end)``.

    Uses an O(1) fast path when the returned bar timestamps completely match the expected grid.
    """
    if end <= start:
        return []
    step = timeframe_nanoseconds(timeframe)
    if step is not None and step < 60 * NS:
        # Sub-minute bars are sparse by design (empty seconds produce no synthetic flat bars).
        return []
    cid = calendars.canonical(calendar_id)
    if cid == calendars.CONTINUOUS and step is not None and step < DAY_NS:
        first_exp = -(-start // step) * step
        if first_exp >= end:
            return []
        exp_count = (end - 1 - first_exp) // step + 1
        n = len(times)
        if n == exp_count and int(times[0]) == first_exp and int(times[-1]) == first_exp + (exp_count - 1) * step:
            if n == 1 or bool(np.all(times[1:] - times[:-1] == step)):
                return []
        if n == 0:
            return [(first_exp, min(end, first_exp + exp_count * step))]
        holes: list[tuple[int, int]] = []
        t0 = int(times[0])
        if t0 > first_exp:
            holes.append((first_exp, t0))
        if n > 1:
            diffs = times[1:] - times[:-1]
            for idx in np.flatnonzero(diffs > step):
                i = int(idx)
                holes.append((int(times[i]) + step, int(times[i + 1])))
        tail_start = int(times[-1]) + step
        if tail_start < end:
            holes.append((tail_start, end))
        return holes

    opens, closes = calendars.bar_grid(calendar_id, timeframe, start, end, session_scope)
    exp_len = len(opens)
    if exp_len == 0:
        return []
    n = len(times)
    if n == exp_len and np.array_equal(times, opens):
        return []
    if n == 0:
        hi = min(end, int(closes[-1]))
        lo = int(opens[0])
        return [(lo, hi if hi > lo else end)]
    if not np.isin(times, opens, assume_unique=True).any():
        # Unverified broker timezone offset mismatch: returned bars are off the estimated grid,
        # so avoid flagging the entire span as missing.
        return []
    missing_idx = np.flatnonzero(~np.isin(opens, times, assume_unique=True))
    if len(missing_idx) == 0:
        return []
    holes = []
    run_start = int(missing_idx[0])
    run_prev = run_start
    for raw_idx in missing_idx[1:]:
        idx = int(raw_idx)
        if idx == run_prev + 1:
            run_prev = idx
            continue
        lo = int(opens[run_start])
        hi = min(end, int(closes[run_prev]))
        holes.append((lo, hi if hi > lo else min(end, lo + 1)))
        run_start = run_prev = idx
    lo = int(opens[run_start])
    hi = min(end, int(closes[run_prev]))
    holes.append((lo, hi if hi > lo else min(end, lo + 1)))
    return holes


def split_covered_spans(start: int, end: int, holes: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return the sub-spans of ``[start, end)`` outside ``holes``."""
    if end <= start:
        return []
    if not holes:
        return [(start, end)]
    out: list[tuple[int, int]] = []
    cursor = start
    for a, b in sorted(holes):
        if b <= cursor:
            continue
        if a >= end:
            break
        if a > cursor:
            out.append((cursor, min(a, end)))
        cursor = max(cursor, b)
        if cursor >= end:
            break
    if cursor < end:
        out.append((cursor, end))
    return out


class PartialGapTracker:
    """Bounded per-series recheck counter for lazy-sync partial gaps.

    Prevents infinite polling of broker holidays, daily breaks, or illiquid symbols:
    each missing trading hole gets at most ``MAX_LAZY_SYNC_RECHECKS`` short-cooldown rechecks
    before being permanently confirmed as ``none``.
    """

    def __init__(self, cooldowns_ns: tuple[int, ...] = LAZY_SYNC_COOLDOWNS_NS):
        self._cooldowns = cooldowns_ns
        self._lock = threading.Lock()
        # key -> list of (start, end, attempts, retry_at)
        self._tracked: OrderedDict[object, list[tuple[int, int, int, int]]] = OrderedDict()

    def resolve(self, key: object, covered: list[tuple[int, int]]) -> None:
        """Drop or trim tracked holes once rows cover them."""
        if not covered:
            return
        with self._lock:
            entries = self._tracked.get(key)
            if not entries:
                return
            remaining: list[tuple[int, int, int, int]] = []
            for a, b, attempts, retry_at in entries:
                for lo, hi in split_covered_spans(a, b, covered):
                    remaining.append((lo, hi, attempts, retry_at))
            if remaining:
                self._tracked[key] = remaining
                self._tracked.move_to_end(key)
            else:
                self._tracked.pop(key, None)

    def classify(
        self,
        key: object,
        holes: list[tuple[int, int]],
        now: int,
        source_id: str | None,
    ) -> tuple[list[tuple[int, int, int, dict]], list[tuple[int, int]]]:
        """Split ``holes`` into ``(unavailable_entries, confirmed_none_spans)``.

        Invariant: every hole returned in ``unavailable_entries`` is guaranteed to retain its
        attempt counter in ``self._tracked[key]``. Any overflow beyond
        ``_MAX_TRACKED_SPANS_PER_SERIES`` is immediately promoted to ``confirmed_none_spans``
        so illiquid symbols with hundreds of scattered holes can never oscillate or loop.
        """
        unavailable: list[tuple[int, int, int, dict]] = []
        confirmed_none: list[tuple[int, int]] = []
        if not holes:
            return unavailable, confirmed_none
        max_rechecks = len(self._cooldowns)
        stale_cutoff = now - _TRACKER_ENTRY_TTL_NS
        with self._lock:
            existing = [
                entry for entry in self._tracked.get(key, ())
                if entry[3] >= stale_cutoff
            ]
            kept: list[tuple[int, int, int, int]] = []
            # Remove pieces of existing entries that overlap the incoming holes (we will replace or confirm them).
            for ea, eb, attempts, retry_at in existing:
                for lo, hi in split_covered_spans(ea, eb, holes):
                    kept.append((lo, hi, attempts, retry_at))
            if len(kept) > _MAX_TRACKED_SPANS_PER_SERIES:
                kept = kept[-_MAX_TRACKED_SPANS_PER_SERIES:]
            for a, b in holes:
                if b <= a:
                    continue
                prev_attempts = max(
                    (attempts for ea, eb, attempts, _retry in existing if ea < b and a < eb),
                    default=0,
                )
                if prev_attempts >= max_rechecks or len(kept) >= _MAX_TRACKED_SPANS_PER_SERIES:
                    confirmed_none.append((a, b))
                    continue
                retry_at = now + self._cooldowns[prev_attempts]
                kept.append((a, b, prev_attempts + 1, retry_at))
                problem = MarketError(
                    "no_data",
                    t("Fills in later"),
                    source_id=source_id,
                    retry_at=retry_at,
                ).problem()
                unavailable.append((a, b, retry_at, problem))
            if kept:
                self._tracked[key] = kept
                self._tracked.move_to_end(key)
                while len(self._tracked) > _MAX_TRACKED_SERIES:
                    self._tracked.popitem(last=False)
            else:
                self._tracked.pop(key, None)
        return unavailable, confirmed_none
