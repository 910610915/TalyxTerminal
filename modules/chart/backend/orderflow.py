"""Native built-in order-flow indicators: CVD, Delta, Liquidity heatmap, and Footprint imbalance alerts.

These run directly in Chart's backend over Market's trade-derived bar columns (``buyVolume``, ``sellVolume``,
``delta``) and ``market.footprint_session`` (delegated to ``orderflow_alerts.py``), emitting the exact same
message protocol as Pine worker instances so Chart panes, ``read_data``, and ``Alerts`` evaluate identical
values on the exact same bars.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from bisect import bisect_right
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from talyx_sdk import ContractError
from talyx_sdk.i18n import mark, t

from . import bars as wire_bars
from .derivatives import (
    DERIVATIVES_OUTPUTS,
    DERIVATIVES_SPECS,
    derivative_catalog_entry,
    derivative_definition,
    is_native_derivative,
)
from .feeds import Feed, ProjectedFeed
from .orderflow_alerts import (
    ALERT_CONDITION,
    MAX_FP_BARS,
    FootprintAlertSession,
    bar_time_ms,
    footprint_meta,
    fp_row_values,
    supports_footprint_timeframe,
    timeframe_ms,
)
from .orderflow_book import (
    OrderBookImbalanceSession,
    book_imbalance_meta,
)
from .pine.engine import Definition
from .pine.symbols import color_param

LOG = logging.getLogger(__name__)
_SELF_PATH = Path(__file__).resolve()
_DAY_MS = 86_400_000
MAX_INFERRED_DELTAS = 50_000
MAX_LTF_PAGES = 10

__all__ = [
    "ALERT_CONDITION",
    "MAX_FP_BARS",
    "MAX_INFERRED_DELTAS",
    "NATIVE_OUTPUTS",
    "NATIVE_SPECS",
    "FootprintAlertSession",
    "NativeInstance",
    "NativeOrderFlowManager",
    "is_native_builtin",
    "lower_timeframe_candidates",
    "native_catalog_entry",
    "native_definition",
    "native_refs",
    "supports_footprint_timeframe",
    "timeframe_ms",
]


def lower_timeframe_candidates(timeframe: str | None) -> tuple[str, ...]:
    """Smaller OHLCV timeframes used by Auto CVD/Delta when historical trade buy/sell volume is missing."""
    ms = timeframe_ms(timeframe)
    if ms is None or ms <= 60_000:
        return ()
    if ms > _DAY_MS:
        return ("1h", "1d")
    if ms >= 3_600_000:
        return ("5m", "1m")
    return ("1m",)


def _bar_polarity_delta(
    open_val: float | None,
    close_val: float | None,
    volume: float | None,
    prev_close: float | None,
) -> float | None:
    if volume is None or open_val is None or close_val is None:
        return None
    vol = float(volume)
    if close_val > open_val or (close_val == open_val and prev_close is not None and close_val > prev_close):
        return vol
    if close_val < open_val or (close_val == open_val and prev_close is not None and close_val < prev_close):
        return -vol
    return 0.0


def _digest() -> str:
    h = hashlib.sha256(_SELF_PATH.read_bytes())
    for sibling in ("orderflow_alerts.py", "orderflow_book.py"):
        sib_path = _SELF_PATH.with_name(sibling)
        if sib_path.is_file():
            h.update(sib_path.read_bytes())
    return h.hexdigest()


def _day_key(ms: int, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name) if tz_name else UTC
    except ZoneInfoNotFoundError:
        tz = UTC
    return datetime.fromtimestamp(ms / 1000, tz).strftime("%Y-%m-%d")


def _session_key(
    ms: int,
    tz_name: str,
    calendar_id: str | None = None,
    asset_class: str | None = None,
) -> str:
    """Session date key for CVD daily reset.

    FX 24/5 (``FX_24_5`` / forex / spot metals) rolls its trading day at 17:00 America/New_York
    rather than UTC 00:00, so shifting NY wall-clock time forward by 7 hours aligns the reset boundary
    with 17:00 NY (automatically tracking US DST).
    """
    if calendar_id == "FX_24_5" or (not calendar_id and asset_class in ("fx", "precious_metal")):
        try:
            ny = ZoneInfo("America/New_York")
        except ZoneInfoNotFoundError:
            ny = UTC
        return (datetime.fromtimestamp(ms / 1000, ny) + timedelta(hours=7)).strftime("%Y-%m-%d")
    return _day_key(ms, tz_name)


def _safe_color(value: object, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        try:
            return color_param(value)
        except ValueError:
            return fallback
    return fallback


def _is_strictly_increasing(values: list[int]) -> bool:
    return len(values) > 0 and all(values[i] > values[i - 1] for i in range(1, len(values)))


NATIVE_SPECS: dict[str, dict] = {
    "cvd": {
        "source": "builtin",
        "id": "cvd",
        "title": "CVD",
        "shortTitle": "CVD",
        "description": mark("Cumulative Volume Delta from trade buy/sell volume, seamlessly falling back to lower-timeframe candles in Auto mode."),
        "category": mark("Order flow"),
        "overlay": False,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "mode", "title": mark("Mode"), "type": "enum", "default": "auto", "options": ["auto", "ticks"]},
            {"id": "reset", "title": mark("Reset"), "type": "enum", "default": "session", "options": ["session", "none"]},
            {"id": "color", "title": mark("Line color"), "type": "color", "default": "#2962FFFF"},
        ],
        "error": None,
        "line": None,
    },
    "delta": {
        "source": "builtin",
        "id": "delta",
        "title": mark("Delta"),
        "shortTitle": "Delta",
        "description": mark("Per-bar volume delta (buy volume minus sell volume), seamlessly falling back to lower-timeframe candles in Auto mode."),
        "category": mark("Order flow"),
        "overlay": False,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "mode", "title": mark("Mode"), "type": "enum", "default": "auto", "options": ["auto", "ticks"]},
            {"id": "up_color", "title": mark("Positive color"), "type": "color", "default": "#26A69AFF"},
            {"id": "down_color", "title": mark("Negative color"), "type": "color", "default": "#EF5350FF"},
        ],
        "error": None,
        "line": None,
    },
    "liquidity_heatmap": {
        "source": "builtin",
        "id": "liquidity_heatmap",
        "title": mark("Liquidity heatmap"),
        "shortTitle": "Heatmap",
        "description": mark("Order-book liquidity heatmap from recorded or historical 1-minute depth snapshots."),
        "category": mark("Order flow"),
        "overlay": True,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "price_step", "title": mark("Price step"), "type": "float", "default": 0.0, "min": 0.0, "tooltip": mark("0 = auto")},
            {"id": "intensity", "title": mark("Intensity"), "type": "float", "default": 1.0, "min": 0.1, "max": 5.0, "step": 0.1},
        ],
        "error": None,
        "line": None,
    },
    "book_imbalance": {
        "source": "builtin",
        "id": "book_imbalance",
        "title": mark("Book imbalance"),
        "shortTitle": "Book Imb",
        "description": mark("Normalized resting order-book depth imbalance (bid - ask) / (bid + ask) across the top N levels."),
        "category": mark("Order flow"),
        "overlay": False,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "levels", "title": mark("Depth levels"), "type": "int", "default": 10, "min": 1, "max": 100},
            {"id": "up_color", "title": mark("Positive color"), "type": "color", "default": "#26A69AFF"},
            {"id": "down_color", "title": mark("Negative color"), "type": "color", "default": "#EF5350FF"},
        ],
        "error": None,
        "line": None,
    },
    "footprint": {
        "source": "builtin",
        "id": "footprint",
        "title": mark("Volume footprint"),
        "shortTitle": "Footprint",
        "description": mark("Footprint continuous imbalance and point-of-control alert signals."),
        "category": mark("Order flow"),
        "overlay": True,
        "visibleRange": False,
        "alertConditions": ["stacked_buy", "stacked_sell"],
        "inputs": [
            {"id": "priceStep", "title": mark("Price step"), "type": "float", "default": 0.0, "min": 0.0},
            {"id": "imbalanceRatio", "title": mark("Imbalance ratio"), "type": "float", "default": 3.0, "min": 1.0, "step": 0.5},
            {"id": "minImbalanceRun", "title": mark("Stacked levels"), "type": "int", "default": 3, "min": 1, "max": 20},
        ],
        "error": None,
        "line": None,
    },
    **DERIVATIVES_SPECS,
}

# Single source of truth for numeric plot outputs exposed by every native built-in (shared by actions & alert_health).
NATIVE_OUTPUTS: dict[str, tuple[str, ...]] = {
    "cvd": ("cvd",),
    "delta": ("delta",),
    "liquidity_heatmap": (),
    "book_imbalance": ("imbalance",),
    "footprint": ("buy_imbalance_runs", "sell_imbalance_runs", "poc", "delta"),
    **DERIVATIVES_OUTPUTS,
}


def is_native_builtin(ref: dict) -> bool:
    return ref.get("source") == "builtin" and ref.get("id") in NATIVE_SPECS


def native_refs() -> list[dict]:
    return [{"source": "builtin", "id": key} for key in NATIVE_SPECS]


def native_definition(ref: dict) -> Definition:
    if is_native_derivative(ref):
        return derivative_definition(ref)
    return Definition(digest=f"native:{ref['id']}:{_digest()[:16]}", path=_SELF_PATH)


def native_catalog_entry(ref: dict) -> dict:
    if is_native_derivative(ref):
        return derivative_catalog_entry(ref)
    spec = NATIVE_SPECS[ref["id"]]
    title = spec["title"] if spec["id"] == "cvd" else t(spec["title"])
    inputs = [
        {
            **inp,
            "title": t(inp["title"]),
            **({"tooltip": t(inp["tooltip"])} if "tooltip" in inp else {}),
        }
        for inp in spec.get("inputs", [])
    ]
    return {
        **spec,
        "title": title,
        "description": t(spec["description"]),
        "category": t(spec["category"]),
        "inputs": inputs,
        "digest": native_definition(ref).digest,
    }


def _bar_delta(columns: dict, index: int) -> float | None:
    deltas = columns.get("delta")
    if deltas is not None and index < len(deltas) and deltas[index] is not None:
        return float(deltas[index])
    buys = columns.get("buyVolume")
    sells = columns.get("sellVolume")
    if buys is not None and sells is not None and index < len(buys) and index < len(sells):
        b, s = buys[index], sells[index]
        if b is not None and s is not None:
            return float(b) - float(s)
    return None


def _row_delta(bar: dict | None) -> float | None:
    if bar is None:
        return None
    if bar.get("delta") is not None:
        return float(bar["delta"])
    b, s = bar.get("buyVolume"), bar.get("sellVolume")
    if b is not None and s is not None:
        return float(b) - float(s)
    return None


class NativeInstance:
    """One shared native order-flow computation attached to a ``Feed``."""

    def __init__(self, manager: NativeOrderFlowManager, key: tuple, feed: Feed | ProjectedFeed,
                 indicator_id: str, params: dict):
        self.manager = manager
        self.share_key = key
        self.feed = feed
        self.raw: Feed = feed.raw
        self.indicator_id = indicator_id
        self.params = dict(params)
        self._mode = "ticks" if str(self.params.get("mode") or "auto") == "ticks" else "auto"
        self.listeners: list[Callable[[dict], None]] = []
        self.output: dict | None = None
        self.error: dict | None = None
        self._running_total = 0.0
        self._last_day: str | None = None
        self._closed = False
        self._lower_tf_task: asyncio.Task | None = None
        self._lower_tf_key: tuple | None = None
        self._inferred_deltas: dict[int, float] = {}
        self._fp_session: FootprintAlertSession | None = (
            FootprintAlertSession(feed, self.raw, self.params, self._broadcast)
            if indicator_id == "footprint" else None
        )
        self._book_session: OrderBookImbalanceSession | None = (
            OrderBookImbalanceSession(feed, self.raw, self.params, self._broadcast)
            if indicator_id == "book_imbalance" else None
        )
        self.feed.listeners.append(self)

    @property
    def _fp_by_time(self) -> dict[int, dict]:
        return self._fp_session.bars_by_time if self._fp_session is not None else {}

    @_fp_by_time.setter
    def _fp_by_time(self, value: dict[int, dict]) -> None:
        if self._fp_session is not None:
            self._fp_session.bars_by_time = value

    @staticmethod
    def _fp_row_values(bar: dict | None) -> dict[str, float | None]:
        return fp_row_values(bar)

    def start(self) -> None:
        if self._fp_session is not None:
            self._fp_session.start()
        elif self._book_session is not None:
            self._book_session.start()
        elif self.feed.ready.is_set():
            self._emit_replace()

    def restart(self) -> None:
        """Clear error state and recompute or reopen the native indicator stream."""
        self.error = None
        if self._lower_tf_task is not None and not self._lower_tf_task.done():
            self._lower_tf_task.cancel()
        self._lower_tf_key = None
        if self._fp_session is not None:
            self._fp_session.close()
            self._fp_session = FootprintAlertSession(self.feed, self.raw, self.params, self._broadcast)
            self._fp_session.start()
        elif self._book_session is not None:
            self._book_session.close()
            self._book_session = OrderBookImbalanceSession(self.feed, self.raw, self.params, self._broadcast)
            self._book_session.start()
        elif self.feed.ready.is_set():
            self._emit_replace()

    def replace(self) -> dict:
        out = self.output
        assert out is not None
        return {
            "op": "replace",
            "meta": out["meta"],
            "behindChart": out["behindChart"],
            "noScale": out["noScale"],
            "time": list(out["time"]),
            "values": {k: list(v) for k, v in out["values"].items()},
            "colors": {k: list(v) for k, v in out["colors"].items()},
        }

    def _broadcast(self, message: dict) -> None:
        if message["op"] == "error":
            self.output, self.error = None, message
        elif message["op"] == "replace":
            self.output = {
                "meta": message["meta"],
                "behindChart": message["behindChart"],
                "noScale": message["noScale"],
                "time": list(message["time"]),
                "values": {k: list(v) for k, v in message["values"].items()},
                "colors": {k: list(v) for k, v in message["colors"].items()},
                "forming": None,
            }
            self.error = None
        elif self.output is not None:
            if message["op"] == "update":
                self.output["forming"] = message
            elif message["op"] == "append":
                self.output["forming"] = None
                self.output["time"].extend(message["time"])
                for k, v in message["values"].items():
                    self.output["values"].setdefault(k, []).extend(v)
                for k, v in message["colors"].items():
                    self.output["colors"].setdefault(k, []).extend(v)
                drop = len(self.output["time"]) - MAX_INFERRED_DELTAS
                if drop > 0:
                    del self.output["time"][:drop]
                    for col in self.output["values"].values():
                        del col[:drop]
                    for col in self.output["colors"].values():
                        del col[:drop]
        for listener in list(self.listeners):
            listener(message)

    def _meta(self) -> list[dict]:
        if self.indicator_id == "cvd":
            line_color = _safe_color(self.params.get("color"), "#2962FFFF")
            return [{"id": "cvd", "kind": "plot", "title": "CVD", "style": "line",
                     "color": line_color, "linewidth": 2, "format": "volume"}]
        if self.indicator_id == "delta":
            up_color = _safe_color(self.params.get("up_color"), "#26A69AFF")
            return [{"id": "delta", "kind": "plot", "title": t("Delta"), "style": "columns",
                     "color": up_color, "dynamic": True, "format": "volume"}]
        if self.indicator_id == "footprint":
            return footprint_meta()
        if self.indicator_id == "book_imbalance":
            return book_imbalance_meta(self.params)
        return []

    def _alignment_times(self, columns: dict) -> list[int] | None:
        """Real bar timestamps used to align lower-TF sub-bars.

        For ``ProjectedFeed`` (Heikin Ashi / Renko / Range / Kagi / PnF / LineBreak), ``time`` can be
        synthetic brick timestamps; only projections whose ``sourceTime`` is strictly increasing 1-to-1
        with raw bars (such as Heikin Ashi) support exact lower-TF bucketing. Non-1-to-1 brick charts
        return ``None`` so lower-TF refinement is explicitly skipped instead of misaligned.
        """
        if not self.feed.projected:
            times = columns.get("time") or []
            return list(times) if times else None
        source_times = columns.get("sourceTime")
        if not source_times or len(source_times) != len(columns.get("time") or ()):
            return None
        parsed = [int(ts) for ts in source_times if ts is not None]
        if len(parsed) != len(source_times) or not _is_strictly_increasing(parsed):
            return None
        return parsed

    def _trim_inferred_deltas(self) -> None:
        if len(self._inferred_deltas) > MAX_INFERRED_DELTAS:
            overflow = len(self._inferred_deltas) - MAX_INFERRED_DELTAS
            for old_ts in sorted(self._inferred_deltas)[:overflow]:
                self._inferred_deltas.pop(old_ts, None)

    def _resolved_bar_delta(self, columns: dict, index: int) -> float | None:
        real = _bar_delta(columns, index)
        if real is not None:
            return real
        if self._mode == "ticks":
            return None
        if self.feed.projected:
            source_times = columns.get("sourceTime")
            ts = source_times[index] if source_times and index < len(source_times) else None
        else:
            ts = columns["time"][index]
        if ts is not None and ts in self._inferred_deltas:
            return self._inferred_deltas[ts]
        closes = columns.get("close") or ()
        opens = columns.get("open") or ()
        vols = columns.get("volume") or ()
        prev_close = closes[index - 1] if index > 0 and index - 1 < len(closes) else None
        return _bar_polarity_delta(
            opens[index] if index < len(opens) else None,
            closes[index] if index < len(closes) else None,
            vols[index] if index < len(vols) else None,
            prev_close,
        )

    def _resolved_row_delta(self, bar: dict | None, prev_close: float | None) -> float | None:
        real = _row_delta(bar)
        if real is not None:
            return real
        if self._mode == "ticks" or bar is None:
            return None
        return _bar_polarity_delta(bar.get("open"), bar.get("close"), bar.get("volume"), prev_close)

    def _maybe_schedule_lower_tf(self) -> None:
        if self._closed or self._mode != "auto" or self.indicator_id not in ("cvd", "delta"):
            return
        align_times = self._alignment_times(self.feed.columns)
        if not align_times:
            return
        tf = self.raw.series.get("timeframe")
        candidates = lower_timeframe_candidates(tf)
        if not candidates:
            return
        missing_indices = [
            i for i in range(len(align_times))
            if _bar_delta(self.feed.columns, i) is None and align_times[i] not in self._inferred_deltas
        ]
        if not missing_indices:
            return
        hub = getattr(self.raw, "hub", None)
        market = getattr(hub, "market", None)
        client = getattr(market, "client", None)
        if client is None or not (hasattr(client, "read_series") or hasattr(client, "read_data")):
            return
        key = (align_times[missing_indices[0]], align_times[missing_indices[-1]], len(missing_indices), tf)
        if key == self._lower_tf_key:
            return
        self._lower_tf_key = key
        if self._lower_tf_task is not None and not self._lower_tf_task.done():
            self._lower_tf_task.cancel()
        close_times = list(self.feed.columns.get("closeTime") or ())
        self._lower_tf_task = asyncio.create_task(
            self._fill_lower_tf_deltas(client, market, candidates, align_times, close_times, missing_indices),
            name=f"orderflow:ltf:{self.feed.key}",
        )

    async def _fetch_ltf_via_series(
        self,
        client,
        market,
        instrument: dict,
        lower_tf: str,
        bounded_start_ms: int,
        last_end_ms: int,
        parent_times: list[int],
        parent_closes: list[int],
        parent_step: int,
    ) -> dict[int, float] | None:
        """Read lower-timeframe bars via ``market.read_series`` (columnar, no 18KB AI byte cap)."""
        base_series = self.raw.series
        sub_series = market.default_series(
            instrument,
            lower_tf,
            adjustment=base_series.get("adjustment"),
            session_scope=base_series.get("sessionScope"),
            price_basis=base_series.get("priceBasis"),
            import_id=base_series.get("importId"),
        )
        chunks: list[dict] = []
        before_ms = last_end_ms
        for _page_num in range(MAX_LTF_PAGES):
            if self._closed or before_ms <= bounded_start_ms:
                break
            req = {
                "instrumentId": instrument["instrumentId"],
                "series": sub_series,
                "start": str(bounded_start_ms * 1_000_000),
                "before": str(before_ms * 1_000_000),
                "limit": 10_000,
                "fill": "none",
            }
            try:
                page = await client.read_series(req)
            except asyncio.CancelledError:
                raise
            except ContractError as exc:
                LOG.debug("Lower-timeframe %s read_series unavailable for %s: %s", lower_tf, instrument["instrumentId"], exc.message)
                return None
            raw_cols = page.get("columns") if isinstance(page, dict) else None
            if not raw_cols or not raw_cols.get("time"):
                break
            cols = await asyncio.to_thread(wire_bars.columns, raw_cols)
            if not cols["time"]:
                break
            chunks.append(cols)
            earliest = cols["time"][0]
            if earliest <= bounded_start_ms or earliest >= before_ms or not page.get("hasMoreBefore"):
                break
            before_ms = earliest
        if not chunks:
            return {}
        buckets: dict[int, float] = {}
        prev_c: float | None = None
        # Process oldest-to-newest so prev_c polarity fallback is strictly chronological.
        for cols in reversed(chunks):
            times = cols["time"]
            opens = cols["open"]
            closes = cols["close"]
            vols = cols["volume"]
            buys = cols.get("buyVolume")
            sells = cols.get("sellVolume")
            for idx, sub_ms in enumerate(times):
                if sub_ms < bounded_start_ms or sub_ms >= last_end_ms:
                    continue
                pos = bisect_right(parent_times, sub_ms) - 1
                if pos < 0:
                    continue
                p_open = parent_times[pos]
                raw_close = parent_closes[pos] if pos < len(parent_closes) else None
                p_close = raw_close if (raw_close is not None and raw_close > p_open) else p_open + parent_step
                if sub_ms >= p_close:
                    continue
                b_val = buys[idx] if buys is not None and idx < len(buys) else None
                s_val = sells[idx] if sells is not None and idx < len(sells) else None
                if b_val is not None and s_val is not None:
                    sub_delta: float | None = float(b_val) - float(s_val)
                else:
                    sub_delta = _bar_polarity_delta(opens[idx], closes[idx], vols[idx], prev_c)
                    if closes[idx] is not None:
                        prev_c = closes[idx]
                if sub_delta is not None:
                    buckets[p_open] = buckets.get(p_open, 0.0) + sub_delta
        return buckets

    async def _fill_lower_tf_deltas(
        self,
        client,
        market,
        candidates: tuple[str, ...],
        parent_times: list[int],
        parent_closes: list[int],
        missing_indices: list[int],
    ) -> None:
        instrument_id = self.raw.instrument["instrumentId"]
        parent_step = timeframe_ms(self.raw.series.get("timeframe")) or 60_000
        first_miss_ms = parent_times[missing_indices[0]]
        last_idx = missing_indices[-1]
        last_close = parent_closes[last_idx] if last_idx < len(parent_closes) else None
        last_end_ms = last_close if (last_close is not None and last_close > parent_times[last_idx]) else parent_times[last_idx] + parent_step
        if getattr(self.raw, "replay", False):
            replay_at = getattr(self.raw, "at", None)
            if replay_at is not None:
                last_end_ms = min(last_end_ms, replay_at + 1)
        use_series = hasattr(client, "read_series") and market is not None and hasattr(market, "default_series")
        for lower_tf in candidates:
            if self._closed:
                return
            sub_step = timeframe_ms(lower_tf) or 60_000
            # Bound lookback to the rightmost bars within 100k sub-bars across paginated pages.
            bounded_start_ms = max(first_miss_ms, last_end_ms - sub_step * (MAX_LTF_PAGES * 10_000 - 500))
            if use_series:
                buckets = await self._fetch_ltf_via_series(
                    client, market, self.raw.instrument, lower_tf,
                    bounded_start_ms, last_end_ms, parent_times, parent_closes, parent_step,
                )
                if buckets is None:
                    continue
                if buckets and not self._closed:
                    self._inferred_deltas.update(buckets)
                    self._trim_inferred_deltas()
                    self._emit_replace(schedule_lower=False)
                    return
                continue
            if not hasattr(client, "read_data"):
                return
            start_iso = datetime.fromtimestamp(bounded_start_ms / 1000, UTC).isoformat().replace("+00:00", "Z")
            end_iso = datetime.fromtimestamp(last_end_ms / 1000, UTC).isoformat().replace("+00:00", "Z")
            buckets = {}
            prev_c: float | None = None
            cursor: str | None = None
            seen_cursors: set[str] = set()
            failed = False
            for _page_num in range(MAX_LTF_PAGES):
                if self._closed:
                    return
                req: dict = {
                    "symbols": [instrument_id],
                    "data": "bars",
                    "timeframe": lower_tf,
                    "start": start_iso,
                    "end": end_iso,
                    "limit": 10_000,
                    "format": "rows",
                }
                if cursor:
                    req["cursor"] = cursor
                try:
                    page = await client.read_data(req)
                except asyncio.CancelledError:
                    raise
                except ContractError as exc:
                    LOG.debug("Lower-timeframe %s read_data unavailable for %s: %s", lower_tf, instrument_id, exc.message)
                    failed = True
                    break
                rows = page.get("rows") if isinstance(page, dict) else None
                cols = page.get("columns") if isinstance(page, dict) else None
                if not rows or not cols:
                    break
                col_idx = {col["name"]: i for i, col in enumerate(cols) if isinstance(col, dict) and "name" in col}
                t_i = col_idx.get("time")
                o_i = col_idx.get("open")
                c_i = col_idx.get("close")
                v_i = col_idx.get("volume")
                b_i = col_idx.get("buyVolume")
                s_i = col_idx.get("sellVolume")
                if t_i is None or o_i is None or c_i is None or v_i is None:
                    break
                for row in rows:
                    try:
                        sub_ms = bar_time_ms(row[t_i])
                    except (TypeError, ValueError):
                        continue
                    if sub_ms >= last_end_ms:
                        continue
                    pos = bisect_right(parent_times, sub_ms) - 1
                    if pos < 0:
                        continue
                    p_open = parent_times[pos]
                    raw_close = parent_closes[pos] if pos < len(parent_closes) else None
                    p_close = raw_close if (raw_close is not None and raw_close > p_open) else p_open + parent_step
                    if sub_ms >= p_close:
                        continue
                    sub_delta: float | None = None
                    if b_i is not None and s_i is not None and row[b_i] is not None and row[s_i] is not None:
                        sub_delta = float(row[b_i]) - float(row[s_i])
                    else:
                        o_val = float(row[o_i]) if row[o_i] is not None else None
                        c_val = float(row[c_i]) if row[c_i] is not None else None
                        v_val = float(row[v_i]) if row[v_i] is not None else None
                        sub_delta = _bar_polarity_delta(o_val, c_val, v_val, prev_c)
                        if c_val is not None:
                            prev_c = c_val
                    if sub_delta is not None:
                        buckets[p_open] = buckets.get(p_open, 0.0) + sub_delta
                next_cursor = page.get("nextCursor") if isinstance(page, dict) else None
                if not next_cursor or next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            if failed:
                continue
            if buckets and not self._closed:
                self._inferred_deltas.update(buckets)
                self._trim_inferred_deltas()
                self._emit_replace(schedule_lower=False)
                return

    def _emit_replace(self, *, schedule_lower: bool = True) -> None:
        times = list(self.feed.columns["time"])
        if self.indicator_id == "liquidity_heatmap":
            self._broadcast({
                "op": "replace", "meta": [], "behindChart": True, "noScale": False,
                "time": times, "values": {}, "colors": {},
            })
            return
        if self.indicator_id == "delta":
            up_color = _safe_color(self.params.get("up_color"), "#26A69AFF")
            down_color = _safe_color(self.params.get("down_color"), "#EF5350FF")
            vals: list[float | None] = []
            cols: list[str] = []
            for i in range(len(times)):
                d = self._resolved_bar_delta(self.feed.columns, i)
                vals.append(d)
                cols.append("na" if d is None else (up_color if d >= 0 else down_color))
            self._broadcast({
                "op": "replace", "meta": self._meta(), "behindChart": False, "noScale": False,
                "time": times, "values": {"delta": vals}, "colors": {"delta": cols},
            })
            if not self.feed.projected and self.feed.forming is not None:
                self.on_forming(self.feed)
            if schedule_lower:
                self._maybe_schedule_lower_tf()
            return
        if self.indicator_id == "cvd":
            reset = str(self.params.get("reset", "session"))
            tz = str(self.feed.syminfo.get("timezone") or "UTC")
            cal_id = self.raw.instrument.get("calendarId")
            asset_class = self.raw.instrument.get("assetClass")
            total = 0.0
            last_day: str | None = None
            vals = []
            for i, ts in enumerate(times):
                day = _session_key(ts, tz, cal_id, asset_class) if reset == "session" else None
                if reset == "session" and last_day is not None and day != last_day:
                    total = 0.0
                if day is not None:
                    last_day = day
                d = self._resolved_bar_delta(self.feed.columns, i)
                if d is None:
                    vals.append(None)
                else:
                    total += d
                    vals.append(total)
            self._running_total = total
            self._last_day = last_day
            self._broadcast({
                "op": "replace", "meta": self._meta(), "behindChart": False, "noScale": False,
                "time": times, "values": {"cvd": vals}, "colors": {},
            })
            if not self.feed.projected and self.feed.forming is not None:
                self.on_forming(self.feed)
            if schedule_lower:
                self._maybe_schedule_lower_tf()

    # ── Feed listener callbacks (cvd / delta / liquidity_heatmap) ──

    def on_replaced(self, feed) -> None:
        if self._fp_session is not None:
            if self._fp_session.bars_by_time or getattr(self.raw, "replay", False):
                self._fp_session.emit_replace()
            return
        if self._book_session is not None:
            self._book_session.on_replaced()
            return
        self._emit_replace()

    def on_appended(self, feed, count: int) -> None:
        if self.indicator_id in ("footprint", "liquidity_heatmap", "book_imbalance"):
            if self.indicator_id == "liquidity_heatmap":
                times = feed.columns["time"][-count:]
                self._broadcast({"op": "append", "time": list(times), "values": {}, "colors": {}})
            elif self.indicator_id == "book_imbalance" and self._book_session is not None:
                self._book_session.on_bar_appended(count)
            elif self._fp_session is not None and getattr(self.raw, "replay", False):
                self._fp_session.replay_append(list(feed.columns["time"][-count:]))
            return
        start = len(feed.columns["time"]) - count
        times = list(feed.columns["time"][start:])
        missing_real_delta = False
        if self.indicator_id == "delta":
            up_color = _safe_color(self.params.get("up_color"), "#26A69AFF")
            down_color = _safe_color(self.params.get("down_color"), "#EF5350FF")
            vals, cols = [], []
            for i in range(start, start + count):
                if _bar_delta(feed.columns, i) is None:
                    missing_real_delta = True
                d = self._resolved_bar_delta(feed.columns, i)
                vals.append(d)
                cols.append("na" if d is None else (up_color if d >= 0 else down_color))
            self._broadcast({"op": "append", "time": times, "values": {"delta": vals}, "colors": {"delta": cols}})
            if missing_real_delta and self._mode == "auto":
                self._maybe_schedule_lower_tf()
            return
        if self.indicator_id == "cvd":
            reset = str(self.params.get("reset", "session"))
            tz = str(feed.syminfo.get("timezone") or "UTC")
            cal_id = self.raw.instrument.get("calendarId")
            asset_class = self.raw.instrument.get("assetClass")
            vals = []
            for i in range(start, start + count):
                if _bar_delta(feed.columns, i) is None:
                    missing_real_delta = True
                ts = feed.columns["time"][i]
                day = _session_key(ts, tz, cal_id, asset_class) if reset == "session" else None
                if reset == "session" and self._last_day is not None and day != self._last_day:
                    self._running_total = 0.0
                if day is not None:
                    self._last_day = day
                d = self._resolved_bar_delta(feed.columns, i)
                if d is None:
                    vals.append(None)
                else:
                    self._running_total += d
                    vals.append(self._running_total)
            self._broadcast({"op": "append", "time": times, "values": {"cvd": vals}, "colors": {}})
            if missing_real_delta and self._mode == "auto":
                self._maybe_schedule_lower_tf()

    def on_forming(self, feed) -> None:
        if self.indicator_id == "book_imbalance":
            if self._book_session is not None:
                self._book_session.on_forming()
            return
        if self.indicator_id in ("footprint", "liquidity_heatmap") or feed.projected or feed.forming is None:
            return
        bar = feed.forming
        ts = bar["time"]
        seq = getattr(feed, "forming_seq", None)
        closes = feed.columns.get("close") or ()
        prev_close = closes[-1] if closes else None
        d = self._resolved_row_delta(bar, prev_close)
        if self.indicator_id == "delta":
            up_color = _safe_color(self.params.get("up_color"), "#26A69AFF")
            down_color = _safe_color(self.params.get("down_color"), "#EF5350FF")
            col = "na" if d is None else (up_color if d >= 0 else down_color)
            self._broadcast({
                "op": "update", "time": [ts], "values": {"delta": [d]}, "colors": {"delta": [col]},
                **({"seq": seq} if seq is not None else {}),
            })
            return
        if self.indicator_id == "cvd":
            reset = str(self.params.get("reset", "session"))
            tz = str(feed.syminfo.get("timezone") or "UTC")
            cal_id = self.raw.instrument.get("calendarId")
            asset_class = self.raw.instrument.get("assetClass")
            base = self._running_total
            if reset == "session" and self._last_day is not None and _session_key(ts, tz, cal_id, asset_class) != self._last_day:
                base = 0.0
            val = None if d is None else base + d
            self._broadcast({
                "op": "update", "time": [ts], "values": {"cvd": [val]}, "colors": {},
                **({"seq": seq} if seq is not None else {}),
            })

    def on_spliced(self, feed, start: int) -> None:
        if self.indicator_id in ("cvd", "delta", "liquidity_heatmap"):
            self._emit_replace()
        elif self.indicator_id == "book_imbalance" and self._book_session is not None:
            self._book_session.on_replaced()

    def on_format(self, feed) -> None:
        pass

    def on_status(self, feed) -> None:
        pass

    def close(self) -> None:
        self._closed = True
        if self in self.feed.listeners:
            self.feed.listeners.remove(self)
        if self._fp_session is not None:
            self._fp_session.close()
        if self._book_session is not None:
            self._book_session.close()
        if self._lower_tf_task is not None and not self._lower_tf_task.done():
            self._lower_tf_task.cancel()


class NativeOrderFlowManager:
    """Shared registry of active native order-flow instances per feed + indicator + params."""

    def __init__(self):
        self.instances: dict[tuple, NativeInstance] = {}

    async def attach(self, feed: Feed | ProjectedFeed, ref: dict, params: dict,
                     listener: Callable[[dict], None]) -> NativeInstance:
        key = (feed.key, ref["id"], json.dumps(params, sort_keys=True))
        instance = self.instances.get(key)
        if instance is None:
            instance = self.instances[key] = NativeInstance(self, key, feed, ref["id"], params)
            instance.listeners.append(listener)
            instance.start()
            return instance
        if instance.output is not None:
            listener(instance.replace())
            forming = instance.output.get("forming")
            if forming is not None:
                listener(dict(forming))
        elif instance.error is not None:
            listener(instance.error)
        instance.listeners.append(listener)
        return instance

    def detach(self, instance: NativeInstance, listener: Callable[[dict], None]) -> None:
        if listener in instance.listeners:
            instance.listeners.remove(listener)
        if instance.listeners:
            return
        if self.instances.get(instance.share_key) is instance:
            del self.instances[instance.share_key]
        instance.close()
