"""Pre-window Anchored VWAP prefix calculation for long anchors preceding the active 50k sliding window.

Matches ``modules/chart/frontend/drawings/statisticalOverlays.ts`` exact missing-volume and typical-price
semantics:

- ``missing = volume is None or not math.isfinite(volume) or volume < 0``
- ``typical = (high + low + close) / 3.0``
- Chronological accumulation over ``[anchor_ms, window_start_ms)`` so continuing in the frontend from
  ``(cumPV, cumV, missingVolumeCount)`` matches direct full-history calculation from origin within ``< 1e-9``.

Strategy:
1. Local-first reads (``fill="none"``) across ``[anchor_ms, window_start_ms)``.
2. Bounded non-paid fill (``fill="await"``, Market's default free billing) for missing/unfetched spans
   up to ``MAX_FILL_PAGES`` pages; any remaining gap sets ``hasGap=True``.
3. Cache keyed by ``(seriesId, revision, anchorTime, windowStart, chartType)`` with automatic invalidation
   whenever ``seriesId``'s revision changes.
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections import OrderedDict

from talyx_sdk import ContractError

from . import bars as wire_bars
from .document import BRICK_TYPES
from .marketdata import Market
from .projection import CLOSE, HIGH, LOW, VOLUME, CausalBarProjector, ProjectionSpec

LOG = logging.getLogger(__name__)

MAX_LOCAL_PAGES = 100
MAX_FILL_PAGES = 10
PAGE_LIMIT = 10_000
MAX_CACHE_ENTRIES = 256
_GAP_REASONS = frozenset({"unavailable", "not_fetched"})


def accumulate_vwap_columns(columns: dict, *, start_ms: int, end_ms: int) -> tuple[float, float, int, int]:
    """Accumulate ``(cumPV, cumV, missingVolumeCount, barCount)`` for bars with ``start_ms <= time < end_ms``.

    Matches ``statisticalOverlays.ts:149-160`` identically.
    """
    times = columns.get("time") or ()
    highs = columns.get("high") or ()
    lows = columns.get("low") or ()
    closes = columns.get("close") or ()
    vols = columns.get("volume") or ()
    cum_pv = 0.0
    cum_v = 0.0
    missing_count = 0
    bar_count = 0
    for idx, ts in enumerate(times):
        if ts < start_ms or ts >= end_ms:
            continue
        raw_vol = vols[idx] if idx < len(vols) else None
        missing = raw_vol is None or not math.isfinite(raw_vol) or raw_vol < 0
        if missing:
            missing_count += 1
        else:
            vol = float(raw_vol)
            typical = (float(highs[idx]) + float(lows[idx]) + float(closes[idx])) / 3.0
            cum_v += vol
            cum_pv += typical * vol
        bar_count += 1
    return cum_pv, cum_v, missing_count, bar_count


def _accumulate_heikin_ashi(raw_columns: dict, *, start_ms: int, end_ms: int) -> tuple[float, float, int, int]:
    """Project raw bars through Heikin Ashi and accumulate VWAP prefix over ``[start_ms, end_ms)``."""
    times = raw_columns.get("time") or ()
    if not times:
        return 0.0, 0.0, 0, 0
    projector = CausalBarProjector(ProjectionSpec(kind="heikin_ashi"))
    seeded = projector.seed([raw_columns[name] for name in wire_bars.FIELDS])
    ha_times = seeded[0]
    ha_highs = seeded[HIGH]
    ha_lows = seeded[LOW]
    ha_closes = seeded[CLOSE]
    ha_vols = seeded[VOLUME]
    return accumulate_vwap_columns(
        {"time": ha_times, "high": ha_highs, "low": ha_lows, "close": ha_closes, "volume": ha_vols},
        start_ms=start_ms,
        end_ms=end_ms,
    )


def _page_has_gap(page: dict) -> bool:
    gaps = page.get("gaps") or ()
    if any(isinstance(g, dict) and g.get("reason") in _GAP_REASONS for g in gaps):
        return True
    fill = page.get("fill") or {}
    return fill.get("state") in ("partial", "failed")


def _gap_spans(page: dict, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for gap in page.get("gaps") or ():
        if not isinstance(gap, dict) or gap.get("reason") not in _GAP_REASONS:
            continue
        try:
            g_start = max(start_ms, int(gap["start"]) // 1_000_000)
            g_end = min(end_ms, int(gap["end"]) // 1_000_000)
        except (KeyError, TypeError, ValueError):
            continue
        if g_end > g_start:
            spans.append((g_start, g_end))
    return spans


class AvwapPrefixCache:
    """Bounded cache for pre-window Anchored VWAP prefixes, invalidated by ``(seriesId, revision)``."""

    def __init__(self, max_entries: int = MAX_CACHE_ENTRIES):
        self.max_entries = max_entries
        self._revisions: dict[str, int] = {}
        self._entries: OrderedDict[tuple[str, int, int, int, str], dict] = OrderedDict()

    def current_revision(self, series_id: str) -> int:
        return self._revisions.get(series_id, 0)

    def invalidate_if_changed(self, series_id: str, revision: int) -> None:
        prev = self._revisions.get(series_id)
        if prev is not None and revision < prev:
            return
        if prev is not None and revision > prev:
            for key in [k for k in self._entries if k[0] == series_id]:
                del self._entries[key]
        self._revisions[series_id] = revision

    def get(self, series_id: str, revision: int, anchor_ms: int, window_start_ms: int, chart_type: str) -> dict | None:
        self.invalidate_if_changed(series_id, revision)
        effective_rev = max(revision, self._revisions.get(series_id, 0))
        key = (series_id, effective_rev, anchor_ms, window_start_ms, chart_type)
        value = self._entries.get(key)
        if value is not None:
            self._entries.move_to_end(key)
            return dict(value)
        return None

    def put(self, series_id: str, revision: int, anchor_ms: int, window_start_ms: int, chart_type: str, result: dict) -> None:
        self.invalidate_if_changed(series_id, revision)
        effective_rev = max(revision, self._revisions.get(series_id, 0))
        key = (series_id, effective_rev, anchor_ms, window_start_ms, chart_type)
        self._entries[key] = dict(result)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)


async def _read_local_range(
    market: Market,
    instrument: dict,
    series: dict,
    start_ms: int,
    end_ms: int,
) -> tuple[dict, int, list[tuple[int, int]], bool]:
    """Read locally stored bars in ``[start_ms, end_ms)`` chronologically via ``fill="none"``."""
    merged = {name: [] for name in wire_bars.FIELDS}
    cur_start = start_ms
    revision = 0
    missing_spans: list[tuple[int, int]] = []
    has_gap = False
    last_time = -1

    for page_idx in range(MAX_LOCAL_PAGES):
        if cur_start >= end_ms:
            break
        page = await market.newer(instrument, series, cur_start, end_ms, PAGE_LIMIT, fill="none")
        revision = max(revision, int(page.get("revision") or 0))
        if _page_has_gap(page):
            has_gap = True
            missing_spans.extend(_gap_spans(page, cur_start, end_ms))
        cols = await asyncio.to_thread(wire_bars.columns, page["columns"])
        times = cols["time"]
        if not times:
            if page_idx == 0 and page.get("hasMoreBefore"):
                has_gap = True
                missing_spans.append((cur_start, end_ms))
            break
        for idx, ts in enumerate(times):
            if ts < start_ms or ts >= end_ms or ts <= last_time:
                continue
            last_time = ts
            for name in wire_bars.FIELDS:
                merged[name].append(cols[name][idx])
        if len(times) < PAGE_LIMIT:
            break
        next_start = times[-1] + 1
        if next_start <= cur_start:
            break
        cur_start = next_start
    else:
        if cur_start < end_ms:
            has_gap = True

    return merged, revision, missing_spans, has_gap


async def _bounded_nonpaid_fill(
    market: Market,
    instrument: dict,
    series: dict,
    spans: list[tuple[int, int]],
) -> bool:
    """Attempt bounded non-paid ``fill="await"`` for missing spans; returns True if any fill succeeded."""
    filled_any = False
    remaining_pages = MAX_FILL_PAGES
    for span_start, span_end in spans:
        if remaining_pages <= 0 or span_end <= span_start:
            break
        cur = span_start
        while cur < span_end and remaining_pages > 0:
            remaining_pages -= 1
            try:
                page = await market.newer(instrument, series, cur, span_end, PAGE_LIMIT, fill="await")
            except ContractError as exc:
                LOG.debug("AVWAP bounded non-paid fill stopped (%s): %s", exc.code, exc.message)
                break
            cols = await asyncio.to_thread(wire_bars.columns, page["columns"])
            times = cols["time"]
            if times:
                filled_any = True
                next_cur = times[-1] + 1
                if next_cur <= cur or len(times) < PAGE_LIMIT:
                    break
                cur = next_cur
            else:
                break
    return filled_any


async def compute_avwap_prefix(
    market: Market,
    instrument: dict,
    series: dict,
    anchor_ms: int,
    window_start_ms: int,
    *,
    chart_type: str = "candles",
    revision_hint: int | None = None,
    cache: AvwapPrefixCache | None = None,
) -> dict:
    """Compute pre-window Anchored VWAP prefix ``(cumPV, cumV, missingVolumeCount, hasGap, barCount)``."""
    if anchor_ms >= window_start_ms or chart_type in BRICK_TYPES:
        return {"cumPV": 0.0, "cumV": 0.0, "missingVolumeCount": 0, "hasGap": False, "barCount": 0}

    series_id = series["seriesId"]
    if (
        cache is not None
        and revision_hint is not None
        and revision_hint > 0
        and revision_hint >= cache.current_revision(series_id)
    ):
        cached = cache.get(series_id, revision_hint, anchor_ms, window_start_ms, chart_type)
        if cached is not None:
            return cached

    merged, revision, missing_spans, has_gap = await _read_local_range(
        market, instrument, series, anchor_ms, window_start_ms,
    )
    effective_rev = max(revision, revision_hint or 0)
    if cache is not None and not has_gap:
        cached = cache.get(series_id, effective_rev, anchor_ms, window_start_ms, chart_type)
        if cached is not None:
            return cached

    if missing_spans:
        filled = await _bounded_nonpaid_fill(market, instrument, series, missing_spans)
        if filled:
            merged, revision, _remaining_spans, has_gap = await _read_local_range(
                market, instrument, series, anchor_ms, window_start_ms,
            )
            effective_rev = max(revision, revision_hint or 0)

    if chart_type == "heikin_ashi":
        cum_pv, cum_v, missing_count, bar_count = await asyncio.to_thread(
            _accumulate_heikin_ashi, merged, start_ms=anchor_ms, end_ms=window_start_ms,
        )
    else:
        cum_pv, cum_v, missing_count, bar_count = await asyncio.to_thread(
            accumulate_vwap_columns, merged, start_ms=anchor_ms, end_ms=window_start_ms,
        )

    result = {
        "cumPV": cum_pv,
        "cumV": cum_v,
        "missingVolumeCount": missing_count,
        "hasGap": has_gap,
        "barCount": bar_count,
    }
    if cache is not None and not has_gap:
        cache.put(series_id, effective_rev, anchor_ms, window_start_ms, chart_type, result)
    return result
