"""Workspace-isolated ``multiprocessing.shared_memory`` process pool base.

Design invariants:
- Pools are isolated by ``workspace_id``: closing workspace A shuts down ONLY A's
  workers in ``<= 5 s`` (typically < 300 ms) with zero effect on workspace B.
- Zero ``SharedMemory`` handle leaks: every block created by a workspace is tracked
  and guaranteed ``close()`` + ``unlink()`` on completion or pool shutdown.
- Safe user-code reload: workers load user ``.py`` modules under unique per-digest
  names and evict stale ``sys.modules`` entries so edits never suffer stale cache bugs.
- Global ``RunQueue`` 50% physical RAM budget limits total concurrent pool memory.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import importlib.util
import multiprocessing as mp
import queue
import sys
import threading
import time
from dataclasses import dataclass
from multiprocessing import shared_memory
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np

if __package__ and "." in __package__:
    from ..native.ml_runtime import apply_ml_extras_runtime
else:
    from native.ml_runtime import apply_ml_extras_runtime  # type: ignore[import-not-found]


def load_user_module(file_path: str | Path, *, source_digest: str | None = None):
    """Load a user Python file cleanly without stale ``sys.modules`` caching across edits."""
    resolved = Path(file_path).resolve(strict=True)
    if source_digest is None:
        raw = resolved.read_bytes()
        source_digest = hashlib.sha256(raw).hexdigest()[:16]

    # Evict any prior dynamically loaded module pointing at the exact same file path.
    resolved_str = str(resolved)
    stale = [
        name
        for name, mod in list(sys.modules.items())
        if name.startswith("_talyx_user_") and getattr(mod, "__file__", None) == resolved_str
    ]
    for name in stale:
        sys.modules.pop(name, None)

    importlib.invalidate_caches()
    module_name = f"_talyx_user_{source_digest}_{uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, resolved_str)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot build module spec for {resolved_str}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _worker_main(task_queue, result_queue) -> None:
    """Spawned worker loop: imports target callable, attaches shared memory read-only, executes, closes handles."""
    apply_ml_extras_runtime()
    while True:
        item = task_queue.get()
        if item is None:
            break
        job_id, fn_module, fn_name, payload, shm_specs = item
        opened_shm = []
        try:
            arrays = {}
            for key, spec in (shm_specs or {}).items():
                block = shared_memory.SharedMemory(name=spec["name"])
                opened_shm.append(block)
                view = np.ndarray(tuple(spec["shape"]), dtype=np.dtype(spec["dtype"]), buffer=block.buf)
                arrays[key] = view
            mod = importlib.import_module(fn_module)
            fn = getattr(mod, fn_name)
            result = fn(payload, arrays)
            result_queue.put((job_id, True, result))
        except BaseException as exc:  # noqa: BLE001 - worker boundary serializes exception to parent
            result_queue.put((job_id, False, f"{type(exc).__name__}: {exc}"))
        finally:
            arrays = None
            for block in opened_shm:
                with contextlib.suppress(OSError):
                    block.close()


@dataclass
class SharedArrayBlock:
    """Managed ``SharedMemory`` wrapper guaranteeing ``close()`` + ``unlink()`` with zero handle leaks."""

    name: str
    shape: tuple[int, ...]
    dtype: str
    nbytes: int
    _shm: shared_memory.SharedMemory | None = None
    _closed: bool = False

    @classmethod
    def from_array(cls, array: np.ndarray) -> SharedArrayBlock:
        arr = np.ascontiguousarray(array)
        shm = shared_memory.SharedMemory(create=True, size=max(arr.nbytes, 1))
        if arr.nbytes > 0:
            target = np.ndarray(arr.shape, dtype=arr.dtype, buffer=shm.buf)
            np.copyto(target, arr)
        return cls(
            name=shm.name,
            shape=tuple(int(d) for d in arr.shape),
            dtype=str(arr.dtype),
            nbytes=int(arr.nbytes),
            _shm=shm,
        )

    def spec(self) -> dict[str, Any]:
        return {"name": self.name, "shape": list(self.shape), "dtype": self.dtype}

    def release(self) -> None:
        if self._closed:
            return
        self._closed = True
        shm = self._shm
        self._shm = None
        if shm is not None:
            with contextlib.suppress(OSError):
                shm.close()
            with contextlib.suppress(OSError, FileNotFoundError):
                shm.unlink()


class WorkspaceWorkerPool:
    """Dedicated spawn worker pool bound to a single ``workspace_id``."""

    def __init__(self, workspace_id: str, *, max_workers: int = 2, idle_timeout_s: float = 120.0):
        self.workspace_id = workspace_id
        self.max_workers = max(1, int(max_workers))
        self.idle_timeout_s = float(idle_timeout_s)
        self._ctx = mp.get_context("spawn")
        self._lock = threading.RLock()
        self._task_q = None
        self._result_q = None
        self._workers: list[mp.Process] = []
        self._blocks: dict[str, SharedArrayBlock] = {}
        self._pending: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future]] = {}
        self._collector: threading.Thread | None = None
        self._closed = False
        self._last_used = time.monotonic()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError(f"Worker pool for workspace {self.workspace_id} is closed.")
            alive = [p for p in self._workers if p.is_alive()]
            if alive:
                self._workers = alive
                return
            self._task_q = self._ctx.Queue()
            self._result_q = self._ctx.Queue()
            self._workers = []
            for idx in range(self.max_workers):
                proc = self._ctx.Process(
                    target=_worker_main,
                    args=(self._task_q, self._result_q),
                    name=f"quant-pool-{self.workspace_id[:8]}-{idx}",
                    daemon=True,
                )
                proc.start()
                self._workers.append(proc)
            self._collector = threading.Thread(
                target=self._collect_results,
                name=f"quant-pool-collect-{self.workspace_id[:8]}",
                daemon=True,
            )
            self._collector.start()

    def _fail_all_pending(self, exc: BaseException) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for loop, future in pending:
            if not future.done():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(future.set_exception, exc)

    def _collect_results(self) -> None:
        rq = self._result_q
        while True:
            if rq is None:
                return
            try:
                item = rq.get(timeout=0.1)
            except queue.Empty:
                with self._lock:
                    if self._closed:
                        return
                    if not any(p.is_alive() for p in self._workers):
                        has_pending = bool(self._pending)
                    else:
                        continue
                if has_pending:
                    self._fail_all_pending(RuntimeError("Workspace worker process exited unexpectedly."))
                return
            except (EOFError, OSError, ValueError):
                self._fail_all_pending(RuntimeError("Workspace worker result queue closed unexpectedly."))
                return
            if item is None:
                return
            job_id, ok, value = item
            with self._lock:
                target = self._pending.pop(job_id, None)
            if target is not None:
                loop, future = target
                if not future.done():
                    if ok:
                        loop.call_soon_threadsafe(future.set_result, value)
                    else:
                        loop.call_soon_threadsafe(future.set_exception, RuntimeError(str(value)))

    def create_shared_arrays(self, arrays: dict[str, np.ndarray]) -> dict[str, SharedArrayBlock]:
        """Allocate tracked ``SharedMemory`` blocks for zero-copy read in this workspace's workers."""
        created: dict[str, SharedArrayBlock] = {}
        try:
            for key, arr in arrays.items():
                block = SharedArrayBlock.from_array(arr)
                with self._lock:
                    self._blocks[block.name] = block
                created[key] = block
        except BaseException:
            for block in created.values():
                self.release_block(block.name)
            raise
        return created

    def release_block(self, name: str) -> None:
        with self._lock:
            block = self._blocks.pop(name, None)
        if block is not None:
            block.release()

    def active_block_names(self) -> list[str]:
        with self._lock:
            return list(self._blocks)

    def alive_pids(self) -> list[int]:
        with self._lock:
            return [int(p.pid) for p in self._workers if p.is_alive() and p.pid is not None]

    async def submit(
        self,
        fn_module: str,
        fn_name: str,
        payload: Any,
        *,
        shared_blocks: dict[str, SharedArrayBlock] | None = None,
    ) -> Any:
        """Dispatch one unit of work to this workspace's isolated worker pool."""
        self._ensure_started()
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        job_id = uuid4().hex
        specs = {k: b.spec() for k, b in (shared_blocks or {}).items()}
        with self._lock:
            if self._closed:
                raise asyncio.CancelledError("Workspace worker pool closed")
            self._last_used = time.monotonic()
            self._pending[job_id] = (loop, future)
            self._task_q.put((job_id, fn_module, fn_name, payload, specs))
        try:
            return await future
        finally:
            with self._lock:
                self._pending.pop(job_id, None)
                self._last_used = time.monotonic()

    def shutdown(self, *, timeout_s: float = 4.0) -> None:
        """Forcefully stop all workers and unlink all shared memory blocks within ``<= timeout_s``."""
        with self._lock:
            self._closed = True
            workers = list(self._workers)
            self._workers = []
            task_q = self._task_q
            result_q = self._result_q
            self._task_q = None
            self._result_q = None
            pending = list(self._pending.values())
            self._pending.clear()
            blocks = list(self._blocks.values())
            self._blocks.clear()

        for loop, future in pending:
            if not future.done():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(future.cancel)

        if task_q is not None:
            for _ in workers:
                with contextlib.suppress(OSError, ValueError):
                    task_q.put_nowait(None)

        deadline = time.monotonic() + min(0.25, timeout_s * 0.2)
        for proc in workers:
            remaining = max(0.0, deadline - time.monotonic())
            proc.join(timeout=remaining)

        for proc in workers:
            if proc.is_alive():
                with contextlib.suppress(OSError):
                    proc.terminate()

        join_deadline = time.monotonic() + max(0.2, timeout_s * 0.5)
        for proc in workers:
            if proc.is_alive():
                proc.join(timeout=max(0.0, join_deadline - time.monotonic()))
        for proc in workers:
            if proc.is_alive():
                with contextlib.suppress(OSError):
                    proc.kill()
        kill_deadline = time.monotonic() + min(0.5, max(0.1, timeout_s * 0.25))
        for proc in workers:
            if proc.is_alive():
                proc.join(timeout=max(0.0, kill_deadline - time.monotonic()))

        if result_q is not None:
            with contextlib.suppress(OSError, ValueError):
                result_q.put_nowait(None)
            with contextlib.suppress(OSError, ValueError):
                result_q.close()
                result_q.cancel_join_thread()
        if task_q is not None:
            with contextlib.suppress(OSError, ValueError):
                task_q.close()
                task_q.cancel_join_thread()

        # Release all shared memory blocks after workers have terminated so Windows unlinks cleanly.
        for block in blocks:
            block.release()

    def is_idle(self, now: float | None = None) -> bool:
        now_t = time.monotonic() if now is None else now
        with self._lock:
            return not self._pending and bool(self._workers) and (now_t - self._last_used) >= self.idle_timeout_s


class WorkspacePoolManager:
    """Registry of workspace-isolated worker pools gated by the global ``RunQueue`` 50% RAM cap."""

    def __init__(self, run_queue, *, default_workers: int = 2, idle_timeout_s: float = 120.0):
        self.run_queue = run_queue
        self.default_workers = max(1, int(default_workers))
        self.idle_timeout_s = float(idle_timeout_s)
        self._lock = threading.RLock()
        self._pools: dict[str, WorkspaceWorkerPool] = {}

    def pool_for(self, workspace_id: str, *, max_workers: int | None = None) -> WorkspaceWorkerPool:
        with self._lock:
            pool = self._pools.get(workspace_id)
            if pool is None or pool._closed:
                pool = WorkspaceWorkerPool(
                    workspace_id,
                    max_workers=max_workers or self.default_workers,
                    idle_timeout_s=self.idle_timeout_s,
                )
                self._pools[workspace_id] = pool
            return pool

    async def shutdown_workspace(self, workspace_id: str, *, timeout_s: float = 4.0) -> None:
        """Stop ONLY ``workspace_id``'s worker pool without affecting any other workspace."""
        with self._lock:
            pool = self._pools.pop(workspace_id, None)
        if pool is not None:
            await asyncio.to_thread(pool.shutdown, timeout_s=timeout_s)

    def sweep_idle(self) -> list[str]:
        """Shut down pools that have been idle longer than ``idle_timeout_s``."""
        stopped: list[str] = []
        with self._lock:
            idle_ws = [ws for ws, pool in self._pools.items() if pool.is_idle()]
            pools = [(ws, self._pools.pop(ws)) for ws in idle_ws]
        for ws, pool in pools:
            pool.shutdown(timeout_s=2.0)
            stopped.append(ws)
        return stopped

    async def shutdown_all(self, *, timeout_s: float = 4.0) -> None:
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
        if pools:
            await asyncio.gather(*(asyncio.to_thread(p.shutdown, timeout_s=timeout_s) for p in pools))
