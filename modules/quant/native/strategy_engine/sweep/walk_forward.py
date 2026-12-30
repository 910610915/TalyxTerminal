"""Anchored and Rolling bar Walk-Forward validation with continuous carried-position OOS execution."""
from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import uuid4

import numpy as np

if __package__ and __package__.count(".") >= 3:
    from ....backend.worker_pool import WorkspaceWorkerPool
else:
    from backend.worker_pool import WorkspaceWorkerPool  # type: ignore[import-not-found]

from ... import metrics as M
from ...i18n import t
from ..clock import ClockEngine
from ..loader import instantiate_strategy_from_source
from ..market_data import MarketData, market_data_arrays, market_data_meta
from ..types import EngineConfig, RunResult
from . import bar_sweep
from .grid import (
    _chunk_combos,
    _compute_wf_efficiency,
    _run_coro_sync,
    _step_calendar_timestamp,
    _validate_wf_params,
    expand_axes,
    parse_duration_ns,
)


def slice_market_data(data: MarketData, start_bar: int, end_bar: int) -> MarketData:
    """Slice ``MarketData`` to ``[start_bar, end_bar)`` zero-copy on arrays, filtering events cleanly."""
    sl = slice(start_bar, end_bar)
    o_ns = data.open_times_ns[sl]
    c_ns = data.close_times_ns[sl]
    if len(o_ns) == 0:
        raise ValueError("Empty MarketData slice.")
    min_ns, max_ns = int(o_ns.min()), int(c_ns[-1])

    ca_sliced = []
    for s_idx, acts in enumerate(data.corporate_actions):
        sess_col = data.session_ids[start_bar:end_bar, s_idx]
        s_min = int(sess_col.min())
        s_max = int(sess_col.max())
        ca_sliced.append([a for a in acts if s_min <= a.ex_session_id <= s_max])
    fe_sliced = [
        [e for e in evs if min_ns <= e.time_ns <= max_ns]
        for evs in data.funding_events
    ]
    known_ref = data.known_times_ns if data.known_times_ns is not None else data.close_times_ns
    sig_sliced: dict[str, dict[str, Any]] = {}
    for name, sig in data.signals.items():
        times = sig["times_ns"]
        mask = times <= known_ref[end_bar - 1]
        sig_sliced[name] = {
            "times_ns": times[mask],
            "values": {k: v[mask] for k, v in sig["values"].items()},
            "available": {k: v[mask] for k, v in sig["available"].items()},
        }

    return MarketData(
        specs=data.specs,
        open_times_ns=o_ns,
        close_times_ns=c_ns,
        session_ids=data.session_ids[sl],
        raw_open=data.raw_open[sl],
        raw_high=data.raw_high[sl],
        raw_low=data.raw_low[sl],
        raw_close=data.raw_close[sl],
        raw_volume=data.raw_volume[sl],
        raw_turnover=data.raw_turnover[sl],
        buy_volume=data.buy_volume[sl] if data.buy_volume is not None else None,
        sell_volume=data.sell_volume[sl] if data.sell_volume is not None else None,
        delta=data.delta[sl] if data.delta is not None else None,
        spread=data.spread[sl] if data.spread is not None else None,
        liq_long=data.liq_long[sl] if data.liq_long is not None else None,
        liq_short=data.liq_short[sl] if data.liq_short is not None else None,
        liq_total=data.liq_total[sl] if data.liq_total is not None else None,
        liq_net=data.liq_net[sl] if data.liq_net is not None else None,
        liq_count=data.liq_count[sl] if data.liq_count is not None else None,
        valid=data.valid[sl],
        mp=data.mp[sl],
        mv=data.mv[sl],
        bwd_open=data.bwd_open[sl],
        bwd_high=data.bwd_high[sl],
        bwd_low=data.bwd_low[sl],
        bwd_close=data.bwd_close[sl],
        bwd_volume=data.bwd_volume[sl],
        mark_open=data.mark_open[sl] if data.mark_open is not None else None,
        mark_high=data.mark_high[sl] if data.mark_high is not None else None,
        mark_low=data.mark_low[sl] if data.mark_low is not None else None,
        mark_close=data.mark_close[sl] if data.mark_close is not None else None,
        index_open=data.index_open[sl] if data.index_open is not None else None,
        index_high=data.index_high[sl] if data.index_high is not None else None,
        index_low=data.index_low[sl] if data.index_low is not None else None,
        index_close=data.index_close[sl] if data.index_close is not None else None,
        premium_open=data.premium_open[sl] if data.premium_open is not None else None,
        premium_high=data.premium_high[sl] if data.premium_high is not None else None,
        premium_low=data.premium_low[sl] if data.premium_low is not None else None,
        premium_close=data.premium_close[sl] if data.premium_close is not None else None,
        lower_limit=data.lower_limit[sl] if data.lower_limit is not None else None,
        upper_limit=data.upper_limit[sl] if data.upper_limit is not None else None,
        impact_vol=data.impact_vol[sl] if data.impact_vol is not None else None,
        impact_adv=data.impact_adv[sl] if data.impact_adv is not None else None,
        known_times_ns=data.known_times_ns[sl] if data.known_times_ns is not None else None,
        bar_open_times_ns=data.bar_open_times_ns[sl] if data.bar_open_times_ns is not None else None,
        bar_close_times_ns=data.bar_close_times_ns[sl] if data.bar_close_times_ns is not None else None,
        bar_known_times_ns=data.bar_known_times_ns[sl] if data.bar_known_times_ns is not None else None,
        fx_rates=data.fx_rates[sl] if data.fx_rates is not None else None,
        tax_fx_rates=data.tax_fx_rates[sl] if data.tax_fx_rates is not None else None,
        margin_fx_rates=data.margin_fx_rates[sl] if data.margin_fx_rates is not None else None,
        session_ends=data.session_ends[sl] if data.session_ends is not None else None,
        interest_days=data.interest_days,
        membership=data.membership[sl] if data.membership is not None else None,
        corporate_actions=ca_sliced,
        funding_events=fe_sliced,
        funding_warnings=[],
        data_warnings=[],
        signals=sig_sliced,
        extra_series=data.extra_series,
        fundamentals=data.fundamentals,
    )


def _derive_warmup_bars(
    data: MarketData,
    strategy_factory: Any,
    combos: list[dict[str, Any]],
    base_params: dict[str, Any],
    explicit_warmup: int | None,
) -> int:
    if explicit_warmup is not None:
        return max(0, int(explicit_warmup))
    if data.n_bars == 0:
        return 0
    probe_data = slice_market_data(data, 0, min(2, data.n_bars))
    max_warm = 0
    for combo in combos or [{}]:
        merged = {**base_params, **combo}
        try:
            probe_strat = strategy_factory(merged)
            probe_engine = ClockEngine(probe_data, probe_strat, EngineConfig(lightweight=True, params=merged, currency=data.specs[0].currency))
            if probe_engine._has_on_start and probe_engine.ctx is not None:
                from ..loader import _bind_q_params

                with _bind_q_params(merged, needed=True):
                    probe_strat.on_start(probe_engine.ctx)
            if probe_engine.ctx is not None:
                max_warm = max(max_warm, int(probe_engine.ctx.indicators.max_lookback))
        except Exception:  # noqa: BLE001  # ratchet-allow: skip failing user strategy combos during warmup lookback probe
            continue
    return max_warm


def _compute_walk_windows(
    open_times_ns: np.ndarray,
    *,
    window_type: str,
    train_months: int | None = None,
    test_months: int | None = None,
    unit: str = "month",
    train_length: int | None = None,
    test_length: int | None = None,
) -> list[tuple[int, int, int, int]]:
    """Return list of ``(train_start, train_end, test_start, test_end)`` bar index spans."""
    import pandas as pd

    u = str(unit or "month").strip().lower()
    if u not in ("hour", "day", "week", "month"):
        raise ValueError("Walk-forward unit must be 'hour', 'day', 'week', or 'month'.")
    tr_len = train_length if train_length is not None else train_months
    te_len = test_length if test_length is not None else test_months
    if len(open_times_ns) < 4:
        return []
    if tr_len is None or te_len is None or tr_len < 1 or te_len < 1:
        raise ValueError("Walk-forward window lengths must be positive.")
    first = pd.Timestamp(int(open_times_ns[0]), unit="ns", tz="UTC")

    def boundary(step: int) -> int:
        stamp = _step_calendar_timestamp(first, u, step)
        return int(np.searchsorted(open_times_ns, stamp.value))

    windows: list[tuple[int, int, int, int]] = []
    offset = 0
    while True:
        tr_s = 0 if window_type == "anchored" else boundary(offset)
        tr_e = boundary(offset + tr_len)
        if tr_e == len(open_times_ns):
            return windows
        te_e = boundary(offset + tr_len + te_len)
        if te_e > tr_e:
            if tr_e - tr_s < 2:
                raise ValueError("Insufficient training data before the next validation window.")
            windows.append((tr_s, tr_e, tr_e, te_e))
        offset += te_len


def window_rates(data: MarketData, config: EngineConfig, start_bar: int, end_bar: int) -> Any:
    """Use only session closes in the requested interval, excluding indicator warm-up."""
    rates = config.risk_free_per_day
    if np.ndim(rates) == 0:
        return rates
    rates_arr = np.asarray(rates)
    if data.session_ends is None:
        return rates_arr[start_bar:end_bar]
    ends = np.flatnonzero(data.session_ends)
    lo, hi = np.searchsorted(ends, [start_bar, end_bar])
    if (
        end_bar > start_bar
        and end_bar <= len(data.session_ends)
        and not bool(data.session_ends[end_bar - 1])
        and hi < len(rates_arr)
    ):
        hi = min(len(rates_arr), int(hi) + 1)
    return rates_arr[lo:hi]


def _eval_wf_combo_inproc(
    combo: dict[str, Any],
    tr_data: MarketData,
    tr_trade_from: int,
    tr_rates: Any,
    config: EngineConfig,
    base_params: dict[str, Any],
    strategy_factory: Any,
    *,
    magnifier_bars: Any = None,
    tick_parquet_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """Module-level helper (zero loop closure capture) for in-process walk-forward train evaluation."""
    merged = {**base_params, **combo}
    try:
        strat = strategy_factory(merged)
        tr_cfg = replace(
            config,
            lightweight=True,
            trade_from_bar=tr_trade_from,
            risk_free_per_day=tr_rates,
            params=merged,
        )
        eng = ClockEngine(tr_data, strat, tr_cfg, magnifier_bars=magnifier_bars)
        try:
            tr_res = eng.run(tick_parquet_files=tick_parquet_files, tick_is_trade=tick_is_trade)
        finally:
            eng.dispose()
        return combo, dict(tr_res.stats), None
    except (ValueError, RuntimeError, ArithmeticError, LookupError, TypeError) as exc:
        return combo, None, f"{type(exc).__name__}: {exc}"


def _eval_wf_combos_multiprocess(
    tr_data: MarketData,
    tr_trade_from: int,
    tr_rates: Any,
    combos: list[dict[str, Any]],
    config: EngineConfig,
    base_params: dict[str, Any],
    *,
    source: str,
    filename: str,
    common_dir: str | None,
    max_workers: int,
    magnifier_bars: Any = None,
    tick_parquet_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
) -> list[tuple[dict[str, Any], dict[str, Any] | None, str | None]]:
    """Evaluate a training window's parameter grid using multiprocess ``WorkspaceWorkerPool`` + shared memory."""
    tr_cfg = replace(
        config,
        lightweight=True,
        trade_from_bar=tr_trade_from,
        risk_free_per_day=tr_rates,
    )
    n_workers = max(1, min(int(max_workers), len(combos)))
    pool = WorkspaceWorkerPool(f"wf-{uuid4().hex[:8]}", max_workers=n_workers)
    blocks = pool.create_shared_arrays(market_data_arrays(tr_data))
    meta = market_data_meta(tr_data)
    chunks = _chunk_combos(combos, n_workers)

    async def _dispatch() -> dict[int, dict[str, Any]]:
        tasks = [
            asyncio.create_task(
                pool.submit(
                    bar_sweep.__name__,
                    "_execute_sweep_chunk",
                    {
                        "meta": meta,
                        "source": source,
                        "filename": filename,
                        "factory_module": None,
                        "factory_name": None,
                        "config": tr_cfg,
                        "base_params": base_params,
                        "common_dir": common_dir,
                        "chunk": ch,
                        "magnifier_bars": magnifier_bars,
                        "tick_parquet_files": tick_parquet_files,
                        "tick_is_trade": bool(tick_is_trade),
                    },
                    shared_blocks=blocks,
                )
            )
            for ch in chunks
        ]
        by_idx: dict[int, dict[str, Any]] = {}
        try:
            for fut in asyncio.as_completed(tasks):
                chunk_res = await fut
                for cell in chunk_res["cells"]:
                    by_idx[int(cell["index"])] = cell
        finally:
            pending = [tsk for tsk in tasks if not tsk.done()]
            for tsk in pending:
                tsk.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        return by_idx

    try:
        by_idx = _run_coro_sync(_dispatch())
    finally:
        for blk in blocks.values():
            pool.release_block(blk.name)
        pool.shutdown(timeout_s=3.0)

    out: list[tuple[dict[str, Any], dict[str, Any] | None, str | None]] = []
    for i, combo in enumerate(combos):
        cell = by_idx.get(i)
        if cell is None or cell.get("state") != "completed":
            out.append((combo, None, (cell or {}).get("error") or "unknown error"))
        else:
            out.append((combo, dict(cell.get("metrics") or {}), None))
    return out


def _build_wf_window_row(
    item: dict[str, Any],
    *,
    data: MarketData,
    config: EngineConfig,
    oos_result: RunResult,
    daily_open_ns: np.ndarray,
    eff_unit: str,
    pick_by: str,
    oos_rates: Any = None,
) -> dict[str, Any]:
    tr_s, tr_e, te_s, te_e = item["tr_s"], item["tr_e"], item["te_s"], item["te_e"]
    t_start_ns = int(data.open_times_ns[te_s])
    t_end_ns = int(data.open_times_ns[te_e - 1])
    mask = (daily_open_ns >= t_start_ns) & (daily_open_ns <= t_end_ns)
    idxs = np.flatnonzero(mask)
    win_trades = sum(
        1 for tr in oos_result.trades
        if tr.entry_bar is not None and te_s <= tr.entry_bar < te_e
    )
    win_closed_pnls = [
        tr.pnl for tr in oos_result.trades
        if tr.exit_bar is not None and te_s <= tr.exit_bar < te_e
    ]
    if len(idxs) > 0:
        first_i, last_i = int(idxs[0]), int(idxs[-1])
        seg_eq = oos_result.daily_equity[first_i : last_i + 2]
        if oos_rates is not None and np.ndim(oos_rates) > 0 and len(oos_rates) >= last_i + 1:
            win_rf: Any = np.asarray(oos_rates)[first_i : last_i + 1]
        else:
            win_rf = window_rates(data, config, te_s, te_e)
        if len(seg_eq) <= 2 or eff_unit == "hour":
            from ..runtime import compute_subdaily_stats

            win_stats, _, _, _ = compute_subdaily_stats(
                daily_equity=seg_eq,
                daily_returns=M.returns_of(seg_eq),
                annualization=config.annualization,
                risk_free_per_day=win_rf,
                closed_pnls=win_closed_pnls,
                total_trades=max(win_trades, len(win_closed_pnls)),
                total_traded_notional=0.0,
                total_costs=0.0,
                bar_open_times_ns=data.open_times_ns[te_s:te_e],
                bar_close_times_ns=data.close_times_ns[te_s:te_e],
                equity_curve=oos_result.equity_curve[te_s:te_e],
                trade_from_bar=0,
                initial_capital=float(oos_result.equity_curve[te_s - 1]) if te_s > 0 else config.initial_capital,
                specs=data.specs,
            )
        else:
            win_stats = M.run_statistics(
                seg_eq,
                config.annualization,
                win_rf,
                pnls=win_closed_pnls,
                trades=max(win_trades, len(win_closed_pnls)),
            )
    elif te_e > te_s:
        from ..runtime import compute_subdaily_stats

        init_eq = float(oos_result.equity_curve[te_s - 1]) if te_s > 0 else config.initial_capital
        seg_eq = np.array([init_eq, float(oos_result.equity_curve[te_e - 1])], dtype=np.float64)
        win_rf = window_rates(data, config, te_s, te_e)
        win_stats, _, _, _ = compute_subdaily_stats(
            daily_equity=seg_eq,
            daily_returns=M.returns_of(seg_eq),
            annualization=config.annualization,
            risk_free_per_day=win_rf,
            closed_pnls=win_closed_pnls,
            total_trades=max(win_trades, len(win_closed_pnls)),
            total_traded_notional=0.0,
            total_costs=0.0,
            bar_open_times_ns=data.open_times_ns[te_s:te_e],
            bar_close_times_ns=data.close_times_ns[te_s:te_e],
            equity_curve=oos_result.equity_curve[te_s:te_e],
            trade_from_bar=0,
            initial_capital=init_eq,
            specs=data.specs,
        )
    else:
        win_stats = {}

    best_score = item["best_score"]
    train_failures = item["train_failures"]
    return {
        "window": item["w_idx"] + 1,
        "trainFrom": int(data.open_times_ns[tr_s]) // 1_000_000,
        "trainTo": int(data.open_times_ns[tr_e - 1]) // 1_000_000,
        "testFrom": t_start_ns // 1_000_000,
        "testTo": t_end_ns // 1_000_000,
        "warmupBars": item["warmupBars"],
        "pickedParams": item["best_combo"],
        "pickedMetric": pick_by,
        "pickedValue": best_score if math.isfinite(best_score) else None,
        "sharpePicked": item["best_train_stats"].get("sharpe"),
        "sharpeTraded": win_stats.get("sharpe"),
        "oosReturn": win_stats.get("totalReturn"),
        "oosMaxDrawdown": win_stats.get("maxDrawdown"),
        "trades": int(win_trades),
        "handoffCloseCost": 0.0,
        "bankrupt": bool(oos_result.bankrupt and oos_result.bankrupt_bar is not None and oos_result.bankrupt_bar < te_e),
        "trainFailedCount": len(train_failures),
        **({"trainErrors": train_failures} if train_failures else {}),
    }


def run_walk_forward(
    data: MarketData,
    axes: list[dict[str, Any]],
    config: EngineConfig,
    *,
    strategy_factory: Any = None,
    source: str | None = None,
    filename: str = "<strategy>",
    common_dir: str | None = None,
    window_type: str = "rolling",
    train_months: int | None = 12,
    test_months: int | None = 3,
    unit: str = "month",
    train_length: int | None = None,
    test_length: int | None = None,
    warmup_bars: int | None = None,
    warmup_duration: str | None = None,
    pick_by: str = "sharpe",
    base_params: dict[str, Any] | None = None,
    max_workers: int = 4,
    include_run_result: bool = False,
    magnifier_bars: Any = None,
    tick_parquet_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
) -> dict[str, Any]:
    """Execute continuous carried-position Anchored or Rolling Walk-Forward validation."""
    _validate_wf_params(window_type, pick_by)
    if strategy_factory is None:
        if source is None:
            raise ValueError("run_walk_forward requires strategy_factory or source.")

        eff_cd = str(common_dir) if common_dir is not None else None

        def _from_source(
            params: dict[str, Any],
            _src: str = source,
            _fn: str = filename,
            _cd: str | None = eff_cd,
        ) -> Any:
            return instantiate_strategy_from_source(_src, params, filename=_fn, common_dir=_cd)

        strategy_factory = _from_source

    eff_unit = str(unit or "month").strip().lower()
    eff_train = int(train_length if train_length is not None else (train_months if train_months is not None else 12))
    eff_test = int(test_length if test_length is not None else (test_months if test_months is not None else 3))

    norm_axes, combos = expand_axes(axes)
    clock_ns = (
        data.open_times_ns
        if eff_unit in ("hour", "day", "week")
        else (data.daily_day_ids.astype(np.int64) - 719163) * 86_400_000_000_000
    )
    windows = _compute_walk_windows(
        clock_ns,
        window_type=window_type,
        unit=eff_unit,
        train_length=eff_train,
        test_length=eff_test,
    )
    if not windows:
        raise ValueError(
            f"too_few_windows: Date range is too short for the requested {eff_train} + {eff_test} ({eff_unit}) walk-forward windows."
        )

    base_params = {**config.params, **(base_params or {})}
    eff_explicit_warmup = warmup_bars
    if eff_explicit_warmup is None and warmup_duration:
        warm_ns = parse_duration_ns(warmup_duration)
        if warm_ns > 0 and len(data.open_times_ns) > 1:
            diffs = np.diff(data.open_times_ns)
            pos_diffs = diffs[diffs > 0]
            step_ns = int(np.median(pos_diffs)) if len(pos_diffs) > 0 else 86_400_000_000_000
            eff_explicit_warmup = max(1, int(math.ceil(warm_ns / max(1, step_ns))))
    derived_warmup = _derive_warmup_bars(data, strategy_factory, combos, base_params, eff_explicit_warmup)

    selected_windows: list[dict[str, Any]] = []
    segments: list[tuple[int, int, Any, dict[str, Any], int]] = []

    known_ns = data.known_times_ns if data.known_times_ns is not None else data.close_times_ns
    for w_idx, (tr_s, tr_e, te_s, te_e) in enumerate(windows):
        if known_ns[tr_e - 1] > data.open_times_ns[te_s]:
            raise ValueError("Training observations are not available before the next validation window.")

        tr_warm_s = max(0, tr_s - derived_warmup)
        tr_trade_from = tr_s - tr_warm_s
        tr_data = slice_market_data(data, tr_warm_s, tr_e)
        tr_rates = window_rates(data, config, tr_s, tr_e)

        if source is not None and max_workers > 1 and len(combos) >= 2:
            eval_results = _eval_wf_combos_multiprocess(
                tr_data,
                tr_trade_from,
                tr_rates,
                combos,
                config,
                base_params,
                source=source,
                filename=filename,
                common_dir=common_dir,
                max_workers=max_workers,
                magnifier_bars=magnifier_bars,
                tick_parquet_files=tick_parquet_files,
                tick_is_trade=tick_is_trade,
            )
        else:
            eval_results = [
                _eval_wf_combo_inproc(
                    c, tr_data, tr_trade_from, tr_rates, config, base_params, strategy_factory,
                    magnifier_bars=magnifier_bars,
                    tick_parquet_files=tick_parquet_files,
                    tick_is_trade=tick_is_trade,
                )
                for c in combos
            ]

        best_combo: dict[str, Any] | None = None
        best_score = -math.inf
        best_train_stats: dict[str, Any] = {}
        train_failures: list[dict[str, Any]] = []

        for combo, tr_stats, err in eval_results:
            if err is not None or tr_stats is None:
                train_failures.append({"params": combo, "error": err or "unknown error"})
                continue
            val = tr_stats.get(pick_by)
            if isinstance(val, (int, float)) and math.isfinite(val) and val > best_score:
                best_score = float(val)
                best_combo = combo
                best_train_stats = tr_stats

        if best_combo is None:
            if len(train_failures) == len(combos):
                sample_err = train_failures[0]["error"] if train_failures else "unknown error"
                raise ValueError(
                    f"Walk-Forward window {w_idx + 1}: all {len(combos)} train parameter combinations failed ({sample_err})."
                )
            raise ValueError(
                t(
                    "Window {window} has no comparable {metric} scores (ensure the strategy places trades during training).",
                    window=w_idx + 1,
                    metric=pick_by,
                )
            )

        oos_params = {**(base_params or {}), **best_combo}
        te_warm_len = te_s - max(0, te_s - derived_warmup)
        segments.append((te_s, te_e, strategy_factory(oos_params), oos_params, derived_warmup))
        selected_windows.append({
            "w_idx": w_idx,
            "tr_s": tr_s,
            "tr_e": tr_e,
            "te_s": te_s,
            "te_e": te_e,
            "warmupBars": te_warm_len,
            "best_combo": best_combo,
            "best_score": best_score,
            "best_train_stats": best_train_stats,
            "train_failures": train_failures,
        })

    oos_rates = window_rates(data, config, windows[0][2], windows[-1][3])
    oos_cfg = replace(
        config,
        lightweight=False,
        exit_at_end=False,
        trade_from_bar=windows[0][2],
        risk_free_per_day=oos_rates,
        params=segments[0][3],
    )
    cont_engine = ClockEngine(data, segments[0][2], oos_cfg, magnifier_bars=magnifier_bars)
    oos_result = cont_engine.run_continuous_segments(
        segments,
        tick_parquet_files=tick_parquet_files,
        tick_is_trade=tick_is_trade,
    )

    stitched_points: list[tuple[int, float]] = [
        (int(opened) // 1_000_000, float(eq))
        for opened, eq in zip(oos_result.daily_times_ns, oos_result.daily_equity[1:], strict=True)
    ]
    close_ns_arr = oos_result.daily_close_times_ns
    known_ns_arr = oos_result.daily_known_times_ns
    sess_ids_arr = oos_result.daily_session_ids
    stitched_close_ms = [int(closed) // 1_000_000 for closed in (close_ns_arr if close_ns_arr is not None else ())]
    stitched_known_ms = [int(known) // 1_000_000 for known in (known_ns_arr if known_ns_arr is not None else ())]
    stitched_dates = [date.fromordinal(int(sess)).isoformat() for sess in (sess_ids_arr if sess_ids_arr is not None else ())]

    daily_open_ns = oos_result.daily_times_ns
    window_rows = [
        _build_wf_window_row(
            item,
            data=data,
            config=config,
            oos_result=oos_result,
            daily_open_ns=daily_open_ns,
            eff_unit=eff_unit,
            pick_by=pick_by,
            oos_rates=oos_rates,
        )
        for item in selected_windows
    ]

    efficiency = _compute_wf_efficiency(window_rows)

    payload: dict[str, Any] = {
        "handoff": "continuous_carry",
        "windowType": window_type,
        "unit": eff_unit,
        "trainLength": eff_train,
        "testLength": eff_test,
        "trainMonths": eff_train if eff_unit == "month" else None,
        "testMonths": eff_test if eff_unit == "month" else None,
        "warmupBars": derived_warmup,
        "pickBy": pick_by,
        "axes": norm_axes,
        "windows": window_rows,
        "stitched": stitched_points,
        "stitchedDates": stitched_dates,
        "stitchedCloseTimes": stitched_close_ms,
        "stitchedKnownTimes": stitched_known_ms,
        "stitchedStats": dict(oos_result.stats),
        "efficiency": M.finite(efficiency),
        "totalHandoffCloseCost": 0.0,
        "oosStartBar": int(windows[0][2]),
        "oosEndBar": int(windows[-1][3]),
    }
    if include_run_result:
        payload["runResult"] = oos_result
    return payload
