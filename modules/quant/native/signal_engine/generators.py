"""Stage 2 (SignalGenerator) of the unified Signal Research engine.

Covers all 4 modes:
1. `formula`: pure vectorized 47-operator evaluation (`formula.py`)
2. `multi_factor`: 4-rule anti-leakage combiner (strict `t - (delay + holding)` IC lag,
   explicit window & min valid days, negative IC allow-flip vs `max(0)`, L1 normalization
   `sum(|w_i|) = 1`, partial missingness re-normalization & coverage threshold -> `NaN`,
   native correlation matrix)
3. `tabular_ml`: native LightGBM / XGBoost / CatBoost / Ridge / Lasso / Linear (zero Qlib,
   zero 18 NNs), timestamp-enforced rolling split (`last_train_or_val_label_settlement <=
   next_segment_first_decision`), preprocessing strictly fit on training window only
4. `code`: executes user `compute(data)` + on-demand truncation lookahead check
"""
from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from .. import formula as F
from .. import metrics as M
from ..i18n import t
from .alpha158 import compute_alpha158
from .panel import SignalPanel, normalize_return_clock

MAD_SCALE = 1.4826
MIN_NAMES = 3


# ---------------------------------------------------------------------------------------------------------------- cross-sectional preprocessing
def preprocess_cross_section(
    values: np.ndarray,
    eligible: np.ndarray,
    *,
    extremes: str = "mad3",
    scale: str = "zscore",
    neutralize_mode: str = "none",
    panel: SignalPanel | None = None,
) -> np.ndarray:
    """Apply strictly within-bar cross-sectional preprocessing (winsorize -> scale -> neutralize)."""
    arr = np.asarray(values, dtype=np.float64).copy()
    arr[~np.isfinite(arr)] = np.nan
    arr[~eligible] = np.nan

    if extremes == "mad3":
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            med = np.nanmedian(arr, axis=1, keepdims=True)
            mad = np.nanmedian(np.abs(arr - med), axis=1, keepdims=True)
        limit = 3.0 * MAD_SCALE * mad
        has_spread = np.isfinite(limit) & (limit > 0.0)
        lo = np.where(has_spread, med - limit, -np.inf)
        hi = np.where(has_spread, med + limit, np.inf)
        arr = np.where(np.isfinite(arr), np.clip(arr, lo, hi), np.nan)
    elif extremes == "pct1":
        for bar in range(arr.shape[0]):
            row = arr[bar]
            valid = np.isfinite(row)
            if int(valid.sum()) >= 5:
                lo, hi = np.quantile(row[valid], [0.01, 0.99])
                arr[bar, valid] = np.clip(row[valid], lo, hi)

    if scale == "zscore":
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            mu = np.nanmean(arr, axis=1, keepdims=True)
            sd = np.nanstd(arr, axis=1, ddof=1, keepdims=True)
        with np.errstate(divide="ignore", invalid="ignore"):
            arr = np.where(np.isfinite(sd) & (sd > 0.0), (arr - mu) / sd, np.where(np.isfinite(arr), 0.0, np.nan))
    elif scale == "rank":
        ranks = M.rank_rows(arr)
        cnt = np.isfinite(arr).sum(axis=1, keepdims=True).astype(np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            arr = np.where(cnt > 1.0, (ranks - 1.0) / (cnt - 1.0), np.where(cnt == 1.0, 0.5, np.nan))
        arr[~np.isfinite(ranks)] = np.nan

    if neutralize_mode in ("industry", "size", "industry+size") and panel is not None:
        if "industry" in neutralize_mode and panel.industry is None:
            raise ValueError(t("Industry neutralization requires historical industry data."))
        if "size" in neutralize_mode and panel.shares is None:
            raise ValueError(t("Size neutralization requires historical shares outstanding."))
        use_ind = panel.industry if "industry" in neutralize_mode and panel.industry is not None else None
        use_size = None
        if "size" in neutralize_mode:
            sz = panel.derived("size")
            with np.errstate(divide="ignore", invalid="ignore"):
                log_sz = np.where(sz > 0.0, np.log(np.where(sz > 0.0, sz, 1.0)), np.nan)
            use_size = panel.frame(log_sz)
        if use_ind is not None or use_size is not None:
            arr = F.neutralize(panel.frame(arr), use_ind, use_size).to_numpy(dtype=np.float64, copy=True)
            arr[~eligible] = np.nan

    arr[~eligible] = np.nan
    arr[~np.isfinite(arr)] = np.nan
    return arr


# ---------------------------------------------------------------------------------------------------------------- Mode 1: Formula
def generate_formula(
    panel: SignalPanel,
    formula_text: str,
    eligible: np.ndarray,
    *,
    extremes: str = "mad3",
    scale: str = "zscore",
    neutralize_mode: str = "none",
) -> dict[str, Any]:
    """Evaluate a 47-operator formula on ``panel`` and apply cross-sectional preprocessing."""
    panel.eligible = eligible
    raw = panel.formula(formula_text)
    signal = preprocess_cross_section(
        raw,
        eligible,
        extremes=extremes,
        scale=scale,
        neutralize_mode=neutralize_mode,
        panel=panel,
    )
    return {"mode": "formula", "raw": raw, "signal": signal, "formula": formula_text}


# ---------------------------------------------------------------------------------------------------------------- Mode 2: Multi-Factor Combiner (4 rules)
def factor_correlation_matrix(factors: dict[str, np.ndarray], eligible: np.ndarray) -> dict[str, Any]:
    """Compute time-averaged cross-sectional Spearman correlation matrix across upstream factors."""
    names = list(factors.keys())
    k = len(names)
    mat = np.eye(k, dtype=np.float64)
    for i in range(k):
        fi = np.where(eligible, factors[names[i]], np.nan)
        for j in range(i + 1, k):
            fj = np.where(eligible, factors[names[j]], np.nan)
            daily_corr = M.rank_correlation(fi, fj, minimum=MIN_NAMES)
            mean_c = M.mean(daily_corr)
            val = float(mean_c) if mean_c is not None else np.nan
            mat[i, j] = mat[j, i] = val
    return {
        "names": names,
        "matrix": [[None if not math.isfinite(float(v)) else float(v) for v in row] for row in mat],
    }


def generate_multi_factor(
    panel: SignalPanel,
    upstream_factors: dict[str, np.ndarray],
    forward_returns: np.ndarray,
    eligible: np.ndarray,
    *,
    delay: int = 1,
    holding: int = 5,
    return_clock: str = "close_to_close",
    settlement_times: np.ndarray | None = None,
    weighting: str = "equal",
    window: int = 60,
    min_valid_days: int = 20,
    negative_ic: str = "allow_flip",
    min_coverage: float = 0.5,
    pre_extremes: str = "mad3",
    pre_scale: str = "zscore",
    pre_neutralize: str = "none",
    post_scale: str = "none",
) -> dict[str, Any]:
    """Multi-Factor Combiner enforcing all 4 C8 rules:

    1. Strict lag: rolling IC / ICIR weights at bar `bar` use ONLY settled daily ICs from
       `s <= bar - (effective_delay + holding)` (where `effective_delay = max(delay, 1)` under
       `next_open_to_next_open`, and verified `settlement_times[s] <= close_times[bar]`).
    2. Explicit `window` & `min_valid_days`; negative IC `allow_flip` vs `clip_zero` (`max(0)`).
    3. L1 normalization `sum(|w_i|) = 1` (prevents sign-cancellation denominator blowup).
    4. Partial cross-sectional missingness re-normalizes over available factors and sets `NaN`
       when active weight coverage `< min_coverage` (or zero factors available).
    """
    if not upstream_factors:
        raise ValueError("Multi-factor combiner requires at least one upstream factor.")
    if weighting not in ("equal", "rolling_ic", "rolling_icir"):
        raise ValueError(f"Unsupported multi-factor weighting: {weighting!r}")
    if negative_ic not in ("allow_flip", "clip_zero"):
        raise ValueError(f"Unsupported negative_ic policy: {negative_ic!r}")

    clock = normalize_return_clock(return_clock)
    effective_delay = max(int(delay), 1) if clock == "next_open_to_next_open" else max(0, int(delay))
    names = list(upstream_factors.keys())
    k = len(names)
    t_len, n_cols = panel.shape
    lag = effective_delay + max(1, int(holding))
    win = max(2, int(window))
    min_days = max(1, int(min_valid_days))
    cov_thresh = float(min_coverage)
    stl_arr = _collapse_settlement_times(settlement_times) if settlement_times is not None else None

    # Preprocess each upstream factor BEFORE combining.
    pre_factors: dict[str, np.ndarray] = {}
    tensor = np.empty((k, t_len, n_cols), dtype=np.float64)
    for idx, name in enumerate(names):
        cleaned = preprocess_cross_section(
            upstream_factors[name],
            eligible,
            extremes=pre_extremes,
            scale=pre_scale,
            neutralize_mode=pre_neutralize,
            panel=panel,
        )
        pre_factors[name] = cleaned
        tensor[idx] = cleaned

    corr_matrix = factor_correlation_matrix(pre_factors, eligible)

    # Compute daily Rank IC (min_names = 3) for each upstream factor.
    daily_ics = np.full((t_len, k), np.nan, dtype=np.float64)
    for idx in range(k):
        daily_ics[:, idx] = M.rank_correlation(tensor[idx], forward_returns, minimum=MIN_NAMES)

    # Compute per-bar factor weights (T, K) with strict lag & settlement <= close_times[bar].
    weights = np.full((t_len, k), np.nan, dtype=np.float64)
    if weighting == "equal":
        weights[:, :] = 1.0 / float(k)
    else:
        for bar in range(t_len):
            s_end = bar - lag  # inclusive upper bound on settled IC days
            if s_end < 0:
                continue
            s_start = max(0, s_end - win + 1)
            hist = daily_ics[s_start:s_end + 1]
            if stl_arr is not None:
                settled_mask = stl_arr[s_start:s_end + 1] <= int(panel.close_times[bar])
                hist = hist[settled_mask]
            raw_w = np.full(k, np.nan, dtype=np.float64)
            for idx in range(k):
                col = hist[:, idx]
                valid = col[np.isfinite(col)]
                if len(valid) < min_days:
                    continue
                mean_ic = float(valid.mean())
                if weighting == "rolling_ic":
                    score = mean_ic
                else:
                    std_ic = float(valid.std(ddof=1)) if len(valid) >= 2 else 0.0
                    score = mean_ic / std_ic if std_ic > 1e-12 else np.nan
                if not math.isfinite(score):
                    continue
                if negative_ic == "clip_zero":
                    score = max(0.0, score)
                raw_w[idx] = score
            valid_w = np.isfinite(raw_w)
            denom = float(np.abs(raw_w[valid_w]).sum()) if valid_w.any() else 0.0
            if denom > 1e-12:
                weights[bar, valid_w] = raw_w[valid_w] / denom

    # Combine with partial missingness re-normalization and coverage threshold.
    combined = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    for bar in range(t_len):
        wt = weights[bar]  # (K,)
        w_ok = np.isfinite(wt)
        if not w_ok.any():
            continue
        x_t = tensor[:, bar, :]  # (K, N)
        avail = w_ok[:, None] & np.isfinite(x_t) & eligible[bar][None, :]
        abs_w = np.where(avail, np.abs(wt)[:, None], 0.0)
        cov = abs_w.sum(axis=0)  # since sum(|w|) == 1, cov is active weight coverage in [0, 1]
        num = np.where(avail, wt[:, None] * x_t, 0.0).sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            val = np.where((cov > 0.0) & (cov >= cov_thresh - 1e-12), num / np.where(cov > 0.0, cov, 1.0), np.nan)
        val[~eligible[bar]] = np.nan
        combined[bar] = val

    if post_scale in ("zscore", "rank"):
        combined = preprocess_cross_section(combined, eligible, extremes="none", scale=post_scale)

    return {
        "mode": "multi_factor",
        "signal": combined,
        "weights": weights,
        "factorNames": names,
        "dailyIcs": daily_ics,
        "correlationMatrix": corr_matrix,
        "lagBars": lag,
    }


# ---------------------------------------------------------------------------------------------------------------- Mode 3: Tabular ML
@dataclass
class SplitSpec:
    train_bars: np.ndarray
    val_bars: np.ndarray
    test_bars: np.ndarray
    train_end_decision: int
    train_max_settlement: int
    val_first_decision: int | None
    val_max_settlement: int | None
    test_first_decision: int


def _collapse_settlement_times(settlement_times: np.ndarray) -> np.ndarray:
    """Normalize 1-D `(T,)` or 2-D `(T, N)` settlement timestamps into conservative 1-D max settlement per bar."""
    stl = np.asarray(settlement_times, dtype=np.int64)
    if stl.ndim == 2:
        row_max = stl.max(axis=1)
        return np.where(row_max >= 0, row_max, np.iinfo(np.int64).max)
    return stl


def build_rolling_splits(
    decision_times: np.ndarray,
    settlement_times: np.ndarray,
    *,
    train_bars: int = 120,
    val_bars: int = 30,
    test_bars: int = 30,
    step_bars: int | None = None,
    expanding: bool = False,
) -> list[SplitSpec]:
    """Build timestamp-enforced rolling splits with strict purge invariant:
    `max(label_settlement_time[train]) <= min(decision_time[val or test])` and
    `max(label_settlement_time[val]) <= min(decision_time[test])`.
    """
    dec = np.asarray(decision_times, dtype=np.int64)
    stl = _collapse_settlement_times(settlement_times)
    t_len = len(dec)
    step = int(step_bars or test_bars)
    if train_bars < 5 or test_bars < 1 or step < 1:
        raise ValueError("train_bars >= 5, test_bars >= 1, and step_bars >= 1 are required.")

    splits: list[SplitSpec] = []
    # Anchor each split on `test_start` so we strictly enforce settlement <= next decision!
    test_start = train_bars + val_bars
    while test_start < t_len:
        test_end = min(t_len, test_start + test_bars)
        test_idx = np.arange(test_start, test_end, dtype=np.int64)
        test_first_dec = int(dec[test_start])

        if val_bars > 0:
            # Validation bars must have label settlement <= test_first_dec!
            val_candidates = np.flatnonzero((np.arange(t_len) < test_start) & (stl <= test_first_dec))
            if len(val_candidates) < val_bars:
                test_start += step if splits else 1
                continue
            val_idx = val_candidates[-val_bars:]
            val_first_dec = int(dec[val_idx[0]])
            val_max_stl = int(stl[val_idx].max())
            train_cutoff_dec = val_first_dec
            train_upper_bar = int(val_idx[0])
        else:
            val_idx = np.array([], dtype=np.int64)
            val_first_dec = None
            val_max_stl = None
            train_cutoff_dec = test_first_dec
            train_upper_bar = test_start

        # Training bars must have label settlement <= next segment's first decision time!
        train_candidates = np.flatnonzero((np.arange(t_len) < train_upper_bar) & (stl <= train_cutoff_dec))
        if len(train_candidates) < train_bars:
            test_start += step if splits else 1
            continue
        train_idx = train_candidates if expanding else train_candidates[-train_bars:]

        spec = SplitSpec(
            train_bars=train_idx,
            val_bars=val_idx,
            test_bars=test_idx,
            train_end_decision=int(dec[train_idx[-1]]),
            train_max_settlement=int(stl[train_idx].max()),
            val_first_decision=val_first_dec,
            val_max_settlement=val_max_stl,
            test_first_decision=test_first_dec,
        )
        assert_no_split_leakage(spec, dec, stl)
        splits.append(spec)
        test_start += step
    return splits


def assert_no_split_leakage(spec: SplitSpec, decision_times: np.ndarray, settlement_times: np.ndarray) -> None:
    """Hard invariant check: no training/val label settles after the next segment's first decision."""
    if len(spec.train_bars) == 0 or len(spec.test_bars) == 0:
        raise ValueError("Empty train or test split.")
    stl = _collapse_settlement_times(settlement_times)
    test_dec = int(decision_times[spec.test_bars[0]])
    if len(spec.val_bars) > 0:
        val_dec = int(decision_times[spec.val_bars[0]])
        if int(stl[spec.train_bars].max()) > val_dec:
            raise ValueError("Leakage detected: training label settles after validation first decision.")
        if int(stl[spec.val_bars].max()) > test_dec:
            raise ValueError("Leakage detected: validation label settles after test first decision.")
    else:
        if int(stl[spec.train_bars].max()) > test_dec:
            raise ValueError("Leakage detected: training label settles after test first decision.")


class WindowPreprocessor:
    """Time-series feature scaler & imputer strictly fit on the training window ONLY (zero leakage)."""

    def __init__(self) -> None:
        self.medians_: np.ndarray | None = None
        self.scales_: np.ndarray | None = None
        self.fitted_samples_: int = 0

    def fit(self, x_train: np.ndarray) -> WindowPreprocessor:
        x = np.asarray(x_train, dtype=np.float64)
        n_feat = x.shape[1]
        med = np.zeros(n_feat, dtype=np.float64)
        scl = np.ones(n_feat, dtype=np.float64)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for f in range(n_feat):
                col = x[:, f]
                valid = col[np.isfinite(col)]
                if len(valid) == 0:
                    med[f], scl[f] = 0.0, 1.0
                    continue
                m = float(np.median(valid))
                mad = float(np.median(np.abs(valid - m))) * MAD_SCALE
                sd = mad if mad > 1e-12 else float(valid.std(ddof=0))
                med[f] = m
                scl[f] = sd if sd > 1e-12 else 1.0
        self.medians_ = med
        self.scales_ = scl
        self.fitted_samples_ = int(x.shape[0])
        return self

    def transform(self, x: np.ndarray) -> np.ndarray:
        if self.medians_ is None or self.scales_ is None:
            raise RuntimeError("WindowPreprocessor must be fit on training data before transform.")
        arr = np.asarray(x, dtype=np.float64).copy()
        for f in range(arr.shape[1]):
            bad = ~np.isfinite(arr[:, f])
            if bad.any():
                arr[bad, f] = self.medians_[f]
        out = (arr - self.medians_[None, :]) / self.scales_[None, :]
        return np.clip(out, -10.0, 10.0)


def _fit_tabular_estimator(
    algorithm: str,
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_val: np.ndarray | None = None,
    y_val: np.ndarray | None = None,
    hyperparams: dict[str, Any] | None = None,
    seed: int = 42,
):
    """Fit one native tabular model (LightGBM / XGBoost / CatBoost / Ridge / Lasso / Linear)."""
    algo = (algorithm or "lightgbm").strip().lower()
    hp = dict(hyperparams or {})
    if algo == "lightgbm":
        import lightgbm as lgb

        params = {
            "n_estimators": int(hp.get("n_estimators", 80)),
            "learning_rate": float(hp.get("learning_rate", 0.05)),
            "num_leaves": int(hp.get("num_leaves", 15)),
            "min_child_samples": int(hp.get("min_child_samples", 20)),
            "subsample": float(hp.get("subsample", 0.8)),
            "subsample_freq": 1,
            "colsample_bytree": float(hp.get("colsample_bytree", 0.8)),
            "random_state": seed,
            "n_jobs": int(hp.get("n_jobs", 4)),
            "verbose": -1,
        }
        if hp.get("max_depth") is not None:
            params["max_depth"] = int(hp["max_depth"])
        if hp.get("reg_alpha") is not None:
            params["reg_alpha"] = float(hp["reg_alpha"])
        if hp.get("reg_lambda") is not None:
            params["reg_lambda"] = float(hp["reg_lambda"])
        model = lgb.LGBMRegressor(**params)
        if x_val is not None and y_val is not None and len(x_val):
            model.fit(x_train, y_train, eval_X=x_val, eval_y=y_val, callbacks=[lgb.early_stopping(15, verbose=False)])
        else:
            model.fit(x_train, y_train)
        imp = np.asarray(model.feature_importances_, dtype=np.float64)
        return model, imp

    if algo == "xgboost":
        import xgboost as xgb

        params = {
            "n_estimators": int(hp.get("n_estimators", 80)),
            "learning_rate": float(hp.get("learning_rate", 0.05)),
            "max_depth": int(hp.get("max_depth", 4)),
            "subsample": float(hp.get("subsample", 0.8)),
            "colsample_bytree": float(hp.get("colsample_bytree", 0.8)),
            "random_state": seed,
            "n_jobs": int(hp.get("n_jobs", 4)),
            "verbosity": 0,
        }
        if x_val is not None and y_val is not None and len(x_val):
            params["early_stopping_rounds"] = 15
            model = xgb.XGBRegressor(**params)
            model.fit(x_train, y_train, eval_set=[(x_val, y_val)], verbose=False)
        else:
            model = xgb.XGBRegressor(**params)
            model.fit(x_train, y_train)
        imp = np.asarray(model.feature_importances_, dtype=np.float64)
        return model, imp

    if algo == "catboost":
        from catboost import CatBoostRegressor

        params = {
            "iterations": int(hp.get("iterations", 80)),
            "learning_rate": float(hp.get("learning_rate", 0.05)),
            "depth": int(hp.get("depth", 4)),
            "random_seed": seed,
            "thread_count": int(hp.get("n_jobs", 4)),
            "verbose": False,
            "allow_writing_files": False,
        }
        model = CatBoostRegressor(**params)
        if x_val is not None and y_val is not None and len(x_val):
            model.fit(x_train, y_train, eval_set=(x_val, y_val), early_stopping_rounds=15, verbose=False)
        else:
            model.fit(x_train, y_train)
        imp = np.asarray(model.get_feature_importance(), dtype=np.float64)
        return model, imp

    if algo == "ridge":
        from sklearn.linear_model import Ridge

        model = Ridge(alpha=float(hp.get("alpha", 10.0)))
        model.fit(x_train, y_train)
        return model, np.abs(np.asarray(model.coef_, dtype=np.float64))

    if algo == "lasso":
        from sklearn.linear_model import Lasso

        model = Lasso(alpha=float(hp.get("alpha", 0.001)), max_iter=2000)
        model.fit(x_train, y_train)
        return model, np.abs(np.asarray(model.coef_, dtype=np.float64))

    if algo == "linear":
        from sklearn.linear_model import LinearRegression

        model = LinearRegression()
        model.fit(x_train, y_train)
        return model, np.abs(np.asarray(model.coef_, dtype=np.float64))

    raise ValueError(f"Unsupported tabular_ml algorithm: {algorithm!r}; choose lightgbm, xgboost, catboost, ridge, lasso, or linear.")


def build_feature_matrix(
    panel: SignalPanel,
    *,
    feature_set: str = "alpha158",
    only_columns: list[str] | None = None,
    custom_formulas: dict[str, str] | None = None,
    library_features: dict[str, np.ndarray] | None = None,
) -> tuple[list[str], np.ndarray]:
    """Assemble 3-D feature tensor `(T, N, F)` from Alpha158 (157 cols), Price Styles v1, formulas, and library versions."""
    features: dict[str, np.ndarray] = {}
    if feature_set in ("alpha158", "alpha158+styles"):
        # Per-name blocks avoid re-evaluating every feature across all symbols for each split.
        fields = ("open", "high", "low", "close", "volume")
        a158 = compute_alpha158(*(panel.fields[f] for f in fields), only=only_columns)
        if panel.adjustment != "raw":
            p = panel.fields["mp" if panel.adjustment == "split_dividend" else "mv"]
            v = panel.fields["mv"]
            for j in range(panel.shape[1]):
                changes = np.flatnonzero((np.diff(p[:, j]) != 0) | (np.diff(v[:, j]) != 0)) + 1
                for start, stop in zip(changes, [*changes[1:], len(p)], strict=False):
                    lo, hi = max(0, start - 60), min(stop, start + 60)
                    region = np.s_[lo:hi, j:j+1]
                    price = p[region] / p[start, j]
                    volume = v[start, j] / v[region]
                    values = compute_alpha158(
                        panel.fields["open"][region] * price,
                        panel.fields["high"][region] * price,
                        panel.fields["low"][region] * price,
                        panel.fields["close"][region] * price,
                        panel.fields["volume"][region] * volume,
                        only=only_columns,
                    )
                    for name, array in values.items():
                        a158[name][start:hi, j] = array[start-lo:, 0]
        for k, v in a158.items():
            features[f"Alpha158.{k}"] = v
    if feature_set in ("styles", "alpha158+styles"):
        st = panel.styles()
        for k, v in st.items():
            features[f"Styles.{k}"] = v
    if custom_formulas:
        for name, expr in custom_formulas.items():
            if name in features:
                raise ValueError(t("Duplicate model feature name: {name}", name=name))
            features[name] = panel.formula(expr)
    if library_features:
        for name, arr in library_features.items():
            if name in features:
                raise ValueError(t("Duplicate model feature name: {name}", name=name))
            features[name] = np.asarray(arr, dtype=np.float64)
    if not features:
        raise ValueError("No features selected for tabular_ml.")
    names = list(features.keys())
    tensor = np.stack([features[name] for name in names], axis=2)  # (T, N, F)
    return names, tensor


def generate_tabular_ml(
    panel: SignalPanel,
    forward_returns: np.ndarray,
    decision_times: np.ndarray,
    settlement_times: np.ndarray,
    eligible: np.ndarray,
    *,
    algorithm: str = "lightgbm",
    feature_set: str = "alpha158",
    only_columns: list[str] | None = None,
    custom_formulas: dict[str, str] | None = None,
    library_features: dict[str, np.ndarray] | None = None,
    train_bars: int = 120,
    val_bars: int = 30,
    test_bars: int = 30,
    step_bars: int | None = None,
    expanding: bool = False,
    hyperparams: dict[str, Any] | None = None,
    seed: int = 42,
    preflight: bool = False,
    label_formula: str | None = None,
) -> dict[str, Any]:
    """Train & predict rolling native tabular ML model with timestamp-enforced splits & training-only preprocessing."""
    panel.eligible = eligible
    eval_forward_returns = forward_returns
    train_target = forward_returns
    if label_formula:
        train_target, settlement_times = panel.training_labels(label_formula)
    splits = build_rolling_splits(
        decision_times, settlement_times, train_bars=train_bars, val_bars=val_bars,
        test_bars=test_bars, step_bars=step_bars, expanding=expanding,
    )
    if not splits:
        raise ValueError(t("Frozen data has too few bars to form any leak-free rolling split."))
    feat_names, tensor = build_feature_matrix(
        panel, feature_set=feature_set, only_columns=only_columns,
        custom_formulas=custom_formulas, library_features=library_features,
    )
    eligible = eligible & np.isfinite(tensor).any(axis=2)
    labelled = eligible & np.isfinite(train_target)
    t_len, n_cols, n_feat = tensor.shape
    preds = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    baseline_preds = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    importances = np.zeros(n_feat, dtype=np.float64)
    windows_summary: list[dict[str, Any]] = []
    fitted_windows = 0
    owner = np.full(t_len, -1)
    def stamp(i):
        ts = pd.Timestamp(panel.dates[i])
        return ts.isoformat() if panel.info.get("timeframe", "1d") != "1d" else str(ts.date())

    for w_idx, spec in enumerate(splits):
        tr_mask, va_mask, te_mask = labelled[spec.train_bars], labelled[spec.val_bars], eligible[spec.test_bars]
        reason = None
        if tr_mask.sum() < 20:
            reason = t("At least 20 eligible training samples are required.")
        elif len(spec.val_bars) and not va_mask.any():
            reason = t("No eligible validation samples.")
        elif not te_mask.any():
            reason = t("No eligible prediction samples.")
        windows_summary.append({
            "window": w_idx + 1,
            "trainStart": stamp(spec.train_bars[0]), "trainEnd": stamp(spec.train_bars[-1]),
            "valStart": stamp(spec.val_bars[0]) if len(spec.val_bars) else None,
            "valEnd": stamp(spec.val_bars[-1]) if len(spec.val_bars) else None,
            "testStart": stamp(spec.test_bars[0]), "testEnd": stamp(spec.test_bars[-1]),
            "trainSamples": int(tr_mask.sum()), "validationSamples": int(va_mask.sum()),
            "trainMaxSettlement": int(spec.train_max_settlement), "testFirstDecision": int(spec.test_first_decision),
            "skipped": reason, "rankIc": None, "baselineRankIc": None,
        })
        if reason:
            continue
        owner[spec.test_bars] = w_idx
        if preflight:
            continue
        x_tr_raw = tensor[spec.train_bars][tr_mask]
        y_tr = train_target[spec.train_bars][tr_mask]

        # Fit preprocessing STRICTLY on training window ONLY.
        prep = WindowPreprocessor().fit(x_tr_raw)
        x_tr = prep.transform(x_tr_raw)

        x_va, y_va = None, None
        if len(spec.val_bars):
            x_va = prep.transform(tensor[spec.val_bars][va_mask])
            y_va = train_target[spec.val_bars][va_mask]

        model, imp = _fit_tabular_estimator(algorithm, x_tr, y_tr, x_va, y_va, hyperparams=hyperparams, seed=seed + w_idx)
        # Baseline: Ridge linear model on the exact same leak-free training window.
        base_model, _ = _fit_tabular_estimator("ridge", x_tr, y_tr, hyperparams={"alpha": 100.0}, seed=seed + w_idx)

        x_te = prep.transform(tensor[spec.test_bars][te_mask])
        for model_, target in ((model, preds), (base_model, baseline_preds)):
            block = np.full(te_mask.shape, np.nan)
            block[te_mask] = model_.predict(x_te)
            target[spec.test_bars] = block

        imp_sum = float(np.abs(imp).sum())
        if imp_sum > 0.0:
            importances += np.abs(imp) / imp_sum
        fitted_windows += 1

    for w_idx, item in enumerate(windows_summary):
        used = np.flatnonzero(owner == w_idx)
        item["effectiveStart"] = stamp(used[0]) if len(used) else None
        item["effectiveEnd"] = stamp(used[-1]) if len(used) else None
        item["predictionSamples"] = int(eligible[used].sum())
        if len(used) and not preflight:
            for target, key in ((preds, "rankIc"), (baseline_preds, "baselineRankIc")):
                item[key] = M.mean(M.rank_correlation(target[used], eval_forward_returns[used], minimum=MIN_NAMES))
            if label_formula:
                item["labelRankIc"] = M.mean(M.rank_correlation(preds[used], train_target[used], minimum=MIN_NAMES))
    missing = int((owner[splits[0].test_bars[0]:] < 0).sum())
    if preflight:
        return {"windows": windows_summary, "missingPeriods": missing}
    if not fitted_windows or not np.isfinite(preds).any():
        raise ValueError(next((r["skipped"] for r in windows_summary if r["skipped"]),
                              t("No finite out-of-sample predictions.")))
    importances /= fitted_windows
    feat_imp = sorted(
        [{"feature": feat_names[i], "importance": float(importances[i])} for i in range(n_feat)],
        key=lambda r: r["importance"],
        reverse=True,
    )
    return {
        "mode": "tabular_ml",
        "algorithm": algorithm,
        "signal": preds,
        "baselineSignal": baseline_preds,
        "featureNames": feat_names,
        "featureImportance": feat_imp,
        "windows": windows_summary,
        "missingPeriods": missing,
        "sourceWindow": owner + 1,
        "splits": splits,
    }


# ---------------------------------------------------------------------------------------------------------------- Mode 4: Custom Code + On-Demand Lookahead Check
class SignalCodeData:
    """Clean read-only data view passed to custom Signal `compute(data)` code."""

    def __init__(self, panel: SignalPanel):
        self._panel = panel
        self.dates = panel.dates
        self.columns = list(panel.columns)
        self.info = {"timeframe": panel.info.get("timeframe", "1d"), "annualization": panel.annualization,
                     "instruments": [{key: item[key] for key in ("instrumentId", "column", "venueId", "calendarId", "currency")
                                      if key in item} for item in panel.info["instruments"]]}
        self.timeframe = panel.info.get("timeframe", "1d")
        self.annualization = panel.annualization

    def _field_frame(self, key: str) -> pd.DataFrame:
        arr = self._panel.fields.get(key)
        if arr is None:
            return self._panel.frame(np.full(self._panel.shape, np.nan, dtype=np.float64))
        return self._panel.frame(arr)

    @property
    def open(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields["open"])
    @property
    def high(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields["high"])
    @property
    def low(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields["low"])
    @property
    def close(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields["close"])
    @property
    def volume(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields["volume"])
    @property
    def raw_open(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields.get("raw_open", self._panel.fields["open"]))
    @property
    def raw_high(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields.get("raw_high", self._panel.fields["high"]))
    @property
    def raw_low(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields.get("raw_low", self._panel.fields["low"]))
    @property
    def raw_close(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields.get("raw_close", self._panel.fields["close"]))
    @property
    def raw_volume(self) -> pd.DataFrame: return self._panel.frame(self._panel.fields.get("raw_volume", self._panel.fields["volume"]))
    @property
    def turnover(self) -> pd.DataFrame: return self._field_frame("turnover")
    @property
    def buy_volume(self) -> pd.DataFrame: return self._field_frame("buy_volume")
    @property
    def sell_volume(self) -> pd.DataFrame: return self._field_frame("sell_volume")
    @property
    def delta(self) -> pd.DataFrame: return self._field_frame("delta")
    @property
    def spread(self) -> pd.DataFrame: return self._field_frame("spread")
    @property
    def open_interest(self) -> pd.DataFrame: return self._field_frame("open_interest")
    @property
    def open_interest_value(self) -> pd.DataFrame: return self._field_frame("open_interest_value")
    @property
    def taker_volume(self) -> pd.DataFrame: return self._field_frame("taker_volume")
    @property
    def long_short_account_ratio(self) -> pd.DataFrame: return self._field_frame("long_short_account_ratio")
    @property
    def long_account_ratio(self) -> pd.DataFrame: return self._field_frame("long_account_ratio")
    @property
    def short_account_ratio(self) -> pd.DataFrame: return self._field_frame("short_account_ratio")
    @property
    def top_trader_account_ratio(self) -> pd.DataFrame: return self._field_frame("top_trader_account_ratio")
    @property
    def top_trader_long_account(self) -> pd.DataFrame: return self._field_frame("top_trader_long_account")
    @property
    def top_trader_short_account(self) -> pd.DataFrame: return self._field_frame("top_trader_short_account")
    @property
    def top_trader_position_ratio(self) -> pd.DataFrame: return self._field_frame("top_trader_position_ratio")
    @property
    def top_trader_long_position(self) -> pd.DataFrame: return self._field_frame("top_trader_long_position")
    @property
    def top_trader_short_position(self) -> pd.DataFrame: return self._field_frame("top_trader_short_position")
    @property
    def liq_long(self) -> pd.DataFrame: return self._field_frame("liq_long")
    @property
    def liq_short(self) -> pd.DataFrame: return self._field_frame("liq_short")
    @property
    def liq_total(self) -> pd.DataFrame: return self._field_frame("liq_total")
    @property
    def liq_net(self) -> pd.DataFrame: return self._field_frame("liq_net")
    @property
    def liq_count(self) -> pd.DataFrame: return self._field_frame("liq_count")
    @property
    def funding_rate(self) -> pd.DataFrame: return self._field_frame("funding_rate")
    @property
    def mark_open(self) -> pd.DataFrame: return self._field_frame("mark_open")
    @property
    def mark_high(self) -> pd.DataFrame: return self._field_frame("mark_high")
    @property
    def mark_low(self) -> pd.DataFrame: return self._field_frame("mark_low")
    @property
    def mark_close(self) -> pd.DataFrame: return self._field_frame("mark_close")
    @property
    def index_open(self) -> pd.DataFrame: return self._field_frame("index_open")
    @property
    def index_high(self) -> pd.DataFrame: return self._field_frame("index_high")
    @property
    def index_low(self) -> pd.DataFrame: return self._field_frame("index_low")
    @property
    def index_close(self) -> pd.DataFrame: return self._field_frame("index_close")
    @property
    def premium(self) -> pd.DataFrame: return self._field_frame("premium")
    @property
    def premium_open(self) -> pd.DataFrame: return self._field_frame("premium_open")
    @property
    def premium_high(self) -> pd.DataFrame: return self._field_frame("premium_high")
    @property
    def premium_low(self) -> pd.DataFrame: return self._field_frame("premium_low")
    @property
    def premium_close(self) -> pd.DataFrame: return self._field_frame("premium_close")
    @property
    def is_st(self) -> pd.DataFrame: return self._field_frame("is_st")
    @property
    def margin_balance(self) -> pd.DataFrame: return self._field_frame("margin_balance")
    @property
    def margin_buy(self) -> pd.DataFrame: return self._field_frame("margin_buy")
    @property
    def margin_net_buy(self) -> pd.DataFrame: return self._field_frame("margin_net_buy")
    @property
    def short_balance(self) -> pd.DataFrame: return self._field_frame("short_balance")
    @property
    def margin_total(self) -> pd.DataFrame: return self._field_frame("margin_total")
    @property
    def vwap(self) -> pd.DataFrame: return self._panel.frame(self._panel.derived("vwap"))
    @property
    def amount(self) -> pd.DataFrame: return self._panel.frame(self._panel.derived("amount"))
    @property
    def size(self) -> pd.DataFrame: return self._panel.frame(self._panel.derived("size"))
    @property
    def shares(self) -> pd.DataFrame: return self._panel.frame(self._panel.derived("shares"))
    @property
    def industry(self) -> pd.DataFrame | None: return self._panel.industry

    def extra(self, name: str) -> Any:
        """Return aligned DataFrame for any panel extra field, or the raw frozen extra dict for container names."""
        from .panel import ALIGNED_EXTRA_FIELDS

        key = name[1:] if name.startswith("$") else name
        if key in self._panel.fields:
            return self._panel.frame(self._panel.fields[key])
        if key in self._panel.raw_extras:
            return self._panel.raw_extras[key]
        if key in ALIGNED_EXTRA_FIELDS or key.startswith("derived."):
            return self._field_frame(key)
        return None

    def derived(self, provider: str, key: str) -> pd.DataFrame:
        """Return causally aligned DataFrame for a configured ``derived.<provider>.<key>`` series."""
        direct = f"derived.{provider}.{key}"
        if direct in self._panel.fields:
            return self._panel.frame(self._panel.fields[direct])
        alt = f"derived.{provider}:{key}"
        if alt in self._panel.fields:
            return self._panel.frame(self._panel.fields[alt])
        raw_derived = self._panel.raw_extras.get("derived_value")
        by_alias = raw_derived.get("byInstrument") if isinstance(raw_derived, dict) else None
        if isinstance(by_alias, dict):
            for alias, spec in by_alias.items():
                if isinstance(spec, dict) and spec.get("provider") == provider and spec.get("key") == key:
                    field_key = f"derived.{alias}"
                    if field_key in self._panel.fields:
                        return self._panel.frame(self._panel.fields[field_key])
        return self._field_frame(direct)

    @property
    def fundamentals(self) -> dict[str, pd.DataFrame]:
        from ..fundamentals import RAW_FIN_NAME_PREFIX, STANDARD_FINANCIAL_METRICS

        out: dict[str, pd.DataFrame] = {}
        for metric in STANDARD_FINANCIAL_METRICS:
            if metric in self._panel.fields:
                out[metric] = self._panel.frame(self._panel.fields[metric])
        for key, arr in self._panel.fields.items():
            if key.startswith(RAW_FIN_NAME_PREFIX):
                out[key] = self._panel.frame(arr)
        return out

    def formula(self, expression: str) -> pd.DataFrame:
        return self._panel.frame(self._panel.formula(expression))

    def library(self, name: str) -> pd.DataFrame:
        if name not in self._panel.library:
            raise KeyError(f"Library input {name!r} is not attached to this signal run.")
        return self._panel.frame(self._panel.library[name])


def execute_signal_code(
    code_source: str,
    panel: SignalPanel,
    *,
    params: dict[str, Any] | None = None,
) -> np.ndarray:
    """Execute user signal code defining ``compute(data) -> DataFrame`` with bound parameters."""
    import sys

    if __package__ and __package__.count(".") >= 2:
        from ... import talyx_quant as _talyx_quant
        from ...quant_api import research as q_research
    else:
        import talyx_quant as _talyx_quant
        from quant_api import research as q_research

    sys.modules.setdefault("talyx_quant", _talyx_quant)
    q_research._bind_parameters(params or {})
    ns: dict[str, Any] = {"__name__": "__talyx_signal__"}
    exec(compile(code_source, "<signal_code>", "exec"), ns)  # noqa: S102
    compute_fn = ns.get("compute")
    if not callable(compute_fn):
        raise ValueError("Signal code must define a callable compute(data) function.")
    return panel.on_prices(lambda block: _signal_array(compute_fn(SignalCodeData(block)), block))


def _signal_array(raw_out, panel):
    if isinstance(raw_out, pd.DataFrame):
        aligned = raw_out.reindex(index=panel.dates, columns=panel.columns)
        arr = aligned.to_numpy(dtype=np.float64, copy=True)
    else:
        arr = np.array(raw_out, dtype=np.float64, copy=True)
        if arr.shape != panel.shape:
            raise ValueError(f"compute(data) returned shape {arr.shape}, expected {panel.shape}.")
    arr[~np.isfinite(arr)] = np.nan
    return arr


def check_signal_lookahead(
    code_source: str,
    panel: SignalPanel,
    *,
    params: dict[str, Any] | None = None,
    cutoff_fractions: tuple[float, ...] = (0.5, 0.75),
    tol: float = 1e-9,
) -> dict[str, Any]:
    """On-demand truncation consistency check for Signal `code` mode (non-blocking persisted badge).

    Runs `compute(data)` on the full panel and on prefix-truncated panels, verifying that
    historical outputs up to each cutoff are identical (catches future peeking / full-sample scaling).
    """
    full = execute_signal_code(code_source, panel, params=params)
    t_len = len(panel.labels)
    checked: list[dict[str, Any]] = []
    max_diff = 0.0
    offending_days: list[str] = []

    for frac in cutoff_fractions:
        cut = max(5, min(t_len - 1, int(round(t_len * frac))))
        if cut >= t_len:
            continue
        if any(check["cutoffBar"] == cut for check in checked):
            continue
        sub_panel = panel.truncate(cut)
        sub_out = execute_signal_code(code_source, sub_panel, params=params)
        full_prefix = full[:cut]
        both_nan = np.isnan(full_prefix) & np.isnan(sub_out)
        nan_mismatch = (np.isnan(full_prefix) != np.isnan(sub_out))
        diff = np.where(both_nan, 0.0, np.abs(full_prefix - sub_out))
        diff = np.where(nan_mismatch, np.inf, diff)
        cut_max = float(np.max(diff)) if diff.size else 0.0
        bad_rows = np.flatnonzero(np.any((diff > tol) | nan_mismatch, axis=1))
        if len(bad_rows):
            for r in bad_rows[:5]:
                day_str = str(panel.dates[int(r)].date())
                if day_str not in offending_days:
                    offending_days.append(day_str)
        if math.isfinite(cut_max):
            max_diff = max(max_diff, cut_max)
        else:
            max_diff = float("inf")
        checked.append({
            "cutoffBar": cut,
            "cutoffDate": str(panel.dates[cut - 1].date()),
            "mismatchBars": int(len(bad_rows)),
            "maxDiff": None if not math.isfinite(cut_max) else cut_max,
        })

    leaked = any(c["mismatchBars"] > 0 for c in checked)
    if checked and not np.allclose(full, execute_signal_code(code_source, panel, params=params),
                                  atol=tol, rtol=0, equal_nan=True):
        return {"status": "inconclusive", "reason": "non_deterministic", "checkedCutoffs": checked,
                "leaked": None, "maxDiff": None, "offendingDays": []}
    if not checked or not np.isfinite(full[:max(c["cutoffBar"] for c in checked)]).any():
        return {"status": "inconclusive", "reason": "insufficient_data", "checkedCutoffs": checked,
                "leaked": None, "maxDiff": None, "offendingDays": []}
    return {
        "status": "leak_detected" if leaked else "clean",
        "leaked": leaked,
        "checkedCutoffs": checked,
        "maxDiff": None if not math.isfinite(max_diff) else max_diff,
        "offendingDays": offending_days[:20],
        "scopeNote": "Truncation consistency check verifies custom code causality only.",
    }
