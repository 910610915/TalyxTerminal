"""Native ``StrategyContext`` (``ctx.broker`` / ``ctx.portfolio`` / ``ctx.history`` / ``ctx.signals`` /
``ctx.indicators`` / ``ctx.plot`` / ``ctx.stat`` / ``ctx.log``) with ZERO module-level global state (E4).
"""
from __future__ import annotations

import math
from contextvars import ContextVar
from typing import Any

import numpy as np

from .indicators import IndicatorRegistry
from .types import (
    Order,
    OrderSide,
    OrderType,
    Position,
    PositionSide,
    TimeInForce,
    TriggerBasis,
)


class BrokerView:
    """Order submission, cancellation, and high-level portfolio rebalancing facade (``ctx.broker``)."""

    __slots__ = ("_engine",)

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def _sym_idx(self, symbol: str | int) -> int:
        if isinstance(symbol, int):
            return symbol
        idx = self._engine.data.symbol_to_idx.get(symbol)
        if idx is None:
            raise KeyError(f"Unknown instrument symbol: {symbol!r}")
        return idx

    def _parse_side(self, side: str | int) -> int:
        if isinstance(side, int):
            if side in (OrderSide.BUY, OrderSide.SELL):
                return side
            raise ValueError(f"Invalid order side: {side!r}")
        s = side.strip().lower()
        if s in ("buy", "long", "b"):
            return OrderSide.BUY
        if s in ("sell", "short", "s"):
            return OrderSide.SELL
        raise ValueError(f"Invalid order side: {side!r}")

    def _parse_tif(self, tif: str | int | None) -> int:
        if isinstance(tif, int):
            return tif
        text = (tif or "GTC").strip().upper()
        if text == "GFD" or text == "DAY":
            return TimeInForce.GFD
        if text == "IOC":
            return TimeInForce.IOC
        return TimeInForce.GTC

    def _resolve_trigger_basis(self, value: str | int | None) -> int:
        if value is None:
            return self._engine.config.default_trigger_basis
        return TriggerBasis.parse(value)

    def market(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        reduce_only: bool = False,
        tag: str = "",
        fill_on: str | None = None,
        position_side: int = PositionSide.NET,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_trigger_basis: str | int | None = None,
        is_full_close: bool = False,
    ) -> Order | None:
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=OrderType.MARKET,
            qty=float(qty),
            reduce_only=reduce_only,
            tag=tag,
            fill_on=fill_on or self._engine.config.fill_mode,
            position_side=position_side,
            stop_loss=float(stop_loss),
            take_profit=float(take_profit),
            stop_trigger_basis=self._resolve_trigger_basis(stop_trigger_basis),
            is_full_close=is_full_close,
        )

    def buy(self, symbol: str, qty: float, **kwargs: Any) -> Order | None:
        return self.market(symbol, OrderSide.BUY, qty, **kwargs)

    def sell(self, symbol: str, qty: float, **kwargs: Any) -> Order | None:
        return self.market(symbol, OrderSide.SELL, qty, **kwargs)

    def limit(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        price: float,
        *,
        tif: str | int = "GTC",
        reduce_only: bool = False,
        tag: str = "",
        oco_group: int = 0,
        is_strategy_risk_order: bool = False,
        position_side: int = PositionSide.NET,
    ) -> Order | None:
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=OrderType.LIMIT,
            qty=float(qty),
            limit_price=float(price),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=position_side,
        )

    def stop_market(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        trigger_price: float,
        *,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:stop",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: int = PositionSide.NET,
    ) -> Order | None:
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=OrderType.STOP_MARKET,
            qty=float(qty),
            trigger_price=float(trigger_price),
            trigger_basis=self._resolve_trigger_basis(trigger_basis),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=position_side,
        )

    def take_profit(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        trigger_price: float,
        *,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:target",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: int = PositionSide.NET,
    ) -> Order | None:
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=OrderType.TAKE_PROFIT,
            qty=float(qty),
            trigger_price=float(trigger_price),
            trigger_basis=self._resolve_trigger_basis(trigger_basis),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=position_side,
        )

    def stop_limit(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        trigger_price: float,
        limit_price: float,
        *,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:stop_limit",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: int = PositionSide.NET,
    ) -> Order | None:
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=OrderType.STOP_LIMIT,
            qty=float(qty),
            trigger_price=float(trigger_price),
            limit_price=float(limit_price),
            trigger_basis=self._resolve_trigger_basis(trigger_basis),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=position_side,
        )

    def bracket(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        limit_price: float = 0.0,
        trigger_basis: str | int | None = None,
        tag: str = "entry:bracket",
        fill_on: str | None = None,
    ) -> Order | None:
        """Submit an entry order with attached OCO stop-loss / take-profit children activated on fill."""
        order_type = OrderType.LIMIT if limit_price > 0.0 else OrderType.MARKET
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=order_type,
            qty=float(qty),
            limit_price=float(limit_price),
            tag=tag,
            fill_on=fill_on or self._engine.config.fill_mode,
            stop_loss=float(stop_loss),
            take_profit=float(take_profit),
            stop_trigger_basis=self._resolve_trigger_basis(trigger_basis),
            is_strategy_risk_order=True,
        )

    def oco(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        stop_price: float,
        take_profit_price: float,
        trigger_basis: str | int | None = None,
        reduce_only: bool = True,
    ) -> tuple[Order | None, Order | None]:
        """Submit a linked OCO Stop-Market + Take-Profit order pair."""
        group_id = self._engine.next_oco_group()
        sl = self.stop_market(
            symbol, side, qty, stop_price, trigger_basis=trigger_basis, reduce_only=reduce_only, oco_group=group_id
        )
        tp = self.take_profit(
            symbol, side, qty, take_profit_price, trigger_basis=trigger_basis, reduce_only=reduce_only, oco_group=group_id
        )
        return sl, tp

    def cancel(self, order_or_id: Order | int, *, reason: str = "cancelled_by_strategy") -> bool:
        return self._engine.cancel_order(order_or_id, reason=reason)

    def cancel_all(self, symbol: str | None = None, *, reason: str = "cancelled_by_strategy") -> int:
        sym_idx = self._sym_idx(symbol) if symbol is not None else None
        return self._engine.cancel_all_orders(sym_idx, reason=reason)

    def close(
        self,
        symbol: str,
        *,
        reason: str = "signal",
        fill_on: str | None = None,
        position_side: int = PositionSide.NET,
    ) -> Order | None:
        s = self._sym_idx(symbol)
        pos = self._engine.positions[(s, position_side)]
        if pos.qty == 0.0:
            return None
        side = OrderSide.SELL if pos.qty > 0.0 else OrderSide.BUY
        return self._engine.submit_order(
            symbol_idx=s,
            side=side,
            order_type=OrderType.MARKET,
            qty=abs(pos.qty),
            reduce_only=True,
            tag=f"exit:{reason}",
            fill_on=fill_on or self._engine.config.fill_mode,
            position_side=position_side,
            is_full_close=True,
        )

    def close_all(self, *, reason: str = "signal", fill_on: str | None = None) -> list[Order]:
        out: list[Order] = []
        for s, spec in enumerate(self._engine.data.specs):
            pos = self._engine.positions[(s, PositionSide.NET)]
            if pos.qty != 0.0:
                o = self.close(spec.symbol, reason=reason, fill_on=fill_on)
                if o is not None:
                    out.append(o)
        return out

    def target_value(
        self,
        symbol: str,
        value: float,
        *,
        tag: str = "rebalance",
        fill_on: str | None = None,
    ) -> Order | None:
        """Order delta to reach target signed notional ``value`` (in account currency, estimated on Phase 4 close)."""
        s = self._sym_idx(symbol)
        pos = self._engine.positions[(s, PositionSide.NET)]
        spec = self._engine.data.specs[s]
        px = self._engine.event_price(s)
        if px <= 0.0 or not math.isfinite(px):
            return None
        if abs(value) <= 1e-12:
            return self.close(symbol, reason=tag, fill_on=fill_on)
        fx = self._engine.fx_rate_at(self._engine.current_bar, s)
        target_qty = value / (px * spec.contract_multiplier * fx)
        if target_qty < 0.0 and self._engine.config.shorting == "off":
            target_qty = 0.0
        delta = target_qty - pos.qty
        if abs(delta) <= 1e-12:
            return None
        side = OrderSide.BUY if delta > 0.0 else OrderSide.SELL
        is_full_close = (target_qty == 0.0) and (pos.qty != 0.0)
        reduce_only = (pos.qty > 0.0 and delta < 0.0 and target_qty >= 0.0) or (
            pos.qty < 0.0 and delta > 0.0 and target_qty <= 0.0
        )
        return self._engine.submit_order(
            symbol_idx=s,
            side=side,
            order_type=OrderType.MARKET,
            qty=abs(delta),
            reduce_only=reduce_only,
            tag=tag,
            fill_on=fill_on or self._engine.config.fill_mode,
            is_full_close=is_full_close,
        )

    def target_weight(
        self,
        symbol: str,
        weight: float,
        *,
        tag: str = "rebalance",
        fill_on: str | None = None,
    ) -> Order | None:
        """Order delta to reach signed portfolio weight ``weight`` of current equity."""
        eq = self._engine.current_equity()
        if eq <= 0.0:
            return None
        return self.target_value(symbol, eq * float(weight), tag=tag, fill_on=fill_on)

    def rebalance_weights(
        self,
        weights: dict[str, float],
        *,
        tag: str = "rebalance",
        fill_on: str | None = None,
        close_missing: bool = True,
    ) -> list[Order]:
        """Rebalance multiple instruments cleanly (submitting reduces first, then increases).

        When ``close_missing=True`` (default), any currently held symbol omitted from ``weights``
        is closed to 0.0 so stale positions do not linger as zombie holdings.
        """
        eq = self._engine.current_equity()
        if eq <= 0.0:
            return []
        t = self._engine.current_bar
        effective_targets: dict[str, float] = {str(sym): float(w) for sym, w in weights.items()}
        target_idxs = {self._sym_idx(sym) for sym in effective_targets}
        if close_missing:
            for s in list(self._engine._active_pos_syms):
                if s not in target_idxs:
                    sym_name = self._engine.data.specs[s].symbol
                    effective_targets[sym_name] = 0.0

        pre_weights: dict[str, float] = {}
        reduces: list[tuple[str, float]] = []
        increases: list[tuple[str, float]] = []
        for sym, w in effective_targets.items():
            s = self._sym_idx(sym)
            pos = self._engine.positions[(s, PositionSide.NET)]
            spec = self._engine.data.specs[s]
            px = self._engine.event_price(s)
            fx = self._engine.fx_rate_at(t, s)
            cur_val = pos.qty * spec.contract_multiplier * px * fx if px > 0.0 else 0.0
            pre_weights[sym] = cur_val / eq if eq > 0.0 else 0.0
            tgt_val = eq * float(w)
            if abs(tgt_val) < abs(cur_val) or (cur_val * tgt_val < 0.0):
                reduces.append((sym, tgt_val))
            else:
                increases.append((sym, tgt_val))

        submitted: list[Order] = []
        order_ids_by_sym: dict[str, int] = {}
        unfilled_init: list[dict[str, Any]] = []
        for sym, val in (*reduces, *increases):
            o = self.target_value(sym, val, tag=tag, fill_on=fill_on)
            if o is not None:
                submitted.append(o)
                order_ids_by_sym[sym] = o.order_id
            else:
                s = self._sym_idx(sym)
                pos = self._engine.positions[(s, PositionSide.NET)]
                spec = self._engine.data.specs[s]
                px = self._engine.event_price(s)
                fx = self._engine.fx_rate_at(t, s)
                cur_val = pos.qty * spec.contract_multiplier * px * fx if px > 0.0 else 0.0
                if abs(val - cur_val) > 1e-6:
                    reason = "shorting_disabled" if (val < 0.0 and self._engine.config.shorting == "off") else "below_min_lot"
                    unfilled_init.append({"name": sym, "reason": reason})

        if not self._engine.config.lightweight and not self._engine._warmup_mode and t >= 0:
            self._engine.rebalance_calls.append({
                "bar_idx": t,
                "time_ns": self._engine.event_ns,
                "targets": dict(effective_targets),
                "order_ids": [o.order_id for o in submitted],
                "_order_ids": order_ids_by_sym,
                "_pre_weights": pre_weights,
                "_equity": eq,
                "actual": {},
                "unfilled": unfilled_init,
                "skipped": None,
            })
        return submitted

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        all_active = [
            *self._engine.open_orders,
            *self._engine._queued_open_orders,
            *self._engine._queued_close_orders,
        ]
        if symbol is None:
            return all_active
        s = self._sym_idx(symbol)
        return [o for o in all_active if o.symbol_idx == s]


class PortfolioView:
    """Read-only portfolio & cash ledger snapshot (``ctx.portfolio``)."""

    __slots__ = ("_engine",)

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    @property
    def equity(self) -> float:
        return self._engine.current_equity()

    @property
    def cash(self) -> float:
        return self._engine.cash

    @property
    def free_cash(self) -> float:
        return self._engine.cash

    @property
    def cash_by_currency(self) -> dict[str, float]:
        return dict(self._engine.cash_by_ccy)

    @property
    def locked_short_proceeds(self) -> float:
        return self._engine.total_locked_short_proceeds()

    @property
    def bankrupt(self) -> bool:
        return self._engine.bankrupt

    @property
    def bankruptcy_deficit(self) -> float:
        return self._engine.bankruptcy_deficit

    @property
    def currency(self) -> str:
        return self._engine.config.currency

    def position(self, symbol: str, position_side: int = PositionSide.NET) -> Position:
        s = self._engine.data.symbol_to_idx[symbol]
        return self._engine.positions[(s, position_side)]

    def position_qty(self, symbol: str, position_side: int = PositionSide.NET) -> float:
        s = self._engine.data.symbol_to_idx[symbol]
        return self._engine.positions[(s, position_side)].qty

    def sellable_qty(self, symbol: str) -> float:
        s = self._engine.data.symbol_to_idx[symbol]
        return self._engine.positions[(s, PositionSide.NET)].sellable_qty

    def positions(self) -> dict[str, Position]:
        out: dict[str, Position] = {}
        for s, spec in enumerate(self._engine.data.specs):
            pos = self._engine.positions[(s, PositionSide.NET)]
            if pos.qty != 0.0:
                out[spec.symbol] = pos
        return out


class HistoryView:
    """PIT dynamic forward-adjusted history window accessor (``ctx.history``, E6).

    Every price window is computed strictly as ``P_pit(s | t) = P_bwd(s) / M_P(t)`` for
    ``s <= t``, guaranteeing ZERO future leakage and ``window[-1] == raw_close[t]``.
    Volume windows scale strictly by pure-split ``M_V(t)`` (``V_pit(s | t) = V_bwd(s) * M_V(t)``).
    """

    __slots__ = ("_engine",)

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def _window(self, arr_bwd: np.ndarray, symbol: str, n: int, *, scale_mode: str) -> np.ndarray:
        t = self._engine.visible_bar
        if t < 0 or n <= 0:
            return np.empty(0, dtype=np.float64)
        s = self._engine.data.symbol_to_idx[symbol]
        lo = max(0, t - n + 1)
        seg = arr_bwd[lo : t + 1, s]
        if scale_mode == "price":
            mp_t = float(self._engine.data.mp[t, s])
            return seg / mp_t if mp_t > 0.0 else seg.copy()
        if scale_mode == "volume":
            mv_t = float(self._engine.data.mv[t, s])
            return seg * mv_t
        return seg.copy()

    def closes(self, symbol: str, n: int) -> np.ndarray:
        return self._window(self._engine.data.bwd_close, symbol, n, scale_mode="price")

    def pit_close_window(self, symbol: str, n: int) -> np.ndarray:
        """Alias for ``closes(symbol, n)`` returning exact float64 PIT forward-adjusted closes."""
        return self.closes(symbol, n)

    def opens(self, symbol: str, n: int) -> np.ndarray:
        return self._window(self._engine.data.bwd_open, symbol, n, scale_mode="price")

    def highs(self, symbol: str, n: int) -> np.ndarray:
        return self._window(self._engine.data.bwd_high, symbol, n, scale_mode="price")

    def lows(self, symbol: str, n: int) -> np.ndarray:
        return self._window(self._engine.data.bwd_low, symbol, n, scale_mode="price")

    def volumes(self, symbol: str, n: int) -> np.ndarray:
        return self._window(self._engine.data.bwd_volume, symbol, n, scale_mode="volume")

    def turnovers(self, symbol: str, n: int) -> np.ndarray:
        return self._window(self._engine.data.raw_turnover, symbol, n, scale_mode="none")


class SignalsView:
    """Point-in-time snapshot signal accessor enforcing ``availableAt <= T_close`` (A1 / E4)."""

    __slots__ = ("_engine", "_cursors")

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._cursors: dict[str, int] = {name: -1 for name in engine.data.signals}

    def advance_to(self, close_time_ns: int) -> None:
        """Advance signal cursors strictly up to ``availableAt <= close_time_ns``."""
        signals = self._engine.data.signals
        for name, table in signals.items():
            times = table["times_ns"]
            n_t = len(times)
            cur = self._cursors[name]
            while cur + 1 < n_t and int(times[cur + 1]) <= close_time_ns:
                cur += 1
            self._cursors[name] = cur

    def latest_timestamp(self, name: str) -> int | None:
        cur = self._cursors.get(name, -1)
        if cur < 0:
            return None
        table = self._engine.data.signals[name]
        latest = max((int(times[cur, s]) for times in table["available"].values()
                      for s in range(self._engine.data.n_symbols) if self._member(s)), default=0)
        return latest or None

    def cross_section(self, name: str, field: str | None = None) -> dict[str, float]:
        """Return ``{symbol: value}`` of the latest signal cross-section with ``availableAt <= T_close``."""
        cur = self._cursors.get(name, -1)
        if cur < 0:
            return {}
        table = self._engine.data.signals[name]
        fields = table["values"]
        fname = field if field is not None else next(iter(fields))
        row = fields[fname][cur]
        out: dict[str, float] = {}
        for s, spec in enumerate(self._engine.data.specs):
            if not self._member(s):
                continue
            v = float(row[s])
            if math.isfinite(v):
                out[spec.symbol] = v
        return out

    def _member(self, s):
        members = self._engine.data.membership
        return members is None or (self._engine.visible_bar >= 0 and members[self._engine.visible_bar, s])

    def get(self, name: str, symbol: str, field: str | None = None) -> float | None:
        cur = self._cursors.get(name, -1)
        if cur < 0:
            return None
        table = self._engine.data.signals[name]
        fields = table["values"]
        fname = field if field is not None else next(iter(fields))
        s = self._engine.data.symbol_to_idx[symbol]
        if not self._member(s):
            return None
        v = float(fields[fname][cur, s])
        return v if math.isfinite(v) else None

    def names(self) -> list[str]:
        return list(self._engine.data.signals.keys())


class StrategyContext:
    """Execution context passed to all ``Strategy`` protocol callbacks (zero global state)."""

    __slots__ = (
        "_engine",
        "broker",
        "portfolio",
        "history",
        "signals",
        "indicators",
        "params",
        "_plots",
        "_stats",
        "_logs",
    )

    _active = ContextVar("talyx_strategy_context", default=None)

    def __init__(self, engine: Any, params: dict[str, Any]) -> None:
        self._engine = engine
        self.broker = BrokerView(engine)
        self.portfolio = PortfolioView(engine)
        self.history = HistoryView(engine)
        self.signals = SignalsView(engine)
        self.indicators = IndicatorRegistry(engine.data, engine)
        self.params = dict(params)
        self._plots: dict[tuple[str, str | None], dict[str, Any]] = {}
        self._stats: dict[str, float] = {}
        self._logs: list[dict[str, Any]] = []

    @property
    def bar_index(self) -> int:
        return self._engine.current_bar

    @property
    def now_ns(self) -> int:
        return self._engine.event_ns

    def intelligence(self, symbol: str, *, as_of=None) -> list[dict]:
        """Read only versions observed at or before the current event. No live fallback."""
        from copy import deepcopy

        cutoff = self.now_ns // 1_000_000
        if as_of is not None:
            import pandas as pd
            moment = pd.Timestamp(as_of)
            if moment.tzinfo is None or moment.value > self.now_ns:
                raise ValueError("Expected a timezone-aware instant no later than this event")
            cutoff = moment.value // 1_000_000
        key = symbol.removeprefix("CN:")
        records = (self._engine.data.intelligence or {}).get(key, ())
        latest = {}
        for record in records:
            if record["availableAt"] > cutoff:
                break
            latest[record["kind"], record["key"]] = {
                **record["row"], "kind": record["kind"], "availableAt": record["availableAt"]}
        rows = deepcopy(list(latest.values()))
        if any(row["kind"] in ("news", "filings") and row.get("provider") for row in rows):
            from vocabulary.intel_cards import frozen_cards
            return frozen_cards(key, rows)
        return sorted(rows, key=lambda row: row["availableAt"], reverse=True)

    @property
    def open_time_ns(self) -> int:
        t = self._engine.current_bar
        return int(self._engine.data.open_times_ns[t]) if t >= 0 else 0

    @property
    def instruments(self) -> list[str]:
        data = self._engine.data
        if data.membership is None:
            return [spec.symbol for spec in data.specs]
        index = self._engine.visible_bar
        return [spec.symbol for i, spec in enumerate(data.specs) if index >= 0 and data.membership[index, i]]

    @property
    def max_position(self) -> float:
        return self._engine.config.max_position

    def spec(self, symbol: str | None = None):
        """Return the ``InstrumentSpec`` (``contract_multiplier``, ``min_qty``, ``qty_step``, ``price_tick``, ``currency``, ``market``)."""
        s = 0 if symbol is None else self._engine.data.symbol_to_idx[symbol]
        return self._engine.data.specs[s]

    def contract_multiplier(self, symbol: str | None = None) -> float:
        """Return contract multiplier (e.g. 0.01 BTC/contract on OKX swaps, 100 on CFD gold, 1.0 on stocks)."""
        return float(self.spec(symbol).contract_multiplier)

    def funding_rate(self, symbol: str | None = None) -> float | None:
        """Return the latest causal funding rate with ``time_ns <= now_ns``, or ``None`` if unavailable."""
        s = 0 if symbol is None else self._engine.data.symbol_to_idx[symbol]
        events = self._engine.data.funding_events[s]
        if not events:
            return None
        now = self._engine.event_ns
        lo, hi = 0, len(events)
        while lo < hi:
            mid = (lo + hi) // 2
            if events[mid].time_ns <= now:
                lo = mid + 1
            else:
                hi = mid
        if lo == 0:
            return None
        return float(events[lo - 1].rate)

    def indicator(self, name: str, symbol: str | None = None) -> float:
        """Read O(1) PIT-scaled value of declarative indicator ``name`` at current bar."""
        s = 0 if symbol is None else self._engine.data.symbol_to_idx[symbol]
        return self.indicators.value_at(name, self._engine.visible_bar, s)

    def indicator_row(self, name: str) -> np.ndarray:
        """Read PIT-scaled cross-sectional indicator row across all symbols at current bar."""
        row = self.indicators.row_at(name, self._engine.visible_bar)
        if self._engine.data.membership is not None and self._engine.visible_bar >= 0:
            row = row[self._engine.data.membership[self._engine.visible_bar]]
        return row

    def plot(
        self,
        name: str,
        value: float | None,
        *,
        pane: str = "price",
        style: str = "line",
        instrument: str | None = None,
    ) -> None:
        """Record a strategy series point bound to exact ``bar_open_time_ns`` (skipped in lightweight sweeps)."""
        if self._engine.config.lightweight or self._engine._warmup_mode:
            return
        t = self._engine.current_bar
        if t < 0:
            return
        val = None if value is None else (float(value) if math.isfinite(float(value)) else None)
        sym = instrument if instrument is not None else (
            self._engine.data.specs[0].symbol if self._engine.data.n_symbols == 1 else None
        )
        key = (name, sym)
        entry = self._plots.get(key)
        if entry is None:
            entry = {
                "name": name,
                "pane": pane if pane in ("price", "own") else "price",
                "style": style if style in ("line", "step") else "line",
                "instrument": sym,
                "bar_indices": [],
                "t": [],  # exact bar_open_time_ms for Chart alignment!
                "values": [],
            }
            self._plots[key] = entry
        entry["bar_indices"].append(t)
        entry["t"].append(int(self._engine.data.open_times_ns[t]) // 1_000_000)
        entry["values"].append(val)

    def stat(self, name: str, value: float | None) -> None:
        if self._engine._warmup_mode or value is None:
            return
        fv = float(value)
        if math.isfinite(fv):
            self._stats[str(name)] = fv

    def log(self, text: str, *, kind: str = "Info", instrument: str | None = None) -> None:
        if self._engine.config.lightweight or self._engine._warmup_mode:
            return
        t = self._engine.current_bar
        ts_ms = int(self._engine.data.close_times_ns[t]) // 1_000_000 if t >= 0 else 0
        self._logs.append({
            "t": ts_ms,
            "kind": str(kind),
            "instrument": instrument,
            "text": str(text),
        })
