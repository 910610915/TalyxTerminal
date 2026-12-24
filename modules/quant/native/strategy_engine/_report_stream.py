"""Streaming PyArrow Parquet aggregators for 14-section Strategy Reports (G6 zero-empty-table parity).

When a run streams fills/orders/trades/ledger directly to Parquet via ``output_tables_dir``,
in-memory lists on ``RunResult`` are empty. These chunked (65,536-row) streaming readers compute
exact, numerically identical summaries, histograms, and extrema-preserving scatter samples without
ever materializing full tables into Python RAM.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..i18n import t
from .market_data import MarketData
from .report_figures import (
    MAX_SCATTER_TRADES,
    _build_excursion_scatter,
    _compute_ret_hist_edges,
    _format_bars_hist_fig,
    _format_returns_hist_fig,
    _humanize_exit,
    _r,
    parse_trade_amount,
)
from .report_sections import (
    _empty_side_summary,
    _finalize_sectors_and_instruments_dicts,
)
from .types import RunResult

_BATCH_SIZE: int = 65_536
_EPOCH_ORDINAL: int = 719_163
_DAY_MS: int = 86_400_000


def resolve_fill_day_idx(
    *,
    bar_idx: int,
    fill_time_ms: int,
    n_days: int,
    data: MarketData,
    sess_to_day: dict[int, int],
    daily_times_arr: np.ndarray | None,
) -> int:
    """Map a fill (Bar or pure-Tick) to its daily bucket index ``[0, n_days - 1]``."""
    if 0 <= bar_idx < data.n_bars and sess_to_day:
        mapped = sess_to_day.get(int(data.daily_day_ids[bar_idx]))
        if mapped is not None:
            return mapped
    if bar_idx < 0 or data.n_bars == 0:
        if sess_to_day:
            utc_ord = (fill_time_ms // _DAY_MS) + _EPOCH_ORDINAL
            mapped = sess_to_day.get(utc_ord)
            if mapped is not None:
                return mapped
        if daily_times_arr is not None and len(daily_times_arr) > 0:
            pos = int(np.searchsorted(daily_times_arr, fill_time_ms, side="left"))
            return min(n_days - 1, max(0, pos))
    return min(n_days - 1, max(0, bar_idx))


def stream_order_counts(tables_dir: Path) -> tuple[dict[str, int], int]:
    """Count orders by status label from ``orders.parquet`` in streaming batches."""
    path = tables_dir / "orders.parquet"
    if not path.is_file():
        return {}, 0
    import pyarrow.parquet as pq

    counts: dict[str, int] = {}
    total = 0
    pf = pq.ParquetFile(path)
    for batch in pf.iter_batches(batch_size=_BATCH_SIZE, columns=["status"]):
        statuses = batch.column(0).to_pylist()
        total += len(statuses)
        for st in statuses:
            lbl = str(st or "")
            counts[lbl] = counts.get(lbl, 0) + 1
    return counts, total


def stream_margin_interest(tables_dir: Path) -> float:
    """Compute ``-sum(amount for kind == 'margin_interest')`` from ``ledger.parquet``."""
    path = tables_dir / "ledger.parquet"
    if not path.is_file():
        return 0.0
    import pyarrow.parquet as pq

    acc = 0.0
    pf = pq.ParquetFile(path)
    for batch in pf.iter_batches(batch_size=_BATCH_SIZE, columns=["kind", "amount"]):
        kinds = batch.column(0).to_pylist()
        amounts = batch.column(1).to_pylist()
        for k, amt in zip(kinds, amounts, strict=True):
            if k == "margin_interest" and amt is not None:
                acc += float(amt)
    return float(-acc) if acc != 0.0 else 0.0


def stream_daily_traded(
    tables_dir: Path,
    result: RunResult,
    data: MarketData,
    n_days: int,
    daily_times_ms: list[int] | None,
) -> np.ndarray:
    """Accumulate daily traded notional from ``fills.parquet`` matching in-memory turnover."""
    daily_traded = np.zeros(n_days, dtype=np.float64)
    path = tables_dir / "fills.parquet"
    if n_days == 0 or not path.is_file():
        return daily_traded
    import pyarrow.parquet as pq

    sess_to_day = (
        {int(ord_val): idx for idx, ord_val in enumerate(result.daily_session_ids.tolist())}
        if result.daily_session_ids is not None and len(result.daily_session_ids) == n_days
        else {}
    )
    daily_arr = np.asarray(daily_times_ms, dtype=np.int64) if daily_times_ms else None
    sym_to_idx = data.symbol_to_idx
    mults = [sp.contract_multiplier for sp in data.specs]
    fx_mat = data.fx_rates

    pf = pq.ParquetFile(path)
    has_fx_col = "fxRate" in pf.schema_arrow.names
    cols = ["barIdx", "time", "instrument", "price", "quantity"] + (["fxRate"] if has_fx_col else [])
    for batch in pf.iter_batches(batch_size=_BATCH_SIZE, columns=cols):
        bar_col = batch.column(0).to_pylist()
        time_col = batch.column(1).to_pylist()
        sym_col = batch.column(2).to_pylist()
        px_col = batch.column(3).to_pylist()
        qty_col = batch.column(4).to_pylist()
        fx_col = batch.column(5).to_pylist() if has_fx_col else [None] * len(bar_col)
        for b_i, t_ms, sym, px, qty, fill_fx in zip(
            bar_col, time_col, sym_col, px_col, qty_col, fx_col, strict=True
        ):
            bi = int(b_i)
            d_idx = resolve_fill_day_idx(
                bar_idx=bi,
                fill_time_ms=int(t_ms),
                n_days=n_days,
                data=data,
                sess_to_day=sess_to_day,
                daily_times_arr=daily_arr,
            )
            si = sym_to_idx.get(sym, -1)
            mult = mults[si] if 0 <= si < len(mults) else 1.0
            if fx_mat is not None and 0 <= bi < data.n_bars and 0 <= si < data.n_symbols:
                fx = float(fx_mat[bi, si])
            elif fill_fx is not None:
                fx = float(fill_fx)
            else:
                fx = 1.0
            if not math.isfinite(fx) or fx <= 0.0:
                fx = 1.0
            daily_traded[d_idx] += abs(float(qty) * mult * float(px) * fx)
    return daily_traded


# ── Streaming Trade Side / Exit / Instrument / Sector Accumulators ────────────


@dataclass
class _SideAcc:
    count: int = 0
    pnl_sum: float = 0.0
    win_count: int = 0
    win_sum: float = 0.0
    loss_count: int = 0
    loss_sum: float = 0.0
    cur_loss_streak: int = 0
    max_loss_streak: int = 0
    best_win_pnl: float = -math.inf
    best_win_id: int | None = None
    worst_loss_pnl: float = math.inf
    worst_loss_id: int | None = None
    bars_sum: float = 0.0
    bars_n: int = 0
    win_bars_sum: float = 0.0
    win_bars_n: int = 0
    loss_bars_sum: float = 0.0
    loss_bars_n: int = 0
    mae_sum: float = 0.0
    mae_n: int = 0
    mfe_sum: float = 0.0
    mfe_n: int = 0
    ret_sum: float = 0.0
    ret_n: int = 0
    days_sum: float = 0.0
    days_n: int = 0

    def add(
        self,
        *,
        trade_id: int,
        pnl: float,
        bars: int | None,
        mae: float | None,
        mfe: float | None,
        ret: float | None,
        days: float | None,
    ) -> None:
        self.count += 1
        self.pnl_sum += pnl
        if pnl > 0.0:
            self.win_count += 1
            self.win_sum += pnl
            self.cur_loss_streak = 0
            if pnl > self.best_win_pnl:
                self.best_win_pnl = pnl
                self.best_win_id = trade_id
            if bars is not None:
                self.win_bars_sum += float(bars)
                self.win_bars_n += 1
        elif pnl < 0.0:
            self.loss_count += 1
            self.loss_sum += pnl
            self.cur_loss_streak += 1
            if self.cur_loss_streak > self.max_loss_streak:
                self.max_loss_streak = self.cur_loss_streak
            if pnl < self.worst_loss_pnl:
                self.worst_loss_pnl = pnl
                self.worst_loss_id = trade_id
            if bars is not None:
                self.loss_bars_sum += float(bars)
                self.loss_bars_n += 1
        else:
            self.cur_loss_streak = 0
        if bars is not None:
            self.bars_sum += float(bars)
            self.bars_n += 1
        if mae is not None:
            self.mae_sum += mae
            self.mae_n += 1
        if mfe is not None:
            self.mfe_sum += mfe
            self.mfe_n += 1
        if ret is not None:
            self.ret_sum += ret
            self.ret_n += 1
        if days is not None:
            self.days_sum += days
            self.days_n += 1

    def to_dict(self) -> dict[str, Any]:
        if self.count == 0:
            return _empty_side_summary()
        win_rate = self.win_count / self.count
        profit_factor = (self.win_sum / -self.loss_sum) if self.loss_count > 0 else None
        avg_win = (self.win_sum / self.win_count) if self.win_count > 0 else None
        avg_loss = (self.loss_sum / self.loss_count) if self.loss_count > 0 else None
        payoff = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss is not None and avg_loss < 0.0) else None
        return {
            "trades": self.count,
            "pnl": _r(self.pnl_sum),
            "winRate": _r(win_rate, 4),
            "profitFactor": _r(profit_factor),
            "payoff": _r(payoff, 3),
            "averageWin": _r(avg_win, 4),
            "averageLoss": _r(avg_loss, 4),
            "expectancy": _r(self.pnl_sum / self.count, 4),
            "largestWin": {"pnl": _r(self.best_win_pnl, 4), "trade": int(self.best_win_id)} if self.best_win_id is not None else None,
            "largestLoss": {"pnl": _r(self.worst_loss_pnl, 4), "trade": int(self.worst_loss_id)} if self.worst_loss_id is not None else None,
            "mostLossesInARow": int(self.max_loss_streak),
            "barsHeld": _r(self.bars_sum / self.bars_n, 2) if self.bars_n else None,
            "barsHeldWinners": _r(self.win_bars_sum / self.win_bars_n, 2) if self.win_bars_n else None,
            "barsHeldLosers": _r(self.loss_bars_sum / self.loss_bars_n, 2) if self.loss_bars_n else None,
            "averageMae": _r(self.mae_sum / self.mae_n, 6) if self.mae_n else None,
            "averageMfe": _r(self.mfe_sum / self.mfe_n, 6) if self.mfe_n else None,
            "averageReturn": _r(self.ret_sum / self.ret_n) if self.ret_n else None,
            "averageDays": _r(self.days_sum / self.days_n, 3) if self.days_n else None,
        }


@dataclass
class _ExtremaTracker:
    mins: dict[str, tuple[float, int]] = field(default_factory=dict)
    maxs: dict[str, tuple[float, int]] = field(default_factory=dict)

    def update(self, closed_idx: int, field_name: str, val: float | None) -> None:
        if val is None or not math.isfinite(val):
            return
        cur_min = self.mins.get(field_name)
        if cur_min is None or val < cur_min[0]:
            self.mins[field_name] = (val, closed_idx)
        cur_max = self.maxs.get(field_name)
        if cur_max is None or val > cur_max[0]:
            self.maxs[field_name] = (val, closed_idx)

    def build_keep_indices(self, closed_count: int, max_points: int = MAX_SCATTER_TRADES) -> set[int]:
        if closed_count <= max_points or max_points <= 0:
            return set(range(closed_count))
        keep: set[int] = {0, closed_count - 1}
        for _, idx in self.mins.values():
            keep.add(idx)
        for _, idx in self.maxs.values():
            keep.add(idx)
        rem = max_points - len(keep)
        if rem > 0:
            step = (closed_count - 1) / float(rem + 1)
            for k in range(1, rem + 1):
                keep.add(min(closed_count - 1, max(0, int(round(k * step)))))
        ordered = sorted(keep)
        if len(ordered) > max_points:
            ordered = ordered[:max_points]
        return set(ordered)


def _build_entry_bar_lookup(data: MarketData) -> dict[tuple[int, int], int] | None:
    if data.industry is None or data.n_bars == 0:
        return None
    lookup: dict[tuple[int, int], int] = {}
    has_per_sym = data.bar_open_times_ns is not None
    for b in range(data.n_bars):
        shared_ms = int(data.open_times_ns[b]) // 1_000_000
        for s in range(data.n_symbols):
            ms = int(data.bar_open_times_ns[b, s]) // 1_000_000 if has_per_sym else 0
            lookup[(s, ms if ms > 0 else shared_ms)] = b
    return lookup


def _resolve_sector(
    data: MarketData,
    sym: str,
    entry_bar_ms: int,
    bar_lookup: dict[tuple[int, int], int] | None,
) -> str | None:
    si = data.symbol_to_idx.get(sym)
    if si is None or not (0 <= si < len(data.specs)):
        return None
    sector: Any = data.specs[si].sector
    if bar_lookup is not None and data.industry is not None:
        bi = bar_lookup.get((si, entry_bar_ms))
        if bi is not None:
            sector = data.industry[bi, si]
    if pd.isna(sector) or not sector or sector == "Unknown":
        return None
    return str(sector)


@dataclass
class _Pass1State:
    side_long: _SideAcc = field(default_factory=_SideAcc)
    side_short: _SideAcc = field(default_factory=_SideAcc)
    side_all: _SideAcc = field(default_factory=_SideAcc)
    by_exit: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_inst: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_sec: dict[str | None, dict[str, Any]] = field(default_factory=dict)
    liquidation_events: list[dict[str, Any]] = field(default_factory=list)
    extrema: _ExtremaTracker = field(default_factory=_ExtremaTracker)
    total_count: int = 0
    closed_count: int = 0
    ret_min: float = math.inf
    ret_max: float = -math.inf
    ret_count: int = 0
    bars_min: int | None = None
    bars_max: int | None = None
    bars_count: int = 0
    bars_distinct: set[int] = field(default_factory=set)


def _update_inst_and_sector(
    st: _Pass1State,
    *,
    sym: str,
    inst_id: str,
    sector: str | None,
    raw_costs: tuple[float, float, float, float, float, float, float, float],
) -> None:
    raw_pnl, fees, tax, spread, impact, funding, swap, borrow = raw_costs
    sec = st.by_sec.setdefault(sector, {"sector": sector, "net": 0.0, "costs": 0.0, "names": set()})
    sec["names"].add(sym)
    sec["net"] += raw_pnl
    sec["costs"] += fees + tax + spread + impact + funding + swap + borrow

    entry = st.by_inst.setdefault(sym, {
        "instrument": sym, "instrumentId": inst_id, "sector": sector,
        "trades": 0, "pnl": 0.0, "fees": 0.0, "tax": 0.0, "spread": 0.0,
        "impact": 0.0, "funding": 0.0, "swap": 0.0, "borrow": 0.0, "wins": 0,
    })
    if entry["sector"] != sector:
        entry["sector"] = None
    entry["trades"] += 1
    rounded_vals = (
        ("pnl", _r(raw_pnl, 6)), ("fees", _r(fees, 6)), ("tax", _r(tax, 6)),
        ("spread", _r(spread, 6)), ("impact", _r(impact, 6)), ("funding", _r(funding, 6)),
        ("swap", _r(swap, 6)), ("borrow", _r(borrow, 6)),
    )
    for k, rv in rounded_vals:
        entry[k] += rv or 0.0
    if (rounded_vals[0][1] or 0.0) > 0.0:
        entry["wins"] += 1


def _update_closed_trade_pass1(
    st: _Pass1State,
    *,
    tid: int,
    side: str,
    exit_by: str,
    pnl_r: float,
    ret_r: float | None,
    mae_r: float | None,
    mfe_r: float | None,
    bars_i: int | None,
    days_r: float | None,
) -> None:
    ci = st.closed_count
    st.closed_count += 1
    acc_kw = {"trade_id": tid, "pnl": pnl_r, "bars": bars_i, "mae": mae_r, "mfe": mfe_r, "ret": ret_r, "days": days_r}
    st.side_all.add(**acc_kw)
    if side == "Long":
        st.side_long.add(**acc_kw)
    elif side == "Short":
        st.side_short.add(**acc_kw)

    ex = st.by_exit.setdefault(
        exit_by,
        {"exit": exit_by, "trades": 0, "pnl": 0.0, "wins": 0, "bars_s": 0.0, "bars_n": 0, "mae_s": 0.0, "mae_n": 0, "mfe_s": 0.0, "mfe_n": 0},
    )
    ex["trades"] += 1
    ex["pnl"] += pnl_r
    ex["wins"] += 1 if pnl_r > 0.0 else 0
    if bars_i is not None:
        ex["bars_s"] += float(bars_i)
        ex["bars_n"] += 1
        st.bars_count += 1
        st.bars_min = bars_i if st.bars_min is None else min(st.bars_min, bars_i)
        st.bars_max = bars_i if st.bars_max is None else max(st.bars_max, bars_i)
        if len(st.bars_distinct) <= 20:
            st.bars_distinct.add(bars_i)
    if mae_r is not None:
        ex["mae_s"] += mae_r
        ex["mae_n"] += 1
    if mfe_r is not None:
        ex["mfe_s"] += mfe_r
        ex["mfe_n"] += 1
    if ret_r is not None and math.isfinite(ret_r):
        rp = ret_r * 100.0
        st.ret_count += 1
        if rp < st.ret_min:
            st.ret_min = rp
        if rp > st.ret_max:
            st.ret_max = rp

    st.extrema.update(ci, "ret", ret_r)
    st.extrema.update(ci, "pnl", pnl_r)
    st.extrema.update(ci, "mae", mae_r)
    st.extrema.update(ci, "mfe", mfe_r)
    st.extrema.update(ci, "bars", float(bars_i) if bars_i is not None else None)


def _run_trades_pass1(path: Path, data: MarketData) -> _Pass1State:
    import pyarrow.parquet as pq

    st = _Pass1State()
    bar_lookup = _build_entry_bar_lookup(data)
    cols = [
        "id", "instrument", "instrumentId", "side", "entryBarTime", "exit",
        "exitPrice", "exitBy", "qty", "pnl", "ret", "fees", "tax", "spread",
        "impact", "funding", "swap", "borrow", "mae", "mfe", "bars", "days",
    ]
    pf = pq.ParquetFile(path)
    for batch in pf.iter_batches(batch_size=_BATCH_SIZE, columns=cols):
        arrays = [batch.column(i).to_pylist() for i in range(len(cols))]
        n_rows = len(arrays[0])
        st.total_count += n_rows
        for i in range(n_rows):
            tid = int(arrays[0][i])
            sym = str(arrays[1][i])
            inst_id = str(arrays[2][i])
            side = str(arrays[3][i])
            entry_bar_ms = int(arrays[4][i])
            exit_ms = arrays[5][i]
            exit_px = arrays[6][i]
            exit_by = str(arrays[7][i])
            qty_val = parse_trade_amount(arrays[8][i], field_name="trade.qty")
            raw_pnl = parse_trade_amount(arrays[9][i], field_name="trade.pnl")
            raw_ret = arrays[10][i]
            fees, tax, spread = float(arrays[11][i]), float(arrays[12][i]), float(arrays[13][i])
            impact, funding, swap, borrow = float(arrays[14][i]), float(arrays[15][i]), float(arrays[16][i]), float(arrays[17][i])
            mae_r = _r(arrays[18][i], 6)
            mfe_r = _r(arrays[19][i], 6)
            bars_i = int(arrays[20][i]) if arrays[20][i] is not None else None
            days_r = _r(arrays[21][i], 3)

            sector = _resolve_sector(data, sym, entry_bar_ms, bar_lookup)
            _update_inst_and_sector(
                st,
                sym=sym,
                inst_id=inst_id,
                sector=sector,
                raw_costs=(raw_pnl, fees, tax, spread, impact, funding, swap, borrow),
            )
            if exit_by == "liquidation":
                ex_px_r = _r(parse_trade_amount(exit_px, field_name="trade.exit_price"), 10) if exit_px is not None else None
                st.liquidation_events.append({
                    "time": exit_ms,
                    "event": "Liquidated",
                    "detail": f"{side} {_r(qty_val, 10)} {sym} @ {ex_px_r}",
                })
            pnl_r = _r(raw_pnl, 6)
            if exit_ms is not None and pnl_r is not None:
                _update_closed_trade_pass1(
                    st,
                    tid=tid,
                    side=side,
                    exit_by=exit_by,
                    pnl_r=pnl_r,
                    ret_r=_r(raw_ret, 6) if raw_ret is not None else None,
                    mae_r=mae_r,
                    mfe_r=mfe_r,
                    bars_i=bars_i,
                    days_r=days_r,
                )
    return st


@dataclass
class _Pass2State:
    keep: set[int]
    ret_edges: np.ndarray | None
    ret_counts: np.ndarray | None
    use_discrete: bool
    distinct: list[int] | None
    win_disc: dict[int, int]
    loss_disc: dict[int, int]
    bars_edges: np.ndarray | None
    w_hist: np.ndarray | None
    l_hist: np.ndarray | None
    sampled_rows: list[dict[str, Any]] = field(default_factory=list)
    closed_idx: int = 0

    @classmethod
    def from_pass1(cls, st: _Pass1State) -> _Pass2State:
        keep = st.extrema.build_keep_indices(st.closed_count, MAX_SCATTER_TRADES)
        ret_edges = _compute_ret_hist_edges(st.ret_min, st.ret_max, st.ret_count)
        ret_counts = np.zeros(len(ret_edges) - 1, dtype=np.int64) if ret_edges is not None else None
        use_discrete = len(st.bars_distinct) <= 20
        distinct = sorted(st.bars_distinct) if use_discrete else None
        win_disc = {b: 0 for b in distinct} if distinct is not None else {}
        loss_disc = {b: 0 for b in distinct} if distinct is not None else {}
        bars_edges: np.ndarray | None = None
        w_hist: np.ndarray | None = None
        l_hist: np.ndarray | None = None
        if not use_discrete and st.bars_count > 0 and st.bars_min is not None and st.bars_max is not None:
            n_bins = min(15, max(5, int(round(math.sqrt(st.bars_count) * 1.5))))
            bars_edges = np.linspace(float(st.bars_min), float(st.bars_max), n_bins + 1)
            w_hist = np.zeros(n_bins, dtype=np.int64)
            l_hist = np.zeros(n_bins, dtype=np.int64)
        return cls(
            keep=keep, ret_edges=ret_edges, ret_counts=ret_counts,
            use_discrete=use_discrete, distinct=distinct, win_disc=win_disc, loss_disc=loss_disc,
            bars_edges=bars_edges, w_hist=w_hist, l_hist=l_hist,
        )

    def consume_batch(self, cols_data: list[list[Any]]) -> None:
        a_id, a_sym, a_exit, a_exby, a_pnl, a_ret, a_mae, a_mfe, a_bars = cols_data
        batch_rets: list[float] = []
        batch_wb: list[int] = []
        batch_lb: list[int] = []
        for i in range(len(a_id)):
            pnl_r = _r(a_pnl[i], 6) if (a_exit[i] is not None and a_pnl[i] is not None) else None
            if pnl_r is None:
                continue
            ci = self.closed_idx
            self.closed_idx += 1
            ret_r = _r(a_ret[i], 6) if a_ret[i] is not None else None
            if self.ret_edges is not None and ret_r is not None and math.isfinite(ret_r):
                batch_rets.append(ret_r * 100.0)
            b_val = a_bars[i]
            if b_val is not None:
                self._record_bar(int(b_val), pnl_r > 0.0, batch_wb, batch_lb)
            if ci in self.keep:
                self.sampled_rows.append({
                    "id": int(a_id[i]), "instrument": str(a_sym[i]), "exitBy": str(a_exby[i]),
                    "pnl": pnl_r, "ret": ret_r, "mae": _r(a_mae[i], 6), "mfe": _r(a_mfe[i], 6),
                    "bars": int(b_val) if b_val is not None else None,
                })
        self._flush_histograms(batch_rets, batch_wb, batch_lb)

    def _record_bar(self, bi: int, is_win: bool, batch_wb: list[int], batch_lb: list[int]) -> None:
        if self.use_discrete:
            (self.win_disc if is_win else self.loss_disc)[bi] += 1
        elif is_win:
            batch_wb.append(bi)
        else:
            batch_lb.append(bi)

    def _flush_histograms(self, batch_rets: list[float], batch_wb: list[int], batch_lb: list[int]) -> None:
        if self.ret_edges is not None and self.ret_counts is not None and batch_rets:
            self.ret_counts += np.histogram(batch_rets, bins=self.ret_edges)[0]
        if self.bars_edges is not None and self.w_hist is not None and self.l_hist is not None:
            if batch_wb:
                self.w_hist += np.histogram(batch_wb, bins=self.bars_edges)[0]
            if batch_lb:
                self.l_hist += np.histogram(batch_lb, bins=self.bars_edges)[0]

    def build_held_figure(self, st: _Pass1State, no_trades: str) -> dict[str, Any]:
        if st.bars_count == 0:
            return {"key": "strategy.barsHeld", "unavailable": no_trades}
        if self.distinct is not None:
            return _format_bars_hist_fig(
                self.distinct,
                [self.win_disc[b] for b in self.distinct],
                [self.loss_disc[b] for b in self.distinct],
            )
        assert self.bars_edges is not None and self.w_hist is not None and self.l_hist is not None
        x_b = [round(float(c), 1) for c in (0.5 * (self.bars_edges[:-1] + self.bars_edges[1:]))]
        return _format_bars_hist_fig(x_b, [int(v) for v in self.w_hist.tolist()], [int(v) for v in self.l_hist.tolist()])


def _run_trades_pass2_figures(path: Path, st: _Pass1State) -> dict[str, Any]:
    no_trades = t("No closed trades")
    if st.closed_count == 0:
        return {
            "returns": {"key": "strategy.tradeReturns", "unavailable": no_trades},
            "held": {"key": "strategy.barsHeld", "unavailable": no_trades},
            "mae": {"key": "strategy.mae", "unavailable": no_trades},
            "mfe": {"key": "strategy.mfe", "unavailable": no_trades},
        }
    import pyarrow.parquet as pq

    p2 = _Pass2State.from_pass1(st)
    cols = ["id", "instrument", "exit", "exitBy", "pnl", "ret", "mae", "mfe", "bars"]
    pf = pq.ParquetFile(path)
    for batch in pf.iter_batches(batch_size=_BATCH_SIZE, columns=cols):
        p2.consume_batch([batch.column(i).to_pylist() for i in range(len(cols))])

    return {
        "returns": _format_returns_hist_fig(st.ret_min, st.ret_count, p2.ret_edges, p2.ret_counts, no_trades),
        "held": p2.build_held_figure(st, no_trades),
        "mae": _build_excursion_scatter(p2.sampled_rows, "mae", "strategy.mae", no_trades),
        "mfe": _build_excursion_scatter(p2.sampled_rows, "mfe", "strategy.mfe", no_trades),
    }


def _finalize_sectors_and_instruments(
    st: _Pass1State,
    result: RunResult,
    tables_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    account_costs = (
        -sum(row.amount for row in result.ledger if row.kind == "margin_interest")
        if result.ledger
        else stream_margin_interest(tables_dir)
    )
    return _finalize_sectors_and_instruments_dicts(
        st.by_inst,
        st.by_sec,
        currency=result.currency,
        bankruptcy_deficit=result.bankruptcy_deficit,
        account_costs=account_costs,
    )


def stream_trades_report_summary(
    tables_dir: Path,
    result: RunResult,
    data: MarketData,
) -> dict[str, Any]:
    """Stream ``trades.parquet`` & ``ledger.parquet`` to build all trade-dependent report sections."""
    path = tables_dir / "trades.parquet"
    st = _run_trades_pass1(path, data) if path.is_file() else _Pass1State()
    by_exit = [
        {
            "exit": _humanize_exit(e["exit"]),
            "exitKey": e["exit"],
            "trades": e["trades"],
            "pnl": _r(e["pnl"]),
            "winRate": _r(e["wins"] / e["trades"], 4),
            "averageBars": _r(e["bars_s"] / e["bars_n"], 2) if e["bars_n"] else None,
            "averageMae": _r(e["mae_s"] / e["mae_n"]) if e["mae_n"] else None,
            "averageMfe": _r(e["mfe_s"] / e["mfe_n"]) if e["mfe_n"] else None,
        }
        for e in st.by_exit.values()
    ]
    figures = _run_trades_pass2_figures(path, st)
    sec_sectors, sec_instruments = _finalize_sectors_and_instruments(st, result, tables_dir)
    side_long = st.side_long.to_dict()
    side_short = st.side_short.to_dict()
    side_all = st.side_all.to_dict()
    sec_trades = {
        "count": st.closed_count,
        "total": st.total_count,
        "openAtEnd": st.total_count - st.closed_count,
        "sampled": st.closed_count > MAX_SCATTER_TRADES,
        "sampleLimit": MAX_SCATTER_TRADES,
        "split": {"all": side_all, "long": side_long, "short": side_short},
        "byExit": by_exit,
        "figures": figures,
    }
    return {
        "long": side_long,
        "short": side_short,
        "all": side_all,
        "sec_trades": sec_trades,
        "sec_sectors": sec_sectors,
        "sec_instruments": sec_instruments,
        "liquidation_events": st.liquidation_events,
        "trades_total": st.total_count,
        "closed_count": st.closed_count,
    }
