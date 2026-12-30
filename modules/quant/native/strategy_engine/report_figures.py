"""Figure builders and strict trade amount parsing for Strategy 14-section reports."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .. import figures as F
from ..i18n import t
from .market_data import MarketData
from .types import RunResult

MAX_SCATTER_TRADES: int = 5_000

_CANONICAL_EXITS: frozenset[str] = frozenset({
    "stop",
    "trail",
    "target",
    "channel",
    "signal",
    "liquidation",
    "open at the end",
})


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
            return {"basis": "irx", "label": t("USD 13-week T-bill (^IRX)")}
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


def _compute_daily_turnover_fig(
    result: RunResult,
    data: MarketData,
    x_iso: list[str],
    eq_vals: np.ndarray,
    ann: int,
    stats: dict[str, Any],
    *,
    daily_times_ms: list[int] | None = None,
) -> dict[str, Any]:
    from ._report_stream import resolve_fill_day_idx, stream_daily_traded

    n_days = len(x_iso)
    streamed_dir = getattr(result, "streamed_tables_dir", None)
    if streamed_dir and not result.fills:
        daily_traded = stream_daily_traded(Path(streamed_dir), result, data, n_days, daily_times_ms)
    else:
        daily_traded = np.zeros(n_days, dtype=np.float64)
        sess_to_day = (
            {int(ord_val): idx for idx, ord_val in enumerate(result.daily_session_ids.tolist())}
            if result.daily_session_ids is not None and len(result.daily_session_ids) == n_days
            else {}
        )
        daily_arr = np.asarray(daily_times_ms, dtype=np.int64) if daily_times_ms else None
        for f in result.fills:
            d_idx = resolve_fill_day_idx(
                bar_idx=f.bar_idx,
                fill_time_ms=int(f.fill_time_ns) // 1_000_000,
                n_days=n_days,
                data=data,
                sess_to_day=sess_to_day,
                daily_times_arr=daily_arr,
            )
            mult = data.specs[f.symbol_idx].contract_multiplier if 0 <= f.symbol_idx < data.n_symbols else 1.0
            if data.fx_rates is not None and 0 <= f.bar_idx < data.n_bars and 0 <= f.symbol_idx < data.n_symbols:
                fx = float(data.fx_rates[f.bar_idx, f.symbol_idx])
            else:
                fx = float(getattr(f, "fx_rate", 1.0))
            if not math.isfinite(fx) or fx <= 0.0:
                fx = 1.0
            daily_traded[d_idx] += abs(float(f.qty) * mult * float(f.price) * fx)

    with np.errstate(divide="ignore", invalid="ignore"):
        daily_turn = np.where(eq_vals > 0.0, (daily_traded / 2.0 / eq_vals) * float(ann), 0.0)
    roll_turn = np.asarray(
        pd.Series(daily_turn).rolling(min(20, max(1, n_days)), min_periods=1).mean(),
        dtype=np.float64,
    )
    traces: list[dict[str, Any]] = [F.line(x_iso, F.nums(roll_turn, 3), "main", "turnover", "Turnover")]
    avg_turn = stats.get("turnover")
    if avg_turn is not None and math.isfinite(float(avg_turn)) and n_days >= 2:
        traces.append(F.reference([x_iso[0], x_iso[-1]], [round(float(avg_turn), 3), round(float(avg_turn), 3)], "average", "Average"))
    return F.read_out(F.figure("strategy.turnover", traces, yaxis={"ticksuffix": "×"}))


def _compute_legs_fig(
    result: RunResult, data: MarketData, x_iso: list[str], bench_level: pd.Series | None, bench_lbl: str, trade_from_bar: int
) -> dict[str, Any]:
    n_days = len(x_iso)
    unavail = {"key": "strategy.legs", "unavailable": t("Not enough data in this range")}
    if (
        n_days < 2
        or result.holdings_daily is None
        or result.holdings_daily.shape != (n_days, data.n_symbols)
        or data.n_bars == 0
        or data.session_ends is None
    ):
        return unavail
    ends = data.session_ends.copy()
    ends[:max(0, int(trade_from_bar))] = False
    raw_c, bwd_c = data.raw_close[ends], data.bwd_close[ends]
    fx_d = data.fx_rates[ends] if data.fx_rates is not None else None
    if len(raw_c) != n_days and result.daily_session_ids is not None and len(result.daily_session_ids) == n_days:
        day_to_bar = {int(data.daily_day_ids[b]): int(b) for b in np.flatnonzero(ends)}
        matched = [day_to_bar.get(int(o)) for o in result.daily_session_ids.tolist()]
        if all(b is not None for b in matched):
            idx_arr = np.asarray(matched, dtype=np.int64)
            raw_c, bwd_c = data.raw_close[idx_arr], data.bwd_close[idx_arr]
            fx_d = data.fx_rates[idx_arr] if data.fx_rates is not None else None
    if len(raw_c) != n_days:
        return unavail

    mults = np.array([sp.contract_multiplier for sp in data.specs], dtype=np.float64)
    long_ret = np.zeros(n_days, dtype=np.float64)
    short_ret = np.zeros(n_days, dtype=np.float64)
    has_short = False
    ones = np.ones(data.n_symbols, dtype=np.float64)
    for d in range(1, n_days):
        prev_qty, prev_px, prev_bwd, cur_bwd = result.holdings_daily[d - 1], raw_c[d - 1], bwd_c[d - 1], bwd_c[d]
        prev_fx = fx_d[d - 1] if fx_d is not None else ones
        cur_fx = fx_d[d] if fx_d is not None else prev_fx
        valid = np.isfinite(prev_px) & (prev_px > 0.0) & np.isfinite(prev_bwd) & (prev_bwd > 0.0) & np.isfinite(cur_bwd) & np.isfinite(prev_fx) & (prev_fx > 0.0) & np.isfinite(cur_fx) & (cur_fx > 0.0)
        if not valid.any():
            continue
        s_ret = np.zeros(data.n_symbols, dtype=np.float64)
        s_ret[valid] = (cur_bwd[valid] * cur_fx[valid]) / (prev_bwd[valid] * prev_fx[valid]) - 1.0
        long_mv = np.where(valid & (prev_qty > 0.0), prev_qty * mults * prev_px * prev_fx, 0.0)
        short_mv = np.where(valid & (prev_qty < 0.0), -prev_qty * mults * prev_px * prev_fx, 0.0)
        if (l_tot := float(long_mv.sum())) > 0.0:
            long_ret[d] = float((long_mv * s_ret).sum()) / l_tot
        if (s_tot := float(short_mv.sum())) > 0.0:
            has_short = True
            short_ret[d] = float((short_mv * (-s_ret)).sum()) / s_tot

    leg_traces = [F.line(x_iso, F.nums(np.cumprod(1.0 + long_ret) - 1.0, 6), "updown", "long", "Long leg", side="up")]
    if has_short:
        leg_traces.append(F.line(x_iso, F.nums(np.cumprod(1.0 + short_ret) - 1.0, 6), "updown", "short", "Short leg", side="down"))
    if bench_level is not None and len(bench_level) == n_days:
        leg_traces.append(F.line(x_iso, F.nums(bench_level.to_numpy() - 1.0, 6), "benchmark", "benchmark", bench_lbl))
    return F.read_out(F.figure("strategy.legs", leg_traces, yaxis={"tickformat": ".0%"}))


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
    daily_times_ms: list[int] | None = None,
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
    gross = np.asarray(result.gross_exposure, dtype=np.float64) if (result.gross_exposure is not None and len(result.gross_exposure) == n_days) else np.zeros(n_days, dtype=np.float64)
    net = np.asarray(result.net_exposure, dtype=np.float64) if (result.net_exposure is not None and len(result.net_exposure) == n_days) else np.zeros(n_days, dtype=np.float64)
    exposure_fig = F.read_out(
        F.figure("strategy.exposure", [F.line(x_iso, F.nums(gross, 4), "main", "gross", "Gross"), F.line(x_iso, F.nums(net, 4), "benchmark", "net", "Net")], yaxis={"tickformat": ".0%"})
    )
    figs: dict[str, Any] = {
        "exposure": exposure_fig,
        "turnover": _compute_daily_turnover_fig(result, data, x_iso, eq_vals, ann, stats, daily_times_ms=daily_times_ms),
    }
    if data.n_symbols > 1:
        figs["legs"] = _compute_legs_fig(result, data, x_iso, bench_level, bench_lbl, trade_from_bar)
    return figs


def extrema_preserving_sample_trades(
    rows: list[dict[str, Any]],
    *,
    max_points: int = MAX_SCATTER_TRADES,
) -> list[dict[str, Any]]:
    """Downsample >5,000 closed trades for scatter plots while strictly preserving all global extrema."""
    n = len(rows)
    if n <= max_points or max_points <= 0:
        return rows

    keep: set[int] = {0, n - 1}
    fields = ("ret", "pnl", "mae", "mfe", "bars")
    for field in fields:
        min_i = -1
        max_i = -1
        min_v = math.inf
        max_v = -math.inf
        for i, r in enumerate(rows):
            v = r.get(field)
            if v is None:
                continue
            fv = float(v)
            if not math.isfinite(fv):
                continue
            if fv < min_v:
                min_v = fv
                min_i = i
            if fv > max_v:
                max_v = fv
                max_i = i
        if min_i >= 0:
            keep.add(min_i)
        if max_i >= 0:
            keep.add(max_i)

    rem = max_points - len(keep)
    if rem > 0:
        step = (n - 1) / float(rem + 1)
        for k in range(1, rem + 1):
            idx = min(n - 1, max(0, int(round(k * step))))
            keep.add(idx)

    ordered = sorted(keep)
    if len(ordered) > max_points:
        ordered = ordered[:max_points]
    return [rows[i] for i in ordered]


def _compute_ret_hist_edges(lo: float, hi: float, n_obs: int) -> np.ndarray | None:
    if n_obs <= 0 or abs(hi - lo) < 1e-12:
        return None
    n_bins = max(5, min(20, int(round(math.sqrt(n_obs) * 2.0))))
    step = (hi - lo) / n_bins
    if lo < 0.0 < hi:
        neg_bins, pos_bins = max(1, int(math.ceil(-lo / step))), max(1, int(math.ceil(hi / step)))
        return np.concatenate((np.linspace(-neg_bins * step, 0.0, neg_bins + 1)[:-1], np.linspace(0.0, pos_bins * step, pos_bins + 1)))
    return np.linspace(lo, hi, n_bins + 1)


def _format_returns_hist_fig(
    lo: float,
    n_obs: int,
    edges: np.ndarray | None,
    counts: np.ndarray | None,
    no_trades: str,
) -> dict[str, Any]:
    if n_obs <= 0:
        return {"key": "strategy.tradeReturns", "unavailable": no_trades}
    if edges is None:
        side = "up" if lo >= 0.0 else "down"
        ret_traces = [F.trace("bar", "updown", side, side=side, x=[round(lo, 2)], y=[n_obs], name="Wins" if lo >= 0.0 else "Losses")]
    else:
        assert counts is not None
        centers = 0.5 * (edges[:-1] + edges[1:])
        win_pairs = [(round(float(c), 2), int(cnt)) for c, cnt in zip(centers, counts, strict=True) if cnt > 0 and c >= 0.0]
        loss_pairs = [(round(float(c), 2), int(cnt)) for c, cnt in zip(centers, counts, strict=True) if cnt > 0 and c < 0.0]
        ret_traces = []
        if loss_pairs:
            ret_traces.append(F.trace("bar", "updown", "losses", side="down", x=[p[0] for p in loss_pairs], y=[p[1] for p in loss_pairs], name="Losses"))
        if win_pairs:
            ret_traces.append(F.trace("bar", "updown", "wins", side="up", x=[p[0] for p in win_pairs], y=[p[1] for p in win_pairs], name="Wins"))
    return F.read_out(F.figure("strategy.tradeReturns", ret_traces, barmode="overlay", xaxis={"ticksuffix": "%"}))


def _format_bars_hist_fig(x_bars: list[Any], wy: list[int], ly: list[int]) -> dict[str, Any]:
    held_traces = []
    if any(wy):
        held_traces.append(F.trace("bar", "updown", "winners", side="up", x=x_bars, y=wy, name="Winners"))
    if any(ly):
        held_traces.append(F.trace("bar", "updown", "losers", side="down", x=x_bars, y=ly, name="Losers"))
    return F.read_out(F.figure("strategy.barsHeld", held_traces, barmode="stack"))


def _build_trade_returns_hist(closed_rows: list[dict[str, Any]], no_trades: str) -> dict[str, Any]:
    rets_pct = [float(r["ret"]) * 100.0 for r in closed_rows if r.get("ret") is not None and math.isfinite(float(r["ret"]))]
    if not rets_pct:
        return {"key": "strategy.tradeReturns", "unavailable": no_trades}
    lo, hi = min(rets_pct), max(rets_pct)
    edges = _compute_ret_hist_edges(lo, hi, len(rets_pct))
    counts = np.histogram(rets_pct, bins=edges)[0] if edges is not None else None
    return _format_returns_hist_fig(lo, len(rets_pct), edges, counts, no_trades)


def _build_bars_held_hist(closed_rows: list[dict[str, Any]], no_trades: str) -> dict[str, Any]:
    held_pairs = [(int(r["bars"]), (r["pnl"] or 0.0) > 0.0) for r in closed_rows if r.get("bars") is not None]
    if not held_pairs:
        return {"key": "strategy.barsHeld", "unavailable": no_trades}
    all_b = [b for b, _ in held_pairs]
    distinct = sorted(set(all_b))
    if len(distinct) <= 20:
        win_counts = {b: 0 for b in distinct}
        loss_counts = {b: 0 for b in distinct}
        for b, is_win in held_pairs:
            (win_counts if is_win else loss_counts)[b] += 1
        x_bars: list[Any] = distinct
        wy, ly = [win_counts[b] for b in distinct], [loss_counts[b] for b in distinct]
    else:
        n_bins = min(15, max(5, int(round(math.sqrt(len(held_pairs)) * 1.5))))
        edges = np.linspace(float(min(all_b)), float(max(all_b)), n_bins + 1)
        win_b, loss_b = [b for b, w in held_pairs if w], [b for b, w in held_pairs if not w]
        w_hist = np.histogram(win_b, bins=edges)[0] if win_b else np.zeros(n_bins, dtype=int)
        l_hist = np.histogram(loss_b, bins=edges)[0] if loss_b else np.zeros(n_bins, dtype=int)
        x_bars = [round(float(c), 1) for c in (0.5 * (edges[:-1] + edges[1:]))]
        wy, ly = [int(v) for v in w_hist.tolist()], [int(v) for v in l_hist.tolist()]
    return _format_bars_hist_fig(x_bars, wy, ly)


def _build_excursion_scatter(sampled_rows: list[dict[str, Any]], field: str, fig_key: str, no_trades: str) -> dict[str, Any]:
    pts = [
        r for r in sampled_rows
        if r.get(field) is not None and r.get("ret") is not None
        and math.isfinite(float(r[field])) and math.isfinite(float(r["ret"]))
    ]
    if not pts:
        return {"key": fig_key, "unavailable": no_trades}
    traces: list[dict[str, Any]] = []
    for subset, key_name, side, label in (
        ([r for r in pts if (r["pnl"] or 0.0) > 0.0], "winners", "up", "Winners"),
        ([r for r in pts if (r["pnl"] or 0.0) <= 0.0], "losers", "down", "Losers"),
    ):
        if subset:
            traces.append(
                F.trace(
                    "scatter", "updown", key_name, mode="markers", side=side, name=label,
                    x=F.nums([float(r[field]) * 100.0 for r in subset], 2),
                    y=F.nums([float(r["ret"]) * 100.0 for r in subset], 2),
                    text=[f"#{r['id']} {r['instrument']}" for r in subset],
                    customdata=[_humanize_exit(r.get("exitBy")) for r in subset],
                    marker={"size": 6},
                )
            )
    zero_shape = {"type": "line", "xref": "paper", "x0": 0, "x1": 1, "yref": "y", "y0": 0, "y1": 0, "meta": {"role": "benchmark"}}
    return F.read_out(F.figure(fig_key, traces, xaxis={"type": "linear", "ticksuffix": "%"}, yaxis={"ticksuffix": "%"}, shapes=[zero_shape]))


def _build_trade_figures(closed_rows: list[dict[str, Any]]) -> dict[str, Any]:
    no_trades = t("No closed trades")
    sampled_rows = extrema_preserving_sample_trades(closed_rows, max_points=MAX_SCATTER_TRADES)
    return {
        "returns": _build_trade_returns_hist(closed_rows, no_trades),
        "held": _build_bars_held_hist(closed_rows, no_trades),
        "mae": _build_excursion_scatter(sampled_rows, "mae", "strategy.mae", no_trades),
        "mfe": _build_excursion_scatter(sampled_rows, "mfe", "strategy.mfe", no_trades),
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
            x_iso, F.nums(eq_vals, 2), "main", "equity", "Equity",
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
