"""Native Book Imbalance order-flow session over Market's ``order_book`` snapshots and live stream.

Computes normalized resting depth imbalance ``(bidVol - askVol) / (bidVol + askVol)`` across the
top ``N`` bid/ask levels for historical 1m/aggregated bars, live updates, and Replay.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from bisect import bisect_right
from collections.abc import Callable

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from .feeds import Feed, ProjectedFeed, is_feed_historical
from .orderflow_alerts import bar_time_ms, timeframe_ms
from .pine.symbols import color_param

LOG = logging.getLogger(__name__)
MAX_BOOK_PAGES = 10
MAX_BOOK_POINTS = 50_000
_MINUTE_MS = 60_000


def _safe_color(value: object, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        try:
            return color_param(value)
        except ValueError:
            return fallback
    return fallback


def parse_book_pairs(raw: object) -> list[tuple[float, float]]:
    """Parse bid or ask price/size pairs from JSON text, lists, or dicts."""
    if isinstance(raw, str):
        try:
            return parse_book_pairs(json.loads(raw))
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[tuple[float, float]] = []
    for pair in raw:
        price: float | None = None
        qty: float | None = None
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            try:
                price, qty = float(pair[0]), float(pair[1])
            except (TypeError, ValueError):
                continue
        elif isinstance(pair, dict):
            raw_p = pair.get("price") if pair.get("price") is not None else pair.get("p")
            raw_q = next(
                (pair.get(k) for k in ("qty", "size", "q", "volume") if pair.get(k) is not None),
                None,
            )
            if raw_p is None or raw_q is None:
                continue
            try:
                price, qty = float(raw_p), float(raw_q)
            except (TypeError, ValueError):
                continue
        if price is not None and qty is not None and math.isfinite(price) and math.isfinite(qty) and price > 0 and qty > 0:
            out.append((price, qty))
    return out


def parse_book_levels(payload: object) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Extract sorted ``(bids_desc, asks_asc)`` from an ``order_book`` ``levels`` payload or row dict."""
    obj: dict | None = None
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                obj = parsed
        except (ValueError, TypeError):
            return [], []
    elif isinstance(payload, dict):
        obj = payload
    if obj is None:
        return [], []
    if "levels" in obj and "bids" not in obj and "asks" not in obj:
        return parse_book_levels(obj["levels"])
    bids = sorted(parse_book_pairs(obj.get("bids")), key=lambda x: -x[0])
    asks = sorted(parse_book_pairs(obj.get("asks")), key=lambda x: x[0])
    return bids, asks


def compute_book_imbalance(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    depth_levels: int = 10,
) -> float | None:
    """Normalized top-N resting depth imbalance ``(bidVol - askVol) / (bidVol + askVol)`` in ``[-1, 1]``."""
    n = max(1, int(depth_levels))
    bid_vol = sum(q for _, q in bids[:n])
    ask_vol = sum(q for _, q in asks[:n])
    total = bid_vol + ask_vol
    if not math.isfinite(total) or total <= 0.0:
        return None
    return (bid_vol - ask_vol) / total


def extract_imbalance_points(columns: dict, depth_levels: int) -> list[tuple[int, float]]:
    """Extract ``(time_ms, imbalance)`` points from Market ``order_book`` columns."""
    times = columns.get("time") or []
    levels_col = columns.get("levels")
    bids_col = columns.get("bids")
    asks_col = columns.get("asks")
    out: list[tuple[int, float]] = []

    if isinstance(levels_col, list) and levels_col:
        count = min(len(times), len(levels_col))
        for i in range(count):
            try:
                ts = bar_time_ms(times[i])
            except (TypeError, ValueError):
                continue
            bids, asks = parse_book_levels(levels_col[i])
            imb = compute_book_imbalance(bids, asks, depth_levels)
            if imb is not None:
                out.append((ts, imb))
        return out

    if isinstance(bids_col, list) or isinstance(asks_col, list):
        count = min(len(times), max(len(bids_col or ()), len(asks_col or ())))
        for i in range(count):
            try:
                ts = bar_time_ms(times[i])
            except (TypeError, ValueError):
                continue
            bids = sorted(parse_book_pairs(bids_col[i]) if bids_col and i < len(bids_col) else [], key=lambda x: -x[0])
            asks = sorted(parse_book_pairs(asks_col[i]) if asks_col and i < len(asks_col) else [], key=lambda x: x[0])
            imb = compute_book_imbalance(bids, asks, depth_levels)
            if imb is not None:
                out.append((ts, imb))
    return out


def bucket_imbalance_to_bars(
    points: dict[int, float],
    bar_times: list[int],
    bar_closes: list[int],
    step_ms: int,
    *,
    cutoff_ms: int | None = None,
) -> list[float | None]:
    """Aggregate snapshot imbalances into chart bars via mean imbalance per ``[bar_open, bar_close)``."""
    if not bar_times:
        return []
    sums: dict[int, float] = {}
    counts: dict[int, int] = {}
    for snap_ms, imb in points.items():
        if cutoff_ms is not None and snap_ms > cutoff_ms:
            continue
        pos = bisect_right(bar_times, snap_ms) - 1
        if pos < 0:
            continue
        b_open = bar_times[pos]
        raw_close = bar_closes[pos] if pos < len(bar_closes) else None
        b_close = raw_close if (raw_close is not None and raw_close > b_open) else b_open + step_ms
        if snap_ms >= b_close:
            continue
        sums[b_open] = sums.get(b_open, 0.0) + imb
        counts[b_open] = counts.get(b_open, 0) + 1
    return [sums[ts] / counts[ts] if ts in counts else None for ts in bar_times]


def book_imbalance_meta(params: dict) -> list[dict]:
    up_color = _safe_color(params.get("up_color"), "#26A69AFF")
    return [
        {
            "id": "imbalance",
            "kind": "plot",
            "title": t("Book imbalance"),
            "style": "columns",
            "color": up_color,
            "dynamic": True,
            "precision": 3,
        },
        {
            "id": "zero",
            "kind": "hline",
            "title": t("Zero"),
            "price": 0.0,
            "color": "#787B86FF",
            "linestyle": "dotted",
        },
    ]


class OrderBookImbalanceSession:
    """Manages historical ``order_book`` reads and live ``market.session`` streaming for ``book_imbalance``."""

    def __init__(
        self,
        feed: Feed | ProjectedFeed,
        raw: Feed,
        params: dict,
        broadcast: Callable[[dict], None],
    ):
        self.feed = feed
        self.raw = raw
        self.params = dict(params)
        self._broadcast = broadcast
        self._depth = max(1, min(100, int(self.params.get("levels") or 10)))
        self._up_color = _safe_color(self.params.get("up_color"), "#26A69AFF")
        self._down_color = _safe_color(self.params.get("down_color"), "#EF5350FF")
        self._closed = False
        self._emitted_replace = False
        self._sub = None
        self._task: asyncio.Task | None = None
        self._backfill_task: asyncio.Task | None = None
        self._loaded_start_ms: int | None = None
        self._loaded_end_ms: int | None = None
        self.points: dict[int, float] = {}

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(self.run(), name=f"orderflow:book:{self.feed.key}")
        return self._task

    def _color_for(self, value: float | None) -> str:
        if value is None:
            return "na"
        return self._up_color if value >= 0.0 else self._down_color

    def _trim_points(self) -> None:
        if len(self.points) > MAX_BOOK_POINTS:
            overflow = len(self.points) - MAX_BOOK_POINTS
            for old_ts in sorted(self.points)[:overflow]:
                self.points.pop(old_ts, None)

    def _raw_bar_axes(self) -> tuple[list[int], list[int], int]:
        raw_times = self.raw.columns.get("time") or ()
        raw_closes = self.raw.columns.get("closeTime") or ()
        times: list[int] = [int(v) for v in raw_times]
        closes: list[int] = [int(v) for v in raw_closes]
        step = timeframe_ms(self.raw.series.get("timeframe")) or _MINUTE_MS
        return times, closes, step

    def _cutoff_ms(self) -> int | None:
        return getattr(self.raw, "at", None) if getattr(self.raw, "replay", False) else None

    def _compute_feed_values(self) -> tuple[list[int], list[float | None]]:
        cutoff = self._cutoff_ms()
        if not self.feed.projected:
            times, closes, step = self._raw_bar_axes()
            vals = bucket_imbalance_to_bars(self.points, times, closes, step, cutoff_ms=cutoff)
            return times, vals
        display_times = [int(v) for v in (self.feed.columns.get("time") or ())]
        if not display_times:
            return [], []
        raw_times, raw_closes, step = self._raw_bar_axes()
        raw_vals = bucket_imbalance_to_bars(self.points, raw_times, raw_closes, step, cutoff_ms=cutoff)
        raw_by_time = dict(zip(raw_times, raw_vals, strict=True))
        src_col = self.feed.columns.get("sourceTime")
        vals: list[float | None] = []
        for idx, disp_ts in enumerate(display_times):
            st = int(src_col[idx]) if (src_col is not None and idx < len(src_col) and src_col[idx] is not None) else disp_ts
            val = raw_by_time.get(st)
            if val is None and raw_times:
                pos = bisect_right(raw_times, st) - 1
                if pos >= 0:
                    val = raw_vals[pos]
            vals.append(val)
        return display_times, vals

    def emit_replace(self) -> None:
        times, vals = self._compute_feed_values()
        cols = [self._color_for(v) for v in vals]
        self._emitted_replace = True
        self._broadcast({
            "op": "replace",
            "meta": book_imbalance_meta(self.params),
            "behindChart": False,
            "noScale": False,
            "time": times,
            "values": {"imbalance": vals},
            "colors": {"imbalance": cols},
        })
        if not self.feed.projected and self.feed.forming is not None:
            self.on_forming()

    def on_replaced(self) -> None:
        if self._emitted_replace:
            self.emit_replace()
        self._maybe_schedule_backfill()

    def on_bar_appended(self, count: int) -> None:
        if not self._emitted_replace or count <= 0:
            return
        if self.feed.projected:
            self.emit_replace()
            return
        times, closes, step = self._raw_bar_axes()
        if not times:
            return
        start = max(0, len(times) - count)
        new_times = times[start:]
        new_closes = closes[start:] if len(closes) >= len(times) else []
        vals = bucket_imbalance_to_bars(self.points, new_times, new_closes, step, cutoff_ms=self._cutoff_ms())
        cols = [self._color_for(v) for v in vals]
        self._broadcast({
            "op": "append",
            "time": new_times,
            "values": {"imbalance": vals},
            "colors": {"imbalance": cols},
        })

    def _forming_imbalance(self, forming: dict) -> float | None:
        f_open = int(forming["time"])
        step = timeframe_ms(self.raw.series.get("timeframe")) or _MINUTE_MS
        raw_close = forming.get("closeTime")
        f_close = int(raw_close) if (raw_close is not None and int(raw_close) > f_open) else f_open + step
        vals = bucket_imbalance_to_bars(self.points, [f_open], [f_close], step, cutoff_ms=self._cutoff_ms())
        return vals[0] if vals else None

    def on_forming(self) -> None:
        if self.feed.projected or self.feed.forming is None or not self._emitted_replace:
            return
        imb = self._forming_imbalance(self.feed.forming)
        if imb is None:
            return
        self._emit_forming_value(int(self.feed.forming["time"]), imb)

    def _emit_forming_value(self, ts: int, imb: float) -> None:
        seq = getattr(self.feed, "forming_seq", None)
        self._broadcast({
            "op": "update",
            "time": [ts],
            "values": {"imbalance": [imb]},
            "colors": {"imbalance": [self._color_for(imb)]},
            **({"seq": seq} if seq is not None else {}),
        })

    def _emit_live_forming(self, fallback_imb: float) -> None:
        if self.feed.projected or self.feed.forming is None:
            return
        if not self._emitted_replace:
            self.emit_replace()
            return
        imb = self._forming_imbalance(self.feed.forming)
        self._emit_forming_value(int(self.feed.forming["time"]), fallback_imb if imb is None else imb)

    def _order_book_series(self) -> dict:
        return market_data_series(
            MarketInstrument.from_wire(self.raw.instrument),
            "order_book",
            timeframe="1m",
        ).to_dict()

    def _history_bounds(self) -> tuple[int, int] | None:
        all_cols = getattr(self.raw, "all", None) if getattr(self.raw, "replay", False) else None
        times = (all_cols.get("time") if isinstance(all_cols, dict) else None) or list(self.raw.columns.get("time") or ())
        closes = (all_cols.get("closeTime") if isinstance(all_cols, dict) else None) or list(self.raw.columns.get("closeTime") or ())
        if not times:
            return None
        step = timeframe_ms(self.raw.series.get("timeframe")) or _MINUTE_MS
        start_ms = int(times[0])
        end_ms = int(closes[-1] if closes and closes[-1] > times[-1] else times[-1] + step)
        return start_ms, end_ms

    def _maybe_schedule_backfill(self) -> None:
        if self._closed or self._loaded_start_ms is None:
            return
        bounds = self._history_bounds()
        if bounds is None:
            return
        start_ms, end_ms = bounds
        loaded_start = self._loaded_start_ms
        loaded_end = self._loaded_end_ms
        need_older = start_ms < loaded_start
        need_newer = loaded_end is not None and end_ms > loaded_end and (
            getattr(self.raw, "replay", False) or is_feed_historical(self.raw)
        )
        if not (need_older or need_newer):
            return
        hub = getattr(self.raw, "hub", None)
        market = getattr(hub, "market", None)
        client = getattr(market, "client", None)
        if client is None or not hasattr(client, "read_series"):
            return
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        req_start = start_ms if need_older else (loaded_end if loaded_end is not None else start_ms)
        req_end = loaded_start if (need_older and not need_newer) else end_ms
        self._backfill_task = asyncio.create_task(
            self._run_backfill(client, start_ms, end_ms, req_start, req_end),
            name=f"orderflow:book-backfill:{self.feed.key}",
        )

    async def _run_backfill(self, client, full_start: int, full_end: int, req_start: int, req_end: int) -> None:
        series = self._order_book_series()
        try:
            added = await self._load_history(client, series, start_ms=req_start, end_ms=req_end)
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            LOG.warning("Order book imbalance backfill for %s failed: %s", self.feed.key, exc)
            return
        if self._closed:
            return
        self._loaded_start_ms = min(self._loaded_start_ms, full_start) if self._loaded_start_ms is not None else full_start
        self._loaded_end_ms = max(self._loaded_end_ms, full_end) if self._loaded_end_ms is not None else full_end
        if added > 0 and self._emitted_replace:
            self.emit_replace()

    async def _load_history(
        self,
        client,
        series: dict,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> int:
        if start_ms is None or end_ms is None:
            bounds = self._history_bounds()
            if bounds is None:
                return 0
            start_ms, end_ms = bounds
        before_ms = end_ms + 1
        instrument_id = self.raw.instrument["instrumentId"]
        added = 0

        for _ in range(MAX_BOOK_PAGES):
            if self._closed or before_ms <= start_ms:
                break
            req = {
                "instrumentId": instrument_id,
                "series": series,
                "start": str(start_ms * 1_000_000),
                "before": str(before_ms * 1_000_000),
                "limit": 10_000,
                "fill": "none",
            }
            try:
                page = await client.read_series(req)
            except asyncio.CancelledError:
                raise
            except ContractError as exc:
                LOG.debug("Historical order_book read unavailable for %s: %s", instrument_id, exc.message)
                break
            raw_cols = page.get("columns") if isinstance(page, dict) else None
            raw_times = raw_cols.get("time") if isinstance(raw_cols, dict) else None
            if not raw_cols or not raw_times:
                break
            pts = extract_imbalance_points(raw_cols, self._depth)
            for ts, imb in pts:
                self.points[ts] = imb
            added += len(pts)
            parsed_times: list[int] = []
            for raw_t in raw_times:
                try:
                    parsed_times.append(bar_time_ms(raw_t))
                except (TypeError, ValueError):
                    continue
            if not parsed_times:
                break
            earliest = min(parsed_times)
            if earliest <= start_ms or earliest >= before_ms or not page.get("hasMoreBefore"):
                break
            before_ms = earliest
        self._trim_points()
        if self._loaded_start_ms is None or start_ms < self._loaded_start_ms:
            self._loaded_start_ms = start_ms
        if self._loaded_end_ms is None or end_ms > self._loaded_end_ms:
            self._loaded_end_ms = end_ms
        return added

    def handle_stream_item(self, item: dict) -> bool:
        kind = item.get("type")
        if kind == "replace":
            page = item.get("page") or {}
            cols = page.get("columns") or {}
            pts = extract_imbalance_points(cols, self._depth)
            for ts, imb in pts:
                self.points[ts] = imb
            self._trim_points()
            self.emit_replace()
            return True
        if kind == "append":
            cols = item.get("columns") or {}
            pts = extract_imbalance_points(cols, self._depth)
            if pts:
                for ts, imb in pts:
                    self.points[ts] = imb
                self._trim_points()
                self._emit_live_forming(pts[-1][1])
            return True
        if kind == "update":
            row = item.get("row")
            if isinstance(row, dict):
                bids, asks = parse_book_levels(row)
                imb = compute_book_imbalance(bids, asks, self._depth)
                if imb is not None:
                    raw_t = row.get("time")
                    if raw_t is not None:
                        try:
                            # Coalesce high-frequency live ticks to 1-minute buckets so live streams match
                            # Market's 1m snapshot cadence without evicting history or skewing multi-minute means.
                            bucket_ms = (bar_time_ms(raw_t) // _MINUTE_MS) * _MINUTE_MS
                            self.points[bucket_ms] = imb
                            self._trim_points()
                        except (TypeError, ValueError):
                            pass
                    self._emit_live_forming(imb)
            return True
        if kind == "status":
            state = item.get("state")
            problem = item.get("problem") or {}
            code = problem.get("code")
            if state in ("closed", "failed") or code in ("unsupported", "not_found", "invalid_input"):
                if not self.points:
                    self._broadcast({
                        "op": "error",
                        "code": code or "unsupported",
                        "message": problem.get("message") or t("Order book data is not available for this symbol"),
                    })
                return False
        return True

    async def run(self) -> None:
        hub = getattr(self.raw, "hub", None)
        market = getattr(hub, "market", None)
        client = getattr(market, "client", None)
        ctx = getattr(market, "ctx", None)
        series = self._order_book_series()

        if client is not None and hasattr(client, "read_series"):
            await self._load_history(client, series)
        if self._closed:
            return

        will_subscribe = (
            not getattr(self.raw, "replay", False)
            and not is_feed_historical(self.raw)
            and ctx is not None
        )
        # Defer an all-empty replace until live subscription confirms order_book support so unsupported
        # symbols report op="error" cleanly instead of resolving read_data with empty values.
        if self.points or not will_subscribe:
            self.emit_replace()
        if not will_subscribe or ctx is None:
            return

        terminated = False
        try:
            self._sub = await ctx.subscribe("market.session", {
                "instrument": self.raw.instrument,
                "series": series,
                "warmup": 1,
                "depth": max(20, self._depth),
            })
            async for item in self._sub:
                if self._closed:
                    break
                if not self.handle_stream_item(item):
                    terminated = True
                    return
            if not self._closed and not terminated and not self.points and not self._emitted_replace:
                self._broadcast({
                    "op": "error",
                    "code": "unavailable",
                    "message": t("Order book data is not available for this symbol"),
                })
        except asyncio.CancelledError:
            raise
        except ContractError as exc:
            if not self.points:
                self._broadcast({
                    "op": "error",
                    "code": exc.code,
                    "message": exc.message,
                })
        except (OSError, RuntimeError, ValueError) as exc:
            LOG.warning("Order book imbalance session for %s failed: %s", self.feed.key, exc)
            if not self.points:
                self._broadcast({
                    "op": "error",
                    "code": "unavailable",
                    "message": str(exc) or t("Order book data is not available for this symbol"),
                })
        finally:
            if self._sub is not None:
                try:
                    await self._sub.close()
                except (ContractError, OSError, RuntimeError) as exc:
                    LOG.debug("Closing order book session for %s: %s", self.feed.key, exc)
                self._sub = None

    def close(self) -> None:
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
