"""Translate active constraints to skfolio and independently verify the resulting allocation."""
from __future__ import annotations

import inspect
import math
import time
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from . import allocation_options as O
from .allocation_holdings import cost_bps, groups_of
from .allocation_limits import (
    EPS,
    PER_YEAR,
    SettingsError,
    _is_set,
    check_feasible,
    check_target,
    needs_benchmark,
    residual_limits,
    turnover_limit,
    validate_settings,
)
from .i18n import t

VOLATILITY_CAPS = ("standard_deviation", "semi_deviation")
VARIANCE_CAPS = ("variance", "semi_variance")


@dataclass(frozen=True)
class AllocationContext:
    """Optional third argument ``ctx`` passed to free function ``weights(returns_window, prev_weights, ctx=None)``."""

    date: pd.Timestamp
    benchmark_window: pd.Series | None = None
    groups: dict[str, str] | None = None
    prices: pd.DataFrame | None = None
    available_budget: float = 1.0
    locked: pd.Series | None = None
    decision_at: pd.Timestamp | None = None


def _enum(name: str, value: str):
    from skfolio import RiskMeasure
    from skfolio.optimization import ObjectiveFunction

    return {"ObjectiveFunction": ObjectiveFunction, "RiskMeasure": RiskMeasure}[name][value]


def prior(settings: dict[str, Any], *, cov_annual: float = 252.0, window_obs: int | None = None):
    """Build skfolio ``EmpiricalPrior`` with frequency-scaled ``EWCovariance`` and default ``LedoitWolf``."""
    import skfolio.moments as moments
    from skfolio.moments import EmpiricalMu, EquilibriumMu, ShrunkMu
    from skfolio.prior import EmpiricalPrior

    cov_id = settings.get("covariance", "ledoit_wolf")
    if cov_id not in O.COVARIANCES:
        raise SettingsError(f"Unknown covariance estimator '{cov_id}'.", ["covariance"])
    _label, name, kwargs = O.COVARIANCES[cov_id]
    cov_kwargs = dict(kwargs)

    if cov_id == "ew":
        # Convert trading-day half-life to observation count based on actual covariance frequency!
        trading_hl = float(settings.get("ew_half_life") or 40.0)
        if cov_annual <= 15.0:
            obs_hl = max(2.0, trading_hl / 21.0)
        elif cov_annual <= 60.0:
            obs_hl = max(2.0, trading_hl / 5.0)
        else:
            obs_hl = max(2.0, trading_hl)
        # Explicitly set min_observations floor so weekly < 200d windows never return NaN / LinAlgError.
        if window_obs is not None and window_obs >= 2:
            min_obs = max(2, min(int(round(obs_hl)), max(2, window_obs // 2)))
        else:
            min_obs = max(2, min(int(round(obs_hl)), 10))
        cov_kwargs["half_life"] = obs_hl
        cov_kwargs["min_observations"] = min_obs

    covariance = getattr(moments, name)(**cov_kwargs)
    mu_cls = {"historical": EmpiricalMu, "shrunk": ShrunkMu, "equilibrium": EquilibriumMu}[
        settings.get("expected_returns", "historical")
    ]
    return EmpiricalPrior(covariance_estimator=covariance, mu_estimator=mu_cls())


def _effective_budget(settings: dict[str, Any]) -> float:
    short = float(settings.get("short_cap") or 0.0) / 100.0
    net = float(settings.get("net", 100.0)) / 100.0
    return net if (short > 0.0 or abs(net - 1.0) > 1e-9) else 1.0


def constraints(settings: dict[str, Any], assets: list[str]) -> dict[str, Any]:
    """Build non-turnover skfolio constraint kwargs (zero SCIP integer constraints)."""
    p: dict[str, Any] = {}
    short = float(settings.get("short_cap") or 0.0) / 100.0
    long_cap = float(settings.get("long_cap", 100.0)) / 100.0
    budget_val = _effective_budget(settings)
    cap = settings.get("max_weight")
    upper = float(cap) / 100.0 if _is_set(cap) else None

    p["min_weights"] = max(-short, float(settings["min_weight"]) / 100) if _is_set(settings.get("min_weight")) else -short
    p["budget"] = budget_val
    if short > 0:
        p.update(max_long=long_cap, max_short=short)
    if upper is not None:
        p["max_weights"] = upper
    if _is_set(settings.get("max_tracking")):
        cov_ann = float(settings.get("covAnnual") or settings.get("annualization") or 252.0)
        p["max_tracking_error"] = float(settings["max_tracking"]) / 100.0 / math.sqrt(cov_ann)

    rows = [
        row
        for row in settings.get("group_limits") or []
        if _is_set(row.get("max")) or _is_set(row.get("min"))
    ]
    groups = groups_of(settings)
    left, right = [], []
    for row in rows:
        mask = np.array([groups.get(a) == row["group"] for a in assets], dtype=float)
        for key, sign in (("max", 1), ("min", -1)):
            if _is_set(row.get(key)):
                left.append(sign * mask)
                right.append(sign * float(row[key]) / 100)
    if left:
        p.update(left_inequality=np.array(left), right_inequality=np.array(right))
    return p


def _build_total_turnover_constraint(
    objective: str,
    previous: np.ndarray,
    cap_fraction: float,
    budget: float,
    dropped_turnover: float = 0.0,
):
    """Build exact DCP-convex total portfolio turnover constraint ``0.5 * ||w_actual - prev||_1 <= cap``."""
    import cvxpy as cp

    prev_arr = np.asarray(previous, dtype=np.float64)
    if dropped_turnover > cap_fraction + EPS:
        raise SettingsError(t("Required sales exceed the turnover limit."), ["max_turnover"])
    effective_cap = max(0.0, float(cap_fraction) - float(dropped_turnover))

    if objective in O.CONVEX_NON_HOMOGENEOUS:
        def _non_homog(w):
            return 0.5 * cp.norm1(w - prev_arr) <= effective_cap

        return _non_homog

    if objective in O.CONVEX_HOMOGENEOUS:
        if budget <= 1e-12:
            raise SettingsError(
                f"Homogeneous objective '{objective}' cannot enforce max_turnover when net budget is 0.",
                ["max_turnover", "net"],
            )
        b_val = float(budget)

        def _homog(w):
            scale = cp.sum(w) / b_val
            return 0.5 * cp.norm1(w - prev_arr * scale) <= effective_cap * scale

        return _homog

    raise SettingsError(f"Objective '{objective}' does not support max_turnover.", ["max_turnover"])


def risk_cap(settings: dict[str, Any]):
    cap = settings.get("risk_cap")
    if not _is_set(cap):
        return None
    measure = settings.get("risk_cap_measure", "cvar")
    value = float(cap) / 100.0
    cov_ann = float(settings.get("covAnnual") or settings.get("annualization") or 252.0)
    if measure in VOLATILITY_CAPS:
        value /= math.sqrt(cov_ann)
    elif measure in VARIANCE_CAPS:
        value = (value ** 2) / cov_ann
    return f"max_{measure}", value


def estimator(
    settings: dict[str, Any],
    assets: list[str] | None = None,
    previous: np.ndarray | None = None,
    benchmark=None,
    *,
    cov_annual: float | None = None,
    window_obs: int | None = None,
    dropped_turnover: float = 0.0,
):
    """Build the configured ``skfolio 1.15.15`` estimator with exact total-turnover & beta wiring."""
    validated = validate_settings(settings)
    objective = validated["objective"]
    cls = O.objective_class(objective)
    keys = set(O.params_of(cls))
    assets = list(assets or [row["ticker"] for row in validated.get("pool") or []])
    eff_cov_ann = float(cov_annual or validated.get("covAnnual") or validated.get("annualization") or 252.0)

    if benchmark is None and objective == "benchmark_tracking":
        raise SettingsError("Benchmark tracking requires a benchmark.", ["benchmark"])
    if benchmark is None and _is_set(validated.get("max_tracking")) and "max_tracking_error" in keys:
        raise SettingsError("Tracking error limit requires a benchmark.", ["benchmark"])

    params: dict[str, Any] = {}
    if "prior_estimator" in keys:
        params["prior_estimator"] = prior(validated, cov_annual=eff_cov_ann, window_obs=window_obs)

    measure = validated.get("risk_measure", "variance")
    if "risk_measure" in keys:
        params["risk_measure"] = _enum("RiskMeasure", measure.upper())

    for key, value in O.OBJECTIVES[objective][2].items():
        params[key] = _enum("ObjectiveFunction", value) if key == "objective_function" else value

    # Fixed min_return pass-through (min_risk only).
    min_ret = validated.get("min_return")
    if objective == "min_risk" and _is_set(min_ret) and "min_return" in keys:
        params["min_return"] = float(min_ret) / 100.0 / eff_cov_ann

    # Fixed risk_aversion pass-through (max_utility only).
    if objective == "max_utility" and "risk_aversion" in keys:
        params["risk_aversion"] = float(validated.get("risk_aversion") or 1.0)

    # Fixed confidence -> cvar_beta / cdar_beta wiring (never passed to BenchmarkTracker).
    if _is_set(validated.get("confidence")) and objective in O.CONFIDENCE_OBJECTIVES:
        beta = float(validated["confidence"]) / 100.0
        if "cvar_beta" in keys:
            params["cvar_beta"] = beta
        if "cdar_beta" in keys:
            params["cdar_beta"] = beta

    limits = constraints({**validated, "covAnnual": eff_cov_ann}, assets)
    for key, value in limits.items():
        if key in keys:
            params[key] = value

    cap_frac = turnover_limit(validated)
    if cap_frac is not None and previous is not None:
        budget_val = _effective_budget(validated)
        params["add_constraints"] = _build_total_turnover_constraint(
            objective,
            np.asarray(previous, dtype=np.float64),
            cap_frac,
            budget_val,
            dropped_turnover=dropped_turnover,
        )

    if validated.get("risk_free_rate") and "risk_free_rate" in keys:
        params["risk_free_rate"] = float(validated["risk_free_rate"])
    if previous is not None and "previous_weights" in keys:
        params["previous_weights"] = np.asarray(previous, dtype=np.float64)

    # Cost-aware strictly limited to the 4 objectives whose objective subtracts transaction costs.
    if validated.get("cost_aware") and objective in O.COST_OBJECTIVES and "transaction_costs" in keys:
        hold = eff_cov_ann / float(PER_YEAR[validated.get("frequency", "monthly")])
        params["transaction_costs"] = np.array([cost_bps(validated, a) / 1e4 / max(hold, 1.0) for a in assets])

    if _is_set(validated.get("l1")) and float(validated["l1"]) > 0.0 and "l1_coef" in keys:
        params["l1_coef"] = float(validated["l1"])
    if _is_set(validated.get("l2")) and float(validated["l2"]) > 0.0 and "l2_coef" in keys:
        params["l2_coef"] = float(validated["l2"])

    capped = risk_cap({**validated, "covAnnual": eff_cov_ann})
    if capped and capped[0] in keys:
        params[capped[0]] = capped[1]

    if objective == "risk_budget":
        table = {row["group"]: float(row["share"]) for row in validated.get("budget") or []}
        gs = groups_of(validated)
        if not table:
            names = list(dict.fromkeys(gs.get(a, "Other") for a in assets))
            table = dict.fromkeys(names, 100 / len(names))
        if table:
            counts = {g: sum(1 for a in assets if gs.get(a, "Other") == g) for g in table}
            rb = np.array([table.get(gs.get(a, "Other"), 0.0) / max(counts.get(gs.get(a, "Other"), 1), 1) for a in assets], dtype=np.float64)
            if float(rb.sum()) <= 0.0:
                raise SettingsError(t("No eligible group has a positive risk budget."), ["budget"])
            params["risk_budget"] = rb / float(rb.sum())

    if objective in O.HIERARCHICAL_OBJECTIVES:
        from skfolio import cluster
        from skfolio import distance as D

        params["distance_estimator"] = getattr(D, O.DISTANCES[validated.get("distance", "pearson")][1])()
        clustering = cluster.HierarchicalClustering(
            linkage_method=getattr(cluster.LinkageMethod, validated.get("linkage", "ward").upper()))
        if "seriation_estimator" in keys:
            from skfolio.seriation import HierarchicalSeriation

            params["seriation_estimator"] = HierarchicalSeriation(hierarchical_clustering_estimator=clustering)
        elif "clustering_estimator" in keys:
            params["clustering_estimator"] = clustering
        else:
            params["hierarchical_clustering_estimator"] = clustering
        if objective == "nco":
            from skfolio.optimization import MeanRisk

            params["inner_estimator"] = MeanRisk(prior_estimator=prior(validated, cov_annual=eff_cov_ann, window_obs=window_obs))
            params["outer_estimator"] = MeanRisk(prior_estimator=prior(validated, cov_annual=eff_cov_ann, window_obs=window_obs))

    if "save_problem" in keys:
        params["save_problem"] = True

    return cls(**params)


def bound_flags(weights: pd.Series, settings: dict[str, Any]) -> dict[str, str]:
    cap = settings.get("max_weight")
    upper = float(cap) / 100.0 if _is_set(cap) else None
    gs = groups_of(settings)
    out: dict[str, str] = {}
    group_max = {row["group"]: float(row["max"]) / 100.0 for row in settings.get("group_limits") or [] if _is_set(row.get("max"))}
    group_min = {row["group"]: float(row["min"]) / 100.0 for row in settings.get("group_limits") or [] if _is_set(row.get("min"))}
    totals = weights.groupby(lambda a: gs.get(a, "Other")).sum()
    for asset, value in weights.items():
        group = gs.get(asset)
        total = float(totals.get(group, 0.0))
        if upper is not None and value > upper + EPS:
            out[asset] = "over cap"
        elif group in group_max and total > group_max[group] + EPS:
            out[asset] = "over group"
        elif group in group_min and total < group_min[group] - EPS:
            out[asset] = "under group"
        elif upper is not None and abs(value - upper) <= EPS:
            out[asset] = "cap"
        elif abs(value) <= EPS:
            out[asset] = "zero"
        elif group in group_max and abs(total - group_max[group]) <= EPS:
            out[asset] = "group"
    return out


def fitted_covariance(window: pd.DataFrame, settings: dict[str, Any], model=None, *, cov_annual: float = 252.0) -> np.ndarray:
    if model is not None:
        return np.asarray(model.prior_estimator_.return_distribution_.covariance, dtype=np.float64)
    assets = list(window.columns)
    flat = set(flat_assets(window))
    non_flat = [a for a in assets if a not in flat]
    if not non_flat:
        return np.zeros((len(assets), len(assets)), dtype=np.float64)
    if len(non_flat) == len(assets):
        return np.asarray(prior(settings, cov_annual=cov_annual, window_obs=len(window)).fit(window).return_distribution_.covariance, dtype=np.float64)
    sub_cov = np.asarray(
        prior(settings, cov_annual=cov_annual, window_obs=len(window)).fit(window[non_flat]).return_distribution_.covariance,
        dtype=np.float64,
    )
    cov = np.zeros((len(assets), len(assets)), dtype=np.float64)
    idx = [assets.index(a) for a in non_flat]
    cov[np.ix_(idx, idx)] = sub_cov
    return cov


def risk_shares(weights: pd.Series, window: pd.DataFrame, settings: dict[str, Any], covariance=None, *, cov_annual: float = 252.0) -> pd.Series:
    w = weights.to_numpy(dtype=np.float64)
    if len(w) == 0:
        return pd.Series(dtype=float)
    objective = settings.get("objective", "min_risk")
    measure = settings.get("risk_measure", "variance") if "risk_measure" in O.params_of(O.objective_class(objective)) else "variance"
    if measure in ("variance", "standard_deviation"):
        cov = fitted_covariance(window, settings, cov_annual=cov_annual) if covariance is None else covariance
        part = w * (cov @ w)
    else:
        from skfolio import Portfolio

        beta = float(settings.get("confidence", 95)) / 100
        part = np.asarray(Portfolio(X=window, weights=w, cvar_beta=beta, cdar_beta=beta).contribution(measure=_enum("RiskMeasure", measure.upper()), spacing=1e-4), dtype=np.float64)
    total = float(part.sum())
    if not math.isfinite(total) or abs(total) <= 1e-15:
        return pd.Series(np.zeros(len(w)), index=weights.index, dtype=float)
    return pd.Series(part / total, index=weights.index, dtype=float)


def _solver_failures():
    """Audited skfolio 1.15.15 + CVXPY exception capture table."""
    import cvxpy
    from skfolio.exceptions import (
        ConvexOptimizationError,
        NonPositiveVarianceError,
        OptimizationError,
        SolverError,
    )

    return (
        ConvexOptimizationError,
        OptimizationError,
        SolverError,
        NonPositiveVarianceError,
        cvxpy.error.SolverError,
        cvxpy.error.DCPError,
        RuntimeError,
        np.linalg.LinAlgError,
        ValueError,
    )


def flat_assets(window: pd.DataFrame) -> list[str]:
    """Identify columns whose returns have zero variance over the lookback window (e.g. cash-holding strategy)."""
    out: list[str] = []
    for name in window.columns:
        vals = window[name].to_numpy(dtype=np.float64)
        finite = vals[np.isfinite(vals)]
        if len(finite) < 2 or float(np.std(finite, ddof=0)) <= 1e-15:
            out.append(str(name))
    return out


def pre_strip_window(
    window: pd.DataFrame,
    *,
    delisted_assets: set[str] | None = None,
    stale_assets: set[str] | None = None,
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    """Strip delisted, >= 20d stale, and NaN-corrupt columns BEFORE covariance/Ledoit-Wolf.

    Zero-variance / flat-return strategies (e.g. sitting in cash during the lookback window)
    are RETAINED in the active pool rather than kicked out.
    Returns ``(active_window, dropped_records)`` where each dropped item has ``{"asset", "reason"}``.
    """
    dropped: list[dict[str, str]] = []
    keep_cols: list[str] = []
    delisted_set = delisted_assets or set()
    stale_set = stale_assets or set()

    for col in window.columns:
        name = str(col)
        if name in delisted_set:
            dropped.append({"asset": name, "reason": "delisted"})
            continue
        if name in stale_set:
            dropped.append({"asset": name, "reason": "stale"})
            continue
        vals = window[col].to_numpy(dtype=np.float64)
        if len(vals) < 2 or np.isnan(vals).any():
            # If the column has trailing NaNs or missing observations in the fit window, exclude it.
            dropped.append({"asset": name, "reason": "missing_data"})
            continue
        keep_cols.append(name)

    return window[keep_cols], dropped


def fit_period(
    window: pd.DataFrame,
    settings: dict[str, Any],
    previous: np.ndarray | None = None,
    benchmark: pd.Series | None = None,
    *,
    cov_annual: float | None = None,
    delisted_assets: set[str] | None = None,
    stale_assets: set[str] | None = None,
    locked: pd.Series | None = None,
) -> dict[str, Any]:
    """Fit one allocation period with zero-variance/delisted/stale pre-stripping and exact total turnover."""
    settings = validate_settings(settings)
    everyone = [str(c) for c in window.columns]
    eff_cov_ann = float(cov_annual or settings.get("covAnnual") or settings.get("annualization") or 252.0)

    # Pre-strip delisted, stale >= 20d, missing, and zero-variance columns BEFORE Ledoit-Wolf / skfolio!
    active_window, dropped = pre_strip_window(
        window,
        delisted_assets=delisted_assets,
        stale_assets=stale_assets,
    )
    assets = [str(c) for c in active_window.columns]

    started = time.perf_counter()
    if not assets:
        zeros = pd.Series(0.0, index=everyone, dtype=float)
        return {
            "weights": zeros,
            "riskShare": zeros.copy(),
            "status": "no_active_assets",
            "note": t("All pool assets were zero-variance, delisted, or stale on this window."),
            "bound": {a: "zero" for a in everyone},
            "seconds": time.perf_counter() - started,
            "used": [],
            "dropped": dropped,
        }

    fixed = locked if locked is not None else pd.Series(dtype=float)
    residual, scale = residual_limits(settings, fixed)
    net_frac = (float(settings["net"]) if _is_set(settings.get("net")) else 100.0) / 100.0
    short_frac = (float(settings["short_cap"]) if _is_set(settings.get("short_cap")) else 0.0) / 100.0

    # Explicit 0% target net exposure (100% cash) when long-only or unit-budget method scaled to 0.
    if (scale <= EPS and not O.SPEC["methods"][settings["objective"]]["net"]) or (
        abs(net_frac) <= EPS and short_frac <= EPS and fixed.empty
    ):
        zeros = pd.Series(0.0, index=everyone, dtype=float)
        zeros.loc[fixed.index] = fixed
        check_target(zeros, settings, assets, previous)
        cov = fitted_covariance(active_window, settings, cov_annual=eff_cov_ann)
        return {
            "weights": zeros,
            "riskShare": pd.Series(0.0, index=everyone, dtype=float),
            "status": "optimal",
            "note": t("100% held in cash."),
            "seconds": time.perf_counter() - started,
            "bound": bound_flags(zeros, settings),
            "used": assets,
            "dropped": dropped,
            "covariance": cov,
        }

    check_feasible(residual, assets)
    prev_active = None
    dropped_to = 0.0
    if previous is not None:
        prev = pd.Series(previous, index=everyone)
        prev_active = prev.loc[assets].to_numpy() / scale
        dropped_to = float(prev.drop([*assets, *fixed.index]).abs().sum()) / (2 * scale)

    status, note = "optimal", ""
    y: dict[str, Any] = {}
    if needs_benchmark(settings):
        if benchmark is None:
            raise SettingsError("This setting tracks a benchmark; set one.", ["benchmark"])
        aligned = benchmark.reindex(active_window.index)
        if aligned.isna().any():
            raise SettingsError("The benchmark has no price on some days of the tracking window.", ["benchmark"])
        y = {"y": aligned}

    flat_cols = set(flat_assets(active_window))
    non_flat_assets = [a for a in assets if a not in flat_cols]
    objective = settings["objective"]

    # If ALL active columns are zero-variance (e.g. every strategy sat in cash during lookback),
    # avoid covariance/correlation singular failures and assign equal weights scaled to target net.
    if not non_flat_assets:
        target_sum = (_effective_budget(residual) * scale) if O.SPEC["methods"][objective]["net"] else scale
        weights = pd.Series(target_sum / len(assets), index=assets, dtype=float)
        covariance = np.zeros((len(assets), len(assets)), dtype=np.float64)
        r_shares = pd.Series(0.0, index=assets, dtype=float)
        full_weights = weights.reindex(everyone).fillna(0.0)
        full_weights.loc[fixed.index] = fixed
        check_target(full_weights, settings, assets, previous)
        return {
            "weights": full_weights,
            "riskShare": r_shares.reindex(everyone).fillna(0.0),
            "status": "optimal",
            "note": t("All active assets had zero variance over the lookback window; assigned equal weights."),
            "seconds": time.perf_counter() - started,
            "bound": bound_flags(full_weights, settings),
            "used": assets,
            "dropped": dropped,
            "covariance": covariance,
        }

    # Risk/correlation-based methods cannot compute inverse-std or Pearson correlation on zero-variance columns.
    # Retain flat strategies in ``used`` (never kick them out into ``dropped``), fit the estimator on non-flat
    # columns (holding flat columns at max(0, min_weight) if min_weight > 0, else 0.0), and embed covariance.
    _NEEDS_POSITIVE_VAR = {
        "inverse_volatility",
        "risk_parity",
        "risk_budget",
        "hrp",
        "herc",
        "nco",
        "schur",
        "max_diversification",
    }
    covariance = None
    if flat_cols and objective in _NEEDS_POSITIVE_VAR:
        min_w_flat = (
            max(0.0, float(settings["min_weight"]) / 100.0)
            if _is_set(settings.get("min_weight"))
            else 0.0
        )
        flat_fixed = pd.Series(min_w_flat, index=[a for a in assets if a in flat_cols], dtype=float)
        combined_fixed = pd.concat([fixed, flat_fixed]) if not fixed.empty else flat_fixed
        sub_res, sub_scale = residual_limits(settings, combined_fixed)
        if sub_scale <= EPS and not O.SPEC["methods"][objective]["net"]:
            sub_w = pd.Series(0.0, index=non_flat_assets, dtype=float)
        else:
            check_feasible(sub_res, non_flat_assets)
            sub_prev = None
            sub_dropped_to = 0.0
            if previous is not None:
                prev = pd.Series(previous, index=everyone)
                sub_prev = prev.loc[non_flat_assets].to_numpy() / max(sub_scale, 1e-12)
                sub_dropped_to = float(prev.drop([*non_flat_assets, *combined_fixed.index]).abs().sum()) / (2 * max(sub_scale, 1e-12))
            sub_model = estimator(
                sub_res,
                non_flat_assets,
                previous=sub_prev,
                benchmark=benchmark,
                cov_annual=eff_cov_ann,
                window_obs=len(active_window),
                dropped_turnover=sub_dropped_to,
            )
            try:
                sub_model.fit(active_window[non_flat_assets], **y)
                sub_w = pd.Series(np.asarray(sub_model.weights_, dtype=np.float64) * sub_scale, index=non_flat_assets, dtype=float)
                if not np.isfinite(sub_w).all():
                    raise RuntimeError("non-finite weights")
            except _solver_failures() as error:
                if "infeasible" in str(error).lower():
                    raise SettingsError(t("No feasible allocation under the requested limits ({field}).",
                                          field=str(error)), ["constraints"]) from error
                raise ValueError(t("Allocation solver failed. {reason}", reason=str(error))) from error
        weights = pd.Series(0.0, index=assets, dtype=float)
        weights.loc[non_flat_assets] = sub_w
        weights.loc[flat_fixed.index] = flat_fixed
        covariance = fitted_covariance(active_window, settings, cov_annual=eff_cov_ann)
        r_shares = risk_shares(weights, active_window, settings, covariance, cov_annual=eff_cov_ann)
        full_weights = weights.reindex(everyone).fillna(0.0)
        full_weights.loc[fixed.index] = fixed
        check_target(full_weights, settings, assets, previous)
        return {
            "weights": full_weights,
            "riskShare": r_shares.reindex(everyone).fillna(0.0),
            "status": status,
            "note": note,
            "seconds": time.perf_counter() - started,
            "bound": bound_flags(full_weights, settings),
            "used": assets,
            "dropped": dropped,
            "covariance": covariance,
        }

    model = estimator(
        residual,
        assets,
        previous=prev_active,
        benchmark=benchmark,
        cov_annual=eff_cov_ann,
        window_obs=len(active_window),
        dropped_turnover=dropped_to,
    )
    try:
        model.fit(active_window, **y)
        weights = pd.Series(np.asarray(model.weights_, dtype=np.float64), index=assets, dtype=float)
        text = model.problem_.status if settings["objective"] in O.CONVEX_OBJECTIVES else ""
        if text == "optimal_inaccurate":
            status, note = "inaccurate", "solved to reduced solver accuracy"
        elif text and "optimal" not in text:
            raise RuntimeError(text)
        if not np.isfinite(weights).all():
            raise RuntimeError("non-finite weights")
        if "prior_estimator" in O.params_of(type(model)):
            covariance = fitted_covariance(active_window, settings, model, cov_annual=eff_cov_ann)
    except _solver_failures() as error:
        if "infeasible" in str(error).lower():
            raise SettingsError(t("No feasible allocation under the requested limits ({field}).",
                                  field=str(error)), ["constraints"]) from error
        raise ValueError(t("Allocation solver failed. {reason}", reason=str(error))) from error

    weights *= scale
    r_shares = risk_shares(weights, active_window, settings, covariance, cov_annual=eff_cov_ann)
    full_weights = weights.reindex(everyone).fillna(0.0)
    full_weights.loc[fixed.index] = fixed
    check_target(full_weights, settings, assets, previous)
    full_shares = r_shares.reindex(everyone).fillna(0.0)
    if covariance is None:
        covariance = fitted_covariance(active_window, settings, cov_annual=eff_cov_ann)
    return {
        "weights": full_weights,
        "riskShare": full_shares,
        "status": status,
        "note": note,
        "seconds": time.perf_counter() - started,
        "bound": bound_flags(full_weights, settings),
        "used": assets,
        "dropped": dropped,
        "covariance": covariance,
    }


def fit_free_function(
    window: pd.DataFrame,
    weights_fn,
    previous: np.ndarray | None = None,
    *,
    ctx: AllocationContext | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke a free user function ``weights(returns_window, prev_weights, ctx=None) -> pd.Series``."""
    started = time.perf_counter()
    assets = list(window.columns)
    prev_series = (
        pd.Series(np.asarray(previous, dtype=np.float64), index=assets, dtype=float)
        if previous is not None
        else pd.Series(0.0, index=assets, dtype=float)
    )
    if window.empty or len(window) < 2 or window.isna().any().any():
        raise SettingsError(t("The weights function has no usable observations."), ["pool"])
    sig = inspect.signature(weights_fn)
    params = list(sig.parameters.values())
    accepts_ctx = len(params) >= 3 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    raw = weights_fn(window.copy(), prev_series.copy(), ctx) if accepts_ctx else weights_fn(window.copy(), prev_series.copy())
    if isinstance(raw, (dict, pd.Series)) and set(raw.keys()) - set(assets):
        raise ValueError(t("The weights function returned unknown or ineligible assets."))
    if isinstance(raw, pd.Series):
        w = raw.reindex(assets).astype(float)
    elif isinstance(raw, dict):
        w = pd.Series([float(raw.get(a, 0.0)) for a in assets], index=assets, dtype=float)
    else:
        arr = np.asarray(raw, dtype=np.float64)
        if len(arr) != len(assets):
            raise ValueError(f"weights() returned length {len(arr)}, expected {len(assets)}.")
        w = pd.Series(arr, index=assets, dtype=float)
    if not np.isfinite(w).all():
        raise ValueError("weights() returned NaN or infinite weights.")
    cfg = settings or {"objective": "min_risk", "covariance": "ledoit_wolf"}
    if ctx is None:
        check_target(w, cfg, assets, previous)
    flat = set(flat_assets(window))
    non_flat = [a for a in assets if a not in flat]
    if not non_flat:
        covariance = np.zeros((len(assets), len(assets)), dtype=np.float64)
        r_shares = pd.Series(0.0, index=assets, dtype=float)
    elif len(non_flat) == len(assets):
        covariance = fitted_covariance(window, cfg, cov_annual=float(cfg.get("covAnnual", 252)))
        r_shares = risk_shares(w, window, cfg, covariance)
    else:
        sub_cov = fitted_covariance(window[non_flat], cfg, cov_annual=float(cfg.get("covAnnual", 252)))
        covariance = np.zeros((len(assets), len(assets)), dtype=np.float64)
        idx = [assets.index(a) for a in non_flat]
        covariance[np.ix_(idx, idx)] = sub_cov
        r_shares = risk_shares(w, window, cfg, covariance)
    return {
        "weights": w,
        "riskShare": r_shares,
        "covariance": covariance,
        "status": "optimal",
        "note": "",
        "seconds": time.perf_counter() - started,
        "bound": bound_flags(w, cfg),
        "used": assets,
        "dropped": [],
    }


def fit_custom(window: pd.DataFrame, est, previous=None, settings=None, benchmark=None) -> dict[str, Any]:
    """Fit a custom skfolio ``BaseOptimization`` / ``Pipeline`` estimator."""
    started = time.perf_counter()
    assets = list(window.columns)
    from sklearn.base import clone

    model = clone(est)
    y = {}
    from skfolio.optimization import BenchmarkTracker

    last = model.steps[-1][1] if hasattr(model, "steps") else model
    if isinstance(last, BenchmarkTracker) or getattr(last, "max_tracking_error", None) is not None:
        if benchmark is None:
            raise SettingsError("Custom estimator tracks a benchmark; set one.", ["benchmark"])
        y = {"y": benchmark.reindex(window.index)}
    model.fit(window, **y)
    w = pd.Series(np.asarray(model.weights_, dtype=np.float64), index=assets, dtype=float)
    cfg = settings or {"objective": "min_risk", "covariance": "ledoit_wolf"}
    return {
        "weights": w,
        "riskShare": risk_shares(w, window, cfg),
        "status": "optimal",
        "note": "",
        "seconds": time.perf_counter() - started,
        "bound": bound_flags(w, cfg),
        "used": assets,
        "dropped": [],
    }
