"""Quant notification workspace propagation on initial delivery, retries, and legacy records."""
from __future__ import annotations

import asyncio

from talyx_sdk import ContractError

from modules.quant.backend import notifications as quant_notifications
from modules.quant.backend.notifications import NOTICE, Notifications
from modules.quant.backend.runtime import WORKSPACE
from modules.quant.backend.work_records import WorkRecords


class _RecordingCtx:
    def __init__(self, *, channels=None, fail_toast=False, fail_send=False):
        self.channels = channels if channels is not None else [{"id": "ch-1", "enabled": True, "configured": True}]
        self.fail_toast = fail_toast
        self.fail_send = fail_send
        self.calls: list[tuple[str, dict, str | None]] = []

    async def call(self, name, value=None, *, workspace=None):
        self.calls.append((name, value, workspace))
        if name == "platform.settings.read":
            return {"values": {key: {"value": True} for key in value["keys"]}}
        if name == "platform.notifications.channels":
            return list(self.channels)
        if name == "platform.notifications.toast":
            if self.fail_toast:
                raise ContractError("unavailable", "toast unavailable")
            return {}
        if name == "platform.notifications.send":
            if self.fail_send:
                raise ContractError("unavailable", "channel send unavailable")
            return {}
        raise AssertionError(f"Unexpected call {name}")


def test_quant_notifications_persist_and_propagate_workspace_on_initial_and_retry(tmp_path, monkeypatch):
    clock = {"now": 1_000_000}
    monkeypatch.setattr(quant_notifications, "now", lambda: clock["now"])

    async def scenario():
        ctx = _RecordingCtx(fail_toast=True, fail_send=True)
        records = WorkRecords(tmp_path / "records")
        service = Notifications(ctx, records)

        # Deliver inside workspace ws-alpha while toast fails -> notice persisted with workspaceId and retrying.
        token = WORKSPACE.set("ws-alpha")
        try:
            await service.deliver("longRuns", "run-done:r1", "Run finished", "Factor run done")
        finally:
            WORKSPACE.reset(token)

        stored = records.find(NOTICE, "run-done:r1")
        assert stored is not None
        assert stored["workspaceId"] == "ws-alpha"
        assert stored["status"] == "retrying"
        assert stored["toasted"] is False
        toast = ("platform.notifications.toast", {
            "title": "Run finished", "message": "Factor run done",
            "navigation": {"workspaceId": "ws-alpha", "panel": "quant.workspace",
                           "state": {"runId": "r1", "view": "results"}},
        }, "ws-alpha")
        assert ctx.calls.count(toast) == 1

        # Retry outside any workspace context (WORKSPACE.get() is None): toast succeeds with ws-alpha, send fails.
        assert WORKSPACE.get() is None
        ctx.calls.clear()
        ctx.fail_toast = False
        clock["now"] += 10_000
        await service.resend()

        stored = records.find(NOTICE, "run-done:r1")
        assert stored["toasted"] is True
        assert stored["status"] == "retrying"
        assert ctx.calls.count(toast) == 1
        assert (
            "platform.notifications.send",
            {"notificationId": "run-done:r1", "channelIds": ["ch-1"], "title": "Run finished", "body": "Factor run done",
             "navigation": toast[1]["navigation"]},
            "ws-alpha",
        ) in ctx.calls

        # Second retry outside workspace context: only channel send repeats, still tagged with ws-alpha.
        ctx.calls.clear()
        ctx.fail_send = False
        clock["now"] += 60_000
        await service.resend()

        stored = records.find(NOTICE, "run-done:r1")
        assert stored["status"] == "sent"
        assert [name for name, _, _ in ctx.calls] == ["platform.notifications.send"]
        assert ctx.calls[0][2] == "ws-alpha"
        assert ctx.calls[0][1]["navigation"] == toast[1]["navigation"]

    asyncio.run(scenario())


def test_quant_notifications_retry_legacy_notice_without_workspace_key(tmp_path, monkeypatch):
    clock = {"now": 2_000_000}
    monkeypatch.setattr(quant_notifications, "now", lambda: clock["now"])

    async def scenario():
        ctx = _RecordingCtx(channels=[])
        records = WorkRecords(tmp_path / "records")
        # Legacy persisted notice created before workspaceId existed.
        records.put(NOTICE, {
            "id": "legacy:1", "title": "Old", "body": "Legacy body", "toasted": False,
            "channelIds": None, "attempts": 1, "status": "retrying", "nextAt": clock["now"] - 1,
            "error": "earlier", "createdAt": clock["now"] - 10_000, "category": "libraryFailures",
        })
        service = Notifications(ctx, records)
        await service.resend()
        stored = records.find(NOTICE, "legacy:1")
        assert stored["status"] == "sent"
        assert ("platform.notifications.toast", {"title": "Old", "message": "Legacy body"}, None) in ctx.calls

    asyncio.run(scenario())
