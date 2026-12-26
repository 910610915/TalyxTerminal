"""Tests for Agent Bot subagent removal (D-02 / AG-01) and Bot thinking defaults/clearing (AG-02)."""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.bots.api import dispatch, project_bot
from modules.agent.backend.store import encode
from tests.unit.test_agent_runtime import WORKSPACE, agent, settled


def _add_thinking_models(service):
    service.catalogue.put_model(
        {
            "id": "thinker",
            "connectionId": "local",
            "model": "gpt-oss:20b",
            "contextWindow": 32000,
            "tools": True,
            "thinking": True,
        }
    )
    service.catalogue.put_model(
        {
            "id": "toggle-thinker",
            "connectionId": "local",
            "model": "qwen3:8b",
            "contextWindow": 32000,
            "tools": True,
            "thinking": True,
        }
    )
    service.catalogue.put_model(
        {
            "id": "plain",
            "connectionId": "local",
            "model": "plain:8b",
            "contextWindow": 32000,
            "tools": True,
            "thinking": False,
        }
    )


def test_bot_creation_respects_bot_thinking_default_and_allows_off_and_clear(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            _add_thinking_models(service)
            # Configure separate chat vs bot thinking defaults.
            service.configure_defaults({"modelThinking": {"toggle-thinker": "on"}}, kind="chat")
            service.configure_defaults(
                {"modelId": "toggle-thinker", "modelThinking": {"toggle-thinker": "off"}},
                kind="bot",
            )

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "Scout"})["id"]
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            assert bot["model"] == "toggle-thinker"
            assert bot["thinking"] == "off"
            assert "subagents" not in bot

            conv_id = service.bots.line(WORKSPACE, bot, bot_id)
            conv = service.store.conversation(conv_id, WORKSPACE)
            assert conv["thinking"] == {"effort": "off"}
            # Creating a bot must NOT overwrite global chat modelThinking defaults.
            assert service.store.defaults(kind="chat")["modelThinking"]["toggle-thinker"] == "on"

            # Switching bot thinking to "on" then back to "off", then clearing to "" persists cleanly.
            await service.bots.patch(WORKSPACE, bot_id, {"thinking": "on"})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == "on"
            assert service.store.conversation(conv_id, WORKSPACE)["thinking"] == {"effort": "on"}

            await service.bots.patch(WORKSPACE, bot_id, {"thinking": "off"})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == "off"
            assert service.store.conversation(conv_id, WORKSPACE)["thinking"] == {"effort": "off"}

            await service.bots.patch(WORKSPACE, bot_id, {"thinking": ""})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == ""
            assert service.store.conversation(conv_id, WORKSPACE)["thinking"] is None

            # Switching to a non-thinking model clears thinking cleanly without failing validation.
            await service.bots.patch(WORKSPACE, bot_id, {"thinking": "on"})
            await service.bots.patch(WORKSPACE, bot_id, {"model": "plain"})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == ""
            assert service.store.conversation(conv_id, WORKSPACE)["thinking"] is None

            # Switching back to toggle-thinker with explicit empty thinking stays cleared (not hijacked by chat defaults).
            await service.bots.patch(WORKSPACE, bot_id, {"model": "toggle-thinker", "thinking": ""})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == ""
            assert service.store.conversation(conv_id, WORKSPACE)["thinking"] is None

            # Switching from a non-thinking model to a thinking model without explicit thinking adopts the bot default.
            service.configure_defaults({"modelThinking": {"thinker": "high"}}, kind="bot")
            await service.bots.patch(WORKSPACE, bot_id, {"model": "plain"})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == ""
            await service.bots.patch(WORKSPACE, bot_id, {"model": "thinker"})
            assert service.bots.entry(WORKSPACE, bot_id, "bot")["thinking"] == "high"
            assert service.store.conversation(conv_id, WORKSPACE)["thinking"] == {"effort": "high"}

    asyncio.run(scenario())


def test_bot_subagents_disabled_for_new_and_legacy_bots_while_chats_unaffected(tmp_path):
    async def scenario():
        task_call = AIMessage(
            content="",
            tool_calls=[{"name": "task", "args": {"description": "sub", "prompt": "do sub"}, "id": "t1"}],
        )
        async with agent(tmp_path, [task_call, AIMessage(content="Done directly.")]) as (service, _):
            # Capture the actual tool schemas bound onto the chat model during the bot run.
            seen_tools: list[str] = []
            orig_bind = service.model_runtime.chat_model.bind_tools

            def record_bind(tools, **kwargs):
                for tool in tools:
                    seen_tools.append(tool["function"]["name"] if isinstance(tool, dict) else getattr(tool, "name", ""))
                return orig_bind(tools, **kwargs)

            object.__setattr__(service.model_runtime.chat_model, "bind_tools", record_bind)

            # Chat defaults still allow subagents; bot defaults always force childrenEnabled=False.
            assert service.store.defaults(WORKSPACE, kind="chat")["childrenEnabled"] is True
            assert service.store.defaults(WORKSPACE, kind="bot")["childrenEnabled"] is False
            with pytest.raises(ContractError, match="subagents"):
                service.configure_defaults({"childrenEnabled": True}, kind="bot")

            # Chat conversations keep childrenEnabled working normally.
            chat = service.store.create(WORKSPACE, model="model")
            assert service.store.runtime_settings(chat["id"])["childrenEnabled"] is True
            service.update_conversation(chat["id"], WORKSPACE, {"childrenEnabled": False})
            assert service.store.runtime_settings(chat["id"])["childrenEnabled"] is False

            # New bot has subagents stripped and cannot be patched to enable subagents.
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "Worker", "model": "model"})["id"]
            conv_id = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"), bot_id)
            assert service.store.runtime_settings(conv_id)["childrenEnabled"] is False
            with pytest.raises(ContractError):
                await service.bots.patch(WORKSPACE, bot_id, {"subagents": True})

            # Legacy persisted DB rows with subagents=True and childrenEnabled=True load safely with subagents forced off.
            legacy_bot = {**service.bots.entry(WORKSPACE, bot_id, "bot"), "subagents": True}
            legacy_conv = {**service.store.conversation(conv_id, WORKSPACE), "childrenEnabled": True, "memoryEnabled": True}
            with service.store.transaction():
                service.bots.put(WORKSPACE, "bot", legacy_bot)
                service.store.save_conversation(legacy_conv)
            projected = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"))
            assert "subagents" not in projected
            assert service.store.runtime_settings(conv_id)["childrenEnabled"] is False
            # Even direct conversation update cannot re-enable childrenEnabled on a bot line.
            service.store.update(conv_id, WORKSPACE, {"childrenEnabled": True})
            assert service.store.runtime_settings(conv_id)["childrenEnabled"] is False

            # Running the legacy bot hides "task" from model tools and rejects any task call gracefully.
            await service.wake(
                conv_id,
                WORKSPACE,
                "Check status",
                cause={"kind": "schedule"},
                request_id="req-bot-no-subagents",
            )
            snapshot = await settled(service, conv_id)
            assert snapshot["turns"][-1]["state"] == "completed"
            assert seen_tools and "task" not in seen_tools
            tool_messages = [
                message for message in service.model_runtime.chat_model.requests[-1] if message.type == "tool"
            ]
            assert any("Subagents are disabled" in str(m.content) for m in tool_messages)
            # Listed API response still loads cleanly with no subagents field.
            listed = await dispatch(service.bots, WORKSPACE, "list", {})
            assert len(listed["bots"]) == 1
            assert "subagents" not in listed["bots"][0]

            # Patching a legacy bot scrubs the stale persisted "subagents" key from storage.
            await service.bots.patch(WORKSPACE, bot_id, {"name": "Worker Updated"})
            assert "subagents" not in service.bots.entry(WORKSPACE, bot_id, "bot")

            # Legacy persisted childrenEnabled=True in bot scoped_defaults is scrubbed on next bot defaults write.
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT OR REPLACE INTO scoped_defaults VALUES (?,?,?)",
                    ("", "bot", encode({"childrenEnabled": True, "botRoundLimit": 8})),
                )
            service.configure_defaults({"botRoundLimit": 12}, kind="bot")
            assert "childrenEnabled" not in service.store.overrides(None, "bot")
            assert service.store.defaults(WORKSPACE, kind="bot")["childrenEnabled"] is False

    asyncio.run(scenario())
