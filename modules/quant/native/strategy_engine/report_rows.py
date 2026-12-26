"""Table row builders and streamed Parquet summary helpers for Strategy reports."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ._report_stream import stream_trades_report_summary
from .market_data import MarketData
from .report_figures import MAX_SCATTER_TRADES, _build_trade_figures, _r, parse_trade_amount
from .report_sections import (
    _build_entry_tags_summary,
    _build_exits_summary,
    _build_sectors_and_instruments,
    _side_summary,
)
from .types import OrderStatus, OrderType, RunResult


def bar_open_ms(data: MarketData, bar_i: int, sym_i: int) -> int:
    if data.n_bars == 0 or bar_i < 0 or bar_i >= data.n_bars:
        return 0
    if data.bar_open_times_ns is not None and 0 <= sym_i < data.n_symbols:
        v = int(data.bar_open_times_ns[bar_i, sym_i])
        if v > 0:
            return v // 1_000_000
    return int(data.open_times_ns[bar_i]) // 1_000_000


def _entry_tag_maps(result: RunResult) -> tuple[dict[int, str], dict[tuple[str, int, str], str]]:
    """Build deterministic entry-tag lookups from fills (by ``position_id`` and by ``(symbol, time_ns, side)``)."""
    by_pos: dict[int, str] = {}
    by_key: dict[tuple[str, int, str], str] = {}
    for f in result.fills:
        tag = str(f.tag or "").strip()
        if not tag:
            continue
        pid = int(getattr(f, "position_id", 0) or 0)
        if pid > 0 and pid not in by_pos:
            by_pos[pid] = tag
        side_str = "Long" if f.side == 1 else "Short"
        by_key.setdefault((f.symbol, int(f.fill_time_ns), side_str), tag)
    return by_pos, by_key


def build_trade_rows(result: RunResult, data: MarketData) -> list[dict[str, Any]]:
    tag_by_pos, tag_by_key = _entry_tag_maps(result)
    trade_rows: list[dict[str, Any]] = []
    for tr in result.trades:
        pnl_val = parse_trade_amount(tr.pnl, field_name="trade.pnl")
        qty_val = parse_trade_amount(tr.qty, field_name="trade.qty")
        entry_px_val = parse_trade_amount(tr.entry_price, field_name="trade.entry_price")
        exit_px_val = parse_trade_amount(tr.exit_price, field_name="trade.exit_price") if tr.exit_price is not None else None
        pid = int(getattr(tr, "position_id", 0) or 0)
        entry_tag = tag_by_pos.get(pid) if pid > 0 else None
        if not entry_tag:
            entry_tag = tag_by_key.get((tr.symbol, int(tr.entry_time_ns), tr.side))
        trade_rows.append({
            "id": tr.trade_id,
            **({"positionId": pid} if pid else {}),
            "instrument": tr.symbol,
            "instrumentId": tr.instrument_id,
            "side": tr.side,
            "entryTag": entry_tag or None,
            "entry": tr.entry_time_ns // 1_000_000,
            "entryBarTime": bar_open_ms(data, tr.entry_bar, tr.symbol_idx) or (tr.entry_time_ns // 1_000_000),
            "exitBarTime": (
                (bar_open_ms(data, tr.exit_bar, tr.symbol_idx) or (tr.exit_time_ns // 1_000_000 if tr.exit_time_ns else None))
                if tr.exit_bar is not None
                else None
            ),
            "exit": (tr.exit_time_ns // 1_000_000) if tr.exit_time_ns is not None else None,
            "entryPrice": _r(entry_px_val, 10),
            "exitPrice": _r(exit_px_val, 10) if exit_px_val is not None else None,
            "markPrice": _r(tr.mark_price, 10),
            "exitBy": tr.exit_by,
            "qty": _r(qty_val, 10),
            "pnl": _r(pnl_val, 6),
            "ret": _r(tr.ret, 6),
            "fees": _r(tr.fees, 6),
            "tax": _r(tr.tax, 6),
            "spread": _r(tr.spread, 6),
            "impact": _r(tr.impact, 6),
            "funding": _r(tr.funding, 6),
            "swap": _r(tr.swap, 6),
            "borrow": _r(tr.borrow, 6),
            "dividends": _r(tr.dividends, 6),
            "cashInLieu": _r(tr.cash_in_lieu, 6),
            "mae": _r(tr.mae, 6),
            "mfe": _r(tr.mfe, 6),
            "bars": tr.bars,
            "days": _r(tr.days, 3),
        })
    return trade_rows


def build_order_and_fill_rows(
    result: RunResult,
    data: MarketData,
) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, Any]], list[dict[str, Any]]]:
    order_rows: list[dict[str, Any]] = []
    order_counts: dict[str, int] = {}
    rej_counts: dict[str, int] = {}
    for o in result.orders:
        st_lbl = "Liquidation stop" if o.is_liquidation else OrderStatus.label(o.status)
        order_counts[st_lbl] = order_counts.get(st_lbl, 0) + 1
        if st_lbl == "Rejected":
            rk = str(o.reason or "Unknown").strip() or "Unknown"
            rej_counts[rk] = rej_counts.get(rk, 0) + 1
        order_rows.append({
            "id": o.order_id,
            "time": o.created_time_ns // 1_000_000,
            "filledAt": (o.filled_time_ns // 1_000_000) if o.filled_time_ns else None,
            "instrument": o.symbol,
            "symbol": o.symbol,
            "side": "Buy" if o.side == 1 else "Sell",
            "type": OrderType.label(o.order_type),
            "qty": _r(o.qty, 10),
            "filled": _r(o.filled_qty, 10),
            "price": _r(o.avg_fill_price or o.limit_price or o.trigger_price, 10),
            "trigger": _r(o.trigger_price, 10) if o.trigger_price else None,
            "status": st_lbl,
            "reason": o.reason or None,
            "tag": o.tag or None,
        })

    rejected_by_reason = [
        {"reason": r_key, "count": cnt}
        for r_key, cnt in sorted(rej_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    fill_rows = [
        {
            "fillId": f.fill_id,
            "orderId": f.order_id,
            "instrument": f.symbol,
            "instrumentId": data.specs[f.symbol_idx].instrument_id if 0 <= f.symbol_idx < len(data.specs) else "",
            "barIdx": f.bar_idx,
            "barOpenTime": f.bar_open_time_ns // 1_000_000,
            "time": f.fill_time_ns // 1_000_000,
            "side": "buy" if f.side == 1 else "sell",
            "price": _r(f.price, 10),
            "quantity": _r(f.qty, 10),
            "fee": _r(f.fee, 6),
            "tax": _r(f.tax, 6),
            "spread": _r(f.spread_cost, 6),
            "impact": _r(f.impact_cost, 6),
            "tag": f.tag or None,
            **({"positionId": f.position_id} if getattr(f, "position_id", 0) else {}),
        }
        for f in result.fills
    ]
    return order_rows, order_counts, fill_rows, rejected_by_reason


def build_ledger_rows(result: RunResult) -> list[dict[str, Any]]:
    return [
        {
            "time": row.time_ns // 1_000_000,
            "barIdx": row.bar_idx,
            "instrument": row.symbol,
            "kind": row.kind,
            "amount": _r(row.amount, 6),
            "currency": row.currency,
            "rate": _r(row.rate, 8),
            "detail": row.detail or "",
        }
        for row in result.ledger
    ]


def build_daily_and_rebalance_rows(
    result: RunResult,
    *,
    daily_dates: list[str],
    daily_times_ms: list[int],
    daily_close_times_ms: list[int],
    eq_vals: np.ndarray,
    returns: pd.Series,
    dd_vals: np.ndarray,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    known_ns = result.daily_known_times_ns
    daily_rows = [
        {
            "date": daily_dates[i],
            "time": daily_times_ms[i],
            "closeTime": daily_close_times_ms[i],
            "availableAt": (
                int(known_ns[i]) // 1_000_000
                if known_ns is not None and i < len(known_ns)
                else daily_close_times_ms[i]
            ),
            "equity": float(eq_vals[i]),
            "return": float(returns.iloc[i]),
            "drawdown": _r(float(dd_vals[i]), 6),
            "grossExposure": _r(float(result.gross_exposure[i]), 6) if result.gross_exposure is not None else 0.0,
            "netExposure": _r(float(result.net_exposure[i]), 6) if result.net_exposure is not None else 0.0,
            "cash": _r(float(result.cash_series[i]), 6) if result.cash_series is not None else None,
            "marginUsed": _r(float(result.margin_used[i]), 6) if result.margin_used is not None else 0.0,
            "maintMargin": _r(float(result.maint_margin[i]), 6) if result.maint_margin is not None else 0.0,
        }
        for i in range(len(daily_times_ms))
    ]
    rebalance_rows = [
        {
            "at": r["time_ns"] // 1_000_000,
            "barIdx": r["bar_idx"],
            "targets": dict(r.get("targets") or {}),
            "actual": dict(r.get("actual") or {}),
            "unfilled": list(r.get("unfilled") or []),
            "skipped": r.get("skipped"),
            "orderCount": len(r.get("order_ids") or []),
        }
        for r in result.rebalances
    ]
    return daily_rows, rebalance_rows


def stream_rejected_by_reason(streamed_dir: Path) -> list[dict[str, Any]]:
    orders_pq = streamed_dir / "orders.parquet"
    if not orders_pq.is_file():
        return []
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(orders_pq)
    names = set(pf.schema_arrow.names)
    if "status" not in names:
        return []
    cols = ["status", "reason"] if "reason" in names else ["status"]
    counts: dict[str, int] = {}
    for batch in pf.iter_batches(batch_size=65_536, columns=cols):
        statuses = batch.column("status").to_pylist()
        reasons = batch.column("reason").to_pylist() if "reason" in cols else [None] * len(statuses)
        for st, rsn in zip(statuses, reasons, strict=True):
            if st == "Rejected":
                rk = str(rsn or "Unknown").strip() or "Unknown"
                counts[rk] = counts.get(rk, 0) + 1
    return [{"reason": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _load_stream_fill_tag_lookups(
    streamed_dir: Path,
) -> tuple[dict[int, str], dict[tuple[str, int, str], str]]:
    import pyarrow.parquet as pq

    by_pos: dict[int, str] = {}
    by_key: dict[tuple[str, int, str], str] = {}
    fills_pq = streamed_dir / "fills.parquet"
    if not fills_pq.is_file():
        return by_pos, by_key
    fp = pq.ParquetFile(fills_pq)
    fnames = set(fp.schema_arrow.names)
    if "tag" not in fnames:
        return by_pos, by_key
    fcols = [c for c in ("positionId", "instrument", "time", "side", "tag") if c in fnames]
    for batch in fp.iter_batches(batch_size=65_536, columns=fcols):
        cols = {c: batch.column(c).to_pylist() for c in fcols}
        for i, raw_tag in enumerate(cols["tag"]):
            tag = str(raw_tag or "").strip()
            if not tag:
                continue
            pid = int(cols["positionId"][i] or 0) if "positionId" in cols else 0
            if pid > 0:
                by_pos.setdefault(pid, tag)
            if "instrument" in cols and "time" in cols and "side" in cols:
                side_lbl = "Long" if str(cols["side"][i] or "").lower() in ("buy", "long", "1") else "Short"
                by_key.setdefault((str(cols["instrument"][i] or ""), int(cols["time"][i] or 0), side_lbl), tag)
    return by_pos, by_key


def _stream_entry_tag_row(
    d: dict[str, list[Any]],
    i: int,
    by_pos: dict[int, str],
    by_key: dict[tuple[str, int, str], str],
) -> dict[str, Any] | None:
    if "exit" in d and (d["exit"][i] is None or pd.isna(d["exit"][i])):
        return None
    tag = d["entryTag"][i] if "entryTag" in d else None
    if not tag and "positionId" in d and d["positionId"][i]:
        tag = by_pos.get(int(d["positionId"][i]))
    if not tag and "instrument" in d and "entry" in d and "side" in d:
        tag = by_key.get((str(d["instrument"][i] or ""), int(d["entry"][i] or 0), str(d["side"][i] or "")))
    raw_pnl = parse_trade_amount(d["pnl"][i], field_name="trade.pnl") if "pnl" in d else 0.0
    raw_bars = d["bars"][i] if "bars" in d else None
    raw_mae = d["mae"][i] if "mae" in d else None
    raw_mfe = d["mfe"][i] if "mfe" in d else None
    return {
        "entryTag": tag or None,
        "pnl": _r(raw_pnl, 6),
        "bars": int(raw_bars) if raw_bars is not None else None,
        "mae": _r(raw_mae, 6) if raw_mae is not None else None,
        "mfe": _r(raw_mfe, 6) if raw_mfe is not None else None,
    }


def _stream_by_entry_tag(streamed_dir: Path) -> list[dict[str, Any]]:
    trades_pq = streamed_dir / "trades.parquet"
    if not trades_pq.is_file():
        return []
    import pyarrow.parquet as pq

    by_pos, by_key = _load_stream_fill_tag_lookups(streamed_dir)
    tp = pq.ParquetFile(trades_pq)
    tnames = set(tp.schema_arrow.names)
    tcols = [c for c in ("positionId", "instrument", "side", "entry", "exit", "pnl", "bars", "mae", "mfe", "entryTag") if c in tnames]
    closed_rows: list[dict[str, Any]] = []
    for batch in tp.iter_batches(batch_size=65_536, columns=tcols):
        d = {c: batch.column(c).to_pylist() for c in tcols}
        n = len(next(iter(d.values()), ()))
        for i in range(n):
            row = _stream_entry_tag_row(d, i, by_pos, by_key)
            if row is not None:
                closed_rows.append(row)
    return _build_entry_tags_summary(closed_rows)


def build_trade_dependent_sections(
    result: RunResult,
    data: MarketData,
    trade_rows: list[dict[str, Any]],
    streamed_dir: str | None,
) -> dict[str, Any]:
    """Build trade/sector/instrument/liquidation summaries from RAM or streamed ``trades.parquet``."""
    if streamed_dir and not result.trades:
        pack = stream_trades_report_summary(Path(streamed_dir), result, data)
        if isinstance(pack.get("sec_trades"), dict) and "byEntryTag" not in pack["sec_trades"]:
            pack["sec_trades"]["byEntryTag"] = _stream_by_entry_tag(Path(streamed_dir))
        return pack
    side_long = _side_summary([r for r in trade_rows if r["side"] == "Long"])
    side_short = _side_summary([r for r in trade_rows if r["side"] == "Short"])
    side_all = _side_summary(trade_rows)
    closed_rows = [r for r in trade_rows if r["exit"] is not None]
    sec_trades = {
        "count": len(closed_rows),
        "total": len(trade_rows),
        "openAtEnd": len(trade_rows) - len(closed_rows),
        "sampled": len(closed_rows) > MAX_SCATTER_TRADES,
        "sampleLimit": MAX_SCATTER_TRADES,
        "split": {"all": side_all, "long": side_long, "short": side_short},
        "byExit": _build_exits_summary(closed_rows),
        "byEntryTag": _build_entry_tags_summary(closed_rows),
        "figures": _build_trade_figures(closed_rows),
    }
    liq_events = [
        {
            "time": r["exit"],
            "event": "Liquidated",
            "detail": f"{r['side']} {r['qty']} {r['instrument']} @ {r['exitPrice']}",
        }
        for r in trade_rows
        if r["exitBy"] == "liquidation"
    ]
    sec_sectors, sec_instruments = _build_sectors_and_instruments(result, data, trade_rows)
    return {
        "long": side_long,
        "short": side_short,
        "all": side_all,
        "sec_trades": sec_trades,
        "sec_sectors": sec_sectors,
        "sec_instruments": sec_instruments,
        "liquidation_events": liq_events,
        "trades_total": len(trade_rows),
        "closed_count": len(closed_rows),
        "closed_rows": closed_rows,
    }
