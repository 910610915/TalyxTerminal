"""Stage 3 (SignalEvaluator) of the unified Signal Research 3-stage engine.

Enforces:
- Single `min_names = 3` shared by IC chart & IC summary table (`metrics.rank_correlation`).
- Explicit day counters: `predictedDays`, `labelledDays`, `validIcDays`, `constantPredictionDays`
  plus a neutral text notice when constant prediction days occur.
- Unified neutral `Summary` headline metrics: `rankIc`, `icir`, `longShortNet`, `turnover`.
- Exact 6 common tabs (`returns`, `ic`, `turnover`, `industrySize`, `styles`, `overlay`)
  + 1 conditional tab (`windows` for `tabular_ml` / `multi_factor`).
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from .. import metrics as M
from .. import styles as S
from ..i18n import t
from .panel import SignalPanel
from .portfolios import diagnostics, groups_for, simulate

MIN_NAMES = 3
DECAY_MAX_HOLDING = 20


def _clean_float(val) -> float | None:
    return M.finite(val)


def _curve(series):
    return [_clean_float(v) if observed else None for v, observed in zip(
        M.compounded(series), np.isfinite(series), strict=True)]


def _daily(values, panel, *, compound=True):
    # Intraday performance is annualized after compounding each trading session.
    index = pd.to_datetime(panel.trading_days, unit="D")
    series = pd.Series(values, index=index)
    if compound:
        return (series.add(1).groupby(level=0).prod(min_count=1) - 1).to_numpy()
    return series.groupby(level=0).sum(min_count=1).to_numpy()


def _format_bar_dates(panel: SignalPanel) -> list[str]:
    """Preserve full UTC ISO-8601 timestamps for intraday panels and YYYY-MM-DD for daily panels."""
    tf = str(panel.info.get("timeframe") or "1d").strip().lower()
    is_intraday = tf != "1d" or (len(panel.dates) > 1 and len({ts.date() for ts in panel.dates}) < len(panel.dates))
    if is_intraday:
        return [ts.strftime("%Y-%m-%dT%H:%M:%SZ") for ts in panel.dates]
    return [ts.strftime("%Y-%m-%d") for ts in panel.dates]


def evaluate_signal(
    panel: SignalPanel,
    signal: np.ndarray,
    fwd_returns: np.ndarray,
    *,
    holding: int = 5,
    delay: int = 1,
    return_clock: str = "close_to_close",
    n_groups: int = 5,
    cost_bps: float = M.DEFAULT_TRADE_BPS,
    borrow_pct: float = M.DEFAULT_BORROW_PCT,
    generator_extra: dict[str, Any] | None = None,
    settings_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the unified SignalEvaluator returning neutral summary metrics and 6 (+1) structured tabs."""
    sig = np.asarray(signal, dtype=np.float64)
    fwd = np.asarray(fwd_returns, dtype=np.float64)
    t_len, n_cols = sig.shape
    annual = int(panel.info.get("dailyAnnualization", panel.annualization))
    dates_iso = _format_bar_dates(panel)
    extra = generator_extra or {}

    # ---- Explicit day counts (A10 / C8) & single min_names = 3 IC series ----
    sig_finite = np.isfinite(sig)
    fwd_finite = np.isfinite(fwd)
    both = sig_finite & fwd_finite
    pair_counts = both.sum(axis=1)

    predicted_days = int(sig_finite.any(axis=1).sum())
    labelled_days = int(fwd_finite.any(axis=1).sum())

    # Single canonical daily Rank IC series shared by IC chart AND IC table (min_names = 3).
    daily_ic = M.rank_correlation(sig, fwd, minimum=MIN_NAMES)
    valid_ic_days = int(np.isfinite(daily_ic).sum())

    # Detect constant-prediction days cleanly without float64 nanstd roundoff (e.g. nanstd([0.1, 0.1, 0.1]) != 0).
    const_days: list[str] = []
    for bar in range(t_len):
        if int(sig_finite[bar].sum()) >= MIN_NAMES:
            vals = sig[bar, sig_finite[bar]]
            if len(vals) > 0 and bool(np.all(vals == vals[0])):
                const_days.append(dates_iso[bar])
    const_count = len(const_days)
    const_notice = (
        t("{count} periods had constant predictions. Rank IC is undefined.", count=const_count)
        if const_count > 0
        else None
    )

    mean_ic = M.mean(daily_ic)
    ic_finite = daily_ic[np.isfinite(daily_ic)]
    ic_std = float(ic_finite.std(ddof=1)) if len(ic_finite) >= 2 else None
    icir = _clean_float(mean_ic / ic_std) if (mean_ic is not None and ic_std and ic_std > 0.0) else None
    nw_t = M.newey_west_t(daily_ic, max(int(holding) - 1, 0))
    ic_pos_rate = float((ic_finite > 0.0).mean()) if len(ic_finite) else None

    # ---- Quantile portfolios & long-short ----
    groups = groups_for(sig, n_groups)
    diagnostic = diagnostics(panel, groups, fwd, n_groups)
    port = simulate(panel, groups, count=n_groups, holding=holding, delay=delay,
                    return_clock=return_clock, cost_bps=cost_bps, borrow_pct=borrow_pct)
    ls_gross = port["longShortGross"]
    ls_net = port["longShortNet"]
    daily_to = port["dailyTurnover"]
    if not both.any():
        ls_gross[:] = ls_net[:] = daily_to[:] = np.nan
        port["groupReturns"][:] = np.nan
    ls_gross_ann = M.annual_mean(_daily(ls_gross, panel), annual)
    ls_net_ann = M.annual_mean(_daily(ls_net, panel), annual)
    ls_sharpe = M.sharpe(_daily(ls_net, panel), annual)
    ls_mdd = M.max_drawdown(ls_net) if np.isfinite(ls_net).any() else None
    mean_turnover = M.mean(_daily(daily_to, panel, compound=False))
    ann_turnover = _clean_float(mean_turnover * annual) if mean_turnover is not None else None
    be_bps = M.break_even_bps(ls_gross - port["borrowCost"], daily_to)
    group_cum = {f"G{g + 1}": _curve(port["groupReturns"][:, g]) for g in range(n_groups)}
    ls_gross_cum, ls_net_cum = _curve(ls_gross), _curve(ls_net)
    trading_dates = pd.to_datetime(panel.trading_days, unit="D")
    years_rows = M.signal_years(trading_dates, daily_ic, ls_net, annual, holding)
    for row in years_rows:
        yearly = np.where(trading_dates.year == row["year"], ls_net, np.nan)
        row["longShortNet"] = M.annual_mean(_daily(yearly, panel), annual)

    # IC decay across horizons 1..min(20, T-2)
    decay_horizons = [h for h in (1, 2, 3, 5, 10, 20) if h + delay < t_len]
    ic_decay = []
    for h_step in decay_horizons:
        fwd_h, _, _ = panel.forward_returns(holding=h_step, delay=delay, return_clock=return_clock)
        ic_h = M.rank_correlation(sig, fwd_h, minimum=MIN_NAMES)
        ic_decay.append({"holding": h_step, "rankIc": M.mean(ic_h), "validIcDays": int(np.isfinite(ic_h).sum())})

    # Monthly IC summary
    ic_series = pd.Series(daily_ic, index=panel.dates)
    monthly_ic_rows = []
    if ic_series.notna().any():
        grp = ic_series.groupby([panel.dates.year, panel.dates.month]).mean()
        for (yr, mo), val in grp.items():
            if math.isfinite(float(val)):
                monthly_ic_rows.append({"year": int(yr), "month": int(mo), "rankIc": float(val)})

    # Tab 4: Industry & Size breakdowns
    industry_rows = []
    if panel.industry is not None:
        ind_vals = panel.industry.to_numpy(dtype=object)
        unique_inds = sorted({str(x) for x in ind_vals.ravel() if x is not None and pd.notna(x)})
        for ind_name in unique_inds:
            mask = (ind_vals == ind_name) & sig_finite
            ic_i = M.rank_correlation(np.where(mask, sig, np.nan), np.where(mask, fwd, np.nan), minimum=MIN_NAMES)
            industry_rows.append({
                "industry": ind_name,
                "rankIc": M.mean(ic_i),
                "validDays": int(np.isfinite(ic_i).sum()),
                "meanNames": _clean_float(mask.sum(axis=1).mean()),
            })

    size_rows = []
    sz = panel.derived("size")
    if np.isfinite(sz).any():
        sz_valid = sig_finite & np.isfinite(sz)
        sz_rank = M.rank_rows(np.where(sz_valid, sz, np.nan))
        sz_cnt = sz_valid.sum(axis=1, keepdims=True).astype(np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            sz_pct = sz_rank / np.maximum(sz_cnt, 1.0)
        for label, lo, hi in (("Small", 0.0, 1.0 / 3.0), ("Mid", 1.0 / 3.0, 2.0 / 3.0), ("Large", 2.0 / 3.0, 1.01)):
            mask = sz_valid & (sz_pct >= lo) & (sz_pct < hi)
            ic_s = M.rank_correlation(np.where(mask, sig, np.nan), np.where(mask, fwd, np.nan), minimum=MIN_NAMES)
            size_rows.append({"bucket": label, "rankIc": M.mean(ic_s), "validDays": int(np.isfinite(ic_s).sum())})

    # Tab 5: Unified Price Styles v1 exposures + multi-factor correlation + ML feature importance
    style_arrays = panel.styles()
    style_rows = []
    for style_name, style_mat in style_arrays.items():
        corr_s = M.rank_correlation(sig, style_mat, minimum=MIN_NAMES)
        style_rows.append({
            "style": style_name,
            "exposure": M.mean(corr_s),
            "validDays": int(np.isfinite(corr_s).sum()),
        })

    # Tab 6: Latest cross-section values & overlay summary
    last_pred_rows = np.flatnonzero(sig_finite.any(axis=1))
    latest_cs: list[dict[str, Any]] = []
    latest_date: str | None = None
    if len(last_pred_rows):
        last_t = int(last_pred_rows[-1])
        latest_date = dates_iso[last_t]
        for j, col in enumerate(panel.columns):
            if sig_finite[last_t, j]:
                latest_cs.append({
                    "date": latest_date,
                    "symbol": col,
                    "value": float(sig[last_t, j]),
                    "forwardReturn": _clean_float(fwd[last_t, j]),
                })
        latest_cs.sort(key=lambda r: r["value"], reverse=True)

    # Neutral unified summary (Rank IC, ICIR, Long-short net, Turnover)
    headline = {
        "rankIc": mean_ic,
        "icir": icir,
        "longShortNet": ls_net_ann,
        "turnover": ann_turnover,
        "longShortGross": ls_gross_ann,
        "sharpe": ls_sharpe,
        "maxDrawdown": ls_mdd,
        "neweyWestT": nw_t,
        "icPositiveRate": ic_pos_rate,
        "breakEvenBps": be_bps,
        "predictedDays": predicted_days,
        "labelledDays": labelled_days,
        "pairedPeriods": int(both.any(axis=1).sum()),
        "validIcDays": valid_ic_days,
        "constantPredictionDays": const_count,
        "minNames": MIN_NAMES,
        "returnClock": return_clock,
    }

    # Build exact 6 common tabs + 1 conditional tab
    tabs: dict[str, Any] = {
        "returns": {
            "dates": dates_iso,
            "groups": group_cum,
            "longShortExposure": 1.0,
            "diagnostics": diagnostic,
            "longShortGross": ls_gross_cum,
            "longShortNet": ls_net_cum,
            "annual": years_rows,
            "longShortGrossAnnualized": ls_gross_ann,
            "longShortNetAnnualized": ls_net_ann,
            "sharpe": ls_sharpe,
            "maxDrawdown": ls_mdd,
        },
        "ic": {
            "dates": dates_iso,
            "dailyIc": [_clean_float(v) for v in daily_ic],
            "cumulativeIc": [_clean_float(v) for v in np.cumsum(np.nan_to_num(daily_ic, nan=0.0))],
            "monthly": monthly_ic_rows,
            "decay": ic_decay,
            "minNames": MIN_NAMES,
            "rankIc": mean_ic,
            "icir": icir,
            "neweyWestT": nw_t,
            "icPositiveRate": ic_pos_rate,
            "predictedDays": predicted_days,
            "labelledDays": labelled_days,
            "pairedPeriods": int(both.any(axis=1).sum()),
            "validIcDays": valid_ic_days,
            "constantPredictionDays": const_count,
            "constantDayNotice": const_notice,
        },
        "turnover": {
            "dates": dates_iso,
            "dailyTurnover": [_clean_float(v) for v in daily_to],
            "meanDailyTurnover": mean_turnover,
            "annualizedTurnover": ann_turnover,
            "breakEvenBps": be_bps,
            "costBps": float(cost_bps),
            "borrowPct": float(borrow_pct),
        },
        "industrySize": {
            "byIndustry": industry_rows,
            "bySize": size_rows,
            "sizeIsProxy": panel.size_is_proxy,
            "comparisonCurrency": "USD" if not np.all(panel.fx == 1) else None,
        },
        "styles": {
            "version": S.VERSION,
            "definitions": S.definitions(shares=not panel.size_is_proxy),
            "exposures": style_rows,
            "correlationMatrix": extra.get("correlationMatrix"),
            "featureImportance": extra.get("featureImportance"),
        },
        "overlay": {
            "latestDate": latest_date,
            "crossSection": latest_cs[:200],
            "settings": settings_snapshot or {},
            "staleRemoved": dict(panel.stale_removed),
            "delistedSymbols": sorted(panel.delisted_last_bar.keys()),
            **({"fundamentalsMeta": panel.fundamentals_meta} if panel.fundamentals_meta else {}),
        },
    }
    if panel.fundamentals_meta and panel.fundamentals_meta.get("statutoryLagUsed"):
        tabs["returns"]["fundamentalsNotice"] = {
            "filingDateMode": panel.fundamentals_meta.get("filingDateMode", "statutory_lag"),
            "statutoryLagSources": list(panel.fundamentals_meta.get("statutoryLagSources") or ()),
        }

    # Conditional 7th tab for multi_factor / tabular_ml
    if extra.get("windows") is not None or extra.get("weights") is not None:
        win_tab: dict[str, Any] = {}
        if extra.get("windows") is not None:
            win_tab["windows"] = extra["windows"]
            win_tab["missingPeriods"] = extra["missingPeriods"]
        if extra.get("baselineSignal") is not None:
            base_ic = M.rank_correlation(extra["baselineSignal"], fwd, minimum=MIN_NAMES)
            win_tab["baselineRankIc"] = M.mean(base_ic)
            win_tab["modelRankIc"] = mean_ic
        if extra.get("weights") is not None:
            w_arr = np.asarray(extra["weights"], dtype=np.float64)
            f_names = extra.get("factorNames") or []
            win_tab["factorWeights"] = {
                "names": f_names,
                "latest": (
                    {f_names[i]: _clean_float(w_arr[-1, i]) for i in range(len(f_names))}
                    if len(w_arr)
                    else {}
                ),
                "mean": {f_names[i]: M.mean(w_arr[:, i]) for i in range(len(f_names))},
                "lagBars": extra.get("lagBars"),
                "periods": [{"date": dates_iso[i], "count": int(sig_finite[i].sum()),
                             "weights": [_clean_float(v) for v in row]} for i, row in enumerate(w_arr)],
            }
        tabs["windows"] = win_tab

    daily_table = pd.DataFrame({
        "date": dates_iso,
        "rankIc": daily_ic,
        "longShortGross": ls_gross,
        "longShortNet": ls_net,
        "turnover": daily_to,
        "validNames": pair_counts,
        "tradingCost": port["tradingCost"],
        "borrowCost": port["borrowCost"],
    })

    return {
        "metrics": headline,
        "tabs": tabs,
        "dailyTable": daily_table,
    }
