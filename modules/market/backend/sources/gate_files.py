"""Gate's monthly data files (download.gatedata.org): K lines and funding beyond the API's reach.

Gate's API gives at most 10,000 bars back (an hour chart reaches about 14 months); its
files hold whole months from 2018 (spot) and 2020 (USDT perpetuals):
``<market>/candlesticks_<1m|5m|1h|1d>/<YYYYMM>/<PAIR>-<YYYYMM>.csv.gz`` with rows
``time (s), volume, close, high, low, open`` (perpetual volume in contracts) and
``<market>/funding_applies/...`` with ``time, rate``. A month's file appears in the first
days of the next month. Spot one- and five-minute files stop after 2024-03. They are
declared as archives; Market's planner asks one month at a time.
"""

from __future__ import annotations

import csv
import gzip
import io
import zlib
from datetime import UTC, datetime

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import NS, MarketError
from ..routing import in_worker
from .base import History, archive, row

FILES = "https://download.gatedata.org"
TIMEFRAMES = ("1m", "5m", "1h", "1d")
SPOT_START = "2018-01-01"
SPOT_SHORT_UNTIL = "2024-04-01"  # spot 1m and 5m files stop after 2024-03
FUTURES_START = "2020-01-01"


def market_of(record: dict) -> str | None:
    if record["marketType"] == "spot":
        return "spot"
    if record["marketType"] == "swap" and record.get("settle") == "USDT":
        return "futures_usdt"
    return None


def _rows(body: bytes) -> list[list[str]]:
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
        reader = csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline=""))
        return [row for row in reader if row and row[0].strip().isdigit()]


def _candles(rows: list[list[str]], step: int, size: float, *, is_spot: bool = False) -> bars.Columns:
    """Gate's columns: time (s), volume (quote turnover for spot; contracts for futures), close, high, low, open."""
    array = np.asarray([[float(v) for v in row[:6]] for row in rows], dtype=np.float64).reshape(-1, 6)
    times = array[:, 0].astype(np.int64) * NS
    close = array[:, 2]
    if is_spot:
        turnover = array[:, 1]
        volume = np.where(close > 0, turnover / close, 0.0)
        return bars.sort_unique({
            "time": times, "close_time": times + step, "open": array[:, 5], "high": array[:, 3],
            "low": array[:, 4], "close": close, "volume": volume, "turnover": turnover,
        })
    return bars.sort_unique({
        "time": times, "close_time": times + step, "open": array[:, 5], "high": array[:, 3],
        "low": array[:, 4], "close": close, "volume": array[:, 1] * size,
    })


def parse_gate_orderbook_gz(body: bytes, *, price_step: float | None = None) -> dict[str, np.ndarray]:
    """Parse Gate full-depth order book ``.csv.gz`` (``timestamp_ms,side,price,amount`` or JSON lines)
    into 1-minute price-binned order-book snapshots (~1–4 MB/day)."""
    import json

    from ..microstructure import _auto_price_step, bin_order_book, normalize_timestamp_ns

    bids: dict[float, float] = {}
    asks: dict[float, float] = {}
    snaps_t: list[int] = []
    snaps_lvl: list[str] = []
    current_minute: int | None = None
    minute_ns = 60 * NS
    resolved_step: float | None = price_step if (price_step is not None and price_step > 0) else None

    def _emit(minute_ts: int) -> None:
        nonlocal resolved_step
        if resolved_step is None:
            sample = list(bids.keys())[:20] + list(asks.keys())[:20]
            resolved_step = _auto_price_step(np.asarray(sample, dtype=np.float64)) if sample else 0.01
        binned = bin_order_book(list(bids.items()), list(asks.items()), resolved_step)
        snaps_t.append(minute_ts)
        snaps_lvl.append(json.dumps(binned, separators=(",", ":")))

    def _consume(lines) -> None:
        nonlocal current_minute
        for raw_line in lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    continue
                ts_val = obj.get("t") if obj.get("t") is not None else obj.get("time")
                if ts_val is None:
                    continue
                try:
                    ts_ns = normalize_timestamp_ns(ts_val)
                except (ValueError, TypeError):
                    continue
                bucket = ts_ns - (ts_ns % minute_ns)
                if current_minute is not None and bucket > current_minute:
                    _emit(current_minute)
                current_minute = bucket
                if isinstance(obj.get("bids"), list):
                    bids.clear()
                    for pair in obj["bids"]:
                        if len(pair) >= 2:
                            px, amt = float(pair[0]), float(pair[1])
                            if amt > 0:
                                bids[px] = amt
                if isinstance(obj.get("asks"), list):
                    asks.clear()
                    for pair in obj["asks"]:
                        if len(pair) >= 2:
                            px, amt = float(pair[0]), float(pair[1])
                            if amt > 0:
                                asks[px] = amt
                continue
            row_line = next(csv.reader([stripped]), [])
            if len(row_line) < 4:
                continue
            if not row_line[0].strip().lstrip("-").replace(".", "", 1).isdigit():
                continue
            try:
                ts_ns = normalize_timestamp_ns(row_line[0])
                side = row_line[1].strip().lower()
                px = float(row_line[2])
                amt = float(row_line[3])
            except (ValueError, TypeError):
                continue
            bucket = ts_ns - (ts_ns % minute_ns)
            if current_minute is not None and bucket > current_minute:
                _emit(current_minute)
            current_minute = bucket
            book = bids if side in ("bid", "bids", "buy", "b") else asks
            if amt <= 0:
                book.pop(px, None)
            else:
                book[px] = amt

    if body[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
            _consume(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline=""))
    else:
        _consume(io.StringIO(body.decode("utf-8", errors="replace")))
    if current_minute is not None:
        _emit(current_minute)
    return {
        "time": np.asarray(snaps_t, dtype=np.int64),
        "levels": np.asarray(snaps_lvl, dtype=object),
    }

class GateFiles:
    def __init__(self, source):
        self.source = source
        self.egress = source.egress

    def declare(self, scope: dict, periods: list[tuple]) -> list[dict]:
        """Gate's history rows: spot and USDT perpetual K lines and funding with its month files."""
        def deeper(start: str, short_until: str | None) -> list[tuple]:
            return [(tf, depth, rows_, {"archives": [archive(
                "month", start, "P3D", until=short_until if tf in ("1m", "5m") else None)]})
                    if tf in TIMEFRAMES else (tf, depth, rows_, more) for tf, depth, rows_, more in periods]
        swap = {**scope, "marketTypes": ["swap"]}
        return [row({**scope, "marketTypes": ["spot"]}, "bars", deeper(SPOT_START, SPOT_SHORT_UNTIL), live="realtime",
                    live_periods=["1m"], price_bases=["last"]),
                row(swap, "bars", deeper(FUTURES_START, None), live="realtime", live_periods=["1m"],
                    price_bases=["last", "mark", "index"]),
                row({**scope, "marketTypes": ["future", "option"]}, "bars", periods, live="realtime",
                    live_periods=["1m"], price_bases=["last", "mark", "index"]),
                row(swap, "funding_rate", [("1h", "P90D", 100, {"archives": [archive("month", FUTURES_START, "P3D")]})],
                    live="realtime"),
                row({**scope, "marketTypes": ["spot", "swap"]}, "order_book",
                    [("1m", "P30D", 1440, {"archives": [archive("month", FUTURES_START, "P3D")]})],
                    live="realtime")]

    async def history(self, target, kind: str, timeframe: str | None, basis: str, start: int, end: int,
                      file: tuple[str, int] | None) -> History:
        if file is None:
            return await self.source._rest_history("gate", target, kind, timeframe, basis, start, end)
        record = target.instrument
        market = market_of(record)
        if market is None:  # coin-settled perpetuals: Gate keeps files only for USDT ones
            return History(bars.empty(), missing=True)
        if kind == "order_book":
            url = self._url(market, "orderbooks", record, file[1])
            status, body, _headers = await self.egress.request("gate", url, accept_status=(404,), timeout=120)
            if status == 404 or not body:
                return History(bars.empty(), missing=True)
            try:
                cols = await in_worker(parse_gate_orderbook_gz, body)
            except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
                raise MarketError("source_unavailable", t("gate file {value} is unreadable: {exc}", value=url.rsplit('/', 1)[-1], exc=exc),
                                  source_id="gate") from exc
            if len(cols["time"]) == 0:
                return History(bars.empty(), missing=True)
            mask = (cols["time"] >= start) & (cols["time"] < end)
            return History({k: v[mask] for k, v in cols.items()})
        if kind == "funding_rate":
            rows = await self._file(self._url("futures_usdt", "funding_applies", record, file[1]))
            if rows is None:
                return History(bars.empty(), missing=True)
            ordered = bars.sort_unique({"time": np.asarray([int(row[0]) * NS for row in rows], dtype=np.int64),
                                        "rate": np.asarray([float(row[1]) for row in rows], dtype=np.float64)})
            ordered["intervalHours"] = bars.funding_intervals(ordered["time"])
            return History(bars.window(ordered, start, end))
        rows = await self._file(self._url(market, f"candlesticks_{timeframe}", record, file[1]))
        if rows is None:
            return History(bars.empty(), missing=True)
        size = float(record.get("contractSize") or 1) if market != "spot" else 1.0
        # A month of minutes is 44,640 rows of text: read in a worker thread, not on the event loop.
        columns = await in_worker(_candles, rows, timeframe_nanoseconds(timeframe), size, is_spot=(market == "spot"))
        return History(bars.window(columns, start, end))

    async def _file(self, url: str) -> list[list[str]] | None:
        status, body, _headers = await self.egress.request("gate", url, accept_status=(404,), timeout=60)
        if status == 404:
            return None
        try:
            return await in_worker(_rows, body)
        except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
            raise MarketError("source_unavailable", t("gate file {value} is unreadable: {exc}", value=url.rsplit('/', 1)[-1], exc=exc),
                              source_id="gate") from exc

    def _url(self, market: str, kind: str, record: dict, month: int) -> str:
        label = datetime.fromtimestamp(month // NS, UTC).strftime("%Y%m")
        return f"{FILES}/{market}/{kind}/{label}/{record['nativeId']}-{label}.csv.gz"
