"""Unit tests for legacy AUMID cleanup, channel-bridged Toasts, and Host in-app banners."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest
from talyx_sdk.contract import build
from talyx_sdk.errors import ContractError

from host.app import Host
from host.desktop_channel import DesktopChannel
from host.notifications import APP_USER_MODEL_ID, Toasts
from host.notifications import aumid as aumid_mod
from host.platform.declarations import Toast
from host.platform.declarations import module as platform_module
from host.settings import Settings


class _FakeWinReg:
    """In-memory winreg substitute so unit tests never touch HKCU."""

    HKEY_CURRENT_USER = object()
    REG_SZ = 1

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, str]] = {}

    def CreateKey(self, root, subkey: str):
        assert root is self.HKEY_CURRENT_USER
        bucket = self.keys.setdefault(subkey, {})

        class _Handle:
            def __enter__(self_inner):
                return bucket

            def __exit__(self_inner, *_args):
                return False

        return _Handle()

    def SetValueEx(self, key: dict[str, str], name: str, _reserved: int, kind: int, value: str) -> None:
        assert kind == self.REG_SZ
        key[name] = value

    def DeleteKey(self, root, subkey: str) -> None:
        assert root is self.HKEY_CURRENT_USER
        if subkey not in self.keys:
            raise FileNotFoundError(subkey)
        del self.keys[subkey]


def test_toast_model_defaults_silent_false_and_accepts_true():
    default_toast = Toast.model_validate({"title": "Alert", "message": "Crossed 100"})
    assert default_toast.silent is False
    silent_toast = Toast.model_validate({"title": "Alert", "message": "Crossed 100", "silent": True})
    assert silent_toast.silent is True


def test_aumid_register_and_unregister_isolated(monkeypatch, tmp_path):
    fake_reg = _FakeWinReg()
    monkeypatch.setattr(aumid_mod, "winreg", fake_reg)
    monkeypatch.setattr(aumid_mod.sys, "platform", "win32")

    icon = tmp_path / "talyx.ico"
    icon.write_bytes(b"ico")
    assert aumid_mod.ensure_aumid_registered(icon) is True
    subkey = aumid_mod.aumid_registry_subkey(APP_USER_MODEL_ID)
    assert fake_reg.keys[subkey] == {
        "DisplayName": "TALYX-Fork",
        "IconBackgroundColor": "FF050506",
        "IconUri": str(icon.resolve()),
    }

    missing_icon = tmp_path / "missing.ico"
    fake_reg.keys.clear()
    assert aumid_mod.ensure_aumid_registered(missing_icon) is True
    assert "IconUri" not in fake_reg.keys[subkey]

    assert aumid_mod.unregister_aumid() is True
    assert subkey not in fake_reg.keys
    assert aumid_mod.unregister_aumid() is False


def test_toasts_without_desktop_channel_raises_unavailable():
    async def scenario():
        disconnected = Toasts()
        with pytest.raises(ContractError) as exc:
            await disconnected.show("Alert", "Body")
        assert exc.value.code == "unavailable"

        channel = DesktopChannel()
        no_hello = Toasts(channel)
        with pytest.raises(ContractError) as exc2:
            await no_hello.show("Alert", "Body")
        assert exc2.value.code == "unavailable"

        # Desktop host connected without "toast" capability
        endpoint = SimpleNamespace(deliver=lambda _env, _body=b"": None)
        channel.handle_frame(endpoint, {"t": "desktop_hello", "capabilities": ["activate"]}, is_desktop_host=True)
        with pytest.raises(ContractError) as exc3:
            await no_hello.show("Alert", "Body")
        assert exc3.value.code == "unavailable"

    asyncio.run(scenario())


def test_toasts_show_bridges_silent_flag_and_click_callback_via_desktop_channel():
    async def scenario():
        sent: list[dict] = []
        clicked: list[str] = []
        activated_events: list[dict] = []
        channel = DesktopChannel()
        endpoint = SimpleNamespace(deliver=lambda env, _body=b"": sent.append(env))
        channel.handle_frame(endpoint, {"t": "desktop_hello", "capabilities": ["toast"]}, is_desktop_host=True)
        toasts = Toasts(channel, on_activate=activated_events.append)
        channel.on_toast_clicked = toasts.handle_click

        nav = {"workspaceId": "ws1", "panel": "chart.main", "state": {"id": "c1"}}

        async def show_and_ack(title: str, message: str, **kwargs) -> str:
            task = asyncio.create_task(toasts.show(title, message, **kwargs))
            await asyncio.sleep(0)
            toast_id = sent[-1]["id"]
            channel.handle_frame(
                endpoint,
                {"t": "desktop_toast_result", "id": toast_id, "ok": True, "error": None},
                is_desktop_host=True,
            )
            return await task

        id1 = await show_and_ack("Noisy", "Normal toast", activate=lambda: clicked.append("hit"))
        id2 = await show_and_ack("Quiet", "Silent toast", navigation=nav, silent=True)

        assert sent[0]["title"] == "Noisy" and sent[0]["message"] == "Normal toast" and sent[0]["silent"] is False
        assert sent[1]["title"] == "Quiet" and sent[1]["message"] == "Silent toast" and sent[1]["silent"] is True
        assert "navigation" not in sent[1]

        channel.handle_frame(endpoint, {"t": "desktop_toast_clicked", "id": id1}, is_desktop_host=True)
        channel.handle_frame(endpoint, {"t": "desktop_toast_clicked", "id": id2}, is_desktop_host=True)
        assert clicked == ["hit"]
        assert activated_events == [{"id": id2, "navigation": nav}]

    asyncio.run(scenario())


def _minimal_host(tmp_path, *, toasts, workspaces=("ws1", "ws2")):
    contract = build(platform_module)
    settings_store = Settings(
        tmp_path / "settings.json",
        lambda _module: (contract["settings"], contract["$defs"]),
        lambda ws: ws in set(workspaces),
    )
    host = Host.__new__(Host)
    host.toasts = toasts
    host.settings = settings_store
    host.workspaces = SimpleNamespace(knows=lambda ws: ws in set(workspaces))
    host.catalog = SimpleNamespace(modules={
        "chart": SimpleNamespace(manifest={"name": "Chart"}),
        "quant": SimpleNamespace(manifest={"name": "Quant"}),
        "agent": SimpleNamespace(manifest={"name": "Agent"}),
    })
    host.click_listeners = set()
    host.banner_listeners = set()
    host.calling_module = lambda caller: caller.get("module", "chart")
    host._navigation = lambda _mod, _caller, _nav: None
    return host


def test_host_toast_forwards_silent_and_navigation_to_toasts_show(tmp_path):
    async def scenario():
        calls: list[tuple[str, str, dict | None, bool]] = []

        class _FakeToasts:
            async def show(self, title: str, message: str, *, activate=None, navigation=None, silent: bool = False):
                calls.append((title, message, navigation, silent))

        host = _minimal_host(tmp_path, toasts=_FakeToasts())
        nav = {"workspaceId": "ws1", "panel": "chart.main", "state": {"objectId": "c1"}}
        await host.toast({}, {"title": "A", "message": "B", "navigation": nav, "silent": True})
        await host.toast({}, {"title": "C", "message": "D"})
        assert calls == [("A", "B", nav, True), ("C", "D", None, False)]

    asyncio.run(scenario())


def test_host_in_app_banner_two_layer_filtering_and_toast_fallback(tmp_path):
    async def scenario():
        toast_error = False

        class _ConfigurableToasts:
            def __init__(self):
                self.calls = []

            async def show(self, title: str, message: str, *, activate=None, navigation=None, silent: bool = False):
                self.calls.append((title, message, navigation, silent))
                if toast_error:
                    raise ContractError("unavailable", "Desktop notifications are unavailable")

        fake_toasts = _ConfigurableToasts()
        host = _minimal_host(tmp_path, toasts=fake_toasts)

        # Default OFF globally
        assert host.should_show_in_app_banner("ws1", "chart") is False
        assert host.should_show_in_app_banner(None, "chart") is False

        # Enable globally, mute quant globally
        await host.settings.write("platform", "global", {"inAppNotifications": True, "inAppModules": {"quant": False}})
        assert host.should_show_in_app_banner("ws1", "chart") is True
        assert host.should_show_in_app_banner("ws1", "quant") is False
        assert host.should_show_in_app_banner(None, "agent") is True

        # Sparse workspace override on ws1 muting agent MUST preserve global mute on quant!
        await host.settings.write("platform", "ws1", {"inAppModules": {"agent": False}})
        assert host.should_show_in_app_banner("ws1", "agent") is False
        assert host.should_show_in_app_banner("ws1", "quant") is False
        assert host.should_show_in_app_banner("ws1", "chart") is True
        assert host.should_show_in_app_banner("ws2", "agent") is True

        # Workspace override on ws2 explicitly re-enabling quant overrides global mute
        await host.settings.write("platform", "ws2", {"inAppModules": {"quant": True}})
        assert host.should_show_in_app_banner("ws2", "quant") is True
        assert host.should_show_in_app_banner("ws1", "quant") is False

        # Subscribe listener and broadcast banner
        q: asyncio.Queue = asyncio.Queue()
        host.banner_listeners.add(q)
        nav = {"workspaceId": "ws1", "panel": "chart.main", "state": {"objectId": "chart:c1"}}
        await host.toast(
            {"origin": "module", "module": "chart", "workspaceId": "ws1"},
            {"title": "BTC > 100k", "message": "Crossed target", "navigation": nav},
        )
        banner = q.get_nowait()
        assert banner["module"] == "chart"
        assert banner["moduleName"] == "Chart"
        assert banner["workspaceId"] == "ws1"
        assert banner["title"] == "BTC > 100k"
        assert banner["message"] == "Crossed target"
        assert banner["navigation"] == nav

        # Muted module does NOT broadcast banner
        await host.toast(
            {"origin": "module", "module": "quant", "workspaceId": "ws1"},
            {"title": "Backtest done", "message": "OK"},
        )
        assert q.empty()

        # When desktop toast fails AND banner was delivered -> succeeds without raising!
        toast_error = True
        await host.toast(
            {"origin": "module", "module": "chart", "workspaceId": "ws1"},
            {"title": "Still delivered", "message": "Via banner"},
        )
        assert q.get_nowait()["title"] == "Still delivered"

        # When desktop toast fails AND banner was NOT delivered (muted module or no listeners) -> re-raises!
        with pytest.raises(ContractError) as exc:
            await host.toast(
                {"origin": "module", "module": "quant", "workspaceId": "ws1"},
                {"title": "Muted", "message": "No banner"},
            )
        assert exc.value.code == "unavailable"

        host.banner_listeners.clear()
        with pytest.raises(ContractError) as exc:
            await host.toast(
                {"origin": "module", "module": "chart", "workspaceId": "ws1"},
                {"title": "No listener", "message": "No banner"},
            )
        assert exc.value.code == "unavailable"

    asyncio.run(scenario())


def test_aumid_registration_uses_desktop_assets_icon_and_cleans_up(monkeypatch):
    fake_reg = _FakeWinReg()
    monkeypatch.setattr(aumid_mod, "winreg", fake_reg)
    monkeypatch.setattr(sys, "platform", "win32")

    assert aumid_mod.DEFAULT_ICON_PATH.parts[-3:] == ("desktop", "assets", "talyx.ico")
    assert aumid_mod.DEFAULT_ICON_PATH.is_file()
    assert aumid_mod.ensure_aumid_registered() is True
    subkey = aumid_mod.aumid_registry_subkey(APP_USER_MODEL_ID)
    assert fake_reg.keys[subkey]["IconUri"] == str(aumid_mod.DEFAULT_ICON_PATH.resolve())
    assert aumid_mod.unregister_aumid() is True
    assert subkey not in fake_reg.keys
    assert aumid_mod.unregister_aumid() is False
