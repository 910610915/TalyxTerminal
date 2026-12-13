"""Unified Price Styles v1 defined once for Signal Research and Allocation.

Replaces naive ``cumsum(y^2)`` rolling sums with zero-cancellation rolling statistics
from ``formula.py``, masks by ``panel.member`` BEFORE computing equal-weighted market
returns and exposures, and permanently drops the 5 empty financial stubs.
"""
from __future__ import annotations

import warnings

import numpy as np

from . import formula as F

VERSION = "Price Styles v1"

MOMENTUM, SKIP, REVERSAL, VOLATILITY, BETA, RESIDUAL, LIQUIDITY = 252, 21, 21, 60, 252, 60, 20

STYLE_NAMES: tuple[str, ...] = (
    "Momentum",
    "Reversal",
    "Volatility",
    "Residual volatility",
    "Beta",
    "Liquidity",
    "Size",
)


def definitions(unit="day", shares=True):
    """The 7 unified price/volume styles (5 empty financial stubs permanently removed)."""
    u = unit
    price = [
        ("Momentum", f"12-1 month return: from {MOMENTUM} to {SKIP} {u}s back"),
        ("Reversal", f"Minus the return over the last {REVERSAL} {u}s"),
        ("Volatility", f"Volatility of {u}ly returns over {VOLATILITY} {u}s" if u != "day" else f"Volatility of daily returns over {VOLATILITY} days"),
        ("Residual volatility", f"Volatility over {RESIDUAL} {u}s of the return the {BETA}-{u} beta does not explain"),
        ("Beta", f"{BETA}-{u} beta to the member-masked equal-weighted mean return of the run's names"),
        ("Liquidity", f"Log of the {LIQUIDITY}-{u} mean turnover (real turnover preferred, else close * volume)"),
        (
            "Size",
            "Log market cap (raw close * shares outstanding)"
            if shares
            else "Turnover proxy: log 30-bar mean dollar volume (shares outstanding unavailable)",
        ),
    ]
    return [
        {
            "style": name,
            "family": "price",
            "measuredAs": text,
            **({"proxy": True} if name == "Size" and not shares else {}),
        }
        for name, text in price
    ]


_R = "($close / Ref($close, 1) - 1)"
_M = f"({_R} - CSDemean({_R}))"
_BETA = f"Cov({_R}, {_M}, {BETA}) / Var({_M}, {BETA})"
FORMULAS = {
    "Momentum": f"Ref($close, {SKIP}) / Ref($close, {MOMENTUM}) - 1",
    "Reversal": f"-($close / Ref($close, {REVERSAL}) - 1)",
    "Volatility": f"Std({_R}, {VOLATILITY})",
    "Residual volatility": f"Std({_R} - ({_BETA}) * {_M}, {RESIDUAL})",
    "Beta": _BETA,
    "Liquidity": f"Log(Mean($amount, {LIQUIDITY}))",
    "Size": "Log($size)",
}


def preset_formulas(unit="day"):
    """Each price style as a starting signal formula."""
    measured = {item["style"]: item["measuredAs"] for item in definitions(unit)}
    return [{"style": name, "measuredAs": measured[name], "formula": formula} for name, formula in FORMULAS.items()]


# ---------------------------------------------------------------------------------------------------------------- zero-cancellation rolling helpers
def rolling_std(values: np.ndarray, window: int, minimum: int) -> np.ndarray:
    """Zero-cancellation rolling standard deviation (ddof=1)."""
    return F.op_std(np.asarray(values, dtype=np.float64), int(window), min_periods=max(2, int(minimum)))


def rolling_mean(values: np.ndarray, window: int, minimum: int) -> np.ndarray:
    """Zero-cancellation rolling mean."""
    return F.op_mean(np.asarray(values, dtype=np.float64), int(window), min_periods=max(1, int(minimum)))


def rolling_beta(returns: np.ndarray, market: np.ndarray, window: int, minimum: int) -> np.ndarray:
    """Zero-cancellation rolling beta of each column to 1-D ``market`` over paired finite observations."""
    ret = np.asarray(returns, dtype=np.float64)
    mkt = np.asarray(market, dtype=np.float64)
    both = np.isfinite(ret) & np.isfinite(mkt)[:, None]
    r_masked = np.where(both, ret, np.nan)
    m_masked = np.where(both, np.broadcast_to(mkt[:, None], ret.shape), np.nan)
    cov = F.op_cov(r_masked, m_masked, int(window), min_periods=max(2, int(minimum)))
    var_m = F.op_var(m_masked, int(window), min_periods=max(2, int(minimum)))
    with np.errstate(divide="ignore", invalid="ignore"):
        beta = np.where(var_m > 0.0, cov / var_m, np.nan)
    beta[~np.isfinite(beta)] = np.nan
    return beta


def _shifted(values: np.ndarray, rows: int) -> np.ndarray:
    return F.op_ref(np.asarray(values, dtype=np.float64), int(rows))


# ---------------------------------------------------------------------------------------------------------------- styles computation
def price_styles(panel):
    """Compute the 7 member-masked Price Styles v1 arrays `(bars x names)`."""
    def compute():
        member = np.asarray(panel.member, dtype=bool)
        close = np.asarray(panel.fields["close"], dtype=np.float64).copy()
        close[~member] = np.nan
        returns = np.asarray(panel.derived("returns"), dtype=np.float64).copy()
        returns[~member] = np.nan
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            market = np.nanmean(returns, axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            momentum = _shifted(close, SKIP) / _shifted(close, MOMENTUM) - 1.0
            reversal = -(close / _shifted(close, REVERSAL) - 1.0)
        volatility = rolling_std(returns, VOLATILITY, VOLATILITY // 2)
        beta = rolling_beta(returns, market, BETA, BETA // 2)
        residual = rolling_std(returns - beta * market[:, None], RESIDUAL, RESIDUAL // 2)

        amount = np.asarray(panel.derived("amount"), dtype=np.float64).copy()
        amount[~member] = np.nan
        dollar = rolling_mean(amount, LIQUIDITY, LIQUIDITY // 2)
        size = np.asarray(panel.derived("size"), dtype=np.float64).copy()
        size[~member] = np.nan
        with np.errstate(invalid="ignore", divide="ignore"):
            liquidity = np.log(np.where(dollar > 0.0, dollar, np.nan))
            log_size = np.log(np.where(size > 0.0, size, np.nan))
        out = {
            "Momentum": np.array(momentum, dtype=np.float64, copy=True),
            "Reversal": np.array(reversal, dtype=np.float64, copy=True),
            "Volatility": np.array(volatility, dtype=np.float64, copy=True),
            "Residual volatility": np.array(residual, dtype=np.float64, copy=True),
            "Beta": np.array(beta, dtype=np.float64, copy=True),
            "Liquidity": np.array(liquidity, dtype=np.float64, copy=True),
            "Size": np.array(log_size, dtype=np.float64, copy=True),
        }
        for value in out.values():
            value[~np.isfinite(value)] = np.nan
            value[~member] = np.nan
        return out

    return panel.cached(("styles", VERSION), compute)


def _zscore_rows(x: np.ndarray) -> np.ndarray:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        mean = np.nanmean(x, axis=1, keepdims=True)
        std = np.nanstd(x, axis=1, keepdims=True)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = np.where(std > 0.0, (x - mean) / std, np.nan)
    return out


def residual_of(values, styles, minimum=20):
    """Cross-sectional residual of ``values`` on the 7 z-scored price styles each day."""
    exposures = np.stack([_zscore_rows(item) for item in styles.values()], axis=2)
    out = np.full_like(values, np.nan, dtype=np.float64)
    have = ~np.isnan(values)
    for t in range(len(values)):
        x = exposures[t][:, (~np.isnan(exposures[t]) & have[t][:, None]).sum(axis=0) >= minimum]
        ok = have[t] & ~np.isnan(x).any(axis=1)
        if ok.sum() < max(minimum, x.shape[1] + 2):
            continue
        design = np.column_stack([np.ones(int(ok.sum())), x[ok]])
        coef, *_ = np.linalg.lstsq(design, values[t, ok], rcond=None)
        out[t, ok] = values[t, ok] - design @ coef
    return out
