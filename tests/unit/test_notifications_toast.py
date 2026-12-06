"""Unit tests for Host Toast silence parameter and Windows ToastAudio configuration (v0.3.1)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from host.app import Host
from host.notifications import Toasts
from host.platform.declarations import Toast


@dataclass
class _FakeAudio:
    sound: object
    silent: bool = False


class _FakeToast:
    def __init__(self) -> None:
        self.text_fields: list[str] = []
        self.audio: object = None
        self.on_activated = None


class _FakeToaster:
    def __init__(self) -> None:
        self.shown: list[_FakeToast] = []

    def show_toast(self, toast: _FakeToast) -> None:
        self.shown.append(toast)


def test_toast_model_defaults_silent_false_and_accepts_true():
    default_toast = Toast.model_validate({"title": "Alert", "message": "Crossed 100"})
    assert default_toast.silent is False
    silent_toast = Toast.model_validate({"title": "Alert", "message": "Crossed 100", "silent": True})
    assert silent_toast.silent is True


def test_toasts_show_attaches_silent_audio_only_when_requested():
    async def scenario():
        toasts = Toasts()
        toaster = _FakeToaster()
        toasts.toaster = toaster
        toasts.kind = _FakeToast
        toasts.audio_kind = _FakeAudio
        toasts.audio_default = "Default"

        await toasts.show("Noisy", "Normal toast")
        await toasts.show("Quiet", "Silent toast", silent=True)

        assert len(toaster.shown) == 2
        assert toaster.shown[0].text_fields == ["Noisy", "Normal toast"]
        assert toaster.shown[0].audio is None
        assert toaster.shown[1].text_fields == ["Quiet", "Silent toast"]
        assert toaster.shown[1].audio == _FakeAudio(sound="Default", silent=True)

    asyncio.run(scenario())


def test_host_toast_forwards_silent_flag_to_toasts_show():
    async def scenario():
        calls: list[tuple[str, str, bool]] = []

        class _FakeToasts:
            async def show(self, title: str, message: str, *, activate=None, silent: bool = False):
                calls.append((title, message, silent))

        host = Host.__new__(Host)
        host.toasts = _FakeToasts()
        host.calling_module = lambda _caller: "chart"
        host._navigation = lambda _mod, _caller, _nav: None

        await host.toast({}, {"title": "A", "message": "B", "silent": True})
        await host.toast({}, {"title": "C", "message": "D"})
        assert calls == [("A", "B", True), ("C", "D", False)]

    asyncio.run(scenario())
