"""Equity, FX conversion, benchmark, risk-free, statistics, held-out, and checks builders for strategy reports."""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import i18n
from . import metrics as M
from .cfd_execution import find_fx_pair, load_fx_rates
from .figures import Missing, num, reason_of
from .index_data import eligible_times
from .strategy_report_common import (
    DAY_NS,
    as_native,
    day_ms,
    day_of_ns,
    stat_of,
    traded_value,
)


def _needed_fx_currencies(config, currency):
    needed = set()
    for item in config.get("instruments") or ():
        cfd = item.get("cfd") or {}
        for ccy in (
            item.get("currency"),
            item.get("settlementCurrency"),
            item.get("baseCurrency"),
            cfd.get("currencyProfit"),
            cfd.get("currencyMargin"),
            cfd.get("tickValueCurrency"),
        ):
            if ccy:
                needed.add(str(ccy).upper())
    for venue in config.get("venues") or ():
        for balance in venue.get("balances") or ():
            parts = str(balance).split()
            if len(parts) >= 2:
                needed.add(parts[1].upper())
    needed.discard(str(currency).upper())
    return needed


def populate_cfd_fx_rates(rates, raw_fx, config, currency, days):
    """Populate missing currency->reportCurrency series from invocation `fxRates` (with USD 2-leg triangulation & early anchor)."""
    if not isinstance(raw_fx, dict):
        return
    missing_units = [u for u in sorted(_needed_fx_currencies(config, currency)) if u not in rates]
    if not missing_units:
        return
    raw_series, static_rates, _ = load_fx_rates(raw_fx)
    fx_series = {
        sym: pd.Series(r_arr, index=pd.to_datetime(t_arr, unit="ns", utc=True)).groupby(level=0).last().sort_index()
        for sym, (t_arr, r_arr) in raw_series.items()
    }
    avail_syms = set(fx_series) | set(static_rates)

    def _leg_series(src_ccy: str, dst_ccy: str) -> pd.Series | None:
        found_pair = find_fx_pair(src_ccy, dst_ccy, avail_syms)
        if found_pair is None:
            return None
        sym, invert = found_pair
        if sym in fx_series and len(fx_series[sym]):
            series = fx_series[sym]
            return (1.0 / series) if invert else series
        if sym in static_rates:
            val = (1.0 / static_rates[sym]) if invert else static_rates[sym]
            return pd.Series([val], index=[days[0]])
        return None

    target_ccy = str(currency).upper()
    for unit in missing_units:
        series = _leg_series(unit, target_ccy)
        if series is None and unit != "USD" and target_ccy != "USD":
            leg1 = _leg_series(unit, "USD")
            leg2 = _leg_series("USD", target_ccy)
            if leg1 is not None and leg2 is not None:
                idx = leg1.index.union(leg2.index).sort_values()
                series = (leg1.reindex(idx).ffill().bfill() * leg2.reindex(idx).ffill().bfill()).dropna()
        if series is not None and len(series):
            series = series.sort_index()
            if series.index[0] > days[0]:
                series = pd.concat([pd.Series([float(series.iloc[0])], index=[days[0]]), series])
            rates[unit] = series


def build_equity_series(report):
    """The accounts' equity at the end of each observed day, in the report currency: each account is in its own currency, converted by the
    run's frozen daily closes of that currency, and added."""
    table = report.reports.get("Account equity")
    if table is None or table.empty:
        raise Missing("The engine recorded no account equity.")
    spec = report.invocation.get("accounts") or {}
    first_currency = report.config["venues"][0]["balances"][0].split()[1]
    currency = spec.get("reportCurrency") or first_currency
    report.currency = currency
    rows = table.assign(at=pd.to_datetime(table["timestampNs"].map(int) - 1, unit="ns", utc=True), value=table["equityNumeric"].astype(float))
    days = day_of_ns(report.frame["ts_event"].map(int).to_numpy()).unique().sort_values()
    start = days[0] - pd.Timedelta(days=1)
    report.rates = {}
    for item in spec.get("conversions") or []:
        found = pd.read_parquet(item["path"]).sort_values("time")
        report.rates[item["currency"]] = pd.Series(
            found["close"].to_numpy(), index=pd.to_datetime(found["time"], unit="ms", utc=True)
        ).groupby(level=0).last()
    # Single-broker cross-currency CFD runs carry fxRates directly on the invocation: populate any missing currency rates.
    populate_cfd_fx_rates(report.rates, report.invocation.get("fxRates"), report.config, currency, days)
    capital = 0.0
    for venue in report.config["venues"]:
        for balance in venue["balances"]:
            amount, unit = balance.split()
            capital += float(amount) * report.rate(unit, days[0])
    accounts, parts = [], []
    for (account, unit), found in rows.groupby(["account", "currency"], sort=False):
        marks = found.sort_values("at").assign(day=found["at"].dt.normalize()).drop_duplicates("day", keep="last").set_index("day")
        daily = marks["value"].where(marks["valuation"] == "complete").reindex(days, method="ffill")
        parts.append(daily * report.closing_rates(unit, days))
        accounts.append({"account": str(account), "currency": str(unit), "equity": {str(day_ms(at)): num(value, 6) for at, value in daily.items()}})
    if not parts:
        raise Missing("The engine recorded no account equity in the report currency.")
    total = pd.concat(parts, axis=1).sum(axis=1, min_count=len(parts))
    daily = pd.concat([pd.Series([capital], index=[start]), total])
    if report.trade_from is not None:
        # Measured from the day it began to trade: the first point is the equity at the close of the day before (flat until then, so the capital).
        first = pd.Timestamp(int(report.trade_from), unit="ms", tz="UTC").normalize() - pd.Timedelta(days=1)
        daily = daily[daily.index >= first]
        capital = float(daily.iloc[0])
    if report.cut_ns is not None:
        # A run that stopped is measured to the day it stopped; the engine went on without the strategy after that.
        daily = daily[daily.index <= day_of_ns([report.cut_ns])[0]]
    report.currency, report.capital = currency, capital
    report.account_rows = accounts if len({item["account"] for item in accounts}) > 1 else []
    # Settlement includes the final fill even if no later callback debited its slippage.
    if getattr(report.ledger, "cn_open", False) and report.ledger.separate and report.cut_ns is None:
        cash = np.zeros(len(daily))
        cash[0] = capital
        flows = {}
        fills = report.fill_rows()
        for row, (spread, impact) in zip(fills, report.order_costs(fills), strict=True):
            name = row["instrument"]
            idx = daily.index.searchsorted(pd.Timestamp(row["t"], unit="ns", tz="UTC").normalize())
            if idx >= len(daily) or row["quoteRate"] != 1 or row["commissionCurrency"] != "CNY":
                raise Missing("Unexpected session or currency during stock settlement")
            qty = row["last_qty"] * (1 if row["side"].upper().endswith("BUY") else -1)
            if name not in flows:
                flows[name] = np.zeros(len(daily))
            flows[name][idx] += qty
            cost = spread + impact if str(row["client_order_id"]) in report.ledger.separate else 0
            cash[idx] -= qty * row["last_px"] + row["commission"] + cost
        nav = cash.cumsum()
        if nav.min() < -.01:
            raise Missing("交易成本结算后可用现金不足，请减少目标仓位")
        for name, buys in flows.items():
            bars = report.prices.by[name]
            qty = buys.cumsum()
            marks = pd.Series(bars["close"], index=day_of_ns(bars["times"])).reindex(daily.index, method="ffill")
            if (qty < 0).any() or (marks.isna() & (qty != 0)).any():
                raise Missing("持仓或收盘估值缺失，无法核对本次回测")
            nav += qty * marks.fillna(0).to_numpy()
        daily = pd.Series(nav, index=daily.index)
    return daily


def build_closes(report):
    """Close of every instrument at the end of each day (UTC), carried over days without a bar."""
    frame = report.frame
    table = pd.DataFrame({
        "at": day_of_ns(frame["ts_event"].map(int).to_numpy()),
        "instrument": frame["instrument"].to_numpy(),
        "close": frame["close"].astype(float).to_numpy(),
    })
    return table.pivot_table(index="at", columns="instrument", values="close", aggfunc="last").sort_index()


def build_benchmark_members(report, closes):
    index = report.invocation.get("index")
    if not index:
        return closes.ffill().notna()
    frame = report.frame
    times = frame["ts_event"].to_numpy(dtype="int64")
    last = pd.DataFrame({"day": day_of_ns(times), "instrument": frame["instrument"].to_numpy(), "at": times // 1_000_000})
    last = last.pivot_table(index="day", columns="instrument", values="at", aggfunc="max").reindex_like(closes)
    return pd.DataFrame(
        {name: eligible_times(index, name, last[name].fillna(last.max(axis=1)).to_numpy(dtype="int64")) for name in closes},
        index=closes.index,
    )


def build_first_opens(report):
    """Each instrument's first open in the run, the price the account could first have bought it at."""
    frame = report.frame.sort_values("ts_event", kind="stable")
    return frame.groupby("instrument", sort=False)["open"].first().astype(float)


def build_benchmark_series(report, days):
    """The benchmark's level on each of `days` (the first is the account's starting point, the day before the first bar). Like the account
    it starts before the first day's return: a symbol from its close the day before (fetched a week early), the run's own names from their
    first open (S-18: they started at the first day's close, so the first day's move was missing from the benchmark)."""
    spec = report.invocation.get("benchmark") or {"kind": "hold"}
    kind = spec.get("kind")
    if kind == "none":
        raise Missing("No benchmark")
    if kind == "series":
        rows = spec.get("rows") or []
        if not rows:
            raise Missing(spec.get("unavailable") or f"Market gave no prices for {spec.get('label', 'the benchmark')}.")
        values = pd.Series([float(value) for _, value in rows], index=pd.to_datetime([int(at) for at, _ in rows], unit="ms", utc=True).normalize())
        values = values[~values.index.duplicated(keep="last")].sort_index()
        label = spec.get("label") or "Benchmark"
    elif kind == "equal":
        closes = report.closes()
        opens = report.first_opens()
        daily = closes.ffill().pct_change(fill_method=None)
        # the run's first day counts from the first open (a name that comes in later joins from its first close, as before)
        first_day = closes.index[0]
        for name in closes.columns:
            if pd.notna(closes.loc[first_day, name]) and name in opens.index:
                daily.loc[first_day, name] = closes.loc[first_day, name] / opens[name] - 1
        daily = daily.where(report.benchmark_members(closes)).mean(axis=1, skipna=True).fillna(0.0)
        values = (1 + daily).cumprod()
        label = "Equal-weight members"
    else:
        closes = report.closes()
        first = report.first_opens().reindex(closes.columns)
        start = closes.index[0]
        available = report.benchmark_members(closes).loc[start] & first.notna()
        held = list(closes.columns[available])
        if not held:
            raise Missing("No index member had a price at the first close.")
        values = (closes[held].ffill() / first[held]).mean(axis=1)
        label = (report.display.get(held[0], held[0]) + " hold") if len(held) == 1 else f"Equal-weight hold of the {len(held)} names"
    if kind != "series" and len(days) and days[0] < values.index[0]:
        values = pd.concat([pd.Series([1.0], index=[days[0]]), values])  # the level before the first open, where the account starts
    values = values.reindex(values.index.union(days)).ffill().reindex(days)
    return values, label


def build_risk_free(report, days):
    """The risk-free rate a day (a share), and how it was taken."""
    spec = report.invocation.get("riskFree") or {"basis": "zero" if report.crypto else "irx"}
    basis = spec.get("basis") or ("zero" if report.crypto else "irx")
    if basis == "zero":
        return pd.Series(0.0, index=days), {"basis": i18n.t("zero"), "label": i18n.t("zero")}
    if basis == "fixed":
        pct = float(spec.get("pct") or 0)
        return pd.Series(pct / 100 / report.A, index=days), {"basis": "fixed", "label": i18n.t("fixed {rate}% a year", rate=f"{pct:g}"), "meanPct": pct}
    rows = spec.get("rows") or []
    if not rows:
        return None, {"basis": "irx", "label": i18n.t("13-week T-bill"), "unavailable": spec.get("unavailable") or i18n.t("Market has no ^IRX closes for this period")}
    values = pd.Series([float(value) for _, value in rows], index=pd.to_datetime([int(at) for at, _ in rows], unit="ms", utc=True).normalize())
    values = values[~values.index.duplicated(keep="last")].sort_index()
    values = values.reindex(values.index.union(days)).ffill().reindex(days)
    return values / 100 / report.A, {"basis": "irx", "label": i18n.t("13-week T-bill (^IRX)"), "meanPct": num(values.mean(), 4) if values.notna().all() else None}


def build_notes(report, stats):
    """What the page says under the key numbers: no trades, and gaps in the bars."""
    notes = []
    if getattr(getattr(report, "ledger", None), "cn_open", False):
        notes.append("数据质量检查 · A 股次日开盘按实际开盘价撮合，滑点另计。开盘涨停不买、跌停不卖，尾部缺价不自动卖出。")
        if getattr(report.ledger, "stale_positions", None):
            names = sorted(report.display.get(k, k) for k in report.ledger.stale_positions)
            notes.append(f"{len(names)} 只持仓在样本末段缺少行情，按最后可知收盘价估值，未确认可变现。包括 " + "、".join(names[:5]))
    if not stats["trades"]:
        rejected = stats["rejected"]
        decisions = report.decisions()
        if rejected:
            notes.append(f"No trades: {rejected} orders rejected")
        elif decisions is not None and len(decisions) and (decisions["state"] == "skipped").all():
            # A preset that skipped every rebalance says why where the page shows the key numbers, not only in its table.
            reason = str(decisions["reason"].iloc[0])
            notes.append(f"No trades: all {len(decisions)} rebalances were skipped. {reason[:160]}{'…' if len(reason) > 160 else ''} (see {decisions.attrs['table']})")
        else:
            notes.append("No trades. The code has not placed an order yet.")
    for name, found in report.prices.by.items():
        times = found["times"]
        if len(times) < 3:
            continue
        step = int(np.median(np.diff(times)))
        if step >= DAY_NS:
            continue
        gaps = np.diff(times)
        for index in np.nonzero(gaps > step * 1.5)[0]:
            missing = int(round(gaps[index] / step)) - 1
            start_ts = pd.Timestamp(int(times[index]) + step, unit="ns", tz="UTC")
            end_ts = pd.Timestamp(int(times[index + 1]) - step, unit="ns", tz="UTC")
            notes.append(
                f"{start_ts:%b} {start_ts.day}, {start_ts:%Y %H:%M}–{end_ts:%H:%M} UTC: {missing} bar{'s' if missing != 1 else ''} without trades"
                + (f" ({report.display.get(name, name)})" if len(report.prices.by) > 1 else "")
            )
    if report.invocation.get("warmUpNote"):
        notes.append(report.invocation["warmUpNote"])
    return notes[:20]


def build_statistics(report, equity, rf, bench, trades, costs, fills, traded=None):
    """The run's key numbers, by the one definition each in metrics.run_statistics; every place that shows them reads these."""
    closed = [item["pnl"] for item in trades if item["exit"] is not None and item["pnl"] is not None]
    found = M.run_statistics(
        equity.to_numpy(),
        report.A,
        rf.to_numpy() if rf is not None else None,
        pnls=closed,
        trades=len(trades),
        traded=traded_value(fills) if traded is None else traded,
        costs=costs["total"] if costs else None,
        benchmark=bench.to_numpy() if bench is not None else None,
    )
    return {key: num(value) if isinstance(value, float) else value for key, value in found.items()}


def build_held_out(report, equity, rf, trades, fills, start_ms, bench=None):
    """A held-out validation: the same run, scored before and from the held-out start (positions carry across it), each part by the same
    definitions as a whole run, its costs and turnover included."""
    cut = pd.Timestamp(start_ms, unit="ms", tz="UTC")
    position = int(np.searchsorted(equity.index, cut))
    daily_cost = report.daily_costs(equity.index[1:])
    fill_days = day_of_ns([item["t"] for item in fills]) if fills else pd.DatetimeIndex([], tz="UTC")
    values = np.array([item["notional"] for item in fills], dtype=float)

    def part(level, active, closed):
        if len(level) < 2:
            return None
        days = level.index[1:]
        inside = (fill_days > level.index[0]) & (fill_days <= level.index[-1])
        out = report.statistics(
            level,
            rf.reindex(days) if rf is not None else None,
            bench.reindex(days) if bench is not None else None,
            active,
            {"total": float(daily_cost.reindex(days).fillna(0.0).sum())},
            [],
            traded=float(values[inside].sum()) if len(values) else 0.0,
        )
        out["openAtEnd"] = len(active) - len(closed)
        flow = level.pct_change(fill_method=None).iloc[1:]
        market = bench.reindex(days).dropna() if bench is not None else None
        beta = None
        if market is not None and len(market) > 2 and market.var() > 0:
            joined = pd.concat([flow, market], axis=1).dropna()
            beta = num(joined.iloc[:, 0].cov(joined.iloc[:, 1]) / joined.iloc[:, 1].var())
        return {**out, "beta": beta, "from": int(level.index[0].timestamp() * 1000), "to": int(level.index[-1].timestamp() * 1000)}

    before, after = equity.iloc[:position], equity.iloc[max(position - 1, 0):]
    early = [item for item in trades if item["entry"] < start_ms]
    late = [item for item in trades if item["exit"] is None or item["exit"] >= start_ms]
    inside = part(
        before,
        [
            {
                **item,
                "pnl": item["pnl"] if item["exit"] is not None and item["exit"] < start_ms else None,
                "exit": item["exit"] if item["exit"] is not None and item["exit"] < start_ms else None,
            }
            for item in early
        ],
        [item for item in early if item["exit"] is not None and item["exit"] < start_ms],
    )
    outside = part(after, late, [item for item in late if item["exit"] is not None])
    ratio = num(outside["sharpe"] / inside["sharpe"]) if inside and outside and inside["sharpe"] and inside["sharpe"] > 0 and outside["sharpe"] is not None else None
    return {"from": start_ms, "inSample": inside, "heldOut": outside, "ratio": ratio}


def build_sharpe_inputs(series):
    found = M.moments(series.to_numpy() if series is not None and series.notna().all() else [])
    return {**found, "perPeriod": num(found["perPeriod"], 8), "skew": num(found["skew"]), "kurtosis": num(found["kurtosis"])}


def build_native_statistics(report, returns, excess, bench):
    """Nautilus's 22 default statistics as the engine reported them, the 14 it has but does not register, registered with this calendar,
    and the analyzer's statistics against the benchmark."""
    import nautilus_trader.analysis as A

    values = as_native(returns)
    rows = []
    result = report.engine.get_result()
    for group, found in (
        ("Engine's own returns (252 days a year, every calendar day, no risk-free rate)", result.stats_returns),
        ("Engine general", result.stats_general),
    ):
        rows.extend({"group": group, "name": key, "value": num(value)} for key, value in (found or {}).items())
    for currency, found in (result.stats_pnls or {}).items():
        rows.extend({"group": f"Engine PnL ({currency})", "name": key, "value": num(value)} for key, value in found.items())
    registered = [
        A.CAGR(report.A),
        A.CalmarRatio(report.A),
        A.MaxDrawdown(),
        A.ValueAtRisk(),
        A.ExpectedShortfall(),
        A.UlcerIndex(),
        A.OmegaRatio(),
        A.ReturnsVolatility(report.A),
        A.SharpeRatio(report.A),
        A.SortinoRatio(report.A),
    ]
    for statistic in registered:
        needs_rate = isinstance(statistic, (A.SharpeRatio, A.SortinoRatio))
        inputs = excess if needs_rate else returns
        value = stat_of(statistic, as_native(inputs)) if inputs is not None and inputs.notna().all() else {"value": None}
        rows.append({"group": f"Registered ({report.A} days)", "name": statistic.name, **value})
    against = {}
    if bench is not None and returns.notna().all():
        bench_values = as_native(bench.fillna(0.0))
        analyzer = A.PortfolioAnalyzer()
        rate = float(excess.index.size and (returns - excess).mean()) if excess is not None else 0.0
        rates = (A.Alpha(report.A, rate), A.TreynorRatio(report.A, rate)) if excess is not None else ()
        for statistic in (*rates, A.BetaRatio(), A.InformationRatio(report.A), A.TrackingError(report.A), A.UpCaptureRatio(report.A), A.DownCaptureRatio(report.A)):
            analyzer.register_statistic(statistic)
        for at, value in values.items():
            analyzer.add_return(at, value)
        try:
            against = {key: num(value, 10) for key, value in analyzer.get_performance_stats_returns_vs_benchmark(bench_values).items()}
        except Exception as error:
            report.missing["againstBenchmark"] = reason_of(error)
        joined = pd.concat([returns, bench], axis=1).dropna()
        if len(joined) > 2:
            against["Correlation"] = num(np.corrcoef(joined.iloc[:, 0], joined.iloc[:, 1])[0, 1])
        rows.extend({"group": "Against the benchmark", "name": key, "value": value} for key, value in against.items())
    return {"rows": rows, "againstBenchmark": against}


def build_check_inputs(report, trades, equity, returns, rf, costs, stats):
    closed = [item for item in trades if item["exit"] is not None and item["pnl"] is not None]
    pnls = np.array([item["pnl"] for item in closed], dtype=float)
    out = {}
    net = float(pnls.sum()) if len(pnls) else 0.0
    if report.kind == "single":
        top = np.sort(pnls)[::-1][:5]
        out["top"] = {
            "value": num(top.sum() / net) if net > 0 else None,
            "count": int(min(5, len(pnls))),
            "by": "trades",
            "reason": None if net > 0 else "No net profit to share out",
        }
    else:
        by = {}
        for item in trades:
            by[item["instrument"]] = by.get(item["instrument"], 0.0) + (item["pnl"] or 0.0)
        total = sum(by.values())
        best = sorted(by.values(), reverse=True)[:5]
        out["top"] = {
            "value": num(sum(best) / total) if total > 0 else None,
            "count": len(best),
            "by": "names",
            "reason": None if total > 0 else "No net profit to share out",
        }
    if len(pnls) >= 5:
        found = M.shuffled_drawdown(pnls, report.capital)
        out["shuffle"] = {"actual": num(found["actual"]), "p95": num(found["p95"]), "trades": len(pnls), "shuffles": M.SHUFFLES}
    else:
        out["shuffle"] = {"actual": None, "p95": None, "trades": len(pnls), "reason": "Fewer than 5 closed trades"}
    extra = pd.Series(0.0, index=returns.index)
    friction = (costs["total"] or 0.0) - (costs.get("funding") or 0.0)
    if friction:
        daily_cost = report.daily_costs(returns.index, include_funding=False)
        extra = daily_cost / equity.shift(1).reindex(returns.index)
    doubled = returns - extra.fillna(0.0)
    # The same run with trading friction taken a second time out of each day's return (keeping perpetual funding at 1x).
    level = pd.concat([equity.iloc[:1], equity.iloc[0] * (1 + doubled).cumprod(skipna=False)])
    again = report.statistics(level, rf, None, trades, None, [])
    out["costsDoubled"] = {"cagr": again["cagr"], "sharpe": again["sharpe"], "cagrNow": stats["cagr"], "sharpeNow": stats["sharpe"]}
    return out
