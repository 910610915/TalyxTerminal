"""Pure-Python 14-Section Strategy Report Builder (zero Nautilus, zero Checks, zero Holdout,
zero 5 empty financial stubs; strict amount parsing raising ValueError never 0).

Sections (14 total):
  1. summary       2. equity      3. periods      4. rolling
  5. longShort     6. trades      7. orders       8. account
  9. sectors      10. instruments 11. style      12. costs
 13. crisis       14. settings
"""
from __future__ import annotations

import math
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from .. import figures as F
from .. import metrics as M
from ..i18n import t
from .market_data import MarketData
from .types import EngineConfig, OrderStatus, OrderType, RunResult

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

CRISES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "stocks": (
        ("2018 Q4 sell-off", "2018-10-03", "2018-12-24"),
        ("COVID crash", "2020-02-19", "2020-03-23"),
        ("2022 rate hikes", "2022-01-03", "2022-10-12"),
        ("2023 regional banks", "2023-03-08", "2023-03-17"),
        ("Aug 2024 yen carry unwind", "2024-07-16", "2024-08-05"),
        ("2025 tariff shock", "2025-02-19", "2025-04-08"),
    ),
    "crypto": (
        ("COVID crash", "2020-03-08", "2020-03-13"),
        ("May 2021 crash", "2021-05-10", "2021-05-23"),
        ("LUNA collapse", "2022-05-05", "2022-05-18"),
        ("FTX collapse", "2022-11-06", "2022-11-21"),
        ("Aug 2024 unwind", "2024-08-01", "2024-08-05"),
        ("2025 tariff shock", "2025-01-21", "2025-04-08"),
        ("Oct 2025 deleveraging", "2025-10-06", "2025-11-21"),
    ),
}


def parse_trade_amount(value: Any, *, field_name: str = "amount") -> float:
    """Strictly parse a numeric trade amount; raise ``ValueError`` on corrupt/non-finite inputs (NEVER return 0)."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}: expected finite number, got {value!r}")
    if isinstance(value, (int, float, np.integer, np.floating)):
        num = float(value)
        if not math.isfinite(num):
            raise ValueError(f"Invalid {field_name}: non-finite value {value!r}")
        return num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"Invalid {field_name}: empty string")
        first = text.split()[0]
        try:
            num = float(first)
        except ValueError as exc:
            raise ValueError(f"Failed to parse {field_name} {value!r} as float") from exc
        if not math.isfinite(num):
            raise ValueError(f"Invalid {field_name}: non-finite value {value!r}")
        return num
    raise ValueError(f"Unsupported type for {field_name}: {type(value).__name__}")


def _r(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    fv = float(value)
    return round(fv, digits) if math.isfinite(fv) else None


_CANONICAL_EXITS: frozenset[str] = frozenset({
    "stop",
    "trail",
    "target",
    "channel",
    "signal",
    "liquidation",
    "open at the end",
})


def _humanize_exit(reason: str | None) -> str:
    """Keep canonical exit keys for i18n lookup; humanize custom snake_case/kebab-case exit reasons."""
    raw = str(reason or "").strip()
    if not raw:
        return "signal"
    if raw in _CANONICAL_EXITS:
        return raw
    words = " ".join(raw.replace("_", " ").replace("-", " ").split())
    return words[:1].upper() + words[1:] if words else "signal"


def _resolve_risk_free_summary(
    risk_free_info: dict[str, Any] | None,
    settings: dict[str, Any] | None,
) -> dict[str, Any]:
    if isinstance(risk_free_info, dict) and risk_free_info:
        return risk_free_info
    rf_cfg = ((settings or {}).get("run") or {}).get("riskFree")
    if isinstance(rf_cfg, dict):
        basis = str(rf_cfg.get("basis") or "zero")
        if basis == "fixed":
            pct = float(rf_cfg.get("pct") or 0.0)
            return {"basis": "fixed", "pct": pct, "label": t("{pct}% fixed", pct=f"{pct:g}")}
        if basis == "irx":
            return {"basis": "irx", "label": t("13-week T-bill (^IRX)")}
    return {"basis": "zero", "label": "zero"}  # i18n: ignore


def _build_yearly_figure(period_table: list[dict[str, Any]], bench_lbl: str) -> dict[str, Any]:
    if not period_table:
        return {"key": "strategy.yearly", "unavailable": t("Not enough data in this range")}
    years = [str(row["year"]) for row in period_table]
    run_pct = [row["total"] * 100.0 if row.get("total") is not None else None for row in period_table]
    has_bench = any(row.get("benchmark") is not None for row in period_table)
    if has_bench:
        bench_pct = [row["benchmark"] * 100.0 if row.get("benchmark") is not None else None for row in period_table]
        traces = [
            F.trace("bar", "main", "run", x=years, y=F.nums(run_pct, 2), name="This run"),
            F.trace("bar", "benchmark", "benchmark", x=years, y=F.nums(bench_pct, 2), name=bench_lbl),
        ]
        fig = F.figure("strategy.yearly", traces, barmode="group", xaxis={"type": "category"}, yaxis={"ticksuffix": "%"})
    else:
        traces = [F.trace("bar", "updown", "run", x=years, y=F.nums(run_pct, 2), name="This run")]
        fig = F.figure("strategy.yearly", traces, xaxis={"type": "category"}, yaxis={"ticksuffix": "%"})
    return F.read_out(fig)


def _build_exposure_figures(
    result: RunResult,
    data: MarketData,
    x_iso: list[str],
    eq_vals: np.ndarray,
    ann: int,
    stats: dict[str, Any],
    bench_level: pd.Series | None,
    bench_lbl: str,
    *,
    trade_from_bar: int = 0,
) -> dict[str, Any]:
    n_days = len(x_iso)
    if n_days == 0:
        unavail = t("Not enough data in this range")
        out: dict[str, Any] = {
            "exposure": {"key": "strategy.exposure", "unavailable": unavail},
            "turnover": {"key": "strategy.turnover", "unavailable": unavail},
        }
        if data.n_symbols > 1:
            out["legs"] = {"key": "strategy.legs", "unavailable": unavail}
        return out

    gross = (
        np.asarray(result.gross_exposure, dtype=np.float64)
        if result.gross_exposure is not None and len(result.gross_exposure) == n_days
        else np.zeros(n_days, dtype=np.float64)
    )
    net = (
        np.asarray(result.net_exposure, dtype=np.float64)
        if result.net_exposure is not None and len(result.net_exposure) == n_days
        else np.zeros(n_days, dtype=np.float64)
    )
    exposure_fig = F.read_out(
        F.figure(
            "strategy.exposure",
            [
                F.line(x_iso, F.nums(gross, 4), "main", "gross", "Gross"),
                F.line(x_iso, F.nums(net, 4), "benchmark", "net", "Net"),
            ],
            yaxis={"tickformat": ".0%"},
        )
    )

    # Daily traded notional mapped onto session days -> rolling annualized one-way turnover
    daily_traded = np.zeros(n_days, dtype=np.float64)
    sess_to_day: dict[int, int] = {}
    if result.daily_session_ids is not None and len(result.daily_session_ids) == n_days:
        sess_to_day = {int(ord_val): idx for idx, ord_val in enumerate(result.daily_session_ids.tolist())}
    for f in result.fills:
        if 0 <= f.bar_idx < data.n_bars and sess_to_day:
            d_idx = sess_to_day.get(int(data.daily_day_ids[f.bar_idx]))
        else:
            d_idx = None
        if d_idx is None:
            d_idx = min(n_days - 1, max(0, f.bar_idx))
        mult = data.specs[f.symbol_idx].contract_multiplier if 0 <= f.symbol_idx < data.n_symbols else 1.0
        fx = (
            float(data.fx_rates[f.bar_idx, f.symbol_idx])
            if data.fx_rates is not None and 0 <= f.bar_idx < data.n_bars and 0 <= f.symbol_idx < data.n_symbols
            else 1.0
        )
        if not math.isfinite(fx) or fx <= 0.0:
            fx = 1.0
        daily_traded[d_idx] += abs(float(f.qty) * mult * float(f.price) * fx)

    with np.errstate(divide="ignore", invalid="ignore"):
        daily_turn = np.where(eq_vals > 0.0, (daily_traded / 2.0 / eq_vals) * float(ann), 0.0)
    win = min(20, max(1, n_days))
    roll_turn = pd.Series(daily_turn).rolling(win, min_periods=1).mean().to_numpy(dtype=np.float64)
    turn_traces: list[dict[str, Any]] = [F.line(x_iso, F.nums(roll_turn, 3), "main", "turnover", "Turnover")]
    avg_turn = stats.get("turnover")
    if avg_turn is not None and math.isfinite(float(avg_turn)) and n_days >= 2:
        turn_traces.append(F.reference([x_iso[0], x_iso[-1]], [round(float(avg_turn), 3), round(float(avg_turn), 3)], "average", "Average"))
    turnover_fig = F.read_out(F.figure("strategy.turnover", turn_traces, yaxis={"ticksuffix": "×"}))

    figs: dict[str, Any] = {"exposure": exposure_fig, "turnover": turnover_fig}

    if data.n_symbols > 1:
        if n_days >= 2 and result.holdings_daily is not None and result.holdings_daily.shape == (n_days, data.n_symbols) and data.n_bars > 0:
            ends = data.session_ends.copy()
            ends[:max(0, int(trade_from_bar))] = False
            raw_c = data.raw_close[ends]
            bwd_c = data.bwd_close[ends]
            fx_d = data.fx_rates[ends] if data.fx_rates is not None else None
            if len(raw_c) != n_days and result.daily_session_ids is not None and len(result.daily_session_ids) == n_days:
                end_indices = np.flatnonzero(ends)
                day_to_bar = {int(data.daily_day_ids[b]): int(b) for b in end_indices}
                matched_bars = [day_to_bar.get(int(o)) for o in result.daily_session_ids.tolist()]
                if all(b is not None for b in matched_bars):
                    idx_arr = np.asarray(matched_bars, dtype=np.int64)
                    raw_c = data.raw_close[idx_arr]
                    bwd_c = data.bwd_close[idx_arr]
                    fx_d = data.fx_rates[idx_arr] if data.fx_rates is not None else None
            if len(raw_c) == n_days:
                mults = np.array([sp.contract_multiplier for sp in data.specs], dtype=np.float64)
                long_ret = np.zeros(n_days, dtype=np.float64)
                short_ret = np.zeros(n_days, dtype=np.float64)
                has_short = False
                for d in range(1, n_days):
                    prev_qty = result.holdings_daily[d - 1]
                    prev_px = raw_c[d - 1]
                    prev_bwd = bwd_c[d - 1]
                    cur_bwd = bwd_c[d]
                    prev_fx = fx_d[d - 1] if fx_d is not None else np.ones(data.n_symbols, dtype=np.float64)
                    cur_fx = fx_d[d] if fx_d is not None else prev_fx
                    valid = (
                        np.isfinite(prev_px) & (prev_px > 0.0)
                        & np.isfinite(prev_bwd) & (prev_bwd > 0.0) & np.isfinite(cur_bwd)
                        & np.isfinite(prev_fx) & (prev_fx > 0.0)
                        & np.isfinite(cur_fx) & (cur_fx > 0.0)
                    )
                    if not valid.any():
                        continue
                    s_ret = np.zeros(data.n_symbols, dtype=np.float64)
                    s_ret[valid] = (cur_bwd[valid] * cur_fx[valid]) / (prev_bwd[valid] * prev_fx[valid]) - 1.0
                    long_mv = np.where(valid & (prev_qty > 0.0), prev_qty * mults * prev_px * prev_fx, 0.0)
                    short_mv = np.where(valid & (prev_qty < 0.0), -prev_qty * mults * prev_px * prev_fx, 0.0)
                    l_tot = float(long_mv.sum())
                    s_tot = float(short_mv.sum())
                    if l_tot > 0.0:
                        long_ret[d] = float((long_mv * s_ret).sum()) / l_tot
                    if s_tot > 0.0:
                        has_short = True
                        short_ret[d] = float((short_mv * (-s_ret)).sum()) / s_tot
                long_cum = np.cumprod(1.0 + long_ret) - 1.0
                leg_traces = [F.line(x_iso, F.nums(long_cum, 6), "updown", "long", "Long leg", side="up")]
                if has_short:
                    short_cum = np.cumprod(1.0 + short_ret) - 1.0
                    leg_traces.append(F.line(x_iso, F.nums(short_cum, 6), "updown", "short", "Short leg", side="down"))
                if bench_level is not None and len(bench_level) == n_days:
                    leg_traces.append(F.line(x_iso, F.nums(bench_level.to_numpy() - 1.0, 6), "benchmark", "benchmark", bench_lbl))
                figs["legs"] = F.read_out(F.figure("strategy.legs", leg_traces, yaxis={"tickformat": ".0%"}))
            else:
                figs["legs"] = {"key": "strategy.legs", "unavailable": t("Not enough data in this range")}
        else:
            figs["legs"] = {"key": "strategy.legs", "unavailable": t("Not enough data in this range")}
    return figs


def _build_trade_figures(closed_rows: list[dict[str, Any]]) -> dict[str, Any]:
    no_trades = t("No closed trades")

    # 1. Return per trade histogram (pre-binned bars with 0% boundary so wins/losses color by role)
    rets_pct = [float(r["ret"]) * 100.0 for r in closed_rows if r.get("ret") is not None and math.isfinite(float(r["ret"]))]
    if not rets_pct:
        fig_returns: dict[str, Any] = {"key": "strategy.tradeReturns", "unavailable": no_trades}
    else:
        lo, hi = min(rets_pct), max(rets_pct)
        if abs(hi - lo) < 1e-12:
            side = "up" if lo >= 0.0 else "down"
            lbl = "Wins" if lo >= 0.0 else "Losses"
            ret_traces = [F.trace("bar", "updown", side, side=side, x=[round(lo, 2)], y=[len(rets_pct)], name=lbl)]
        else:
            n_bins = max(5, min(20, int(round(math.sqrt(len(rets_pct)) * 2.0))))
            step = (hi - lo) / n_bins
            if lo < 0.0 < hi:
                neg_bins = max(1, int(math.ceil(-lo / step)))
                pos_bins = max(1, int(math.ceil(hi / step)))
                edges = np.concatenate((
                    np.linspace(-neg_bins * step, 0.0, neg_bins + 1)[:-1],
                    np.linspace(0.0, pos_bins * step, pos_bins + 1),
                ))
            else:
                edges = np.linspace(lo, hi, n_bins + 1)
            counts, _ = np.histogram(rets_pct, bins=edges)
            centers = 0.5 * (edges[:-1] + edges[1:])
            win_x = [round(float(c), 2) for c, cnt in zip(centers, counts, strict=True) if cnt > 0 and c >= 0.0]
            win_y = [int(cnt) for c, cnt in zip(centers, counts, strict=True) if cnt > 0 and c >= 0.0]
            loss_x = [round(float(c), 2) for c, cnt in zip(centers, counts, strict=True) if cnt > 0 and c < 0.0]
            loss_y = [int(cnt) for c, cnt in zip(centers, counts, strict=True) if cnt > 0 and c < 0.0]
            ret_traces = []
            if loss_x:
                ret_traces.append(F.trace("bar", "updown", "losses", side="down", x=loss_x, y=loss_y, name="Losses"))
            if win_x:
                ret_traces.append(F.trace("bar", "updown", "wins", side="up", x=win_x, y=win_y, name="Wins"))
        fig_returns = F.read_out(
            F.figure("strategy.tradeReturns", ret_traces, barmode="overlay", xaxis={"ticksuffix": "%"})
        )

    # 2. Bars held stacked bar chart (Winners vs Losers)
    held_pairs = [(int(r["bars"]), (r["pnl"] or 0.0) > 0.0) for r in closed_rows if r.get("bars") is not None]
    if not held_pairs:
        fig_held: dict[str, Any] = {"key": "strategy.barsHeld", "unavailable": no_trades}
    else:
        all_b = [b for b, _ in held_pairs]
        distinct = sorted(set(all_b))
        if len(distinct) <= 20:
            win_counts = {b: 0 for b in distinct}
            loss_counts = {b: 0 for b in distinct}
            for b, is_win in held_pairs:
                if is_win:
                    win_counts[b] += 1
                else:
                    loss_counts[b] += 1
            x_bars = distinct
            wy = [win_counts[b] for b in distinct]
            ly = [loss_counts[b] for b in distinct]
        else:
            n_bins = min(15, max(5, int(round(math.sqrt(len(held_pairs)) * 1.5))))
            edges = np.linspace(float(min(all_b)), float(max(all_b)), n_bins + 1)
            win_b = [b for b, is_win in held_pairs if is_win]
            loss_b = [b for b, is_win in held_pairs if not is_win]
            w_hist, _ = np.histogram(win_b, bins=edges) if win_b else (np.zeros(n_bins, dtype=int), edges)
            l_hist, _ = np.histogram(loss_b, bins=edges) if loss_b else (np.zeros(n_bins, dtype=int), edges)
            centers = 0.5 * (edges[:-1] + edges[1:])
            x_bars = [round(float(c), 1) for c in centers]
            wy = [int(v) for v in w_hist.tolist()]
            ly = [int(v) for v in l_hist.tolist()]
        held_traces = []
        if any(wy):
            held_traces.append(F.trace("bar", "updown", "winners", side="up", x=x_bars, y=wy, name="Winners"))
        if any(ly):
            held_traces.append(F.trace("bar", "updown", "losers", side="down", x=x_bars, y=ly, name="Losers"))
        fig_held = F.read_out(F.figure("strategy.barsHeld", held_traces, barmode="stack"))

    # 3 & 4. Adverse / Favourable excursion vs trade return scatter
    def _excursion_fig(field: str, fig_key: str) -> dict[str, Any]:
        pts = [
            r for r in closed_rows
            if r.get(field) is not None and r.get("ret") is not None
            and math.isfinite(float(r[field])) and math.isfinite(float(r["ret"]))
        ]
        if not pts:
            return {"key": fig_key, "unavailable": no_trades}
        wins = [r for r in pts if (r["pnl"] or 0.0) > 0.0]
        losses = [r for r in pts if (r["pnl"] or 0.0) <= 0.0]
        traces: list[dict[str, Any]] = []
        if wins:
            traces.append(
                F.trace(
                    "scatter",
                    "updown",
                    "winners",
                    mode="markers",
                    side="up",
                    name="Winners",
                    x=F.nums([float(r[field]) * 100.0 for r in wins], 2),
                    y=F.nums([float(r["ret"]) * 100.0 for r in wins], 2),
                    text=[f"#{r['id']} {r['instrument']}" for r in wins],
                    customdata=[_humanize_exit(r.get("exitBy")) for r in wins],
                    marker={"size": 6},
                )
            )
        if losses:
            traces.append(
                F.trace(
                    "scatter",
                    "updown",
                    "losers",
                    mode="markers",
                    side="down",
                    name="Losers",
                    x=F.nums([float(r[field]) * 100.0 for r in losses], 2),
                    y=F.nums([float(r["ret"]) * 100.0 for r in losses], 2),
                    text=[f"#{r['id']} {r['instrument']}" for r in losses],
                    customdata=[_humanize_exit(r.get("exitBy")) for r in losses],
                    marker={"size": 6},
                )
            )
        zero_shape = {
            "type": "line",
            "xref": "paper",
            "x0": 0,
            "x1": 1,
            "yref": "y",
            "y0": 0,
            "y1": 0,
            "meta": {"role": "benchmark"},
        }
        return F.read_out(
            F.figure(
                fig_key,
                traces,
                xaxis={"type": "linear", "ticksuffix": "%"},
                yaxis={"ticksuffix": "%"},
                shapes=[zero_shape],
            )
        )

    return {
        "returns": fig_returns,
        "held": fig_held,
        "mae": _excursion_fig("mae", "strategy.mae"),
        "mfe": _excursion_fig("mfe", "strategy.mfe"),
    }


def _build_account_figure(x_iso: list[str], eq_vals: np.ndarray, result: RunResult) -> dict[str, Any]:
    n_days = len(x_iso)
    if n_days == 0:
        return {"key": "strategy.account", "unavailable": t("Not enough data in this range")}
    gross = (
        F.nums(result.gross_exposure, 3)
        if result.gross_exposure is not None and len(result.gross_exposure) == n_days
        else None
    )
    traces: list[dict[str, Any]] = [
        F.line(
            x_iso,
            F.nums(eq_vals, 2),
            "main",
            "equity",
            "Equity",
            **({"customdata": gross} if gross is not None else {}),
        )
    ]
    if result.cash_series is not None and len(result.cash_series) == n_days:
        traces.append(F.line(x_iso, F.nums(result.cash_series, 2), "benchmark", "balance", "Balance"))
    if result.margin_used is not None and len(result.margin_used) == n_days:
        margin_arr = np.asarray(result.margin_used, dtype=np.float64)
        if np.any(margin_arr > 0.0):
            traces.append(F.line(x_iso, F.nums(margin_arr, 2), "watch", "margin", "Margin used"))
    if result.maint_margin is not None and len(result.maint_margin) == n_days:
        maint_arr = np.asarray(result.maint_margin, dtype=np.float64)
        if np.any(maint_arr > 0.0):
            traces.append(F.line(x_iso, F.nums(maint_arr, 2), "attention", "maint", "Maintenance margin"))
    return F.read_out(F.figure("strategy.account", traces, yaxis={"tickformat": ",.0f"}))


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

    if benchmark_prices is not None and len(benchmark_prices) >= 2:
        idx = pd.DatetimeIndex(benchmark_prices.index)
        if idx.tz is None:
            idx = idx.tz_localize("UTC").normalize()
        else:
            idx = idx.tz_convert("UTC").normalize()
        norm_prices = pd.Series(benchmark_prices.to_numpy(dtype=np.float64), index=idx)
        norm_prices = norm_prices[~norm_prices.index.duplicated(keep="last")].sort_index()
        aligned = norm_prices.reindex(norm_prices.index.union(daily_index)).ffill().reindex(daily_index)
        first = aligned.dropna()
        if len(first) == len(aligned) and len(first) and (first > 0).all():
            level = aligned / float(first.iloc[0])
            rets = level.pct_change(fill_method=None).fillna(0.0)
            return rets, level, benchmark_label or "Benchmark"

    if benchmark_mode == "symbol":
        return None, None, benchmark_label
    # Default equal-weight hold of traded symbols on exact PIT backward-adjusted closes
    if data.n_bars == 0 or len(daily_index) == 0:
        return None, None, "No benchmark"
    day_col = data.daily_day_ids
    ends = data.session_ends.copy()
    ends[:max(0, int(trade_from_bar))] = False
    bwd_c = (data.total_return_close if data.total_return_close is not None else data.bwd_close)[ends]
    if data.fx_rates is not None:
        bwd_c = bwd_c * data.fx_rates[ends]
    # Normalize each symbol to its first finite value on the exact daily_index (handles WF OOS subsets cleanly).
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
                raw_ser = raw_ser[~raw_ser.index.duplicated(keep="last")]
            col = raw_ser.reindex(daily_index).to_numpy(dtype=np.float64)
        fin = np.flatnonzero(np.isfinite(col) & (col > 0.0))
        if len(fin):
            first_v = float(col[fin[0]])
            # Each symbol receives one fixed sleeve. Capital waits as cash until the first quote.
            s_ser = pd.Series(col / first_v, index=daily_index).ffill().fillna(1.0)
            levels.append(s_ser)
    if not levels:
        return None, None, "No benchmark"
    level = pd.concat(levels, axis=1).mean(axis=1)
    rets = level.pct_change(fill_method=None).fillna(0.0)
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
    rf_per_bar: float = 0.0,
) -> dict[str, Any]:
    if returns is None or len(returns) == 0:
        return {}
    vals = returns.to_numpy(dtype=np.float64)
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
    var95, cvar95 = M.value_at_risk(vals, 0.95)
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
) -> dict[str, Any]:
    """Build complete 14-section report + tabular data frames from a ``ClockEngine`` ``RunResult``."""
    ann = int(result.annualization)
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
        data,
        daily_index,
        benchmark_prices,
        benchmark_label,
        benchmark_mode=eff_bench_mode,
        trade_from_bar=config.trade_from_bar,
    )
    bench_eq_points = (
        [[t_ms, _r(float(v * result.initial_capital), 4)] for t_ms, v in zip(daily_times_ms, bench_level.to_numpy(), strict=True)]
        if bench_level is not None
        else []
    )

    # Validate trade amounts strictly (C11: malformed amount raises ValueError, NEVER 0)
    trade_rows: list[dict[str, Any]] = []
    for tr in result.trades:
        pnl_val = parse_trade_amount(tr.pnl, field_name="trade.pnl")
        qty_val = parse_trade_amount(tr.qty, field_name="trade.qty")
        entry_px_val = parse_trade_amount(tr.entry_price, field_name="trade.entry_price")
        exit_px_val = parse_trade_amount(tr.exit_price, field_name="trade.exit_price") if tr.exit_price is not None else None
        def _bar_open_ms(bar_i: int, sym_i: int) -> int:
            if data.bar_open_times_ns is not None:
                v = int(data.bar_open_times_ns[bar_i, sym_i])
                if v > 0:
                    return v // 1_000_000
            return int(data.open_times_ns[bar_i]) // 1_000_000

        trade_rows.append({
            "id": tr.trade_id,
            "instrument": tr.symbol,
            "instrumentId": tr.instrument_id,
            "side": tr.side,
            "entry": tr.entry_time_ns // 1_000_000,
            "entryBarTime": _bar_open_ms(tr.entry_bar, tr.symbol_idx),
            "exitBarTime": _bar_open_ms(tr.exit_bar, tr.symbol_idx) if tr.exit_bar is not None else None,
            "exit": (tr.exit_time_ns // 1_000_000) if tr.exit_time_ns is not None else None,
            "entryPrice": _r(entry_px_val, 10),
            "exitPrice": _r(exit_px_val, 10) if exit_px_val is not None else None,
            "markPrice": _r(tr.mark_price, 10),
            "exitBy": tr.exit_by,
            "qty": _r(qty_val, 10),
            "pnl": _r(pnl_val, 6),
            "ret": _r(tr.ret, 6),
            "fees": _r(tr.fees, 6),
            "tax": _r(tr.tax, 6),
            "spread": _r(tr.spread, 6),
            "impact": _r(tr.impact, 6),
            "funding": _r(tr.funding, 6),
            "swap": _r(tr.swap, 6),
            "borrow": _r(tr.borrow, 6),
            "dividends": _r(tr.dividends, 6),
            "cashInLieu": _r(tr.cash_in_lieu, 6),
            "mae": _r(tr.mae, 6),
            "mfe": _r(tr.mfe, 6),
            "bars": tr.bars,
            "days": _r(tr.days, 3),
        })

    order_rows: list[dict[str, Any]] = []
    order_counts: dict[str, int] = {}
    for o in result.orders:
        st_lbl = "Liquidation stop" if o.is_liquidation else OrderStatus.label(o.status)
        order_counts[st_lbl] = order_counts.get(st_lbl, 0) + 1
        order_rows.append({
            "id": o.order_id,
            "time": o.created_time_ns // 1_000_000,
            "filledAt": (o.filled_time_ns // 1_000_000) if o.filled_time_ns else None,
            "instrument": o.symbol,
            "side": "Buy" if o.side == 1 else "Sell",
            "type": OrderType.label(o.order_type),
            "qty": _r(o.qty, 10),
            "filled": _r(o.filled_qty, 10),
            "price": _r(o.avg_fill_price or o.limit_price or o.trigger_price, 10),
            "trigger": _r(o.trigger_price, 10) if o.trigger_price else None,
            "status": st_lbl,
            "reason": o.reason or None,
            "tag": o.tag or None,
        })

    fill_rows = [
        {
            "fillId": f.fill_id,
            "orderId": f.order_id,
            "instrument": f.symbol,
            "instrumentId": data.specs[f.symbol_idx].instrument_id,
            "barIdx": f.bar_idx,
            "barOpenTime": f.bar_open_time_ns // 1_000_000,  # exact bar_open_time for Chart alignment!
            "time": f.fill_time_ns // 1_000_000,
            "side": "buy" if f.side == 1 else "sell",
            "price": _r(f.price, 10),
            "quantity": _r(f.qty, 10),
            "fee": _r(f.fee, 6),
            "tax": _r(f.tax, 6),
            "spread": _r(f.spread_cost, 6),
            "impact": _r(f.impact_cost, 6),
            "tag": f.tag or None,
        }
        for f in result.fills
    ]

    daily_rows = [
        {
            "date": daily_dates[i],
            "time": daily_times_ms[i],
            "closeTime": daily_close_times_ms[i],
            "availableAt": int(result.daily_known_times_ns[i]) // 1_000_000,
            "equity": float(eq_vals[i]),
            "return": float(returns.iloc[i]),
            "drawdown": _r(float(dd_vals[i]), 6),
            "grossExposure": _r(float(result.gross_exposure[i]), 6) if result.gross_exposure is not None else 0.0,
            "netExposure": _r(float(result.net_exposure[i]), 6) if result.net_exposure is not None else 0.0,
            "cash": _r(float(result.cash_series[i]), 6) if result.cash_series is not None else None,
            "marginUsed": _r(float(result.margin_used[i]), 6) if result.margin_used is not None else 0.0,
            "maintMargin": _r(float(result.maint_margin[i]), 6) if result.maint_margin is not None else 0.0,
        }
        for i in range(len(daily_times_ms))
    ]

    rebalance_rows = [
        {
            "at": r["time_ns"] // 1_000_000,
            "barIdx": r["bar_idx"],
            "targets": dict(r.get("targets") or {}),
            "actual": dict(r.get("actual") or {}),
            "unfilled": list(r.get("unfilled") or []),
            "skipped": r.get("skipped"),
            "orderCount": len(r.get("order_ids") or []),
        }
        for r in result.rebalances
    ]

    # ── 14 Report Sections (zero Checks, zero Holdout, zero 5 empty financial stubs) ──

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

    run_ret_rows = _return_stats_table(returns, stats, ann, rf_per_bar=rf_arr)
    bench_ret_rows = _return_stats_table(bench_ret, None, ann, rf_per_bar=rf_arr) if bench_ret is not None else {}

    short_sample = len(returns) < M.RUN_MINIMUM
    short_sample_notice = (
        t(
            "Short sample ({days} daily observations < {minimum}); annualized ratios are computed for reference and carry higher estimation variance.",
            days=len(returns),
            minimum=M.RUN_MINIMUM,
        )
        if short_sample
        else None
    )

    # 1. summary
    sec_summary = {
        "tiles": {k: stats.get(k) for k in ("totalReturn", "cagr", "maxDrawdown", "sharpe", "overBenchmark", "costsAYear", "trades", "winRate")},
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
    }

    # 2. equity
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

    # 3. periods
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

    # 4. rolling
    roll_win = max(20, round(ann / 4))
    if len(returns) > roll_win:
        excess = returns - rf_arr
        roll_sh = (excess.rolling(roll_win).mean() / excess.rolling(roll_win).std(ddof=1)) * math.sqrt(ann)
        roll_vol = returns.rolling(roll_win).std(ddof=1) * math.sqrt(ann)
        roll_beta = None
        if bench_ret is not None:
            roll_beta = returns.rolling(roll_win).cov(bench_ret) / bench_ret.rolling(roll_win).var()
        sec_rolling = {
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

    # 5. longShort
    def _side_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        closed = [r for r in rows if r["exit"] is not None and r["pnl"] is not None]
        if not closed:
            return {
                "trades": 0,
                "pnl": 0.0,
                "winRate": None,
                "profitFactor": None,
                "payoff": None,
                "averageWin": None,
                "averageLoss": None,
                "expectancy": None,
                "largestWin": None,
                "largestLoss": None,
                "mostLossesInARow": None,
                "barsHeld": None,
                "barsHeldWinners": None,
                "barsHeldLosers": None,
                "averageMae": None,
                "averageMfe": None,
                "averageReturn": None,
                "averageDays": None,
            }
        pnls = [float(r["pnl"]) for r in closed]
        sh = M.closed_trades(pnls)
        avg_win = sh["averageWin"]
        avg_loss = sh["averageLoss"]
        payoff = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss is not None and avg_loss < 0.0) else None
        winners = [r for r in closed if float(r["pnl"]) > 0.0]
        losers = [r for r in closed if float(r["pnl"]) < 0.0]
        best_win = max(winners, key=lambda r: float(r["pnl"])) if winners else None
        worst_loss = min(losers, key=lambda r: float(r["pnl"])) if losers else None
        all_bars = [int(r["bars"]) for r in closed if r.get("bars") is not None]
        win_bars = [int(r["bars"]) for r in winners if r.get("bars") is not None]
        loss_bars = [int(r["bars"]) for r in losers if r.get("bars") is not None]
        maes = [float(r["mae"]) for r in closed if r.get("mae") is not None]
        mfes = [float(r["mfe"]) for r in closed if r.get("mfe") is not None]
        rets = [r["ret"] for r in closed if r["ret"] is not None]
        days = [r["days"] for r in closed if r["days"] is not None]
        return {
            "trades": len(closed),
            "pnl": _r(sum(pnls)),
            "winRate": _r(sh["winRate"], 4),
            "profitFactor": _r(sh["profitFactor"], 3),
            "payoff": _r(payoff, 3),
            "averageWin": _r(avg_win, 4),
            "averageLoss": _r(avg_loss, 4),
            "expectancy": _r(sum(pnls) / len(closed), 4),
            "largestWin": {"pnl": _r(float(best_win["pnl"]), 4), "trade": int(best_win["id"])} if best_win is not None else None,
            "largestLoss": {"pnl": _r(float(worst_loss["pnl"]), 4), "trade": int(worst_loss["id"])} if worst_loss is not None else None,
            "mostLossesInARow": int(sh["longestLosing"]),
            "barsHeld": _r(float(np.mean(all_bars)), 2) if all_bars else None,
            "barsHeldWinners": _r(float(np.mean(win_bars)), 2) if win_bars else None,
            "barsHeldLosers": _r(float(np.mean(loss_bars)), 2) if loss_bars else None,
            "averageMae": _r(float(np.mean(maes)), 6) if maes else None,
            "averageMfe": _r(float(np.mean(mfes)), 6) if mfes else None,
            "averageReturn": _r(float(np.mean(rets))) if rets else None,
            "averageDays": _r(float(np.mean(days)), 3) if days else None,
        }

    sec_long_short = {
        "long": _side_summary([r for r in trade_rows if r["side"] == "Long"]),
        "short": _side_summary([r for r in trade_rows if r["side"] == "Short"]),
        "all": _side_summary(trade_rows),
        "exposure": {
            "averageGross": _r(float(np.mean(result.gross_exposure))) if result.gross_exposure is not None and len(result.gross_exposure) else 0.0,
            "averageNet": _r(float(np.mean(result.net_exposure))) if result.net_exposure is not None and len(result.net_exposure) else 0.0,
            "turnoverAYear": stats.get("turnover"),
        },
        "figures": _build_exposure_figures(
            result,
            data,
            x_iso,
            eq_vals,
            ann,
            stats,
            bench_level,
            bench_lbl,
            trade_from_bar=config.trade_from_bar,
        ),
    }

    # 6. trades
    closed_rows = [r for r in trade_rows if r["exit"] is not None]
    by_exit: dict[str, dict[str, Any]] = {}
    for r in closed_rows:
        e = by_exit.setdefault(r["exitBy"], {"exit": r["exitBy"], "trades": 0, "pnl": 0.0, "wins": 0, "bars": [], "mae": [], "mfe": []})
        e["trades"] += 1
        e["pnl"] += r["pnl"] or 0.0
        e["wins"] += 1 if (r["pnl"] or 0.0) > 0.0 else 0
        e["bars"].append(r["bars"])
        if r["mae"] is not None:
            e["mae"].append(r["mae"])
        if r["mfe"] is not None:
            e["mfe"].append(r["mfe"])
    exits_summary = [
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
    sec_trades = {
        "count": len(closed_rows),
        "total": len(trade_rows),
        "openAtEnd": len(trade_rows) - len(closed_rows),
        "split": {
            "all": sec_long_short["all"],
            "long": sec_long_short["long"],
            "short": sec_long_short["short"],
        },
        "byExit": exits_summary,
        "figures": _build_trade_figures(closed_rows),
    }

    # 7. orders
    sec_orders = {"counts": order_counts, "total": len(order_rows)}

    # 8. account
    margin_events = [
        {"time": w.get("timeMs"), "event": w.get("code"), "detail": w.get("message")}
        for w in result.warnings
        if w.get("code") in ("bankrupt", "stale_feed_interest_halted")
    ]
    for r in trade_rows:
        if r["exitBy"] == "liquidation":
            margin_events.append({
                "time": r["exit"],
                "event": "Liquidated",
                "detail": f"{r['side']} {r['qty']} {r['instrument']} @ {r['exitPrice']}",
            })
    sec_account = {
        "currency": result.currency,
        "points": [
            {
                "t": row["time"],
                "equity": row["equity"],
                "balance": row["cash"],
                "marginUsed": row["marginUsed"],
                "marginMaint": row["maintMargin"],
                "leverage": row["grossExposure"],
            }
            for row in daily_rows
        ],
        "marginEvents": margin_events,
        "figures": {"balance": _build_account_figure(x_iso, eq_vals, result)},
    }

    # 9. sectors & 10. instruments
    by_inst: dict[str, dict[str, Any]] = {}
    by_sec = {}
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
            "instrument": sym,
            "instrumentId": r["instrumentId"],
            "sector": sector,
            "trades": 0,
            "pnl": 0.0,
            "fees": 0.0,
            "tax": 0.0,
            "spread": 0.0,
            "impact": 0.0,
            "funding": 0.0,
            "swap": 0.0,
            "borrow": 0.0,
            "wins": 0,
        })
        if entry["sector"] != sector:
            entry["sector"] = None
        entry["trades"] += 1
        entry["pnl"] += r["pnl"] or 0.0
        entry["fees"] += r["fees"] or 0.0
        entry["tax"] += r["tax"] or 0.0
        entry["spread"] += r["spread"] or 0.0
        entry["impact"] += r["impact"] or 0.0
        entry["funding"] += r["funding"] or 0.0
        entry["swap"] += r["swap"] or 0.0
        entry["borrow"] += r["borrow"] or 0.0
        if (r["pnl"] or 0.0) > 0.0:
            entry["wins"] += 1

    inst_rows = sorted(by_inst.values(), key=lambda x: -x["pnl"])
    for row in inst_rows:
        row["winRate"] = _r(row["wins"] / row["trades"], 4) if row["trades"] else None
        total_costs = (
            (row["fees"] or 0.0)
            + (row["tax"] or 0.0)
            + (row["spread"] or 0.0)
            + (row["impact"] or 0.0)
            + (row["funding"] or 0.0)
            + (row["swap"] or 0.0)
            + (row["borrow"] or 0.0)
        )
        row["pnl"] = _r(row["pnl"], 4)
        row["fees"] = _r(row["fees"], 4)
        row["tax"] = _r(row["tax"], 4)
        row["spread"] = _r(row["spread"], 4)
        row["impact"] = _r(row["impact"], 4)
        row["funding"] = _r(row["funding"], 4)
        row["swap"] = _r(row["swap"], 4)
        row["borrow"] = _r(row["borrow"], 4)
        row["costs"] = _r(total_costs, 4)
        row["gross"] = _r((row["pnl"] or 0.0) + total_costs, 4)
        row.pop("wins", None)

    for sec in by_sec.values():
        sec["gross"] = sec["net"] + sec["costs"]
        sec["names"] = len(sec["names"])
    account_costs = -sum(row.amount for row in result.ledger if row.kind == "margin_interest")
    account = {"marginInterest": account_costs, "bankruptcyDeficit": result.bankruptcy_deficit}
    sec_sectors = {
        "account": account,
        "sectors": sorted(
            ({**v, "net": _r(v["net"], 4), "gross": _r(v["gross"], 4), "costs": _r(v["costs"], 4)} for v in by_sec.values()),
            key=lambda x: -x["net"],
        ),
        "mostMade": [r for r in inst_rows if (r["pnl"] or 0.0) > 0.0][:10],
        "mostLost": sorted((r for r in inst_rows if (r["pnl"] or 0.0) < 0.0), key=lambda x: x["pnl"])[:10],
    }
    sec_instruments = {"currency": result.currency, "rows": inst_rows, "account": account}

    # 11. style — Benchmark regression exposure ONLY (NO 5 empty financial stubs.)
    beta_val = against.get("beta")
    alpha_val = against.get("alpha")
    if bench_ret is not None and beta_val is not None:
        bench_ann = float(bench_ret.mean()) * ann
        sec_style = {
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
    else:
        sec_style = {
            "version": "Benchmark Regression Exposure v1",
            "label": t("Benchmark regression exposure"),
            "benchmarkLabel": bench_lbl,
            "exposures": [],
            "specific": None,
        }

    # 12. costs
    from .. import capabilities as CAP

    c = result.costs
    report_projection = CAP.report_projection_for_markets(
        [sp.market for sp in data.specs],
        currencies=[sp.currency for sp in data.specs],
        has_contract_multiplier=any(abs(sp.contract_multiplier - 1.0) > 1e-12 for sp in data.specs),
        has_shorting=config.shorting == "allowed",
        has_margin=any(sp.leverage > 1.0 for sp in data.specs) or config.shorting == "allowed",
    )
    breakdown_items = [
        ("Gross P&L", c["gross"]),
        ("Fees", -(c["fees"] or 0.0)),
        *([("Tax", -(c.get("tax") or 0.0))] if report_projection["hasTax"] or c.get("tax") else []),
        ("Spread", -(c["spread"] or 0.0)),
        ("Impact", -(c["impact"] or 0.0)),
        *([("Borrow", -(c["borrow"] or 0.0))] if report_projection["hasBorrow"] or c.get("borrow") else []),
        *([("Funding", -(c["funding"] or 0.0))] if c.get("fundingIncluded") or c.get("funding") else []),
        *([("Swap", -(c.get("swap") or 0.0))] if c.get("swapIncluded") or c.get("swap") else []),
        ("Net P&L", c["net"]),
    ]
    gross_v = c["gross"] or 0.0
    init_cap = result.initial_capital or 0.0
    sec_costs = {
        "currency": result.currency,
        "breakdown": [
            {
                "name": name,
                "amount": _r(val, 4),
                "shareOfGross": _r(-val / gross_v) if gross_v and name not in ("Gross P&L", "Net P&L") else None,
                "shareOfCapital": (
                    _r(val / init_cap)
                    if init_cap and name in ("Gross P&L", "Net P&L")
                    else (_r(-val / init_cap) if init_cap else None)
                ),
            }
            for name, val in breakdown_items
        ],
        "incomplete": c.get("incomplete") or [],
        "shortBorrow": _r(c.get("shortBorrow", 0.0), 4),
        "marginInterest": _r(c.get("marginInterest", 0.0), 4),
    }

    # 13. crisis
    is_crypto = data.specs[0].market in ("CRYPTO_SPOT", "CRYPTO_PERP")
    crisis_rows = []
    if len(daily_index):
        first_d, last_d = daily_index[0], daily_index[-1]
        for cname, cstart, cend in CRISES["crypto" if is_crypto else "stocks"]:
            b_ts, e_ts = pd.Timestamp(cstart, tz="UTC"), pd.Timestamp(cend, tz="UTC")
            if e_ts < first_d or b_ts > last_d:
                crisis_rows.append({"name": cname, "from": cstart, "to": cend, "covered": False})
                continue
            inside = returns[(returns.index >= b_ts) & (returns.index <= e_ts)]
            if len(inside) == 0:
                crisis_rows.append({"name": cname, "from": cstart, "to": cend, "covered": False})
                continue
            path = np.cumprod(1.0 + inside.to_numpy())
            b_in = bench_ret[(bench_ret.index >= b_ts) & (bench_ret.index <= e_ts)] if bench_ret is not None else None
            crisis_rows.append({
                "name": cname,
                "from": cstart,
                "to": cend,
                "covered": True,
                "return": _r(float(path[-1] - 1.0)),
                "benchmark": _r(float(np.prod(1.0 + b_in.to_numpy()) - 1.0)) if b_in is not None and len(b_in) else None,
                "maxDrawdown": _r(float(M.drawdown_path(path, 1.0).min())),
                "partial": bool(b_ts < first_d or e_ts > last_d),
            })
    sec_crisis = {"periods": crisis_rows}

    # 14. settings
    sec_settings = {
        "freezeId": freeze_id,
        "untilLatest": until_latest,
        "resolvedUntil": resolved_until,
        "capital": result.initial_capital,
        "currency": result.currency,
        "fill": config.fill_mode,
        "shorting": config.shorting,
        "maxPosition": config.max_position,
        "annualization": ann,
        "params": dict(config.params),
        "settings": dict(settings or {}),
        "instruments": [
            {
                "symbol": sp.symbol,
                "instrumentId": sp.instrument_id,
                "market": sp.market,
                "assetClass": sp.asset_class,
                "currency": sp.currency,
                "calendarId": sp.calendar_id,
                "commission": {"perShare": sp.commission_per_share, "minimum": sp.commission_min,
                               "maximumRate": sp.commission_max_rate, "bps": sp.commission_rate * 10_000},
                "halfSpreadAbs": sp.half_spread_abs,
                "timezone": sp.timezone,
                "dayStart": sp.day_start,
            }
            for sp in data.specs
        ],
    }

    sections = {
        "summary": sec_summary,
        "equity": sec_equity,
        "periods": sec_periods,
        "rolling": sec_rolling,
        "longShort": sec_long_short,
        "trades": sec_trades,
        "orders": sec_orders,
        "account": sec_account,
        "sectors": sec_sectors,
        "instruments": sec_instruments,
        "style": sec_style,
        "costs": sec_costs,
        "crisis": sec_crisis,
        "settings": sec_settings,
    }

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
        "tradesTotal": len(trade_rows),
        "ordersTotal": len(order_rows),
        "logTotal": len(result.logs),
        "rebalancesTotal": len(rebalance_rows),
        "instruments": sec_settings["instruments"],
    }

    return {
        "work": work,
        "sections": sections,
        "reportProjection": report_projection,
        "toc": [{"id": sid, "title": title} for sid, title in SECTIONS_TOC],
        "tables": {
            "trades": trade_rows,
            "orders": order_rows,
            "fills": fill_rows,
            "daily": daily_rows,
            "rebalances": rebalance_rows,
            "log": result.logs,
        },
        "closedPnls": [r["pnl"] for r in closed_rows if r["pnl"] is not None],
    }


build_report = build_strategy_report
