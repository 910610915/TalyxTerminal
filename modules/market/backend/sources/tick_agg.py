"""Unique streaming tick-to-bar aggregator for Market.

Serves quote-synthesized 1s bars (Dukascopy, MT5) and trade-synthesized 1s/1m/5m bars
(Binance UM/CM, Bybit, OKX, Gate, MT5 exchange mode) with bounded memory (< 80 MiB).

Invariants:
- Empty buckets are sparse (never padded with synthetic flat zero-volume bars).
- Quote ``spread`` is always the arithmetic mean of price difference ``(ask - bid)`` (float64).
- Local ``quotes`` / ``trades`` already covering the requested day are reused directly to avoid
  redundant downloads.
"""

from __future__ import annotations

import array
import math
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .. import bars
from ..common import DAY_NS, NS
from ..store import Spans


@dataclass
class _OHLCVBuffers:
    """Shared typed-array storage for streaming OHLCV bucket accumulators."""

    times: array.array = field(default_factory=lambda: array.array("q"))
    opens: array.array = field(default_factory=lambda: array.array("d"))
    highs: array.array = field(default_factory=lambda: array.array("d"))
    lows: array.array = field(default_factory=lambda: array.array("d"))
    closes: array.array = field(default_factory=lambda: array.array("d"))
    vols: array.array = field(default_factory=lambda: array.array("d"))

    def append_row(self, bucket: int, o: float, h: float, low: float, c: float, v: float) -> None:
        self.times.append(bucket)
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(low)
        self.closes.append(c)
        self.vols.append(v)

    def extend_arrays(
        self, u_b: np.ndarray, u_o: np.ndarray, u_h: np.ndarray, u_l: np.ndarray, u_c: np.ndarray, u_v: np.ndarray
    ) -> None:
        self.times.frombytes(u_b.astype(np.int64, copy=False).tobytes())
        self.opens.frombytes(u_o.astype(np.float64, copy=False).tobytes())
        self.highs.frombytes(u_h.astype(np.float64, copy=False).tobytes())
        self.lows.frombytes(u_l.astype(np.float64, copy=False).tobytes())
        self.closes.frombytes(u_c.astype(np.float64, copy=False).tobytes())
        self.vols.frombytes(u_v.astype(np.float64, copy=False).tobytes())

    def to_numpy(self, split: int | None = None) -> tuple[np.ndarray, ...]:
        sl = slice(None, split)
        return (
            np.frombuffer(self.times, dtype=np.int64)[sl].copy(),
            np.frombuffer(self.opens, dtype=np.float64)[sl].copy(),
            np.frombuffer(self.highs, dtype=np.float64)[sl].copy(),
            np.frombuffer(self.lows, dtype=np.float64)[sl].copy(),
            np.frombuffer(self.closes, dtype=np.float64)[sl].copy(),
            np.frombuffer(self.vols, dtype=np.float64)[sl].copy(),
        )

    def drop_prefix(self, split: int) -> None:
        if split <= 0:
            return
        self.times = array.array("q", self.times[split:])
        self.opens = array.array("d", self.opens[split:])
        self.highs = array.array("d", self.highs[split:])
        self.lows = array.array("d", self.lows[split:])
        self.closes = array.array("d", self.closes[split:])
        self.vols = array.array("d", self.vols[split:])


def _segment_bucket_bounds(t_arr: np.ndarray, step_ns: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(starts, ends, unique_buckets)`` for sorted nanosecond timestamps."""
    buckets = t_arr - (t_arr % step_ns)
    starts = np.flatnonzero(np.concatenate(([True], buckets[1:] != buckets[:-1])))
    ends = np.append(starts[1:], len(buckets)) - 1
    return starts, ends, buckets[starts]


def _merge_ooo_ohlcv(
    slot: list[Any], first_ts: int, last_ts: int, o: float, h: float, low: float, c: float, v: float,
    *, ts_idx: int,
) -> None:
    """In-place OHLCV merge into an out-of-order bucket slot ``[o, h, l, c, v, ..., first_ts, last_ts]``."""
    if first_ts < slot[ts_idx]:
        slot[ts_idx], slot[0] = first_ts, o
    if last_ts >= slot[ts_idx + 1]:
        slot[ts_idx + 1], slot[3] = last_ts, c
    if h > slot[1]:
        slot[1] = h
    if low < slot[2]:
        slot[2] = low
    slot[4] += v


def _merge_sorted_and_ooo(
    t_arr: np.ndarray,
    base_cols: tuple[np.ndarray, ...],
    ooo: dict[int, list[Any]],
    *,
    num_fields: int,
    or_fields: tuple[int, ...] = (),
) -> tuple[np.ndarray, list[np.ndarray]]:
    """Merge in-order OHLCV+extra arrays with sparse out-of-order bucket slots in chronological order."""
    merged: dict[int, list[float]] = {
        int(t_arr[i]): [float(col[i]) for col in base_cols]
        for i in range(len(t_arr))
    }
    for b, slot in ooo.items():
        existing = merged.get(b)
        if existing is None:
            merged[b] = [float(slot[j]) for j in range(num_fields)]
            continue
        existing[1] = max(existing[1], float(slot[1]))
        existing[2] = min(existing[2], float(slot[2]))
        existing[3] = float(slot[3])
        for j in range(4, num_fields):
            if j in or_fields:
                if slot[j]:
                    existing[j] = 1.0
            else:
                existing[j] += float(slot[j])
    keys = sorted(merged)
    out_cols = [np.asarray([merged[k][j] for k in keys], dtype=np.float64) for j in range(num_fields)]
    return np.asarray(keys, dtype=np.int64), out_cols


@dataclass
class _QuoteBuffers(_OHLCVBuffers):
    spread_sums: array.array = field(default_factory=lambda: array.array("d"))
    spread_cnts: array.array = field(default_factory=lambda: array.array("I"))


@dataclass
class _ActiveQuoteBucket:
    bucket: int | None = None
    o: float = 0.0
    h: float = 0.0
    l: float = 0.0
    c: float = 0.0
    v: float = 0.0
    sp_sum: float = 0.0
    sp_cnt: int = 0


class QuoteBarAggregator:
    """Streaming quote-tick (bid/ask) to OHLCV+spread bar accumulator with bounded memory."""

    def __init__(
        self,
        step_ns: int = NS,
        *,
        price_mode: str = "mid",
        price_decimals: int | None = None,
        spread_decimals: int | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> None:
        if step_ns <= 0:
            raise ValueError(f"step_ns must be positive, got {step_ns}")
        if price_mode not in ("mid", "bid"):
            raise ValueError(f"price_mode must be 'mid' or 'bid', got {price_mode!r}")
        self.step_ns = int(step_ns)
        self.price_mode = price_mode
        self.price_decimals = price_decimals
        self.spread_decimals = spread_decimals
        self.start = start
        self.end = end
        self._buf = _QuoteBuffers()
        self._cur = _ActiveQuoteBucket()
        # Rare out-of-order buckets: bucket_ns -> [o, h, l, c, v, sp_sum, sp_cnt, first_ts, last_ts]
        self._ooo: dict[int, list[Any]] = {}

    @property
    def buffered_bars(self) -> int:
        return len(self._buf.times) + (1 if self._cur.bucket is not None else 0) + len(self._ooo)

    def _commit_current(self) -> None:
        cur = self._cur
        if cur.bucket is None:
            return
        self._buf.append_row(cur.bucket, cur.o, cur.h, cur.l, cur.c, cur.v)
        self._buf.spread_sums.append(cur.sp_sum)
        self._buf.spread_cnts.append(cur.sp_cnt)
        cur.bucket = None

    def _start_bucket(self, bucket: int, o: float, h: float, low: float, c: float, v: float, sp_s: float, sp_c: int) -> None:
        cur = self._cur
        cur.bucket = bucket
        cur.o, cur.h, cur.l, cur.c = o, h, low, c
        cur.v, cur.sp_sum, cur.sp_cnt = v, sp_s, sp_c

    def _add_ooo_summary(
        self, bucket: int, first_ts: int, last_ts: int,
        o: float, h: float, low: float, c: float, v: float, sp_s: float, sp_c: int,
    ) -> None:
        slot = self._ooo.get(bucket)
        if slot is None:
            self._ooo[bucket] = [o, h, low, c, v, sp_s, sp_c, first_ts, last_ts]
            return
        _merge_ooo_ohlcv(slot, first_ts, last_ts, o, h, low, c, v, ts_idx=7)
        slot[5] += sp_s
        slot[6] += sp_c

    def _resolve_quote(self, bid: float, ask: float) -> tuple[float, float | None] | None:
        bid_ok = math.isfinite(bid) and bid > 0.0
        ask_ok = math.isfinite(ask) and ask > 0.0
        if self.price_mode == "bid":
            return (bid, (ask - bid) if ask_ok else None) if bid_ok else None
        if bid_ok and ask_ok:
            return (bid + ask) * 0.5, ask - bid
        if bid_ok:
            return bid, None
        return (ask, None) if ask_ok else None

    def add(self, ts_ns: int, bid: float, ask: float, volume: float = 1.0) -> None:
        if (self.start is not None and ts_ns < self.start) or (self.end is not None and ts_ns >= self.end):
            return
        resolved = self._resolve_quote(bid, ask)
        if resolved is None:
            return
        px, sp = resolved
        vol = float(volume) if (math.isfinite(volume) and volume >= 0.0) else 0.0
        sp_s, sp_c = (sp, 1) if sp is not None else (0.0, 0)
        bucket = ts_ns - (ts_ns % self.step_ns)
        cur = self._cur
        if cur.bucket is None or bucket > cur.bucket:
            self._commit_current()
            self._start_bucket(bucket, px, px, px, px, vol, sp_s, sp_c)
        elif bucket == cur.bucket:
            if px > cur.h:
                cur.h = px
            if px < cur.l:
                cur.l = px
            cur.c = px
            cur.v += vol
            cur.sp_sum += sp_s
            cur.sp_cnt += sp_c
        else:
            self._add_ooo_summary(bucket, ts_ns, ts_ns, px, px, px, px, vol, sp_s, sp_c)

    def _append_quote_buckets(
        self, t_arr: np.ndarray, starts: np.ndarray, ends: np.ndarray,
        u_b: np.ndarray, u_o: np.ndarray, u_h: np.ndarray, u_l: np.ndarray,
        u_c: np.ndarray, u_v: np.ndarray, u_sp_s: np.ndarray, u_sp_c: np.ndarray,
    ) -> None:
        cur = self._cur
        if cur.bucket is None or int(u_b[0]) > cur.bucket:
            self._commit_current()
            if len(u_b) > 1:
                self._buf.extend_arrays(u_b[:-1], u_o[:-1], u_h[:-1], u_l[:-1], u_c[:-1], u_v[:-1])
                self._buf.spread_sums.frombytes(u_sp_s[:-1].astype(np.float64, copy=False).tobytes())
                self._buf.spread_cnts.frombytes(u_sp_c[:-1].astype(np.uint32, copy=False).tobytes())
            self._start_bucket(
                int(u_b[-1]), float(u_o[-1]), float(u_h[-1]), float(u_l[-1]),
                float(u_c[-1]), float(u_v[-1]), float(u_sp_s[-1]), int(u_sp_c[-1]),
            )
            return
        for i in range(len(u_b)):
            b = int(u_b[i])
            o_v, h_v, l_v, c_v = float(u_o[i]), float(u_h[i]), float(u_l[i]), float(u_c[i])
            vol_v, sp_s, sp_c = float(u_v[i]), float(u_sp_s[i]), int(u_sp_c[i])
            if cur.bucket is not None and b == cur.bucket:
                cur.h = max(cur.h, h_v)
                cur.l = min(cur.l, l_v)
                cur.c = c_v
                cur.v += vol_v
                cur.sp_sum += sp_s
                cur.sp_cnt += sp_c
            elif cur.bucket is None or b > cur.bucket:
                self._commit_current()
                self._start_bucket(b, o_v, h_v, l_v, c_v, vol_v, sp_s, sp_c)
            else:
                self._add_ooo_summary(b, int(t_arr[starts[i]]), int(t_arr[ends[i]]), o_v, h_v, l_v, c_v, vol_v, sp_s, sp_c)

    def add_arrays(
        self,
        times: np.ndarray,
        bids: np.ndarray,
        asks: np.ndarray,
        volumes: np.ndarray | None = None,
    ) -> None:
        """Vectorized C-speed ingestion of a chunk of quote ticks."""
        if len(times) == 0:
            return
        t_arr = np.asarray(times, dtype=np.int64)
        b_arr = np.asarray(bids, dtype=np.float64)
        a_arr = np.asarray(asks, dtype=np.float64)
        v_arr = np.asarray(volumes, dtype=np.float64) if volumes is not None else np.ones(len(t_arr), dtype=np.float64)
        mask = np.ones(len(t_arr), dtype=bool)
        if self.start is not None:
            mask &= t_arr >= self.start
        if self.end is not None:
            mask &= t_arr < self.end
        bid_ok = np.isfinite(b_arr) & (b_arr > 0.0)
        ask_ok = np.isfinite(a_arr) & (a_arr > 0.0)
        mask &= bid_ok if self.price_mode == "bid" else (bid_ok | ask_ok)
        if not mask.any():
            return
        t_arr, b_arr, a_arr = t_arr[mask], b_arr[mask], a_arr[mask]
        v_arr = np.where(np.isfinite(v_arr[mask]) & (v_arr[mask] >= 0.0), v_arr[mask], 0.0)
        bid_ok, ask_ok = bid_ok[mask], ask_ok[mask]
        if len(t_arr) > 1 and bool(np.any(t_arr[1:] < t_arr[:-1])):
            order = np.argsort(t_arr, kind="mergesort")
            t_arr, b_arr, a_arr, v_arr, bid_ok, ask_ok = (
                t_arr[order], b_arr[order], a_arr[order], v_arr[order], bid_ok[order], ask_ok[order],
            )
        px = b_arr if self.price_mode == "bid" else np.where(bid_ok & ask_ok, (b_arr + a_arr) * 0.5, np.where(bid_ok, b_arr, a_arr))
        sp_valid = bid_ok & ask_ok
        starts, ends, u_b = _segment_bucket_bounds(t_arr, self.step_ns)
        self._append_quote_buckets(
            t_arr, starts, ends, u_b, px[starts],
            np.fmax.reduceat(px, starts), np.fmin.reduceat(px, starts), px[ends],
            np.add.reduceat(v_arr, starts),
            np.add.reduceat(np.where(sp_valid, a_arr - b_arr, 0.0), starts),
            np.add.reduceat(sp_valid.astype(np.int64), starts),
        )

    def _finalize_arrays(
        self,
        t_arr: np.ndarray,
        o_arr: np.ndarray,
        h_arr: np.ndarray,
        l_arr: np.ndarray,
        c_arr: np.ndarray,
        v_arr: np.ndarray,
        sp_sum_arr: np.ndarray,
        sp_cnt_arr: np.ndarray,
    ) -> bars.Columns:
        if len(t_arr) == 0:
            return bars.empty()
        with np.errstate(divide="ignore", invalid="ignore"):
            spread = np.where(sp_cnt_arr > 0, sp_sum_arr / sp_cnt_arr, np.nan)
        if self.price_decimals is not None:
            dec = self.price_decimals
            o_arr = np.round(o_arr, dec)
            h_arr = np.round(h_arr, dec)
            l_arr = np.round(l_arr, dec)
            c_arr = np.round(c_arr, dec)
            h_arr = np.fmax(h_arr, np.fmax(o_arr, c_arr))
            l_arr = np.fmin(l_arr, np.fmin(o_arr, c_arr))
        if self.spread_decimals is not None:
            spread = np.where(np.isnan(spread), np.nan, np.round(spread, self.spread_decimals))
        return {
            "time": t_arr,
            "close_time": t_arr + self.step_ns,
            "open": o_arr,
            "high": h_arr,
            "low": l_arr,
            "close": c_arr,
            "volume": bars.clean_sum(v_arr),
            "spread": spread,
        }

    def finish(self) -> bars.Columns:
        self._commit_current()
        buf = self._buf
        if len(buf.times) == 0 and not self._ooo:
            return bars.empty()
        t_arr, o_arr, h_arr, l_arr, c_arr, v_arr = buf.to_numpy()
        sp_sum_arr = np.frombuffer(buf.spread_sums, dtype=np.float64).copy()
        sp_cnt_arr = np.frombuffer(buf.spread_cnts, dtype=np.uint32).astype(np.float64)
        if self._ooo:
            t_arr, cols = _merge_sorted_and_ooo(
                t_arr, (o_arr, h_arr, l_arr, c_arr, v_arr, sp_sum_arr, sp_cnt_arr), self._ooo, num_fields=7,
            )
            o_arr, h_arr, l_arr, c_arr, v_arr, sp_sum_arr, sp_cnt_arr = cols
        self._reset_buffers()
        return self._finalize_arrays(t_arr, o_arr, h_arr, l_arr, c_arr, v_arr, sp_sum_arr, sp_cnt_arr)

    def _reset_buffers(self) -> None:
        self._buf = _QuoteBuffers()
        self._cur = _ActiveQuoteBucket()
        self._ooo.clear()


@dataclass
class _TradeBuffers(_OHLCVBuffers):
    turnovers: array.array = field(default_factory=lambda: array.array("d"))
    buy_vols: array.array = field(default_factory=lambda: array.array("d"))
    sell_vols: array.array = field(default_factory=lambda: array.array("d"))
    has_side: array.array = field(default_factory=lambda: array.array("B"))


@dataclass
class _ActiveTradeBucket:
    bucket: int | None = None
    o: float = 0.0
    h: float = 0.0
    l: float = 0.0
    c: float = 0.0
    v: float = 0.0
    to: float = 0.0
    bv: float = 0.0
    sv: float = 0.0
    hs: int = 0


class TradeBarAggregator:
    """Streaming trade-tick (price/size/side) to OHLCV+turnover+buy/sell/delta bar accumulator."""

    def __init__(
        self,
        step_ns: int = NS,
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> None:
        if step_ns <= 0:
            raise ValueError(f"step_ns must be positive, got {step_ns}")
        self.step_ns = int(step_ns)
        self.start = start
        self.end = end
        self._buf = _TradeBuffers()
        self._cur = _ActiveTradeBucket()
        self._any_side = False
        # Rare out-of-order buckets: bucket_ns -> [o, h, l, c, v, to, bv, sv, hs, first_ts, last_ts]
        self._ooo: dict[int, list[Any]] = {}

    @property
    def buffered_bars(self) -> int:
        return len(self._buf.times) + (1 if self._cur.bucket is not None else 0) + len(self._ooo)

    def _commit_current(self) -> None:
        cur = self._cur
        if cur.bucket is None:
            return
        self._buf.append_row(cur.bucket, cur.o, cur.h, cur.l, cur.c, cur.v)
        self._buf.turnovers.append(cur.to)
        self._buf.buy_vols.append(cur.bv)
        self._buf.sell_vols.append(cur.sv)
        self._buf.has_side.append(cur.hs)
        cur.bucket = None

    def _start_bucket(
        self, bucket: int, o: float, h: float, low: float, c: float,
        v: float, to: float, bv: float, sv: float, hs: int,
    ) -> None:
        cur = self._cur
        cur.bucket = bucket
        cur.o, cur.h, cur.l, cur.c = o, h, low, c
        cur.v, cur.to, cur.bv, cur.sv, cur.hs = v, to, bv, sv, hs

    def _add_ooo_summary(
        self, bucket: int, first_ts: int, last_ts: int,
        o: float, h: float, low: float, c: float, v: float, to: float, bv: float, sv: float, hs: int,
    ) -> None:
        slot = self._ooo.get(bucket)
        if slot is None:
            self._ooo[bucket] = [o, h, low, c, v, to, bv, sv, hs, first_ts, last_ts]
            return
        _merge_ooo_ohlcv(slot, first_ts, last_ts, o, h, low, c, v, ts_idx=9)
        slot[5] += to
        slot[6] += bv
        slot[7] += sv
        if hs:
            slot[8] = 1

    def add(self, ts_ns: int, price: float, size: float, side: int = 0) -> None:
        if (self.start is not None and ts_ns < self.start) or (self.end is not None and ts_ns >= self.end):
            return
        if not (math.isfinite(price) and price > 0.0 and math.isfinite(size) and size > 0.0):
            return
        if side != 0:
            self._any_side = True
        bucket = ts_ns - (ts_ns % self.step_ns)
        to = price * size
        bv = size if side > 0 else 0.0
        sv = size if side < 0 else 0.0
        hs = 1 if side != 0 else 0
        cur = self._cur
        if cur.bucket is None or bucket > cur.bucket:
            self._commit_current()
            self._start_bucket(bucket, price, price, price, price, size, to, bv, sv, hs)
        elif bucket == cur.bucket:
            if price > cur.h:
                cur.h = price
            if price < cur.l:
                cur.l = price
            cur.c = price
            cur.v += size
            cur.to += to
            cur.bv += bv
            cur.sv += sv
            if hs:
                cur.hs = 1
        else:
            self._add_ooo_summary(bucket, ts_ns, ts_ns, price, price, price, price, size, to, bv, sv, hs)

    def _append_trade_buckets(
        self, t_arr: np.ndarray, starts: np.ndarray, ends: np.ndarray,
        u_b: np.ndarray, u_o: np.ndarray, u_h: np.ndarray, u_l: np.ndarray, u_c: np.ndarray,
        u_v: np.ndarray, u_to: np.ndarray, u_bv: np.ndarray, u_sv: np.ndarray, u_hs: np.ndarray,
    ) -> None:
        cur = self._cur
        if cur.bucket is None or int(u_b[0]) > cur.bucket:
            self._commit_current()
            if len(u_b) > 1:
                self._buf.extend_arrays(u_b[:-1], u_o[:-1], u_h[:-1], u_l[:-1], u_c[:-1], u_v[:-1])
                self._buf.turnovers.frombytes(u_to[:-1].astype(np.float64, copy=False).tobytes())
                self._buf.buy_vols.frombytes(u_bv[:-1].astype(np.float64, copy=False).tobytes())
                self._buf.sell_vols.frombytes(u_sv[:-1].astype(np.float64, copy=False).tobytes())
                self._buf.has_side.frombytes(u_hs[:-1].tobytes())
            self._start_bucket(
                int(u_b[-1]), float(u_o[-1]), float(u_h[-1]), float(u_l[-1]), float(u_c[-1]),
                float(u_v[-1]), float(u_to[-1]), float(u_bv[-1]), float(u_sv[-1]), int(u_hs[-1]),
            )
            return
        for i in range(len(u_b)):
            b = int(u_b[i])
            o_v, h_v, l_v, c_v = float(u_o[i]), float(u_h[i]), float(u_l[i]), float(u_c[i])
            vol_v, to_v = float(u_v[i]), float(u_to[i])
            bv_v, sv_v, hs_v = float(u_bv[i]), float(u_sv[i]), int(u_hs[i])
            if cur.bucket is not None and b == cur.bucket:
                cur.h, cur.l, cur.c = max(cur.h, h_v), min(cur.l, l_v), c_v
                cur.v += vol_v
                cur.to += to_v
                cur.bv += bv_v
                cur.sv += sv_v
                if hs_v:
                    cur.hs = 1
            elif cur.bucket is None or b > cur.bucket:
                self._commit_current()
                self._start_bucket(b, o_v, h_v, l_v, c_v, vol_v, to_v, bv_v, sv_v, hs_v)
            else:
                self._add_ooo_summary(
                    b, int(t_arr[starts[i]]), int(t_arr[ends[i]]),
                    o_v, h_v, l_v, c_v, vol_v, to_v, bv_v, sv_v, hs_v,
                )

    def add_arrays(
        self,
        times: np.ndarray,
        prices: np.ndarray,
        sizes: np.ndarray,
        sides: np.ndarray | None = None,
    ) -> None:
        """Vectorized C-speed ingestion of a chunk of trade ticks."""
        if len(times) == 0:
            return
        t_arr = np.asarray(times, dtype=np.int64)
        p_arr = np.asarray(prices, dtype=np.float64)
        s_arr = np.asarray(sizes, dtype=np.float64)
        d_arr = np.asarray(sides, dtype=np.int8) if sides is not None else np.zeros(len(t_arr), dtype=np.int8)
        mask = np.isfinite(p_arr) & (p_arr > 0.0) & np.isfinite(s_arr) & (s_arr > 0.0)
        if self.start is not None:
            mask &= t_arr >= self.start
        if self.end is not None:
            mask &= t_arr < self.end
        if not mask.any():
            return
        t_arr, p_arr, s_arr, d_arr = t_arr[mask], p_arr[mask], s_arr[mask], d_arr[mask]
        if len(t_arr) > 1 and bool(np.any(t_arr[1:] < t_arr[:-1])):
            order = np.argsort(t_arr, kind="mergesort")
            t_arr, p_arr, s_arr, d_arr = t_arr[order], p_arr[order], s_arr[order], d_arr[order]
        if bool(np.any(d_arr != 0)):
            self._any_side = True
        starts, ends, u_b = _segment_bucket_bounds(t_arr, self.step_ns)
        self._append_trade_buckets(
            t_arr, starts, ends, u_b, p_arr[starts],
            np.fmax.reduceat(p_arr, starts), np.fmin.reduceat(p_arr, starts), p_arr[ends],
            np.add.reduceat(s_arr, starts),
            np.add.reduceat(p_arr * s_arr, starts),
            np.add.reduceat(np.where(d_arr > 0, s_arr, 0.0), starts),
            np.add.reduceat(np.where(d_arr < 0, s_arr, 0.0), starts),
            (np.add.reduceat((d_arr != 0).astype(np.int64), starts) > 0).astype(np.uint8),
        )

    def _build_columns(
        self,
        t_arr: np.ndarray,
        o_arr: np.ndarray,
        h_arr: np.ndarray,
        l_arr: np.ndarray,
        c_arr: np.ndarray,
        v_arr: np.ndarray,
        to_arr: np.ndarray,
        bv_arr: np.ndarray,
        sv_arr: np.ndarray,
        hs_arr: np.ndarray,
    ) -> bars.Columns:
        if len(t_arr) == 0:
            return bars.empty()
        cols: bars.Columns = {
            "time": t_arr,
            "close_time": t_arr + self.step_ns,
            "open": o_arr,
            "high": h_arr,
            "low": l_arr,
            "close": c_arr,
            "volume": bars.clean_sum(v_arr),
            "turnover": bars.clean_sum(to_arr),
        }
        has_side_mask = hs_arr != 0
        if bool(has_side_mask.any()):
            buy_clean = np.where(has_side_mask, bars.clean_sum(bv_arr), np.nan)
            sell_clean = np.where(has_side_mask, bars.clean_sum(sv_arr), np.nan)
            delta_clean = np.where(has_side_mask, bars.clean_sum(bv_arr - sv_arr), np.nan)
            cols["buyVolume"] = buy_clean
            cols["sellVolume"] = sell_clean
            cols["delta"] = delta_clean
        return cols

    def drain_before(self, cutoff_ns: int) -> bars.Columns:
        """Flush and remove all buffered buckets strictly before ``cutoff_ns`` to bound RAM."""
        if self._cur.bucket is not None and self._cur.bucket < cutoff_ns:
            self._commit_current()
        buf = self._buf
        n = len(buf.times)
        ooo_keys = [b for b in self._ooo if b < cutoff_ns]
        if n == 0 and not ooo_keys:
            return bars.empty()
        t_all = np.frombuffer(buf.times, dtype=np.int64)
        split = int(np.searchsorted(t_all, cutoff_ns, side="left"))
        if split == 0 and not ooo_keys:
            return bars.empty()
        t_arr, o_arr, h_arr, l_arr, c_arr, v_arr = buf.to_numpy(split)
        to_arr = np.frombuffer(buf.turnovers, dtype=np.float64)[:split].copy()
        bv_arr = np.frombuffer(buf.buy_vols, dtype=np.float64)[:split].copy()
        sv_arr = np.frombuffer(buf.sell_vols, dtype=np.float64)[:split].copy()
        hs_arr = np.frombuffer(buf.has_side, dtype=np.uint8)[:split].copy()
        if split > 0:
            buf.drop_prefix(split)
            buf.turnovers = array.array("d", buf.turnovers[split:])
            buf.buy_vols = array.array("d", buf.buy_vols[split:])
            buf.sell_vols = array.array("d", buf.sell_vols[split:])
            buf.has_side = array.array("B", buf.has_side[split:])
        if ooo_keys:
            drained_ooo = {b: self._ooo.pop(b) for b in ooo_keys}
            return self._merge_and_build(
                t_arr, o_arr, h_arr, l_arr, c_arr, v_arr, to_arr, bv_arr, sv_arr, hs_arr, drained_ooo
            )
        return self._build_columns(t_arr, o_arr, h_arr, l_arr, c_arr, v_arr, to_arr, bv_arr, sv_arr, hs_arr)

    def _merge_and_build(
        self,
        t_arr: np.ndarray,
        o_arr: np.ndarray,
        h_arr: np.ndarray,
        l_arr: np.ndarray,
        c_arr: np.ndarray,
        v_arr: np.ndarray,
        to_arr: np.ndarray,
        bv_arr: np.ndarray,
        sv_arr: np.ndarray,
        hs_arr: np.ndarray,
        ooo: dict[int, list[Any]],
    ) -> bars.Columns:
        keys, cols = _merge_sorted_and_ooo(
            t_arr,
            (o_arr, h_arr, l_arr, c_arr, v_arr, to_arr, bv_arr, sv_arr, hs_arr),
            ooo,
            num_fields=9,
            or_fields=(8,),
        )
        return self._build_columns(
            keys, cols[0], cols[1], cols[2], cols[3], cols[4], cols[5], cols[6], cols[7],
            cols[8].astype(np.uint8),
        )

    def finish(self) -> bars.Columns:
        self._commit_current()
        buf = self._buf
        if len(buf.times) == 0 and not self._ooo:
            return bars.empty()
        t_arr, o_arr, h_arr, l_arr, c_arr, v_arr = buf.to_numpy()
        to_arr = np.frombuffer(buf.turnovers, dtype=np.float64).copy()
        bv_arr = np.frombuffer(buf.buy_vols, dtype=np.float64).copy()
        sv_arr = np.frombuffer(buf.sell_vols, dtype=np.float64).copy()
        hs_arr = np.frombuffer(buf.has_side, dtype=np.uint8).copy()
        ooo = dict(self._ooo)
        self._reset_buffers()
        if ooo:
            return self._merge_and_build(t_arr, o_arr, h_arr, l_arr, c_arr, v_arr, to_arr, bv_arr, sv_arr, hs_arr, ooo)
        return self._build_columns(t_arr, o_arr, h_arr, l_arr, c_arr, v_arr, to_arr, bv_arr, sv_arr, hs_arr)

    def _reset_buffers(self) -> None:
        self._buf = _TradeBuffers()
        self._cur = _ActiveTradeBucket()
        self._ooo.clear()


def aggregate_quotes_columns(
    cols: bars.Columns,
    step_ns: int = NS,
    *,
    price_mode: str = "mid",
    price_decimals: int | None = None,
    spread_decimals: int | None = None,
    start: int | None = None,
    end: int | None = None,
) -> bars.Columns:
    """Aggregate quote columns ``{time, bid, ask[, volume]}`` into OHLCV+spread bars."""
    if not cols or not bars.length(cols):
        return bars.empty()
    agg = QuoteBarAggregator(
        step_ns,
        price_mode=price_mode,
        price_decimals=price_decimals,
        spread_decimals=spread_decimals,
        start=start,
        end=end,
    )
    agg.add_arrays(cols["time"], cols["bid"], cols["ask"], cols.get("volume"))
    return agg.finish()


def aggregate_trades_columns(
    cols: bars.Columns,
    step_ns: int = NS,
    *,
    start: int | None = None,
    end: int | None = None,
) -> bars.Columns:
    """Aggregate trade columns ``{time, price, size[, side]}`` into OHLCV+flow bars."""
    if not cols or not bars.length(cols):
        return bars.empty()
    agg = TradeBarAggregator(step_ns, start=start, end=end)
    agg.add_arrays(cols["time"], cols["price"], cols["size"], cols.get("side"))
    return agg.finish()


def _local_day_capability(
    market,
    instrument: dict[str, Any] | None,
    capability: str,
    start: int,
    end: int,
    *,
    price_basis: str | None = None,
    environment: str = "production",
) -> bars.Columns | None:
    if market is None or instrument is None or end <= start:
        return None
    store = getattr(market, "store", None)
    inst_id = instrument.get("instrumentId")
    if store is None or not inst_id:
        return None
    for key in store.keys(inst_id, environment=environment):
        if key.capability != capability or key.import_id is not None:
            continue
        if price_basis is not None and key.price_basis != price_basis:
            continue
        pointer = store.pointer(key)
        if not pointer or not pointer.get("parts"):
            continue
        spans = list(pointer.get("spans") or [])
        if spans and not Spans.missing(spans, start, end):
            return store.read(key, start, end)
    return None


def local_day_quotes(
    market,
    instrument: dict[str, Any] | None,
    start: int,
    end: int,
    *,
    environment: str = "production",
) -> bars.Columns | None:
    """Return local stored ``quotes`` if ``market.store`` already holds complete coverage for ``[start, end)``."""
    return _local_day_capability(market, instrument, "quotes", start, end, environment=environment)


def local_day_trades(
    market,
    instrument: dict[str, Any] | None,
    start: int,
    end: int,
    *,
    environment: str = "production",
) -> bars.Columns | None:
    """Return local stored ``trades`` if ``market.store`` already holds complete coverage for ``[start, end)``."""
    return _local_day_capability(market, instrument, "trades", start, end, price_basis="last", environment=environment)


class DaySpillBuffer:
    """Spills per-day aggregated bar columns to temporary Parquet files so monthly streams stay < 80 MiB."""

    def __init__(self, base_dir: Path | None = None) -> None:
        root = base_dir if base_dir is not None else Path(tempfile.gettempdir())
        root.mkdir(parents=True, exist_ok=True)
        self.dir = root / f"talyx_spill_{uuid.uuid4().hex[:12]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._files: dict[int, Path] = {}

    def write_columns(self, cols: bars.Columns) -> None:
        """Split ``cols`` by UTC day and merge-write each day into its temporary Parquet file."""
        if not cols or not bars.length(cols):
            return
        times = cols["time"]
        days = (times // DAY_NS) * DAY_NS
        for day_start in np.unique(days).tolist():
            day_ns = int(day_start)
            mask = days == day_ns
            part = bars.take(cols, mask)
            path = self._files.get(day_ns)
            if path is not None and path.is_file():
                existing = _read_parquet_columns(path)
                part = bars.merge(existing, part)
            else:
                path = self.dir / f"day_{day_ns}.parquet"
                self._files[day_ns] = path
            _write_parquet_columns(path, part)

    def days(self) -> list[int]:
        return sorted(self._files)

    def read_day(self, day_ns: int) -> bars.Columns:
        """Read one spilled UTC day without deleting it so monthly caches serve multiple slices."""
        path = self._files.get(day_ns)
        if path is None or not path.is_file():
            return bars.empty()
        return _read_parquet_columns(path)

    def pop_day(self, day_ns: int) -> bars.Columns:
        path = self._files.pop(day_ns, None)
        if path is None or not path.is_file():
            return bars.empty()
        try:
            return _read_parquet_columns(path)
        finally:
            path.unlink(missing_ok=True)
            if not self._files:
                self.cleanup()

    def cleanup(self) -> None:
        self._files.clear()
        shutil.rmtree(self.dir, ignore_errors=True)


ROLLOVER_GRACE_NS = 250_000_000
ROLLOVER_MAX_SKEW_NS = 300 * 1_000_000_000
_ROLLOVER_MAX_STEP_NS = 2 * 1_000_000_000


class _RolloverClock:
    """Track local-vs-exchange clock offset + transport lag so wall-clock bar closes never fire mid-second."""

    def __init__(self) -> None:
        self._offset_ns: float | None = None

    def observe(self, event_ts_ns: int, local_now_ns: int) -> None:
        sample = float(local_now_ns - event_ts_ns)
        if abs(sample) >= ROLLOVER_MAX_SKEW_NS:
            return
        if self._offset_ns is None:
            self._offset_ns = sample
            return
        # Cap upward spike per packet so a multi-second WS stall cannot pin bars open for seconds afterward.
        bounded = min(sample, self._offset_ns + _ROLLOVER_MAX_STEP_NS)
        alpha = 0.25 if bounded > self._offset_ns else 0.10
        self._offset_ns += alpha * (bounded - self._offset_ns)

    def exchange_now(self, local_now_ns: int) -> int:
        if self._offset_ns is None:
            return local_now_ns
        return local_now_ns - int(self._offset_ns)

    def timeout_s(
        self,
        next_close_ns: int | None,
        local_now_ns: int,
        *,
        grace_ns: int = ROLLOVER_GRACE_NS,
    ) -> float | None:
        if next_close_ns is None:
            return None
        est_now = self.exchange_now(local_now_ns)
        if abs(est_now - next_close_ns) >= ROLLOVER_MAX_SKEW_NS:
            return None
        return max(0.01, (next_close_ns + grace_ns - est_now) / 1e9)


class LiveQuoteBarTracker:
    """Shared live quote-to-bar rollover accumulator (used by Swissquote/Dukascopy and MT5 live 1s bars)."""

    def __init__(self, *, tick_volume: float = 0.0) -> None:
        self.tick_volume = float(tick_volume)
        self._open: int | None = None
        self._close: int = 0
        self._o = self._h = self._l = self._c = self._v = 0.0
        self._sp_sum = 0.0
        self._sp_cnt = 0
        self._last_closed_open: int | None = None
        self._clock = _RolloverClock()

    def observe_time(self, event_ts_ns: int, local_now_ns: int) -> None:
        self._clock.observe(event_ts_ns, local_now_ns)

    def rollover_timeout(self, local_now_ns: int, *, grace_ns: int = ROLLOVER_GRACE_NS) -> float | None:
        return self._clock.timeout_s(self.next_close_ns(), local_now_ns, grace_ns=grace_ns)

    def _row(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "time": int(self._open or 0),
            "close_time": int(self._close),
            "open": float(self._o),
            "high": float(self._h),
            "low": float(self._l),
            "close": float(self._c),
            "volume": float(self._v),
        }
        if self._sp_cnt > 0:
            row["spread"] = float(self._sp_sum / self._sp_cnt)
        return row

    def update(self, bucket: int, bucket_end: int, px: float, spread: float | None) -> list[dict[str, Any]]:
        """Ingest one live quote into ``[bucket, bucket_end)`` and return ``bar`` events to emit."""
        if self._last_closed_open is not None and bucket <= self._last_closed_open:
            return []
        events: list[dict[str, Any]] = []
        if self._open is None:
            self._open, self._close = bucket, bucket_end
            self._o = self._h = self._l = self._c = px
            self._v = self.tick_volume
            self._sp_sum, self._sp_cnt = (spread, 1) if spread is not None else (0.0, 0)
        elif bucket > self._open:
            events.append({"type": "bar", "row": self._row(), "closed": True})
            self._last_closed_open = self._open
            self._open, self._close = bucket, bucket_end
            self._o = self._h = self._l = self._c = px
            self._v = self.tick_volume
            self._sp_sum, self._sp_cnt = (spread, 1) if spread is not None else (0.0, 0)
        elif bucket < self._open:
            return events
        else:
            self._h = max(self._h, px)
            self._l = min(self._l, px)
            self._c = px
            self._v += self.tick_volume
            if spread is not None:
                self._sp_sum += spread
                self._sp_cnt += 1
        events.append({"type": "bar", "row": self._row(), "closed": False})
        return events

    def next_close_ns(self) -> int | None:
        return self._close if self._open is not None else None

    def flush_closed(self, now: int) -> dict[str, Any] | None:
        """Close and emit the forming bar when estimated exchange time has passed its ``close_time``."""
        if self._open is None or self._clock.exchange_now(now) < self._close:
            return None
        row = self._row()
        self._last_closed_open = self._open
        self._open = None
        self._close = 0
        self._sp_sum = 0.0
        self._sp_cnt = 0
        return {"type": "bar", "row": row, "closed": True}


class LiveTradeBarTracker:
    """Shared live trade-to-bar rollover accumulator (used by ``trade_stream_bars``, Binance aggTrade, Coinbase)."""

    def __init__(self, step_ns: int, *, include_turnover: bool = True) -> None:
        self.step_ns = int(step_ns)
        self.include_turnover = include_turnover
        self.current: dict[str, Any] | None = None
        self._seen_ids: set[str] = set()
        self._first_order: Any = None
        self._last_order: Any = None
        self._last_closed_open: int | None = None
        self._clock = _RolloverClock()

    def observe_time(self, event_ts_ns: int, local_now_ns: int) -> None:
        self._clock.observe(event_ts_ns, local_now_ns)

    def rollover_timeout(self, local_now_ns: int, *, grace_ns: int = ROLLOVER_GRACE_NS) -> float | None:
        return self._clock.timeout_s(self.next_close_ns(), local_now_ns, grace_ns=grace_ns)

    def _new_bar(
        self, bucket: int, px: float, amt: float, side_int: int, tid: str, *, order_key: Any = None
    ) -> dict[str, Any]:
        self._seen_ids.clear()
        if tid:
            self._seen_ids.add(tid)
        self._first_order = order_key
        self._last_order = order_key
        bar: dict[str, Any] = {
            "time": bucket,
            "close_time": bucket + self.step_ns,
            "open": px,
            "high": px,
            "low": px,
            "close": px,
            "volume": amt,
        }
        if self.include_turnover:
            bar["turnover"] = px * amt
        if side_int != 0:
            bar["buyVolume"] = amt if side_int > 0 else 0.0
            bar["sellVolume"] = amt if side_int < 0 else 0.0
            bar["delta"] = bar["buyVolume"] - bar["sellVolume"]
        return bar

    def add(
        self,
        ts_ns: int,
        px: float,
        amt: float,
        side_int: int,
        tid: str = "",
        *,
        order_key: Any = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return ``(closed_bar_or_none, updated)`` for one live trade."""
        bucket = ts_ns - (ts_ns % self.step_ns)
        if self._last_closed_open is not None and bucket <= self._last_closed_open:
            return None, False
        if self.current is None:
            self.current = self._new_bar(bucket, px, amt, side_int, tid, order_key=order_key)
            return None, True
        if bucket > self.current["time"]:
            closed = self.current
            self._last_closed_open = int(closed["time"])
            self.current = self._new_bar(bucket, px, amt, side_int, tid, order_key=order_key)
            return closed, True
        if bucket < self.current["time"]:
            return None, False
        if tid:
            if tid in self._seen_ids:
                return None, False
            self._seen_ids.add(tid)
        cur = self.current
        if order_key is not None and self._first_order is not None:
            if order_key < self._first_order:
                self._first_order = order_key
                cur["open"] = px
            if order_key >= self._last_order:
                self._last_order = order_key
                cur["close"] = px
        else:
            cur["close"] = px
        cur["high"] = max(cur["high"], px)
        cur["low"] = min(cur["low"], px)
        cur["volume"] += amt
        if self.include_turnover:
            cur["turnover"] += px * amt
        if side_int != 0:
            cur.setdefault("buyVolume", 0.0)
            cur.setdefault("sellVolume", 0.0)
            if side_int > 0:
                cur["buyVolume"] += amt
            else:
                cur["sellVolume"] += amt
            cur["delta"] = cur["buyVolume"] - cur["sellVolume"]
        return None, True

    def next_close_ns(self) -> int | None:
        return int(self.current["close_time"]) if self.current is not None else None

    def flush_closed(self, now: int) -> dict[str, Any] | None:
        """Close and return the forming bar row when estimated exchange time has passed its ``close_time``."""
        if self.current is None or self._clock.exchange_now(now) < int(self.current["close_time"]):
            return None
        closed = self.current
        self._last_closed_open = int(closed["time"])
        self.current = None
        self._seen_ids.clear()
        self._first_order = None
        self._last_order = None
        return closed


def _write_parquet_columns(path: Path, cols: bars.Columns) -> None:
    arrays = {name: pa.array(values) for name, values in cols.items()}
    pq.write_table(pa.table(arrays), path, compression="zstd")


def _read_parquet_columns(path: Path) -> bars.Columns:
    table = pq.read_table(path)
    out: bars.Columns = {}
    for name in table.column_names:
        arr = table.column(name).to_numpy(zero_copy_only=False)
        if name in ("time", "close_time"):
            out[name] = np.asarray(arr, dtype=np.int64)
        else:
            out[name] = np.asarray(arr, dtype=np.float64)
    return out
