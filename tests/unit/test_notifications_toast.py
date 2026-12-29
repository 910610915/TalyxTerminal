"""Unit tests for Windows AUMID registration, Toasts delivery/failure handling, and Host in-app banners."""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
from dataclasses import dataclass
from enum import IntEnum
from types import SimpleNamespace

import pytest
from talyx_sdk.contract import build
from talyx_sdk.errors import ContractError

from host.app import Host, HostConfig
from host.notifications import APP_USER_MODEL_ID, Toasts
from host.notifications import aumid as aumid_mod
from host.notifications import toast as toast_mod
from host.platform.declarations import Toast
from host.platform.declarations import module as platform_module
from host.settings import Settings


@dataclass
class _FakeAudio:
    sound: object
    silent: bool = False


class _FakeToast:
    def __init__(self) -> None:
        self.text_fields: list[str] = []
        self.audio: object = None
        self.on_activated = None
        self.on_failed = None


class _FakeToaster:
    def __init__(self, *, notifier=None, on_show=None) -> None:
        self.shown: list[_FakeToast] = []
        self.toastNotifier = notifier
        self._on_show = on_show

    def show_toast(self, toast: _FakeToast) -> None:
        self.shown.append(toast)
        if self._on_show is not None:
            self._on_show(toast)


class _FakeNotificationSetting(IntEnum):
    ENABLED = 0
    DISABLED_FOR_APPLICATION = 1
    DISABLED_FOR_USER = 2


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

    # Missing icon file omits IconUri
    missing_icon = tmp_path / "missing.ico"
    fake_reg.keys.clear()
    assert aumid_mod.ensure_aumid_registered(missing_icon) is True
    assert "IconUri" not in fake_reg.keys[subkey]

    # Unregister deletes key and is idempotent
    assert aumid_mod.unregister_aumid() is True
    assert subkey not in fake_reg.keys
    assert aumid_mod.unregister_aumid() is False


def test_toasts_defaults_no_registry_touch_and_uses_interactable_toaster(monkeypatch):
    registered: list[tuple] = []
    created: list[tuple] = []

    class _FakeModule:
        Toast = _FakeToast
        ToastAudio = _FakeAudio
        AudioSource = SimpleNamespace(Default="Default")

        class InteractableWindowsToaster:
            def __init__(self, app_name: str, notifierAUMID: str | None = None):
                created.append((app_name, notifierAUMID))
                self.toastNotifier = None

    monkeypatch.setattr(toast_mod.sys, "platform", "win32")
    monkeypatch.setattr(toast_mod, "ensure_aumid_registered", lambda icon, *, aumid: registered.append((icon, aumid)))
    monkeypatch.setattr(toast_mod.importlib, "import_module", lambda name: _FakeModule)

    assert HostConfig(data_dir=aumid_mod.DEFAULT_ICON_PATH.parent, user_dir=aumid_mod.DEFAULT_ICON_PATH.parent).register_toast_aumid is False

    # Default register_aumid=False must never touch HKCU
    t_default = Toasts()
    assert registered == []
    assert created == [("TALYX-Fork", APP_USER_MODEL_ID)]
    assert t_default.aumid == APP_USER_MODEL_ID

    # Explicit register_aumid=True registers AUMID
    Toasts(register_aumid=True)
    assert registered == [(None, APP_USER_MODEL_ID)]


def test_toasts_show_attaches_silent_audio_and_activate_callback():
    async def scenario():
        toasts = Toasts(failed_wait_s=0)
        toaster = _FakeToaster()
        toasts.toaster = toaster
        toasts.kind = _FakeToast
        toasts.audio_kind = _FakeAudio
        toasts.audio_default = "Default"

        clicked = []
        await toasts.show("Noisy", "Normal toast", activate=lambda: clicked.append("hit"))
        await toasts.show("Quiet", "Silent toast", silent=True)

        assert len(toaster.shown) == 2
        assert toaster.shown[0].text_fields == ["Noisy", "Normal toast"]
        assert toaster.shown[0].audio is None
        assert callable(toaster.shown[0].on_activated)
        toaster.shown[0].on_activated(None)
        assert clicked == ["hit"]
        assert toaster.shown[1].text_fields == ["Quiet", "Silent toast"]
        assert toaster.shown[1].audio == _FakeAudio(sound="Default", silent=True)

    asyncio.run(scenario())


def test_toasts_detects_disabled_setting_and_ignores_e_notfound():
    async def scenario():
        # Disabled for application -> immediate ContractError without calling show_toast
        disabled_toaster = _FakeToaster(notifier=SimpleNamespace(setting=_FakeNotificationSetting.DISABLED_FOR_APPLICATION))
        toasts = Toasts(failed_wait_s=0)
        toasts.toaster = disabled_toaster
        toasts.kind = _FakeToast
        with pytest.raises(ContractError) as exc:
            await toasts.show("Alert", "Body")
        assert exc.value.code == "unavailable"
        assert disabled_toaster.shown == []

        # Reading .setting raises OSError (E_NOTFOUND -2147023728) -> proceeds without false failure
        class _NotFoundNotifier:
            @property
            def setting(self):
                err = OSError("Element not found")
                err.winerror = -2147023728
                raise err

        ok_toaster = _FakeToaster(notifier=_NotFoundNotifier())
        toasts.toaster = ok_toaster
        await toasts.show("Alert", "Body")
        assert len(ok_toaster.shown) == 1

    asyncio.run(scenario())


def test_toasts_detects_sync_async_and_late_on_failed(caplog):
    async def scenario():
        # Synchronous failure during show_toast (caught even when failed_wait_s=0)
        sync_toaster = _FakeToaster(
            on_show=lambda toast: toast.on_failed(SimpleNamespace(error_code=SimpleNamespace(value=-2147024891)))
        )
        toasts = Toasts(failed_wait_s=0)
        toasts.toaster = sync_toaster
        toasts.kind = _FakeToast
        with pytest.raises(ContractError, match="0x80070005"):
            await toasts.show("Alert", "Body")

        # Asynchronous failure within failed_wait_s
        def fire_async(toast):
            threading.Timer(0.02, lambda: toast.on_failed(SimpleNamespace(error_code=-2147467259))).start()

        async_toaster = _FakeToaster(on_show=fire_async)
        toasts_wait = Toasts(failed_wait_s=0.5)
        toasts_wait.toaster = async_toaster
        toasts_wait.kind = _FakeToast
        with pytest.raises(ContractError, match="0x80004005"):
            await toasts_wait.show("Alert", "Body")

        # Late failure after show() already returned logs warning
        late_toaster = _FakeToaster()
        toasts_late = Toasts(failed_wait_s=0)
        toasts_late.toaster = late_toaster
        toasts_late.kind = _FakeToast
        await toasts_late.show("Alert", "Body")
        with caplog.at_level(logging.WARNING, logger="talyx.notifications.toast"):
            late_toaster.shown[0].on_failed(SimpleNamespace(error_code=0x80070490))
        assert "0x80070490" in caplog.text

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


def test_host_toast_forwards_silent_flag_to_toasts_show(tmp_path):
    async def scenario():
        calls: list[tuple[str, str, bool]] = []

        class _FakeToasts:
            async def show(self, title: str, message: str, *, activate=None, silent: bool = False):
                calls.append((title, message, silent))

        host = _minimal_host(tmp_path, toasts=_FakeToasts())
        await host.toast({}, {"title": "A", "message": "B", "silent": True})
        await host.toast({}, {"title": "C", "message": "D"})
        assert calls == [("A", "B", True), ("C", "D", False)]

    asyncio.run(scenario())


def test_host_in_app_banner_two_layer_filtering_and_toast_fallback(tmp_path):
    async def scenario():
        toast_error = False

        class _ConfigurableToasts:
            def __init__(self):
                self.calls = []

            async def show(self, title: str, message: str, *, activate=None, silent: bool = False):
                self.calls.append((title, message, silent))
                if toast_error:
                    raise ContractError("unavailable", "Windows notifications are turned off for TALYX")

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

        # When Windows toast fails AND banner was delivered -> succeeds without raising!
        toast_error = True
        await host.toast(
            {"origin": "module", "module": "chart", "workspaceId": "ws1"},
            {"title": "Still delivered", "message": "Via banner"},
        )
        assert q.get_nowait()["title"] == "Still delivered"

        # When Windows toast fails AND banner was NOT delivered (muted module or no listeners) -> re-raises!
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


def test_installer_uninstall_cleans_up_aumid(monkeypatch, tmp_path):
    import installer.launch as launcher

    calls: list[tuple] = []

    class _FakeLoginStartup:
        def __init__(self, data):
            self.data = data

        def configure(self, enabled):
            calls.append(("login_startup", self.data, enabled))

    monkeypatch.setattr("host.desktop.settings.LoginStartup", _FakeLoginStartup)
    monkeypatch.setattr("host.notifications.aumid.unregister_aumid", lambda: calls.append(("unregister_aumid",)) or True)
    monkeypatch.setattr(sys, "argv", ["launch.py", "--uninstall"])
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr("os.chdir", lambda _path: None)

    launcher.main(tmp_path / "data")
    assert calls == [("login_startup", tmp_path / "data", False), ("unregister_aumid",)]


def test_is_setting_disabled_handles_casing_and_booleans_and_late_activate_after_loop_close(tmp_path):
    from host.notifications.toast import _is_setting_disabled

    assert _is_setting_disabled(SimpleNamespace(name="ENABLED")) is False
    assert _is_setting_disabled(SimpleNamespace(name="Enabled")) is False
    assert _is_setting_disabled(SimpleNamespace(name="DISABLED_FOR_USER")) is True
    assert _is_setting_disabled(0) is False
    assert _is_setting_disabled(2) is True
    assert _is_setting_disabled(True) is False

    captured = {}

    class _CapturingToasts:
        async def show(self, title: str, message: str, *, activate=None, silent: bool = False):
            captured["activate"] = activate

    async def scenario():
        host = _minimal_host(tmp_path, toasts=_CapturingToasts())
        nav = {"workspaceId": "ws1", "panel": "chart.main", "state": {"objectId": "chart:c1"}}
        await host.toast({"origin": "module", "module": "chart", "workspaceId": "ws1"}, {"title": "A", "message": "B", "navigation": nav})

    asyncio.run(scenario())
    # Event loop is now closed; clicking the stale Windows toast must not raise RuntimeError.
    assert callable(captured["activate"])
    captured["activate"]()
