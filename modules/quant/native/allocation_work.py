"""Walk-forward allocation decisions and skfolio estimation."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import metrics as M
from .allocation_calendar import (
    PERIOD_CODE,
    STALE_DAYS,
    _detect_stale_at,
    _naive_ts,
    calendar_masks,
    select_rebalance_schedule,
)
from .allocation_holdings import (
    PortfolioBook,
    borrow_eligible_mask,
    cost_bps,
    groups_of,
    trade_cost,
)
from .allocation_limits import (
    EPS,
    PER_YEAR,
    SettingsError,
    check_feasible,
    check_target,
    needs_benchmark,
    resolve,
    validate_settings,
)
from .allocation_prices import (
    aligned_lookback,
    complete_monthly_returns,
    complete_weekly_returns,
    risk_free_per_bar,
)
from .allocation_solver import (
    AllocationContext,
    _solver_failures,
    estimator,
    fit_custom,
    fit_free_function,
    fit_period,
    pre_strip_window,
    prior,
)
from .i18n import t


def with_rate(
    settings: dict[str, Any],
    risk_free,
    position: int,
    *,
    union_annual: float | None = None,
    cov_annual: float | None = None,
) -> dict[str, Any]:
    if settings.get("objective") != "max_ratio":
        return settings
    rate = risk_free if risk_free is None or np.isscalar(risk_free) else risk_free.iloc[position]
    if rate is None or not np.isfinite(rate):
        raise SettingsError("Risk-free rate is unavailable for max_ratio; switch to fixed or zero.", ["risk_free"])
    r_val = float(rate)
    if union_annual and cov_annual and abs(float(union_annual) - float(cov_annual)) > 1e-9:
        r_val = r_val * (float(union_annual) / float(cov_annual))
    return {**settings, "risk_free_rate": r_val}


def rebalance_days(index: pd.DatetimeIndex, frequency: str = "monthly") -> np.ndarray:
    """Positions of the last bar of each week/month/quarter/year (`Y` for pandas 3.0)."""
    idx = index.tz_convert("UTC").tz_localize(None) if index.tz is not None else index
    series = pd.Series(np.arange(len(idx)), index=idx)
    code = PERIOD_CODE[frequency]
    return series.groupby(idx.to_period(code)).last().to_numpy(dtype=np.int64)


def build_fit_window(
    returns: pd.DataFrame,
    union_closes: pd.DataFrame | None,
    traded_mask: pd.DataFrame | None,
    settings: dict[str, Any],
    *,
    pos: int,
    dec_date: pd.Timestamp,
    cov_freq: str,
    eff_union_ann: float,
    eff_cov_ann: float,
) -> tuple[pd.DataFrame, float, str]:
    """Build strictly causal fit window up to ``dec_date`` matching ``cov_freq`` (daily / weekly / monthly)."""
    lookback_days = int(settings.get("lookback", 252))
    closes = union_closes
    if closes is None and cov_freq in ("weekly", "monthly"):
        closes = (1.0 + returns.fillna(0.0)).cumprod().where(returns.notna())

    if cov_freq in ("weekly", "monthly"):
        complete = (complete_weekly_returns(closes, traded_mask, as_of=dec_date) if cov_freq == "weekly"
                    else complete_monthly_returns(closes, as_of=dec_date))
        n = aligned_lookback(settings, cov_freq=cov_freq)
        return complete.tail(n), eff_cov_ann, cov_freq
    return returns.iloc[max(0, pos + 1 - lookback_days):pos + 1], eff_cov_ann, "daily"


def _resample_benchmark_to_window(
    benchmark: pd.Series | None,
    window_index: pd.DatetimeIndex,
    dec_date: pd.Timestamp,
    window_freq: str,
) -> pd.Series | None:
    """Align or compound daily ``benchmark`` returns to match ``window_index`` frequency (daily / weekly / monthly)."""
    if benchmark is None:
        return None
    if window_freq == "daily":
        return benchmark.loc[:dec_date]
    b_sub = benchmark.loc[:dec_date].dropna()
    if b_sub.empty:
        return pd.Series(np.nan, index=window_index, dtype=float)
    code = "W-FRI" if window_freq == "weekly" else "M"
    b_idx = b_sub.index.tz_convert("UTC").tz_localize(None) if b_sub.index.tz is not None else b_sub.index
    b_periods = b_idx.to_period(code)
    b_comp = (1.0 + b_sub.astype(float)).groupby(b_periods).prod() - 1.0
    w_idx = window_index.tz_convert("UTC").tz_localize(None) if window_index.tz is not None else window_index
    w_periods = w_idx.to_period(code)
    aligned = b_comp.reindex(w_periods)
    aligned.index = window_index
    return aligned


def _visible_state(returns, closes, known_at, factors, pos, stamp):
    """Use only observations known at this instant, even for prior holdings and absolute prices."""
    visible = returns.iloc[:pos + 1]
    prices = closes.loc[:visible.index[-1]] if closes is not None else None
    if factors is not None and prices is not None:
        prices = prices.div(factors.loc[visible.index[-1]], axis=1)
    if known_at is not None:
        late = known_at.iloc[:pos + 1].gt(stamp)
        if late.any().any():
            visible = visible.mask(late)
            if prices is not None:
                # A snapshot equity curve compounds its full history. Remove unavailable
                # factors from every subsequent level, not just the missing observation.
                pending = (1 + returns.iloc[:pos + 1].where(late, 0)).cumprod()
                prices = prices.div(pending.reindex(prices.index, fill_value=1))
    return visible, prices


def backtest(returns, settings, *, benchmark=None, cancel=None, progress=None, on_period=None,
             fitter=None, risk_free=0.0, traded_mask=None, union_closes=None, cov_freq="daily",
             cov_annual=None, union_annual=None, calendars=None, delisted_dates=None, sessions=None,
             decisions=None, known_at=None, member=None, factors=None, since=None,
             borrow_eligible=None, funding_rates=None, instruments=None):
    """Decide from the information set at each close. Settle the actual book independently."""
    settings = resolve(
        settings if settings.get("pool") else {**settings, "pool": [{"ticker": a} for a in returns]},
        code=fitter is not None,
    )
    assets = list(returns.columns)
    index = returns.index
    annual = float(union_annual or settings.get("annualization", 252))
    cov_ann = float(cov_annual or {"weekly": 52, "monthly": 12}.get(cov_freq, annual))
    first = max(int(settings["lookback"]), int(settings.get("warmup") or 0))
    schedule = select_rebalance_schedule(index, traded_mask, settings["frequency"], first,
                                         calendars=calendars, sessions=sessions, member=member,
                                         delisted_dates=delisted_dates)
    own = calendar_masks(index, assets, calendars, sessions or {})
    rates = np.array([cost_bps(settings, a) / 1e4 for a in assets])
    groups = groups_of(settings)
    initial = settings.get("initial_weights")
    cash_rf = 0.0 if settings.get("risk_free", "zero") == "zero" else risk_free
    short_cap_val = float(settings.get("short_cap") or 0.0)
    long_cap_val = float(settings["long_cap"]) if settings.get("long_cap") not in (None, "") else 100.0
    net_val = float(settings["net"]) if settings.get("net") not in (None, "") else 100.0
    eff_borrow_pct = float(settings.get("borrow_pct") or 0.0) if short_cap_val > 0.0 else 0.0
    if fitter is not None:
        eff_margin_interest_pct = float(settings.get("margin_interest_pct") or 0.0)
    else:
        eff_margin_interest_pct = (
            float(settings.get("margin_interest_pct") or 0.0)
            if (long_cap_val > 100.0 or net_val > 100.0)
            else 0.0
        )
    if borrow_eligible is None:
        b_elig = borrow_eligible_mask(assets, settings, instruments=instruments)
    elif isinstance(borrow_eligible, dict):
        b_elig = np.array([1.0 if borrow_eligible.get(a, True) else 0.0 for a in assets], dtype=np.float64)
    elif isinstance(borrow_eligible, pd.Series):
        b_elig = borrow_eligible.reindex(assets).fillna(True).astype(float).to_numpy(dtype=np.float64)
    else:
        b_elig = np.asarray(borrow_eligible, dtype=np.float64)
    portfolio = PortfolioBook(
        returns,
        rates,
        initial,
        cash_rate=cash_rf,
        borrow_pct=eff_borrow_pct,
        margin_interest_pct=eff_margin_interest_pct,
        borrow_eligible=b_elig,
        funding_rates=funding_rates,
        annual=annual,
    )
    equal = PortfolioBook(returns, rates, cash_rate=cash_rf, funding_rates=funding_rates, annual=annual)
    periods, warnings = [], []
    used, dropped, notices = set(), {}, set()
    initial_day = pd.Timestamp(since) if since else None

    for number, sched in enumerate(schedule):
        if cancel and cancel():
            raise InterruptedError(t("Allocation cancelled."))
        pos, start = sched["decisionPos"], sched["effectivePos"]
        date = index[pos]
        if initial_day is not None and index[start] < initial_day:
            continue
        stamp = decisions.iloc[pos] if decisions is not None else None
        if decisions is not None and not np.isfinite(stamp):
            continue
        visible, prices = _visible_state(returns, union_closes, known_at, factors, pos, stamp)
        window, period_ann, freq = build_fit_window(
            visible, prices, traded_mask, settings, pos=pos, dec_date=date, cov_freq=cov_freq,
            eff_union_ann=annual, eff_cov_ann=cov_ann)
        if known_at is not None:
            pending = known_at.iloc[:pos + 1].gt(stamp)
            if freq == "daily":
                window = window.loc[~pending.reindex(window.index).any(axis=1)]
            elif pending.any().any():
                missing = pending.any(axis=1)
                incomplete = missing.groupby(missing.index.to_period(PERIOD_CODE[freq])).any()
                window = window.loc[~window.index.to_period(PERIOD_CODE[freq]).isin(incomplete[incomplete].index)]
        if len(window) < (max(4, aligned_lookback(settings, cov_freq=freq)) if freq != "daily" else 2):
            continue
        period_cfg = {**settings, "covAnnual": period_ann, "annualization": annual}
        stale = _detect_stale_at(traded_mask, pos, cal_active=own)
        delisted = {a for a, when in (delisted_dates or {}).items() if _naive_ts(date) > _naive_ts(when)}
        outside = set() if member is None else set(member.columns[~member.iloc[pos]])
        halted = set() if traded_mask is None else set(traded_mask.columns[~traded_mask.iloc[pos]]) - delisted - stale
        excluded = outside | halted | stale | delisted
        candidate = window.drop(columns=list(excluded))
        active, removed = pre_strip_window(candidate)
        # A caller-provided fitter may define weights for constant series (never NaN-corrupt columns).
        if fitter and active.empty and not candidate.empty:
            non_missing = [c for c in candidate.columns if not candidate[c].isna().any() and len(candidate[c]) >= 2]
            if non_missing:
                active = candidate[non_missing]
                removed = [r for r in removed if r["asset"] not in non_missing]
        removed += [{"asset": a, "reason": "delisted" if a in delisted else "stale" if a in stale
                     else "outside_pool" if a in outside else "halted"} for a in assets if a in excluded]
        for row in removed:
            dropped[row["asset"]] = row["reason"]
        if active.empty:
            if periods:
                raise SettingsError(t("No eligible assets remain on {date}.", date=str(date.date())), ["pool"])
            continue
        prev = portfolio.visible(visible)
        fixed = pd.Series(dtype=float) if prev is None else prev.loc[[a for a in assets if a in halted and abs(prev[a]) > EPS]]
        active_names = list(active.columns)
        before = None if prev is None else prev.to_numpy()
        reference = benchmark
        if reference is None and not settings.get("benchmarkUnavailable") and (fitter or needs_benchmark(settings)):
            reference = equal.visible_returns(visible, active_names)
        bench = _resample_benchmark_to_window(reference, active.index, date, freq)
        if fitter:
            ctx = AllocationContext(
                date=date, benchmark_window=bench.reindex(active.index) if bench is not None else None,
                groups={a: groups[a] for a in active_names if a in groups},
                prices=prices[active_names].copy() if prices is not None else None,
                available_budget=float(settings.get("net", 100)) / 100 - fixed.sum(), locked=fixed.copy(),
                decision_at=pd.Timestamp(stamp, unit="ms", tz="UTC") if stamp is not None else None,
            )
            result = fitter(active.copy(), None if prev is None else prev[active_names].to_numpy(), ctx)
            weights = result["weights"].reindex(assets, fill_value=0.)
            weights.loc[fixed.index] = fixed
            check_target(weights, settings, active_names, before)
            result.update(weights=weights, riskShare=result["riskShare"].reindex(assets, fill_value=0.))
        else:
            result = fit_period(window, with_rate(period_cfg, risk_free, pos, union_annual=annual, cov_annual=period_ann),
                                previous=before, benchmark=bench, delisted_assets=delisted,
                                stale_assets=excluded - delisted, locked=fixed)
            weights = result["weights"]
        # A surprise suspension at execution locks ONLY the halted symbol(s) while letting
        # all other tradable symbols rebalance immediately on ``start``.
        # Only defer the execution day if NO required symbol trades on ``start`` (full halt).
        next_pos = schedule[number + 1]["decisionPos"] if number + 1 < len(schedule) else len(index) - 1
        required = [a for a in assets if a not in halted | delisted | stale and
                    (a in active or portfolio.has_position(a))]
        need_any = (
            active_names
            if (active_names and float(weights.loc[active_names].abs().sum()) > EPS)
            else required
        )
        exec_halted: set[str] = set()
        if traded_mask is not None and need_any:
            while start <= next_pos and not traded_mask.iloc[start][need_any].any():
                start += 1
            if start > next_pos:
                warnings.append({"kind": "halted", "message": t("No common execution day after {date}.", date=str(date.date()))})
                continue
            exec_halted = {a for a in required if not bool(traded_mask.iloc[start][a])}
        if start != sched["effectivePos"]:
            sched["deferralNotice"] = t("Rebalance deferred to the next common trading session on {date}.",
                                        date=str(index[start].date()))
        used.update(active_names)
        if sched["deferralNotice"]:
            warnings.append({"kind": "holiday_deferral", "date": str(index[start].date()), "message": sched["deferralNotice"]})
        for h_asset in sorted(exec_halted):
            warnings.append({
                "kind": "asset_halted_execution",
                "asset": h_asset,
                "date": str(index[start].date()),
                "message": t("{asset} halted at execution on {date}; position locked while other assets rebalanced.",
                             asset=h_asset, date=str(index[start].date())),
            })
        prev_map = prev.to_dict() if prev is not None else {}
        stale_exited = sorted(
            a for a in (stale - delisted)
            if abs(float(prev_map.get(a, 0.0))) > EPS or portfolio.has_position(a)
        )
        for s_asset in stale_exited:
            stale_id = (s_asset, "stale_exit")
            if stale_id in notices:
                continue
            notices.add(stale_id)
            warnings.append({
                "kind": "asset_stale_exit",
                "asset": s_asset,
                "date": str(index[start].date()),
                "message": t(
                    "{asset} had no price updates for {days} trading days; exited at last valid price on {date}.",
                    asset=s_asset,
                    days=STALE_DAYS,
                    date=str(index[start].date()),
                ),
            })
        for row in removed:
            identity = row["asset"], row["reason"]
            if identity in notices or row["reason"] == "outside_pool":
                continue
            notices.add(identity)
            warnings.append({"kind": "asset_" + row["reason"], **row, "date": str(date.date()),
                             "message": t("{asset} excluded on {date} ({reason}).", asset=row["asset"],
                                          date=str(date.date()), reason=row["reason"])})
        planned = weights.to_numpy() - (before if before is not None else 0.)
        exec_locked_idx = pd.Index(list(dict.fromkeys([*fixed.index, *sorted(exec_halted)])))
        exec_active_names = [a for a in active_names if a not in exec_halted]
        execution = portfolio.trade(start, weights, exec_locked_idx, settings, exec_active_names)
        equal_prev = equal.visible(visible)
        equal_locked_set = set(halted) | set(exec_halted)
        equal_fixed = (
            pd.Series(dtype=float)
            if equal_prev is None
            else equal_prev.loc[[a for a in assets if a in equal_locked_set and abs(equal_prev[a]) > EPS]]
        )
        equal_exec_locked = pd.Index(list(dict.fromkeys([*equal_fixed.index, *sorted(exec_halted)])))
        equal_exec_active = [a for a in active_names if a not in exec_halted]
        if equal_exec_active:
            equal_target = pd.Series(0., index=assets)
            equal_target.loc[equal_fixed.index] = equal_fixed
            rem = max(0.0, 1.0 - float(equal_fixed.sum()))
            equal_target.loc[equal_exec_active] = rem / len(equal_exec_active)
            equal.trade(start, equal_target, equal_exec_locked, {}, equal_exec_active)
        elif equal.weights is None:
            equal.trade(start, pd.Series(0., index=assets), pd.Index([]), {}, [])
        # When all active assets are halted at execution and equal already holds a book,
        # hold existing locked positions unchanged until the next tradable rebalance.
        available = decisions.iloc[start] if decisions is not None else None
        if known_at is not None:
            available = max(available, known_at.iloc[start].max())
        period = {
            **result, **execution, "index": len(periods), "date": date, "heldFrom": index[start],
            "decisionAt": stamp, "availableAt": available, "previous": prev,
            "plan": weights, "plannedTurnover": float(np.abs(planned).sum()) / 2,
            "plannedCost": trade_cost(weights, before, rates), "initial": prev is None,
            "locked": list(exec_locked_idx), "used": active_names, "dropped": removed,
            "turnoverReason": "initial" if prev is None else "locked" if len(exec_locked_idx) else "drift",
            "covFreq": freq, "covSampleObs": len(active), "deferralNotice": sched["deferralNotice"],
        }
        periods.append(period)
        if on_period:
            on_period(period)
        if progress:
            progress(number + 1, len(schedule))
    return {
        "periods": periods, **portfolio.finish(), "equal": equal.finish(),
        "covFreq": cov_freq, "covSampleObs": periods[-1]["covSampleObs"] if periods else 0,
        "covAnnual": cov_ann, "unionAnnual": annual, "warnings": warnings,
        "symbolsUsed": sorted(used), "symbolsDropped": [{"asset": k, "reason": v} for k, v in sorted(dropped.items())],
    }


def metrics(
    daily: pd.Series,
    benchmark_daily=None,
    equal_daily=None,
    periods=(),
    annual: float = 252.0,
    risk_free=0.0,
    benchmark_label=None,
    benchmark_is_equal: bool = False,
    borrow_cost: pd.Series | None = None,
    margin_interest: pd.Series | None = None,
    funding_pnl: pd.Series | None = None,
    include_borrow: bool = False,
    include_margin: bool = False,
    include_funding: bool = False,
) -> dict[str, Any]:
    r = daily.to_numpy(dtype=np.float64)
    rate = risk_free.reindex(daily.index).to_numpy(dtype=np.float64) if isinstance(risk_free, pd.Series) else risk_free
    equity = np.concatenate([[1.0], np.cumprod(1.0 + r)])
    years = len(r) / float(annual) if len(r) else None
    grow = M.cagr(r, annual)
    out: dict[str, Any] = {
        "total": M.finite(equity[-1] - 1.0) if len(r) else None,
        "cagr": grow,
        "vol": M.volatility(r, annual),
        "sharpe": None if rate is None else M.sharpe(r, annual, rate),
        "maxDrawdown": M.equity_drawdown(equity),
        "turnover": M.finite(sum(p["turnover"] for p in periods if p.get("drifted") is not None) / years) if years else None,
        "costDrag": M.finite(sum(p["cost"] for p in periods) / years) if years else None,
    }
    if borrow_cost is not None:
        b_arr = borrow_cost.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64)
        b_total = float(np.sum(b_arr))
        if include_borrow or b_total > 0.0:
            out["borrowCostTotal"] = M.finite(b_total)
            out["borrowCostAnnual"] = M.finite(b_total / years) if years else None
    if margin_interest is not None:
        m_arr = margin_interest.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64)
        m_total = float(np.sum(m_arr))
        if include_margin or m_total > 0.0:
            out["marginInterestTotal"] = M.finite(m_total)
            out["marginInterestAnnual"] = M.finite(m_total / years) if years else None
    if funding_pnl is not None:
        f_arr = funding_pnl.reindex(daily.index).fillna(0.0).to_numpy(dtype=np.float64)
        f_total = float(np.sum(f_arr))
        if include_funding or float(np.abs(f_arr).sum()) > 0.0:
            out["fundingPnlTotal"] = M.finite(f_total)
            out["fundingPnlAnnual"] = M.finite(f_total / years) if years else None
    if benchmark_daily is not None and len(benchmark_daily):
        aligned_b = benchmark_daily.reindex(daily.index).dropna()
        if len(aligned_b):
            mine_b = M.cagr(daily.loc[aligned_b.index].to_numpy(dtype=np.float64), annual)
            theirs_b = M.cagr(aligned_b.to_numpy(dtype=np.float64), annual)
            out["vsBenchmark"] = M.finite(mine_b - theirs_b) if mine_b is not None and theirs_b is not None else None
    if benchmark_label is not None:
        out["benchmarkLabel"] = benchmark_label
    if benchmark_is_equal:
        out["benchmarkIsEqual"] = True
    if equal_daily is not None and len(equal_daily):
        aligned_e = equal_daily.reindex(daily.index).dropna()
        if len(aligned_e):
            mine_e = M.cagr(daily.loc[aligned_e.index].to_numpy(dtype=np.float64), annual)
            theirs_e = M.cagr(aligned_e.to_numpy(dtype=np.float64), annual)
            out["vsEqualWeight"] = M.finite(mine_e - theirs_e) if mine_e is not None and theirs_e is not None else None
    return out


def cost_sensitivity_from_daily(
    gross_daily: pd.Series,
    costs_series: pd.Series,
    multiples: list[float] | tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 3.0),
    *,
    annual: float = 252.0,
    risk_free=0.0,
) -> list[dict[str, Any]]:
    """Millisecond pure-memory post-hoc cost sensitivity recomputation (zero optimizer reruns)."""
    g = gross_daily.to_numpy(dtype=np.float64)
    c = costs_series.reindex(gross_daily.index).fillna(0.0).to_numpy(dtype=np.float64)
    rate = risk_free.reindex(gross_daily.index).to_numpy(dtype=np.float64) if isinstance(risk_free, pd.Series) else risk_free
    years = len(g) / float(annual) if len(g) else None
    cases: list[dict[str, Any]] = []
    for m in multiples:
        mult = float(m)
        net_r = (1.0 + g) * (1.0 - mult * c) - 1.0
        eq = np.concatenate([[1.0], np.cumprod(1.0 + net_r)])
        cases.append({
            "costMultiple": mult,
            "cagr": M.cagr(net_r, annual),
            "sharpe": None if rate is None else M.sharpe(net_r, annual, rate),
            "maxDrawdown": M.equity_drawdown(eq),
            "totalReturn": M.finite(eq[-1] - 1.0) if len(net_r) else None,
            "costDrag": M.finite(float(np.sum(mult * c)) / years) if years else None,
        })
    return cases


def code_fitter(code_source, settings, roots=()):
    """Compile a new strategy namespace for each independent replay."""
    if __package__ and "." in __package__:
        from .. import talyx_quant as _talyx_quant
        from ..quant_api import research as q_research
    else:
        import talyx_quant as _talyx_quant
        from quant_api import research as q_research

    sys.modules.setdefault("talyx_quant", _talyx_quant)
    # Recreate imported project helpers as well as the entry namespace.
    if roots:
        for name, module in tuple(sys.modules.items()):
            if not isinstance(module, type(sys)):
                continue
            path = vars(module).get("__file__")
            if path and any(Path(path).is_relative_to(root) for root in roots):
                del sys.modules[name]
    q_research._bind_parameters(settings)
    ns: dict[str, Any] = {"__name__": "__talyx_allocation__"}
    exec(compile(code_source, "<allocation_code>", "exec"), ns)  # noqa: S102
    weights_fn = ns.get("weights")
    if not callable(weights_fn):
        raise ValueError("Allocation code must define a callable weights(returns_window, prev_weights, ctx=None) function.")

    def fit(window, previous, ctx):
        return fit_free_function(window, weights_fn, previous, ctx=ctx, settings=settings)

    return fit


def check_allocation_lookahead(code_source, returns, settings, *, cutoffs=3, tol=1e-9, roots=(), **inputs):
    """Distinguish no evidence and nondeterminism from a reproducible prefix mismatch."""
    def replay(end):
        data = {k: v.loc[:end].copy() if isinstance(v, (pd.Series, pd.DataFrame)) else v
                for k, v in inputs.items()}
        return backtest(returns.loc[:end], settings, fitter=code_fitter(code_source, settings, roots), **data)["periods"]

    def compare(left, right):
        other = {p["date"]: p for p in right}
        diffs = {}
        for p in left:
            date = p["date"]
            if date not in other or p["heldFrom"] != other[date]["heldFrom"]:
                return None
            diffs[str(date.date())] = float((p["plan"] - other[date]["plan"]).abs().max())
        return diffs

    full = replay(None)
    inconclusive = {"status": "inconclusive", "leaked": None, "checkedCutoffs": [], "maxDiff": None}
    if len(full) < 2 or cutoffs <= 0:
        return inconclusive
    repeated = compare(full, replay(None))
    if not repeated or max(repeated.values()) > tol:
        return {**inconclusive, "reason": t("The same inputs produced different weights.")}
    checked, offending = [], set()
    for i in np.unique(np.linspace(0, len(full) - 2, min(cutoffs, len(full) - 1), dtype=int)):
        end = full[i]["heldFrom"]
        diffs = compare(full[:i + 1], replay(end))
        if not diffs:
            continue
        mismatches = {d for d, diff in diffs.items() if diff > tol}
        offending.update(mismatches)
        checked.append({"cutoffDate": str(end.date()), "mismatchPeriods": len(mismatches), "maxDiff": max(diffs.values())})
    if not checked:
        return inconclusive
    return {"status": "leak_detected" if offending else "clean", "leaked": bool(offending),
            "checkedCutoffs": checked, "maxDiff": max(c["maxDiff"] for c in checked), "offendingDates": sorted(offending)[:20]}


def period_rows(period: dict[str, Any], settings: dict[str, Any], published=None) -> list[dict[str, Any]]:
    gs = groups_of(settings)
    before = period.get("drifted")
    return [
        {
            "asset": a,
            "group": gs.get(a),
            "weight": float(period["weights"][a]),
            "riskShare": float(period["riskShare"][a]),
            "published": None if published is None else float(published.get(a, 0.0)),
            "bound": period["bound"].get(a),
            "drifted": None if before is None else float(before[a]),
        }
        for a in period["weights"].index
    ]


__all__ = [
    "AllocationContext",
    "EPS",
    "PERIOD_CODE",
    "PER_YEAR",
    "STALE_DAYS",
    "SettingsError",
    "backtest",
    "build_fit_window",
    "check_allocation_lookahead",
    "check_feasible",
    "cost_sensitivity_from_daily",
    "estimator",
    "_solver_failures",
    "fit_custom",
    "fit_free_function",
    "fit_period",
    "groups_of",
    "metrics",
    "needs_benchmark",
    "period_rows",
    "pre_strip_window",
    "prior",
    "rebalance_days",
    "risk_free_per_bar",
    "select_rebalance_schedule",
    "validate_settings",
    "with_rate",
]
