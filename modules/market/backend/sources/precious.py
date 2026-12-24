"""Public spot FX & precious metals: Dukascopy .bi5 history + Swissquote live BBO.

No broker account or MT5 installation is required. History comes from Dukascopy's public
LZMA-compressed binary candle feeds (24-byte big-endian ``>5If`` records: offset, open, close,
low, high, volume), combining Bid and Ask into ``(Bid + Ask) / 2`` mid prices and filtering out
weekend zero-volume filler rows outside the ``FX_24_5`` (New York 17:00 rollover) session.
Live quotes and forming bars stream from Swissquote's public BBO feed.
"""

from __future__ import annotations

import asyncio
import contextlib
import lzma
import math
import struct
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..network import BROWSER_HEADERS
from ..routing import in_worker
from . import tick_agg
from ._fanout import CLOSED as _CLOSED
from ._fanout import BoundedFanoutHub, BoundedSubscriberQueue
from .base import History, SettleRule, Source, Target, archive, coverage, empty_history, row
from .quotes import make_quote

DUKASCOPY_URL = "https://datafeed.dukascopy.com/datafeed"
SWISSQUOTE_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument"
DUKASCOPY_MAX_CONCURRENCY = 2
DUKASCOPY_HEADERS = {
    "User-Agent": BROWSER_HEADERS["User-Agent"],
    "Accept": "*/*",
    "Connection": "keep-alive",
}
_HOUR_NS = 3600 * NS
_MS_NS = 1_000_000

# Built-in public spot precious metals in the FX market (identityVersion 2).
PRECIOUS_LISTINGS: tuple[dict[str, Any], ...] = (
    {
        "type": "listing",
        "market": "FX",
        "code": "XAUUSD",
        "legacyCode": "XAUUSD=X",
        "base": "XAU",
        "quote": "USD",
        "pointScale": 1000.0,
        "priceIncrement": "0.01",
        "minQuantity": "0.01",
        "quantityIncrement": "0.01",
        "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.15",
        "defaultLeverage": "20",
        "defaultMaintenanceMarginRate": "0.01",
        "name": "Gold Spot (XAU/USD)",
        "aliasKeys": (mark("Gold Spot"), mark("Gold")),
        "assetClass": "precious_metal",
        "currency": "USD",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing",
        "market": "FX",
        "code": "XAGUSD",
        "legacyCode": "XAGUSD=X",
        "base": "XAG",
        "quote": "USD",
        "pointScale": 1000.0,
        "priceIncrement": "0.001",
        "minQuantity": "0.1",
        "quantityIncrement": "0.1",
        "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.015",
        "defaultLeverage": "20",
        "defaultMaintenanceMarginRate": "0.01",
        "name": "Silver Spot (XAG/USD)",
        "aliasKeys": (mark("Silver Spot"), mark("Silver")),
        "assetClass": "precious_metal",
        "currency": "USD",
        "calendarId": calendars.FX_24_5,
    },
)

# Major spot FX pairs served by Dukascopy .bi5 history (since 2003–2005) and Swissquote live BBO.
FX_LISTINGS: tuple[dict[str, Any], ...] = (
    {
        "type": "listing", "market": "FX", "code": "EURUSD", "legacyCode": "EURUSD=X",
        "base": "EUR", "quote": "USD", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00005", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "EUR/USD", "aliasKeys": (), "assetClass": "fx", "currency": "USD",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "USDJPY", "legacyCode": "USDJPY=X",
        "base": "USD", "quote": "JPY", "pointScale": 1000.0, "priceIncrement": "0.001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.005", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "USD/JPY", "aliasKeys": (), "assetClass": "fx", "currency": "JPY",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "GBPUSD", "legacyCode": "GBPUSD=X",
        "base": "GBP", "quote": "USD", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00006", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "GBP/USD", "aliasKeys": (), "assetClass": "fx", "currency": "USD",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "AUDUSD", "legacyCode": "AUDUSD=X",
        "base": "AUD", "quote": "USD", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00005", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "AUD/USD", "aliasKeys": (), "assetClass": "fx", "currency": "USD",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "USDCAD", "legacyCode": "USDCAD=X",
        "base": "USD", "quote": "CAD", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00007", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "USD/CAD", "aliasKeys": (), "assetClass": "fx", "currency": "CAD",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "USDCHF", "legacyCode": "USDCHF=X",
        "base": "USD", "quote": "CHF", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00007", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "USD/CHF", "aliasKeys": (), "assetClass": "fx", "currency": "CHF",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "NZDUSD", "legacyCode": "NZDUSD=X",
        "base": "NZD", "quote": "USD", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00007", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "NZD/USD", "aliasKeys": (), "assetClass": "fx", "currency": "USD",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "EURGBP", "legacyCode": "EURGBP=X",
        "base": "EUR", "quote": "GBP", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.00006", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "EUR/GBP", "aliasKeys": (), "assetClass": "fx", "currency": "GBP",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "EURJPY", "legacyCode": "EURJPY=X",
        "base": "EUR", "quote": "JPY", "pointScale": 1000.0, "priceIncrement": "0.001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.008", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "EUR/JPY", "aliasKeys": (), "assetClass": "fx", "currency": "JPY",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "GBPJPY", "legacyCode": "GBPJPY=X",
        "base": "GBP", "quote": "JPY", "pointScale": 1000.0, "priceIncrement": "0.001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.012", "defaultLeverage": "30", "defaultMaintenanceMarginRate": "0.01",
        "name": "GBP/JPY", "aliasKeys": (), "assetClass": "fx", "currency": "JPY",
        "calendarId": calendars.FX_24_5,
    },
    {
        "type": "listing", "market": "FX", "code": "USDCNH", "legacyCode": "USDCNH=X",
        "base": "USD", "quote": "CNH", "pointScale": 100000.0, "priceIncrement": "0.00001",
        "minQuantity": "1", "quantityIncrement": "1", "quantityUnit": "base",
        "defaultHalfSpreadAbs": "0.0005", "defaultLeverage": "20", "defaultMaintenanceMarginRate": "0.01",
        "name": "USD/CNH", "aliasKeys": (), "assetClass": "fx", "currency": "CNH",
        "calendarId": calendars.FX_24_5,
    },
)

DUKASCOPY_LISTINGS: tuple[dict[str, Any], ...] = (*PRECIOUS_LISTINGS, *FX_LISTINGS)

_BY_CODE = {item["code"]: item for item in DUKASCOPY_LISTINGS}
_LEGACY_TO_CANONICAL = {item["legacyCode"]: item["code"] for item in DUKASCOPY_LISTINGS}
_RECORD = struct.Struct(">5If")
_TICK_RECORD = struct.Struct(">3I2f")
_TICK_DTYPE = np.dtype([
    ("ms", ">u4"),
    ("ask", ">u4"),
    ("bid", ">u4"),
    ("ask_vol", ">f4"),
    ("bid_vol", ">f4"),
])
_MINUTE_NS = 60 * NS


def canonical_precious_code(code: str) -> str | None:
    upper = code.strip().upper().replace("/", "")
    if upper in _BY_CODE:
        return upper
    return _LEGACY_TO_CANONICAL.get(upper)


canonical_dukascopy_code = canonical_precious_code


def precious_price_increment(code: str) -> str | None:
    canonical = canonical_precious_code(code)
    if canonical is None:
        return None
    return _BY_CODE[canonical].get("priceIncrement")


def precious_fx_terms(code: str) -> dict[str, Any] | None:
    """Return statutory sizing and default execution terms for the 13 built-in Dukascopy FX/metal pairs."""
    canonical = canonical_precious_code(code)
    if canonical is None:
        return None
    entry = _BY_CODE[canonical]
    return {
        "minQuantity": entry["minQuantity"],
        "quantityIncrement": entry["quantityIncrement"],
        "quantityUnit": entry["quantityUnit"],
        "contractMultiplier": "1",
        "priceIncrement": entry["priceIncrement"],
        "fx": {
            "defaultHalfSpreadAbs": entry["defaultHalfSpreadAbs"],
            "defaultLeverage": entry["defaultLeverage"],
            "defaultMaintenanceMarginRate": entry["defaultMaintenanceMarginRate"],
            "assumption": "Public Dukascopy spot FX/precious-metal research assumption; override in strategy settings",
            "evidence": DUKASCOPY_URL,
        },
    }


def precious_point_scale(code: str) -> float:
    canonical = canonical_precious_code(code)
    if canonical is None:
        return 1000.0
    return float(_BY_CODE[canonical]["pointScale"])


def precious_price_decimals(code: str) -> int:
    canonical = canonical_precious_code(code)
    if canonical is None:
        return 4
    if canonical == "XAUUSD":
        return 2
    scale = float(_BY_CODE[canonical]["pointScale"])
    return max(2, int(round(math.log10(scale)))) if scale >= 10.0 else 4


def is_weekend_fx(ts_ns: int) -> bool:
    """True when ``ts_ns`` falls inside the FX weekend closure [Friday 17:00 NY, Sunday 17:00 NY)."""
    from zoneinfo import ZoneInfo

    dt = datetime.fromtimestamp(ts_ns / NS, tz=UTC).astimezone(ZoneInfo("America/New_York"))
    wd = dt.weekday()  # Mon=0 .. Sun=6
    if wd == 5:  # Saturday
        return True
    if wd == 4 and dt.hour >= 17:  # Friday >= 17:00 NY
        return True
    if wd == 6 and dt.hour < 17:  # Sunday < 17:00 NY
        return True
    return False


def decode_bi5_ticks(
    body: bytes,
    hour_base_ns: int,
    *,
    point_scale: float = 1000.0,
) -> dict[str, np.ndarray]:
    """Decode one Dukascopy hourly ``{HH}h_ticks.bi5`` file (20-byte big-endian ``>3I2f`` records).

    Returns ``{time, bid, ask, flags, volume}`` with nanosecond UTC timestamps and scaled float64 prices.
    """
    empty_out = {
        "time": np.empty(0, dtype=np.int64),
        "bid": np.empty(0, dtype=np.float64),
        "ask": np.empty(0, dtype=np.float64),
        "flags": np.empty(0, dtype=np.int32),
        "volume": np.empty(0, dtype=np.float64),
    }
    if not body:
        return empty_out
    try:
        raw = lzma.decompress(body)
    except lzma.LZMAError as exc:
        raise MarketError("source_unavailable", t("Dukascopy file is unreadable: {exc}", exc=exc),
                          source_id="dukascopy") from exc
    rec_size = _TICK_RECORD.size
    count = len(raw) // rec_size
    if count <= 0:
        return empty_out
    arr = np.frombuffer(raw, dtype=_TICK_DTYPE, count=count)
    times = hour_base_ns + arr["ms"].astype(np.int64) * _MS_NS
    asks = arr["ask"].astype(np.float64) / point_scale
    bids = arr["bid"].astype(np.float64) / point_scale
    vols = arr["ask_vol"].astype(np.float64) + arr["bid_vol"].astype(np.float64)
    valid = (bids > 0.0) & (asks > 0.0) & np.isfinite(bids) & np.isfinite(asks)
    if not valid.any():
        return empty_out
    times = times[valid]
    bids = bids[valid]
    asks = asks[valid]
    vols = np.where(np.isfinite(vols[valid]) & (vols[valid] >= 0.0), vols[valid], 0.0)
    if len(times) > 1 and bool(np.any(times[1:] < times[:-1])):
        order = np.argsort(times, kind="mergesort")
        times, bids, asks, vols = times[order], bids[order], asks[order], vols[order]
    return {
        "time": times,
        "bid": bids,
        "ask": asks,
        "flags": np.zeros(len(times), dtype=np.int32),
        "volume": vols,
    }


def _mid_decimals_for_scale(point_scale: float) -> int:
    return max(0, int(round(math.log10(point_scale)))) + 1 if point_scale >= 1.0 else 6


def decode_bi5_candles(body: bytes, base_ns: int, *, point_scale: float = 1000.0) -> dict[int, tuple[float, float, float, float, float]]:
    """Decode one Dukascopy ``.bi5`` candle file into ``{time_ns: (open, high, low, close, volume)}``."""
    if not body:
        return {}
    try:
        raw = lzma.decompress(body)
    except lzma.LZMAError as exc:
        raise MarketError("source_unavailable", t("Dukascopy file is unreadable: {exc}", exc=exc),
                          source_id="dukascopy") from exc
    size = _RECORD.size
    count = len(raw) // size
    out: dict[int, tuple[float, float, float, float, float]] = {}
    for i in range(count):
        offset_sec, o_raw, c_raw, l_raw, h_raw, vol = _RECORD.unpack_from(raw, i * size)
        ts = base_ns + int(offset_sec) * NS
        o = o_raw / point_scale
        c = c_raw / point_scale
        lo = l_raw / point_scale
        hi = h_raw / point_scale
        out[ts] = (o, hi, lo, c, float(vol))
    return out


def combine_bid_ask_candles(
    bid: dict[int, tuple[float, float, float, float, float]],
    ask: dict[int, tuple[float, float, float, float, float]],
    step_ns: int,
    *,
    filter_weekend_zero: bool = True,
    point_scale: float = 1000.0,
) -> bars.Columns:
    """Merge Bid and Ask Dukascopy candles into ``(Bid + Ask) / 2`` mid OHLCV bars, filtering weekend vol==0 fillers."""
    keys = sorted(set(bid) | set(ask))
    if not keys:
        return bars.empty()
    # One extra decimal beyond point_scale preserves half-pip midpoints (.0005) while eliminating IEEE-754 float tails.
    mid_decimals = max(0, int(round(math.log10(point_scale)))) + 1 if point_scale >= 1.0 else 6
    times: list[int] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    volumes: list[float] = []
    for ts in keys:
        b = bid.get(ts)
        a = ask.get(ts)
        if b is not None and a is not None:
            o = round((b[0] + a[0]) / 2.0, mid_decimals)
            h = round((b[1] + a[1]) / 2.0, mid_decimals)
            lo = round((b[2] + a[2]) / 2.0, mid_decimals)
            c = round((b[3] + a[3]) / 2.0, mid_decimals)
            v = b[4] + a[4]
        elif b is not None:
            o = round(b[0], mid_decimals)
            h = round(b[1], mid_decimals)
            lo = round(b[2], mid_decimals)
            c = round(b[3], mid_decimals)
            v = b[4]
        else:
            o = round(a[0], mid_decimals)
            h = round(a[1], mid_decimals)
            lo = round(a[2], mid_decimals)
            c = round(a[3], mid_decimals)
            v = a[4]
        if filter_weekend_zero and v <= 0.0 and is_weekend_fx(ts):
            continue
        if h < max(o, c):
            h = max(o, c)
        if lo > min(o, c):
            lo = min(o, c)
        times.append(ts)
        opens.append(o)
        highs.append(h)
        lows.append(lo)
        closes.append(c)
        volumes.append(v)
    if not times:
        return bars.empty()
    t_arr = np.asarray(times, dtype=np.int64)
    return bars.sort_unique({
        "time": t_arr,
        "close_time": t_arr + step_ns,
        "open": np.asarray(opens, dtype=np.float64),
        "high": np.asarray(highs, dtype=np.float64),
        "low": np.asarray(lows, dtype=np.float64),
        "close": np.asarray(closes, dtype=np.float64),
        "volume": np.asarray(volumes, dtype=np.float64),
    })


def _align_dukascopy_daily_fx(cols: bars.Columns) -> bars.Columns:
    """Align UTC-midnight Dukascopy ``day_1.bi5`` rows onto ``FX_24_5`` weekdays, dropping Sunday ghost bars."""
    if not bars.length(cols):
        return bars.empty()
    keep = np.ones(bars.length(cols), dtype=bool)
    for i, raw_ts in enumerate(cols["time"].tolist()):
        dt = datetime.fromtimestamp(int(raw_ts) // NS, UTC)
        # Dukascopy day_1.bi5 emits a Sunday 00:00 UTC ghost bar holding only the 2-3h Monday session open.
        if dt.weekday() == 6 and dt.hour < 20:
            keep[i] = False
    filtered = bars.take(cols, keep)
    if not bars.length(filtered):
        return bars.empty()
    days = calendars.trading_day(calendars.FX_24_5, filtered["time"] + 12 * 3600 * NS)
    opens, closes = calendars.daily_times(calendars.FX_24_5, days)
    return bars.sort_unique({**filtered, "time": opens, "close_time": closes})


def _fx_year_open_ns(year: int) -> int:
    """Exact ``FX_24_5`` open of Jan 1 (Dec 31 17:00 NY = Dec 31 22:00 UTC), preserving Jan 1 daily bars."""
    opens, _closes = calendars.daily_times(calendars.FX_24_5, np.asarray([np.datetime64(f"{year:04d}-01-01", "D")]))
    return int(opens[0])


def parse_swissquote_bbo(payload: Any) -> dict[str, Any] | None:
    """Extract best standard/prime Bid & Ask and timestamp from Swissquote public BBO JSON."""
    if not isinstance(payload, list):
        return None
    best: dict[str, Any] | None = None
    best_priority = 99
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        ts_ms = entry.get("ts")
        profiles = entry.get("spreadProfilePrices")
        if not isinstance(profiles, list):
            continue
        for item in profiles:
            if not isinstance(item, dict):
                continue
            bid = item.get("bid")
            ask = item.get("ask")
            if bid is None or ask is None:
                continue
            try:
                bid_f, ask_f = float(bid), float(ask)
            except (TypeError, ValueError):
                continue
            if bid_f <= 0 or ask_f <= 0:
                continue
            profile = str(item.get("spreadProfile") or "").lower()
            priority = 0 if profile == "prime" else 1 if profile == "standard" else 2
            if priority < best_priority:
                best_priority = priority
                ts_ns = int(ts_ms) * 1_000_000 if ts_ms else now_ns()
                best = {"bid": bid_f, "ask": ask_f, "mid": round((bid_f + ask_f) / 2.0, 6), "ts": ts_ns}
    return best


class SwissquotePoller:
    """Single shared Swissquote BBO poller using bounded fanout across live quotes, 1s, and 1m subscriptions."""

    def __init__(self, source: DukascopySource, *, maxsize: int = 64):
        self.source = source
        self._hub = BoundedFanoutHub(maxsize=maxsize, policy="drop_oldest", sentinel=_CLOSED)
        self._subscribed_queues: set[BoundedSubscriberQueue] = set()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False

    def subscribe(self, code: str) -> BoundedSubscriberQueue:
        self._closed = False
        queue = self._hub.subscribe(code)
        listeners = self._hub.subscribers(code)
        task = self._tasks.get(code)
        if task is None or task.done():
            self._tasks[code] = asyncio.ensure_future(self._poll_code(code))
        elif len(listeners) > 1:
            if any(q in self._subscribed_queues for q in listeners if q is not queue):
                self._subscribed_queues.add(queue)
                queue.put_nowait({"type": "subscribed", "mode": "live"})
        return queue

    def unsubscribe(self, code: str, queue: BoundedSubscriberQueue) -> None:
        self._subscribed_queues.discard(queue)
        if self._hub.unsubscribe(code, queue):
            task = self._tasks.pop(code, None)
            if task is not None and not task.done():
                task.cancel()

    def _broadcast(self, code: str, event: dict[str, Any]) -> None:
        self._hub.broadcast(code, event)

    async def _poll_code(self, code: str) -> None:
        degraded = False
        loop = asyncio.get_running_loop()
        while self._hub.has_key(code) and not self._closed:
            t0 = loop.time()
            try:
                bbo = await self.source._swissquote_bbo(code)
            except MarketError as exc:
                degraded = True
                for q in self._hub.subscribers(code):
                    self._subscribed_queues.discard(q)
                self._broadcast(code, {"type": "gap", "problem": exc.problem()})
                await asyncio.sleep(max(self.source.poll_seconds, 2.0))
                continue
            if degraded:
                degraded = False
            for queue in self._hub.subscribers(code):
                if queue not in self._subscribed_queues:
                    self._subscribed_queues.add(queue)
                    queue.put_nowait({"type": "subscribed", "mode": "live"})
            self._broadcast(code, {"type": "bbo", "bbo": bbo})
            elapsed = loop.time() - t0
            await asyncio.sleep(max(0.05, self.source.poll_seconds - elapsed))

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        self._hub.close_all()
        self._subscribed_queues.clear()


class DukascopySource(Source):
    """Public spot FX & precious metals: Dukascopy .bi5 history + Swissquote live BBO."""

    id = "dukascopy"
    estimated_rows_per_sec = 8_000.0
    descriptor = {
        "name": "Dukascopy & Swissquote",
        "sourceIds": ["dukascopy"],
        "kinds": ["bars", "quotes"],
        "assetClasses": ["precious_metal", "fx"],
        "credentials": "none",
        "paid": False,
        "supports": ["catalog", "history", "live"],
    }

    def archive_settle_rules(self, source_id: str, timeframe: str | None) -> SettleRule:
        if timeframe in ("1s", "1m"):
            return SettleRule(always_provisional=True, settle_delay_after_utc_day_ns=2 * 3600 * NS)
        return SettleRule()

    # Overridable base URLs and pacing for local replay tests.
    dukascopy_url = DUKASCOPY_URL
    swissquote_url = SWISSQUOTE_URL
    poll_seconds = 0.5
    tick_pace_seconds = 0.05

    def __init__(self, market):
        super().__init__(market)
        self._http_sem = asyncio.Semaphore(DUKASCOPY_MAX_CONCURRENCY)
        self._swissquote_poller = SwissquotePoller(self)

    async def describe(self, source_id: str) -> dict:
        precious_scope = {"markets": ["FX"], "assetClasses": ["precious_metal"]}
        fx_scope = {"markets": ["FX"], "assetClasses": ["fx"]}
        precious_periods = [
            ("1m", "P2D", 1440, {"archives": [archive("day", "2005-01-01", "PT2H")]}),
            ("1d", "2005-01-01", 365),
        ]
        fx_periods = [
            ("1m", "P2D", 1440, {"archives": [archive("day", "2003-05-05", "PT2H")]}),
            ("1d", "2003-05-05", 365),
        ]
        precious_1s = [
            ("1s", "P2D", 86400, {
                "archives": [archive("day", "2005-01-01", "PT2H")],
                "synthesizedFrom": "quotes",
                "downloadBytesPerDay": 2_400_000,
                "diskBytesPerDay": 2_000_000,
                "requestsPerDay": 24,
            }),
        ]
        fx_1s = [
            ("1s", "P2D", 86400, {
                "archives": [archive("day", "2003-05-05", "PT2H")],
                "synthesizedFrom": "quotes",
                "downloadBytesPerDay": 2_400_000,
                "diskBytesPerDay": 2_000_000,
                "requestsPerDay": 24,
            }),
        ]
        precious_quotes = [
            ("1m", "P2D", 100000, {
                "archives": [archive("day", "2005-01-01", "PT2H")],
                "downloadBytesPerDay": 2_400_000,
                "diskBytesPerDay": 6_000_000,
                "requestsPerDay": 24,
            }),
        ]
        fx_quotes = [
            ("1m", "P2D", 100000, {
                "archives": [archive("day", "2003-05-05", "PT2H")],
                "downloadBytesPerDay": 2_400_000,
                "diskBytesPerDay": 6_000_000,
                "requestsPerDay": 24,
            }),
        ]
        return coverage([
            row(precious_scope, "bars", precious_periods, live="realtime", live_periods=["1m"],
                price_bases=["last"], publish_delay="PT2H"),
            row(fx_scope, "bars", fx_periods, live="realtime", live_periods=["1m"],
                price_bases=["last"], publish_delay="PT2H"),
            row(precious_scope, "bars", precious_1s, live="realtime", live_periods=["1s"],
                price_bases=["last"], publish_delay="PT2H"),
            row(fx_scope, "bars", fx_1s, live="realtime", live_periods=["1s"],
                price_bases=["last"], publish_delay="PT2H"),
            row(precious_scope, "quotes", precious_quotes, live="realtime", publish_delay="PT2H"),
            row(fx_scope, "quotes", fx_quotes, live="realtime", publish_delay="PT2H"),
        ], concurrency=DUKASCOPY_MAX_CONCURRENCY, rpm=90)

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None
                      ) -> tuple[list[dict], str | None]:
        excluded = (
            "legacyCode", "base", "quote", "pointScale", "priceIncrement", "aliasKeys",
            "minQuantity", "quantityIncrement", "quantityUnit",
            "defaultHalfSpreadAbs", "defaultLeverage", "defaultMaintenanceMarginRate",
        )
        candidates = [{k: v for k, v in item.items() if k not in excluded}
                      for item in DUKASCOPY_LISTINGS]
        return candidates, None

    async def _fetch_bi5_http(self, url: str) -> bytes | None:
        # Hard constraint from live testing: browser User-Agent is mandatory (default Python UA gets HTTP 429)
        # and concurrency must stay <= 2 with HTTP keep-alive to avoid IP tarpitting.
        async with self._http_sem:
            status, body, _headers = await self.egress.request(
                self.id,
                url,
                headers=DUKASCOPY_HEADERS,
                accept_status=(404,),
                timeout=30,
            )
        if status == 404 or not body:
            return None
        return body

    async def _fetch_bi5(self, url: str) -> bytes | None:
        return await self._fetch_bi5_http(url)

    async def _fetch_bi5_with_retry(self, url: str, *, use_http: bool = False, pace: bool = False) -> bytes | None:
        """Fetch one Dukascopy ``.bi5`` with 3-attempt transient-error backoff (never retries proxy config errors)."""
        from . import _archive_io

        fetcher = self._fetch_bi5_http if use_http else self._fetch_bi5
        last_exc: MarketError | None = None
        for attempt in range(3):
            try:
                body = await fetcher(url)
                if pace and self.tick_pace_seconds > 0:
                    await asyncio.sleep(self.tick_pace_seconds)
                return body
            except MarketError as exc:
                if exc.code == "not_found":
                    return None
                last_exc = exc
                retryable = exc.code == "rate_limited" or _archive_io.is_retryable_transport_error(exc)
                if not retryable or attempt == 2:
                    raise
                delay = 0.5 * (2 ** attempt)
                if exc.retry_at:
                    delay = max(delay, min(10.0, (exc.retry_at - now_ns()) / 1e9))
                await asyncio.sleep(min(delay, 5.0))
        if last_exc is not None:
            raise last_exc
        return None

    async def _fetch_tick_hour(self, code: str, day: date, hour: int) -> bytes | None:
        url = f"{self.dukascopy_url}/{code}/{day.year:04d}/{day.month - 1:02d}/{day.day:02d}/{hour:02d}h_ticks.bi5"
        return await self._fetch_bi5_with_retry(url, pace=True)

    async def _day_ticks(
        self,
        code: str,
        scale: float,
        day: date,
        start: int,
        end: int,
        *,
        synthesize_1s: bool,
    ) -> tuple[bars.Columns, bool, int | None]:
        """Fetch hourly ``{HH}h_ticks.bi5`` for ``day`` overlapping ``[start, end)`` with concurrency <= 2.

        Returns ``(columns, saw_any_file, resume_from_ns)``. When a later hour fails after earlier hours
        succeeded, ``resume_from_ns`` points to the first failed hour so callers can commit completed hours
        and resume without redownloading them.
        """
        day_start_ns = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * NS
        now = now_ns()
        hours: list[tuple[int, int]] = []
        for h in range(24):
            h_start = day_start_ns + h * _HOUR_NS
            h_end = h_start + _HOUR_NS
            if h_end <= start or h_start >= end:
                continue
            if h_start >= now:
                continue
            if is_weekend_fx(h_start) and is_weekend_fx(h_end - NS):
                continue
            hours.append((h, h_start))

        if not hours:
            empty_cols = bars.empty() if synthesize_1s else bars.empty_for_kind("quotes")
            return empty_cols, False, None

        # Fetch in bounded pairs (concurrency <= 2) so partial progress stays strictly chronological for resume.
        agg = (
            tick_agg.QuoteBarAggregator(
                NS,
                price_mode="mid",
                price_decimals=_mid_decimals_for_scale(scale),
                spread_decimals=_mid_decimals_for_scale(scale),
                start=start,
                end=end,
            )
            if synthesize_1s
            else None
        )
        quote_parts: list[dict[str, np.ndarray]] = []
        saw_any = False

        for idx in range(0, len(hours), DUKASCOPY_MAX_CONCURRENCY):
            batch = hours[idx:idx + DUKASCOPY_MAX_CONCURRENCY]
            results = await asyncio.gather(
                *(self._fetch_tick_hour(code, day, h) for h, _h_start in batch),
                return_exceptions=True,
            )
            for (_h, h_start), res in zip(batch, results, strict=True):
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if isinstance(res, BaseException):
                    if saw_any:
                        # Return completed prefix and point caller to resume at this failed hour.
                        cols = agg.finish() if agg is not None else self._concat_quotes(quote_parts, start, end)
                        return cols, True, h_start
                    if isinstance(res, MarketError):
                        raise res
                    raise MarketError(
                        "source_unavailable",
                        t("Dukascopy tick download failed: {exc}", exc=res),
                        source_id=self.id,
                    ) from res
                if res is None:
                    continue
                saw_any = True
                decoded = await in_worker(decode_bi5_ticks, res, h_start, point_scale=scale)
                if not len(decoded["time"]):
                    continue
                if agg is not None:
                    agg.add_arrays(decoded["time"], decoded["bid"], decoded["ask"], decoded["volume"])
                else:
                    quote_parts.append({
                        "time": decoded["time"],
                        "bid": decoded["bid"],
                        "ask": decoded["ask"],
                        "flags": decoded["flags"],
                    })

        if agg is not None:
            return agg.finish(), saw_any, None
        return self._concat_quotes(quote_parts, start, end), saw_any, None

    @staticmethod
    def _concat_quotes(parts: list[dict[str, np.ndarray]], start: int, end: int) -> bars.Columns:
        if not parts:
            return bars.empty_for_kind("quotes")
        if len(parts) == 1:
            cols = parts[0]
        else:
            cols = {
                "time": np.concatenate([p["time"] for p in parts]),
                "bid": np.concatenate([p["bid"] for p in parts]),
                "ask": np.concatenate([p["ask"] for p in parts]),
                "flags": np.concatenate([p["flags"] for p in parts]),
            }
        t_arr = cols["time"]
        mask = (t_arr >= start) & (t_arr < end)
        if not mask.any():
            return bars.empty_for_kind("quotes")
        cols = {k: v[mask] for k, v in cols.items()}
        if len(cols["time"]) > 1 and bool(np.any(cols["time"][1:] < cols["time"][:-1])):
            order = np.argsort(cols["time"], kind="mergesort")
            cols = {k: v[order] for k, v in cols.items()}
        return cols

    async def _local_1s_from_quotes(
        self, target: Target, scale: float, win_start: int, win_end: int
    ) -> bars.Columns | None:
        local_q = await in_worker(
            tick_agg.local_day_quotes,
            self.market,
            target.instrument,
            win_start,
            win_end,
            environment=target.environment,
        )
        if local_q is None:
            return None
        dec = _mid_decimals_for_scale(scale)
        return await in_worker(
            tick_agg.aggregate_quotes_columns,
            local_q,
            NS,
            price_mode="mid",
            price_decimals=dec,
            spread_decimals=dec,
            start=win_start,
            end=win_end,
        )

    async def _archive_tick_day_history(
        self, target: Target, code: str, scale: float, start: int, end: int,
        archive_item: tuple[str, int], *, synthesize_1s: bool,
    ) -> History:
        _unit, day_start = archive_item
        day = datetime.fromtimestamp(day_start // NS, UTC).date()
        win_start, win_end = max(start, day_start), min(end, day_start + DAY_NS)
        empty_cols = bars.empty() if synthesize_1s else bars.empty_for_kind("quotes")
        if synthesize_1s:
            cols = await self._local_1s_from_quotes(target, scale, win_start, win_end)
            if cols is not None:
                return History(cols) if bars.length(cols) else History(bars.empty(), empty_reason="source_has_none")
        cols, saw_any, resume_ns = await self._day_ticks(
            code, scale, day, win_start, win_end, synthesize_1s=synthesize_1s
        )
        if resume_ns is not None:
            return History(cols, next=resume_ns)
        if not saw_any:
            if is_weekend_fx(win_start) and is_weekend_fx(max(win_start, win_end - NS)):
                return History(empty_cols, empty_reason="source_has_none")
            return History(empty_cols, missing=True)
        if not bars.length(cols):
            return History(empty_cols, empty_reason="source_has_none")
        return History(cols)

    async def _recent_tick_day_history(
        self, target: Target, code: str, scale: float, start: int, end: int, *, synthesize_1s: bool,
    ) -> History:
        start_day = datetime.fromtimestamp(max(start, 0) // NS, UTC).date()
        end_day = datetime.fromtimestamp(max(end - 1, 0) // NS, UTC).date()
        day = end_day
        day_start_ns = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * NS
        fetched_start_out = day_start_ns if day > start_day else None
        win_start = fetched_start_out if fetched_start_out is not None else start
        now = now_ns()
        today_utc = datetime.fromtimestamp(now // NS, UTC).date()
        empty_cols = bars.empty() if synthesize_1s else bars.empty_for_kind("quotes")

        if synthesize_1s:
            cols = await self._local_1s_from_quotes(target, scale, win_start, end)
            if cols is not None:
                return History(cols, fetched_start=fetched_start_out)

        if day >= today_utc:
            cal_id = target.instrument.get("calendarId") or calendars.FX_24_5
            if calendars.bar_count(cal_id, "1m", win_start, end, "continuous") == 0:
                return History(
                    empty_cols,
                    fetched_start=fetched_start_out,
                    empty_reason=None if fetched_start_out is not None else "source_has_none",
                )
            published_end = min(end, max(win_start, now - 2 * _HOUR_NS))
            cols, resume_today = empty_cols, None
            if published_end > win_start:
                cols, _saw_any, resume_today = await self._day_ticks(
                    code, scale, day, win_start, published_end, synthesize_1s=synthesize_1s
                )
            # Dukascopy publishes hourly .bi5 files with ~2h delay: retry on the next hourly publish window,
            # never locking the entire rest of today out until tomorrow UTC 02:00.
            next_hour_due = ((max(published_end, win_start) // _HOUR_NS) + 1) * _HOUR_NS + 2 * _HOUR_NS
            retry_at = (
                now + 300 * NS
                if resume_today is not None
                else min(max(now + 900 * NS, next_hour_due), now + 3600 * NS)
            )
            prob = MarketError("no_data", t("Fills in later"), source_id=self.id, retry_at=retry_at).problem()
            unavail_lo = (
                min(published_end, resume_today)
                if resume_today is not None
                else (published_end if bars.length(cols) else win_start)
            )
            unavail = [(unavail_lo, end, retry_at, prob)] if end > unavail_lo else []
            return History(
                cols,
                fetched_start=fetched_start_out if fetched_start_out is not None else (
                    end if not bars.length(cols) else None
                ),
                unavailable=unavail,
            )

        cols, saw_any, resume_ns = await self._day_ticks(
            code, scale, day, win_start, end, synthesize_1s=synthesize_1s
        )
        if resume_ns is not None:
            if fetched_start_out is None:
                return History(cols, next=resume_ns)
            retry_at = now + 300 * NS
            prob = MarketError("no_data", t("Fills in later"), source_id=self.id, retry_at=retry_at).problem()
            return History(
                cols,
                fetched_start=fetched_start_out,
                unavailable=[(resume_ns, end, retry_at, prob)] if end > resume_ns else [],
            )
        if not saw_any or not bars.length(cols):
            return History(
                empty_cols,
                fetched_start=fetched_start_out,
                empty_reason=None if fetched_start_out is not None else "source_has_none",
            )
        return History(cols, fetched_start=fetched_start_out)

    async def _tick_day_history(
        self,
        target: Target,
        code: str,
        scale: float,
        start: int,
        end: int,
        archive_item: tuple[str, int] | None,
        *,
        synthesize_1s: bool,
    ) -> History:
        if archive_item is not None:
            return await self._archive_tick_day_history(
                target, code, scale, start, end, archive_item, synthesize_1s=synthesize_1s
            )
        return await self._recent_tick_day_history(target, code, scale, start, end, synthesize_1s=synthesize_1s)

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive_item: tuple[str, int] | None = None) -> History:
        if kind not in ("bars", "quotes"):
            raise MarketError("unsupported", t("Dukascopy does not provide {kind}", kind=kind), source_id=self.id)
        if kind == "bars" and price_basis != "last":
            raise MarketError("unsupported", t("Dukascopy only provides mid/last prices"), source_id=self.id)
        code = canonical_precious_code(target.instrument["symbol"])
        if code is None:
            return empty_history("source_has_none") if kind == "bars" else History(bars.empty_for_kind("quotes"), None, "source_has_none")
        meta = _BY_CODE[code]
        scale = meta["pointScale"]

        if kind == "quotes":
            return await self._tick_day_history(target, code, scale, start, end, archive_item, synthesize_1s=False)

        if timeframe == "1d":
            return await self._daily_history(code, scale, start, end)

        if timeframe == "1s":
            return await self._tick_day_history(target, code, scale, start, end, archive_item, synthesize_1s=True)

        if timeframe != "1m":
            raise MarketError("unsupported", t("Dukascopy provides 1s, 1m and 1d bars"), source_id=self.id)

        if archive_item is not None:
            _unit, day_start = archive_item
            day = datetime.fromtimestamp(day_start // NS, UTC).date()
            cols = await self._day_1m(code, scale, day)
            if cols is None:
                return History(bars.empty(), missing=True)
            return History(bars.window(cols, start, end))

        # API fallback (recent days not yet archived): fetch one UTC day newest-first so latest 1m/1h renders immediately.
        start_day = datetime.fromtimestamp(max(start, 0) // NS, UTC).date()
        end_day = datetime.fromtimestamp(max(end - 1, 0) // NS, UTC).date()
        day = end_day
        cols = await self._day_1m(code, scale, day)
        day_start_ns = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * NS
        fetched_start_out = day_start_ns if day > start_day else None
        now = now_ns()
        today_utc = datetime.fromtimestamp(now // NS, UTC).date()
        if cols is None or not bars.length(cols):
            # Current UTC day's daily 1m bundle is not published until next day: NEVER mark today as empty "have"
            # (including on cross-day fetches where fetched_start_out is not None).
            if day >= today_utc:
                cal_id = target.instrument.get("calendarId") or calendars.FX_24_5
                win_start = fetched_start_out if fetched_start_out is not None else start
                if calendars.bar_count(cal_id, "1m", win_start, end, "continuous") == 0:
                    return History(
                        bars.empty(),
                        fetched_start=fetched_start_out,
                        empty_reason=None if fetched_start_out is not None else "source_has_none",
                    )
                retry_at = max(now + 1800 * NS, day_start_ns + DAY_NS + 2 * 3600 * NS)
                prob = MarketError("no_data", t("Fills in later"), source_id=self.id, retry_at=retry_at).problem()
                unavail_start = fetched_start_out if fetched_start_out is not None else start
                return History(
                    bars.empty(),
                    fetched_start=fetched_start_out if fetched_start_out is not None else end,
                    unavailable=[(unavail_start, end, retry_at, prob)],
                )
            return History(
                bars.empty(),
                fetched_start=fetched_start_out,
                empty_reason=None if fetched_start_out is not None else "source_has_none",
            )
        win_start = fetched_start_out if fetched_start_out is not None else start
        return History(bars.window(cols, win_start, end), fetched_start=fetched_start_out)

    async def _day_1m(self, code: str, scale: float, day: date, *, use_http: bool = False) -> bars.Columns | None:
        base = f"{self.dukascopy_url}/{code}/{day.year:04d}/{day.month - 1:02d}/{day.day:02d}"
        bid_body, ask_body = await asyncio.gather(
            self._fetch_bi5_with_retry(f"{base}/BID_candles_min_1.bi5", use_http=use_http),
            self._fetch_bi5_with_retry(f"{base}/ASK_candles_min_1.bi5", use_http=use_http),
        )
        if bid_body is None and ask_body is None:
            return None
        base_ns = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * NS
        return await in_worker(self._decode_pair, bid_body, ask_body, base_ns, _MINUTE_NS, scale, True)

    async def _synthesize_daily_from_1m(
        self, code: str, scale: float, start: int, end: int, *, max_days: int = 90
    ) -> tuple[bars.Columns, int, bool]:
        """Build FX_24_5 daily bars by aggregating Dukascopy 1m daily files when the current-year day_1.bi5 is 404/lagging.

        Returns ``(daily_columns, synth_start_ns, truncated)`` where ``synth_start_ns`` is the exact
        FX_24_5 open of the earliest complete trading day covered so callers never mark unfetched
        earlier history as empty ``"have"``. Propagates transient network errors if no day succeeded
        instead of silently poisoning the year as ``"none"``.
        """
        now = now_ns()
        eff_end = min(end, now)
        if eff_end <= start:
            return bars.empty(), start, False
        cap_start = eff_end - max_days * DAY_NS
        truncated = cap_start > start
        eff_start = max(start, cap_start)
        lo_fx_day = calendars.trading_day(
            calendars.FX_24_5, np.asarray([eff_start], dtype=np.int64)
        )[0].astype(object)
        synth_start_ns = int(
            calendars.local_midnight(calendars.FX_24_5, np.asarray([np.datetime64(lo_fx_day, "D")]))[0]
        )
        # Step back one calendar day before lo_fx_day so the first FX_24_5 trading day includes its
        # prior-day 17:00 NY (21:00/22:00 UTC) opening session 1m bars.
        fetch_lo_day = lo_fx_day - timedelta(days=1)
        hi_day = datetime.fromtimestamp(max(eff_end - 1, 0) // NS, UTC).date()
        days_to_fetch: list[date] = []
        d = hi_day
        while d >= fetch_lo_day:
            if d.weekday() != 5:  # Saturday has no FX trading
                days_to_fetch.append(d)
            d -= timedelta(days=1)
        if not days_to_fetch:
            return bars.empty(), synth_start_ns, truncated
        sem = asyncio.Semaphore(DUKASCOPY_MAX_CONCURRENCY)
        errors: list[MarketError] = []

        async def _one(day_obj: date) -> bars.Columns | None:
            async with sem:
                try:
                    return await self._day_1m(code, scale, day_obj, use_http=True)
                except MarketError as exc:
                    if exc.code != "not_found":
                        errors.append(exc)
                    return None

        parts = [c for c in await asyncio.gather(*(_one(day_obj) for day_obj in days_to_fetch)) if c and bars.length(c)]
        if not parts:
            if errors:
                raise errors[0]
            return bars.empty(), synth_start_ns, truncated
        merged_1m = bars.sort_unique(bars.concat(parts))
        daily = bars.aggregate(merged_1m, "1m", "1d", calendars.FX_24_5)
        # Drop any partial bar belonging to fetch_lo_day before synth_start_ns.
        if bars.length(daily):
            daily = bars.window(daily, synth_start_ns, None)
        return daily, synth_start_ns, truncated

    async def _daily_history(
        self, code: str, scale: float, start: int, end: int, *, max_synth_days: int = 90
    ) -> History:
        end_fx_day = calendars.trading_day(
            calendars.FX_24_5, np.asarray([max(end - 1, 0)], dtype=np.int64)
        )[0].astype(object)
        year = end_fx_day.year
        base = f"{self.dukascopy_url}/{code}/{year:04d}"
        bid_body, ask_body = await asyncio.gather(
            self._fetch_bi5_with_retry(f"{base}/BID_candles_day_1.bi5"),
            self._fetch_bi5_with_retry(f"{base}/ASK_candles_day_1.bi5"),
        )
        year_start_ns = int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) * NS
        # Align backward pagination boundary to the FX_24_5 Jan 1 open (Dec 31 22:00 UTC) so data.py never clips Jan 1.
        year_fx_open = _fx_year_open_ns(year)
        fetched_start_out = year_fx_open if year_fx_open > start else None
        now = now_ns()
        current_year = datetime.fromtimestamp(now // NS, UTC).year
        # Only synthesize from 1m over real egress (when _fetch_bi5 is not monkeypatched to a day-only test double).
        can_synth_1m = (
            year == current_year
            and getattr(self._fetch_bi5, "__func__", None) is DukascopySource._fetch_bi5
            and self.egress is not None
        )
        if bid_body is None and ask_body is None:
            if can_synth_1m:
                synth, synth_start_ns, truncated = await self._synthesize_daily_from_1m(
                    code, scale, max(start, year_fx_open), min(end, now), max_days=max_synth_days
                )
                eff_fetched_start = fetched_start_out
                if truncated and synth_start_ns > start:
                    eff_fetched_start = (
                        max(fetched_start_out, synth_start_ns)
                        if fetched_start_out is not None
                        else synth_start_ns
                    )
                    if eff_fetched_start >= end:
                        return History(bars.empty(), fetched_start=end)
                if bars.length(synth):
                    win_start = eff_fetched_start if eff_fetched_start is not None else start
                    return History(bars.window(synth, win_start, end), fetched_start=eff_fetched_start)
                retry_at = now + 3600 * NS
                prob = MarketError("no_data", t("Fills in later"), source_id=self.id, retry_at=retry_at).problem()
                unavail_start = eff_fetched_start if eff_fetched_start is not None else start
                return History(
                    bars.empty(),
                    fetched_start=eff_fetched_start if eff_fetched_start is not None else end,
                    unavailable=[(unavail_start, end, retry_at, prob)],
                )
            return History(
                bars.empty(),
                fetched_start=fetched_start_out,
                empty_reason=None if fetched_start_out is not None else "source_has_none",
            )
        cols = await in_worker(self._decode_pair, bid_body, ask_body, year_start_ns, DAY_NS, scale, True)
        if bars.length(cols):
            cols = _align_dukascopy_daily_fx(cols)
        if can_synth_1m:
            last_daily = int(cols["close_time"][-1]) if bars.length(cols) else max(start, year_fx_open)
            # Synthesize lagging tail whenever day_1.bi5 lags by >= 1 trading day (not just >= 3 days).
            if min(end, now) - last_daily >= DAY_NS:
                tail, tail_start_ns, tail_truncated = await self._synthesize_daily_from_1m(
                    code, scale, last_daily, min(end, now), max_days=max_synth_days
                )
                if tail_truncated and tail_start_ns > last_daily and tail_start_ns > start:
                    eff_tail_start = (
                        max(fetched_start_out, tail_start_ns)
                        if fetched_start_out is not None
                        else tail_start_ns
                    )
                    if eff_tail_start >= end:
                        return History(bars.empty(), fetched_start=end)
                    return History(bars.window(tail, eff_tail_start, end), fetched_start=eff_tail_start)
                if bars.length(tail):
                    cols = bars.merge(cols, tail) if bars.length(cols) else tail
        win_start = fetched_start_out if fetched_start_out is not None else start
        return History(bars.window(cols, win_start, end), fetched_start=fetched_start_out)

    @staticmethod
    def _decode_pair(bid_body: bytes | None, ask_body: bytes | None, base_ns: int, step_ns: int,
                     scale: float, filter_weekend: bool) -> bars.Columns:
        bid = decode_bi5_candles(bid_body or b"", base_ns, point_scale=scale)
        ask = decode_bi5_candles(ask_body or b"", base_ns, point_scale=scale)
        return combine_bid_ask_candles(bid, ask, step_ns, filter_weekend_zero=filter_weekend, point_scale=scale)

    async def _swissquote_bbo(self, code: str) -> dict[str, Any]:
        meta = _BY_CODE.get(code)
        if meta is None:
            raise MarketError("not_found", t("Unknown FX symbol {code}", code=code), source_id=self.id)
        url = f"{self.swissquote_url}/{meta['base']}/{meta['quote']}"
        payload = await self.egress.json(self.id, url, timeout=10)
        bbo = parse_swissquote_bbo(payload)
        if bbo is None:
            raise MarketError("no_data", t("Swissquote returned no BBO quote for {code}", code=code), source_id=self.id)
        return bbo

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for target in targets:
            inst_id = target.instrument["instrumentId"]
            code = canonical_precious_code(target.instrument["symbol"])
            if code is None:
                continue
            try:
                bbo = await self._swissquote_bbo(code)
            except MarketError as exc:
                out[inst_id] = {"problem": exc.problem()}
                continue
            ts = str(bbo["ts"])
            mid_text = np.format_float_positional(bbo["mid"], trim="-")
            bid_text = np.format_float_positional(bbo["bid"], trim="-")
            ask_text = np.format_float_positional(bbo["ask"], trim="-")
            out[inst_id] = {
                "quote": {
                    "price": mid_text,
                    "last": mid_text,
                    "bid": bid_text,
                    "ask": ask_text,
                    "mark": None,
                    "index": None,
                    "change": None,
                    "changePercent": None,
                    "changeBasis": None,
                    "asOf": ts,
                    "fieldAsOf": {"price": ts, "bid": ts, "ask": ts},
                    "delayed": False,
                }
            }
        return out

    async def live(self, source_id: str, target: Target, kind: str, timeframe: str | None,
                   price_basis: str = "last", depth: int | None = None):
        code = canonical_precious_code(target.instrument["symbol"])
        if code is None:
            raise MarketError("not_found", t("Unknown FX symbol {code}", code=target.instrument["symbol"]),
                              source_id=self.id)
        tf = timeframe or "1m"
        step = timeframe_nanoseconds(tf) if kind == "bars" else _MINUTE_NS
        cal_id = target.instrument.get("calendarId") or calendars.FX_24_5
        queue = self._swissquote_poller.subscribe(code)
        tracker = tick_agg.LiveQuoteBarTracker(tick_volume=0.0)
        try:
            while True:
                wait_s = tracker.rollover_timeout(now_ns()) if kind == "bars" else None
                try:
                    event = await (asyncio.wait_for(queue.get(), timeout=wait_s) if wait_s is not None else queue.get())
                except TimeoutError:
                    closed_evt = tracker.flush_closed(now_ns())
                    if closed_evt is not None:
                        yield closed_evt
                    continue
                if event is _CLOSED:
                    return
                etype = event.get("type")
                if etype in ("subscribed", "gap"):
                    yield event
                    continue
                if etype != "bbo":
                    continue
                bbo = event["bbo"]
                ts, mid, bid, ask = int(bbo["ts"]), float(bbo["mid"]), float(bbo["bid"]), float(bbo["ask"])
                if kind == "quotes":
                    ts_s = str(ts)
                    yield {
                        "type": "ticker",
                        "quote": make_quote(
                            price=mid, last=mid, bid=bid, ask=ask, as_of=ts,
                            field_as_of={"price": ts_s, "bid": ts_s, "ask": ts_s}, delayed=False,
                        ),
                    }
                elif kind == "bars":
                    if step is None or step >= DAY_NS:
                        bucket = int(calendars.period_starts(cal_id, tf, np.asarray([ts], dtype=np.int64))[0])
                        bucket_end = calendars.period_end(cal_id, tf, bucket)
                    else:
                        bucket = ts - (ts % step)
                        bucket_end = bucket + step
                    sp = ask - bid if (bid > 0.0 and ask > 0.0) else None
                    tracker.observe_time(ts, now_ns())
                    for bar_event in tracker.update(bucket, bucket_end, mid, sp):
                        yield bar_event
        finally:
            self._swissquote_poller.unsubscribe(code, queue)

    async def close(self) -> None:
        await self._swissquote_poller.close()
