"""A strategy run's report, built in the backtest process right after the engine: Work (key numbers, trades, the series under the chart,
the log, what the checks need) and Results (each section's numbers and figures), one set for the whole run.

Statistics are TALYX's (`native/metrics.py`): computed here once on the account's daily end-of-day returns,
with the capital in front, the instruments' calendar year and the run's risk-free rate, and stored with the run; every page reads them.
The engine's own figures (Nautilus's statistic classes) are kept apart as the engine's, never under a name the run's numbers use. Figures are Nautilus's tearsheet charts where it has them (equity with the benchmark,
drawdown, monthly, yearly, rolling Sharpe), relabelled by use: every trace carries `meta.role` and `meta.key`, every figure
`layout.meta.key`, and no colour; the rest are drawn here with the shared helpers. A section or figure that cannot be made says why.

Files, in the run's `output/strategy/`: `work.json`, `results.json`, and every row of the long tables in `trades.parquet`, `orders.parquet`, `log.parquet`
and, for a portfolio, `rebalances.parquet` and `decisions.parquet` (the pages read them a page at a time; Work and Results keep counts).

Decomposed across cohesive sibling modules:
- `strategy_report_common`: constants, formatting, time/return helpers, Plotly relabelling, and atomic parquet/json writer
- `strategy_report_trades`: positions/trades, open-at-end valuation, carry attribution, fills, orders, holdings, costs, and trade log
- `strategy_report_stats`: equity/FX conversion, benchmark, risk-free, statistics, held-out, and check inputs
- `strategy_report_sections`: portfolio exposure/multi/rebalances/decisions and tabular Results sections
- `strategy_report_figures`: Plotly figure Results sections
"""
from __future__ import annotations

import pandas as pd

from . import metrics as M
from .figures import Missing, num
from .strategy_report_common import (
    AT_END,
    BENCH_NONE,
    CRISES,
    DAY_NS,
    EXTRA_COLUMNS,
    LIQUIDATION_STOP,
    LOG_IN_WORK,
    NS,
    ORDER_STATES,
    ORDER_TYPES,
    REASONS,
    STATUSES,
    TRADE_COLUMNS,
    _is_liquidation_tag,
    _plain,
    as_native,
    clock_ns,
    compounded_total,
    day,
    day_ms,
    day_of_ns,
    drawdown_of,
    figures_in,
    is_liquidation_stop,
    label_native,
    money,
    ms,
    native_bdata,
    order_counts,
    order_status,
    plain_templates,
    price_text,
    quantity_text,
    scored_stats,
    series_points,
    stat_of,
    traded_value,
    whole_bins,
    write,
    write_light,
)
from .strategy_report_figures import (
    build_account_section,
    build_costs_section,
    build_equity_section,
    build_long_short,
    build_native_figure,
    build_periods,
    build_rolling,
    build_trades_section,
)
from .strategy_report_sections import (
    build_crisis,
    build_decision_rows,
    build_decisions,
    build_exposure,
    build_multi,
    build_orders_section,
    build_rebalances,
    build_results,
    build_return_rows,
    build_sectors_section,
    build_style_section,
    build_summary,
)
from .strategy_report_stats import (
    build_benchmark_members,
    build_benchmark_series,
    build_check_inputs,
    build_closes,
    build_equity_series,
    build_first_opens,
    build_held_out,
    build_native_statistics,
    build_notes,
    build_risk_free,
    build_sharpe_inputs,
    build_statistics,
)
from .strategy_report_trades import (
    build_cost_totals,
    build_daily_costs,
    build_fill_rows,
    build_holdings_by_day,
    build_log_lines,
    build_order_rows,
    build_trade_rows,
    compute_excursion,
    extract_position_orders,
    resolve_exit_reason,
)

__all__ = [
    "AT_END",
    "BENCH_NONE",
    "CRISES",
    "DAY_NS",
    "EXTRA_COLUMNS",
    "LIQUIDATION_STOP",
    "LOG_IN_WORK",
    "Missing",
    "NS",
    "ORDER_STATES",
    "ORDER_TYPES",
    "REASONS",
    "Report",
    "STATUSES",
    "TRADE_COLUMNS",
    "_is_liquidation_tag",
    "_plain",
    "as_native",
    "clock_ns",
    "compounded_total",
    "day",
    "day_ms",
    "day_of_ns",
    "drawdown_of",
    "figures_in",
    "is_liquidation_stop",
    "label_native",
    "money",
    "ms",
    "native_bdata",
    "order_counts",
    "order_status",
    "plain_templates",
    "price_text",
    "quantity_text",
    "scored_stats",
    "series_points",
    "stat_of",
    "traded_value",
    "whole_bins",
    "write",
    "write_light",
]


class Report:
    def __init__(self, engine, strategy, config, invocation, frame, reports, ledger, prices, annualization, display):
        self.engine, self.strategy, self.config, self.invocation = engine, strategy, config, invocation
        self.frame, self.reports, self.ledger, self.prices = frame, reports, ledger, prices
        self.A = int(annualization or 252)
        self.display = display  # native instrument id -> what a person calls it
        self.run_settings = invocation.get("runSettings") or {}
        self.kind = "single" if len(config["instruments"]) == 1 else "multi"
        self.crypto = all(item["type"] != "equity" for item in config["instruments"])
        self.missing = {}
        self.figures_failed = {}
        self.stopped = bool(invocation.get("stopped"))
        self.account_rows = []
        self.instruments = {item["id"]: item for item in config["instruments"]}
        self.rates = {}
        self.currency = (invocation.get("accounts") or {}).get("reportCurrency")
        self.trades_cache = []
        self.extra = {}
        self.trade_from = (invocation.get("backtest") or {}).get("tradeFrom")  # a run that read bars to warm up: it is measured from here
        self.cut_ns = None  # a run that stopped: everything is measured up to this moment (build sets it)

    # ------------------------------------------------------------------------------------------------ inputs
    def rate(self, unit, at):
        """Report-currency units per native unit at the given instant."""
        if unit == self.currency:
            return 1.0
        rates = self.rates.get(unit)
        index = -1 if rates is None else rates.index.searchsorted(at, side="right") - 1
        if index < 0:
            raise Missing(f"No known {unit}/{self.currency} rate at {at.isoformat()}.")
        return float(rates.iloc[index])

    def closing_rates(self, unit, days):
        if unit == self.currency:
            return 1.0
        ends = days + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1)
        return pd.Series(self.rates[unit].reindex(ends, method="ffill").to_numpy(), index=days)

    def equity_series(self):
        return build_equity_series(self)

    def closes(self):
        return build_closes(self)

    def benchmark_members(self, closes):
        return build_benchmark_members(self, closes)

    def first_opens(self):
        return build_first_opens(self)

    def benchmark_series(self, days):
        return build_benchmark_series(self, days)

    def risk_free(self, days):
        return build_risk_free(self, days)

    # ------------------------------------------------------------------------------------------------ positions, fills, orders
    def trade_rows(self):
        return build_trade_rows(self)

    def position_orders(self, record):
        return extract_position_orders(record)

    def prices_end(self):
        return int(max(int(value) for value in self.frame["ts_event"])) if len(self.frame) else 0

    def excursion(self, name, opened, closed, entry, long):
        return compute_excursion(self.prices, name, opened, closed, entry, long)

    @staticmethod
    def exit_reason(order):
        return resolve_exit_reason(order)

    def moment(self, order_id, at):
        """When a fill at engine time `at` happened: the moment of its price (the fill model's), or `at` when the fill model did not price it."""
        return self.ledger.moments.get((str(order_id), at), at)

    def converted_closes(self, closes):
        if not self.rates:
            return closes
        return pd.DataFrame({name: closes[name] * self.closing_rates(self.instruments[name]["currency"], closes.index) for name in closes})

    def entry_cost(self, entry):
        return entry["amount"] * self.rate(entry["currency"], pd.Timestamp(entry["t"], unit="ns", tz="UTC"))

    def order_costs(self, fills):
        return [(spread * fill["quoteRate"], impact * fill["quoteRate"])
                for fill, (spread, impact) in zip(fills, self.ledger.order_costs(fills), strict=True)]

    def fill_rows(self):
        return build_fill_rows(self)

    def order_rows(self):
        return build_order_rows(self)

    def holdings_by_day(self, days):
        return build_holdings_by_day(self, days)

    # ------------------------------------------------------------------------------------------------ build
    def build(self, cut_ms=None):
        """The run's report; `cut_ms` is the moment a run that stopped stopped, and every number is measured up to it."""
        self.cut_ns = int(cut_ms) * NS if cut_ms else None
        equity = self.equity_series()
        returns = equity.pct_change(fill_method=None).iloc[1:]
        days = returns.index
        self.days = days
        drawdown = drawdown_of(equity)
        rf, rf_info = self.risk_free(days)
        excess = returns - rf if rf is not None and rf.notna().all() else None
        try:
            bench_level, bench_label = self.benchmark_series(equity.index)
            bench_returns = bench_level.pct_change().reindex(days)
            if len(bench_returns) and pd.isna(bench_returns.iloc[0]):
                bench_returns.iloc[0] = 0.0  # the benchmark starts at the first day's close, as the account does
            bench_equity = bench_level / bench_level.dropna().iloc[0] * self.capital
        except Missing as error:
            bench_level = bench_returns = bench_equity = None
            bench_label = str(error)
            if str(error) != BENCH_NONE:
                self.missing["benchmark"] = str(error)
        trades = self.trade_rows()
        if self.cut_ns is not None:
            trades = [item for item in trades if item["entry"] * NS <= self.cut_ns]
        self.trades_cache = trades
        fills = self.fill_rows()
        costs = self.cost_totals(fills, equity)
        stats = self.statistics(equity, rf, bench_returns, trades, costs, fills)
        # Orders the venue or the risk engine refused (not enough margin, no price): a run whose signals were not traded says how many.
        stats["rejected"] = order_counts(self.order_rows()).get("Rejected", 0)
        native = self.native_statistics(returns, excess, bench_returns)
        closes = self.closes().reindex(days).ffill()
        held = self.holdings_by_day(days)
        exposure = self.exposure(held, closes, equity.reindex(days), fills)
        orders = self.order_rows()
        log = self.log_lines(trades)
        work = {
            "kind": self.kind, "currency": self.currency, "capital": self.capital, "annualization": self.A, "riskFree": rf_info,
            "benchmarkLabel": bench_label, "stats": stats,
            "sharpeInputs": self.sharpe_inputs(excess),
            "equity": series_points(equity, 4), "drawdown": series_points(drawdown),
            "benchmark": series_points(bench_equity, 4) if bench_equity is not None else [],
            "tradesTotal": len(trades),
            "plots": self.plots(), "userStats": self.user_stats(), "builtBars": self.built_bars(),
            "log": log[:LOG_IN_WORK], "logTotal": len(log), "costs": costs, "notes": self.notes(stats),
            "checks": {} if self.stopped else self.check_inputs(trades, equity, returns, rf, costs, stats),
            "instruments": [{"id": item["id"], "symbol": self.display.get(item["id"], item["id"]), "type": item["type"]} for item in self.config["instruments"]],
            "exposure": exposure["points"],
        }
        # The daily returns the statistics were computed from, unrounded, so anything the page or a test derives from them agrees with the engine's own.
        work["dailyReturns"] = [[day_ms(at), num(value, 12), num(bench_returns.get(at), 12) if bench_returns is not None else None] for at, value in returns.items()]
        work["dailyRiskFree"] = series_points(rf, 12) if rf is not None else None
        if self.account_rows:
            work["accounts"] = self.account_rows
        self.extra = {
            "orders": orders, "log": log,
            "fills": [{"instrument": f["instrument"], "time": ms(f["t"]), "side": f["side"].lower(), "price": f["last_px"], "quantity": f["last_qty"]} for f in fills],
        }
        if self.kind == "multi":
            decisions = self.decision_rows()
            rebalances = self.rebalances(orders, held, closes, equity.reindex(days), decisions)
            work["multi"] = {**self.multi(held, closes, equity.reindex(days), trades, fills, orders), "rebalancesTotal": len(rebalances)}
            self.extra.update(rebalances=rebalances, decisions=decisions)
        if self.invocation.get("heldOutFrom") is not None:
            work["heldOut"] = self.held_out(equity, rf, trades, fills, int(self.invocation["heldOutFrom"]), bench_returns)
            work["stats"] = scored_stats(work)
        results = self.results(work, equity, returns, excess, bench_returns, bench_level, bench_label, drawdown, trades, native, exposure, closes, held, rf)
        return work, results, trades

    def build_light(self):
        """What a combination of a sweep keeps: the key numbers, the equity (and the benchmark's) and the trades; no pictures, sections, log or checks."""
        equity = self.equity_series()
        returns = equity.pct_change(fill_method=None).iloc[1:]
        days = returns.index
        self.days = days
        rf, rf_info = self.risk_free(days)
        excess = returns - rf if rf is not None and rf.notna().all() else None
        bench_equity = bench_returns = None
        try:
            bench_level, _ = self.benchmark_series(equity.index)
            bench_returns = bench_level.pct_change().reindex(days)
            if len(bench_returns) and pd.isna(bench_returns.iloc[0]):
                bench_returns.iloc[0] = 0.0
            bench_equity = bench_level / bench_level.dropna().iloc[0] * self.capital
        except Missing:
            pass
        trades = self.trade_rows()
        fills = self.fill_rows()
        costs = self.cost_totals(fills, equity)
        stats = self.statistics(equity, rf, bench_returns, trades, costs, fills)
        # Orders the venue or the risk engine refused (not enough margin, no price): a run whose signals were not traded says how many.
        stats["rejected"] = order_counts(self.order_rows()).get("Rejected", 0)
        work = {
            "kind": self.kind, "currency": self.currency, "capital": self.capital, "annualization": self.A, "riskFree": rf_info, "stats": stats, "light": True,
            "sharpeInputs": self.sharpe_inputs(excess), "equity": series_points(equity, 4),
            "benchmark": series_points(bench_equity, 4) if bench_equity is not None else [], "tradesTotal": len(trades), "costs": costs,
            "notes": self.notes(stats), "checks": {},
            # The rate a day the run's statistics took (None: unavailable), so a walk-forward window is scored against the same rate.
            "dailyRiskFree": series_points(rf, 12) if rf is not None else None,
        }
        return work, trades

    @staticmethod
    def light_metrics(work):
        """The headline numbers the sweep's table and ranking read from a combination."""
        stats = work["stats"]
        bench = work["benchmark"]
        out = {key: stats.get(key) for key in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "trades", "winRate", "profitFactor") if stats.get(key) is not None}
        if len(bench) > 1 and bench[0][1]:
            out["benchmarkReturn"] = bench[-1][1] / bench[0][1] - 1
        return out

    # ------------------------------------------------------------------------------------------------ statistics, costs, own series, multi
    def notes(self, stats):
        return build_notes(self, stats)

    def statistics(self, equity, rf, bench, trades, costs, fills, traded=None):
        return build_statistics(self, equity, rf, bench, trades, costs, fills, traded=traded)

    def held_out(self, equity, rf, trades, fills, start_ms, bench=None):
        return build_held_out(self, equity, rf, trades, fills, start_ms, bench=bench)

    def sharpe_inputs(self, series):
        return build_sharpe_inputs(series)

    def native_statistics(self, returns, excess, bench):
        return build_native_statistics(self, returns, excess, bench)

    def cost_totals(self, fills, equity):
        return build_cost_totals(self, fills, equity)

    def check_inputs(self, trades, equity, returns, rf, costs, stats):
        return build_check_inputs(self, trades, equity, returns, rf, costs, stats)

    def daily_costs(self, days, *, include_funding=True):
        return build_daily_costs(self, days, include_funding=include_funding)

    def plots(self):
        import talyx_quant as q
        return [{"name": item["name"], "pane": item["pane"], "style": item["style"], "t": list(item["t"]), "values": [M.finite(value) for value in item["values"]]}
                for item in q._plots.values()]

    def built_bars(self):
        import talyx_quant as q
        return [{"period": period, "from": source} for period, source in q._built.items()]

    def user_stats(self):
        import talyx_quant as q
        return {key: num(value, 8) for key, value in q._stats.items()}

    def log_lines(self, trades):
        return build_log_lines(self, trades)

    def exposure(self, held, closes, equity, fills):
        return build_exposure(self, held, closes, equity, fills)

    def multi(self, held, closes, equity, trades, fills, orders):
        return build_multi(self, held, closes, equity, trades, fills, orders)

    def rebalances(self, orders, held, closes, equity, decisions):
        return build_rebalances(self, orders, held, closes, equity, decisions)

    def decisions(self):
        return build_decisions(self)

    def decision_rows(self):
        return build_decision_rows(self)

    # ------------------------------------------------------------------------------------------------ Results
    def results(self, work, equity, returns, excess, bench_returns, bench_level, bench_label, drawdown, trades, native, exposure, closes, held, rf):
        return build_results(self, work, equity, returns, excess, bench_returns, bench_level, bench_label, drawdown, trades, native, exposure, closes, held, rf)

    def native_figure(self, key, roles, make):
        return build_native_figure(self, key, roles, make)

    def summary(self, work, returns, excess, rf, bench, bench_label, native):
        return build_summary(self, work, returns, excess, rf, bench, bench_label, native)

    def return_rows(self, returns, excess, stats):
        return build_return_rows(self, returns, excess, stats)

    def equity_section(self, equity, returns, bench, bench_label, drawdown):
        return build_equity_section(self, equity, returns, bench, bench_label, drawdown)

    def periods(self, returns, bench, bench_label):
        return build_periods(self, returns, bench, bench_label)

    def rolling(self, returns, excess, bench):
        return build_rolling(self, returns, excess, bench)

    def long_short(self, trades, exposure, bench_level, turnover_a_year):
        return build_long_short(self, trades, exposure, bench_level, turnover_a_year)

    def trades_section(self, trades):
        return build_trades_section(trades)

    def orders_section(self):
        return build_orders_section(self)

    def account_section(self, equity, exposure):
        return build_account_section(self, equity, exposure)

    def sectors_section(self, work):
        return build_sectors_section(self, work)

    def style_section(self, returns, bench, bench_label):
        return build_style_section(self, returns, bench, bench_label)

    def costs_section(self, work):
        return build_costs_section(self, work)

    def crisis(self, equity, returns, bench):
        return build_crisis(self, equity, returns, bench)
