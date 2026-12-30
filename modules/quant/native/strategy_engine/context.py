"""Native ``StrategyContext`` (``ctx.broker`` / ``ctx.portfolio`` / ``ctx.history`` / ``ctx.signals`` /
``ctx.indicators`` / ``ctx.plot`` / ``ctx.stat`` / ``ctx.log``) with ZERO module-level global state (E4).

Zero ``numpy`` / ``pandas`` / ``pyarrow`` imports at module import time so spawned low-memory
tick-sweep workers can reuse this single unified context while staying well under 100 MiB RSS.
"""
from __future__ import annotations

import math
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from .types import (
    InstrumentSpec,
    Order,
    OrderSide,
    OrderType,
    OrderView,
    Position,
    PositionSide,
    TimeInForce,
    TriggerBasis,
)

if TYPE_CHECKING:
    import numpy as np

    from ..fundamentals import FundamentalsView
    from .indicators import IndicatorRegistry
    from .runtime import ExecutionRuntime

_UNSET: Any = object()

_STREAM_INDICATOR_CLASSES: dict[str, str] = {
    "sma": "price",
    "ema": "price",
    "wma": "price",
    "atr": "price",
    "bb_mid": "price",
    "bb_upper": "price",
    "bb_lower": "price",
    "donchian_high": "price",
    "donchian_low": "price",
    "slope": "price",
    "macd": "price",
    "macd_signal": "price",
    "macd_hist": "price",
    "rsi": "none",
    "roc": "none",
    "momentum": "none",
    "adx": "none",
    "cci": "none",
    "zscore": "none",
    "volatility": "none",
    "turnover_sma": "none",
    "volume_sma": "volume",
    "obv": "volume",
    "log_price": "forbidden",
    "price_variance": "forbidden",
    "price_spread": "forbidden",
}


class StreamingIndicatorFacade:
    """Unified zero-numpy ``ctx.indicators`` facade for pure-tick / trade mode.

    Delegates directly to the Rust O(1) ``StreamingIndicatorEngine`` with 100% method/signature
    parity across all 23 built-in indicators in ``IndicatorRegistry`` (never imports ``numpy``
    unless ``row_at`` is explicitly called).
    """

    __slots__ = ("_engine", "_items", "_max_lookback")

    def __init__(self, engine: ExecutionRuntime) -> None:
        self._engine: ExecutionRuntime = engine
        self._items: dict[str, dict[str, Any]] = {}
        self._max_lookback: int = 0

    @property
    def max_lookback(self) -> int:
        return self._max_lookback

    def register(
        self,
        name: str,
        kind: str,
        window: int = 20,
        *,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        num_std: float = 2.0,
        field: str = "close",
    ) -> str:
        k = kind.strip().lower()
        if k not in _STREAM_INDICATOR_CLASSES:
            raise ValueError(f"Unknown declarative indicator kind: {kind!r}")
        scale_class = _STREAM_INDICATOR_CLASSES[k]
        if scale_class == "forbidden":
            raise ValueError(
                f"Indicator '{k}' is non-homogeneous and CANNOT use O(1) PIT scaling (E6 rule); "
                "compute it dynamically on a PIT window via ctx.history instead."
            )
        self._engine.register_stream_indicator(
            str(name),
            k,
            window=int(window),
            fast=int(fast),
            slow=int(slow),
            signal=int(signal),
            num_std=float(num_std),
            field=str(field),
        )
        if k in ("macd", "macd_signal", "macd_hist"):
            lookback = max(int(fast), int(slow)) + int(signal)
        elif k in ("rsi", "roc", "momentum", "volatility"):
            lookback = int(window) + 1
        elif k == "adx":
            lookback = 2 * int(window)
        elif k == "obv":
            lookback = 1
        else:
            lookback = int(window)
        self._items[str(name)] = {
            "name": str(name),
            "kind": k,
            "scaleClass": scale_class,
            "lookback": lookback,
        }
        if lookback > self._max_lookback:
            self._max_lookback = lookback
        return str(name)

    def sma(self, name: str, window: int, *, field: str = "close") -> str:
        return self.register(name, "sma", window, field=field)

    def ema(self, name: str, window: int, *, field: str = "close") -> str:
        return self.register(name, "ema", window, field=field)

    def wma(self, name: str, window: int, *, field: str = "close") -> str:
        return self.register(name, "wma", window, field=field)

    def atr(self, name: str, window: int = 14) -> str:
        return self.register(name, "atr", window)

    def bb_mid(self, name: str, window: int = 20) -> str:
        return self.register(name, "bb_mid", window)

    def bb_upper(self, name: str, window: int = 20, *, num_std: float = 2.0) -> str:
        return self.register(name, "bb_upper", window, num_std=num_std)

    def bb_lower(self, name: str, window: int = 20, *, num_std: float = 2.0) -> str:
        return self.register(name, "bb_lower", window, num_std=num_std)

    def slope(self, name: str, window: int = 20, *, field: str = "close") -> str:
        return self.register(name, "slope", window, field=field)

    def macd(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str:
        return self.register(name, "macd", fast=fast, slow=slow, signal=signal)

    def macd_signal(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str:
        return self.register(name, "macd_signal", fast=fast, slow=slow, signal=signal)

    def macd_hist(self, name: str, *, fast: int = 12, slow: int = 26, signal: int = 9) -> str:
        return self.register(name, "macd_hist", fast=fast, slow=slow, signal=signal)

    def rsi(self, name: str, window: int = 14) -> str:
        return self.register(name, "rsi", window)

    def roc(self, name: str, window: int = 20) -> str:
        return self.register(name, "roc", window)

    def momentum(self, name: str, window: int = 20) -> str:
        return self.register(name, "momentum", window)

    def adx(self, name: str, window: int = 14) -> str:
        return self.register(name, "adx", window)

    def cci(self, name: str, window: int = 20) -> str:
        return self.register(name, "cci", window)

    def zscore(self, name: str, window: int = 20) -> str:
        return self.register(name, "zscore", window)

    def volatility(self, name: str, window: int = 20) -> str:
        return self.register(name, "volatility", window)

    def donchian_high(self, name: str, window: int = 20) -> str:
        return self.register(name, "donchian_high", window)

    def donchian_low(self, name: str, window: int = 20) -> str:
        return self.register(name, "donchian_low", window)

    def volume_sma(self, name: str, window: int = 20) -> str:
        return self.register(name, "volume_sma", window)

    def turnover_sma(self, name: str, window: int = 20) -> str:
        return self.register(name, "turnover_sma", window)

    def obv(self, name: str) -> str:
        return self.register(name, "obv", 1)

    def value_at(self, name: str, _bar_idx: int, symbol_idx: int) -> float:
        return float(self._engine.stream_indicator_value(str(name), int(symbol_idx)))

    def _value_at_visible(self, name: str, _bar_idx: int, symbol_idx: int) -> float:
        return float(self._engine.stream_indicator_value(str(name), int(symbol_idx)))

    def row_at(self, name: str, _bar_idx: int = -1) -> np.ndarray:
        import numpy as np

        n_syms = len(self._engine.specs)
        return np.asarray(
            [float(self._engine.stream_indicator_value(str(name), s)) for s in range(n_syms)],
            dtype=np.float64,
        )

    def meta(self) -> list[dict[str, Any]]:
        return [dict(it) for it in self._items.values()]


class BrokerView:
    """Order submission, cancellation, and high-level portfolio rebalancing facade (``ctx.broker``)."""

    __slots__ = ("_engine",)

    def __init__(self, engine: ExecutionRuntime) -> None:
        self._engine: ExecutionRuntime = engine

    def _sym_idx(self, symbol: str | int) -> int:
        if isinstance(symbol, int):
            return symbol
        idx = self._engine.symbol_to_idx.get(symbol)
        if idx is None:
            raise KeyError(f"Unknown instrument symbol: {symbol!r}")
        return idx

    def _reject_rebalance_in_hedged_mode(self, method_name: str) -> None:
        mode = self._engine.config.execution_mode
        if mode.is_hedged:
            raise ValueError(
                f"ctx.broker.{method_name}() is only supported in position_mode='net'; "
                f"in position_mode={mode.position_mode!r} use explicit side / position_id orders instead."
            )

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

    def _resolve_is_full_close(
        self,
        sym_idx: int,
        side_int: int,
        qty: float,
        reduce_only: bool,
        position_side: int,
        position_id: int,
        is_full_close: bool | None,
    ) -> bool:
        if is_full_close is not None:
            return bool(is_full_close)
        if not reduce_only:
            return False
        eng = self._engine
        if position_id > 0:
            pos = eng.position_by_id(position_id)
            cur_qty = pos.qty if pos is not None else 0.0
        elif position_side == PositionSide.NET and not eng.config.execution_mode.is_hedged:
            cur_qty = eng.position_qty(sym_idx, PositionSide.NET)
        elif eng.config.execution_mode.position_mode == "ticket":
            opp_sign = 1.0 if side_int == OrderSide.SELL else -1.0
            opp_total = sum(
                abs(p.qty)
                for p in eng.list_active_positions(sym_idx)
                if p.qty * opp_sign > 0.0
                and (position_side == PositionSide.NET or p.position_side == position_side)
            )
            cur_qty = opp_total * opp_sign
        else:
            cur_qty = eng.get_position(sym_idx, position_side).qty
        if cur_qty == 0.0:
            return False
        closing_side = (cur_qty > 0.0 and side_int == OrderSide.SELL) or (
            cur_qty < 0.0 and side_int == OrderSide.BUY
        )
        if not closing_side:
            return False
        pos_abs = abs(cur_qty)
        tol = 1e-9 * max(pos_abs, 1e-15)
        return abs(float(qty)) >= pos_abs - tol

    def market(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        reduce_only: bool = False,
        tag: str = "",
        fill_on: str | None = None,
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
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
            position_side=PositionSide.parse(position_side),
            position_id=int(position_id),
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
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        post_only: bool = False,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_trigger_basis: str | int | None = None,
        is_full_close: bool | None = None,
    ) -> Order | None:
        sym_idx = self._sym_idx(symbol)
        side_int = self._parse_side(side)
        pside = PositionSide.parse(position_side)
        pid = int(position_id)
        full_close = self._resolve_is_full_close(
            sym_idx, side_int, float(qty), reduce_only, pside, pid, is_full_close
        )
        return self._engine.submit_order(
            symbol_idx=sym_idx,
            side=side_int,
            order_type=OrderType.LIMIT,
            qty=float(qty),
            limit_price=float(price),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=pside,
            position_id=pid,
            post_only=bool(post_only),
            stop_loss=float(stop_loss),
            take_profit=float(take_profit),
            stop_trigger_basis=self._resolve_trigger_basis(stop_trigger_basis),
            is_full_close=full_close,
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
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None:
        sym_idx = self._sym_idx(symbol)
        side_int = self._parse_side(side)
        pside = PositionSide.parse(position_side)
        pid = int(position_id)
        full_close = self._resolve_is_full_close(
            sym_idx, side_int, float(qty), reduce_only, pside, pid, is_full_close
        )
        return self._engine.submit_order(
            symbol_idx=sym_idx,
            side=side_int,
            order_type=OrderType.STOP_MARKET,
            qty=float(qty),
            trigger_price=float(trigger_price),
            trigger_basis=self._resolve_trigger_basis(trigger_basis),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=pside,
            position_id=pid,
            is_full_close=full_close,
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
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None:
        sym_idx = self._sym_idx(symbol)
        side_int = self._parse_side(side)
        pside = PositionSide.parse(position_side)
        pid = int(position_id)
        full_close = self._resolve_is_full_close(
            sym_idx, side_int, float(qty), reduce_only, pside, pid, is_full_close
        )
        return self._engine.submit_order(
            symbol_idx=sym_idx,
            side=side_int,
            order_type=OrderType.TAKE_PROFIT,
            qty=float(qty),
            trigger_price=float(trigger_price),
            trigger_basis=self._resolve_trigger_basis(trigger_basis),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=pside,
            position_id=pid,
            is_full_close=full_close,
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
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None:
        sym_idx = self._sym_idx(symbol)
        side_int = self._parse_side(side)
        pside = PositionSide.parse(position_side)
        pid = int(position_id)
        full_close = self._resolve_is_full_close(
            sym_idx, side_int, float(qty), reduce_only, pside, pid, is_full_close
        )
        return self._engine.submit_order(
            symbol_idx=sym_idx,
            side=side_int,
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
            position_side=pside,
            position_id=pid,
            is_full_close=full_close,
        )

    def trailing_stop(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        trail_offset: float = 0.0,
        trail_pct: float = 0.0,
        trigger_basis: str | int | None = None,
        tif: str | int = "GTC",
        reduce_only: bool = True,
        tag: str = "exit:trailing_stop",
        oco_group: int = 0,
        is_strategy_risk_order: bool = True,
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> Order | None:
        """Submit a trailing stop order (absolute ``trail_offset`` or fractional ``trail_pct``)."""
        if trail_offset <= 0.0 and trail_pct <= 0.0:
            raise ValueError("trailing_stop requires trail_offset > 0 or trail_pct > 0.")
        sym_idx = self._sym_idx(symbol)
        side_int = self._parse_side(side)
        pside = PositionSide.parse(position_side)
        pid = int(position_id)
        full_close = self._resolve_is_full_close(
            sym_idx, side_int, float(qty), reduce_only, pside, pid, is_full_close
        )
        return self._engine.submit_order(
            symbol_idx=sym_idx,
            side=side_int,
            order_type=OrderType.TRAILING_STOP,
            qty=float(qty),
            trail_offset=float(trail_offset),
            trail_pct=float(trail_pct),
            trigger_basis=self._resolve_trigger_basis(trigger_basis),
            tif=self._parse_tif(tif),
            reduce_only=reduce_only,
            tag=tag,
            oco_group=oco_group,
            is_strategy_risk_order=is_strategy_risk_order,
            position_side=pside,
            position_id=pid,
            is_full_close=full_close,
        )

    def modify(
        self,
        order_or_id: Order | int,
        *,
        qty: float | None = None,
        limit_price: float | None = None,
        trigger_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trail_offset: float | None = None,
        trail_pct: float | None = None,
    ) -> bool:
        """Modify an active or in-flight order (honors ``latency_ms`` when configured)."""
        oid = order_or_id.order_id if isinstance(order_or_id, Order) else int(order_or_id)
        return bool(
            self._engine.modify_order(
                oid,
                qty=qty,
                limit_price=limit_price,
                trigger_price=trigger_price,
                stop_loss=stop_loss,
                take_profit=take_profit,
                trail_offset=trail_offset,
                trail_pct=trail_pct,
            )
        )

    def modify_position(
        self,
        position_or_symbol: Position | str | int,
        *,
        stop_loss: float | None = _UNSET,
        take_profit: float | None = _UNSET,
        trigger_basis: str | int | None = None,
        position_side: str | int | None = None,
    ) -> bool:
        """Atomically attach, modify, or cancel SL / TP on an open position (MT5 ``PositionModify``).

        - Pass ``Position``, ``position_id`` (``int``), or ``symbol`` (``str``).
        - Omit ``stop_loss`` / ``take_profit`` to leave unchanged; pass ``None`` or ``0.0`` to cancel.
        """
        sym_idx: int | None = None
        pos_id: int | None = None
        eff_pside: int | None = None if position_side is None else PositionSide.parse(position_side)
        if isinstance(position_or_symbol, Position):
            sym_idx = position_or_symbol.symbol_idx
            pos_id = int(position_or_symbol.position_id)
            eff_pside = position_or_symbol.position_side
        elif isinstance(position_or_symbol, int):
            pos_id = int(position_or_symbol)
        else:
            sym_idx = self._sym_idx(position_or_symbol)

        sl_arg: float | None
        if stop_loss is _UNSET:
            sl_arg = None
        elif stop_loss is None:
            sl_arg = 0.0
        else:
            sl_arg = float(stop_loss)

        tp_arg: float | None
        if take_profit is _UNSET:
            tp_arg = None
        elif take_profit is None:
            tp_arg = 0.0
        else:
            tp_arg = float(take_profit)

        tb_arg = None if trigger_basis is None else TriggerBasis.parse(trigger_basis)
        return bool(
            self._engine.modify_position(
                symbol_idx=sym_idx,
                position_id=pos_id,
                position_side=eff_pside,
                stop_loss=sl_arg,
                take_profit=tp_arg,
                trigger_basis=tb_arg,
            )
        )

    def bracket(
        self,
        symbol: str,
        side: str | int,
        qty: float,
        *,
        stop_loss: float = 0.0,
        take_profit: float = 0.0,
        stop_limit_price: float = 0.0,
        trail_offset: float = 0.0,
        trail_pct: float = 0.0,
        limit_price: float = 0.0,
        trigger_basis: str | int | None = None,
        tag: str = "entry:bracket",
        fill_on: str | None = None,
        position_side: str | int = PositionSide.NET,
        post_only: bool = False,
    ) -> Order | None:
        """Submit an entry order with attached OCO stop-loss (fixed, stop-limit, or trailing) / take-profit children."""
        order_type = OrderType.LIMIT if limit_price > 0.0 else OrderType.MARKET
        return self._engine.submit_order(
            symbol_idx=self._sym_idx(symbol),
            side=self._parse_side(side),
            order_type=order_type,
            qty=float(qty),
            limit_price=float(limit_price),
            trail_offset=float(trail_offset),
            trail_pct=float(trail_pct),
            post_only=bool(post_only),
            tag=tag,
            fill_on=fill_on or self._engine.config.fill_mode,
            position_side=PositionSide.parse(position_side),
            stop_loss=float(stop_loss),
            take_profit=float(take_profit),
            stop_limit_price=float(stop_limit_price),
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
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
        is_full_close: bool | None = None,
    ) -> tuple[Order | None, Order | None]:
        """Submit a linked OCO Stop-Market + Take-Profit order pair."""
        pside = PositionSide.parse(position_side)
        group_id = self._engine.next_oco_group()
        sl = self.stop_market(
            symbol,
            side,
            qty,
            stop_price,
            trigger_basis=trigger_basis,
            reduce_only=reduce_only,
            oco_group=group_id,
            position_side=pside,
            position_id=int(position_id),
            is_full_close=is_full_close,
        )
        tp = self.take_profit(
            symbol,
            side,
            qty,
            take_profit_price,
            trigger_basis=trigger_basis,
            reduce_only=reduce_only,
            oco_group=group_id,
            position_side=pside,
            position_id=int(position_id),
            is_full_close=is_full_close,
        )
        return sl, tp

    def cancel(self, order_or_id: Order | int, *, reason: str = "cancelled_by_strategy") -> bool:
        return self._engine.cancel_order(order_or_id, reason=reason)

    def cancel_all(self, symbol: str | None = None, *, reason: str = "cancelled_by_strategy") -> int:
        sym_idx = self._sym_idx(symbol) if symbol is not None else None
        return self._engine.cancel_all_orders(sym_idx, reason=reason)

    def close_position(
        self,
        position_id: int,
        *,
        qty: float | None = None,
        reason: str = "signal",
        fill_on: str | None = None,
    ) -> Order | None:
        """Close a specific position by ``position_id`` (NET / DUAL_SIDE / TICKET)."""
        pos = self._engine.position_by_id(int(position_id))
        if pos is None or pos.qty == 0.0:
            return None
        side = OrderSide.SELL if pos.qty > 0.0 else OrderSide.BUY
        close_qty = abs(pos.qty) if qty is None else min(abs(pos.qty), abs(float(qty)))
        if close_qty <= 0.0:
            return None
        is_full = qty is None or close_qty >= abs(pos.qty) - 1e-9 * max(abs(pos.qty), 1e-15)
        return self._engine.submit_order(
            symbol_idx=pos.symbol_idx,
            side=side,
            order_type=OrderType.MARKET,
            qty=close_qty,
            reduce_only=True,
            tag=f"exit:{reason}",
            fill_on=fill_on or self._engine.config.fill_mode,
            position_side=pos.position_side,
            position_id=pos.position_id,
            is_full_close=is_full,
        )

    def close(
        self,
        symbol: str,
        *,
        reason: str = "signal",
        fill_on: str | None = None,
        position_side: str | int = PositionSide.NET,
        position_id: int = 0,
    ) -> Order | None:
        if position_id:
            return self.close_position(position_id, reason=reason, fill_on=fill_on)
        s = self._sym_idx(symbol)
        pside = PositionSide.parse(position_side)
        eng = self._engine
        if pside == PositionSide.NET and not eng.config.execution_mode.is_hedged:
            qty = eng.position_qty(s, PositionSide.NET)
            if qty == 0.0:
                return None
            side = OrderSide.SELL if qty > 0.0 else OrderSide.BUY
            return eng.submit_order(
                symbol_idx=s,
                side=side,
                order_type=OrderType.MARKET,
                qty=abs(qty),
                reduce_only=True,
                tag=f"exit:{reason}",
                fill_on=fill_on or eng.config.fill_mode,
                position_side=PositionSide.NET,
                position_id=0,
                is_full_close=True,
            )
        pos = eng.get_position(s, pside)
        if pos.qty == 0.0:
            return None
        side = OrderSide.SELL if pos.qty > 0.0 else OrderSide.BUY
        return eng.submit_order(
            symbol_idx=s,
            side=side,
            order_type=OrderType.MARKET,
            qty=abs(pos.qty),
            reduce_only=True,
            tag=f"exit:{reason}",
            fill_on=fill_on or eng.config.fill_mode,
            position_side=pos.position_side,
            position_id=pos.position_id,
            is_full_close=True,
        )

    def close_all(
        self,
        symbol: str | None = None,
        *,
        reason: str = "signal",
        fill_on: str | None = None,
    ) -> list[Order]:
        sym_idx = self._sym_idx(symbol) if symbol is not None else None
        out: list[Order] = []
        for pos in self._engine.list_active_positions(sym_idx):
            if pos.qty != 0.0:
                o = self.close_position(pos.position_id, reason=reason, fill_on=fill_on)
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
        self._reject_rebalance_in_hedged_mode("target_value")
        s = self._sym_idx(symbol)
        eng = self._engine
        cur_qty = eng.position_qty(s, PositionSide.NET)
        spec = eng.specs[s]
        px = eng.event_price(s)
        if px <= 0.0 or not math.isfinite(px):
            return None
        if abs(value) <= 1e-12:
            return self.close(symbol, reason=tag, fill_on=fill_on)
        fx = eng.fx_rate_at(eng.current_bar, s)
        target_qty = value / (px * spec.contract_multiplier * fx)
        if target_qty < 0.0 and eng.config.shorting == "off":
            target_qty = 0.0
        delta = target_qty - cur_qty
        if abs(delta) <= 1e-12:
            return None
        side = OrderSide.BUY if delta > 0.0 else OrderSide.SELL
        is_full_close = (target_qty == 0.0) and (cur_qty != 0.0)
        reduce_only = (cur_qty > 0.0 and delta < 0.0 and target_qty >= 0.0) or (
            cur_qty < 0.0 and delta > 0.0 and target_qty <= 0.0
        )
        return eng.submit_order(
            symbol_idx=s,
            side=side,
            order_type=OrderType.MARKET,
            qty=abs(delta),
            reduce_only=reduce_only,
            tag=tag,
            fill_on=fill_on or eng.config.fill_mode,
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
        self._reject_rebalance_in_hedged_mode("target_weight")
        eq = self._engine.current_equity()
        if eq <= 0.0:
            return None
        return self.target_value(symbol, eq * float(weight), tag=tag, fill_on=fill_on)

    def _symbol_position_value(self, sym_idx: int, specs: list[InstrumentSpec], bar_idx: int) -> float:
        eng = self._engine
        px = eng.event_price(sym_idx)
        if px <= 0.0:
            return 0.0
        fx = eng.fx_rate_at(bar_idx, sym_idx)
        return eng.position_qty(sym_idx, PositionSide.NET) * specs[sym_idx].contract_multiplier * px * fx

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
        self._reject_rebalance_in_hedged_mode("rebalance_weights")
        eng = self._engine
        eq = eng.current_equity()
        if eq <= 0.0:
            return []
        t = eng.current_bar
        specs = eng.specs
        effective_targets: dict[str, float] = {str(sym): float(w) for sym, w in weights.items()}
        if close_missing:
            target_idxs = {self._sym_idx(sym) for sym in effective_targets}
            for s in eng.active_symbol_indices():
                if s not in target_idxs:
                    effective_targets[specs[s].symbol] = 0.0

        pre_weights: dict[str, float] = {}
        reduces: list[tuple[str, float]] = []
        increases: list[tuple[str, float]] = []
        for sym, w in effective_targets.items():
            cur_val = self._symbol_position_value(self._sym_idx(sym), specs, t)
            pre_weights[sym] = cur_val / eq
            tgt_val = eq * float(w)
            bucket = reduces if (abs(tgt_val) < abs(cur_val) or (cur_val * tgt_val < 0.0)) else increases
            bucket.append((sym, tgt_val))

        submitted: list[Order] = []
        order_ids_by_sym: dict[str, int] = {}
        unfilled_init: list[dict[str, Any]] = []
        need_rebal_log = not eng.config.lightweight and not eng.is_warmup and t >= 0
        for sym, val in (*reduces, *increases):
            o = self.target_value(sym, val, tag=tag, fill_on=fill_on)
            if o is not None:
                submitted.append(o)
                if need_rebal_log:
                    order_ids_by_sym[sym] = o.order_id
            elif need_rebal_log:
                cur_val = self._symbol_position_value(self._sym_idx(sym), specs, t)
                if abs(val - cur_val) > 1e-6:
                    reason = "shorting_disabled" if (val < 0.0 and eng.config.shorting == "off") else "below_min_lot"
                    unfilled_init.append({"name": sym, "reason": reason})

        if need_rebal_log:
            eng.record_rebalance({
                "bar_idx": t,
                "time_ns": eng.event_ns,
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

    def order(self, order_or_id: Order | int) -> OrderView | None:
        """Look up any active OR terminal (filled/cancelled/rejected/expired) order by id."""
        oid = order_or_id.order_id if isinstance(order_or_id, Order) else int(order_or_id)
        return self._engine.get_order(oid)

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        sym_idx = self._sym_idx(symbol) if symbol is not None else None
        return list(self._engine.visible_open_orders(sym_idx))


class PortfolioView:
    """Read-only portfolio & cash ledger snapshot (``ctx.portfolio``)."""

    __slots__ = ("_engine",)

    def __init__(self, engine: ExecutionRuntime) -> None:
        self._engine: ExecutionRuntime = engine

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

    def _sym_idx(self, symbol: str) -> int:
        return self._engine.symbol_to_idx[symbol]

    def position(
        self,
        symbol: str,
        position_side: str | int = PositionSide.NET,
        *,
        position_id: int = 0,
    ) -> Position:
        if position_id:
            found = self.position_by_id(position_id)
            if found is not None:
                return found
            raise KeyError(f"Unknown position_id: {position_id!r}")
        return self._engine.get_position(self._sym_idx(symbol), PositionSide.parse(position_side))

    def position_by_id(self, position_id: int) -> Position | None:
        return self._engine.position_by_id(int(position_id))

    def positions_list(self, symbol: str | None = None) -> list[Position]:
        """Return all open positions (alias of ``positions(symbol)``)."""
        return self.positions(symbol)

    def position_qty(self, symbol: str, position_side: str | int = PositionSide.NET) -> float:
        return self._engine.position_qty(self._sym_idx(symbol), PositionSide.parse(position_side))

    def sellable_qty(self, symbol: str) -> float:
        return self._engine.sellable_qty(self._sym_idx(symbol))

    def positions(self, symbol: str | None = None) -> list[Position]:
        """Return all open positions (mode-invariant ``list[Position]`` across net / dual_side / ticket)."""
        sym_idx = self._sym_idx(symbol) if symbol is not None else None
        return list(self._engine.list_active_positions(sym_idx))


class HistoryView:
    """PIT dynamic forward-adjusted history window accessor (``ctx.history``, E6).

    Every price window is computed strictly as ``P_pit(s | t) = P_bwd(s) / M_P(t)`` for
    ``s <= t``, guaranteeing ZERO future leakage and ``window[-1] == raw_close[t]``.
    Volume windows scale strictly by pure-split ``M_V(t)`` (``V_pit(s | t) = V_bwd(s) * M_V(t)``).
    Imports ``numpy`` lazily only when a history window is actually requested.
    """

    __slots__ = ("_engine",)

    def __init__(self, engine: ExecutionRuntime) -> None:
        self._engine: ExecutionRuntime = engine

    def _sym_idx(self, symbol: str) -> int:
        return self._engine.symbol_to_idx[symbol]

    def _window(self, arr_bwd: Any, symbol: str, n: int, *, scale_mode: str) -> np.ndarray:
        import numpy as np

        t = self._engine.visible_bar
        if t < 0 or n <= 0:
            return np.empty(0, dtype=np.float64)
        data = self._engine.data
        assert data is not None
        s = self._sym_idx(symbol)
        lo = max(0, t - n + 1)
        seg = arr_bwd[lo : t + 1, s]
        if scale_mode == "price":
            mp_t = float(data.mp[t, s])
            return seg / mp_t if mp_t > 0.0 else seg.copy()
        if scale_mode == "volume":
            mv_t = float(data.mv[t, s])
            return seg * mv_t
        return seg.copy()

    def _stream_or_bar(self, kind: str, attr_name: str, symbol: str, n: int, scale_mode: str) -> np.ndarray:
        import numpy as np

        data = self._engine.data
        if data is None or self._engine.visible_bar < 0:
            return np.asarray(self._engine.stream_history(kind, self._sym_idx(symbol), n), dtype=np.float64)
        return self._window(getattr(data, attr_name), symbol, n, scale_mode=scale_mode)

    def closes(self, symbol: str, n: int) -> np.ndarray:
        return self._stream_or_bar("closes", "bwd_close", symbol, n, "price")

    def pit_close_window(self, symbol: str, n: int) -> np.ndarray:
        """Alias for ``closes(symbol, n)`` returning exact float64 PIT forward-adjusted closes."""
        return self.closes(symbol, n)

    def opens(self, symbol: str, n: int) -> np.ndarray:
        return self._stream_or_bar("opens", "bwd_open", symbol, n, "price")

    def highs(self, symbol: str, n: int) -> np.ndarray:
        return self._stream_or_bar("highs", "bwd_high", symbol, n, "price")

    def lows(self, symbol: str, n: int) -> np.ndarray:
        return self._stream_or_bar("lows", "bwd_low", symbol, n, "price")

    def volumes(self, symbol: str, n: int) -> np.ndarray:
        return self._stream_or_bar("volumes", "bwd_volume", symbol, n, "volume")

    def turnovers(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        data = self._engine.data
        if data is None:
            return np.empty(0, dtype=np.float64)
        return self._window(data.raw_turnover, symbol, n, scale_mode="none")

    def buy_volumes(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        data = self._engine.data
        if data is None or data.buy_volume is None:
            return np.empty(0, dtype=np.float64)
        return self._window(data.buy_volume, symbol, n, scale_mode="none")

    def sell_volumes(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        data = self._engine.data
        if data is None or data.sell_volume is None:
            return np.empty(0, dtype=np.float64)
        return self._window(data.sell_volume, symbol, n, scale_mode="none")

    def deltas(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        data = self._engine.data
        if data is None or data.delta is None:
            return np.empty(0, dtype=np.float64)
        return self._window(data.delta, symbol, n, scale_mode="none")

    def spreads(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        data = self._engine.data
        if data is None or data.spread is None:
            return np.empty(0, dtype=np.float64)
        return self._window(data.spread, symbol, n, scale_mode="none")

    def bids(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        return np.asarray(self._engine.stream_history("bids", self._sym_idx(symbol), n), dtype=np.float64)

    def asks(self, symbol: str, n: int) -> np.ndarray:
        import numpy as np

        return np.asarray(self._engine.stream_history("asks", self._sym_idx(symbol), n), dtype=np.float64)


class SignalsView:
    """Point-in-time snapshot signal accessor enforcing ``availableAt <= T_event`` (A1 / E4, Bar & Tick modes)."""

    __slots__ = ("_engine", "_cursors", "_last_advance_ns")

    def __init__(self, engine: ExecutionRuntime) -> None:
        self._engine: ExecutionRuntime = engine
        signals = engine.signals_tables
        self._cursors: dict[str, int] = {name: -1 for name in signals}
        self._last_advance_ns: int = -1

    def advance_to(self, close_time_ns: int) -> None:
        """Advance signal cursors strictly up to ``availableAt <= close_time_ns``."""
        tables = self._engine.signals_tables
        if not tables:
            self._last_advance_ns = int(close_time_ns)
            return
        target_ns = int(close_time_ns)
        rewound = target_ns < self._last_advance_ns
        for name, table in tables.items():
            times = table["times_ns"]
            n_t = len(times)
            cur = -1 if rewound else self._cursors.get(name, -1)
            while cur + 1 < n_t and int(times[cur + 1]) <= target_ns:
                cur += 1
            self._cursors[name] = cur
        self._last_advance_ns = target_ns

    def _ensure_current(self) -> None:
        if self._engine.data is None:
            ev_ns = int(self._engine.event_ns)
            if ev_ns != self._last_advance_ns:
                self.advance_to(ev_ns)

    def latest_timestamp(self, name: str) -> int | None:
        self._ensure_current()
        tables = self._engine.signals_tables
        cur = self._cursors.get(name, -1)
        if name not in tables or cur < 0:
            return None
        table = tables[name]
        n_syms = len(self._engine.specs)
        avail_dict = table.get("available") or {}
        if avail_dict:
            latest = max(
                (
                    int(times[cur][s])
                    for times in avail_dict.values()
                    for s in range(n_syms)
                    if self._member(s)
                ),
                default=0,
            )
            return latest or None
        return int(table["times_ns"][cur])

    def cross_section(self, name: str, field: str | None = None) -> dict[str, float]:
        """Return ``{symbol: value}`` of the latest signal cross-section with ``availableAt <= T_event``."""
        self._ensure_current()
        tables = self._engine.signals_tables
        cur = self._cursors.get(name, -1)
        if name not in tables or cur < 0:
            return {}
        table = tables[name]
        fields = table["values"]
        fname = field if field is not None else next(iter(fields))
        row = fields[fname][cur]
        out: dict[str, float] = {}
        for s, spec in enumerate(self._engine.specs):
            if not self._member(s):
                continue
            v = float(row[s])
            if math.isfinite(v):
                out[spec.symbol] = v
        return out

    def _member(self, s: int) -> bool:
        data = self._engine.data
        if data is None:
            return 0 <= s < len(self._engine.specs)
        members = data.membership
        return members is None or (self._engine.visible_bar >= 0 and bool(members[self._engine.visible_bar, s]))

    def get(self, name: str, symbol: str, field: str | None = None) -> float | None:
        self._ensure_current()
        tables = self._engine.signals_tables
        cur = self._cursors.get(name, -1)
        if name not in tables or cur < 0:
            return None
        table = tables[name]
        fields = table["values"]
        fname = field if field is not None else next(iter(fields))
        s = self._engine.symbol_to_idx[symbol]
        if not self._member(s):
            return None
        v = float(fields[fname][cur][s])
        return v if math.isfinite(v) else None

    def names(self) -> list[str]:
        return list(self._engine.signals_tables.keys())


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
        "_fundamentals",
        "fundamentals",
        "_plots",
        "_stats",
        "_logs",
    )
    if TYPE_CHECKING:
        fundamentals: FundamentalsView

    _active = ContextVar("talyx_strategy_context", default=None)

    def __init__(self, engine: ExecutionRuntime, params: dict[str, Any]) -> None:
        self._engine: ExecutionRuntime = engine
        self.broker = BrokerView(engine)
        self.portfolio = PortfolioView(engine)
        self.history = HistoryView(engine)
        self.signals = SignalsView(engine)
        self.indicators: IndicatorRegistry | StreamingIndicatorFacade
        if engine.data is not None:
            # Lazy import keeps pure-tick spawned workers free of numpy.
            from .indicators import IndicatorRegistry

            self.indicators = IndicatorRegistry(engine.data, engine)
        else:
            self.indicators = StreamingIndicatorFacade(engine)
        self.params = dict(params)
        self._fundamentals: FundamentalsView | None = None
        self._plots: dict[tuple[str, str | None], dict[str, Any]] = {}
        self._stats: dict[str, float] = {}
        self._logs: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        if name == "fundamentals":
            from ..fundamentals import FundamentalsCursor, FundamentalsView

            engine = self._engine
            ds = getattr(engine, "fundamentals_dataset", None)
            view = FundamentalsView(FundamentalsCursor(ds), engine=engine)
            self._fundamentals = view
            self.fundamentals = view
            return view
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def bar_index(self) -> int:
        return self._engine.current_bar

    @property
    def is_warmup(self) -> bool:
        return bool(self._engine.is_warmup)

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
        records = (getattr(self._engine.data, "intelligence", None) or {}).get(key, ())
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
        data = self._engine.data
        if t >= 0 and data is not None:
            return int(data.open_times_ns[t])
        return self._engine.event_ns

    @property
    def instruments(self) -> list[str]:
        data = self._engine.data
        if data is None:
            return [spec.symbol for spec in self._engine.specs]
        if data.membership is None:
            return [spec.symbol for spec in data.specs]
        index = self._engine.visible_bar
        return [spec.symbol for i, spec in enumerate(data.specs) if index >= 0 and data.membership[index, i]]

    @property
    def max_position(self) -> float:
        return self._engine.config.max_position

    def spec(self, symbol: str | None = None) -> InstrumentSpec:
        """Return the ``InstrumentSpec`` (``contract_multiplier``, ``min_qty``, ``qty_step``, ``price_tick``, ``currency``, ``market``)."""
        s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
        return self._engine.specs[s]

    def schedule_timer(self, timer_id: int, interval_ns: int, first_fire_ns: int | None = None) -> None:
        """Schedule a periodic timer callback ``on_timer(ctx, timer_id, fire_ns)``."""
        self._engine.schedule_timer(int(timer_id), int(interval_ns), first_fire_ns)

    def subscribe_bars(self, timeframe_rank: int, interval_ns: int, *, price_basis: str = "mid") -> None:
        """Subscribe to strictly post-close aggregated bars in tick/trade mode."""
        self._engine.add_bar_aggregator(int(timeframe_rank), int(interval_ns), price_basis=price_basis)

    def register_stream_indicator(
        self,
        name: str,
        kind: str,
        *,
        window: int = 20,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        num_std: float = 2.0,
        field: str = "close",
    ) -> None:
        """Register an O(1) Rust streaming indicator (tick/trade/live mode)."""
        self._engine.register_stream_indicator(
            str(name),
            str(kind),
            window=window,
            fast=fast,
            slow=slow,
            signal=signal,
            num_std=num_std,
            field=field,
        )

    def stream_indicator(self, name: str, symbol: str | None = None) -> float:
        """Read current value of an O(1) Rust streaming indicator."""
        s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
        return float(self._engine.stream_indicator_value(str(name), s))

    def contract_multiplier(self, symbol: str | None = None) -> float:
        """Return contract multiplier (e.g. 0.01 BTC/contract on OKX swaps, 100 on CFD gold, 1.0 on stocks)."""
        return float(self.spec(symbol).contract_multiplier)

    def funding_rate(self, symbol: str | None = None) -> float | None:
        """Return the latest causal funding rate with ``time_ns <= now_ns``, or ``None`` if unavailable."""
        s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
        events = self._engine.funding_events_for(s)
        if not events:
            return None
        now = self._engine.event_ns
        lo, hi = 0, len(events)
        while lo < hi:
            mid = (lo + hi) // 2
            ev = events[mid]
            if isinstance(ev, dict):
                ev_t = ev.get("time_ns")
                if ev_t is None:
                    ev_t = ev.get("ts_ns")
                if ev_t is None:
                    ev_t = ev.get("timeNs", 0)
                t_ns = int(ev_t)
            else:
                t_ns = int(ev.time_ns)
            if t_ns <= now:
                lo = mid + 1
            else:
                hi = mid
        if lo == 0:
            return None
        hit = events[lo - 1]
        return float(hit["rate"]) if isinstance(hit, dict) else float(hit.rate)

    def _latest_extra_row(self, series_name: str, symbol: str | None = None) -> dict[str, Any] | None:
        extras = self._engine.extra_series
        if not extras:
            return None
        bucket = extras.get(series_name)
        if not bucket:
            return None
        rows = None
        if symbol is None:
            if "__global__" in bucket:
                rows = bucket["__global__"]
            elif self._engine.specs:
                spec0 = self._engine.specs[0]
                rows = bucket.get(spec0.instrument_id) or bucket.get(spec0.symbol)
        else:
            spec = self.spec(symbol)
            rows = bucket.get(spec.instrument_id) or bucket.get(spec.symbol) or bucket.get("__global__")
        if not rows:
            return None
        now = int(self._engine.event_ns)
        lo, hi = 0, len(rows)
        while lo < hi:
            mid = (lo + hi) // 2
            known_ns = int(rows[mid].get("known_ns") or rows[mid].get("time_ns") or 0)
            if known_ns <= now:
                lo = mid + 1
            else:
                hi = mid
        return rows[lo - 1] if lo > 0 else None

    def open_interest(self, symbol: str | None = None) -> float | None:
        """Return latest causal open interest value (knownAt <= now_ns), or None if unavailable."""
        row = self._latest_extra_row("open_interest", symbol)
        if row is None:
            return None
        for key in ("openInterest", "open_interest", "value", "sumOpenInterest", "oi"):
            if key in row and row[key] is not None:
                val = float(row[key])
                if math.isfinite(val):
                    return val
        return None

    def open_interest_value(self, symbol: str | None = None) -> float | None:
        """Return latest causal open interest USD notional (``valueQuote``, knownAt <= now_ns), or None."""
        row = self._latest_extra_row("open_interest", symbol)
        if row is None:
            return None
        for key in ("valueQuote", "open_interest_value", "openInterestValue", "sumOpenInterestValue"):
            if key in row and row[key] is not None:
                val = float(row[key])
                if math.isfinite(val):
                    return val
        return None

    def _reference_close(self, attr: str, extra_name: str, symbol: str | None = None) -> float | None:
        data = self._engine.data
        vis = self._engine.visible_bar
        if data is not None and vis >= 0:
            arr = getattr(data, attr, None)
            if arr is not None:
                s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
                val = float(arr[vis, s])
                return val if math.isfinite(val) else None
        row = self._latest_extra_row(extra_name, symbol)
        if row is not None and row.get("close") is not None:
            val = float(row["close"])
            return val if math.isfinite(val) else None
        return None

    def mark_price(self, symbol: str | None = None) -> float | None:
        """Return latest causal mark close price for ``symbol``, or None if unavailable."""
        return self._reference_close("mark_close", "mark", symbol)

    def index_price(self, symbol: str | None = None) -> float | None:
        """Return latest causal index close price for ``symbol``, or None if unavailable."""
        return self._reference_close("index_close", "index", symbol)

    def premium(self, symbol: str | None = None) -> float | None:
        """Return latest causal perpetual premium close ratio ``(mark - index) / index``, or None."""
        return self._reference_close("premium_close", "premium", symbol)

    def long_short_ratio(
        self,
        symbol: str | None = None,
        *,
        kind: str = "long_short_account_ratio",
    ) -> dict[str, float] | None:
        """Return latest causal long/short ratio observation (account, top-trader account, or top-trader position)."""
        from .. import capabilities as CAP

        row = self._latest_extra_row(kind, symbol)
        if row is None:
            return None
        out = {
            k: float(v)
            for k, v in row.items()
            if k not in ("time_ns", "known_ns") and not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
        }
        CAP.populate_ratio_shares(kind, out)
        return out or None

    def long_short_account_ratio(self, symbol: str | None = None) -> dict[str, float] | None:
        """Return latest causal global long/short account ratio observation (``ratio``, ``longAccount``, ``shortAccount``)."""
        return self.long_short_ratio(symbol, kind="long_short_account_ratio")

    def taker_volume(self, symbol: str | None = None) -> dict[str, float] | None:
        """Return latest causal taker buy/sell volume ratio observation (``ratio``)."""
        row = self._latest_extra_row("taker_volume", symbol)
        if row is None:
            return None
        out = {
            k: float(v)
            for k, v in row.items()
            if k not in ("time_ns", "known_ns") and isinstance(v, (int, float)) and math.isfinite(float(v))
        }
        return out or None

    def liquidations(self, symbol: str | None = None, window: int = 1) -> dict[str, float | int] | None:
        """Return causal bar-aligned liquidation flow summary over the last ``window`` symbol-valid bars.

        Returns ``{long_usd, short_usd, total_usd, net_usd, count, covered_bars, window_bars}``,
        or ``None`` if ``liquidations`` extra was not loaded or no bar is visible yet.
        Strict ``window > 1`` rule: walks backward from ``visible_bar`` collecting the last ``window``
        rows where ``symbol`` has a finite OHLC bar (skipping non-trading rows from other calendars in
        multi-calendar universes); if fewer than ``window`` valid bars exist or any of those ``window``
        bars is uncovered (``NaN``), totals return ``math.nan`` and ``covered_bars < window_bars``
        (never silently sums a partial window). For ``window == 1``, returns ``NaN`` with
        ``covered_bars == 0`` if ``symbol`` has no bar on the current row.
        """
        w = int(window)
        if w < 1:
            raise ValueError(f"window must be >= 1, got {window!r}")
        data = self._engine.data
        vis = self._engine.visible_bar
        if data is None or vis < 0 or data.liq_long is None or data.liq_short is None:
            return None
        s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
        raw_close = data.raw_close
        liq_long_arr = data.liq_long
        liq_short_arr = data.liq_short
        liq_count_arr = data.liq_count
        if w == 1:
            indices = [vis] if math.isfinite(float(raw_close[vis, s])) else []
        else:
            indices = []
            for k in range(vis, -1, -1):
                if math.isfinite(float(raw_close[k, s])):
                    indices.append(k)
                    if len(indices) == w:
                        break
        covered_bars = 0
        count_covered = 0
        sum_long = 0.0
        sum_short = 0.0
        sum_count = 0.0
        for k in indices:
            lv = float(liq_long_arr[k, s])
            sv = float(liq_short_arr[k, s])
            if math.isfinite(lv) and math.isfinite(sv):
                covered_bars += 1
                sum_long += lv
                sum_short += sv
            if liq_count_arr is not None:
                cv = float(liq_count_arr[k, s])
                if math.isfinite(cv):
                    count_covered += 1
                    sum_count += cv
        if covered_bars == w:
            long_usd = sum_long
            short_usd = sum_short
            total_usd = sum_long + sum_short
            net_usd = sum_short - sum_long
        else:
            long_usd = math.nan
            short_usd = math.nan
            total_usd = math.nan
            net_usd = math.nan
        count_val = sum_count if count_covered == w else math.nan
        return {
            "long_usd": long_usd,
            "short_usd": short_usd,
            "total_usd": total_usd,
            "net_usd": net_usd,
            "count": count_val,
            "covered_bars": covered_bars,
            "window_bars": w,
        }

    def liq_long(self, symbol: str | None = None, window: int = 1) -> float:
        """Return causal long liquidation USD over the last ``window`` bars (``NaN`` if uncovered or partial)."""
        res = self.liquidations(symbol, window=window)
        return math.nan if res is None else float(res["long_usd"])

    def liq_short(self, symbol: str | None = None, window: int = 1) -> float:
        """Return causal short liquidation USD over the last ``window`` bars (``NaN`` if uncovered or partial)."""
        res = self.liquidations(symbol, window=window)
        return math.nan if res is None else float(res["short_usd"])

    def derived(self, provider: str, key: str, symbol: str | None = None) -> float | None:
        """Return latest causal Market derived_value observation for ``(provider, key)``."""
        row = self._latest_extra_row(f"derived:{provider}.{key}", symbol)
        if row is None or "value" not in row:
            return None
        return float(row["value"])

    def set_reference_prices(
        self,
        symbol: str | None = None,
        *,
        mark: float | None = None,
        index: float | None = None,
    ) -> None:
        """Feed latest closed-bar mark/index reference prices (for CRYPTO_PERP Tick stop triggers)."""
        s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
        self._engine.set_reference_prices(s, mark=mark, index=index)

    def indicator(self, name: str, symbol: str | None = None) -> float:
        """Read O(1) PIT-scaled value of declarative indicator ``name`` at current bar (or streaming indicator in tick mode)."""
        if self._engine.data is None or self.indicators is None:
            return self.stream_indicator(name, symbol)
        s = 0 if symbol is None else self._engine.symbol_to_idx[symbol]
        return self.indicators._value_at_visible(name, self._engine.visible_bar, s)

    def indicator_row(self, name: str) -> np.ndarray:
        """Read PIT-scaled cross-sectional indicator row across all symbols (bar & pure-tick modes)."""
        if self.indicators is None:
            import numpy as np

            return np.asarray(
                [self._engine.stream_indicator_value(str(name), s) for s in range(len(self._engine.specs))],
                dtype=np.float64,
            )
        data = self._engine.data
        if data is None:
            return self.indicators.row_at(str(name), -1)
        row = self.indicators.row_at(name, self._engine.visible_bar)
        if data.membership is not None and self._engine.visible_bar >= 0:
            row = row[data.membership[self._engine.visible_bar]]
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
        """Record a strategy series point bound to exact ``bar_open_time_ns`` (or event timestamp in tick mode)."""
        if self._engine.config.lightweight or self._engine.is_warmup:
            return
        data = self._engine.data
        t = self._engine.current_bar
        if data is not None and t < 0:
            return
        val = None if value is None else (float(value) if math.isfinite(float(value)) else None)
        specs = self._engine.specs
        sym = instrument if instrument is not None else (specs[0].symbol if len(specs) == 1 else None)
        key = (name, sym)
        entry = self._plots.get(key)
        if entry is None:
            entry = {
                "name": name,
                "pane": pane if pane in ("price", "own") else "price",
                "style": style if style in ("line", "step") else "line",
                "instrument": sym,
                "bar_indices": [],
                "t": [],  # exact bar_open_time_ms (or tick event_ms) for Chart alignment
                "values": [],
            }
            self._plots[key] = entry
        ts_ms = (
            int(data.open_times_ns[t]) // 1_000_000
            if (data is not None and t >= 0)
            else int(self._engine.event_ns) // 1_000_000
        )
        entry["bar_indices"].append(t)
        entry["t"].append(ts_ms)
        entry["values"].append(val)

    def stat(self, name: str, value: float | None) -> None:
        if self._engine.is_warmup or value is None:
            return
        fv = float(value)
        if math.isfinite(fv):
            self._stats[str(name)] = fv

    def log(self, text: str, *, kind: str = "Info", instrument: str | None = None) -> None:
        if self._engine.config.lightweight or self._engine.is_warmup:
            return
        data = self._engine.data
        t = self._engine.current_bar
        if data is not None and t >= 0:
            ts_ms = int(data.close_times_ns[t]) // 1_000_000
        else:
            ts_ms = int(self._engine.event_ns) // 1_000_000
        self._logs.append({
            "t": ts_ms,
            "kind": str(kind),
            "instrument": instrument,
            "text": str(text),
        })
