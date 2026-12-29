"""Crypto derivative history & live helpers: funding rates, open interest, ratios, and liquidations.

Extracted from ``sources/crypto.py`` to keep exchange routing and multi-page
derivative history/streaming cleanly separated.
"""

from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import NS, MarketError, now_ns
from ..store import SeriesKey
from . import crypto_live, stream
from .base import History, Target, empty_history, float_column

MS = 1_000_000
OPEN_INTEREST_STEP = 300 * NS

BINANCE_USDM_LIQ_WS = "wss://fstream.binance.com/market/ws/!forceOrder@arr"
BINANCE_COINM_LIQ_WS = "wss://dstream.binance.com/ws/!forceOrder@arr"

BYBIT_LINEAR_WS_URL = "wss://stream.bybit.com/v5/public/linear"
BYBIT_INVERSE_WS_URL = "wss://stream.bybit.com/v5/public/inverse"
BYBIT_ACCOUNT_RATIO_URL = "https://api.bybit.com/v5/market/account-ratio"
BYBIT_RATIO_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "2020-07-01", 500),
    ("15m", "2020-07-01", 500),
    ("30m", "2020-07-01", 500),
    ("1h", "2020-07-01", 500),
    ("4h", "2020-07-01", 500),
    ("1d", "2020-07-01", 500),
)
_BYBIT_RATIO_API_PERIOD = {
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1d": "1d",
}

GATE_API_BASE = "https://api.gateio.ws/api/v4"
GATE_USDT_WS_URL = "wss://fx-ws.gateio.ws/v4/ws/usdt"
GATE_BTC_WS_URL = "wss://fx-ws.gateio.ws/v4/ws/btc"
GATE_STATS_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "P30D", 100),
    ("15m", "P30D", 100),
    ("30m", "P30D", 100),
    ("1h", "P30D", 100),
    ("4h", "P30D", 100),
    ("1d", "P30D", 100),
)
_GATE_STATS_INTERVAL = {
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "4h",
    "8h": "8h",
    "1d": "1d",
}
_GATE_RATIO_FIELD = {
    "long_short_account_ratio": "lsr_account",
    "top_trader_account_ratio": "top_lsr_account",
    "top_trader_position_ratio": "top_lsr_size",
    "taker_volume": "lsr_taker",
}

BITGET_API_BASE = "https://api.bitget.com"
BITGET_PUBLIC_WS_URL = "wss://ws.bitget.com/v3/ws/public"
BITGET_LIQUIDATIONS_REST_URL = f"{BITGET_API_BASE}/api/v3/market/liquidations"
BITGET_RATIO_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "P90D", 100),
    ("15m", "P90D", 100),
    ("30m", "P90D", 100),
    ("1h", "P90D", 100),
    ("4h", "P90D", 100),
    ("1d", "P90D", 100),
)
_BITGET_RATIO_V3_PATHS = {
    "long_short_account_ratio": ("/api/v3/market/futures-long-short", ("longShortRatio", "ratio")),
    "top_trader_account_ratio": ("/api/v3/market/futures-account-long-short", ("longShortAccountRatio", "longShortRatio", "ratio")),
    "top_trader_position_ratio": ("/api/v3/market/futures-position-long-short", ("longShortPositionRatio", "longShortRatio", "ratio")),
}
_BITGET_TAKER_V2_PATH = "/api/v2/mix/market/taker-buy-sell"
_BITGET_RATIO_INTERVAL = {
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1D",
}
_BITGET_TAKER_V2_PERIOD = {
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "4h",
    "1d": "1d",
}

VENUE_SUPPORTED_RATIOS: dict[str, tuple[str, ...]] = {
    "binance": (
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
    ),
    "okx": (
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
    ),
    "bybit": ("long_short_account_ratio",),
    "gate": (
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
    ),
    "bitget": (
        "long_short_account_ratio",
        "top_trader_account_ratio",
        "top_trader_position_ratio",
        "taker_volume",
    ),
}

OKX_RATIO_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "P5D", 100),
    ("1h", "P60D", 100),
    ("1d", "P1040D", 100),
)
_OKX_RATIO_API_PERIOD = {"5m": "5m", "1h": "1H", "1d": "1D"}
_OKX_RATIO_PATHS = {
    "long_short_account_ratio": "/api/v5/rubik/stat/contracts/long-short-account-ratio-contract",
    "top_trader_account_ratio": "/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader",
    "top_trader_position_ratio": "/api/v5/rubik/stat/contracts/long-short-position-ratio-contract-top-trader",
    "taker_volume": "/api/v5/rubik/stat/taker-volume-contract",
}
OKX_LIQUIDATIONS_REST_URL = "https://www.okx.com/api/v5/public/liquidation-orders"
OKX_LIQUIDATIONS_WS_URL = "wss://ws.okx.com/ws/v5/public"

FUNDING_VENUES = (
    "binance", "okx", "bybit", "gate", "bitget", "htx", "kucoin", "mexc", "hyperliquid", "kraken",
)

# Earliest funding history reachable through REST pagination (no artificial 90-day cap).
FUNDING_DEPTH: dict[str, str] = {
    "binance": "2019-09-01",
    "okx": "2020-01-01",
    "bybit": "2018-11-01",
    "gate": "2020-01-01",
    "bitget": "2018-01-01",
    "htx": "2019-01-01",
    "kucoin": "2019-01-01",
    "mexc": "2019-01-01",
    "hyperliquid": "2023-01-01",
    "kraken": "2018-08-01",
}

OPEN_INTEREST_LIVE = ("binance", "okx", "bybit", "bitget", "gate", "htx", "kucoin", "hyperliquid")
OPEN_INTEREST_HISTORY: dict[str, tuple[int, str]] = {
    "binance": (500, "P30D"),
    "okx": (100, "P5D"),
    "bybit": (200, "2020-03-25"),
    "bitget": (200, "P90D"),
    "gate": (100, "P30D"),
    "kucoin": (200, "P6D"),
}

# OKX free /api/v5/rubik/stat/contracts/open-interest-history serves up to 1,440 points per granularity.
OKX_OI_PERIODS: tuple[tuple[str, str, int], ...] = (
    ("5m", "P5D", 100),
    ("1h", "P60D", 100),
    ("1d", "P1040D", 100),
)
_OKX_OI_API_PERIOD = {"5m": "5m", "1h": "1H", "1d": "1D"}

# Native REST open-interest granularities per exchange so higher timeframes (15m/1h/4h/1d) fetch in 1-2 fast calls.
OPEN_INTEREST_PERIODS: dict[str, tuple[tuple[str, str, int], ...]] = {
    "okx": OKX_OI_PERIODS,
    "bybit": (
        ("5m", "2020-03-25", 200),
        ("15m", "2020-03-25", 200),
        ("30m", "2020-03-25", 200),
        ("1h", "2020-03-25", 200),
        ("4h", "2020-03-25", 200),
        ("1d", "2020-03-25", 200),
    ),
    "bitget": (
        ("5m", "P90D", 200),
        ("15m", "P90D", 200),
        ("30m", "P90D", 200),
        ("1h", "P90D", 200),
        ("4h", "P90D", 200),
        ("1d", "P90D", 200),
    ),
    "gate": (
        ("5m", "P30D", 100),
        ("15m", "P30D", 100),
        ("30m", "P30D", 100),
        ("1h", "P30D", 100),
        ("4h", "P30D", 100),
        ("1d", "P30D", 100),
    ),
    "kucoin": (
        ("5m", "P6D", 200),
        ("15m", "P18D", 200),
        ("30m", "P30D", 200),
        ("1h", "P30D", 200),
        ("4h", "P30D", 200),
        ("1d", "P30D", 200),
    ),
}

_BITGET_OI_URL = "https://api.bitget.com/api/v3/market/open-interest-history"
_BITGET_OI_PERIOD = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h", "4h": "4h", "1d": "1d"}
_BINANCE_RATIO_PERIODS = frozenset({"5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"})

_BINANCE_UM_RATIO_PATHS = {
    "long_short_account_ratio": "/futures/data/globalLongShortAccountRatio",
    "top_trader_account_ratio": "/futures/data/topLongShortAccountRatio",
    "top_trader_position_ratio": "/futures/data/topLongShortPositionRatio",
    "taker_volume": "/futures/data/takerlongshortRatio",
}
_BINANCE_CM_RATIO_PATHS = {
    "long_short_account_ratio": "/futures/data/globalLongShortAccountRatio",
    "top_trader_account_ratio": "/futures/data/topLongShortAccountRatio",
    "top_trader_position_ratio": "/futures/data/topLongShortPositionRatio",
    "taker_volume": "/futures/data/takerBuySellVol",
}
_FUNDING_SETTLE_GRACE_NS = 10 * 60 * NS
_FUNDING_MAX_PAGES_PER_CALL = 25


def normalize_funding_8h(rate: float, interval_hours: float) -> float:
    """Normalize a per-settlement funding rate to an equivalent 8-hour rate (e.g. 0.01% over 1h -> 0.08% per 8h)."""
    if not np.isfinite(rate) or not np.isfinite(interval_hours) or interval_hours <= 0:
        return float("nan")
    return float(rate) * (8.0 / float(interval_hours))


def extract_funding_rate(venue: str, item: dict[str, Any]) -> float:
    """Extract funding rate from a venue item; Kraken Futures uses ``relativeFundingRate``."""
    v = venue.strip().lower()
    raw_info = item.get("info")
    info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    if v == "kraken":
        raw = info.get("relativeFundingRate")
        if raw is None:
            raw = item.get("relativeFundingRate")
        if raw is not None:
            return float(raw)
    raw_rate = item.get("fundingRate")
    if raw_rate is None:
        raw_rate = info.get("fundingRate")
    if raw_rate is None:
        raise ValueError("Missing fundingRate")
    return float(raw_rate)


def extract_funding_interval_hours(venue: str, item: dict[str, Any], *, default: float = 8.0) -> float | None:
    """Extract settlement interval in hours from venue payload metadata, or None to infer from adjacent timestamps."""
    v = venue.strip().lower()
    raw_info = item.get("info")
    info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    for key in ("fundingIntervalHours", "intervalHours"):
        val = item.get(key) if item.get(key) is not None else info.get(key)
        if val is not None:
            try:
                h = float(val)
                if h > 0:
                    return h
            except (TypeError, ValueError):
                pass
    if v == "bybit":
        mins = info.get("fundingInterval") or info.get("fundingIntervalHour")
        if mins is not None:
            val = float(mins)
            return val / 60.0 if val >= 60 else val
    if v == "gate":
        secs = info.get("funding_interval")
        if secs is not None:
            val = float(secs)
            return val / 3600.0 if val >= 3600 else val
    if v == "kucoin":
        ms_val = info.get("fundingRateGranularity")
        if ms_val is not None:
            return float(ms_val) / 3_600_000.0
    if v == "hyperliquid":
        return 1.0
    if v == "kraken":
        return 1.0
    next_t = item.get("nextFundingTimestamp") or info.get("nextFundingTime")
    cur_t = item.get("fundingTimestamp") or item.get("timestamp") or info.get("fundingTime")
    if next_t and cur_t:
        try:
            diff_h = (int(next_t) - int(cur_t)) / 3_600_000.0
            if 0.5 <= diff_h <= 24.0:
                return round(diff_h, 4)
        except (TypeError, ValueError):
            pass
    return None


def funding_timestamp_ns(venue: str, raw_ms: int | float) -> int:
    """Normalize funding timestamps so REST matches monthly archive granularity (Binance calc_time is whole seconds)."""
    ts_ms = int(raw_ms)
    if venue == "binance":
        return (ts_ms // 1000) * NS
    return ts_ms * MS


def _previous_stored_funding(source, target: Target, before_ns: int) -> tuple[int, float] | None:
    """Look up the latest stored funding point strictly before ``before_ns`` to infer single-row intervalHours."""
    market = getattr(source, "market", None)
    store = getattr(market, "store", None) if market is not None else None
    if store is None:
        return None
    inst_id = target.instrument.get("instrumentId")
    if not inst_id:
        return None
    for tf in (None, "1h", "8h"):
        key = SeriesKey(inst_id, "funding_rate", "last", "continuous", tf, environment=target.environment)
        ptr = store.pointer(key)
        if not ptr or not ptr.get("rows") or ptr.get("last") is None:
            continue
        last_t = int(ptr["last"])
        if last_t >= before_ns:
            lo = max(0, before_ns - 48 * 3600 * NS)
            cols = store.read(key, lo, before_ns)
        else:
            cols = store.read(key, max(0, last_t - 48 * 3600 * NS), before_ns)
        if bars.length(cols):
            prev_t = int(cols["time"][-1])
            prev_h = float(cols["intervalHours"][-1]) if "intervalHours" in cols else float("nan")
            return prev_t, prev_h
    return None


def _resolve_funding_intervals(
    source,
    source_id: str,
    target: Target,
    ordered_times: np.ndarray,
    declared_by_time: dict[int, float],
) -> np.ndarray:
    """Build accurate ``intervalHours`` avoiding false 8.0 defaults on single-row appends."""
    n = len(ordered_times)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    inferred = bars.funding_intervals(ordered_times)
    if n == 1:
        t0 = int(ordered_times[0])
        if t0 in declared_by_time:
            return np.asarray([declared_by_time[t0]], dtype=np.float64)
        prev = _previous_stored_funding(source, target, t0)
        if prev is not None:
            prev_t, prev_h = prev
            diff_h = round((t0 - prev_t) / (3600.0 * NS), 4)
            if 0.5 <= diff_h <= 24.0:
                return np.asarray([diff_h], dtype=np.float64)
            if np.isfinite(prev_h) and prev_h > 0:
                return np.asarray([prev_h], dtype=np.float64)
        return inferred
    result = inferred.copy()
    for idx, ts in enumerate(ordered_times.tolist()):
        if ts in declared_by_time:
            result[idx] = declared_by_time[ts]
    return result


async def fetch_funding_history(source, source_id: str, target: Target, start: int, end: int) -> History:
    """Paginate funding rate history across all supported crypto venues."""
    client = source.client(source_id, target.environment)
    await source.markets(source_id, target.environment)
    symbol = target.instrument["symbol"]
    page_limit = 100
    collected: list[dict] = []
    next_start: int | None = None
    fetched_start: int | None = None

    if source_id == "bitget":
        # Bitget paginates newest-first via pageNo and ignores since/until.
        for page_no in range(1, 201):
            raw = await source._call(
                source_id, client.fetch_funding_rate_history, symbol, None, page_limit, {"pageNo": page_no},
            )
            if not raw:
                break
            collected.extend(raw)
            oldest = min(int(item["timestamp"]) * MS for item in raw)
            if oldest <= start or len(raw) < page_limit:
                break
    elif source_id in ("okx", "bybit", "gate"):
        # OKX, Bybit, and Gate return newest rows up to `until` (`to` in Gate); walk backward from `end` to `start`.
        until_ms = end // MS if source_id == "okx" else (end - 1) // MS
        reached_start = False
        for _ in range(_FUNDING_MAX_PAGES_PER_CALL):
            raw = await source._call(
                source_id, client.fetch_funding_rate_history, symbol, start // MS, page_limit, {"until": until_ms},
            )
            if not raw:
                reached_start = True
                break
            collected.extend(raw)
            oldest_ms = min(int(item["timestamp"]) for item in raw)
            if oldest_ms * MS <= start or len(raw) < page_limit:
                reached_start = True
                break
            next_until = oldest_ms if source_id == "okx" else oldest_ms - 1
            if next_until >= until_ms:
                reached_start = True
                break
            until_ms = next_until
        if not reached_start and collected:
            oldest_ns = min(funding_timestamp_ns(source_id, item["timestamp"]) for item in collected)
            if start < oldest_ns < end:
                fetched_start = oldest_ns
    else:
        raw = await source._call(
            source_id, client.fetch_funding_rate_history, symbol, start // MS, page_limit,
            {"until": (end - 1) // MS} if source_id != "binance" else {"endTime": (end - 1) // MS},
        )
        collected.extend(raw)
        last_raw = max((int(item["timestamp"]) * MS for item in raw), default=None)
        next_start = None if last_raw is None or len(raw) < page_limit or last_raw + MS >= end else last_raw + MS

    now = now_ns()
    if not collected:
        if end > now - _FUNDING_SETTLE_GRACE_NS:
            # Settlement just passed and may not be published yet: leave recent tail unfetched instead of marking none.
            grace_cut = max(start, now - _FUNDING_SETTLE_GRACE_NS)
            none_spans = [(start, grace_cut)] if grace_cut > start else []
            return History(bars.empty(bars.FUNDING_COLUMNS), fetched_start=end, none=none_spans)
        return History(bars.empty(bars.FUNDING_COLUMNS), None, "source_has_none")

    times = np.asarray([funding_timestamp_ns(source_id, item["timestamp"]) for item in collected], dtype=np.int64)
    rates = np.asarray([extract_funding_rate(source_id, item) for item in collected], dtype=np.float64)
    declared_by_time: dict[int, float] = {}
    for ts_val, item in zip(times.tolist(), collected, strict=True):
        h = extract_funding_interval_hours(source_id, item)
        if h is not None:
            declared_by_time[ts_val] = h

    ordered = bars.sort_unique({"time": times, "rate": rates})
    ordered["intervalHours"] = _resolve_funding_intervals(source, source_id, target, ordered["time"], declared_by_time)
    win_start = fetched_start if fetched_start is not None else start
    columns = bars.window(ordered, win_start, end)
    if not bars.length(columns):
        if fetched_start is not None:
            return History(columns, fetched_start=fetched_start)
        if end > now - _FUNDING_SETTLE_GRACE_NS:
            grace_cut = max(start, now - _FUNDING_SETTLE_GRACE_NS)
            none_spans = [(start, grace_cut)] if grace_cut > start else []
            return History(columns, fetched_start=end, none=none_spans)
        return History(columns, None, "source_has_none")
    return History(columns, next_start, fetched_start=fetched_start)


def _bitget_category(instrument: dict) -> str:
    if instrument.get("contractOrientation") == "inverse":
        return "COIN-FUTURES"
    settle = str(instrument.get("settle") or instrument.get("quote") or "USDT").upper()
    if settle == "USDC":
        return "USDC-FUTURES"
    return "USDT-FUTURES"


def _halve_oi_field(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num / 2.0 if np.isfinite(num) else None


def normalize_gate_contract_stats_oi(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize Gate ``contract_stats`` OI (which reports 2-sided ``open_interest`` / ``open_interest_usd``)
    into the global 1-sided OI convention matching Gate's ``/contracts/{contract}`` ``position_size``."""
    return {
        **item,
        "openInterestAmount": _halve_oi_field(item.get("openInterestAmount")),
        "openInterestValue": _halve_oi_field(item.get("openInterestValue")),
    }


def normalize_bitget_live_oi(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize Bitget v2 live OI (double-sided ``size``) to 1-sided OI, preferring ``oneSideOpenInterest`` if present."""
    raw_info = item.get("info")
    info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    one_side_amt = info.get("oneSideOpenInterest")
    one_side_val = info.get("oneSideOpenInterestValue")
    if one_side_amt not in (None, "") or one_side_val not in (None, ""):
        amt = float(one_side_amt) if one_side_amt not in (None, "") else _halve_oi_field(item.get("openInterestAmount"))
        val = float(one_side_val) if one_side_val not in (None, "") else _halve_oi_field(item.get("openInterestValue"))
        return {**item, "openInterestAmount": amt, "openInterestValue": val}
    return {
        **item,
        "openInterestAmount": _halve_oi_field(item.get("openInterestAmount")),
        "openInterestValue": _halve_oi_field(item.get("openInterestValue")),
    }


async def _fetch_bitget_oi_history(source, target: Target, tf: str, start: int, stop: int, rows: int) -> list[dict]:
    inst = target.instrument
    native = inst.get("nativeId") or inst["symbol"].split(":", 1)[0].replace("/", "")
    period = _BITGET_OI_PERIOD.get(tf)
    if period is None:
        raise MarketError("unsupported", t("Bitget does not provide {tf} open interest", tf=tf), source_id="bitget")
    params = {
        "category": _bitget_category(inst).lower(),
        "symbol": native,
        "period": period,
        "startTime": str(max(0, start // MS)),
        "endTime": str(max(0, (stop - 1) // MS)),
        "limit": str(min(rows, 200)),
    }
    payload = await source.egress.json("bitget", _BITGET_OI_URL, params=params, timeout=30)
    if not isinstance(payload, dict):
        return []
    code = str(payload.get("code") or "00000")
    if code != "00000":
        msg = str(payload.get("msg") or "Bitget open interest request failed")
        raise MarketError("source_unavailable", t("Bitget: {msg}", msg=msg), source_id="bitget")
    data = payload.get("data")
    items = data.get("list") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for entry in items:
        if isinstance(entry, dict):
            ts_raw = entry.get("ts") or entry.get("timestamp") or entry.get("time")
            # Bitget v3 exposes 1-sided oneSideOpenInterest/oneSideOpenInterestValue alongside 2-sided openInterest/openInterestValue.
            one_oi = entry.get("oneSideOpenInterest")
            one_val = entry.get("oneSideOpenInterestValue")
            if one_oi not in (None, ""):
                oi_num: float | None = float(one_oi)
            else:
                two_oi = entry.get("openInterest")
                if two_oi in (None, ""):
                    two_oi = entry.get("size")
                if two_oi in (None, ""):
                    two_oi = entry.get("amount")
                oi_num = _halve_oi_field(two_oi)
            if one_val not in (None, ""):
                val_num: float | None = float(one_val)
            else:
                two_val = entry.get("openInterestValue")
                if two_val in (None, ""):
                    two_val = entry.get("value")
                val_num = _halve_oi_field(two_val)
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            ts_raw = entry[0]
            oi_num = _halve_oi_field(entry[1])
            val_num = _halve_oi_field(entry[2]) if len(entry) >= 3 else None
        else:
            continue
        if ts_raw is None or (oi_num is None and val_num is None):
            continue
        out.append({
            "timestamp": int(ts_raw),
            "openInterestAmount": oi_num,
            "openInterestValue": val_num,
        })
    return out


async def fetch_open_interest_history(
    source,
    source_id: str,
    target: Target,
    timeframe: str | None,
    start: int,
    end: int,
) -> History:
    """Contract open interest history: supports multi-period OKX (5m/1h/1d), full-depth Bybit, Gate (1-sided), and Bitget v3 (1-sided)."""
    tf = timeframe or "5m"
    step = timeframe_nanoseconds(tf) or OPEN_INTEREST_STEP
    rows = OPEN_INTEREST_HISTORY[source_id][0]
    stop = min(end, start + rows * step)

    if source_id == "bitget":
        raw = await _fetch_bitget_oi_history(source, target, tf, start, stop, rows)
    else:
        client = source.client(source_id, target.environment)
        await source.markets(source_id, target.environment)
        symbol = target.instrument["symbol"]
        if source_id == "okx":
            api_period = _OKX_OI_API_PERIOD.get(tf)
            if api_period is None:
                raise MarketError("unsupported", t("OKX does not provide {tf} open interest", tf=tf), source_id="okx")
            answer = await source._call(
                source_id,
                client.publicGetRubikStatContractsOpenInterestHistory,
                {
                    "instId": client.market(symbol)["id"],
                    "period": api_period,
                    "begin": str(start // MS - 1),
                    "end": str(stop // MS),
                    "limit": str(rows),
                },
            )
            raw = [
                {"timestamp": int(ts), "openInterestAmount": float(oi), "openInterestValue": float(usd)}
                for ts, oi, _ccy, usd in (answer.get("data") or [])
            ]
        else:
            raw = await source._call(
                source_id,
                client.fetch_open_interest_history,
                symbol,
                tf,
                start // MS,
                rows,
                {"until": (stop - 1) // MS},
            )
            if source_id == "gate":
                # Gate contract_stats open_interest & open_interest_usd are double-sided (2 * position_size).
                raw = [normalize_gate_contract_stats_oi(item) for item in raw]
    values = [crypto_live.open_interest_values(item, target.instrument) for item in raw]
    columns = {
        "time": np.asarray([int(item["timestamp"]) * MS for item in raw], dtype=np.int64),
        "value": float_column([b for b, _q in values]),
        "valueQuote": float_column([q for _b, q in values]),
    }
    valid = ~(np.isnan(columns["value"]) & np.isnan(columns["valueQuote"]))
    columns = bars.window(bars.sort_unique(bars.take(columns, valid)), start, stop)
    return History(
        columns,
        stop if stop < end else None,
        None if bars.length(columns) else "source_has_none",
    )


async def fetch_binance_ratio_history(
    source,
    target: Target,
    kind: str,
    start: int,
    end: int,
    timeframe: str | None = "5m",
) -> History:
    """Fetch 30-day Binance Futures long/short ratios and taker buy/sell volume ratio over REST."""
    inst = target.instrument
    is_inverse = inst.get("contractOrientation") == "inverse"
    path = (_BINANCE_CM_RATIO_PATHS if is_inverse else _BINANCE_UM_RATIO_PATHS).get(kind)
    if path is None:
        raise MarketError("unsupported", t("Binance doesn't provide {kind}", kind=kind), source_id="binance")
    tf = timeframe or "5m"
    if tf not in _BINANCE_RATIO_PERIODS:
        raise MarketError("unsupported", t("Binance does not provide {tf} {kind}", tf=tf, kind=kind), source_id="binance")
    base_url = "https://dapi.binance.com" if is_inverse else "https://fapi.binance.com"
    native = inst.get("nativeId") or inst["symbol"].split(":", 1)[0].replace("/", "")
    rows_limit = 500
    step = timeframe_nanoseconds(tf) or OPEN_INTEREST_STEP
    stop = min(end, start + rows_limit * step)
    if stop <= start:
        return empty_history("source_has_none")
    params: dict[str, str] = {
        "period": tf,
        "startTime": str(max(0, start // MS)),
        "endTime": str(max(0, (stop - 1) // MS)),
        "limit": str(rows_limit),
    }
    if is_inverse:
        # Coin-M ratio endpoints key by ``pair`` (e.g. BTCUSD) rather than ``symbol`` (BTCUSD_PERP).
        params["pair"] = native.split("_", 1)[0]
    else:
        params["symbol"] = native
    payload = await source.egress.json("binance", base_url + path, params=params, timeout=30)
    if not isinstance(payload, list) or not payload:
        return History(
            bars.empty(("time", "ratio")),
            stop if stop < end else None,
            "source_has_none",
        )
    times: list[int] = []
    ratios: list[float] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        ts_raw = item.get("timestamp")
        if ts_raw is None:
            continue
        ratio_raw = item.get("longShortRatio")
        if ratio_raw is None:
            ratio_raw = item.get("buySellRatio")
        if ratio_raw is None:
            buy_v = item.get("takerBuyVol")
            sell_v = item.get("takerSellVol")
            if buy_v not in (None, "") and sell_v not in (None, "") and float(sell_v) > 0:
                ratio_raw = float(buy_v) / float(sell_v)
        if ratio_raw in (None, ""):
            continue
        try:
            times.append(int(ts_raw) * MS)
            ratios.append(float(ratio_raw))
        except (TypeError, ValueError):
            continue
    if not times:
        return History(
            bars.empty(("time", "ratio")),
            stop if stop < end else None,
            "source_has_none",
        )
    cols = bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "ratio": np.asarray(ratios, dtype=np.float64),
    })
    cols = bars.window(cols, start, stop)
    return History(
        cols,
        stop if stop < end else None,
        None if bars.length(cols) else "source_has_none",
    )


def _okx_underlying(instrument: dict[str, Any]) -> str:
    native = str(instrument.get("nativeId") or "").strip()
    if native:
        parts = native.split("-")
        if len(parts) >= 2:
            return f"{parts[0]}-{parts[1]}"
    base = str(instrument.get("base") or "").strip().upper()
    quote = str(instrument.get("quote") or "USDT").strip().upper()
    return f"{base}-{quote}"


def parse_okx_ratio_rows(kind: str, data: list[Any]) -> bars.Columns:
    """Parse OKX rubik stat contract ratio rows.

    CRITICAL: ``taker-volume-contract`` rows are strictly ``[ts_ms, sellVol, buyVol]``
    so ``ratio = buyVol / sellVol = float(row[2]) / float(row[1])``.
    """
    times: list[int] = []
    ratios: list[float] = []
    for item in data:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            ts_ns = int(item[0]) * MS
            if kind == "taker_volume":
                if len(item) < 3:
                    continue
                sell_vol = float(item[1])
                buy_vol = float(item[2])
                if not (np.isfinite(sell_vol) and np.isfinite(buy_vol) and sell_vol > 0):
                    continue
                ratio = buy_vol / sell_vol
            else:
                ratio = float(item[1])
                if not np.isfinite(ratio):
                    continue
        except (TypeError, ValueError):
            continue
        times.append(ts_ns)
        ratios.append(ratio)
    if not times:
        return bars.empty(("time", "ratio"))
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "ratio": np.asarray(ratios, dtype=np.float64),
    })


async def fetch_okx_ratio_history(
    source,
    target: Target,
    kind: str,
    timeframe: str | None,
    start: int,
    end: int,
) -> History:
    """Fetch OKX contract long/short ratios and taker buy/sell volume ratio over REST."""
    path = _OKX_RATIO_PATHS.get(kind)
    if path is None:
        raise MarketError("unsupported", t("OKX doesn't provide {kind}", kind=kind), source_id="okx")
    tf = timeframe or "5m"
    api_period = _OKX_RATIO_API_PERIOD.get(tf)
    if api_period is None:
        raise MarketError("unsupported", t("OKX does not provide {tf} {kind}", tf=tf, kind=kind), source_id="okx")
    step = timeframe_nanoseconds(tf) or OPEN_INTEREST_STEP
    rows_limit = 100
    stop = min(end, start + rows_limit * step)
    if stop <= start:
        return History(bars.empty(("time", "ratio")), None, "source_has_none")
    inst = target.instrument
    inst_id = inst.get("nativeId")
    if not inst_id:
        markets = await source.markets("okx", target.environment)
        inst_id = markets[inst["symbol"]]["id"]
    params = {
        "instId": str(inst_id),
        "period": api_period,
        "begin": str(max(0, start // MS - 1)),
        "end": str(max(0, stop // MS)),
        "limit": str(rows_limit),
    }
    payload = await source.egress.json("okx", "https://www.okx.com" + path, params=params, timeout=30)
    if not isinstance(payload, dict):
        return History(bars.empty(("time", "ratio")), stop if stop < end else None, "source_has_none")
    code = str(payload.get("code") or "0")
    if code != "0":
        msg = str(payload.get("msg") or "OKX ratio request failed")
        raise MarketError("source_unavailable", t("OKX: {msg}", msg=msg), source_id="okx")
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return History(bars.empty(("time", "ratio")), stop if stop < end else None, "source_has_none")
    cols = bars.window(parse_okx_ratio_rows(kind, data), start, stop)
    return History(
        cols,
        stop if stop < end else None,
        None if bars.length(cols) else "source_has_none",
    )


def parse_okx_liquidation_detail(detail: dict[str, Any], instrument: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize one OKX liquidation detail record into canonical Market tick liquidation semantics.

    - Polarity: ``posSide`` ("long" / "short") preferred; fallback on net/missing to order ``side``
      ("sell" -> "long" liquidated, "buy" -> "short" liquidated).
    - Size/Notional: ``sz`` is in contracts (``contractSize`` e.g. 0.01 BTC for BTC-USDT-SWAP).
      Linear: ``size = sz * contractSize``, ``notionalUsd = size * bkPx``.
      Inverse: ``notionalUsd = sz * contractSize``, ``size = notionalUsd / bkPx``.
    """
    if not isinstance(detail, dict):
        return None
    raw_ts = detail.get("ts")
    raw_px = detail.get("bkPx") or detail.get("px")
    raw_sz = detail.get("sz")
    if raw_ts in (None, "") or raw_px in (None, "") or raw_sz in (None, ""):
        return None
    try:
        ts_ns = int(raw_ts) * MS
        bk_px = float(raw_px)
        sz_contracts = abs(float(raw_sz))
    except (TypeError, ValueError):
        return None
    if not (np.isfinite(bk_px) and bk_px > 0 and np.isfinite(sz_contracts) and sz_contracts > 0):
        return None

    pos_side = str(detail.get("posSide") or "").strip().lower()
    if pos_side in ("long", "short"):
        side = pos_side
    else:
        ord_side = str(detail.get("side") or "").strip().lower()
        if ord_side == "sell":
            side = "long"
        elif ord_side == "buy":
            side = "short"
        else:
            return None

    raw_csize = instrument.get("contractSize")
    try:
        csize = float(raw_csize) if raw_csize not in (None, "") else 1.0
    except (TypeError, ValueError):
        csize = 1.0
    if not (np.isfinite(csize) and csize > 0):
        csize = 1.0

    orientation = str(instrument.get("contractOrientation") or "linear").strip().lower()
    if orientation == "inverse":
        notional_usd = sz_contracts * csize
        size_base = notional_usd / bk_px
    else:
        size_base = sz_contracts * csize
        notional_usd = size_base * bk_px

    eid = str(detail.get("ordId") or detail.get("id") or "").strip()
    return {
        "time": ts_ns,
        "price": bk_px,
        "size": size_base,
        "notionalUsd": notional_usd,
        "side": side,
        "eventId": eid,
    }


async def fetch_okx_liquidations_history(
    source,
    target: Target,
    start: int,
    end: int,
    *,
    max_pages: int = 10,
) -> History:
    """Fetch recent OKX filled liquidation orders over public REST (``/api/v5/public/liquidation-orders``)."""
    inst = target.instrument
    mt = str(inst.get("marketType") or "swap").strip().lower()
    inst_type = "SWAP" if mt in ("swap", "perpetual") else "FUTURES"
    native_id = inst.get("nativeId")
    if not native_id:
        markets = await source.markets("okx", target.environment)
        native_id = markets[inst["symbol"]]["id"]
    uly = _okx_underlying(inst)

    times: list[int] = []
    prices: list[float] = []
    sizes: list[float] = []
    notionals: list[float] = []
    sides: list[str] = []
    eids: list[str] = []

    after_ms: int | None = end // MS if end > 0 else None
    oldest_ts_ns: int | None = None
    exhausted = False

    for _page in range(max_pages):
        params: dict[str, str] = {
            "instType": inst_type,
            "uly": uly,
            "state": "filled",
            "limit": "100",
        }
        if after_ms is not None:
            params["after"] = str(after_ms)
        payload = await source.egress.json("okx", OKX_LIQUIDATIONS_REST_URL, params=params, timeout=30)
        if not isinstance(payload, dict):
            exhausted = True
            break
        code = str(payload.get("code") or "0")
        if code != "0":
            msg = str(payload.get("msg") or "OKX liquidation-orders request failed")
            raise MarketError("source_unavailable", t("OKX: {msg}", msg=msg), source_id="okx")
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            exhausted = True
            break

        page_oldest_ms: int | None = None
        detail_count = 0
        for group in data:
            if not isinstance(group, dict):
                continue
            details = group.get("details")
            if not isinstance(details, list):
                continue
            group_inst = str(group.get("instId") or "")
            for det in details:
                detail_count += 1
                raw_ts = det.get("ts") if isinstance(det, dict) else None
                if raw_ts not in (None, ""):
                    try:
                        ms_val = int(raw_ts)
                        if page_oldest_ms is None or ms_val < page_oldest_ms:
                            page_oldest_ms = ms_val
                    except (TypeError, ValueError):
                        pass
                rec_inst = str((det.get("instId") if isinstance(det, dict) else None) or group_inst or "").strip()
                if not rec_inst or rec_inst != str(native_id):
                    continue
                parsed = parse_okx_liquidation_detail(det, inst)
                if parsed is None:
                    continue
                ts_ns = parsed["time"]
                if start <= ts_ns < end:
                    times.append(ts_ns)
                    prices.append(parsed["price"])
                    sizes.append(parsed["size"])
                    notionals.append(parsed["notionalUsd"])
                    sides.append(parsed["side"])
                    eids.append(parsed["eventId"])

        if page_oldest_ms is not None:
            page_oldest_ns = page_oldest_ms * MS
            oldest_ts_ns = page_oldest_ns if oldest_ts_ns is None else min(oldest_ts_ns, page_oldest_ns)
            if page_oldest_ns <= start:
                exhausted = True
                break
            if after_ms is not None and page_oldest_ms >= after_ms:
                exhausted = True
                break
            after_ms = page_oldest_ms
        else:
            exhausted = True
            break
        if detail_count < 100:
            exhausted = True
            break

    if not times:
        if not exhausted and oldest_ts_ns is not None and start < oldest_ts_ns < end:
            return History(bars.empty_for_kind("liquidations", timeframe=None), None, fetched_start=oldest_ts_ns)
        return History(bars.empty_for_kind("liquidations", timeframe=None), None, "source_has_none")
    t_arr = np.asarray(times, dtype=np.int64)
    order = np.argsort(t_arr, kind="mergesort")
    cols: bars.Columns = {
        "time": t_arr[order],
        "price": np.asarray(prices, dtype=np.float64)[order],
        "size": np.asarray(sizes, dtype=np.float64)[order],
        "notionalUsd": np.asarray(notionals, dtype=np.float64)[order],
        "side": np.asarray(sides, dtype=object)[order],
        "eventId": np.asarray(eids, dtype=object)[order],
    }
    fetched_start = (
        max(start, oldest_ts_ns)
        if (not exhausted and oldest_ts_ns is not None and start < oldest_ts_ns < end)
        else None
    )
    return History(cols, None, fetched_start=fetched_start)


def okx_liquidation_route(data) -> list[tuple[str, dict[str, Any]]]:
    """Parse OKX public WebSocket ``liquidation-orders`` frames (ACK + liquidation details)."""
    import json

    message = json.loads(data)
    ev = message.get("event")
    if ev == "subscribe":
        arg = message.get("arg") or {}
        inst_type = str(arg.get("instType") or "SWAP").upper()
        return [(f"liquidation-orders:{inst_type}", {"type": "subscribed"})]
    if ev == "error":
        msg = str(message.get("msg") or "OKX liquidation subscription error")
        problem = MarketError("source_unavailable", msg, source_id="okx").problem()
        return [("*", {"type": "gap", "problem": problem})]
    if ev is not None or "data" not in message:
        return []
    arg = message.get("arg") or {}
    inst_type = str(arg.get("instType") or "SWAP").upper()
    key = f"liquidation-orders:{inst_type}"
    out: list[tuple[str, dict[str, Any]]] = []
    for item in message.get("data") or ():
        if not isinstance(item, dict):
            continue
        inst_id = str(item.get("instId") or "")
        for det in item.get("details") or ():
            if isinstance(det, dict):
                out.append((key, {"type": "raw_liquidation", "instId": inst_id, "detail": det}))
    return out


def okx_liquidation_pool(egress, url: str = OKX_LIQUIDATIONS_WS_URL) -> stream.WsPool:
    """Thin ``WsPool`` for OKX exchange-wide ``liquidation-orders`` (port 443, ACK-subscribe, allow-silent)."""
    def subscribe(keys: list[str]) -> list[dict[str, Any]]:
        return [{
            "op": "subscribe",
            "args": [{"channel": "liquidation-orders", "instType": k.split(":", 1)[1]} for k in keys],
        }]

    def unsubscribe(keys: list[str]) -> list[dict[str, Any]]:
        return [{
            "op": "unsubscribe",
            "args": [{"channel": "liquidation-orders", "instType": k.split(":", 1)[1]} for k in keys],
        }]

    return stream.WsPool(
        egress,
        "okx",
        url,
        route=okx_liquidation_route,
        subscribe=subscribe,
        unsubscribe=unsubscribe,
        max_streams=10,
        heartbeat=40.0,
        ping="ping",
        ping_interval=20.0,
        pong="pong",
        ack_subscribe=True,
        allow_silent=True,
    )


# ── Multi-exchange ratios (Bybit / Gate / Bitget) & Gate live OI ───────────


def _native_symbol(instrument: dict[str, Any]) -> str:
    native = instrument.get("nativeId")
    if native:
        return str(native)
    return str(instrument["symbol"]).split(":", 1)[0].replace("/", "")


def _contract_size_float(instrument: dict[str, Any] | None) -> float:
    if not instrument:
        return 1.0
    raw = instrument.get("contractSize")
    if raw in (None, ""):
        return 1.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return val if (np.isfinite(val) and val > 0) else 1.0


def _gate_settle(instrument: dict[str, Any]) -> str:
    if instrument.get("contractOrientation") == "inverse":
        return "btc"
    settle = str(instrument.get("settle") or instrument.get("quote") or "USDT").strip().lower()
    return "btc" if settle == "btc" else "usdt"


def _gate_contract(instrument: dict[str, Any]) -> str:
    native = instrument.get("nativeId")
    if native:
        return str(native)
    base = str(instrument.get("base") or "").strip().upper()
    quote = str(instrument.get("quote") or "USDT").strip().upper()
    if base:
        return f"{base}_{quote}"
    return str(instrument["symbol"]).split(":", 1)[0].replace("/", "_")


def _to_ns_timestamp(raw: Any) -> int | None:
    if raw in (None, ""):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(val) or val <= 0:
        return None
    if val >= 10**17:
        return int(val)
    if val >= 10**14:
        return int(val) * 1_000
    if val >= 10**11:
        return int(val) * MS
    return int(round(val * NS))


def parse_bybit_account_ratio_rows(items: list[Any]) -> bars.Columns:
    """Parse Bybit ``/v5/market/account-ratio`` list items: ``ratio = buyRatio / sellRatio``."""
    times: list[int] = []
    ratios: list[float] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ts_ns = _to_ns_timestamp(item.get("timestamp"))
        if ts_ns is None:
            continue
        try:
            buy_r = float(item["buyRatio"])
            sell_r = float(item["sellRatio"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (np.isfinite(buy_r) and np.isfinite(sell_r) and sell_r > 0):
            continue
        times.append(ts_ns)
        ratios.append(buy_r / sell_r)
    if not times:
        return bars.empty(("time", "ratio"))
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "ratio": np.asarray(ratios, dtype=np.float64),
    })


async def fetch_bybit_ratio_history(
    source,
    target: Target,
    kind: str,
    timeframe: str | None,
    start: int,
    end: int,
    *,
    max_pages: int = 20,
) -> History:
    """Fetch Bybit V5 account long/short ratio with cursor pagination (2020-07+)."""
    if kind != "long_short_account_ratio":
        raise MarketError("unsupported", t("Bybit doesn't provide {kind}", kind=kind), source_id="bybit")
    tf = timeframe or "5m"
    api_period = _BYBIT_RATIO_API_PERIOD.get(tf)
    if api_period is None:
        raise MarketError("unsupported", t("Bybit does not provide {tf} {kind}", tf=tf, kind=kind), source_id="bybit")
    inst = target.instrument
    category = "inverse" if inst.get("contractOrientation") == "inverse" else "linear"
    symbol = _native_symbol(inst)
    all_items: list[dict[str, Any]] = []
    cursor: str | None = None
    oldest_ns: int | None = None
    exhausted = False

    for _page in range(max_pages):
        params: dict[str, str] = {
            "category": category,
            "symbol": symbol,
            "period": api_period,
            "limit": "500",
            "startTime": str(max(0, start // MS)),
            "endTime": str(max(0, (end - 1) // MS)),
        }
        if cursor:
            params["cursor"] = cursor
        payload = await source.egress.json("bybit", BYBIT_ACCOUNT_RATIO_URL, params=params, timeout=30)
        if not isinstance(payload, dict):
            exhausted = True
            break
        ret_code = int(payload.get("retCode") or 0)
        if ret_code != 0:
            msg = str(payload.get("retMsg") or "Bybit account-ratio request failed")
            raise MarketError("source_unavailable", t("Bybit: {msg}", msg=msg), source_id="bybit")
        raw_result = payload.get("result")
        result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        items = result.get("list")
        if not isinstance(items, list) or not items:
            exhausted = True
            break
        all_items.extend(items)
        page_ts = [ts for it in items if isinstance(it, dict) and (ts := _to_ns_timestamp(it.get("timestamp"))) is not None]
        if page_ts:
            page_min = min(page_ts)
            oldest_ns = page_min if oldest_ns is None else min(oldest_ns, page_min)
            if page_min <= start:
                exhausted = True
                break
        next_cursor = str(result.get("nextPageCursor") or "").strip()
        if not next_cursor or next_cursor == cursor:
            exhausted = True
            break
        cursor = next_cursor

    cols = bars.window(parse_bybit_account_ratio_rows(all_items), start, end)
    fetched_start = (
        max(start, oldest_ns)
        if (not exhausted and oldest_ns is not None and start < oldest_ns < end)
        else None
    )
    if not bars.length(cols):
        if fetched_start is not None:
            return History(cols, None, fetched_start=fetched_start)
        return History(cols, None, "source_has_none")
    return History(cols, None, fetched_start=fetched_start)


def parse_gate_contract_stats_ratios(kind: str, items: list[Any]) -> bars.Columns:
    """Parse Gate ``futures/{settle}/contract_stats`` rows for any of the 4 ratio kinds."""
    field_name = _GATE_RATIO_FIELD.get(kind)
    if field_name is None:
        return bars.empty(("time", "ratio"))
    times: list[int] = []
    ratios: list[float] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ts_ns = _to_ns_timestamp(item.get("time"))
        raw_val = item.get(field_name)
        if ts_ns is None or raw_val in (None, ""):
            continue
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(val):
            continue
        times.append(ts_ns)
        ratios.append(val)
    if not times:
        return bars.empty(("time", "ratio"))
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "ratio": np.asarray(ratios, dtype=np.float64),
    })


def parse_gate_contract_stats_liquidations(items: list[Any]) -> bars.Columns:
    """Parse Gate ``futures/{settle}/contract_stats`` periodic ``long_liq_usd`` / ``short_liq_usd`` rows."""
    times: list[int] = []
    long_usd: list[float] = []
    short_usd: list[float] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ts_ns = _to_ns_timestamp(item.get("time"))
        if ts_ns is None:
            continue
        l_raw = item.get("long_liq_usd")
        if l_raw in (None, ""):
            l_raw = item.get("long_liq_usd_new")
        s_raw = item.get("short_liq_usd")
        if s_raw in (None, ""):
            s_raw = item.get("short_liq_usd_new")
        if l_raw in (None, "") and s_raw in (None, ""):
            continue
        try:
            lv = float(l_raw) if l_raw not in (None, "") else 0.0
            sv = float(s_raw) if s_raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            continue
        if not (np.isfinite(lv) and np.isfinite(sv)):
            continue
        times.append(ts_ns)
        long_usd.append(max(0.0, lv))
        short_usd.append(max(0.0, sv))
    if not times:
        return bars.empty(bars.LIQUIDATION_PERIODIC_COLUMNS)
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "longUsd": np.asarray(long_usd, dtype=np.float64),
        "shortUsd": np.asarray(short_usd, dtype=np.float64),
    })


async def fetch_gate_contract_stats(
    source,
    target: Target,
    kind: str,
    timeframe: str | None,
    start: int,
    end: int,
) -> History:
    """Fetch Gate ``contract_stats`` for all 4 ratios or 5m..1d periodic ``long_liq_usd``/``short_liq_usd``."""
    tf = timeframe or "5m"
    interval = _GATE_STATS_INTERVAL.get(tf)
    if interval is None:
        raise MarketError("unsupported", t("Gate does not provide {tf} {kind}", tf=tf, kind=kind), source_id="gate")
    step = timeframe_nanoseconds(tf) or OPEN_INTEREST_STEP
    rows_limit = 100
    stop = min(end, start + rows_limit * step)
    if stop <= start:
        empty_cols = (
            bars.empty(bars.LIQUIDATION_PERIODIC_COLUMNS)
            if kind == "liquidations"
            else bars.empty(("time", "ratio"))
        )
        return History(empty_cols, None, "source_has_none")
    inst = target.instrument
    settle = _gate_settle(inst)
    contract = _gate_contract(inst)
    url = f"{GATE_API_BASE}/futures/{settle}/contract_stats"
    params = {
        "contract": contract,
        "interval": interval,
        "from": str(max(0, start // NS)),
        "limit": str(rows_limit),
    }
    payload = await source.egress.json("gate", url, params=params, timeout=30)
    if not isinstance(payload, list) or not payload:
        empty_cols = (
            bars.empty(bars.LIQUIDATION_PERIODIC_COLUMNS)
            if kind == "liquidations"
            else bars.empty(("time", "ratio"))
        )
        return History(empty_cols, stop if stop < end else None, "source_has_none")
    if kind == "liquidations":
        cols = bars.window(parse_gate_contract_stats_liquidations(payload), start, stop)
    else:
        cols = bars.window(parse_gate_contract_stats_ratios(kind, payload), start, stop)
    return History(
        cols,
        stop if stop < end else None,
        None if bars.length(cols) else "source_has_none",
    )


async def fetch_gate_live_oi(source, target: Target) -> dict[str, Any]:
    """Fetch real-time Gate perpetual open interest via ``/futures/{settle}/contracts/{contract}``."""
    inst = target.instrument
    settle = _gate_settle(inst)
    contract = _gate_contract(inst)
    url = f"{GATE_API_BASE}/futures/{settle}/contracts/{contract}"
    payload = await source.egress.json("gate", url, timeout=20)
    if not isinstance(payload, dict) or payload.get("position_size") in (None, ""):
        raise MarketError("no_data", t("Gate returned no open interest for {sym}", sym=contract), source_id="gate")
    try:
        pos_size = float(payload["position_size"])
        quanto_mult = float(payload.get("quanto_multiplier") or _contract_size_float(inst))
        mark_px = float(payload.get("mark_price") or payload.get("last_price") or 0.0)
    except (TypeError, ValueError) as exc:
        raise MarketError("no_data", t("Gate returned unreadable open interest for {sym}", sym=contract), source_id="gate") from exc
    if not (np.isfinite(pos_size) and pos_size >= 0):
        raise MarketError("no_data", t("Gate returned invalid open interest for {sym}", sym=contract), source_id="gate")
    orient = str(inst.get("contractOrientation") or ("inverse" if settle == "btc" else "linear")).strip().lower()
    if orient == "inverse":
        csize = quanto_mult if (np.isfinite(quanto_mult) and quanto_mult > 0) else _contract_size_float(inst)
        oi_usd = pos_size * csize
        oi_coin = (oi_usd / mark_px) if (np.isfinite(mark_px) and mark_px > 0) else None
    else:
        csize = quanto_mult if (np.isfinite(quanto_mult) and quanto_mult > 0) else _contract_size_float(inst)
        oi_coin = pos_size * csize
        oi_usd = (oi_coin * mark_px) if (np.isfinite(mark_px) and mark_px > 0) else None
    ts_ns = now_ns()
    return {
        "time": str(ts_ns),
        "value": crypto_live.text(oi_coin) if oi_coin is not None else None,
        "valueQuote": crypto_live.text(oi_usd) if oi_usd is not None else None,
    }


def parse_bitget_ratio_rows(kind: str, items: list[Any]) -> bars.Columns:
    """Parse Bitget v3 ratio rows or v2 ``taker-buy-sell`` rows (``ratio = buyVolume / sellVolume``)."""
    times: list[int] = []
    ratios: list[float] = []
    field_candidates = _BITGET_RATIO_V3_PATHS[kind][1] if kind in _BITGET_RATIO_V3_PATHS else ()
    for item in items:
        if not isinstance(item, dict):
            continue
        ts_ns = _to_ns_timestamp(item.get("ts") or item.get("timestamp") or item.get("time"))
        if ts_ns is None:
            continue
        ratio_val: float | None = None
        if kind == "taker_volume":
            buy_raw = item.get("buyVolume") if item.get("buyVolume") is not None else item.get("buyVol")
            sell_raw = item.get("sellVolume") if item.get("sellVolume") is not None else item.get("sellVol")
            if buy_raw not in (None, "") and sell_raw not in (None, ""):
                try:
                    bv = float(buy_raw)
                    sv = float(sell_raw)
                    if np.isfinite(bv) and np.isfinite(sv) and sv > 0:
                        ratio_val = bv / sv
                except (TypeError, ValueError):
                    ratio_val = None
        else:
            for fk in field_candidates:
                raw_v = item.get(fk)
                if raw_v not in (None, ""):
                    try:
                        val = float(raw_v)
                        if np.isfinite(val):
                            ratio_val = val
                            break
                    except (TypeError, ValueError):
                        continue
        if ratio_val is None or not np.isfinite(ratio_val):
            continue
        times.append(ts_ns)
        ratios.append(ratio_val)
    if not times:
        return bars.empty(("time", "ratio"))
    return bars.sort_unique({
        "time": np.asarray(times, dtype=np.int64),
        "ratio": np.asarray(ratios, dtype=np.float64),
    })


async def fetch_bitget_ratio_history(
    source,
    target: Target,
    kind: str,
    timeframe: str | None,
    start: int,
    end: int,
) -> History:
    """Fetch Bitget futures long/short ratios (v3) and taker buy/sell ratio (v2), ~90d depth."""
    tf = timeframe or "5m"
    interval = _BITGET_RATIO_INTERVAL.get(tf)
    if interval is None:
        raise MarketError("unsupported", t("Bitget does not provide {tf} {kind}", tf=tf, kind=kind), source_id="bitget")
    step = timeframe_nanoseconds(tf) or OPEN_INTEREST_STEP
    rows_limit = 100
    stop = min(end, start + rows_limit * step)
    if stop <= start:
        return History(bars.empty(("time", "ratio")), None, "source_has_none")

    inst = target.instrument
    category = _bitget_category(inst)
    native = _native_symbol(inst)
    if kind == "taker_volume":
        v2_period = _BITGET_TAKER_V2_PERIOD.get(tf)
        if v2_period is None:
            raise MarketError("unsupported", t("Bitget does not provide {tf} {kind}", tf=tf, kind=kind), source_id="bitget")
        url = BITGET_API_BASE + _BITGET_TAKER_V2_PATH
        params = {
            "productType": category,
            "symbol": native,
            "period": v2_period,
            "startTime": str(max(0, start // MS)),
            "endTime": str(max(0, (stop - 1) // MS)),
            "limit": str(rows_limit),
        }
    elif kind in _BITGET_RATIO_V3_PATHS:
        url = BITGET_API_BASE + _BITGET_RATIO_V3_PATHS[kind][0]
        params = {
            "category": category,
            "symbol": native,
            "interval": interval,
            "startTime": str(max(0, start // MS)),
            "endTime": str(max(0, (stop - 1) // MS)),
            "limit": str(rows_limit),
        }
    else:
        raise MarketError("unsupported", t("Bitget doesn't provide {kind}", kind=kind), source_id="bitget")

    payload = await source.egress.json("bitget", url, params=params, timeout=30)
    if not isinstance(payload, dict):
        return History(bars.empty(("time", "ratio")), stop if stop < end else None, "source_has_none")
    code = str(payload.get("code") or "00000")
    if code != "00000":
        msg = str(payload.get("msg") or "Bitget ratio request failed")
        raise MarketError("source_unavailable", t("Bitget: {msg}", msg=msg), source_id="bitget")
    data = payload.get("data")
    items = data.get("list") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return History(bars.empty(("time", "ratio")), stop if stop < end else None, "source_has_none")
    cols = bars.window(parse_bitget_ratio_rows(kind, items), start, stop)
    return History(
        cols,
        stop if stop < end else None,
        None if bars.length(cols) else "source_has_none",
    )


# ── Binance / Gate / Bybit / Bitget Liquidations (Parsers, REST, WsPool) ───


def parse_binance_liquidation(
    payload: dict[str, Any],
    instrument: dict[str, Any] | None = None,
    *,
    inverse: bool | None = None,
) -> dict[str, Any] | None:
    """Normalize one Binance ``forceOrder`` event (UM or CM).

    - Polarity (ORDER side): ``o.S == "SELL"`` -> ``"long"`` liquidated, ``"BUY"`` -> ``"short"`` liquidated.
    - Prefer ``ap`` (average filled price) over ``p`` and ``z`` (accumulated filled qty) over ``l``/``q``.
    - UM (linear): ``size = qty`` (base coin), ``notionalUsd = size * price``.
    - CM (inverse): ``qty`` is contracts, ``notionalUsd = qty * contractSize``, ``size = notionalUsd / price``.
    """
    if not isinstance(payload, dict):
        return None
    raw_order = payload.get("o")
    order: dict[str, Any] = raw_order if isinstance(raw_order, dict) else payload
    raw_side = str(order.get("S") or "").strip().upper()
    if raw_side == "SELL":
        side = "long"
    elif raw_side == "BUY":
        side = "short"
    else:
        return None

    ts_ns = _to_ns_timestamp(order.get("T") or payload.get("E"))
    if ts_ns is None:
        return None

    price = 0.0
    for pk in ("ap", "p"):
        raw_p = order.get(pk)
        if raw_p not in (None, ""):
            try:
                cand = float(raw_p)
                if np.isfinite(cand) and cand > 0:
                    price = cand
                    break
            except (TypeError, ValueError):
                continue
    qty = 0.0
    for qk in ("z", "l", "q"):
        raw_q = order.get(qk)
        if raw_q not in (None, ""):
            try:
                cand = abs(float(raw_q))
                if np.isfinite(cand) and cand > 0:
                    qty = cand
                    break
            except (TypeError, ValueError):
                continue
    if price <= 0 or qty <= 0:
        return None

    is_inv = (
        inverse
        if inverse is not None
        else bool(instrument and str(instrument.get("contractOrientation") or "").lower() == "inverse")
    )
    if is_inv:
        csize = _contract_size_float(instrument)
        notional_usd = qty * csize
        size_base = notional_usd / price
    else:
        size_base = qty
        notional_usd = size_base * price

    eid = str(order.get("i") or order.get("id") or "").strip()
    return {
        "nativeId": str(order.get("s") or ""),
        "pair": str(order.get("ps") or ""),
        "time": ts_ns,
        "price": price,
        "size": size_base,
        "notionalUsd": notional_usd,
        "side": side,
        "eventId": eid,
    }


def binance_liquidation_route(data) -> list[tuple[str, dict[str, Any]]]:
    """Parse Binance raw ``!forceOrder@arr`` push frames (both direct object and combined stream envelope)."""
    message = json.loads(data)
    if not isinstance(message, dict):
        return []
    raw_data = message.get("data")
    payload: dict[str, Any] = raw_data if ("stream" in message and isinstance(raw_data, dict)) else message
    if payload.get("e") != "forceOrder" or not isinstance(payload.get("o"), dict):
        return []
    order = payload["o"]
    return [(
        "!forceOrder@arr",
        {
            "type": "raw_liquidation",
            "nativeId": str(order.get("s") or ""),
            "pair": str(order.get("ps") or ""),
            "payload": payload,
        },
    )]


def binance_liquidation_pool(
    egress,
    url: str = BINANCE_USDM_LIQ_WS,
    *,
    rotate_after: float = crypto_live.BINANCE_ROTATE,
    heartbeat: float = 60.0,
) -> stream.WsPool:
    """Thin ``WsPool`` for Binance UM/CM ``!forceOrder@arr`` (no ACK frame on raw URL, silent-safe)."""
    return stream.WsPool(
        egress,
        "binance",
        url,
        route=binance_liquidation_route,
        subscribe=lambda _keys: [],
        unsubscribe=lambda _keys: [],
        max_streams=4,
        rotate_after=rotate_after,
        heartbeat=heartbeat,
        ack_subscribe=False,
        allow_silent=True,
    )


async def binance_liquidation_events(pool: stream.WsPool, stream_key: str = "!forceOrder@arr"):
    """Stream Binance ``!forceOrder@arr`` events via ``WsPool`` (silent-no-ACK subscribed handled in pool)."""
    async for event in stream.events(pool, stream_key):
        yield event


def parse_gate_liquidation(item: dict[str, Any], instrument: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Normalize one Gate liquidation record (WS ``public_liquidates`` or REST ``liq_orders``).

    - Polarity (signed size): ``size < 0`` -> ``"long"`` liquidated, ``size > 0`` -> ``"short"`` liquidated.
    - Units: ``size`` is in contracts (e.g. BTC_USDT 1 contract = 0.0001 BTC).
      Linear: ``size_base = abs(size) * contractSize``, ``notionalUsd = size_base * price``.
      Inverse: ``notionalUsd = abs(size) * contractSize``, ``size_base = notionalUsd / price``.
    """
    if not isinstance(item, dict):
        return None
    raw_size = item.get("order_size") if item.get("order_size") is not None else item.get("size")
    raw_px = item.get("fill_price") if item.get("fill_price") not in (None, "") else (
        item.get("price") if item.get("price") not in (None, "") else item.get("order_price")
    )
    ts_ns = _to_ns_timestamp(item.get("time_ms") if item.get("time_ms") is not None else item.get("time"))
    if raw_size in (None, "") or raw_px in (None, "") or ts_ns is None:
        return None
    try:
        signed_sz = float(raw_size)
        price = float(raw_px)
    except (TypeError, ValueError):
        return None
    if not (np.isfinite(signed_sz) and signed_sz != 0 and np.isfinite(price) and price > 0):
        return None

    side = "long" if signed_sz < 0 else "short"
    abs_contracts = abs(signed_sz)
    csize = _contract_size_float(instrument)
    orient = str((instrument or {}).get("contractOrientation") or "linear").strip().lower()
    if orient == "inverse":
        notional_usd = abs_contracts * csize
        size_base = notional_usd / price
    else:
        size_base = abs_contracts * csize
        notional_usd = size_base * price

    eid = str(item.get("id") or "").strip()
    return {
        "nativeId": str(item.get("contract") or ""),
        "time": ts_ns,
        "price": price,
        "size": size_base,
        "notionalUsd": notional_usd,
        "side": side,
        "eventId": eid,
    }


async def fetch_gate_liquidations_history(
    source,
    target: Target,
    start: int,
    end: int,
    *,
    max_pages: int = 10,
) -> History:
    """Fetch recent Gate tick liquidations over REST (``/api/v4/futures/{settle}/liq_orders``) with backward pagination."""
    inst = target.instrument
    settle = _gate_settle(inst)
    contract = _gate_contract(inst)
    url = f"{GATE_API_BASE}/futures/{settle}/liq_orders"
    page_limit = 100
    start_s = max(0, start // NS)
    cur_to_s = max(start_s, (end - 1) // NS if end > 0 else 0)

    times: list[int] = []
    prices: list[float] = []
    sizes: list[float] = []
    notionals: list[float] = []
    sides: list[str] = []
    eids: list[str] = []
    oldest_ns: int | None = None
    exhausted = False

    for _page in range(max_pages):
        params = {
            "contract": contract,
            "from": str(start_s),
            "to": str(cur_to_s),
            "limit": str(page_limit),
        }
        payload = await source.egress.json("gate", url, params=params, timeout=30)
        if not isinstance(payload, list) or not payload:
            exhausted = True
            break
        page_min_ns: int | None = None
        for item in payload:
            parsed = parse_gate_liquidation(item, inst)
            if parsed is None:
                continue
            ts_ns = parsed["time"]
            page_min_ns = ts_ns if page_min_ns is None else min(page_min_ns, ts_ns)
            if start <= ts_ns < end:
                times.append(ts_ns)
                prices.append(parsed["price"])
                sizes.append(parsed["size"])
                notionals.append(parsed["notionalUsd"])
                sides.append(parsed["side"])
                eids.append(parsed["eventId"])
        if page_min_ns is not None:
            oldest_ns = page_min_ns if oldest_ns is None else min(oldest_ns, page_min_ns)
        if len(payload) < page_limit:
            exhausted = True
            break
        if page_min_ns is None or page_min_ns <= start:
            exhausted = True
            break
        page_min_s = page_min_ns // NS
        if page_min_s < cur_to_s:
            # Step to the boundary second (relying on dedupe) so earlier rows in that second are never dropped.
            next_to_s = page_min_s
        else:
            # All 100 rows fell inside cur_to_s: step back 1s to avoid stalling; do not mark partial burst exhausted.
            next_to_s = page_min_s - 1
            if next_to_s < start_s:
                break
        if next_to_s < start_s:
            exhausted = True
            break
        cur_to_s = next_to_s

    fetched_start = (
        max(start, oldest_ns)
        if (not exhausted and oldest_ns is not None and start < oldest_ns < end)
        else None
    )
    if not times:
        if fetched_start is not None:
            return History(bars.empty_for_kind("liquidations", timeframe=None), None, fetched_start=fetched_start)
        return History(bars.empty_for_kind("liquidations", timeframe=None), None, "source_has_none")
    from ..store import _dedupe_ticks

    cols: bars.Columns = _dedupe_ticks(
        {
            "time": np.asarray(times, dtype=np.int64),
            "price": np.asarray(prices, dtype=np.float64),
            "size": np.asarray(sizes, dtype=np.float64),
            "notionalUsd": np.asarray(notionals, dtype=np.float64),
            "side": np.asarray(sides, dtype=object),
            "eventId": np.asarray(eids, dtype=object),
        },
        "liquidations",
    )
    return History(cols, None, fetched_start=fetched_start)


def gate_liquidation_route(data) -> list[tuple[str, dict[str, Any]]]:
    """Parse Gate ``futures.public_liquidates`` frames (ACK, pong, and ``!all`` / per-contract updates)."""
    message = json.loads(data)
    if not isinstance(message, dict):
        return []
    channel = str(message.get("channel") or "")
    if channel == "futures.pong":
        return []
    event = str(message.get("event") or "")
    if event == "subscribe":
        if message.get("error"):
            err = message["error"]
            msg = str(err.get("message") if isinstance(err, dict) else err)
            return [("*", {"type": "gap", "problem": MarketError("source_unavailable", msg, source_id="gate").problem()})]
        return [("*", {"type": "subscribed"})]
    if channel != "futures.public_liquidates" or event != "update":
        return []
    res = message.get("result")
    items = res if isinstance(res, list) else ([res] if isinstance(res, dict) else [])
    out: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        contract = str(item.get("contract") or "")
        ev_payload = {"type": "raw_liquidation", "nativeId": contract, "item": item}
        out.append(("!all", ev_payload))
        if contract:
            out.append((contract, ev_payload))
    return out


def gate_liquidation_pool(egress, url: str = GATE_USDT_WS_URL) -> stream.WsPool:
    """Thin ``WsPool`` for Gate ``futures.public_liquidates`` supporting exchange-wide ``!all``."""
    def subscribe(keys: list[str]) -> list[dict[str, Any]]:
        return [{
            "time": int(time.time()),
            "channel": "futures.public_liquidates",
            "event": "subscribe",
            "payload": list(keys),
        }]

    def unsubscribe(keys: list[str]) -> list[dict[str, Any]]:
        return [{
            "time": int(time.time()),
            "channel": "futures.public_liquidates",
            "event": "unsubscribe",
            "payload": list(keys),
        }]

    return stream.WsPool(
        egress,
        "gate",
        url,
        route=gate_liquidation_route,
        subscribe=subscribe,
        unsubscribe=unsubscribe,
        max_streams=200,
        heartbeat=40.0,
        ping=lambda: {"time": int(time.time()), "channel": "futures.ping"},
        ping_interval=20.0,
        ack_subscribe=True,
        allow_silent=True,
    )


def parse_bybit_liquidation(item: dict[str, Any], instrument: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Normalize one Bybit V5 ``allLiquidation.{symbol}`` record.

    - Polarity (**POSITION side**, live-verified): ``S == "Buy"`` -> ``"long"``, ``S == "Sell"`` -> ``"short"``.
    - Linear: ``v`` is base coin -> ``size = v``, ``notionalUsd = v * p``.
    - Inverse: ``v`` is USD face value -> ``notionalUsd = v``, ``size = v / p``.
    """
    if not isinstance(item, dict):
        return None
    raw_side = str(item.get("S") or item.get("side") or "").strip().lower()
    if raw_side == "buy":
        side = "long"
    elif raw_side == "sell":
        side = "short"
    else:
        return None
    ts_ns = _to_ns_timestamp(item.get("T") if item.get("T") is not None else item.get("updatedTime"))
    raw_v = item.get("v") if item.get("v") is not None else item.get("size")
    raw_p = item.get("p") if item.get("p") is not None else item.get("price")
    if ts_ns is None or raw_v in (None, "") or raw_p in (None, ""):
        return None
    try:
        vol = abs(float(raw_v))
        price = float(raw_p)
    except (TypeError, ValueError):
        return None
    if not (np.isfinite(vol) and vol > 0 and np.isfinite(price) and price > 0):
        return None

    orient = str((instrument or {}).get("contractOrientation") or "linear").strip().lower()
    if orient == "inverse":
        notional_usd = vol
        size_base = vol / price
    else:
        size_base = vol
        notional_usd = vol * price

    eid = str(item.get("id") or "").strip()
    return {
        "nativeId": str(item.get("s") or item.get("symbol") or ""),
        "time": ts_ns,
        "price": price,
        "size": size_base,
        "notionalUsd": notional_usd,
        "side": side,
        "eventId": eid,
    }


def bybit_liquidation_route(data) -> list[tuple[str, dict[str, Any]]]:
    """Parse Bybit V5 ``allLiquidation.{symbol}`` frames (ACK, pong, and liquidation snapshots)."""
    message = json.loads(data)
    if not isinstance(message, dict):
        return []
    op = str(message.get("op") or "").lower()
    if op == "pong" or str(message.get("ret_msg") or "").lower() == "pong":
        return []
    if op == "subscribe":
        if message.get("success") is False:
            msg = str(message.get("ret_msg") or "Bybit liquidation subscription failed")
            return [("*", {"type": "gap", "problem": MarketError("source_unavailable", msg, source_id="bybit").problem()})]
        return [("*", {"type": "subscribed"})]
    topic = str(message.get("topic") or "")
    if not topic.startswith("allLiquidation."):
        return []
    raw_data = message.get("data")
    items = raw_data if isinstance(raw_data, list) else ([raw_data] if isinstance(raw_data, dict) else [])
    return [(topic, {"type": "raw_liquidation", "item": item}) for item in items if isinstance(item, dict)]


def bybit_liquidation_pool(egress, url: str = BYBIT_LINEAR_WS_URL) -> stream.WsPool:
    """Thin ``WsPool`` for Bybit V5 per-symbol ``allLiquidation.{symbol}``."""
    return stream.WsPool(
        egress,
        "bybit",
        url,
        route=bybit_liquidation_route,
        subscribe=lambda keys: [{"op": "subscribe", "args": list(keys)}],
        unsubscribe=lambda keys: [{"op": "unsubscribe", "args": list(keys)}],
        max_streams=200,
        heartbeat=40.0,
        ping=json.dumps({"op": "ping"}),
        ping_interval=20.0,
        ack_subscribe=True,
        allow_silent=True,
    )


def parse_bitget_liquidation(item: dict[str, Any], instrument: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Normalize one Bitget liquidation record (WS v3 ``liquidation`` or REST v3 ``liquidations``).

    - Polarity (**POSITION side**, cross-verified live): ``"buy"`` -> ``"long"``, ``"sell"`` -> ``"short"``.
    - Linear: ``amount``/``size`` is base coin -> ``size = amount``, ``notionalUsd = amount * price``.
    - Inverse: ``amount``/``size`` is contracts -> ``notionalUsd = amount * contractSize``, ``size = notionalUsd / price``.
    """
    if not isinstance(item, dict):
        return None
    raw_side = str(item.get("side") or item.get("posSide") or "").strip().lower()
    if raw_side in ("buy", "long"):
        side = "long"
    elif raw_side in ("sell", "short"):
        side = "short"
    else:
        return None
    ts_ns = _to_ns_timestamp(
        item.get("ts")
        if item.get("ts") is not None
        else (
            item.get("time")
            if item.get("time") is not None
            else (item.get("cTime") if item.get("cTime") is not None else item.get("timestamp"))
        )
    )
    raw_amt = item.get("amount") if item.get("amount") not in (None, "") else item.get("size")
    raw_px = item.get("price") if item.get("price") not in (None, "") else item.get("bkPx")
    if ts_ns is None or raw_amt in (None, "") or raw_px in (None, ""):
        return None
    try:
        amount = abs(float(raw_amt))
        price = float(raw_px)
    except (TypeError, ValueError):
        return None
    if not (np.isfinite(amount) and amount > 0 and np.isfinite(price) and price > 0):
        return None

    orient = str((instrument or {}).get("contractOrientation") or "linear").strip().lower()
    if orient == "inverse":
        csize = _contract_size_float(instrument)
        notional_usd = amount * csize
        size_base = notional_usd / price
    else:
        size_base = amount
        notional_usd = amount * price

    eid = str(item.get("id") or item.get("orderId") or "").strip()
    return {
        "nativeId": str(item.get("symbol") or item.get("instId") or ""),
        "time": ts_ns,
        "price": price,
        "size": size_base,
        "notionalUsd": notional_usd,
        "side": side,
        "eventId": eid,
    }


async def fetch_bitget_liquidations_history(
    source,
    target: Target,
    start: int,
    end: int,
    *,
    max_pages: int = 10,
) -> History:
    """Fetch recent Bitget tick liquidations over REST v3 with cursor pagination."""
    inst = target.instrument
    category = _bitget_category(inst)
    symbol = _native_symbol(inst)

    times: list[int] = []
    prices: list[float] = []
    sizes: list[float] = []
    notionals: list[float] = []
    sides: list[str] = []
    eids: list[str] = []

    cursor: str | None = None
    oldest_ns: int | None = None
    exhausted = False

    for _page in range(max_pages):
        params: dict[str, str] = {
            "category": category,
            "symbol": symbol,
            "limit": "100",
        }
        if cursor:
            params["cursor"] = cursor
        payload = await source.egress.json("bitget", BITGET_LIQUIDATIONS_REST_URL, params=params, timeout=30)
        if not isinstance(payload, dict):
            exhausted = True
            break
        code = str(payload.get("code") or "00000")
        if code != "00000":
            msg = str(payload.get("msg") or "Bitget liquidations request failed")
            raise MarketError("source_unavailable", t("Bitget: {msg}", msg=msg), source_id="bitget")
        data = payload.get("data")
        next_cursor = None
        if isinstance(data, dict):
            items = data.get("list") or []
            next_cursor = str(data.get("cursor") or data.get("endId") or "").strip() or None
        elif isinstance(data, list):
            items = data
        else:
            items = []
        if not items:
            exhausted = True
            break
        page_min_ns: int | None = None
        for item in items:
            parsed = parse_bitget_liquidation(item, inst)
            if parsed is None:
                continue
            ts_ns = parsed["time"]
            page_min_ns = ts_ns if page_min_ns is None else min(page_min_ns, ts_ns)
            if start <= ts_ns < end:
                times.append(ts_ns)
                prices.append(parsed["price"])
                sizes.append(parsed["size"])
                notionals.append(parsed["notionalUsd"])
                sides.append(parsed["side"])
                eids.append(parsed["eventId"])
        if page_min_ns is not None:
            oldest_ns = page_min_ns if oldest_ns is None else min(oldest_ns, page_min_ns)
            if page_min_ns <= start:
                exhausted = True
                break
        if not next_cursor or next_cursor == cursor:
            exhausted = True
            break
        cursor = next_cursor

    if not times:
        if not exhausted:
            # max_pages exhausted before reaching the requested window: NEVER mark [start, end) as source_has_none!
            f_start = max(start, oldest_ns) if (oldest_ns is not None and start < oldest_ns < end) else end
            return History(bars.empty_for_kind("liquidations", timeframe=None), None, fetched_start=f_start)
        return History(bars.empty_for_kind("liquidations", timeframe=None), None, "source_has_none")
    t_arr = np.asarray(times, dtype=np.int64)
    order = np.argsort(t_arr, kind="mergesort")
    cols: bars.Columns = {
        "time": t_arr[order],
        "price": np.asarray(prices, dtype=np.float64)[order],
        "size": np.asarray(sizes, dtype=np.float64)[order],
        "notionalUsd": np.asarray(notionals, dtype=np.float64)[order],
        "side": np.asarray(sides, dtype=object)[order],
        "eventId": np.asarray(eids, dtype=object)[order],
    }
    fetched_start = (
        max(start, oldest_ns)
        if (not exhausted and oldest_ns is not None and start < oldest_ns < end)
        else None
    )
    return History(cols, None, fetched_start=fetched_start)


def bitget_liquidation_route(data) -> list[tuple[str, dict[str, Any]]]:
    """Parse Bitget v3 public WS ``liquidation`` frames (ACK + per-symbol / default events)."""
    if data == "pong":
        return []
    message = json.loads(data)
    if not isinstance(message, dict):
        return []
    ev = message.get("event")
    arg = message.get("arg") or {}
    inst_type = str(arg.get("instType") or "usdt-futures").strip().lower()
    sym = str(arg.get("symbol") or arg.get("instId") or "").strip().upper()
    if ev == "subscribe":
        return [(f"{inst_type}:{sym}" if sym else "*", {"type": "subscribed"})]
    if ev == "error":
        msg = str(message.get("msg") or "Bitget liquidation subscription error")
        return [("*", {"type": "gap", "problem": MarketError("source_unavailable", msg, source_id="bitget").problem()})]
    if ev is not None or "data" not in message:
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for item in (message.get("data") or ()):
        if not isinstance(item, dict):
            continue
        item_sym = sym or str(item.get("symbol") or item.get("instId") or "").strip().upper()
        if not item_sym:
            continue
        out.append((f"{inst_type}:{item_sym}", {"type": "raw_liquidation", "item": item}))
    return out


def bitget_liquidation_pool(egress, url: str = BITGET_PUBLIC_WS_URL) -> stream.WsPool:
    """Thin ``WsPool`` for Bitget v3 ``liquidation`` topic."""
    def subscribe(keys: list[str]) -> list[dict[str, Any]]:
        args = []
        for k in keys:
            inst_type, _, sym = k.partition(":")
            args.append({"instType": inst_type.lower(), "topic": "liquidation", "symbol": sym})
        return [{"op": "subscribe", "args": args}]

    def unsubscribe(keys: list[str]) -> list[dict[str, Any]]:
        args = []
        for k in keys:
            inst_type, _, sym = k.partition(":")
            args.append({"instType": inst_type.lower(), "topic": "liquidation", "symbol": sym})
        return [{"op": "unsubscribe", "args": args}]

    return stream.WsPool(
        egress,
        "bitget",
        url,
        route=bitget_liquidation_route,
        subscribe=subscribe,
        unsubscribe=unsubscribe,
        max_streams=100,
        heartbeat=40.0,
        ping="ping",
        ping_interval=20.0,
        pong="pong",
        ack_subscribe=True,
        allow_silent=True,
    )
