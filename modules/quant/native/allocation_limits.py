"""Common settings, units and whole-portfolio feasibility checks."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from . import allocation_options as O
from .allocation_holdings import groups_of
from .i18n import t

EPS = 1e-6
PER_YEAR = {"daily": 252, "weekly": 52, "monthly": 12, "quarterly": 4, "yearly": 1}


class SettingsError(ValueError):
    """Field-level validation error carrying ``fields`` for `invalid_input` rejection."""

    def __init__(self, message: str, fields: list[str] | tuple[str, ...]):
        super().__init__(message)
        self.fields = list(fields)


def needs_benchmark(settings: dict[str, Any]) -> bool:
    return settings.get("objective") == "benchmark_tracking" or settings.get("max_tracking") not in (None, "")


def _is_set(val) -> bool:
    return val is not None and val != "" and not (isinstance(val, list) and not val)


def _to_float(val: Any, field_name: str) -> float:
    if isinstance(val, bool):
        raise SettingsError(f"{field_name} must be a number.", [field_name])
    try:
        out = float(val)
    except (TypeError, ValueError):
        raise SettingsError(f"{field_name} must be a number.", [field_name]) from None
    if not math.isfinite(out):
        raise SettingsError(f"{field_name} must be a finite number.", [field_name])
    return out


DEFAULTS = {
    **O.SPEC["defaults"],
    "borrow_pct": 0.3,
    "margin_interest_pct": 6.0,
    "include_funding": True,
}
SHARED = {"currency", "pool", "costs", "lookback", "frequency", "align", "benchmark",
          "risk_free", "risk_free_pct", "capital", "net", "include_funding"}
LIMITS = {"long_cap", "short_cap", "borrow_pct", "margin_interest_pct", "net", "max_weight", "min_weight", "max_turnover", "group_limits"}
METHOD_FIELDS = {
    "assetBounds": ("min_weight", "max_weight"), "groupBounds": ("group_limits",),
    "maxTurnover": ("max_turnover",), "net": ("net", "margin_interest_pct"),
    "short": ("short_cap", "long_cap", "borrow_pct", "margin_interest_pct"),
    "riskCaps": ("risk_cap", "risk_cap_measure"), "confidence": ("confidence",),
    "returns": ("expected_returns",), "minReturn": ("min_return",), "regularization": ("l1", "l2"),
    "tree": ("distance", "linkage"), "budget": ("budget",), "riskAversion": ("risk_aversion",),
    "tracking": ("max_tracking",), "measure": ("risk_measure",), "costAware": ("cost_aware",),
    "covariance": ("covariance", "ew_half_life"),
}


def method_fields(objective):
    caps = O.SPEC["methods"][objective]
    return SHARED | {"objective"} | {k for flag, fields in METHOD_FIELDS.items() if caps[flag] for k in fields}


def group_costs(params, pool):
    defaults = {r["group"]: r["bps"] for r in DEFAULTS["costs"]}
    overrides = {r["group"]: _to_float(r["bps"], "costs") for r in params.get("costs") or []}
    return [{"group": g, "bps": overrides.get(g, defaults.get(g, defaults["Other"]))}
            for g in dict.fromkeys(r.get("group") or "Other" for r in pool)]


def resolve(settings, *, code=False):
    """Expand active defaults once. Method-specific options never become editable code settings."""
    out = validate_settings(settings)
    fields = SHARED | LIMITS if code else method_fields(out["objective"])
    defaults = {k: DEFAULTS[k] for k in DEFAULTS if k in fields and k != "costs"}
    out = {**defaults, **out}
    if "borrow_pct" in fields:
        short_cap_val = float(out["short_cap"]) if _is_set(out.get("short_cap")) else 0.0
        if not _is_set(settings.get("borrow_pct")):
            out["borrow_pct"] = 0.3 if short_cap_val > 0.0 else 0.0
        elif short_cap_val <= 0.0:
            out["borrow_pct"] = 0.0
    if "margin_interest_pct" in fields and not code:
        long_cap_val = float(out["long_cap"]) if _is_set(out.get("long_cap")) else 100.0
        net_val = float(out["net"]) if _is_set(out.get("net")) else 100.0
        leveraged = long_cap_val > 100.0 or net_val > 100.0
        if not _is_set(settings.get("margin_interest_pct")):
            out["margin_interest_pct"] = 6.0 if leveraged else 0.0
        elif not leveraged:
            out["margin_interest_pct"] = 0.0
    if code:
        out.pop("objective")
    pool = out["pool"]
    if pool:
        if not code and out["objective"] == "risk_budget" and out["budget"]:
            if {r["group"] for r in out["budget"]} != {r.get("group") or "Other" for r in pool}:
                raise SettingsError(t("Provide one risk budget for every group in the pool."), ["budget"])
        out["costs"] = group_costs(out, pool)
        if not code and out["objective"] == "risk_budget" and not out["budget"]:
            groups = list(dict.fromkeys(r.get("group") or "Other" for r in pool))
            out["budget"] = [{"group": g, "share": 100 / len(groups)} for g in groups]
    return out


def validate_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Validate allocation settings against the 14-method capability matrix and 42-field closure."""
    out = {k: v for k, v in settings.items() if v is not None}
    for field in ("costs", "budget", "pool", "group_limits"):
        rows = out.get(field, [])
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise SettingsError(t("Expected a table for {field}.", field=field), [field])
        if field != "pool":
            names = [r.get("group") for r in rows]
            if any(not isinstance(g, str) or not g.strip() for g in names) or len(set(names)) != len(names):
                raise SettingsError(t("Provide one row per group in {field}.", field=field), [field])
    for row in out.get("costs", []):
        if not 0 <= _to_float(row.get("bps"), "costs") <= 500:
            raise SettingsError(t("Trading fees must be between 0 and 500 bps."), ["costs"])
    if "cost_aware" in out and type(out["cost_aware"]) is not bool:
        raise SettingsError(t("Cost-aware must be enabled or disabled."), ["cost_aware"])
    if "include_funding" in out and type(out["include_funding"]) is not bool:
        raise SettingsError(t("Include perpetual funding must be enabled or disabled."), ["include_funding"])
    if out.get("risk_free", "zero") not in ("tbill", "zero", "fixed"):
        raise SettingsError(t("Choose a valid risk-free rate."), ["risk_free"])
    if out.get("align", "auto") not in ("auto", "weekly", "monthly", "common"):
        raise SettingsError(t("Choose a valid observation frequency."), ["align"])
    if out.get("lookback") == "":
        out.pop("lookback")

    for field in ("objective", "frequency", "risk_measure", "covariance", "currency", "align", "risk_free"):
        if field in out and (not isinstance(out[field], str) or not out[field].strip()):
            raise SettingsError(t("Enter a value for {field}.", field=field), [field])
    for dropped in sorted(O.DROPPED_FIELDS):
        if dropped in out and out[dropped] not in (None, "", False, [], {}):
            raise SettingsError(f"Legacy field '{dropped}' has been removed from Allocation.", [dropped])

    for row in out.get("group_limits") or []:
        if isinstance(row, dict) and _is_set(row.get("count")):
            raise SettingsError("group_limits.count (integer cardinality) has been removed.", ["group_limits"])
    for row in out.get("pool") or []:
        if isinstance(row, dict) and _is_set(row.get("proxy")):
            raise SettingsError("pool.proxy has been removed.", ["pool"])

    objective = out.get("objective", DEFAULTS["objective"])
    if objective not in O.OBJECTIVES:
        raise SettingsError(f"Unknown allocation objective '{objective}'.", ["objective"])
    out["objective"] = objective
    caps = O.SPEC["methods"][objective]
    if not caps["covariance"] and out.get("covariance", DEFAULTS["covariance"]) != DEFAULTS["covariance"]:
        raise SettingsError(t("This method does not use a covariance estimator."), ["covariance"])
    if not caps["assetBounds"] and any(_is_set(out.get(k)) for k in ("min_weight", "max_weight")):
        raise SettingsError(t("This method does not support individual weight limits."), ["min_weight", "max_weight"])
    if not caps["groupBounds"] and _is_set(out.get("group_limits")):
        raise SettingsError(t("This method does not support group limits."), ["group_limits"])
    if not caps["short"] and _is_set(out.get("long_cap")) and _to_float(out["long_cap"], "long_cap") != 100:
        raise SettingsError(t("This method does not support a long exposure limit."), ["long_cap"])

    # 2. Frequency & covariance estimator checks.
    freq = out.get("frequency", "monthly")
    if freq not in PER_YEAR:
        raise SettingsError(f"Unsupported rebalance frequency '{freq}'.", ["frequency"])

    cov_id = out.get("covariance", "ledoit_wolf")
    if _is_set(cov_id) and cov_id not in O.COVARIANCES:
        raise SettingsError(f"Unknown covariance estimator '{cov_id}'.", ["covariance"])

    # 3. Numeric bounds on core scalars & limits.
    if _is_set(out.get("lookback")):
        lb = _to_float(out["lookback"], "lookback")
        if not lb.is_integer() or not 20 <= lb <= 2520:
            raise SettingsError(t("Lookback must be 20 to 2520 whole trading days."), ["lookback"])
        out["lookback"] = int(lb)
    if _is_set(out.get("capital")):
        if _to_float(out["capital"], "capital") < 0.0:
            raise SettingsError("capital must be non-negative.", ["capital"])
    if _is_set(out.get("risk_free_pct")):
        rfp = _to_float(out["risk_free_pct"], "risk_free_pct")
        if not (-5.0 <= rfp <= 50.0):
            raise SettingsError("risk_free_pct must be between -5 and 50.", ["risk_free_pct"])

    min_w = _to_float(out["min_weight"], "min_weight") if _is_set(out.get("min_weight")) else None
    max_w = _to_float(out["max_weight"], "max_weight") if _is_set(out.get("max_weight")) else None
    if min_w is not None and min_w < 0 and not caps["short"]:
        raise SettingsError(t("This method does not support short positions."), ["min_weight"])
    if min_w is not None and max_w is not None and min_w > max_w:
        raise SettingsError("min_weight cannot exceed max_weight.", ["min_weight", "max_weight"])

    for row in out.get("group_limits") or []:
        if not isinstance(row, dict):
            raise SettingsError("group_limits rows must be objects.", ["group_limits"])
        g_min = _to_float(row["min"], "group_limits") if _is_set(row.get("min")) else None
        g_max = _to_float(row["max"], "group_limits") if _is_set(row.get("max")) else None
        if g_min is not None and g_max is not None and g_min > g_max:
            raise SettingsError("group_limits min cannot exceed max.", ["group_limits"])

    # 4. Short / long / net exposure capability enforcement.
    short = _to_float(out["short_cap"], "short_cap") if _is_set(out.get("short_cap")) else 0.0
    if short < 0.0:
        raise SettingsError("short_cap must be non-negative.", ["short_cap"])
    if short > 0.0 and not caps["short"]:
        raise SettingsError(f"Objective '{objective}' does not support short_cap.", ["short_cap"])

    if _is_set(out.get("borrow_pct")):
        bp = _to_float(out["borrow_pct"], "borrow_pct")
        if not (0.0 <= bp <= 100.0):
            raise SettingsError(t("Short borrow rate must be between 0 and 100%."), ["borrow_pct"])
        out["borrow_pct"] = bp

    if _is_set(out.get("margin_interest_pct")):
        mi = _to_float(out["margin_interest_pct"], "margin_interest_pct")
        if not (0.0 <= mi <= 100.0):
            raise SettingsError(t("Margin interest rate must be between 0 and 100%."), ["margin_interest_pct"])
        out["margin_interest_pct"] = mi

    if _is_set(out.get("long_cap")):
        long_cap_val = _to_float(out["long_cap"], "long_cap")
        if long_cap_val < 0.0:
            raise SettingsError("long_cap must be non-negative.", ["long_cap"])

    net = _to_float(out["net"], "net") if _is_set(out.get("net")) else 100.0
    if not caps["net"]:
        if net < -EPS or net > 100.0 + EPS:
            raise SettingsError(f"Objective '{objective}' only supports net exposure between 0% and 100% (remainder held in cash).", ["net"])

    # 5. max_turnover capability + budget == 0 guard for homogeneous objectives.
    max_to_key = (
        "max_turnover"
        if _is_set(out.get("max_turnover"))
        else ("maxTurnover" if _is_set(out.get("maxTurnover")) else None)
    )
    if max_to_key is not None:
        to_val = _to_float(out[max_to_key], max_to_key)
        if to_val < 0.0:
            raise SettingsError(f"{max_to_key} must be non-negative.", [max_to_key])
        if not caps["maxTurnover"]:
            raise SettingsError(
                f"Objective '{objective}' does not support portfolio max_turnover constraints.",
                [max_to_key],
            )
        effective_budget = (net / 100.0) if short > 0.0 or abs(net - 100.0) > 1e-9 else 1.0
        if caps["homogeneous"] and effective_budget <= 1e-12:
            raise SettingsError(
                f"Homogeneous objective '{objective}' cannot enforce max_turnover when net exposure is 0% (budget=0).",
                [max_to_key, "net"],
            )

    # 6. min_return strictly restricted to min_risk.
    if _is_set(out.get("min_return")):
        _to_float(out["min_return"], "min_return")
        if not caps["minReturn"]:
            raise SettingsError(t("This method does not support a minimum return."), ["min_return"])

    # 7. confidence -> cvar_beta / cdar_beta; explicitly rejected on BenchmarkTracker and non-confidence methods.
    if "confidence" in out and _is_set(out.get("confidence")):
        conf_val = _to_float(out["confidence"], "confidence")
        if not (50.0 <= conf_val <= 99.9):
            raise SettingsError("confidence must be between 50 and 99.9.", ["confidence"])
        if objective == "benchmark_tracking" or not caps["confidence"]:
            raise SettingsError(
                f"Objective '{objective}' does not support confidence (cvar_beta / cdar_beta).",
                ["confidence"],
            )

    # 8. cost_aware strictly restricted to 4 objectives (max_ratio, max_utility, max_return, max_diversification).
    cost_aware = bool(out.get("cost_aware"))
    if cost_aware and not caps["costAware"]:
        raise SettingsError(
            f"Objective '{objective}' does not support cost_aware optimization (only {', '.join(O.COST_OBJECTIVES)} do).",
            ["cost_aware"],
        )

    # 9. risk_aversion strictly restricted to max_utility.
    if "risk_aversion" in out and _is_set(out.get("risk_aversion")):
        ra = _to_float(out["risk_aversion"], "risk_aversion")
        if not 0.01 <= ra <= 100:
            raise SettingsError("risk_aversion must be between 0.01 and 100.", ["risk_aversion"])
        if not caps["riskAversion"] and abs(ra - 1.0) > 1e-12:
            raise SettingsError("risk_aversion is only supported for max_utility.", ["risk_aversion"])

    # 10. ew_half_life validation.
    if "ew_half_life" in out and _is_set(out.get("ew_half_life")):
        hl = _to_float(out["ew_half_life"], "ew_half_life")
        if not 2 <= hl <= 500:
            raise SettingsError("ew_half_life must be between 2 and 500 trading days.", ["ew_half_life"])

    # 11. Regularization (l1 / l2).
    for reg_key in ("l1", "l2"):
        if reg_key in out and _is_set(out.get(reg_key)):
            reg_val = _to_float(out[reg_key], reg_key)
            if reg_val < 0.0:
                raise SettingsError(f"{reg_key} must be non-negative.", [reg_key])
            if reg_val > 0.0 and not caps["regularization"]:
                raise SettingsError(f"Objective '{objective}' does not support {reg_key} regularization.", [reg_key])

    # 12. Tracking error cap.
    if _is_set(out.get("max_tracking")):
        mt = _to_float(out["max_tracking"], "max_tracking")
        if mt <= 0.0:
            raise SettingsError("max_tracking must be positive.", ["max_tracking"])
        if not caps["tracking"]:
            raise SettingsError(f"Objective '{objective}' does not support max_tracking.", ["max_tracking"])

    # 13. Risk cap & risk cap measure.
    if _is_set(out.get("risk_cap_measure")):
        rcm = str(out["risk_cap_measure"])
        if rcm not in O.RISK_CAP_MEASURES:
            raise SettingsError(f"Unknown risk_cap_measure '{rcm}'.", ["risk_cap_measure"])
    if _is_set(out.get("risk_cap")):
        rc_val = _to_float(out["risk_cap"], "risk_cap")
        if rc_val <= 0.0:
            raise SettingsError("risk_cap must be positive.", ["risk_cap"])
        rcm = str(out.get("risk_cap_measure") or "cvar")
        if rcm not in caps["riskCaps"]:
            raise SettingsError(
                f"Objective '{objective}' does not support risk_cap with measure '{rcm}'.",
                ["risk_cap", "risk_cap_measure"],
            )

    # 14. Group risk budget (risk_budget only).
    if _is_set(out.get("budget")):
        if not caps["budget"]:
            raise SettingsError(f"Objective '{objective}' does not support risk budget shares.", ["budget"])
        if not isinstance(out["budget"], list):
            raise SettingsError("budget must be a list of {group, share} rows.", ["budget"])
        total_share = 0.0
        for row in out["budget"]:
            if not isinstance(row, dict) or not row.get("group"):
                raise SettingsError("Each budget row must specify a group and numeric share.", ["budget"])
            share = _to_float(row.get("share"), "budget")
            if share < 0.0:
                raise SettingsError("budget shares must be non-negative.", ["budget"])
            total_share += share
        if abs(total_share - 100) > 1e-6:
            raise SettingsError("budget shares must sum to 100%.", ["budget"])

    # 15. Expected returns estimator.
    if _is_set(out.get("expected_returns")):
        er = str(out["expected_returns"])
        if er not in O.EXPECTED_RETURNS:
            raise SettingsError(f"Unknown expected_returns estimator '{er}'.", ["expected_returns"])
        if er != "historical" and not caps["returns"]:
            raise SettingsError(f"Objective '{objective}' does not support expected_returns='{er}'.", ["expected_returns"])

    # 16. Risk measure.
    if _is_set(out.get("risk_measure")):
        rm = str(out["risk_measure"])
        if rm not in O.SPEC["riskMeasures"]:
            raise SettingsError(f"Unknown risk_measure '{rm}'.", ["risk_measure"])
        if rm != "variance" and not caps["measure"]:
            raise SettingsError(f"Objective '{objective}' does not support risk_measure='{rm}'.", ["risk_measure"])

    # 17. Hierarchical distance & linkage.
    if _is_set(out.get("distance")):
        dist = str(out["distance"])
        if dist not in O.DISTANCES:
            raise SettingsError(f"Unknown distance metric '{dist}'.", ["distance"])
        if dist != "pearson" and not caps["tree"]:
            raise SettingsError(f"Objective '{objective}' does not support distance='{dist}'.", ["distance"])
    if _is_set(out.get("linkage")):
        link = str(out["linkage"])
        if link not in O.LINKAGES:
            raise SettingsError(f"Unknown linkage method '{link}'.", ["linkage"])
        if link != "ward" and not caps["tree"]:
            raise SettingsError(f"Objective '{objective}' does not support linkage='{link}'.", ["linkage"])

    return out



def turnover_limit(settings):
    if _is_set(settings.get("max_turnover")):
        return float(settings["max_turnover"]) / 100
    if _is_set(settings.get("maxTurnover")):
        return float(settings["maxTurnover"])
    return None


def _infeasible(field):
    raise SettingsError(t("No feasible allocation under the requested limits ({field}).", field=field), [field])


def check_feasible(settings, assets):
    net = float(settings.get("net", 100))
    if net > float(settings.get("long_cap", 100)) + EPS or net < -float(settings.get("short_cap", 0)) - EPS:
        _infeasible("net")
    for field, sign in (("max_weight", 1), ("min_weight", -1)):
        if _is_set(settings.get(field)) and sign * (len(assets) * float(settings[field]) - net) < -EPS:
            _infeasible(field)


def check_target(weights: pd.Series, settings, active, previous=None):
    """Verify solver and code output after reinserting locked and liquidated names.

    Holding cash is allowed: ``sum(w) <= net`` (with ``short_cap == 0`` requiring ``sum(w) >= 0``;
    with ``short_cap > 0`` requiring ``sum(w) >= -short_cap``).
    """
    if not np.isfinite(weights).all():
        raise ValueError(t("Allocation returned non-finite weights."))
    net = (float(settings["net"]) if _is_set(settings.get("net")) else 100.0) / 100
    short_cap_val = (float(settings["short_cap"]) if _is_set(settings.get("short_cap")) else 0.0) / 100
    w_sum = float(weights.sum())
    if w_sum > net + EPS:
        _infeasible("net")
    min_allowed_net = -short_cap_val if short_cap_val > EPS else min(0.0, net)
    if w_sum < min_allowed_net - EPS:
        _infeasible("net")
    for field, sign in (("long_cap", 1), ("short_cap", -1)):
        default_cap = 100.0 if sign == 1 else 0.0
        cap = (float(settings[field]) if _is_set(settings.get(field)) else default_cap) / 100
        if (weights * sign).clip(lower=0).sum() > cap + EPS:
            _infeasible(field)

    def verify(value, limits, suffix):
        for key, sign in (("min", -1), ("max", 1)):
            bound = limits.get(key + suffix)
            if _is_set(bound) and sign * (value - float(bound) / 100) > EPS:
                _infeasible(key + suffix if suffix else "group_limits")

    for name in active:
        verify(weights[name], settings, "_weight")
    groups = groups_of(settings)
    for row in settings.get("group_limits") or []:
        verify(sum(v for a, v in weights.items() if groups.get(a) == row["group"]), row, "")
    cap = turnover_limit(settings)
    if cap is not None and previous is not None and np.abs(weights.to_numpy() - previous).sum() / 2 > cap + EPS:
        _infeasible("max_turnover")


def residual_limits(settings, locked: pd.Series):
    """Subtract the fixed book and handle cash holding (net < 100%).

    Unit-budget solvers operate on fractions of the remaining net and are scaled proportionally,
    leaving ``1 - net/100`` in cash.
    """
    net_raw = float(settings["net"]) if _is_set(settings.get("net")) else 100.0
    custom = O.SPEC["methods"][settings["objective"]]["net"]
    if locked.empty and (custom or abs(net_raw - 100.0) <= 1e-9):
        return settings, 1.0
    out = dict(settings)
    locked_long = 100.0 * float(locked.clip(lower=0).sum()) if not locked.empty else 0.0
    locked_short = 100.0 * float((-locked.clip(upper=0)).sum()) if not locked.empty else 0.0
    locked_net = 100.0 * float(locked.sum()) if not locked.empty else 0.0
    long = (float(out["long_cap"]) if _is_set(out.get("long_cap")) else 100.0) - locked_long
    short = (float(out["short_cap"]) if _is_set(out.get("short_cap")) else 0.0) - locked_short
    net = net_raw - locked_net
    if min(long, short) < -EPS:
        _infeasible("locked")
    scale = 1.0 if custom else net / 100.0
    if not custom and scale < -EPS:
        _infeasible("net")
    if not custom and scale <= EPS:
        return out, 0.0
    if custom:
        out.update(net=net, long_cap=max(0.0, long), short_cap=max(0.0, short))
    else:
        out["net"] = 100.0
        if O.SPEC["methods"][out["objective"]]["short"]:
            out.update(long_cap=max(0.0, long) / scale, short_cap=max(0.0, short) / scale)
        for field in ("min_weight", "max_weight", "max_turnover", "maxTurnover"):
            if _is_set(out.get(field)):
                out[field] = float(out[field]) / scale
    groups = groups_of(out)
    rows = []
    for row in out.get("group_limits") or []:
        used = 100.0 * sum(float(w) for a, w in locked.items() if groups.get(a) == row["group"]) if not locked.empty else 0.0
        rows.append({**row, **{k: (float(row[k]) - used) / scale for k in ("min", "max") if _is_set(row.get(k))}})
    out["group_limits"] = rows
    return out, scale
