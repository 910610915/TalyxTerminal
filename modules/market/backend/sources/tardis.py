"""Tardis.dev historical crypto trades and incremental L2 order-book source (``tardis``).

Key operational facts:
- The 1st day of every month is publicly accessible without an API key; other dates require
  an optional Tardis API key (``Authorization: Bearer <key>``).
- Tardis CDN returns HTTP 404 to ``HEAD`` requests — ALWAYS use streaming ``GET`` (never ``HEAD``).
- ``trades`` CSV columns: ``exchange,symbol,timestamp,local_timestamp,id,side,price,amount``
  where ``timestamp`` is epoch microseconds (converted to nanoseconds via ``* 1000``).
- ``incremental_book_L2`` CSV columns: ``exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount``.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import zipfile
import zlib
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from ..common import NS, MarketError
from ..microstructure import bin_order_book, normalize_timestamp_ns, normalize_trade_side
from ..routing import in_worker
from . import _archive_io
from .base import History, Source, Target, coverage, empty_history, row
from .crypto_live import trade_base_size

BASE_URL = "https://datasets.tardis.dev/v1"
_CHUNK_BYTES = 256 * 1024
_BATCH_ROWS = 65_536

# Mapping from Market (venueId, marketType, contractOrientation) to Tardis exchange slug.
TARDIS_EXCHANGES = {
    ("binance", "spot", "none"): "binance",
    ("binance", "swap", "linear"): "binance-futures",
    ("binance", "future", "linear"): "binance-futures",
    ("binance", "swap", "inverse"): "binance-delivery",
    ("okx", "spot", "none"): "okex",
    ("okx", "swap", "linear"): "okex-swap",
    ("okx", "swap", "inverse"): "okex-swap",
    ("bybit", "spot", "none"): "bybit-spot",
    ("bybit", "swap", "linear"): "bybit",
    ("bybit", "swap", "inverse"): "bybit",
    ("coinbase", "spot", "none"): "coinbase",
    ("deribit", "swap", "inverse"): "deribit",
    ("deribit", "future", "inverse"): "deribit",
    ("gate", "spot", "none"): "gate-io",
    ("gate", "swap", "linear"): "gate-io-futures",
    ("gate", "swap", "inverse"): "gate-io-futures",
    ("kraken", "spot", "none"): "kraken",
    ("bitget", "spot", "none"): "bitget",
    ("bitget", "swap", "linear"): "bitget-futures",
    ("kucoin", "spot", "none"): "kucoin",
    ("htx", "spot", "none"): "huobi",
    ("htx", "swap", "linear"): "huobi-dm-linear-swap",
}


def tardis_exchange_of(instrument: dict) -> str | None:
    key = (
        instrument.get("venueId", "").lower(),
        instrument.get("marketType", "spot").lower(),
        instrument.get("contractOrientation", "none").lower(),
    )
    return TARDIS_EXCHANGES.get(key)


def tardis_symbol_of(instrument: dict) -> str:
    native = instrument.get("nativeId")
    if native:
        return str(native)
    return instrument["symbol"].split(":", 1)[0].replace("/", "")


class TardisTradesStreamParser:
    """Streaming chunked gzip/CSV parser for Tardis ``trades`` archives with bounded NumPy batches."""

    def __init__(
        self,
        *,
        instrument: dict | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> None:
        self.instrument = instrument
        self.start = start
        self.end = end
        self._streamer = _archive_io.ChunkedGzipLineStreamer(self._consume_line, auto_detect_gzip=True)
        self._header_parsed = False
        self._i_ts = 2
        self._i_side = 5
        self._i_px = 6
        self._i_amt = 7
        self._min_cols = 8
        self._buf_t: list[int] = []
        self._buf_p: list[float] = []
        self._buf_s: list[float] = []
        self._buf_side: list[int] = []
        self._parts_t: list[np.ndarray] = []
        self._parts_p: list[np.ndarray] = []
        self._parts_s: list[np.ndarray] = []
        self._parts_side: list[np.ndarray] = []

    def _flush(self) -> None:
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

    def _consume_line(self, raw_line: bytes) -> None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return
        fields = raw_line.decode("utf-8", errors="replace").split(",")
        if not self._header_parsed:
            self._header_parsed = True
            cols = {name.strip().lower(): i for i, name in enumerate(fields)}
            if "timestamp" in cols or "price" in cols:
                self._i_ts = cols.get("timestamp", 2)
                self._i_side = cols.get("side", 5)
                self._i_px = cols.get("price", 6)
                self._i_amt = cols.get("amount", 7)
                self._min_cols = max(self._i_ts, self._i_side, self._i_px, self._i_amt) + 1
                return
        if len(fields) < self._min_cols:
            return
        try:
            ts_ns = normalize_timestamp_ns(fields[self._i_ts])
        except (ValueError, TypeError):
            return
        if self.start is not None and ts_ns < self.start:
            return
        if self.end is not None and ts_ns >= self.end:
            return
        try:
            px = float(fields[self._i_px])
            raw_sz = float(fields[self._i_amt])
        except (ValueError, TypeError):
            return
        sz = trade_base_size(self.instrument, raw_sz, px) if self.instrument is not None else raw_sz
        # Tardis already normalizes aggressor side to "buy"/"sell" (even for Coinbase).
        side_int, _ = normalize_trade_side("tardis", fields[self._i_side])
        self._buf_t.append(ts_ns)
        self._buf_p.append(px)
        self._buf_s.append(sz)
        self._buf_side.append(side_int)
        if len(self._buf_t) >= _BATCH_ROWS:
            self._flush()

    def feed(self, chunk: bytes) -> None:
        self._streamer.feed(chunk)

    def finish(self) -> dict[str, np.ndarray]:
        self._streamer.finish()
        self._flush()
        if not self._parts_t:
            return {
                "time": np.empty(0, np.int64),
                "price": np.empty(0, np.float64),
                "size": np.empty(0, np.float64),
                "side": np.empty(0, np.int8),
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


def parse_tardis_trades_csv(
    body: bytes,
    *,
    venue: str = "tardis",
    instrument: dict | None = None,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse Tardis ``trades`` ``.csv.gz`` (or raw CSV) bytes into ``{time, price, size, side}`` arrays."""
    parser = TardisTradesStreamParser(instrument=instrument, start=start, end=end)
    for pos in range(0, len(body), _CHUNK_BYTES):
        parser.feed(body[pos:pos + _CHUNK_BYTES])
    return parser.finish()


def parse_binance_agg_trades_csv(
    body: bytes,
    *,
    start: int | None = None,
    end: int | None = None,
    instrument: dict | None = None,
) -> dict[str, np.ndarray]:
    """Parse Binance ``aggTrades`` ``.zip`` or raw CSV into ``{time, price, size, side}`` arrays.

    Columns: ``agg_trade_id, price, quantity, first_trade_id, last_trade_id, transact_time, is_buyer_maker[, is_best_match]``.
    Handles both pre-2025 ms and 2025+ µs timestamps automatically, streams zip entries line by line,
    and converts contract quantities to base currency when ``instrument`` is provided.
    """
    from .crypto_live import trade_base_size

    parts_t: list[np.ndarray] = []
    parts_p: list[np.ndarray] = []
    parts_s: list[np.ndarray] = []
    parts_side: list[np.ndarray] = []
    buf_t: list[int] = []
    buf_p: list[float] = []
    buf_s: list[float] = []
    buf_side: list[int] = []
    batch_rows = 65_536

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

    def _consume(reader) -> None:
        for line in reader:
            if len(line) < 7:
                continue
            if line[0].strip().lower() in ("agg_trade_id", "id"):
                continue
            try:
                ts_ns = normalize_timestamp_ns(line[5])
            except (ValueError, TypeError):
                continue
            if start is not None and ts_ns < start:
                continue
            if end is not None and ts_ns >= end:
                continue
            try:
                px = float(line[1])
                raw_sz = float(line[2])
            except (ValueError, TypeError):
                continue
            sz = trade_base_size(instrument, raw_sz, px) if instrument is not None else raw_sz
            ibm = line[6].strip().lower() in ("true", "1")
            side_int, _ = normalize_trade_side("binance", is_buyer_maker=ibm)
            buf_t.append(ts_ns)
            buf_p.append(px)
            buf_s.append(sz)
            buf_side.append(side_int)
            if len(buf_t) >= batch_rows:
                _flush()

    if body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            name = next(n for n in zf.namelist() if n.endswith(".csv"))
            with zf.open(name) as raw_fp:
                _consume(csv.reader(io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace", newline="")))
    elif body[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
            _consume(csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline="")))
    else:
        _consume(csv.reader(io.StringIO(body.decode("utf-8", errors="replace"))))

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


class TardisBookStreamParser:
    """Streaming chunked gzip/CSV parser replaying Tardis ``incremental_book_L2`` into 1-minute snapshots."""

    def __init__(self, *, price_step: float | None = None, start: int | None = None, end: int | None = None) -> None:
        self.start = start
        self.end = end
        self._bids: dict[float, float] = {}
        self._asks: dict[float, float] = {}
        self._snaps_t: list[int] = []
        self._snaps_lvl: list[str] = []
        self._current_minute: int | None = None
        self._minute_ns = 60 * NS
        self._resolved_step: float | None = price_step if (price_step is not None and price_step > 0) else None
        self._prev_is_snap = False
        self._header_parsed = False
        self._streamer = _archive_io.ChunkedGzipLineStreamer(self._consume_line, auto_detect_gzip=True)

    def _emit(self, minute_ts: int) -> None:
        from ..microstructure import _auto_price_step

        if self.start is not None and minute_ts < self.start:
            return
        if self.end is not None and minute_ts >= self.end:
            return
        if self._resolved_step is None:
            sample = list(self._bids.keys())[:20] + list(self._asks.keys())[:20]
            self._resolved_step = _auto_price_step(np.asarray(sample, dtype=np.float64)) if sample else 0.01
        binned = bin_order_book(list(self._bids.items()), list(self._asks.items()), self._resolved_step)
        self._snaps_t.append(minute_ts)
        self._snaps_lvl.append(json.dumps(binned, separators=(",", ":")))

    def _consume_line(self, raw_line: bytes) -> None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return
        line = raw_line.decode("utf-8", errors="replace").split(",")
        if not self._header_parsed:
            self._header_parsed = True
            if line and line[0].strip().lower() == "exchange":
                return
        if len(line) < 8:
            return
        try:
            ts_ns = normalize_timestamp_ns(line[2])
            is_snap = line[4].strip().lower() == "true"
            side = line[5].strip().lower()
            px = float(line[6])
            amt = float(line[7])
        except (ValueError, TypeError):
            return
        bucket = ts_ns - (ts_ns % self._minute_ns)
        if self._current_minute is not None and bucket > self._current_minute:
            self._emit(self._current_minute)
        self._current_minute = bucket
        if is_snap and not self._prev_is_snap:
            self._bids.clear()
            self._asks.clear()
        self._prev_is_snap = is_snap
        book = self._bids if side == "bid" else self._asks
        if amt <= 0:
            book.pop(px, None)
        else:
            book[px] = amt

    def feed(self, chunk: bytes) -> None:
        self._streamer.feed(chunk)

    def finish(self) -> dict[str, np.ndarray]:
        self._streamer.finish()
        if self._current_minute is not None:
            self._emit(self._current_minute)
        return {
            "time": np.asarray(self._snaps_t, dtype=np.int64),
            "levels": np.asarray(self._snaps_lvl, dtype=object),
        }


def parse_tardis_incremental_book_l2(body: bytes, *, price_step: float | None = None) -> dict[str, np.ndarray]:
    """Stream-replay Tardis ``incremental_book_L2`` ``.csv.gz`` into 1-minute price-binned order-book snapshots."""
    parser = TardisBookStreamParser(price_step=price_step)
    for pos in range(0, len(body), _CHUNK_BYTES):
        parser.feed(body[pos:pos + _CHUNK_BYTES])
    return parser.finish()


_TARDIS_CONTRACT_AMOUNT_EXCHANGES = frozenset({"okex-swap", "okex-futures", "gate-io-futures", "binance-delivery"})


def _tardis_liquidation_size_notional(
    ex_slug: str,
    raw_amount: float,
    price: float,
    instrument: dict | None,
) -> tuple[float, float]:
    """Convert Tardis ``liquidations`` CSV ``amount`` into ``(base_size, notional_usd)``.

    CRITICAL live-verified unit fix: Tardis ``okex-swap`` reports ``amount`` in **contracts**
    (e.g. BTC-USDT-SWAP 1 contract = 0.01 BTC), NOT base coin; ``binance-futures`` and ``bybit``
    report base coin directly.
    """
    amt = abs(float(raw_amount))
    px = float(price)
    ex = (ex_slug or "").strip().lower()
    orient = str((instrument or {}).get("contractOrientation") or "linear").strip().lower()
    raw_cs = (instrument or {}).get("contractSize")
    csize: float | None = None
    if raw_cs not in (None, ""):
        try:
            parsed_cs = float(raw_cs)
            if np.isfinite(parsed_cs) and parsed_cs > 0:
                csize = parsed_cs
        except (TypeError, ValueError):
            csize = None

    if ex == "deribit":
        notional_usd = amt
        size_base = amt / px if px > 0 else 0.0
        return size_base, notional_usd
    if ex in _TARDIS_CONTRACT_AMOUNT_EXCHANGES:
        if csize is None:
            raise MarketError(
                "invalid_input",
                t("Missing contractSize for {exchange} liquidation conversion", exchange=ex),
                source_id="tardis",
            )
        if orient == "inverse" or ex == "binance-delivery":
            notional_usd = amt * csize
            size_base = notional_usd / px if px > 0 else 0.0
            return size_base, notional_usd
        size_base = amt * csize
        return size_base, size_base * px
    if orient == "inverse":
        if csize is None:
            csize = 1.0
        notional_usd = amt * csize
        size_base = notional_usd / px if px > 0 else 0.0
        return size_base, notional_usd
    return amt, amt * px


class TardisLiquidationsStreamParser:
    """Streaming chunked gzip/CSV parser for Tardis ``liquidations`` archives.

    Tardis normalizes ALL venues (including Bybit) to order-side polarity:
    ``side == "sell"`` -> ``"long"`` liquidated, ``side == "buy"`` -> ``"short"`` liquidated.
    """

    def __init__(
        self,
        *,
        instrument: dict | None = None,
        exchange: str | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> None:
        self.instrument = instrument
        self.exchange = exchange or (tardis_exchange_of(instrument) if instrument else None) or ""
        self.start = start
        self.end = end
        self._streamer = _archive_io.ChunkedGzipLineStreamer(self._consume_line, auto_detect_gzip=True)
        self._header_parsed = False
        self._i_ex = 0
        self._i_ts = 2
        self._i_id = 4
        self._i_side = 5
        self._i_px = 6
        self._i_amt = 7
        self._min_cols = 8
        self._buf_t: list[int] = []
        self._buf_p: list[float] = []
        self._buf_s: list[float] = []
        self._buf_n: list[float] = []
        self._buf_side: list[str] = []
        self._buf_id: list[str] = []
        self._parts_t: list[np.ndarray] = []
        self._parts_p: list[np.ndarray] = []
        self._parts_s: list[np.ndarray] = []
        self._parts_n: list[np.ndarray] = []
        self._parts_side: list[np.ndarray] = []
        self._parts_id: list[np.ndarray] = []

    def _flush(self) -> None:
        if not self._buf_t:
            return
        self._parts_t.append(np.asarray(self._buf_t, dtype=np.int64))
        self._parts_p.append(np.asarray(self._buf_p, dtype=np.float64))
        self._parts_s.append(np.asarray(self._buf_s, dtype=np.float64))
        self._parts_n.append(np.asarray(self._buf_n, dtype=np.float64))
        self._parts_side.append(np.asarray(self._buf_side, dtype=object))
        self._parts_id.append(np.asarray(self._buf_id, dtype=object))
        self._buf_t.clear()
        self._buf_p.clear()
        self._buf_s.clear()
        self._buf_n.clear()
        self._buf_side.clear()
        self._buf_id.clear()

    def _consume_line(self, raw_line: bytes) -> None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            return
        fields = raw_line.decode("utf-8", errors="replace").split(",")
        if not self._header_parsed:
            self._header_parsed = True
            cols = {name.strip().lower(): i for i, name in enumerate(fields)}
            if "timestamp" in cols or "price" in cols:
                self._i_ex = cols.get("exchange", 0)
                self._i_ts = cols.get("timestamp", 2)
                self._i_id = cols.get("id", 4)
                self._i_side = cols.get("side", 5)
                self._i_px = cols.get("price", 6)
                self._i_amt = cols.get("amount", 7)
                self._min_cols = max(self._i_ts, self._i_side, self._i_px, self._i_amt) + 1
                return
        if len(fields) < self._min_cols:
            return
        try:
            ts_ns = normalize_timestamp_ns(fields[self._i_ts])
        except (ValueError, TypeError):
            return
        if self.start is not None and ts_ns < self.start:
            return
        if self.end is not None and ts_ns >= self.end:
            return
        raw_side = fields[self._i_side].strip().lower()
        if raw_side == "sell":
            pos_side = "long"
        elif raw_side == "buy":
            pos_side = "short"
        else:
            return
        try:
            px = float(fields[self._i_px])
            raw_amt = float(fields[self._i_amt])
        except (ValueError, TypeError):
            return
        if not (np.isfinite(px) and px > 0 and np.isfinite(raw_amt) and raw_amt > 0):
            return
        ex_slug = self.exchange or (fields[self._i_ex].strip().lower() if self._i_ex < len(fields) else "")
        sz, notional = _tardis_liquidation_size_notional(ex_slug, raw_amt, px, self.instrument)
        eid = fields[self._i_id].strip() if self._i_id < len(fields) else ""
        self._buf_t.append(ts_ns)
        self._buf_p.append(px)
        self._buf_s.append(sz)
        self._buf_n.append(notional)
        self._buf_side.append(pos_side)
        self._buf_id.append(eid)
        if len(self._buf_t) >= _BATCH_ROWS:
            self._flush()

    def feed(self, chunk: bytes) -> None:
        self._streamer.feed(chunk)

    def finish(self) -> dict[str, np.ndarray]:
        self._streamer.finish()
        self._flush()
        if not self._parts_t:
            return {
                "time": np.empty(0, dtype=np.int64),
                "price": np.empty(0, dtype=np.float64),
                "size": np.empty(0, dtype=np.float64),
                "notionalUsd": np.empty(0, dtype=np.float64),
                "side": np.empty(0, dtype=object),
                "eventId": np.empty(0, dtype=object),
            }
        t_arr = self._parts_t[0] if len(self._parts_t) == 1 else np.concatenate(self._parts_t)
        p_arr = self._parts_p[0] if len(self._parts_p) == 1 else np.concatenate(self._parts_p)
        s_arr = self._parts_s[0] if len(self._parts_s) == 1 else np.concatenate(self._parts_s)
        n_arr = self._parts_n[0] if len(self._parts_n) == 1 else np.concatenate(self._parts_n)
        side_arr = self._parts_side[0] if len(self._parts_side) == 1 else np.concatenate(self._parts_side)
        id_arr = self._parts_id[0] if len(self._parts_id) == 1 else np.concatenate(self._parts_id)
        order = np.argsort(t_arr, kind="mergesort")
        return {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "notionalUsd": n_arr[order],
            "side": side_arr[order],
            "eventId": id_arr[order],
        }


def parse_tardis_liquidations_csv(
    body: bytes,
    *,
    instrument: dict | None = None,
    exchange: str | None = None,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse Tardis ``liquidations`` ``.csv.gz`` (or raw CSV) bytes into canonical tick liquidation columns."""
    parser = TardisLiquidationsStreamParser(instrument=instrument, exchange=exchange, start=start, end=end)
    for pos in range(0, len(body), _CHUNK_BYTES):
        parser.feed(body[pos:pos + _CHUNK_BYTES])
    return parser.finish()


class TardisSource(Source):
    """Tardis.dev historical crypto trades, L2 order books, and tick liquidations (1st of each month free, GET only)."""

    id = "tardis"
    base_url = BASE_URL
    descriptor = {
        "name": "Tardis.dev",
        "sourceIds": ["tardis"],
        "kinds": ["trades", "order_book", "liquidations"],
        "assetClasses": ["crypto"],
        "credentials": "optional",
        "paid": True,
        "supports": ["history", "configure"],
        "settings": [
            {"name": "apiKey", "label": mark("Tardis API key (optional for 1st of month)"),
             "type": "string", "secret": True, "required": False},
        ],
    }
    secret_settings = ("apiKey",)

    async def describe(self, source_id: str) -> dict:
        by_types: dict[tuple[str, ...], list[str]] = {}
        venue_types: dict[str, set[str]] = {}
        deriv_by_types: dict[tuple[str, ...], list[str]] = {}
        for venue, mtype, _orient in TARDIS_EXCHANGES:
            venue_types.setdefault(venue, set()).add(mtype)
        for venue, types in sorted(venue_types.items()):
            by_types.setdefault(tuple(sorted(types)), []).append(venue)
            d_types = tuple(sorted(mt for mt in types if mt in ("swap", "future")))
            if d_types:
                deriv_by_types.setdefault(d_types, []).append(venue)
        rows: list[dict] = []
        for mtypes, venues in sorted(by_types.items()):
            scope = {"venues": venues, "marketTypes": list(mtypes)}
            rows.append(row(scope, "trades", [("1m", "2019-04-01", 100000)]))
            rows.append(row(scope, "order_book", [("1m", "2019-04-01", 1440)]))
        for dtypes, venues in sorted(deriv_by_types.items()):
            d_scope = {"venues": venues, "marketTypes": list(dtypes)}
            rows.append(row(d_scope, "liquidations", [("1m", "2019-04-01", 100000)], live="none", granularity="tick"))
        return coverage(
            rows,
            concurrency=2,
            rpm=None,
            plan="Full" if self.key_configured else "1st of month free (API key required for other dates)",
        )

    def depth_label_override(self, source_id: str, kind: str) -> str | None:
        if not self.key_configured:
            return t("1st of month")
        return None

    def note(self, source_id: str, kind: str) -> str | None:
        if not self.key_configured:
            return t("Without an API key, Tardis.dev only serves the 1st day of each month; other dates require a Tardis API key (HTTP 402).")
        return None

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Connectivity check via streaming GET (NEVER HEAD, which Tardis CDN rejects with 404)."""
        key = await self.secret(self.id, "apiKey")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        # Use a tiny known 1st-of-month free dataset with Range header (streaming GET, never HEAD!).
        url = f"{self.base_url}/binance-futures/trades/2026/11/01/BTCUSDT.csv.gz"
        status, _body, resp_headers = await self.egress.request(
            self.id, url, method="GET", headers={**headers, "Range": "bytes=0-63"},
            accept_status=(200, 206), timeout=15,
        )
        return {"status": status, "contentLength": resp_headers.get("content-length")}

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        if kind not in ("trades", "order_book", "liquidations"):
            raise MarketError("unsupported", t("Tardis does not provide {kind}", kind=kind), source_id=self.id)
        if kind == "liquidations" and timeframe is not None:
            raise MarketError("unsupported", t("Tardis only provides tick-level liquidations"), source_id=self.id)
        ex = tardis_exchange_of(target.instrument)
        if ex is None:
            return empty_history("source_has_none")
        sym = tardis_symbol_of(target.instrument)
        day = datetime.fromtimestamp(max(start, 0) // NS, UTC).date()
        end_day = datetime.fromtimestamp(max(end - 1, 0) // NS, UTC).date()
        next_day = day + timedelta(days=1)
        nxt = int(datetime(next_day.year, next_day.month, next_day.day, tzinfo=UTC).timestamp()) * NS
        nxt_out = nxt if next_day <= end_day else None

        key = await self.secret(self.id, "apiKey")
        if not key and day.day != 1:
            raise MarketError(
                "payment_required",
                t("Tardis free access covers the 1st of each month; add a Tardis API key for {day}", day=day.isoformat()),
                source_id=self.id,
                status=402,
            )
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if kind == "trades":
            dtype = "trades"
            parser: Any = TardisTradesStreamParser(instrument=target.instrument, start=start, end=end)
        elif kind == "liquidations":
            dtype = "liquidations"
            parser = TardisLiquidationsStreamParser(instrument=target.instrument, exchange=ex, start=start, end=end)
        else:
            dtype = "incremental_book_L2"
            parser = TardisBookStreamParser(price_step=None, start=start, end=end)
        url = f"{self.base_url}/{ex}/{dtype}/{day.year:04d}/{day.month:02d}/{day.day:02d}/{sym}.csv.gz"
        # Always stream via GET (never HEAD).
        try:
            found = await _archive_io.stream_url_chunks(
                self.egress,
                self.id,
                url,
                lambda chunk: in_worker(parser.feed, chunk),
                headers=headers or None,
                timeout=180.0,
                fallback_timeout=120.0,
                chunk_size=_CHUNK_BYTES,
            )
            if not found:
                return History({}, next=nxt_out, empty_reason=None if nxt_out else "source_has_none")
            cols = await in_worker(parser.finish)
        except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
            raise MarketError(
                "source_unavailable",
                t("Tardis file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                source_id=self.id,
            ) from exc
        if len(cols["time"]) == 0:
            return History({}, next=nxt_out, empty_reason=None if nxt_out else "source_has_none")
        return History(cols, next=nxt_out)
