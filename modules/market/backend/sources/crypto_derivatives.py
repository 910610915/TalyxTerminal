"""Crypto derivative history helpers: funding rates, open interest, and Binance ratios.

Extracted from ``sources/crypto.py`` to keep exchange routing and multi-page
derivative history cleanly separated.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import NS, MarketError, now_ns
from ..store import SeriesKey
from . import crypto_live
from .base import History, Target, empty_history, float_column

MS = 1_000_000
OPEN_INTEREST_STEP = 300 * NS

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

OPEN_INTEREST_LIVE = ("binance", "okx", "bybit", "bitget", "htx", "kucoin", "hyperliquid")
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

_BITGET_OI_URL = "https://api.bitget.com/api/v3/market/open-interest-history"
_BITGET_OI_INTERVAL = {"5m": "5m", "15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}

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
    info = item.get("info") if isinstance(item.get("info"), dict) else {}
    if v == "kraken":
        raw = info.get("relativeFundingRate")
        if raw is None:
            raw = item.get("relativeFundingRate")
        if raw is not None:
            return float(raw)
    raw_rate = item.get("fundingRate")
    if raw_rate is None:
        raw_rate = info.get("fundingRate")
    return float(raw_rate)


def extract_funding_interval_hours(venue: str, item: dict[str, Any], *, default: float = 8.0) -> float | None:
    """Extract settlement interval in hours from venue payload metadata, or None to infer from adjacent timestamps."""
    v = venue.strip().lower()
    info = item.get("info") if isinstance(item.get("info"), dict) else {}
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


async def _fetch_bitget_oi_history(source, target: Target, tf: str, start: int, stop: int, rows: int) -> list[dict]:
    inst = target.instrument
    native = inst.get("nativeId") or inst["symbol"].split(":", 1)[0].replace("/", "")
    interval = _BITGET_OI_INTERVAL.get(tf, "5m")
    params = {
        "category": _bitget_category(inst),
        "symbol": native,
        "interval": interval,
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
            oi_raw = entry.get("openInterest") or entry.get("size") or entry.get("amount")
            val_raw = entry.get("openInterestValue") or entry.get("value")
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            ts_raw, oi_raw = entry[0], entry[1]
            val_raw = entry[2] if len(entry) >= 3 else None
        else:
            continue
        if ts_raw is None or (oi_raw is None and val_raw is None):
            continue
        out.append({
            "timestamp": int(ts_raw),
            "openInterestAmount": float(oi_raw) if oi_raw not in (None, "") else None,
            "openInterestValue": float(val_raw) if val_raw not in (None, "") else None,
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
    """Contract open interest history: supports multi-period OKX (5m/1h/1d), full-depth Bybit, and Bitget v3."""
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


async def fetch_binance_ratio_history(source, target: Target, kind: str, start: int, end: int) -> History:
    """Fetch 30-day Binance Futures long/short ratios and taker buy/sell volume ratio over REST."""
    inst = target.instrument
    is_inverse = inst.get("contractOrientation") == "inverse"
    path = (_BINANCE_CM_RATIO_PATHS if is_inverse else _BINANCE_UM_RATIO_PATHS).get(kind)
    if path is None:
        raise MarketError("unsupported", t("Binance doesn't provide {kind}", kind=kind), source_id="binance")
    base_url = "https://dapi.binance.com" if is_inverse else "https://fapi.binance.com"
    native = inst.get("nativeId") or inst["symbol"].split(":", 1)[0].replace("/", "")
    rows_limit = 500
    step = OPEN_INTEREST_STEP
    stop = min(end, start + rows_limit * step)
    if stop <= start:
        return empty_history("source_has_none")
    params: dict[str, str] = {
        "period": "5m",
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
