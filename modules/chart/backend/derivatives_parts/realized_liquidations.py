"""Native ``realized_liquidations`` main-pane price-binned profile (strictly tick-only)."""
from __future__ import annotations

import asyncio
import math

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from ..marketdata import Market
from ..orderflow_alerts import bar_time_ms
from ..pine import visible as pine_visible
from .base import MAX_DERIV_PAGES, MAX_LIQ_TICKS, BaseDerivativeInstance
from .native_base import safe_color

_DEFAULT_RL_LONG_COLOR = "#EF5350B3"
_DEFAULT_RL_SHORT_COLOR = "#26A69AB3"


def compute_realized_liquidation_profile(
    ticks: list[tuple[int, float, float, str]],
    *,
    start_ms: int,
    end_ms: int,
    row_count: int = 60,
    price_increment: float | None = None,
    cutoff_ms: int | None = None,
) -> list[dict]:
    """Bin tick-level liquidations ``(time_ms, price, notional_usd, side)`` into price-level rows.

    Returns rows sorted ascending by price: ``{priceLow, priceHigh, priceMid, longUsd, shortUsd}``.
    Strictly never invents synthetic prices when no ticks exist inside ``[start_ms, end_ms)``.
    """
    eff_end = min(end_ms, cutoff_ms + 1) if cutoff_ms is not None else end_ms
    in_range = [
        (price, usd, side)
        for ts, price, usd, side in ticks
        if start_ms <= ts < eff_end
        and math.isfinite(price) and price > 0
        and math.isfinite(usd) and usd > 0
        and side in ("long", "short")
    ]
    if not in_range:
        return []

    rows_n = max(10, min(200, int(row_count)))
    min_p = min(p for p, _, _ in in_range)
    max_p = max(p for p, _, _ in in_range)
    tick = (
        float(price_increment)
        if price_increment is not None and math.isfinite(price_increment) and price_increment > 0
        else 0.0
    )
    span = max_p - min_p
    if span <= 0:
        step = tick if tick > 0 else max(min_p * 0.001, 1e-8)
        base = math.floor(min_p / step) * step if tick > 0 else min_p - step * 0.5
    else:
        raw_step = span / rows_n
        if tick > 0:
            step = max(tick, math.ceil(raw_step / tick) * tick)
            base = math.floor(min_p / tick) * tick
        else:
            step = max(raw_step, 1e-8)
            base = min_p

    buckets: dict[int, list[float]] = {}
    for price, usd, side in in_range:
        idx = int(math.floor((price - base) / step))
        if idx < 0:
            idx = 0
        slot = buckets.get(idx)
        if slot is None:
            slot = [0.0, 0.0]
            buckets[idx] = slot
        if side == "long":
            slot[0] += usd
        else:
            slot[1] += usd

    result: list[dict] = []
    for idx in sorted(buckets):
        long_usd, short_usd = buckets[idx]
        p_low = base + idx * step
        p_high = p_low + step
        result.append({
            "priceLow": round(p_low, 10),
            "priceHigh": round(p_high, 10),
            "priceMid": round((p_low + p_high) * 0.5, 10),
            "longUsd": round(long_usd, 2),
            "shortUsd": round(short_usd, 2),
        })
    return result


# Internal sorted tick record: (time_ms, event_id, price, size, notional_usd, side)
_TickRecord = tuple[int, str, float, float, float, str]


class RealizedLiquidationsInstance(BaseDerivativeInstance):
    """Main-pane realized liquidation price profile with in-place visible-range updates and bounded sorted ticks."""

    def __init__(self, manager, key, feed, indicator_id, params):
        super().__init__(manager, key, feed, indicator_id, params)
        self._scope = "venue"
        raw_range_mode = str(self.params.get("rangeMode") or "lookback_bars")
        self._range_mode = raw_range_mode if raw_range_mode in ("lookback_bars", "visible") else "lookback_bars"
        self._lookback_bars = max(20, min(2000, int(self.params.get("lookbackBars") or 200)))
        self._row_count = max(10, min(200, int(self.params.get("rowCount") or 60)))
        self._dock = "right" if str(self.params.get("dock") or "left") == "right" else "left"

        # Strictly ascending by (time_ms, event_id) so overflow trimming ALWAYS drops oldest ticks.
        self._liq_ticks: list[_TickRecord] = []
        self._seen_ids: set[str] = set()
        self._seen_tuples: set[tuple[int, str, float, float]] = set()
        self._tick_unavailable: bool = False
        self._unsupported: bool = False

    def _clear_data(self) -> None:
        super()._clear_data()
        self._liq_ticks.clear()
        self._seen_ids.clear()
        self._seen_tuples.clear()
        self._tick_unavailable = False
        self._unsupported = False

    def _profile_colors(self) -> dict[str, str | None]:
        raw_long = self.params.get("long_color")
        raw_short = self.params.get("short_color")
        long_c = safe_color(raw_long, _DEFAULT_RL_LONG_COLOR) if raw_long else None
        short_c = safe_color(raw_short, _DEFAULT_RL_SHORT_COLOR) if raw_short else None
        if long_c and long_c.upper() == _DEFAULT_RL_LONG_COLOR:
            long_c = None
        if short_c and short_c.upper() == _DEFAULT_RL_SHORT_COLOR:
            short_c = None
        return {"long": long_c, "short": short_c}

    def _realized_profile_window(self) -> tuple[int, int] | None:
        raw_times, raw_closes, _, step = self._raw_bar_axes()
        if not raw_times:
            return None
        last_close = raw_closes[-1] if (raw_closes and raw_closes[-1] > raw_times[-1]) else raw_times[-1] + step
        if self._range_mode == "visible":
            view = self.params.get(pine_visible.VIEW)
            if isinstance(view, dict):
                if "left" in view and "right" in view:
                    left_ms = int(view["left"])
                    right_ms = int(view["right"]) + step
                    return left_ms, max(left_ms + step, right_ms)
                if "bars" in view:
                    n = max(1, int(view["bars"]))
                    start_idx = max(0, len(raw_times) - n)
                    return raw_times[start_idx], last_close
        start_idx = max(0, len(raw_times) - self._lookback_bars)
        return raw_times[start_idx], last_close

    def _backfill_target_window(self) -> tuple[int, int] | None:
        # CH-H7: Never backfill ticks older than lookbackBars in lookback_bars mode.
        return self._realized_profile_window()

    def _status_fields_for_rows(self, profile_rows: list[dict]) -> dict:
        fields = super()._status_fields()
        if self._unsupported:
            fields["statusText"] = fields["statusText"] or t("No liquidation data for this symbol")
            fields["statusDetail"] = None
            fields["remedy"] = None
            return fields
        if self._tick_unavailable or (len(profile_rows) == 0 and not self._liq_ticks):
            fields["statusText"] = fields["statusText"] or t("No tick-level liquidation data")
            fields["statusDetail"] = fields["statusDetail"] or t(
                "Enable live recording or a tick-level liquidation source to populate price levels."
            )
        return fields

    # ── Tick ingestion (sorted + dual dedupe + bounded memory) ──────────────

    def _ingest_liq_tick_columns(self, columns: dict | None) -> int:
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
        added = 0
        needs_sort = False
        last_key = (self._liq_ticks[-1][0], self._liq_ticks[-1][1]) if self._liq_ticks else None

        for i, raw_t in enumerate(raw_times):
            if i >= len(prices) or i >= len(notionals) or i >= len(sides):
                break
            try:
                ms = bar_time_ms(raw_t)
                price = float(prices[i])
                usd = float(notionals[i])
                raw_sz = sizes[i] if i < len(sizes) else None
                size = float(raw_sz) if raw_sz is not None else (usd / price if price > 0 else 0.0)
            except (TypeError, ValueError):
                continue
            side = str(sides[i] or "").strip().lower()
            if side not in ("long", "short") or not (math.isfinite(price) and price > 0 and math.isfinite(usd) and usd > 0):
                continue
            if not math.isfinite(size) or size < 0:
                size = usd / price
            ev_id = str(event_ids[i]) if i < len(event_ids) and event_ids[i] is not None else ""
            tup_key = (ms, side, round(price, 8), round(size, 8))
            if (ev_id and ev_id in self._seen_ids) or tup_key in self._seen_tuples:
                continue
            if ev_id:
                self._seen_ids.add(ev_id)
            self._seen_tuples.add(tup_key)
            rec: _TickRecord = (ms, ev_id, price, size, usd, side)
            cur_key = (ms, ev_id)
            if last_key is not None and cur_key < last_key:
                needs_sort = True
            else:
                last_key = cur_key
            self._liq_ticks.append(rec)
            added += 1

        if added == 0:
            return 0
        if needs_sort:
            self._liq_ticks.sort(key=lambda rec: (rec[0], rec[1]))
        if len(self._liq_ticks) > MAX_LIQ_TICKS:
            overflow = len(self._liq_ticks) - MAX_LIQ_TICKS
            del self._liq_ticks[:overflow]
            # Rebuild bounded dedupe sets from surviving ticks so memory never leaks.
            self._seen_ids = {rec[1] for rec in self._liq_ticks if rec[1]}
            self._seen_tuples = {(rec[0], rec[5], round(rec[2], 8), round(rec[3], 8)) for rec in self._liq_ticks}
        return added

    def _compute_profile_rows(self) -> list[dict]:
        win = self._realized_profile_window()
        if win is None:
            return []
        start_ms, end_ms = win
        pf = getattr(self.raw, "price_format", None) or {}
        min_move = pf.get("minMove")
        # Pass 4-tuples (time_ms, price, notional_usd, side) to pure binning function.
        simple_ticks = [(rec[0], rec[2], rec[4], rec[5]) for rec in self._liq_ticks]
        return compute_realized_liquidation_profile(
            simple_ticks,
            start_ms=start_ms,
            end_ms=end_ms,
            row_count=self._row_count,
            price_increment=float(min_move) if isinstance(min_move, (int, float)) and min_move > 0 else None,
            cutoff_ms=self._cutoff_ms(),
        )

    def emit_replace(self) -> None:
        profile_rows = self._compute_profile_rows()
        self._emitted_replace = True
        # CH-H7: Emit compact empty time/values alongside ONLY the ~60 profileRows (never 50k timestamps!).
        self._broadcast({
            "op": "replace",
            "meta": [],
            "behindChart": True,
            "noScale": False,
            "time": [],
            "values": {},
            "colors": {},
            "profileRows": profile_rows,
            "profileDock": self._dock,
            "profileColors": self._profile_colors(),
            **self._status_fields_for_rows(profile_rows),
        })

    # ── CH-C3: In-place visible-range update (NO WS teardown!) ──────────────

    def on_view_changed(self, view: dict) -> bool:
        if self._range_mode != "visible" or self._closed:
            return False
        self.params[pine_visible.VIEW] = dict(view)
        if self._emitted_replace:
            self.emit_replace()
        self._maybe_schedule_backfill()
        return True

    def on_appended(self, feed, count: int) -> None:
        if self._emitted_replace and count > 0:
            self._schedule_throttled(0.25, self.emit_replace)

    def on_format(self, feed) -> None:
        if self._emitted_replace:
            self.emit_replace()

    # ── Market I/O ──────────────────────────────────────────────────────────

    def _venue_series(self) -> dict:
        inst = MarketInstrument.from_wire(self.raw.instrument)
        return market_data_series(inst, "liquidations", timeframe=None).to_dict()

    async def _load_range(self, market: Market, start_ms: int, end_ms: int, *, max_pages: int = MAX_DERIV_PAGES) -> int:
        series = self._venue_series()
        before_ms = end_ms + 1
        added = 0
        for _ in range(max_pages):
            if self._closed or before_ms <= start_ms:
                break
            try:
                page = await market.client.read_series({
                    "instrumentId": self._instrument_id(),
                    "series": series,
                    "start": str(start_ms * 1_000_000),
                    "before": str(before_ms * 1_000_000),
                    "limit": 10_000,
                    "fill": "await",
                })
            except asyncio.CancelledError:
                raise
            except ContractError as exc:
                if exc.code == "unsupported":
                    self._unsupported = True
                    self._status_text = exc.message or t("No liquidation data for this symbol")
                else:
                    self._tick_unavailable = not bool(self._liq_ticks)
                break
            if not isinstance(page, dict):
                break
            self._absorb_page_status(page, aggregated=False)
            cols = page.get("columns")
            raw_times = cols.get("time") if isinstance(cols, dict) else None
            if not raw_times:
                break
            added += self._ingest_liq_tick_columns(cols)
            earliest = min(bar_time_ms(rt) for rt in raw_times)
            if earliest <= start_ms or earliest >= before_ms or not page.get("hasMoreBefore"):
                break
            before_ms = earliest
        if self._loaded_start_ms is None or start_ms < self._loaded_start_ms:
            self._loaded_start_ms = start_ms
        if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
            self._loaded_end_ms = end_ms
        return added

    def _handle_venue_item(self, item: dict) -> bool:
        kind = item.get("type")
        if kind == "status":
            status_changed = self._absorb_stream_status(item)
            state = item.get("state")
            if state in ("live", "delayed"):
                self._live_connected = True
                if not self._emitted_replace or status_changed:
                    self.emit_replace()
            elif state == "failed":
                self._live_connected = False
                problem = item.get("problem") or {}
                code = str(problem.get("code") or "unavailable")
                if code == "unsupported":
                    self._unsupported = True
                    self._status_text = str(problem.get("message") or t("No liquidation data for this symbol"))
                else:
                    self._tick_unavailable = not bool(self._liq_ticks)
                self.emit_replace()
                return False
            else:
                self._live_connected = False
                if status_changed and self._emitted_replace:
                    self.emit_replace()
            return True

        if kind == "replace":
            page = item.get("page") or {}
            self._absorb_page_status(page, aggregated=False)
            cols = page.get("columns") or {}
            self._ingest_liq_tick_columns(cols)
            self.emit_replace()
            return True

        if kind == "append":
            cols = item.get("columns") or {}
            if self._ingest_liq_tick_columns(cols) > 0:
                self._tick_unavailable = False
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
            win = self._realized_profile_window()
            if win is not None:
                await self._load_range(market, win[0], win[1], max_pages=MAX_DERIV_PAGES)
            if self._closed or gen != self._generation:
                return
            self.emit_replace()
            if self._is_historical_mode or self._unsupported:
                return

            try:
                sub = await market.subscribe(self.raw.instrument, self._venue_series(), 1)
            except ContractError as exc:
                if exc.code == "unsupported":
                    self._unsupported = True
                    self._status_text = exc.message or t("No liquidation data for this symbol")
                else:
                    self._tick_unavailable = not bool(self._liq_ticks)
                self.emit_replace()
                return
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
            if exc.code == "unsupported":
                self._unsupported = True
                self._status_text = exc.message or t("No liquidation data for this symbol")
            else:
                self._tick_unavailable = not bool(self._liq_ticks)
            self.emit_replace()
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
