"""Thin public facade imported as ``q`` by Quant user strategies, signals, allocations, and notebooks.

Implementation lives in domain-separated submodules under ``modules/quant/quant_api/``:
- ``quant_api.strategy`` (native pure-Python ``Strategy`` protocol & stateless helpers)
- ``quant_api.research`` (AST parameter declarations, ``ResearchData``, 47-op ``ops``, ``alpha158``, ``allocate``)
- ``quant_api.notebook`` (stateless notebook SDK: ``data``, ``run``, ``backtest``, ``library``)
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if __package__:
    from . import quant_api as _api
    from .quant_api.research import (
        ResearchData,
        _bind_parameters,
        allocate,
        alpha158,
        choice,
        compute_real_vwap,
        ops,
        param,
        pick,
        table,
    )
    from .quant_api.strategy import (
        BarsSlice,
        BarView,
        BrokerView,
        Fill,
        HistoryView,
        IndicatorRegistry,
        Order,
        OrderSide,
        OrderStatus,
        OrderType,
        PortfolioView,
        Position,
        PositionSide,
        SeriesUnavailable,
        SignalsView,
        Strategy,
        StrategyContext,
        TickView,
        TimeInForce,
        TradeTickView,
        TriggerBasis,
        fit_size,
        rebalance_period_key,
        risk_size,
        trading_day,
    )
else:
    import quant_api as _api
    from quant_api.research import (
        ResearchData,
        _bind_parameters,
        allocate,
        alpha158,
        choice,
        compute_real_vwap,
        ops,
        param,
        pick,
        table,
    )
    from quant_api.strategy import (
        BarsSlice,
        BarView,
        BrokerView,
        Fill,
        HistoryView,
        IndicatorRegistry,
        Order,
        OrderSide,
        OrderStatus,
        OrderType,
        PortfolioView,
        Position,
        PositionSide,
        SeriesUnavailable,
        SignalsView,
        Strategy,
        StrategyContext,
        TickView,
        TimeInForce,
        TradeTickView,
        TriggerBasis,
        fit_size,
        rebalance_period_key,
        risk_size,
        trading_day,
    )

OrderView = Order

# Keep completion and signatures available to static tooling. At runtime
# the notebook client subclasses pandas.DataFrame and the signal engine
# imports pandas, neither of which a strategy parameter declaration needs.
if TYPE_CHECKING:
    from .quant_api.notebook import (
        LibraryValues,
        RunHandle,
        SignalEvaluation,
        backtest,
        data,
        evaluate_signal,
        library,
        run,
        show_in_chart,
    )
    from .quant_api.research import ALPHA158_NAMES


def __getattr__(name: str):
    if name in {"LibraryValues", "RunHandle", "SignalEvaluation", "backtest", "data", "evaluate_signal", "library", "run", "show_in_chart"}:
        return getattr(_api.notebook, name)
    if name == "ALPHA158_NAMES":
        return _api.research.ALPHA158_NAMES
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()).union(__all__))


__all__ = [
    "ALPHA158_NAMES",
    "BarView",
    "BarsSlice",
    "BrokerView",
    "Fill",
    "HistoryView",
    "IndicatorRegistry",
    "LibraryValues",
    "Order",
    "OrderSide",
    "OrderStatus",
    "OrderType",
    "OrderView",
    "PortfolioView",
    "Position",
    "PositionSide",
    "ResearchData",
    "RunHandle",
    "SeriesUnavailable",
    "SignalEvaluation",
    "SignalsView",
    "Strategy",
    "StrategyContext",
    "TickView",
    "TimeInForce",
    "TradeTickView",
    "TriggerBasis",
    "_bind_parameters",
    "allocate",
    "alpha158",
    "backtest",
    "choice",
    "compute_real_vwap",
    "data",
    "evaluate_signal",
    "fit_size",
    "library",
    "ops",
    "param",
    "pick",
    "rebalance_period_key",
    "risk_size",
    "run",
    "show_in_chart",
    "table",
    "trading_day",
]
