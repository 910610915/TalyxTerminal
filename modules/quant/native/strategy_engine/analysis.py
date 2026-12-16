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

    years_per_bar = [date.fromordinal(int(ord_val)).year for ord_val in data.session_ids[:, 0].tolist()]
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
