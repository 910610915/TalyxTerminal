"""Windows-safe Job-Object managed multi-process 40B-aligned read-only mmap tick sweep runner."""
from __future__ import annotations

import asyncio
import os
import pickle
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk.jobs import Job, spawn

from ..types import EngineConfig, trading_day_ns_for_specs
from .grid import (
    _chunk_combos,
    _is_cancelled,
    _run_coro_sync,
    _scalarize_rf_for_worker,
    _summarize_sweep_cells,
    expand_axes,
)

_MMAP_OWNER_FILE = "owner.pid"
_MMAP_LEGACY_STALE_SECONDS = 300.0

_TICK_SWEEP_CFG_FIELDS = (
    "initial_capital", "currency", "fill_mode", "shorting", "max_position", "cost_multiple",
    "funding_enabled", "swap_enabled", "liquidation_enabled", "annualization", "risk_free_per_day",
    "lightweight", "exit_at_end", "trade_from_bar", "default_trigger_basis", "event_mode",
    "intrabar", "magnifier_timeframe", "tick_kind", "position_mode", "latency_ms", "throttle_ms",
    "min_price_delta", "min_trade_size", "hedged_margin_mode", "max_reentry_depth",
)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            exit_code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return int(exit_code.value) == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def cleanup_orphan_mmap_dirs(scratch_root: str | Path, *, stale_after_s: float = _MMAP_LEGACY_STALE_SECONDS) -> int:
    """Sweep dead/orphaned ``<scratch_root>/mmap/*`` directories without disturbing live sibling jobs."""
    mmap_root = Path(scratch_root) / "mmap"
    if not mmap_root.is_dir():
        return 0
    now_s = time.time()
    removed = 0
    for child in list(mmap_root.iterdir()):
        try:
            if child.is_dir():
                owner_file = child / _MMAP_OWNER_FILE
                if owner_file.is_file():
                    raw_pid = owner_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
                    owner_pid = int(raw_pid[0]) if raw_pid and raw_pid[0].strip().isdigit() else 0
                    if _is_pid_alive(owner_pid):
                        continue
                else:
                    age_s = now_s - child.stat().st_mtime
                    if age_s < float(stale_after_s):
                        continue
                shutil.rmtree(child)
                removed += 1
            else:
                age_s = now_s - child.stat().st_mtime
                if age_s >= float(stale_after_s):
                    child.unlink()
                    removed += 1
        except OSError:
            continue
    return removed


def build_tick_mmap_workspace(
    files: list[tuple[str | Path, int]],
    scratch_root: str | Path,
    *,
    is_trade: bool = False,
    start_ns: int | None = None,
    end_ns: int | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Convert Parquet tick files into a 40-byte aligned read-only mmap file under ``<scratch>/mmap/<job_id>/``."""
    from ..native_bridge import load_rust_engine

    jid = job_id or f"job-{uuid4().hex[:10]}"
    out_dir = Path(scratch_root) / "mmap" / jid
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / _MMAP_OWNER_FILE).write_text(f"{os.getpid()}\n{time.time():.6f}\n", encoding="utf-8")
    cleanup_orphan_mmap_dirs(scratch_root)
    out_path = out_dir / "ticks.mmap"
    mod = load_rust_engine()
    meta = mod.build_tick_mmap(
        [(str(p), int(s)) for p, s in files],
        str(out_path),
        is_trade=bool(is_trade),
        start_ns=start_ns,
        end_ns=end_ns,
    )
    meta["mmapDir"] = str(out_dir)
    return dict(meta)


def _collect_worker_chunk_file(
    proc: asyncio.subprocess.Process,
    stderr_b: bytes,
    res_p: Path,
    cells_by_idx: dict[int, dict[str, Any]],
    worker_rss: dict[int, int],
) -> None:
    if proc.returncode != 0:
        err_txt = stderr_b.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Tick sweep worker exited with code {proc.returncode}: {err_txt}")
    with open(res_p, "rb") as fh:
        chunk_res = pickle.load(fh)
    pid = int(chunk_res.get("pid") or 0)
    rss = int(chunk_res.get("privateRssBytes") or 0)
    if pid:
        worker_rss[pid] = max(worker_rss.get(pid, 0), rss)
    for cell in chunk_res["cells"]:
        cells_by_idx[cell["index"]] = cell


async def _teardown_tick_workers(
    workers: list[tuple[asyncio.subprocess.Process, Job, Path]],
    comm_tasks: dict[asyncio.Task[tuple[bytes, bytes]], tuple[asyncio.subprocess.Process, Job, Path]],
    ipc_root: Path,
    owned_mmap_dir: Path | None,
) -> None:
    """Terminate any live job trees and await full exit BEFORE removing mmap/ipc dirs."""
    unfinished = [tsk for tsk in comm_tasks if not tsk.done()]
    for tsk in unfinished:
        tsk.cancel()
    if unfinished:
        await asyncio.gather(*unfinished, return_exceptions=True)
    for proc, job, _res_p in workers:
        if job.alive():
            job.terminate()
        await job.ended(seconds=10.0)
        if proc.returncode is None:
            await proc.wait()
        job.close()
    if ipc_root.exists():
        shutil.rmtree(ipc_root, ignore_errors=True)
    if owned_mmap_dir is not None and owned_mmap_dir.exists():
        shutil.rmtree(owned_mmap_dir)


async def _run_tick_sweep_subprocesses_async(
    payloads: list[dict[str, Any]],
    ipc_root: Path,
    owned_mmap_dir: Path | None,
    *,
    cancel_token: Any = None,
) -> tuple[dict[int, dict[str, Any]], dict[int, int]]:
    """Launch Job-Object managed child processes with cancellation support & join-before-delete."""
    ipc_root.mkdir(parents=True, exist_ok=True)
    parent_pkg = __package__.rsplit(".", 1)[0] if __package__ and "." in __package__ else ""
    worker_mod = f"{parent_pkg}._tick_sweep_worker" if parent_pkg else "_tick_sweep_worker"
    cells_by_idx: dict[int, dict[str, Any]] = {}
    worker_rss: dict[int, int] = {}
    workers: list[tuple[asyncio.subprocess.Process, Job, Path]] = []
    comm_tasks: dict[asyncio.Task[tuple[bytes, bytes]], tuple[asyncio.subprocess.Process, Job, Path]] = {}

    try:
        for idx, pl in enumerate(payloads):
            if _is_cancelled(cancel_token):
                raise RuntimeError("Tick sweep cancelled.")
            req_p = ipc_root / f"req_{idx}.pkl"
            res_p = ipc_root / f"res_{idx}.pkl"
            with open(req_p, "wb") as fh:
                pickle.dump(pl, fh, protocol=pickle.HIGHEST_PROTOCOL)
            proc, job = await spawn(
                [sys.executable, "-B", "-m", worker_mod, str(req_p), str(res_p)],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            workers.append((proc, job, res_p))
            comm_tasks[asyncio.create_task(proc.communicate())] = (proc, job, res_p)

        pending: set[asyncio.Task[tuple[bytes, bytes]]] = set(comm_tasks.keys())
        timeout = 0.05 if cancel_token is not None else None
        while pending:
            if _is_cancelled(cancel_token):
                raise RuntimeError("Tick sweep cancelled.")
            done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for tsk in done:
                proc, _job, res_p = comm_tasks[tsk]
                _, stderr_b = tsk.result()
                _collect_worker_chunk_file(proc, stderr_b, res_p, cells_by_idx, worker_rss)
    except BaseException:
        for _proc, job, _res_p in workers:
            job.terminate()
        raise
    finally:
        await _teardown_tick_workers(workers, comm_tasks, ipc_root, owned_mmap_dir)
    return cells_by_idx, worker_rss


def _run_tick_sweep_subprocesses(
    payloads: list[dict[str, Any]],
    ipc_root: Path,
    owned_mmap_dir: Path | None,
    *,
    cancel_token: Any = None,
) -> tuple[dict[int, dict[str, Any]], dict[int, int]]:
    """Synchronous bridge for Job-Object managed tick sweep worker subprocesses."""
    return _run_coro_sync(
        _run_tick_sweep_subprocesses_async(
            payloads,
            ipc_root,
            owned_mmap_dir,
            cancel_token=cancel_token,
        )
    )


def _build_tick_sweep_payloads(
    chunks: list[list[tuple[int, dict[str, Any]]]],
    *,
    eff_mmap_path: str,
    specs: list[Any],
    config: EngineConfig,
    base_params: dict[str, Any] | None,
    common_fields: dict[str, Any],
) -> list[dict[str, Any]]:
    spec_dicts = [asdict(sp) for sp in specs]
    cfg_dict = {k: getattr(config, k) for k in _TICK_SWEEP_CFG_FIELDS}
    cfg_dict["risk_free_per_day"] = _scalarize_rf_for_worker(cfg_dict.get("risk_free_per_day"))
    merged_base = {**config.params, **(base_params or {})}
    return [
        {
            "mmap_path": eff_mmap_path,
            "specs": spec_dicts,
            "config": cfg_dict,
            "base_params": merged_base,
            **common_fields,
            "chunk": ch,
        }
        for ch in chunks
    ]


def _resolve_tick_sweep_mmap(
    mmap_path: str | Path | None,
    parquet_files: list[tuple[str | Path, int]] | None,
    scratch_root: str | Path | None,
    *,
    is_trade: bool,
    start_ns: int | None,
    end_ns: int | None,
    warmup_start_ns: int | None,
) -> tuple[str, Path | None]:
    if mmap_path is not None:
        return str(mmap_path), None
    if not parquet_files or scratch_root is None:
        raise ValueError("run_tick_mmap_sweep requires mmap_path or (parquet_files + scratch_root).")
    if warmup_start_ns is not None and start_ns is not None:
        build_start_ns: int | None = min(int(warmup_start_ns), int(start_ns))
    else:
        build_start_ns = int(warmup_start_ns) if warmup_start_ns is not None else start_ns
    meta = build_tick_mmap_workspace(
        parquet_files,
        scratch_root,
        is_trade=is_trade,
        start_ns=build_start_ns,
        end_ns=end_ns,
    )
    return str(meta["path"]), Path(meta["mmapDir"])


def _resolve_tick_sweep_rf_per_bar(
    ordered_cells: list[dict[str, Any]],
    base_rf: Any,
    *,
    specs: Any = None,
    annualization: int = 252,
) -> Any:
    sub_cell = next(
        (
            c for c in ordered_cells
            if c.get("state") == "completed" and c.get("useSubdaily") and int(c.get("bucketNs") or 0) > 0
        ),
        None,
    )
    if sub_cell is None:
        return base_rf
    day_ns = trading_day_ns_for_specs(specs, annualization=annualization)
    buckets_per_day = max(1.0, float(day_ns) / float(int(sub_cell["bucketNs"])))
    rf_scalar = _scalarize_rf_for_worker(base_rf)
    return (rf_scalar / buckets_per_day) if rf_scalar is not None else None


def _signals_to_pure_py(signals: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert numpy arrays inside signal tables to pure-Python lists so tick sweep workers stay numpy-free."""
    if not signals:
        return None
    out: dict[str, Any] = {}
    for name, table in signals.items():
        t_raw = table.get("times_ns")
        times_py = t_raw.tolist() if hasattr(t_raw, "tolist") else list(t_raw)
        vals_py = {
            k: (v.tolist() if hasattr(v, "tolist") else [list(row) for row in v])
            for k, v in (table.get("values") or {}).items()
        }
        avail_py = {
            k: (v.tolist() if hasattr(v, "tolist") else [list(row) for row in v])
            for k, v in (table.get("available") or {}).items()
        }
        out[name] = {"times_ns": times_py, "values": vals_py, "available": avail_py}
    return out


def run_tick_mmap_sweep(
    specs: list[Any],
    axes: list[dict[str, Any]],
    config: EngineConfig,
    *,
    mmap_path: str | Path | None = None,
    parquet_files: list[tuple[str | Path, int]] | None = None,
    scratch_root: str | Path | None = None,
    is_trade: bool = False,
    start_ns: int | None = None,
    end_ns: int | None = None,
    warmup_start_ns: int | None = None,
    source: str | None = None,
    filename: str = "<tick_strategy>",
    common_dir: Path | str | None = None,
    factory_module: str | None = None,
    factory_name: str | None = None,
    base_params: dict[str, Any] | None = None,
    metric: str = "sharpe",
    max_workers: int = 8,
    record_history: bool = False,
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
    """Run a Windows-safe Job-Object managed multi-process 40B aligned mmap tick sweep (G2)."""
    norm_axes, combos = expand_axes(axes)
    total = len(combos)
    if total == 0:
        raise ValueError("Tick sweep produced zero parameter combinations.")
    eff_cancel = cancel_token if cancel_token is not None else config.cancel_token
    if _is_cancelled(eff_cancel):
        raise RuntimeError("Tick sweep cancelled.")

    eff_mmap_path, owned_mmap_dir = _resolve_tick_sweep_mmap(
        mmap_path, parquet_files, scratch_root,
        is_trade=is_trade, start_ns=start_ns, end_ns=end_ns, warmup_start_ns=warmup_start_ns,
    )
    chunks = _chunk_combos(combos, max(1, min(int(max_workers), total)))
    payloads = _build_tick_sweep_payloads(
        chunks, eff_mmap_path=eff_mmap_path, specs=specs, config=config, base_params=base_params,
        common_fields={
            "source": source, "filename": filename,
            "common_dir": str(common_dir) if common_dir is not None else None,
            "factory_module": factory_module, "factory_name": factory_name,
            "record_history": record_history, "subdaily_bucket_ns": subdaily_bucket_ns,
            "start_ns": start_ns, "end_ns": end_ns, "warmup_start_ns": warmup_start_ns,
            "fx_events": fx_events, "funding_events": funding_events,
            "corporate_actions": corporate_actions, "session_boundaries": session_boundaries,
            "mark_events": mark_events, "index_events": index_events,
            "extra_series": extra_series, "signals": _signals_to_pure_py(signals),
            "fundamentals": fundamentals,
        },
    )
    ipc_root = (owned_mmap_dir or Path(eff_mmap_path).parent) / f"_ipc_{uuid4().hex[:8]}"
    cells_by_idx, worker_rss = _run_tick_sweep_subprocesses(payloads, ipc_root, owned_mmap_dir, cancel_token=eff_cancel)
    ordered_cells = [cells_by_idx[i] for i in range(total)]
    eff_rf_bar = _resolve_tick_sweep_rf_per_bar(
        ordered_cells, config.risk_free_per_day, specs=specs, annualization=config.annualization
    )
    return _summarize_sweep_cells(
        norm_axes, ordered_cells, metric,
        returns_key="returns", risk_free_per_bar=eff_rf_bar, worker_rss=worker_rss,
        rss_key="workerPeakPrivateRssBytes", require_all_rss=False, include_ticks_processed=True,
    )
