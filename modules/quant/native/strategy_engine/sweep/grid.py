"""Shared sweep grid, cell ranking/DSR summary, process metrics, and walk-forward helper utilities."""
from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import math
import os
from typing import Any

import numpy as np

from ... import metrics as M

_DAY_NS_SWEEP = 86_400_000_000_000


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

    int_places = [int(p) for p in places if p is not None]
    steps = [
        [p + d for d in (-1, 0, 1) if 0 <= p + d < len(axis["values"])]
        for axis, p in zip(axes, int_places, strict=True)
    ]
    by_place = {
        tuple(_pos(axis, c["params"].get(axis["name"])) for axis in axes): c
        for c in cells
    }
    values: list[float] = []
    total = 0
    for coord in itertools.product(*steps):
        if list(coord) == int_places:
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


def _peak_rss_bytes() -> int:
    if os.name != "nt":
        import resource
        import sys

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * (1 if sys.platform == "darwin" else 1024)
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


def _chunk_combos(combos: list[dict[str, Any]], n_chunks: int) -> list[list[tuple[int, dict[str, Any]]]]:
    total = len(combos)
    eff_chunks = max(1, min(int(n_chunks), total))
    chunk_size = math.ceil(total / eff_chunks)
    return [
        [(i, combos[i]) for i in range(start, min(start + chunk_size, total))]
        for start in range(0, total, chunk_size)
    ]


def _run_coro_sync(coro: Any) -> Any:
    """Execute an async coroutine from synchronous code even if an event loop is already active."""
    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False
    if not in_loop:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


def _is_cancelled(cancel_token: Any) -> bool:
    if cancel_token is None:
        return False
    fn = getattr(cancel_token, "is_cancelled", None)
    if callable(fn):
        return bool(fn())
    if callable(cancel_token):
        return bool(cancel_token())
    return bool(cancel_token)


def _scalarize_rf_for_worker(rf: Any) -> float | None:
    """Ensure ``risk_free_per_day`` is a pure-Python scalar so tick sweep workers never import numpy on unpickle."""
    if rf is None:
        return None
    if isinstance(rf, (int, float)):
        return float(rf)
    arr = np.asarray(rf, dtype=float)
    if arr.size == 0 or not np.isfinite(arr).any():
        return 0.0
    return float(np.nanmean(arr))


def _summarize_sweep_cells(
    norm_axes: list[dict[str, Any]],
    ordered_cells: list[dict[str, Any]],
    metric: str,
    *,
    returns_key: str,
    risk_free_per_bar: Any,
    worker_rss: dict[int, int],
    rss_key: str,
    require_all_rss: bool = False,
    include_ticks_processed: bool = False,
) -> dict[str, Any]:
    """Shared Bar/Tick sweep cell ranking, Frobenius DSR computation, and summary assembly."""
    total = len(ordered_cells)
    rankable = [
        c for c in ordered_cells
        if c["state"] == "completed"
        and isinstance((c["metrics"] or {}).get(metric), (int, float))
        and math.isfinite(c["metrics"][metric])
    ]
    best_cell = max(rankable, key=lambda c: c["metrics"][metric], default=None)

    sample_ret = next(
        (c[returns_key] for c in ordered_cells if c.get(returns_key) is not None and len(c[returns_key]) > 1),
        None,
    )
    if sample_ret is None:
        sample_ret = next(
            (c[returns_key] for c in ordered_cells if c.get(returns_key) is not None and len(c[returns_key]) > 0),
            None,
        )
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
            ret = c.get(returns_key)
            if i in valid_indices and ret is not None and len(ret) == t_obs:
                mat[:, i] = np.asarray(ret, dtype=np.float32)
                trade_counts[i] = int(c.get("trades") or 0)
        dsr_summary = M.sweep_deflated_sharpe(
            mat,
            best_cell["index"],
            trade_counts=trade_counts,
            risk_free_per_bar=risk_free_per_bar,
        )

    public_cells: list[dict[str, Any]] = []
    for c in ordered_cells:
        row: dict[str, Any] = {
            "index": c["index"],
            "params": c["params"],
            "state": c["state"],
            "error": c["error"],
            "metrics": c["metrics"],
            "trades": c["trades"],
            "finalEquity": c["finalEquity"],
            "reportBuilt": False,
        }
        if include_ticks_processed:
            row["ticksProcessed"] = c.get("ticksProcessed", 0)
        public_cells.append(row)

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

    rss_val = (
        max(worker_rss.values())
        if worker_rss and (not require_all_rss or all(worker_rss.values()))
        else 0
    )
    return {
        "axes": norm_axes,
        "metric": metric,
        "total": total,
        "completed": sum(1 for c in public_cells if c["state"] == "completed"),
        "failed": sum(1 for c in public_cells if c["state"] == "failed"),
        "cells": public_cells,
        "best": best_info,
        "dsr": dsr_summary,
        rss_key: rss_val,
    }


def _validate_wf_params(window_type: str, pick_by: str) -> None:
    if window_type not in ("anchored", "rolling"):
        raise ValueError("windowType must be 'anchored' or 'rolling'.")
    if pick_by not in ("sharpe", "cagr", "calmar"):
        raise ValueError("pickBy must be 'sharpe', 'cagr', or 'calmar'.")


def _step_calendar_timestamp(first: Any, unit: str, step: int) -> Any:
    import pandas as pd

    if unit == "hour":
        return first + pd.Timedelta(hours=step)
    if unit == "day":
        return first + pd.Timedelta(days=step)
    if unit == "week":
        return first + pd.Timedelta(weeks=step)
    return first + pd.DateOffset(months=step)


def _compute_wf_efficiency(window_rows: list[dict[str, Any]]) -> float | None:
    picked_sharpes = [r["sharpePicked"] for r in window_rows if isinstance(r["sharpePicked"], (int, float))]
    traded_sharpes = [r["sharpeTraded"] for r in window_rows if isinstance(r["sharpeTraded"], (int, float))]
    if picked_sharpes and traded_sharpes and sum(picked_sharpes) > 0.0:
        return (sum(traded_sharpes) / len(traded_sharpes)) / (sum(picked_sharpes) / len(picked_sharpes))
    return None


def parse_duration_ns(spec: str | int | float | None) -> int:
    """Parse a duration string such as ``'30m'``, ``'2h'``, ``'1d'``, ``'1w'`` into nanoseconds."""
    if spec is None or spec == "":
        return 0
    if isinstance(spec, (int, float)):
        val = float(spec)
        if not math.isfinite(val) or val < 0:
            raise ValueError("Duration must be a non-negative number.")
        return int(val * 1_000_000_000)
    text = str(spec).strip().lower()
    if not text:
        return 0
    unit_map = {
        "ms": 1_000_000,
        "s": 1_000_000_000,
        "m": 60 * 1_000_000_000,
        "h": 3_600 * 1_000_000_000,
        "d": 86_400 * 1_000_000_000,
        "w": 7 * 86_400 * 1_000_000_000,
    }
    for suffix in ("ms", "s", "m", "h", "d", "w"):
        if text.endswith(suffix):
            num = float(text[: -len(suffix)].strip())
            if not math.isfinite(num) or num < 0:
                raise ValueError(f"Invalid duration: {spec!r}")
            return int(num * unit_map[suffix])
    raise ValueError(f"Unsupported duration format: {spec!r} (expected e.g. '30m', '2h', '1d').")


def estimate_tick_callbacks(
    total_ticks: int,
    *,
    duration_seconds: float = 0.0,
    throttle_ms: int = 0,
    combos: int = 1,
) -> dict[str, Any]:
    """Pre-estimate Python callback volume for pure tick runs/sweeps and emit overload guidance."""
    ticks = max(0, int(total_ticks))
    n_combos = max(1, int(combos))
    if throttle_ms > 0 and duration_seconds > 0:
        per_run = min(ticks, max(1, int(duration_seconds * 1000.0 / float(throttle_ms))))
    else:
        per_run = ticks
    total_callbacks = per_run * n_combos
    overload = (per_run > 200_000) or (total_callbacks > 1_000_000)
    recommended_throttle_ms = 500 if (overload and throttle_ms < 500) else None
    if total_callbacks > 5_000_000 and throttle_ms < 1000:
        recommended_throttle_ms = 1000
    return {
        "estimatedTicks": ticks,
        "estimatedCallbacksPerRun": per_run,
        "estimatedTotalCallbacks": total_callbacks,
        "throttleMs": int(throttle_ms),
        "overload": overload,
        "recommendedThrottleMs": recommended_throttle_ms,
    }
