"""Frames between the Host and a module process: a small envelope plus the body bytes, passed on untouched.

A frame is ``<u32 envelope length><u32 body length><envelope JSON><body JSON>``. The Host reads only envelopes.
JSON is orjson. orjson writes NaN and Infinity as ``null`` and big integers as they are, so the sender checks its
own output (``encode``): integers beyond JavaScript's safe range and non-finite floats are ``invalid_output``.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import struct
import sys
from typing import Any

import orjson

from .errors import ContractError
from .i18n import platform_t

HEADER = struct.Struct("<II")
# One frame carries at most this much; larger results go as a file reference.
MAX_BODY = 16 * 1024 * 1024
MAX_SAFE_INTEGER = 2**53 - 1


def _default(value):
    from .columns import TextColumn
    if type(value) is TextColumn:
        return orjson.Fragment(value.text)  # checked already where it was declared
    if type(value).__module__ == "numpy":
        if value.dtype.kind == "f":
            import numpy as np
            if not np.isfinite(value).all():
                raise TypeError("The output holds a NaN or infinite number")
        if value.dtype.kind in "iu" and value.size and (
            int(value.min()) < -MAX_SAFE_INTEGER or int(value.max()) > MAX_SAFE_INTEGER
        ):
            raise TypeError("Integer exceeds the JavaScript safe range")
        return orjson.Fragment(orjson.dumps(value, option=orjson.OPT_SERIALIZE_NUMPY))
    raise TypeError(f"{type(value).__name__} is not JSON")


def encode(value: Any, *, checked: bool = False) -> bytes:
    """JSON bytes of ``value``; ``checked`` means a declared type with finite floats already validated it."""
    try:
        data = orjson.dumps(value, option=orjson.OPT_STRICT_INTEGER, default=_default)
    except orjson.JSONEncodeError as exc:
        raise ContractError("invalid_output", platform_t("The output is not JSON: {value}", value=exc.__cause__ or exc), execution="failed") from exc
    if not checked:
        finite(value)
    return data


_PLAIN = {str, int, bool, type(None)}


def finite(value: Any) -> None:
    """Raise ``invalid_output`` when a float in ``value`` is NaN or infinite (orjson would write null)."""
    stack = [value]
    while stack:
        item = stack.pop()
        kind = type(item)
        if kind is float:
            if not math.isfinite(item):
                raise ContractError("invalid_output", platform_t("The output holds a NaN or infinite number"), execution="failed")
        elif kind is dict or kind is list or kind is tuple:
            values = item.values() if kind is dict else item
            # Long lists of text (columns) are passed over at C speed when they hold nothing else.
            if not set(map(type, values)) <= _PLAIN:
                stack.extend(v for v in values if type(v) not in _PLAIN)



def decode(data: bytes | memoryview) -> Any:
    return orjson.loads(data)


def frame(envelope: dict, body: bytes = b"") -> bytes:
    head = orjson.dumps(envelope)
    if len(body) > MAX_BODY:
        raise ContractError("too_large", platform_t("A frame carries at most {MAX_BODY} bytes; this one has {value}. Page the result or hand over a file reference", MAX_BODY=MAX_BODY, value=len(body)), {"bytes": len(body)}, execution="failed")
    return HEADER.pack(len(head), len(body)) + head + body


async def read_frame(reader: asyncio.StreamReader) -> tuple[dict, bytes]:
    head = await reader.readexactly(HEADER.size)
    envelope_size, body_size = HEADER.unpack(head)
    data = await reader.readexactly(envelope_size + body_size)
    return orjson.loads(data[:envelope_size]), data[envelope_size:]


SOCKET_BUFFER = 4 << 20


def tune(writer) -> None:
    """Large socket buffers on a frame connection. With Windows' defaults a page of bars (hundreds of KB) waits on
    the socket now and then (p99 ~25 ms instead of ~9 ms over two hops)."""
    import socket
    sock = writer.get_extra_info("socket")
    if sock is not None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER)


def patch_windows_proactor_connection_lost() -> None:
    """Guard Windows Proactor teardown so WinError 10054 never skips socket.close() or server._detach().

    In CPython 3.13 on Windows, ``_ProactorBasePipeTransport._call_connection_lost`` calls
    ``self._sock.shutdown(socket.SHUT_RDWR)`` before ``self._sock.close()`` and ``server._detach(self)``.
    When a peer resets the socket first (such as WebView2 closing during desktop quit), ``shutdown()`` raises
    ``ConnectionResetError``, skipping ``server._detach(self)`` and leaving ``asyncio.Server.wait_closed()``
    blocked indefinitely.
    """
    if sys.platform != "win32":
        return
    import socket
    from asyncio import proactor_events

    cls = proactor_events._ProactorBasePipeTransport
    original = cls._call_connection_lost
    if getattr(original, "_talyx_proactor_guard", False):
        return

    def _safe_call_connection_lost(self, exc) -> None:
        if self._called_connection_lost:
            return
        try:
            self._protocol.connection_lost(exc)
        finally:
            try:
                sock = self._sock
                if sock is not None:
                    if hasattr(sock, "shutdown"):
                        with contextlib.suppress(OSError):
                            if sock.fileno() != -1:
                                sock.shutdown(socket.SHUT_RDWR)
                    with contextlib.suppress(OSError):
                        sock.close()
            finally:
                self._sock = None
                server = self._server
                if server is not None:
                    server._detach(self)
                    self._server = None
                self._called_connection_lost = True

    _safe_call_connection_lost._talyx_proactor_guard = True
    cls._call_connection_lost = _safe_call_connection_lost


def patch_uvicorn_ws_shutdown() -> None:
    """Guard uvicorn websockets-sansio shutdown() when a peer close frame already put the connection in CLOSING state.

    Uvicorn's ``WebSocketsSansIOProtocol.handle_close()`` echoes the peer's close frame and closes the transport
    without setting ``self.close_sent = True``. If ``Server.shutdown()`` iterates ``server_state.connections`` before
    ``connection_lost()`` fires, ``shutdown()`` calls ``self.conn.send_close(1012)`` and raises
    ``websockets.exceptions.InvalidState``, aborting server shutdown before lifespan cleanup runs.
    """
    from uvicorn.protocols.websockets import websockets_sansio_impl
    from websockets.exceptions import InvalidState

    cls = websockets_sansio_impl.WebSocketsSansIOProtocol
    original = cls.shutdown
    if getattr(original, "_talyx_ws_shutdown_guard", False):
        return

    def _safe_shutdown(self) -> None:
        try:
            original(self)
        except InvalidState:
            if self.close_timer is not None:
                self.close_timer.cancel()
                self.close_timer = None
            if self.transport is not None and not self.transport.is_closing():
                self.transport.close()

    _safe_shutdown._talyx_ws_shutdown_guard = True
    cls.shutdown = _safe_shutdown
