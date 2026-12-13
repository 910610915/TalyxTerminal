"""One shock on the allocation's scenarios table: an asset (or a group) falls X% and the others follow by the covariance (the conditional mean). Only numpy, so the Host can
answer "Add a shock" on a finished run from the covariance the run kept, and the worker writes the same rows."""
from __future__ import annotations

import numpy as np

from .i18n import t


def shock_row(names, weights, cov, groups, target, pct):
    """{scenario, kind, portfolio, worst} for `target` (an asset's column or a group's name) moving `pct` percent; None when nothing in the pool is that."""
    names = list(names)
    cov = np.asarray(cov, dtype=float)
    held = np.asarray([float(weights.get(name, 0.0)) for name in names])
    kind, sep, key = target.partition(":")
    if not sep or kind not in ("asset", "group"):
        if target in names and target in groups.values():
            raise ValueError(t("Choose either the asset or the group for this shock."))
        kind, key = ("asset" if target in names else "group"), target
    members = [name for name in names if (name if kind == "asset" else groups[name]) == key]
    if not members:
        return None
    at = [names.index(name) for name in members]
    shock = pct / 100.0
    if len(at) == 1:
        idx = at[0]
        var = float(cov[idx, idx])
        if var <= 0:
            raise ValueError(t("The selected shock has no measurable variance."))
        move = (cov[:, idx] / var) * shock
        move[idx] = shock
    else:
        # Conditional mean given the aggregate group portfolio moves by `shock`, avoiding extreme spread inversion across heterogeneous betas.
        group_held = np.abs(held[at])
        group_w = group_held / float(group_held.sum()) if float(group_held.sum()) > 0 else np.full(len(at), 1.0 / len(at))
        factor = np.zeros(len(names))
        factor[at] = group_w
        var = float(factor @ cov @ factor)
        if var <= 0:
            raise ValueError(t("The selected shock has no measurable variance."))
        move = (cov @ factor) / var * shock
    move = np.maximum(move, -1.0)
    applied = move[at[0]] if len(at) == 1 else group_w @ move[at]
    if not np.isfinite(applied) or abs(applied - shock) > 1e-9:
        raise ValueError(t("The requested shock cannot be achieved without a loss greater than 100%."))
    sign = "\u2212" if pct < 0 else "+"
    return {"scenario": f"{key} {sign}{abs(pct):g}%", "kind": "Shock", "targetKind": kind, "targetKey": key, "portfolio": float(held @ move), "worst": names[int(np.argmin(move))]}
