"""Real-scale Alpha158 (157 columns, VWAP0 permanently dropped) performance & numerical accuracy benchmark.

Acceptance targets:
- 500 stocks x 10 years (2,520 trading days), 157 columns: wall time <= 4.0 s
- Zero catastrophic cancellation on 1e6-shifted series vs high-precision reference (< 1e-9)
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.quant.native import formula as F  # noqa: E402
from modules.quant.native.signal_engine.alpha158 import (  # noqa: E402
    ALPHA158_NAMES,
    compute_alpha158,
)

TARGET_SECONDS = 4.0
ACCURACY_TOL = 1e-9


def verify_shifted_accuracy() -> float:
    """Verify Slope, Rsquare, Resi, Mad, Cov, Corr, Std, Var, Skew, Kurt on 1e6-shifted data."""
    rng = np.random.default_rng(123)
    base_x = rng.normal(0.0, 2.5, (120, 8))
    base_y = 0.6 * base_x + rng.normal(0.0, 1.5, (120, 8))
    shift_x = base_x + 1e6
    shift_y = base_y + 1e6

    max_err = 0.0
    for n in (5, 20, 60):
        for fn in (F.op_std, F.op_var, F.op_skew, F.op_kurt, F.op_mad, F.op_slope, F.op_rsquare, F.op_resi):
            ref = fn(base_x, n)
            got = fn(shift_x, n)
            err = float(np.nanmax(np.abs(ref - got)))
            max_err = max(max_err, err)
        for fn2 in (F.op_cov, F.op_corr):
            ref2 = fn2(base_x, base_y, n)
            got2 = fn2(shift_x, shift_y, n)
            err2 = float(np.nanmax(np.abs(ref2 - got2)))
            max_err = max(max_err, err2)
    return max_err


def main() -> int:
    rng = np.random.default_rng(42)
    n_days, n_stocks = 2520, 500
    rets = rng.normal(0.0003, 0.02, (n_days, n_stocks))
    close = 50.0 * np.exp(np.cumsum(rets, axis=0))
    open_ = close * np.exp(rng.normal(0.0, 0.005, (n_days, n_stocks)))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.01, (n_days, n_stocks))))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.01, (n_days, n_stocks))))
    volume = np.exp(rng.normal(14.0, 0.8, (n_days, n_stocks)))

    # Warm JIT/caches on tiny array (no effect on real scale timing)
    _ = compute_alpha158(open_[:70, :4], high[:70, :4], low[:70, :4], close[:70, :4], volume[:70, :4])

    t0 = time.perf_counter()
    features = compute_alpha158(open_, high, low, close, volume)
    elapsed = time.perf_counter() - t0

    col_count = len(features)
    assert col_count == 157, f"Expected 157 Alpha158 columns, got {col_count}"  # noqa: S101
    assert "VWAP0" not in features, "VWAP0 must be permanently excluded from Alpha158"  # noqa: S101
    assert tuple(features.keys()) == ALPHA158_NAMES  # noqa: S101

    max_err = verify_shifted_accuracy()
    ok = elapsed <= TARGET_SECONDS and max_err < ACCURACY_TOL
    status = "PASS" if ok else "FAIL"
    print(
        f"[{status}] Alpha158 ({n_stocks} stocks x {n_days} days, {col_count} cols): "
        f"{elapsed:.3f} s (target <= {TARGET_SECONDS:.1f} s) | "
        f"1e6-shift max_err = {max_err:.3e} (tol < {ACCURACY_TOL:.0e})"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
