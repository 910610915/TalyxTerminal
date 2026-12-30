"""Anchored and Rolling Walk-Forward directly on pure ``on_tick``/``on_trade`` streams via shared mmap."""
from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from ... import metrics as M
from ...i18n import t
from ..loader import instantiate_strategy_from_source
from ..types import EngineConfig, RunResult
from .grid import (
    _DAY_NS_SWEEP,
    _compute_wf_efficiency,
    _step_calendar_timestamp,
    _validate_wf_params,
    expand_axes,
    parse_duration_ns,
)
from .tick_sweep import build_tick_mmap_workspace, run_tick_mmap_sweep


def _compute_time_walk_windows_ns(
    start_ns: int,
    end_ns: int,
    *,
    window_type: str,
    unit: str,
    train_length: int,
    test_length: int,
) -> list[tuple[int, int, int, int]]:
    import pandas as pd

    u = str(unit or "hour").strip().lower()
    if u not in ("hour", "day", "week", "month"):
        raise ValueError("Walk-forward unit must be 'hour', 'day', 'week', or 'month'.")
    if train_length < 1 or test_length < 1 or end_ns <= start_ns:
        return []
    first = pd.Timestamp(int(start_ns), unit="ns", tz="UTC")

    def boundary(step: int) -> int:
        stamp = _step_calendar_timestamp(first, u, step)
        return int(stamp.as_unit("ns").value)

    windows: list[tuple[int, int, int, int]] = []
    offset = 0
    while True:
        tr_s = int(start_ns) if window_type == "anchored" else boundary(offset)
        tr_e = boundary(offset + train_length)
        if tr_e >= end_ns:
            break
        te_e = min(int(end_ns), boundary(offset + train_length + test_length))
        if te_e > tr_e:
            windows.append((tr_s, tr_e, tr_e, te_e))
        if te_e >= end_ns:
            break
        offset += test_length
    return windows


def _parquet_files_time_bounds_ns(parquet_files: list[tuple[str | Path, int]]) -> tuple[int, int]:
    """Read Parquet footer metadata to find global [min_ns, max_ns] via unified bounds reader."""
    from .._runtime_results import _read_parquet_ts_bounds

    _rows, lo, hi = _read_parquet_ts_bounds([(str(p), int(s)) for p, s in parquet_files])
    return int(lo), int(hi)


def _append_oos_points(
    oos_res: RunResult,
    stitched_points: list[tuple[int, float]],
    stitched_dates: list[str],
    stitched_close_ms: list[int],
    stitched_known_ms: list[int],
) -> None:
    if oos_res.subdaily_times_ns is not None and oos_res.subdaily_equity is not None and len(oos_res.subdaily_times_ns) > 0:
        for t_ns, eq in zip(oos_res.subdaily_times_ns, oos_res.subdaily_equity[1:], strict=False):
            t_ms = int(t_ns) // 1_000_000
            if stitched_points and stitched_points[-1][0] == t_ms:
                stitched_points[-1] = (t_ms, float(eq))
                continue
            stitched_points.append((t_ms, float(eq)))
            stitched_close_ms.append(t_ms)
            stitched_known_ms.append(t_ms)
            stitched_dates.append(datetime.fromtimestamp(t_ms / 1000.0, tz=UTC).date().isoformat())
    elif (
        len(oos_res.daily_times_ns) > 0
        and oos_res.daily_close_times_ns is not None
        and oos_res.daily_known_times_ns is not None
        and oos_res.daily_session_ids is not None
    ):
        for t_ns, eq, c_ns, k_ns, sid in zip(
            oos_res.daily_times_ns,
            oos_res.daily_equity[1:],
            oos_res.daily_close_times_ns,
            oos_res.daily_known_times_ns,
            oos_res.daily_session_ids,
            strict=True,
        ):
            t_ms = int(t_ns) // 1_000_000
            stitched_points.append((t_ms, float(eq)))
            stitched_close_ms.append(int(c_ns) // 1_000_000)
            stitched_known_ms.append(int(k_ns) // 1_000_000)
            stitched_dates.append(date.fromordinal(int(sid)).isoformat())


def _merge_plot_series(target: dict[tuple[str, str | None], dict[str, Any]], plots: list[dict[str, Any]]) -> None:
    for pl in plots:
        key = (str(pl.get("name") or ""), pl.get("instrument"))
        existing = target.get(key)
        if existing is None:
            target[key] = {
                **pl,
                "bar_indices": list(pl.get("bar_indices") or ()),
                "t": list(pl.get("t") or ()),
                "values": list(pl.get("values") or ()),
            }
        else:
            existing["bar_indices"].extend(pl.get("bar_indices") or ())
            existing["t"].extend(pl.get("t") or ())
            existing["values"].extend(pl.get("values") or ())


def _coalesce_tick_wf_timelines(
    oos_results: list[RunResult],
) -> tuple[list[int], list[int], list[float], list[int], list[float]]:
    daily_times: list[int] = []
    daily_sids: list[int] = []
    daily_eq: list[float] = []
    sub_times: list[int] = []
    sub_eq: list[float] = []
    for res in oos_results:
        if res.daily_session_ids is not None:
            for t_ns, sid, eq in zip(res.daily_times_ns, res.daily_session_ids, res.daily_equity[1:], strict=False):
                sid_i = int(sid)
                if daily_sids and daily_sids[-1] == sid_i:
                    daily_times[-1] = int(t_ns)
                    daily_eq[-1] = float(eq)
                else:
                    daily_times.append(int(t_ns))
                    daily_sids.append(sid_i)
                    daily_eq.append(float(eq))
        if res.subdaily_times_ns is not None and res.subdaily_equity is not None:
            for t_ns, eq in zip(res.subdaily_times_ns, res.subdaily_equity[1:], strict=False):
                t_i = int(t_ns)
                if sub_times and sub_times[-1] == t_i:
                    sub_eq[-1] = float(eq)
                else:
                    sub_times.append(t_i)
                    sub_eq.append(float(eq))
    return daily_times, daily_sids, daily_eq, sub_times, sub_eq


def _accumulate_tick_wf_windows(oos_results: list[RunResult]) -> dict[str, Any]:
    fills: list[Any] = []
    orders_by_id: dict[int, Any] = {}
    trades: list[Any] = []
    ledger: list[Any] = []
    closed_pnls: list[float] = []
    logs: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    plots_by_key: dict[tuple[str, str | None], dict[str, Any]] = {}
    user_stats: dict[str, float] = {}
    intraday = {
        "maxDrawdown": 0.0,
        "peakGrossExposure": 0.0,
        "peakNetExposureAbs": 0.0,
        "peakMarginUsed": 0.0,
        "peakMaintMargin": 0.0,
        "barCount": 0,
    }
    assumptions = {"stopFirst": 0, "jointExtremes": 0, "hedgedOhlcAmbiguity": 0}
    ticks_processed = 0
    callbacks_dispatched = 0
    bankrupt = False
    bankruptcy_deficit = 0.0
    bankrupt_bar: int | None = None

    last_idx = len(oos_results) - 1
    for w_i, res in enumerate(oos_results):
        fills.extend(res.fills)
        for o in res.orders:
            orders_by_id[int(o.order_id)] = o
        trades.extend(res.trades if w_i == last_idx else (tr for tr in res.trades if tr.exit_time_ns is not None))
        ledger.extend(res.ledger)
        closed_pnls.extend(res.closed_pnls)
        logs.extend(res.logs)
        warnings.extend(res.warnings)
        user_stats.update(res.user_stats)
        _merge_plot_series(plots_by_key, res.plots)
        ticks_processed += int(res.ticks_processed)
        callbacks_dispatched += int(res.callbacks_dispatched)
        im = res.intraday_metrics or {}
        intraday["maxDrawdown"] = min(intraday["maxDrawdown"], float(im.get("maxDrawdown") or 0.0))
        for k in ("peakGrossExposure", "peakNetExposureAbs", "peakMarginUsed", "peakMaintMargin"):
            intraday[k] = max(intraday[k], float(im.get(k) or 0.0))
        intraday["barCount"] += int(im.get("barCount") or 0)
        for k in assumptions:
            assumptions[k] += int((res.assumptions or {}).get(k) or 0)
        if res.bankrupt:
            bankrupt = True
            bankruptcy_deficit = min(bankruptcy_deficit, min(0.0, float(res.bankruptcy_deficit)))
            if bankrupt_bar is None:
                bankrupt_bar = res.bankrupt_bar

    return {
        "fills": fills,
        "orders": [orders_by_id[oid] for oid in sorted(orders_by_id)],
        "trades": trades,
        "ledger": ledger,
        "closed_pnls": closed_pnls,
        "logs": logs,
        "warnings": warnings,
        "plots": list(plots_by_key.values()),
        "user_stats": user_stats,
        "intraday": intraday,
        "assumptions": assumptions,
        "ticks_processed": ticks_processed,
        "callbacks_dispatched": callbacks_dispatched,
        "bankrupt": bankrupt,
        "bankruptcy_deficit": bankruptcy_deficit,
        "bankrupt_bar": bankrupt_bar,
    }


def _stitch_tick_wf_results(
    oos_results: list[RunResult],
    *,
    config: EngineConfig,
    subdaily_bucket_ns: int,
    specs: Any = None,
) -> RunResult:
    """Combine ALL OOS tick walk-forward window results into ONE continuous RunResult."""
    from ..runtime import compute_subdaily_stats

    last_res = oos_results[-1]
    init_cap = float(config.initial_capital)
    acc = _accumulate_tick_wf_windows(oos_results)
    daily_times_l, daily_sids_l, daily_eq_l, sub_times_l, sub_eq_l = _coalesce_tick_wf_timelines(oos_results)

    daily_times_ns = np.asarray(daily_times_l, dtype=np.int64)
    daily_session_ids = np.asarray(daily_sids_l, dtype=np.int32)
    daily_equity = np.asarray([init_cap, *daily_eq_l], dtype=np.float64)
    daily_returns = M.returns_of(daily_equity)

    sub_times_ns = np.asarray(sub_times_l, dtype=np.int64)
    sub_pts = np.asarray(sub_eq_l, dtype=np.float64)
    sub_eq = np.asarray([init_cap, *sub_eq_l], dtype=np.float64)
    eff_bucket_ns = int(last_res.subdaily_bucket_ns or subdaily_bucket_ns)

    final_eq = float(last_res.final_equity)
    total_traded = float(last_res.traded_notional)
    costs = dict(last_res.costs)
    total_costs = float(costs.get("total") or 0.0)
    net_pnl = final_eq - init_cap
    costs["net"] = net_pnl
    costs["gross"] = net_pnl + total_costs

    open_end_count = sum(1 for tr in last_res.trades if tr.exit_time_ns is None)
    stats, sub_eq_out, sub_ret_out, sub_bns_out = compute_subdaily_stats(
        daily_equity=daily_equity,
        daily_returns=daily_returns,
        annualization=config.annualization,
        risk_free_per_day=config.risk_free_per_day,
        closed_pnls=acc["closed_pnls"],
        total_trades=len(acc["closed_pnls"]) + open_end_count,
        total_traded_notional=total_traded,
        total_costs=total_costs,
        subdaily_equity=sub_eq,
        subdaily_times_ns=sub_times_ns,
        subdaily_bucket_ns=eff_bucket_ns,
        initial_capital=init_cap,
        specs=specs,
    )
    im = acc["intraday"]
    stats.update(
        bankrupt=acc["bankrupt"],
        bankruptcyDeficit=acc["bankruptcy_deficit"],
        intradayMaxDrawdown=im["maxDrawdown"],
        intradayPeakGrossExposure=im["peakGrossExposure"],
        intradayPeakMargin=im["peakMarginUsed"],
    )
    return RunResult(
        initial_capital=init_cap,
        final_equity=final_eq,
        currency=last_res.currency,
        annualization=config.annualization,
        bankrupt=acc["bankrupt"],
        bankruptcy_deficit=acc["bankruptcy_deficit"],
        bankrupt_bar=acc["bankrupt_bar"],
        bar_open_times_ns=sub_times_ns,
        equity_curve=sub_pts,
        daily_times_ns=daily_times_ns,
        daily_equity=daily_equity,
        daily_returns=daily_returns,
        stats=stats,
        costs=costs,
        warnings=acc["warnings"],
        fills=acc["fills"],
        orders=acc["orders"],
        trades=acc["trades"],
        ledger=acc["ledger"],
        plots=acc["plots"],
        user_stats=acc["user_stats"],
        logs=acc["logs"],
        rebalances=[],
        daily_close_times_ns=daily_times_ns,
        daily_known_times_ns=daily_times_ns,
        daily_session_ids=daily_session_ids,
        traded_notional=total_traded,
        closed_pnls=acc["closed_pnls"],
        intraday_metrics=im,
        subdaily_times_ns=sub_times_ns,
        subdaily_equity=sub_eq_out,
        subdaily_returns=sub_ret_out,
        subdaily_bucket_ns=sub_bns_out,
        streamed_tables_dir=None,
        fills_total=len(acc["fills"]),
        orders_total=len(acc["orders"]),
        trades_total=len(acc["trades"]),
        ledger_total=len(acc["ledger"]),
        ticks_processed=acc["ticks_processed"],
        callbacks_dispatched=acc["callbacks_dispatched"],
        cancelled=any(r.cancelled for r in oos_results),
        assumptions=acc["assumptions"],
        engine_build_id=last_res.engine_build_id,
    )


def _event_ts_ns(ev: Any, *, is_ca: bool = False) -> int:
    if isinstance(ev, dict):
        keys = ("ex_time_ns", "exTimeNs", "time_ns", "ts_ns", "timeNs") if is_ca else ("time_ns", "ts_ns", "timeNs")
        for k in keys:
            v = ev.get(k)
            if v is not None:
                iv = int(v)
                if not is_ca or iv > 0:
                    return iv
        if is_ca:
            sid = ev.get("ex_session_id") or ev.get("exSessionId")
            if sid is not None:
                return (int(sid) - 719_163) * _DAY_NS_SWEEP
            ex_d = ev.get("ex_date") or ev.get("exDate")
            if ex_d:
                return (date.fromisoformat(str(ex_d)).toordinal() - 719_163) * _DAY_NS_SWEEP
        return 0
    keys = ("ex_time_ns", "time_ns", "ts_ns") if is_ca else ("time_ns", "ts_ns")
    for k in keys:
        v = getattr(ev, k, None)
        if v is not None:
            iv = int(v)
            if not is_ca or iv > 0:
                return iv
    if is_ca:
        sid = getattr(ev, "ex_session_id", None)
        if sid is not None:
            return (int(sid) - 719_163) * _DAY_NS_SWEEP
        ex_d = getattr(ev, "ex_date", None)
        if ex_d:
            return (date.fromisoformat(str(ex_d)).toordinal() - 719_163) * _DAY_NS_SWEEP
    return 0


def _is_single_aux_item(item: Any) -> bool:
    if isinstance(item, dict):
        return any(k in item for k in ("time_ns", "ts_ns", "timeNs", "ex_date", "exDate", "ex_session_id", "ex_time_ns"))
    return any(hasattr(item, k) for k in ("time_ns", "ts_ns", "ex_date", "ex_session_id", "ex_time_ns"))


def _slice_aux_seq(
    seq: Any,
    start_ns: int,
    end_ns: int,
    *,
    keep_latest_before: bool = False,
    is_ca: bool = False,
) -> Any:
    if seq is None:
        return None
    items = list(seq)
    if not items:
        return []

    def _filter_list(evs: list[Any]) -> list[Any]:
        latest_before: tuple[int, Any] | None = None
        in_win: list[Any] = []
        for ev in evs:
            t_ev = _event_ts_ns(ev, is_ca=is_ca)
            if t_ev < start_ns:
                if keep_latest_before and (latest_before is None or t_ev >= latest_before[0]):
                    latest_before = (t_ev, ev)
            elif t_ev < end_ns:
                in_win.append(ev)
        return ([latest_before[1], *in_win] if latest_before is not None else in_win)

    if _is_single_aux_item(items[0]):
        if not keep_latest_before:
            return _filter_list(items)
        by_sym_latest: dict[int, tuple[int, Any]] = {}
        in_win: list[Any] = []
        for ev in items:
            t_ev = _event_ts_ns(ev, is_ca=is_ca)
            if t_ev < start_ns:
                s_idx = int(ev.get("symbol_idx", ev.get("symbolIdx", 0)) if isinstance(ev, dict) else getattr(ev, "symbol_idx", 0))
                prev = by_sym_latest.get(s_idx)
                if prev is None or t_ev >= prev[0]:
                    by_sym_latest[s_idx] = (t_ev, ev)
            elif t_ev < end_ns:
                in_win.append(ev)
        prefix = [pair[1] for _s, pair in sorted(by_sym_latest.items())]
        return [*prefix, *in_win]

    return [_filter_list(list(sub)) for sub in items]


def _slice_tick_aux_window(tick_aux: dict[str, Any], start_ns: int, end_ns: int) -> dict[str, Any]:
    return {
        "fx_events": _slice_aux_seq(tick_aux.get("fx_events"), start_ns, end_ns, keep_latest_before=True),
        "funding_events": _slice_aux_seq(tick_aux.get("funding_events"), start_ns, end_ns, keep_latest_before=False),
        "corporate_actions": _slice_aux_seq(tick_aux.get("corporate_actions"), start_ns, end_ns, keep_latest_before=False, is_ca=True),
        "session_boundaries": _slice_aux_seq(tick_aux.get("session_boundaries"), start_ns, end_ns, keep_latest_before=True),
        "mark_events": _slice_aux_seq(tick_aux.get("mark_events"), start_ns, end_ns, keep_latest_before=True),
        "index_events": _slice_aux_seq(tick_aux.get("index_events"), start_ns, end_ns, keep_latest_before=True),
        "extra_series": tick_aux.get("extra_series"),
        "signals": tick_aux.get("signals"),
        "fundamentals": tick_aux.get("fundamentals"),
    }


def _run_tick_wf_window(
    w_idx: int,
    bounds: tuple[int, int, int, int],
    *,
    specs: list[Any],
    axes: list[dict[str, Any]],
    config: EngineConfig,
    parquet_files: list[tuple[str | Path, int]],
    scratch_root: str | Path,
    shared_mmap_path: str | None,
    source: str,
    filename: str,
    common_dir: Path | str | None,
    is_trade: bool,
    eff_start_ns: int,
    warm_ns: int,
    warmup_duration: str | None,
    pick_by: str,
    eff_base: dict[str, Any],
    max_workers: int,
    subdaily_bucket_ns: int,
    carry_snapshot: str | None,
    carry_equity: float,
    tick_aux: dict[str, Any],
    cancel_token: Any,
) -> tuple[dict[str, Any], RunResult, str]:
    from ..runtime import RustClockEngine

    tr_s, tr_e, te_s, te_e = bounds
    tr_warm_start = max(eff_start_ns, tr_s - warm_ns) if warm_ns > 0 else None
    tr_aux = _slice_tick_aux_window(tick_aux, tr_warm_start if tr_warm_start is not None else tr_s, tr_e)
    tr_sweep_res = run_tick_mmap_sweep(
        specs,
        axes,
        replace(config, lightweight=True),
        mmap_path=shared_mmap_path,
        parquet_files=None if shared_mmap_path is not None else parquet_files,
        scratch_root=scratch_root,
        is_trade=is_trade,
        start_ns=tr_s,
        end_ns=tr_e,
        warmup_start_ns=tr_warm_start,
        source=source,
        filename=filename,
        common_dir=common_dir,
        base_params=eff_base,
        metric=pick_by,
        max_workers=max_workers,
        subdaily_bucket_ns=subdaily_bucket_ns,
        cancel_token=cancel_token,
        **tr_aux,
    )
    best = tr_sweep_res.get("best")
    if best is None:
        raise ValueError(
            t(
                "Window {window} has no comparable {metric} scores (ensure the strategy places trades during training).",
                window=w_idx + 1,
                metric=pick_by,
            )
        )
    best_params = dict(best["params"])
    best_cell = tr_sweep_res["cells"][int(best["index"])]
    sharpe_picked = (best_cell.get("metrics") or {}).get("sharpe")
    merged_oos = {**eff_base, **best_params}
    eff_common_dir = str(common_dir) if common_dir is not None else None
    oos_strat = instantiate_strategy_from_source(source, merged_oos, filename=filename, common_dir=eff_common_dir)
    oos_cfg = replace(
        config,
        initial_capital=carry_equity,
        lightweight=False,
        exit_at_end=False,
        params=merged_oos,
        output_tables_dir=None,
    )
    oos_warm_start = max(eff_start_ns, te_s - warm_ns) if warm_ns > 0 else None
    oos_aux = _slice_tick_aux_window(tick_aux, oos_warm_start if oos_warm_start is not None else te_s, te_e)
    eng = RustClockEngine(None, oos_strat, oos_cfg, specs=specs, **oos_aux)
    try:
        if shared_mmap_path is not None:
            oos_res = eng.run_tick_mmap(
                shared_mmap_path,
                start_ns=te_s,
                end_ns=te_e,
                warmup_start_ns=oos_warm_start,
                carry_snapshot=carry_snapshot,
                subdaily_bucket_ns=subdaily_bucket_ns,
            )
        else:
            oos_res = eng.run_tick_parquet(
                [(str(p), int(s)) for p, s in parquet_files],
                is_trade=is_trade,
                start_ns=te_s,
                end_ns=te_e,
                warmup_start_ns=oos_warm_start,
                carry_snapshot=carry_snapshot,
                subdaily_bucket_ns=subdaily_bucket_ns,
            )
        next_snapshot = eng.snapshot_json()
    finally:
        eng.dispose()
    row = {
        "window": w_idx + 1,
        "trainFrom": tr_s // 1_000_000,
        "trainTo": tr_e // 1_000_000,
        "testFrom": te_s // 1_000_000,
        "testTo": te_e // 1_000_000,
        "warmupDuration": warmup_duration,
        "pickedParams": best_params,
        "pickedMetric": pick_by,
        "pickedValue": best.get("value"),
        "sharpePicked": sharpe_picked,
        "sharpeTraded": oos_res.stats.get("sharpe"),
        "oosReturn": oos_res.stats.get("totalReturn"),
        "oosMaxDrawdown": oos_res.stats.get("maxDrawdown"),
        "trades": int(oos_res.stats.get("trades") or 0),
        "handoffCloseCost": 0.0,
        "bankrupt": bool(oos_res.bankrupt),
    }
    return row, oos_res, next_snapshot


def _format_tick_wf_result(
    *,
    is_trade: bool,
    window_type: str,
    unit: str,
    train_length: int,
    test_length: int,
    warmup_duration: str | None,
    pick_by: str,
    norm_axes: list[dict[str, Any]],
    window_rows: list[dict[str, Any]],
    stitched_points: list[tuple[int, float]],
    stitched_dates: list[str],
    stitched_close_ms: list[int],
    stitched_known_ms: list[int],
    stitched_res: RunResult,
) -> dict[str, Any]:
    return {
        "handoff": "continuous_carry",
        "eventMode": "trades" if is_trade else "quotes",
        "windowType": window_type,
        "unit": unit,
        "trainLength": int(train_length),
        "testLength": int(test_length),
        "warmupDuration": warmup_duration,
        "pickBy": pick_by,
        "axes": norm_axes,
        "windows": window_rows,
        "stitched": stitched_points,
        "stitchedDates": stitched_dates,
        "stitchedCloseTimes": stitched_close_ms,
        "stitchedKnownTimes": stitched_known_ms,
        "stitchedStats": dict(stitched_res.stats),
        "efficiency": M.finite(_compute_wf_efficiency(window_rows)),
        "totalHandoffCloseCost": 0.0,
        "runResult": stitched_res,
    }


def _execute_tick_wf_windows(
    windows: list[tuple[int, int, int, int]],
    *,
    parquet_files: list[tuple[str | Path, int]],
    scratch_root: str | Path,
    is_trade: bool,
    eff_start_ns: int,
    end_ns: int | None,
    config: EngineConfig,
    window_kwargs: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[RunResult], list[tuple[int, float]], list[str], list[int], list[int]]:
    window_rows: list[dict[str, Any]] = []
    stitched_points: list[tuple[int, float]] = []
    stitched_dates: list[str] = []
    stitched_close_ms: list[int] = []
    stitched_known_ms: list[int] = []
    oos_results: list[RunResult] = []
    carry_snapshot: str | None = None
    carry_equity = float(config.initial_capital)

    shared_mmap_meta = build_tick_mmap_workspace(
        parquet_files,
        scratch_root,
        is_trade=is_trade,
        start_ns=eff_start_ns,
        end_ns=int(end_ns) if end_ns is not None else None,
    )
    shared_mmap_path = str(shared_mmap_meta["path"])
    shared_mmap_dir = Path(shared_mmap_meta["mmapDir"])
    try:
        for w_idx, bounds in enumerate(windows):
            row, oos_res, carry_snapshot = _run_tick_wf_window(
                w_idx,
                bounds,
                parquet_files=parquet_files,
                scratch_root=scratch_root,
                shared_mmap_path=shared_mmap_path,
                is_trade=is_trade,
                eff_start_ns=eff_start_ns,
                config=config,
                carry_snapshot=carry_snapshot,
                carry_equity=carry_equity,
                **window_kwargs,
            )
            carry_equity = float(oos_res.final_equity)
            oos_results.append(oos_res)
            _append_oos_points(oos_res, stitched_points, stitched_dates, stitched_close_ms, stitched_known_ms)
            window_rows.append(row)
    finally:
        if shared_mmap_dir.exists():
            shutil.rmtree(shared_mmap_dir)
    return window_rows, oos_results, stitched_points, stitched_dates, stitched_close_ms, stitched_known_ms


def run_tick_walk_forward(
    specs: list[Any],
    axes: list[dict[str, Any]],
    config: EngineConfig,
    *,
    parquet_files: list[tuple[str | Path, int]],
    scratch_root: str | Path,
    source: str,
    filename: str = "<tick_strategy>",
    common_dir: Path | str | None = None,
    is_trade: bool = False,
    start_ns: int | None = None,
    end_ns: int | None = None,
    window_type: str = "rolling",
    unit: str = "hour",
    train_length: int = 24,
    test_length: int = 6,
    warmup_duration: str | None = None,
    pick_by: str = "sharpe",
    base_params: dict[str, Any] | None = None,
    max_workers: int = 4,
    subdaily_bucket_ns: int = 300_000_000_000,
    fx_events: Any = None,
    funding_events: Any = None,
    corporate_actions: Any = None,
    session_boundaries: Any = None,
    mark_events: Any = None,
    index_events: Any = None,
    extra_series: dict[str, Any] | None = None,
    signals: dict[str, Any] | None = None,
    fundamentals: Any = None,
    cancel_token: Any = None,
) -> dict[str, Any]:
    """Run Anchored/Rolling Walk-Forward directly on pure ``on_tick``/``on_trade`` streams via shared read-only mmap."""
    _validate_wf_params(window_type, pick_by)
    norm_axes, combos = expand_axes(axes)
    if not combos:
        raise ValueError("Tick walk-forward produced zero parameter combinations.")

    eff_cancel = cancel_token if cancel_token is not None else config.cancel_token
    file_start_ns, file_end_ns = _parquet_files_time_bounds_ns(parquet_files)
    eff_start_ns = int(start_ns if start_ns is not None else file_start_ns)
    eff_end_ns = int(end_ns if end_ns is not None else file_end_ns)
    windows = _compute_time_walk_windows_ns(
        eff_start_ns, eff_end_ns, window_type=window_type, unit=unit,
        train_length=int(train_length), test_length=int(test_length),
    )
    if not windows:
        raise ValueError(
            f"too_few_windows: Tick range is too short for {train_length} + {test_length} ({unit}) walk-forward windows."
        )

    window_rows, oos_results, stitched_points, stitched_dates, stitched_close_ms, stitched_known_ms = _execute_tick_wf_windows(
        windows,
        parquet_files=parquet_files,
        scratch_root=scratch_root,
        is_trade=is_trade,
        eff_start_ns=eff_start_ns,
        end_ns=end_ns,
        config=config,
        window_kwargs={
            "specs": specs, "axes": axes, "source": source, "filename": filename, "common_dir": common_dir,
            "warm_ns": parse_duration_ns(warmup_duration), "warmup_duration": warmup_duration,
            "pick_by": pick_by, "eff_base": {**config.params, **(base_params or {})},
            "max_workers": max_workers, "subdaily_bucket_ns": subdaily_bucket_ns,
            "tick_aux": {
                "fx_events": fx_events, "funding_events": funding_events,
                "corporate_actions": corporate_actions, "session_boundaries": session_boundaries,
                "mark_events": mark_events, "index_events": index_events,
                "extra_series": extra_series, "signals": signals,
                "fundamentals": fundamentals,
            },
            "cancel_token": eff_cancel,
        },
    )
    stitched_res = _stitch_tick_wf_results(oos_results, config=config, subdaily_bucket_ns=subdaily_bucket_ns, specs=specs)
    return _format_tick_wf_result(
        is_trade=is_trade, window_type=window_type, unit=unit,
        train_length=train_length, test_length=test_length,
        warmup_duration=warmup_duration, pick_by=pick_by, norm_axes=norm_axes,
        window_rows=window_rows, stitched_points=stitched_points, stitched_dates=stitched_dates,
        stitched_close_ms=stitched_close_ms, stitched_known_ms=stitched_known_ms, stitched_res=stitched_res,
    )
