"""Regression tests for LightGBM hyperparameter passthrough in the tabular_ml signal generator."""
from __future__ import annotations

import numpy as np

from modules.quant.native.signal_engine.generators import _fit_tabular_estimator


def _training_data(n_rows: int = 64, n_features: int = 3) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(11)
    x = rng.normal(0.0, 1.0, (n_rows, n_features))
    y = x @ np.array([0.5, -0.25, 0.75]) + rng.normal(0.0, 0.05, n_rows)
    return x, y


def test_lightgbm_forwards_regularization_hyperparams():
    x, y = _training_data()
    model, importance = _fit_tabular_estimator(
        "lightgbm", x, y, hyperparams={"max_depth": 3, "reg_alpha": 0.25, "reg_lambda": 2.5}, seed=7,
    )
    params = model.get_params()
    assert params["max_depth"] == 3
    assert params["reg_alpha"] == 0.25
    assert params["reg_lambda"] == 2.5
    assert importance.shape == (x.shape[1],)


def test_lightgbm_keeps_library_defaults_without_regularization_hyperparams():
    x, y = _training_data()
    model, _ = _fit_tabular_estimator("lightgbm", x, y, hyperparams={}, seed=7)
    params = model.get_params()
    assert params["max_depth"] == -1
    assert params["reg_alpha"] == 0.0
    assert params["reg_lambda"] == 0.0
