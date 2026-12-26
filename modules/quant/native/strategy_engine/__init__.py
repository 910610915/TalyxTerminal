"""Modular Strategy Backtest Engine (v0.4.0 Rust Core + Thin Python Facades).

Strictly lazy PEP 562 package exports:
- Importing ``strategy_engine`` NEVER loads ``_talyx_quant_engine`` (keeping the Quant main
  process completely decoupled from the native ``.pyd`` binary).
- Importing ``strategy_engine._tick_sweep_worker`` in spawned Windows tick-sweep workers NEVER
  loads ``numpy``, ``pandas``, or ``pyarrow`` (keeping per-worker private RSS <= 100 MiB).
"""
from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, str] = {
    # analysis
    "extract_closed_pnls": "analysis",
    "run_by_year": "analysis",
    "run_cost_sensitivity": "analysis",
    "run_lookahead_check": "analysis",
    "run_monte_carlo": "analysis",
    # clock
    "ClockEngine": "clock",
    # runtime & native_bridge (strictly lazy)
    "ExecutionRuntime": "runtime",
    "RustClockEngine": "runtime",
    "build_rust_bar_matrix": "runtime",
    "new_cancel_token": "runtime",
    "validate_tick_coverage_gap": "runtime",
    "abi_version": "native_bridge",
    "engine_build_id": "native_bridge",
    "source_hash": "native_bridge",
    # context
    "BrokerView": "context",
    "HistoryView": "context",
    "PortfolioView": "context",
    "SignalsView": "context",
    "StrategyContext": "context",
    "StreamingIndicatorFacade": "context",
    # indicators
    "INDICATOR_CLASSES": "indicators",
    "IndicatorRegistry": "indicators",
    "SCALE_DIMENSIONLESS": "indicators",
    "SCALE_NON_HOMOGENEOUS": "indicators",
    "SCALE_PRICE": "indicators",
    "SCALE_VOLUME": "indicators",
    # loader
    "instantiate_strategy_from_file": "loader",
    "instantiate_strategy_from_source": "loader",
    # market_data
    "MarketData": "market_data",
    "build_market_data": "market_data",
    "compute_exact_multipliers": "market_data",
    "compute_session_ids": "market_data",
    "detect_funding_gaps": "market_data",
    "market_data_arrays": "market_data",
    "market_data_from_shared": "market_data",
    "market_data_meta": "market_data",
    "parse_etf_factor_branch": "market_data",
    # rules
    "CNStockRules": "rules",
    "CryptoPerpRules": "rules",
    "CryptoSpotRules": "rules",
    "FXMetalRules": "rules",
    "HKStockRules": "rules",
    "MARKET_RULES_REGISTRY": "rules",
    "MarketRules": "rules",
    "TWStockRules": "rules",
    "USStockRules": "rules",
    "fx_spec_from_terms": "rules",
    "round_to_tick": "rules",
    "rules_for_market": "rules",
    # sweep
    "build_tick_mmap_workspace": "sweep",
    "cleanup_orphan_mmap_dirs": "sweep",
    "expand_axes": "sweep",
    "run_sweep": "sweep",
    "run_tick_mmap_sweep": "sweep",
    "run_tick_walk_forward": "sweep",
    "run_walk_forward": "sweep",
    "slice_market_data": "sweep",
    "sweep_edges": "sweep",
    "sweep_neighbours": "sweep",
    # types
    "BarView": "types",
    "BarsSlice": "types",
    "CapitalModel": "types",
    "CorporateAction": "types",
    "EngineConfig": "types",
    "EventMode": "types",
    "ExecutionMode": "types",
    "Fill": "types",
    "FundingEvent": "types",
    "InstrumentSpec": "types",
    "IntrabarMode": "types",
    "LedgerEntry": "types",
    "Order": "types",
    "OrderSide": "types",
    "OrderStatus": "types",
    "OrderType": "types",
    "OrderView": "types",
    "Position": "types",
    "PositionMode": "types",
    "PositionSide": "types",
    "RunResult": "types",
    "TickView": "types",
    "TimeInForce": "types",
    "TradeRecord": "types",
    "TradeTickView": "types",
    "TriggerBasis": "types",
    # report
    "SECTIONS_TOC": "report",
    "build_report": "report",
    "build_strategy_report": "report",
    "extrema_preserving_sample_trades": "report",
    "parse_trade_amount": "report",
}

__all__ = sorted(_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    submod_name = _EXPORTS.get(name)
    if submod_name is not None:
        mod = importlib.import_module(f".{submod_name}", __name__)
        val = getattr(mod, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
