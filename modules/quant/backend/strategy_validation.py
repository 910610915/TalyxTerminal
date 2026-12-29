"""On-demand Strategy validation analyses preserving full ``ExecutionMode`` (OHLC, Magnifier, Intrabar-Tick, Pure-Tick).

Subprocess-only module invoked exclusively from ``strategy_compute.py`` inside ``engine_worker.py``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t

from ..native import metrics as M
from ..native.strategy_engine.analysis import (
    run_by_year,
    run_cost_sensitivity,
    run_lookahead_check,
    run_walk_forward_by_year,
    run_walk_forward_cost_sensitivity,
    run_walk_forward_lookahead_check,
)
from ..native.strategy_engine.clock import ClockEngine
from ..native.strategy_engine.loader import instantiate_strategy_from_source
from ..native.strategy_engine.report import build_report
from ..native.strategy_engine.runtime import RustClockEngine
from ..native.strategy_engine.sweep import (
    _compute_time_walk_windows_ns,
    _compute_walk_windows,
    _derive_warmup_bars,
    _parquet_files_time_bounds_ns,
    run_tick_walk_forward,
    run_walk_forward,
    slice_market_data,
    window_rates,
)
from . import strategy_inputs, strategy_settings, strategy_specs
from .public_runs import build_run_summary_card


def _slice_magnifier_bars(
    mag_bars: list[list[tuple[Any, ...]]] | None,
    start_ns: int,
    end_ns: int,
) -> list[list[tuple[Any, ...]]] | None:
    if mag_bars is None:
        return None
    return [
        [row for row in sym_rows if start_ns <= row[0] <= end_ns]
        for sym_rows in mag_bars
    ]


def _bar_lookahead_with_intrabar(
    md: Any,
    strategy_factory: Any,
    cfg: Any,
    *,
    mag_bars: Any = None,
    tick_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
    cut_fraction: float = 0.6,
    tol: float = 1e-9,
) -> dict[str, Any]:
    """Truncation consistency lookahead check preserving ``magnifier`` / ``intrabar='tick'`` execution."""
    n_bars = md.n_bars
    now_ms = int(time.time() * 1000)
    if n_bars < 6 or cfg.trade_from_bar >= n_bars - 1:
        return {
            "status": "inconclusive",
            "scope": "code_only",
            "description": "Checks strategy code truncation consistency only (too few bars to split).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }

    cut = max(3, cfg.trade_from_bar, min(n_bars - 2, int(round(n_bars * cut_fraction))))
    full_cfg = dataclasses.replace(cfg, lightweight=False, risk_free_per_day=0.0, output_tables_dir=None)

    def _replay(sample: Any, sample_mag: Any) -> tuple[Any, Any]:
        engine = ClockEngine(sample, strategy_factory(cfg.params), full_cfg, magnifier_bars=sample_mag)
        engine.capture_bar = cut
        try:
            res = engine.run(tick_parquet_files=tick_files, tick_is_trade=tick_is_trade)
            return res, engine.order_snapshot
        finally:
            engine.dispose()

    full_res, orders_full = _replay(md, mag_bars)
    trunc_data = slice_market_data(md, 0, cut + 1)
    trunc_mag = _slice_magnifier_bars(mag_bars, int(trunc_data.open_times_ns[0]), int(trunc_data.close_times_ns[-1]))
    trunc_res, orders_trunc = _replay(trunc_data, trunc_mag)

    mismatches: list[dict[str, Any]] = []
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

    fills_full = [(f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8)) for f in full_res.fills if f.bar_idx <= cut]
    fills_trunc = [(f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8)) for f in trunc_res.fills if f.bar_idx <= cut]
    if fills_full != fills_trunc:
        mismatches.append({
            "kind": "fills",
            "fullCount": len(fills_full),
            "truncatedCount": len(fills_trunc),
            "sampleFull": fills_full[:5],
            "sampleTruncated": fills_trunc[:5],
        })
    if orders_full != orders_trunc:
        mismatches.append({"kind": "orders", "fullCount": len(orders_full or ()), "truncatedCount": len(orders_trunc or ())})

    cut_date = date.fromordinal(int(md.session_ids[cut, 0])).isoformat()
    status = "clean" if not mismatches else "mismatch"
    if mismatches:
        runs = ((md, mag_bars, full_res, orders_full), (trunc_data, trunc_mag, trunc_res, orders_trunc))
        if any(
            (rep_ord != prev_ord) or not np.allclose(rep_res.equity_curve, prev_res.equity_curve, atol=tol, rtol=0)
            for s_md, s_mag, prev_res, prev_ord in runs
            for rep_res, rep_ord in [_replay(s_md, s_mag)]
        ):
            status = "inconclusive"
    return {
        "status": status,
        "scope": "code_only",
        "description": "Truncation consistency check on strategy code preserving intrabar execution mode.",
        "cutBar": cut,
        "cutDate": cut_date,
        "maxEquityDiff": max_eq_diff,
        "mismatches": mismatches,
        "checkedAt": now_ms,
    }


def _bar_wf_lookahead_with_intrabar(
    md: Any,
    strategy_factory: Any,
    cfg: Any,
    wf_params: dict[str, Any],
    *,
    mag_bars: Any = None,
    tick_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
    cut_fraction: float = 0.75,
    tol: float = 1e-9,
) -> dict[str, Any]:
    n_bars = md.n_bars
    now_ms = int(time.time() * 1000)
    axes = list(wf_params.get("axes") or [])
    window_type = str(wf_params.get("windowType") or "rolling")
    unit = str(wf_params.get("unit") or "month")
    train_len = int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12)
    test_len = int(wf_params.get("testLength") or wf_params.get("testMonths") or 3)
    warmup_bars = wf_params.get("warmupBars")
    pick_by = str(wf_params.get("pickBy") or "sharpe")

    clock_ns = (
        md.open_times_ns
        if unit in ("hour", "day", "week")
        else (md.daily_day_ids.astype(np.int64) - 719163) * 86_400_000_000_000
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
    cut = max(windows[0][3], min(n_bars - 2, int(round(n_bars * cut_fraction))))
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

    wf_cfg = dataclasses.replace(cfg, lightweight=False, risk_free_per_day=0.0, output_tables_dir=None)
    full_wf = run_walk_forward(
        md, axes, wf_cfg, strategy_factory=strategy_factory,
        window_type=window_type, unit=unit, train_length=train_len, test_length=test_len,
        warmup_bars=warmup_bars, pick_by=pick_by, include_run_result=True,
        magnifier_bars=mag_bars, tick_parquet_files=tick_files, tick_is_trade=tick_is_trade,
    )
    trunc_data = slice_market_data(md, 0, cut + 1)
    trunc_mag = _slice_magnifier_bars(mag_bars, int(trunc_data.open_times_ns[0]), int(trunc_data.close_times_ns[-1]))
    trunc_wf = run_walk_forward(
        trunc_data, axes, wf_cfg, strategy_factory=strategy_factory,
        window_type=window_type, unit=unit, train_length=train_len, test_length=test_len,
        warmup_bars=warmup_bars, pick_by=pick_by, include_run_result=True,
        magnifier_bars=trunc_mag, tick_parquet_files=tick_files, tick_is_trade=tick_is_trade,
    )
    mismatches: list[dict[str, Any]] = []
    for idx in range(min(len(full_wf["windows"]), len(trunc_wf["windows"]))):
        if full_wf["windows"][idx]["pickedParams"] != trunc_wf["windows"][idx]["pickedParams"]:
            mismatches.append({
                "kind": "picked_params",
                "window": idx + 1,
                "fullParams": full_wf["windows"][idx]["pickedParams"],
                "truncatedParams": trunc_wf["windows"][idx]["pickedParams"],
            })
    full_res, trunc_res = full_wf["runResult"], trunc_wf["runResult"]
    start_b = windows[0][2]
    eq_full, eq_trunc = full_res.equity_curve[start_b : cut + 1], trunc_res.equity_curve[start_b : cut + 1]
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
    fills_full = [(f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8)) for f in full_res.fills if f.bar_idx <= cut]
    fills_trunc = [(f.bar_idx, f.symbol, f.side, round(f.qty, 8), round(f.price, 8)) for f in trunc_res.fills if f.bar_idx <= cut]
    if fills_full != fills_trunc:
        mismatches.append({"kind": "fills", "fullCount": len(fills_full), "truncatedCount": len(fills_trunc)})
    return {
        "status": "clean" if not mismatches else "mismatch",
        "scope": "walk_forward_selection_and_execution",
        "description": "Re-runs Walk-Forward parameter selection and continuous execution on a truncated prefix.",
        "cutBar": cut,
        "cutDate": date.fromordinal(int(md.session_ids[cut, 0])).isoformat(),
        "maxEquityDiff": max_eq_diff,
        "mismatches": mismatches,
        "checkedAt": now_ms,
    }


def _bar_by_year_with_intrabar(
    md: Any,
    strategy_factory: Any,
    cfg: Any,
    *,
    warmup_bars: int = 0,
    mag_bars: Any = None,
    tick_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
) -> dict[str, Any]:
    if md.n_bars == 0:
        return {"years": []}
    years_per_bar = [date.fromordinal(int(ord_val)).year for ord_val in md.daily_day_ids.tolist()]
    rows: list[dict[str, Any]] = []
    for yr in sorted(set(years_per_bar)):
        indices = [i for i, y in enumerate(years_per_bar) if y == yr]
        if len(indices) < 2:
            continue
        start_bar, end_bar = indices[0], indices[-1] + 1
        warm_start = max(0, start_bar - max(0, int(warmup_bars)))
        trade_from = start_bar - warm_start
        sub = slice_market_data(md, warm_start, end_bar)
        sub_mag = _slice_magnifier_bars(mag_bars, int(sub.open_times_ns[0]), int(sub.close_times_ns[-1]))
        yr_cfg = dataclasses.replace(
            cfg,
            lightweight=False,
            output_tables_dir=None,
            trade_from_bar=trade_from,
            risk_free_per_day=window_rates(md, cfg, start_bar, end_bar),
        )
        eng = ClockEngine(sub, strategy_factory(cfg.params), yr_cfg, magnifier_bars=sub_mag)
        try:
            res = eng.run(tick_parquet_files=tick_files, tick_is_trade=tick_is_trade)
        finally:
            eng.dispose()
        rows.append({
            "year": yr,
            "bars": end_bar - start_bar,
            "warmupBars": trade_from,
            "finalEquity": res.final_equity,
            "stats": res.stats,
            "costs": res.costs,
        })
    return {"years": rows}


def _bar_cost_sensitivity_with_intrabar(
    md: Any,
    strategy_factory: Any,
    cfg: Any,
    *,
    cost_multiples: list[float] | None = None,
    capitals: list[float] | None = None,
    mag_bars: Any = None,
    tick_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
    wf_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    is_wf = wf_params is not None
    multiples = list(cost_multiples) if cost_multiples is not None else ([0.0, 0.5, 1.0, 1.5, 2.0] if is_wf else [0.0, 1.0, 2.0, 3.0])
    cap_list = (
        list(capitals)
        if capitals is not None
        else [float(cfg.initial_capital) * k for k in ((0.5, 1.0, 2.0, 5.0) if is_wf else (0.5, 1.0, 2.0))]
    )

    def _run_scenario(name: str, value: float, **override: Any) -> dict[str, Any]:
        sc_cfg = dataclasses.replace(cfg, lightweight=not is_wf, output_tables_dir=None, **override)
        if is_wf and wf_params is not None:
            wf = run_walk_forward(
                md, list(wf_params.get("axes") or []), sc_cfg, strategy_factory=strategy_factory,
                window_type=str(wf_params.get("windowType") or "rolling"),
                unit=str(wf_params.get("unit") or "month"),
                train_length=int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12),
                test_length=int(wf_params.get("testLength") or wf_params.get("testMonths") or 3),
                warmup_bars=wf_params.get("warmupBars"),
                pick_by=str(wf_params.get("pickBy") or "sharpe"),
                include_run_result=True,
                magnifier_bars=mag_bars,
                tick_parquet_files=tick_files,
                tick_is_trade=tick_is_trade,
            )
            oos_res, st = wf["runResult"], wf["stitchedStats"]
            return {
                name: value,
                "finalEquity": float(oos_res.final_equity),
                **{k: st.get(k) for k in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "trades")},
                "costsTotal": float((oos_res.costs or {}).get("total") or 0.0),
                "stats": st,
            }
        eng = ClockEngine(md, strategy_factory(cfg.params), sc_cfg, magnifier_bars=mag_bars)
        try:
            res = eng.run(tick_parquet_files=tick_files, tick_is_trade=tick_is_trade)
        finally:
            eng.dispose()
        return {
            name: value,
            "finalEquity": res.final_equity,
            **{k: res.stats[k] for k in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "trades")},
            "costsTotal": res.costs["total"],
        }

    mult_rows: list[dict[str, Any]] = []
    for mult in multiples:
        m = float(mult)
        if not math.isfinite(m) or m < 0.0:
            raise ContractError("invalid_input", t("costMultiple must be a finite number >= 0."))
        mult_rows.append(_run_scenario("costMultiple", m, cost_multiple=m))

    cap_rows: list[dict[str, Any]] = []
    for cap in cap_list:
        c = float(cap)
        if not math.isfinite(c) or c <= 0.0:
            raise ContractError("invalid_input", t("capital must be a positive finite number."))
        cap_rows.append(_run_scenario("capital", c, initial_capital=c))

    return {"costMultiples": mult_rows, "capitals": cap_rows}


async def run_bar_followup_analysis(
    kind: str,
    args: dict[str, Any],
    run: dict[str, Any],
    md: Any,
    cfg: Any,
    *,
    is_wf: bool,
    wf_params: dict[str, Any] | None,
    source_code: str,
    entry_name: str,
    common_dir: str,
    run_dir: Path,
    mag_bars: Any = None,
    tick_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
) -> dict[str, Any]:
    """Run bar-mode ``lookahead`` / ``by_year`` / ``strategy_cost_sensitivity`` preserving full intrabar mode."""
    def _factory(p: dict[str, Any]) -> Any:
        return instantiate_strategy_from_source(source_code, p, filename=entry_name, common_dir=common_dir)

    mode = cfg.execution_mode
    needs_intrabar = mode.uses_magnifier or mode.uses_intrabar_tick

    if kind == "lookahead":
        if needs_intrabar:
            res = (
                await asyncio.to_thread(
                    _bar_wf_lookahead_with_intrabar, md, _factory, cfg, wf_params or {},
                    mag_bars=mag_bars, tick_files=tick_files, tick_is_trade=tick_is_trade,
                )
                if is_wf
                else await asyncio.to_thread(
                    _bar_lookahead_with_intrabar, md, _factory, cfg,
                    mag_bars=mag_bars, tick_files=tick_files, tick_is_trade=tick_is_trade,
                )
            )
        else:
            res = (
                await asyncio.to_thread(run_walk_forward_lookahead_check, md, _factory, cfg, wf_params)
                if is_wf
                else await asyncio.to_thread(run_lookahead_check, md, _factory, cfg)
            )
        summary_kv: dict[str, Any] = {"lookahead": res["status"]}
    elif kind == "by_year":
        if is_wf:
            assert wf_params is not None

            def _wf_by_year() -> dict[str, Any]:
                wf_raw = run_walk_forward(
                    md, list(wf_params.get("axes") or []), cfg, source=source_code, filename=entry_name, common_dir=common_dir,
                    window_type=str(wf_params.get("windowType") or "rolling"), unit=str(wf_params.get("unit") or "month"),
                    train_length=int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12),
                    test_length=int(wf_params.get("testLength") or wf_params.get("testMonths") or 3),
                    warmup_bars=wf_params.get("warmupBars"), pick_by=str(wf_params.get("pickBy") or "sharpe"),
                    base_params=cfg.params, max_workers=strategy_settings.default_worker_count(), include_run_result=True,
                    magnifier_bars=mag_bars, tick_parquet_files=tick_files, tick_is_trade=tick_is_trade,
                )
                return run_walk_forward_by_year(wf_raw["runResult"], cfg, data=md)

            res = await asyncio.to_thread(_wf_by_year)
        elif needs_intrabar:
            warm = await asyncio.to_thread(_derive_warmup_bars, md, _factory, [{}], cfg.params, args.get("warmupBars"))
            res = await asyncio.to_thread(
                _bar_by_year_with_intrabar, md, _factory, cfg,
                warmup_bars=warm, mag_bars=mag_bars, tick_files=tick_files, tick_is_trade=tick_is_trade,
            )
        else:
            warm = await asyncio.to_thread(_derive_warmup_bars, md, _factory, [{}], cfg.params, args.get("warmupBars"))
            res = await asyncio.to_thread(run_by_year, md, _factory, cfg, warmup_bars=warm)
        summary_kv = {"years": len(res.get("years") or [])}
    else:
        cost_multiples, capitals = args.get("costMultiples"), args.get("capitals")
        if needs_intrabar:
            res = await asyncio.to_thread(
                _bar_cost_sensitivity_with_intrabar, md, _factory, cfg,
                cost_multiples=cost_multiples, capitals=capitals,
                mag_bars=mag_bars, tick_files=tick_files, tick_is_trade=tick_is_trade,
                wf_params=wf_params if is_wf else None,
            )
        else:
            res = (
                await asyncio.to_thread(run_walk_forward_cost_sensitivity, md, _factory, cfg, wf_params, cost_multiples=cost_multiples, capitals=capitals)
                if is_wf
                else await asyncio.to_thread(run_cost_sensitivity, md, _factory, cfg, cost_multiples=cost_multiples, capitals=capitals)
            )
        summary_kv = {"scenarios": len(res.get("costMultiples") or []) + len(res.get("capitals") or [])}

    analyses_dir = run_dir / "analyses"
    analyses_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(analyses_dir / f"{kind}.json", json.dumps(res, ensure_ascii=False))
    return {"runId": run["id"], "kind": kind, "data": res, "summary": build_run_summary_card(run, summary_kv)}


# ── Pure-Tick Analysis & Sweep Cell Expansion ────────────────────────────────


def _run_tick_once(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
) -> Any:
    strat = instantiate_strategy_from_source(source_code, cfg.params, filename=entry_name, common_dir=common_dir)
    eng = RustClockEngine(
        None,
        strat,
        cfg,
        specs=specs,
        fx_events=tick_aux["fx_events"],
        funding_events=tick_aux["funding_events"],
        corporate_actions=tick_aux["corporate_actions"],
        session_boundaries=tick_aux["session_boundaries"],
        extra_series=tick_aux["extra_series"],
        fundamentals=tick_aux.get("fundamentals"),
    )
    try:
        return eng.run_tick_parquet(tick_files, is_trade=is_trade, start_ns=start_ns, end_ns=end_ns)
    finally:
        eng.dispose()


def _compare_tick_prefix(
    full_res: Any,
    trunc_res: Any,
    cut_ns: int,
    tol: float,
) -> tuple[list[dict[str, Any]], float]:
    mismatches: list[dict[str, Any]] = []
    fills_full = [
        (f.fill_time_ns, f.symbol, f.side, round(f.qty, 8), round(f.price, 8))
        for f in full_res.fills
        if f.fill_time_ns <= cut_ns
    ]
    fills_trunc = [
        (f.fill_time_ns, f.symbol, f.side, round(f.qty, 8), round(f.price, 8))
        for f in trunc_res.fills
        if f.fill_time_ns <= cut_ns
    ]
    if fills_full != fills_trunc:
        mismatches.append({
            "kind": "fills",
            "fullCount": len(fills_full),
            "truncatedCount": len(fills_trunc),
            "sampleFull": fills_full[:5],
            "sampleTruncated": fills_trunc[:5],
        })
    max_eq_diff = 0.0
    if full_res.subdaily_times_ns is not None and trunc_res.subdaily_times_ns is not None:
        full_eq = (
            full_res.subdaily_equity[1:]
            if len(full_res.subdaily_equity) == len(full_res.subdaily_times_ns) + 1
            else full_res.subdaily_equity
        )
        trunc_eq = (
            trunc_res.subdaily_equity[1:]
            if len(trunc_res.subdaily_equity) == len(trunc_res.subdaily_times_ns) + 1
            else trunc_res.subdaily_equity
        )
        full_map = {
            int(t_ns): float(eq)
            for t_ns, eq in zip(full_res.subdaily_times_ns.tolist(), full_eq.tolist(), strict=False)
            if int(t_ns) <= cut_ns
        }
        trunc_map = {
            int(t_ns): float(eq)
            for t_ns, eq in zip(trunc_res.subdaily_times_ns.tolist(), trunc_eq.tolist(), strict=False)
            if int(t_ns) <= cut_ns
        }
        shared_ts = sorted(set(full_map) & set(trunc_map))
        if shared_ts:
            max_eq_diff = max(abs(full_map[t_ns] - trunc_map[t_ns]) for t_ns in shared_ts)
            if max_eq_diff > tol:
                bad_ts = next(t_ns for t_ns in shared_ts if abs(full_map[t_ns] - trunc_map[t_ns]) > tol)
                mismatches.append({
                    "kind": "equity",
                    "timeNs": bad_ts,
                    "fullValue": full_map[bad_ts],
                    "truncatedValue": trunc_map[bad_ts],
                    "maxAbsDiff": max_eq_diff,
                })
    return mismatches, max_eq_diff


def _run_tick_wf_with_aux(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
    wf_params: dict[str, Any],
    scratch_root: Path,
    *,
    start_ns: int | None = None,
    end_ns: int | None = None,
) -> dict[str, Any]:
    return run_tick_walk_forward(
        specs,
        list(wf_params.get("axes") or []),
        cfg,
        parquet_files=tick_files,
        scratch_root=scratch_root,
        source=source_code,
        filename=entry_name,
        common_dir=common_dir,
        is_trade=is_trade,
        start_ns=start_ns,
        end_ns=end_ns,
        window_type=str(wf_params.get("windowType") or "rolling"),
        unit=str(wf_params.get("unit") or "hour"),
        train_length=int(wf_params.get("trainLength") if wf_params.get("trainLength") is not None else wf_params.get("trainMonths") or 24),
        test_length=int(wf_params.get("testLength") if wf_params.get("testLength") is not None else wf_params.get("testMonths") or 6),
        warmup_duration=wf_params.get("warmupDuration"),
        pick_by=str(wf_params.get("pickBy") or "sharpe"),
        base_params=cfg.params,
        max_workers=strategy_settings.default_worker_count(),
        fx_events=tick_aux["fx_events"],
        funding_events=tick_aux["funding_events"],
        corporate_actions=tick_aux["corporate_actions"],
        session_boundaries=tick_aux["session_boundaries"],
        extra_series=tick_aux["extra_series"],
        fundamentals=tick_aux.get("fundamentals"),
    )


def _tick_lookahead(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
    *,
    cut_fraction: float = 0.6,
    tol: float = 1e-9,
) -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    min_ns, max_ns = _parquet_files_time_bounds_ns(tick_files)
    if max_ns <= min_ns:
        return {
            "status": "inconclusive",
            "scope": "code_only",
            "description": "Checks strategy code truncation consistency only (too few ticks to split).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }
    cut_ns = min_ns + int((max_ns - min_ns) * cut_fraction)
    full_cfg = dataclasses.replace(cfg, lightweight=False, output_tables_dir=None, risk_free_per_day=0.0)
    full_res = _run_tick_once(specs, full_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir)
    trunc_res = _run_tick_once(
        specs, full_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir,
        start_ns=min_ns, end_ns=cut_ns,
    )
    mismatches, max_eq_diff = _compare_tick_prefix(full_res, trunc_res, cut_ns, tol)
    cut_date = datetime.fromtimestamp(cut_ns / 1_000_000_000.0, tz=UTC).date().isoformat()
    return {
        "status": "clean" if not mismatches else "mismatch",
        "scope": "code_only",
        "description": (
            "Truncation consistency check on pure-tick strategy code "
            "(verifies decisions up to the cut timestamp do not depend on later ticks)."
        ),
        "cutBar": None,
        "cutTimeNs": cut_ns,
        "cutDate": cut_date,
        "maxEquityDiff": max_eq_diff,
        "mismatches": mismatches,
        "checkedAt": now_ms,
    }


def _tick_wf_lookahead(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
    wf_params: dict[str, Any],
    scratch_root: Path,
    *,
    cut_fraction: float = 0.75,
    tol: float = 1e-9,
) -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    min_ns, max_ns = _parquet_files_time_bounds_ns(tick_files)
    window_type = str(wf_params.get("windowType") or "rolling")
    unit = str(wf_params.get("unit") or "hour")
    train_len = int(wf_params.get("trainLength") if wf_params.get("trainLength") is not None else wf_params.get("trainMonths") or 24)
    test_len = int(wf_params.get("testLength") if wf_params.get("testLength") is not None else wf_params.get("testMonths") or 6)
    windows = _compute_time_walk_windows_ns(min_ns, max_ns, window_type=window_type, unit=unit, train_length=train_len, test_length=test_len)
    if not windows or max_ns <= min_ns:
        return {
            "status": "inconclusive",
            "scope": "walk_forward_selection_and_execution",
            "description": "Checks pure-tick Walk-Forward parameter selection and execution consistency on truncated data (too few windows).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }
    cut_ns = max(windows[0][3], min(max_ns - 1, min_ns + int((max_ns - min_ns) * cut_fraction)))
    if cut_ns >= max_ns:
        return {
            "status": "inconclusive",
            "scope": "walk_forward_selection_and_execution",
            "description": "Checks pure-tick Walk-Forward parameter selection and execution consistency (too few ticks after first OOS window).",
            "cutBar": None,
            "cutDate": None,
            "mismatches": [],
            "checkedAt": now_ms,
        }
    wf_cfg = dataclasses.replace(cfg, lightweight=False, output_tables_dir=None, risk_free_per_day=0.0)
    full_wf = _run_tick_wf_with_aux(
        specs, wf_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir, wf_params, scratch_root,
        start_ns=min_ns, end_ns=max_ns,
    )
    trunc_wf = _run_tick_wf_with_aux(
        specs, wf_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir, wf_params, scratch_root,
        start_ns=min_ns, end_ns=cut_ns,
    )
    mismatches: list[dict[str, Any]] = []
    for idx in range(min(len(full_wf["windows"]), len(trunc_wf["windows"]))):
        if full_wf["windows"][idx]["pickedParams"] != trunc_wf["windows"][idx]["pickedParams"]:
            mismatches.append({
                "kind": "picked_params",
                "window": idx + 1,
                "fullParams": full_wf["windows"][idx]["pickedParams"],
                "truncatedParams": trunc_wf["windows"][idx]["pickedParams"],
            })
    prefix_mismatches, max_eq_diff = _compare_tick_prefix(full_wf["runResult"], trunc_wf["runResult"], cut_ns, tol)
    mismatches.extend(prefix_mismatches)
    cut_date = datetime.fromtimestamp(cut_ns / 1_000_000_000.0, tz=UTC).date().isoformat()
    return {
        "status": "clean" if not mismatches else "mismatch",
        "scope": "walk_forward_selection_and_execution",
        "description": "Re-runs pure-tick Walk-Forward parameter selection and continuous execution on a truncated prefix.",
        "cutBar": None,
        "cutTimeNs": cut_ns,
        "cutDate": cut_date,
        "maxEquityDiff": max_eq_diff,
        "mismatches": mismatches,
        "checkedAt": now_ms,
    }


def _tick_wf_by_year(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
    wf_params: dict[str, Any],
    scratch_root: Path,
) -> dict[str, Any]:
    wf_raw = _run_tick_wf_with_aux(
        specs, dataclasses.replace(cfg, lightweight=False, output_tables_dir=None),
        tick_files, is_trade, tick_aux, source_code, entry_name, common_dir, wf_params, scratch_root,
    )
    oos_res = wf_raw["runResult"]
    if len(oos_res.daily_session_ids) == 0:
        return {"years": []}
    year_arr = np.array([date.fromordinal(int(o)).year for o in oos_res.daily_session_ids], dtype=np.int32)
    years_out: list[dict[str, Any]] = []
    for yr in sorted({int(y) for y in year_arr}):
        idxs = np.flatnonzero(year_arr == yr)
        if len(idxs) == 0:
            continue
        i0, i1 = int(idxs[0]), int(idxs[-1])
        seg_eq = oos_res.daily_equity[i0 : i1 + 2]
        yr_start_ns = int(datetime(yr, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000
        yr_end_ns = int(datetime(yr + 1, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000 - 1
        yr_pnls = [tr.pnl for tr in oos_res.trades if tr.exit_time_ns is not None and yr_start_ns <= tr.exit_time_ns <= yr_end_ns]
        yr_trades = sum(1 for tr in oos_res.trades if yr_start_ns <= tr.entry_time_ns <= yr_end_ns)
        yr_fees = sum(float(f.fee) for f in oos_res.fills if yr_start_ns <= f.fill_time_ns <= yr_end_ns)
        yr_tax = sum(float(f.tax) for f in oos_res.fills if yr_start_ns <= f.fill_time_ns <= yr_end_ns)
        yr_spread = sum(float(f.spread_cost) for f in oos_res.fills if yr_start_ns <= f.fill_time_ns <= yr_end_ns)
        yr_impact = sum(float(f.impact_cost) for f in oos_res.fills if yr_start_ns <= f.fill_time_ns <= yr_end_ns)
        yr_funding = sum(-float(row.amount) for row in oos_res.ledger if yr_start_ns <= row.time_ns <= yr_end_ns and row.kind == "funding")
        yr_swap = sum(-float(row.amount) for row in oos_res.ledger if yr_start_ns <= row.time_ns <= yr_end_ns and row.kind == "swap")
        yr_borrow = sum(-float(row.amount) for row in oos_res.ledger if yr_start_ns <= row.time_ns <= yr_end_ns and row.kind in ("borrow", "margin_interest"))
        yr_total_costs = yr_fees + yr_tax + yr_spread + yr_impact + yr_funding + yr_swap + yr_borrow
        yr_net = float(seg_eq[-1] - seg_eq[0]) if len(seg_eq) >= 2 else 0.0
        rf_raw = cfg.risk_free_per_day
        if isinstance(rf_raw, (int, float)):
            yr_rf: Any = float(rf_raw)
        elif rf_raw is not None:
            rf_arr = np.asarray(rf_raw, dtype=np.float64)
            if len(rf_arr) == len(oos_res.daily_session_ids):
                yr_rf = rf_arr[i0 : i1 + 1]
            elif rf_arr.size > 0 and np.isfinite(rf_arr).any():
                yr_rf = float(np.nanmean(rf_arr))
            else:
                yr_rf = 0.0
        else:
            yr_rf = 0.0
        st = M.run_statistics(
            seg_eq,
            cfg.annualization,
            yr_rf,
            pnls=yr_pnls,
            trades=max(yr_trades, len(yr_pnls)),
            costs=yr_total_costs,
        )
        years_out.append({
            "year": yr,
            "stats": st,
            "bars": int(len(idxs)),
            "finalEquity": float(seg_eq[-1]) if len(seg_eq) else float(cfg.initial_capital),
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
            "start": date.fromordinal(int(oos_res.daily_session_ids[i0])).isoformat(),
            "end": date.fromordinal(int(oos_res.daily_session_ids[i1])).isoformat(),
        })
    return {"years": years_out}


def _tick_by_year(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
) -> dict[str, Any]:
    min_ns, max_ns = _parquet_files_time_bounds_ns(tick_files)
    if max_ns < min_ns:
        return {"years": []}
    y0 = datetime.fromtimestamp(min_ns / 1_000_000_000.0, tz=UTC).year
    y1 = datetime.fromtimestamp(max_ns / 1_000_000_000.0, tz=UTC).year
    rows: list[dict[str, Any]] = []
    yr_cfg = dataclasses.replace(cfg, lightweight=False, output_tables_dir=None)
    for yr in range(y0, y1 + 1):
        s_ns = int(datetime(yr, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000
        e_ns = int(datetime(yr + 1, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000 - 1
        res = _run_tick_once(
            specs, yr_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir,
            start_ns=max(min_ns, s_ns), end_ns=min(max_ns, e_ns),
        )
        if int(res.ticks_processed or 0) <= 0:
            continue
        rows.append({
            "year": yr,
            "bars": len(res.daily_times_ns),
            "ticks": int(res.ticks_processed),
            "warmupBars": 0,
            "finalEquity": float(res.final_equity),
            "stats": res.stats,
            "costs": res.costs,
        })
    return {"years": rows}


def _tick_cost_sensitivity(
    specs: list[Any],
    cfg: Any,
    tick_files: list[tuple[str, int]],
    is_trade: bool,
    tick_aux: dict[str, Any],
    source_code: str,
    entry_name: str,
    common_dir: str,
    *,
    cost_multiples: list[float] | None = None,
    capitals: list[float] | None = None,
    wf_params: dict[str, Any] | None = None,
    scratch_root: Path | None = None,
) -> dict[str, Any]:
    is_wf = wf_params is not None and scratch_root is not None
    multiples = list(cost_multiples) if cost_multiples is not None else ([0.0, 0.5, 1.0, 1.5, 2.0] if is_wf else [0.0, 1.0, 2.0, 3.0])
    cap_list = (
        list(capitals)
        if capitals is not None
        else [float(cfg.initial_capital) * k for k in ((0.5, 1.0, 2.0, 5.0) if is_wf else (0.5, 1.0, 2.0))]
    )

    def _scenario(name: str, value: float, **override: Any) -> dict[str, Any]:
        sc_cfg = dataclasses.replace(cfg, lightweight=not is_wf, output_tables_dir=None, **override)
        if is_wf and wf_params is not None and scratch_root is not None:
            wf = _run_tick_wf_with_aux(
                specs, sc_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir, wf_params, scratch_root
            )
            oos_res, st = wf["runResult"], wf["stitchedStats"]
            return {
                name: value,
                "finalEquity": float(oos_res.final_equity),
                **{k: st.get(k) for k in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "trades")},
                "costsTotal": float((oos_res.costs or {}).get("total") or 0.0),
                "stats": st,
            }
        res = _run_tick_once(specs, sc_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir)
        return {
            name: value,
            "finalEquity": float(res.final_equity),
            **{k: res.stats.get(k) for k in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "trades")},
            "costsTotal": float((res.costs or {}).get("total") or 0.0),
        }

    mult_rows = [_scenario("costMultiple", float(m), cost_multiple=float(m)) for m in multiples]
    cap_rows = [_scenario("capital", float(c), initial_capital=float(c)) for c in cap_list]
    return {"costMultiples": mult_rows, "capitals": cap_rows}


async def analyze_tick_strategy_run(
    kind: str,
    args: dict[str, Any],
    run: dict[str, Any],
    services: Any,
    settings: dict[str, Any],
    *,
    freeze_id: str,
    event_mode: str,
    run_dir: Path,
    cell_params: dict[str, Any] | None,
    wf_params: dict[str, Any] | None,
    source_code: str,
    entry_name: str,
    common_dir: str,
    tick_files_loader: Any,
    minimal_report_data: Any,
    persist_report: Any,
    cell_result_fn: Any,
    extract_extra_fn: Any,
) -> dict[str, Any]:
    """Execute ``expand_cell``, ``lookahead``, ``by_year``, or ``strategy_cost_sensitivity`` on a pure-tick run."""
    run_cfg = dict(settings.get("run") or {})
    if not run_cfg.get("eventMode"):
        run_cfg["eventMode"] = event_mode
    limits_extra = await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "limits")
    ca_extra = await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "corporate_actions")
    freeze_row = await asyncio.to_thread(services.freeze_store.get, freeze_id)
    if isinstance(freeze_row, dict):
        strategy_inputs.require_corporate_actions_for_freeze(
            freeze_row.get("meta"),
            ca_extra=ca_extra,
            freeze_id=str(freeze_id),
        )
    freeze_instruments = ((freeze_row or {}).get("meta") or {}).get("instruments") or []
    terms_by_id = await strategy_specs.hydrate_terms_by_id(
        getattr(services, "ctx", None),
        freeze_instruments,
        extract_extra_fn(limits_extra),
        prehydrated=args.get("hydratedTermsById"),
    )
    specs, cfg, info, eff_run = await asyncio.to_thread(
        strategy_inputs.build_tick_specs_and_config,
        services.freeze_store, freeze_id, run_cfg, terms_by_id=terms_by_id,
    )
    cfg.params = {**dict(settings.get("params") or {}), **(cell_params or {})}
    tick_aux = await asyncio.to_thread(
        strategy_inputs.load_tick_aux_data_from_freeze,
        services.freeze_store, freeze_id, specs, info, eff_run,
    )
    tick_files, _, _ = await asyncio.to_thread(tick_files_loader, services.freeze_store, freeze_id, event_mode, specs)
    if not tick_files:
        raise ContractError("no_data", t("No real {kind} stream files were found in freeze {freeze_id}.", kind=event_mode, freeze_id=freeze_id))
    is_trade = event_mode == "trades"

    if kind == "expand_cell":
        if run.get("runKind") != "sweep":
            raise ContractError("invalid_input", t("expand_cell is only supported for sweep runs."))
        cell_idx = int(args["cell"])
        sweep_path = Path(run["directory"]) / "sweep.json"
        if not sweep_path.is_file():
            raise ContractError("not_found", t("Sweep data was not found for this run."))
        cells = json.loads(sweep_path.read_text(encoding="utf-8")).get("cells") or []
        if cell_idx < 0 or cell_idx >= len(cells):
            raise ContractError("invalid_input", t("Cell index {cell} is out of range.", cell=cell_idx))
        cell_info = cells[cell_idx]
        if cell_info["state"] != "completed":
            raise ContractError("conflict", t("This cell has no completed result and restorable parameters."))
        c_params = dict(cell_info.get("params") or {})

        def _build_tick_cell() -> dict[str, Any]:
            cell_dir = services.run_store.cell_dir(run["id"], cell_idx)
            tables_dir = cell_dir / "tables"
            tables_dir.mkdir(parents=True, exist_ok=True)
            cell_cfg = dataclasses.replace(
                cfg, lightweight=False, output_tables_dir=str(tables_dir), params={**cfg.params, **c_params}
            )
            res = _run_tick_once(specs, cell_cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir)
            report_cfg, rf_info, bench_prices, bench_label, bench_mode = strategy_inputs.prepare_tick_report_context(
                services.freeze_store, freeze_id, eff_run, res, cell_cfg
            )
            rep = build_report(
                res, minimal_report_data(specs, fundamentals=tick_aux.get("fundamentals")), report_cfg,
                settings={**settings, "params": cell_cfg.params, "run": eff_run}, freeze_id=freeze_id,
                until_latest=run.get("untilLatest", True), resolved_until=run.get("resolvedUntil"),
                benchmark_prices=bench_prices, benchmark_label=bench_label, benchmark_mode=bench_mode, risk_free_info=rf_info,
            )
            persist_report(cell_dir, rep, cell=cell_idx, params=c_params, reportBuilt=True)
            return cell_result_fn(run, cell_idx, {**rep, "params": c_params})

        return await asyncio.to_thread(_build_tick_cell)

    is_wf = run.get("runKind") == "walk_forward" and wf_params is not None
    scratch_root = getattr(services, "root", None)
    if kind == "lookahead":
        if is_wf and scratch_root is not None:
            assert wf_params is not None
            res = await asyncio.to_thread(
                _tick_wf_lookahead, specs, cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir, wf_params, scratch_root
            )
        else:
            res = await asyncio.to_thread(
                _tick_lookahead, specs, cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir
            )
        summary_kv: dict[str, Any] = {"lookahead": res["status"]}
    elif kind == "by_year":
        if is_wf and scratch_root is not None:
            assert wf_params is not None
            res = await asyncio.to_thread(
                _tick_wf_by_year, specs, cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir, wf_params, scratch_root
            )
        else:
            res = await asyncio.to_thread(
                _tick_by_year, specs, cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir
            )
        summary_kv = {"years": len(res.get("years") or [])}
    else:
        res = await asyncio.to_thread(
            _tick_cost_sensitivity, specs, cfg, tick_files, is_trade, tick_aux, source_code, entry_name, common_dir,
            cost_multiples=args.get("costMultiples"),
            capitals=args.get("capitals"),
            wf_params=wf_params if is_wf else None,
            scratch_root=scratch_root,
        )
        summary_kv = {"scenarios": len(res.get("costMultiples") or []) + len(res.get("capitals") or [])}

    analyses_dir = run_dir / "analyses"
    analyses_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(analyses_dir / f"{kind}.json", json.dumps(res, ensure_ascii=False))
    return {"runId": run["id"], "kind": kind, "data": res, "summary": build_run_summary_card(run, summary_kv)}
