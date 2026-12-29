"""Host /ws/bridge welcome bootId and loopback WebSocket teardown guard tests."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from fastapi.testclient import TestClient
from talyx_sdk import wire

from host.app import Host, HostConfig
from host.secrets import MemorySecrets
from host.server import create_app, server_options


@pytest.mark.slow
def test_server_welcome_boot_id_and_loopback_ws_options(tmp_path):
    """Host welcome includes a process-unique bootId; loopback server disables short pong timeout."""
    opts = server_options(8123)
    assert opts["ws_ping_interval"] == 60.0
    assert opts["ws_ping_timeout"] is None
    assert opts["timeout_graceful_shutdown"] == 5

    def make_host(subdir: str) -> Host:
        return Host(
            HostConfig(
                data_dir=tmp_path / subdir / "data",
                user_dir=tmp_path / subdir / "user",
                official_root=tmp_path / subdir / "modules",
                port=8123,
                ui_url="http://127.0.0.1:8123/",
                secrets_store=MemorySecrets(),
                only=set(),
            )
        )

    host1 = make_host("h1")
    host2 = make_host("h2")
    assert host1.boot_id != host2.boot_id

    with TestClient(create_app(host1), base_url="http://127.0.0.1:8123") as client:
        ws_headers = {"host": "127.0.0.1:8123", "origin": "http://127.0.0.1:8123"}
        with client.websocket_connect("/ws/bridge", headers=ws_headers) as ws1:
            msg1 = json.loads(ws1.receive_bytes().partition(b"\n")[0])
        with client.websocket_connect("/ws/bridge", headers=ws_headers) as ws2:
            msg2 = json.loads(ws2.receive_bytes().partition(b"\n")[0])

    assert msg1["t"] == "welcome" and msg2["t"] == "welcome"
    assert msg1["bootId"] == host1.boot_id == msg2["bootId"]
    assert msg1["session"] != msg2["session"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Proactor transport teardown guard")
def test_proactor_connection_lost_guard_detaches_server_on_reset():
    """WinError 10054 during socket.shutdown() must not skip socket.close() or server._detach()."""
    from asyncio import proactor_events

    wire.patch_windows_proactor_connection_lost()
    closed = []
    detached = []
    lost = []

    class FakeProtocol:
        def connection_lost(self, exc):
            lost.append(exc)

    class FakeSocket:
        def fileno(self):
            return 42

        def shutdown(self, how):
            raise ConnectionResetError(10054, "peer reset connection")

        def close(self):
            closed.append(True)

    class FakeServer:
        def _detach(self, transport):
            detached.append(transport)

    transport = object.__new__(proactor_events._ProactorBasePipeTransport)
    transport._called_connection_lost = False
    transport._protocol = FakeProtocol()
    transport._sock = FakeSocket()
    transport._server = FakeServer()

    proactor_events._ProactorBasePipeTransport._call_connection_lost(transport, None)

    assert lost == [None]
    assert closed == [True]
    assert detached == [transport]
    assert transport._sock is None
    assert transport._server is None
    assert transport._called_connection_lost is True


def test_uvicorn_ws_shutdown_guard_ignores_closing_state():
    """Uvicorn websockets-sansio shutdown() must not crash when peer close already put conn in CLOSING state."""
    from uvicorn.protocols.websockets import websockets_sansio_impl
    from websockets.exceptions import InvalidState

    wire.patch_uvicorn_ws_shutdown()

    cancelled = []
    closed = []

    class FakeTimer:
        def cancel(self):
            cancelled.append(True)

    class FakeTransport:
        def __init__(self):
            self._closing = False

        def is_closing(self):
            return self._closing

        def close(self):
            self._closing = True
            closed.append(True)

    class FakeConn:
        def send_close(self, code):
            raise InvalidState("connection is closing")

    proto = object.__new__(websockets_sansio_impl.WebSocketsSansIOProtocol)
    proto.stop_keepalive = lambda: None
    proto.close_sent = False
    proto.handshake_complete = True
    proto.queue = asyncio.Queue()
    proto.conn = FakeConn()
    proto.close_timer = FakeTimer()
    proto.transport = FakeTransport()

    websockets_sansio_impl.WebSocketsSansIOProtocol.shutdown(proto)

    assert cancelled == [True]
    assert proto.close_timer is None
    assert closed == [True]
