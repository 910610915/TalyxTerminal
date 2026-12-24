"""Bybit public historical trade files (public.bybit.com).

Daily ``.csv.gz`` archives cut at midnight UTC (``+00:00``), published within ~24h:
- Spot (from 2022-11-01):
  ``https://public.bybit.com/spot/{native}/{native}_{YYYY-MM-DD}.csv.gz``
  Header: ``id,timestamp,price,volume,side,rpi`` (ms timestamp, ``volume`` in base currency).
- Perpetual & delivery contracts (from 2020-03-25):
  ``https://public.bybit.com/trading/{native}/{native}{YYYY-MM-DD}.csv.gz``
  Header: ``timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI``
  where ``timestamp`` is fractional seconds (e.g. ``1796083200.0902``).
  Verified unit semantics on live Bybit files:
  - Linear USDT/USDC contracts: ``homeNotional`` and ``size`` are already in base currency (e.g. BTC).
  - Inverse USD contracts (e.g. ``BTCUSD``): ``size`` and ``homeNotional`` are in USD contracts,
    while ``foreignNotional`` is in base currency (``size / price``).

Volatile-day BTC contract archives can exceed 100 MB compressed (millions of rows), so files are
streamed off the wire in 256 KB chunks, incrementally decompressed with ``zlib.decompressobj``,
filtered to ``[start, end)`` on the fly, and accumulated in bounded NumPy batches.
"""

from __future__ import annotations

import zlib
from datetime import UTC, datetime

import numpy as np
from talyx_sdk.i18n import t

from .. import bars
from ..common import DAY_NS, NS, MarketError
from ..routing import in_worker
from . import _archive_io, _recent_1s, tick_agg
from .base import History, archive, row
from .crypto_live import trade_base_size

FILES = "https://public.bybit.com"
ZONE = "+00:00"
SPOT_START = "2022-11-01"
TRADING_START = "2020-03-25"
MS = 1_000_000
_CHUNK_BYTES = 256 * 1024
_BATCH_ROWS = 65_536


def _parse_bybit_ts_ns(raw: str, *, spot: bool) -> int:
    """Parse Bybit CSV timestamp (ms integer for spot, float seconds for trading) to exact ns."""
    text = raw.strip()
    if "." in text:
        sec_s, _, frac_s = text.partition(".")
        frac_padded = (frac_s + "000000000")[:9]
        return int(sec_s) * NS + int(frac_padded)
    val = int(text)
    if spot or val >= 10**12:
        return val * MS
    return val * NS


def _parse_side(raw: str) -> int:
    low = raw.strip().lower()
    if low == "buy":
        return 1
    if low == "sell":
        return -1
    return 0


class BybitTradesParser:
    """Streaming chunked gzip CSV parser for Bybit spot and trading daily trade archives."""

    def __init__(
        self,
        instrument: dict,
        *,
        start: int | None = None,
        end: int | None = None,
        bar_aggregator: tick_agg.TradeBarAggregator | None = None,
    ):
        self.instrument = instrument
        self.spot = instrument.get("marketType") == "spot"
        self.inverse = instrument.get("contractOrientation") == "inverse"
        self.start = start
        self.end = end
        self._bar_agg = bar_aggregator
        self._streamer = _archive_io.ChunkedGzipLineStreamer(self._consume_line, auto_detect_gzip=False)
        self._header_parsed = False
        self._idx_ts = 1 if self.spot else 0
        self._idx_px = 2 if self.spot else 4
        self._idx_sz = 3 if self.spot else 3
        self._idx_notional: int | None = None
        self._idx_side = 4 if self.spot else 2
        self._min_cols = 5
        self._buf_t: list[int] = []
        self._buf_p: list[float] = []
        self._buf_s: list[float] = []
        self._buf_side: list[int] = []
        self._parts_t: list[np.ndarray] = []
        self._parts_p: list[np.ndarray] = []
        self._parts_s: list[np.ndarray] = []
        self._parts_side: list[np.ndarray] = []

    def _flush_batch(self) -> None:
        if not self._buf_t:
            return
        self._parts_t.append(np.asarray(self._buf_t, dtype=np.int64))
        self._parts_p.append(np.asarray(self._buf_p, dtype=np.float64))
        self._parts_s.append(np.asarray(self._buf_s, dtype=np.float64))
        self._parts_side.append(np.asarray(self._buf_side, dtype=np.int8))
        self._buf_t.clear()
        self._buf_p.clear()
        self._buf_s.clear()
        self._buf_side.clear()

    def _parse_header(self, fields: list[str]) -> bool:
        cols = {name.strip().lower(): i for i, name in enumerate(fields)}
        if "timestamp" not in cols and "price" not in cols:
            return False
        self._idx_ts = cols.get("timestamp", self._idx_ts)
        self._idx_px = cols.get("price", self._idx_px)
        self._idx_side = cols.get("side", self._idx_side)
        if self.spot:
            self._idx_sz = cols.get("volume", cols.get("size", 3))
            self._idx_notional = None
        else:
            self._idx_sz = cols.get("size", 3)
            # Live-verified: linear trading CSV holds base units in homeNotional (and size);
            # inverse trading CSV holds USD contracts in size/homeNotional and base units in foreignNotional.
            if self.inverse:
                self._idx_notional = cols.get("foreignnotional")
            else:
                self._idx_notional = cols.get("homenotional")
        self._min_cols = max(self._idx_ts, self._idx_px, self._idx_sz, self._idx_side) + 1
        return True

    def _consume_line(self, raw_line: bytes) -> None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return
        fields = raw_line.decode("utf-8", errors="replace").split(",")
        if not self._header_parsed:
            self._header_parsed = True
            if self._parse_header(fields):
                return
        if len(fields) < self._min_cols:
            return
        try:
            ts_ns = _parse_bybit_ts_ns(fields[self._idx_ts], spot=self.spot)
        except ValueError:
            return
        if self.start is not None and ts_ns < self.start:
            return
        if self.end is not None and ts_ns >= self.end:
            return
        try:
            px = float(fields[self._idx_px])
            notional_raw = (
                fields[self._idx_notional].strip()
                if self._idx_notional is not None and self._idx_notional < len(fields)
                else ""
            )
            if notional_raw:
                sz = float(notional_raw)
            else:
                raw_sz = float(fields[self._idx_sz])
                sz = trade_base_size(self.instrument, raw_sz, px) if self.inverse else raw_sz
        except ValueError:
            return
        side_int = _parse_side(fields[self._idx_side])
        if self._bar_agg is not None:
            self._bar_agg.add(ts_ns, px, sz, side_int)
            return
        self._buf_t.append(ts_ns)
        self._buf_p.append(px)
        self._buf_s.append(sz)
        self._buf_side.append(side_int)
        if len(self._buf_t) >= _BATCH_ROWS:
            self._flush_batch()

    def feed(self, chunk: bytes) -> None:
        """Feed one compressed gzip chunk and incrementally parse complete lines."""
        self._streamer.feed(chunk)

    def finish_bars(self) -> bars.Columns:
        """Flush trailing bytes and return aggregated bar columns when ``bar_aggregator`` is attached."""
        assert self._bar_agg is not None
        self._streamer.finish()
        return self._bar_agg.finish()

    def finish(self) -> dict[str, np.ndarray]:
        """Flush trailing bytes and return time-sorted ``{time, price, size, side}`` arrays."""
        self._streamer.finish()
        self._flush_batch()
        if not self._parts_t:
            return {
                "time": np.empty(0, dtype=np.int64),
                "price": np.empty(0, dtype=np.float64),
                "size": np.empty(0, dtype=np.float64),
                "side": np.empty(0, dtype=np.int8),
            }
        t_arr = self._parts_t[0] if len(self._parts_t) == 1 else np.concatenate(self._parts_t)
        p_arr = self._parts_p[0] if len(self._parts_p) == 1 else np.concatenate(self._parts_p)
        s_arr = self._parts_s[0] if len(self._parts_s) == 1 else np.concatenate(self._parts_s)
        side_arr = self._parts_side[0] if len(self._parts_side) == 1 else np.concatenate(self._parts_side)
        order = np.argsort(t_arr, kind="mergesort")
        return {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "side": side_arr[order],
        }


def parse_bybit_trades_gz(
    body: bytes,
    instrument: dict,
    *,
    start: int | None = None,
    end: int | None = None,
    chunk_size: int = _CHUNK_BYTES,
) -> dict[str, np.ndarray]:
    """Stream-parse a Bybit ``.csv.gz`` archive buffer in bounded chunks."""
    parser = BybitTradesParser(instrument, start=start, end=end)
    for pos in range(0, len(body), chunk_size):
        parser.feed(body[pos:pos + chunk_size])
    return parser.finish()


class BybitFiles:
    def __init__(self, source):
        self.source = source
        self.egress = source.egress

    def declare(self, scope: dict, periods: list[tuple]) -> list[dict]:
        """Bybit file-backed rows: trade-synthesized 1s daily bar archives and daily trade archives.

        Native 1m..1d REST bars (reaching 2018) are appended by ``CryptoSource.describe`` without duplication.
        """
        spot = {**scope, "marketTypes": ["spot"]}
        swap_future = {**scope, "marketTypes": ["swap", "future"]}
        option = {**scope, "marketTypes": ["option"]}
        spot_1s = {
            "archives": [archive("day", SPOT_START, "P1D", day_zone=ZONE)],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 40_000_000,
            "diskBytesPerDay": 1_800_000,
        }
        trading_1s = {
            "archives": [archive("day", TRADING_START, "P1D", day_zone=ZONE)],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 140_000_000,
            "diskBytesPerDay": 1_800_000,
        }
        return [
            row(spot, "bars", [("1s", "P2D", 86_400, spot_1s)], live="realtime", live_periods=["1s"], price_bases=["last"]),
            row(swap_future, "bars", [("1s", "P2D", 86_400, trading_1s)],
                live="realtime", live_periods=["1s"], price_bases=["last"]),
            row(
                spot,
                "trades",
                [("1m", "P1D", 1000, {"archives": [archive("day", SPOT_START, "P1D", day_zone=ZONE)]})],
                live="realtime",
            ),
            row(
                swap_future,
                "trades",
                [("1m", "P1D", 1000, {"archives": [archive("day", TRADING_START, "P1D", day_zone=ZONE)]})],
                live="realtime",
            ),
            row(option, "trades", live="realtime"),
        ]

    async def history(
        self,
        target,
        kind: str,
        timeframe: str | None,
        basis: str,
        start: int,
        end: int,
        file: tuple[str, int] | None,
    ) -> History:
        if kind == "bars" and timeframe == "1s":
            if file is None:
                def _bybit_limit_problem(_req_start: int, stop: int, now: int) -> tuple[int, dict]:
                    retry_at = max(now + 1800 * NS, ((stop // DAY_NS) + 1) * DAY_NS + 2 * 3600 * NS)
                    prob = MarketError(
                        "no_data",
                        t("Bybit only provides the latest ~1,000 trades for today's 1s chart. Use Go to date for yesterday's archive or switch to 1m."),
                        source_id="bybit",
                        retry_at=retry_at,
                        details={"reason": "api_recent_only"},
                    ).problem()
                    return retry_at, prob

                return await _recent_1s.synthesize_recent_1s(
                    source_id="bybit",
                    market=self.source.market,
                    target=target,
                    basis=basis,
                    start=start,
                    end=end,
                    fetch_trades=lambda req_start, stop: self.source._trades_history("bybit", target, req_start, stop),
                    continuous=False,
                    unavailable_problem_fn=_bybit_limit_problem,
                )
            if basis != "last":
                raise MarketError("unsupported", t("Bybit 1s bars only support last price"), source_id="bybit")
            inst = target.instrument
            local_tr = await in_worker(
                tick_agg.local_day_trades,
                self.source.market,
                inst,
                start,
                end,
                environment=target.environment,
            )
            if local_tr is not None:
                cols = await in_worker(tick_agg.aggregate_trades_columns, local_tr, NS, start=start, end=end)
                return History(cols if bars.length(cols) else bars.empty())
            return await self._stream_day_file(inst, file, start, end, synthesize_1s=True)
        if file is None or kind != "trades":
            return await self.source._rest_history("bybit", target, kind, timeframe, basis, start, end)
        return await self._stream_day_file(target.instrument, file, start, end, synthesize_1s=False)

    async def _stream_day_file(
        self,
        inst: dict,
        file: tuple[str, int],
        start: int,
        end: int,
        *,
        synthesize_1s: bool,
    ) -> History:
        _unit, first = file
        local = datetime.fromtimestamp(first // NS, UTC)
        native = inst.get("nativeId") or inst["symbol"].split(":", 1)[0].replace("/", "")
        if inst.get("marketType") == "spot":
            url = f"{FILES}/spot/{native}/{native}_{local:%Y-%m-%d}.csv.gz"
        else:
            url = f"{FILES}/trading/{native}/{native}{local:%Y-%m-%d}.csv.gz"
        agg = tick_agg.TradeBarAggregator(NS, start=start, end=end) if synthesize_1s else None
        parser = BybitTradesParser(inst, start=start, end=end, bar_aggregator=agg)
        empty_out = bars.empty() if synthesize_1s else {}
        try:
            found = await _archive_io.stream_url_chunks(
                self.egress,
                "bybit",
                url,
                lambda chunk: in_worker(parser.feed, chunk),
                timeout=180.0,
                fallback_timeout=180.0,
                chunk_size=_CHUNK_BYTES,
            )
            if not found:
                return History(empty_out, missing=True)
            cols = await in_worker(parser.finish_bars if synthesize_1s else parser.finish)
        except (zlib.error, ValueError, UnicodeDecodeError) as exc:
            raise MarketError(
                "source_unavailable",
                t("bybit file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                source_id="bybit",
            ) from exc
        if not len(cols["time"]):
            return History(empty_out, empty_reason="source_has_none")
        return History(cols)
