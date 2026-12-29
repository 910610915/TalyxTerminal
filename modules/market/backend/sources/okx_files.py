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
from ..common import NS, MarketError, now_ns
from ..routing import in_worker, zone_offset
from . import _archive_io, _recent_1s, tick_agg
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


def _iter_okx_trades(fp, instrument: dict, start: int | None = None, end: int | None = None):
    """Yield ``(ts_ns, px, base_sz, side_int)`` from an OKX daily trades ``.zip`` stream."""
    is_inverse = instrument.get("contractOrientation") == "inverse"
    unit_scale = trade_base_size(instrument, 1.0, 1.0)
    with zipfile.ZipFile(fp) as packed:
        name = next(n for n in packed.namelist() if n.endswith(".csv"))
        with packed.open(name) as raw_fp:
            i_side, i_px, i_sz, i_ts = 2, 3, 4, 5
            first_bytes = raw_fp.readline()
            first_fields: list[str] | None = None
            if first_bytes:
                first_row = first_bytes.decode("utf-8", errors="replace").rstrip("\r\n").split(",")
                cols = {c.strip().lower(): i for i, c in enumerate(first_row)}
                if "created_time" in cols or "instrument_name" in cols:
                    i_side, i_px, i_sz, i_ts = cols.get("side", 2), cols.get("price", 3), cols.get("size", 4), cols.get("created_time", 5)
                else:
                    first_fields = first_row
            min_cols = max(i_side, i_px, i_sz, i_ts) + 1

            def _row_iter():
                if first_fields is not None:
                    yield first_fields
                for raw_line in raw_fp:
                    if raw_line:
                        yield raw_line.decode("ascii", errors="replace").rstrip("\r\n").split(",")

            for line in _row_iter():
                if len(line) < min_cols:
                    continue
                try:
                    ts_ns = int(line[i_ts]) * MS
                    if (start is not None and ts_ns < start) or (end is not None and ts_ns >= end):
                        continue
                    px, raw_sz = float(line[i_px]), float(line[i_sz])
                except ValueError:
                    continue
                sz = (raw_sz * unit_scale / px) if (is_inverse and px > 0) else (raw_sz * unit_scale)
                side_raw = line[i_side].strip()
                side_int = 1 if side_raw in ("buy", "BUY", "Buy") else -1 if side_raw in ("sell", "SELL", "Sell") else 0
                yield ts_ns, px, sz, side_int


def parse_okx_trades_zip(
    body: bytes,
    instrument: dict,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse an OKX daily trades ``.zip`` into time-sorted base-unit ``{time, price, size, side}`` arrays."""
    chunks: list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
    bt: list[int] = []
    bp: list[float] = []
    bs: list[float] = []
    bd: list[int] = []
    for ts_ns, px, sz, side_int in _iter_okx_trades(io.BytesIO(body), instrument, start, end):
        bt.append(ts_ns)
        bp.append(px)
        bs.append(sz)
        bd.append(side_int)
        if len(bt) >= _BATCH_ROWS:
            chunks.append((
                np.asarray(bt, dtype=np.int64), np.asarray(bp, dtype=np.float64),
                np.asarray(bs, dtype=np.float64), np.asarray(bd, dtype=np.int8),
            ))
            bt.clear(); bp.clear(); bs.clear(); bd.clear()
    if bt:
        chunks.append((
            np.asarray(bt, dtype=np.int64), np.asarray(bp, dtype=np.float64),
            np.asarray(bs, dtype=np.float64), np.asarray(bd, dtype=np.int8),
        ))
    if not chunks:
        return {
            "time": np.empty(0, dtype=np.int64), "price": np.empty(0, dtype=np.float64),
            "size": np.empty(0, dtype=np.float64), "side": np.empty(0, dtype=np.int8),
        }
    t_arr = chunks[0][0] if len(chunks) == 1 else np.concatenate([c[0] for c in chunks])
    p_arr = chunks[0][1] if len(chunks) == 1 else np.concatenate([c[1] for c in chunks])
    s_arr = chunks[0][2] if len(chunks) == 1 else np.concatenate([c[2] for c in chunks])
    side_arr = chunks[0][3] if len(chunks) == 1 else np.concatenate([c[3] for c in chunks])
    order = np.argsort(t_arr, kind="mergesort")
    return {"time": t_arr[order], "price": p_arr[order], "size": s_arr[order], "side": side_arr[order]}


def parse_okx_trades_zip_to_bars(
    fp,
    instrument: dict,
    step_ns: int = NS,
    *,
    start: int | None = None,
    end: int | None = None,
) -> bars.Columns:
    """Stream-parse an OKX daily trades ``.zip`` directly into ``TradeBarAggregator`` (no raw trades kept in RAM)."""
    agg = tick_agg.TradeBarAggregator(step_ns, start=start, end=end)
    for ts_ns, px, sz, side_int in _iter_okx_trades(fp, instrument, start, end):
        agg.add(ts_ns, px, sz, side_int)
    return agg.finish()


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
        spot_1s = {
            "archives": [archive("day", TRADES_SPOT_START, "P1D", day_zone=ZONE)],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 25_000_000,
            "diskBytesPerDay": 1_800_000,
        }
        swap_1s = {
            "archives": [archive("day", TRADES_SWAP_START, "P1D", day_zone=ZONE)],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 35_000_000,
            "diskBytesPerDay": 1_800_000,
        }
        return [row(spot, "bars", deeper(SPOT_START), live="realtime",
                    live_periods=["1m"], price_bases=["last"]),
                row(spot, "bars", [("1s", "P2D", 86_400, spot_1s)], live="realtime",
                    live_periods=["1s"], price_bases=["last"]),
                row(swap, "bars", deeper(SWAP_START), live="realtime", live_periods=["1m"],
                    price_bases=["last", "mark", "index"]),
                row(swap, "bars", [("1s", "P2D", 86_400, swap_1s)], live="realtime",
                    live_periods=["1s"], price_bases=["last"]),
                row(other, "bars", periods, live="realtime",
                    live_periods=["1m"], price_bases=["last", "mark", "index"]),
                row(spot, "trades", [("1m", "P30D", 100, {"archives": [archive("day", TRADES_SPOT_START, "P1D",
                                                                               day_zone=ZONE)]})],
                    live="realtime"),
                row(swap, "trades", [("1m", "P30D", 100, {"archives": [archive("day", TRADES_SWAP_START, "P1D",
                                                                               day_zone=ZONE)]})],
                    live="realtime"),
                row(other, "trades", [("1m", "P30D", 100)], live="realtime"),
                row(swap, "funding_rate", [("8h", "P90D", 100, {"archives": [archive("month", SWAP_START, "P15D",
                                                                                     day_zone=ZONE)]})],
                    live="realtime"),
                row({**scope, "marketTypes": ["swap", "future"]}, "liquidations", [("1m", "P7D", 100)],
                    live="realtime", granularity="tick"),
                row({**scope, "marketTypes": ["swap", "future"]}, "long_short_account_ratio",
                    [("5m", "P5D", 100), ("1h", "P60D", 100), ("1d", "P1040D", 100)], live="delayed"),
                row({**scope, "marketTypes": ["swap", "future"]}, "top_trader_account_ratio",
                    [("5m", "P5D", 100), ("1h", "P60D", 100), ("1d", "P1040D", 100)], live="delayed"),
                row({**scope, "marketTypes": ["swap", "future"]}, "top_trader_position_ratio",
                    [("5m", "P5D", 100), ("1h", "P60D", 100), ("1d", "P1040D", 100)], live="delayed"),
                row({**scope, "marketTypes": ["swap", "future"]}, "taker_volume",
                    [("5m", "P5D", 100), ("1h", "P60D", 100), ("1d", "P1040D", 100)], live="delayed")]

    async def _history_1s(self, target, basis: str, start: int, end: int, file: tuple[str, int] | None) -> History:
        if file is None:
            now = now_ns()
            is_live_tail = min(end, now) >= now - 60 * NS
            return await _recent_1s.synthesize_recent_1s(
                source_id="okx",
                market=self.source.market,
                target=target,
                basis=basis,
                start=start,
                end=end,
                fetch_trades=lambda req_start, stop: self.source._okx_trades_history(
                    target,
                    req_start,
                    stop,
                    max_pages=10 if is_live_tail else 24,
                    budget_s=2.5 if is_live_tail else 5.0,
                ),
                continuous=True,
            )
        if basis != "last":
            raise MarketError("unsupported", t("OKX 1s bars only support last price"), source_id="okx")
        local_tr = await in_worker(
            tick_agg.local_day_trades,
            self.source.market,
            target.instrument,
            start,
            end,
            environment=target.environment,
        )
        if local_tr is not None:
            cols = await in_worker(tick_agg.aggregate_trades_columns, local_tr, NS, start=start, end=end)
            return History(cols if bars.length(cols) else bars.empty())
        _unit, first = file
        local = datetime.fromtimestamp((first + zone_offset(ZONE)) // NS, UTC)
        inst = target.instrument["nativeId"]
        url = f"{FILES}/trades/daily/{local:%Y%m%d}/{inst}-trades-{local:%Y-%m-%d}.zip"
        cols = await self._stream_trades_zip_to_bars(url, target.instrument, NS, start=start, end=end)
        if cols is None:
            return History(bars.empty(), missing=True)
        if not bars.length(cols):
            return History(bars.empty(), empty_reason="source_has_none")
        return History(cols)

    async def history(self, target, kind: str, timeframe: str | None, basis: str, start: int, end: int,
                      file: tuple[str, int] | None) -> History:
        if kind == "bars" and timeframe == "1s":
            return await self._history_1s(target, basis, start, end, file)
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

    async def _stream_trades_zip_to_bars(
        self, url: str, instrument: dict, step_ns: int, *, start: int, end: int
    ) -> bars.Columns | None:
        root = getattr(self.source.market, "root", None)
        async with _archive_io.stream_url_to_spooled_file(self.egress, "okx", url, root=root) as handle:
            if handle is None:
                return None
            try:
                return await in_worker(parse_okx_trades_zip_to_bars, handle, instrument, step_ns, start=start, end=end)
            except (zipfile.BadZipFile, StopIteration, ValueError, UnicodeDecodeError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("okx file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                    source_id="okx",
                ) from exc

    async def _file(self, url: str) -> list[list[str]] | None:
        status, body, _headers = await self.egress.request("okx", url, accept_status=(404,), timeout=60)
        if status == 404:
            return None
        try:
            return await in_worker(_csv, body)
        except (zipfile.BadZipFile, StopIteration, ValueError, UnicodeDecodeError) as exc:
            raise MarketError("source_unavailable", t("okx file {value} is unreadable: {exc}", value=url.rsplit('/', 1)[-1], exc=exc),
                              source_id="okx") from exc
