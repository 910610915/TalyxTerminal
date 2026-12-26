"""Sina Finance free A-share daily OHLCV source (``sina``).

Serves raw (unadjusted) daily bars for Shanghai, Shenzhen, and Beijing (``920*.BJ``)
stocks including delisted listings. Volume is in shares; historical turnover is not
provided by this endpoint. Rate-limited strictly to 1 req/s (``concurrency=1, rpm=60``).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from .. import bars, calendars
from ..common import DAY_NS, MarketError, now_ns
from .base import History, Source, Target, coverage, empty_history, row

CALENDAR = "XSHG"
SCOPE = {"markets": ["CN"], "assetClasses": ["equity", "fund", "index"]}
KLINE_URL = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"


def sina_code(code: str) -> str:
    """Convert Market CN code (e.g. ``600519.SH``, ``000001.SZ``, ``920000.BJ``) to Sina spelling."""
    number, _, exchange = code.strip().upper().partition(".")
    ex = exchange.lower()
    if ex not in ("sh", "sz", "bj"):
        raise MarketError("unsupported", t("Unsupported CN code {code} for Sina", code=code), source_id="sina")
    return f"{ex}{number}"


def parse_sina_daily(payload: Any) -> bars.Columns:
    """Parse Sina ``CN_MarketData.getKLineData`` JSON list into raw daily OHLCV columns."""
    if not isinstance(payload, list) or not payload:
        return bars.empty()
    days: list[str] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    volumes: list[float] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        day = str(item.get("day") or "")[:10]
        if len(day) != 10:
            continue
        try:
            o = float(item["open"])
            h = float(item["high"])
            lo = float(item["low"])
            c = float(item["close"])
            v = float(item.get("volume") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        # Drop zero-price placeholder rows (e.g. early NEEQ/BSE 0.000 entries).
        if o <= 0 or h <= 0 or lo <= 0 or c <= 0:
            continue
        days.append(day)
        opens.append(o)
        highs.append(h)
        lows.append(lo)
        closes.append(c)
        volumes.append(v)
    if not days:
        return bars.empty()
    day_arr = np.asarray(days, dtype="datetime64[D]")
    open_ns, close_ns = calendars.daily_times(CALENDAR, day_arr)
    return bars.sort_unique({
        "time": open_ns,
        "close_time": close_ns,
        "open": np.asarray(opens, dtype=np.float64),
        "high": np.asarray(highs, dtype=np.float64),
        "low": np.asarray(lows, dtype=np.float64),
        "close": np.asarray(closes, dtype=np.float64),
        "volume": np.asarray(volumes, dtype=np.float64),
    })


class SinaSource(Source):
    """Default free A-share daily bar source (raw daily OHLCV, 1 req/s)."""

    id = "sina"
    estimated_rows_per_sec = 4_500.0
    descriptor = {
        "name": "Sina Finance",
        "sourceIds": ["sina"],
        "kinds": ["bars"],
        "assetClasses": ["equity", "fund", "index"],
        "credentials": "none",
        "paid": False,
        "supports": ["history"],
    }

    kline_url = KLINE_URL
    min_interval_seconds = 1.0

    def __init__(self, market):
        super().__init__(market)
        self._pace_lock = asyncio.Lock()
        self._last_request = 0.0

    async def describe(self, source_id: str) -> dict:
        return coverage([
            row(SCOPE, "bars", [("1d", "1990-12-19", 10000)], delisted=True, price_bases=["last"]),
        ], concurrency=1, rpm=60)

    async def _paced_json(self, url: str, params: dict[str, Any]) -> Any:
        async with self._pace_lock:
            wait = self.min_interval_seconds - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()
            return await self.egress.json(self.id, url, params=params, timeout=20)

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        if kind != "bars" or timeframe != "1d":
            raise MarketError("unsupported", t("Sina Finance only provides CN daily bars"), source_id=self.id)
        if price_basis != "last":
            raise MarketError("unsupported", t("Sina Finance only provides last price bars"), source_id=self.id)
        now = now_ns()
        stop = min(end, now)
        if stop <= start:
            return empty_history("source_has_none")
        parts: list[bars.Columns] = []
        for code, seg_start, seg_end in target.code_spans(start, stop):
            sym = sina_code(code)
            days_needed = max(60, min(10000, int((now - max(seg_start, 0)) // DAY_NS) + 30))
            payload = await self._paced_json(self.kline_url, {
                "symbol": sym,
                "scale": "240",
                "ma": "no",
                "datalen": str(days_needed),
            })
            cols = parse_sina_daily(payload)
            if bars.length(cols):
                closed_mask = cols["close_time"] <= now
                if not closed_mask.all():
                    cols = {k: v[closed_mask] for k, v in cols.items()}
            windowed = bars.window(cols, seg_start, seg_end)
            if bars.length(windowed):
                parts.append(windowed)
        if not parts:
            return empty_history("source_has_none")
        merged = parts[0] if len(parts) == 1 else bars.sort_unique(bars.concat(parts))
        return History(merged)
