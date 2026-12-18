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

from ..common import NS, MarketError
from ..routing import in_worker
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

    def __init__(self, instrument: dict, *, start: int | None = None, end: int | None = None):
        self.instrument = instrument
        self.spot = instrument.get("marketType") == "spot"
        self.inverse = instrument.get("contractOrientation") == "inverse"
        self.start = start
        self.end = end
        self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        self._fed_any = False
        self._saw_eof = False
        self._pending = b""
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
        self._buf_t.append(ts_ns)
        self._buf_p.append(px)
        self._buf_s.append(sz)
        self._buf_side.append(_parse_side(fields[self._idx_side]))
        if len(self._buf_t) >= _BATCH_ROWS:
            self._flush_batch()

    def _consume_text(self, data: bytes) -> None:
        if not data:
            return
        buf = self._pending + data
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl < 0:
                self._pending = buf[start:]
                return
            self._consume_line(buf[start:nl])
            start = nl + 1

    def feed(self, chunk: bytes) -> None:
        """Feed one compressed gzip chunk and incrementally parse complete lines."""
        data = chunk
        while data:
            self._fed_any = True
            self._saw_eof = False
            out = self._decompressor.decompress(data)
            if out:
                self._consume_text(out)
            if self._decompressor.eof:
                self._saw_eof = True
                leftover = self._decompressor.unused_data
                self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = leftover
            else:
                break

    def finish(self) -> dict[str, np.ndarray]:
        """Flush trailing bytes and return time-sorted ``{time, price, size, side}`` arrays."""
        tail = self._decompressor.flush()
        if tail:
            self._consume_text(tail)
        if self._fed_any and not (self._saw_eof or self._decompressor.eof):
            raise zlib.error("Truncated gzip stream (missing EOF trailer)")
        if self._pending:
            self._consume_line(self._pending)
            self._pending = b""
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
        """Bybit daily trade archives (day-only, UTC+0, falls back to REST if 404)."""
        return [
            row(
                {**scope, "marketTypes": ["spot"]},
                "trades",
                [("1m", "P1D", 1000, {"archives": [archive("day", SPOT_START, "PT2H", day_zone=ZONE)]})],
                live="realtime",
            ),
            row(
                {**scope, "marketTypes": ["swap", "future"]},
                "trades",
                [("1m", "P1D", 1000, {"archives": [archive("day", TRADING_START, "PT2H", day_zone=ZONE)]})],
                live="realtime",
            ),
            row({**scope, "marketTypes": ["option"]}, "trades", live="realtime"),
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
        if file is None or kind != "trades":
            return await self.source._rest_history("bybit", target, kind, timeframe, basis, start, end)
        _unit, first = file
        local = datetime.fromtimestamp(first // NS, UTC)
        inst = target.instrument
        native = inst.get("nativeId") or inst["symbol"].split(":", 1)[0].replace("/", "")
        if inst.get("marketType") == "spot":
            url = f"{FILES}/spot/{native}/{native}_{local:%Y-%m-%d}.csv.gz"
        else:
            url = f"{FILES}/trading/{native}/{native}{local:%Y-%m-%d}.csv.gz"
        parser = BybitTradesParser(inst, start=start, end=end)
        try:
            async with self.egress.stream("bybit", url, accept_status=(404,), timeout=180.0, chunk_size=_CHUNK_BYTES) as (
                status,
                _headers,
                chunks,
            ):
                if status == 404:
                    return History({}, missing=True)
                got_any = False
                async for chunk in chunks:
                    got_any = True
                    await in_worker(parser.feed, chunk)
                if not got_any:
                    return History({}, missing=True)
            cols = await in_worker(parser.finish)
        except (zlib.error, ValueError, UnicodeDecodeError) as exc:
            raise MarketError(
                "source_unavailable",
                t("bybit file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                source_id="bybit",
            ) from exc
        if not len(cols["time"]):
            return History({}, empty_reason="source_has_none")
        return History(cols)
