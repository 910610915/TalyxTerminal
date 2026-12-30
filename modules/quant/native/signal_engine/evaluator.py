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
from .panel import SignalPanel, normalize_return_clock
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


def _equal_weight_benchmark(panel: SignalPanel, return_clock: str, active_mask: np.ndarray) -> np.ndarray:
    """Bar-by-bar equal-weight return across eligible/member instruments aligned to active portfolio bars."""
    close, opened, cash, held = panel.economic_prices()
    at_open = normalize_return_clock(return_clock) == "next_open_to_next_open"
    px = opened if at_open else held
    t_len = len(panel.labels)
    out = np.full(t_len, np.nan, dtype=np.float64)
    if t_len == 0:
        return out
    if active_mask[0]:
        out[0] = 0.0
    if t_len < 2:
        return out
    with np.errstate(divide="ignore", invalid="ignore"):
        step_ret = (px[1:] + cash[1:] - cash[:-1]) / px[:-1] - 1.0
    elig_mask = panel.eligible[:-1] if panel.eligible is not None else panel.member[:-1]
    valid_names = elig_mask & np.isfinite(px[:-1]) & (px[:-1] > 0.0) & np.isfinite(step_ret)
    row_has_elig = valid_names.any(axis=1)
    if not row_has_elig.all():
        fallback = panel.member[:-1] & np.isfinite(px[:-1]) & (px[:-1] > 0.0) & np.isfinite(step_ret)
        valid_names = np.where(row_has_elig[:, None], valid_names, fallback)
    counts = valid_names.sum(axis=1)
    sums = np.where(valid_names, step_ret, 0.0).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        bar_ew = np.where(counts > 0, sums / counts, np.nan)
    out[1:] = np.where(active_mask[1:], bar_ew, np.nan)
    return out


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
    portfolio_mode: str = "auto",
    include_funding: bool = True,
    include_stamp_duty: bool = True,
    enforce_price_limits: bool = True,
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
    nw_t = M.newey_west_t(daily_ic, M.newey_west_lags(valid_ic_days, holding))
    ic_pos_rate = float((ic_finite > 0.0).mean()) if len(ic_finite) else None

    # ---- Quantile portfolios, long-short & pure long-only ----
    req_mode = str(portfolio_mode or "auto").strip().lower()
    if req_mode not in ("auto", "long_short", "long_only"):
        raise ValueError(f"Unsupported portfolio_mode: {portfolio_mode!r}")
    short_restricted = panel.is_short_restricted_market()
    effective_mode = ("long_only" if short_restricted else "long_short") if req_mode == "auto" else req_mode

    groups = groups_for(sig, n_groups)
    diagnostic = diagnostics(panel, groups, fwd, n_groups)
    port = simulate(
        panel,
        groups,
        count=n_groups,
        holding=holding,
        delay=delay,
        return_clock=return_clock,
        cost_bps=cost_bps,
        borrow_pct=borrow_pct,
        include_funding=include_funding,
        include_stamp_duty=include_stamp_duty,
        enforce_price_limits=enforce_price_limits,
        portfolio_mode=effective_mode,
    )
    ls_gross = port["longShortGross"]
    ls_net = port["longShortNet"]
    top_gross = port["topGroupGross"]
    top_net = port["topGroupNet"]
    if not both.any():
        ls_gross[:] = ls_net[:] = top_gross[:] = top_net[:] = np.nan
        port["dailyTurnover"][:] = port["topGroupTurnover"][:] = np.nan
        port["tradingCost"][:] = port["borrowCost"][:] = port["fundingCost"][:] = port["stampDutyCost"][:] = np.nan
        port["topGroupTradingCost"][:] = port["topGroupFundingCost"][:] = port["topGroupStampDutyCost"][:] = np.nan
        port["groupReturns"][:] = np.nan

    is_long_only = effective_mode == "long_only"
    daily_to = port["topGroupTurnover"] if is_long_only else port["dailyTurnover"]
    active_trading_cost = port["topGroupTradingCost"] if is_long_only else port["tradingCost"]
    active_borrow_cost = np.where(np.isfinite(top_net), 0.0, np.nan) if is_long_only else port["borrowCost"]
    active_funding_cost = port["topGroupFundingCost"] if is_long_only else port["fundingCost"]
    active_stamp_cost = port["topGroupStampDutyCost"] if is_long_only else port["stampDutyCost"]

    ew_bench = _equal_weight_benchmark(panel, return_clock, np.isfinite(top_net))
    excess_ret = np.where(np.isfinite(top_net) & np.isfinite(ew_bench), top_net - ew_bench, np.nan)

    ls_gross_daily = _daily(ls_gross, panel)
    ls_net_daily = _daily(ls_net, panel)
    top_gross_daily = _daily(top_gross, panel)
    top_net_daily = _daily(top_net, panel)
    ew_bench_daily = _daily(ew_bench, panel)
    excess_daily = _daily(excess_ret, panel)

    active_daily_ret = top_net_daily if is_long_only else ls_net_daily
    return_days = int(np.isfinite(active_daily_ret).sum())
    short_sample = bool(return_days < M.RUN_MINIMUM)

    ls_gross_ann = M.cagr(ls_gross_daily, annual)
    ls_net_ann = M.cagr(ls_net_daily, annual)
    ls_sharpe = M.sharpe(ls_net_daily, annual)
    ls_mdd = M.max_drawdown(ls_net) if np.isfinite(ls_net).any() else None

    top_gross_ann = M.cagr(top_gross_daily, annual)
    top_net_ann = M.cagr(top_net_daily, annual)
    top_sharpe = M.sharpe(top_net_daily, annual)
    top_mdd = M.max_drawdown(top_net) if np.isfinite(top_net).any() else None
    ew_bench_ann = M.cagr(ew_bench_daily, annual)
    excess_ann = M.cagr(excess_daily, annual)
    info_ratio = M.sharpe(excess_daily, annual)

    trading_cost_ann = M.annual_mean(_daily(active_trading_cost, panel, compound=False), annual)
    borrow_cost_ann = M.annual_mean(_daily(active_borrow_cost, panel, compound=False), annual)
    funding_cost_ann = M.annual_mean(_daily(active_funding_cost, panel, compound=False), annual)
    stamp_duty_cost_ann = M.annual_mean(_daily(active_stamp_cost, panel, compound=False), annual)

    mean_turnover = M.mean(_daily(daily_to, panel, compound=False))
    ann_turnover = _clean_float(mean_turnover * annual) if mean_turnover is not None else None
    be_bps = (
        M.break_even_bps(top_gross - port["topGroupFundingCost"] - port["topGroupStampDutyCost"], daily_to)
        if is_long_only
        else M.break_even_bps(ls_gross - port["borrowCost"] - port["fundingCost"] - port["stampDutyCost"], daily_to)
    )
    group_cum = {f"G{g + 1}": _curve(port["groupReturns"][:, g]) for g in range(n_groups)}
    ls_gross_cum, ls_net_cum = _curve(ls_gross), _curve(ls_net)
    top_net_cum, ew_bench_cum, excess_cum = _curve(top_net), _curve(ew_bench), _curve(excess_ret)

    trading_dates = pd.to_datetime(panel.trading_days, unit="D")
    years_rows = M.signal_years(trading_dates, daily_ic, ls_net, annual, holding)
    for row in years_rows:
        yr_mask = trading_dates.year == row["year"]
        row["longShortNet"] = M.cagr(_daily(np.where(yr_mask, ls_net, np.nan), panel), annual)
        row["topGroupNet"] = M.cagr(_daily(np.where(yr_mask, top_net, np.nan), panel), annual)
        row["excessReturn"] = M.cagr(_daily(np.where(yr_mask, excess_ret, np.nan), panel), annual)

    funding_mark_fallback_notice = (
        t("Some funding rate settlements lacked historical mark prices and fell back to bar close prices.")
        if port.get("fundingMarkFallback")
        else None
    )
    derived_prem_count = sum(1 for v in (getattr(panel, "premium_provenance", None) or {}).values() if v == "derived_from_mark_index")
    premium_derived_notice = (
        t("Premium index for {count} instrument(s) was derived from (mark - index) / index.", count=derived_prem_count)
        if derived_prem_count > 0
        else None
    )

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

    # Neutral unified summary (Rank IC, ICIR, Long-short net / Top group net, Turnover)
    headline = {
        "rankIc": mean_ic,
        "icir": icir,
        "longShortNet": ls_net_ann,
        "turnover": ann_turnover,
        "longShortGross": ls_gross_ann,
        "sharpe": ls_sharpe,
        "maxDrawdown": ls_mdd,
        "effectivePortfolioMode": effective_mode,
        "requestedPortfolioMode": req_mode,
        "shortRestrictedMarket": short_restricted,
        "topGroupNet": top_net_ann,
        "topGroupGross": top_gross_ann,
        "topGroupSharpe": top_sharpe,
        "topGroupMaxDrawdown": top_mdd,
        "equalWeightBenchmark": ew_bench_ann,
        "excessReturn": excess_ann,
        "informationRatio": info_ratio,
        "tradingCost": trading_cost_ann,
        "borrowCost": borrow_cost_ann,
        "fundingCost": funding_cost_ann,
        "stampDutyCost": stamp_duty_cost_ann,
        "neweyWestT": nw_t,
        "icPositiveRate": ic_pos_rate,
        "breakEvenBps": be_bps,
        "predictedDays": predicted_days,
        "labelledDays": labelled_days,
        "pairedPeriods": int(both.any(axis=1).sum()),
        "validIcDays": valid_ic_days,
        "constantPredictionDays": const_count,
        "returnDays": return_days,
        "shortSample": short_sample,
        "minNames": MIN_NAMES,
        "returnClock": return_clock,
    }

    cost_breakdown = {
        "tradingCost": trading_cost_ann,
        "borrowCost": borrow_cost_ann,
        "fundingCost": funding_cost_ann,
        "stampDutyCost": stamp_duty_cost_ann,
    }

    resolved_markets = list(dict.fromkeys(
        cap.market for cap in panel.instrument_capabilities() if cap is not None
    ))
    missing_rules = set(panel.missing_signal_rules(
        exclude_st=False,
        include_stamp_duty=include_stamp_duty,
        enforce_price_limits=enforce_price_limits,
        include_funding=include_funding,
    ))
    effective_funding = bool(include_funding and "funding" not in missing_rules)
    effective_stamp_duty = bool(include_stamp_duty and "stamp_duty" not in missing_rules)
    effective_price_limits = bool(enforce_price_limits and "price_limits" not in missing_rules)

    # Build exact 6 common tabs + 1 conditional tab
    tabs: dict[str, Any] = {
        "returns": {
            "dates": dates_iso,
            "groups": group_cum,
            "longShortExposure": 1.0,
            "diagnostics": diagnostic,
            "longShortGross": ls_gross_cum,
            "longShortNet": ls_net_cum,
            "topGroupNet": top_net_cum,
            "equalWeightCurve": ew_bench_cum,
            "excessCurve": excess_cum,
            "annual": years_rows,
            "longShortGrossAnnualized": ls_gross_ann,
            "longShortNetAnnualized": ls_net_ann,
            "sharpe": ls_sharpe,
            "maxDrawdown": ls_mdd,
            "returnDays": return_days,
            "shortSample": short_sample,
            "effectivePortfolioMode": effective_mode,
            "requestedPortfolioMode": req_mode,
            "shortRestrictedMarket": short_restricted,
            "topGroupNetAnnualized": top_net_ann,
            "topGroupGrossAnnualized": top_gross_ann,
            "topGroupSharpe": top_sharpe,
            "topGroupMaxDrawdown": top_mdd,
            "equalWeightBenchmarkAnnualized": ew_bench_ann,
            "excessReturnAnnualized": excess_ann,
            "informationRatio": info_ratio,
            "costBreakdown": cost_breakdown,
            "includeFunding": effective_funding,
            "includeStampDuty": effective_stamp_duty,
            "enforcePriceLimits": effective_price_limits,
            **({"fundingMarkFallbackNotice": funding_mark_fallback_notice} if funding_mark_fallback_notice else {}),
            **({"premiumDerivedNotice": premium_derived_notice} if premium_derived_notice else {}),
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
            "effectivePortfolioMode": effective_mode,
            "tradingCost": trading_cost_ann,
            "borrowCost": borrow_cost_ann,
            "fundingCost": funding_cost_ann,
            "stampDutyCost": stamp_duty_cost_ann,
            "includeFunding": effective_funding,
            "includeStampDuty": effective_stamp_duty,
            "enforcePriceLimits": effective_price_limits,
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
            "markets": resolved_markets,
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
        "topGroupNet": top_net,
        "equalWeightBenchmark": ew_bench,
        "excessReturn": excess_ret,
        "turnover": daily_to,
        "validNames": pair_counts,
        "tradingCost": active_trading_cost,
        "borrowCost": active_borrow_cost,
        "fundingCost": active_funding_cost,
        "stampDutyCost": active_stamp_cost,
    })

    return {
        "metrics": headline,
        "tabs": tabs,
        "dailyTable": daily_table,
    }
