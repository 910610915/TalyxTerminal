"""Agent toast notification error isolation: OS toast failures never fail completed turns or crash budget handling."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from tests.unit.test_agent_runtime import WORKSPACE, agent, cards, start


def test_agent_notify_finished_toast_failure_does_not_fail_completed_turn(tmp_path, caplog):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="All done.")]) as (service, platform):
            orig_call = platform.call
            toast_calls: list[tuple[dict, str | None]] = []

            async def failing_toast_call(name, value, *, workspace=None):
                if name == "platform.notifications.toast":
                    toast_calls.append((value, workspace))
                    raise ContractError("unavailable", "Windows notifications are disabled")
                return await orig_call(name, value, workspace=workspace)

            service.ctx.call = failing_toast_call
            service.configure_defaults({"chatNotification": "always"}, WORKSPACE)

            with caplog.at_level(logging.WARNING, logger="modules.agent.backend.service"):
                cid, snapshot = await start(service, "Say hello")

            turns = service.store.db.execute("SELECT value FROM turns WHERE conversation=?", (cid,)).fetchall()
            assert len(turns) == 1
            assert '"state":"completed"' in turns[0][0]
            assert cards(snapshot, "error") == []
            assert len(toast_calls) == 1
            assert toast_calls[0][1] == WORKSPACE
            assert toast_calls[0][0]["navigation"] == {
                "workspaceId": WORKSPACE,
                "panel": "agent.chat",
                "state": {"conversationId": cid},
            }
            assert any("Chat finished toast notification failed" in rec.message for rec in caplog.records)

    asyncio.run(scenario())


def test_agent_budget_exceeded_toast_failure_is_isolated(tmp_path, caplog):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="unused")]) as (service, platform):
            orig_call = platform.call
            toast_calls: list[tuple[dict, str | None]] = []

            async def failing_toast_call(name, value, *, workspace=None):
                if name == "platform.notifications.toast":
                    toast_calls.append((value, workspace))
                    raise ContractError("unavailable", "Toast rejected by OS")
                return await orig_call(name, value, workspace=workspace)

            async def raise_budget(_turn, *, resume=False):
                raise ContractError("budget_exceeded", "Monthly spending limit reached")

            service.ctx.call = failing_toast_call
            service.engine = SimpleNamespace(run=raise_budget)
            service.usage.claim_limit_notification = lambda: True

            with caplog.at_level(logging.WARNING, logger="modules.agent.backend.service"):
                cid, snapshot = await start(service, "Run priced work")

            turns = service.store.db.execute("SELECT value FROM turns WHERE conversation=?", (cid,)).fetchall()
            assert len(turns) == 1
            assert '"state":"budget_exceeded"' in turns[0][0]
            error_cards = cards(snapshot, "error")
            assert len(error_cards) == 1 and error_cards[0]["code"] == "budget_exceeded"
            assert len(toast_calls) == 1 and toast_calls[0][1] == WORKSPACE
            assert any("Spending limit toast notification failed" in rec.message for rec in caplog.records)

    asyncio.run(scenario())
