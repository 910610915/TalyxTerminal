"""Workspace-isolated ``shared_memory`` sweep runner, Walk-Forward (Anchored/Rolling),
estimated Frobenius DSR, and neutral sweep grid helpers (E5 / C10).
"""
from __future__ import annotations

import asyncio
import itertools
import math
import os
from dataclasses import replace
from datetime import date
from typing import Any

import numpy as np

if __package__ and __package__.count(".") >= 2:
    from ...backend.worker_pool import WorkspaceWorkerPool
else:
    from backend.worker_pool import WorkspaceWorkerPool
from .. import metrics as M
from ..i18n import t
from .clock import ClockEngine
from .loader import instantiate_strategy_from_source
from .market_data import MarketData, market_data_arrays, market_data_from_shared, market_data_meta
from .types import EngineConfig

# ── Grid helpers (neutral, zero red/green thresholds) ─────────────────────────

def expand_axes(axes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize sweep axes and expand Cartesian product of parameter combinations."""
    normalized: list[dict[str, Any]] = []
    for axis in axes:
        name = str(axis["name"]).strip()
        if not name:
            raise ValueError("Sweep axis name cannot be empty.")
        vals = axis.get("values")
        if isinstance(vals, list) and vals:
            values = list(vals)
        elif axis.get("start") is not None and axis.get("stop") is not None and axis.get("step"):
            start = float(axis["start"])
            stop = float(axis["stop"])
            step = float(axis["step"])
            if step <= 0.0:
                raise ValueError(f"Sweep axis '{name}' step must be positive.")
            count = int(math.floor((stop - start) / step + 1e-12)) + 1
            if count <= 0:
                raise ValueError(f"Sweep axis '{name}' produces zero values.")
            all_int = all(
                isinstance(x, int) and not isinstance(x, bool)
                for x in (axis["start"], axis["stop"], axis["step"])
            )
            values = [
                int(round(start + i * step)) if all_int else round(start + i * step, 10)
                for i in range(count)
            ]
        else:
            raise ValueError(f"Sweep axis '{name}' requires 'values' or 'start'/'stop'/'step'.")
        normalized.append({
            "name": name,
            "values": values,
            **({"label": axis["label"]} if axis.get("label") else {}),
            **({"type": axis["type"]} if axis.get("type") else {}),
        })

    combos: list[dict[str, Any]] = []
    names = [a["name"] for a in normalized]
    for prod in itertools.product(*(a["values"] for a in normalized)):
        combos.append(dict(zip(names, prod, strict=True)))
    return normalized, combos


def sweep_neighbours(axes: list[dict[str, Any]], cells: list[dict[str, Any]], index: int, metric: str = "sharpe") -> dict[str, Any]:
    """Neutral smoothness summary of 1-step grid neighbours around cell ``index`` (zero pass/fail thresholds)."""
    own = next((c for c in cells if c["index"] == index), None)
    if own is None:
        return {"total": 0, "ran": 0, "values": [], "own": None, "mean": None, "ratio": None}

    def _pos(axis: dict[str, Any], val: Any) -> int | None:
        for i, item in enumerate(axis["values"]):
            if item == val:
                return i
        return None

    places = [_pos(axis, own["params"].get(axis["name"])) for axis in axes]
    if any(p is None for p in places):
        return {"total": 0, "ran": 0, "values": [], "own": None, "mean": None, "ratio": None}

    steps = [
        [p + d for d in (-1, 0, 1) if 0 <= p + d < len(axis["values"])]
        for axis, p in zip(axes, places, strict=True)
    ]
    by_place = {
        tuple(_pos(axis, c["params"].get(axis["name"])) for axis in axes): c
        for c in cells
    }
    values: list[float] = []
    total = 0
    for coord in itertools.product(*steps):
        if list(coord) == places:
            continue
        near = by_place.get(coord)
        if near is None:
            continue
        total += 1
        val = (near.get("metrics") or {}).get(metric)
        if near.get("state") == "completed" and isinstance(val, (int, float)) and math.isfinite(val):
            values.append(float(val))

    own_val = (own.get("metrics") or {}).get(metric)
    mean_val = (sum(values) / len(values)) if values else None
    ratio = (mean_val / own_val) if (mean_val is not None and isinstance(own_val, (int, float)) and own_val > 0.0) else None
    return {
        "total": total,
        "ran": len(values),
        "values": values,
        "own": own_val,
        "mean": mean_val,
        "ratio": ratio,
    }


def sweep_edges(axes: list[dict[str, Any]], params: dict[str, Any]) -> list[dict[str, Any]]:
    """Neutral hints listing which swept axes sit on their smallest or largest tried bound."""
    out: list[dict[str, Any]] = []
    for axis in axes:
        values = axis["values"]
        if len(values) < 2 or axis["name"].startswith("@") or axis.get("type") in ("bool", "choice"):
            continue
        val = params.get(axis["name"])
        try:
            idx = values.index(val)
        except ValueError:
            continue
        if idx in (0, len(values) - 1):
            out.append({
                "name": axis["name"],
                "value": values[idx],
                "end": "smallest" if idx == 0 else "largest",
                "low": values[0],
                "high": values[-1],
                **({"label": axis["label"]} if axis.get("label") else {}),
            })
    return out


# ── Worker-process entrypoint (importable by spawned workers) ─────────────────

def _warmup_worker(payload: dict[str, Any], arrays: dict[str, np.ndarray]) -> dict[str, Any]:
    """Touch strategy_engine modules in a spawned worker and return its baseline RSS."""
    return {"pid": os.getpid(), "rssBytes": _peak_rss_bytes()}


def _execute_sweep_chunk(payload: dict[str, Any], arrays: dict[str, np.ndarray]) -> dict[str, Any]:
    """Run a batch of lightweight sweep cells inside a spawned worker attaching shared memory once."""
    data = market_data_from_shared(payload["meta"], arrays)
    source: str | None = payload.get("source")
    factory_module: str | None = payload.get("factory_module")
    factory_name: str | None = payload.get("factory_name")
    base_cfg: EngineConfig = payload["config"]
    base_params: dict[str, Any] = payload.get("base_params") or {}
    common_dir: str | None = payload.get("common_dir")
    chunk_items: list[tuple[int, dict[str, Any]]] = payload["chunk"]

    factory_fn = None
    if factory_module and factory_name:
        import importlib
        factory_fn = getattr(importlib.import_module(factory_module), factory_name)

    compiled_source = compile(source, payload["filename"], "exec") if (source is not None and factory_fn is None) else None

    results: list[dict[str, Any]] = []
    for cell_idx, cell_params in chunk_items:
        merged_params = {**base_params, **cell_params}
        try:
            if factory_fn is not None:
                strategy = factory_fn(merged_params)
            elif source is not None:
                strategy = instantiate_strategy_from_source(
                    source,
                    merged_params,
                    common_dir=common_dir,
                    code_obj=compiled_source,
                    filename=payload["filename"],
                )
            else:
                raise ValueError("Sweep worker requires either strategy source or factory callable.")

            cfg = replace(base_cfg, lightweight=True, params=merged_params)
            res = ClockEngine(data, strategy, cfg).run()
            scalar_metrics = {
                k: res.stats.get(k)
                for k in (
                    "totalReturn", "cagr", "sharpe", "sortino", "maxDrawdown", "calmar",
                    "volatility", "probabilisticSharpe", "trades", "winRate", "profitFactor",
                    "turnover", "costsAYear", "bankrupt",
                )
            }
            results.append({
                "index": cell_idx,
                "params": cell_params,
                "state": "completed",
                "error": None,
                "metrics": scalar_metrics,
                "trades": int(res.stats.get("trades") or 0),
                "finalEquity": res.final_equity,
                "dailyReturns": res.daily_returns.astype(np.float32),
            })
        except Exception as exc:  # noqa: BLE001 - per-cell isolation prevents one bad param combo from crashing the sweep
            results.append({
                "index": cell_idx,
                "params": cell_params,
                "state": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "metrics": {},
                "trades": 0,
                "finalEquity": None,
                "dailyReturns": None,
            })

    rss_bytes = _peak_rss_bytes()
    return {"cells": results, "pid": os.getpid(), "rssBytes": rss_bytes}


def _peak_rss_bytes() -> int:
    if os.name != "nt":
        import resource
        import sys

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * (1 if sys.platform == "darwin" else 1024)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        handle = wintypes.HANDLE(-1)
        if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return int(pmc.PeakWorkingSetSize)
    return 0


# ── High-level async Sweep Runner ─────────────────────────────────────────────

async def run_sweep(
    data: MarketData,
    axes: list[dict[str, Any]],
    config: EngineConfig,
    *,
    source: str | None = None,
    filename: str = "<strategy>",
    factory_module: str | None = None,
    factory_name: str | None = None,
    base_params: dict[str, Any] | None = None,
    metric: str = "sharpe",
    pool: WorkspaceWorkerPool | None = None,
    max_workers: int = 8,
    common_dir: str | None = None,
    progress_cb=None,
) -> dict[str, Any]:
    """Run a parallel shared-memory parameter sweep with estimated Frobenius DSR."""
    norm_axes, combos = expand_axes(axes)
    total = len(combos)
    if total == 0:
        raise ValueError("Sweep produced zero parameter combinations.")

    owns_pool = pool is None
    active_pool = pool if pool is not None else WorkspaceWorkerPool("sweep-standalone", max_workers=min(max_workers, total))
    blocks = active_pool.create_shared_arrays(market_data_arrays(data))
    meta = market_data_meta(data)

    n_workers = max(1, active_pool.max_workers)
    # Chunk into ~4 waves per worker (or 1 chunk per worker for small sweeps) to minimize IPC overhead
    n_chunks = min(total, max(n_workers, n_workers * 4 if total >= n_workers * 8 else n_workers))
    chunk_size = math.ceil(total / n_chunks)
    chunks: list[list[tuple[int, dict[str, Any]]]] = [
        [(i, combos[i]) for i in range(start, min(start + chunk_size, total))]
        for start in range(0, total, chunk_size)
    ]

    cells_by_idx: dict[int, dict[str, Any]] = {}
    worker_rss: dict[int, int] = {}
    done_count = 0

    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks = [
            asyncio.create_task(
                active_pool.submit(
                    __name__,
                    "_execute_sweep_chunk",
                    {
                        "meta": meta,
                        "source": source,
                        "filename": filename,
                        "factory_module": factory_module,
                        "factory_name": factory_name,
                        "config": config,
                        "base_params": {**config.params, **(base_params or {})},
                        "common_dir": common_dir,
                        "chunk": chunk,
                    },
                    shared_blocks=blocks,
                )
            )
            for chunk in chunks
        ]
        for fut in asyncio.as_completed(tasks):
            chunk_res = await fut
            pid = int(chunk_res.get("pid") or 0)
            rss = int(chunk_res.get("rssBytes") or 0)
            if pid:
                worker_rss[pid] = max(worker_rss.get(pid, 0), rss)
            for cell in chunk_res["cells"]:
                cells_by_idx[cell["index"]] = cell
                done_count += 1
            if progress_cb is not None:
                progress_cb(done_count, total)
    finally:
        pending = [tsk for tsk in tasks if not tsk.done()]
        for tsk in pending:
            tsk.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for blk in blocks.values():
            active_pool.release_block(blk.name)
        if owns_pool:
            await asyncio.to_thread(active_pool.shutdown, timeout_s=3.0)

    ordered_cells = [cells_by_idx[i] for i in range(total)]

    # Identify best cell by target metric
    rankable = [
        c for c in ordered_cells
        if c["state"] == "completed"
        and isinstance((c["metrics"] or {}).get(metric), (int, float))
        and math.isfinite(c["metrics"][metric])
    ]
    best_cell = max(rankable, key=lambda c: c["metrics"][metric], default=None)

    # Assemble (T_days, N) float32 return matrix for estimated Frobenius DSR (C10)
    sample_ret = next((c["dailyReturns"] for c in ordered_cells if c.get("dailyReturns") is not None and len(c["dailyReturns"]) > 0), None)
    dsr_summary: dict[str, Any] = {
        "dsr": None,
        "srStar": None,
        "nEffective": 0.0,
        "nValid": 0,
        "nDropped": total,
        "observations": 0,
        "highDimNotice": False,
    }
    if sample_ret is not None and best_cell is not None:
        t_obs = len(sample_ret)
        mat = np.full((t_obs, total), np.nan, dtype=np.float32)
        trade_counts = np.zeros(total, dtype=np.int64)
        valid_indices = {candidate["index"] for candidate in rankable}
        for i, c in enumerate(ordered_cells):
            ret = c.get("dailyReturns")
            if i in valid_indices and ret is not None and len(ret) == t_obs:
                mat[:, i] = ret
                trade_counts[i] = int(c.get("trades") or 0)
        dsr_summary = M.sweep_deflated_sharpe(mat, best_cell["index"], trade_counts=trade_counts,
                                                   risk_free_per_bar=config.risk_free_per_day)

    # Strip large float32 return arrays from returned cell summaries (lightweight storage!)
    public_cells: list[dict[str, Any]] = []
    for c in ordered_cells:
        public_cells.append({
            "index": c["index"],
            "params": c["params"],
            "state": c["state"],
            "error": c["error"],
            "metrics": c["metrics"],
            "trades": c["trades"],
            "finalEquity": c["finalEquity"],
            "reportBuilt": False,
        })

    best_info = None
    if best_cell is not None:
        best_info = {
            "index": best_cell["index"],
            "metric": metric,
            "value": best_cell["metrics"][metric],
            "params": best_cell["params"],
            "neighbours": sweep_neighbours(norm_axes, public_cells, best_cell["index"], metric=metric),
            "edges": sweep_edges(norm_axes, best_cell["params"]),
        }

    return {
        "axes": norm_axes,
        "metric": metric,
        "total": total,
        "completed": sum(1 for c in public_cells if c["state"] == "completed"),
        "failed": sum(1 for c in public_cells if c["state"] == "failed"),
        "cells": public_cells,
        "best": best_info,
        "dsr": dsr_summary,
        "workerPeakRssBytes": max(worker_rss.values()) if worker_rss and all(worker_rss.values()) else 0,
    }


# ── Walk-Forward Validation (Anchored & Rolling, flat + warmup + OOS handoff) ─

def slice_market_data(data: MarketData, start_bar: int, end_bar: int) -> MarketData:
    """Slice ``MarketData`` to ``[start_bar, end_bar)`` zero-copy on arrays, filtering events cleanly."""
    sl = slice(start_bar, end_bar)
    o_ns = data.open_times_ns[sl]
    c_ns = data.close_times_ns[sl]
    if len(o_ns) == 0:
        raise ValueError("Empty MarketData slice.")
    min_ns, max_ns = int(o_ns[0]), int(c_ns[-1])
    min_ord = int(data.session_ids[start_bar, 0])
    max_ord = int(data.session_ids[end_bar - 1, 0])

    ca_sliced = [
        [a for a in acts if min_ord <= a.ex_session_id <= max_ord]
        for acts in data.corporate_actions
    ]
    fe_sliced = [
        [e for e in evs if min_ns <= e.time_ns <= max_ns]
        for evs in data.funding_events
    ]
    sig_sliced: dict[str, dict[str, Any]] = {}
    for name, sig in data.signals.items():
        times = sig["times_ns"]
        mask = times <= data.known_times_ns[end_bar - 1]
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
        lower_limit=data.lower_limit[sl] if data.lower_limit is not None else None,
        upper_limit=data.upper_limit[sl] if data.upper_limit is not None else None,
        impact_vol=data.impact_vol[sl] if data.impact_vol is not None else None,
        impact_adv=data.impact_adv[sl] if data.impact_adv is not None else None,
        known_times_ns=data.known_times_ns[sl],
        bar_open_times_ns=data.bar_open_times_ns[sl] if data.bar_open_times_ns is not None else None,
        bar_close_times_ns=data.bar_close_times_ns[sl] if data.bar_close_times_ns is not None else None,
        bar_known_times_ns=data.bar_known_times_ns[sl] if data.bar_known_times_ns is not None else None,
        fx_rates=data.fx_rates[sl] if data.fx_rates is not None else None,
        tax_fx_rates=data.tax_fx_rates[sl] if data.tax_fx_rates is not None else None,
        margin_fx_rates=data.margin_fx_rates[sl] if data.margin_fx_rates is not None else None,
        session_ends=data.session_ends[sl],
        interest_days=data.interest_days,
        membership=data.membership[sl] if data.membership is not None else None,
        corporate_actions=ca_sliced,
        funding_events=fe_sliced,
        funding_warnings=[],
        data_warnings=[],
        signals=sig_sliced,
    )


def _derive_warmup_bars(
    data: MarketData,
    strategy_factory,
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
            if probe_engine._has_on_start:
                from .loader import _bind_q_params

                with _bind_q_params(merged, needed=True):
                    probe_strat.on_start(probe_engine.ctx)
            max_warm = max(max_warm, int(probe_engine.ctx.indicators.max_lookback))
        except Exception:
            # Failed combos are skipped during warmup probing and recorded in trainErrors during train sweep.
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
    """Return list of ``(train_start, train_end, test_start, test_end)`` bar index spans.

    Supports ``unit`` in ``{"day", "week", "month"}`` while preserving legacy
    ``train_months`` / ``test_months`` keyword arguments.
    """
    import pandas as pd

    u = str(unit or "month").strip().lower()
    if u not in ("day", "week", "month"):
        raise ValueError("Walk-forward unit must be 'day', 'week', or 'month'.")
    tr_len = train_length if train_length is not None else train_months
    te_len = test_length if test_length is not None else test_months
    if len(open_times_ns) < 4:
        return []
    if tr_len is None or te_len is None or tr_len < 1 or te_len < 1:
        raise ValueError("Walk-forward window lengths must be positive.")
    first = pd.Timestamp(int(open_times_ns[0]), unit="ns", tz="UTC")

    def boundary(step: int) -> int:
        if u == "day":
            stamp = first + pd.Timedelta(days=step)
        elif u == "week":
            stamp = first + pd.Timedelta(weeks=step)
        else:
            stamp = first + pd.DateOffset(months=step)
        return int(np.searchsorted(open_times_ns, stamp.value))

    windows = []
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


def window_rates(data, config, start_bar, end_bar):
    """Use only session closes in the requested interval, excluding indicator warm-up."""
    rates = config.risk_free_per_day
    if np.ndim(rates) == 0:
        return rates
    ends = np.flatnonzero(data.session_ends)
    lo, hi = np.searchsorted(ends, [start_bar, end_bar])
    return np.asarray(rates)[lo:hi]


def run_walk_forward(
    data: MarketData,
    axes: list[dict[str, Any]],
    config: EngineConfig,
    *,
    strategy_factory,
    window_type: str = "rolling",
    train_months: int | None = 12,
    test_months: int | None = 3,
    unit: str = "month",
    train_length: int | None = None,
    test_length: int | None = None,
    warmup_bars: int | None = None,
    pick_by: str = "sharpe",
    base_params: dict[str, Any] | None = None,
    max_workers: int = 4,
    include_run_result: bool = False,
) -> dict[str, Any]:
    """Execute continuous carried-position Anchored or Rolling Walk-Forward validation.

    - Supports ``day`` / ``week`` / ``month`` window units (legacy ``train_months``/``test_months`` compatible).
    - Enforces ``known_times_ns[tr_e - 1] <= open_times_ns[te_s]`` at every window boundary.
    - Parallelizes training-window parameter grid evaluation when multiple combos are present.
    - Carries real cash, positions, cost basis, and CN T+1 ``sellable_qty`` seamlessly across
      OOS boundaries without forced closes; cancels leftover unfilled orders at each boundary and
      warms up newly selected strategy indicators on ``[te_s - warmup, te_s)`` without order/ledger mutation.
    """
    from concurrent.futures import ThreadPoolExecutor

    if window_type not in ("anchored", "rolling"):
        raise ValueError("windowType must be 'anchored' or 'rolling'.")
    if pick_by not in ("sharpe", "cagr", "calmar"):
        raise ValueError("pickBy must be 'sharpe', 'cagr', or 'calmar'.")
    eff_unit = str(unit or "month").strip().lower()
    eff_train = int(train_length if train_length is not None else (train_months if train_months is not None else 12))
    eff_test = int(test_length if test_length is not None else (test_months if test_months is not None else 3))

    norm_axes, combos = expand_axes(axes)
    clock_ns = (
        data.open_times_ns
        if eff_unit in ("day", "week")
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
    derived_warmup = _derive_warmup_bars(data, strategy_factory, combos, base_params, warmup_bars)

    selected_windows: list[dict[str, Any]] = []
    segments: list[tuple[int, int, Any, dict[str, Any], int]] = []

    for w_idx, (tr_s, tr_e, te_s, te_e) in enumerate(windows):
        # Strictly enforce zero training -> test leakage across all units
        if data.known_times_ns[tr_e - 1] > data.open_times_ns[te_s]:
            raise ValueError("Training observations are not available before the next validation window.")

        tr_warm_s = max(0, tr_s - derived_warmup)
        tr_trade_from = tr_s - tr_warm_s
        tr_data = slice_market_data(data, tr_warm_s, tr_e)
        tr_rates = window_rates(data, config, tr_s, tr_e)

        def _eval_combo(combo: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
            merged = {**(base_params or {}), **combo}
            try:
                strat = strategy_factory(merged)
                tr_cfg = replace(
                    config,
                    lightweight=True,
                    trade_from_bar=tr_trade_from,
                    risk_free_per_day=tr_rates,
                    params=merged,
                )
                tr_res = ClockEngine(tr_data, strat, tr_cfg).run()
                return combo, dict(tr_res.stats), None
            except Exception as exc:  # noqa: BLE001
                return combo, None, f"{type(exc).__name__}: {exc}"

        if max_workers > 1 and len(combos) >= 4:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(combos))) as pool:
                eval_results = list(pool.map(_eval_combo, combos))
        else:
            eval_results = [_eval_combo(c) for c in combos]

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

    # Execute ONE continuous carried-position ClockEngine across all OOS test windows!
    oos_rates = window_rates(data, config, windows[0][2], windows[-1][3])
    oos_cfg = replace(
        config,
        lightweight=False,
        exit_at_end=False,
        trade_from_bar=windows[0][2],
        risk_free_per_day=oos_rates,
        params=segments[0][3],
    )
    cont_engine = ClockEngine(data, segments[0][2], oos_cfg)
    oos_result = cont_engine.run_continuous_segments(segments)

    # Extract stitched daily series and per-window OOS metrics from the single continuous ledger
    stitched_points: list[tuple[int, float]] = [
        (int(opened) // 1_000_000, float(eq))
        for opened, eq in zip(oos_result.daily_times_ns, oos_result.daily_equity[1:], strict=True)
    ]
    stitched_close_ms = [int(closed) // 1_000_000 for closed in oos_result.daily_close_times_ns]
    stitched_known_ms = [int(known) // 1_000_000 for known in oos_result.daily_known_times_ns]
    stitched_dates = [date.fromordinal(int(sess)).isoformat() for sess in oos_result.daily_session_ids]

    window_rows: list[dict[str, Any]] = []
    daily_open_ns = oos_result.daily_times_ns
    for item in selected_windows:
        tr_s, tr_e, te_s, te_e = item["tr_s"], item["tr_e"], item["te_s"], item["te_e"]
        t_start_ns = int(data.open_times_ns[te_s])
        t_end_ns = int(data.open_times_ns[te_e - 1])
        mask = (daily_open_ns >= t_start_ns) & (daily_open_ns <= t_end_ns)
        idxs = np.flatnonzero(mask)
        if len(idxs) > 0:
            first_i, last_i = int(idxs[0]), int(idxs[-1])
            seg_eq = oos_result.daily_equity[first_i : last_i + 2]
            win_trades = sum(
                1 for tr in oos_result.trades
                if tr.entry_bar is not None and te_s <= tr.entry_bar < te_e
            )
            win_closed_pnls = [
                tr.pnl for tr in oos_result.trades
                if tr.exit_bar is not None and te_s <= tr.exit_bar < te_e
            ]
            win_rf = window_rates(data, config, te_s, te_e)
            win_stats = M.run_statistics(
                seg_eq,
                config.annualization,
                win_rf,
                pnls=win_closed_pnls,
                trades=max(win_trades, len(win_closed_pnls)),
            )
        else:
            win_stats = {}
            win_trades = 0

        best_score = item["best_score"]
        train_failures = item["train_failures"]
        window_rows.append({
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
        })

    picked_sharpes = [r["sharpePicked"] for r in window_rows if isinstance(r["sharpePicked"], (int, float))]
    traded_sharpes = [r["sharpeTraded"] for r in window_rows if isinstance(r["sharpeTraded"], (int, float))]
    efficiency = (
        (sum(traded_sharpes) / len(traded_sharpes)) / (sum(picked_sharpes) / len(picked_sharpes))
        if picked_sharpes and traded_sharpes and sum(picked_sharpes) > 0.0
        else None
    )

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
