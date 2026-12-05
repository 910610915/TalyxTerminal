"""OKX's historical data files (static.okx.com, listed at okx.com/historical-data).

One-minute candlesticks of spot pairs (from 2020-01) and perpetual swaps (from 2021-09), a
month or a day per file, and swap funding rates by month:
``candlesticks/<monthly/YYYYMM | daily/YYYYMMDD>/<instId>-candlesticks-<YYYY-MM[-DD]>.zip`` with rows
``instrument_name, open, high, low, close, vol, vol_ccy, vol_quote, open_time (ms), confirm``
(swap volume in contracts, vol_ccy in the base currency) and
``swaprates/monthly/YYYYMM/<instId>-fundingrates-YYYY-MM.zip`` with
``instrument_name, funding_rate, funding_time (ms)``. Days and months are cut at midnight
UTC+8. A day's file was not out 17 hours after the day (checked 2026-11-15) and a month's
within 15 days; declared conservatively, a file later than that falls to the API, which
reaches back to 2018.
"""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import UTC, datetime

import numpy as np
from talyx_sdk.i18n import t

from .. import bars
from ..common import NS, MarketError
from ..routing import in_worker, zone_offset
from .base import History, archive, row
from .crypto_live import trade_base_size

FILES = "https://static.okx.com/cdn/okex/traderecords"
ZONE = "+08:00"
SPOT_START = "2020-01-01"
SWAP_START = "2021-09-01"
TRADES_SPOT_START = "2021-09-01"
TRADES_SWAP_START = "2021-10-01"
MINUTE = 60 * NS
MS = 1_000_000
_BATCH_ROWS = 65_536


def _files(start: str) -> dict:
    return {"archives": [archive("month", start, "P15D", day_zone=ZONE),
                         archive("day", start, "P2D", day_zone=ZONE)]}


def _candles(rows: list[list[str]], spot: bool) -> bars.Columns:
    array = np.asarray([[float(value) for value in line[1:9]] for line in rows], dtype=np.float64).reshape(-1, 8)
    times = array[:, 7].astype(np.int64) * MS
    # Spot vol is in the base currency; a swap's vol counts contracts and vol_ccy is the base (as on the API).
    # Column index 6 (line[7], vol_quote) is quote-currency turnover.
    volume = array[:, 4] if spot else array[:, 5]
    return bars.sort_unique({"time": times, "close_time": times + MINUTE, "open": array[:, 0], "high": array[:, 1],
                             "low": array[:, 2], "close": array[:, 3], "volume": volume, "turnover": array[:, 6]})


def _csv(body: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(body)) as packed:
        text = packed.read(next(name for name in packed.namelist() if name.endswith(".csv"))).decode("utf-8")
    return [line for line in csv.reader(io.StringIO(text)) if line and line[-1] != "" and line[0] != "instrument_name"]


def parse_okx_trades_zip(
    body: bytes,
    instrument: dict,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse an OKX daily trades ``.zip`` into time-sorted base-unit ``{time, price, size, side}`` arrays."""
    is_inverse = instrument.get("contractOrientation") == "inverse"
    # Derive unit multiplier once from the canonical trade_base_size helper so multi-million-row zips stay fast.
    unit_scale = trade_base_size(instrument, 1.0, 1.0)
    parts_t: list[np.ndarray] = []
    parts_p: list[np.ndarray] = []
    parts_s: list[np.ndarray] = []
    parts_side: list[np.ndarray] = []
    buf_t: list[int] = []
    buf_p: list[float] = []
    buf_s: list[float] = []
    buf_side: list[int] = []

    def _flush() -> None:
        if not buf_t:
            return
        parts_t.append(np.asarray(buf_t, dtype=np.int64))
        parts_p.append(np.asarray(buf_p, dtype=np.float64))
        parts_s.append(np.asarray(buf_s, dtype=np.float64))
        parts_side.append(np.asarray(buf_side, dtype=np.int8))
        buf_t.clear()
        buf_p.clear()
        buf_s.clear()
        buf_side.clear()

    with zipfile.ZipFile(io.BytesIO(body)) as packed:
        name = next(n for n in packed.namelist() if n.endswith(".csv"))
        with packed.open(name) as raw_fp:
            i_side, i_px, i_sz, i_ts = 2, 3, 4, 5
            first_bytes = raw_fp.readline()
            first_fields: list[str] | None = None
            if first_bytes:
                first_row = first_bytes.decode("utf-8", errors="replace").rstrip("\r\n").split(",")
                cols = {c.strip().lower(): i for i, c in enumerate(first_row)}
                if "created_time" in cols or "instrument_name" in cols:
                    i_side = cols.get("side", 2)
                    i_px = cols.get("price", 3)
                    i_sz = cols.get("size", 4)
                    i_ts = cols.get("created_time", 5)
                else:
                    first_fields = first_row
            min_cols = max(i_side, i_px, i_sz, i_ts) + 1

            def _handle(line: list[str]) -> None:
                if len(line) < min_cols:
                    return
                try:
                    ts_ns = int(line[i_ts]) * MS
                except ValueError:
                    return
                if start is not None and ts_ns < start:
                    return
                if end is not None and ts_ns >= end:
                    return
                try:
                    px = float(line[i_px])
                    raw_sz = float(line[i_sz])
                except ValueError:
                    return
                sz = (raw_sz * unit_scale / px) if (is_inverse and px > 0) else (raw_sz * unit_scale)
                side_raw = line[i_side].strip()
                side_int = 1 if side_raw in ("buy", "BUY", "Buy") else -1 if side_raw in ("sell", "SELL", "Sell") else 0
                buf_t.append(ts_ns)
                buf_p.append(px)
                buf_s.append(sz)
                buf_side.append(side_int)
                if len(buf_t) >= _BATCH_ROWS:
                    _flush()

            if first_fields is not None:
                _handle(first_fields)
            for raw_line in raw_fp:
                if not raw_line:
                    continue
                _handle(raw_line.decode("ascii", errors="replace").rstrip("\r\n").split(","))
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
    return {
        "time": t_arr[order],
        "price": p_arr[order],
        "size": s_arr[order],
        "side": side_arr[order],
    }


class OkxFiles:
    def __init__(self, source):
        self.source = source
        self.egress = source.egress

    def declare(self, scope: dict, periods: list[tuple]) -> list[dict]:
        """OKX's history rows: one-minute files for spot pairs and perpetual swaps, monthly funding files."""
        def deeper(start: str) -> list[tuple]:
            return [(tf, depth, rows_, {**more, **_files(start)}) if tf == "1m" else (tf, depth, rows_, more)
                    for tf, depth, rows_, more in periods]
        swap = {**scope, "marketTypes": ["swap"]}
        spot = {**scope, "marketTypes": ["spot"]}
        other = {**scope, "marketTypes": ["future", "option"]}
        return [row(spot, "bars", deeper(SPOT_START), live="realtime",
                    live_periods=["1m"], price_bases=["last"]),
                row(swap, "bars", deeper(SWAP_START), live="realtime", live_periods=["1m"],
                    price_bases=["last", "mark", "index"]),
                row(other, "bars", periods, live="realtime",
                    live_periods=["1m"], price_bases=["last", "mark", "index"]),
                row(spot, "trades", [("1m", "P30D", 100, {"archives": [archive("day", TRADES_SPOT_START, "PT2H",
                                                                               day_zone=ZONE)]})],
                    live="realtime"),
                row(swap, "trades", [("1m", "P30D", 100, {"archives": [archive("day", TRADES_SWAP_START, "PT2H",
                                                                               day_zone=ZONE)]})],
                    live="realtime"),
                row(other, "trades", [("1m", "P30D", 100)], live="realtime"),
                row(swap, "funding_rate", [("8h", "P90D", 100, {"archives": [archive("month", SWAP_START, "P15D",
                                                                                     day_zone=ZONE)]})],
                    live="realtime")]

    async def history(self, target, kind: str, timeframe: str | None, basis: str, start: int, end: int,
                      file: tuple[str, int] | None) -> History:
        if file is None:
            return await self.source._rest_history("okx", target, kind, timeframe, basis, start, end)
        unit, first = file
        local = datetime.fromtimestamp((first + zone_offset(ZONE)) // NS, UTC)
        inst = target.instrument["nativeId"]
        if kind == "trades":
            url = f"{FILES}/trades/daily/{local:%Y%m%d}/{inst}-trades-{local:%Y-%m-%d}.zip"
            status, body, _headers = await self.egress.request("okx", url, accept_status=(404,), timeout=120)
            if status == 404 or not body:
                return History({}, missing=True)
            try:
                cols = await in_worker(parse_okx_trades_zip, body, target.instrument, start, end)
            except (zipfile.BadZipFile, StopIteration, ValueError, UnicodeDecodeError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("okx file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                    source_id="okx",
                ) from exc
            if not len(cols["time"]):
                return History({}, empty_reason="source_has_none")
            return History(cols)
        if kind == "funding_rate":
            rows = await self._file(f"{FILES}/swaprates/monthly/{local:%Y%m}/{inst}-fundingrates-{local:%Y-%m}.zip")
            if rows is None:
                return History(bars.empty(), missing=True)
            times = np.asarray([int(line[2]) * MS for line in rows], dtype=np.int64)
            rates = np.asarray([float(line[1]) for line in rows], dtype=np.float64)
            ordered = bars.sort_unique({"time": times, "rate": rates})
            ordered["intervalHours"] = bars.funding_intervals(ordered["time"])
            return History(bars.window(ordered, start, end))
        name = f"monthly/{local:%Y%m}/{inst}-candlesticks-{local:%Y-%m}" if unit == "month" else \
            f"daily/{local:%Y%m%d}/{inst}-candlesticks-{local:%Y-%m-%d}"
        rows = await self._file(f"{FILES}/candlesticks/{name}.zip")
        if rows is None:
            return History(bars.empty(), missing=True)
        # A month of minutes is 44,640 rows of text: read in a worker thread, not on the event loop.
        columns = await in_worker(_candles, rows, target.instrument["marketType"] == "spot")
        return History(bars.window(columns, start, end))

    async def _file(self, url: str) -> list[list[str]] | None:
        status, body, _headers = await self.egress.request("okx", url, accept_status=(404,), timeout=60)
        if status == 404:
            return None
        try:
            return await in_worker(_csv, body)
        except (zipfile.BadZipFile, StopIteration, ValueError, UnicodeDecodeError) as exc:
            raise MarketError("source_unavailable", t("okx file {value} is unreadable: {exc}", value=url.rsplit('/', 1)[-1], exc=exc),
                              source_id="okx") from exc
