"""Unified 3-stage Signal Research engine (`Inputs -> SignalGenerator -> SignalEvaluator`)."""
from __future__ import annotations

from .alpha158 import ALPHA158_NAMES, alpha158_names, compute_alpha158
from .evaluator import MIN_NAMES, evaluate_signal
from .generators import (
    SignalCodeData,
    SplitSpec,
    WindowPreprocessor,
    assert_no_split_leakage,
    build_feature_matrix,
    build_rolling_splits,
    check_signal_lookahead,
    execute_signal_code,
    factor_correlation_matrix,
    generate_formula,
    generate_multi_factor,
    generate_tabular_ml,
    preprocess_cross_section,
)
from .panel import (
    DEFAULT_ILLIQUID_PERCENTILE,
    DEFAULT_LIQUIDITY_WINDOW,
    DEFAULT_NEW_LISTING_DAYS,
    RETURN_CLOCKS,
    STALE_TRADING_DAYS,
    SignalPanel,
    normalize_return_clock,
    parse_industry_extra,
    parse_shares_extra,
)

__all__ = [
    "ALPHA158_NAMES",
    "DEFAULT_ILLIQUID_PERCENTILE",
    "DEFAULT_LIQUIDITY_WINDOW",
    "DEFAULT_NEW_LISTING_DAYS",
    "MIN_NAMES",
    "RETURN_CLOCKS",
    "STALE_TRADING_DAYS",
    "SignalCodeData",
    "SignalPanel",
    "SplitSpec",
    "WindowPreprocessor",
    "alpha158_names",
    "assert_no_split_leakage",
    "build_feature_matrix",
    "build_rolling_splits",
    "check_signal_lookahead",
    "compute_alpha158",
    "evaluate_signal",
    "execute_signal_code",
    "factor_correlation_matrix",
    "generate_formula",
    "generate_multi_factor",
    "generate_tabular_ml",
    "normalize_return_clock",
    "parse_industry_extra",
    "parse_shares_extra",
    "preprocess_cross_section",
]
