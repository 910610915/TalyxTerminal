"""Notebook execution, variable inspection, and kernel control service (Python 3.13 single environment)."""
from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views, edit_files, notebook_file, public_pages
from .kernels import Kernels, KernelSession
from .runtime import attach_task_target, finalize_task_activity

RUN_WAIT_SECONDS = 120
PIP_MESSAGE = "Install packages from the Packages page (⋯ → Packages)"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PIP_LINE_RE = re.compile(
    r"^\s*(?:%%?pip\b|%%?conda\b|!pip\b|!uv\s+pip\b|!python(?:3)?\s+-m\s+pip\b|!conda\b)"
)


def blocked_install(code: str) -> str | None:
    """Return a refusal message if any line attempts in-cell pip/conda installation, else None."""
    for line in code.splitlines():
        if _PIP_LINE_RE.match(line):
            return PIP_MESSAGE
    return None


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def text_of(output: dict[str, Any]) -> dict[str, Any]:
    """Convert one nbformat cell output into a concise, ANSI-free AI-readable summary."""
    kind = output.get("output_type")
    if kind == "stream":
        return {
            "type": "stream",
            "name": output.get("name", "stdout"),
            "text": ai_views.head(_strip_ansi(str(output.get("text", ""))), 4000),
        }
    if kind == "error":
        trace = [_strip_ansi(str(line)) for line in (output.get("traceback") or [])]
        return {
            "type": "error",
            "ename": str(output.get("ename", "Error")),
            "evalue": _strip_ansi(str(output.get("evalue", ""))),
            "traceback": trace[-20:],
        }
    if kind in {"display_data", "execute_result"}:
        data = output.get("data") or {}
        plain_text = data.get("text/plain")
        if isinstance(plain_text, list):
            plain_text = "".join(plain_text)
        rich = [mime for mime in data if mime != "text/plain"]
        entry: dict[str, Any] = {"type": kind}
        if plain_text is not None:
            entry["text"] = ai_views.head(_strip_ansi(str(plain_text)), 4000)
        if rich:
            entry["mimeTypes"] = sorted(rich)
        if kind == "execute_result" and output.get("execution_count") is not None:
            entry["executionCount"] = output["execution_count"]
        return entry
    return {"type": str(kind or "unknown")}


class NotebookServices:
    """Notebook kernel, cell execution, and variable inspection service."""

    def __init__(self, ctx: Any, records: Any, store: Any, common: Any, packages: Any, ml_extras: Any = None) -> None:
        self.ctx = ctx
        self.store = store
        self.packages = packages
        self.ml_extras = ml_extras
        self.task_links: Any = None
        self.kernels: Any = Kernels(ctx, records, common, packages, ml_extras=ml_extras)
        self.panel_tasks: set[asyncio.Task[Any]] = set()
        ctx.register_workspace_closer(self.close_workspace)

    async def _variable_info(self, session: KernelSession | None, variable_name: str, query: dict[str, Any]) -> dict[str, Any]:
        if session is None:
            raise ContractError("not_found", t("This notebook has no running kernel."))
        offset = public_pages.offset(query)
        limit = min(query.get("limit", 50), 500)
        table = await session.variable_table(variable_name, offset, limit)
        if table is None:
            return {"state": session.state, "variable": variable_name, "found": False, "table": None}
        total = table["shape"][0]
        payload: dict[str, Any] = {
            "state": session.state,
            "variable": variable_name,
            "found": True,
            "total": total,
            "sessionId": session.epoch,
            **table,
        }
        if ai_views.size(payload) > ai_views.BUDGET - 200:
            full = await session.variable_table(variable_name, 0, None)
            if full is None or full["shape"] != table["shape"] or full["rows"][offset : offset + limit] != table["rows"]:
                raise ContractError("conflict", t("The variable changed while reading."))
            exported = await public_pages.complete_json(self.ctx, full, f"variable-{variable_name}.json", budget=0)
            payload["tableFile"] = exported["file"]
            payload["rows"] = ai_views.fit(
                table["rows"],
                lambda rows: {**payload, "rows": rows},
                budget=ai_views.BUDGET - 200,
            )
            if ai_views.size(payload) > ai_views.BUDGET - 200:
                return {**payload, "rows": [], "columns": [], "nextCursor": None}
        end = offset + len(payload["rows"])
        return {**payload, "nextCursor": str(end) if end < total else None}

    async def kernel_info(
        self,
        object_id: str,
        *,
        variable_name: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = self.kernels.find(object_id)
        query = args or {}

        if variable_name:
            return await self._variable_info(session, variable_name, query)

        if session is None:
            env = self.packages.active_environment()
            return {
                "state": "stopped",
                "pythonVersion": env["pythonVersion"],
                "mode": env.get("mode", "host"),
                "busy": False,
                "running": [],
                "panels": 0,
                "variables": [],
                "loaded": [],
                "total": 0,
                "nextCursor": None,
            }

        paged_vars = public_pages.page(list(session.variables), query)
        view = session.view()
        env = view["environment"] or self.packages.active_environment()
        visible_names = {v["name"] for v in paged_vars["items"]}
        return {
            "state": view["state"],
            "sessionId": view["sessionId"],
            "message": view["message"],
            "busy": view["busy"],
            "running": view["running"],
            "panels": view["panels"],
            "pythonVersion": env["pythonVersion"],
            "mode": env["mode"],
            "memory": session.memory,
            "startedAt": session.started_at,
            "loaded": [item for item in session.loaded if item["name"] in visible_names],
            "variables": paged_vars["items"],
            "total": paged_vars["total"],
            "nextCursor": paged_vars["nextCursor"],
        }

    async def _await_execution(
        self,
        session: Any,
        epoch: str | None,
        execution_id: str,
        waiter: asyncio.Future[dict[str, Any]],
    ) -> dict[str, Any]:
        try:
            return await asyncio.shield(waiter)
        except asyncio.CancelledError:
            if waiter.done():
                return waiter.result()
            cell = session.cells.get(execution_id)
            if (
                session.event is not None
                and epoch == session.epoch
                and cell is not None
                and not (cell["replied"] or cell["idle"])
            ):
                session.interrupt(epoch, execution_id)
            return await asyncio.shield(waiter)

    async def run_cell(
        self,
        obj: dict[str, Any],
        cell_id: str,
        *,
        timeout_seconds: float | None = None,
        call: Any = None,
        panel: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        model, baseline = notebook_file.read(obj)
        code = notebook_file.code_of(model, cell_id)
        if panel is not None:
            notebook_file.check_baseline(panel, baseline)
            if code != panel["code"]:
                raise ContractError("conflict", t("This object was edited in another window."))
        refusal = blocked_install(code)
        if refusal:
            raise ContractError("invalid_input", refusal)
        session = self.kernels.ensure(obj)
        epoch = session.epoch
        task_id = call.task_id if call is not None else None
        progress: dict[str, Any] = {
            "cellId": cell_id,
            "sessionId": epoch,
            "taskId": task_id,
            "version": baseline["version"],
            "codeDigest": hashlib.sha256(code.encode()).hexdigest(),
            "stage": "queued",
        }

        timer: asyncio.TimerHandle | None = None
        if task_id and call is not None:
            def _deadline() -> None:
                progress["waitExpired"] = True
                call.progress(dict(progress))

            attach_task_target({"module": "quant", "panelType": "workspace", "objectId": "object:" + obj["id"]})
            if self.task_links is not None:
                self.task_links.bind_notebook_cell(obj["id"], task_id)
            call.progress(dict(progress))
            timer = asyncio.get_running_loop().call_later(timeout_seconds or RUN_WAIT_SECONDS, _deadline)
        try:
            async with session.execution:
                await session.running_client()
                if epoch != session.epoch or session.restarting or session.stopping:
                    raise ContractError("conflict", t("The notebook kernel session changed."))
                if panel is not None and panel["sessionId"] != epoch:
                    raise ContractError("conflict", t("The notebook kernel session changed."))
                if self.store.get(obj["id"]) != obj or edit_files.project_digest(obj) != baseline["projectDigest"]:
                    raise ContractError("conflict", t("This object was edited in another window."))
                execution_id, waiter = await session.execute(
                    cell_id,
                    code,
                    wait=True,
                    allow_stdin=panel is not None,
                    task_id=task_id,
                    panel_id=panel["panelId"] if panel else None,
                    version=baseline["version"],
                )
                try:
                    progress.update(executionId=execution_id, stage="running")
                    if call is not None:
                        call.progress(dict(progress))
                    result = await self._await_execution(session, epoch, execution_id, waiter)
                    return await self._complete(session, obj, model, baseline, progress, result, panel, call)
                finally:
                    session.settle_managed(epoch, execution_id)
        except asyncio.CancelledError:
            if call is not None and "executionId" not in progress:
                call.progress({**progress, "stage": "cancelled"})
                raise ContractError("cancelled", t("Cancelled"), execution="not_started", effects="none") from None
            raise
        finally:
            if timer is not None:
                timer.cancel()
                if self.task_links is not None and task_id:
                    self.task_links.unbind_notebook_cell(obj["id"], task_id)

    async def _complete(
        self,
        session: Any,
        obj: dict[str, Any],
        model: dict[str, Any],
        baseline: dict[str, Any],
        progress: dict[str, Any],
        result: dict[str, Any],
        panel: dict[str, Any] | None,
        call: Any,
    ) -> dict[str, Any]:
        status = result["status"]
        cell_id = progress["cellId"]
        outputs = result["outputs"]
        interrupted = status == "error" and any(o.get("ename") == "KeyboardInterrupt" for o in outputs)
        if interrupted:
            status = "interrupted"
            await session.cancel_children()
        answer: dict[str, Any] = {
            "objectId": obj["id"],
            **progress,
            "status": status,
            "saved": False,
            "executionCount": result["executionCount"],
            "outputs": [text_of(o) for o in outputs],
        }
        same = session.epoch == progress["sessionId"] and not (session.stopping or session.restarting)
        if same and status in {"ok", "error"}:
            cell = next(c for c in model["cells"] if c["id"] == cell_id)
            cell.update(outputs=outputs, executionCount=result["executionCount"])
            try:
                saved = await notebook_file.save(
                    self.store,
                    obj,
                    model,
                    {"expectedVersion": baseline["version"], "expectedProjectDigest": baseline["projectDigest"]},
                )
            except (ContractError, OSError) as error:
                answer["saveError"] = str(error)
            else:
                answer.update(**saved, saved=True)
        answer["stage"] = "completed" if status == "ok" else "cancelled" if interrupted else "failed"
        session.broadcast({
            "type": "reply",
            "cell": cell_id,
            "msgId": progress["executionId"],
            "sessionId": progress["sessionId"],
            "savedByAction": True,
            "panelId": panel["panelId"] if panel else None,
            "version": baseline["version"],
            "saved": answer["saved"],
            "savedVersion": answer["version"],
            "projectDigest": answer.get("projectDigest"),
            "saveError": answer.get("saveError"),
            "executionCount": result["executionCount"],
            "status": status,
        })
        if same and not session.cells and session.state == "busy":
            session.set_state("idle")
        if call is not None:
            call.progress({**progress, "stage": answer["stage"]})
        answer = ai_views.bound(answer, floor=1)
        if ai_views.size(answer) > ai_views.BUDGET:
            answer.update(outputs=[], truncated=True)
        if interrupted:
            raise asyncio.CancelledError
        if status != "ok":
            failure = next((o for o in outputs if o["output_type"] == "error"), None)
            message = f"{failure['ename']}: {failure['evalue']}" if failure else t("The kernel stopped during execution.")
            raise ContractError(
                "execution_failed" if failure else "kernel_dead",
                message[:1000],
                answer,
                execution="failed" if failure else "unknown",
                effects="may_have_occurred",
            )
        finalize_task_activity(answer)
        return answer

    async def control(self, object_id: str, args: dict[str, Any]) -> dict[str, Any]:
        session = self.kernels.find(object_id)
        op = args["op"]
        if args.get("sessionId") and (session is None or args["sessionId"] != session.epoch):
            raise ContractError("conflict", t("The notebook kernel session changed."))
        if op == "interrupt":
            if session is None:
                raise ContractError("conflict", t("This execution is no longer running."))
            waiter = session.interrupt(args.get("sessionId"), args.get("executionId"))
            try:
                async with asyncio.timeout(5):
                    result = await asyncio.shield(waiter)
            except TimeoutError as error:
                raise ContractError(
                    "unavailable",
                    t("The kernel did not confirm the interruption."),
                    execution="unknown",
                    effects="may_have_occurred",
                ) from error
            if not any(o.get("ename") == "KeyboardInterrupt" for o in result["outputs"]):
                raise ContractError(
                    "conflict",
                    t("The kernel did not confirm the interruption."),
                    execution="unknown",
                    effects="may_have_occurred",
                )
        elif op in {"stop", "restart"}:
            if session:
                if op == "stop":
                    await session.stop(keep_panels=True)
                else:
                    await session.restart()
        else:
            raise ContractError("invalid_input", t("Kernel op must be interrupt, stop, or restart."))
        return {"objectId": object_id, "op": op, "state": self.kernels.status(object_id)["state"]}

    async def close_workspace(self, workspace_id: str) -> None:
        await self.kernels.close_workspace(workspace_id)

    async def close_all(self) -> None:
        await self.kernels.close()
        await asyncio.gather(*self.panel_tasks, return_exceptions=True)
