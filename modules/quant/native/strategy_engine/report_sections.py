"""Section builders (benchmark/stats, trades/exits, sectors/instruments, style, costs, crisis, settings)."""
from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from .. import metrics as M
from ..i18n import t
from .market_data import MarketData
from .report_figures import _humanize_exit, _r
from .types import EngineConfig, RunResult

_US_CRISES: tuple[tuple[str, str, str], ...] = (
    ("2018 Q4 sell-off", "2018-10-03", "2018-12-24"),
    ("COVID crash", "2020-02-19", "2020-03-23"),
    ("2022 rate hikes", "2022-01-03", "2022-10-12"),
    ("2023 regional banks", "2023-03-08", "2023-03-17"),
    ("Aug 2024 yen carry unwind", "2024-07-16", "2024-08-05"),
    ("2025 tariff shock", "2025-02-19", "2025-04-08"),
)

_CRYPTO_CRISES: tuple[tuple[str, str, str], ...] = (
    ("COVID crash", "2020-03-08", "2020-03-13"),
    ("May 2021 crash", "2021-05-10", "2021-05-23"),
    ("LUNA collapse", "2022-05-05", "2022-05-18"),
    ("FTX collapse", "2022-11-06", "2022-11-21"),
    ("Aug 2024 unwind", "2024-08-01", "2024-08-05"),
    ("2025 tariff shock", "2025-01-21", "2025-04-08"),
    ("Oct 2025 deleveraging", "2025-10-06", "2025-11-21"),
)

_CN_CRISES: tuple[tuple[str, str, str], ...] = (
    ("2015 A-share deleveraging", "2015-06-12", "2015-08-26"),
    ("2018 trade war sell-off", "2018-01-29", "2018-12-28"),
    ("COVID crash", "2020-01-20", "2020-03-23"),
    ("2022 Shanghai lockdown", "2022-03-01", "2022-04-27"),
    ("2024 small-cap liquidity shock", "2024-01-02", "2024-02-05"),
    ("2025 tariff shock", "2025-04-02", "2025-04-09"),
)

_HK_CRISES: tuple[tuple[str, str, str], ...] = (
    ("2018 trade war sell-off", "2018-01-29", "2018-10-30"),
    ("COVID crash", "2020-01-20", "2020-03-23"),
    ("2021-2022 China tech & rate shock", "2021-02-18", "2022-10-31"),
    ("2025 tariff shock", "2025-04-02", "2025-04-09"),
)

_TW_CRISES: tuple[tuple[str, str, str], ...] = (
    ("COVID crash", "2020-01-30", "2020-03-19"),
    ("2022 semiconductor & rate sell-off", "2022-01-05", "2022-10-25"),
    ("Aug 2024 yen carry unwind", "2024-07-11", "2024-08-05"),
    ("2025 tariff shock", "2025-04-02", "2025-04-09"),
)

_GLOBAL_CRISES: tuple[tuple[str, str, str], ...] = (
    ("COVID crash", "2020-02-19", "2020-03-23"),
    ("2022 global rate hikes", "2022-01-03", "2022-10-12"),
    ("Aug 2024 yen carry unwind", "2024-07-16", "2024-08-05"),
    ("2025 tariff shock", "2025-02-19", "2025-04-08"),
)

CRISES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "US": _US_CRISES,
    "CN": _CN_CRISES,
    "HK": _HK_CRISES,
    "TW": _TW_CRISES,
    "GLOBAL": _GLOBAL_CRISES,
    "stocks": _US_CRISES,
    "crypto": _CRYPTO_CRISES,
}


def crisis_bucket_for_markets(markets: list[str]) -> str:
    """Select market-appropriate crisis regime (never evaluates CN/HK/TW/FX/CFD on US regional banks)."""
    unique = {str(m or "").upper() for m in markets if m}
    if not unique:
        return "GLOBAL"
    if unique <= {"CRYPTO_SPOT", "CRYPTO_PERP"}:
        return "crypto"
    if unique == {"US"}:
        return "US"
    if unique == {"CN"}:
        return "CN"
    if unique == {"HK"}:
        return "HK"
    if unique == {"TW"}:
        return "TW"
    return "GLOBAL"


def _build_benchmark_returns(
    data: MarketData,
    daily_index: pd.DatetimeIndex,
    benchmark_prices: pd.Series | None,
    benchmark_label: str | None,
    *,
    benchmark_mode: str | None = None,
    trade_from_bar: int = 0,
) -> tuple[pd.Series | None, pd.Series | None, str]:
    """Return ``(bench_returns, bench_level, label)`` aligned to ``daily_index``."""
    if benchmark_mode == "none":
        return None, None, "No benchmark"

    if benchmark_prices is not None and len(benchmark_prices) >= 2 and len(daily_index) > 0:
        idx_raw: Any = pd.DatetimeIndex(benchmark_prices.index)
        idx = idx_raw.tz_localize("UTC").floor("D") if idx_raw.tz is None else idx_raw.tz_convert("UTC").floor("D")
        norm_prices = pd.Series(benchmark_prices.to_numpy(dtype=np.float64), index=idx)
        norm_prices = norm_prices.loc[~norm_prices.index.duplicated(keep="last")].sort_index()
        aligned = norm_prices.reindex(norm_prices.index.union(daily_index)).ffill().reindex(daily_index)
        first = aligned.dropna()
        if len(first) == len(aligned) and len(first) and (first > 0).all():
            prior_slice = norm_prices[norm_prices.index < daily_index[0]].dropna()
            if len(prior_slice) > 0 and float(prior_slice.iloc[-1]) > 0.0:
                base_price = float(prior_slice.iloc[-1])
            else:
                base_price = float(first.iloc[0])
            level = aligned / base_price
            rets = pd.Series(
                M.returns_of(np.concatenate(([1.0], level.to_numpy(dtype=np.float64)))),
                index=daily_index,
            )
            return rets, level, benchmark_label or "Benchmark"

    if benchmark_mode == "symbol":
        return None, None, benchmark_label or "Benchmark"
    if data.n_bars == 0 or len(daily_index) == 0 or data.session_ends is None:
        return None, None, "No benchmark"
    day_col = data.daily_day_ids
    first_trade_bar = max(0, int(trade_from_bar))
    ends = data.session_ends.copy()
    ends[:first_trade_bar] = False
    tr_close_full = data.total_return_close if data.total_return_close is not None else data.bwd_close
    bwd_c = tr_close_full[ends]
    if data.fx_rates is not None:
        bwd_c = bwd_c * data.fx_rates[ends]
    tz = getattr(daily_index, "tz", None)
    end_days = (
        daily_index
        if len(bwd_c) == len(daily_index)
        else pd.DatetimeIndex([pd.Timestamp(date.fromordinal(int(o)), tz=tz) for o in day_col[ends]])
    )
    levels = []
    for s in range(data.n_symbols):
        if len(bwd_c) == len(daily_index):
            col = bwd_c[:, s]
        else:
            raw_ser = pd.Series(bwd_c[:, s], index=end_days)
            if raw_ser.index.has_duplicates:
                raw_ser = raw_ser.loc[~raw_ser.index.duplicated(keep="last")]
            col = raw_ser.reindex(daily_index).to_numpy(dtype=np.float64)
        fin = np.flatnonzero(np.isfinite(col) & (col > 0.0))
        if len(fin):
            base_v: float | None = None
            if first_trade_bar > 0:
                prev_c = tr_close_full[:first_trade_bar, s]
                prev_fin = np.flatnonzero(np.isfinite(prev_c) & (prev_c > 0.0))
                if len(prev_fin):
                    p_bar = int(prev_fin[-1])
                    fx_p = float(data.fx_rates[p_bar, s]) if data.fx_rates is not None else 1.0
                    cand = float(tr_close_full[p_bar, s]) * fx_p
                    if math.isfinite(cand) and cand > 0.0:
                        base_v = cand
            if base_v is None:
                post_c = tr_close_full[first_trade_bar:, s]
                post_fin = np.flatnonzero(np.isfinite(post_c) & (post_c > 0.0))
                if len(post_fin):
                    b0 = first_trade_bar + int(post_fin[0])
                    raw_o0 = float(data.raw_open[b0, s])
                    raw_c0 = float(data.raw_close[b0, s])
                    tr_c0 = float(tr_close_full[b0, s])
                    fx0 = float(data.fx_rates[b0, s]) if data.fx_rates is not None else 1.0
                    if (
                        math.isfinite(raw_o0) and raw_o0 > 0.0
                        and math.isfinite(raw_c0) and raw_c0 > 0.0
                        and math.isfinite(tr_c0) and tr_c0 > 0.0
                        and math.isfinite(fx0) and fx0 > 0.0
                    ):
                        base_v = raw_o0 * (tr_c0 / raw_c0) * fx0
            if base_v is None or not math.isfinite(base_v) or base_v <= 0.0:
                base_v = float(col[fin[0]])
            s_ser = pd.Series(col / base_v, index=daily_index).ffill().fillna(1.0)
            levels.append(s_ser)
    if not levels:
        return None, None, "No benchmark"
    level = pd.concat(levels, axis=1).mean(axis=1)
    rets = pd.Series(
        M.returns_of(np.concatenate(([1.0], level.to_numpy(dtype=np.float64)))),
        index=daily_index,
    )
    lbl = f"{data.specs[0].symbol} hold" if data.n_symbols == 1 else f"Equal-weight hold ({data.n_symbols} symbols)"
    return rets, level, benchmark_label or lbl


def _against_benchmark(returns: pd.Series, bench: pd.Series | None, annualization: int, rf_per_bar: float = 0.0) -> dict[str, Any]:
    if bench is None:
        return {}
    joined = pd.concat([returns, bench], axis=1).dropna()
    if len(joined) < 3:
        return {}
    y = joined.iloc[:, 0].to_numpy(dtype=np.float64)
    x = joined.iloc[:, 1].to_numpy(dtype=np.float64)
    var_x = float(np.var(x, ddof=1))
    beta = float(np.cov(y, x, ddof=1)[0, 1] / var_x) if var_x > 0.0 else None
    alpha = (float(y.mean() - rf_per_bar) - (beta or 0.0) * float(x.mean() - rf_per_bar)) * annualization if beta is not None else None
    diff = y - x
    te = float(np.std(diff, ddof=1) * math.sqrt(annualization)) if len(diff) >= 2 else None
    ir = float(diff.mean() / np.std(diff, ddof=1) * math.sqrt(annualization)) if len(diff) >= 2 and float(np.std(diff, ddof=1)) > 0.0 else None
    treynor = float((y.mean() - rf_per_bar) * annualization / beta) if beta and abs(beta) > 1e-12 else None
    up = x > 0.0
    dn = x < 0.0
    up_cap = float(y[up].mean() / x[up].mean()) if up.any() and abs(float(x[up].mean())) > 1e-12 else None
    dn_cap = float(y[dn].mean() / x[dn].mean()) if dn.any() and abs(float(x[dn].mean())) > 1e-12 else None
    corr = float(np.corrcoef(y, x)[0, 1]) if float(np.std(y, ddof=1)) > 0.0 and var_x > 0.0 else None
    return {
        "alpha": _r(alpha),
        "beta": _r(beta),
        "trackingError": _r(te),
        "informationRatio": _r(ir),
        "treynor": _r(treynor),
        "upCapture": _r(up_cap),
        "downCapture": _r(dn_cap),
        "correlation": _r(corr),
    }


def _return_stats_table(
    returns: pd.Series,
    stats: dict[str, Any] | None,
    annualization: int,
    *,
    rf_per_bar: Any = 0.0,
    subdaily_returns: np.ndarray | None = None,
) -> dict[str, Any]:
    if returns is None or len(returns) == 0:
        return {}
    vals = returns.to_numpy(dtype=np.float64)
    use_subdaily = (
        stats is not None
        and stats.get("subdailyAnnualization") is not None
        and subdaily_returns is not None
        and len(subdaily_returns) > 1
        and len(vals) <= 1
    )
    if use_subdaily and stats is not None:
        sub_ann = float(stats["subdailyAnnualization"])
        if np.ndim(rf_per_bar) > 0:
            rf_arr = np.asarray(rf_per_bar, dtype=np.float64)
            rf_scalar = float(np.nanmean(rf_arr)) if rf_arr.size > 0 and np.isfinite(rf_arr).any() else 0.0
        elif isinstance(rf_per_bar, (int, float)) and math.isfinite(float(rf_per_bar)):
            rf_scalar = float(rf_per_bar)
        else:
            rf_scalar = 0.0
        eff_rf = rf_scalar * (float(annualization) / sub_ann) if sub_ann > 0.0 else 0.0
        shape = M.moments(np.asarray(subdaily_returns, dtype=np.float64) - eff_rf)
    else:
        shape = M.moments(vals - rf_per_bar)
    if stats is None:
        eq = np.concatenate(([1.0], np.cumprod(1.0 + vals)))
        grow = M.cagr(vals, annualization)
        dd = M.equity_drawdown(eq)
        stats = {
            "totalReturn": _r(float(eq[-1] - 1.0)),
            "cagr": _r(grow),
            "volatility": _r(M.volatility(vals, annualization)),
            "sharpe": _r(M.sharpe(vals, annualization, rf_per_bar)),
            "sortino": _r(M.sortino(vals, annualization, rf_per_bar)),
            "calmar": _r(M.calmar(grow, dd)),
            "probabilisticSharpe": _r(M.probabilistic_sharpe(shape["perPeriod"], shape["observations"], shape["skew"], shape["kurtosis"])),
            "maxDrawdown": _r(dd),
        }
    var95, cvar95 = M.value_at_risk(vals, 0.95) if len(vals) >= 2 else (None, None)
    return {
        "Total return": stats.get("totalReturn"),
        "CAGR": stats.get("cagr"),
        "Volatility": stats.get("volatility"),
        "Sharpe": stats.get("sharpe"),
        "Sortino": stats.get("sortino"),
        "Calmar": stats.get("calmar"),
        "Probabilistic Sharpe": stats.get("probabilisticSharpe"),
        "Max drawdown": stats.get("maxDrawdown"),
        "Skew": _r(shape["skew"]),
        "Excess kurtosis": _r(shape["kurtosis"] - 3.0) if shape["kurtosis"] is not None else None,
        "Daily VaR 95%": _r(var95),
        "Daily CVaR 95%": _r(cvar95),
        "Best day": _r(float(vals.max())),
        "Worst day": _r(float(vals.min())),
        "Positive days": _r(float((vals > 0.0).mean())),
        "Days": int(len(vals)),
    }


def _mean_field(rows: list[dict[str, Any]], key: str, digits: int | None = None) -> float | None:
    vals = [float(r[key]) for r in rows if r.get(key) is not None]
    if not vals:
        return None
    mean_v = float(np.mean(vals))
    return _r(mean_v) if digits is None else _r(mean_v, digits)


def _empty_side_summary() -> dict[str, Any]:
    return {
        "trades": 0, "pnl": 0.0, "winRate": None, "profitFactor": None, "payoff": None,
        "averageWin": None, "averageLoss": None, "expectancy": None,
        "largestWin": None, "largestLoss": None, "mostLossesInARow": None,
        "barsHeld": None, "barsHeldWinners": None, "barsHeldLosers": None,
        "averageMae": None, "averageMfe": None, "averageReturn": None, "averageDays": None,
    }


def _side_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [r for r in rows if r["exit"] is not None and r["pnl"] is not None]
    if not closed:
        return _empty_side_summary()
    pnls = [float(r["pnl"]) for r in closed]
    sh = M.closed_trades(pnls)
    avg_win, avg_loss = sh["averageWin"], sh["averageLoss"]
    payoff = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss is not None and avg_loss < 0.0) else None
    winners = [r for r in closed if float(r["pnl"]) > 0.0]
    losers = [r for r in closed if float(r["pnl"]) < 0.0]
    best_win = max(winners, key=lambda r: float(r["pnl"])) if winners else None
    worst_loss = min(losers, key=lambda r: float(r["pnl"])) if losers else None
    return {
        "trades": len(closed),
        "pnl": _r(sum(pnls)),
        "winRate": _r(sh["winRate"], 4),
        "profitFactor": _r(sh["profitFactor"]),
        "payoff": _r(payoff, 3),
        "averageWin": _r(avg_win, 4),
        "averageLoss": _r(avg_loss, 4),
        "expectancy": _r(sum(pnls) / len(closed), 4),
        "largestWin": {"pnl": _r(float(best_win["pnl"]), 4), "trade": int(best_win["id"])} if best_win is not None else None,
        "largestLoss": {"pnl": _r(float(worst_loss["pnl"]), 4), "trade": int(worst_loss["id"])} if worst_loss is not None else None,
        "mostLossesInARow": int(sh["longestLosing"]),
        "barsHeld": _mean_field(closed, "bars", 2),
        "barsHeldWinners": _mean_field(winners, "bars", 2),
        "barsHeldLosers": _mean_field(losers, "bars", 2),
        "averageMae": _mean_field(closed, "mae", 6),
        "averageMfe": _mean_field(closed, "mfe", 6),
        "averageReturn": _mean_field(closed, "ret"),
        "averageDays": _mean_field(closed, "days", 3),
    }


def _build_exits_summary(closed_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_exit: dict[str, dict[str, Any]] = {}
    for r in closed_rows:
        e = by_exit.setdefault(
            r["exitBy"],
            {"exit": r["exitBy"], "trades": 0, "pnl": 0.0, "wins": 0, "bars": [], "mae": [], "mfe": []},
        )
        e["trades"] += 1
        e["pnl"] += r["pnl"] or 0.0
        e["wins"] += 1 if (r["pnl"] or 0.0) > 0.0 else 0
        e["bars"].append(r["bars"])
        if r["mae"] is not None:
            e["mae"].append(r["mae"])
        if r["mfe"] is not None:
            e["mfe"].append(r["mfe"])
    return [
        {
            "exit": _humanize_exit(e["exit"]),
            "exitKey": e["exit"],
            "trades": e["trades"],
            "pnl": _r(e["pnl"]),
            "winRate": _r(e["wins"] / e["trades"], 4),
            "averageBars": _r(float(np.mean(e["bars"])), 2) if e["bars"] else None,
            "averageMae": _r(float(np.mean(e["mae"]))) if e["mae"] else None,
            "averageMfe": _r(float(np.mean(e["mfe"]))) if e["mfe"] else None,
        }
        for e in by_exit.values()
    ]


def _build_entry_tags_summary(closed_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_tag: dict[str, dict[str, Any]] = {}
    for r in closed_rows:
        raw_tag = str(r.get("entryTag") or "").strip()
        key = raw_tag or "(untagged)"
        bucket = by_tag.setdefault(
            key,
            {"tag": key, "trades": 0, "pnl": 0.0, "wins": 0, "bars": [], "mae": [], "mfe": []},
        )
        bucket["trades"] += 1
        pnl = float(r.get("pnl") or 0.0)
        bucket["pnl"] += pnl
        if pnl > 0.0:
            bucket["wins"] += 1
        if r.get("bars") is not None:
            bucket["bars"].append(float(r["bars"]))
        if r.get("mae") is not None:
            bucket["mae"].append(float(r["mae"]))
        if r.get("mfe") is not None:
            bucket["mfe"].append(float(r["mfe"]))
    return [
        {
            "tag": b["tag"],
            "trades": b["trades"],
            "pnl": _r(b["pnl"]),
            "winRate": _r(b["wins"] / b["trades"], 4),
            "averageBars": _r(float(np.mean(b["bars"])), 2) if b["bars"] else None,
            "averageMae": _r(float(np.mean(b["mae"]))) if b["mae"] else None,
            "averageMfe": _r(float(np.mean(b["mfe"]))) if b["mfe"] else None,
        }
        for b in sorted(by_tag.values(), key=lambda x: (-x["trades"], x["tag"]))
    ]


def _finalize_sectors_and_instruments_dicts(
    by_inst: dict[str, dict[str, Any]],
    by_sec: dict[str | None, dict[str, Any]],
    *,
    currency: str,
    bankruptcy_deficit: float,
    account_costs: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    inst_rows = sorted(by_inst.values(), key=lambda x: -x["pnl"])
    for row in inst_rows:
        row["winRate"] = _r(row["wins"] / row["trades"], 4) if row["trades"] else None
        total_costs = sum(row[k] or 0.0 for k in ("fees", "tax", "spread", "impact", "funding", "swap", "borrow"))
        for k in ("pnl", "fees", "tax", "spread", "impact", "funding", "swap", "borrow"):
            row[k] = _r(row[k], 4)
        row["costs"] = _r(total_costs, 4)
        row["gross"] = _r((row["pnl"] or 0.0) + total_costs, 4)
        row.pop("wins", None)

    for sec in by_sec.values():
        sec["gross"] = sec["net"] + sec["costs"]
        sec["names"] = len(sec["names"])
    account = {"marginInterest": account_costs, "bankruptcyDeficit": bankruptcy_deficit}
    sec_sectors = {
        "account": account,
        "sectors": sorted(
            ({**v, "net": _r(v["net"], 4), "gross": _r(v["gross"], 4), "costs": _r(v["costs"], 4)} for v in by_sec.values()),
            key=lambda x: -x["net"],
        ),
        "mostMade": [r for r in inst_rows if (r["pnl"] or 0.0) > 0.0][:10],
        "mostLost": sorted((r for r in inst_rows if (r["pnl"] or 0.0) < 0.0), key=lambda x: x["pnl"])[:10],
    }
    sec_instruments = {"currency": currency, "rows": inst_rows, "account": account}
    return sec_sectors, sec_instruments


def _build_sectors_and_instruments(
    result: RunResult,
    data: MarketData,
    trade_rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    by_inst: dict[str, dict[str, Any]] = {}
    by_sec: dict[str | None, dict[str, Any]] = {}
    for tr, r in zip(result.trades, trade_rows, strict=True):
        sym = tr.symbol
        sp = data.specs[tr.symbol_idx]
        sector = data.industry[tr.entry_bar, tr.symbol_idx] if data.industry is not None else sp.sector
        if pd.isna(sector) or not sector or sector == "Unknown":
            sector = None
        sec = by_sec.setdefault(sector, {"sector": sector, "net": 0.0, "costs": 0.0, "names": set()})
        sec["names"].add(sym)
        sec["net"] += tr.pnl
        sec["costs"] += tr.fees + tr.tax + tr.spread + tr.impact + tr.funding + tr.swap + tr.borrow
        entry = by_inst.setdefault(sym, {
            "instrument": sym, "instrumentId": r["instrumentId"], "sector": sector,
            "trades": 0, "pnl": 0.0, "fees": 0.0, "tax": 0.0, "spread": 0.0,
            "impact": 0.0, "funding": 0.0, "swap": 0.0, "borrow": 0.0, "wins": 0,
        })
        if entry["sector"] != sector:
            entry["sector"] = None
        entry["trades"] += 1
        for k in ("pnl", "fees", "tax", "spread", "impact", "funding", "swap", "borrow"):
            entry[k] += r[k] or 0.0
        if (r["pnl"] or 0.0) > 0.0:
            entry["wins"] += 1

    account_costs = -sum(row.amount for row in result.ledger if row.kind == "margin_interest")
    return _finalize_sectors_and_instruments_dicts(
        by_inst,
        by_sec,
        currency=result.currency,
        bankruptcy_deficit=result.bankruptcy_deficit,
        account_costs=account_costs,
    )


def _build_style_section(
    against: dict[str, Any],
    bench_ret: pd.Series | None,
    bench_lbl: str,
    ann: int,
) -> dict[str, Any]:
    beta_val = against.get("beta")
    alpha_val = against.get("alpha")
    if bench_ret is not None and beta_val is not None:
        bench_ann = float(bench_ret.mean()) * ann
        return {
            "version": "Benchmark Regression Exposure v1",
            "label": t("Benchmark regression exposure"),
            "benchmarkLabel": bench_lbl,
            "exposures": [
                {
                    "style": f"Benchmark regression exposure ({bench_lbl})",
                    "exposure": beta_val,
                    "contribution": _r(beta_val * bench_ann),
                }
            ],
            "specific": alpha_val,
        }
    return {
        "version": "Benchmark Regression Exposure v1",
        "label": t("Benchmark regression exposure"),
        "benchmarkLabel": bench_lbl,
        "exposures": [],
        "specific": None,
    }


def _zero_clean(value: float | None) -> float | None:
    if value is None:
        return None
    return 0.0 if value == 0.0 else value


def _cost_breakdown_rows(c: dict[str, Any], report_projection: dict[str, Any], init_cap: float) -> list[dict[str, Any]]:
    items: list[tuple[str, float]] = [
        ("Gross P&L", float(c["gross"] or 0.0)),
        ("Fees", -(c["fees"] or 0.0)),
    ]
    if report_projection["hasTax"] or c.get("tax"):
        items.append(("Tax", -(c.get("tax") or 0.0)))
    items.extend([("Spread", -(c["spread"] or 0.0)), ("Impact", -(c["impact"] or 0.0))])
    if report_projection["hasBorrow"] or c.get("borrow"):
        items.append(("Borrow", -(c["borrow"] or 0.0)))
    if c.get("fundingIncluded") or c.get("funding"):
        items.append(("Funding", -(c["funding"] or 0.0)))
    if c.get("swapIncluded") or c.get("swap"):
        items.append(("Swap", -(c.get("swap") or 0.0)))
    items.append(("Net P&L", float(c["net"] or 0.0)))

    gross_v = float(c["gross"] or 0.0)
    gross_ok = abs(gross_v) >= max(1e-6, abs(init_cap) * 1e-9)
    rows: list[dict[str, Any]] = []
    for name, val in items:
        is_total = name in ("Gross P&L", "Net P&L")
        rows.append({
            "name": name,
            "amount": _zero_clean(_r(val, 4)),
            "shareOfGross": _zero_clean(_r(-val / gross_v)) if (gross_ok and not is_total) else None,
            "shareOfCapital": _zero_clean(_r(val / init_cap) if is_total else _r(-val / init_cap)) if init_cap else None,
        })
    return rows


def _build_costs_section(
    result: RunResult,
    data: MarketData,
    config: EngineConfig,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from .. import capabilities as CAP

    c = result.costs
    report_projection = CAP.report_projection_for_markets(
        [sp.market for sp in data.specs],
        currencies=[sp.currency for sp in data.specs],
        has_contract_multiplier=any(abs(sp.contract_multiplier - 1.0) > 1e-12 for sp in data.specs),
        has_shorting=config.shorting == "allowed",
        has_margin=any(sp.leverage > 1.0 for sp in data.specs) or config.shorting == "allowed",
    )
    sec_costs = {
        "currency": result.currency,
        "breakdown": _cost_breakdown_rows(c, report_projection, result.initial_capital or 0.0),
        "incomplete": c.get("incomplete") or [],
        "shortBorrow": _r(c.get("shortBorrow", 0.0), 4),
        "marginInterest": _r(c.get("marginInterest", 0.0), 4),
    }
    return sec_costs, report_projection


def _build_crisis_section(
    data: MarketData,
    daily_index: pd.DatetimeIndex,
    returns: pd.Series,
    bench_ret: pd.Series | None,
) -> dict[str, Any]:
    bucket = crisis_bucket_for_markets([sp.market for sp in data.specs])
    crisis_rows = []
    if len(daily_index):
        first_d, last_d = daily_index[0], daily_index[-1]
        for cname, cstart, cend in CRISES[bucket]:
            b_ts, e_ts = pd.Timestamp(cstart, tz="UTC"), pd.Timestamp(cend, tz="UTC")
            if e_ts < first_d or b_ts > last_d:
                crisis_rows.append({"name": cname, "from": cstart, "to": cend, "covered": False})
                continue
            inside = returns[(returns.index >= b_ts) & (returns.index <= e_ts)]
            if len(inside) == 0:
                crisis_rows.append({"name": cname, "from": cstart, "to": cend, "covered": False})
                continue
            path = np.cumprod(1.0 + np.asarray(inside, dtype=np.float64))
            b_in = bench_ret[(bench_ret.index >= b_ts) & (bench_ret.index <= e_ts)] if bench_ret is not None else None
            crisis_rows.append({
                "name": cname,
                "from": cstart,
                "to": cend,
                "covered": True,
                "return": _r(float(path[-1] - 1.0)),
                "benchmark": _r(float(np.prod(1.0 + np.asarray(b_in, dtype=np.float64)) - 1.0)) if b_in is not None and len(b_in) else None,
                "maxDrawdown": _r(float(M.drawdown_path(path, 1.0).min())),
                "partial": bool(b_ts < first_d or e_ts > last_d),
            })
    return {"periods": crisis_rows}


def _cfd_point_size(sp: Any) -> float:
    pt = float(getattr(sp, "cfd_point", 0.0) or 0.0)
    return pt if pt > 0.0 else float(getattr(sp, "price_tick", 0.0) or 0.0)


def _resolved_half_spread_abs(sp: Any) -> float:
    if sp.half_spread_abs is not None and math.isfinite(float(sp.half_spread_abs)) and float(sp.half_spread_abs) >= 0.0:
        return float(sp.half_spread_abs)
    pt = _cfd_point_size(sp)
    if sp.market == "MT5_CFD" and sp.cfd_spread_points and pt > 0.0:
        return float(sp.cfd_spread_points) * pt / 2.0
    return 0.0


def _effective_cfd_spread_points(sp: Any) -> float:
    """Return broker spread points only when active (not overridden by an explicit ``half_spread_abs``)."""
    if sp.market != "MT5_CFD" or not sp.cfd_spread_points:
        return 0.0
    if sp.half_spread_abs is None:
        return float(sp.cfd_spread_points)
    pt = _cfd_point_size(sp)
    if pt <= 0.0:
        return 0.0
    broker_half = 0.5 * float(sp.cfd_spread_points) * pt
    if abs(float(sp.half_spread_abs) - broker_half) <= max(1e-12, 1e-9 * abs(broker_half)):
        return float(sp.cfd_spread_points)
    return 0.0


def _build_settings_section(
    result: RunResult,
    data: MarketData,
    config: EngineConfig,
    *,
    ann: int,
    freeze_id: str | None,
    until_latest: bool,
    resolved_until: str | None,
    settings: dict[str, Any] | None,
    spec_footnotes: list[dict[str, Any]] | None = None,
    fundamentals_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    uses_real_quotes = config.event_mode == "quotes" or (
        config.event_mode == "bars" and config.intrabar == "tick" and config.tick_kind != "trades"
    )
    spread_mode = "real_bid_ask" if uses_real_quotes else "synthetic_fixed"
    return {
        "freezeId": freeze_id,
        "untilLatest": until_latest,
        "resolvedUntil": resolved_until,
        "capital": result.initial_capital,
        "currency": result.currency,
        "fill": config.fill_mode,
        "shorting": config.shorting,
        "maxPosition": config.max_position,
        "eventMode": config.event_mode,
        "intrabar": config.intrabar,
        "magnifierTimeframe": config.magnifier_timeframe,
        "tickKind": config.tick_kind,
        "positionMode": config.position_mode,
        "hedgedMarginMode": {"default": "larger_leg", "gross": "both_legs"}.get(
            config.hedged_margin_mode, config.hedged_margin_mode,
        ),
        "latencyMs": config.latency_ms,
        "ticksProcessed": int(getattr(result, "ticks_processed", 0) or 0),
        "spreadMode": spread_mode,
        "annualization": ann,
        "params": dict(config.params),
        "settings": dict(settings or {}),
        "specFootnotes": list(spec_footnotes or ()),
        **({"fundamentalsMeta": fundamentals_meta} if fundamentals_meta else {}),
        "instruments": [
            {
                "symbol": sp.symbol,
                "instrumentId": sp.instrument_id,
                "market": sp.market,
                "assetClass": sp.asset_class,
                "currency": sp.currency,
                "calendarId": sp.calendar_id,
                "commission": {
                    "perShare": sp.commission_per_share,
                    "perLot": sp.commission_per_lot,
                    "minimum": sp.commission_min,
                    "maximumRate": sp.commission_max_rate,
                    "bps": sp.commission_rate * 10_000,
                },
                "makerFee": sp.maker_fee,
                "takerFee": sp.taker_fee,
                "halfSpreadAbs": _resolved_half_spread_abs(sp),
                "halfSpreadBps": sp.half_spread_bps,
                "cfdSpreadPoints": _effective_cfd_spread_points(sp),
                "contractMultiplier": sp.contract_multiplier,
                "minQty": sp.min_qty,
                "qtyStep": sp.qty_step,
                "priceTick": sp.price_tick,
                "leverage": sp.leverage,
                "maintenanceMarginRate": sp.maintenance_margin_rate,
                "liquidationEnabled": sp.liquidation_enabled,
                "timezone": sp.timezone,
                "dayStart": sp.day_start,
            }
            for sp in data.specs
        ],
    }
