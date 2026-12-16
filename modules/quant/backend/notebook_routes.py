"""Notebook services and private HTTP/WebSocket routes (Python 3.13 single environment).

Design invariants:
- Single Python 3.13 kernel (host ``.venv`` or ``ctx.environments`` overlay); legacy dual-kernel
  endpoints and ``ipywidgets`` ``comm_msg`` forwarding are completely removed.
- ``PUT /notebooks/{object_id}`` maps to ``quant.write_cell`` in ``parity.json``.
- ``run_cell`` integrates with ``public_objects.py`` ``task_links`` bidirectional cancellation,
  persists outputs to disk, and bounds AI responses inside ``ai_views.BUDGET`` (18,000 bytes).
- ``read_object(part="kernel", variableName=...)`` supports row pagination and ``FileRef`` handoff
  for large tables.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
from typing import Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views, edit_files, notebook_file, public_pages
from .adapters.notebook import review_source
from .kernels import Kernels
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

    def __init__(self, ctx, records, store, common, packages):
        self.ctx = ctx
        self.store = store
        self.packages = packages
        self.task_links = None
        self.kernels = Kernels(ctx, records, common, packages)
        self.panel_tasks = set()
        ctx.register_workspace_closer(self.close_workspace)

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
            if session is None:
                raise ContractError("not_found", t("This notebook has no running kernel."))
            offset = public_pages.offset(query)
            limit = min(query.get("limit", 50), 500)
            table = await session.variable_table(variable_name, offset, limit)
            if table is None:
                return {"state": session.state, "variable": variable_name, "found": False, "table": None}
            total = table["shape"][0]
            payload = {"state": session.state, "variable": variable_name, "found": True, "total": total,
                       "sessionId": session.epoch, **table}
            if ai_views.size(payload) > ai_views.BUDGET - 200:
                full = await session.variable_table(variable_name, 0, None)
                if full is None or full["shape"] != table["shape"] or full["rows"][offset:offset+limit] != table["rows"]:
                    raise ContractError("conflict", t("The variable changed while reading."))
                exported = await public_pages.complete_json(self.ctx, full, f"variable-{variable_name}.json", budget=0)
                payload["tableFile"] = exported["file"]
                payload["rows"] = ai_views.fit(table["rows"], lambda rows: {**payload, "rows": rows},
                                               budget=ai_views.BUDGET - 200)
                if ai_views.size(payload) > ai_views.BUDGET - 200:
                    return {**payload, "rows": [], "columns": [], "nextCursor": None}
            end = offset + len(payload["rows"])
            return {**payload, "nextCursor": str(end) if end < total else None}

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
            "loaded": [item for item in session.loaded if item["name"] in {v["name"] for v in paged_vars["items"]}],
            "variables": paged_vars["items"],
            "total": paged_vars["total"],
            "nextCursor": paged_vars["nextCursor"],
        }

    async def run_cell(self, obj, cell_id, *, timeout_seconds=None, call=None, panel=None):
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
        task_id = call.task_id if call else None
        progress = {"cellId": cell_id, "sessionId": epoch, "taskId": task_id, "version": baseline["version"],
                    "codeDigest": hashlib.sha256(code.encode()).hexdigest(), "stage": "queued"}

        def deadline():
            progress["waitExpired"] = True
            call.progress(dict(progress))

        timer = None
        if task_id:
            attach_task_target({"module": "quant", "panelType": "workspace", "objectId": "object:" + obj["id"]})
            self.task_links.bind_notebook_cell(obj["id"], task_id)
            call.progress(dict(progress))
            timer = asyncio.get_running_loop().call_later(timeout_seconds or RUN_WAIT_SECONDS, deadline)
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
                    cell_id, code, wait=True, allow_stdin=panel is not None, task_id=task_id,
                    panel_id=panel["panelId"] if panel else None, version=baseline["version"],
                )
                try:
                    progress.update(executionId=execution_id, stage="running")
                    if call:
                        call.progress(dict(progress))
                    try:
                        result = await asyncio.shield(waiter)
                    except asyncio.CancelledError:
                        if not waiter.done():
                            if (
                                session.event is not None
                                and epoch == session.epoch
                                and execution_id in session.cells
                                and not (session.cells[execution_id]["replied"] or session.cells[execution_id]["idle"])
                            ):
                                session.interrupt(epoch, execution_id)
                            result = await asyncio.shield(waiter)
                        else:
                            result = waiter.result()
                    return await self._complete(session, obj, model, baseline, progress, result, panel, call)
                finally:
                    session.settle_managed(epoch, execution_id)
        except asyncio.CancelledError:
            if call and "executionId" not in progress:
                call.progress({**progress, "stage": "cancelled"})
                raise ContractError("cancelled", t("Cancelled"), execution="not_started", effects="none") from None
            raise
        finally:
            if timer:
                timer.cancel()
                self.task_links.unbind_notebook_cell(obj["id"], task_id)

    async def _complete(self, session, obj, model, baseline, progress, result, panel, call):
        status = result["status"]
        cell_id = progress["cellId"]
        outputs = result["outputs"]
        interrupted = status == "error" and any(o.get("ename") == "KeyboardInterrupt" for o in outputs)
        if interrupted:
            status = "interrupted"
            await session.cancel_children()
        answer = {"objectId": obj["id"], **progress, "status": status, "saved": False,
                  "executionCount": result["executionCount"], "outputs": [text_of(o) for o in outputs]}
        same = session.epoch == progress["sessionId"] and not (session.stopping or session.restarting)
        if same and status in {"ok", "error"}:
            cell = next(c for c in model["cells"] if c["id"] == cell_id)
            cell.update(outputs=outputs, executionCount=result["executionCount"])
            try:
                saved = await notebook_file.save(self.store, obj, model, {
                    "expectedVersion": baseline["version"], "expectedProjectDigest": baseline["projectDigest"],
                })
            except (ContractError, OSError) as error:
                answer["saveError"] = str(error)
            else:
                answer.update(**saved, saved=True)
        answer["stage"] = "completed" if status == "ok" else "cancelled" if interrupted else "failed"
        session.broadcast({
            "type": "reply", "cell": cell_id, "msgId": progress["executionId"], "sessionId": progress["sessionId"],
            "savedByAction": True, "panelId": panel["panelId"] if panel else None,
            "version": baseline["version"], "saved": answer["saved"], "savedVersion": answer["version"],
            "projectDigest": answer.get("projectDigest"), "saveError": answer.get("saveError"),
            "executionCount": result["executionCount"], "status": status,
        })
        if same and not session.cells and session.state == "busy":
            session.set_state("idle")
        if call:
            call.progress({**progress, "stage": answer["stage"]})
        answer = ai_views.bound(answer, floor=1)
        if ai_views.size(answer) > ai_views.BUDGET:
            answer.update(outputs=[], truncated=True)
        if interrupted:
            raise asyncio.CancelledError
        if status != "ok":
            failure = next((o for o in outputs if o["output_type"] == "error"), None)
            message = f"{failure['ename']}: {failure['evalue']}" if failure else t("The kernel stopped during execution.")
            raise ContractError("execution_failed" if failure else "kernel_dead", message[:1000], answer,
                                execution="failed" if failure else "unknown", effects="may_have_occurred")
        finalize_task_activity(answer)
        return answer

    async def control(self, object_id, args):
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
                raise ContractError("unavailable", t("The kernel did not confirm the interruption."),
                                    execution="unknown", effects="may_have_occurred") from error
            if not any(o.get("ename") == "KeyboardInterrupt" for o in result["outputs"]):
                raise ContractError("conflict", t("The kernel did not confirm the interruption."),
                                    execution="unknown", effects="may_have_occurred")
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


def mount_notebooks(router, notebooks: NotebookServices) -> None:
    """Mount clean Python 3.13 Notebook HTTP and WebSocket routes (no dual-kernel, no ipywidgets comm)."""
    ctx = notebooks.ctx

    @router.get("/notebooks/{object_id}")
    async def read_notebook_route(object_id: str):
        obj = notebooks.store.get(object_id)
        model, baseline = notebook_file.read(obj)
        review = obj["settings"].get("fromRun")
        auto_run = None
        if review:
            expected = review_source(review)
            for cell in model["cells"]:
                if (cell["id"] == obj["settings"].get("reviewCellId") and cell["type"] == "code"
                        and cell["source"] == expected and cell["executionCount"] is None and not cell["outputs"]):
                    auto_run = cell["id"]
        return {"objectId": object_id, "notebook": model, "autoRunCellId": auto_run, **baseline}

    @router.put("/notebooks/{object_id}")
    async def save_notebook_route(object_id: str, body: dict[str, Any]):
        obj = notebooks.store.get(object_id)
        _, baseline = notebook_file.read(obj)
        notebook_file.check_baseline(body, baseline)
        model = body.get("notebook")
        if isinstance(model, dict) and "nbformat" in model:
            model = notebook_file.parse(json.dumps(model))
        return await notebook_file.save(notebooks.store, obj, model, body)

    @router.post("/notebooks/{object_id}/extract/preview")
    async def preview_extract_route(object_id: str, body: dict[str, Any]):
        return await ctx.handlers["validate_object"]({**body, "mode": "notebook_extract", "objectId": object_id}, None)

    @router.post("/notebooks/{object_id}/extract")
    async def extract_object_route(object_id: str, body: dict[str, Any]):
        target_kind = body.get("kind") or body.get("targetKind") or "strategy"
        source = {key: body.get(key) for key in ("cells", "expectedVersion", "expectedProjectDigest", "previewDigest")}
        return await ctx.handlers["create_object"]({
            "kind": target_kind, "name": body.get("name"), "folder": body.get("folder"),
            "fromNotebook": {"objectId": object_id, **source},
        }, None)

    @router.get("/notebooks/{object_id}/kernel")
    async def kernel_status_route(object_id: str, variableName: str | None = None):
        return await ctx.handlers["read_object"](
            {"objectId": object_id, "part": "kernel", "variableName": variableName},
            None,
        )

    @router.post("/notebooks/{object_id}/kernel/control")
    async def kernel_control_route(object_id: str, body: dict[str, Any]):
        return await ctx.handlers["control_notebook_kernel"]({**body, "objectId": object_id}, None)

    @router.websocket("/notebooks/{object_id}/kernel/socket")
    async def kernel_socket(websocket: WebSocket, object_id: str):
        await websocket.accept()
        panel_id = websocket.query_params.get("panel") or f"p-{uuid4().hex[:8]}"
        obj = notebooks.store.get(object_id)
        if obj["kind"] != "notebook":
            await websocket.send_json({"type": "error", "code": "invalid_input", "message": t("Object {object_id} is not a notebook.", object_id=object_id)})
            await websocket.close()
            return

        session = notebooks.kernels.ensure(obj)
        panel = session.attach(panel_id)

        async def sender() -> None:
            while True:
                msg = await panel.queue.get()
                if msg is None:
                    await websocket.close()
                    return
                await websocket.send_json(msg)

        async def send_error(op: str, code: str, message: str, **extra: Any) -> None:
            session.send(panel_id, {"type": "error", "op": op, "code": code, "message": message, **extra})

        async def execute(msg, cell_id):
            try:
                if not msg.get("sessionId") or not isinstance(msg.get("code"), str):
                    raise ContractError("invalid_input", t("The notebook kernel session changed."))
                current = notebooks.store.get(object_id)
                await edit_files.check_project(ctx, current)
                await notebooks.run_cell(current, cell_id, panel={**msg, "panelId": panel_id})
            except ContractError as error:
                if error.code != "execution_failed":
                    await send_error("execute", error.code, error.message, cell=cell_id)

        async def handle_op(msg: dict[str, Any]) -> None:
            op = msg.get("op") or msg.get("type")
            try:
                if op == "execute":
                    cell_id = str(msg.get("cell") or msg.get("cellId") or "")
                    code = str(msg.get("code") or "")
                    refusal = blocked_install(code)
                    if refusal is not None:
                        await send_error("execute", "pip_blocked", refusal, cell=cell_id)
                        return
                    task = asyncio.create_task(execute(msg, cell_id))
                    notebooks.panel_tasks.add(task)
                    task.add_done_callback(notebooks.panel_tasks.discard)
                elif op in {"complete", "inspect"}:
                    await session.ask(panel_id, op, msg.get("id"), str(msg.get("code") or ""), int(msg.get("cursor") or 0))
                elif op in {"interrupt", "restart", "stop"}:
                    await notebooks.control(object_id, msg)
                elif op == "input_reply":
                    session.input_reply(str(msg.get("cellId") or msg.get("cell") or ""), str(msg.get("value") or ""))
                elif op == "variable":
                    session.ask_table(panel_id, str(msg.get("name") or ""))
                else:
                    await send_error(str(op or "unknown"), "invalid_input", t("Unsupported kernel socket operation: {op}", op=str(op)))
            except ContractError as error:
                await send_error(str(op or "unknown"), error.code, error.message)

        pump = asyncio.create_task(sender())
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await send_error("message", "invalid_input", t("Kernel socket message must be valid JSON."))
                    continue
                if not isinstance(msg, dict):
                    await send_error("message", "invalid_input", t("Kernel socket message must be a JSON object."))
                    continue
                await handle_op(msg)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
                await pump
            session.detach(panel_id)
