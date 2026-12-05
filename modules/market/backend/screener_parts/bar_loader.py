"""DuckDB daily bar loader, SeriesStore intraday bar loader, corporate-action factor adjustment,
live-quote stitching, and point-in-time financials loader for the Market Screener."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk.i18n import t

from .. import bars
from ..common import DAY_NS, NS, MarketError
from ..public_identity import instant
from ..screener_formula import FINANCIAL_ALIASES, _sql_quote_path

if TYPE_CHECKING:
    from ..screener import Screener

_BAR_COLUMNS = ("open", "high", "low", "close", "volume", "turnover", "buyVolume", "sellVolume")
_ALL_BAR_COLUMNS = (*_BAR_COLUMNS, "delta")
_DEFAULT_PROJ_COLS = frozenset({"open", "high", "low", "close", "volume", "turnover"})
_BarPack = tuple[dict[str, np.ndarray], dict[str, np.ndarray], np.ndarray, np.ndarray, np.ndarray]
_TrimmedBars = tuple[
    dict[str, np.ndarray], np.ndarray, np.ndarray, np.ndarray, np.ndarray,
    np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, int,
]


def empty_bar_matrices(n: int) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    empty2d = np.full((n, 0), np.nan, dtype=np.float64)
    raw = {col: empty2d for col in _ALL_BAR_COLUMNS}
    return raw, dict(raw)


def select_daily_files(daily_dir: Path, as_of_ns: int, lookback_bars: int) -> list[str]:
    """Select yearly merged daily Parquet files covering ``lookback_bars`` ending at ``as_of_ns``."""
    if not daily_dir.is_dir():
        return []
    end_dt = datetime.fromtimestamp(max(as_of_ns, 0) // NS, UTC)
    cal_days = int(lookback_bars * 1.55) + 45
    start_dt = end_dt - timedelta(days=cal_days)
    y0, y1 = start_dt.year, end_dt.year
    files = [
        str(daily_dir / f"{y}.parquet").replace("\\", "/")
        for y in range(y0, y1 + 1)
        if (daily_dir / f"{y}.parquet").is_file()
    ]
    if not files:
        for p in sorted(daily_dir.glob("*.parquet")):
            if p.stem.isdigit() and int(p.stem) <= y1:
                files.append(str(p).replace("\\", "/"))
    return files


def file_sig(factors_path: Path, paths: list[str]) -> tuple[tuple[str, int, int], ...]:
    """Build a cache invalidation signature over daily Parquet files + ``factors.parquet``."""
    sig: list[tuple[str, int, int]] = []
    for p_str in paths:
        try:
            st = os.stat(p_str)
            sig.append((p_str, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((p_str, 0, -1))
    if factors_path.is_file():
        st = factors_path.stat()
        sig.append((str(factors_path), st.st_mtime_ns, st.st_size))
    else:
        sig.append((str(factors_path), 0, -1))
    return tuple(sig)


def load_intraday_bars(
    screener: Screener, records: list[dict[str, Any]], inst_ids: list[str], id_to_idx: dict[str, int],
    adj_modes: list[str], timeframe: str, lookback_bars: int, as_of_ns: int, needs_orderflow: bool,
) -> _BarPack:
    """Load stored non-1d bars (e.g. 1m/5m/15m/1h/4h) directly from SeriesStore."""
    from ..store import SeriesKey

    n = len(records)
    per_inst: list[tuple[int, dict[str, np.ndarray]]] = []
    max_len = 0
    lengths = np.zeros(n, dtype=np.int32)
    last_times = np.zeros(n, dtype=np.int64)
    last_close_times = np.zeros(n, dtype=np.int64)
    for i, rec in enumerate(records):
        session_scope = "continuous" if rec.get("identityVersion") == 1 else "regular"
        key = SeriesKey(rec["instrumentId"], "ohlcv", "last", session_scope, timeframe)
        cols = screener.market.store.last_rows(key, as_of_ns + 1, lookback_bars)
        if not cols or len(cols.get("time", ())) == 0:
            continue
        k = len(cols["time"])
        per_inst.append((i, cols))
        lengths[i] = k
        last_times[i] = int(cols["time"][-1])
        if "close_time" in cols and len(cols["close_time"]):
            last_close_times[i] = int(cols["close_time"][-1])
        if k > max_len:
            max_len = k

    if max_len == 0:
        raw_empty, adj_empty = empty_bar_matrices(n)
        return raw_empty, adj_empty, lengths, last_times, last_close_times

    raw_cols: dict[str, np.ndarray] = {c: np.full((n, max_len), np.nan, dtype=np.float64) for c in _BAR_COLUMNS}
    t_chunks: list[np.ndarray] = []
    inst_chunks: list[np.ndarray] = []
    for i, cols in per_inst:
        k = len(cols["time"])
        sl = slice(max_len - k, max_len)
        for c in _BAR_COLUMNS:
            if c in cols:
                raw_cols[c][i, sl] = np.asarray(cols[c], dtype=np.float64)
        t_chunks.append(np.asarray(cols["time"], dtype=np.int64))
        inst_chunks.append(np.full(k, i, dtype=np.int32))
    raw_cols["delta"] = (
        raw_cols["buyVolume"] - raw_cols["sellVolume"]
        if needs_orderflow
        else np.full((n, 0), np.nan, dtype=np.float64)
    )

    t_arr = np.concatenate(t_chunks)
    row_inst = np.concatenate(inst_chunks)
    change_idx = np.flatnonzero(np.concatenate(([True], row_inst[1:] != row_inst[:-1])))
    run_ends = np.append(change_idx[1:], len(row_inst))
    run_insts = row_inst[change_idx]
    run_lens = (run_ends - change_idx).astype(np.int32)
    adj_cols = screener._apply_factors(
        raw_cols, t_arr, row_inst, change_idx, run_ends, run_insts, run_lens, max_len,
        inst_ids, id_to_idx, adj_modes, as_of_ns,
    )
    return raw_cols, adj_cols, lengths, last_times, last_close_times


def _find_cached_superset(
    bar_items: list[tuple[tuple[Any, ...], Any]], scope_sig: tuple[Any, ...], fsig: tuple[tuple[str, int, int], ...],
    lookback_bars: int, as_of_ns: int, needs_orderflow: bool, needs_poc: bool, proj_cols: frozenset[str],
) -> _BarPack | None:
    for ckey, cval in bar_items:
        c_scope, c_fsig, c_lb, c_asof, c_of, c_poc, c_proj = ckey
        if (
            c_scope == scope_sig
            and c_asof == as_of_ns
            and c_lb >= lookback_bars
            and (c_of or not needs_orderflow)
            and (c_poc or not needs_poc)
            and proj_cols <= c_proj
            and all(item in c_fsig for item in fsig)
        ):
            c_raw, c_adj, c_lens, c_lt, c_lct = cval
            if c_raw["close"].shape[1] >= lookback_bars:
                s_raw = {k: (v[:, -lookback_bars:] if v.shape[1] >= lookback_bars else v) for k, v in c_raw.items()}
                s_adj = {k: (v[:, -lookback_bars:] if v.shape[1] >= lookback_bars else v) for k, v in c_adj.items()}
                return s_raw, s_adj, np.minimum(c_lens, lookback_bars), c_lt, c_lct
    return None


def _query_bars_duckdb(
    screener: Screener, daily_files: list[str], inst_ids: list[str], load_cols: list[str],
    lookback_bars: int, as_of_ns: int, needs_poc: bool,
) -> pa.Table:
    n = len(inst_ids)
    select_parts = ["s.idx", "d.time"]
    if needs_poc:
        select_parts.append("d.close_time")
    select_parts.extend(f"d.{c}" for c in load_cols)
    files_sql = "[" + ", ".join(_sql_quote_path(f) for f in daily_files) + "]"
    start_cutoff_ns = as_of_ns - (int(lookback_bars * 1.55) + 45) * DAY_NS
    query = f"""
        SELECT {", ".join(select_parts)}
        FROM read_parquet({files_sql}) d
        INNER JOIN _scope_ids s ON d.instrumentId = s.instrumentId
        WHERE d.time >= {start_cutoff_ns} AND d.time <= {as_of_ns}
        ORDER BY s.idx, d.time ASC
    """
    with screener._duck_lock:
        id_tbl = pa.table({
            "instrumentId": pa.array(inst_ids, type=pa.string()),
            "idx": pa.array(np.arange(n, dtype=np.int32), type=pa.int32()),
        })
        screener._duck.register("_scope_ids", id_tbl)
        try:
            return screener._duck.execute(query).to_arrow_table()
        except duckdb.Error as exc:
            raise MarketError("source_unavailable", t("Screener bar query failed: {err}", err=str(exc))) from exc
        finally:
            screener._duck.unregister("_scope_ids")


def _trim_and_scatter_bars(
    arrow_tbl: pa.Table, n: int, load_cols: list[str],
    lookback_bars: int, needs_orderflow: bool, needs_poc: bool,
) -> _TrimmedBars:
    row_inst = arrow_tbl["idx"].to_numpy(zero_copy_only=False).astype(np.int32, copy=False)
    t_arr = arrow_tbl["time"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    ct_arr = arrow_tbl["close_time"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False) if needs_poc else None
    col_arrays = {
        c: arrow_tbl[c].to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        for c in load_cols
    }

    change_idx = np.flatnonzero(np.concatenate(([True], row_inst[1:] != row_inst[:-1])))
    run_ends = np.append(change_idx[1:], len(row_inst))
    run_insts = row_inst[change_idx]
    raw_run_lens = (run_ends - change_idx).astype(np.int32)

    if int(raw_run_lens.max()) > lookback_bars:
        within_raw = np.arange(len(row_inst), dtype=np.int32) - np.repeat(change_idx, raw_run_lens)
        drop_prefix = np.maximum(0, raw_run_lens - lookback_bars)
        keep_mask = within_raw >= np.repeat(drop_prefix, raw_run_lens)
        row_inst = row_inst[keep_mask]
        t_arr = t_arr[keep_mask]
        if ct_arr is not None:
            ct_arr = ct_arr[keep_mask]
        for c in load_cols:
            col_arrays[c] = col_arrays[c][keep_mask]
        change_idx = np.flatnonzero(np.concatenate(([True], row_inst[1:] != row_inst[:-1])))
        run_ends = np.append(change_idx[1:], len(row_inst))
        run_insts = row_inst[change_idx]
        run_lens = (run_ends - change_idx).astype(np.int32)
    else:
        run_lens = raw_run_lens

    max_len = int(run_lens.max()) if len(run_lens) else 0
    lengths = np.zeros(n, dtype=np.int32)
    lengths[run_insts] = run_lens
    last_times = np.zeros(n, dtype=np.int64)
    last_close_times = np.zeros(n, dtype=np.int64)
    last_times[run_insts] = t_arr[run_ends - 1]
    if ct_arr is not None:
        last_close_times[run_insts] = ct_arr[run_ends - 1]

    within_pos = np.arange(len(row_inst), dtype=np.int32) - np.repeat(change_idx, run_lens)
    col_pos = (max_len - np.repeat(run_lens, run_lens)) + within_pos
    flat_idx = row_inst.astype(np.int64) * max_len + col_pos.astype(np.int64)

    empty_unloaded = np.full((n, 0), np.nan, dtype=np.float64)
    raw_cols: dict[str, np.ndarray] = {}
    for col in _BAR_COLUMNS:
        if col in col_arrays:
            mat = np.full((n, max_len), np.nan, dtype=np.float64)
            mat.ravel()[flat_idx] = col_arrays[col]
            raw_cols[col] = mat
        else:
            raw_cols[col] = empty_unloaded
    raw_cols["delta"] = raw_cols["buyVolume"] - raw_cols["sellVolume"] if needs_orderflow else empty_unloaded
    return raw_cols, t_arr, row_inst, change_idx, run_ends, run_insts, run_lens, lengths, last_times, last_close_times, max_len


def load_bars_duckdb(
    screener: Screener, daily_files: list[str], inst_ids: list[str], id_to_idx: dict[str, int],
    adj_modes: list[str], lookback_bars: int, as_of_ns: int, needs_orderflow: bool,
    needs_poc: bool = False, proj_cols: frozenset[str] = _DEFAULT_PROJ_COLS,
) -> _BarPack:
    """Query merged yearly daily Parquet files via DuckDB into right-aligned 2D matrices with cache reuse."""
    n = len(inst_ids)
    scope_sig = (tuple(inst_ids), screener.market.identity.revision)
    fsig = screener._file_sig(daily_files)
    exact_key = (scope_sig, fsig, lookback_bars, as_of_ns, needs_orderflow, needs_poc, proj_cols)
    with screener._cache_lock:
        hit = screener._bar_cache.get(exact_key)
        if hit is not None:
            return dict(hit[0]), dict(hit[1]), hit[2], hit[3], hit[4]
        bar_items = list(screener._bar_cache.items())

    superset = _find_cached_superset(
        bar_items, scope_sig, fsig, lookback_bars, as_of_ns, needs_orderflow, needs_poc, proj_cols,
    )
    if superset is not None:
        return superset

    load_cols = [c for c in _BAR_COLUMNS if c in proj_cols]
    arrow_tbl = _query_bars_duckdb(screener, daily_files, inst_ids, load_cols, lookback_bars, as_of_ns, needs_poc)
    if arrow_tbl.num_rows == 0:
        raw_empty, adj_empty = empty_bar_matrices(n)
        return raw_empty, adj_empty, np.zeros(n, dtype=np.int32), np.zeros(n, dtype=np.int64), np.zeros(n, dtype=np.int64)

    (
        raw_cols, t_arr, row_inst, change_idx, run_ends, run_insts, run_lens,
        lengths, last_times, last_close_times, max_len,
    ) = _trim_and_scatter_bars(arrow_tbl, n, load_cols, lookback_bars, needs_orderflow, needs_poc)

    adj_cols = screener._apply_factors(
        raw_cols, t_arr, row_inst, change_idx, run_ends, run_insts, run_lens, max_len,
        inst_ids, id_to_idx, adj_modes, as_of_ns,
    )
    pack = (raw_cols, adj_cols, lengths, last_times, last_close_times)
    with screener._cache_lock:
        if len(screener._bar_cache) >= 4:
            screener._bar_cache.pop(next(iter(screener._bar_cache)))
        screener._bar_cache[exact_key] = pack
    return dict(raw_cols), dict(adj_cols), lengths, last_times, last_close_times


def apply_factors(
    factors_path: Path, raw_cols: dict[str, np.ndarray], t_arr: np.ndarray, row_inst: np.ndarray,
    change_idx: np.ndarray, run_ends: np.ndarray, run_insts: np.ndarray, run_lens: np.ndarray,
    max_len: int, inst_ids: list[str], id_to_idx: dict[str, int], adj_modes: list[str], as_of_ns: int,
) -> dict[str, np.ndarray]:
    """Compute adjusted bar matrices from ``factors.parquet`` strictly with ``exDate <= as_of_ns``."""
    del row_inst, run_lens, inst_ids
    if not factors_path.is_file() or max_len == 0:
        return raw_cols
    ftbl = pq.read_table(factors_path)
    if ftbl.num_rows == 0:
        return raw_cols

    f_ids = ftbl["instrumentId"].to_pylist()
    f_ex = ftbl["exDate"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    f_ratio = ftbl["ratio"].to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
    f_div = ftbl["dividendFactor"].to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
    by_idx: dict[int, list[tuple[int, float, float]]] = {}
    for iid, ex, rat, divf in zip(f_ids, f_ex.tolist(), f_ratio.tolist(), f_div.tolist(), strict=True):
        if ex > as_of_ns:
            continue
        idx = id_to_idx.get(iid)
        if idx is not None and adj_modes[idx] != "raw":
            by_idx.setdefault(idx, []).append((ex, rat, divf))
    if not by_idx:
        return raw_cols

    copy_cols = ("open", "high", "low", "close", "volume", "buyVolume", "sellVolume", "delta")
    adj_cols = {
        k: (v.copy() if (k in copy_cols and v.shape[1] == max_len) else v)
        for k, v in raw_cols.items()
    }
    price_loaded = [c for c in ("open", "high", "low", "close") if raw_cols[c].shape[1] == max_len]
    vol_loaded = [c for c in ("volume", "buyVolume", "sellVolume", "delta") if raw_cols[c].shape[1] == max_len]
    inst_run = {int(ri): (int(a), int(b)) for ri, a, b in zip(run_insts, change_idx, run_ends, strict=True)}

    for idx, events in by_idx.items():
        bounds = inst_run.get(idx)
        if bounds is None:
            continue
        bar_times = t_arr[bounds[0] : bounds[1]]
        if len(bar_times) == 0 or all(e[0] <= int(bar_times[0]) for e in events):
            continue
        k = len(bar_times)
        ev_t = np.asarray([e[0] for e in events], dtype=np.int64)
        ev_r = np.asarray([e[1] for e in events], dtype=np.float64)
        ev_d = np.asarray([e[2] for e in events], dtype=np.float64)
        p_mult, v_mult = bars.multipliers(bar_times, ev_t, ev_r, ev_d, adj_modes[idx], "latest")
        sl = slice(max_len - k, max_len)
        for col in price_loaded:
            adj_cols[col][idx, sl] = bars.round_adjusted(raw_cols[col][idx, sl] * p_mult)
        for col in vol_loaded:
            adj_cols[col][idx, sl] = np.round(raw_cols[col][idx, sl] * v_mult, 4)
    return adj_cols


def _quote_timestamp_ns(q: dict[str, Any]) -> int:
    raw_ts = q.get("asOfNs") or q.get("asOf") or q.get("time") or 0
    try:
        return int(raw_ts)
    except (ValueError, TypeError):
        try:
            return instant(str(raw_ts), "24_7") or 0
        except MarketError:
            return 0


def stitch_live_quotes(
    records: list[dict[str, Any]],
    raw_cols: dict[str, np.ndarray],
    adj_cols: dict[str, np.ndarray],
    lengths: np.ndarray,
    last_times: np.ndarray,
    live_quotes: dict[str, dict[str, Any]],
) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray], np.ndarray]:
    """Append an intraday stitched bar column for instruments whose live quote is >12h newer than stored bars."""
    n = len(records)
    if n == 0 or raw_cols["close"].shape[1] == 0:
        return raw_cols, adj_cols, lengths
    stitch_idx: list[tuple[int, dict[str, Any]]] = []
    for i, rec in enumerate(records):
        q = live_quotes.get(rec["instrumentId"])
        if not q or q.get("price") is None:
            continue
        if _quote_timestamp_ns(q) > int(last_times[i]) + 12 * 3600 * NS:
            stitch_idx.append((i, q))
    if not stitch_idx:
        return raw_cols, adj_cols, lengths

    base_width = raw_cols["close"].shape[1]
    target_width = base_width + 1

    def _extend(src: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        for col, mat in src.items():
            ext = np.full((n, target_width), np.nan, dtype=np.float64)
            if mat.shape[1] > 0:
                copy_w = min(mat.shape[1], base_width)
                ext[:, base_width - copy_w : base_width] = mat[:, -copy_w:]
            out[col] = ext
        return out

    new_raw, new_adj = _extend(raw_cols), _extend(adj_cols)
    new_len = lengths.copy()
    for i, q in stitch_idx:
        px = float(q["price"])
        op = float(q["open"]) if q.get("open") is not None else px
        hi = float(q["high"]) if q.get("high") is not None else max(op, px)
        lo = float(q["low"]) if q.get("low") is not None else min(op, px)
        vol = float(q["volume"]) if q.get("volume") is not None else np.nan
        to = float(q["turnover"]) if q.get("turnover") is not None else np.nan
        for target in (new_raw, new_adj):
            target["open"][i, -1] = op
            target["high"][i, -1] = hi
            target["low"][i, -1] = lo
            target["close"][i, -1] = px
            target["volume"][i, -1] = vol
            target["turnover"][i, -1] = to
        new_len[i] += 1

    stitched_set = {i for i, _ in stitch_idx}
    for i in range(n):
        if i not in stitched_set:
            for target in (new_raw, new_adj):
                for col in target:
                    target[col][i, 1:] = target[col][i, :-1]
                    target[col][i, 0] = np.nan
    return new_raw, new_adj, new_len


def load_financials_duckdb(
    screener: Screener,
    inst_ids: list[str],
    id_to_idx: dict[str, int],
    requested_metrics: set[str],
    as_of_ns: int,
) -> dict[str, np.ndarray]:
    """Load point-in-time financials strictly enforcing ``knownAt <= as_of_ns``."""
    del id_to_idx
    n = len(inst_ids)
    out: dict[str, np.ndarray] = {m: np.full(n, np.nan, dtype=np.float64) for m in requested_metrics}
    fin_path = screener.market.merged.financials_path
    if not requested_metrics or not fin_path.is_file() or n == 0:
        return out
    st = fin_path.stat()
    fin_key = (
        tuple(inst_ids), screener.market.identity.revision,
        st.st_mtime_ns, st.st_size, tuple(sorted(requested_metrics)), as_of_ns,
    )
    with screener._cache_lock:
        cached = screener._fin_cache.get(fin_key)
    if cached is not None:
        return cached

    source_to_targets: dict[str, list[str]] = {}
    wanted_source_metrics: set[str] = set()
    for req_m in requested_metrics:
        for cand in FINANCIAL_ALIASES.get(req_m, (req_m,)):
            wanted_source_metrics.add(cand)
            source_to_targets.setdefault(cand, []).append(req_m)

    fpath_sql = _sql_quote_path(str(fin_path))
    query = f"""
        WITH pit AS (
            SELECT
                s.idx, f.metric, f.value,
                ROW_NUMBER() OVER (
                    PARTITION BY s.idx, f.metric
                    ORDER BY f.periodEnd DESC, f.knownAt DESC, f.revision DESC
                ) AS rn
            FROM read_parquet({fpath_sql}) f
            INNER JOIN _fin_scope_ids s ON f.instrumentId = s.instrumentId
            INNER JOIN _fin_metrics m ON f.metric = m.metric
            WHERE f.knownAt <= {int(as_of_ns)}
        )
        SELECT idx, metric, value
        FROM pit
        WHERE rn = 1
    """
    with screener._duck_lock:
        id_tbl = pa.table({
            "instrumentId": pa.array(inst_ids, type=pa.string()),
            "idx": pa.array(np.arange(n, dtype=np.int32), type=pa.int32()),
        })
        met_tbl = pa.table({"metric": pa.array(sorted(wanted_source_metrics), type=pa.string())})
        screener._duck.register("_fin_scope_ids", id_tbl)
        screener._duck.register("_fin_metrics", met_tbl)
        try:
            rows = screener._duck.execute(query).fetchall()
        except duckdb.Error as exc:
            raise MarketError("source_unavailable", t("Screener financials query failed: {err}", err=str(exc))) from exc
        finally:
            screener._duck.unregister("_fin_scope_ids")
            screener._duck.unregister("_fin_metrics")

    for idx, metric, val in rows:
        if val is None:
            continue
        for target_m in source_to_targets.get(metric, ()):
            if np.isnan(out[target_m][idx]):
                out[target_m][idx] = float(val)
    with screener._cache_lock:
        if len(screener._fin_cache) >= 8:
            screener._fin_cache.pop(next(iter(screener._fin_cache)))
        screener._fin_cache[fin_key] = out
    return out
