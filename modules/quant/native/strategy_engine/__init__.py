"""Pure-Python 4-Phase Strategy Backtest Engine (E1–E6)."""
from __future__ import annotations

from .analysis import (
    extract_closed_pnls,
    run_by_year,
    run_cost_sensitivity,
    run_lookahead_check,
    run_monte_carlo,
)
from .clock import ClockEngine
from .context import BrokerView, HistoryView, PortfolioView, SignalsView, StrategyContext
from .indicators import (
    INDICATOR_CLASSES,
    SCALE_DIMENSIONLESS,
    SCALE_NON_HOMOGENEOUS,
    SCALE_PRICE,
    SCALE_VOLUME,
    IndicatorRegistry,
)
from .loader import instantiate_strategy_from_file, instantiate_strategy_from_source
from .market_data import (
    MarketData,
    build_market_data,
    compute_exact_multipliers,
    compute_session_ids,
    detect_funding_gaps,
    market_data_arrays,
    market_data_from_shared,
    market_data_meta,
    parse_etf_factor_branch,
)
from .rules import (
    MARKET_RULES_REGISTRY,
    CNStockRules,
    CryptoPerpRules,
    CryptoSpotRules,
    FXMetalRules,
    HKStockRules,
    MarketRules,
    USStockRules,
    fx_default_spec,
    hk_tick_size,
    round_to_tick,
    rules_for_market,
    us_tick_size,
)
from .sweep import (
    expand_axes,
    run_sweep,
    run_walk_forward,
    slice_market_data,
    sweep_edges,
    sweep_neighbours,
)
from .types import (
    BarsSlice,
    BarView,
    CapitalModel,
    CorporateAction,
    EngineConfig,
    Fill,
    FundingEvent,
    InstrumentSpec,
    LedgerEntry,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    PositionSide,
    RunResult,
    TimeInForce,
    TradeRecord,
    TriggerBasis,
)

__all__ = [
    "BarsSlice",
    "BarView",
    "BrokerView",
    "CNStockRules",
    "CapitalModel",
    "ClockEngine",
    "CorporateAction",
    "CryptoPerpRules",
    "CryptoSpotRules",
    "EngineConfig",
    "FXMetalRules",
    "Fill",
    "FundingEvent",
    "HKStockRules",
    "HistoryView",
    "INDICATOR_CLASSES",
    "IndicatorRegistry",
    "InstrumentSpec",
    "LedgerEntry",
    "MARKET_RULES_REGISTRY",
    "MarketData",
    "MarketRules",
    "Order",
    "OrderSide",
    "OrderStatus",
    "OrderType",
    "PortfolioView",
    "Position",
    "PositionSide",
    "RunResult",
    "SCALE_DIMENSIONLESS",
    "SCALE_NON_HOMOGENEOUS",
    "SCALE_PRICE",
    "SCALE_VOLUME",
    "SECTIONS_TOC",
    "SignalsView",
    "StrategyContext",
    "TimeInForce",
    "TradeRecord",
    "TriggerBasis",
    "USStockRules",
    "build_market_data",
    "build_strategy_report",
    "compute_exact_multipliers",
    "compute_session_ids",
    "detect_funding_gaps",
    "expand_axes",
    "extract_closed_pnls",
    "fx_default_spec",
    "hk_tick_size",
    "instantiate_strategy_from_file",
    "instantiate_strategy_from_source",
    "market_data_arrays",
    "market_data_from_shared",
    "market_data_meta",
    "parse_etf_factor_branch",
    "parse_trade_amount",
    "round_to_tick",
    "rules_for_market",
    "run_by_year",
    "run_cost_sensitivity",
    "run_lookahead_check",
    "run_monte_carlo",
    "run_sweep",
    "run_walk_forward",
    "slice_market_data",
    "sweep_edges",
    "sweep_neighbours",
    "us_tick_size",
]

_LAZY_REPORT = frozenset({"SECTIONS_TOC", "build_report", "build_strategy_report", "parse_trade_amount"})


def __getattr__(name: str):
    if name in _LAZY_REPORT:
        from . import report

        return getattr(report, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
