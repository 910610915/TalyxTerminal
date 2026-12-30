"""Allocation run result tables, net-of-cost Cariño Brinson attribution, Price Styles v1 exposures, and risk measures."""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from . import i18n
from . import metrics as M


def periods_frame(periods):
    """One row a period: date, weights by asset (columns), turnover, cost."""
    weights = pd.DataFrame(
        [p["weights"].to_numpy() for p in periods],
        index=[p["heldFrom"] for p in periods],
        columns=list(periods[0]["weights"].index),
    )
    shares = pd.DataFrame(
        [p["riskShare"].to_numpy() for p in periods],
        index=weights.index,
        columns=weights.columns,
    )
    return weights, shares


def period_table(periods):
    """The Periods table of the Weights tab, newest first: turnover and cost of each period, the limits that bound, how the solver ended."""
    out = []
    for p in reversed(periods):
        out.append({
            "date": p["heldFrom"].strftime("%Y-%m-%d"),
            "decisionDate": p["date"].strftime("%Y-%m-%d"),
            "plannedTurnover": p["plannedTurnover"], "turnoverReason": p["turnoverReason"],
            "plannedCost": p["plannedCost"] * 1e4,
            "initial": p["initial"], "buys": p["buys"], "sales": p["sales"],
            "covFreq": p["covFreq"], "covSampleObs": p["covSampleObs"],
            "used": p["used"], "dropped": p["dropped"], "locked": p["locked"],
            "traded": bool(p["turnover"] > 1e-9),
            "turnover": float(p["turnover"]),
            "cost": float(p["cost"] * 1e4),
            "limits": ", ".join([f"{asset} {kind}" for asset, kind in p["bound"].items()] + list(p.get("left", []))),
            "status": p["status"],
            "note": p["note"],
            "fix": p.get("fix"),
            "deferralNotice": p.get("deferralNotice"),
        })
    return out


def _carino_factor(rp, rb):
    """Cariño logarithmic linking factor for single or cumulative returns (exact limit 1/(1+rp) when rp == rb).

    Clamps returns strictly above -1.0 so a total-loss day/period never yields -inf/NaN and nulls out the table.
    """
    rp_c = max(float(rp), -1.0 + 1e-12)
    rb_c = max(float(rb), -1.0 + 1e-12)
    diff = rp_c - rb_c
    if abs(diff) > 1e-12:
        val = (np.log1p(rp_c) - np.log1p(rb_c)) / diff
        return float(val) if np.isfinite(val) else 1.0
    val = 1.0 / (1.0 + rp_c)
    return float(val) if np.isfinite(val) else 1.0


def brinson(
    held,
    returns,
    groups,
    bench_weights=None,
    bench_returns=None,
    *,
    costs_series=None,
    benchmark_costs=None,
    borrow_costs=None,
    margin_interest=None,
    net_daily=None,
    cash_rate=0.0,
):
    """Net-of-cost Brinson-Fachler three-term attribution chained via Cariño linking, preserving Day-0 buy-in cost (A9 / C9).

    Accounting identity on EVERY day ``t`` (including Day-0 buy-in where ``r_gross=0, r_bench=0, -c_eff=-c_0``):
        ``c_eff_t = (1 + r_gross_t) * c_t``
        ``r_net_t = (1 + r_gross_t) * (1 - c_t) - 1 = r_gross_t - c_eff_t``
        ``r_net_t - r_bench_t = sum_g (alloc_{t,g} + selec_{t,g} + inter_{t,g}) - c_eff_t - borrow_t - margin_t``

    Cariño linking factor ``alpha_t = k(r_net_t, r_bench_t) / K(R_net, R_bench)`` guarantees:
        ``sum_g (Alloc_g + Selec_g + Inter_g) + costDrag == R_net - R_bench`` to ``< 1e-14``.

    Degraded out-of-pool branch ALSO computes net-of-cost asset/group contributions and net excess.
    """
    if held is None or held.empty:
        return None
    held = held.reindex(columns=list(returns.columns)).fillna(0.0)
    r_pool = returns.reindex(held.index).fillna(0.0)
    from .allocation_holdings import _cash_rate_array

    cash_rf_all = _cash_rate_array(cash_rate, held.index, len(held)).copy()
    held_arr_all = held.to_numpy(dtype=np.float64)
    if len(held) > 0 and float(np.abs(held_arr_all[0]).sum()) <= 1e-12:
        cash_rf_all[0] = 0.0
    p_idle_cash_all = np.maximum(0.0, 1.0 - np.maximum(held_arr_all, 0.0).sum(axis=1))
    b_series = (
        pd.Series(borrow_costs, dtype=float).reindex(held.index).fillna(0.0)
        if borrow_costs is not None
        else pd.Series(0.0, index=held.index, dtype=float)
    )
    m_series = (
        pd.Series(margin_interest, dtype=float).reindex(held.index).fillna(0.0)
        if margin_interest is not None
        else pd.Series(0.0, index=held.index, dtype=float)
    )
    gross_before_borrow = (held * r_pool).sum(axis=1) + pd.Series(p_idle_cash_all * cash_rf_all, index=held.index)
    gross_daily = gross_before_borrow - b_series - m_series

    if costs_series is not None:
        c_series = pd.Series(costs_series, dtype=float).reindex(held.index).fillna(0.0)
        c_eff = (1.0 + gross_daily) * c_series
        port_net = gross_daily - c_eff
    elif net_daily is not None:
        port_net = pd.Series(net_daily, dtype=float).reindex(held.index).fillna(0.0)
        c_eff = gross_daily - port_net
    else:
        c_eff = pd.Series(0.0, index=held.index, dtype=float)
        port_net = gross_daily

    def _degraded(b_series_in):
        if b_series_in is None:
            return None
        b_aligned = pd.Series(b_series_in, dtype=float).reindex(held.index)
        # Preserve Day-0 buy-in day with r_bench = 0.0 when benchmark starts on Day 1 OR portfolio weights are all 0 on Day 0.
        if len(b_aligned) > 0 and (pd.isna(b_aligned.iloc[0]) or float(np.abs(held.iloc[0]).sum()) <= 1e-12):
            b_aligned = b_aligned.copy()
            b_aligned.iloc[0] = 0.0
        b_valid = b_aligned.dropna()
        if b_valid.empty:
            return None
        p_sub = port_net.loc[b_valid.index]
        g_sub = gross_before_borrow.loc[b_valid.index]
        c_sub = (c_eff + b_series + m_series).loc[b_valid.index]
        brw_sub = b_series.loc[b_valid.index]
        mrg_sub = m_series.loc[b_valid.index]
        rp_net = float(np.prod(1.0 + p_sub.to_numpy(dtype=np.float64)) - 1.0)
        rb_tot = float(np.prod(1.0 + b_valid.to_numpy(dtype=np.float64)) - 1.0)
        opening = (1 + p_sub).cumprod().shift(1, fill_value=1.)
        asset_contribs = (held.loc[b_valid.index] * r_pool.loc[b_valid.index]).mul(opening, axis=0).sum(axis=0)
        group_contribs: dict[str, float] = {}
        for asset, val in asset_contribs.items():
            grp = groups.get(asset, "Other")
            group_contribs[grp] = group_contribs.get(grp, 0.0) + float(val)
        total_out: dict[str, float | None] = {
            "allocation": None,
            "selection": None,
            "interaction": None,
            "costDrag": float(-(c_sub * opening).sum()),
            "grossReturn": float(np.prod(1.0 + g_sub.to_numpy(dtype=np.float64)) - 1.0),
            "netReturn": rp_net,
            "benchmarkReturn": rb_tot,
            "excess": rp_net - rb_tot,
        }
        if float(np.abs(brw_sub.to_numpy(dtype=np.float64)).sum()) > 0.0:
            total_out["borrowCostDrag"] = float(-(brw_sub * opening).sum())
        if float(np.abs(mrg_sub.to_numpy(dtype=np.float64)).sum()) > 0.0:
            total_out["marginInterestDrag"] = float(-(mrg_sub * opening).sum())
        return {
            "outOfPool": True,
            "netOfCost": True,
            "rows": [],
            "assetContributions": {str(k): float(v) for k, v in asset_contribs.items()},
            "groupContributions": group_contribs,
            "total": total_out,
        }

    if bench_weights is None or bench_weights.empty:
        return _degraded(bench_returns)

    bench_cols = list(bench_weights.columns)
    out_of_pool = any(col not in returns.columns for col in bench_cols)
    if out_of_pool:
        return _degraded(bench_returns)

    bw = bench_weights.reindex(held.index)
    # Preserve Day-0 buy-in day (r_gross = 0, r_bench = 0, -c_eff = -c_0) when benchmark opening weights start on Day 1.
    if len(bw) > 0 and bw.iloc[0].isna().all():
        bw = bw.copy()
        bw.iloc[0] = 0.0
    bw = bw.dropna(how="any")
    if bw.empty:
        return None
    common = bw.index
    wp_assets = held.loc[common]
    wb_assets = bw.reindex(columns=list(returns.columns), fill_value=0.0)
    r = returns.loc[common].fillna(0.0)
    # On Day-0 buy-in day (when portfolio weights are all 0 before close buy-in), zero benchmark day-0 return too.
    if len(common) > 0 and float(np.abs(wp_assets.iloc[0]).sum()) <= 1e-12:
        wb_assets = wb_assets.copy()
        wb_assets.iloc[0] = 0.0

    group_names = list(dict.fromkeys(groups.get(a, "Other") for a in returns.columns))
    wp_arr_common = wp_assets.to_numpy(dtype=np.float64)
    wb_arr_common = wb_assets.to_numpy(dtype=np.float64)
    p_cash = 1.0 - wp_arr_common.sum(axis=1)
    b_cash = 1.0 - wb_arr_common.sum(axis=1)
    p_idle_cash = np.maximum(0.0, 1.0 - np.maximum(wp_arr_common, 0.0).sum(axis=1))
    b_idle_cash = np.maximum(0.0, 1.0 - np.maximum(wb_arr_common, 0.0).sum(axis=1))
    has_cash = bool(np.max(np.abs(p_cash)) > 1e-12 or np.max(np.abs(b_cash)) > 1e-12)
    cash_label = "Uninvested cash" if "Cash" in group_names else "Cash"
    all_entries = [(g, False) for g in group_names] + ([(cash_label, True)] if has_cash else [])

    n_days = len(common)
    n_groups = len(all_entries)
    wp = np.zeros((n_days, n_groups), dtype=np.float64)
    wb = np.zeros((n_days, n_groups), dtype=np.float64)
    p_contrib = np.zeros((n_days, n_groups), dtype=np.float64)
    b_contrib = np.zeros((n_days, n_groups), dtype=np.float64)
    rp_g = np.zeros((n_days, n_groups), dtype=np.float64)
    rb_g = np.zeros((n_days, n_groups), dtype=np.float64)

    cash_rf_common = _cash_rate_array(cash_rate, common, n_days).copy()
    if n_days > 0 and float(np.abs(wp_arr_common[0]).sum()) <= 1e-12:
        cash_rf_common[0] = 0.0
    for j, (g, is_uninvested_cash) in enumerate(all_entries):
        if is_uninvested_cash:
            wp[:, j] = p_cash
            wb[:, j] = b_cash
            p_c = p_idle_cash * cash_rf_common
            b_c = b_idle_cash * cash_rf_common
            p_contrib[:, j] = p_c
            b_contrib[:, j] = b_c
            has_wb_c = np.abs(b_cash) > 1e-12
            has_wp_c = np.abs(p_cash) > 1e-12
            rb_g[:, j] = np.where(has_wb_c, b_c / np.where(has_wb_c, b_cash, 1.0), cash_rf_common)
            rp_g[:, j] = np.where(has_wp_c, p_c / np.where(has_wp_c, p_cash, 1.0), rb_g[:, j])
            continue
        members = [a for a in returns.columns if groups.get(a, "Other") == g]
        wp_m = wp_assets[members].to_numpy(dtype=np.float64)
        wb_m = wb_assets[members].to_numpy(dtype=np.float64)
        r_m = r[members].to_numpy(dtype=np.float64)
        wp_sum = wp_m.sum(axis=1)
        wb_sum = wb_m.sum(axis=1)
        wp[:, j] = wp_sum
        wb[:, j] = wb_sum
        b_c = (wb_m * r_m).sum(axis=1)
        p_c = (wp_m * r_m).sum(axis=1)
        b_contrib[:, j] = b_c
        p_contrib[:, j] = p_c
        ew_r = r_m.mean(axis=1) if len(members) else np.zeros(n_days, dtype=np.float64)
        has_wb = np.abs(wb_sum) > 1e-12
        has_wp = np.abs(wp_sum) > 1e-12
        rb_g[:, j] = np.where(has_wb, b_c / np.where(has_wb, wb_sum, 1.0), ew_r)
        rp_g[:, j] = np.where(has_wp, p_c / np.where(has_wp, wp_sum, 1.0), rb_g[:, j])

    rp_gross_t = p_contrib.sum(axis=1)
    rb_gross_t = b_contrib.sum(axis=1)
    bench_fee = (1 + rb_gross_t) * benchmark_costs.loc[common].to_numpy() if benchmark_costs is not None else 0.
    rb_t = rb_gross_t - bench_fee
    c_eff_t = c_eff.loc[common].to_numpy(dtype=np.float64)
    b_cost_t = b_series.loc[common].to_numpy(dtype=np.float64)
    m_cost_t = m_series.loc[common].to_numpy(dtype=np.float64)
    rp_net_t = rp_gross_t - c_eff_t - b_cost_t - m_cost_t

    rp_net_total = float(np.prod(1.0 + rp_net_t) - 1.0)
    rb_total = float(np.prod(1.0 + rb_t) - 1.0)
    k_total = _carino_factor(rp_net_total, rb_total)
    if not np.isfinite(k_total) or abs(k_total) <= 1e-15:
        alpha = np.ones(n_days, dtype=np.float64)
    else:
        alpha = np.array([_carino_factor(float(rp_net_t[t]), float(rb_t[t])) / k_total for t in range(n_days)], dtype=np.float64)
        alpha = np.where(np.isfinite(alpha), alpha, 1.0)

    has_wp_mat = np.abs(wp) > 1e-12
    has_wb_mat = np.abs(wb) > 1e-12
    alloc_t = (wp - wb) * (rb_g - rb_t[:, None]) - np.where(has_wb_mat, 0.0, b_contrib - wb * rb_g)
    residual_p = p_contrib - wp * rb_g
    selec_t = np.where(has_wp_mat, wb * (rp_g - rb_g), np.where(has_wb_mat, residual_p, 0.0))
    inter_t = np.where(has_wp_mat, (wp - wb) * (rp_g - rb_g), np.where(has_wb_mat, 0.0, residual_p))

    alloc = (alpha[:, None] * alloc_t).sum(axis=0)
    selec = (alpha[:, None] * selec_t).sum(axis=0)
    inter = (alpha[:, None] * inter_t).sum(axis=0)
    linked_borrow_drag = float((alpha * (-b_cost_t)).sum())
    linked_margin_drag = float((alpha * (-m_cost_t)).sum())
    linked_cost_drag = float((alpha * (bench_fee - c_eff_t - b_cost_t - m_cost_t)).sum())

    rows = [
        {
            "group": g,
            "allocation": float(alloc[j]),
            "selection": float(selec[j]),
            "interaction": float(inter[j]),
            "total": float(alloc[j] + selec[j] + inter[j]),
        }
        for j, (g, _is_cash) in enumerate(all_entries)
    ]
    net_excess = float(rp_net_total - rb_total)
    sum_parts = float(alloc.sum() + selec.sum() + inter.sum() + linked_cost_drag)
    total_dict: dict[str, float] = {
        "allocation": float(alloc.sum()),
        "selection": float(selec.sum()),
        "interaction": float(inter.sum()),
        "costDrag": linked_cost_drag,
        "netReturn": rp_net_total,
        "benchmarkReturn": rb_total,
        "excess": net_excess,
        "closureError": abs(sum_parts - net_excess),
    }
    if float(np.abs(b_cost_t).sum()) > 0.0:
        total_dict["borrowCostDrag"] = linked_borrow_drag
    if float(np.abs(m_cost_t).sum()) > 0.0:
        total_dict["marginInterestDrag"] = linked_margin_drag
    return {
        "outOfPool": False,
        "netOfCost": True,
        "includesDayZero": True,
        "rows": rows,
        "total": total_dict,
    }


class PoolPanel:
    """The pool's stocks as the small panel ``styles.price_styles`` reads: finite bars within each asset's live span mark membership so ended assets never get fake 0% returns."""

    def __init__(
        self,
        returns: pd.DataFrame,
        amount: pd.DataFrame | None,
        *,
        active_mask: Any = None,
        last: dict[str, pd.Timestamp] | None = None,
    ):
        from . import styles

        self.names = list(returns.columns)
        masked = returns.copy()
        if active_mask is not None:
            am = active_mask.reindex(index=returns.index, columns=returns.columns).fillna(False).to_numpy(dtype=bool)
            masked = masked.where(am)
        if last:
            idx = returns.index
            idx_naive = (
                idx.tz_convert("UTC").tz_localize(None)
                if isinstance(idx, pd.DatetimeIndex) and idx.tz is not None
                else idx
            )
            for col in masked.columns:
                end_ts = last.get(str(col))
                if end_ts is not None:
                    end_naive = pd.Timestamp(end_ts)
                    if end_naive.tzinfo is not None:
                        end_naive = end_naive.tz_convert("UTC").tz_localize(None)
                    masked[col] = masked[col].where(idx_naive <= end_naive)
        self.returns = masked.to_numpy(dtype=np.float64)
        self.member = np.isfinite(self.returns)
        cum_close = (1.0 + masked.fillna(0.0)).cumprod().where(masked.notna())
        self.fields = {"close": cum_close.to_numpy(dtype=np.float64)}
        self._derived = {"returns": self.returns}
        if amount is not None:
            amt_arr = amount.reindex(index=returns.index, columns=returns.columns).to_numpy(dtype=np.float64)
            amt_arr = np.where(self.member, amt_arr, np.nan)
            self._derived["amount"] = amt_arr
            self._derived["size"] = styles.rolling_mean(amt_arr, 30, 15)
        else:
            self._derived["amount"] = np.full(self.returns.shape, np.nan)
            self._derived["size"] = np.full(self.returns.shape, np.nan)

    def derived(self, name):
        return self._derived[name]

    def cached(self, key, compute):
        return compute()


def style_exposures(
    returns,
    held,
    groups=None,
    amount=None,
    annual=252,
    daily=None,
    *,
    active_mask: pd.DataFrame | None = None,
    last: dict[str, pd.Timestamp] | None = None,
):
    """The portfolio's exposure to the price styles ``styles.py`` defines over the pool's non-strategy market assets."""
    from . import styles

    grp_map = groups or {}
    # Prefer non-strategy market assets (Stocks / Funds / ETFs / custom group names) rather than hardcoding "Stocks".
    eligible = [a for a in returns.columns if grp_map.get(a, "Other") not in {"Strategies", "Cash"}]
    if len(eligible) < 3:
        eligible = list(returns.columns)
    if len(eligible) < 3:
        return []
    stocks = eligible
    r = returns[stocks]
    amt_sub = amount[stocks].reindex(r.index) if amount is not None and all(s in amount.columns for s in stocks) else None
    am_sub = active_mask[stocks].reindex(r.index) if active_mask is not None and all(s in active_mask.columns for s in stocks) else None
    panel = PoolPanel(r, amt_sub, active_mask=am_sub, last=last)
    values = styles.price_styles(panel)
    held_stocks = held.reindex(index=returns.index, columns=list(returns.columns)).fillna(0.0)[stocks]
    r_arr = panel.returns
    held_arr = held_stocks.to_numpy(dtype=np.float64)
    live = held_arr.sum(axis=1) > 1e-9

    rows, total = [], 0.0
    for name, raw in values.items():
        z = styles._zscore_rows(np.where(np.isfinite(raw), raw, np.nan))
        if np.isfinite(z).sum() < 20:
            continue
        z_prev = np.vstack([np.full((1, z.shape[1]), np.nan), z[:-1]])
        ok = np.isfinite(z_prev) & np.isfinite(r_arr)
        z_ok = np.where(ok, z_prev, 0.0)
        r_ok = np.where(ok, r_arr, 0.0)
        with np.errstate(invalid="ignore", divide="ignore"):
            slope = (z_ok * r_ok).sum(axis=1) / (z_ok ** 2).sum(axis=1)
        slope = np.where(np.isfinite(slope), slope, 0.0)
        exposure = (held_arr * np.nan_to_num(z_prev)).sum(axis=1)
        series = pd.Series(exposure[live])
        if series.empty:
            continue
        contribution = float((exposure * slope)[live].mean() * annual)
        total += contribution
        rows.append({"style": name, "average": float(series.mean()), "now": float(exposure[live][-1]), "contribution": contribution})
    if rows and daily is not None:
        rows.append({"style": "Specific", "average": None, "now": None, "contribution": float(daily.mean() * annual - total)})
    return rows


PERIOD_OF = {12: i18n.mark("Monthly"), 52: i18n.mark("Weekly"), 252: i18n.mark("Daily")}


def risk_measures(daily, benchmark=None, annual=None, vol_figure=None, benchmark_label=None):
    """Whole-run risk numbers of the run's returns: VaR 95%, CVaR 95%, CDaR 95%, and tracking error."""
    r = daily.to_numpy(float)
    var, cvar = M.value_at_risk(r, 0.95)
    growth = (1 + daily).cumprod()
    depth = M.drawdown_path(growth, 1.0)
    deep = np.quantile(depth, 0.05)
    period = i18n.t(PERIOD_OF.get(annual, i18n.mark("Daily")))
    rows = [
        {"label": i18n.t("{period} VaR 95%", period=period), "value": var},
        {"label": i18n.t("{period} CVaR 95%", period=period), "value": cvar},
        {"label": i18n.t("CDaR 95%"), "value": float(depth[depth <= deep].mean())},
    ]
    if benchmark is not None and len(daily) > 2:
        aligned = benchmark.reindex(daily.index).dropna()
        if len(aligned) > 2:
            te_label = i18n.t("Tracking error vs {benchmark}", benchmark=benchmark_label) if benchmark_label else i18n.t("Tracking error vs 60/40")
            rows.append({"label": te_label, "value": float((daily.loc[aligned.index] - aligned).std() * np.sqrt(annual)), "plain": True})
    traces = {tr.get("meta", {}).get("key"): tr for tr in (vol_figure or {}).get("data", [])} if isinstance(vol_figure, dict) else {}
    for key, label in (("predicted", i18n.mark("Predicted volatility, average")), ("realized", i18n.mark("Realized next month, average"))):
        values = [v for v in (traces.get(key) or {}).get("y", []) if v is not None]
        if values:
            rows.append({"label": i18n.t(label), "value": float(np.mean(values)) / 100.0, "plain": True})
    return rows
