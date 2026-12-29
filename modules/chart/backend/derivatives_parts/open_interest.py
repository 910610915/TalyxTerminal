"""Native ``open_interest`` indicator (venue or cross-exchange aggregated, coin or quote/USD)."""
from __future__ import annotations

import asyncio
import math
from bisect import bisect_left

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from ..marketdata import Market
from ..orderflow_alerts import bar_time_ms
from ..wire import DEFAULT_WINDOW
from .base import (
    MAX_DERIV_PAGES,
    MAX_DERIV_POINTS,
    BaseDerivativeInstance,
    _aggregate_timeframe,
)
from .native_base import safe_color


def _has_ohlc_variation(
    opens: list[float | None],
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
) -> bool:
    for o, h, l_val, c in zip(opens, highs, lows, closes, strict=False):
        if o is None or h is None or l_val is None or c is None:
            continue
        if h != l_val or o != c:
            return True
    return False


class OpenInterestInstance(BaseDerivativeInstance):
    """Venue or aggregated Open Interest; renders as a clean line when series is single-value per bar."""

    def __init__(self, manager, key, feed, indicator_id, params):
        super().__init__(manager, key, feed, indicator_id, params)
        raw_unit = str(self.params.get("unit") or "auto")
        if raw_unit in ("usd", "coin"):
            self._unit = raw_unit
        else:
            # Declarative "auto": USD for cross-exchange aggregated view, coin for single-venue view.
            self._unit = "usd" if self._scope == "aggregated" else "coin"
        self._oi_times: list[int] = []
        self._oi_coin: list[float | None] = []
        self._oi_usd: list[float | None] = []
        self._oi_obs: tuple[int, float | None, float | None] | None = None
        self._render_as_line: bool = self._scope == "aggregated"

    def _clear_data(self) -> None:
        super()._clear_data()
        self._oi_times.clear()
        self._oi_coin.clear()
        self._oi_usd.clear()
        self._oi_obs = None
        self._render_as_line = self._scope == "aggregated"

    def _meta(self) -> list[dict]:
        up = safe_color(self.params.get("up_color"), "#26A69AFF")
        if self._render_as_line:
            return [
                {
                    "id": "Open Interest (close)",
                    "kind": "plot",
                    "title": "Open Interest",  # i18n: ignore
                    "style": "line",
                    "color": up,
                    "linewidth": 2,
                    "dynamic": True,
                    "format": "volume",
                },
            ]
        return [
            {
                "id": "Open Interest",
                "kind": "candle",
                "title": "Open Interest",  # i18n: ignore
                "color": up,
                "dynamic": True,
                "format": "volume",
            },
        ]

    # ── Ingestion ───────────────────────────────────────────────────────────

    def _insert_oi_point(self, ms: int, coin_val: float | None, usd_val: float | None) -> None:
        if not self._oi_times or ms > self._oi_times[-1]:
            self._oi_times.append(ms)
            self._oi_coin.append(coin_val)
            self._oi_usd.append(usd_val)
        elif ms == self._oi_times[-1]:
            self._oi_coin[-1] = coin_val if coin_val is not None else self._oi_coin[-1]
            self._oi_usd[-1] = usd_val if usd_val is not None else self._oi_usd[-1]
        else:
            idx = bisect_left(self._oi_times, ms)
            if idx < len(self._oi_times) and self._oi_times[idx] == ms:
                self._oi_coin[idx] = coin_val if coin_val is not None else self._oi_coin[idx]
                self._oi_usd[idx] = usd_val if usd_val is not None else self._oi_usd[idx]
            else:
                self._oi_times.insert(idx, ms)
                self._oi_coin.insert(idx, coin_val)
                self._oi_usd.insert(idx, usd_val)

    def _trim_oi(self) -> None:
        overflow = len(self._oi_times) - MAX_DERIV_POINTS
        if overflow > 0:
            del self._oi_times[:overflow]
            del self._oi_coin[:overflow]
            del self._oi_usd[:overflow]

    def _ingest_oi_columns(self, columns: dict | None, *, aggregated: bool) -> int:
        if not isinstance(columns, dict):
            return 0
        raw_times = columns.get("time") or ()
        if not raw_times:
            return 0
        coin_col = (columns.get("oiCoin") if aggregated else columns.get("value")) or ()
        usd_col = (columns.get("oiUsd") if aggregated else columns.get("valueQuote")) or ()
        added = 0
        for i, raw_t in enumerate(raw_times):
            try:
                ms = bar_time_ms(raw_t)
            except (TypeError, ValueError):
                continue
            raw_c = coin_col[i] if i < len(coin_col) else None
            raw_u = usd_col[i] if i < len(usd_col) else None
            try:
                c_val = float(raw_c) if raw_c is not None else None
                if c_val is not None and not math.isfinite(c_val):
                    c_val = None
            except (TypeError, ValueError):
                c_val = None
            try:
                u_val = float(raw_u) if raw_u is not None else None
                if u_val is not None and not math.isfinite(u_val):
                    u_val = None
            except (TypeError, ValueError):
                u_val = None
            if c_val is None and u_val is None:
                continue
            self._insert_oi_point(ms, c_val, u_val)
            added += 1
        self._trim_oi()
        return added

    # ── Computation ─────────────────────────────────────────────────────────

    def _resolve_oi_value(self, idx: int, bar_close_px: float | None) -> float | None:
        if self._unit == "usd":
            u_val = self._oi_usd[idx]
            if u_val is not None:
                return u_val
            c_val = self._oi_coin[idx]
            if c_val is not None and bar_close_px is not None and math.isfinite(bar_close_px) and bar_close_px > 0:
                return c_val * bar_close_px
            return None
        c_val = self._oi_coin[idx]
        if c_val is not None:
            return c_val
        u_val = self._oi_usd[idx]
        if u_val is not None and bar_close_px is not None and math.isfinite(bar_close_px) and bar_close_px > 0:
            return u_val / bar_close_px
        return None

    def _resolve_oi_obs_value(self, bar_close_px: float | None) -> float | None:
        if self._oi_obs is None:
            return None
        _ms, c_val, u_val = self._oi_obs
        if self._unit == "usd":
            if u_val is not None:
                return u_val
            if c_val is not None and bar_close_px is not None and math.isfinite(bar_close_px) and bar_close_px > 0:
                return c_val * bar_close_px
            return None
        if c_val is not None:
            return c_val
        if u_val is not None and bar_close_px is not None and math.isfinite(bar_close_px) and bar_close_px > 0:
            return u_val / bar_close_px
        return None

    def _oi_candle_for_bar(
        self,
        b_open: int,
        b_close: int,
        bar_close_px: float | None,
        *,
        live: bool,
        cutoff_ms: int | None,
    ) -> tuple[float, float, float, float] | None:
        upper = min(b_close, cutoff_ms + 1) if cutoff_ms is not None else b_close
        first = bisect_left(self._oi_times, b_open)
        end = bisect_left(self._oi_times, upper)
        vals: list[float] = []
        if first > 0 and (first == end or self._oi_times[first] > b_open):
            carried = self._resolve_oi_value(first - 1, bar_close_px)
            if carried is not None:
                vals.append(carried)
        for idx in range(first, end):
            v = self._resolve_oi_value(idx, bar_close_px)
            if v is not None:
                vals.append(v)
        if live and self._oi_obs is not None:
            obs_ms = self._oi_obs[0]
            if b_open <= obs_ms < upper:
                obs_v = self._resolve_oi_obs_value(bar_close_px)
                if obs_v is not None:
                    vals.append(obs_v)
        if not vals:
            return None
        return vals[0], max(vals), min(vals), vals[-1]

    def _compute(
        self,
        bar_times: list[int],
        bar_closes: list[int],
        bar_close_px: list[float | None],
        step: int,
        *,
        cutoff_ms: int | None,
        prev_close: float | None = None,
        render_as_line: bool | None = None,
    ) -> tuple[dict[str, list[float | None]], dict[str, list], bool]:
        up_color = safe_color(self.params.get("up_color"), "#26A69AFF")
        down_color = safe_color(self.params.get("down_color"), "#EF5350FF")
        opens: list[float | None] = []
        highs: list[float | None] = []
        lows: list[float | None] = []
        closes: list[float | None] = []
        shades: list[str] = []
        last_c = prev_close
        for i, b_open in enumerate(bar_times):
            raw_c = bar_closes[i] if i < len(bar_closes) else None
            b_close = raw_c if (raw_c is not None and raw_c > b_open) else b_open + step
            px = bar_close_px[i] if i < len(bar_close_px) else None
            candle = self._oi_candle_for_bar(b_open, b_close, px, live=False, cutoff_ms=cutoff_ms)
            if candle is None:
                opens.append(None)
                highs.append(None)
                lows.append(None)
                closes.append(None)
                shades.append("na")
            else:
                o, h, l_val, c = candle
                opens.append(o)
                highs.append(h)
                lows.append(l_val)
                closes.append(c)
                shade = up_color if (last_c is None or c >= last_c) else down_color
                shades.append(shade)
                last_c = c
        use_line = (
            render_as_line
            if render_as_line is not None
            else (self._scope == "aggregated" or not _has_ohlc_variation(opens, highs, lows, closes))
        )
        values = {
            "Open Interest (open)": opens,
            "Open Interest (high)": highs,
            "Open Interest (low)": lows,
            "Open Interest (close)": closes,
        }
        if use_line:
            colors: dict[str, list] = {"Open Interest (close)": shades}
        else:
            colors = {"Open Interest": ["na" if s == "na" else [s, s, s] for s in shades]}
        return values, colors, use_line

    def emit_replace(self) -> None:
        cutoff = self._cutoff_ms()
        raw_times, raw_closes, raw_close_px, step = self._raw_bar_axes()
        vals, cols, use_line = self._compute(raw_times, raw_closes, raw_close_px, step, cutoff_ms=cutoff)
        self._render_as_line = use_line
        disp_times, disp_vals, disp_cols = self._project_values(raw_times, vals, cols)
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
        forming = self.feed.forming
        f_open = int(forming["time"])
        step = self._step_ms()
        raw_close = forming.get("closeTime")
        f_close = int(raw_close) if (raw_close is not None and int(raw_close) > f_open) else f_open + step
        px = forming.get("close")
        candle = self._oi_candle_for_bar(
            f_open, f_close, float(px) if px is not None else None,
            live=not self._is_replay, cutoff_ms=self._cutoff_ms(),
        )
        if candle is None:
            return
        o, h, l_val, c = candle
        prev_c = None
        if self.output is not None:
            for val in reversed(self.output["values"].get("Open Interest (close)") or ()):
                if val is not None:
                    prev_c = val
                    break
        up_color = safe_color(self.params.get("up_color"), "#26A69AFF")
        down_color = safe_color(self.params.get("down_color"), "#EF5350FF")
        shade = up_color if (prev_c is None or c >= prev_c) else down_color
        seq = getattr(self.feed, "forming_seq", None)
        seq_extra = {"seq": seq} if seq is not None else {}
        colors = (
            {"Open Interest (close)": [shade]}
            if self._render_as_line
            else {"Open Interest": [[shade, shade, shade]]}
        )
        self._broadcast({
            "op": "update",
            "time": [f_open],
            "values": {
                "Open Interest (open)": [o],
                "Open Interest (high)": [h],
                "Open Interest (low)": [l_val],
                "Open Interest (close)": [c],
            },
            "colors": colors,
            **self._status_fields(),
            **seq_extra,
        })

    def _emit_incremental_bars(self, start_idx: int) -> None:
        raw_times, raw_closes, raw_close_px, step = self._raw_bar_axes()
        if not raw_times or start_idx >= len(raw_times):
            return
        new_times = raw_times[start_idx:]
        new_closes = raw_closes[start_idx:] if len(raw_closes) >= len(raw_times) else []
        new_px = raw_close_px[start_idx:] if len(raw_close_px) >= len(raw_times) else []
        prev_c = None
        if self.output is not None:
            prev_col = self.output["values"].get("Open Interest (close)") or ()
            for val in reversed(prev_col[:start_idx]):
                if val is not None:
                    prev_c = val
                    break
        vals, cols, _ = self._compute(
            new_times, new_closes, new_px, step,
            cutoff_ms=self._cutoff_ms(), prev_close=prev_c, render_as_line=self._render_as_line,
        )
        if self._scope == "venue" and self._render_as_line and _has_ohlc_variation(
            vals["Open Interest (open)"], vals["Open Interest (high)"],
            vals["Open Interest (low)"], vals["Open Interest (close)"],
        ):
            self.emit_replace()
            return
        self._broadcast_incremental_rows(start_idx, raw_times, new_times, vals, cols)

    def on_appended(self, feed, count: int) -> None:
        if not self._emitted_replace or count <= 0:
            return
        if self.feed.projected:
            self.emit_replace()
            return
        raw_times = self.raw.columns.get("time") or ()
        if not raw_times:
            return
        self._emit_incremental_bars(max(0, len(raw_times) - count))

    def on_forming(self, feed) -> None:
        self._emit_forming()

    # ── Market I/O ──────────────────────────────────────────────────────────

    def _venue_series(self) -> dict:
        inst = MarketInstrument.from_wire(self.raw.instrument)
        return market_data_series(inst, "open_interest").to_dict()

    async def _load_range(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        if self._scope == "aggregated":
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
            added += self._ingest_oi_columns(cols, aggregated=False)
            earliest = min(bar_time_ms(rt) for rt in raw_times)
            if earliest <= start_ms or earliest >= before_ms or not page.get("hasMoreBefore"):
                break
            before_ms = earliest
        if added > 0:
            self._had_history_rows = True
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
                metric="open_interest",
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
            added += self._ingest_oi_columns(cols, aggregated=True)
            next_before = page.get("nextBefore")
            earliest = min(bar_time_ms(rt) for rt in raw_times)
            if not next_before or earliest <= start_ms:
                break
            nb_ms = bar_time_ms(next_before)
            if nb_ms >= cur_end:
                break
            cur_end = nb_ms
        if added > 0:
            self._had_history_rows = True
        if self._loaded_start_ms is None or start_ms < self._loaded_start_ms:
            self._loaded_start_ms = start_ms
        if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
            self._loaded_end_ms = end_ms
        return added

    def _emit_after_live_append(self, cols: dict) -> None:
        """Emit incremental update/replace after live OI append without rescanning 50k bars on each tick."""
        if not self._emitted_replace:
            self.emit_replace()
            return
        raw_times = self.raw.columns.get("time") or ()
        if not raw_times or self.feed.projected:
            self.emit_replace()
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
        last_open = int(raw_times[-1])
        if min_t >= last_open:
            # Update only the tail bar or forming bar cleanly.
            if self.feed.forming is not None and min_t >= int(self.feed.forming["time"]):
                self._emit_forming()
            else:
                self._emit_incremental_bars(len(raw_times) - 1)
            return
        self._schedule_throttled(0.25, self.emit_replace)

    def _handle_venue_item(self, item: dict) -> bool:
        kind = item.get("type")
        if kind == "status":
            status_changed = self._absorb_stream_status(item)
            state = item.get("state")
            if state in ("live", "delayed"):
                self._live_connected = True
            elif state == "failed":
                self._live_connected = False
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
                self._live_connected = False
            if status_changed and self._emitted_replace:
                self.emit_replace()
            return True

        if kind == "replace":
            page = item.get("page") or {}
            fill = page.get("fill") or {}
            fill_state = fill.get("state") or "done"
            self._absorb_page_status(page, aggregated=False)
            cols = page.get("columns") or {}
            n = self._ingest_oi_columns(cols, aggregated=False)
            if not self._oi_times and fill_state == "filling":
                return True
            if not self._oi_times and fill_state == "failed":
                problem = fill.get("problem") or {}
                self._broadcast({
                    "op": "error",
                    "code": str(problem.get("code") or "missing_data"),
                    "message": str(problem.get("message") or t("Market returned no historical open interest points")),
                    "line": None,
                })
                return False
            if n > 0:
                self._had_history_rows = True
            bounds = self._history_bounds()
            if bounds is not None:
                self._loaded_start_ms = self._oi_times[0] if self._oi_times else bounds[0]
                self._loaded_end_ms = bounds[1]
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            if self._ingest_oi_columns(cols, aggregated=False) > 0:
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
            raw_c, raw_u = row.get("value"), row.get("valueQuote")
            c_val = float(raw_c) if raw_c is not None and math.isfinite(float(raw_c)) else None
            u_val = float(raw_u) if raw_u is not None and math.isfinite(float(raw_u)) else None
            if c_val is not None or u_val is not None:
                self._oi_obs = (t_ms, c_val, u_val)
                self._emit_forming()
            return True
        return True

    def _handle_aggregate_item(self, item: dict) -> bool:
        kind = item.get("type")
        if kind == "status":
            status_changed = self._absorb_stream_status(item)
            state = item.get("state")
            if state in ("live", "delayed"):
                self._live_connected = True
            elif state == "failed":
                self._live_connected = False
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
                self._live_connected = False
            if status_changed and self._emitted_replace:
                self.emit_replace()
            return True

        if kind == "replace":
            page = item.get("page") or {}
            self._absorb_page_status(page, aggregated=True)
            cols = page.get("columns") or {}
            if self._ingest_oi_columns(cols, aggregated=True) > 0:
                self._had_history_rows = True
            bounds = self._history_bounds()
            if bounds is not None:
                self._loaded_start_ms = self._oi_times[0] if self._oi_times else bounds[0]
                self._loaded_end_ms = bounds[1]
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            if self._ingest_oi_columns(cols, aggregated=True) > 0:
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
            raw_c, raw_u = row.get("oiCoin"), row.get("oiUsd")
            c_val = float(raw_c) if raw_c is not None and math.isfinite(float(raw_c)) else None
            u_val = float(raw_u) if raw_u is not None and math.isfinite(float(raw_u)) else None
            if c_val is not None or u_val is not None:
                self._insert_oi_point(t_ms, c_val, u_val)
                self._trim_oi()
                self._oi_obs = (t_ms, c_val, u_val)
                self._live_connected = True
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
                    metric="open_interest",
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
                self._status_text = exc.message or t("No open interest data for this symbol")
                self.emit_replace()
                return
            self._emit_contract_error(exc)
        except OSError as exc:
            if self._closed or gen != self._generation:
                return
            self._emit_io_error(exc)
        finally:
            if sub is not None:
                if self._sub is sub:
                    self._sub = None
                try:
                    await sub.close()
                except (ContractError, OSError):
                    pass
