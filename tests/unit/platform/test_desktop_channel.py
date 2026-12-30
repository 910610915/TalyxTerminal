"""Tests for Host /ws/bridge desktop_* auth, desktop_toast receipt/click, power_resume, and packaged detection."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from talyx_sdk import network, network_changes
from talyx_sdk.errors import ContractError

from host.app import Host, HostConfig
from host.desktop_channel import DesktopChannel
from host.notifications.toast import Toasts
from host.secrets import MemorySecrets
from host.server import create_app


def _make_host(tmp_path, *, desktop: bool = False, desktop_token: str = "secret-desktop-tok") -> Host:
    return Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=18123,
            ui_url="http://127.0.0.1:18123/",
            secrets_store=MemorySecrets(),
            desktop=desktop,
            desktop_token=desktop_token,
            only=set(),
            signal_port=-1,
        )
    )


def _send_frame(ws, envelope: dict, body: bytes = b"") -> None:
    ws.send_bytes(json.dumps(envelope).encode("utf-8") + b"\n" + body)


def _recv_frame(ws) -> tuple[dict, bytes]:
    raw = ws.receive_bytes()
    head, _, body = raw.partition(b"\n")
    return json.loads(head), body


def test_ws_bridge_rejects_desktop_frames_from_browser_even_with_leaked_token(tmp_path):
    host = _make_host(tmp_path)
    with TestClient(create_app(host), base_url="http://127.0.0.1:18123") as client:
        # 1) Normal browser window (Origin set, no desktop token)
        headers = {"host": "127.0.0.1:18123", "origin": "http://127.0.0.1:18123"}
        with client.websocket_connect("/ws/bridge", headers=headers) as ws:
            welcome, _ = _recv_frame(ws)
            assert welcome["t"] == "welcome"
            for frame_type in ("desktop_hello", "desktop_toast_result", "desktop_toast_clicked", "desktop_power_resume"):
                _send_frame(ws, {"t": frame_type, "id": "req-1", "capabilities": ["toast"]})
                reply, _ = _recv_frame(ws)
                assert reply["t"] == "error"
                assert reply["id"] == "req-1"
                assert reply["err"]["code"] == "permission_denied"
            assert host.desktop_channel.connected is False

        # 2) Browser window WITH Origin AND matching desktop token must STILL be rejected for desktop_* frames!
        leaked_headers = {
            "host": "127.0.0.1:18123",
            "origin": "http://127.0.0.1:18123",
            "authorization": "Bearer secret-desktop-tok",
        }
        with client.websocket_connect("/ws/bridge", headers=leaked_headers) as ws:
            welcome, _ = _recv_frame(ws)
            assert welcome["t"] == "welcome"
            _send_frame(ws, {"t": "desktop_hello", "id": "req-2", "capabilities": ["toast", "activate"]})
            reply, _ = _recv_frame(ws)
            assert reply["t"] == "error"
            assert reply["err"]["code"] == "permission_denied"
            assert host.desktop_channel.connected is False


def test_ws_bridge_desktop_host_hello_toast_receipt_click_activate_and_power_resume(tmp_path, monkeypatch):
    host = _make_host(tmp_path)
    delivered_to_modules: list[dict] = []
    retired: list[bool] = []
    signal_notified: list[bool] = []

    fake_endpoint = SimpleNamespace(deliver=lambda env, body=b"": delivered_to_modules.append(env))

    async def _noop_stop() -> None:
        return None

    host.supervisor.processes["demo"] = SimpleNamespace(endpoint=fake_endpoint, stop=_noop_stop)
    monkeypatch.setattr(network, "retire_network_connections", lambda: retired.append(True))
    monkeypatch.setattr(host.signals, "notify_network_changed", lambda: signal_notified.append(True))

    desktop_headers = {
        "host": "127.0.0.1:18123",
        "authorization": "Bearer secret-desktop-tok",
    }
    with TestClient(create_app(host), base_url="http://127.0.0.1:18123") as client:
        with client.websocket_connect("/ws/bridge", headers=desktop_headers) as ws:
            welcome, _ = _recv_frame(ws)
            assert welcome["t"] == "welcome"

            _send_frame(ws, {"t": "desktop_hello", "capabilities": ["toast", "capture", "activate"]})
            # Wait briefly for server loop to process hello
            deadline = time.monotonic() + 3.0
            while not host.desktop_channel.connected and time.monotonic() < deadline:
                time.sleep(0.01)
            assert host.desktop_channel.connected is True
            assert host.desktop_channel.supports("toast") is True
            assert host.desktop_channel.supports("activate") is True

            # desktop_activate frame
            assert host.desktop_channel.activate() is True
            act_frame, _ = _recv_frame(ws)
            assert act_frame == {"t": "desktop_activate"}

            # desktop_power_resume increments epoch, retires connections, notifies signals, broadcasts to modules
            epoch_before = network_changes.network_changes().epoch
            _send_frame(ws, {"t": "desktop_power_resume"})
            deadline = time.monotonic() + 3.0
            while not delivered_to_modules and time.monotonic() < deadline:
                time.sleep(0.01)
            assert network_changes.network_changes().epoch > epoch_before
            assert retired == [True]
            assert signal_notified == [True]
            assert delivered_to_modules == [{"t": "power_resume"}]

            # desktop_toast -> desktop_toast_result -> desktop_toast_clicked -> host.click_listeners
            click_q: asyncio.Queue = asyncio.Queue()
            host.click_listeners.add(click_q)
            nav = {"workspaceId": "ws1", "panel": "chart.main", "state": {"symbol": "BTCUSDT"}}
            toast_done = threading.Event()
            toast_err: list[BaseException] = []

            async def send_toast_on_server_loop():
                try:
                    await host.toasts.show("Alert", "Price hit", navigation=nav, silent=True)
                except BaseException as exc:  # noqa: BLE001
                    toast_err.append(exc)
                finally:
                    toast_done.set()

            # Schedule toast onto the TestClient's running portal event loop
            assert client.portal is not None
            client.portal.start_task_soon(send_toast_on_server_loop)

            toast_frame, _ = _recv_frame(ws)
            assert toast_frame["t"] == "desktop_toast"
            assert toast_frame["title"] == "Alert"
            assert toast_frame["message"] == "Price hit"
            assert toast_frame["silent"] is True
            assert "navigation" not in toast_frame
            toast_id = toast_frame["id"]

            _send_frame(ws, {"t": "desktop_toast_result", "id": toast_id, "ok": True, "error": None})
            assert toast_done.wait(timeout=5.0)
            assert toast_err == []

            _send_frame(ws, {"t": "desktop_toast_clicked", "id": toast_id})
            deadline = time.monotonic() + 3.0
            while click_q.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert click_q.get_nowait() == {"id": toast_id, "navigation": nav}

        # Closing desktop socket clears desktop_channel
        deadline = time.monotonic() + 3.0
        while host.desktop_channel.connected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert host.desktop_channel.connected is False


def test_toasts_bounded_lru_and_ttl_and_failure_cleanup():
    async def scenario():
        now = [1000.0]
        sent: list[dict] = []
        activated: list[dict] = []

        channel = DesktopChannel()
        endpoint = SimpleNamespace(deliver=lambda env, _body=b"": sent.append(env))
        channel.handle_frame(endpoint, {"t": "desktop_hello", "capabilities": ["toast"]}, is_desktop_host=True)

        toasts = Toasts(
            channel,
            on_activate=activated.append,
            timeout_s=0.1,
            max_clicks=3,
            click_ttl_s=100.0,
            clock=lambda: now[0],
        )
        channel.on_toast_clicked = toasts.handle_click

        async def show_ok(tag: str) -> str:
            task = asyncio.create_task(toasts.show(tag, tag, navigation={"workspaceId": "w", "panel": f"m.{tag}", "state": {}}))
            await asyncio.sleep(0)
            tid = sent[-1]["id"]
            channel.handle_frame(endpoint, {"t": "desktop_toast_result", "id": tid, "ok": True, "error": None}, is_desktop_host=True)
            return await task

        id1 = await show_ok("one")
        now[0] += 10.0
        id2 = await show_ok("two")
        now[0] += 10.0
        id3 = await show_ok("three")

        # Touch id1 via click so LRU promotes it above id2
        assert toasts.handle_click(id1) is True
        assert activated[-1]["id"] == id1

        # Adding a 4th item evicts id2 (oldest untouched), NOT id1
        now[0] += 10.0
        id4 = await show_ok("four")
        assert toasts.handle_click(id2) is False
        assert toasts.handle_click(id1) is True
        assert toasts.handle_click(id3) is True
        assert toasts.handle_click(id4) is True

        # Advance past TTL -> all entries expire
        now[0] += 200.0
        assert toasts.handle_click(id1) is False
        assert toasts.handle_click(id4) is False

        # Error result removes click entry and raises ContractError
        failing = asyncio.create_task(toasts.show("fail", "body", navigation={"workspaceId": "w", "panel": "m.p", "state": {}}))
        await asyncio.sleep(0)
        fail_id = sent[-1]["id"]
        channel.handle_frame(endpoint, {"t": "desktop_toast_result", "id": fail_id, "ok": False, "error": "OS disabled"}, is_desktop_host=True)
        with pytest.raises(ContractError, match="OS disabled") as exc:
            await failing
        assert exc.value.code == "unavailable"
        assert toasts.handle_click(fail_id) is False

        # Timeout raises ContractError
        with pytest.raises(ContractError) as exc_timeout:
            await toasts.show("slow", "body", navigation={"workspaceId": "w", "panel": "m.p", "state": {}})
        assert exc_timeout.value.code == "unavailable"
        assert toasts.handle_click(sent[-1]["id"]) is False

        # Disconnect mid-flight immediately rejects pending toast
        mid = asyncio.create_task(toasts.show("drop", "body"))
        await asyncio.sleep(0)
        channel.endpoint_closed(endpoint)
        with pytest.raises(ContractError) as exc_drop:
            await mid
        assert exc_drop.value.code == "unavailable"

    asyncio.run(scenario())


def test_host_packaged_install_recognizes_talyx_packaged_install_and_keeps_update_tasks_in_desktop_mode(tmp_path, monkeypatch):
    # Create fake web/node_modules so platform_root looks like a dev checkout
    fake_root = tmp_path / "repo"
    (fake_root / "web" / "node_modules").mkdir(parents=True)
    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            platform_root=fake_root,
            secrets_store=MemorySecrets(),
            desktop=True,
            only=set(),
            signal_port=-1,
        )
    )
    monkeypatch.delenv("TALYX_RELEASE_LAUNCHER", raising=False)
    monkeypatch.delenv("TALYX_PACKAGED_INSTALL", raising=False)
    assert host._is_packaged_install() is False

    monkeypatch.setenv("TALYX_PACKAGED_INSTALL", "1")
    assert host._is_packaged_install() is True

    monkeypatch.delenv("TALYX_PACKAGED_INSTALL", raising=False)
    monkeypatch.setenv("TALYX_RELEASE_LAUNCHER", str(fake_root / "launch.py"))
    assert host._is_packaged_install() is True

    # Starting in --desktop mode starts update_checks & module_update_checks without DesktopEffects
    async def run_desktop_host():
        await host.start()
        try:
            assert host.update_checks is not None
            assert host.module_update_checks is not None
            assert not hasattr(host, "desktop")
        finally:
            await host.close()

    asyncio.run(run_desktop_host())
