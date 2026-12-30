"""Workspace-isolated ``shared_memory`` bar parameter sweep runner and worker chunk entrypoint."""
from __future__ import annotations

import asyncio
import importlib
import os
import pickle
from dataclasses import replace
from typing import Any
from uuid import uuid4

import numpy as np

# Per-worker cache (capped at 1 entry) so FundamentalsDataset is unpickled at most once per sweep,
# not once per chunk across the multiprocessing queue.
_WORKER_FUNDAMENTALS_CACHE: dict[str, Any] = {}
_FUNDAMENTALS_SHM_KEY = "__fundamentals_pkl__"

if __package__ and __package__.count(".") >= 3:
    from ....backend.worker_pool import WorkspaceWorkerPool
else:
    from backend.worker_pool import WorkspaceWorkerPool  # type: ignore[import-not-found]

from ..clock import ClockEngine
from ..loader import instantiate_strategy_from_source
from ..market_data import MarketData, market_data_arrays, market_data_from_shared, market_data_meta
from ..types import EngineConfig, trading_day_ns_for_specs
from .grid import (
    _chunk_combos,
    _peak_rss_bytes,
    _scalarize_rf_for_worker,
    _summarize_sweep_cells,
    expand_axes,
)


def _warmup_worker(payload: dict[str, Any], arrays: dict[str, np.ndarray]) -> dict[str, Any]:
    """Touch strategy_engine modules in a spawned worker and return its baseline RSS."""
    return {"pid": os.getpid(), "rssBytes": _peak_rss_bytes()}


def _execute_sweep_chunk(payload: dict[str, Any], arrays: dict[str, np.ndarray]) -> dict[str, Any]:
    """Run a batch of lightweight sweep cells inside a spawned worker attaching shared memory once."""
    meta = dict(payload["meta"])
    fin_token = payload.get("fundamentals_token")
    if fin_token and _FUNDAMENTALS_SHM_KEY in arrays:
        if fin_token not in _WORKER_FUNDAMENTALS_CACHE:
            _WORKER_FUNDAMENTALS_CACHE.clear()
            _WORKER_FUNDAMENTALS_CACHE[fin_token] = pickle.loads(bytes(arrays[_FUNDAMENTALS_SHM_KEY]))
        meta["fundamentals"] = _WORKER_FUNDAMENTALS_CACHE[fin_token]
    data = market_data_from_shared(meta, arrays)
    source: str | None = payload.get("source")
    factory_module: str | None = payload.get("factory_module")
    factory_name: str | None = payload.get("factory_name")
    base_cfg: EngineConfig = payload["config"]
    base_params: dict[str, Any] = payload.get("base_params") or {}
    common_dir: str | None = payload.get("common_dir")
    chunk_items: list[tuple[int, dict[str, Any]]] = payload["chunk"]

    factory_fn = None
    if factory_module and factory_name:
        factory_fn = getattr(importlib.import_module(factory_module), factory_name)

    compiled_source = compile(source, payload["filename"], "exec") if (source is not None and factory_fn is None) else None

    from ..runtime import build_rust_bar_matrix

    magnifier_bars = payload.get("magnifier_bars")
    tick_parquet_files = payload.get("tick_parquet_files")
    tick_is_trade = bool(payload.get("tick_is_trade", False))
    rust_matrix = build_rust_bar_matrix(data, magnifier_bars=magnifier_bars)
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
            eng = ClockEngine(data, strategy, cfg, rust_matrix=rust_matrix)
            try:
                res = eng.run(
                    tick_parquet_files=tick_parquet_files,
                    tick_is_trade=tick_is_trade,
                )
            finally:
                eng.dispose()
                del eng, strategy
            use_sub = bool(
                len(res.daily_returns) <= 1 and res.subdaily_returns is not None and len(res.subdaily_returns) > 1
            )
            ret_vec = res.subdaily_returns if use_sub else res.daily_returns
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
                "dailyReturns": np.asarray(ret_vec, dtype=np.float32),
                "useSubdaily": use_sub,
                "bucketNs": int(res.subdaily_bucket_ns or 0) if use_sub else 0,
            })
        except Exception as exc:  # noqa: BLE001  # ratchet-allow: isolate arbitrary user strategy exceptions per sweep cell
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
    progress_cb: Any = None,
    magnifier_bars: Any = None,
    tick_parquet_files: list[tuple[str, int]] | None = None,
    tick_is_trade: bool = False,
) -> dict[str, Any]:
    """Run a parallel shared-memory parameter sweep with estimated Frobenius DSR."""
    norm_axes, combos = expand_axes(axes)
    total = len(combos)
    if total == 0:
        raise ValueError("Sweep produced zero parameter combinations.")

    owns_pool = pool is None
    active_pool = pool if pool is not None else WorkspaceWorkerPool("sweep-standalone", max_workers=min(max_workers, total))
    shared_input_arrays = market_data_arrays(data)
    meta = market_data_meta(data)
    fundamentals_token: str | None = None
    fin_ds = meta.pop("fundamentals", None)
    if fin_ds is not None:
        raw_bytes = pickle.dumps(fin_ds, protocol=pickle.HIGHEST_PROTOCOL)
        shared_input_arrays[_FUNDAMENTALS_SHM_KEY] = np.frombuffer(raw_bytes, dtype=np.uint8)
        fundamentals_token = uuid4().hex
    blocks = active_pool.create_shared_arrays(shared_input_arrays)

    n_workers = max(1, active_pool.max_workers)
    n_chunks = min(total, max(n_workers, n_workers * 4 if total >= n_workers * 8 else n_workers))
    chunks = _chunk_combos(combos, n_chunks)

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
                        "fundamentals_token": fundamentals_token,
                        "source": source,
                        "filename": filename,
                        "factory_module": factory_module,
                        "factory_name": factory_name,
                        "config": config,
                        "base_params": {**config.params, **(base_params or {})},
                        "common_dir": common_dir,
                        "chunk": chunk,
                        "magnifier_bars": magnifier_bars,
                        "tick_parquet_files": tick_parquet_files,
                        "tick_is_trade": bool(tick_is_trade),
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
    sub_cell_bar = next(
        (
            c for c in ordered_cells
            if c.get("state") == "completed" and c.get("useSubdaily") and int(c.get("bucketNs") or 0) > 0
        ),
        None,
    )
    eff_rf_bar_sweep: Any = config.risk_free_per_day
    if sub_cell_bar is not None:
        day_ns = trading_day_ns_for_specs(data.specs, annualization=config.annualization)
        buckets_per_day = max(1.0, float(day_ns) / float(int(sub_cell_bar["bucketNs"])))
        rf_scalar = _scalarize_rf_for_worker(eff_rf_bar_sweep)
        eff_rf_bar_sweep = (rf_scalar / buckets_per_day) if rf_scalar is not None else None
    return _summarize_sweep_cells(
        norm_axes,
        ordered_cells,
        metric,
        returns_key="dailyReturns",
        risk_free_per_bar=eff_rf_bar_sweep,
        worker_rss=worker_rss,
        rss_key="workerPeakRssBytes",
        require_all_rss=True,
        include_ticks_processed=False,
    )
