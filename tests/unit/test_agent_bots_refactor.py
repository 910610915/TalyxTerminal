"""Locking tests for the Agent bot tools and service structural refactoring."""

from __future__ import annotations

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.bots.service import WELCOME
from modules.agent.backend.bots.tools import bot_tools
from modules.agent.backend.tools import TOOL_CALL
from tests.unit.test_agent_runtime import WORKSPACE, agent


def _tool_map(service, turn):
    return {tool.name: tool for tool in bot_tools(service, turn)}


def test_bot_manage_operations_idempotency_and_validation_errors(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            chat_id = service.store.create(WORKSPACE, model="model")["id"]
            chat_turn = service.store.new_turn(chat_id, WORKSPACE, "Manage bots")
            tools = _tool_map(service, chat_turn)
            manage = tools["bot_manage"]
            delete = tools["bot_delete"]

            # Chat-level schedule before move_to_bot
            tok = TOOL_CALL.set("call-chat-sched")
            try:
                sched = json.loads(
                    await manage.ainvoke(
                        {
                            "operation": "save_routine",
                            "value": {
                                "name": "Daily ping",
                                "instruction": "Check headlines",
                                "when": "09:00 UTC",
                                "zone": "UTC",
                                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                            },
                        }
                    )
                )
                # Idempotent replay on same TOOL_CALL returns existing routine id
                replay = json.loads(
                    await manage.ainvoke(
                        {
                            "operation": "save_routine",
                            "value": {
                                "name": "Ignored duplicate",
                                "instruction": "Ignored",
                                "when": "09:00 UTC",
                                "zone": "UTC",
                                "rrule": "FREQ=DAILY;BYHOUR=9",
                            },
                        }
                    )
                )
                assert replay["id"] == sched["id"]
            finally:
                TOOL_CALL.reset(tok)

            # move_to_bot creates bot and migrates chat schedule; replay is idempotent
            tok = TOOL_CALL.set("call-move-bot")
            try:
                moved = json.loads(
                    await manage.ainvoke(
                        {
                            "operation": "move_to_bot",
                            "value": {"name": "Desk", "intro": "Macro", "duty": "Watch macro"},
                        }
                    )
                )
                moved_again = json.loads(
                    await manage.ainvoke(
                        {
                            "operation": "move_to_bot",
                            "value": {"name": "Desk", "intro": "Macro", "duty": "Watch macro"},
                        }
                    )
                )
                assert moved_again["id"] == moved["id"]
            finally:
                TOOL_CALL.reset(tok)

            migrated = bots.routine(WORKSPACE, sched["id"])
            assert migrated["botId"] == moved["id"]
            assert bots.schedules(WORKSPACE) == []

            # set_duty and set_resources + undo/redo via bots.restore
            tok = TOOL_CALL.set("call-set-duty")
            try:
                res = await manage.ainvoke(
                    {"operation": "set_duty", "value": {"id": moved["id"], "duty": "Track yields"}}
                )
                assert res == "Saved"
                assert bots.entry(WORKSPACE, moved["id"], "bot")["duty"] == "Track yields"
            finally:
                TOOL_CALL.reset(tok)

            tok = TOOL_CALL.set("call-set-res-empty")
            try:
                with pytest.raises(ContractError) as exc:
                    await manage.ainvoke(
                        {"operation": "set_resources", "value": {"id": moved["id"]}}
                    )
                assert exc.value.code == "invalid_input"
            finally:
                TOOL_CALL.reset(tok)

            tok = TOOL_CALL.set("call-set-res")
            try:
                res = await manage.ainvoke(
                    {
                        "operation": "set_resources",
                        "value": {
                            "id": moved["id"],
                            "skills": ["risk-check"],
                            "knowledge": ["/workspace"],
                        },
                    }
                )
                assert res == "Saved"
                bot_after = bots.entry(WORKSPACE, moved["id"], "bot")
                assert bot_after["skills"] == ["risk-check"]
                assert bot_after["knowledge"] == ["/workspace"]
            finally:
                TOOL_CALL.reset(tok)

            # toggle_routine via bot_manage
            tok = TOOL_CALL.set("call-toggle")
            try:
                toggled = json.loads(
                    await manage.ainvoke(
                        {
                            "operation": "toggle_routine",
                            "value": {"id": sched["id"], "active": False},
                        }
                    )
                )
                assert toggled["id"] == sched["id"]
                assert bots.routine(WORKSPACE, sched["id"])["active"] is False
            finally:
                TOOL_CALL.reset(tok)

            # Unknown operation and non-bot post_to_group errors
            tok = TOOL_CALL.set("call-unknown")
            try:
                with pytest.raises(ContractError) as exc:
                    await manage.ainvoke({"operation": "not_real", "value": {}})
                assert exc.value.code == "invalid_input"
                with pytest.raises(ContractError) as post_exc:
                    await manage.ainvoke(
                        {"operation": "post_to_group", "value": {"groupId": "g", "text": "hi"}}
                    )
                assert post_exc.value.code == "invalid_input"
            finally:
                TOOL_CALL.reset(tok)

            # bot_delete validation errors
            with pytest.raises(ContractError) as kind_exc:
                await delete.ainvoke({"id": moved["id"], "kind": "unknown"})
            assert kind_exc.value.code == "invalid_input"

            # Owner bot self-delete blocked & post_to_group membership / dedup checked
            other_id = bots.make_bot(WORKSPACE, {"name": "Peer", "model": "model", "duty": "Help"})["id"]
            third_id = bots.make_bot(WORKSPACE, {"name": "Outsider", "model": "model", "duty": "Other"})["id"]
            group_id = bots.make_group(WORKSPACE, [moved["id"], other_id])["id"]

            outsider_line = bots.line(WORKSPACE, bots.entry(WORKSPACE, third_id), third_id)
            outsider_turn = service.store.new_turn(outsider_line, WORKSPACE, "Try post")
            outsider_tools = _tool_map(service, outsider_turn)
            with pytest.raises(ContractError) as self_del_exc:
                await outsider_tools["bot_delete"].ainvoke({"id": third_id, "kind": "bot"})
            assert self_del_exc.value.code == "invalid_input"

            tok = TOOL_CALL.set("call-outsider-post")
            try:
                with pytest.raises(ContractError) as perm_exc:
                    await outsider_tools["bot_manage"].ainvoke(
                        {
                            "operation": "post_to_group",
                            "value": {"groupId": group_id, "text": "Hello"},
                        }
                    )
                assert perm_exc.value.code == "permission_denied"
            finally:
                TOOL_CALL.reset(tok)

            member_line = bots.line(WORKSPACE, bots.entry(WORKSPACE, moved["id"]), moved["id"])
            member_turn = service.store.new_turn(member_line, WORKSPACE, "Post once")
            member_tools = _tool_map(service, member_turn)
            tok = TOOL_CALL.set("call-member-post")
            try:
                first_post = await member_tools["bot_manage"].ainvoke(
                    {
                        "operation": "post_to_group",
                        "value": {"groupId": group_id, "text": "Update ready"},
                    }
                )
                second_post = await member_tools["bot_manage"].ainvoke(
                    {
                        "operation": "post_to_group",
                        "value": {"groupId": group_id, "text": "Update ready"},
                    }
                )
                assert first_post.startswith("Posted to the group.")
                assert second_post == "Posted"
            finally:
                TOOL_CALL.reset(tok)

            # Undo/redo duty and resources changes recorded by tool_handlers
            changes = service.store.db.execute(
                "SELECT id, field FROM bot_edits WHERE workspace=? AND bot=?",
                (WORKSPACE, moved["id"]),
            ).fetchall()
            by_field = {row["field"]: row["id"] for row in changes}
            bots.restore(WORKSPACE, by_field["duty"], "undo")
            assert bots.entry(WORKSPACE, moved["id"], "bot")["duty"] == "Watch macro"
            bots.restore(WORKSPACE, by_field["duty"], "redo")
            assert bots.entry(WORKSPACE, moved["id"], "bot")["duty"] == "Track yields"
            bots.restore(WORKSPACE, by_field["resources"], "undo")
            assert bots.entry(WORKSPACE, moved["id"], "bot")["skills"] == []

    asyncio.run(scenario())


def test_bots_service_validation_sections_and_entry_deletion(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            assert "main thing" in WELCOME

            a = bots.make_bot(WORKSPACE, {"name": "Alpha", "model": "model"})["id"]
            b = bots.make_bot(WORKSPACE, {"name": "Beta", "model": "model", "duty": "Scan"})["id"]
            group = bots.make_group(WORKSPACE, [a, b])["id"]

            # checked validation error paths
            with pytest.raises(ContractError) as exc:
                bots.checked(WORKSPACE, a, {"notAField": 1})
            assert exc.value.code == "invalid_input"

            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"pinned": "yes"})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"skills": ["Bad_Slug"]})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"knowledge": ["/workspace/../secret"]})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"knowledge": ["/outside/file.md"]})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"experienceMode": "invalid"})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"experienceFolder": "/other"})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"notify": {"needsYou": True, "results": "bad", "phone": ""}})
            with pytest.raises(ContractError) as sec_exc:
                bots.checked(WORKSPACE, a, {"section": "Missing"})
            assert sec_exc.value.code == "not_found"
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, group, {"members": [a, a]})

            # Normalizes trailing slash on writable knowledge folder and rejects read-only / invalid folders
            rw_dir = tmp_path / "rw_exp"
            ro_dir = tmp_path / "ro_exp"
            rw_dir.mkdir()
            ro_dir.mkdir()
            service.files.bind(WORKSPACE, str(rw_dir), True)
            service.files.bind(WORKSPACE, str(ro_dir), False)
            folders = service.files.folders(WORKSPACE)
            rw_id = next(f["id"] for f in folders if f["path"] == str(rw_dir.resolve()))
            ro_id = next(f["id"] for f in folders if f["path"] == str(ro_dir.resolve()))
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"experienceFolder": "/workspace/"})
            with pytest.raises(ContractError):
                bots.checked(WORKSPACE, a, {"experienceFolder": f"/knowledge/{ro_id}"})
            normalized = bots.checked(WORKSPACE, a, {"experienceFolder": f"/knowledge/{rw_id}/"})
            assert normalized["experienceFolder"] == f"/knowledge/{rw_id}"
            with pytest.raises(ContractError):
                bots.edit(WORKSPACE, a, {"paused": True})

            # Section create, conflict, rename, delete
            bots.section(WORKSPACE, None, "Macro")
            with pytest.raises(ContractError) as dup_exc:
                bots.section(WORKSPACE, None, "Macro")
            assert dup_exc.value.code == "conflict"
            await bots.patch(WORKSPACE, a, {"section": "Macro"})
            assert bots.entry(WORKSPACE, a)["section"] == "Macro"
            bots.section(WORKSPACE, "Macro", "Rates")
            assert bots.entry(WORKSPACE, a)["section"] == "Rates"
            bots.section(WORKSPACE, "Rates", None)
            assert bots.entry(WORKSPACE, a)["section"] is None

            # Delete entry removes bot from group and marks former speaker in messages
            with service.store.transaction():
                bots.message(WORKSPACE, group, a, "Signing off")
            await bots.delete_entry(WORKSPACE, a)
            with pytest.raises(ContractError) as gone_exc:
                bots.entry(WORKSPACE, a)
            assert gone_exc.value.code == "not_found"
            assert bots.entry(WORKSPACE, group, "group")["members"] == [b]
            speakers = [
                row[0]
                for row in service.store.db.execute(
                    "SELECT speaker FROM bot_messages WHERE line=?", (group,)
                )
            ]
            assert speakers == ["former:Alpha"]

    asyncio.run(scenario())


def test_bots_service_messaging_context_and_routines_helpers(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bots = service.bots
            bots.sources = {
                "demo.alert": {
                    "name": "alert",
                    "description": "Demo trigger",
                    "params": {
                        "type": "object",
                        "properties": {"symbol": {"type": "string"}},
                        "required": ["symbol"],
                    },
                }
            }
            a = bots.make_bot(WORKSPACE, {"name": "Desk", "model": "model", "duty": "Brief"})["id"]
            b = bots.make_bot(WORKSPACE, {"name": "Desk Lead", "model": "model", "duty": "Lead"})["id"]
            group = bots.make_group(WORKSPACE, [a, b])["id"]

            # Longest name matched first in @mentions
            _, text, mentions, _, targets = bots.recipients(
                WORKSPACE, {"id": group, "text": "@Desk Lead please check"}
            )
            assert text == f"[[ref:{b}]] please check"
            assert mentions == [b] and targets == [b]

            # Invalid reply / unknown mentioned bot
            with pytest.raises(ContractError):
                bots.recipients(WORKSPACE, {"id": group, "text": "Hi", "reply": {"bot": "ghost", "text": "x"}})
            with pytest.raises(ContractError):
                bots.recipients(WORKSPACE, {"id": group, "text": "[[ref:ghost]] hello"})

            # System context & public group observations
            conv_id = bots.line(WORKSPACE, bots.entry(WORKSPACE, a), group)
            conv = service.store.conversation(conv_id, WORKSPACE)
            sys_ctx = bots.system_context(conv)
            assert "You are Desk." in sys_ctx
            assert "Group members (id, name, role):" in sys_ctx

            with service.store.transaction():
                bots.message(WORKSPACE, group, b, "Earlier observation")
                bots.message(WORKSPACE, group, None, "Current request")
            turn = service.store.new_turn(conv_id, WORKSPACE, "Current request")
            obs = bots.public_context(conv, turn)
            assert obs is not None and obs.name == "group_observations"
            assert "Earlier observation" in obs.content
            assert "Current request" not in obs.content

            # Event routine schema validation + directory lookup + paused test_routine rejection
            with pytest.raises(ContractError) as schema_exc:
                bots.save_routine(
                    WORKSPACE,
                    {
                        "botId": a,
                        "name": "Watch",
                        "instruction": "Act",
                        "when": "On alert",
                        "source": "demo.alert",
                        "params": {},
                    },
                )
            assert schema_exc.value.code == "invalid_input"

            routine_id = bots.save_routine(
                WORKSPACE,
                {
                    "botId": a,
                    "name": "Watch",
                    "instruction": "Act",
                    "when": "On alert",
                    "source": "demo.alert",
                    "params": {"symbol": "BTC"},
                },
            )["id"]
            assert bots.directory(WORKSPACE, id="demo.alert")["source"] == "demo.alert"
            assert bots.directory(WORKSPACE, id=routine_id)["id"] == routine_id
            assert bots.directory(WORKSPACE, id=a)["routines"][0]["id"] == routine_id

            await bots.patch(WORKSPACE, a, {"paused": True})
            with pytest.raises(ContractError) as paused_exc:
                bots.test_routine(WORKSPACE, routine_id)
            assert paused_exc.value.code == "conflict"

            # restore missing edit raises not_found
            with pytest.raises(ContractError) as missing_exc:
                bots.restore(WORKSPACE, "missing-call", "undo")
            assert missing_exc.value.code == "not_found"

    asyncio.run(scenario())
