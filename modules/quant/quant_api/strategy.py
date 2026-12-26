"""Native Strategy protocol and stateless strategy helpers for ``talyx_quant`` (E4, v0.4.0).

Zero module-level mutable state.
Strategies implement the duck-typed ``Strategy`` protocol (or inherit ``Strategy``):
  - ``on_start(ctx)``
  - ``on_bars(ctx, bars)`` and/or ``on_bar(ctx, bar)``
  - ``on_tick(ctx, tick)`` / ``on_trade(ctx, trade)`` / ``on_timer(ctx, timer_id, fire_ns)``
  - ``on_aggregated_bar(ctx, timeframe_rank, bar)``
  - ``on_fill(ctx, fill)``
  - ``on_order_accepted(ctx, order)`` / ``on_order_modified(ctx, order)`` / ``on_order_cancelled(ctx, order)``
  - ``on_order_status(ctx, order)`` / ``on_order_rejected(ctx, order)``
  - ``on_corporate_action(ctx, event)``
"""
from __future__ import annotations

from typing import Any

if __package__ and "." in __package__:
    from ..native.strategy_engine.context import (
        BrokerView,
        HistoryView,
        PortfolioView,
        SignalsView,
        StrategyContext,
    )
    from ..native.strategy_engine.indicators import IndicatorRegistry
    from ..native.strategy_engine.types import (
        BarsSlice,
        BarView,
        Fill,
        Order,
        OrderSide,
        OrderStatus,
        OrderType,
        Position,
        PositionSide,
        TickView,
        TimeInForce,
        TradeTickView,
        TriggerBasis,
    )
else:
    from native.strategy_engine.context import (
        BrokerView,
        HistoryView,
        PortfolioView,
        SignalsView,
        StrategyContext,
    )
    from native.strategy_engine.indicators import IndicatorRegistry
    from native.strategy_engine.types import (
        BarsSlice,
        BarView,
        Fill,
        Order,
        OrderSide,
        OrderStatus,
        OrderType,
        Position,
        PositionSide,
        TickView,
        TimeInForce,
        TradeTickView,
        TriggerBasis,
    )


class SeriesUnavailable(ValueError):
    """Raised when a run has no frozen values for a requested extra series and instrument."""


def _base_noop(fn):
    fn._talyx_base_noop = True
    return fn


class Strategy:
    """Optional base class documenting the native pure-Python TALYX Strategy protocol (E4).

    User strategies may either subclass ``Strategy`` or define a plain class implementing
    any subset of these callbacks. All state lives on the strategy instance and ``ctx``
    (zero module-level globals).
    """

    @_base_noop
    def on_start(self, ctx: StrategyContext) -> None:
        """Called once before bar 0. Register declarative causal indicators on ``ctx.indicators`` here."""
        return None

    @_base_noop
    def on_bars(self, ctx: StrategyContext, bars: BarsSlice) -> None:
        """Called at Phase 4 of each bar step with all valid symbols in ``bars``."""
        return None

    @_base_noop
    def on_bar(self, ctx: StrategyContext, bar: BarView) -> None:
        """Alternative to ``on_bars`` for single-symbol strategies (called per valid symbol if ``on_bars`` is omitted)."""
        return None

    @_base_noop
    def on_tick(self, ctx: StrategyContext, tick: TickView) -> None:
        """Called on each real Bid/Ask quote tick in ``eventMode='quotes'`` or ``intrabar='tick'``."""
        return None

    @_base_noop
    def on_trade(self, ctx: StrategyContext, trade: TradeTickView) -> None:
        """Called on each real trade print in ``eventMode='trades'``."""
        return None

    @_base_noop
    def on_timer(self, ctx: StrategyContext, timer_id: int, fire_ns: int) -> None:
        """Called when a scheduled timer registered via ``ctx.schedule_timer(...)`` fires."""
        return None

    @_base_noop
    def on_aggregated_bar(self, ctx: StrategyContext, timeframe_rank: int, bar: BarView) -> None:
        """Called strictly after a subscribed aggregated bar closes in tick/trade mode."""
        return None

    @_base_noop
    def on_order_accepted(self, ctx: StrategyContext, order: Order) -> None:
        """Called when an order is accepted by the venue (after latency delay when configured)."""
        return None

    @_base_noop
    def on_order_modified(self, ctx: StrategyContext, order: Order) -> None:
        """Called when a pending order's price/trigger/quantity is modified."""
        return None

    @_base_noop
    def on_order_cancelled(self, ctx: StrategyContext, order: Order) -> None:
        """Called when an open order is cancelled."""
        return None

    @_base_noop
    def on_fill(self, ctx: StrategyContext, fill: Fill) -> None:
        """Called immediately when an order fills."""
        return None

    @_base_noop
    def on_order_status(self, ctx: StrategyContext, order: Order) -> None:
        """Called when an order is open, triggered, filled, partially filled, cancelled, or expired."""
        return None

    @_base_noop
    def on_order_rejected(self, ctx: StrategyContext, order: Order) -> None:
        """Called when an order is rejected or blocked (e.g. T+1 lock, limit-up/down, insufficient funds)."""
        return None

    @_base_noop
    def on_corporate_action(self, ctx: StrategyContext, event: dict[str, Any]) -> None:
        """Called at session open on an ex-date so hand-rolled recursive state can adjust."""
        return None


def trading_day(moment_ns: int, *, timezone: str = "UTC", day_start: str = "00:00"):
    """Exchange-local trading day (``datetime.date``) for an epoch nanosecond timestamp."""
    from vocabulary.trading_day import trading_day as _trading_day

    return _trading_day(int(moment_ns), timezone=timezone or "UTC", day_start=day_start or "00:00")


def rebalance_period_key(day, schedule: str):
    """Calendar bucket key for a trading day (``datetime.date``) under ``week|month|quarter|year``."""
    if schedule == "week":
        iso = day.isocalendar()
        return (iso.year, iso.week)
    if schedule == "month":
        return (day.year, day.month)
    if schedule == "quarter":
        return (day.year, (day.month - 1) // 3 + 1)
    if schedule == "year":
        return day.year
    return day


def risk_size(
    risk_pct: float,
    equity: float,
    stop_distance: float,
    price: float,
    max_position: float,
    multiplier: float = 1.0,
) -> float:
    """Position size risking ``risk_pct``% of ``equity`` over ``stop_distance``, capped at ``max_position`` share of equity.

    Accounts for contract ``multiplier`` (default ``1.0`` preserves legacy 5-arg signature).
    """
    if stop_distance <= 0.0 or price <= 0.0 or multiplier <= 0.0:
        return 0.0
    return min(
        risk_pct / 100.0 * equity / (stop_distance * multiplier),
        max_position * equity / (price * multiplier),
    )


def fit_size(
    free: float,
    price: float,
    margin: float,
    fee: float,
    room: float = 0.01,
    multiplier: float = 1.0,
) -> float:
    """Largest quantity affordable with ``free`` cash at ``price`` given ``margin`` ratio, ``fee`` rate, ``room``, and contract ``multiplier``."""
    if free <= 0.0 or price <= 0.0 or multiplier <= 0.0:
        return 0.0
    return free / (price * multiplier * (1.0 + room) * (margin + fee))


__all__ = [
    "BarView",
    "BarsSlice",
    "BrokerView",
    "Fill",
    "HistoryView",
    "IndicatorRegistry",
    "Order",
    "OrderSide",
    "OrderStatus",
    "OrderType",
    "PortfolioView",
    "Position",
    "PositionSide",
    "SeriesUnavailable",
    "SignalsView",
    "Strategy",
    "StrategyContext",
    "TickView",
    "TimeInForce",
    "TradeTickView",
    "TriggerBasis",
    "fit_size",
    "rebalance_period_key",
    "risk_size",
    "trading_day",
]
