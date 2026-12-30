"""Shared base class and span/timeframe utilities for native derivatives indicators.

Strict module boundary: this module NEVER hardcodes exchange IDs, provider IDs, coin
multiplier normalization, Market error reason codes, or Market panel targets. It passes
``instrumentId`` directly to Market and forwards Market's generic ``statusText``,
``statusDetail``, and ``remedy`` fields unchanged.
"""
from __future__ import annotations

import asyncio
import logging
from bisect import bisect_right
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..feeds import Feed, ProjectedFeed
from ..marketdata import Market
from ..orderflow_alerts import bar_time_ms, timeframe_ms
from .native_base import NativeIndicatorInstanceBase, NativeIndicatorManagerBase

LOG = logging.getLogger(__name__)

MAX_DERIV_PAGES = 10
MAX_LAZY_BACKFILL_PAGES = 3
MAX_DERIV_POINTS = 200_000
MAX_LIQ_TICKS = 200_000
_MINUTE_MS = 60_000
_PERIODIC_LIQ_TIMEFRAMES = frozenset({"1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"})


def _aggregate_timeframe(bar_tf: str | None) -> str:
    """Map any chart bar timeframe to the finest supported aggregate derivative timeframe without lookahead.

    Sub-minute timeframes (``1s``, ``5s``, ``15s``, ``30s``) and ``1m..4m`` map to ``"1m"`` (NEVER ``"5m"``).
    """
    if bar_tf and bar_tf in _PERIODIC_LIQ_TIMEFRAMES:
        return bar_tf
    ms = timeframe_ms(bar_tf)
    if ms is None:
        return "5m"
    if ms < 5 * _MINUTE_MS:
        return "1m"
    if ms < 15 * _MINUTE_MS:
        return "5m"
    if ms < 30 * _MINUTE_MS:
        return "15m"
    if ms < 60 * _MINUTE_MS:
        return "30m"
    if ms < 240 * _MINUTE_MS:
        return "1h"
    if ms < 1440 * _MINUTE_MS:
        return "4h"
    return "1d"


def parse_spans(raw_spans: object) -> list[tuple[int, int]]:
    if not isinstance(raw_spans, list):
        return []
    out: list[tuple[int, int]] = []
    for item in raw_spans:
        if not isinstance(item, dict):
            continue
        raw_s, raw_e = item.get("start"), item.get("end")
        if raw_s is None or raw_e is None:
            continue
        try:
            s_ms = bar_time_ms(raw_s)
            e_ms = bar_time_ms(raw_e)
        except (TypeError, ValueError):
            continue
        if e_ms > s_ms:
            out.append((s_ms, e_ms))
    if not out:
        return []
    out.sort()
    merged = [out[0]]
    for s_ms, e_ms in out[1:]:
        prev_s, prev_e = merged[-1]
        if s_ms <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e_ms))
        else:
            merged.append((s_ms, e_ms))
    return merged


def merge_spans(existing: list[tuple[int, int]], extra: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not extra:
        return existing
    if not existing:
        return list(extra)
    combined = sorted([*existing, *extra])
    merged = [combined[0]]
    for s_ms, e_ms in combined[1:]:
        prev_s, prev_e = merged[-1]
        if s_ms <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e_ms))
        else:
            merged.append((s_ms, e_ms))
    return merged


def bar_is_covered(spans: list[tuple[int, int]], bar_open: int, bar_close: int) -> bool:
    for s_ms, e_ms in spans:
        if s_ms <= bar_open and e_ms >= bar_close:
            return True
        if s_ms > bar_open:
            break
    return False


class BaseDerivativeInstance(NativeIndicatorInstanceBase):
    """Shared base for all 5 native derivatives indicators."""

    def __init__(
        self,
        manager: NativeIndicatorManagerBase[Any],
        key: tuple,
        feed: Feed | ProjectedFeed,
        indicator_id: str,
        params: dict,
    ):
        super().__init__(manager, key, feed, indicator_id, params)
        self._scope = "aggregated" if str(self.params.get("scope") or "venue") == "aggregated" else "venue"
        self._covered_spans: list[tuple[int, int]] = []
        self._tick_covered_spans: list[tuple[int, int]] = []
        self._status_text: str | None = None
        self._status_detail: str | None = None
        self._remedy: dict | None = None
        self._stream_fallback_status: bool = False
        self._live_connected: bool = False
        self._had_history_rows: bool = False
        self._emitted_replace: bool = False
        self._is_historical_mode: bool = self._wants_bounded
        self._loaded_start_ms: int | None = None
        self._loaded_end_ms: int | None = None
        self._backfill_attempted_start_ms: int | None = None

    def _task_name(self) -> str:
        return f"derivatives:{self.indicator_id}:{self._scope}:{self.feed.key}"

    def _instrument_id(self) -> str:
        return str(self.raw.instrument["instrumentId"])

    def _quote_currency(self) -> str:
        raw = self.raw.instrument.get("quote") or self.raw.instrument.get("currency")
        return str(raw).strip().upper() if isinstance(raw, str) and raw.strip() else "USD"

    def _bar_timeframe(self) -> str:
        tf = self.raw.series.get("timeframe")
        return str(tf) if isinstance(tf, str) and tf else "5m"

    def _step_ms(self) -> int:
        return timeframe_ms(self._bar_timeframe()) or (5 * _MINUTE_MS)

    def _raw_bar_axes(self) -> tuple[list[int], list[int], list[float | None], int]:
        raw_times = [int(v) for v in (self.raw.columns.get("time") or ())]
        raw_closes = [int(v) for v in (self.raw.columns.get("closeTime") or ())]
        raw_close_px: list[float | None] = [
            float(v) if v is not None else None for v in (self.raw.columns.get("close") or ())
        ]
        return raw_times, raw_closes, raw_close_px, self._step_ms()

    def _history_bounds(self) -> tuple[int, int] | None:
        all_cols = getattr(self.raw, "all", None) if self._is_replay else None
        times = (all_cols.get("time") if isinstance(all_cols, dict) else None) or list(self.raw.columns.get("time") or ())
        closes = (all_cols.get("closeTime") if isinstance(all_cols, dict) else None) or list(self.raw.columns.get("closeTime") or ())
        if not times:
            return None
        step = self._step_ms()
        start_ms = int(times[0])
        end_ms = int(closes[-1] if closes and int(closes[-1]) > int(times[-1]) else int(times[-1]) + step)
        return start_ms, end_ms

    def _clear_data(self) -> None:
        self._covered_spans.clear()
        self._tick_covered_spans.clear()
        self._status_text = None
        self._status_detail = None
        self._remedy = None
        self._stream_fallback_status = False
        self._live_connected = False
        self._had_history_rows = False
        self._emitted_replace = False
        self._is_historical_mode = self._wants_bounded
        self._loaded_start_ms = None
        self._loaded_end_ms = None
        self._backfill_attempted_start_ms = None

    def _status_fields(self) -> dict[str, Any]:
        """Generic module-agnostic status fields rendered inline in Legend."""
        return {
            "statusText": self._status_text,
            "statusDetail": self._status_detail,
            "remedy": self._remedy,
        }

    def _absorb_page_status(self, page: dict, *, aggregated: bool) -> None:
        self._covered_spans = merge_spans(self._covered_spans, parse_spans(page.get("coveredSpans")))
        if not aggregated:
            self._tick_covered_spans = merge_spans(self._tick_covered_spans, parse_spans(page.get("tickCoveredSpans")))
        if "statusText" in page:
            raw_text = page.get("statusText")
            self._status_text = str(raw_text) if isinstance(raw_text, str) and raw_text.strip() else None
            self._stream_fallback_status = False
        if "statusDetail" in page:
            raw_detail = page.get("statusDetail")
            self._status_detail = str(raw_detail) if isinstance(raw_detail, str) and raw_detail.strip() else None
        if "remedy" in page:
            raw_remedy = page.get("remedy")
            self._remedy = dict(raw_remedy) if isinstance(raw_remedy, dict) else None

    def _absorb_stream_status(self, item: dict) -> bool:
        prev = (self._status_text, self._status_detail, self._remedy)
        state = item.get("state")
        problem = item.get("problem")
        if "statusText" in item:
            raw_text = item.get("statusText")
            self._status_text = str(raw_text) if isinstance(raw_text, str) and raw_text.strip() else None
            self._stream_fallback_status = False
        elif state in ("failed", "recovering", "history_only"):
            if isinstance(problem, dict) and isinstance(problem.get("message"), str) and problem["message"].strip():
                self._status_text = problem["message"].strip()
                self._stream_fallback_status = True
        elif state in ("live", "delayed") and self._stream_fallback_status:
            self._status_text = None
            self._stream_fallback_status = False

        if "statusDetail" in item:
            raw_detail = item.get("statusDetail")
            self._status_detail = str(raw_detail) if isinstance(raw_detail, str) and raw_detail.strip() else None
        if "remedy" in item:
            raw_remedy = item.get("remedy")
            self._remedy = dict(raw_remedy) if isinstance(raw_remedy, dict) else None
        elif isinstance(problem, dict) and "remedy" in problem:
            raw_remedy = problem.get("remedy")
            self._remedy = dict(raw_remedy) if isinstance(raw_remedy, dict) else None
        return (self._status_text, self._status_detail, self._remedy) != prev

    def _emit_forming(self) -> None:
        return None

    def _broadcast_incremental_rows(
        self,
        start_idx: int,
        raw_times: list[int],
        new_times: list[int],
        values: dict[str, list[float | None]],
        colors: dict[str, list],
    ) -> None:
        """Emit ``append`` for strictly newer closed bars, or ``splice``/``replace`` when revising an emitted bar."""
        if not new_times:
            return
        if self.output is not None and self.output["time"] and new_times[0] <= self.output["time"][-1]:
            if (
                len(self.output["time"]) == len(raw_times)
                and 0 <= start_idx < len(self.output["time"])
                and self.output["time"][start_idx] == new_times[0]
            ):
                self._broadcast({
                    "op": "splice",
                    "start": start_idx,
                    "time": new_times,
                    "values": values,
                    "colors": colors,
                    **self._status_fields(),
                })
                if not self.feed.projected and self.feed.forming is not None:
                    self._emit_forming()
            else:
                self.emit_replace()
            return
        self._broadcast({
            "op": "append",
            "time": new_times,
            "values": values,
            "colors": colors,
            **self._status_fields(),
        })

    def _project_values(
        self,
        raw_times: list[int],
        raw_values: dict[str, list[float | None]],
        raw_colors: dict[str, list],
    ) -> tuple[list[int], dict[str, list[float | None]], dict[str, list]]:
        if not self.feed.projected:
            return raw_times, raw_values, raw_colors
        display_times = [int(v) for v in (self.feed.columns.get("time") or ())]
        if not display_times:
            return [], {k: [] for k in raw_values}, {k: [] for k in raw_colors}
        raw_index = {ts: i for i, ts in enumerate(raw_times)}
        src_col = self.feed.columns.get("sourceTime")
        out_vals: dict[str, list[float | None]] = {k: [] for k in raw_values}
        out_cols: dict[str, list] = {k: [] for k in raw_colors}
        for idx, disp_ts in enumerate(display_times):
            st = int(src_col[idx]) if (src_col is not None and idx < len(src_col) and src_col[idx] is not None) else disp_ts
            pos = raw_index.get(st)
            if pos is None and raw_times:
                pos = bisect_right(raw_times, st) - 1
            for k, col in raw_values.items():
                out_vals[k].append(col[pos] if (pos is not None and 0 <= pos < len(col)) else None)
            for k, col in raw_colors.items():
                out_cols[k].append(col[pos] if (pos is not None and 0 <= pos < len(col)) else "na")
        return display_times, out_vals, out_cols

    def emit_replace(self) -> None:
        raise NotImplementedError

    def _backfill_target_window(self) -> tuple[int, int] | None:
        return self._history_bounds()

    async def _load_range(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        raise NotImplementedError

    def _maybe_schedule_backfill(self) -> None:
        if self._closed or self._loaded_start_ms is None:
            return
        bounds = self._backfill_target_window()
        if bounds is None:
            return
        start_ms, _ = bounds
        if start_ms >= self._loaded_start_ms:
            return
        if self._backfill_attempted_start_ms is not None and start_ms >= self._backfill_attempted_start_ms:
            return
        market = self._market()
        if market is None:
            return
        self._backfill_attempted_start_ms = start_ms
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        req_end = self._loaded_start_ms
        self._backfill_task = asyncio.create_task(
            self._run_backfill(market, start_ms, req_end),
            name=f"derivatives:backfill:{self.indicator_id}:{self.feed.key}",
        )

    async def _run_backfill(self, market: Market, start_ms: int, end_ms: int) -> None:
        prev_spans = list(self._covered_spans)
        prev_tick_spans = list(self._tick_covered_spans)
        try:
            added = await self._load_range(market, start_ms, end_ms, max_pages=MAX_LAZY_BACKFILL_PAGES)
        except asyncio.CancelledError:
            raise
        except (ContractError, OSError) as exc:
            LOG.debug("Derivatives backfill %s failed: %s", self.indicator_id, exc)
            return
        spans_changed = self._covered_spans != prev_spans or self._tick_covered_spans != prev_tick_spans
        if not self._closed and (added > 0 or spans_changed) and self._emitted_replace:
            self.emit_replace()

    async def ensure_replay_range(self, until_ms: int) -> None:
        if self._closed:
            return
        if self._loaded_end_ms is not None and until_ms <= self._loaded_end_ms:
            return
        market = self._market()
        if market is None:
            return
        start_after = (self._loaded_end_ms if self._loaded_end_ms is not None else max(0, until_ms - 30 * 86_400_000))
        prev_spans = list(self._covered_spans)
        prev_tick_spans = list(self._tick_covered_spans)
        try:
            added = await self._load_range(market, start_after, until_ms, max_pages=MAX_LAZY_BACKFILL_PAGES)
        except asyncio.CancelledError:
            raise
        except (ContractError, OSError) as exc:
            LOG.debug("Derivatives replay extend %s failed: %s", self.indicator_id, exc)
            return
        spans_changed = self._covered_spans != prev_spans or self._tick_covered_spans != prev_tick_spans
        if not self._closed and (added > 0 or spans_changed) and self._emitted_replace:
            self.emit_replace()

    def on_replaced(self, feed) -> None:
        if self._closed:
            return
        # Handle smooth historical <-> live reattachment or forward jump cleanly.
        if self._wants_bounded != self._is_historical_mode:
            self.restart()
            return
        if self._is_historical_mode:
            bounds = self._history_bounds()
            if bounds is not None and (
                self._loaded_end_ms is None
                or bounds[1] > self._loaded_end_ms
                or (self._loaded_start_ms is not None and bounds[1] < self._loaded_start_ms)
            ):
                self.restart()
                return
        if self._emitted_replace:
            self.emit_replace()
        self._maybe_schedule_backfill()

    def on_spliced(self, feed, start: int) -> None:
        if self._emitted_replace:
            self.emit_replace()

    def _emit_contract_error(self, exc: ContractError) -> None:
        self._broadcast({
            "op": "error",
            "code": exc.code or "unavailable",
            "message": exc.message or t("That didn't go through"),
            "line": None,
        })

    def _emit_io_error(self, exc: OSError) -> None:
        LOG.exception("Native derivative indicator %s I/O failure on %s", self.indicator_id, self.feed.key)
        self._broadcast({
            "op": "error",
            "code": "unavailable",
            "message": str(exc) or t("That didn't go through"),
            "line": None,
        })
