"""Portfolio exposure/rebalance builders and tabular Results sections for strategy reports."""
from __future__ import annotations

from bisect import bisect_left, bisect_right

import numpy as np
import pandas as pd

from . import i18n
from . import metrics as M
from .figures import Missing, num, read_out, reason_of
from .strategy_report_common import (
    AT_END,
    CRISES,
    compounded_total,
    day_ms,
    day_of_ns,
    figures_in,
    ms,
    order_counts,
)


def build_exposure(report, held, closes, equity, fills):
    if held.empty:
        zero = pd.Series(0.0, index=closes.index)
        return {"gross": zero, "net": zero, "long": zero, "short": zero, "turnover": zero, "legs": {}, "points": []}
    closes = report.converted_closes(closes)
    value = held.reindex(columns=closes.columns, fill_value=0.0) * closes.fillna(0.0)
    long = value.clip(lower=0).sum(axis=1)
    short = value.clip(upper=0).sum(axis=1)
    gross, net = (long - short) / equity, (long + short) / equity
    # The run's turnover over the last 30 days: the value of the fills (a position opened and closed the same day included) ÷ 2 ÷ equity, a year.
    traded = pd.Series([item["notional"] for item in fills], index=day_of_ns([item["t"] for item in fills]), dtype=float) if fills else pd.Series(dtype=float)
    traded = traded.groupby(level=0).sum().reindex(equity.index).fillna(0.0)
    turnover = (traded / 2 / equity).rolling(30, min_periods=10).mean() * report.A
    # Each leg on its own: the day's return of what was held at the last close, longs and shorts apart (the shorts as the names' own return, not the gain on the short).
    step = closes.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    before = value.shift(1).fillna(0.0)
    legs = {}
    for name, weights in (("long", before.clip(lower=0)), ("short", (-before).clip(lower=0))):
        total = weights.sum(axis=1).replace(0.0, np.nan)
        legs[name] = (1 + ((weights * step).sum(axis=1) / total).fillna(0.0)).cumprod()
    return {
        "gross": gross,
        "net": net,
        "long": long / equity,
        "short": short / equity,
        "turnover": turnover,
        "legs": legs,
        "points": [[day_ms(at), num(g), num(n)] for at, g, n in zip(gross.index, gross, net, strict=True)],
    }


def build_multi(report, held, closes, equity, trades, fills, orders):
    closes = report.converted_closes(closes)
    table = pd.DataFrame(fills) if fills else pd.DataFrame(columns=["t", "last_qty", "last_px", "instrument", "client_order_id"])
    turnover, unfilled = [], []
    if not table.empty:
        table["at"] = day_of_ns(table["t"].astype("int64").to_numpy())
        traded = table["notional"].groupby(table["at"]).sum()
        turnover = [[day_ms(at), num(value / float(equity.get(at, np.nan)) if pd.notna(equity.get(at, np.nan)) else None)] for at, value in traded.items()]
    missed = pd.Series(
        [pd.Timestamp(item["time"] - 1, unit="ms", tz="UTC").normalize() for item in orders if item["status"] not in ("Filled", "Open", AT_END)],
        dtype="datetime64[ns, UTC]",
    )
    if len(missed):
        unfilled = [[day_ms(at), int(count)] for at, count in missed.value_counts().sort_index().items()]
    last = closes.index[-1] if len(closes.index) else None
    holdings = []
    if last is not None and not held.empty:
        row = held.loc[last]
        open_trades = {item["nativeInstrument"]: item for item in trades if item["exit"] is None}
        for name, quantity in row.items():
            if not quantity:
                continue
            price = closes.loc[last].get(name)
            trade = open_trades.get(name)
            holdings.append({
                "name": report.display.get(name, name),
                "nativeInstrument": name,
                "sector": None,
                "weight": num(quantity * price / float(equity.iloc[-1])) if pd.notna(price) else None,
                "pnl": trade["pnl"] if trade else None,
                "days": trade["days"] if trade else None,
            })
        holdings.sort(key=lambda item: -abs(item["weight"] or 0))
    by = {}
    for item in trades:
        entry = by.setdefault(item["nativeInstrument"], {"name": item["instrument"], "nativeInstrument": item["nativeInstrument"], "sector": None, "pnl": 0.0, "fees": 0.0, "trades": 0})
        entry["pnl"] += item["pnl"] or 0.0
        entry["fees"] += (item["fees"] or 0.0) + (item["spread"] or 0.0) + (item["impact"] or 0.0) + (item["funding"] or 0.0)
        entry["trades"] += 1
    final_weights = {row["nativeInstrument"]: row["weight"] for row in holdings}
    ranked = sorted(by.values(), key=lambda entry: entry["pnl"], reverse=True)
    for entry in ranked:
        entry["pnl"], entry["fees"] = num(entry["pnl"]), num(entry["fees"])
        entry["gross"] = num((entry["pnl"] or 0) + (entry["fees"] or 0))
        entry["weight"] = final_weights.get(entry["nativeInstrument"], 0)
    return {
        "turnover": turnover,
        "unfilled": unfilled,
        "holdings": holdings[:200],
        "holdingsTotal": len(holdings),
        "contributions": {"top": ranked[:10], "bottom": list(reversed(ranked[-10:])) if len(ranked) > 10 else [], "all": len(ranked)},
        "byInstrument": ranked,
    }


def build_rebalances(report, orders, held, closes, equity, decisions):
    """Each rebalance: what the code aimed for (`rebalance_to`, or the ranking of a preset), the weights held when its orders had filled, and
    the orders that did not fill with why."""
    import talyx_quant as q

    closes = report.converted_closes(closes)
    calls = [{"t": item["t"], "targets": item["targets"]} for item in q._rebalances]
    if not calls and report.strategy is not None:
        reported = report.strategy.reports(report.engine, report.frame)
        ranking = reported.get("Signal ranking") if isinstance(reported, dict) else None
        if ranking is not None and not ranking.empty:
            for moment, rows in ranking.groupby("ts_available"):
                calls.append({
                    "t": ms(int(moment)),
                    "targets": {row.instrument: float(row.weight) for row in rows.itertuples()},
                    "ranks": {row.instrument: int(row.rank) for row in rows.itertuples()},
                    "values": {row.instrument: num(row.value, 6) for row in rows.itertuples()},
                })
    out = []
    starts = [call["t"] for call in calls]
    timed = sorted((row for row in orders if row["time"] is not None), key=lambda row: row["time"])
    times = [row["time"] for row in timed]
    for position, call in enumerate(calls):
        # A preset's ranking is dated when its signal became known (after the close); its orders go in on the next bar. So a rebalance's orders are
        # those from its moment up to the next rebalance, not only those within a second of it (which left every weight at 0.00% "Filled").
        end = starts[position + 1] - 1000 if position + 1 < len(starts) else None
        mine = timed[bisect_right(times, call["t"] - 1000):bisect_left(times, end) if end is not None else len(timed)]
        filled = [row["filledAt"] for row in mine if row["filledAt"]]
        when = pd.Timestamp((max(filled) if filled else call["t"]) - 1, unit="ms", tz="UTC").normalize()
        later = held.index[held.index >= when]
        day_at = later[0] if len(later) else (held.index[-1] if len(held.index) else None)
        actual = {}
        if day_at is not None and not held.empty and day_at in closes.index and float(equity.get(day_at, np.nan)) > 0:
            for name, quantity in held.loc[day_at].items():
                price = closes.loc[day_at].get(name)
                if quantity and pd.notna(price):
                    actual[report.display.get(name, name)] = num(quantity * price / float(equity[day_at]), 6)
        targets = {report.display.get(name, name): num(weight, 6) for name, weight in call["targets"].items()}
        ranks = {report.display.get(name, name): rank for name, rank in (call.get("ranks") or {}).items()}
        values = {report.display.get(name, name): value for name, value in (call.get("values") or {}).items()}
        out.append({
            "at": call["t"],
            "targets": targets,
            "ranks": ranks,
            "values": values,
            "actual": {name: actual.get(name, 0.0) for name in {*targets, *actual}},
            "orders": [
                {"name": row["instrument"], "side": row["side"], "qty": row["qty"], "filled": row["filled"], "price": row["price"], "status": row["status"], "reason": row["reason"]}
                for row in mine
            ],
            "count": len(mine),
            "unfilled": [{"name": row["instrument"], "reason": row["reason"] or row["status"]} for row in mine if row["status"] != "Filled"],
            "skipped": next((item["reason"] for item in decisions if item["state"] == "skipped" and abs(item["t"] - call["t"]) < 1000), None),
        })
    return out


def build_decisions(report):
    """A preset's rebalance decisions (Signal or Weight rebalances), or None for code that keeps none."""
    reported = report.strategy.reports(report.engine, report.frame) if report.strategy is not None else {}
    if not isinstance(reported, dict):
        return None
    for table in ("Signal rebalances", "Weight rebalances"):
        if reported.get(table) is not None:
            found = reported[table]
            found.attrs["table"] = table
            return found
    return None


def build_decision_rows(report):
    """A preset's decision at each rebalance (rebalanced, or skipped and why); none for code that keeps none."""
    decisions = report.decisions()
    if decisions is None or decisions.empty:
        return []
    return [{"t": ms(int(row["ts_available"])), "state": row["state"], "reason": row["reason"]} for row in decisions.to_dict("records")]


def build_results(report, work, equity, returns, excess, bench_returns, bench_level, bench_label, drawdown, trades, native, exposure, closes, held, rf):
    sections = {}

    def section(name, builder):
        try:
            sections[name] = builder()
        except Exception as error:  # one section that cannot be made says why; the others still show
            report.missing[name] = reason_of(error)

    section("summary", lambda: {**report.summary(work, returns, excess, rf, bench_returns, bench_label, native), "userStats": work["userStats"]})
    section("equity", lambda: report.equity_section(equity, returns, bench_returns, bench_label, drawdown))
    section("periods", lambda: report.periods(returns, bench_returns, bench_label))
    section("rolling", lambda: report.rolling(returns, excess, bench_returns))
    section("longShort", lambda: report.long_short(trades, exposure, bench_level, work["stats"]["turnover"]))
    section("trades", lambda: report.trades_section(trades))
    section("orders", lambda: report.orders_section())
    section("account", lambda: report.account_section(equity, exposure))
    if report.kind == "multi":
        section("sectors", lambda: report.sectors_section(work))
    section("style", lambda: report.style_section(returns, bench_returns, bench_label))
    section("costs", lambda: report.costs_section(work))
    section("crisis", lambda: report.crisis(equity, returns, bench_returns))
    for found in figures_in(sections):
        read_out(found)
    return {"sections": sections, "missing": dict(report.missing), "figuresFailed": dict(report.figures_failed)}


def build_summary(report, work, returns, excess, rf, bench, bench_label, native):
    stats = work["stats"]
    if work.get("heldOut") and work["heldOut"]["heldOut"]:
        # A held-out validation's table is the held-out end, like its numbers.
        start = pd.Timestamp(work["heldOut"]["heldOut"]["from"], unit="ms", tz="UTC")
        returns = returns[returns.index > start]
        bench = bench[bench.index > start] if bench is not None else None
        excess = excess[excess.index > start] if excess is not None else None
        rf = rf[rf.index > start] if rf is not None else None
    rows = report.return_rows(returns, excess, stats)
    bench_rows = (
        report.return_rows(bench.dropna(), (bench - rf).reindex(bench.dropna().index) if rf is not None and rf.notna().all() else None, None)
        if bench is not None
        else None
    )
    against = native["againstBenchmark"]
    names = {
        "alpha": "Alpha",
        "beta": "Beta",
        "trackingError": "Tracking Error",
        "informationRatio": "Information Ratio",
        "treynor": "Treynor",
        "upCapture": "Up Capture",
        "downCapture": "Down Capture",
        "correlation": "Correlation",
    }
    mapped = {key: next((value for name, value in against.items() if name.startswith(prefix)), None) for key, prefix in names.items()}
    return {
        "tiles": {key: stats.get(key) for key in ("totalReturn", "cagr", "maxDrawdown", "sharpe", "overBenchmark", "costsAYear", "trades", "winRate")},
        "returnStatistics": [{"name": name, "run": value, "benchmark": (bench_rows or {}).get(name)} for name, value in rows.items()],
        "benchmarkLabel": bench_label,
        "againstBenchmark": mapped,
        "engineAgainstBenchmark": mapped,
        "engine": native["rows"],
        "riskFree": work["riskFree"],
        "annualization": report.A,
    }


def build_return_rows(report, returns, excess, stats):
    """The return statistics table. The run's column is the run's stored numbers; the benchmark's (`stats` None) is its own returns by the same
    definitions and the same risk-free rate, and the same 60-day minimum."""
    if returns is None or not len(returns):
        return {}
    values = returns.to_numpy()
    shape = report.sharpe_inputs(excess if excess is not None else returns)
    if stats is None:
        equity = np.concatenate([[1.0], np.cumprod(1 + values)])
        rate = (returns - excess).to_numpy() if excess is not None else None
        grow, drawdown = M.cagr(values, report.A), M.equity_drawdown(equity)
        short = len(values) < M.RUN_MINIMUM
        stats = {
            "totalReturn": num(equity[-1] - 1),
            "cagr": None if short else num(grow),
            "maxDrawdown": num(drawdown),
            "volatility": None if short else num(M.volatility(values, report.A)),
            "calmar": None if short else num(M.calmar(grow, drawdown)),
            "sharpe": None if short or rate is None else num(M.sharpe(values, report.A, rate)),
            "sortino": None if short or rate is None else num(M.sortino(values, report.A, rate)),
            "probabilisticSharpe": None if short or rate is None else num(M.probabilistic_sharpe(shape["perPeriod"], shape["observations"], shape["skew"], shape["kurtosis"])),
        }
    var, cvar = M.value_at_risk(values) if returns.notna().all() else (None, None)
    return {
        "Total return": stats["totalReturn"],
        "CAGR": stats["cagr"],
        "Volatility": stats["volatility"],
        "Sharpe": stats["sharpe"],
        "Sortino": stats["sortino"],
        "Calmar": stats["calmar"],
        "Probabilistic Sharpe": stats["probabilisticSharpe"],
        "Max drawdown": stats["maxDrawdown"],
        "Skew": shape["skew"],
        "Excess kurtosis": num(shape["kurtosis"] - 3) if shape["kurtosis"] is not None else None,
        "Daily VaR 95%": num(var),
        "Daily CVaR 95%": num(cvar),
        "Best day": num(values.max()),
        "Worst day": num(values.min()),
        "Positive days": num((values > 0).mean()) if returns.notna().all() else None,
        "Days": len(values),
    }


def build_orders_section(report):
    """How many orders in each state; the rows are in orders.parquet, read a page at a time."""
    rows = report.order_rows()
    return {"counts": order_counts(rows), "total": len(rows)}


def build_sectors_section(report, work):
    ranked = work["multi"]["byInstrument"]
    industry = report.invocation.get("industry") or {}
    by = {}
    for item in ranked:
        sector = industry.get(item["nativeInstrument"]) or "Unknown"
        entry = by.setdefault(sector, {"sector": sector, "net": 0.0, "gross": 0.0, "costs": 0.0, "names": 0})
        entry["net"] += item["pnl"] or 0.0
        entry["costs"] += item["fees"] or 0.0
        entry["gross"] += item["gross"] or 0.0
        entry["names"] += 1
    sectors = sorted(({**entry, "net": num(entry["net"]), "gross": num(entry["gross"]), "costs": num(entry["costs"])} for entry in by.values()), key=lambda entry: -entry["net"])
    return {"mostMade": ranked[:10], "mostLost": list(reversed(ranked[-10:])), "sectors": sectors}


def build_style_section(report, returns, bench, bench_label):
    if bench is None:
        raise Missing(report.missing.get("benchmark", "No benchmark to measure exposure against."))
    joined = pd.concat([returns, bench], axis=1).dropna()
    if len(joined) < 20:
        raise Missing("Fewer than 20 days with both this run and the benchmark.")
    y, x = joined.iloc[:, 0].to_numpy(), joined.iloc[:, 1].to_numpy()
    beta = float(np.cov(y, x, ddof=1)[0, 1] / np.var(x, ddof=1)) if np.var(x, ddof=1) > 0 else None
    alpha = float(y.mean() - (beta or 0) * x.mean())
    market = (beta or 0) * x.mean() * report.A
    return {
        "version": "Styles v1",
        "exposures": [{"style": "Beta to " + bench_label, "exposure": num(beta), "contribution": num(market)}],
        "specific": num(alpha * report.A),
    }


def build_crisis(report, equity, returns, bench):
    rows = []
    first, last = returns.index[0], returns.index[-1]
    for name, start, end in CRISES["crypto" if report.crypto else "stocks"]:
        begin, finish = pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC")
        if finish < first or begin > last:
            rows.append({"name": name, "from": start, "to": end, "covered": False, "note": i18n.t("Not in this backtest")})
            continue
        inside = returns[(returns.index > begin) & (returns.index <= finish)]  # from the first day's close: the day's own move is not in it
        path = (1 + inside).cumprod()
        rows.append({
            "name": name,
            "from": start,
            "to": end,
            "covered": True,
            "return": num(compounded_total(inside)),
            "benchmark": num(compounded_total(bench[(bench.index > begin) & (bench.index <= finish)].dropna())) if bench is not None else None,
            "maxDrawdown": num(float(M.drawdown_path(path, 1.0).min())) if len(path) else None,
            "partial": bool(begin < first or finish > last),
        })
    return {"periods": rows}
