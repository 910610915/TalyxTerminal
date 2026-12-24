"""Notebook HTTP and WebSocket routes (Python 3.13 single environment).

Design invariants:
- Single Python 3.13 kernel (host ``.venv`` or ``ctx.environments`` overlay); legacy dual-kernel
  endpoints and ``ipywidgets`` ``comm_msg`` forwarding are completely removed.
- ``PUT /notebooks/{object_id}`` maps to ``quant.write_cell`` in ``parity.json``.
- Re-exports ``NotebookServices`` and ``mount_notebooks`` for ``entry.py`` and unit tests.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files, notebook_file
from .adapters.notebook import review_source
from .notebook_service import (
    PIP_MESSAGE,
    RUN_WAIT_SECONDS,
    NotebookServices,
    blocked_install,
    text_of,
)

__all__ = [
    "NotebookServices",
    "PIP_MESSAGE",
    "RUN_WAIT_SECONDS",
    "blocked_install",
    "mount_notebooks",
    "text_of",
]


async def _serve_kernel_socket(websocket: WebSocket, object_id: str, notebooks: NotebookServices) -> None:
    await websocket.accept()
    panel_id = websocket.query_params.get("panel") or f"p-{uuid4().hex[:8]}"
    obj = notebooks.store.get(object_id)
    if obj["kind"] != "notebook":
        await websocket.send_json({
            "type": "error",
            "code": "invalid_input",
            "message": t("Object {object_id} is not a notebook.", object_id=object_id),
        })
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

    async def execute(msg: dict[str, Any], cell_id: str) -> None:
        try:
            if not msg.get("sessionId") or not isinstance(msg.get("code"), str):
                raise ContractError("invalid_input", t("The notebook kernel session changed."))
            current = notebooks.store.get(object_id)
            await edit_files.check_project(notebooks.ctx, current)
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
                await send_error(
                    str(op or "unknown"),
                    "invalid_input",
                    t("Unsupported kernel socket operation: {op}", op=str(op)),
                )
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


def mount_notebooks(router: Any, notebooks: NotebookServices) -> None:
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
                if (
                    cell["id"] == obj["settings"].get("reviewCellId")
                    and cell["type"] == "code"
                    and cell["source"] == expected
                    and cell["executionCount"] is None
                    and not cell["outputs"]
                ):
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
        return await ctx.handlers["create_object"](
            {
                "kind": target_kind,
                "name": body.get("name"),
                "folder": body.get("folder"),
                "fromNotebook": {"objectId": object_id, **source},
            },
            None,
        )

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
        await _serve_kernel_socket(websocket, object_id, notebooks)
