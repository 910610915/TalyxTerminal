"""On-demand neutral strategy analyses (zero red/green pass/fail thresholds):
1. Code truncation lookahead check (persisted non-blocking badge, code-leakage scope).
2. Per-calendar-year independent reruns (``by_year``).
3. Cost multiple & capital-scale reruns (``strategy_cost_sensitivity``).
4. Pure read-only in-memory Monte Carlo trade shuffle + top-5 profit share (``monte_carlo``).
"""
from __future__ import annotations

import math
import time
from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np

from .. import metrics as M
from .clock import ClockEngine
from .market_data import MarketData
from .sweep import slice_market_data, window_rates
from .types import EngineConfig, RunResult


def run_lookahead_check(
    data: MarketData,
    strategy_factory,
    config: EngineConfig,
    *,
    cut_fraction: float = 0.6,
    tol: float = 1e-9,
) -> dict[str, Any]:
    """Truncation consistency lookahead check on strategy code.

    Runs the strategy on the full dataset and on a strictly truncated prefix ``[0 .. cut]``
    where bars ``> cut`` do not exist in memory, then verifies fills, equity, and orders
    on ``0 .. cut`` match identically. Persists a non-blocking badge explicitly scoped to
    strategy code leakage.
    """
    n_bars = data.n_bars
    now_ms = int(time.time() * 1000)
    if n_bars < 6 or config.trade_from_bar >= n_bars - 1:
        return {
            "status": "inconclusive",
            "scope": "code_only",
            "description": "Checks strategy code truncation consistency only (too few bars to split).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }

    cut = max(3, config.trade_from_bar, min(n_bars - 2, int(round(n_bars * cut_fraction))))
    full_cfg = replace(config, lightweight=False, risk_free_per_day=0.0)

    def replay(sample):
        engine = ClockEngine(sample, strategy_factory(config.params), full_cfg)
        engine.capture_bar = cut
        result = engine.run()
        return result, engine.order_snapshot

    full_res, orders_full = replay(data)
    trunc_data = slice_market_data(data, 0, cut + 1)
    trunc_res, orders_trunc = replay(trunc_data)

    mismatches: list[dict[str, Any]] = []

    # Compare equity curve up to cut bar
    eq_full = full_res.equity_curve[: cut + 1]
    eq_trunc = trunc_res.equity_curve[: cut + 1]
    max_eq_diff = float(np.max(np.abs(eq_full - eq_trunc))) if len(eq_full) else 0.0
    if max_eq_diff > tol:
        first_diff = int(np.flatnonzero(np.abs(eq_full - eq_trunc) > tol)[0])
        mismatches.append({
            "kind": "equity",
            "firstBar": first_diff,
            "fullValue": float(eq_full[first_diff]),
            "truncatedValue": float(eq_trunc[first_diff]),
            "maxAbsDiff": max_eq_diff,
        })

    # Compare executed fills strictly up to cut bar
    fills_full = [
        (f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8))
        for f in full_res.fills
        if f.bar_idx <= cut
    ]
    fills_trunc = [
        (f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8))
        for f in trunc_res.fills
        if f.bar_idx <= cut
    ]
    if fills_full != fills_trunc:
        mismatches.append({
            "kind": "fills",
            "fullCount": len(fills_full),
            "truncatedCount": len(fills_trunc),
            "sampleFull": fills_full[:5],
            "sampleTruncated": fills_trunc[:5],
        })

    # Compare states captured at the same instant, before any terminal expiry.
    if orders_full != orders_trunc:
        mismatches.append({
            "kind": "orders",
            "fullCount": len(orders_full),
            "truncatedCount": len(orders_trunc),
        })

    cut_date = date.fromordinal(int(data.session_ids[cut, 0])).isoformat()
    status = "clean" if not mismatches else "mismatch"
    if mismatches:
        for sample, prior, orders in ((data, full_res, orders_full), (trunc_data, trunc_res, orders_trunc)):
            repeat, order_state = replay(sample)
            if orders != order_state or not np.allclose(repeat.equity_curve, prior.equity_curve, atol=tol, rtol=0):
                status = "inconclusive"
                break
    return {
        "status": status,
        "scope": "code_only",
        "description": (
            "Truncation consistency check on strategy code only "
            "(verifies decisions up to the cut bar do not depend on later bars; "
            "does not audit upstream external datasets)."
        ),
        "cutBar": cut,
        "cutDate": cut_date,
        "maxEquityDiff": max_eq_diff,
        "mismatches": mismatches,
        "checkedAt": now_ms,
    }


def run_by_year(
    data: MarketData,
    strategy_factory,
    config: EngineConfig,
    *,
    warmup_bars: int = 0,
) -> dict[str, Any]:
    """Neutral independent per-calendar-year reruns from flat initial capital."""
    n_bars = data.n_bars
    if n_bars == 0:
        return {"years": []}

    years_per_bar = [date.fromordinal(int(ord_val)).year for ord_val in data.daily_day_ids.tolist()]
    unique_years = sorted(set(years_per_bar))
    rows: list[dict[str, Any]] = []

    for yr in unique_years:
        indices = [i for i, y in enumerate(years_per_bar) if y == yr]
        if len(indices) < 2:
            continue
        start_bar = indices[0]
        end_bar = indices[-1] + 1
        warm_start = max(0, start_bar - max(0, int(warmup_bars)))
        trade_from = start_bar - warm_start
        sub = slice_market_data(data, warm_start, end_bar)
        yr_cfg = replace(config, lightweight=False, trade_from_bar=trade_from,
                         risk_free_per_day=window_rates(data, config, start_bar, end_bar))
        res = ClockEngine(sub, strategy_factory(config.params), yr_cfg).run()
        yr_stats = res.stats
        rows.append({
            "year": yr,
            "bars": end_bar - start_bar,
            "warmupBars": trade_from,
            "finalEquity": res.final_equity,
            "stats": yr_stats,
            "costs": res.costs,
        })

    return {"years": rows}


def run_cost_sensitivity(
    data: MarketData,
    strategy_factory,
    config: EngineConfig,
    *,
    cost_multiples: list[float] | None = None,
    capitals: list[float] | None = None,
) -> dict[str, Any]:
    """Neutral strategy reruns across cost multiples and/or capital scales (zero red/green thresholds)."""
    multiples = list(cost_multiples) if cost_multiples else [0.0, 1.0, 2.0, 3.0]
    cap_list = list(capitals) if capitals is not None else [config.initial_capital * k for k in (0.5, 1, 2)]

    def scenario(name, value, **override):
        cfg = replace(config, lightweight=True, **override)
        res = ClockEngine(data, strategy_factory(config.params), cfg).run()
        return {
            name: value,
            "finalEquity": res.final_equity,
            **{k: res.stats[k] for k in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "trades")},
            "costsTotal": res.costs["total"],
        }

    multiple_rows = []
    for mult in multiples:
        m = float(mult)
        if not math.isfinite(m) or m < 0.0:
            raise ValueError(f"costMultiple must be a finite number >= 0; got {mult!r}")
        multiple_rows.append(scenario("costMultiple", m, cost_multiple=m))

    capital_rows = []
    for cap in cap_list:
        c = float(cap)
        if not math.isfinite(c) or c <= 0.0:
            raise ValueError(f"capital must be a positive finite number; got {cap!r}")
        capital_rows.append(scenario("capital", c, initial_capital=c))

    return {
        "costMultiples": multiple_rows,
        "capitals": capital_rows,
    }


def run_monte_carlo(
    closed_pnls: list[float],
    capital: float,
    *,
    simulations: int = M.SHUFFLES,
    seed: int = M.SHUFFLE_SEED,
) -> dict[str, Any]:
    """Pure read-only in-memory trade-order shuffle & top-5 profit share (zero thresholds)."""
    pnls = [float(x) for x in closed_pnls if isinstance(x, (int, float)) and math.isfinite(float(x))]
    if not pnls:
        return {
            "trades": 0,
            "simulations": simulations,
            "seed": seed,
            "drawdown": None,
            "topFiveShare": None,
            "topFiveCount": 0,
        }
    pnl_arr = np.asarray(pnls, dtype=float)
    rng = np.random.default_rng(int(seed))
    drawdowns = np.array(
        [M.path_drawdown(rng.permutation(pnl_arr), float(capital)) for _ in range(int(simulations))],
        dtype=float,
    )
    p50 = float(np.quantile(drawdowns, 0.50))
    p95 = float(np.quantile(drawdowns, 0.05))
    p99 = float(np.quantile(drawdowns, 0.01))
    shuffled = {
        "actual": M.path_drawdown(pnl_arr, float(capital)),
        "p50": p50,
        "median": p50,
        "p95": p95,
        "p99": p99,
        "worst": float(drawdowns.min()),
    }
    net_profit = sum(pnls)
    pos_sorted = sorted((p for p in pnls if p > 0.0), reverse=True)
    top5 = sum(pos_sorted[:5])
    top5_share = (top5 / net_profit) if net_profit > 0.0 else None
    return {
        "trades": len(pnls),
        "simulations": int(simulations),
        "seed": int(seed),
        "drawdown": shuffled,
        "topFiveShare": M.finite(top5_share),
        "topFiveCount": min(5, len(pos_sorted)),
    }


def extract_closed_pnls(result: RunResult) -> list[float]:
    return [float(tr.pnl) for tr in result.trades if tr.exit_bar is not None and math.isfinite(tr.pnl)]


def run_walk_forward_lookahead_check(
    data: MarketData,
    strategy_factory,
    config: EngineConfig,
    wf_params: dict[str, Any],
    *,
    cut_fraction: float = 0.75,
    tol: float = 1e-9,
) -> dict[str, Any]:
    """Truncation consistency check for Walk-Forward: re-runs param selection + continuous execution on truncated data."""
    from .sweep import _compute_walk_windows, run_walk_forward

    n_bars = data.n_bars
    now_ms = int(time.time() * 1000)
    axes = list(wf_params.get("axes") or [])
    window_type = str(wf_params.get("windowType") or "rolling")
    unit = str(wf_params.get("unit") or "month")
    train_len = int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12)
    test_len = int(wf_params.get("testLength") or wf_params.get("testMonths") or 3)
    warmup_bars = wf_params.get("warmupBars")
    pick_by = str(wf_params.get("pickBy") or "sharpe")

    clock_ns = (
        data.open_times_ns
        if unit in ("hour", "day", "week")
        else (data.daily_day_ids.astype(np.int64) - 719163) * 86_400_000_000_000
    )
    windows = _compute_walk_windows(clock_ns, window_type=window_type, unit=unit, train_length=train_len, test_length=test_len)
    if not windows or n_bars < 6:
        return {
            "status": "inconclusive",
            "scope": "walk_forward_selection_and_execution",
            "description": "Checks Walk-Forward parameter selection and execution consistency on truncated data (too few windows).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }

    first_te_end = windows[0][3]
    cut = max(first_te_end, min(n_bars - 2, int(round(n_bars * cut_fraction))))
    if cut >= n_bars - 1:
        return {
            "status": "inconclusive",
            "scope": "walk_forward_selection_and_execution",
            "description": "Checks Walk-Forward parameter selection and execution consistency (too few bars after first OOS window).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }

    wf_cfg = replace(config, lightweight=False, risk_free_per_day=0.0)
    full_wf = run_walk_forward(
        data,
        axes,
        wf_cfg,
        strategy_factory=strategy_factory,
        window_type=window_type,
        unit=unit,
        train_length=train_len,
        test_length=test_len,
        warmup_bars=warmup_bars,
        pick_by=pick_by,
        include_run_result=True,
    )
    trunc_data = slice_market_data(data, 0, cut + 1)
    trunc_wf = run_walk_forward(
        trunc_data,
        axes,
        wf_cfg,
        strategy_factory=strategy_factory,
        window_type=window_type,
        unit=unit,
        train_length=train_len,
        test_length=test_len,
        warmup_bars=warmup_bars,
        pick_by=pick_by,
        include_run_result=True,
    )

    mismatches: list[dict[str, Any]] = []
    # 1. Verify picked parameters for every shared window match identically
    shared_w = min(len(full_wf["windows"]), len(trunc_wf["windows"]))
    for idx in range(shared_w):
        if full_wf["windows"][idx]["pickedParams"] != trunc_wf["windows"][idx]["pickedParams"]:
            mismatches.append({
                "kind": "picked_params",
                "window": idx + 1,
                "fullParams": full_wf["windows"][idx]["pickedParams"],
                "truncatedParams": trunc_wf["windows"][idx]["pickedParams"],
            })

    # 2. Compare bar-level equity curve on [first_te_start .. cut]
    full_res: RunResult = full_wf["runResult"]
    trunc_res: RunResult = trunc_wf["runResult"]
    start_b = windows[0][2]
    eq_full = full_res.equity_curve[start_b : cut + 1]
    eq_trunc = trunc_res.equity_curve[start_b : cut + 1]
    max_eq_diff = float(np.max(np.abs(eq_full - eq_trunc))) if len(eq_full) else 0.0
    if max_eq_diff > tol:
        first_rel = int(np.flatnonzero(np.abs(eq_full - eq_trunc) > tol)[0])
        mismatches.append({
            "kind": "equity",
            "firstBar": start_b + first_rel,
            "fullValue": float(eq_full[first_rel]),
            "truncatedValue": float(eq_trunc[first_rel]),
            "maxAbsDiff": max_eq_diff,
        })

    # 3. Compare fills strictly up to cut
    fills_full = [(f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8)) for f in full_res.fills if f.bar_idx <= cut]
    fills_trunc = [(f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8)) for f in trunc_res.fills if f.bar_idx <= cut]
    if fills_full != fills_trunc:
        mismatches.append({
            "kind": "fills",
            "fullCount": len(fills_full),
            "truncatedCount": len(fills_trunc),
        })

    cut_date = date.fromordinal(int(data.session_ids[cut, 0])).isoformat()
    return {
        "status": "clean" if not mismatches else "mismatch",
        "scope": "walk_forward_selection_and_execution",
        "description": "Re-runs Walk-Forward parameter selection and continuous execution on a truncated prefix.",
        "cutBar": cut,
        "cutDate": cut_date,
        "maxEquityDiff": max_eq_diff,
        "mismatches": mismatches,
        "checkedAt": now_ms,
    }


def run_walk_forward_by_year(
    wf_result: RunResult,
    config: EngineConfig,
    *,
    data: MarketData | None = None,
) -> dict[str, Any]:
    """Slice continuous Walk-Forward OOS equity & trades by calendar year."""
    years_out: list[dict[str, Any]] = []
    if len(wf_result.daily_session_ids) == 0:
        return {"years": years_out}
    n_days_total = len(wf_result.daily_session_ids)
    year_arr = np.array([date.fromordinal(int(o)).year for o in wf_result.daily_session_ids], dtype=np.int32)
    rf_raw = config.risk_free_per_day
    rf_is_scalar = np.ndim(rf_raw) == 0
    rf_arr = None if rf_is_scalar else np.asarray(rf_raw, dtype=np.float64)
    sid_to_rf: dict[int, float] | None = None
    if not rf_is_scalar and rf_arr is not None and data is not None and data.session_ends is not None:
        ends = np.flatnonzero(data.session_ends)
        if len(ends) == len(rf_arr):
            sid_to_rf = {
                int(data.daily_day_ids[int(end_b)]): float(rf_arr[k])
                for k, end_b in enumerate(ends)
            }

    for yr in sorted({int(y) for y in year_arr}):
        idxs = np.flatnonzero(year_arr == yr)
        if len(idxs) == 0:
            continue
        i0, i1 = int(idxs[0]), int(idxs[-1])
        seg_eq = wf_result.daily_equity[i0 : i1 + 2]
        first_sid = int(wf_result.daily_session_ids[i0])
        last_sid = int(wf_result.daily_session_ids[i1])

        yr_bar_start: int | None = None
        yr_bar_end: int | None = None
        if data is not None and data.n_bars > 0:
            day_bars = np.flatnonzero((data.daily_day_ids >= first_sid) & (data.daily_day_ids <= last_sid))
            if len(day_bars) > 0:
                yr_bar_start = int(day_bars[0])
                yr_bar_end = int(day_bars[-1])
                yr_start_ns = int(data.open_times_ns[yr_bar_start])
                yr_end_ns = max(int(wf_result.daily_close_times_ns[i1]), int(data.close_times_ns[yr_bar_end]))
            else:
                yr_start_ns = int(wf_result.daily_close_times_ns[i0 - 1]) + 1 if i0 > 0 else 0
                yr_end_ns = int(wf_result.daily_close_times_ns[i1])
        else:
            if i0 > 0:
                yr_start_ns = int(wf_result.daily_close_times_ns[i0 - 1]) + 1
            elif wf_result.bar_open_times_ns is not None and len(wf_result.bar_open_times_ns) > 0:
                yr_start_ns = min(int(wf_result.daily_times_ns[0]), int(wf_result.bar_open_times_ns[0]))
            else:
                yr_start_ns = 0
            yr_end_ns = int(wf_result.daily_close_times_ns[i1])

        def _in_year(
            bar_idx: int | None,
            ts_ns: int | None,
            _b0: int | None = yr_bar_start,
            _b1: int | None = yr_bar_end,
            _t0: int = yr_start_ns,
            _t1: int = yr_end_ns,
        ) -> bool:
            if _b0 is not None and _b1 is not None and bar_idx is not None and bar_idx >= 0:
                return _b0 <= bar_idx <= _b1
            return ts_ns is not None and _t0 <= ts_ns <= _t1

        yr_pnls = [tr.pnl for tr in wf_result.trades if tr.exit_time_ns is not None and _in_year(tr.exit_bar, tr.exit_time_ns)]
        yr_trades = sum(1 for tr in wf_result.trades if _in_year(tr.entry_bar, tr.entry_time_ns))
        yr_fees = 0.0
        yr_tax = 0.0
        yr_spread = 0.0
        yr_impact = 0.0
        for f in wf_result.fills:
            if _in_year(f.bar_idx, f.fill_time_ns):
                fx = (
                    float(data.fx_rates[f.bar_idx, f.symbol_idx])
                    if data is not None and data.fx_rates is not None and 0 <= f.bar_idx < data.n_bars
                    else 1.0
                )
                tfx = (
                    float(data.tax_fx_rates[f.bar_idx, f.symbol_idx])
                    if data is not None and data.tax_fx_rates is not None and 0 <= f.bar_idx < data.n_bars
                    else fx
                )
                yr_fees += float(f.fee) * fx
                yr_tax += float(f.tax) * tfx
                yr_spread += float(f.spread_cost) * fx
                yr_impact += float(f.impact_cost) * fx
        yr_funding = 0.0
        yr_swap = 0.0
        yr_borrow = 0.0
        for row in wf_result.ledger:
            if _in_year(row.bar_idx, row.time_ns):
                if row.kind == "funding":
                    yr_funding += -float(row.amount)
                elif row.kind == "swap":
                    yr_swap += -float(row.amount)
                elif row.kind in ("borrow", "margin_interest"):
                    yr_borrow += -float(row.amount)
        yr_total_costs = yr_fees + yr_tax + yr_spread + yr_impact + yr_funding + yr_swap + yr_borrow
        yr_net = float(seg_eq[-1] - seg_eq[0]) if len(seg_eq) >= 2 else 0.0

        if rf_is_scalar:
            yr_rf: Any = float(rf_raw)
        elif rf_arr is not None and len(rf_arr) == n_days_total:
            yr_rf = rf_arr[i0 : i1 + 1]
        elif sid_to_rf is not None:
            mapped_rf = [sid_to_rf.get(int(s)) for s in wf_result.daily_session_ids[i0 : i1 + 1]]
            if all(v is not None for v in mapped_rf):
                yr_rf = np.asarray(mapped_rf, dtype=np.float64)
            elif data is not None and yr_bar_start is not None and yr_bar_end is not None:
                cand_rf = window_rates(data, config, yr_bar_start, yr_bar_end + 1)
                if len(cand_rf) == len(idxs):
                    yr_rf = cand_rf
                else:
                    yr_rf = float(np.nanmean(rf_arr)) if rf_arr is not None and rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0
            else:
                yr_rf = float(np.nanmean(rf_arr)) if rf_arr is not None and rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0
        elif data is not None and yr_bar_start is not None and yr_bar_end is not None:
            cand_rf = window_rates(data, config, yr_bar_start, yr_bar_end + 1)
            if len(cand_rf) == len(idxs):
                yr_rf = cand_rf
            else:
                yr_rf = float(np.nanmean(rf_arr)) if rf_arr is not None and rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0
        else:
            yr_rf = float(np.nanmean(rf_arr)) if rf_arr is not None and rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0

        st = M.run_statistics(
            seg_eq,
            config.annualization,
            yr_rf,
            pnls=yr_pnls,
            trades=max(yr_trades, len(yr_pnls)),
            costs=yr_total_costs,
        )
        years_out.append({
            "year": yr,
            "stats": st,
            "bars": int(len(idxs)),
            "finalEquity": float(seg_eq[-1]) if len(seg_eq) else float(config.initial_capital),
            "costs": {
                "fees": yr_fees,
                "tax": yr_tax,
                "spread": yr_spread,
                "impact": yr_impact,
                "funding": yr_funding,
                "swap": yr_swap,
                "borrow": yr_borrow,
                "total": yr_total_costs,
                "gross": yr_net + yr_total_costs,
                "net": yr_net,
            },
            "start": date.fromordinal(int(wf_result.daily_session_ids[i0])).isoformat(),
            "end": date.fromordinal(int(wf_result.daily_session_ids[i1])).isoformat(),
        })
    return {"years": years_out}


def run_walk_forward_cost_sensitivity(
    data: MarketData,
    strategy_factory,
    config: EngineConfig,
    wf_params: dict[str, Any],
    *,
    cost_multiples: list[float] | None = None,
    capitals: list[float] | None = None,
) -> dict[str, Any]:
    """Re-run continuous carried-position Walk-Forward across cost multiples and capital scales."""
    from .sweep import run_walk_forward

    axes = list(wf_params.get("axes") or [])
    window_type = str(wf_params.get("windowType") or "rolling")
    unit = str(wf_params.get("unit") or "month")
    train_len = int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12)
    test_len = int(wf_params.get("testLength") or wf_params.get("testMonths") or 3)
    warmup_bars = wf_params.get("warmupBars")
    pick_by = str(wf_params.get("pickBy") or "sharpe")

    multiples = list(cost_multiples) if cost_multiples is not None else [0.0, 0.5, 1.0, 1.5, 2.0]
    base_cap = float(config.initial_capital)
    cap_list = list(capitals) if capitals is not None else [base_cap * s for s in (0.5, 1.0, 2.0, 5.0)]

    def scenario(key: str, value: float, **overrides: Any) -> dict[str, Any]:
        sc_cfg = replace(config, lightweight=False, **overrides)
        wf = run_walk_forward(
            data,
            axes,
            sc_cfg,
            strategy_factory=strategy_factory,
            window_type=window_type,
            unit=unit,
            train_length=train_len,
            test_length=test_len,
            warmup_bars=warmup_bars,
            pick_by=pick_by,
            include_run_result=True,
        )
        oos_res = wf["runResult"]
        st = wf["stitchedStats"]
        return {
            key: value,
            "finalEquity": float(oos_res.final_equity),
            "totalReturn": st.get("totalReturn"),
            "cagr": st.get("cagr"),
            "sharpe": st.get("sharpe"),
            "maxDrawdown": st.get("maxDrawdown"),
            "trades": st.get("trades"),
            "costsTotal": float((oos_res.costs or {}).get("total") or 0.0),
            "stats": st,
        }

    return {
        "costMultiples": [scenario("costMultiple", float(m), cost_multiple=float(m)) for m in multiples],
        "capitals": [scenario("capital", float(c), initial_capital=float(c)) for c in cap_list],
    }
