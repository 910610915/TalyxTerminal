"""Optional reference-price series slots (``mark`` / ``index``) for perpetual & conditional triggers."""
from __future__ import annotations

import numpy as np

from .strategy_engine.types import TriggerBasis

VALID_BASES: tuple[str, ...] = ("last", "mark", "index")


def trigger_basis_from_name(name: str | None) -> int:
    """Convert trigger basis name (``'last'``/``'mark'``/``'index'``) into ``TriggerBasis`` integer enum."""
    key = (name or "last").strip().lower()
    if key == "last":
        return TriggerBasis.LAST
    if key == "mark":
        return TriggerBasis.MARK
    if key == "index":
        return TriggerBasis.INDEX
    raise ValueError(f"Unsupported trigger basis {name!r}; expected one of {VALID_BASES}")


def align_reference_matrix(
    bar_open_ns: np.ndarray,
    ref_times_ns: np.ndarray,
    ref_values: np.ndarray,
) -> np.ndarray:
    """Right-aligned causal last-known lookup of reference prices at each bar open timestamp."""
    n = len(bar_open_ns)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or len(ref_times_ns) == 0:
        return out
    order = np.argsort(ref_times_ns)
    sorted_t = ref_times_ns[order]
    sorted_v = ref_values[order]
    idx = np.searchsorted(sorted_t, bar_open_ns, side="right") - 1
    valid = idx >= 0
    out[valid] = sorted_v[idx[valid]]
    return out
