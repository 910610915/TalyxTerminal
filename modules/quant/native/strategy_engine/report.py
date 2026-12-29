"""14-Section Strategy Report Builder orchestrator (backwards-compatible public facade).

Sections (14 total):
  1. summary       2. equity      3. periods      4. rolling
  5. longShort     6. trades      7. orders       8. account
  9. sectors      10. instruments 11. style      12. costs
 13. crisis       14. settings
"""
from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .. import figures as F
from .. import metrics as M
from ..i18n import t
from ._report_stream import stream_order_counts
from .market_data import MarketData
from .report_figures import (
    MAX_SCATTER_TRADES,
    _build_account_figure,
    _build_exposure_figures,
    _build_yearly_figure,
    _r,
    _resolve_risk_free_summary,
    extrema_preserving_sample_trades,
    parse_trade_amount,
)
from .report_rows import (
    build_daily_and_rebalance_rows,
    build_ledger_rows,
    build_order_and_fill_rows,
    build_trade_dependent_sections,
    build_trade_rows,
    stream_rejected_by_reason,
)
from .report_sections import (
    CRISES,
    _against_benchmark,
    _build_benchmark_returns,
    _build_costs_section,
    _build_crisis_section,
    _build_sectors_and_instruments,
    _build_settings_section,
    _build_style_section,
    _return_stats_table,
)
from .types import EngineConfig, RunResult

SECTIONS_TOC: tuple[tuple[str, str], ...] = (
    ("summary", "Summary"),
    ("equity", "Equity"),
    ("periods", "Periods"),
    ("rolling", "Rolling"),
    ("longShort", "Exposure"),
    ("trades", "Trades"),
    ("orders", "Orders"),
    ("account", "Account"),
    ("sectors", "Sectors"),
    ("instruments", "Instruments"),
    ("style", "Style and attribution"),
    ("costs", "Costs"),
    ("crisis", "Crises"),
    ("settings", "Settings"),
)


def _daily_calendar_axes(result: RunResult, data: MarketData) -> tuple[list[int], list[int], list[str], pd.DatetimeIndex]:
    daily_times_ms = (result.daily_times_ns // 1_000_000).tolist()
    daily_close_times_ms = (
        (result.daily_close_times_ns // 1_000_000).tolist()
        if result.daily_close_times_ns is not None and len(result.daily_close_times_ns) == len(daily_times_ms)
        else daily_times_ms
    )
    if result.daily_session_ids is not None and len(result.daily_session_ids) == len(daily_times_ms):
        daily_dates = [date.fromordinal(int(ord_val)).isoformat() for ord_val in result.daily_session_ids.tolist()]
    else:
        tz_name = data.specs[0].timezone if data.specs and data.specs[0].timezone else "UTC"
        daily_dates = [
            pd.Timestamp(int(t_ns), unit="ns", tz="UTC").tz_convert(tz_name).strftime("%Y-%m-%d")
            for t_ns in result.daily_times_ns.tolist()
        ]
    daily_index = pd.DatetimeIndex(pd.to_datetime(daily_dates, format="%Y-%m-%d", utc=True))
    return daily_times_ms, daily_close_times_ms, daily_dates, daily_index


def _build_periods_and_rolling(
    returns: pd.Series,
    bench_ret: pd.Series | None,
    bench_lbl: str,
    x_iso: list[str],
    ann: int,
    rf_arr: np.ndarray,
) -> tuple[dict[str, Any], dict[str, Any]]:
    period_table = []
    if len(returns):
        monthly = returns.groupby([returns.index.year, returns.index.month]).apply(lambda g: float(np.prod(1.0 + g.to_numpy()) - 1.0))
        yearly = returns.groupby(returns.index.year).apply(lambda g: float(np.prod(1.0 + g.to_numpy()) - 1.0))
        bench_yr = (
            bench_ret.groupby(bench_ret.index.year).apply(lambda g: float(np.prod(1.0 + g.to_numpy()) - 1.0))
            if bench_ret is not None
            else pd.Series(dtype=float)
        )
        for yr in sorted(set(yearly.index)):
            period_table.append({
                "year": int(yr),
                "months": [_r(float(monthly[(yr, m)])) if (yr, m) in monthly.index else None for m in range(1, 13)],
                "total": _r(float(yearly[yr])),
                "benchmark": _r(float(bench_yr[yr])) if yr in bench_yr.index else None,
            })
    sec_periods = {
        "table": period_table,
        "benchmarkLabel": bench_lbl,
        "figures": {"yearly": _build_yearly_figure(period_table, bench_lbl)},
    }

    roll_win = max(20, round(ann / 4))
    if len(returns) > roll_win:
        excess = returns - rf_arr
        roll_sh = (excess.rolling(roll_win).mean() / excess.rolling(roll_win).std(ddof=1)) * math.sqrt(ann)
        roll_vol = returns.rolling(roll_win).std(ddof=1) * math.sqrt(ann)
        roll_beta = returns.rolling(roll_win).cov(bench_ret) / bench_ret.rolling(roll_win).var() if bench_ret is not None else None
        sec_rolling: dict[str, Any] = {
            "window": roll_win,
            "longerThanRun": False,
            "figures": {
                "sharpe": F.figure("strategy.rollingSharpe", [F.line(x_iso, F.nums(roll_sh.to_numpy()), "main", "sharpe", "Rolling Sharpe")]),
                "volatility": F.figure("strategy.rollingVolatility", [F.line(x_iso, F.nums(roll_vol.to_numpy()), "main", "volatility", "Volatility")]),
                "beta": (
                    F.figure("strategy.rollingBeta", [F.line(x_iso, F.nums(roll_beta.to_numpy()), "main", "beta", "Benchmark regression beta")])
                    if roll_beta is not None
                    else {"key": "strategy.rollingBeta", "unavailable": "No benchmark"}
                ),
            },
        }
    else:
        sec_rolling = {"window": roll_win, "longerThanRun": True, "figures": {}}
    return sec_periods, sec_rolling


def _build_account_section(
    result: RunResult,
    x_iso: list[str],
    eq_vals: np.ndarray,
    daily_rows: list[dict[str, Any]],
    liquidation_events: list[dict[str, Any]],
) -> dict[str, Any]:
    margin_events = [
        {"time": w.get("timeMs"), "event": w.get("code"), "detail": w.get("message")}
        for w in result.warnings
        if w.get("code") in ("bankrupt", "stale_feed_interest_halted")
    ]
    margin_events.extend(liquidation_events)
    margin_levels = [
        (float(row["equity"]) / float(row["maintMargin"])) * 100.0
        for row in daily_rows
        if row.get("maintMargin") is not None and float(row["maintMargin"]) > 0.0 and math.isfinite(float(row["equity"]))
    ]
    min_margin_level_pct = _r(min(margin_levels), 2) if margin_levels else None
    return {
        "currency": result.currency,
        "minMarginLevelPct": min_margin_level_pct,
        "points": [
            {
                "t": row["time"], "equity": row["equity"], "balance": row["cash"],
                "marginUsed": row["marginUsed"], "marginMaint": row["maintMargin"], "leverage": row["grossExposure"],
            }
            for row in daily_rows
        ],
        "marginEvents": margin_events,
        "figures": {"balance": _build_account_figure(x_iso, eq_vals, result)},
    }


def build_strategy_report(
    result: RunResult,
    data: MarketData,
    config: EngineConfig,
    *,
    settings: dict[str, Any] | None = None,
    freeze_id: str | None = None,
    until_latest: bool = True,
    resolved_until: str | None = None,
    benchmark_prices: pd.Series | None = None,
    benchmark_label: str | None = None,
    benchmark_mode: str | None = None,
    risk_free_info: dict[str, Any] | None = None,
    spec_footnotes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build complete 14-section report + tabular data frames from a ``ClockEngine`` ``RunResult``."""
    ann = int(result.annualization)
    daily_times_ms, daily_close_times_ms, daily_dates, daily_index = _daily_calendar_axes(result, data)
    eq_vals = np.maximum(result.daily_equity[1:], 0.0)
    eq_series = pd.Series(eq_vals, index=daily_index, dtype=np.float64)
    returns = pd.Series(result.daily_returns, index=daily_index, dtype=np.float64)
    dd_vals = M.drawdown_path(eq_vals, result.initial_capital)

    eff_bench_mode = benchmark_mode
    if eff_bench_mode is None:
        bench_cfg = ((settings or {}).get("run") or {}).get("benchmark")
        if isinstance(bench_cfg, dict):
            eff_bench_mode = bench_cfg.get("kind") or bench_cfg.get("mode")

    bench_ret, bench_level, bench_lbl = _build_benchmark_returns(
        data, daily_index, benchmark_prices, benchmark_label,
        benchmark_mode=eff_bench_mode, trade_from_bar=config.trade_from_bar,
    )
    bench_eq_points = (
        [[t_ms, _r(float(v * result.initial_capital), 4)] for t_ms, v in zip(daily_times_ms, bench_level.to_numpy(), strict=True)]
        if bench_level is not None
        else []
    )

    streamed_dir = getattr(result, "streamed_tables_dir", None)
    trade_rows = build_trade_rows(result, data)
    order_rows, order_counts, fill_rows, rejected_by_reason = build_order_and_fill_rows(result, data)
    ledger_rows = [] if streamed_dir else build_ledger_rows(result)
    orders_total_count = len(order_rows)
    if streamed_dir and not result.orders:
        order_counts, orders_total_count = stream_order_counts(Path(streamed_dir))
        rejected_by_reason = stream_rejected_by_reason(Path(streamed_dir))
    daily_rows, rebalance_rows = build_daily_and_rebalance_rows(
        result,
        daily_dates=daily_dates,
        daily_times_ms=daily_times_ms,
        daily_close_times_ms=daily_close_times_ms,
        eq_vals=eq_vals,
        returns=returns,
        dd_vals=dd_vals,
    )

    rf_arr = np.asarray(config.risk_free_per_day, dtype=np.float64)
    rf_scalar = float(np.nanmean(rf_arr)) if rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0
    against = _against_benchmark(returns, bench_ret, ann, rf_per_bar=rf_scalar)
    stats = dict(result.stats)
    stats["rejected"] = order_counts.get("Rejected", 0)
    if bench_ret is not None and len(bench_ret) >= 2:
        b_cagr = M.cagr(bench_ret.to_numpy(), ann)
        stats["benchmarkCagr"] = _r(b_cagr)
        if stats.get("cagr") is not None and b_cagr is not None:
            stats["overBenchmark"] = _r(stats["cagr"] - b_cagr)

    short_sample = len(returns) < M.RUN_MINIMUM
    stats["days"] = int(len(returns))
    stats["shortSample"] = short_sample

    run_ret_rows = _return_stats_table(
        returns,
        stats,
        ann,
        rf_per_bar=rf_arr,
        subdaily_returns=result.subdaily_returns,
    )
    bench_ret_rows = _return_stats_table(bench_ret, None, ann, rf_per_bar=rf_arr) if bench_ret is not None else {}

    short_sample_notice = (
        t(
            "Short sample ({days} daily observations < {minimum}); annualized ratios are computed for reference and carry higher estimation variance.",
            days=len(returns),
            minimum=M.RUN_MINIMUM,
        )
        if short_sample
        else None
    )

    fin_ds = getattr(data, "fundamentals", None)
    stale_decayed = int(getattr(result, "fundamentals_stale_decayed_count", 0) or 0)
    fin_meta = (
        fin_ds.summary_meta(stale_decayed_count=stale_decayed)
        if (fin_ds is not None and hasattr(fin_ds, "summary_meta"))
        else None
    )
    fundamentals_notice = (
        {
            "filingDateMode": fin_meta.get("filingDateMode", "statutory_lag"),
            "statutoryLagSources": list(fin_meta.get("statutoryLagSources") or ()),
        }
        if fin_meta and fin_meta.get("statutoryLagUsed")
        else None
    )

    sec_summary = {
        "tiles": {k: stats.get(k) for k in ("totalReturn", "cagr", "maxDrawdown", "sharpe", "overBenchmark", "costsAYear", "trades", "winRate", "rejected")},
        "returnStatistics": [
            {"name": name, "run": val, "benchmark": bench_ret_rows.get(name)}
            for name, val in run_ret_rows.items()
        ],
        "benchmarkLabel": bench_lbl,
        "againstBenchmark": against,
        "riskFree": _resolve_risk_free_summary(risk_free_info, settings),
        "annualization": ann,
        "userStats": result.user_stats,
        "bankrupt": result.bankrupt,
        "bankruptcyDeficit": result.bankruptcy_deficit,
        "shortSample": short_sample,
        "shortSampleNotice": short_sample_notice,
        "intradayMetrics": dict(result.intraday_metrics or {}),
        **({"fundamentalsNotice": fundamentals_notice} if fundamentals_notice else {}),
    }

    x_iso = daily_dates
    eq_traces = [F.line(x_iso, F.nums(eq_vals / result.initial_capital - 1.0), "main", "equity", "This run")]
    if bench_level is not None:
        eq_traces.append(F.line(x_iso, F.nums(bench_level.to_numpy() - 1.0), "benchmark", "benchmark", bench_lbl))
    dd_traces = [F.line(x_iso, F.nums(dd_vals * 100.0, 3), "drawdown", "drawdown", "Drawdown")]
    sec_equity = {
        "figures": {
            "equity": F.figure("strategy.equity", eq_traces, yaxis={"tickformat": ".0%"}),
            "drawdown": F.figure("strategy.drawdown", dd_traces, yaxis={"ticksuffix": "%"}),
        },
        "drawdowns": M.drawdown_episodes(eq_series, limit=10) if len(eq_series) > 1 else [],
        "x": len(x_iso),
    }

    sec_periods, sec_rolling = _build_periods_and_rolling(returns, bench_ret, bench_lbl, x_iso, ann, rf_arr)
    tr_pack = build_trade_dependent_sections(result, data, trade_rows, streamed_dir)
    sec_long_short = {
        "long": tr_pack["long"],
        "short": tr_pack["short"],
        "all": tr_pack["all"],
        "exposure": {
            "averageGross": _r(float(np.mean(result.gross_exposure))) if result.gross_exposure is not None and len(result.gross_exposure) else 0.0,
            "averageNet": _r(float(np.mean(result.net_exposure))) if result.net_exposure is not None and len(result.net_exposure) else 0.0,
            "turnoverAYear": stats.get("turnover"),
        },
        "figures": _build_exposure_figures(
            result, data, x_iso, eq_vals, ann, stats, bench_level, bench_lbl,
            trade_from_bar=config.trade_from_bar, daily_times_ms=daily_times_ms,
        ),
    }

    sec_trades = tr_pack["sec_trades"]
    sec_orders = {"counts": order_counts, "total": orders_total_count, "rejectedByReason": rejected_by_reason}
    sec_account = _build_account_section(result, x_iso, eq_vals, daily_rows, tr_pack["liquidation_events"])
    sec_sectors, sec_instruments = tr_pack["sec_sectors"], tr_pack["sec_instruments"]
    sec_style = _build_style_section(against, bench_ret, bench_lbl, ann)
    sec_costs, report_projection = _build_costs_section(result, data, config)
    sec_crisis = _build_crisis_section(data, daily_index, returns, bench_ret)
    sec_settings = _build_settings_section(
        result, data, config, ann=ann, freeze_id=freeze_id,
        until_latest=until_latest, resolved_until=resolved_until, settings=settings,
        spec_footnotes=spec_footnotes, fundamentals_meta=fin_meta,
    )

    has_sectors = bool(report_projection.get("hasSectors", True))
    sections = {
        "summary": sec_summary, "equity": sec_equity, "periods": sec_periods, "rolling": sec_rolling,
        "longShort": sec_long_short, "trades": sec_trades, "orders": sec_orders, "account": sec_account,
        **({"sectors": sec_sectors} if has_sectors else {}),
        "instruments": sec_instruments, "style": sec_style, "costs": sec_costs,
        "crisis": sec_crisis, "settings": sec_settings,
    }

    closed_count = int(tr_pack["closed_count"])
    closed_rows = tr_pack.get("closed_rows") or []
    compact_large = bool(streamed_dir) or closed_count > MAX_SCATTER_TRADES
    work = {
        "kind": "single" if data.n_symbols == 1 else "multi",
        "currency": result.currency,
        "capital": result.initial_capital,
        "annualization": ann,
        "benchmarkLabel": bench_lbl,
        "stats": stats,
        "costs": result.costs,
        "warnings": result.warnings,
        "intradayMetrics": dict(result.intraday_metrics or {}),
        "reportProjection": report_projection,
        "shortSample": short_sample,
        "shortSampleNotice": short_sample_notice,
        "equity": [[t_ms, _r(float(v), 4)] for t_ms, v in zip(daily_times_ms, eq_vals.tolist(), strict=True)],
        "drawdown": [[t_ms, _r(float(v), 6)] for t_ms, v in zip(daily_times_ms, dd_vals.tolist(), strict=True)],
        "benchmark": bench_eq_points,
        "plots": result.plots,
        "userStats": result.user_stats,
        "tradesTotal": int(getattr(result, "trades_total", 0) or tr_pack["trades_total"]),
        "ordersTotal": int(getattr(result, "orders_total", 0) or orders_total_count),
        "fillsTotal": int(getattr(result, "fills_total", 0) or len(fill_rows)),
        "logTotal": len(result.logs),
        "rebalancesTotal": len(rebalance_rows),
        "instruments": sec_settings["instruments"],
        **({"fundamentalsNotice": fundamentals_notice} if fundamentals_notice else {}),
        **({"streamedTablesDir": streamed_dir} if streamed_dir else {}),
        **({"engineBuildId": result.engine_build_id} if getattr(result, "engine_build_id", "") else {}),
    }

    toc = [
        {"id": sid, "title": title}
        for sid, title in SECTIONS_TOC
        if sid != "sectors" or has_sectors
    ]

    return {
        "work": work,
        "sections": sections,
        "reportProjection": report_projection,
        "toc": toc,
        "tables": (
            {"trades": [], "orders": [], "fills": [], "ledger": [], "daily": daily_rows, "rebalances": rebalance_rows, "log": result.logs}
            if streamed_dir
            else {"trades": trade_rows, "orders": order_rows, "fills": fill_rows, "ledger": ledger_rows, "daily": daily_rows, "rebalances": rebalance_rows, "log": result.logs}
        ),
        "closedPnls": [] if compact_large else [r["pnl"] for r in closed_rows if r["pnl"] is not None],
    }


build_report = build_strategy_report

__all__ = [
    "CRISES",
    "MAX_SCATTER_TRADES",
    "SECTIONS_TOC",
    "_build_sectors_and_instruments",
    "build_report",
    "build_strategy_report",
    "extrema_preserving_sample_trades",
    "parse_trade_amount",
]
