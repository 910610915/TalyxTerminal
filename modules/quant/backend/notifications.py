"""Quant notifications: single ``longRuns`` setting (legacy library switches removed)."""
from __future__ import annotations

import time

from talyx_sdk import ContractError
from talyx_sdk.i18n import mark

DECLARED = (
    {
        "id": "longRuns",
        "group": "Runs",
        "title": mark("Long runs finished"),
        "description": "A run, sweep, walk-forward, analysis or snapshot build that took over a minute finished or failed.",
    },
)
DEFAULTS = {item["id"]: True for item in DECLARED}
LONG_RUN_MS = 60_000
RETRY_AFTER = (5_000, 30_000, 120_000)
NOTICE = "qnotice"


def now() -> int:
    return int(time.time() * 1000)


class Notifications:
    def __init__(self, ctx, records):
        self.ctx, self.records = ctx, records

    async def settings(self):
        from .runtime import WORKSPACE

        values = await self.ctx.call(
            "platform.settings.read",
            {"module": "quant", "keys": list(DEFAULTS), "workspaceId": WORKSPACE.get() or "global"},
        )
        return {key: values["values"][key]["value"] for key in DEFAULTS}

    async def deliver(self, category, identity, title, body):
        if category not in DEFAULTS:
            return
        if not (await self.settings())[category] or self.records.find(NOTICE, identity) is not None:
            return
        from .runtime import WORKSPACE

        notice = self.records.put(
            NOTICE,
            {
                "id": identity,
                "title": title,
                "body": body,
                "toasted": False,
                "channelIds": None,
                "attempts": 0,
                "status": "sending",
                "nextAt": None,
                "error": None,
                "createdAt": now(),
                "category": category,
                "workspaceId": WORKSPACE.get(),
            },
        )
        await self.attempt(notice)

    async def long_run(self, identity, title, body, seconds):
        if seconds is not None and seconds * 1000 >= LONG_RUN_MS:
            try:
                await self.deliver("longRuns", f"run-done:{identity}", title, body)
            except ContractError:
                return

    async def attempt(self, notice):
        from .runtime import WORKSPACE

        ws = notice.get("workspaceId") or WORKSPACE.get()
        call_kwargs = {"workspace": ws} if ws is not None else {}
        target = {}
        if ws and notice["id"].startswith("run-done:"):
            target["navigation"] = {
                "workspaceId": ws,
                "panel": "quant.workspace",
                "state": {"runId": notice["id"].removeprefix("run-done:"), "view": "results"},
            }
        try:
            if not notice["toasted"]:
                await self.ctx.call(
                    "platform.notifications.toast",
                    {"title": notice["title"], "message": notice["body"], **target},
                    **call_kwargs,
                )
                notice = self.records.put(NOTICE, {**notice, "toasted": True})
            if notice["channelIds"] is None:
                channels = await self.ctx.call("platform.notifications.channels", {})
                notice = self.records.put(
                    NOTICE,
                    {**notice, "channelIds": [item["id"] for item in channels if item["enabled"] and item["configured"]]},
                )
            if notice["channelIds"]:
                await self.ctx.call(
                    "platform.notifications.send",
                    {
                        "notificationId": notice["id"],
                        "channelIds": notice["channelIds"],
                        "title": notice["title"],
                        "body": notice["body"],
                        **target,
                    },
                    **call_kwargs,
                )
        except ContractError as error:
            attempts = notice["attempts"] + 1
            failed = attempts > len(RETRY_AFTER)
            self.records.put(
                NOTICE,
                {
                    **notice,
                    "attempts": attempts,
                    "error": error.message,
                    "status": "failed" if failed else "retrying",
                    "nextAt": None if failed else now() + RETRY_AFTER[attempts - 1],
                },
            )
            return
        self.records.put(NOTICE, {**notice, "status": "sent", "nextAt": None, "error": None})

    def resume(self):
        for notice in self.records.list(NOTICE):
            if notice["status"] == "sending":
                self.records.put(NOTICE, {**notice, "status": "retrying", "nextAt": now()})

    async def resend(self):
        for notice in self.records.list(NOTICE):
            if notice["status"] == "retrying" and notice["nextAt"] <= now():
                await self.attempt(notice)
