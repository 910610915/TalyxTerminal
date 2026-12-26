"""Thin public facade imported as ``q`` by Quant user strategies, signals, allocations, and notebooks.

Implementation lives in domain-separated submodules under ``modules/quant/quant_api/``:
- ``quant_api.strategy`` (native pure-Python ``Strategy`` protocol & stateless helpers)
- ``quant_api.research`` (AST parameter declarations, ``ResearchData``, 47-op ``ops``, ``alpha158``, ``allocate``)
- ``quant_api.notebook`` (stateless notebook SDK: ``data``, ``run``, ``backtest``, ``library``)
"""
from __future__ import annotations

import json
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


_strategy = None
_intelligence_file = None
_frozen_intelligence = False
_intelligence_rows = None


def _bind_intelligence(file):
    global _intelligence_file, _frozen_intelligence, _intelligence_rows
    _intelligence_file, _frozen_intelligence, _intelligence_rows = file, True, None


def intelligence(symbol, *, as_of=None):
    """Stock news, disclosures and flows known at a timezone-aware instant. Strategies default to their simulation clock."""
    import pandas as pd
    global _intelligence_rows
    context = StrategyContext._active.get()
    if context is not None:
        return context.intelligence(str(symbol).upper(), as_of=as_of)
    ceiling = _strategy.clock.timestamp_ns() // 1_000_000 if _strategy is not None else None
    if as_of is None:
        if ceiling is None:
            raise ValueError("Specify as_of as a timezone-aware research instant.")
        moment = pd.Timestamp(ceiling, unit="ms", tz="UTC")
    else:
        moment = pd.Timestamp(as_of)
        if moment.tzinfo is None:
            raise ValueError("as_of requires a timezone.")
    cutoff = moment.value // 1_000_000
    if ceiling is not None and cutoff > ceiling:
        raise ValueError("The requested information is later than the simulation clock.")
    symbol = str(symbol).upper()
    if not _frozen_intelligence:
        if __package__:
            from .quant_api.notebook import _channel
        else:
            from quant_api.notebook import _channel
        data = _channel()("market.read_intelligence", {"symbol":symbol, "asOf":moment.isoformat()}, timeout=None)
        return [{**row, "kind":section["kind"]} for section in data["sections"] for row in section["rows"]]
    if _intelligence_rows is None:
        _intelligence_rows = {}
        if _intelligence_file:
            with open(_intelligence_file, encoding="utf-8") as archive:
                for line in archive:
                    record = json.loads(line)
                    _intelligence_rows.setdefault(record["symbol"], []).append(record)
            for rows in _intelligence_rows.values():
                rows.sort(key=lambda r:r["availableAt"])
    by_key = {}
    for record in _intelligence_rows.get(symbol, []):
        if record["availableAt"] > cutoff:
            break
        by_key[record["kind"], record["key"]] = {**record["row"], "kind":record["kind"], "availableAt":record["availableAt"]}
    if any(k[0] in ("news","filings") and row.get("provider") for k,row in by_key.items()):
        from vocabulary.intel_cards import frozen_cards
        return frozen_cards(symbol,list(by_key.values()))
    return sorted(by_key.values(), key=lambda r:r["availableAt"], reverse=True)


__all__ = [
    "intelligence",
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
