"""B1 C10 unit tests: unbiased Frobenius DSR, zero-variance dropping, sr_star>=0 clamp, and CAGR bankruptcy floor."""
from __future__ import annotations

import numpy as np
import pytest

from modules.quant.native import metrics as M


def test_legacy_checks_and_thresholds_are_removed():
    for deleted in ("THRESHOLDS", "STRATEGY_CHECKS", "NEIGHBOUR_SHARE", "strategy_check", "passes"):
        assert not hasattr(M, deleted), f"{deleted} must be removed from native/metrics.py"


def test_c10_dsr_high_corr_500_cells_and_independent_100_cells():
    """C10: Verify unbiased Frobenius N_eff, zero-variance drop, ddof=0 standardization, sr_star>=0, and high-dim notice."""
    rng = np.random.default_rng(42)

    # Case 1: High-correlation 500-cell matrix (T=252) + 5 zero-variance/zero-trade cells.
    t_hi, n_hi = 252, 500
    common = rng.normal(0.0008, 0.01, size=(t_hi, 1))
    noise = rng.normal(0.0, 0.0005, size=(t_hi, n_hi))
    high_corr = common + noise
    zero_cols = np.zeros((t_hi, 5), dtype=float)
    mat_hi = np.hstack([high_corr, zero_cols])
    trade_counts = [25] * n_hi + [0] * 5

    eff_hi = M.effective_trials(mat_hi, trade_counts=trade_counts)
    assert eff_hi["nRaw"] == 505
    assert eff_hi["nValid"] == 500
    assert eff_hi["nDropped"] == 5
    assert eff_hi["highDimNotice"] is True  # N=500 >= 0.8 * T=252

    # Independently recompute unbiased Frobenius with ddof=0 standardization.
    z = (high_corr - high_corr.mean(axis=0, keepdims=True)) / high_corr.std(axis=0, ddof=0, keepdims=True)
    corr = (z.T @ z) / float(t_hi)
    assert np.allclose(np.diag(corr), 1.0, atol=1e-12)
    frob_sq = float(np.sum(corr * corr))
    f_hat_sq = max(float(n_hi), frob_sq - float(n_hi * (n_hi - 1)) / float(t_hi - 1))
    expected_n_eff = min(float(n_hi), float(n_hi * n_hi) / f_hat_sq)
    assert eff_hi["nEffective"] == pytest.approx(expected_n_eff, rel=1e-12)
    assert 1.0 < eff_hi["nEffective"] < 2.0

    # When 1 < N_eff < 2, sr_star MUST be clamped >= 0.0 (never negative!).
    sweep_hi = M.sweep_deflated_sharpe(mat_hi, 0, trade_counts=trade_counts)
    assert sweep_hi["srStar"] is not None and sweep_hi["srStar"] >= 0.0
    assert sweep_hi["highDimNotice"] is True
    assert 0.0 <= sweep_hi["dsr"] <= 1.0

    # Explicitly test 1 < tries < 2 negative asymptotic threshold clamp at tries=1.05!
    assert M.expected_max_sharpe(1.05, 252) == 0.0
    assert M.deflated_sharpe(0.1, 252, 0.0, 3.0, tries=1.05) == pytest.approx(
        M.probabilistic_sharpe(0.1, 252, 0.0, 3.0, benchmark=0.0)
    )

    # Fractional tries MUST NOT be truncated via int()!
    sr_2_2 = M.expected_max_sharpe(2.2, 252)
    sr_2_8 = M.expected_max_sharpe(2.8, 252)
    assert sr_2_8 > sr_2_2 > 0.0

    # Case 2: Independent 100-cell matrix (T=500): unbiased Frobenius recovers N_eff close to 100, highDimNotice=False.
    t_ind, n_ind = 500, 100
    ind_mat = rng.normal(0.0, 0.01, size=(t_ind, n_ind))
    eff_ind = M.effective_trials(ind_mat)
    assert eff_ind["nValid"] == 100 and eff_ind["nDropped"] == 0
    assert eff_ind["highDimNotice"] is False
    assert 80.0 <= eff_ind["nEffective"] <= 100.0


def test_c10_cagr_and_equity_bankruptcy_floor():
    """C10: Equity floor at 0.0 prevents negative-return sign flips and yields cagr == -1.0 upon bankruptcy."""
    assert M.cagr([-1.0, 0.0], 252) == -1.0
    assert M.cagr([-1.2, -1.5], 252) == -1.0
    assert M.cagr([0.05, -1.0, 0.5], 252) == -1.0
    assert np.allclose(M.compounded([-1.2, -1.5]), [-1.0, -1.0])
    assert M.max_drawdown([-1.2, -1.5]) == pytest.approx(-1.0)
    assert np.allclose(M.returns_of([100.0, -20.0, -10.0]), [-1.0, 0.0])
