"""Native ``liquidation_flow`` indicator (mirrored/stacked short, long, and net USD liquidations)."""
from __future__ import annotations

import asyncio
import math
from bisect import bisect_right
from collections import deque

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from ..marketdata import Market, now_ms
from ..orderflow_alerts import bar_time_ms, timeframe_ms
from ..wire import DEFAULT_WINDOW
from .base import (
    _MINUTE_MS,
    _PERIODIC_LIQ_TIMEFRAMES,
    MAX_DERIV_PAGES,
    MAX_DERIV_POINTS,
    BaseDerivativeInstance,
    _aggregate_timeframe,
    bar_is_covered,
    merge_spans,
)
from .native_base import safe_color


def _parse_optional_ms(raw: object) -> int | None:
    if raw is None:
        return None
    try:
        return bar_time_ms(raw)
    except (TypeError, ValueError):
        return None


class LiquidationFlowInstance(BaseDerivativeInstance):
    """Per-bar short/long/net USD liquidations for one venue or aggregated across venues."""

    def __init__(self, manager, key, feed, indicator_id, params):
        super().__init__(manager, key, feed, indicator_id, params)
        raw_layout = str(self.params.get("layout") or "mirrored")
        self._layout = raw_layout if raw_layout in ("mirrored", "stacked") else "mirrored"
        self._liq_bars: dict[int, tuple[float, float]] = {}  # bucket_open_ms -> (short_usd, long_usd)
        self._liq_forming: tuple[int, float, float] | None = None
        self._live_covered_since_ms: int | None = None
        # Tick dedupe when computing sub-minute venue bars from raw tick liquidations.
        self._tick_seen_ids: set[str] = set()
        self._tick_seen_tuples: set[tuple] = set()
        self._tick_seen_order: deque[tuple[str, tuple]] = deque()
        self._tick_mode: bool = self._scope == "venue" and self._step_ms() < _MINUTE_MS

    def _clear_data(self) -> None:
        super()._clear_data()
        self._liq_bars.clear()
        self._liq_forming = None
        self._live_covered_since_ms = None
        self._tick_seen_ids.clear()
        self._tick_seen_tuples.clear()
        self._tick_seen_order.clear()
        self._tick_mode = self._scope == "venue" and self._step_ms() < _MINUTE_MS

    def _agg_bucket_step_ms(self) -> int:
        tf = _aggregate_timeframe(self._bar_timeframe())
        return timeframe_ms(tf) or _MINUTE_MS

    def _is_aggregated_sub_bucket(self) -> bool:
        return self._scope == "aggregated" and self._step_ms() < self._agg_bucket_step_ms()

    def _mark_live_connected(self, ref_ms: int | None = None) -> None:
        self._live_connected = True
        if self._is_replay:
            return
        candidate = ref_ms
        if candidate is None:
            forming = getattr(self.feed, "forming", None)
            if isinstance(forming, dict) and forming.get("time") is not None:
                candidate = int(forming["time"])
            else:
                step = self._step_ms()
                candidate = (now_ms() // step) * step
        if self._live_covered_since_ms is None or candidate < self._live_covered_since_ms:
            self._live_covered_since_ms = candidate

    def _end_live_coverage(self, cutoff_ms: int | None = None) -> bool:
        """Commit observed live coverage up to ``cutoff_ms`` and clear open-ended live coverage on disconnect."""
        self._live_connected = False
        since = self._live_covered_since_ms
        self._live_covered_since_ms = None
        if since is None or self._is_replay:
            return False
        if cutoff_ms is not None:
            eff_cutoff = cutoff_ms
        else:
            raw_times, raw_closes, _, step = self._raw_bar_axes()
            if raw_times:
                last_close = (
                    raw_closes[-1]
                    if (len(raw_closes) >= len(raw_times) and raw_closes[-1] > raw_times[-1])
                    else raw_times[-1] + step
                )
                eff_cutoff = last_close
            else:
                eff_cutoff = since
        if eff_cutoff > since:
            span = [(since, eff_cutoff)]
            if self._tick_mode:
                self._tick_covered_spans = merge_spans(self._tick_covered_spans, span)
            else:
                self._covered_spans = merge_spans(self._covered_spans, span)
        return True

    def _status_fields(self) -> dict:
        fields = super()._status_fields()
        if self._is_aggregated_sub_bucket() and not fields["statusText"]:
            fields["statusText"] = t("Aggregated liquidations require 1m or higher timeframe")
            return fields
        if not fields["statusText"] and self._scope == "venue" and not self._had_history_rows and not self._covered_spans and not self._wants_bounded:
            fields["statusText"] = t("Live only · no historical data")
            if not fields["statusDetail"]:
                fields["statusDetail"] = t(
                    "Showing live liquidations since opening. Enable background recording or a historical liquidation source for history."
                )
        return fields

    def _meta(self) -> list[dict]:
        short_c = safe_color(self.params.get("short_color"), "#26A69AFF")
        long_c = safe_color(self.params.get("long_color"), "#EF5350FF")
        net_c = safe_color(self.params.get("net_color"), "#2962FFFF")
        short_meta: dict = {
            "id": "short_liq",
            "kind": "plot",
            "title": "Short liquidations",  # i18n: ignore
            "style": "columns",
            "color": short_c,
            "format": "volume",
        }
        if self._layout == "stacked":
            short_meta["stackWith"] = "long_liq"
        long_meta: dict = {
            "id": "long_liq",
            "kind": "plot",
            "title": "Long liquidations",  # i18n: ignore
            "style": "columns",
            "color": long_c,
            "format": "volume",
        }
        if self._layout == "mirrored":
            long_meta["invert"] = True
        return [
            short_meta,
            long_meta,
            {
                "id": "net_liq",
                "kind": "plot",
                "title": "Net liquidations",  # i18n: ignore
                "style": "line",
                "color": net_c,
                "linewidth": 1,
                "format": "volume",
            },
            {
                "id": "Zero",
                "kind": "hline",
                "title": "Zero",  # i18n: ignore
                "price": 0.0,
                "color": "#787B86FF",
                "linestyle": "dotted",
            },
        ]

    # ── Ingestion ───────────────────────────────────────────────────────────

    def _store_liq_bar(self, ms: int, s_val: float, l_val: float) -> None:
        self._liq_bars[ms] = (s_val, l_val)
        if len(self._liq_bars) > MAX_DERIV_POINTS:
            overflow = len(self._liq_bars) - MAX_DERIV_POINTS
            for old_ts in sorted(self._liq_bars)[:overflow]:
                self._liq_bars.pop(old_ts, None)

    def _ingest_liq_periodic_columns(self, columns: dict | None, *, from_history: bool = False) -> int:
        if not isinstance(columns, dict):
            return 0
        raw_times = columns.get("time") or ()
        if not raw_times:
            return 0
        long_col = columns.get("longUsd") or ()
        short_col = columns.get("shortUsd") or ()
        added = 0
        for i, raw_t in enumerate(raw_times):
            try:
                ms = bar_time_ms(raw_t)
            except (TypeError, ValueError):
                continue
            raw_l = long_col[i] if i < len(long_col) else None
            raw_s = short_col[i] if i < len(short_col) else None
            if raw_l is None and raw_s is None:
                continue
            try:
                l_val = max(0.0, float(raw_l)) if raw_l is not None else 0.0
                s_val = max(0.0, float(raw_s)) if raw_s is not None else 0.0
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(l_val) and math.isfinite(s_val)):
                continue
            self._liq_bars[ms] = (s_val, l_val)
            added += 1
        if from_history and added > 0:
            self._had_history_rows = True
        if len(self._liq_bars) > MAX_DERIV_POINTS:
            overflow = len(self._liq_bars) - MAX_DERIV_POINTS
            for old_ts in sorted(self._liq_bars)[:overflow]:
                self._liq_bars.pop(old_ts, None)
        return added

    def _ingest_liq_ticks_into_bars(self, columns: dict | None, *, from_history: bool = False) -> int:
        """Aggregate raw tick liquidations into exact sub-minute bars (zero lookahead)."""
        if not isinstance(columns, dict):
            return 0
        raw_times = columns.get("time") or ()
        if not raw_times:
            return 0
        prices = columns.get("price") or ()
        sizes = columns.get("size") or ()
        notionals = columns.get("notionalUsd") or ()
        sides = columns.get("side") or ()
        event_ids = columns.get("eventId") or ()
        step = self._step_ms()
        added = 0
        for i, raw_t in enumerate(raw_times):
            if i >= len(notionals) or i >= len(sides):
                break
            try:
                ms = bar_time_ms(raw_t)
                usd = float(notionals[i])
                price = float(prices[i]) if i < len(prices) and prices[i] is not None else 0.0
                size = float(sizes[i]) if i < len(sizes) and sizes[i] is not None else (usd / price if price > 0 else usd)
            except (TypeError, ValueError):
                continue
            side = str(sides[i] or "").strip().lower()
            if side not in ("long", "short") or not (math.isfinite(usd) and usd > 0):
                continue
            ev_id = str(event_ids[i]) if i < len(event_ids) and event_ids[i] is not None else ""
            tup_key = (ms, side, round(price, 8), round(size, 8))
            if (ev_id and ev_id in self._tick_seen_ids) or tup_key in self._tick_seen_tuples:
                continue
            if ev_id:
                self._tick_seen_ids.add(ev_id)
            self._tick_seen_tuples.add(tup_key)
            self._tick_seen_order.append((ev_id, tup_key))
            while len(self._tick_seen_order) > MAX_DERIV_POINTS:
                old_id, old_tup = self._tick_seen_order.popleft()
                if old_id:
                    self._tick_seen_ids.discard(old_id)
                self._tick_seen_tuples.discard(old_tup)
            bucket = (ms // step) * step
            prev_s, prev_l = self._liq_bars.get(bucket, (0.0, 0.0))
            if side == "short":
                self._liq_bars[bucket] = (prev_s + usd, prev_l)
            else:
                self._liq_bars[bucket] = (prev_s, prev_l + usd)
            added += 1
        if from_history and added > 0:
            self._had_history_rows = True
        return added

    def _flush_liq_forming_before(self, cols: dict) -> None:
        if self._liq_forming is None:
            return
        parsed_times: list[int] = []
        for raw_t in cols.get("time") or ():
            try:
                parsed_times.append(bar_time_ms(raw_t))
            except (TypeError, ValueError):
                continue
        if not parsed_times:
            return
        lf_t, lf_s, lf_l = self._liq_forming
        if lf_t < min(parsed_times):
            self._store_liq_bar(lf_t, lf_s, lf_l)
            self._liq_forming = None

    # ── Computation ─────────────────────────────────────────────────────────

    def _is_bar_covered(self, b_open: int, b_close: int) -> bool:
        if bar_is_covered(self._covered_spans, b_open, b_close):
            return True
        if self._tick_mode and bar_is_covered(self._tick_covered_spans, b_open, b_close):
            return True
        # CH-H4: Closed bars observed while live connection was active stay 0.0 instead of flickering to None.
        if self._live_covered_since_ms is not None and not self._is_replay and b_open >= self._live_covered_since_ms:
            return True
        return False

    def _compute(
        self,
        bar_times: list[int],
        bar_closes: list[int],
        step: int,
        *,
        cutoff_ms: int | None,
    ) -> dict[str, list[float | None]]:
        if not bar_times or self._is_aggregated_sub_bucket():
            n = len(bar_times)
            return {"short_liq": [None] * n, "long_liq": [None] * n, "net_liq": [None] * n}

        bucket_step = self._step_ms() if self._tick_mode else (
            self._agg_bucket_step_ms()
            if self._scope == "aggregated"
            else (timeframe_ms(self._bar_timeframe() if self._bar_timeframe() in _PERIODIC_LIQ_TIMEFRAMES else _aggregate_timeframe(self._bar_timeframe())) or _MINUTE_MS)
        )

        short_sums: dict[int, float] = {}
        long_sums: dict[int, float] = {}
        has_event: set[int] = set()
        for ts, (s_val, l_val) in self._liq_bars.items():
            if cutoff_ms is not None and ts > cutoff_ms:
                continue
            pos = bisect_right(bar_times, ts) - 1
            if pos < 0:
                continue
            b_open = bar_times[pos]
            raw_c = bar_closes[pos] if pos < len(bar_closes) else None
            b_close = raw_c if (raw_c is not None and raw_c > b_open) else b_open + step
            if ts >= b_close:
                continue
            # Strictly prevent coarse bucket lookahead into a finer chart bar.
            if bucket_step > step and ts + bucket_step > b_close:
                continue
            short_sums[b_open] = short_sums.get(b_open, 0.0) + s_val
            long_sums[b_open] = long_sums.get(b_open, 0.0) + l_val
            has_event.add(b_open)

        shorts: list[float | None] = []
        longs: list[float | None] = []
        nets: list[float | None] = []
        for i, b_open in enumerate(bar_times):
            raw_c = bar_closes[i] if i < len(bar_closes) else None
            b_close = raw_c if (raw_c is not None and raw_c > b_open) else b_open + step
            if b_open in has_event:
                s = short_sums[b_open]
                l_val = long_sums[b_open]
                shorts.append(s)
                longs.append(l_val)
                nets.append(s - l_val)
            elif self._is_bar_covered(b_open, b_close):
                shorts.append(0.0)
                longs.append(0.0)
                nets.append(0.0)
            else:
                shorts.append(None)
                longs.append(None)
                nets.append(None)
        return {"short_liq": shorts, "long_liq": longs, "net_liq": nets}

    def emit_replace(self) -> None:
        raw_times, raw_closes, _, step = self._raw_bar_axes()
        vals = self._compute(raw_times, raw_closes, step, cutoff_ms=self._cutoff_ms())
        disp_times, disp_vals, disp_cols = self._project_values(raw_times, vals, {})
        self._emitted_replace = True
        self._broadcast({
            "op": "replace",
            "meta": self._meta(),
            "behindChart": False,
            "noScale": False,
            "time": disp_times,
            "values": disp_vals,
            "colors": disp_cols,
            **self._status_fields(),
        })
        if not self.feed.projected and self.feed.forming is not None:
            self._emit_forming()

    def _emit_forming(self) -> None:
        if self.feed.projected or self.feed.forming is None or not self._emitted_replace:
            return
        if self._is_aggregated_sub_bucket():
            return
        forming = self.feed.forming
        f_open = int(forming["time"])
        step = self._step_ms()
        raw_close = forming.get("closeTime")
        f_close = int(raw_close) if (raw_close is not None and int(raw_close) > f_open) else f_open + step
        cutoff = self._cutoff_ms()
        buckets: dict[int, tuple[float, float]] = {}
        for ts, (bs, bl) in self._liq_bars.items():
            if f_open <= ts < f_close and (cutoff is None or ts <= cutoff):
                buckets[ts] = (bs, bl)
        if not self._is_replay and self._liq_forming is not None:
            lf_t, lf_s, lf_l = self._liq_forming
            if f_open <= lf_t < f_close:
                buckets[lf_t] = (lf_s, lf_l)
        has_any = bool(buckets)
        s_val = sum(v[0] for v in buckets.values())
        l_val = sum(v[1] for v in buckets.values())
        if not has_any and not self._is_bar_covered(f_open, f_close):
            return
        seq = getattr(self.feed, "forming_seq", None)
        seq_extra = {"seq": seq} if seq is not None else {}
        self._broadcast({
            "op": "update",
            "time": [f_open],
            "values": {"short_liq": [s_val], "long_liq": [l_val], "net_liq": [s_val - l_val]},
            "colors": {},
            **self._status_fields(),
            **seq_extra,
        })

    def _emit_incremental_bars(self, start_idx: int) -> None:
        raw_times, raw_closes, _, step = self._raw_bar_axes()
        if not raw_times or start_idx >= len(raw_times):
            return
        new_times = raw_times[start_idx:]
        new_closes = raw_closes[start_idx:] if len(raw_closes) >= len(raw_times) else []
        vals = self._compute(new_times, new_closes, step, cutoff_ms=self._cutoff_ms())
        self._broadcast_incremental_rows(start_idx, raw_times, new_times, vals, {})

    def on_appended(self, feed, count: int) -> None:
        if not self._emitted_replace or count <= 0:
            return
        raw_times, raw_closes, _, step = self._raw_bar_axes()
        if raw_times and not self._is_replay and self._liq_forming is not None:
            lf_t, lf_s, lf_l = self._liq_forming
            last_open = raw_times[-1]
            raw_last_close = raw_closes[-1] if len(raw_closes) >= len(raw_times) else None
            new_bar_close = raw_last_close if (raw_last_close is not None and raw_last_close > last_open) else last_open + step
            if lf_t < new_bar_close:
                self._store_liq_bar(lf_t, lf_s, lf_l)
                self._liq_forming = None
        if self.feed.projected:
            self.emit_replace()
            return
        if not raw_times:
            return
        self._emit_incremental_bars(max(0, len(raw_times) - count))

    def on_forming(self, feed) -> None:
        self._emit_forming()

    # ── Market I/O ──────────────────────────────────────────────────────────

    def _venue_series(self) -> dict:
        inst = MarketInstrument.from_wire(self.raw.instrument)
        if self._tick_mode:
            return market_data_series(inst, "liquidations", timeframe=None).to_dict()
        tf = self._bar_timeframe()
        return market_data_series(
            inst,
            "liquidations",
            timeframe=tf if tf in _PERIODIC_LIQ_TIMEFRAMES else _aggregate_timeframe(tf),
        ).to_dict()

    async def _load_range(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        if self._scope == "aggregated":
            if self._is_aggregated_sub_bucket():
                return 0
            return await self._load_aggregated_history(market, start_ms, end_ms, max_pages=max_pages)
        return await self._load_venue_history(market, start_ms, end_ms, max_pages=max_pages)

    async def _load_venue_history(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        series = self._venue_series()
        before_ms = end_ms + 1
        added = 0
        for _ in range(max_pages):
            if self._closed or before_ms <= start_ms:
                break
            page = await market.client.read_series({
                "instrumentId": self._instrument_id(),
                "series": series,
                "start": str(start_ms * 1_000_000),
                "before": str(before_ms * 1_000_000),
                "limit": 10_000,
                "fill": "await",
            })
            if not isinstance(page, dict):
                break
            self._absorb_page_status(page, aggregated=False)
            cols = page.get("columns")
            raw_times = cols.get("time") if isinstance(cols, dict) else None
            if not raw_times:
                break
            if self._tick_mode:
                added += self._ingest_liq_ticks_into_bars(cols, from_history=True)
            else:
                added += self._ingest_liq_periodic_columns(cols, from_history=True)
            earliest = min(bar_time_ms(rt) for rt in raw_times)
            if earliest <= start_ms or earliest >= before_ms or not page.get("hasMoreBefore"):
                break
            before_ms = earliest
        if self._loaded_start_ms is None or start_ms < self._loaded_start_ms:
            self._loaded_start_ms = start_ms
        if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
            self._loaded_end_ms = end_ms
        return added

    async def _load_aggregated_history(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        tf = _aggregate_timeframe(self._bar_timeframe())
        cur_end = end_ms
        added = 0
        for _ in range(max_pages):
            if self._closed or cur_end <= start_ms:
                break
            page = await market.aggregate_series(
                instrument_id=self._instrument_id(),
                metric="liquidations",
                timeframe=tf,
                start_ms=start_ms,
                end_ms=cur_end,
                fill="await",
            )
            if not isinstance(page, dict):
                break
            self._absorb_page_status(page, aggregated=True)
            cols = page.get("columns")
            raw_times = cols.get("time") if isinstance(cols, dict) else None
            if not raw_times:
                break
            added += self._ingest_liq_periodic_columns(cols, from_history=True)
            next_before = page.get("nextBefore")
            earliest = min(bar_time_ms(rt) for rt in raw_times)
            if not next_before or earliest <= start_ms:
                break
            nb_ms = bar_time_ms(next_before)
            if nb_ms >= cur_end:
                break
            cur_end = nb_ms
        if self._loaded_start_ms is None or start_ms < self._loaded_start_ms:
            self._loaded_start_ms = start_ms
        if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
            self._loaded_end_ms = end_ms
        return added

    def _emit_after_live_append(self, cols: dict) -> None:
        if not self._emitted_replace:
            self.emit_replace()
            return
        raw_times = self.raw.columns.get("time") or ()
        if not raw_times or self.feed.projected:
            self._schedule_throttled(0.25, self.emit_replace)
            return
        parsed = []
        for raw_t in cols.get("time") or ():
            try:
                parsed.append(bar_time_ms(raw_t))
            except (TypeError, ValueError):
                continue
        if not parsed:
            return
        min_t = min(parsed)
        if self.feed.forming is not None and min_t >= int(self.feed.forming["time"]):
            self._emit_forming()
            return
        if min_t >= int(raw_times[-1]):
            self._emit_incremental_bars(len(raw_times) - 1)
            return
        self._schedule_throttled(0.25, self.emit_replace)

    def _handle_venue_item(self, item: dict) -> bool:
        kind = item.get("type")
        if kind == "status":
            status_changed = self._absorb_stream_status(item)
            state = item.get("state")
            since_ms = _parse_optional_ms(item.get("since"))
            if state in ("live", "delayed"):
                self._mark_live_connected(since_ms)
                if not self._emitted_replace or status_changed:
                    self.emit_replace()
                elif self.feed.forming is not None:
                    self._emit_forming()
            elif state == "failed":
                self._end_live_coverage(since_ms)
                problem = item.get("problem") or {}
                if not self._emitted_replace:
                    self._broadcast({
                        "op": "error",
                        "code": str(problem.get("code") or "unavailable"),
                        "message": str(problem.get("message") or t("Market stopped the series")),
                        "line": None,
                    })
                else:
                    self.emit_replace()
                return False
            else:
                ended_live = self._end_live_coverage(since_ms)
                if (status_changed or ended_live) and self._emitted_replace:
                    self.emit_replace()
            return True

        if kind == "replace":
            page = item.get("page") or {}
            self._absorb_page_status(page, aggregated=False)
            cols = page.get("columns") or {}
            if self._tick_mode:
                self._ingest_liq_ticks_into_bars(cols, from_history=True)
            else:
                self._ingest_liq_periodic_columns(cols, from_history=True)
            bounds = self._history_bounds()
            if bounds is not None:
                earliest = min(self._liq_bars) if self._liq_bars else bounds[0]
                self._loaded_start_ms = earliest
                self._loaded_end_ms = bounds[1]
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            if self._tick_mode:
                if self._ingest_liq_ticks_into_bars(cols, from_history=False) > 0:
                    self._mark_live_connected()
                    self._emit_after_live_append(cols)
            else:
                self._flush_liq_forming_before(cols)
                if self._ingest_liq_periodic_columns(cols, from_history=False) > 0:
                    self._mark_live_connected()
                    self._emit_after_live_append(cols)
            return True

        if kind == "update":
            row = item.get("row")
            if not isinstance(row, dict) or row.get("time") is None:
                return True
            try:
                t_ms = bar_time_ms(row["time"])
            except (TypeError, ValueError):
                return True
            raw_l, raw_s = row.get("longUsd"), row.get("shortUsd")
            try:
                l_val = max(0.0, float(raw_l)) if raw_l is not None else 0.0
                s_val = max(0.0, float(raw_s)) if raw_s is not None else 0.0
            except (TypeError, ValueError):
                return True
            if math.isfinite(l_val) and math.isfinite(s_val):
                if self._liq_forming is not None:
                    lf_t, lf_s, lf_l = self._liq_forming
                    if t_ms > lf_t:
                        self._store_liq_bar(lf_t, lf_s, lf_l)
                self._liq_forming = (t_ms, s_val, l_val)
                self._mark_live_connected(t_ms)
                if not self._emitted_replace:
                    self.emit_replace()
                else:
                    self._emit_forming()
            return True
        return True

    def _handle_aggregate_item(self, item: dict) -> bool:
        kind = item.get("type")
        if kind == "status":
            status_changed = self._absorb_stream_status(item)
            state = item.get("state")
            since_ms = _parse_optional_ms(item.get("since"))
            if state in ("live", "delayed"):
                self._mark_live_connected(since_ms)
                if not self._emitted_replace or status_changed:
                    self.emit_replace()
                elif self.feed.forming is not None:
                    self._emit_forming()
            elif state == "failed":
                self._end_live_coverage(since_ms)
                problem = item.get("problem") or {}
                if not self._emitted_replace:
                    self._broadcast({
                        "op": "error",
                        "code": str(problem.get("code") or "unavailable"),
                        "message": str(problem.get("message") or t("Aggregated derivatives stream stopped")),
                        "line": None,
                    })
                else:
                    self.emit_replace()
                return False
            else:
                ended_live = self._end_live_coverage(since_ms)
                if (status_changed or ended_live) and self._emitted_replace:
                    self.emit_replace()
            return True

        if kind == "replace":
            page = item.get("page") or {}
            self._absorb_page_status(page, aggregated=True)
            cols = page.get("columns") or {}
            self._ingest_liq_periodic_columns(cols, from_history=True)
            bounds = self._history_bounds()
            if bounds is not None:
                earliest = min(self._liq_bars) if self._liq_bars else bounds[0]
                self._loaded_start_ms = earliest
                self._loaded_end_ms = bounds[1]
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            self._flush_liq_forming_before(cols)
            if self._ingest_liq_periodic_columns(cols, from_history=False) > 0:
                self._mark_live_connected()
                self._emit_after_live_append(cols)
            return True

        if kind == "update":
            row = item.get("row")
            if not isinstance(row, dict) or row.get("time") is None:
                return True
            try:
                t_ms = bar_time_ms(row["time"])
            except (TypeError, ValueError):
                return True
            raw_l, raw_s = row.get("longUsd"), row.get("shortUsd")
            try:
                l_val = max(0.0, float(raw_l)) if raw_l is not None else 0.0
                s_val = max(0.0, float(raw_s)) if raw_s is not None else 0.0
            except (TypeError, ValueError):
                return True
            if math.isfinite(l_val) and math.isfinite(s_val):
                if self._liq_forming is not None:
                    lf_t, lf_s, lf_l = self._liq_forming
                    if t_ms > lf_t:
                        self._store_liq_bar(lf_t, lf_s, lf_l)
                self._liq_forming = (t_ms, s_val, l_val)
                self._mark_live_connected(t_ms)
                if not self._emitted_replace:
                    self.emit_replace()
                elif self.feed.forming is not None and not self.feed.projected:
                    self._emit_forming()
                else:
                    self._schedule_throttled(0.25, self.emit_replace)
            return True
        return True

    async def _run(self, gen: int) -> None:
        market = self._market()
        if market is None:
            self._broadcast({
                "op": "error",
                "code": "unavailable",
                "message": t("Market data service is unavailable"),
                "line": None,
            })
            return

        self._is_historical_mode = self._wants_bounded
        if self._is_aggregated_sub_bucket():
            self.emit_replace()
            return

        sub = None
        try:
            if self._is_historical_mode:
                bounds = self._history_bounds()
                if bounds is not None:
                    await self._load_range(market, bounds[0], bounds[1], max_pages=MAX_DERIV_PAGES)
                if not self._closed and gen == self._generation:
                    self.emit_replace()
                return

            if self._scope == "aggregated":
                tf = _aggregate_timeframe(self._bar_timeframe())
                sub = await market.subscribe_aggregate(
                    instrument_id=self._instrument_id(),
                    metric="liquidations",
                    timeframe=tf,
                )
                if self._closed or gen != self._generation:
                    await sub.close()
                    return
                self._sub = sub
                async for item in sub:
                    if self._closed or gen != self._generation:
                        return
                    if not self._handle_aggregate_item(item):
                        return
                return

            if self._tick_mode:
                bounds = self._history_bounds()
                if bounds is not None:
                    await self._load_venue_history(market, bounds[0], bounds[1], max_pages=3)
                if self._closed or gen != self._generation:
                    return
                self.emit_replace()
                sub = await market.subscribe(self.raw.instrument, self._venue_series(), 1)
            else:
                sub = await market.subscribe(self.raw.instrument, self._venue_series(), DEFAULT_WINDOW)
            if self._closed or gen != self._generation:
                await sub.close()
                return
            self._sub = sub
            async for item in sub:
                if self._closed or gen != self._generation:
                    return
                if not self._handle_venue_item(item):
                    return
        except asyncio.CancelledError:
            raise
        except ContractError as exc:
            if self._closed or gen != self._generation:
                return
            if exc.code in ("unsupported", "no_data"):
                self._status_text = exc.message or t("No liquidation data for this symbol")
                self.emit_replace()
                return
            self._emit_contract_error(exc)
        except OSError as exc:
            if self._closed or gen != self._generation:
                return
            self._emit_io_error(exc)
        finally:
            self._end_live_coverage()
            if sub is not None:
                if self._sub is sub:
                    self._sub = None
                try:
                    await sub.close()
                except (ContractError, OSError):
                    pass
