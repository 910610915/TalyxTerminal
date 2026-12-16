"""Dedicated loopback-only HTTP server for inbound external signal webhooks."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import sys
from typing import TYPE_CHECKING, Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

if TYPE_CHECKING:
    from .service import SignalService

log = logging.getLogger("talyx.signals.server")

_ALL_HTTP_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
_NON_POST_METHODS = ["GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"]


class _RejectWebSocketMiddleware:
    """Refuse all WebSocket upgrades on the dedicated signal webhook port."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await self.app(scope, receive, send)


def create_signal_app(signals: SignalService) -> FastAPI:
    """Create a minimal FastAPI app exposing ONLY POST /hooks/signals/{channel_id}."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_RejectWebSocketMiddleware)

    @app.post("/hooks/signals/{channel_id}")
    async def signal_webhook(channel_id: str, request: Request):
        return await signals.handle_webhook(channel_id, request)

    @app.api_route("/hooks/signals/{channel_id}", methods=_NON_POST_METHODS)
    async def signal_webhook_method_not_allowed(channel_id: str):
        return JSONResponse(
            {"error": ContractError("method_not_allowed", t("Only POST is accepted on this webhook endpoint")).to_dict()},
            status_code=405,
            headers={"Allow": "POST"},
        )

    @app.api_route("/", methods=_ALL_HTTP_METHODS)
    async def signal_root_not_found():
        return JSONResponse(
            {"error": ContractError("not_found", t("Endpoint not found")).to_dict()},
            status_code=404,
        )

    @app.api_route("/{path:path}", methods=_ALL_HTTP_METHODS)
    async def signal_catch_all_not_found(path: str):
        return JSONResponse(
            {"error": ContractError("not_found", t("Endpoint not found")).to_dict()},
            status_code=404,
        )

    return app


class _EmbeddedSignalServer(uvicorn.Server):
    """Uvicorn server embedded inside the Host event loop without overriding process signal handlers."""

    def install_signal_handlers(self) -> None:
        return


class SignalWebhookServer:
    """Manages the dedicated 127.0.0.1 webhook listener lifecycle inside the Host event loop."""

    def __init__(self, signals: SignalService):
        self._signals = signals
        self._server: _EmbeddedSignalServer | None = None
        self._serve_task: asyncio.Task | None = None
        self._socket: socket.socket | None = None
        self.configured_port: int = 8752
        self.bound_port: int | None = None
        self.state: str = "stopped"  # "stopped" | "listening" | "port_conflict"
        self.problem: str | None = None

    def status_dict(self, *, has_enabled_webhooks: bool = False) -> dict[str, Any]:
        return {
            "configuredPort": self.configured_port,
            "boundPort": self.bound_port,
            "state": self.state,
            "problem": self.problem,
            "hasEnabledWebhooks": has_enabled_webhooks,
        }

    async def start(self, requested_port: int, *, configured_port: int | None = None, main_port: int | None = None) -> bool:
        await self.stop()
        self.configured_port = configured_port if configured_port is not None else (requested_port or 8752)
        if requested_port < 0:
            self.bound_port = None
            self.state = "stopped"
            self.problem = None
            return False
        if requested_port != 0 and main_port is not None and requested_port == main_port:
            self.bound_port = None
            self.state = "port_conflict"
            self.problem = t(
                "Signal webhook port ({port}) conflicts with the main TALYX port.",
                port=requested_port,
            )
            log.warning("Signal webhook server not started: %s", self.problem)
            return False

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", requested_port))
            sock.listen(128)
            sock.setblocking(False)
            actual_port = int(sock.getsockname()[1])
        except OSError as exc:
            with contextlib.suppress(OSError):
                sock.close()
            self.bound_port = None
            self.state = "port_conflict"
            self.problem = t(
                "Could not bind signal webhook port {port}: {reason}",
                port=requested_port,
                reason=str(exc),
            )
            log.warning("Signal webhook port %s unavailable: %s", requested_port, exc)
            return False

        app = create_signal_app(self._signals)
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=actual_port,
            log_level="warning",
            access_log=False,
            lifespan="off",
            timeout_graceful_shutdown=5,
        )
        server = _EmbeddedSignalServer(config)
        self._socket = sock
        self._server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[sock]), name=f"signal-webhook-{actual_port}")
        try:
            deadline = asyncio.get_running_loop().time() + 5.0
            while not server.started:
                if self._serve_task.done():
                    exc = self._serve_task.exception()
                    raise RuntimeError(str(exc) if exc is not None else "Signal webhook server exited during startup")
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Timed out starting signal webhook server")
                await asyncio.sleep(0.01)
        except Exception as exc:  # noqa: BLE001
            log.warning("Signal webhook server failed to start on port %s: %s", actual_port, exc)
            await self.stop()
            self.state = "port_conflict"
            self.problem = t(
                "Could not bind signal webhook port {port}: {reason}",
                port=requested_port or actual_port,
                reason=str(exc),
            )
            return False

        self.bound_port = actual_port
        self.state = "listening"
        self.problem = None
        return True

    async def stop(self) -> None:
        server = self._server
        task = self._serve_task
        sock = self._socket
        self._server = None
        self._serve_task = None
        self._socket = None
        if server is not None:
            server.should_exit = True
        if task is not None:
            if not task.done():
                try:
                    await asyncio.wait_for(task, timeout=5.0)
                except TimeoutError:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            else:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    task.result()
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        self.bound_port = None
        self.state = "stopped"
        self.problem = None
