"""Ultra-lightweight child-process worker for multi-process 40B aligned mmap Tick Sweeps (G2).

Reuses the SINGLE unified ``RustClockEngine`` + ``StrategyContext`` + ``BrokerView`` +
``PortfolioView`` + ``_SessionDispatcher`` + ``loader.instantiate_strategy_from_source``
without duplicating any runtime classes.

CRITICAL WINDOWS MEMORY DISCIPLINE (build.md Fact #5):
Importing ONLY Python stdlib + zero-numpy ``strategy_engine`` core modules + Rust
``_talyx_quant_engine`` keeps each spawned Windows worker process well below the
100 MiB private RSS G2 gate (never imports ``numpy``, ``pandas``, or ``pyarrow`` unless
a user strategy explicitly invokes them).
"""
from __future__ import annotations

import ctypes
import importlib
import math
import os
from typing import Any

from .loader import instantiate_strategy_from_source
from .runtime import RustClockEngine
from .types import EngineConfig, InstrumentSpec

_DAY_NS = 86_400_000_000_000


def _finite(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return float(val)


def _normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _normalize_subdaily_eq_py(
    init_cap: float,
    eq_pts: list[float],
    times_ns: list[int] | None,
    bucket_ns: int,
) -> list[float]:
    if times_ns is None or bucket_ns <= 0 or len(times_ns) < 2 or len(eq_pts) != len(times_ns):
        return [init_cap, *eq_pts]
    half_b = bucket_ns * 0.5
    gap_thresh = bucket_ns * 1.5
    max_fill = max(1, int(_DAY_NS // bucket_ns))

    kept_t: list[int] = [int(times_ns[0])]
    kept_e: list[float] = [float(eq_pts[0])]
    for i in range(1, len(times_ns)):
        ti = int(times_ns[i])
        ei = float(eq_pts[i])
        if ti - kept_t[-1] < half_b:
            kept_t[-1] = ti
            kept_e[-1] = ei
        else:
            kept_t.append(ti)
            kept_e.append(ei)

    out: list[float] = [float(init_cap), kept_e[0]]
    for i in range(1, len(kept_t)):
        dt = kept_t[i] - kept_t[i - 1]
        if dt > gap_thresh:
            k_fill = min(max_fill, max(1, int(round(dt / float(bucket_ns))) - 1))
            prev_eq = out[-1]
            out.extend([prev_eq] * k_fill)
        out.append(kept_e[i])
    return out


def _build_eq_and_returns(
    init_cap: float,
    eq_pts: list[float],
    subdaily_times_ns: list[int] | None,
    bucket_ns: int,
) -> tuple[list[float], list[float], bool, float | None, float]:
    raw_eq = (
        _normalize_subdaily_eq_py(init_cap, eq_pts, subdaily_times_ns, bucket_ns)
        if bucket_ns > 0
        else [init_cap, *eq_pts]
    )
    all_finite = all(math.isfinite(v) for v in raw_eq)
    eq = [max(v, 0.0) if math.isfinite(v) else v for v in raw_eq]
    rets = [(eq[i] / eq[i - 1] - 1.0) if eq[i - 1] > 0.0 else 0.0 for i in range(1, len(eq))]
    final_eq = eq[-1] if eq else init_cap
    total_ret = _finite((final_eq / eq[0] - 1.0) if (len(eq) > 1 and eq[0] > 0.0) else None)
    peak = eq[0] if eq else init_cap
    max_dd = 0.0
    for v in eq:
        if v > peak:
            peak = v
        if peak > 0.0:
            max_dd = min(max_dd, (v - peak) / peak)
    return eq, rets, all_finite, total_ret, max_dd


def _effective_ann_and_rf(
    annualization: int,
    bucket_ns: int,
    risk_free_per_day: float | None,
) -> tuple[float, float | None]:
    has_rf = risk_free_per_day is not None and math.isfinite(risk_free_per_day)
    if bucket_ns > 0:
        buckets_per_day = max(1.0, float(_DAY_NS) / float(bucket_ns))
        eff_ann = float(max(1, int(round(float(annualization) * buckets_per_day))))
        eff_rf = (float(risk_free_per_day) / buckets_per_day) if has_rf else None
        return eff_ann, eff_rf
    eff_ann = float(max(1, int(annualization)))
    eff_rf = float(risk_free_per_day) if has_rf else None
    return eff_ann, eff_rf


def _compute_cagr_py(rets: list[float], eff_ann: float) -> float | None:
    if any(r <= -1.0 for r in rets):
        return -1.0
    log_growth = math.fsum(math.log1p(r) for r in rets)
    exp_arg = log_growth * (eff_ann / len(rets))
    return _finite(math.expm1(exp_arg)) if exp_arg <= 700.0 else None


def _compute_excess_risk_ratios(
    rets: list[float],
    eff_ann: float,
    eff_rf: float,
) -> tuple[float | None, float | None, float | None]:
    n_obs = len(rets)
    excess = [r - eff_rf for r in rets]
    mean_ex = math.fsum(excess) / n_obs
    var_ex = math.fsum((x - mean_ex) ** 2 for x in excess) / (n_obs - 1)
    std_ex = math.sqrt(max(0.0, var_ex))
    sqrt_ann = math.sqrt(eff_ann)

    sharpe = _finite((mean_ex / std_ex) * sqrt_ann) if std_ex > 0.0 else None
    downside = math.sqrt(math.fsum((min(x, 0.0) ** 2) for x in excess) / n_obs)
    sortino = _finite((mean_ex / downside) * sqrt_ann) if downside > 0.0 else None
    psr: float | None = None
    if n_obs >= 3 and std_ex > 0.0:
        per_period = mean_ex / std_ex
        skew = (math.fsum((x - mean_ex) ** 3 for x in excess) / n_obs) / (std_ex ** 3)
        kurt = (math.fsum((x - mean_ex) ** 4 for x in excess) / n_obs) / (std_ex ** 4)
        var_sr = 1.0 - skew * per_period + (kurt - 1.0) / 4.0 * (per_period ** 2)
        if var_sr > 0.0 and math.isfinite(var_sr):
            psr = _finite(_normal_cdf(per_period * math.sqrt(n_obs - 1) / math.sqrt(var_sr)))
    return sharpe, sortino, psr


def _compute_trade_stats_py(closed_pnls: list[float]) -> tuple[float | None, float | None]:
    if not closed_pnls:
        return None, None
    wins = [p for p in closed_pnls if p > 0.0]
    losses = [p for p in closed_pnls if p < 0.0]
    win_rate = _finite(len(wins) / len(closed_pnls))
    loss_sum = abs(math.fsum(losses))
    pf = _finite(math.fsum(wins) / loss_sum) if loss_sum > 0.0 else None
    return win_rate, pf


def _pure_py_returns_and_metrics(
    init_cap: float,
    eq_pts: list[float],
    annualization: int,
    bucket_ns: int,
    closed_pnls: list[float],
    open_count: int,
    bankrupt: bool,
    *,
    risk_free_per_day: float | None = 0.0,
    traded_notional: float = 0.0,
    total_costs: float = 0.0,
    subdaily_times_ns: list[int] | None = None,
) -> tuple[list[float], dict[str, Any]]:
    eq, rets, all_finite, total_ret, max_dd = _build_eq_and_returns(
        init_cap, eq_pts, subdaily_times_ns, bucket_ns,
    )
    eff_ann, eff_rf = _effective_ann_and_rf(annualization, bucket_ns, risk_free_per_day)

    total_trades = len(closed_pnls) + open_count
    idle = total_trades == 0
    n_obs = len(rets)
    years = (n_obs / eff_ann) if n_obs > 0 else None
    mean_eq = (math.fsum(eq[1:]) / n_obs) if n_obs > 0 else None

    sharpe: float | None = None
    sortino: float | None = None
    vol: float | None = None
    psr: float | None = None
    cagr: float | None = None
    if n_obs >= 2 and all_finite:
        mean_r = math.fsum(rets) / n_obs
        var_r = math.fsum((r - mean_r) ** 2 for r in rets) / (n_obs - 1)
        vol = _finite(math.sqrt(max(0.0, var_r)) * math.sqrt(eff_ann))
        cagr = _compute_cagr_py(rets, eff_ann)
        if not idle and eff_rf is not None:
            sharpe, sortino, psr = _compute_excess_risk_ratios(rets, eff_ann, eff_rf)

    calmar = _finite(cagr / abs(max_dd)) if (cagr is not None and max_dd < 0.0) else None
    turnover = _finite(traded_notional / 2.0 / mean_eq / years) if (all_finite and mean_eq and years) else None
    costs_a_year = _finite(total_costs / mean_eq / years) if (all_finite and mean_eq and years) else None
    win_rate, pf = _compute_trade_stats_py(closed_pnls)

    return rets, {
        "totalReturn": total_ret,
        "cagr": cagr,
        "volatility": vol,
        "calmar": calmar,
        "sharpe": sharpe,
        "sortino": sortino,
        "probabilisticSharpe": psr,
        "maxDrawdown": _finite(max_dd) if all_finite else None,
        "turnover": turnover,
        "costsAYear": costs_a_year,
        "trades": total_trades,
        "winRate": win_rate,
        "profitFactor": pf,
        "bankrupt": bankrupt,
    }


def _private_rss_bytes() -> int:
    if os.name == "nt":
        from ctypes import wintypes

        class _PMC_EX(ctypes.Structure):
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
                ("PrivateUsage", ctypes.c_size_t),
            ]

        pmc = _PMC_EX()
        pmc.cb = ctypes.sizeof(_PMC_EX)
        handle = wintypes.HANDLE(-1)
        if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            # PrivateUsage (Commit / private bytes) excludes shared read-only mmap pages!
            return int(pmc.PrivateUsage)
    return 0


def _instantiate_tick_cell_strategy(
    merged: dict[str, Any],
    *,
    factory_fn: Any,
    source: str | None,
    filename: str,
    common_dir: str | None,
    compiled_source: Any,
) -> Any:
    if factory_fn is not None:
        return factory_fn(merged)
    if source is not None:
        return instantiate_strategy_from_source(
            source,
            merged,
            filename=filename,
            common_dir=common_dir,
            code_obj=compiled_source,
        )
    raise ValueError("Tick sweep worker requires source or factory.")


def _summarize_tick_cell(
    cell_idx: int,
    cell_params: dict[str, Any],
    cfg: EngineConfig,
    summary: dict[str, Any],
) -> dict[str, Any]:
    daily_pts = list(summary["daily_equity_pts"])
    sub_pts = list(summary["subdaily_equity_pts"])
    sub_times = list(summary["subdaily_times_ns"])
    use_sub = len(daily_pts) <= 1 and len(sub_pts) >= 2
    eff_bns = int(summary["subdaily_bucket_ns"]) if use_sub else 0
    total_costs = (
        float(summary["total_fees"])
        + float(summary["total_tax"])
        + float(summary["total_spread"])
        + float(summary["total_impact"])
        + float(summary["total_funding"])
        + float(summary["total_swap"])
        + float(summary["total_borrow"])
    )
    rf_raw = cfg.risk_free_per_day
    rf_scalar = float(rf_raw) if isinstance(rf_raw, (int, float)) else (0.0 if rf_raw is None else None)
    rets, metrics = _pure_py_returns_and_metrics(
        float(summary["initial_capital"]),
        sub_pts if use_sub else daily_pts,
        int(cfg.annualization),
        eff_bns,
        list(summary["closed_pnls"]),
        int(summary["open_positions_count"]),
        bool(summary["bankrupt"]),
        risk_free_per_day=rf_scalar,
        traded_notional=float(summary["total_traded_notional"]),
        total_costs=total_costs,
        subdaily_times_ns=sub_times if use_sub else None,
    )
    return {
        "index": cell_idx,
        "params": cell_params,
        "state": "completed",
        "error": None,
        "metrics": metrics,
        "trades": int(metrics["trades"]),
        "finalEquity": float(summary["final_equity"]),
        "ticksProcessed": int(summary["ticks_processed"]),
        "returns": rets,
        "useSubdaily": use_sub,
        "bucketNs": eff_bns,
    }


def _execute_tick_cell(
    cell_idx: int,
    cell_params: dict[str, Any],
    *,
    payload: dict[str, Any],
    specs: list[InstrumentSpec],
    factory_fn: Any,
    compiled_source: Any,
    common_dir: str | None,
) -> dict[str, Any]:
    merged = {**(payload.get("base_params") or {}), **cell_params}
    try:
        strategy = _instantiate_tick_cell_strategy(
            merged,
            factory_fn=factory_fn,
            source=payload.get("source"),
            filename=str(payload.get("filename") or "<tick_strategy>"),
            common_dir=common_dir,
            compiled_source=compiled_source,
        )
        cfg = EngineConfig(**{**payload["config"], "lightweight": True, "params": merged})
        eng = RustClockEngine(
            None,
            strategy,
            cfg,
            specs=specs,
            fx_events=payload.get("fx_events"),
            funding_events=payload.get("funding_events"),
            corporate_actions=payload.get("corporate_actions"),
            session_boundaries=payload.get("session_boundaries"),
            mark_events=payload.get("mark_events"),
            index_events=payload.get("index_events"),
            extra_series=payload.get("extra_series"),
            signals=payload.get("signals"),
            fundamentals=payload.get("fundamentals"),
        )
        try:
            summary = eng.run_tick_mmap_raw(
                str(payload["mmap_path"]),
                start_ns=payload.get("start_ns"),
                end_ns=payload.get("end_ns"),
                warmup_start_ns=payload.get("warmup_start_ns"),
                record_history=bool(payload.get("record_history", False)),
                subdaily_bucket_ns=int(payload.get("subdaily_bucket_ns", 300_000_000_000)),
            )
        finally:
            eng.dispose()
            del eng, strategy
        return _summarize_tick_cell(cell_idx, cell_params, cfg, summary)
    except (ValueError, RuntimeError, ArithmeticError, LookupError, TypeError, AttributeError, AssertionError) as exc:
        return {
            "index": cell_idx,
            "params": cell_params,
            "state": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "metrics": {},
            "trades": 0,
            "finalEquity": None,
            "ticksProcessed": 0,
            "returns": None,
        }


def execute_tick_mmap_chunk(payload: dict[str, Any]) -> dict[str, Any]:
    """Run a chunk of tick-sweep parameter cells against a shared read-only 40B mmap file.

    Reuses the canonical ``RustClockEngine`` + ``StrategyContext`` + ``loader.instantiate_strategy_from_source``
    with zero ``numpy`` / ``pandas`` / ``pyarrow`` imports; Mmap is opened and dropped inside each cell.
    """
    specs = [InstrumentSpec(**d) for d in payload["specs"]]
    source: str | None = payload.get("source")
    filename: str = str(payload.get("filename") or "<tick_strategy>")
    raw_common_dir = payload.get("common_dir")
    common_dir: str | None = str(raw_common_dir) if raw_common_dir is not None else None
    factory_module: str | None = payload.get("factory_module")
    factory_name: str | None = payload.get("factory_name")
    factory_fn = getattr(importlib.import_module(factory_module), factory_name) if (factory_module and factory_name) else None
    compiled_source = compile(source, filename, "exec") if (source is not None and factory_fn is None) else None

    results = [
        _execute_tick_cell(
            cell_idx,
            cell_params,
            payload=payload,
            specs=specs,
            factory_fn=factory_fn,
            compiled_source=compiled_source,
            common_dir=common_dir,
        )
        for cell_idx, cell_params in payload["chunk"]
    ]
    return {
        "cells": results,
        "pid": os.getpid(),
        "privateRssBytes": _private_rss_bytes(),
    }


def _cli_main() -> None:
    """Standalone child-process entrypoint invoked via ``python -B -m ..._tick_sweep_worker <req.pkl> <res.pkl>``.

    Completely bypasses Windows ``multiprocessing.spawn`` ``__main__`` re-imports so worker
    processes NEVER load ``numpy``, ``pandas``, or ``pyarrow`` (~14–40 MiB private RSS!).
    """
    import pickle
    import sys

    req_path = sys.argv[1]
    res_path = sys.argv[2]
    with open(req_path, "rb") as fh:
        payload = pickle.load(fh)
    result = execute_tick_mmap_chunk(payload)
    with open(res_path, "wb") as fh:
        pickle.dump(result, fh, protocol=pickle.HIGHEST_PROTOCOL)


if __name__ == "__main__":
    _cli_main()
