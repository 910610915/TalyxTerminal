"""Isolated Screener Python-script worker pool and bundle runner.

Spawns ``modules.market.backend.screener_worker`` inside a Windows Job Object
WITHOUT ``allow_breakaway``, ensuring timeouts and cancellations cleanly terminate
the worker process tree without affecting Market.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import shutil
import sys
import uuid
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.jobs import Job, spawn

from ..common import MarketError
from ..routing import in_worker
from ..screener_formula import SCRIPT_SIGNATURE_HINT

if TYPE_CHECKING:
    from ..screener import Screener
    from ..screener_formula import _EvalContext

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_SCRIPT_TIMEOUT_SECONDS = 15.0
_BAR_NAMES = (
    "open", "high", "low", "close", "volume", "turnover",
    "buyVolume", "sellVolume", "delta", "poc", "limit_up", "limit_down",
)
_PRICE_NAMES = ("open", "high", "low", "close")


class ScreenerWorkerPool:
    """Manages one reusable ``screener_worker`` subprocess inside a Windows Job Object
    WITHOUT ``allow_breakaway``, so timeouts kill the worker tree cleanly without affecting Market."""

    def __init__(self, tmp_root: Path):
        self.tmp_root = tmp_root
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._job: Job | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=64)
        self._dirty = False
        self._ids = itertools.count(1)

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError):
            pass

    async def _cancel_stderr(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, OSError, ValueError):
            pass

    async def _collect_stderr_tail(self) -> str:
        if self._stderr_task is not None and not self._stderr_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._stderr_task), timeout=0.5)
            except (TimeoutError, asyncio.CancelledError):
                pass
        return "\n".join(self._stderr_tail).strip()

    def _kill_sync(self) -> None:
        """Synchronously terminate a desynced worker even during task cancellation."""
        self._dirty = True
        if self._job is not None:
            try:
                self._job.terminate()
            except OSError:
                pass
        elif self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass

    async def _ensure_started(self) -> None:
        if not self._dirty and self._proc is not None and self._proc.returncode is None:
            return
        await self._cleanup_proc()
        self._stderr_tail.clear()
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(ROOT), str(ROOT / "sdk"), *(p for p in [env.get("PYTHONPATH")] if p)]
        )
        # IMPORTANT: allow_breakaway=False (default) so timeout kills cleanly inside Job.
        self._proc, self._job = await spawn(
            [sys.executable, "-B", "-m", "modules.market.backend.screener_worker"],
            cwd=ROOT,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
        try:
            line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=15.0)
        except BaseException:
            self._kill_sync()
            await self._cleanup_proc()
            raise
        if not line:
            err = await self._collect_stderr_tail()
            await self._cleanup_proc()
            raise MarketError("unavailable", t("Screener worker failed to start: {err}", err=err[-200:]))
        msg = json.loads(line)
        if msg.get("op") != "ready":
            await self._cleanup_proc()
            raise MarketError("unavailable", t("Unexpected screener worker handshake"))

    async def _cleanup_proc(self) -> None:
        proc, job, stderr_task = self._proc, self._job, self._stderr_task
        self._proc = None
        self._job = None
        self._stderr_task = None
        self._dirty = False
        if job is not None:
            try:
                job.terminate()
                if proc is not None:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (TimeoutError, OSError):
                pass
            finally:
                job.close()
        elif proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (ProcessLookupError, TimeoutError, OSError):
                pass
        await self._cancel_stderr(stderr_task)

    async def _read_reply(self, req_id: int, deadline: float, timeout: float) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdout is not None
        loop = asyncio.get_running_loop()
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                await self._cleanup_proc()
                raise MarketError(
                    "timeout",
                    t("Screen script timed out after {sec} s and was terminated", sec=round(timeout, 1)),
                )
            try:
                line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
            except TimeoutError as exc:
                await self._cleanup_proc()
                raise MarketError(
                    "timeout",
                    t("Screen script timed out after {sec} s and was terminated", sec=round(timeout, 1)),
                ) from exc
            if not line:
                err_text = await self._collect_stderr_tail()
                await self._cleanup_proc()
                raise MarketError(
                    "unavailable",
                    t("Screener worker exited unexpectedly: {err}", err=err_text[-200:]),
                )
            try:
                reply = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await self._cleanup_proc()
                raise MarketError(
                    "unavailable",
                    t("Screener worker returned malformed response: {err}", err=str(exc)[:120]),
                ) from exc
            reply_id = reply.get("id")
            if isinstance(reply_id, int) and reply_id < req_id:
                continue
            if reply_id != req_id:
                await self._cleanup_proc()
                raise MarketError("unavailable", t("Screener worker protocol mismatch"))
            self._dirty = False
            return reply

    async def execute(
        self,
        bundle_dir: Path,
        script: str,
        *,
        script_path: str | None = None,
        timeout: float = DEFAULT_SCRIPT_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        async with self._lock:
            await self._ensure_started()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            req_id = next(self._ids)
            payload = {
                "id": req_id,
                "bundleDir": str(bundle_dir),
                "script": script,
                "scriptPath": script_path,
            }
            self._dirty = True
            deadline = asyncio.get_running_loop().time() + float(timeout)
            try:
                self._proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
                reply = await self._read_reply(req_id, deadline, timeout)
            except asyncio.CancelledError:
                self._kill_sync()
                raise
            except (MarketError, ContractError):
                raise
            except BaseException:
                self._kill_sync()
                await self._cleanup_proc()
                raise
            if not reply.get("ok"):
                err_text = str(reply.get("error") or "unknown error")
                if "screen" in err_text.lower() or "SCREEN" in err_text:
                    err_text = f"{err_text}. {SCRIPT_SIGNATURE_HINT}"
                raise ContractError(
                    "invalid_input",
                    t("Screen script failed: {err}", err=err_text),
                    {"line": reply.get("line")},
                )
            return reply

    async def close(self) -> None:
        async with self._lock:
            await self._cleanup_proc()


def write_script_bundle(
    bundle_dir: Path,
    ctx: _EvalContext,
    *,
    adjusted: bool,
    requested_fields: set[str] | None,
) -> None:
    """Serialize aligned bar, financial, and snapshot NumPy matrices for ``screener_worker``."""
    req_f = set(requested_fields or ())
    bundle_dir.mkdir(parents=True, exist_ok=True)
    src_bars = ctx.adj if adjusted else ctx.raw
    cols = int(src_bars["close"].shape[1])
    np.save(bundle_dir / "lengths.npy", ctx.lengths)

    if req_f:
        selected_bars = [nm for nm in _BAR_NAMES if nm in req_f or nm == "close"]
        if "buy_volume" in req_f and "buyVolume" not in selected_bars:
            selected_bars.append("buyVolume")
        if "sell_volume" in req_f and "sellVolume" not in selected_bars:
            selected_bars.append("sellVolume")
    else:
        selected_bars = list(_BAR_NAMES)

    for name in selected_bars:
        arr = src_bars.get(name)
        if arr is not None and arr.size > 0:
            np.save(bundle_dir / f"{name}.npy", arr)
    if adjusted and (not req_f or any(f.startswith("raw_") for f in req_f)):
        for name in _PRICE_NAMES:
            if (not req_f or f"raw_{name}" in req_f) and ctx.raw[name].size > 0:
                np.save(bundle_dir / f"raw_{name}.npy", ctx.raw[name])

    fin_files: dict[str, str] = {}
    for k, arr in ctx.financials.items():
        resolved = ctx.metric_1d(k)
        fn = f"fin_{len(fin_files)}.npy"
        np.save(bundle_dir / fn, arr if resolved is None else resolved)
        fin_files[k] = fn

    snap_files: dict[str, str] = {}
    for k, arr in ctx.snapshots.items():
        if arr.dtype.kind in ("f", "i", "u", "b"):
            if req_f and k not in req_f and k not in ("last", "pct", "volume", "turnover"):
                continue
            resolved = ctx.metric_1d(k)
            src_arr = resolved if (resolved is not None and resolved.dtype.kind in ("f", "i", "u", "b")) else arr
            fn = f"snap_{len(snap_files)}.npy"
            np.save(bundle_dir / fn, src_arr.astype(np.float64))
            snap_files[k] = fn

    meta = {
        "instrumentIds": ctx.instrument_ids,
        "symbols": ctx.symbols,
        "names": ctx.names,
        "venues": ctx.venues,
        "industries": ctx.industries,
        "cols": cols,
        "financialFiles": fin_files,
        "snapshotFiles": snap_files,
    }
    (bundle_dir / "meta.json").write_text(json.dumps(meta, separators=(",", ":")), encoding="utf-8")


async def run_script_worker(
    screener: Screener,
    ctx: _EvalContext,
    script: str,
    *,
    adjusted: bool,
    requested_fields: set[str] | None = None,
    script_path: str | None,
    timeout: float,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Write a temporary worker bundle, execute ``script`` in isolation, and always clean up."""
    bundle_dir = screener.tmp_root / f"run-{uuid.uuid4().hex[:12]}"
    await in_worker(write_script_bundle, bundle_dir, ctx, adjusted=adjusted, requested_fields=requested_fields)
    try:
        reply = await screener.worker.execute(bundle_dir, script, script_path=script_path, timeout=timeout)
        return list(reply.get("matched") or []), dict(reply.get("extra") or {})
    finally:
        await in_worker(shutil.rmtree, bundle_dir, True)
