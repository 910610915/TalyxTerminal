"""Desktop Bridge WebSocket reconnection, pending cleanup, and Host /ws/bridge welcome bootId tests."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import warnings

import pytest
import websockets
from fastapi.testclient import TestClient

from host.app import Host, HostConfig
from host.desktop.bridge import Bridge
from host.secrets import MemorySecrets
from host.server import create_app, server_options


def test_desktop_bridge_reconnects_after_disconnect_and_runs_reconnect_hook(tmp_path):
    """Desktop Bridge survives a /ws/bridge drop with backoff reconnect and serves calls after reconnecting."""
    token_dir = tmp_path / "host"
    token_dir.mkdir(parents=True)
    (token_dir / "instance.json").write_text(json.dumps({"desktopToken": "tok-1"}), encoding="utf-8")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    connections = 0
    drop_first_server_side = threading.Event()
    server_ready = threading.Event()
    stop_server = threading.Event()
    reconnect_calls: list[dict] = []
    reconnected_event = threading.Event()

    async def serve():
        nonlocal connections

        async def handler(ws):
            nonlocal connections
            connections += 1
            conn_no = connections
            await ws.send(json.dumps({"t": "welcome", "session": f"s-{conn_no}", "bootId": "boot-1"}).encode() + b"\n")
            if conn_no == 1:
                await asyncio.to_thread(drop_first_server_side.wait, 5.0)
                await ws.close(code=1011, reason="simulated sleep drop")
                return
            async for raw in ws:
                head, _, _body = raw.partition(b"\n")
                env = json.loads(head)
                if env.get("t") == "call":
                    await ws.send(
                        json.dumps({"t": "result", "id": env["id"]}).encode()
                        + b"\n"
                        + json.dumps({"ok": True, "conn": conn_no, "cap": env["cap"]}).encode()
                    )

        async with websockets.serve(handler, "127.0.0.1", port, ping_interval=None):
            server_ready.set()
            while not stop_server.is_set():
                await asyncio.sleep(0.02)

    server_thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    server_thread.start()
    assert server_ready.wait(timeout=5.0)

    bridge_ref: list[Bridge] = []

    def on_reconnect():
        res = bridge_ref[0].call("platform.settings.read", {"keys": ["language"]}, timeout=5.0)
        reconnect_calls.append(res)
        reconnected_event.set()

    bridge = Bridge(
        f"ws://127.0.0.1:{port}/ws/bridge",
        tmp_path,
        on_reconnect=on_reconnect,
        reconnect_delays=(0.05, 0.1),
    )
    bridge_ref.append(bridge)
    try:
        assert bridge.session == "s-1"
        assert bridge.boot_id == "boot-1"
        drop_first_server_side.set()
        assert reconnected_event.wait(timeout=5.0), "Bridge did not reconnect and run hook"
        assert bridge.session == "s-2"
        assert reconnect_calls == [{"ok": True, "conn": 2, "cap": "platform.settings.read"}]
        ans = bridge.call("platform.workspace.list_open", {}, timeout=5.0)
        assert ans == {"ok": True, "conn": 2, "cap": "platform.workspace.list_open"}
    finally:
        bridge.close()
        stop_server.set()
        server_thread.join(timeout=5.0)
        assert not bridge.reader.is_alive()


@pytest.mark.slow
def test_server_welcome_boot_id_and_loopback_ws_options(tmp_path):
    """Host welcome includes a process-unique bootId; loopback server disables short pong timeout."""
    opts = server_options(8123)
    assert opts["ws_ping_interval"] == 60.0
    assert opts["ws_ping_timeout"] is None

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
        with client.websocket_connect("/ws/bridge", headers={"origin": "http://127.0.0.1:8123"}) as ws1:
            msg1 = json.loads(ws1.receive_bytes().partition(b"\n")[0])
        with client.websocket_connect("/ws/bridge", headers={"origin": "http://127.0.0.1:8123"}) as ws2:
            msg2 = json.loads(ws2.receive_bytes().partition(b"\n")[0])

    assert msg1["t"] == "welcome" and msg2["t"] == "welcome"
    assert msg1["bootId"] == host1.boot_id == msg2["bootId"]
    assert msg1["session"] != msg2["session"]


def test_desktop_bridge_no_deprecation_warning_reconnect_key_error_and_pending_cleanup(tmp_path):
    """Bridge uses context-managed connect() without warnings, survives KeyError during reconnect,
    cleans timed-out pending, and waits for reconnect across a mid-call socket blip."""
    token_dir = tmp_path / "host"
    token_dir.mkdir(parents=True)
    instance_file = token_dir / "instance.json"
    instance_file.write_text(json.dumps({"desktopToken": "tok-1"}), encoding="utf-8")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    connections = 0
    drop_first = threading.Event()
    server_ready = threading.Event()
    stop_server = threading.Event()
    reconnected = threading.Event()

    async def serve():
        nonlocal connections

        async def handler(ws):
            nonlocal connections
            connections += 1
            conn_no = connections
            await ws.send(json.dumps({"t": "welcome", "session": f"s-{conn_no}", "bootId": "b1"}).encode() + b"\n")
            if conn_no == 1:
                async for raw in ws:
                    head, _, _ = raw.partition(b"\n")
                    env = json.loads(head)
                    if env.get("t") == "call" and env.get("cap") == "slow.timeout":
                        await asyncio.to_thread(drop_first.wait, 5.0)
                        await ws.close(code=1011, reason="blip")
                        return
            else:
                reconnected.set()
                async for raw in ws:
                    head, _, _ = raw.partition(b"\n")
                    env = json.loads(head)
                    if env.get("t") == "call":
                        await ws.send(
                            json.dumps({"t": "result", "id": env["id"]}).encode()
                            + b"\n"
                            + json.dumps({"ok": True, "conn": conn_no}).encode()
                        )

        async with websockets.serve(handler, "127.0.0.1", port, ping_interval=None):
            server_ready.set()
            while not stop_server.is_set():
                await asyncio.sleep(0.02)

    server_thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    server_thread.start()
    assert server_ready.wait(timeout=5.0)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        bridge = Bridge(
            f"ws://127.0.0.1:{port}/ws/bridge",
            tmp_path,
            reconnect_delays=(0.03, 0.05),
        )
        try:
            with pytest.raises(TimeoutError):
                bridge.call("slow.timeout", {}, timeout=0.1)
            assert bridge.pending == {}

            instance_file.write_text(json.dumps({}), encoding="utf-8")
            drop_first.set()
            time.sleep(0.15)
            assert bridge.reader.is_alive()

            def restore_token():
                time.sleep(0.08)
                instance_file.write_text(json.dumps({"desktopToken": "tok-1"}), encoding="utf-8")

            threading.Thread(target=restore_token, daemon=True).start()
            result = bridge.call("platform.workspace.list_open", {}, timeout=5.0)
            assert result == {"ok": True, "conn": 2}
            assert reconnected.is_set()
        finally:
            bridge.close()
            stop_server.set()
            server_thread.join(timeout=5.0)

    ws_deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning) and "connect()" in str(w.message)]
    assert ws_deprecations == []
