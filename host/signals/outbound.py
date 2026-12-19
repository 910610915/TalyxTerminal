"""Outbound WebSocket and SSE signal subscribers with safe redirect guards and route-change recovery."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.network import (
    _RESOLVING_PROXY,
    NetworkConfigurationError,
    NetworkRouteChanged,
    SystemConnector,
    proxy_fingerprint,
    system_route_epoch,
)

from .models import (
    MAX_RECORD_BYTES,
    MAX_REDIRECTS,
    RedirectBlockedError,
    _normalize_blocked_ports,
    is_local_host_literal,
    resolve_redirect_url,
    same_origin,
    validate_outbound_target,
)

log = logging.getLogger("talyx.signals.outbound")

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SSE_SCHEMES = ("http", "https")
_WS_SCHEMES = ("ws", "wss")
_WS_REDIRECT_SCHEMES = ("ws", "wss", "http", "https")
DEFAULT_MIN_HEALTHY_UPTIME = 15.0
DEFAULT_HANDSHAKE_TIMEOUT = 15.0
DEFAULT_SSE_READ_TIMEOUT = 180.0


def _enable_tcp_keepalive(response: aiohttp.ClientResponse) -> None:
    conn = getattr(response, "connection", None)
    transport = getattr(conn, "transport", None) if conn is not None else None
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)


def _is_sse_content_type(header_value: str | None) -> tuple[bool, str]:
    media = (header_value or "").split(";", 1)[0].strip().lower()
    return media == "text/event-stream", media


class _HostGuardConnector(SystemConnector):
    """SystemConnector that pins DNS resolution and blocks connections to the Host's own local listening ports."""

    def __init__(self, host_port_fn: Callable[[], int | Iterable[int] | None], **kwargs):
        self._host_port_fn = host_port_fn
        super().__init__(**kwargs)

    def _blocked_ports(self) -> set[int]:
        return _normalize_blocked_ports(self._host_port_fn())

    async def _resolve_host(self, host: str, port: int, traces=None):
        records = await super()._resolve_host(host, port, traces)
        if not _RESOLVING_PROXY.get():
            blocked = self._blocked_ports()
            if port in blocked:
                for record in records:
                    if is_local_host_literal(str(record["host"])):
                        raise RedirectBlockedError(f"Blocked loopback resolution to local Host port {port}")
        return records

    async def _pin_proxy_target(self, req, target_port: int) -> str | None:
        blocked = self._blocked_ports()
        if target_port not in blocked:
            return None
        if is_local_host_literal(req.host):
            raise RedirectBlockedError(f"Blocked loopback connection to local Host port {target_port}")
        records = await self._resolve_host(req.host, target_port)
        if not records:
            raise RedirectBlockedError(f"Could not resolve target for blocked Host port {target_port}")
        return str(records[0]["host"])

    async def connect(self, req, traces, timeout):
        blocked = self._blocked_ports()
        target_port = req.port or (443 if req.is_ssl() else 80)
        if target_port in blocked and is_local_host_literal(req.host):
            raise RedirectBlockedError(f"Blocked loopback connection to local Host port {target_port}")
        return await super().connect(req, traces, timeout)


class _WsRedirect(Exception):
    def __init__(self, status: int, location: str):
        super().__init__(f"WebSocket redirect {status}")
        self.status = status
        self.location = location


def create_outbound_session(
    host_port_fn: Callable[[], int | Iterable[int] | None],
    *,
    timeout: aiohttp.ClientTimeout | None = None,
) -> aiohttp.ClientSession:
    trace_config = aiohttp.TraceConfig()

    async def _abort_implicit_redirect(_session, _ctx, params) -> None:
        response = getattr(params, "response", None)
        location = response.headers.get("Location", "") if response is not None and response.headers else ""
        status = getattr(response, "status", 302)
        if response is not None:
            response.close()
        raise _WsRedirect(status, location)

    trace_config.on_request_redirect.append(_abort_implicit_redirect)
    return aiohttp.ClientSession(
        connector=_HostGuardConnector(host_port_fn, use_dns_cache=False),
        trust_env=False,
        timeout=timeout or aiohttp.ClientTimeout(total=None, sock_connect=15),
        trace_configs=[trace_config],
    )


def _strip_auth_headers(headers: dict[str, str], auth_header_names: set[str]) -> dict[str, str]:
    lowered = {name.lower() for name in auth_header_names}
    return {k: v for k, v in headers.items() if k.lower() not in lowered}


def _to_ws_url(url: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        return urlunsplit(("ws", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    if scheme == "https":
        return urlunsplit(("wss", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    return url


def build_outbound_headers(config: dict[str, Any], secret: str | None) -> tuple[dict[str, str], set[str]]:
    headers = dict(config.get("headers") or {})
    auth_mode = config.get("authMode", "none")
    auth_names: set[str] = {"authorization", "proxy-authorization", "cookie"}
    if auth_mode == "bearer" and secret:
        headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        headers["Authorization"] = f"Bearer {secret}"
    elif auth_mode == "header" and secret:
        header_name = config.get("authHeaderName") or "X-Talyx-Secret"
        headers = {k: v for k, v in headers.items() if k.lower() != header_name.lower()}
        headers[header_name] = secret
        auth_names.add(header_name.lower())
    return headers, auth_names


async def open_sse_with_redirects(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    *,
    auth_header_names: set[str],
    host_port: int | Iterable[int] | None,
) -> aiohttp.ClientResponse:
    current_url = url
    current_headers = dict(headers)
    for hop in range(MAX_REDIRECTS + 1):
        await validate_outbound_target(current_url, host_port=host_port, allowed_schemes=_SSE_SCHEMES)
        response = await session.get(current_url, headers=current_headers, allow_redirects=False)
        if response.status in _REDIRECT_STATUSES:
            location = response.headers.get("Location", "")
            response.close()
            if hop >= MAX_REDIRECTS:
                raise RedirectBlockedError(f"Exceeded maximum redirects ({MAX_REDIRECTS})")
            next_url = resolve_redirect_url(current_url, location)
            await validate_outbound_target(next_url, host_port=host_port, allowed_schemes=_SSE_SCHEMES)
            if not same_origin(current_url, next_url):
                current_headers = _strip_auth_headers(current_headers, auth_header_names)
            current_url = next_url
            continue
        return response
    raise RedirectBlockedError(f"Exceeded maximum redirects ({MAX_REDIRECTS})")


async def open_ws_with_redirects(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    *,
    auth_header_names: set[str],
    host_port: int | Iterable[int] | None,
    timeout: aiohttp.ClientWSTimeout | None = None,
) -> aiohttp.ClientWebSocketResponse:
    current_url = url
    current_headers = dict(headers)
    for hop in range(MAX_REDIRECTS + 1):
        await validate_outbound_target(current_url, host_port=host_port, allowed_schemes=_WS_SCHEMES)
        try:
            kwargs: dict[str, Any] = {
                "headers": current_headers,
                "max_msg_size": MAX_RECORD_BYTES,
                "heartbeat": 30.0,
            }
            if timeout is not None:
                kwargs["timeout"] = timeout
            return await session.ws_connect(current_url, **kwargs)
        except (_WsRedirect, aiohttp.WSServerHandshakeError) as exc:
            if isinstance(exc, _WsRedirect):
                location = exc.location
            elif exc.status in _REDIRECT_STATUSES and exc.headers and exc.headers.get("Location"):
                location = exc.headers["Location"]
            else:
                raise
            if hop >= MAX_REDIRECTS:
                raise RedirectBlockedError(f"Exceeded maximum redirects ({MAX_REDIRECTS})") from exc
            next_raw = resolve_redirect_url(current_url, location)
            await validate_outbound_target(next_raw, host_port=host_port, allowed_schemes=_WS_REDIRECT_SCHEMES)
            next_url = _to_ws_url(next_raw)
            if not same_origin(current_url, next_url):
                current_headers = _strip_auth_headers(current_headers, auth_header_names)
            current_url = next_url
            continue
    raise RedirectBlockedError(f"Exceeded maximum redirects ({MAX_REDIRECTS})")


async def probe_outbound_channel(
    kind: str,
    config: dict[str, Any],
    secret: str | None,
    *,
    host_port_fn: Callable[[], int | Iterable[int] | None],
    redactor: Callable[[str], str],
    timeout_seconds: float = 8.0,
) -> dict[str, Any]:
    """Perform a single bounded handshake test against an outbound WS or SSE endpoint."""
    url = config["url"]
    headers, auth_names = build_outbound_headers(config, secret)
    host_port = host_port_fn()
    started = time.perf_counter()
    client_timeout = aiohttp.ClientTimeout(total=timeout_seconds, sock_connect=timeout_seconds)
    try:
        async with create_outbound_session(host_port_fn, timeout=client_timeout) as session:
            if kind == "sse":
                sse_headers = {**headers, "Accept": "text/event-stream", "Cache-Control": "no-cache"}
                response = await open_sse_with_redirects(
                    session,
                    url,
                    sse_headers,
                    auth_header_names=auth_names,
                    host_port=host_port,
                )
                try:
                    latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                    if response.status != 200:
                        return {
                            "ok": False,
                            "status": response.status,
                            "latencyMs": latency_ms,
                            "code": "http_error",
                            "message": t("Remote endpoint returned HTTP {status}", status=response.status),
                        }
                    ct_ok, media = _is_sse_content_type(response.headers.get("Content-Type"))
                    if not ct_ok:
                        return {
                            "ok": False,
                            "status": response.status,
                            "latencyMs": latency_ms,
                            "code": "invalid_content_type",
                            "message": t(
                                "Remote endpoint did not return text/event-stream (got {content_type})",
                                content_type=media or "none",
                            ),
                        }
                    return {
                        "ok": True,
                        "status": response.status,
                        "latencyMs": latency_ms,
                        "code": "probe_ok",
                        "message": t("Connected ({ms} ms)", ms=latency_ms),
                    }
                finally:
                    response.close()
            if kind == "websocket":
                ws = await open_ws_with_redirects(
                    session,
                    url,
                    headers,
                    auth_header_names=auth_names,
                    host_port=host_port,
                    timeout=aiohttp.ClientWSTimeout(ws_close=timeout_seconds),
                )
                try:
                    latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                finally:
                    await ws.close()
                return {
                    "ok": True,
                    "status": 101,
                    "latencyMs": latency_ms,
                    "code": "probe_ok",
                    "message": t("Connected ({ms} ms)", ms=latency_ms),
                }
    except RedirectBlockedError as exc:
        return {
            "ok": False,
            "status": None,
            "latencyMs": None,
            "message": redactor(str(exc)),
            "code": "redirect_blocked",
        }
    except aiohttp.WSServerHandshakeError as exc:
        return {
            "ok": False,
            "status": exc.status,
            "latencyMs": max(1, int((time.perf_counter() - started) * 1000)),
            "message": t("Remote endpoint returned HTTP {status}", status=exc.status),
            "code": "http_error",
        }
    except TimeoutError:
        return {
            "ok": False,
            "status": None,
            "latencyMs": None,
            "message": t("Connection timed out"),
            "code": "timeout",
        }
    except (aiohttp.ClientError, OSError, NetworkConfigurationError, ValueError) as exc:
        return {
            "ok": False,
            "status": None,
            "latencyMs": None,
            "message": redactor(str(exc)) or t("Connection failed"),
            "code": "connection_error",
        }
    return {
        "ok": False,
        "status": None,
        "latencyMs": None,
        "message": t("Unsupported signal channel kind"),
        "code": "invalid_kind",
    }


async def _watch_route(fingerprint: tuple, epoch: int | None, on_change: Callable[[], None], poll_seconds: float = 0.5) -> None:
    while True:
        await asyncio.sleep(poll_seconds)
        changed = await asyncio.to_thread(
            lambda: proxy_fingerprint() != fingerprint or (epoch is not None and system_route_epoch() != epoch)
        )
        if changed:
            on_change()
            return


class OutboundManager:
    """Manages persistent outbound WebSocket and SSE subscriptions with exponential backoff."""

    def __init__(
        self,
        *,
        host_port_fn: Callable[[], int | Iterable[int] | None],
        read_secret: Callable[[str], Awaitable[str | None]],
        on_message: Callable[[str, str, str | None], Awaitable[None]],
        on_last_event_id: Callable[[str, str], Awaitable[None]],
        on_state: Callable[[str, str, str | None, str | None, int | None], Awaitable[None]],
        redactor: Callable[[str], str],
        initial_backoff: float = 1.0,
        max_backoff: float = 30.0,
        route_poll_seconds: float = 0.5,
        min_healthy_uptime: float = DEFAULT_MIN_HEALTHY_UPTIME,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        sse_read_timeout: float = DEFAULT_SSE_READ_TIMEOUT,
    ):
        self._host_port_fn = host_port_fn
        self._read_secret = read_secret
        self._on_message = on_message
        self._on_last_event_id = on_last_event_id
        self._on_state = on_state
        self._redactor = redactor
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._route_poll_seconds = route_poll_seconds
        self._min_healthy_uptime = min_healthy_uptime
        self._handshake_timeout = handshake_timeout
        self._sse_read_timeout = sse_read_timeout
        self._tasks: dict[str, asyncio.Task] = {}
        self._channels: dict[str, dict[str, Any]] = {}
        self._active_route_hooks: dict[str, Callable[[], None]] = {}
        self._backoff_waiters: set[asyncio.Event] = set()
        self._closed = False

    def notify_network_changed(self) -> None:
        """Immediately wake sleeping reconnect loops and tear down live outbound connections on policy change."""
        for waiter in list(self._backoff_waiters):
            waiter.set()
        for hook in list(self._active_route_hooks.values()):
            with contextlib.suppress(Exception):
                hook()

    async def _sleep_backoff(self, seconds: float) -> bool:
        """Sleep for ``seconds`` unless woken early by a network policy change. Returns True if woken early."""
        waiter = asyncio.Event()
        self._backoff_waiters.add(waiter)
        try:
            await asyncio.wait_for(waiter.wait(), timeout=seconds)
            return True
        except TimeoutError:
            return False
        finally:
            self._backoff_waiters.discard(waiter)

    def sync(self, channel: dict[str, Any]) -> None:
        if self._closed:
            return
        channel_id = channel["channelId"]
        self.stop_channel(channel_id)
        if channel["kind"] not in ("websocket", "sse") or not channel["enabled"]:
            self._channels.pop(channel_id, None)
            return
        self._channels[channel_id] = dict(channel)
        self._tasks[channel_id] = asyncio.create_task(
            self._run_channel(channel_id),
            name=f"signal-outbound-{channel_id}",
        )

    def stop_channel(self, channel_id: str) -> None:
        self._active_route_hooks.pop(channel_id, None)
        task = self._tasks.pop(channel_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def close(self) -> None:
        self._closed = True
        self._active_route_hooks.clear()
        for waiter in list(self._backoff_waiters):
            waiter.set()
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def is_running(self, channel_id: str) -> bool:
        task = self._tasks.get(channel_id)
        return task is not None and not task.done()

    def _is_active_task(self, channel_id: str) -> bool:
        return not self._closed and self._tasks.get(channel_id) is asyncio.current_task()

    async def _emit_state(
        self,
        channel_id: str,
        state: str,
        problem: str | None,
        audit_code: str | None,
        status_code: int | None,
    ) -> None:
        if not self._is_active_task(channel_id):
            return
        await self._on_state(channel_id, state, problem, audit_code, status_code)

    async def _emit_message(self, channel_id: str, text: str, fallback_id: str | None) -> None:
        if not self._is_active_task(channel_id):
            return
        await self._on_message(channel_id, text, fallback_id)

    async def _emit_last_event_id(self, channel_id: str, last_event_id: str) -> None:
        if not self._is_active_task(channel_id):
            return
        await self._on_last_event_id(channel_id, last_event_id)

    async def _run_channel(self, channel_id: str) -> None:
        backoff = self._initial_backoff
        first_attempt = True
        try:
            while self._is_active_task(channel_id):
                channel = self._channels.get(channel_id)
                if channel is None:
                    return
                config = channel["config"]
                secret = await self._read_secret(channel_id)
                if not self._is_active_task(channel_id):
                    return
                if config.get("authMode", "none") != "none" and not secret:
                    await self._emit_state(
                        channel_id,
                        "error",
                        t("Channel secret is missing; update it in settings"),
                        "secret_missing",
                        None,
                    )
                    return
                if first_attempt:
                    await self._emit_state(channel_id, "connecting", None, None, None)
                    first_attempt = False
                session_state = {"healthy": False}

                def _mark_healthy() -> None:
                    session_state["healthy"] = True

                close_detail: str | None = None
                try:
                    if channel["kind"] == "sse":
                        healthy = await self._consume_sse(channel, secret, on_healthy=_mark_healthy)
                    else:
                        healthy, close_detail = await self._consume_ws(channel, secret, on_healthy=_mark_healthy)
                    if healthy or session_state["healthy"]:
                        backoff = self._initial_backoff
                    if not self._is_active_task(channel_id):
                        return
                    await self._emit_state(
                        channel_id,
                        "reconnecting",
                        close_detail or t("Connection closed by remote endpoint"),
                        "disconnected",
                        None,
                    )
                except _SseIdleRefresh:
                    if not self._is_active_task(channel_id):
                        return
                    backoff = self._initial_backoff
                    await asyncio.sleep(min(0.05, self._initial_backoff))
                    continue
                except NetworkRouteChanged:
                    await self._emit_state(
                        channel_id,
                        "reconnecting",
                        t("Network route changed; reconnecting"),
                        "reconnecting",
                        None,
                    )
                    backoff = self._initial_backoff
                    await asyncio.sleep(0.1)
                    continue
                except RedirectBlockedError as exc:
                    await self._emit_state(
                        channel_id,
                        "error",
                        self._redactor(str(exc)),
                        "redirect_blocked",
                        None,
                    )
                    return
                except _InvalidContentTypeError as exc:
                    msg = t(
                        "Remote endpoint did not return text/event-stream (got {content_type})",
                        content_type=exc.content_type or "none",
                    )
                    await self._emit_state(channel_id, "error", msg, "invalid_content_type", exc.status)
                    backoff = self._max_backoff
                except aiohttp.WSServerHandshakeError as exc:
                    msg = t("Remote endpoint returned HTTP {status}", status=exc.status)
                    state = "error" if exc.status in (401, 403, 404, 410) else "reconnecting"
                    await self._emit_state(channel_id, state, msg, "http_error", exc.status)
                    if state == "error":
                        backoff = self._max_backoff
                except _HttpStatusError as exc:
                    msg = t("Remote endpoint returned HTTP {status}", status=exc.status)
                    state = "error" if exc.status in (401, 403, 404, 410) else "reconnecting"
                    await self._emit_state(channel_id, state, msg, "http_error", exc.status)
                    if state == "error":
                        backoff = self._max_backoff
                except (aiohttp.ClientError, OSError, TimeoutError, NetworkConfigurationError) as exc:
                    if session_state["healthy"]:
                        backoff = self._initial_backoff
                    detail = self._redactor(str(exc)) or t("Connection lost")
                    await self._emit_state(channel_id, "reconnecting", detail, "connection_error", None)
                except (ValueError, ContractError, sqlite3.Error) as exc:
                    detail = self._redactor(str(exc)) or t("Unexpected signal channel error")
                    log.warning("Outbound signal channel %s encountered error: %s", channel_id, detail)
                    await self._emit_state(channel_id, "error", detail, "channel_error", None)
                    backoff = self._max_backoff
                woken = await self._sleep_backoff(backoff)
                backoff = self._initial_backoff if woken else min(self._max_backoff, backoff * 2.0)
        except asyncio.CancelledError:
            return

    async def _consume_sse(
        self,
        channel: dict[str, Any],
        secret: str | None,
        *,
        on_healthy: Callable[[], None] | None = None,
    ) -> bool:
        channel_id = channel["channelId"]
        config = channel["config"]
        headers, auth_names = build_outbound_headers(config, secret)
        headers["Accept"] = "text/event-stream"
        headers["Cache-Control"] = "no-cache"
        if channel.get("lastEventId"):
            headers["Last-Event-ID"] = str(channel["lastEventId"])
        fingerprint = await asyncio.to_thread(proxy_fingerprint)
        epoch = await asyncio.to_thread(system_route_epoch)
        route_changed = False
        sse_timeout = aiohttp.ClientTimeout(
            total=None,
            sock_connect=self._handshake_timeout,
            sock_read=self._sse_read_timeout,
        )
        async with create_outbound_session(self._host_port_fn, timeout=sse_timeout) as session:
            response = await asyncio.wait_for(
                open_sse_with_redirects(
                    session,
                    config["url"],
                    headers,
                    auth_header_names=auth_names,
                    host_port=self._host_port_fn(),
                ),
                timeout=self._handshake_timeout,
            )
            connected_at: float | None = None
            received_any = False
            try:
                if response.status != 200:
                    raise _HttpStatusError(response.status)
                ct_ok, media = _is_sse_content_type(response.headers.get("Content-Type"))
                if not ct_ok:
                    raise _InvalidContentTypeError(response.status, media)
                _enable_tcp_keepalive(response)
                connected_at = time.monotonic()
                await self._emit_state(channel_id, "connected", None, "connected", response.status)

                def _trigger_route_change() -> None:
                    nonlocal route_changed
                    route_changed = True
                    response.close()

                self._active_route_hooks[channel_id] = _trigger_route_change
                watcher = asyncio.create_task(
                    _watch_route(fingerprint, epoch, _trigger_route_change, self._route_poll_seconds)
                )
                try:
                    received_any = await self._read_sse_stream(channel, response, on_healthy=on_healthy)
                except TimeoutError as exc:
                    if route_changed:
                        raise NetworkRouteChanged("Network route changed") from exc
                    if on_healthy is not None:
                        on_healthy()
                    raise _SseIdleRefresh("Idle SSE read timeout; refreshing connection") from exc
                finally:
                    self._active_route_hooks.pop(channel_id, None)
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher
                if route_changed:
                    raise NetworkRouteChanged("Network route changed")
                healthy = received_any or (time.monotonic() - connected_at >= self._min_healthy_uptime)
                if healthy and on_healthy is not None:
                    on_healthy()
                return healthy
            finally:
                if (
                    on_healthy is not None
                    and connected_at is not None
                    and (received_any or time.monotonic() - connected_at >= self._min_healthy_uptime)
                ):
                    on_healthy()
                response.close()

    async def _read_sse_stream(
        self,
        channel: dict[str, Any],
        response: aiohttp.ClientResponse,
        *,
        on_healthy: Callable[[], None] | None = None,
    ) -> bool:
        channel_id = channel["channelId"]
        data_lines: list[str] = []
        data_bytes = 0
        oversized = False
        event_type: str | None = None
        event_id: str | None = None
        has_id = False
        buffer = bytearray()
        first_chunk = True
        skipping_long_line = False
        received_any = False

        async def _dispatch() -> None:
            nonlocal data_lines, data_bytes, oversized, event_type, event_id, has_id, received_any
            current_id = event_id if has_id else None
            pending_id = event_id if (has_id and event_id is not None) else None
            is_heartbeat = (event_type or "").strip().lower() == "heartbeat"
            if is_heartbeat:
                if on_healthy is not None:
                    on_healthy()
            elif oversized:
                await self._emit_state(
                    channel_id,
                    "connected",
                    t("Ignored an event exceeding the 256 KB limit"),
                    "payload_too_large",
                    None,
                )
            elif data_lines:
                payload_text = "\n".join(data_lines)
                await self._emit_message(channel_id, payload_text, current_id)
                received_any = True
                if on_healthy is not None:
                    on_healthy()
            if pending_id is not None:
                channel["lastEventId"] = pending_id
                await self._emit_last_event_id(channel_id, pending_id)
            data_lines = []
            data_bytes = 0
            oversized = False
            event_type = None
            has_id = False

        def _process_line(raw_line: bytes) -> bool:
            nonlocal data_bytes, oversized, event_type, event_id, has_id
            line = raw_line.decode("utf-8", "replace")
            if line == "":
                return True
            if line.startswith(":"):
                return False
            field, sep, value = line.partition(":")
            if sep and value.startswith(" "):
                value = value[1:]
            if field == "data":
                encoded_len = len(value.encode("utf-8")) + (1 if data_lines else 0)
                if data_bytes + encoded_len > MAX_RECORD_BYTES:
                    oversized = True
                elif not oversized:
                    data_lines.append(value)
                    data_bytes += encoded_len
            elif field == "event":
                event_type = value
            elif field == "id":
                if "\x00" not in value:
                    event_id = value
                    has_id = True
            return False

        async for chunk in response.content.iter_chunked(65536):
            if not chunk:
                continue
            if first_chunk:
                first_chunk = False
                if chunk.startswith(b"\xef\xbb\xbf"):
                    chunk = chunk[3:]
                    if not chunk:
                        continue
            buffer.extend(chunk)
            start = 0
            length = len(buffer)
            while start < length:
                nl = buffer.find(b"\n", start)
                cr = buffer.find(b"\r", start)
                if nl == -1 and cr == -1:
                    break
                if cr != -1 and (nl == -1 or cr < nl):
                    if cr + 1 == length:
                        break  # Wait for potential LF in next chunk.
                    line_bytes = bytes(buffer[start:cr])
                    start = cr + 2 if buffer[cr + 1] == 10 else cr + 1
                else:
                    line_bytes = bytes(buffer[start:nl])
                    start = nl + 1
                if skipping_long_line:
                    skipping_long_line = False
                    continue
                if _process_line(line_bytes):
                    await _dispatch()
            if start:
                del buffer[:start]
            if len(buffer) > MAX_RECORD_BYTES * 2:
                if not skipping_long_line and not buffer.startswith(b":"):
                    oversized = True
                skipping_long_line = True
                buffer.clear()

        # Per WHATWG SSE spec, incomplete events without a blank-line terminator are discarded on EOF;
        # only a lone trailing CR (completing a CR+CR blank line held back while awaiting LF) dispatches.
        if not skipping_long_line and bytes(buffer) == b"\r" and _process_line(b""):
            await _dispatch()
        return received_any

    async def _consume_ws(
        self,
        channel: dict[str, Any],
        secret: str | None,
        *,
        on_healthy: Callable[[], None] | None = None,
    ) -> tuple[bool, str | None]:
        channel_id = channel["channelId"]
        config = channel["config"]
        headers, auth_names = build_outbound_headers(config, secret)
        fingerprint = await asyncio.to_thread(proxy_fingerprint)
        epoch = await asyncio.to_thread(system_route_epoch)
        route_changed = False
        close_task: asyncio.Task | None = None
        close_detail: str | None = None
        received_any = False
        connected_at: float | None = None
        ws_timeout = aiohttp.ClientTimeout(total=None, sock_connect=self._handshake_timeout)
        async with create_outbound_session(self._host_port_fn, timeout=ws_timeout) as session:
            ws = await asyncio.wait_for(
                open_ws_with_redirects(
                    session,
                    config["url"],
                    headers,
                    auth_header_names=auth_names,
                    host_port=self._host_port_fn(),
                ),
                timeout=self._handshake_timeout,
            )
            try:
                subscribe_msg = config.get("subscribeMessage")
                if isinstance(subscribe_msg, str) and subscribe_msg.strip():
                    await ws.send_str(subscribe_msg)
                connected_at = time.monotonic()
                await self._emit_state(channel_id, "connected", None, "connected", 101)

                def _trigger_route_change() -> None:
                    nonlocal route_changed, close_task
                    route_changed = True
                    if not ws.closed:
                        close_task = asyncio.get_running_loop().create_task(ws.close())

                self._active_route_hooks[channel_id] = _trigger_route_change
                watcher = asyncio.create_task(
                    _watch_route(fingerprint, epoch, _trigger_route_change, self._route_poll_seconds)
                )
                try:
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            if len(msg.data.encode("utf-8")) > MAX_RECORD_BYTES:
                                await self._emit_state(
                                    channel_id,
                                    "connected",
                                    t("Ignored a message exceeding the 256 KB limit"),
                                    "payload_too_large",
                                    None,
                                )
                                continue
                            await self._emit_message(channel_id, msg.data, None)
                            received_any = True
                            if on_healthy is not None:
                                on_healthy()
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            if len(msg.data) > MAX_RECORD_BYTES:
                                await self._emit_state(
                                    channel_id,
                                    "connected",
                                    t("Ignored a message exceeding the 256 KB limit"),
                                    "payload_too_large",
                                    None,
                                )
                                continue
                            try:
                                text = msg.data.decode("utf-8")
                            except UnicodeDecodeError:
                                await self._emit_state(
                                    channel_id,
                                    "connected",
                                    t("Ignored a non-UTF-8 binary message"),
                                    "invalid_payload",
                                    None,
                                )
                                continue
                            await self._emit_message(channel_id, text, None)
                            received_any = True
                            if on_healthy is not None:
                                on_healthy()
                        elif msg.type == aiohttp.WSMsgType.ERROR:
                            ws_exc = ws.exception()
                            if (
                                isinstance(ws_exc, aiohttp.WebSocketError)
                                and ws_exc.code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG
                            ):
                                await self._emit_state(
                                    channel_id,
                                    "connected",
                                    t("Ignored a message exceeding the 256 KB limit"),
                                    "payload_too_large",
                                    None,
                                )
                            break
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            code = msg.data if msg.type == aiohttp.WSMsgType.CLOSE else ws.close_code
                            reason = str(msg.extra or "").strip() if msg.type == aiohttp.WSMsgType.CLOSE else ""
                            if isinstance(code, int) and code != 1000:
                                safe_reason = self._redactor(reason)[:160] if reason else ""
                                close_detail = (
                                    t("WebSocket closed ({code}: {reason})", code=code, reason=safe_reason)
                                    if safe_reason
                                    else t("WebSocket closed (code {code})", code=code)
                                )
                            break
                finally:
                    self._active_route_hooks.pop(channel_id, None)
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher
                    if close_task is not None:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await close_task
                if route_changed:
                    raise NetworkRouteChanged("Network route changed")
                if close_detail is None and ws.close_code is not None and ws.close_code != 1000:
                    close_detail = t("WebSocket closed (code {code})", code=ws.close_code)
                healthy = received_any or (time.monotonic() - connected_at >= self._min_healthy_uptime)
                if healthy and on_healthy is not None:
                    on_healthy()
                return healthy, close_detail
            finally:
                if (
                    on_healthy is not None
                    and connected_at is not None
                    and (received_any or time.monotonic() - connected_at >= self._min_healthy_uptime)
                ):
                    on_healthy()
                if not ws.closed:
                    await ws.close()


class _SseIdleRefresh(Exception):
    """Internal signal that an idle SSE stream hit its read timeout and should reconnect seamlessly."""


class _HttpStatusError(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class _InvalidContentTypeError(Exception):
    def __init__(self, status: int, content_type: str):
        super().__init__(f"HTTP {status} with Content-Type {content_type or 'none'}")
        self.status = status
        self.content_type = content_type
