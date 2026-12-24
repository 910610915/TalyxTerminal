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
import threading
import time
import zlib
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import DAY_NS, NS, MarketError
from ..routing import in_worker
from . import _archive_io, _recent_1s, tick_agg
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


from dataclasses import dataclass, field


@dataclass
class _GateHeaderCols:
    checked: bool = False
    ts: int | None = None
    tid: int | None = None
    px: int | None = None
    sz: int | None = None
    side: int | None = None


@dataclass
class _GateTradeBuf:
    buf_t: list[int] = field(default_factory=list)
    buf_p: list[float] = field(default_factory=list)
    buf_s: list[float] = field(default_factory=list)
    buf_side: list[int] = field(default_factory=list)
    buf_id: list[str] = field(default_factory=list)
    parts_t: list[np.ndarray] = field(default_factory=list)
    parts_p: list[np.ndarray] = field(default_factory=list)
    parts_s: list[np.ndarray] = field(default_factory=list)
    parts_side: list[np.ndarray] = field(default_factory=list)
    parts_id: list[np.ndarray] = field(default_factory=list)
    has_ids: bool = False

    def flush(self) -> None:
        if not self.buf_t:
            return
        self.parts_t.append(np.asarray(self.buf_t, dtype=np.int64))
        self.parts_p.append(np.asarray(self.buf_p, dtype=np.float64))
        self.parts_s.append(np.asarray(self.buf_s, dtype=np.float64))
        self.parts_side.append(np.asarray(self.buf_side, dtype=np.int8))
        self.parts_id.append(np.asarray(self.buf_id, dtype=object))
        self.buf_t.clear()
        self.buf_p.clear()
        self.buf_s.clear()
        self.buf_side.clear()
        self.buf_id.clear()


class GateDealsStreamParser:
    """Streaming chunked gzip/CSV parser for Gate monthly ``deals`` archives (< 80 MiB peak RAM).

    Supports both raw-trade output (bounded NumPy batches) and direct streaming aggregation into
    ``tick_agg.TradeBarAggregator`` with optional day-by-day Parquet spilling via ``DaySpillBuffer``.
    """

    def __init__(
        self,
        instrument: dict | None = None,
        *,
        start: int | None = None,
        end: int | None = None,
        bar_aggregator: tick_agg.TradeBarAggregator | None = None,
        day_spill: tick_agg.DaySpillBuffer | None = None,
    ) -> None:
        from ..microstructure import normalize_timestamp_ns

        self._normalize_ts = normalize_timestamp_ns
        self.instrument = instrument
        self.is_spot = (instrument or {}).get("marketType") == "spot"
        self.start = start
        self.end = end
        self._bar_agg = bar_aggregator
        self._day_spill = day_spill
        self._streamer = _archive_io.ChunkedGzipLineStreamer(self._consume_line, auto_detect_gzip=True)
        self._cols = _GateHeaderCols()
        self._last_day_ns: int | None = None
        self._trades = _GateTradeBuf()

    def _maybe_spill_completed_days(self, ts_ns: int) -> None:
        if self._day_spill is None or self._bar_agg is None:
            return
        cur_day = (ts_ns // DAY_NS) * DAY_NS
        if self._last_day_ns is None:
            self._last_day_ns = cur_day
            return
        if cur_day > self._last_day_ns and self._bar_agg.buffered_bars > 0:
            flushed = self._bar_agg.drain_before(cur_day)
            if bars.length(flushed):
                self._day_spill.write_columns(flushed)
            self._last_day_ns = cur_day
        elif self._bar_agg.buffered_bars >= 86_400:
            flushed = self._bar_agg.drain_before(cur_day)
            if bars.length(flushed):
                self._day_spill.write_columns(flushed)

    def _detect_header(self, fields: list[str]) -> bool:
        self._cols.checked = True
        first_low = fields[0].strip().lower()
        if first_low.lstrip("-").replace(".", "", 1).isdigit():
            return False
        cols = {c.strip().lower(): i for i, c in enumerate(fields)}
        self._cols.ts = cols.get("timestamp", cols.get("time", cols.get("create_time", 0)))
        self._cols.tid = cols.get("dealid", cols.get("id", cols.get("trade_id")))
        self._cols.px = cols.get("price", 2)
        self._cols.sz = cols.get("amount", cols.get("size", 3 if self.is_spot else 1))
        self._cols.side = cols.get("side")
        return True

    def _parse_fields(self, fields: list[str]) -> tuple[int, str, float, float, str] | None:
        c = self._cols
        try:
            if c.ts is not None:
                ts_ns = self._normalize_ts(fields[c.ts])
                px = float(fields[c.px]) if c.px is not None else float(fields[2])
                raw_sz = float(fields[c.sz]) if c.sz is not None else float(fields[1])
                tid = fields[c.tid].strip() if c.tid is not None and c.tid < len(fields) else ""
                side_raw = fields[c.side].strip().lower() if c.side is not None and c.side < len(fields) else ""
                return ts_ns, tid, px, raw_sz, side_raw
            if self.is_spot or len(fields) >= 5:
                return (
                    self._normalize_ts(fields[0]), fields[1].strip(),
                    float(fields[2]), float(fields[3]), fields[4].strip().lower() if len(fields) > 4 else "",
                )
            if len(fields) >= 4:
                ts_ns = self._normalize_ts(fields[0])
                if fields[3].strip().lower() in ("buy", "sell", "1", "2"):
                    return ts_ns, "", float(fields[1]), float(fields[2]), fields[3].strip().lower()
                return ts_ns, fields[1].strip(), float(fields[3]), float(fields[2]), ""
            if len(fields) == 3:
                return self._normalize_ts(fields[0]), "", float(fields[2]), float(fields[1]), ""
        except (ValueError, IndexError):
            return None
        return None

    def _resolve_side(self, side_raw: str, raw_sz: float) -> int:
        if side_raw in ("buy", "1", "bid", "b"):
            return 1
        if side_raw in ("sell", "2", "ask", "s"):
            return -1
        if not self.is_spot and not side_raw:
            return 1 if raw_sz > 0 else (-1 if raw_sz < 0 else 0)
        return 0

    def _consume_line(self, raw_line: bytes) -> None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        stripped = raw_line.decode("utf-8", errors="replace").strip()
        if not stripped:
            return
        fields = stripped.split(",")
        if not self._cols.checked and self._detect_header(fields):
            return
        parsed = self._parse_fields(fields)
        if parsed is None:
            return
        ts_ns, tid, px, raw_sz, side_raw = parsed
        if (self.start is not None and ts_ns < self.start) or (self.end is not None and ts_ns >= self.end):
            return
        abs_sz = abs(raw_sz)
        if px <= 0 or abs_sz <= 0:
            return
        side_int = self._resolve_side(side_raw, raw_sz)
        sz = trade_base_size(self.instrument, abs_sz, px) if self.instrument is not None else abs_sz
        if self._bar_agg is not None:
            self._maybe_spill_completed_days(ts_ns)
            self._bar_agg.add(ts_ns, px, sz, side_int)
            return
        tb = self._trades
        if tid:
            tb.has_ids = True
        tb.buf_t.append(ts_ns)
        tb.buf_p.append(px)
        tb.buf_s.append(sz)
        tb.buf_side.append(side_int)
        tb.buf_id.append(tid)
        if len(tb.buf_t) >= _BATCH_ROWS:
            tb.flush()

    def feed(self, chunk: bytes) -> None:
        self._streamer.feed(chunk)

    def _finish_stream(self) -> None:
        self._streamer.finish()

    def finish_trades(self) -> dict[str, np.ndarray]:
        self._finish_stream()
        tb = self._trades
        tb.flush()
        if not tb.parts_t:
            return {
                "time": np.empty(0, dtype=np.int64),
                "price": np.empty(0, dtype=np.float64),
                "size": np.empty(0, dtype=np.float64),
                "side": np.empty(0, dtype=np.int8),
            }
        t_arr = tb.parts_t[0] if len(tb.parts_t) == 1 else np.concatenate(tb.parts_t)
        p_arr = tb.parts_p[0] if len(tb.parts_p) == 1 else np.concatenate(tb.parts_p)
        s_arr = tb.parts_s[0] if len(tb.parts_s) == 1 else np.concatenate(tb.parts_s)
        side_arr = tb.parts_side[0] if len(tb.parts_side) == 1 else np.concatenate(tb.parts_side)
        order = np.argsort(t_arr, kind="mergesort")
        out: dict[str, np.ndarray] = {
            "time": t_arr[order],
            "price": p_arr[order],
            "size": s_arr[order],
            "side": side_arr[order],
        }
        if tb.has_ids:
            id_arr = tb.parts_id[0] if len(tb.parts_id) == 1 else np.concatenate(tb.parts_id)
            out["trade_id"] = id_arr[order]
        return out

    def finish_bars(self) -> bars.Columns:
        assert self._bar_agg is not None
        self._finish_stream()
        tail_cols = self._bar_agg.finish()
        if self._day_spill is not None:
            if bars.length(tail_cols):
                self._day_spill.write_columns(tail_cols)
            return bars.empty()
        return tail_cols


def parse_gate_deals_gz(
    body: bytes,
    instrument: dict | None = None,
    *,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse Gate ``deals`` ``.csv.gz`` (spot or futures) into ``{time, price, size, side[, trade_id]}``."""
    parser = GateDealsStreamParser(instrument, start=start, end=end)
    for pos in range(0, len(body), _CHUNK_BYTES):
        parser.feed(body[pos:pos + _CHUNK_BYTES])
    return parser.finish_trades()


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


@dataclass
class _SpillEntry:
    spill: tick_agg.DaySpillBuffer
    next_day: int
    expires_at: float
    mode: str = "sweep"
    in_use: int = 0
    evicted: bool = False
    cleaned: bool = False


class _ManagedSpillCache:
    """Bounded TTL-managed, reference-counted cache for Gate monthly day-spill directories.

    Entries actively read by a worker thread hold ``in_use > 0`` via ``acquire`` / ``release`` (or ``checkout``),
    preventing concurrent ``put`` / ``evict_expired`` / ``clear`` calls from deleting an in-flight temp directory.
    Evicted entries that are still in use defer ``cleanup()`` until the final reader releases them.
    """

    def __init__(self, *, ttl_seconds: float = 300.0, max_entries: int = 4) -> None:
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str, str, int], _SpillEntry] = OrderedDict()
        self._by_spill: dict[int, _SpillEntry] = {}

    def _retire_locked(self, entry: _SpillEntry, to_cleanup: list[_SpillEntry]) -> None:
        entry.evicted = True
        if entry.in_use == 0 and not entry.cleaned:
            entry.cleaned = True
            self._by_spill.pop(id(entry.spill), None)
            to_cleanup.append(entry)

    def _evict_expired_locked(self, now: float, to_cleanup: list[_SpillEntry]) -> int:
        removed = 0
        for key in list(self._entries):
            entry = self._entries[key]
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                self._retire_locked(entry, to_cleanup)
                removed += 1
        return removed

    @staticmethod
    def _run_cleanup(to_cleanup: list[_SpillEntry]) -> None:
        for entry in to_cleanup:
            entry.spill.cleanup()

    def evict_expired(self, now_mono: float | None = None) -> int:
        now = time.monotonic() if now_mono is None else now_mono
        to_cleanup: list[_SpillEntry] = []
        with self._lock:
            removed = self._evict_expired_locked(now, to_cleanup)
        self._run_cleanup(to_cleanup)
        return removed

    def get(self, key: tuple[str, str, str, int], *, now_mono: float | None = None) -> tuple[tick_agg.DaySpillBuffer, int] | None:
        now = time.monotonic() if now_mono is None else now_mono
        to_cleanup: list[_SpillEntry] = []
        res: tuple[tick_agg.DaySpillBuffer, int] | None = None
        with self._lock:
            self._evict_expired_locked(now, to_cleanup)
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                res = (entry.spill, entry.next_day)
        self._run_cleanup(to_cleanup)
        return res

    def acquire_with_mode(
        self, key: tuple[str, str, str, int], *, now_mono: float | None = None
    ) -> tuple[tick_agg.DaySpillBuffer, int, str] | None:
        """Return ``(spill, next_day, mode)`` with ``in_use`` incremented so concurrent evictions defer cleanup."""
        now = time.monotonic() if now_mono is None else now_mono
        to_cleanup: list[_SpillEntry] = []
        res: tuple[tick_agg.DaySpillBuffer, int, str] | None = None
        with self._lock:
            self._evict_expired_locked(now, to_cleanup)
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                entry.expires_at = now + self._ttl_seconds
                entry.in_use += 1
                res = (entry.spill, entry.next_day, entry.mode)
        self._run_cleanup(to_cleanup)
        return res

    def acquire(
        self, key: tuple[str, str, str, int], *, now_mono: float | None = None
    ) -> tuple[tick_agg.DaySpillBuffer, int] | None:
        """Return ``(spill, next_day)`` with ``in_use`` incremented so concurrent evictions defer cleanup."""
        got = self.acquire_with_mode(key, now_mono=now_mono)
        return None if got is None else (got[0], got[1])

    def release(
        self,
        spill: tick_agg.DaySpillBuffer,
        *,
        retire: bool = False,
        key: tuple[str, str, str, int] | None = None,
    ) -> None:
        """Decrement ``in_use`` for ``spill`` and clean up if evicted/retired and no readers remain."""
        to_cleanup: list[_SpillEntry] = []
        untracked_cleanup = False
        with self._lock:
            entry = self._by_spill.get(id(spill))
            if entry is None:
                untracked_cleanup = retire
            else:
                if entry.in_use > 0:
                    entry.in_use -= 1
                if retire:
                    if key is not None and self._entries.get(key) is entry:
                        self._entries.pop(key, None)
                    entry.evicted = True
                if entry.evicted and entry.in_use == 0 and not entry.cleaned:
                    entry.cleaned = True
                    self._by_spill.pop(id(spill), None)
                    to_cleanup.append(entry)
        self._run_cleanup(to_cleanup)
        if untracked_cleanup:
            spill.cleanup()

    @contextmanager
    def checkout(self, key: tuple[str, str, str, int], *, now_mono: float | None = None):
        acquired = self.acquire(key, now_mono=now_mono)
        if acquired is None:
            yield None
            return
        spill, next_day = acquired
        try:
            yield (spill, next_day)
        finally:
            self.release(spill, key=key)

    def put(
        self,
        key: tuple[str, str, str, int],
        spill: tick_agg.DaySpillBuffer,
        next_day: int,
        *,
        mode: str = "sweep",
        now_mono: float | None = None,
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        to_cleanup: list[_SpillEntry] = []
        with self._lock:
            self._evict_expired_locked(now, to_cleanup)
            existing = self._entries.pop(key, None)
            if existing is not None and existing.spill is not spill:
                self._retire_locked(existing, to_cleanup)
            tracked = self._by_spill.get(id(spill))
            if tracked is not None and not tracked.cleaned:
                tracked.next_day = next_day
                tracked.mode = mode
                tracked.expires_at = now + self._ttl_seconds
                tracked.evicted = False
            else:
                tracked = _SpillEntry(spill=spill, next_day=next_day, expires_at=now + self._ttl_seconds, mode=mode)
                self._by_spill[id(spill)] = tracked
            self._entries[key] = tracked
            while len(self._entries) > self._max_entries:
                victim_key = next(
                    (k for k, ent in self._entries.items() if k != key and ent.in_use == 0),
                    None,
                )
                if victim_key is None:
                    # Never evict an actively pinned spill entry; allow bounded overflow while workers finish.
                    break
                old_entry = self._entries.pop(victim_key)
                self._retire_locked(old_entry, to_cleanup)
        self._run_cleanup(to_cleanup)

    def pop(self, key: tuple[str, str, str, int]) -> tuple[tick_agg.DaySpillBuffer, int] | None:
        with self._lock:
            entry = self._entries.pop(key, None)
            if entry is None:
                return None
            if entry.in_use == 0:
                self._by_spill.pop(id(entry.spill), None)
            return entry.spill, entry.next_day

    def clear(self) -> None:
        to_cleanup: list[_SpillEntry] = []
        with self._lock:
            for entry in list(self._entries.values()):
                self._retire_locked(entry, to_cleanup)
            self._entries.clear()
        self._run_cleanup(to_cleanup)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class GateFiles:
    def __init__(self, source, *, spill_ttl_seconds: float = 300.0, spill_max_entries: int = 16):
        self.source = source
        self.egress = source.egress
        self._spills = _ManagedSpillCache(ttl_seconds=spill_ttl_seconds, max_entries=spill_max_entries)
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._spills.clear()

    def declare(self, scope: dict, periods: list[tuple]) -> list[dict]:
        """Gate's history rows: spot (including post-2024-04 deep 1m/5m via deals + 1s) and USDT perpetuals."""
        def deeper(start: str) -> list[tuple]:
            return [(tf, depth, rows_, {"archives": [archive("month", start, "P3D")]})
                    if tf in TIMEFRAMES else (tf, depth, rows_, more) for tf, depth, rows_, more in periods]

        spot = {**scope, "marketTypes": ["spot"]}
        swap = {**scope, "marketTypes": ["swap"]}
        other = {**scope, "marketTypes": ["future", "option"]}
        spot_1s = {
            "archives": [archive("month", SPOT_START, "P3D")],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 4_000_000,
            "diskBytesPerDay": 1_500_000,
        }
        swap_1s = {
            "archives": [archive("month", FUTURES_START, "P3D")],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 8_000_000,
            "diskBytesPerDay": 1_500_000,
        }
        return [
            row(spot, "bars", deeper(SPOT_START), live="realtime",
                live_periods=["1m"], price_bases=["last"]),
            row(spot, "bars", [("1s", "P35D", 86_400, spot_1s)], live="realtime",
                live_periods=["1s"], price_bases=["last"]),
            row(swap, "bars", deeper(FUTURES_START), live="realtime", live_periods=["1m"],
                price_bases=["last"]),
            row(swap, "bars", [("1s", "P35D", 86_400, swap_1s)], live="realtime",
                live_periods=["1s"], price_bases=["last"]),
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

    async def _stream_deals(
        self,
        url: str,
        record: dict,
        *,
        start: int,
        end: int,
        bar_aggregator: tick_agg.TradeBarAggregator | None = None,
        day_spill: tick_agg.DaySpillBuffer | None = None,
    ) -> tuple[bool, dict[str, np.ndarray] | None]:
        """Stream Gate ``deals`` ``.csv.gz`` via ``egress.stream`` (never buffering whole file in RAM)."""
        parser = GateDealsStreamParser(
            record,
            start=start,
            end=end,
            bar_aggregator=bar_aggregator,
            day_spill=day_spill,
        )
        try:
            found = await _archive_io.stream_url_chunks(
                self.egress,
                "gate",
                url,
                lambda chunk: in_worker(parser.feed, chunk),
                timeout=300.0,
                fallback_timeout=120.0,
                chunk_size=_CHUNK_BYTES,
            )
            if not found:
                return False, None
            if bar_aggregator is not None:
                return True, await in_worker(parser.finish_bars)
            return True, await in_worker(parser.finish_trades)
        except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
            raise MarketError(
                "source_unavailable",
                t("gate file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                source_id="gate",
            ) from exc

    @staticmethod
    def _read_spill_window(spill: tick_agg.DaySpillBuffer, start: int, end: int) -> bars.Columns:
        parts: list[bars.Columns] = []
        day_ns = (start // DAY_NS) * DAY_NS
        while day_ns < end:
            cols = spill.read_day(day_ns)
            if bars.length(cols):
                parts.append(cols)
            day_ns += DAY_NS
        if not parts:
            return bars.empty()
        merged = parts[0] if len(parts) == 1 else bars.sort_unique(bars.concat(parts))
        return bars.window(merged, start, end)

    @staticmethod
    def _month_bounds(month_first: int) -> tuple[int, int]:
        dt = datetime.fromtimestamp(month_first // NS, UTC)
        nxt = datetime(dt.year + dt.month // 12, dt.month % 12 + 1, 1, tzinfo=UTC)
        return month_first, int(nxt.timestamp()) * NS

    async def _serve_cached_spill(
        self,
        spill_key: tuple[str, str, str, int],
        start: int,
        end: int,
        *,
        is_single_day_req: bool,
    ) -> History | None:
        existing_entry = self._spills.acquire_with_mode(spill_key)
        if existing_entry is None:
            return None
        existing_spill, next_expected_day, mode = existing_entry
        retire = False
        try:
            req_day = (start // DAY_NS) * DAY_NS
            if mode == "month":
                if is_single_day_req:
                    cols = await in_worker(self._read_spill_window, existing_spill, start, end)
                    return History(cols) if bars.length(cols) else History(bars.empty(), empty_reason="source_has_none")
                days = [d for d in existing_spill.days() if d >= req_day and d < end]
                if not days:
                    return History(bars.empty(), empty_reason="source_has_none")
                cols = bars.window(await in_worker(existing_spill.read_day, days[0]), start, end)
                rem = [d for d in days[1:] if d < end]
                return History(cols, next=rem[0] if rem else None)
            if req_day >= next_expected_day:
                days = [d for d in existing_spill.days() if d >= req_day and d < end]
                if not days:
                    retire = True
                    return History(bars.empty(), empty_reason="source_has_none")
                cols = bars.window(await in_worker(existing_spill.pop_day, days[0]), start, end)
                rem = [d for d in existing_spill.days() if d < end]
                if rem and not self._closed:
                    self._spills.put(spill_key, existing_spill, rem[0], mode="sweep")
                    return History(cols, next=rem[0])
                retire = True
                return History(cols)
            retire = True
            return None
        finally:
            self._spills.release(existing_spill, retire=retire, key=spill_key)

    async def _finalize_new_spill(
        self,
        spill_key: tuple[str, str, str, int],
        spill_buf: tick_agg.DaySpillBuffer,
        stream_start: int,
        start: int,
        end: int,
        *,
        is_single_day_req: bool,
    ) -> History:
        if is_single_day_req:
            out_cols = await in_worker(self._read_spill_window, spill_buf, start, end)
            if not self._closed:
                self._spills.put(spill_key, spill_buf, stream_start, mode="month")
            else:
                spill_buf.cleanup()
            return History(out_cols) if bars.length(out_cols) else History(bars.empty(), empty_reason="source_has_none")
        days = [d for d in spill_buf.days() if d < end]
        if not days:
            spill_buf.cleanup()
            return History(bars.empty(), empty_reason="source_has_none")
        first_cols = bars.window(await in_worker(spill_buf.pop_day, days[0]), start, end)
        rem = [d for d in spill_buf.days() if d < end]
        if rem and not self._closed:
            self._spills.put(spill_key, spill_buf, rem[0], mode="sweep")
            return History(first_cols, next=rem[0])
        spill_buf.cleanup()
        return History(first_cols)

    async def _bars_from_deals(
        self,
        market: str,
        record: dict,
        timeframe: str,
        file: tuple[str, int],
        start: int,
        end: int,
        *,
        environment: str = "production",
    ) -> History:
        """Synthesize Gate bars (spot 1m/5m post-2024-04 or spot/swap 1s) from monthly deals with < 80 MiB RAM."""
        step_ns = timeframe_nanoseconds(timeframe)
        assert step_ns is not None
        spill_key = (market, record["nativeId"], timeframe, file[1])
        is_single_day_req = (end - start) <= DAY_NS
        cached = await self._serve_cached_spill(spill_key, start, end, is_single_day_req=is_single_day_req)
        if cached is not None:
            return cached

        local_tr = await in_worker(
            tick_agg.local_day_trades,
            self.source.market,
            record,
            start,
            end,
            environment=environment,
        )
        if local_tr is not None:
            cols = await in_worker(tick_agg.aggregate_trades_columns, local_tr, step_ns, start=start, end=end)
            return History(cols if bars.length(cols) else bars.empty())

        url = self._url(market, "deals", record, file[1])
        # Always spill Gate sub-minute monthly archives (even when end - start <= DAY_NS) so scrolling day-by-day
        # across a month downloads the 100MB+ monthly .csv.gz ONCE instead of re-downloading per day.
        use_spill = step_ns < 60 * NS
        spill_buf: tick_agg.DaySpillBuffer | None = None
        if use_spill:
            root = getattr(self.source.market, "root", None)
            base_dir = (root / "tmp" / "gate-spill") if root is not None else None
            spill_buf = tick_agg.DaySpillBuffer(base_dir)
        stream_start, stream_end = self._month_bounds(file[1]) if (use_spill and is_single_day_req) else (start, end)
        agg = tick_agg.TradeBarAggregator(step_ns, start=stream_start, end=stream_end)
        try:
            found, cols = await self._stream_deals(
                url, record, start=stream_start, end=stream_end, bar_aggregator=agg, day_spill=spill_buf
            )
        except BaseException:
            if spill_buf is not None:
                spill_buf.cleanup()
            raise
        if not found:
            if spill_buf is not None:
                spill_buf.cleanup()
            return History(bars.empty(), missing=True)
        if spill_buf is not None:
            return await self._finalize_new_spill(
                spill_key, spill_buf, stream_start, start, end, is_single_day_req=is_single_day_req
            )
        assert cols is not None
        return History(cols) if bars.length(cols) else History(bars.empty(), empty_reason="source_has_none")

    async def _recent_1s_history(self, target, basis: str, start: int, end: int) -> History:
        return await _recent_1s.synthesize_recent_1s(
            source_id="gate",
            market=self.source.market,
            target=target,
            basis=basis,
            start=start,
            end=end,
            fetch_trades=lambda req_start, stop: self.source._trades_history("gate", target, req_start, stop),
            continuous=True,
        )

    async def history(self, target, kind: str, timeframe: str | None, basis: str, start: int, end: int,
                      file: tuple[str, int] | None) -> History:
        if file is None:
            if kind == "order_book":
                return History({}, missing=True)
            if kind == "bars" and timeframe == "1s":
                return await self._recent_1s_history(target, basis, start, end)
            return await self.source._rest_history("gate", target, kind, timeframe, basis, start, end)
        record = target.instrument
        market = market_of(record)
        if market is None:  # coin-settled perpetuals: Gate keeps files only for USDT ones
            return History(bars.empty(), missing=True)
        if kind == "bars" and timeframe == "1s":
            if basis != "last":
                raise MarketError("unsupported", t("Gate 1s bars only support last price"), source_id="gate")
            return await self._bars_from_deals(
                market, record, "1s", file, start, end, environment=target.environment
            )
        if kind == "bars" and market == "spot" and timeframe in ("1m", "5m") and file[1] >= _SPOT_SHORT_UNTIL_NS:
            # Precision M1: Gate spot candlestick archives stop after 2024-03; synthesize 1m/5m from spot deals.
            return await self._bars_from_deals(
                market, record, timeframe, file, start, end, environment=target.environment
            )
        if kind == "trades":
            url = self._url(market, "deals", record, file[1])
            found, cols = await self._stream_deals(url, record, start=start, end=end)
            if not found or cols is None:
                return History({}, missing=True)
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
