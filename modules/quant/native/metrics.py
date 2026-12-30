"""Measures and statistical metrics defined once for Quant.

Every Quant environment imports this file: worker processes (as ``native.metrics``)
and the Host (as ``modules.quant.native.metrics``). Uses only the standard library,
numpy, and optional bottleneck/pandas. Annualization takes the bars-per-year of the
instruments' trading calendar from Market (never hardcoded).
"""
from __future__ import annotations

import math

import numpy as np

try:
    import bottleneck as _bn
except ImportError:  # pragma: no cover - depends on the environment
    _bn = None

SHUFFLES = 1000
SHUFFLE_SEED = 7
DEFAULT_TRADE_BPS = 5.0
DEFAULT_BORROW_PCT = 0.3
IMPACT_COEFFICIENT = 0.3
RUN_MINIMUM = 60  # daily returns a run needs before anything is annualized from it
HIGH_DIM_RATIO = 0.8  # N / T threshold above which DSR flags a high-dimensional estimate notice
CALC_EPOCH = 2  # Monotonic calculation-methodology epoch stamped on new runs & snapshots


# ---------------------------------------------------------------------------------------------------------------- numbers
def finite(value):
    """Return a float, or None for missing, infinite, and NaN values."""
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def rank_rows(values):
    """Average ranks (1 = lowest) along each row of a 2-D array; NaN stays NaN."""
    values = np.asarray(values, dtype=float)
    if _bn is not None:
        return _bn.nanrankdata(values, axis=1)
    import pandas as pd
    return pd.DataFrame(values).rank(axis=1, method="average").to_numpy()


def row_correlation(left, right, minimum=3):
    """Pearson correlation of two 2-D arrays row by row over finite pairs; rows with fewer than ``minimum`` pairs are NaN."""
    left, right = np.asarray(left, dtype=float), np.asarray(right, dtype=float)
    both = ~np.isnan(left) & ~np.isnan(right)
    count = both.sum(axis=1).astype(float)
    a, b = np.where(both, left, 0.0), np.where(both, right, 0.0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean_a = a.sum(axis=1) / count
        mean_b = b.sum(axis=1) / count
        da = np.where(both, left - mean_a[:, None], 0.0)
        db = np.where(both, right - mean_b[:, None], 0.0)
        out = (da * db).sum(axis=1) / np.sqrt((da * da).sum(axis=1) * (db * db).sum(axis=1))
    out[count < minimum] = np.nan
    return out


def rank_correlation(left, right, minimum=3):
    """Spearman correlation row by row among the names where both rows are finite."""
    left, right = np.asarray(left, dtype=float), np.asarray(right, dtype=float)
    both = ~np.isnan(left) & ~np.isnan(right)
    return row_correlation(rank_rows(np.where(both, left, np.nan)), rank_rows(np.where(both, right, np.nan)), minimum)


class RankBasis:
    """Pre-sorted row orders and tie runs for fast repeated subset ranking of a 2-D array."""

    def __init__(self, values):
        values = np.asarray(values, dtype=float)
        rows, n = values.shape
        order = np.argsort(values, axis=1, kind="stable")
        ordered = np.take_along_axis(values, order, axis=1)
        first = np.ones(values.shape, dtype=bool)
        first[:, 1:] = ordered[:, 1:] != ordered[:, :-1]
        offset = (np.arange(rows, dtype=np.int64) * n)[:, None]
        self.shape = values.shape
        self.order = (order + offset).astype(np.int32).ravel()
        self.before = self.end = None
        if not first.all():
            index = np.broadcast_to(np.arange(n), values.shape)
            last = np.ones(values.shape, dtype=bool)
            last[:, :-1] = first[:, 1:]
            start = np.maximum.accumulate(np.where(first, index, 0), axis=1)
            end = np.minimum.accumulate(np.where(last, index, n - 1)[:, ::-1], axis=1)[:, ::-1]
            self.before = np.where(start > 0, start - 1 + offset, -1).astype(np.int32).ravel()
            self.end = (end + offset).astype(np.int32).ravel()

    def ranks(self, mask):
        """Average ranks (1 = lowest) among cells of each row where ``mask`` is True; NaN elsewhere."""
        member = np.asarray(mask, dtype=bool).ravel()[self.order]
        count = np.cumsum(member.reshape(self.shape), axis=1, dtype=np.float64).ravel()
        if self.before is not None:
            count = (np.where(self.before >= 0, count[self.before], 0.0) + 1 + count[self.end]) * 0.5
        out = np.empty(member.size)
        out[self.order] = np.where(member, count, np.nan)
        return out.reshape(self.shape)


def rank_correlation_on(left, left_basis, right, right_basis, minimum=3):
    """Spearman correlation row by row using precomputed ``RankBasis`` objects."""
    both = ~np.isnan(left) & ~np.isnan(right)
    return row_correlation(left_basis.ranks(both), right_basis.ranks(both), minimum)


def held(close):
    """Forward-fill prices along time axis so halted/delisted positions hold their last price."""
    import pandas as pd
    return pd.DataFrame(np.asarray(close, dtype=float)).ffill().to_numpy()


def forward_returns(close, holding, delay=0):
    """Forward return over ``holding`` bars starting ``delay`` bars ahead on held prices."""
    close = held(close)
    out = np.full_like(close, np.nan)
    start, end = delay, delay + holding
    if end < len(close):
        with np.errstate(invalid="ignore", divide="ignore"):
            out[:len(close) - end] = close[end:] / close[start:len(close) - holding] - 1
    out[~np.isfinite(out)] = np.nan
    return out


def mean(series):
    series = np.asarray(series, dtype=float)
    series = series[~np.isnan(series)]
    return float(series.mean()) if len(series) else None


def newey_west_lags(observations, holding=1):
    """Overlap-aware Bartlett bandwidth for ``holding``-period overlapping returns.

    For ``holding <= 1``, returns 0 (standard unadjusted variance). For ``holding > 1``,
    uses ``max(4 * (holding - 1), floor(4 * (n / 100)^(2/9)))`` capped to preserve
    small-sample stability, reducing Bartlett kernel attenuation bias from ~32% to ~5%
    while strictly preserving positive semi-definiteness.
    """
    n = int(observations)
    h = max(int(holding), 1)
    if h <= 1 or n < 3:
        return 0
    nw94 = int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
    raw = max(4 * (h - 1), nw94)
    cap = min(n - 1, max(h - 1, n // 3))
    return max(0, min(raw, cap))


def newey_west_t(series, lags):
    """Newey-West t-statistic with Bartlett weights preserving time spacing across NaN gaps."""
    arr = np.asarray(series, dtype=float)
    valid = np.isfinite(arr)
    n = int(valid.sum())
    if n < 3:
        return None
    mu = float(arr[valid].mean())
    centred = np.where(valid, arr - mu, 0.0)
    max_lag = min(max(int(lags), 0), len(arr) - 1)
    variance = float(centred @ centred) / n
    for lag in range(1, max_lag + 1):
        variance += 2.0 * (1.0 - lag / (max_lag + 1)) * float(centred[lag:] @ centred[:-lag]) / n
    if variance <= 0.0 or not math.isfinite(variance):
        return None
    return float(mu / math.sqrt(variance / n))


def annual_mean(per_bar, annualization):
    value = mean(per_bar)
    return None if value is None else value * annualization


def signal_years(dates, ic, net, annualization, holding):
    """Calendar-year breakdown of a signal's daily rank IC, Newey-West t, and compounded annualized net return."""
    ic, net = np.asarray(ic, dtype=float), np.asarray(net, dtype=float)
    years = np.asarray(dates.year)
    first, last = dates[0], dates[-1]
    out = []
    for year in sorted(set(years[np.isfinite(ic)].tolist())):
        inside = years == year
        values = ic[inside & np.isfinite(ic)]
        whole = not (year == first.year and (first.month > 1 or first.day > 7)) and not (
            year == last.year and (last.month < 12 or last.day < 24)
        )
        out.append({
            "year": int(year),
            "whole": bool(whole),
            "days": int(len(values)),
            "rankIc": float(values.mean()),
            "t": newey_west_t(ic[inside], newey_west_lags(len(values), holding)),
            "longShortNet": cagr(net[inside], annualization),
        })
    return out


def sharpe(per_bar, annualization, risk_free_per_bar=0.0):
    """Annualized Sharpe ratio of per-bar returns above the risk-free rate."""
    series = np.asarray(per_bar, dtype=float)
    rate = np.broadcast_to(np.asarray(risk_free_per_bar, dtype=float), series.shape)
    if not np.isfinite(rate).all():
        return None
    keep = ~np.isnan(series) & ~np.isnan(rate)
    series = series[keep] - rate[keep]
    if len(series) < 2:
        return None
    deviation = series.std(ddof=1)
    return finite(series.mean() / deviation * math.sqrt(annualization)) if deviation > 0 else None


def _equity_path(per_bar):
    """Compounded equity curve starting from 1.0 with bankruptcy floor at 0.0."""
    factors = 1.0 + np.nan_to_num(np.asarray(per_bar, dtype=float))
    bankrupt = np.where(factors <= 0.0)[0]
    if len(bankrupt):
        factors = factors.copy()
        factors[bankrupt[0]:] = 0.0
    return np.cumprod(factors)


def drawdown_path(equity, initial):
    """Drawdown at each observed equity, floored at 0.0, including initial capital in peak."""
    values = np.maximum(np.asarray(equity, dtype=float), 0.0)
    peaks = np.fmax.accumulate(np.r_[max(float(initial), 0.0), values])[1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(peaks > 0, values / peaks - 1, 0.0)


def max_drawdown(per_bar):
    """Deepest fall from peak of the compounded equity path, as a negative share."""
    series = np.asarray(per_bar, dtype=float)
    if not len(series):
        return None
    path = _equity_path(series)
    return finite(drawdown_path(path, 1.0).min())


def compounded(per_bar):
    """Cumulative compounded return of per-bar returns with bankruptcy floor at -1.0."""
    return _equity_path(per_bar) - 1.0


def replaced_share(members, holding):
    """Share of each row's members not present ``holding`` rows earlier."""
    members = np.asarray(members, dtype=bool)
    before = np.zeros_like(members)
    before[holding:] = members[:-holding] if holding else members
    count = members.sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = (members & ~before).sum(axis=1) / count
    out[(count == 0) | (np.arange(len(members)) < holding)] = np.nan
    return out


# ---------------------------------------------------------------------------------------------------------------- costs
def borrow_per_bar(borrow_pct, annualization):
    return borrow_pct / 100 / annualization


def break_even_bps(gross_per_bar, traded_per_bar):
    gross, traded = mean(gross_per_bar), mean(traded_per_bar)
    if gross is None or not traded:
        return None
    return gross / traded * 1e4


# ---------------------------------------------------------------------------------------------------------------- strategy measures & C10 DSR
def _normal_cdf(value):
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _normal_ppf(p):
    """Inverse standard normal CDF (Acklam's approximation, |error| < 1.2e-9)."""
    if not 0.0 < p < 1.0:
        return math.copysign(math.inf, p - 0.5)
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00)
    low = 0.02425
    if p < low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > 1.0 - low:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)


def probabilistic_sharpe(per_period, observations, skew, kurtosis, benchmark=0.0):
    """Probability the true per-period Sharpe exceeds ``benchmark`` (Bailey & Lopez de Prado)."""
    if per_period is None or skew is None or kurtosis is None or observations is None or observations < 3:
        return None
    variance = 1.0 - skew * per_period + (kurtosis - 1.0) / 4.0 * per_period ** 2
    if variance <= 0.0:
        return None
    return _normal_cdf((per_period - benchmark) * math.sqrt(observations - 1) / math.sqrt(variance))


def expected_max_sharpe(tries, observations, variance=None):
    """Expected maximum per-period Sharpe under the null among ``tries`` (float, no int truncation) effective trials.

    Clamps to ``>= 0.0`` when ``1 < tries < 2`` (or whenever the asymptotic formula produces a negative threshold).
    """
    if observations is None or observations < 3:
        return None
    n_eff = float(tries) if tries is not None else 1.0
    if not math.isfinite(n_eff) or n_eff <= 1.0:
        return 0.0
    gamma = 0.5772156649015329
    spread = math.sqrt(variance if variance is not None and variance > 0.0 else 1.0 / observations)
    expected = spread * ((1.0 - gamma) * _normal_ppf(1.0 - 1.0 / n_eff) + gamma * _normal_ppf(1.0 - 1.0 / (n_eff * math.e)))
    return max(0.0, expected)


def deflated_sharpe(per_period, observations, skew, kurtosis, tries, variance=None):
    """Probabilistic Sharpe against ``sr_star = expected_max_sharpe(tries, observations, variance)``.

    Preserves fractional ``tries`` (no ``int()`` truncation) and enforces ``sr_star >= 0.0`` when ``1 < tries < 2``.
    """
    if per_period is None or observations is None or observations < 3:
        return None
    sr_star = expected_max_sharpe(tries, observations, variance)
    if sr_star is None:
        return None
    return probabilistic_sharpe(per_period, observations, skew, kurtosis, sr_star)


def effective_trials(returns_matrix, *, trade_counts=None):
    """Approximate Frobenius-based effective independent trials for a sweep return matrix ``(T, N_raw)``.

    Drops zero-trade and zero-variance cells, standardizes with ``ddof=0`` so sample correlation
    ``C = (Z^T Z) / T`` has exact unit diagonal, and computes:
        ``F_hat_sq = max(N, ||C||_F^2 - N * (N - 1) / (T - 1))``
        ``n_eff = min(N, N^2 / F_hat_sq)`` (float, never truncated to int).

    Flags ``highDimNotice = True`` when ``N >= 0.8 * T``.
    """
    arr = np.asarray(returns_matrix, dtype=float)
    if arr.ndim != 2:
        raise ValueError("returns_matrix must be a 2-D array of shape (observations, trials)")
    t_raw, n_raw = arr.shape
    if n_raw == 0 or t_raw < 3:
        return {
            "nRaw": int(n_raw),
            "nValid": 0,
            "nDropped": int(n_raw),
            "observations": int(t_raw),
            "frobeniusSq": None,
            "debiasedFrobeniusSq": None,
            "nEffective": 0.0,
            "highDimNotice": False,
            "validMask": np.zeros(n_raw, dtype=bool),
        }

    if trade_counts is not None:
        counts = np.asarray(trade_counts)
        if counts.shape != (n_raw,):
            raise ValueError("trade_counts length must match number of columns in returns_matrix")
        has_trades = counts > 0
    else:
        has_trades = np.ones(n_raw, dtype=bool)

    finite_counts = np.isfinite(arr).sum(axis=0)
    candidate_mask = has_trades & (finite_counts >= 3)
    if not np.any(candidate_mask):
        return {
            "nRaw": int(n_raw),
            "nValid": 0,
            "nDropped": int(n_raw),
            "observations": 0,
            "frobeniusSq": None,
            "debiasedFrobeniusSq": None,
            "nEffective": 0.0,
            "highDimNotice": False,
            "validMask": np.zeros(n_raw, dtype=bool),
        }

    # Align on rows where every candidate column is finite.
    cand_cols = arr[:, candidate_mask]
    common_rows = np.isfinite(cand_cols).all(axis=1)
    aligned = cand_cols[common_rows]
    t_obs = int(aligned.shape[0])
    if t_obs < 3:
        return {
            "nRaw": int(n_raw),
            "nValid": 0,
            "nDropped": int(n_raw),
            "observations": t_obs,
            "frobeniusSq": None,
            "debiasedFrobeniusSq": None,
            "nEffective": 0.0,
            "highDimNotice": False,
            "validMask": np.zeros(n_raw, dtype=bool),
        }

    stds = aligned.std(axis=0, ddof=0)
    nonzero_sub = np.isfinite(stds) & (np.ptp(aligned, axis=0) > 0.0) & (stds > 0.0)
    # Identical paths are one experiment. Hash their exact bytes before the
    # finite-sample correction (a repeated column has no null-correlation bias).
    seen = set()
    for i in np.flatnonzero(nonzero_sub):
        key = aligned[:, i].tobytes()
        if key in seen:
            nonzero_sub[i] = False
        seen.add(key)
    valid_mask = np.zeros(n_raw, dtype=bool)
    valid_mask[np.flatnonzero(candidate_mask)[nonzero_sub]] = True
    n_valid = int(valid_mask.sum())
    n_dropped = int(n_raw - n_valid)

    if n_valid == 0:
        return {
            "nRaw": int(n_raw),
            "nValid": 0,
            "nDropped": n_dropped,
            "observations": t_obs,
            "frobeniusSq": None,
            "debiasedFrobeniusSq": None,
            "nEffective": 0.0,
            "highDimNotice": False,
            "validMask": valid_mask,
        }
    if n_valid == 1:
        return {
            "nRaw": int(n_raw),
            "nValid": 1,
            "nDropped": n_dropped,
            "observations": t_obs,
            "frobeniusSq": 1.0,
            "debiasedFrobeniusSq": 1.0,
            "nEffective": 1.0,
            "highDimNotice": False,
            "validMask": valid_mask,
        }

    valid_data = aligned[:, nonzero_sub]
    means = valid_data.mean(axis=0, keepdims=True)
    z = (valid_data - means) / stds[nonzero_sub][None, :]
    # Exact ||C||_F^2 where C = (Z^T Z) / T. Use the smaller Gram matrix for speed.
    if n_valid <= t_obs:
        corr = (z.T @ z) / float(t_obs)
        frob_sq = float(np.sum(corr * corr))
    else:
        gram = (z @ z.T) / float(t_obs)
        frob_sq = float(np.sum(gram * gram))

    bias = float(n_valid * (n_valid - 1)) / float(t_obs - 1)
    debiased = max(float(n_valid), frob_sq - bias)
    n_eff = min(float(n_valid), float(n_valid * n_valid) / debiased)
    high_dim = n_valid >= HIGH_DIM_RATIO * t_obs
    return {
        "nRaw": int(n_raw),
        "nValid": n_valid,
        "nDropped": n_dropped,
        "observations": t_obs,
        "frobeniusSq": frob_sq,
        "debiasedFrobeniusSq": debiased,
        "nEffective": n_eff,
        "highDimNotice": bool(high_dim),
        "validMask": valid_mask,
    }


def sweep_deflated_sharpe(returns_matrix, selected_index, *, trade_counts=None, risk_free_per_bar=0.0):
    """Compute estimated Frobenius DSR summary for one cell ``selected_index`` inside a sweep return matrix."""
    arr = np.asarray(returns_matrix, dtype=float)
    rf = np.broadcast_to(np.asarray(risk_free_per_bar, dtype=float), (arr.shape[0],))
    constant = np.ptp(arr, axis=0) == 0
    arr = arr - rf[:, None]
    arr[:, constant] = np.nan
    if 0 <= selected_index < arr.shape[1] and selected_index:
        # Keep the selected representative even when another candidate has
        # exactly the same returns.
        arr[:, [0, selected_index]] = arr[:, [selected_index, 0]]
        if trade_counts is not None:
            trade_counts = np.array(trade_counts, copy=True)
            trade_counts[[0, selected_index]] = trade_counts[[selected_index, 0]]
        selected_index = 0
    eff = effective_trials(arr, trade_counts=trade_counts)
    valid_mask = eff["validMask"]
    if selected_index < 0 or selected_index >= arr.shape[1] or not valid_mask[selected_index]:
        return {
            "dsr": None,
            "srStar": None,
            "nEffective": eff["nEffective"],
            "nValid": eff["nValid"],
            "nDropped": eff["nDropped"],
            "observations": eff["observations"],
            "highDimNotice": eff["highDimNotice"],
        }

    valid_arr = arr[:, valid_mask]
    common_rows = np.isfinite(valid_arr).all(axis=1)
    aligned_all = arr[common_rows]
    shape = moments(aligned_all[:, selected_index])
    valid_excess = aligned_all[:, valid_mask]
    per_period_all = valid_excess.mean(axis=0) / valid_excess.std(axis=0, ddof=1)
    finite_sr = per_period_all[np.isfinite(per_period_all)]
    sr_variance = float(np.var(finite_sr, ddof=1)) if len(finite_sr) >= 2 else None

    sr_star = expected_max_sharpe(eff["nEffective"], shape["observations"], variance=sr_variance)
    dsr = probabilistic_sharpe(shape["perPeriod"], shape["observations"], shape["skew"], shape["kurtosis"], sr_star) if sr_star is not None else None
    return {
        "dsr": dsr,
        "srStar": sr_star,
        "nEffective": eff["nEffective"],
        "nValid": eff["nValid"],
        "nDropped": eff["nDropped"],
        "observations": eff["observations"],
        "highDimNotice": eff["highDimNotice"],
    }


def path_drawdown(pnls, capital):
    path = capital + np.cumsum(np.asarray(pnls, dtype=float))
    return float(drawdown_path(path, capital).min(initial=0.0))


def shuffled_drawdown(pnls, capital, shuffles=SHUFFLES, seed=SHUFFLE_SEED):
    pnls = np.asarray(pnls, dtype=float)
    rng = np.random.default_rng(seed)
    drawdowns = np.array([path_drawdown(rng.permutation(pnls), capital) for _ in range(shuffles)])
    return {"actual": path_drawdown(pnls, capital), "p95": float(np.quantile(drawdowns, 0.05))}


def drawdown_episodes(equity, limit=10):
    values = np.maximum(equity.to_numpy(dtype=float), 0.0)
    falls = drawdown_path(values, values[0]) if len(values) else []
    dates = equity.index
    episodes, peak_at, trough_at, depth = [], 0, 0, 0.0
    for index in range(1, len(values)):
        if values[index] >= values[peak_at]:
            if depth < 0:
                episodes.append((depth, peak_at, trough_at, index))
            peak_at, trough_at, depth = index, index, 0.0
            continue
        fall = falls[index]
        if fall < depth:
            depth, trough_at = fall, index
    if depth < 0:
        episodes.append((depth, peak_at, trough_at, None))
    episodes.sort()

    def day(at):
        return dates[at].strftime("%Y-%m-%d")

    return [{
        "depth": finite(depth),
        "peak": day(peak),
        "trough": day(trough),
        "recovered": day(back) if back is not None else None,
        "days": int((dates[back if back is not None else len(dates) - 1] - dates[peak]).days),
    } for depth, peak, trough, back in episodes[:limit]]


# ---------------------------------------------------------------------------------------------------------------- a run's statistics
def returns_of(equity):
    """Daily returns of an equity series led by starting capital, floored at 0.0 to prevent bankruptcy sign flips."""
    equity = np.asarray(equity, dtype=float)
    if len(equity) <= 1:
        return np.array([], dtype=float)
    floored = np.maximum(equity, 0.0)
    prev = floored[:-1]
    curr = floored[1:]
    out = np.zeros(len(prev), dtype=float)
    alive = prev > 0.0
    out[alive] = curr[alive] / prev[alive] - 1.0
    return out


def excess_of(per_bar, risk_free_per_bar):
    if risk_free_per_bar is None or not np.isfinite(risk_free_per_bar).all():
        return None
    series = np.asarray(per_bar, dtype=float)
    return series - np.broadcast_to(np.asarray(risk_free_per_bar, dtype=float), series.shape)


def sortino(per_bar, annualization, risk_free_per_bar=0.0):
    excess = excess_of(per_bar, risk_free_per_bar)
    if excess is None:
        return None
    excess = excess[~np.isnan(excess)]
    if len(excess) < 2:
        return None
    downside = math.sqrt(float((np.minimum(excess, 0.0) ** 2).mean()))
    return finite(excess.mean() / downside * math.sqrt(annualization)) if downside > 0 else None


def volatility(per_bar, annualization):
    series = np.asarray(per_bar, dtype=float)
    series = series[~np.isnan(series)]
    return finite(series.std(ddof=1) * math.sqrt(annualization)) if len(series) > 1 else None


def cagr(per_bar, annualization):
    """``(final / initial)^(A / n) - 1`` with bankruptcy floor at equity 0.0 (returning -1.0 when wiped out)."""
    series = np.asarray(per_bar, dtype=float)
    series = series[~np.isnan(series)]
    if len(series) < 2:
        return None
    if np.any(series <= -1.0):
        return -1.0
    growth = float(np.prod(1.0 + series))
    if not math.isfinite(growth):
        return None
    if growth <= 0.0:
        return -1.0
    exp = float(annualization) / float(len(series))
    try:
        log_val = math.log(growth) * exp
        if log_val > 709.0:
            return None
        return finite(math.exp(log_val) - 1.0)
    except OverflowError:
        return None


def equity_drawdown(equity):
    equity = np.asarray(equity, dtype=float)
    if not len(equity):
        return None
    return finite(drawdown_path(equity, equity[0]).min())


def calmar(cagr_value, drawdown):
    return finite(cagr_value / abs(drawdown)) if cagr_value is not None and drawdown is not None and drawdown < 0 else None


def moments(per_bar):
    series = np.asarray(per_bar, dtype=float)
    series = series[~np.isnan(series)]
    if len(series) < 3 or series.std(ddof=1) == 0:
        return {"observations": len(series), "perPeriod": None, "skew": None, "kurtosis": None}
    deviation = series.std(ddof=1)
    centred = series - series.mean()
    return {
        "observations": len(series),
        "perPeriod": finite(series.mean() / deviation),
        "skew": finite((centred ** 3).mean() / deviation ** 3),
        "kurtosis": finite((centred ** 4).mean() / deviation ** 4),
    }


def value_at_risk(per_bar, level=0.95):
    series = np.asarray(per_bar, dtype=float)
    series = series[~np.isnan(series)]
    if not len(series):
        return None, None
    cut = float(np.quantile(series, 1 - level))
    return finite(cut), finite(series[series <= cut].mean())


def closed_trades(pnls):
    pnls = np.asarray(pnls, dtype=float)
    wins, losses = pnls[pnls > 0], pnls[pnls < 0]
    longest = run = 0
    for value in pnls:
        run = run + 1 if value < 0 else 0
        longest = max(longest, run)
    return {
        "closed": len(pnls),
        "winRate": finite(len(wins) / len(pnls)) if len(pnls) else None,
        "profitFactor": finite(wins.sum() / -losses.sum()) if len(losses) else None,
        "longestLosing": longest,
        "averageWin": finite(wins.mean()) if len(wins) else None,
        "averageLoss": finite(losses.mean()) if len(losses) else None,
    }


def run_statistics(equity, annualization, risk_free_per_bar, *, pnls, trades, traded=0.0, costs=None, benchmark=None):
    equity = np.asarray(equity, dtype=float)
    floored = np.maximum(equity, 0.0)
    returns = returns_of(floored)
    days = len(returns)
    years = days / annualization if days else None
    short, idle = days < RUN_MINIMUM, not trades
    excess = excess_of(returns, risk_free_per_bar)
    grow = cagr(returns, annualization)
    drawdown = equity_drawdown(floored)
    bench = cagr(benchmark, annualization) if benchmark is not None else None
    mean_equity = float(floored[1:].mean()) if days else None
    shape = moments(excess) if excess is not None else moments(returns)
    out = {
        "days": days,
        "shortSample": bool(short),
        "totalReturn": finite(floored[-1] / floored[0] - 1) if len(floored) > 1 and floored[0] else None,
        "cagr": grow,
        "volatility": volatility(returns, annualization),
        "maxDrawdown": drawdown,
        "calmar": calmar(grow, drawdown),
        "sharpe": sharpe(returns, annualization, risk_free_per_bar) if excess is not None else None,
        "sortino": sortino(returns, annualization, risk_free_per_bar) if excess is not None else None,
        "probabilisticSharpe": probabilistic_sharpe(shape["perPeriod"], shape["observations"], shape["skew"], shape["kurtosis"]) if excess is not None else None,
        "benchmarkCagr": bench,
        "overBenchmark": finite(grow - bench) if grow is not None and bench is not None else None,
        "turnover": finite(traded / 2 / mean_equity / years) if mean_equity and years else None,
        "costsAYear": finite(costs / mean_equity / years) if costs is not None and mean_equity and years else None,
        "trades": trades,
        "openAtEnd": trades - len(pnls),
        **{key: value for key, value in closed_trades(pnls).items() if key != "closed"},
    }
    if not np.isfinite(equity).all():
        for key in ("volatility", "maxDrawdown", "calmar", "sharpe", "sortino", "probabilisticSharpe", "turnover", "costsAYear", "overBenchmark", "cagr"):
            out[key] = None
    if idle:
        for key in ("sharpe", "sortino", "probabilisticSharpe"):
            out[key] = None
    return out
