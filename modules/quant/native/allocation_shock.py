"""One shock on the allocation's scenarios table: an asset (or a group) falls X% and the others follow by the covariance (the conditional mean). Only numpy, so the Host can
answer "Add a shock" on a finished run from the covariance the run kept, and the worker writes the same rows."""
from __future__ import annotations

import numpy as np


def shock_row(names, weights, cov, groups, target, pct):
    """{scenario, kind, portfolio, worst} for `target` (an asset's column or a group's name) moving `pct` percent; None when nothing in the pool is that."""
    names = list(names)
    cov = np.asarray(cov, dtype=float)
    held = np.asarray([float(weights.get(name, 0.0)) for name in names])
    members = [name for name in names if name == target or groups.get(name) == target]
    if not members:
        return None
    at = [names.index(name) for name in members]
    shock = pct / 100.0
    if len(at) == 1:
        idx = at[0]
        var = float(cov[idx, idx])
        move = (cov[:, idx] / var) * shock if var > 0 else np.zeros(len(names))
        move[idx] = shock
    else:
        # Conditional mean given the aggregate group portfolio moves by `shock`, avoiding extreme spread inversion across heterogeneous betas.
        group_held = np.abs(held[at])
        group_w = group_held / float(group_held.sum()) if float(group_held.sum()) > 0 else np.full(len(at), 1.0 / len(at))
        factor = np.zeros(len(names))
        factor[at] = group_w
        var = float(factor @ cov @ factor)
        if var > 0:
            move = (cov @ factor) / var * shock
        else:
            move = np.zeros(len(names))
            move[at] = shock
    move = np.maximum(move, -1.0)
    sign = "\u2212" if pct < 0 else "+"
    return {"scenario": f"{target} {sign}{abs(pct):g}%", "kind": "Shock", "portfolio": float(held @ move), "worst": names[int(np.argmin(move))]}
