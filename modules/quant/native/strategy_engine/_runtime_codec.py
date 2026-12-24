"""Dict <-> Python dataclass codecs and strategy hook inspection for ``RustClockEngine``."""
from __future__ import annotations

from typing import Any

from .types import (
    Fill,
    LedgerEntry,
    Order,
    Position,
    TradeRecord,
)


def _dict_to_order(d: dict[str, Any]) -> Order:
    o = Order(
        order_id=int(d["order_id"]),
        symbol_idx=int(d["symbol_idx"]),
        symbol=str(d["symbol"]),
        side=int(d["side"]),
        order_type=int(d["order_type"]),
        qty=float(d["qty"]),
        limit_price=float(d["limit_price"]),
        trigger_price=float(d["trigger_price"]),
        trail_offset=float(d.get("trail_offset", 0.0)),
        trail_pct=float(d.get("trail_pct", 0.0)),
        post_only=bool(d.get("post_only", False)),
        tif=int(d["tif"]),
        reduce_only=bool(d["reduce_only"]),
        trigger_basis=int(d["trigger_basis"]),
        position_side=int(d["position_side"]),
        position_id=int(d.get("position_id", 0)),
        created_bar=int(d["created_bar"]),
        created_time_ns=int(d["created_time_ns"]),
        activate_time_ns=int(d.get("activate_time_ns", 0)),
        tag=str(d["tag"]),
        oco_group=int(d["oco_group"]),
        parent_id=int(d["parent_id"]),
        stop_loss=float(d["stop_loss"]),
        take_profit=float(d["take_profit"]),
        stop_limit_price=float(d["stop_limit_price"]),
        stop_trigger_basis=int(d["stop_trigger_basis"]),
        is_strategy_risk_order=bool(d["is_strategy_risk_order"]),
        fill_on=str(d["fill_on"]),
        is_full_close=bool(d["is_full_close"]),
        is_delisting_exit=bool(d["is_delisting_exit"]),
        is_liquidation=bool(d["is_liquidation"]),
    )
    o.filled_qty = float(d["filled_qty"])
    o.status = int(d["status"])
    o.active_bar = int(d["active_bar"])
    o.filled_bar = int(d["filled_bar"])
    o.filled_time_ns = int(d["filled_time_ns"])
    o.avg_fill_price = float(d["avg_fill_price"])
    o.reason = str(d["reason"])
    o.converted_from_stop_limit = bool(d["converted_from_stop_limit"])
    return o


def _dict_to_fill(d: dict[str, Any]) -> Fill:
    return Fill(
        fill_id=int(d["fill_id"]),
        order_id=int(d["order_id"]),
        position_id=int(d.get("position_id", 0)),
        symbol_idx=int(d["symbol_idx"]),
        symbol=str(d["symbol"]),
        side=int(d["side"]),
        position_side=int(d["position_side"]),
        qty=float(d["qty"]),
        price=float(d["price"]),
        base_price=float(d["base_price"]),
        bar_idx=int(d["bar_idx"]),
        bar_open_time_ns=int(d["bar_open_time_ns"]),
        fill_time_ns=int(d["fill_time_ns"]),
        fee=float(d["fee"]),
        tax=float(d["tax"]),
        spread_cost=float(d["spread_cost"]),
        impact_cost=float(d["impact_cost"]),
        tag=str(d["tag"]),
        is_liquidation=bool(d["is_liquidation"]),
        fx_rate=float(d.get("fx_rate", 1.0)),
    )


def _dict_to_position(d: dict[str, Any]) -> Position:
    p = Position(
        symbol_idx=int(d["symbol_idx"]),
        symbol=str(d["symbol"]),
        position_side=int(d["position_side"]),
        position_id=int(d.get("position_id", 0)),
    )
    p.qty = float(d["qty"])
    p.avg_entry_price = float(d["avg_entry_price"])
    p.cost_basis = float(d["cost_basis"])
    p.sellable_qty = float(d["sellable_qty"])
    p.locked_short_proceeds = float(d["locked_short_proceeds"])
    p.entry_bar = int(d["entry_bar"])
    p.entry_bar_open_ns = int(d.get("entry_bar_open_ns", 0))
    p.entry_time_ns = int(d["entry_time_ns"])
    p.peak_qty = float(d["peak_qty"])
    p.mae = float(d["mae"])
    p.mfe = float(d["mfe"])
    p.last_valid_price = float(d["last_valid_price"])
    p.entry_tag = str(d.get("entry_tag", ""))
    p.sl_order_id = int(d.get("sl_order_id", 0))
    p.tp_order_id = int(d.get("tp_order_id", 0))
    p.trade_fees = float(d.get("trade_fees", 0.0))
    p.trade_tax = float(d.get("trade_tax", 0.0))
    p.trade_spread = float(d.get("trade_spread", 0.0))
    p.trade_impact = float(d.get("trade_impact", 0.0))
    p.trade_funding = float(d.get("trade_funding", 0.0))
    p.trade_swap = float(d.get("trade_swap", 0.0))
    p.trade_borrow = float(d.get("trade_borrow", 0.0))
    p.trade_dividends = float(d.get("trade_dividends", 0.0))
    p.trade_cash_in_lieu = float(d.get("trade_cash_in_lieu", 0.0))
    p.trade_realized_partial = float(d.get("trade_realized_partial", 0.0))
    return p


def _dict_to_trade(d: dict[str, Any]) -> TradeRecord:
    return TradeRecord(
        trade_id=int(d["trade_id"]),
        position_id=int(d.get("position_id", 0)),
        symbol_idx=int(d["symbol_idx"]),
        symbol=str(d["symbol"]),
        instrument_id=str(d["instrument_id"]),
        side=str(d["side"]),
        entry_bar=int(d["entry_bar"]),
        exit_bar=None if d["exit_bar"] is None else int(d["exit_bar"]),
        entry_time_ns=int(d["entry_time_ns"]),
        exit_time_ns=None if d["exit_time_ns"] is None else int(d["exit_time_ns"]),
        entry_price=float(d["entry_price"]),
        exit_price=None if d["exit_price"] is None else float(d["exit_price"]),
        mark_price=None if d["mark_price"] is None else float(d["mark_price"]),
        qty=float(d["qty"]),
        pnl=float(d["pnl"]),
        ret=None if d["ret"] is None else float(d["ret"]),
        fees=float(d["fees"]),
        spread=float(d["spread"]),
        impact=float(d["impact"]),
        funding=float(d["funding"]),
        borrow=float(d["borrow"]),
        dividends=float(d["dividends"]),
        cash_in_lieu=float(d["cash_in_lieu"]),
        mae=float(d["mae"]),
        mfe=float(d["mfe"]),
        bars=int(d["bars"]),
        days=float(d["days"]),
        exit_by=str(d["exit_by"]),
        swap=float(d.get("swap", 0.0)),
        tax=float(d.get("tax", 0.0)),
    )


def _dict_to_ledger(d: dict[str, Any]) -> LedgerEntry:
    return LedgerEntry(
        time_ns=int(d["time_ns"]),
        bar_idx=int(d["bar_idx"]),
        symbol_idx=int(d["symbol_idx"]),
        symbol=str(d["symbol"]),
        kind=str(d["kind"]),
        amount=float(d["amount"]),
        currency=str(d["currency"]),
        rate=float(d["rate"]),
        detail=str(d["detail"]),
    )


def _sync_order_from_dict(o: Order, d: dict[str, Any]) -> Order:
    o.qty = float(d["qty"])
    o.filled_qty = float(d["filled_qty"])
    o.limit_price = float(d["limit_price"])
    o.trigger_price = float(d["trigger_price"])
    o.status = int(d["status"])
    o.active_bar = int(d["active_bar"])
    o.filled_bar = int(d["filled_bar"])
    o.filled_time_ns = int(d["filled_time_ns"])
    o.avg_fill_price = float(d["avg_fill_price"])
    o.reason = str(d["reason"])
    o.converted_from_stop_limit = bool(d["converted_from_stop_limit"])
    return o


def _detect_hooks(strategy: Any) -> dict[str, bool]:
    """Inspect strategy methods once (rejecting legacy ``on_quote`` and ignoring base no-op stubs)."""
    on_q = getattr(strategy, "on_quote", None)
    if callable(on_q) and not getattr(on_q, "_talyx_base_noop", False):
        raise ValueError(
            f"Strategy {type(strategy).__name__!r} defines legacy 'on_quote'; rename it to 'on_tick(self, ctx, tick)'."
        )
    names = (
        "on_start",
        "on_bars",
        "on_bar",
        "on_tick",
        "on_trade",
        "on_timer",
        "on_fill",
        "on_order_accepted",
        "on_order_modified",
        "on_order_cancelled",
        "on_order_rejected",
        "on_order_status",
        "on_corporate_action",
        "on_aggregated_bar",
    )
    out: dict[str, bool] = {}
    for k in names:
        fn = getattr(strategy, k, None)
        out[k] = bool(callable(fn) and not getattr(fn, "_talyx_base_noop", False))
    return out


def normalize_magnifier_bars(
    magnifier_bars: Any,
    n_symbols: int,
) -> list[list[tuple[int, int, float, float, float, float, float]]] | None:
    """Accept either ``list[list[...]]`` (indexed by sym_idx) or ``dict[int, list[...]]``."""
    if magnifier_bars is None:
        return None
    if isinstance(magnifier_bars, dict):
        out: list[list[tuple[int, int, float, float, float, float, float]]] = [[] for _ in range(n_symbols)]
        for sym_idx, bars in magnifier_bars.items():
            idx = int(sym_idx)
            if 0 <= idx < n_symbols:
                out[idx] = list(bars)
        return out
    return list(magnifier_bars)
