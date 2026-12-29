"""Sub-daily stats, intrabar tick coverage validation, and RunResult assembly for ``RustClockEngine``."""
from __future__ import annotations

import struct
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .. import metrics as M
from ..i18n import t
from ._runtime_codec import (
    _dict_to_fill,
    _dict_to_ledger,
    _dict_to_order,
    _dict_to_trade,
    _sync_order_from_dict,
)
from .market_data import MarketData
from .types import Order, OrderSide, OrderStatus, OrderType, RunResult, trading_day_ns_for_specs

DAY_NS = 86_400_000_000_000
_MMAP_MAGIC = b"TLXMMAP2"
_MMAP_VERSION = 2
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_TS_COL_CANDIDATES = ("ts_ns", "time_ns", "timestamp_ns", "time", "timestamp", "ts")
_TS_MS_CANDIDATE_COLS = frozenset({"time", "ts", "timestamp"})
_TS_UNIT_MULT = {"s": 1_000_000_000, "ms": 1_000_000, "us": 1_000, "ns": 1}
_PARQUET_STATUS_MAP: dict[str, int] = {
    "open": OrderStatus.OPEN,
    "pending": OrderStatus.PENDING,
    "triggered": OrderStatus.TRIGGERED,
    "filled": OrderStatus.FILLED,
    "liquidation stop": OrderStatus.FILLED,
    "partly filled": OrderStatus.PARTIALLY_FILLED,
    "partially filled": OrderStatus.PARTIALLY_FILLED,
    "partiallyfilled": OrderStatus.PARTIALLY_FILLED,
    "canceled": OrderStatus.CANCELLED,
    "cancelled": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
    "expired": OrderStatus.EXPIRED,
    "unfilled at end": OrderStatus.UNFILLED_AT_END,
    "unfilledatend": OrderStatus.UNFILLED_AT_END,
}


def _normalize_subdaily_equity_for_stats(
    eq_series: np.ndarray,
    times_ns: np.ndarray | None,
    bucket_ns: int,
) -> np.ndarray:
    """Normalize sub-daily equity observations for return/Sharpe stats:
    - Merge tiny stub buckets (`dt < 0.5 * bucket_ns`) into the preceding bucket so short
      trailing/boundary stubs never distort annualized Sharpe/volatility.
    - Never pad lunch breaks or overnight market-closed gaps with synthetic 0.0 return steps.
    """
    if times_ns is None or bucket_ns <= 0 or len(times_ns) < 2 or len(eq_series) != len(times_ns) + 1:
        return eq_series
    half_b = bucket_ns * 0.5

    kept_t: list[int] = [int(times_ns[0])]
    kept_e: list[float] = [float(eq_series[1])]
    for i in range(1, len(times_ns)):
        ti = int(times_ns[i])
        ei = float(eq_series[i + 1])
        dt = ti - kept_t[-1]
        if dt < half_b:
            kept_t[-1] = ti
            kept_e[-1] = ei
        else:
            kept_t.append(ti)
            kept_e.append(ei)

    return np.asarray([float(eq_series[0]), *kept_e], dtype=np.float64)


def compute_subdaily_stats(
    *,
    daily_equity: np.ndarray,
    daily_returns: np.ndarray,
    annualization: int,
    risk_free_per_day: Any,
    closed_pnls: list[float],
    total_trades: int,
    total_traded_notional: float,
    total_costs: float,
    subdaily_equity: np.ndarray | None = None,
    subdaily_times_ns: np.ndarray | None = None,
    subdaily_bucket_ns: int = 0,
    bar_open_times_ns: np.ndarray | None = None,
    bar_close_times_ns: np.ndarray | None = None,
    equity_curve: np.ndarray | None = None,
    trade_from_bar: int = 0,
    initial_capital: float = 100_000.0,
    specs: Any = None,
) -> tuple[dict[str, Any], np.ndarray | None, np.ndarray | None, int]:
    """Compute run_statistics with automatic sub-daily equidistant bucketing when ``len(daily_returns) <= 1``."""
    if len(daily_returns) > 1:
        stats = M.run_statistics(
            daily_equity,
            annualization,
            risk_free_per_day,
            pnls=closed_pnls,
            trades=total_trades,
            traded=total_traded_notional,
            costs=total_costs,
        )
        sub_ret = M.returns_of(subdaily_equity) if (subdaily_equity is not None and len(subdaily_equity) > 1) else None
        return stats, subdaily_equity, sub_ret, subdaily_bucket_ns

    eq_series = subdaily_equity
    b_ns = int(subdaily_bucket_ns)

    if (eq_series is None or len(eq_series) < 3) and equity_curve is not None and bar_open_times_ns is not None:
        sl_eq = np.asarray(equity_curve[trade_from_bar:], dtype=np.float64)
        sl_ts = np.asarray(bar_open_times_ns[trade_from_bar:], dtype=np.int64)
        if len(sl_eq) >= 2:
            bar_b_ns = 0
            if bar_close_times_ns is not None and len(bar_close_times_ns) == len(bar_open_times_ns):
                sl_close = np.asarray(bar_close_times_ns[trade_from_bar:], dtype=np.int64)
                durs = sl_close - sl_ts
                pos_durs = durs[durs > 0]
                if len(pos_durs) > 0:
                    bar_b_ns = int(np.median(pos_durs))
            if bar_b_ns <= 0:
                diffs = np.diff(sl_ts)
                pos_diffs = diffs[diffs > 0]
                if len(pos_diffs) > 0:
                    bar_b_ns = int(np.median(pos_diffs))
            if bar_b_ns > 0:
                b_ns = bar_b_ns
                eq_series = np.empty(len(sl_eq) + 1, dtype=np.float64)
                eq_series[0] = float(initial_capital)
                eq_series[1:] = sl_eq
                subdaily_times_ns = sl_ts

    if eq_series is not None and len(eq_series) >= 3 and b_ns > 0:
        stats_eq = _normalize_subdaily_equity_for_stats(eq_series, subdaily_times_ns, b_ns)
        day_ns = trading_day_ns_for_specs(specs, annualization=annualization)
        buckets_per_day = max(1.0, float(day_ns) / float(b_ns))
        eff_ann = max(1, int(round(float(annualization) * buckets_per_day)))
        if isinstance(risk_free_per_day, (int, float)):
            eff_rf = float(risk_free_per_day) / buckets_per_day
        elif risk_free_per_day is not None:
            rf_arr = np.asarray(risk_free_per_day, dtype=float)
            eff_rf = float(np.nanmean(rf_arr)) / buckets_per_day if rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0
        else:
            eff_rf = 0.0
        sub_ret = M.returns_of(stats_eq)
        stats = M.run_statistics(
            stats_eq,
            eff_ann,
            eff_rf,
            pnls=closed_pnls,
            trades=total_trades,
            traded=total_traded_notional,
            costs=total_costs,
        )
        actual_days = int(len(daily_returns))
        stats["days"] = actual_days
        stats["shortSample"] = bool(actual_days < M.RUN_MINIMUM)
        stats["subdailyObservations"] = int(len(sub_ret))
        stats["subdailyBucketSec"] = b_ns / 1_000_000_000.0
        stats["subdailyAnnualization"] = eff_ann
        return stats, eq_series, sub_ret, b_ns

    stats = M.run_statistics(
        daily_equity,
        annualization,
        risk_free_per_day,
        pnls=closed_pnls,
        trades=total_trades,
        traded=total_traded_notional,
        costs=total_costs,
    )
    return stats, eq_series, None, b_ns


def validate_tick_coverage_gap(
    bar_open_times_ns: np.ndarray,
    bar_close_times_ns: np.ndarray,
    tick_min_ts_ns: int,
    tick_max_ts_ns: int,
    *,
    allow_fallback: bool = False,
) -> dict[str, Any]:
    """Validate that intrabar tick coverage spans the requested bar range (build.md 4.1 #4)."""
    if len(bar_open_times_ns) == 0:
        return {"covered": True, "warning": None}
    req_start = int(bar_open_times_ns[0])
    req_end = int(bar_close_times_ns[-1])
    has_gap = tick_min_ts_ns > req_start or tick_max_ts_ns < req_end or tick_max_ts_ns <= tick_min_ts_ns
    if not has_gap:
        return {"covered": True, "warning": None}
    msg = (
        f"Intrabar tick data coverage [{tick_min_ts_ns}, {tick_max_ts_ns}] does not cover "
        f"bar range [{req_start}, {req_end}]. Provide complete tick data or explicitly enable fallback."
    )
    if not allow_fallback:
        raise ValueError(msg)
    return {
        "covered": False,
        "warning": {
            "code": "intrabar_tick_coverage_gap",
            "severity": "warn",
            "message": msg,
        },
    }


def _read_mmap_ts_bounds(mmap_path: str | Path) -> tuple[int, int, int]:
    """Read ``(record_count, min_ts_ns, max_ts_ns)`` from the 64-byte tick mmap header."""
    p = Path(mmap_path)
    if not p.is_file():
        raise ValueError(f"Intrabar tick mmap file does not exist: {p}")
    with open(p, "rb") as fh:
        hdr = fh.read(64)
    if len(hdr) < 48:
        raise ValueError(f"Intrabar tick mmap file is truncated: {p}")
    if hdr[:8] != _MMAP_MAGIC:
        raise ValueError(f"Invalid intrabar tick mmap header magic in: {p}")
    ver, _kind, count, min_ts, max_ts, _nsym, rec_size = struct.unpack("<IIQqqII", hdr[8:48])
    if int(ver) != _MMAP_VERSION:
        raise ValueError(f"Unsupported intrabar tick mmap version {ver} (expected {_MMAP_VERSION}) in: {p}")
    if int(rec_size) != 40:
        raise ValueError(f"Unsupported intrabar tick mmap record size {rec_size} (expected 40) in: {p}")
    return int(count), int(min_ts), int(max_ts)


def _epoch_int_scale(col_name: str, sample_abs: int) -> int:
    """Scale epoch integer columns ('time', 'timestamp', 'ts') across s / ms / us / ns identically to Rust."""
    if col_name not in _TS_MS_CANDIDATE_COLS or sample_abs <= 0:
        return 1
    if sample_abs < 100_000_000_000:
        return 1_000_000_000
    if sample_abs < 100_000_000_000_000:
        return 1_000_000
    if sample_abs < 100_000_000_000_000_000:
        return 1_000
    return 1


def _stat_scalar_to_ns(val: Any, raw_val: Any, col_name: str, arrow_type: Any) -> int:
    import pyarrow as pa

    if pa.types.is_timestamp(arrow_type):
        unit = str(arrow_type.unit)
        if unit == "ns" and isinstance(raw_val, (int, np.integer)):
            return int(raw_val)
        if isinstance(val, datetime):
            dt_utc = val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
            delta = dt_utc - _EPOCH_UTC
            return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000
        return int(val) * _TS_UNIT_MULT.get(unit, 1)
    if isinstance(val, datetime):
        dt_utc = val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
        delta = dt_utc - _EPOCH_UTC
        return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000
    iv = int(val)
    return iv * _epoch_int_scale(col_name, abs(iv))


def _parquet_file_ts_bounds_fallback(
    pf: Any, ts_col: str, arrow_type: Any
) -> tuple[int | None, int | None]:
    import pyarrow as pa
    import pyarrow.compute as pc

    lo: int | None = None
    hi: int | None = None
    is_ts = pa.types.is_timestamp(arrow_type)
    for batch in pf.iter_batches(batch_size=65_536, columns=[ts_col]):
        col = batch.column(0)
        if len(col) == 0:
            continue
        if col.null_count > 0:
            raise ValueError(f"Tick Parquet contains {col.null_count} null timestamp value(s) in column {ts_col!r}.")
        if is_ts:
            ns_arr = pc.cast(pc.cast(col, pa.timestamp("ns")), pa.int64()).to_numpy(zero_copy_only=False)
        else:
            ns_arr = col.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            if ts_col in _TS_MS_CANDIDATE_COLS and len(ns_arr) > 0:
                nz = ns_arr[ns_arr != 0]
                if len(nz) > 0:
                    scale = _epoch_int_scale(ts_col, abs(int(nz[0])))
                    if scale != 1:
                        ns_arr = ns_arr * scale
        if len(ns_arr) == 0:
            continue
        b_lo, b_hi = int(ns_arr.min()), int(ns_arr.max())
        lo = b_lo if lo is None else min(lo, b_lo)
        hi = b_hi if hi is None else max(hi, b_hi)
    return lo, hi


def _read_parquet_ts_bounds(files: list[tuple[str | Path, int]]) -> tuple[int, int, int]:
    """Read ``(row_count, min_ts_ns, max_ts_ns)`` from Parquet footer stats (chunked fallback if missing)."""
    import pyarrow.parquet as pq

    total_rows = 0
    min_ts: int | None = None
    max_ts: int | None = None
    for path_str, _ in files:
        p = Path(path_str)
        if not p.is_file():
            raise ValueError(f"Intrabar tick Parquet file does not exist: {p}")
        meta = pq.read_metadata(p)
        schema_names = list(meta.schema.names)
        ts_col = next((c for c in _TS_COL_CANDIDATES if c in schema_names), None)
        if ts_col is None:
            raise ValueError(f"Tick Parquet missing timestamp column: {p}")
        n_rows = int(meta.num_rows)
        if n_rows == 0:
            continue
        total_rows += n_rows
        arrow_schema = meta.schema.to_arrow_schema()
        col_idx = schema_names.index(ts_col)
        arrow_type = arrow_schema.field(ts_col).type

        file_lo: int | None = None
        file_hi: int | None = None
        stats_complete = meta.num_row_groups > 0
        for rg_i in range(meta.num_row_groups):
            rg = meta.row_group(rg_i)
            if rg.num_rows == 0:
                continue
            stats = rg.column(col_idx).statistics
            if stats is not None and getattr(stats, "has_null_count", False) and int(stats.null_count) > 0:
                raise ValueError(
                    f"Tick Parquet {p} contains {int(stats.null_count)} null timestamp value(s) in column {ts_col!r}."
                )
            if stats is None or not stats.has_min_max:
                stats_complete = False
                break
            rg_lo = _stat_scalar_to_ns(stats.min, getattr(stats, "min_raw", None), ts_col, arrow_type)
            rg_hi = _stat_scalar_to_ns(stats.max, getattr(stats, "max_raw", None), ts_col, arrow_type)
            file_lo = rg_lo if file_lo is None else min(file_lo, rg_lo)
            file_hi = rg_hi if file_hi is None else max(file_hi, rg_hi)

        if not stats_complete or file_lo is None or file_hi is None:
            pf = pq.ParquetFile(p)
            file_lo, file_hi = _parquet_file_ts_bounds_fallback(pf, ts_col, arrow_type)
        if file_lo is not None:
            min_ts = file_lo if min_ts is None else min(min_ts, file_lo)
        if file_hi is not None:
            max_ts = file_hi if max_ts is None else max(max_ts, file_hi)
    return total_rows, (min_ts if min_ts is not None else 0), (max_ts if max_ts is not None else 0)


def validate_intrabar_tick_sources(
    data: MarketData,
    trade_from_bar: int,
    tick_mmap_path: str | None,
    tick_parquet_files: list[tuple[str, int]] | None,
) -> None:
    """Strictly enforce tick presence & range coverage for ``intrabar='tick'`` (no OHLC mixing!)."""
    if tick_mmap_path is None and not tick_parquet_files:
        raise ValueError(
            "intrabar='tick' requires tick_mmap_path or tick_parquet_files; "
            "mixing real ticks with OHLC fallback is forbidden."
        )
    if data.n_bars == 0:
        return
    if tick_mmap_path is not None:
        count, t_min, t_max = _read_mmap_ts_bounds(tick_mmap_path)
    else:
        count, t_min, t_max = _read_parquet_ts_bounds(list(tick_parquet_files or ()))

    first_b = max(0, min(int(trade_from_bar), data.n_bars - 1))
    first_bar_close = int(data.close_times_ns[first_b])
    last_bar_open = int(data.open_times_ns[-1])
    if count <= 0 or t_min >= first_bar_close or t_max < last_bar_open:
        raise ValueError(
            f"Intrabar tick data coverage [{t_min}, {t_max}] (records={count}) has a gap against "
            f"trade bar range [{int(data.open_times_ns[first_b])}, {int(data.close_times_ns[-1])}]. "
            "Provide complete tick data; mixing real ticks with OHLC fallback is forbidden."
        )


def _finalize_one_rebalance_sym(
    *,
    sym: str,
    oid: int | None,
    orders_by_id: dict[int, Order],
    pre_weights: dict[str, float],
    fill_eq: float,
    data: MarketData,
    fx_rate_fn: Any,
    actual: dict[str, float],
    unfilled: list[dict[str, Any]],
    seen_unfilled: set[Any],
) -> None:
    if oid is None:
        if sym in pre_weights and sym not in seen_unfilled:
            actual[sym] = round(float(pre_weights[sym]), 6)
        return
    order = orders_by_id.get(oid)
    if order is None:
        return
    s = order.symbol_idx
    spec = data.specs[s]
    fx = fx_rate_fn(order.filled_bar if order.filled_bar >= 0 else order.created_bar, s)
    base_w = float(pre_weights.get(sym, 0.0))
    if order.filled_qty > 0.0 and fill_eq > 0.0:
        signed_filled = order.filled_qty if order.side == OrderSide.BUY else -order.filled_qty
        fill_px = order.avg_fill_price if order.avg_fill_price > 0.0 else float(data.raw_close[order.created_bar, s])
        delta_w = (signed_filled * spec.contract_multiplier * fill_px * fx) / fill_eq
        actual[sym] = round(base_w + delta_w, 6)
    else:
        actual[sym] = round(base_w, 6)
    terminal_missed = (
        OrderStatus.REJECTED,
        OrderStatus.CANCELLED,
        OrderStatus.EXPIRED,
        OrderStatus.UNFILLED_AT_END,
    )
    if order.status in terminal_missed and sym not in seen_unfilled:
        unfilled.append({"name": sym, "reason": order.reason or OrderStatus.label(order.status)})
        seen_unfilled.add(sym)
    elif order.status == OrderStatus.PARTIALLY_FILLED and order.remaining_qty > 1e-9 and sym not in seen_unfilled:
        unfilled.append({"name": sym, "reason": order.reason or "partially_filled"})
        seen_unfilled.add(sym)


def _load_streamed_orders_for_rebalances(
    tables_dir: Path,
    rebalance_calls: list[dict[str, Any]],
    data: MarketData,
) -> list[Order]:
    """Stream only rebalance-referenced order rows from ``orders.parquet`` when in-memory orders were offloaded."""
    oid_to_bar: dict[int, int] = {}
    for rec in rebalance_calls:
        b_idx = int(rec.get("bar_idx") or 0)
        for oid in (rec.get("_order_ids") or {}).values():
            oid_to_bar[int(oid)] = b_idx
    if not oid_to_bar:
        return []
    orders_path = tables_dir / "orders.parquet"
    if not orders_path.is_file():
        return []
    import pyarrow.parquet as pq

    cols = ["id", "instrument", "side", "qty", "filled", "price", "status", "reason", "filledAt"]
    pf = pq.ParquetFile(orders_path)
    out: list[Order] = []
    remaining = set(oid_to_bar.keys())
    for batch in pf.iter_batches(batch_size=65_536, columns=cols):
        ids = batch.column(0).to_pylist()
        syms = batch.column(1).to_pylist()
        sides = batch.column(2).to_pylist()
        qtys = batch.column(3).to_pylist()
        filleds = batch.column(4).to_pylist()
        prices = batch.column(5).to_pylist()
        statuses = batch.column(6).to_pylist()
        reasons = batch.column(7).to_pylist()
        filled_ats = batch.column(8).to_pylist()
        for oid_raw, sym_raw, side_raw, qty_raw, filled_raw, px_raw, st_raw, rsn_raw, fat_raw in zip(
            ids, syms, sides, qtys, filleds, prices, statuses, reasons, filled_ats, strict=True
        ):
            oid = int(oid_raw)
            if oid not in remaining:
                continue
            remaining.discard(oid)
            sym = str(sym_raw or "")
            s_idx = int(data.symbol_to_idx.get(sym, 0))
            c_bar = oid_to_bar[oid]
            f_bar = c_bar
            if fat_raw is not None and data.n_bars > 0:
                f_ns = int(fat_raw) * 1_000_000
                pos = int(np.searchsorted(data.close_times_ns, f_ns, side="left"))
                f_bar = min(data.n_bars - 1, max(0, pos))
            o = Order(
                order_id=oid,
                symbol_idx=s_idx,
                symbol=sym,
                side=OrderSide.BUY if str(side_raw or "").strip().lower() == "buy" else OrderSide.SELL,
                order_type=OrderType.MARKET,
                qty=float(qty_raw or 0.0),
                created_bar=c_bar,
            )
            o.filled_qty = float(filled_raw or 0.0)
            o.avg_fill_price = float(px_raw or 0.0)
            o.status = _PARQUET_STATUS_MAP.get(str(st_raw or "").strip().lower(), OrderStatus.OPEN)
            o.reason = str(rsn_raw or "")
            o.filled_bar = f_bar
            out.append(o)
        if not remaining:
            break
    return out


def finalize_rebalance_records(
    rebalance_calls: list[dict[str, Any]],
    data: MarketData | None,
    orders: list[Order],
    fx_rate_fn: Any,
) -> None:
    """Populate actual weights & unfilled reasons on recorded ``rebalance_weights`` calls."""
    if not rebalance_calls or data is None:
        return
    orders_by_id = {o.order_id: o for o in orders}
    for rec in rebalance_calls:
        order_map: dict[str, int] = rec.get("_order_ids") or {}
        pre_weights: dict[str, float] = rec.get("_pre_weights") or {}
        fill_eq = float(rec.get("_equity") or 0.0)
        actual: dict[str, float] = {}
        unfilled: list[dict[str, Any]] = list(rec.get("unfilled") or [])
        seen_unfilled: set[Any] = {u.get("name") for u in unfilled}
        targets = rec.get("targets") or {}
        all_syms = list(dict.fromkeys([*targets.keys(), *pre_weights.keys(), *order_map.keys()]))
        for sym in all_syms:
            _finalize_one_rebalance_sym(
                sym=sym,
                oid=order_map.get(sym),
                orders_by_id=orders_by_id,
                pre_weights=pre_weights,
                fill_eq=fill_eq,
                data=data,
                fx_rate_fn=fx_rate_fn,
                actual=actual,
                unfilled=unfilled,
                seen_unfilled=seen_unfilled,
            )
        rec["actual"] = actual
        rec["unfilled"] = unfilled
        if unfilled and not rec.get("skipped") and order_map:
            all_missed = all(
                (orders_by_id.get(order_map[sym]) is None or orders_by_id[order_map[sym]].filled_qty <= 0.0)
                for sym in order_map
            )
            if all_missed:
                rec["skipped"] = unfilled[0].get("reason") or "unfilled"


def _extract_common_payload(
    summary: dict[str, Any],
    *,
    lightweight: bool,
    order_handles: dict[int, Order],
) -> dict[str, Any]:
    fills = [_dict_to_fill(f) for f in summary.get("fills", ())] if not lightweight else []
    raw_orders = summary.get("orders", ()) if not lightweight else ()
    orders = [_dict_to_order(o) for o in raw_orders]
    if not lightweight and order_handles:
        for od in raw_orders:
            h = order_handles.get(int(od["order_id"]))
            if h is not None:
                _sync_order_from_dict(h, od)
        order_handles.clear()
    trades = [_dict_to_trade(tr) for tr in summary.get("trades", ())] if not lightweight else []
    ledger = [_dict_to_ledger(le) for le in summary.get("ledger", ())] if not lightweight else []

    closed_pnls = list(summary["closed_pnls"])
    total_trades = len(closed_pnls) + int(summary["open_positions_count"])
    total_fees = float(summary["total_fees"])
    total_tax = float(summary["total_tax"])
    total_spread = float(summary["total_spread"])
    total_impact = float(summary["total_impact"])
    total_funding = float(summary["total_funding"])
    total_swap = float(summary["total_swap"])
    total_borrow = float(summary["total_borrow"])
    total_margin_interest = float(summary["total_margin_interest"])
    total_traded = float(summary["total_traded_notional"])
    total_costs = (
        total_fees + total_tax + total_spread + total_impact + total_funding + total_swap + total_borrow
    )
    assumptions = {
        "stopFirst": int(summary["stop_first"]),
        "jointExtremes": int(summary["joint_extremes"]),
        "hedgedOhlcAmbiguity": int(summary["hedged_ohlc_ambiguity"]),
    }
    return {
        "fills": fills,
        "orders": orders,
        "trades": trades,
        "ledger": ledger,
        "closed_pnls": closed_pnls,
        "total_trades": total_trades,
        "total_fees": total_fees,
        "total_tax": total_tax,
        "total_spread": total_spread,
        "total_impact": total_impact,
        "total_funding": total_funding,
        "total_swap": total_swap,
        "total_borrow": total_borrow,
        "total_margin_interest": total_margin_interest,
        "total_traded": total_traded,
        "total_costs": total_costs,
        "assumptions": assumptions,
    }


def _build_costs_summary(
    common: dict[str, Any],
    *,
    net_pnl: float,
    incomplete: list[dict[str, Any]],
    funding_included: bool,
    swap_included: bool,
) -> dict[str, Any]:
    total_costs = common["total_costs"]
    total_borrow = common["total_borrow"]
    total_margin_interest = common["total_margin_interest"]
    return {
        "fees": common["total_fees"],
        "tax": common["total_tax"],
        "spread": common["total_spread"],
        "impact": common["total_impact"],
        "funding": common["total_funding"],
        "swap": common["total_swap"],
        "borrow": total_borrow,
        "shortBorrow": max(0.0, total_borrow - total_margin_interest),
        "marginInterest": total_margin_interest,
        "total": total_costs,
        "gross": net_pnl + total_costs,
        "net": net_pnl,
        "incomplete": incomplete,
        "fundingIncluded": funding_included,
        "swapIncluded": swap_included,
    }


def _append_bar_warnings(
    warnings: list[dict[str, Any]],
    data: MarketData,
    assumptions: dict[str, int],
) -> None:
    existing_codes = {w.get("code") for w in warnings}
    if any(sp.volume_cap_pct and sp.volume_cap_pct > 0.0 for sp in data.specs) and "volume_at_close" not in existing_codes:
        warnings.append({
            "code": "volume_at_close",
            "severity": "info",
            "message": t("Participation limits use completed bar volume. Market orders fill at the close."),
        })
    if (assumptions["stopFirst"] or assumptions["jointExtremes"]) and "adverse_path" not in existing_codes:
        warnings.append({
            "code": "adverse_path",
            "severity": "info",
            **assumptions,
            "message": t(
                "Adverse prices first. Stops before targets: {stops}. Joint margin events: {joint}.",
                stops=assumptions["stopFirst"],
                joint=assumptions["jointExtremes"],
            ),
        })
    if assumptions["hedgedOhlcAmbiguity"] and "hedged_ohlc_ambiguity" not in existing_codes:
        warnings.append({
            "code": "hedged_ohlc_ambiguity",
            "severity": "warn",
            "hedgedOhlcAmbiguity": assumptions["hedgedOhlcAmbiguity"],
            "message": t(
                "Pure OHLC mode encountered {count} bars with simultaneous long & short positions; switch to lower-timeframe magnifier or real ticks for exact fill ordering.",
                count=assumptions["hedgedOhlcAmbiguity"],
            ),
        })


def _attach_bankruptcy_and_intraday_stats(
    stats: dict[str, Any],
    summary: dict[str, Any],
    bar_count: int,
) -> tuple[bool, float, dict[str, Any]]:
    bankrupt = bool(summary["bankrupt"])
    deficit = float(summary["bankruptcy_deficit"]) if bankrupt else 0.0
    stats["bankrupt"] = bankrupt
    stats["bankruptcyDeficit"] = deficit
    stats["intradayMaxDrawdown"] = float(summary["intraday_max_dd"])
    stats["intradayPeakGrossExposure"] = float(summary["intraday_peak_gross"])
    stats["intradayPeakMargin"] = float(summary["intraday_peak_margin"])
    intraday_metrics = {
        "maxDrawdown": float(summary["intraday_max_dd"]),
        "peakGrossExposure": float(summary["intraday_peak_gross"]),
        "peakNetExposureAbs": float(summary["intraday_peak_net_abs"]),
        "peakMarginUsed": float(summary["intraday_peak_margin"]),
        "peakMaintMargin": float(summary["intraday_peak_maint_margin"]),
        "barCount": bar_count,
    }
    return bankrupt, deficit, intraday_metrics


def _extract_bar_exposure_arrays(
    seg_extras: dict[str, Any],
    lightweight: bool,
    n_daily: int,
    n_symbols: int,
) -> tuple[Any, Any, Any, Any, Any, Any]:
    if lightweight:
        return None, None, None, None, None, None
    opt = lambda k: np.asarray(seg_extras[k], dtype=np.float64) if k in seg_extras else None  # noqa: E731
    holdings = None
    if "holdings_daily" in seg_extras:
        h_raw = np.asarray(seg_extras["holdings_daily"], dtype=np.float64)
        holdings = h_raw.reshape((n_daily, n_symbols)) if n_daily else np.empty((0, n_symbols), dtype=np.float64)
    return opt("gross_exposure"), opt("net_exposure"), opt("margin_used"), opt("maint_margin"), opt("cash_series"), holdings


def _finalize_rebalances_if_needed(
    engine: Any,
    data: MarketData,
    summary: dict[str, Any],
    common: dict[str, Any],
) -> None:
    if not engine.rebalance_calls:
        return
    rebal_orders = common["orders"]
    streamed_dir = summary.get("streamed_tables_dir")
    if not rebal_orders and streamed_dir:
        rebal_orders = _load_streamed_orders_for_rebalances(
            Path(str(streamed_dir)), engine.rebalance_calls, data
        )
    finalize_rebalance_records(engine.rebalance_calls, data, rebal_orders, engine.fx_rate_at)


def assemble_bar_result(
    engine: Any,
    *,
    summary: dict[str, Any],
    equity_curve: np.ndarray,
    daily_times_ns: np.ndarray,
    daily_close_times_ns: np.ndarray,
    daily_known_times_ns: np.ndarray,
    daily_session_ids: np.ndarray,
    daily_equity_pts: np.ndarray,
    seg_extras: dict[str, Any],
    last_bar: int,
) -> RunResult:
    """Assemble a full ``RunResult`` from a Rust bar/hybrid run summary."""
    data = engine.data
    assert data is not None
    cfg = engine.config
    light = cfg.lightweight
    init_cap = float(summary["initial_capital"])

    daily_equity = np.empty(len(daily_equity_pts) + 1, dtype=np.float64)
    daily_equity[0] = init_cap
    daily_equity[1:] = daily_equity_pts
    daily_ret_64 = M.returns_of(daily_equity)

    common = _extract_common_payload(summary, lightweight=light, order_handles=engine._order_handles)
    if not light:
        _finalize_rebalances_if_needed(engine, data, summary, common)

    stats, sub_eq, sub_ret, sub_bns = compute_subdaily_stats(
        daily_equity=daily_equity,
        daily_returns=daily_ret_64,
        annualization=cfg.annualization,
        risk_free_per_day=cfg.risk_free_per_day,
        closed_pnls=common["closed_pnls"],
        total_trades=common["total_trades"],
        total_traded_notional=common["total_traded"],
        total_costs=common["total_costs"],
        bar_open_times_ns=data.open_times_ns,
        bar_close_times_ns=data.close_times_ns,
        equity_curve=equity_curve,
        trade_from_bar=cfg.trade_from_bar,
        initial_capital=init_cap,
        specs=data.specs,
    )
    warnings = [*data.data_warnings, *data.funding_warnings, *summary["warnings"]]
    _append_bar_warnings(warnings, data, common["assumptions"])
    bankrupt, deficit, intraday_metrics = _attach_bankruptcy_and_intraday_stats(
        stats, summary, max(0, last_bar + 1 - cfg.trade_from_bar)
    )

    final_eq = float(daily_equity[-1]) if len(daily_equity) else init_cap
    has_funding_mkt = any(getattr(sp, "leverage", 1.0) > 1.0 and sp.asset_class == "crypto" for sp in data.specs) or any(
        bool(ev) for ev in data.funding_events
    )
    has_swap_mkt = any(
        getattr(sp, "cfd_swap_mode", 0) != 0 or getattr(sp, "cfd_point", 0.0) > 0.0 or getattr(sp, "cfd_calc_mode", 0) != 0
        for sp in data.specs
    )
    costs_summary = _build_costs_summary(
        common,
        net_pnl=final_eq - init_cap,
        incomplete=[w for w in warnings if w.get("code") == "funding_gap" and cfg.funding_enabled],
        funding_included=bool(cfg.funding_enabled and has_funding_mkt),
        swap_included=bool(cfg.swap_enabled and has_swap_mkt),
    )
    gross_arr, net_arr, margin_arr, maint_arr, cash_arr, holdings_arr = _extract_bar_exposure_arrays(
        seg_extras, light, len(daily_times_ns), data.n_symbols
    )

    return RunResult(
        initial_capital=init_cap,
        final_equity=final_eq,
        currency=str(summary["currency"]),
        annualization=cfg.annualization,
        bankrupt=bankrupt,
        bankruptcy_deficit=deficit,
        bankrupt_bar=summary["bankrupt_bar"],
        bar_open_times_ns=data.open_times_ns,
        equity_curve=equity_curve,
        daily_times_ns=daily_times_ns,
        daily_equity=daily_equity,
        daily_returns=daily_ret_64,
        stats=stats,
        costs=costs_summary,
        warnings=warnings,
        fills=common["fills"],
        orders=common["orders"],
        trades=common["trades"],
        ledger=common["ledger"],
        plots=list(engine.ctx._plots.values()),
        user_stats=dict(engine.ctx._stats),
        logs=engine.ctx._logs,
        rebalances=engine.rebalance_calls,
        gross_exposure=gross_arr,
        net_exposure=net_arr,
        margin_used=margin_arr,
        maint_margin=maint_arr,
        cash_series=cash_arr,
        holdings_daily=holdings_arr,
        bar_close_times_ns=data.close_times_ns,
        daily_close_times_ns=daily_close_times_ns,
        daily_known_times_ns=daily_known_times_ns,
        daily_session_ids=daily_session_ids,
        traded_notional=common["total_traded"],
        closed_pnls=common["closed_pnls"],
        intraday_metrics=intraday_metrics,
        subdaily_equity=sub_eq,
        subdaily_returns=sub_ret,
        subdaily_bucket_ns=sub_bns,
        streamed_tables_dir=summary.get("streamed_tables_dir"),
        fills_total=int(summary.get("fills_total", len(common["fills"]))),
        orders_total=int(summary.get("orders_total", len(common["orders"]))),
        trades_total=int(summary.get("trades_total", len(common["trades"]))),
        ledger_total=int(summary.get("ledger_total", len(common["ledger"]))),
        ticks_processed=int(summary.get("ticks_processed", 0)),
        callbacks_dispatched=int(summary.get("callbacks_dispatched", 0)),
        cancelled=False,
        assumptions=common["assumptions"],
        engine_build_id=engine._build_id,
        fundamentals_stale_decayed_count=int(
            getattr(getattr(engine.ctx, "_fundamentals", None), "stale_decayed_count", 0) or 0
        ),
    )


def assemble_tick_result(engine: Any, summary: dict[str, Any]) -> RunResult:
    """Assemble a full ``RunResult`` from a Rust tick/trade run summary."""
    cfg = engine.config
    init_cap = float(summary["initial_capital"])
    daily_times_ns = np.asarray(summary["daily_times_ns"], dtype=np.int64)
    daily_session_ids = np.asarray(summary["daily_session_ids"], dtype=np.int32)
    daily_pts = np.asarray(summary["daily_equity_pts"], dtype=np.float64)
    daily_equity = np.empty(len(daily_pts) + 1, dtype=np.float64)
    daily_equity[0] = init_cap
    daily_equity[1:] = daily_pts
    daily_ret = M.returns_of(daily_equity)

    sub_times = np.asarray(summary["subdaily_times_ns"], dtype=np.int64)
    sub_pts = np.asarray(summary["subdaily_equity_pts"], dtype=np.float64)
    sub_eq = np.empty(len(sub_pts) + 1, dtype=np.float64)
    sub_eq[0] = init_cap
    sub_eq[1:] = sub_pts
    sub_bns = int(summary["subdaily_bucket_ns"])

    common = _extract_common_payload(summary, lightweight=cfg.lightweight, order_handles=engine._order_handles)
    stats, sub_eq_out, sub_ret_out, sub_bns_out = compute_subdaily_stats(
        daily_equity=daily_equity,
        daily_returns=daily_ret,
        annualization=cfg.annualization,
        risk_free_per_day=cfg.risk_free_per_day,
        closed_pnls=common["closed_pnls"],
        total_trades=common["total_trades"],
        total_traded_notional=common["total_traded"],
        total_costs=common["total_costs"],
        subdaily_equity=sub_eq,
        subdaily_times_ns=sub_times,
        subdaily_bucket_ns=sub_bns,
        initial_capital=init_cap,
        specs=engine.specs,
    )
    bankrupt, deficit, intraday_metrics = _attach_bankruptcy_and_intraday_stats(stats, summary, len(sub_times))

    final_eq = float(summary["final_equity"])
    costs_summary = _build_costs_summary(
        common,
        net_pnl=final_eq - init_cap,
        incomplete=[],
        funding_included=bool(cfg.funding_enabled and common["total_funding"] != 0.0),
        swap_included=bool(cfg.swap_enabled and common["total_swap"] != 0.0),
    )

    gross_arr, net_arr, margin_arr, maint_arr, cash_arr, holdings_arr = _extract_bar_exposure_arrays(
        summary, cfg.lightweight, len(daily_times_ns), len(engine.specs)
    )

    return RunResult(
        initial_capital=init_cap,
        final_equity=final_eq,
        currency=str(summary["currency"]),
        annualization=cfg.annualization,
        bankrupt=bankrupt,
        bankruptcy_deficit=deficit,
        bankrupt_bar=summary["bankrupt_bar"],
        bar_open_times_ns=sub_times,
        equity_curve=sub_pts,
        daily_times_ns=daily_times_ns,
        daily_equity=daily_equity,
        daily_returns=daily_ret,
        stats=stats,
        costs=costs_summary,
        warnings=list(summary["warnings"]),
        fills=common["fills"],
        orders=common["orders"],
        trades=common["trades"],
        ledger=common["ledger"],
        plots=list(engine.ctx._plots.values()),
        user_stats=dict(engine.ctx._stats),
        logs=engine.ctx._logs,
        rebalances=[],
        gross_exposure=gross_arr,
        net_exposure=net_arr,
        margin_used=margin_arr,
        maint_margin=maint_arr,
        cash_series=cash_arr,
        holdings_daily=holdings_arr,
        daily_close_times_ns=daily_times_ns,
        daily_known_times_ns=daily_times_ns,
        daily_session_ids=daily_session_ids,
        traded_notional=common["total_traded"],
        closed_pnls=common["closed_pnls"],
        intraday_metrics=intraday_metrics,
        subdaily_times_ns=sub_times,
        subdaily_equity=sub_eq_out,
        subdaily_returns=sub_ret_out,
        subdaily_bucket_ns=sub_bns_out,
        streamed_tables_dir=summary.get("streamed_tables_dir"),
        fills_total=int(summary.get("fills_total", len(common["fills"]))),
        orders_total=int(summary.get("orders_total", len(common["orders"]))),
        trades_total=int(summary.get("trades_total", len(common["trades"]))),
        ledger_total=int(summary.get("ledger_total", len(common["ledger"]))),
        ticks_processed=int(summary.get("ticks_processed", 0)),
        callbacks_dispatched=int(summary.get("callbacks_dispatched", 0)),
        cancelled=bool(summary.get("cancelled", False)),
        assumptions=common["assumptions"],
        engine_build_id=engine._build_id,
        fundamentals_stale_decayed_count=int(
            getattr(getattr(engine.ctx, "_fundamentals", None), "stale_decayed_count", 0) or 0
        ),
    )
