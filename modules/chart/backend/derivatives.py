"""Facade for Chart's native built-in crypto derivatives indicators.

Implementation is decomposed into focused modules under ``derivatives_parts/``:
- ``specs.py``: catalog metadata, alert outputs, per-indicator digests
- ``base.py``: shared lifecycle, span/timeframe helpers, generic status forwarding
- ``open_interest.py``: venue/aggregated OI (clean line when single-point per bar, candle when intraday OHLC varies)
- ``funding_rate.py``: settled-only venue/aggregated funding rate (interval/8h/annual)
- ``liquidation_flow.py``: mirrored/stacked short/long/net USD liquidation flow
- ``realized_liquidations.py``: tick-only price-binned liquidation profile with in-place visible range updates
- ``liquidation_heatmap.py``: quantity-space ΔOI estimated liquidation cluster heatmap
- ``manager.py``: ``NativeDerivativesManager`` built on ``derivatives_parts/native_base.py``
"""
from __future__ import annotations

from .derivatives_parts import (
    DERIVATIVES_OUTPUTS,
    DERIVATIVES_SPECS,
    LEVERAGE_TIERS,
    LOOKBACK_CONFIG,
    MAX_DERIV_PAGES,
    MAX_DERIV_POINTS,
    MAX_LIQ_TICKS,
    BaseDerivativeInstance,
    FundingRateInstance,
    LiquidationFlowInstance,
    LiquidationHeatmapInstance,
    NativeDerivativesManager,
    OpenInterestInstance,
    RealizedLiquidationsInstance,
    _aggregate_timeframe,
    bounded_long_short_weights,
    compute_liquidation_heatmap,
    compute_price_grid_step,
    compute_realized_liquidation_profile,
    convert_funding_percent,
    derivative_catalog_entry,
    derivative_definition,
    derivative_reads_view,
    derivative_refs,
    indicator_digest,
    is_native_derivative,
    liquidation_prices,
)

# Public alias preserving clean imports across Chart backend (pine/indicators.py, etc.).
NativeDerivativeInstance = BaseDerivativeInstance

__all__ = [
    "DERIVATIVES_OUTPUTS",
    "DERIVATIVES_SPECS",
    "LEVERAGE_TIERS",
    "LOOKBACK_CONFIG",
    "MAX_DERIV_PAGES",
    "MAX_DERIV_POINTS",
    "MAX_LIQ_TICKS",
    "BaseDerivativeInstance",
    "FundingRateInstance",
    "LiquidationFlowInstance",
    "LiquidationHeatmapInstance",
    "NativeDerivativeInstance",
    "NativeDerivativesManager",
    "OpenInterestInstance",
    "RealizedLiquidationsInstance",
    "_aggregate_timeframe",
    "bounded_long_short_weights",
    "compute_liquidation_heatmap",
    "compute_price_grid_step",
    "compute_realized_liquidation_profile",
    "convert_funding_percent",
    "derivative_catalog_entry",
    "derivative_definition",
    "derivative_reads_view",
    "derivative_refs",
    "indicator_digest",
    "is_native_derivative",
    "liquidation_prices",
]
