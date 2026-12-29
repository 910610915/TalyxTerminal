"""Decomposed native derivatives indicator package."""
from __future__ import annotations

from .base import (
    MAX_DERIV_PAGES,
    MAX_DERIV_POINTS,
    MAX_LIQ_TICKS,
    BaseDerivativeInstance,
    _aggregate_timeframe,
)
from .funding_rate import FundingRateInstance, convert_funding_percent
from .liquidation_flow import LiquidationFlowInstance
from .liquidation_heatmap import (
    LEVERAGE_TIERS,
    LOOKBACK_CONFIG,
    LiquidationHeatmapInstance,
    bounded_long_short_weights,
    compute_liquidation_heatmap,
    compute_price_grid_step,
    liquidation_prices,
)
from .manager import NativeDerivativesManager
from .open_interest import OpenInterestInstance
from .realized_liquidations import (
    RealizedLiquidationsInstance,
    compute_realized_liquidation_profile,
)
from .specs import (
    DERIVATIVES_OUTPUTS,
    DERIVATIVES_SPECS,
    derivative_catalog_entry,
    derivative_definition,
    derivative_reads_view,
    derivative_refs,
    indicator_digest,
    is_native_derivative,
)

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
