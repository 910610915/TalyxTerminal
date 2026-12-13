"""Single-source-of-truth 14-method allocation capabilities & skfolio 1.15.x option descriptors."""
from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

# Exact 14 methods: 7 primary + 7 advanced.
PRIMARY_OBJECTIVES: tuple[str, ...] = (
    "equal_weight",
    "inverse_volatility",
    "min_risk",
    "max_ratio",
    "risk_parity",
    "hrp",
    "benchmark_tracking",
)
ADVANCED_OBJECTIVES: tuple[str, ...] = (
    "max_utility",
    "max_return",
    "risk_budget",
    "max_diversification",
    "herc",
    "nco",
    "schur",
)

# Convex vs Non-Convex partition (8 convex support true total turnover 0.5*norm1 <= cap; 6 non-convex reject it).
CONVEX_NON_HOMOGENEOUS: tuple[str, ...] = (
    "min_risk",
    "max_utility",
    "max_return",
    "benchmark_tracking",
)
CONVEX_HOMOGENEOUS: tuple[str, ...] = (
    "max_ratio",
    "risk_parity",
    "risk_budget",
    "max_diversification",
)
CONVEX_OBJECTIVES: tuple[str, ...] = CONVEX_NON_HOMOGENEOUS + CONVEX_HOMOGENEOUS
NON_CONVEX_OBJECTIVES: tuple[str, ...] = (
    "equal_weight",
    "inverse_volatility",
    "hrp",
    "herc",
    "nco",
    "schur",
)

OBJECTIVES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "equal_weight": ("Equal weight", "EqualWeighted", {}),
    "inverse_volatility": ("Inverse volatility", "InverseVolatility", {}),
    "min_risk": ("Minimum risk", "MeanRisk", {"objective_function": "MINIMIZE_RISK"}),
    "max_ratio": ("Maximum ratio", "MeanRisk", {"objective_function": "MAXIMIZE_RATIO"}),
    "max_utility": ("Maximum utility", "MeanRisk", {"objective_function": "MAXIMIZE_UTILITY"}),
    "max_return": ("Maximum return", "MeanRisk", {"objective_function": "MAXIMIZE_RETURN"}),
    "risk_parity": ("Risk parity", "RiskBudgeting", {}),
    "risk_budget": ("Risk budget by group", "RiskBudgeting", {}),
    "max_diversification": ("Maximum diversification", "MaximumDiversification", {}),
    "hrp": ("Hierarchical risk parity", "HierarchicalRiskParity", {}),
    "herc": ("Hierarchical equal risk contribution", "HierarchicalEqualRiskContribution", {}),
    "nco": ("Nested clusters", "NestedClustersOptimization", {}),
    "benchmark_tracking": ("Benchmark tracking", "BenchmarkTracker", {}),
    "schur": ("Schur complementary", "SchurComplementary", {}),
}

USES_RETURNS: tuple[str, ...] = ("max_ratio", "max_utility", "max_return", "min_risk")
# Exactly 4 objectives whose skfolio objective subtracts transaction costs.
COST_OBJECTIVES: tuple[str, ...] = ("max_ratio", "max_utility", "max_return", "max_diversification")
CONFIDENCE_OBJECTIVES: tuple[str, ...] = ("min_risk", "max_ratio", "max_utility", "max_return", "risk_parity", "risk_budget")
CONFIDENCE_MEASURES: tuple[str, ...] = ("cvar", "cdar")
HIERARCHICAL_OBJECTIVES: tuple[str, ...] = ("hrp", "herc", "nco", "schur")

# Dropped legacy fields explicitly rejected on validation.
DROPPED_FIELDS: frozenset[str] = frozenset({
    "cardinality",
    "threshold",
    "linear",
    "objective_parameters",
    "engine_parameters",
    "covariance_parameters",
    "robust_returns",
    "robust_covariance",
    "cost_multiple",
    "shocks",
    "heldOut",
    "heldOutFrom",
})

COVARIANCES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "ledoit_wolf": ("Ledoit-Wolf shrinkage", "LedoitWolf", {}),
    "empirical": ("Sample", "EmpiricalCovariance", {}),
    "ew": ("Exponentially weighted", "EWCovariance", {}),
    "denoise": ("Denoised", "DenoiseCovariance", {}),
    "oas": ("Oracle approximating shrinkage", "OAS", {}),
    "shrunk": ("Shrunk", "ShrunkCovariance", {}),
    "gerber": ("Gerber", "GerberCovariance", {}),
    "detone": ("Detoned", "DetoneCovariance", {}),
    "graphical_lasso": ("Graphical lasso", "GraphicalLassoCV", {}),
    "geodesic": ("Geodesic shrinkage", "GeodesicShrinkageCovariance", {}),
}
EXPECTED_RETURNS = {"historical": "Historical", "shrunk": "Shrunk", "equilibrium": "Equilibrium"}
DISTANCES = {
    "pearson": ("Pearson", "PearsonDistance"),
    "kendall": ("Kendall", "KendallDistance"),
    "spearman": ("Spearman", "SpearmanDistance"),
    "covariance": ("Covariance", "CovarianceDistance"),
    "mutual_information": ("Mutual information", "MutualInformation"),
}
LINKAGES = {"ward": "Ward", "single": "Single", "complete": "Complete", "average": "Average"}

RISK_CAP_MEASURES: tuple[str, ...] = (
    "variance",
    "standard_deviation",
    "cvar",
    "cdar",
    "max_drawdown",
    "semi_deviation",
)


def skfolio_class(name: str):
    return getattr(importlib.import_module("skfolio.optimization"), name)


def risk_measures() -> list[tuple[str, str]]:
    from skfolio import RiskMeasure

    return [
        (item.name.lower(), item.name.replace("_", " ").capitalize())
        for item in RiskMeasure
        if not item.name.startswith("ANNUALIZED")
    ]


def objective_class(objective: str):
    return skfolio_class(OBJECTIVES[objective][1])


def params_of(cls) -> dict[str, Any]:
    return cls().get_params()


def capabilities(objective: str) -> dict[str, Any]:
    """Capability descriptor for one of the 14 allocation methods."""
    if objective not in OBJECTIVES:
        raise KeyError(f"Unknown allocation objective: {objective!r}")
    cls = objective_class(objective)
    keys = set(params_of(cls))
    is_convex = objective in CONVEX_OBJECTIVES
    is_homogeneous = objective in CONVEX_HOMOGENEOUS
    risk_caps = sorted(
        key[4:]
        for key in keys
        if key.startswith("max_") and key[4:] in set(RISK_CAP_MEASURES)
    )
    return {
        "tier": "primary" if objective in PRIMARY_OBJECTIVES else "advanced",
        "convex": is_convex,
        "homogeneous": is_homogeneous,
        "maxTurnover": is_convex,
        "maxTurnoverRequiresNonZeroNet": is_homogeneous,
        "minReturn": objective == "min_risk",
        "riskAversion": objective == "max_utility",
        "confidence": objective in CONFIDENCE_OBJECTIVES,
        "costAware": objective in COST_OBJECTIVES,
        "assetBounds": "min_weights" in keys and "max_weights" in keys,
        "groupBounds": "left_inequality" in keys,
        "short": "max_short" in keys,
        "net": "budget" in keys,
        "covariance": "prior_estimator" in keys or objective == "nco",
        "regularization": "l1_coef" in keys,
        "riskCaps": risk_caps,
        "tracking": "max_tracking_error" in keys,
        "returns": objective in USES_RETURNS,
        "measure": "risk_measure" in keys,
        "tree": objective in HIERARCHICAL_OBJECTIVES,
        "budget": objective == "risk_budget",
    }


def all_capabilities() -> dict[str, dict[str, Any]]:
    """Return the complete 14-method capabilities matrix."""
    return {name: capabilities(name) for name in OBJECTIVES}

# Host and UI read the same projection, checked against skfolio and declarations in tests.
SPEC = json.loads(Path(__file__).with_name("allocation_capabilities.json").read_text(encoding="utf-8"))
