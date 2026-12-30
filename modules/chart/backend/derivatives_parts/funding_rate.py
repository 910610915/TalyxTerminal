"""Native ``funding_rate`` indicator (venue or cross-exchange aggregated, settled rates only)."""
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

_DEFAULT_FUNDING_INTERVAL_H = 8.0
_HOURS_PER_YEAR = 8760.0


def convert_funding_percent(
    rate_decimal: float,
    *,
    display: str = "8h",
    interval_hours: float = _DEFAULT_FUNDING_INTERVAL_H,
    is_already_8h: bool = False,
) -> float:
    """Convert a decimal funding rate to display percent under ``interval`` / ``8h`` / ``annual``."""
    ih = interval_hours if (math.isfinite(interval_hours) and interval_hours > 0) else _DEFAULT_FUNDING_INTERVAL_H
    if is_already_8h:
        if display == "annual":
            return rate_decimal * (_HOURS_PER_YEAR / 8.0) * 100.0
        return rate_decimal * 100.0
    if display == "interval":
        return rate_decimal * 100.0
    if display == "annual":
        return rate_decimal * (_HOURS_PER_YEAR / ih) * 100.0
    return rate_decimal * (8.0 / ih) * 100.0


class FundingRateInstance(BaseDerivativeInstance):
    """Settled funding rate (ignores live predicted-rate ``update`` ticks in both venue and aggregated modes)."""

    def __init__(self, manager, key, feed, indicator_id, params):
        super().__init__(manager, key, feed, indicator_id, params)
        raw_display = str(self.params.get("display") or "8h")
        self._display = raw_display if raw_display in ("interval", "8h", "annual") else "8h"
        self._fr_times: list[int] = []
        self._fr_rates: list[float] = []
        self._fr_intervals: list[float] = []

    def _clear_data(self) -> None:
        super()._clear_data()
        self._fr_times.clear()
        self._fr_rates.clear()
        self._fr_intervals.clear()

    def _status_fields(self) -> dict:
        fields = super()._status_fields()
        # Aggregated funding from Market is always 8h-normalized; note clearly when display="interval".
        if self._scope == "aggregated" and self._display == "interval" and not fields["statusText"]:
            fields["statusText"] = t("8h normalized")
            if not fields["statusDetail"]:
                fields["statusDetail"] = t("Cross-venue aggregated funding is normalized to 8h intervals.")
        return fields

    def _meta(self) -> list[dict]:
        pos = safe_color(self.params.get("positive"), "#26A69AFF")
        return [
            {
                "id": "Funding rate",
                "kind": "plot",
                "title": "Funding rate",  # i18n: ignore
                "style": "columns",
                "color": pos,
                "dynamic": True,
                "format": "percent",
                "precision": 2 if self._display == "annual" else 4,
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

    def _insert_funding_point(self, ms: int, rate: float, iv: float) -> None:
        if not self._fr_times or ms > self._fr_times[-1]:
            self._fr_times.append(ms)
            self._fr_rates.append(rate)
            self._fr_intervals.append(iv)
        elif ms == self._fr_times[-1]:
            self._fr_rates[-1] = rate
            self._fr_intervals[-1] = iv
        else:
            idx = bisect_left(self._fr_times, ms)
            if idx < len(self._fr_times) and self._fr_times[idx] == ms:
                self._fr_rates[idx] = rate
                self._fr_intervals[idx] = iv
            else:
                self._fr_times.insert(idx, ms)
                self._fr_rates.insert(idx, rate)
                self._fr_intervals.insert(idx, iv)

    def _trim_funding(self) -> None:
        overflow = len(self._fr_times) - MAX_DERIV_POINTS
        if overflow > 0:
            del self._fr_times[:overflow]
            del self._fr_rates[:overflow]
            del self._fr_intervals[:overflow]

    def _ingest_funding_columns(self, columns: dict | None, *, aggregated: bool) -> int:
        if not isinstance(columns, dict):
            return 0
        raw_times = columns.get("time") or ()
        if not raw_times:
            return 0
        rate_col = (columns.get("rate8h") if aggregated else columns.get("rate")) or ()
        iv_col = () if aggregated else (columns.get("intervalHours") or ())
        added = 0
        for i, raw_t in enumerate(raw_times):
            raw_r = rate_col[i] if i < len(rate_col) else None
            if raw_r is None:
                continue
            try:
                ms = bar_time_ms(raw_t)
                rate = float(raw_r)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(rate):
                continue
            raw_iv = iv_col[i] if i < len(iv_col) else None
            try:
                iv = float(raw_iv) if raw_iv is not None else _DEFAULT_FUNDING_INTERVAL_H
            except (TypeError, ValueError):
                iv = _DEFAULT_FUNDING_INTERVAL_H
            if not math.isfinite(iv) or iv <= 0:
                iv = _DEFAULT_FUNDING_INTERVAL_H
            self._insert_funding_point(ms, rate, iv)
            added += 1
        self._trim_funding()
        return added

    # ── Computation ─────────────────────────────────────────────────────────

    def _funding_for_bar(self, b_open: int, b_close: int, *, cutoff_ms: int | None) -> float | None:
        if not self._fr_times:
            return None
        upper = min(b_close, cutoff_ms + 1) if cutoff_ms is not None else b_close
        idx = bisect_left(self._fr_times, upper) - 1
        if idx < 0:
            return None
        return convert_funding_percent(
            self._fr_rates[idx],
            display=self._display,
            interval_hours=self._fr_intervals[idx],
            is_already_8h=(self._scope == "aggregated"),
        )

    def _compute(
        self,
        bar_times: list[int],
        bar_closes: list[int],
        step: int,
        *,
        cutoff_ms: int | None,
    ) -> tuple[dict[str, list[float | None]], dict[str, list]]:
        pos_color = safe_color(self.params.get("positive"), "#26A69AFF")
        neg_color = safe_color(self.params.get("negative"), "#EF5350FF")
        vals: list[float | None] = []
        cols: list[str] = []
        for i, b_open in enumerate(bar_times):
            raw_c = bar_closes[i] if i < len(bar_closes) else None
            b_close = raw_c if (raw_c is not None and raw_c > b_open) else b_open + step
            v = self._funding_for_bar(b_open, b_close, cutoff_ms=cutoff_ms)
            vals.append(v)
            cols.append("na" if v is None else (pos_color if v >= 0.0 else neg_color))
        return {"Funding rate": vals}, {"Funding rate": cols}

    def emit_replace(self) -> None:
        raw_times, raw_closes, _, step = self._raw_bar_axes()
        vals, cols = self._compute(raw_times, raw_closes, step, cutoff_ms=self._cutoff_ms())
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
        v = self._funding_for_bar(f_open, f_close, cutoff_ms=self._cutoff_ms())
        if v is None:
            return
        pos_color = safe_color(self.params.get("positive"), "#26A69AFF")
        neg_color = safe_color(self.params.get("negative"), "#EF5350FF")
        seq = getattr(self.feed, "forming_seq", None)
        seq_extra = {"seq": seq} if seq is not None else {}
        self._broadcast({
            "op": "update",
            "time": [f_open],
            "values": {"Funding rate": [v]},
            "colors": {"Funding rate": [pos_color if v >= 0.0 else neg_color]},
            **self._status_fields(),
            **seq_extra,
        })

    def on_appended(self, feed, count: int) -> None:
        if not self._emitted_replace or count <= 0:
            return
        if self.feed.projected:
            self.emit_replace()
            return
        raw_times, raw_closes, _, step = self._raw_bar_axes()
        if not raw_times:
            return
        start = max(0, len(raw_times) - count)
        new_times = raw_times[start:]
        new_closes = raw_closes[start:] if len(raw_closes) >= len(raw_times) else []
        vals, cols = self._compute(new_times, new_closes, step, cutoff_ms=self._cutoff_ms())
        self._broadcast_incremental_rows(start, raw_times, new_times, vals, cols)

    def on_forming(self, feed) -> None:
        self._emit_forming()

    # ── Market I/O ──────────────────────────────────────────────────────────

    def _venue_series(self) -> dict:
        inst = MarketInstrument.from_wire(self.raw.instrument)
        return market_data_series(inst, "funding_rate").to_dict()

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
            added += self._ingest_funding_columns(cols, aggregated=False)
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
                metric="funding_rate",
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
            added += self._ingest_funding_columns(cols, aggregated=True)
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

    def _emit_after_settled_append(self, cols: dict) -> None:
        if not self._emitted_replace:
            self.emit_replace()
            return
        raw_times, raw_closes, _, step = self._raw_bar_axes()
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
        if self.feed.forming is not None and min_t >= int(self.feed.forming["time"]):
            self._emit_forming()
            return
        if min_t >= raw_times[-1]:
            start = len(raw_times) - 1
            new_times = raw_times[start:]
            new_closes = raw_closes[start:] if len(raw_closes) >= len(raw_times) else []
            vals, c = self._compute(new_times, new_closes, step, cutoff_ms=self._cutoff_ms())
            self._broadcast_incremental_rows(start, raw_times, new_times, vals, c)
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
            n = self._ingest_funding_columns(cols, aggregated=False)
            if not self._fr_times and fill_state == "filling":
                return True
            if not self._fr_times and fill_state == "failed":
                problem = fill.get("problem") or {}
                self._broadcast({
                    "op": "error",
                    "code": str(problem.get("code") or "missing_data"),
                    "message": str(problem.get("message") or t("Market returned no historical funding rate points")),
                    "line": None,
                })
                return False
            if n > 0:
                self._had_history_rows = True
            bounds = self._history_bounds()
            if bounds is not None:
                self._loaded_start_ms = self._fr_times[0] if self._fr_times else bounds[0]
                self._loaded_end_ms = bounds[1]
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            if self._ingest_funding_columns(cols, aggregated=False) > 0:
                self._emit_after_settled_append(cols)
            return True

        # Live predicted funding updates intentionally do NOT repaint settled funding bars.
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
            if self._ingest_funding_columns(cols, aggregated=True) > 0:
                self._had_history_rows = True
            bounds = self._history_bounds()
            if bounds is not None:
                self._loaded_start_ms = self._fr_times[0] if self._fr_times else bounds[0]
                self._loaded_end_ms = bounds[1]
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            if self._ingest_funding_columns(cols, aggregated=True) > 0:
                self._emit_after_settled_append(cols)
            return True

        # CH-H5: Ignore predicted-rate live ``update`` items in aggregated mode too (settled-only invariant).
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
                    metric="funding_rate",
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
                self._status_text = exc.message or t("No funding rate data for this symbol")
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
