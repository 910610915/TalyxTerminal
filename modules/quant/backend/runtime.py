"""What Quant's services hold as ``ctx``: the platform as Quant uses it, on the SDK.

Bridges ``sdk/talyx_sdk/process.py`` ``_TASK_ACTIVITY`` so ``task=True`` actions attach
``openTarget``, deliver ``set_result``, keep ``call.progress`` tiny (<500 bytes), and
explicitly terminate subprocess trees + mark DB ``cancelled`` on ``asyncio.CancelledError``.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError, wire
from talyx_sdk.i18n import t
from talyx_sdk.jobs import spawn
from talyx_sdk.process import _TASK_ACTIVITY, Context
from talyx_sdk.uv import Environments

WORKSPACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("quant_workspace", default=None)
CALL: contextvars.ContextVar[Any] = contextvars.ContextVar("quant_call", default=None)
ACTIVITY: contextvars.ContextVar[Any] = contextvars.ContextVar("quant_activity", default=None)
ACTIVITY_RUN: contextvars.ContextVar[str | None] = contextvars.ContextVar("quant_activity_run", default=None)
HAND_OVER_SECONDS = 24 * 3600
LINE_LIMIT = 16 * 1024 * 1024


def call_attribution() -> dict[str, Any]:
    call = CALL.get()
    return {"callId": call.call_id if call else None, "callOrigin": call.caller.origin if call else None}


def current_task_activity():
    """Return the active SDK ``_TASK_ACTIVITY`` or Quant-owned ``ACTIVITY`` if present."""
    return ACTIVITY.get() or _TASK_ACTIVITY.get()


def attach_task_target(open_target: dict[str, Any], *, run_id: str | None = None) -> None:
    """Attach ``openTarget`` onto the active SDK ``_TASK_ACTIVITY`` so the task panel opens the run/snapshot."""
    activity = current_task_activity()
    if activity is not None:
        activity.open_target = open_target
    if run_id is not None:
        ACTIVITY_RUN.set(run_id)


def finalize_task_activity(result: Any) -> None:
    """Populate ``set_result`` on the active SDK ``_TASK_ACTIVITY`` (SDK does not auto-populate it)."""
    activity = current_task_activity()
    if activity is not None and hasattr(activity, "set_result"):
        activity.set_result(result)


class Quant:
    """The platform as Quant's services use it."""

    def __init__(self, ctx: Context, directories: dict):
        self.sdk = ctx
        self.data_dir = Path(directories["dataDir"])
        self.user_dir = Path(directories["userDir"])
        self.environments = Environments(directories["environmentsDir"])
        self.processes = Processes(self)
        self.handlers: dict = {}
        self.files = self.data_dir / "files"
        self.handoff = self.data_dir / "handoff"
        self._workspace_closers: list[Callable[[str], Any]] = []
        for folder in (self.files, self.handoff):
            folder.mkdir(parents=True, exist_ok=True)

    def register_workspace_closer(self, fn: Callable[[str], Any]) -> None:
        self._workspace_closers.append(fn)

    async def stop_workspace(self, workspace_id: str) -> None:
        """Stop all workspace-scoped pools, processes, and background work in <= 5 s."""
        await self.processes.cancel_workspace(workspace_id)
        for closer in list(self._workspace_closers):
            res = closer(workspace_id)
            if hasattr(res, "__await__"):
                await res

    # ── calling and publishing ────────────────────────────────────────────────
    async def call(self, name: str, input: Any, *, workspace: str | None = None) -> Any:
        """A public action of another module or the platform, for the active or given workspace."""
        from .changes import active, remember_child

        workspace = workspace or WORKSPACE.get()
        context = active()
        if context and context[1].caller.origin != "user" and name in {
            "developer.documents.edit",
            "developer.documents.save",
            "developer.documents.create",
        }:
            result, child = await self.sdk.call_with_id(name, input, workspace=workspace)
            changed = await self.sdk.call("platform.changes.list", {"callIds": [child]}, workspace=workspace)
            if changed:
                remember_child(context, child)
            return result
        return await self.sdk.call(name, input, workspace=workspace)

    def publish(self, event: str, payload: Any) -> None:
        spec = self.sdk.process.module.events[event]
        self.sdk.process.send({"t": "event", "cap": f"quant.{event}"}, self.sdk.process.codec(spec.payload).check(payload))

    async def developer(self, name: str, input: Any) -> Any:
        """Call a Developer action, returning None when Developer is not installed."""
        try:
            return await self.call(name, input)
        except ContractError as error:
            if error.code in ("unknown_capability", "not_found") and "developer" in error.message.lower():
                return None
            raise

    async def setting(self, key: str, workspace: str | None = None) -> Any:
        return await self.sdk.platform.setting(key, workspace=workspace or self.workspace())

    @property
    def platform(self):
        return self.sdk.platform

    @staticmethod
    def workspace() -> str:
        workspace = WORKSPACE.get()
        if not workspace:
            raise ContractError("invalid_input", t("Quant works in a workspace; this request names none."))
        return workspace

    # ── background work ───────────────────────────────────────────────────────
    def start(
        self,
        coroutine,
        title: str = "Quant work",
        *,
        run_record=None,
        activity=None,
        workspace: str | None = None,
        report_activity: bool = True,
    ) -> asyncio.Task:
        """Run ``coroutine`` in workspace context; report workspace activity unless ``report_activity`` is False."""
        workspace = workspace or (run_record["workspaceId"] if run_record is not None else WORKSPACE.get())
        if not report_activity:
            context = contextvars.copy_context()
            context.run(ACTIVITY.set, None)
            context.run(_TASK_ACTIVITY.set, None)
            context.run(ACTIVITY_RUN.set, None)
            context.run(WORKSPACE.set, workspace)
            return asyncio.create_task(coroutine, context=context)
        if not workspace:
            return asyncio.get_running_loop().create_task(coroutine)
        owns_activity = activity is None
        if owns_activity:
            details = (
                {}
                if run_record is None
                else {
                    "call_id": run_record.get("callId"),
                    "origin": run_record.get("callOrigin") or "module",
                    "open_target": {"module": "quant", "panelType": "workspace", "objectId": "run:" + run_record["id"]},
                }
            )
            activity = self.sdk.activity(workspace, title, **details)

        context = contextvars.copy_context()
        context.run(ACTIVITY.set, activity)
        context.run(ACTIVITY_RUN.set, run_record["id"] if run_record is not None else None)
        context.run(WORKSPACE.set, workspace)

        async def run_and_report():
            try:
                return await coroutine
            finally:
                others = [task for task in activity.tasks if task is not asyncio.current_task()]
                if others:
                    await asyncio.gather(*others, return_exceptions=True)
                if hasattr(self, "run_result") and run_record is not None:
                    result = await self.run_result(run_record["id"])
                    activity.set_result(result)

        work = run_and_report() if owns_activity and run_record is not None else coroutine
        return activity.add_task(asyncio.create_task(work, context=context))

    # ── files ─────────────────────────────────────────────────────────────────
    async def hand_over(self, path: Path, name: str, *, move: bool = False) -> dict:
        sha = await asyncio.to_thread(_digest, path)
        target = self.handoff / f"{sha[:32]}-{Path(name).name}"
        if not target.exists():
            temporary = target.with_name(f".{uuid.uuid4().hex}.tmp")
            if move:
                os.replace(path, temporary)
            else:
                try:
                    os.link(path, temporary)
                except OSError:
                    await asyncio.to_thread(shutil.copyfile, path, temporary)
            os.replace(temporary, target)
        elif move:
            Path(path).unlink()
        os.utime(target)
        return {"path": str(target), "sha256": sha, "bytes": target.stat().st_size}

    def sweep_handoff(self) -> None:
        cutoff = time.time() - HAND_OVER_SECONDS
        for item in self.handoff.iterdir():
            with contextlib.suppress(OSError):
                if item.stat().st_mtime < cutoff:
                    item.unlink()

    async def keep(self, reference: dict, owner: str) -> dict:
        target = self.files / reference["sha256"]
        if not target.exists():
            temporary = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
            try:
                os.link(reference["path"], temporary)
            except OSError:
                await asyncio.to_thread(shutil.copyfile, reference["path"], temporary)
            if await asyncio.to_thread(_digest, temporary) != reference["sha256"]:
                temporary.unlink()
                raise ContractError("conflict", t("A handed-over file changed after it was handed over."))
            os.replace(temporary, target)
        owners = self.files / (reference["sha256"] + ".owners")
        owners.mkdir(exist_ok=True)
        (owners / hashlib.sha256(owner.encode()).hexdigest()[:32]).write_text(owner, encoding="utf-8")
        return {**reference, "path": str(target)}

    def let_go(self, reference: dict, owner: str) -> None:
        owners = self.files / (reference["sha256"] + ".owners")
        with contextlib.suppress(OSError):
            (owners / hashlib.sha256(owner.encode()).hexdigest()[:32]).unlink()
        with contextlib.suppress(OSError):
            if not any(owners.iterdir()):
                owners.rmdir()
                (self.files / reference["sha256"]).unlink()


def _digest(path) -> str:
    value = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            value.update(chunk)
    return value.hexdigest()


class _Process:
    def __init__(self, process, job, streams, lines: bool, run: dict | None, *, workspace_id: str | None = None, run_id: str | None = None):
        self.process, self.job, self.streams, self.run = process, job, streams, run
        self.workspace_id = workspace_id
        self.run_id = run_id
        self.messages: asyncio.Queue | None = asyncio.Queue() if lines else None
        self.pump = asyncio.get_running_loop().create_task(self._read()) if lines else None
        self.done = asyncio.get_running_loop().create_task(process.wait())

    async def _read(self) -> None:
        try:
            while line := await self.process.stdout.readline():
                self.streams[0].write(line)
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                self.messages.put_nowait(value)
        finally:
            self.messages.put_nowait(None)


class Processes:
    """Worker subprocesses grouped by job, workspace, and run for deterministic tree kill."""

    def __init__(self, quant: Quant):
        self.quant = quant
        self.running: dict[str, _Process] = {}

    async def start(self, launch: dict) -> str:
        env = {str(key): str(value) for key, value in launch.get("env", {}).items()}
        run = None
        if "channel" in launch:
            context = (launch["channel"] or {}).get("context")
            run = await self.quant.sdk.run_token(WORKSPACE.get(), context)
            env.update(TALYX_CALL_URL=run["url"], TALYX_RUN_TOKEN=run["token"], TALYX_RUN_CONTEXT=json.dumps(context))
            if launch.get("staging"):
                env["TALYX_RUN_STAGING_DIR"] = str(self.quant.data_dir / "run-staging" / run["runId"])
        lines = bool(launch.get("lines"))
        for key in ("stdout_path", "stderr_path"):
            Path(launch[key]).parent.mkdir(parents=True, exist_ok=True)
        stdout = open(launch["stdout_path"], "ab", buffering=0)  # noqa: SIM115 - closed with process
        stderr = open(launch["stderr_path"], "ab", buffering=0)  # noqa: SIM115
        try:
            process, job = await spawn(
                list(launch["argv"]),
                cwd=launch["cwd"],
                env=env,
                stdin=asyncio.subprocess.PIPE if lines else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE if lines else stdout,
                stderr=stderr,
                limit=LINE_LIMIT,
            )
        except BaseException:
            stdout.close()
            stderr.close()
            if run is not None:
                rid = run.get("runId") or run.get("id")
                if rid:
                    with contextlib.suppress(ContractError, OSError):
                        await self._end_run_token(str(rid))
            raise

        try:
            activity = current_task_activity()
            if activity is not None:
                activity.add_job(job)
        except BaseException:
            job.terminate()
            job.close()
            stdout.close()
            stderr.close()
            if run is not None:
                rid = run.get("runId") or run.get("id")
                if rid:
                    with contextlib.suppress(ContractError, OSError):
                        await self._end_run_token(str(rid))
            raise

        identity = uuid.uuid4().hex
        self.running[identity] = _Process(
            process,
            job,
            (stdout, stderr),
            lines,
            run,
            workspace_id=WORKSPACE.get(),
            run_id=launch.get("run_id") or ACTIVITY_RUN.get(),
        )
        return identity

    async def send(self, identity: str, message: Any) -> None:
        item = self.running[identity]
        item.process.stdin.write(wire.dump(message) + b"\n")
        await item.process.stdin.drain()

    async def receive(self, identity: str, *, timeout: float | None = None) -> Any:
        item = self.running[identity]
        return await asyncio.wait_for(item.messages.get(), timeout) if timeout is not None else await item.messages.get()

    async def wait(self, identity: str) -> int:
        item = self.running[identity]
        try:
            code = await item.done
            if item.pump is not None:
                await item.pump
            return int(code)
        finally:
            await self._cleanup(identity)

    async def _end_run_token(self, run_id: str) -> None:
        if hasattr(self.quant.sdk, "end_run_token"):
            await self.quant.sdk.end_run_token(run_id)
        elif hasattr(self.quant.sdk, "call"):
            await self.quant.sdk.call("platform.runs.end", {"runId": run_id})

    async def cancel(self, identity: str) -> None:
        item = self.running.get(identity)
        if item is None:
            return
        with contextlib.suppress(OSError):
            item.job.terminate()
            await item.job.ended(seconds=3.0)
            item.job.close()
        with contextlib.suppress(asyncio.CancelledError, OSError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(item.done), timeout=1.0)
        await self._cleanup(identity)

    async def cancel_run(self, run_id: str) -> None:
        targets = [pid for pid, proc in list(self.running.items()) if proc.run_id == run_id]
        for pid in targets:
            await self.cancel(pid)

    async def cancel_workspace(self, workspace_id: str) -> None:
        targets = [pid for pid, proc in list(self.running.items()) if proc.workspace_id == workspace_id]
        for pid in targets:
            await self.cancel(pid)

    async def _cleanup(self, identity: str) -> None:
        item = self.running.pop(identity, None)
        if item is None:
            return
        for stream in item.streams:
            with contextlib.suppress(OSError):
                stream.close()
        if item.run is not None:
            rid = item.run.get("runId") or item.run.get("id")
            if rid:
                with contextlib.suppress(ContractError, OSError):
                    await self._end_run_token(str(rid))
