"""Gate's public data files (download.gatedata.org): K lines, trades, funding, and hourly order books.

Gate's API gives at most 10,000 bars back (an hour chart reaches about 14 months); its
files hold whole months from 2018 (spot) and 2020 (USDT perpetuals):
``<market>/candlesticks_<1m|5m|1h|1d>/<YYYYMM>/<PAIR>-<YYYYMM>.csv.gz`` with rows
``time (s), volume, close, high, low, open`` (perpetual volume in contracts),
``<market>/deals/<YYYYMM>/<PAIR>-<YYYYMM>.csv.gz`` for historical trades,
``<market>/funding_applies/<YYYYMM>/<PAIR>-<YYYYMM>.csv.gz`` with ``time, rate``, and
``<market>/orderbooks/<YYYYMM>/<PAIR>-<YYYYMMDDHH>.csv.gz`` published hourly.
A month's file appears in the first days of the next month. Spot one- and five-minute
files stop after 2024-03. They are declared as archives; Market's planner asks one
month or day at a time.
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import io
import zlib
from datetime import UTC, datetime, timedelta

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import DAY_NS, NS, MarketError
from ..routing import in_worker
from .base import History, archive, row
from .crypto_live import trade_base_size

FILES = "https://download.gatedata.org"
TIMEFRAMES = ("1m", "5m", "1h", "1d")
SPOT_START = "2018-01-01"
SPOT_SHORT_UNTIL = "2024-04-01"  # spot 1m and 5m files stop after 2024-03
FUTURES_START = "2020-01-01"
_SPOT_SHORT_UNTIL_NS = int(datetime(2024, 4, 1, tzinfo=UTC).timestamp()) * NS
_CHUNK_BYTES = 256 * 1024
_BATCH_ROWS = 65_536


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


def parse_gate_deals_gz(
    body: bytes,
    instrument: dict | None = None,
    *,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse Gate ``deals`` ``.csv.gz`` (spot or futures) into ``{time, price, size, side[, trade_id]}``."""
    from ..microstructure import normalize_timestamp_ns

    is_spot = (instrument or {}).get("marketType") == "spot"
    parts_t: list[np.ndarray] = []
    parts_p: list[np.ndarray] = []
    parts_s: list[np.ndarray] = []
    parts_side: list[np.ndarray] = []
    parts_id: list[np.ndarray] = []
    buf_t: list[int] = []
    buf_p: list[float] = []
    buf_s: list[float] = []
    buf_side: list[int] = []
    buf_id: list[str] = []
    has_ids = False

    def _flush() -> None:
        if not buf_t:
            return
        parts_t.append(np.asarray(buf_t, dtype=np.int64))
        parts_p.append(np.asarray(buf_p, dtype=np.float64))
        parts_s.append(np.asarray(buf_s, dtype=np.float64))
        parts_side.append(np.asarray(buf_side, dtype=np.int8))
        parts_id.append(np.asarray(buf_id, dtype=object))
        buf_t.clear()
        buf_p.clear()
        buf_s.clear()
        buf_side.clear()
        buf_id.clear()

    def _consume(lines) -> None:
        nonlocal has_ids
        idx_ts: int | None = None
        idx_id: int | None = None
        idx_px: int | None = None
        idx_sz: int | None = None
        idx_side: int | None = None
        checked_header = False
        for raw_line in lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            fields = stripped.split(",")
            if not checked_header:
                checked_header = True
                first_low = fields[0].strip().lower()
                if not first_low.lstrip("-").replace(".", "", 1).isdigit():
                    cols = {c.strip().lower(): i for i, c in enumerate(fields)}
                    idx_ts = cols.get("timestamp", cols.get("time", cols.get("create_time", 0)))
                    idx_id = cols.get("dealid", cols.get("id", cols.get("trade_id")))
                    idx_px = cols.get("price", 2 if is_spot else 2)
                    idx_sz = cols.get("amount", cols.get("size", 3 if is_spot else 1))
                    idx_side = cols.get("side")
                    continue
            try:
                if idx_ts is not None:
                    ts_ns = normalize_timestamp_ns(fields[idx_ts])
                    px = float(fields[idx_px]) if idx_px is not None else float(fields[2])
                    raw_sz = float(fields[idx_sz]) if idx_sz is not None else float(fields[1])
                    tid = fields[idx_id].strip() if idx_id is not None and idx_id < len(fields) else ""
                    side_raw = fields[idx_side].strip().lower() if idx_side is not None and idx_side < len(fields) else ""
                elif is_spot or len(fields) >= 5:
                    # Gate spot deals: timestamp,dealid,price,amount,side
                    ts_ns = normalize_timestamp_ns(fields[0])
                    tid = fields[1].strip()
                    px = float(fields[2])
                    raw_sz = float(fields[3])
                    side_raw = fields[4].strip().lower() if len(fields) > 4 else ""
                elif len(fields) >= 4:
                    # Gate futures deals (4-col): timestamp,id,size,price or timestamp,price,size,side
                    ts_ns = normalize_timestamp_ns(fields[0])
                    if fields[3].strip().lower() in ("buy", "sell", "1", "2"):
                        tid = ""
                        px = float(fields[1])
                        raw_sz = float(fields[2])
                        side_raw = fields[3].strip().lower()
                    else:
                        tid = fields[1].strip()
                        raw_sz = float(fields[2])
                        px = float(fields[3])
                        side_raw = ""
                elif len(fields) == 3:
                    # Gate futures deals (3-col): timestamp,size(signed),price
                    ts_ns = normalize_timestamp_ns(fields[0])
                    tid = ""
                    raw_sz = float(fields[1])
                    px = float(fields[2])
                    side_raw = ""
                else:
                    continue
            except (ValueError, IndexError):
                continue
            if start is not None and ts_ns < start:
                continue
            if end is not None and ts_ns >= end:
                continue
            if side_raw in ("buy", "1", "bid", "b"):
                side_int = 1
            elif side_raw in ("sell", "2", "ask", "s"):
                side_int = -1
            elif raw_sz > 0 and not is_spot and not side_raw:
                side_int = 1
            elif raw_sz < 0 and not is_spot and not side_raw:
                side_int = -1
            else:
                side_int = 0
            abs_sz = abs(raw_sz)
            if px <= 0 or abs_sz <= 0:
                continue
            sz = trade_base_size(instrument, abs_sz, px) if instrument is not None else abs_sz
            if tid:
                has_ids = True
            buf_t.append(ts_ns)
            buf_p.append(px)
            buf_s.append(sz)
            buf_side.append(side_int)
            buf_id.append(tid)
            if len(buf_t) >= _BATCH_ROWS:
                _flush()

    if body[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
            _consume(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline=""))
    else:
        _consume(io.StringIO(body.decode("utf-8", errors="replace")))
    _flush()
    if not parts_t:
        return {
            "time": np.empty(0, dtype=np.int64),
            "price": np.empty(0, dtype=np.float64),
            "size": np.empty(0, dtype=np.float64),
            "side": np.empty(0, dtype=np.int8),
        }
    t_arr = parts_t[0] if len(parts_t) == 1 else np.concatenate(parts_t)
    p_arr = parts_p[0] if len(parts_p) == 1 else np.concatenate(parts_p)
    s_arr = parts_s[0] if len(parts_s) == 1 else np.concatenate(parts_s)
    side_arr = parts_side[0] if len(parts_side) == 1 else np.concatenate(parts_side)
    order = np.argsort(t_arr, kind="mergesort")
    out: dict[str, np.ndarray] = {
        "time": t_arr[order],
        "price": p_arr[order],
        "size": s_arr[order],
        "side": side_arr[order],
    }
    if has_ids:
        id_arr = parts_id[0] if len(parts_id) == 1 else np.concatenate(parts_id)
        out["trade_id"] = id_arr[order]
    return out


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
        """Gate's history rows: spot and USDT perpetual K lines, trades, funding, and hourly order books."""
        def deeper(start: str, short_until: str | None) -> list[tuple]:
            return [(tf, depth, rows_, {"archives": [archive(
                "month", start, "P3D", until=short_until if tf in ("1m", "5m") else None)]})
                    if tf in TIMEFRAMES else (tf, depth, rows_, more) for tf, depth, rows_, more in periods]

        spot = {**scope, "marketTypes": ["spot"]}
        swap = {**scope, "marketTypes": ["swap"]}
        other = {**scope, "marketTypes": ["future", "option"]}
        return [
            row(spot, "bars", deeper(SPOT_START, SPOT_SHORT_UNTIL), live="realtime",
                live_periods=["1m"], price_bases=["last"]),
            row(swap, "bars", deeper(FUTURES_START, None), live="realtime", live_periods=["1m"],
                price_bases=["last"]),
            row(swap, "bars", periods, live="none", price_bases=["mark", "index"]),
            row(other, "bars", periods, live="realtime", live_periods=["1m"], price_bases=["last"]),
            row(other, "bars", periods, live="none", price_bases=["mark", "index"]),
            row(spot, "trades", [("1m", "P7D", 1000, {"archives": [archive("month", SPOT_START, "P3D")]})],
                live="realtime"),
            row(swap, "trades", [("1m", "P7D", 1000, {"archives": [archive("month", FUTURES_START, "P3D")]})],
                live="realtime"),
            row(other, "trades", [("1m", "P7D", 1000)], live="realtime"),
            row(swap, "funding_rate",
                [("1h", FUTURES_START, 100, {"archives": [archive("month", FUTURES_START, "P3D")]})],
                live="realtime"),
            row({**scope, "marketTypes": ["spot", "swap"]}, "order_book",
                [("1m", "P0D", 1440, {"archives": [archive("day", FUTURES_START, "P2D")]})],
                live="realtime"),
        ]

    async def history(self, target, kind: str, timeframe: str | None, basis: str, start: int, end: int,
                      file: tuple[str, int] | None) -> History:
        if file is None:
            if kind == "order_book":
                # Gate has no historical order-book REST endpoint; missing/unpublished current-month archives
                # must report missing (allowing planner's publish grace / unavailable) instead of crashing unsupported.
                return History({}, missing=True)
            return await self.source._rest_history("gate", target, kind, timeframe, basis, start, end)
        record = target.instrument
        market = market_of(record)
        if market is None:  # coin-settled perpetuals: Gate keeps files only for USDT ones
            return History(bars.empty(), missing=True)
        if kind == "bars" and market == "spot" and timeframe in ("1m", "5m") and file[1] >= _SPOT_SHORT_UNTIL_NS:
            return History(bars.empty(), missing=True)
        if kind == "trades":
            url = self._url(market, "deals", record, file[1])
            status, body, _headers = await self.egress.request("gate", url, accept_status=(404,), timeout=120)
            if status == 404 or not body:
                return History({}, missing=True)
            try:
                cols = await in_worker(parse_gate_deals_gz, body, record, start=start, end=end)
            except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("gate file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                    source_id="gate",
                ) from exc
            if not len(cols["time"]):
                return History({}, empty_reason="source_has_none")
            return History(cols)
        if kind == "order_book":
            return await self._order_book_hours(market, record, file, start, end)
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

    async def _order_book_hours(
        self,
        market: str,
        record: dict,
        file: tuple[str, int],
        start: int,
        end: int,
    ) -> History:
        """Fetch hourly Gate order-book files ``{nativeId}-{YYYYMMDDHH}.csv.gz`` covering ``[start, end)``."""
        unit, first = file
        unit_end = first + DAY_NS if unit == "day" else end
        lo = max(first, start)
        hi = min(unit_end, end)
        if hi <= lo:
            return History({}, missing=True)
        hour_dt = datetime.fromtimestamp(lo // NS, UTC).replace(minute=0, second=0, microsecond=0)
        end_dt = datetime.fromtimestamp((hi - 1) // NS, UTC).replace(minute=0, second=0, microsecond=0)
        hours: list[datetime] = []
        while hour_dt <= end_dt:
            hours.append(hour_dt)
            hour_dt += timedelta(hours=1)
        sem = asyncio.Semaphore(4)

        async def _one(dt: datetime) -> dict[str, np.ndarray] | None:
            url = self._hourly_url(market, "orderbooks", record, dt)
            async with sem:
                status, body, _headers = await self.egress.request("gate", url, accept_status=(404,), timeout=120)
            if status == 404 or not body:
                return None
            try:
                return await in_worker(parse_gate_orderbook_gz, body)
            except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("gate file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                    source_id="gate",
                ) from exc

        results = await asyncio.gather(*(_one(dt) for dt in hours))
        parts = [cols for cols in results if cols is not None and len(cols["time"]) > 0]
        if not parts:
            return History({}, missing=True)
        t_arr = np.concatenate([p["time"] for p in parts])
        lvl_arr = np.concatenate([p["levels"] for p in parts])
        order = np.argsort(t_arr, kind="mergesort")
        t_arr, lvl_arr = t_arr[order], lvl_arr[order]
        mask = (t_arr >= start) & (t_arr < end)
        if not mask.any():
            return History({}, missing=True)
        return History({"time": t_arr[mask], "levels": lvl_arr[mask]})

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

    def _hourly_url(self, market: str, kind: str, record: dict, dt: datetime) -> str:
        ym = dt.strftime("%Y%m")
        ymdh = dt.strftime("%Y%m%d%H")
        return f"{FILES}/{market}/{kind}/{ym}/{record['nativeId']}-{ymdh}.csv.gz"
