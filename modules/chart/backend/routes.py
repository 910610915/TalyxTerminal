"""Chart's private routes, served under ``/m/chart/`` through the Host for Chart's own panel:

- ``POST /<path>``: bodies and responses as in ``wire.ROUTES``;
- ``WS /streams/chart/<chartId>``: one chart's stream (``wire.ChartItem``);
- ``WS /streams/workspace``: the workspace's alerts, watchlists, screens, templates and health (``wire.WorkspaceItem``).

The workspace is the one the Host says the window shows (``x-talyx-workspace``). A stream's messages are JSON items;
the last one is ``{"end": null}`` or ``{"end": <error>}``.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

import orjson
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from talyx_sdk import ContractError, wire
from talyx_sdk.i18n import t

from .wire import ROUTES

LOG = logging.getLogger(__name__)


def _workspace(headers) -> str:
    workspace = headers.get("x-talyx-workspace")
    if not workspace:
        raise ContractError("invalid_input", t("Chart's panel works in a workspace; this request names none"))
    return workspace


async def _serve(socket: WebSocket, open_items) -> None:
    """Send a stream's items until it ends or the window goes; the window going cancels the stream."""
    await socket.accept()

    async def send() -> dict | None:
        items: AsyncIterator[dict] | None = None
        try:
            items = await open_items()
            async for item in items:
                await socket.send_bytes(wire.encode(item))
        except ContractError as error:
            return error.to_dict()
        except WebSocketDisconnect:
            return None
        except Exception as error:  # noqa: BLE001 -- log unexpected stream errors and notify the client
            LOG.exception("Chart WebSocket stream failed unexpectedly")
            return ContractError("handler_error", str(error) or t("That didn't go through")).to_dict()
        finally:
            if items is not None and hasattr(items, "aclose"):
                await items.aclose()
        return None

    sending = asyncio.create_task(send())
    closed = asyncio.create_task(socket.receive())
    try:
        done, pending = await asyncio.wait({sending, closed}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if sending in done and not sending.cancelled():
            exc = sending.exception()
            if exc is None:
                try:
                    await socket.send_bytes(orjson.dumps({"end": sending.result()}))
                    await socket.close()
                except (WebSocketDisconnect, RuntimeError, OSError):
                    pass
    except asyncio.CancelledError:
        for task in (sending, closed):
            if not task.done():
                task.cancel()
        await asyncio.gather(sending, closed, return_exceptions=True)
        raise


def router(app) -> FastAPI:
    routes = FastAPI()
    handlers = app.handlers()
    for path, (body_model, response_model) in ROUTES.items():
        handler = handlers[path]

        def endpoint_for(handler=handler, body_model=body_model):
            async def endpoint(body, request):
                return await handler(_workspace(request.headers), body)
            # Annotations as objects: FastAPI reads them to parse the body (postponed ones would be strings).
            endpoint.__annotations__ = {"body": body_model, "request": Request}
            return endpoint

        routes.add_api_route(path, endpoint_for(), methods=["POST"], response_model=response_model,
                             response_model_exclude_unset=False)

    async def download_export(download_id: str, request: Request):
        workspace = _workspace(request.headers)
        path, media_type, filename = app.export_download(workspace, download_id)
        return FileResponse(path, media_type=media_type, filename=filename)

    routes.add_api_route("/charts/export/{download_id}", download_export, methods=["GET"])

    @routes.exception_handler(ContractError)
    async def failed(_request, error: ContractError):
        status = {
            "invalid_input": 400,
            "unsupported": 400,
            "too_large": 400,
            "unauthorized": 401,
            "payment_required": 402,
            "permission_denied": 403,
            "forbidden": 403,
            "not_found": 404,
            "conflict": 409,
            "cost_exceeded": 409,
            "rate_limited": 429,
            "source_unavailable": 503,
            "unavailable": 503,
            "timeout": 504,
        }.get(error.code, 500)
        return JSONResponse({"error": error.to_dict()}, status_code=status)

    @routes.exception_handler(RequestValidationError)
    async def invalid_body(_request, error: RequestValidationError):
        parts = []
        for item in error.errors()[:5]:
            loc = ".".join(str(part) for part in item.get("loc", ()) if part != "body")
            msg = item.get("msg") or "invalid"
            parts.append(f"{loc}: {msg}" if loc else msg)
        summary = "; ".join(parts)[:1000] or "Invalid request"
        return JSONResponse({"error": ContractError("invalid_input", summary).to_dict()}, status_code=422)

    async def chart_stream(socket: WebSocket, chart_id: str):
        workspace = _workspace(socket.headers)
        await _serve(socket, lambda: app.chart_stream(workspace, chart_id))

    async def workspace_stream(socket: WebSocket):
        workspace = _workspace(socket.headers)

        async def items():
            return app.workspace_stream(workspace)
        await _serve(socket, items)

    chart_stream.__annotations__ = {"socket": WebSocket, "chart_id": str}
    workspace_stream.__annotations__ = {"socket": WebSocket}
    routes.add_api_websocket_route("/streams/chart/{chart_id}", chart_stream)
    routes.add_api_websocket_route("/streams/workspace", workspace_stream)
    return routes
