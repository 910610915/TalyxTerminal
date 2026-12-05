"""CFD quote-tick streaming, M1 OHLC synthetic quotes, `QuoteWranglerCache`, and strict 3-tier execution mode dispatch."""
from __future__ import annotations

import math
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.ipc as ipc
import pyarrow.parquet as pq

NS_SECOND = 1_000_000_000
NS_MINUTE = 60 * NS_SECOND
DEFAULT_QUOTE_SIZE = 10_000_000.0
DEFAULT_CHUNK_SIZE = 500_000
CFD_EXECUTION_MODES = ("ticks", "m1", "bars")


# --------------------------------------------------------------------------- Strict 3-tier CFD execution mode dispatch
def resolve_cfd_execution_mode(
    exec_mode: str | None,
    *,
    quote_files: dict | None = None,
    m1_bars_path: str | Path | None = None,
    has_m1_bars: bool = False,
    has_bar_execution: bool = False,
) -> str:
    """Resolve and strictly validate the CFD execution tier (`ticks`, `m1`, or `bars`) with zero silent fallback."""
    mode = exec_mode
    if mode is None:
        if quote_files:
            mode = "ticks"
        elif m1_bars_path:
            mode = "m1"
        elif has_bar_execution:
            mode = "bars"
        else:
            mode = "ticks"
    if mode not in CFD_EXECUTION_MODES:
        raise ValueError(f"Unsupported CFD execution mode: {mode!r}")
    if mode == "ticks" and not quote_files:
        raise ValueError(
            "Real ticks CFD execution requires quote tick data (quoteFiles); "
            "switch CFD execution mode to 1-minute OHLC or Strategy bars (coarse), or choose a range with tick history."
        )
    if mode == "m1" and not m1_bars_path and not has_m1_bars:
        raise ValueError(
            "1-minute OHLC execution requires 1-minute bar data; "
            "switch CFD execution mode to Strategy bars (coarse) to run on strategy timeframe bars."
        )
    return mode


def dispatch_cfd_execution_mode(
    exec_mode: str | None,
    *,
    on_ticks: Callable[[], object],
    on_m1: Callable[[], object],
    on_bars: Callable[[], object],
    quote_files: dict | None = None,
    m1_bars_path: str | Path | None = None,
    has_m1_bars: bool = False,
    has_bar_execution: bool = False,
):
    """Strictly dispatch one of `ticks`, `m1`, or `bars` handlers without silently degrading to a coarser tier."""
    mode = resolve_cfd_execution_mode(
        exec_mode,
        quote_files=quote_files,
        m1_bars_path=m1_bars_path,
        has_m1_bars=has_m1_bars,
        has_bar_execution=has_bar_execution,
    )
    handlers = {"ticks": on_ticks, "m1": on_m1, "bars": on_bars}
    return handlers[mode]()


# --------------------------------------------------------------------------- Fast Arrow Decimal128 & QuoteTick wrangling
def fast_dec128_16(values: np.ndarray, precision: int) -> pa.Array:
    """Exact vectorized non-negative float64 -> Arrow `decimal128(38, 16)` without float precision drift."""
    prec = int(precision)
    if prec < 0 or prec > 16:
        raise ValueError(f"fast_dec128_16 precision must be in [0, 16], got {precision}")
    arr = np.asarray(values, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return pa.array([], type=pa.decimal128(38, 16))
    if not np.all(np.isfinite(arr)):
        raise ValueError("fast_dec128_16 requires finite values")
    if np.any(arr < 0):
        raise ValueError("fast_dec128_16 requires non-negative values")
    scale = 10 ** prec
    scaled = np.rint(arr * scale).astype(np.int64)
    factor = 10 ** (16 - prec)
    u = scaled.astype(np.uint64)
    u_lo = u & np.uint64(0xFFFFFFFF)
    u_hi = u >> np.uint64(32)
    f_lo = np.uint64(factor & 0xFFFFFFFF)
    f_hi = np.uint64(factor >> 32)
    p0 = u_lo * f_lo
    p1 = u_lo * f_hi
    p2 = u_hi * f_lo
    p3 = u_hi * f_hi
    mid = (p0 >> np.uint64(32)) + (p1 & np.uint64(0xFFFFFFFF)) + (p2 & np.uint64(0xFFFFFFFF))
    lo = (p0 & np.uint64(0xFFFFFFFF)) | (mid << np.uint64(32))
    hi = p3 + (p1 >> np.uint64(32)) + (p2 >> np.uint64(32)) + (mid >> np.uint64(32))
    out = np.empty((n, 2), dtype=np.uint64)
    out[:, 0] = lo
    out[:, 1] = hi
    return pa.Array.from_buffers(pa.decimal128(38, 16), n, [None, pa.py_buffer(out.view(np.uint8).ravel())])


class QuoteWranglerCache:
    """Reuses pre-allocated constant size arrays across streaming chunks for high-throughput `QuoteTickDataWrangler`."""

    def __init__(self, instrument_id: str, price_precision: int, size_precision: int, default_size: float = DEFAULT_QUOTE_SIZE):
        from nautilus_trader.persistence import QuoteTickDataWrangler

        self.instrument_id = instrument_id
        self.price_precision = int(price_precision)
        self.size_precision = int(size_precision)
        self.default_size = float(default_size)
        self.wrangler = QuoteTickDataWrangler(instrument_id, self.price_precision, self.size_precision)
        self._size_buf: pa.Array | None = None

    def _sizes(self, n: int) -> pa.Array:
        if self._size_buf is None or len(self._size_buf) < n:
            alloc = max(n, DEFAULT_CHUNK_SIZE)
            self._size_buf = fast_dec128_16(np.full(alloc, self.default_size, dtype=np.float64), self.size_precision)
        return self._size_buf.slice(0, n)

    def wrangle(self, times_ns: np.ndarray, bids: np.ndarray, asks: np.ndarray) -> list:
        n = len(times_ns)
        if n == 0:
            return []
        ts = pa.array(np.asarray(times_ns, dtype=np.uint64), type=pa.uint64())
        sz = self._sizes(n)
        table = pa.table({
            "bid_price": fast_dec128_16(bids, self.price_precision),
            "ask_price": fast_dec128_16(asks, self.price_precision),
            "bid_size": sz,
            "ask_size": sz,
            "ts_event": ts,
            "ts_init": ts,
        })
        sink = pa.BufferOutputStream()
        with ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
        return self.wrangler.process_record_batch_bytes(sink.getvalue().to_pybytes())


def iter_wrangled_quote_chunks(
    cache: QuoteWranglerCache,
    paths: list[str | Path],
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
    batch_size: int = DEFAULT_CHUNK_SIZE,
):
    """Stream `(chunk_end_ns, quote_ticks)` with 1-chunk background prefetch so Parquet I/O and Arrow wrangling
    overlap with Nautilus Rust `engine.run(streaming=True)` (peak RAM stays bounded to at most 2 chunks)."""
    from concurrent.futures import ThreadPoolExecutor

    def _produce(t_arr, b_arr, a_arr):
        return int(t_arr[-1]), len(t_arr), float(b_arr[-1]), float(a_arr[-1]), cache.wrangle(t_arr, b_arr, a_arr)

    batches = iter_quote_parquet_batches(paths, start_ns=start_ns, end_ns=end_ns, batch_size=batch_size)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            first = next(batches)
        except StopIteration:
            return
        pending = pool.submit(_produce, *first)
        for nxt in batches:
            result = pending.result()
            pending = pool.submit(_produce, *nxt)
            yield result
        yield pending.result()


def matching_row_groups(meta, time_col_idx: int, start_ns: int | None, end_ns: int | None) -> list[int]:
    """Return row-group indices whose min/max `time` statistics overlap `[start_ns, end_ns]`."""
    selected: list[int] = []
    for rg in range(meta.num_row_groups):
        if start_ns is not None or end_ns is not None:
            stats = meta.row_group(rg).column(time_col_idx).statistics
            if stats is not None and stats.has_min_max:
                if end_ns is not None and int(stats.min) > end_ns:
                    continue
                if start_ns is not None and int(stats.max) < start_ns:
                    continue
        selected.append(rg)
    return selected


def index_quote_files(paths: list[str | Path]) -> list[dict]:
    """Pre-open Parquet quote files and cache per-row-group `(min_ns, max_ns, num_rows)` metadata once."""
    indexed: list[dict] = []
    for raw_path in paths:
        pf = pq.ParquetFile(raw_path)
        meta = pf.metadata
        if meta.num_row_groups == 0:
            continue
        time_idx = pf.schema_arrow.get_field_index("time")
        if time_idx < 0:
            time_idx = 0
        rg_info: list[tuple[int, int | None, int | None, int]] = []
        file_min: int | None = None
        file_max: int | None = None
        for rg in range(meta.num_row_groups):
            rg_meta = meta.row_group(rg)
            stats = rg_meta.column(time_idx).statistics
            lo = int(stats.min) if (stats is not None and stats.has_min_max) else None
            hi = int(stats.max) if (stats is not None and stats.has_min_max) else None
            rg_info.append((rg, lo, hi, int(rg_meta.num_rows)))
            if lo is not None:
                file_min = lo if file_min is None else min(file_min, lo)
            if hi is not None:
                file_max = hi if file_max is None else max(file_max, hi)
        indexed.append({"pf": pf, "min_ns": file_min, "max_ns": file_max, "row_groups": rg_info})
    return indexed


def overlapping_quote_rows(indexed: list[dict], start_ns: int, end_ns: int) -> int:
    """Estimate row count across pre-indexed files proportionally by time overlap with `[start_ns, end_ns]`."""
    if end_ns < start_ns:
        return 0
    total = 0
    for entry in indexed:
        if entry["min_ns"] is not None and entry["min_ns"] > end_ns:
            continue
        if entry["max_ns"] is not None and entry["max_ns"] < start_ns:
            continue
        for _rg, lo, hi, num_rows in entry["row_groups"]:
            if num_rows <= 0:
                continue
            if lo is not None and lo > end_ns:
                continue
            if hi is not None and hi < start_ns:
                continue
            if lo is not None and hi is not None and hi > lo:
                overlap_lo = max(lo, start_ns)
                overlap_hi = min(hi, end_ns)
                if overlap_hi < overlap_lo:
                    continue
                frac = min(1.0, max(0.0, (overlap_hi - overlap_lo) / (hi - lo)))
                total += max(1, int(math.ceil(num_rows * frac)))
            else:
                total += num_rows
    return total


def _iter_selected_quote_batches(
    pf: pq.ParquetFile,
    selected: list[int],
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
    batch_size: int = DEFAULT_CHUNK_SIZE,
    with_flags: bool = False,
):
    """Stream filtered quote batches from already-selected row groups of one ParquetFile."""
    if not selected:
        return
    cols = ["time", "bid", "ask", "flags"] if with_flags else ["time", "bid", "ask"]
    for batch in pf.iter_batches(batch_size=batch_size, row_groups=selected, columns=cols):
        times = batch.column("time").to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
        bids = batch.column("bid").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        asks = batch.column("ask").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        flags = batch.column("flags").to_numpy(zero_copy_only=False).astype(np.int32, copy=False) if with_flags else None
        mask = np.isfinite(bids) & np.isfinite(asks) & (bids > 0) & (asks > 0)
        if start_ns is not None:
            mask &= times >= start_ns
        if end_ns is not None:
            mask &= times <= end_ns
        if not mask.all():
            times, bids, asks = times[mask], bids[mask], asks[mask]
            if flags is not None:
                flags = flags[mask]
        if len(times):
            if with_flags:
                yield times, bids, asks, flags
            else:
                yield times, bids, asks


def iter_indexed_quote_batches(
    indexed: list[dict],
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
    batch_size: int = DEFAULT_CHUNK_SIZE,
    with_flags: bool = False,
):
    """Stream filtered quote batches from pre-indexed files, skipping non-overlapping files and row groups."""
    for entry in indexed:
        if end_ns is not None and entry["min_ns"] is not None and entry["min_ns"] > end_ns:
            continue
        if start_ns is not None and entry["max_ns"] is not None and entry["max_ns"] < start_ns:
            continue
        selected = [
            rg
            for rg, lo, hi, _rows in entry["row_groups"]
            if not (end_ns is not None and lo is not None and lo > end_ns)
            and not (start_ns is not None and hi is not None and hi < start_ns)
        ]
        yield from _iter_selected_quote_batches(
            entry["pf"], selected, start_ns=start_ns, end_ns=end_ns, batch_size=batch_size, with_flags=with_flags
        )


def iter_quote_parquet_batches(
    paths: list[str | Path],
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
    batch_size: int = DEFAULT_CHUNK_SIZE,
    with_flags: bool = False,
):
    """Stream `(times_ns, bids, asks)` (or `(times_ns, bids, asks, flags)` when `with_flags=True`) NumPy arrays
    from immutable monthly quote Parquet files (`time`, `bid`, `ask`, `flags`), skipping non-overlapping row groups."""
    for raw_path in paths:
        pf = pq.ParquetFile(raw_path)
        meta = pf.metadata
        if meta.num_row_groups == 0:
            continue
        time_idx = pf.schema_arrow.get_field_index("time")
        if time_idx < 0:
            time_idx = 0
        selected = matching_row_groups(meta, time_idx, start_ns, end_ns)
        yield from _iter_selected_quote_batches(
            pf, selected, start_ns=start_ns, end_ns=end_ns, batch_size=batch_size, with_flags=with_flags
        )


def synthesize_m1_quotes(
    times_ns: np.ndarray,
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    spreads: np.ndarray | None,
    point: float,
    bar_duration_ns: int = NS_MINUTE,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Synthesize 4 QuoteTicks per M1 bar matching MT5's 1-minute OHLC model (`Ask = Bid + spread * point`).

    - Bullish bar (`close >= open`): Open -> Low -> High -> Close
    - Bearish bar (`close < open`): Open -> High -> Low -> Close
    """
    n = len(times_ns)
    if n == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
    t0 = np.asarray(times_ns, dtype=np.int64)
    o = np.asarray(opens, dtype=np.float64)
    h = np.asarray(highs, dtype=np.float64)
    lo = np.asarray(lows, dtype=np.float64)
    c = np.asarray(closes, dtype=np.float64)
    sp = np.zeros(n, dtype=np.float64) if spreads is None else np.asarray(spreads, dtype=np.float64) * float(point)
    bull = c >= o
    p2 = np.where(bull, lo, h)
    p3 = np.where(bull, h, lo)
    q1 = max(1, bar_duration_ns // 3)
    q2 = max(2, (2 * bar_duration_ns) // 3)
    q3 = max(3, bar_duration_ns - NS_SECOND if bar_duration_ns > NS_SECOND else bar_duration_ns - 1)
    out_t = np.empty(n * 4, dtype=np.int64)
    out_bid = np.empty(n * 4, dtype=np.float64)
    out_sp = np.empty(n * 4, dtype=np.float64)
    out_t[0::4] = t0
    out_t[1::4] = t0 + q1
    out_t[2::4] = t0 + q2
    out_t[3::4] = t0 + q3
    out_bid[0::4] = o
    out_bid[1::4] = p2
    out_bid[2::4] = p3
    out_bid[3::4] = c
    out_sp[0::4] = sp
    out_sp[1::4] = sp
    out_sp[2::4] = sp
    out_sp[3::4] = sp
    return out_t, out_bid, out_bid + out_sp


# --------------------------------------------------------------------------- Hardlink freeze helper
def freeze_quote_file(src: str | Path, dst: str | Path) -> Path:
    """Freeze an immutable monthly quote Parquet file via hardlink (`os.link`) without copying bytes."""
    src_path, dst_path = Path(src), Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        if os.path.samefile(src_path, dst_path):
            return dst_path
        dst_path.unlink()
    try:
        os.link(src_path, dst_path)
    except OSError:
        shutil.copy2(src_path, dst_path)
    return dst_path
