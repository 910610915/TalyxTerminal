"""Plotly figure sections for strategy reports (equity, periods, rolling, exposure/legs, trades, account, costs)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from . import i18n
from . import metrics as M
from .figures import Missing, figure, iso, line, num, nums, reason_of, reference, trace
from .strategy_report_common import (
    day_ms,
    label_native,
    money,
    native_bdata,
    plain_templates,
    whole_bins,
)


def build_native_figure(report, key, roles, make):
    """A Nautilus tearsheet figure, relabelled; when Nautilus cannot draw it, the reason goes in its place."""
    try:
        with plain_templates():
            fig = make()
        return native_bdata(label_native(fig, key, roles))
    except Exception as error:
        report.figures_failed[key] = reason_of(error)
        return {"key": key, "unavailable": reason_of(error)}


def build_equity_section(report, equity, returns, bench, bench_label, drawdown):
    from nautilus_trader.analysis import tearsheet

    x = iso(equity.index)
    if equity.isna().any():
        path = equity / equity.iloc[0] - 1
        traces = [line(x, nums(path.to_numpy()), "main", "equity", "This run")]
        if bench is not None:
            market = (1 + bench).cumprod() - 1
            traces.append(line(iso(market.index), nums(market.to_numpy()), "benchmark", "benchmark", bench_label))
        return {
            "figures": {
                "equity": figure("strategy.equity", traces, yaxis={"tickformat": ".0%"}),
                "drawdown": figure("strategy.drawdown", [line(x, nums(drawdown.to_numpy()), "drawdown", "drawdown", "Drawdown")], yaxis={"tickformat": ".0%"}),
            },
            "drawdowns": [],
            "x": len(x),
        }
    figures = {
        "equity": report.native_figure(
            "strategy.equity",
            [("main", "equity"), ("benchmark", "benchmark")],
            lambda: tearsheet.create_equity_curve(returns, title="Equity", benchmark_returns=bench.fillna(0.0) if bench is not None else None, benchmark_name=bench_label),
        ),
        "drawdown": report.native_figure("strategy.drawdown", [("drawdown", "drawdown")], lambda: tearsheet.create_drawdown_chart(returns, title="Drawdown")),
    }
    if bench is not None and "data" in figures["drawdown"]:
        # The benchmark's own fall under the run's (the draft draws both), from the same first day.
        level = (1 + bench.fillna(0.0)).cumprod()
        # from the same start as the run: its starting level (1) is a high too
        fall = pd.Series(M.drawdown_path(level, 1.0), index=level.index)
        figures["drawdown"]["data"].insert(0, trace("scatter", "benchmark", "benchmark", mode="lines", x=iso(level.index), y=nums(fall.to_numpy() * 100, 3), name=bench_label))
    return {"figures": figures, "drawdowns": M.drawdown_episodes(equity, limit=10), "x": len(x)}


def build_periods(report, returns, bench, bench_label):
    from nautilus_trader.analysis import tearsheet

    def period_return(group):
        return (1 + group).prod(skipna=False) - 1

    monthly = returns.groupby([returns.index.year, returns.index.month]).agg(period_return)
    yearly = returns.groupby(returns.index.year).agg(period_return)
    bench_yearly = ((1 + bench.dropna()).groupby(bench.dropna().index.year).prod() - 1) if bench is not None else pd.Series(dtype=float)
    years = sorted(set(yearly.index))
    table = [
        {
            "year": int(year),
            "months": [num(monthly.get((year, month))) if (year, month) in monthly.index else None for month in range(1, 13)],
            "total": num(yearly.get(year)),
            "benchmark": num(bench_yearly.get(year)) if year in bench_yearly.index else None,
        }
        for year in years
    ]
    yearly_figure = report.native_figure("strategy.yearly", [("updown", "run")], lambda: tearsheet.create_yearly_returns(returns, title="Yearly returns"))
    if "data" in yearly_figure and len(bench_yearly):
        yearly_figure["data"].append(
            trace("bar", "benchmark", "benchmark", x=[str(year) for year in bench_yearly.index], y=nums(bench_yearly.to_numpy() * 100, 4), name=bench_label)
        )
    if not years or ("data" in yearly_figure and not any(t_.get("y") and any(v is not None for v in t_["y"]) for t_ in yearly_figure["data"])):
        yearly_figure = {"key": "strategy.yearly", "unavailable": i18n.t("Not enough return observations to draw annual returns.")}
    monthly_figure = report.native_figure("strategy.monthly", [("updown", "monthly")], lambda: tearsheet.create_monthly_returns_heatmap(returns, title="Monthly returns"))
    return {"figures": {"monthly": monthly_figure, "yearly": yearly_figure}, "table": table, "benchmarkLabel": bench_label}


def build_rolling(report, returns, excess, bench):
    from nautilus_trader.analysis import tearsheet

    window = max(20, round(report.A / 4))
    if len(returns) <= window:
        msg = i18n.t("Run spans {days} trading days; rolling window needs more than {window} days.", days=len(returns), window=window)
        return {
            "window": window,
            "longerThanRun": True,
            "figures": {
                "sharpe": {"key": "strategy.rollingSharpe", "unavailable": msg},
                "volatility": {"key": "strategy.rollingVolatility", "unavailable": msg},
                "beta": {"key": "strategy.rollingBeta", "unavailable": msg if bench is not None else report.missing.get("benchmark", i18n.t("No benchmark"))},
            },
        }
    previous = tearsheet.TRADING_DAYS_PER_YEAR
    tearsheet.TRADING_DAYS_PER_YEAR = report.A  # the instruments' calendar, not 252 for everything
    try:
        sharpe = (
            report.native_figure(
                "strategy.rollingSharpe",
                [("main", "sharpe"), ("benchmark", "zero")],
                lambda: tearsheet.create_rolling_sharpe(excess, window=window, title="Rolling Sharpe"),
            )
            if excess is not None
            else {"key": "strategy.rollingSharpe", "unavailable": i18n.t("Missing risk-free observations")}
        )
    finally:
        tearsheet.TRADING_DAYS_PER_YEAR = previous
    if "data" in sharpe:
        main_traces = [tr for tr in sharpe["data"] if tr.get("hoverinfo") != "skip" and (tr.get("meta") or {}).get("key") != "zero"]
        if not main_traces or not any(tr.get("y") and any(v is not None and np.isfinite(v) for v in tr["y"]) for tr in main_traces):
            sharpe = {"key": "strategy.rollingSharpe", "unavailable": i18n.t("Not enough return variation to draw rolling Sharpe.")}
    x = iso(returns.index)
    volatility = returns.rolling(window).std() * math.sqrt(report.A)
    traces = [line(x, nums(volatility.to_numpy()), "main", "volatility", i18n.t("This run"))]
    figures = {"sharpe": sharpe}
    if bench is not None:
        market = bench.rolling(window).std() * math.sqrt(report.A)
        traces.append(line(x, nums(market.to_numpy()), "benchmark", "benchmark", i18n.t("Benchmark")))
        joined = pd.concat([returns, bench], axis=1)
        beta = joined.iloc[:, 0].rolling(window).cov(joined.iloc[:, 1]) / joined.iloc[:, 1].rolling(window).var()
        if beta.dropna().empty:
            figures["beta"] = {"key": "strategy.rollingBeta", "unavailable": i18n.t("Not enough overlapping benchmark observations for rolling beta.")}
        else:
            figures["beta"] = figure("strategy.rollingBeta", [line(x, nums(beta.to_numpy()), "main", "beta", "Beta"), reference(x, [1.0] * len(x), "one", "1")],
                                     yaxis={"title": {"text": "Beta"}})  # Axis title discarded by figure().  # i18n: ignore
    else:
        figures["beta"] = {"key": "strategy.rollingBeta", "unavailable": report.missing.get("benchmark", i18n.t("No benchmark"))}
    if volatility.dropna().empty:
        figures["volatility"] = {"key": "strategy.rollingVolatility", "unavailable": i18n.t("Not enough return observations to draw rolling volatility.")}
    else:
        figures["volatility"] = figure("strategy.rollingVolatility", traces, yaxis={"title": {"text": "Volatility, a year"}, "tickformat": ".0%"})  # Axis title discarded by figure().  # i18n: ignore
    return {"window": window, "longerThanRun": False, "figures": figures}


def build_long_short(report, trades, exposure, bench_level, turnover_a_year):
    def side(rows):
        closed = [item for item in rows if item["exit"] is not None and item["pnl"] is not None]
        wins = [item["pnl"] for item in closed if item["pnl"] > 0]
        losses = [item["pnl"] for item in closed if item["pnl"] < 0]
        return {
            "trades": len(closed),
            "pnl": num(sum(item["pnl"] for item in closed)),
            "winRate": num(len(wins) / len(closed)) if closed else None,
            "profitFactor": num(sum(wins) / -sum(losses)) if losses else None,
            "averageReturn": num(np.mean([item["ret"] for item in closed if item["ret"] is not None])) if closed else None,
            "averageDays": num(np.mean([item["days"] for item in closed if item["days"] is not None]), 3) if closed else None,
        }

    x = iso(exposure["gross"].index)
    gross, net = exposure["gross"], exposure["net"]
    if len(x) == 0 or (gross.dropna().empty and net.dropna().empty):
        exposure_figure = {"key": "strategy.exposure", "unavailable": i18n.t("No exposure observations in this run.")}
    elif not trades and float(gross.abs().max() or 0.0) == 0.0:
        exposure_figure = {"key": "strategy.exposure", "unavailable": i18n.t("No positions were opened in this run (0% exposure).")}
    elif int((net.diff().abs() > 1e-9).sum()) > len(net) / 10:
        exposure_traces = [
            line(x, nums(net.to_numpy()), "detail", "netDaily", i18n.t("Net, daily"), fill="tozeroy", line={"shape": "hv"}),
            line(x, nums(gross.rolling(30, min_periods=1).mean().to_numpy()), "compare", "gross", i18n.t("Gross, 30d")),
            line(x, nums(net.rolling(30, min_periods=1).mean().to_numpy()), "main", "net", i18n.t("Net, 30d")),
        ]
        exposure_figure = figure("strategy.exposure", exposure_traces, yaxis={"tickformat": ".0%"})
    else:
        exposure_traces = [
            line(x, nums(gross.to_numpy()), "group", "gross", i18n.t("Gross"), fill="tozeroy", line={"shape": "hv"}),
            line(x, nums(net.to_numpy()), "main", "net", i18n.t("Net"), line={"shape": "hv"}),
        ]
        exposure_figure = figure("strategy.exposure", exposure_traces, yaxis={"tickformat": ".0%"})
    turnover_series = exposure["turnover"]
    if len(x) == 0 or turnover_series.dropna().empty:
        turnover_figure = {"key": "strategy.turnover", "unavailable": i18n.t("No turnover observations in this run.")}
    elif not trades and float(turnover_series.abs().max() or 0.0) == 0.0:
        turnover_figure = {"key": "strategy.turnover", "unavailable": i18n.t("No trades were executed in this run.")}
    else:
        turnover_figure = figure("strategy.turnover", [line(x, nums(turnover_series.to_numpy()), "main", "turnover", i18n.t("Turnover"))], yaxis={"tickformat": ".0f", "ticksuffix": "×"})
    figures = {"exposure": exposure_figure, "turnover": turnover_figure}
    if report.kind == "multi" and exposure["legs"]:
        legs = [
            line(x, nums(exposure["legs"]["long"].to_numpy() - 1), "updown", "long", "Long leg"),
            line(x, nums(exposure["legs"]["short"].to_numpy() - 1), "updown", "short", "Short leg"),
        ]
        legs[0]["meta"]["side"], legs[1]["meta"]["side"] = "up", "down"  # a leg is a direction: the user's up and down colours
        if bench_level is not None:
            market = bench_level.reindex(exposure["gross"].index)
            first = market.dropna()
            if len(first) and first.iloc[0]:
                legs.insert(0, line(x, nums((market / first.iloc[0]).to_numpy() - 1), "benchmark", "market", "Market"))
        figures["legs"] = figure("strategy.legs", legs, yaxis={"tickformat": ".0%"})
    return {
        "long": side([item for item in trades if item["side"] == "Long"]),
        "short": side([item for item in trades if item["side"] == "Short"]),
        "all": side(trades),
        "exposure": {"averageGross": num(exposure["gross"].mean()), "averageNet": num(exposure["net"].mean()), "turnoverAYear": turnover_a_year},
        "figures": figures,
    }


def build_trades_section(trades):
    closed = [item for item in trades if item["exit"] is not None and item["ret"] is not None]
    if not closed:
        raise Missing("No closed trades in this run.")
    returns = np.array([item["ret"] for item in closed])
    wins = [item for item in closed if item["pnl"] > 0]
    losses = [item for item in closed if item["pnl"] < 0]  # a loss is below zero (metrics.closed_trades)
    shared = M.closed_trades([item["pnl"] for item in closed])
    by_exit = {}
    for item in closed:
        entry = by_exit.setdefault(item["exitBy"], {"exit": item["exitBy"], "trades": 0, "pnl": 0.0, "wins": 0, "bars": [], "mae": [], "mfe": []})
        entry["trades"] += 1
        entry["pnl"] += item["pnl"]
        entry["wins"] += item["pnl"] > 0
        for key in ("bars", "mae", "mfe"):
            if item[key] is not None:
                entry[key].append(item[key])
    exits = [
        {
            "exit": entry["exit"],
            "trades": entry["trades"],
            "pnl": num(entry["pnl"]),
            "winRate": num(entry["wins"] / entry["trades"]),
            "averageBars": num(np.mean(entry["bars"]), 2) if entry["bars"] else None,
            "averageMae": num(np.mean(entry["mae"])) if entry["mae"] else None,
            "averageMfe": num(np.mean(entry["mfe"])) if entry["mfe"] else None,
        }
        for entry in by_exit.values()
    ]
    best, worst = max(closed, key=lambda item: item["pnl"]), min(closed, key=lambda item: item["pnl"])
    statistics = {
        "averageWin": num(shared["averageWin"]),
        "averageLoss": num(shared["averageLoss"]),
        "expectancy": num(np.mean([item["pnl"] for item in closed])),
        "largestWin": {"pnl": best["pnl"], "trade": best["id"]},
        "largestLoss": {"pnl": worst["pnl"], "trade": worst["id"]},
        "mostLossesInARow": shared["longestLosing"],
        "barsHeldWinners": num(np.mean([item["bars"] for item in wins if item["bars"] is not None]), 2) if wins else None,
        "barsHeldLosers": num(np.mean([item["bars"] for item in losses if item["bars"] is not None]), 2) if losses else None,
        "averageMae": num(np.mean([item["mae"] for item in closed if item["mae"] is not None])),
        "averageMfe": num(np.mean([item["mfe"] for item in closed if item["mfe"] is not None])),
    }

    def bars_of(values, key, name, index, of, edges=None):
        """Counts per bin as bars (the chart paints a histogram trace of this kind without a colour of its own)."""
        counts, edges = np.histogram(np.asarray(values, dtype=float), bins=edges if edges is not None else 40)
        return trace(
            "bar",
            "group",
            key,
            x=nums((edges[:-1] + edges[1:]) / 2, 4),
            y=[int(count) for count in counts],
            width=float(edges[1] - edges[0]),
            name=name,
            index=index,
            of=of,
            opacity=0.75 if of == 2 and key != "returns" else 1,
            hovertemplate="%{x:.3g}<br>Trades %{y}<extra></extra>",
        )

    winner_bars = [item["bars"] for item in wins if item["bars"] is not None]
    loser_bars = [item["bars"] for item in losses if item["bars"] is not None]
    edges, held_axis = whole_bins(winner_bars + loser_bars)
    figures = {
        "returns": figure("strategy.tradeReturns", [bars_of(returns * 100, "returns", "Trades", 1, 2)],
                          xaxis={"title": {"text": "Return of each trade, %"}}, bargap=0),  # Axis title discarded by figure().  # i18n: ignore
        "held": figure("strategy.barsHeld", [bars_of(winner_bars, "winners", "Winners", 0, 2, edges=edges), bars_of(loser_bars, "losers", "Losers", 1, 2, edges=edges)],
                       barmode="overlay", bargap=0, showlegend=True, xaxis={"title": {"text": "Bars held"}, **held_axis}),  # Axis title discarded by figure().  # i18n: ignore
        "mae": figure("strategy.mae", [trace("scatter", "updown", "mae", mode="markers", x=[num((item["mae"] or 0) * 100, 4) for item in closed], y=nums(returns * 100, 4),
                                             text=[f"#{item['id']} {item['instrument']} {item['side'].lower()}" for item in closed], customdata=[item["exitBy"] for item in closed], name="MAE")],
                      xaxis={"title": {"text": "Worst move against, %"}}, yaxis={"title": {"text": "Trade return, %"}}),  # Axis title discarded by figure().  # i18n: ignore
        "mfe": figure("strategy.mfe", [trace("scatter", "updown", "mfe", mode="markers", x=[num((item["mfe"] or 0) * 100, 4) for item in closed], y=nums(returns * 100, 4),
                                             text=[f"#{item['id']} {item['instrument']} {item['side'].lower()}" for item in closed], customdata=[item["exitBy"] for item in closed], name="MFE")],
                      xaxis={"title": {"text": "Best move for, %"}}, yaxis={"title": {"text": "Trade return, %"}}),  # Axis title discarded by figure().  # i18n: ignore
    }
    return {"statistics": statistics, "byExit": exits, "count": len(closed), "figures": figures}


def build_account_section(report, equity, exposure):
    points = []
    for venue in report.engine.list_venues():
        try:
            acct_report = report.engine.generate_account_report(venue=venue)
        except Exception as error:
            report.missing["account"] = reason_of(error)
            continue
        if acct_report is None or acct_report.empty:
            continue
        acct_report = acct_report.assign(total=acct_report["total"].map(money), locked=acct_report["locked"].map(money))
        acct_report.index = pd.to_datetime(acct_report.index, utc=True) - pd.Timedelta(nanoseconds=1)
        for unit, balances in acct_report.groupby("currency"):
            if str(unit) != report.currency and str(unit) not in report.rates:
                continue  # spot base assets are marked in equity; these lines show account cash
            daily = balances[["total", "locked"]].resample("1D").last()
            daily = daily.reindex(daily.index.union(report.days)).ffill().reindex(report.days)
            points.append(daily.mul(report.closing_rates(str(unit), report.days), axis=0))
    if not points:
        raise Missing("Nautilus reported no account balances.")
    daily = pd.concat(points, axis=1).T.groupby(level=0).sum().T.reindex(report.days).ffill()
    leverage = exposure["gross"].reindex(report.days)
    settings = report.run_settings.get("exchange") or {}
    # S-37: on a margin account Nautilus's "locked" is its own maintenance figure scaled down by the leverage (4.75 on 19,000 held at 20x),
    # which drew "Margin used" near 0 while the account was in many times over. The margin the positions hold is their value over the
    # leverage; the maintenance margin is the rate times their value, as liquidation counts it. A cash account's locked is cash held for orders.
    is_cfd = any(item["type"] == "cfd" for item in report.config["instruments"])
    margined = any(str(report.engine.cache.account_for_venue(venue).account_type).endswith("MARGIN") for venue in report.engine.list_venues())
    eq_series = pd.Series(equity).reindex(report.days)
    value = leverage * eq_series
    if is_cfd:
        # CFD runs use StandardMarginModel where Nautilus's `locked` already reflects MQL5 calcMode, marginRate and FX rates;
        # `maintenancePct` is the MT5 Stop-Out threshold as a percentage of used margin (default 50%).
        held = daily["locked"]
        upkeep = held * float(settings.get("maintenancePct", 50.0)) / 100.0
    else:
        held = value / float(settings.get("leverage") or 1) if margined else daily["locked"]
        upkeep = value * float(settings.get("maintenancePct", 0.5)) / 100
    rows = [
        {
            "t": day_ms(at),
            "balance": num(row["total"], 4),
            "marginUsed": num(held.get(at), 4),
            "equity": num(equity.get(at), 4),
            "leverage": num(leverage.get(at)),
            **({"marginMaint": num(upkeep.get(at), 4)} if margined else {}),
        }
        for at, row in daily.iterrows()
    ]
    events = _build_account_margin_events(report, settings, is_cfd, eq_series, upkeep, exposure)
    x = iso(daily.index)
    lines = [line(x, nums(daily["total"].to_numpy(), 4), "main", "balance", "Balance", customdata=nums(leverage.to_numpy()))]
    if margined:
        lines += [
            line(x, nums(held.to_numpy(), 4), "group", "margin", f"Margin at {float(settings.get('leverage') or 1):g}× leverage", index=1, of=2),
            line(x, nums(upkeep.to_numpy(), 4), "group", "maintenance", "Maintenance margin", index=2, of=2),
        ]
    else:
        lines.append(line(x, nums(daily["locked"].to_numpy(), 4), "group", "margin", "Cash held for orders", index=1, of=2))
    figures = {
        "balance": figure("strategy.account", lines, showlegend=True),
        "leverage": figure("strategy.leverage", [line(x, nums(leverage.to_numpy()), "main", "leverage", "Leverage")], yaxis={"title": {"text": "Position value / equity"}}),  # Axis title discarded by figure().  # i18n: ignore
    }
    return {"points": rows, "marginEvents": events[:500], "currency": report.currency, "figures": figures}


def _build_account_margin_events(report, settings, is_cfd, eq_series, upkeep, exposure):
    events = [
        {"time": row["time"], "event": "Rejected for margin", "detail": f"{row['side']} {row['qty']} {row['instrument']}: {row['reason']}"}
        for row in report.order_rows()
        if row["reason"] and "margin" in row["reason"].lower()
    ]
    for item in report.trades_cache:
        if item["exitBy"] == "liquidation":
            events.append({
                "time": item["exit"],
                "event": "Liquidated",
                "detail": i18n.t(
                    "{side} {quantity} {instrument} closed at {price}",
                    side=i18n.t("Long") if item["side"] == "Long" else i18n.t("Short"),
                    quantity=item["qty"],
                    instrument=item["instrument"],
                    price=item["exitPrice"],
                ),
            })
    if settings.get("liquidation") and report.crypto:
        if is_cfd:
            ratio = (eq_series / upkeep.where(upkeep > 0)).where(upkeep > 0)
        else:
            # Equity over the maintenance margin (the rate times the notional held), at each day's end: under 1.2 the account is near its liquidation.
            maintenance = float(settings.get("maintenancePct", 0.5)) / 100
            gross = exposure["gross"].reindex(report.days)
            ratio = (1 / (maintenance * gross)).where(gross > 0)
        liquidated_days = {pd.Timestamp(item["exit"] - 1, unit="ms", tz="UTC").normalize() for item in report.trades_cache if item["exitBy"] == "liquidation" and item["exit"]}
        for at, val in ratio[ratio < 1.2].items():
            if at not in liquidated_days:
                events.append({"time": day_ms(at), "event": "Near liquidation", "detail": i18n.t("Equity {multiple}× the maintenance margin at the day's end", multiple=f"{val:.2f}")})
    events.sort(key=lambda row: row["time"] or 0)
    return events


def build_costs_section(report, work):
    costs = work["costs"]
    has_cfd = any(item["type"] == "cfd" for item in report.config["instruments"])
    names = [
        ("Gross P&L", costs["gross"]),
        ("Fees", -(costs["fees"] or 0)),
        ("Spread", -(costs["spread"] or 0)),
        ("Impact", -(costs["impact"] or 0)),
        ("Borrow", -(costs["borrow"] or 0)),
        ("Funding", -(costs["funding"] or 0)),
        *([("Swap", -(costs.get("swap") or 0))] if has_cfd or costs.get("swap") else []),
        ("Net P&L", costs["net"]),
    ]
    # A waterfall drawn as bars standing on `base`, so the display colours them up and down like every other bar.
    level, bases = 0.0, []
    for name, value in names:
        bases.append(0.0 if name in ("Gross P&L", "Net P&L") else level)
        level = (value or 0.0) if name == "Gross P&L" else level + (value or 0.0) if name != "Net P&L" else level
    waterfall = figure(
        "strategy.costs",
        [trace("bar", "updown", "costs", x=[name for name, _ in names], y=[num(value) for _, value in names], base=nums(bases), name="Costs", hovertemplate="%{x}: %{y:,.2f}<extra></extra>")],
        bargap=0.3,
    )
    gross = costs["gross"] or 0
    shares = [
        {
            "name": name,
            "amount": num(value),
            "shareOfGross": num(-value / gross) if gross and name not in ("Gross P&L", "Net P&L") else None,
            "shareOfCapital": num(-value / report.capital) if name not in ("Gross P&L", "Net P&L") else None,
        }
        for name, value in names
    ]
    # Funding exists only for perpetuals; with it switched off the row says so instead of a 0.00 that reads as computed (S-12).
    if not any(item["type"] == "perpetual" for item in report.config["instruments"]):
        shares = [row for row in shares if row["name"] != "Funding"]
    elif not ((report.invocation.get("runSettings") or {}).get("costs") or {}).get("funding", True):
        for row in shares:
            if row["name"] == "Funding":
                row["off"] = True
    doubled = work["checks"].get("costsDoubled")
    return {"breakdown": shares, "incomplete": costs["incomplete"], "doubled": doubled, "figures": {"waterfall": waterfall}}
