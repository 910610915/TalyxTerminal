"""Agent context trimming, idle auto-compact, persistent trim boundaries,
working-set cutoffs, and history rewrite pruning tests."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from talyx_sdk import ContractError

from modules.agent.backend.trimming import (
    ContextTrimmer,
    tool_output_placeholder,
    tool_output_virtual_path,
)
from tests.unit.test_agent_runtime import WORKSPACE, agent, native, settled

COPY = "c6" * 16


def _serialize_prefix(messages, count: int) -> bytes:
    """Stable byte representation of the first ``count`` messages sent to the model."""
    rows = []
    for msg in messages[:count]:
        rows.append(
            {
                "type": type(msg).__name__,
                "id": getattr(msg, "id", None),
                "tool_call_id": getattr(msg, "tool_call_id", None),
                "name": getattr(msg, "name", None),
                "content": msg.content,
                "tool_calls": getattr(msg, "tool_calls", None),
            }
        )
    return json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def test_idle_compact_defaults_and_validation(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            defaults = service.store.defaults(WORKSPACE)
            assert defaults["autoCompact"] is True
            assert defaults["compactAt"] == 80
            assert defaults["idleCompact"] is False
            assert defaults["idleCompactMinutes"] == 60

            updated = service.configure_defaults({"idleCompact": True, "idleCompactMinutes": 120}, WORKSPACE, kind="general")
            assert updated["idleCompact"] is True
            assert updated["idleCompactMinutes"] == 120
            assert service.store.defaults()["idleCompact"] is False

            with pytest.raises(ContractError):
                service.configure_defaults({"idleCompact": "yes"}, WORKSPACE, kind="general")
            with pytest.raises(ContractError):
                service.configure_defaults({"idleCompactMinutes": 0}, WORKSPACE, kind="general")

    asyncio.run(scenario())


def test_idle_compact_80k_persistent_boundary_and_workspace_copy(tmp_path):
    """Idle compaction trims >80K tool outputs after idle threshold with 0 extra model calls,
    keeps memory & approvals intact, locks the boundary across active turns, and preserves files on workspace copy."""

    async def scenario():
        ws_dir = tmp_path / "workspace"
        ws_dir.mkdir(parents=True, exist_ok=True)
        for i in range(24):
            body = "\n".join(f"CHUNK-{i:02d}-LINE-{j:03d}: " + ("Q" * 130) for j in range(100))
            assert 14000 <= len(body) <= 16500
            (ws_dir / f"data_{i:02d}.txt").write_text(body, encoding="utf-8")

        read_calls = [
            {"name": "read_file", "args": {"file_path": f"/workspace/data_{i:02d}.txt", "offset": 0, "limit": 100}, "id": f"tc_big_{i:02d}"}
            for i in range(24)
        ]
        memory_call = {"name": "remember", "args": {"body": "Keep Sharpe above 1.2", "scope": "workspace", "frequent": True}, "id": "tc_mem_01"}
        approved_call = {"name": "write_file", "args": {"file_path": "/workspace/approved_note.txt", "content": "A" * 2000}, "id": "tc_approved_01"}

        responses = [
            AIMessage(content="", tool_calls=[*read_calls, memory_call, approved_call]),
            AIMessage(content="Loaded all 24 chunks."),
            AIMessage(content="Active turn 1 answer."),
            AIMessage(content="Active turn 2 answer."),
            AIMessage(content="Active turn 3 answer."),
            AIMessage(content="Post-idle wake answer."),
            AIMessage(content="Post-idle active 1."),
            AIMessage(content="Post-idle active 2."),
            AIMessage(content="Post-idle active 3."),
            native("read_file", {"file_path": tool_output_virtual_path("tc_big_00"), "offset": 0, "limit": 120}, "tc_copy_read"),
            AIMessage(content="Read trimmed output in copied workspace."),
        ]

        async with agent(tmp_path, responses) as (service, _):
            service.catalogue.put_model(
                {
                    "id": "big-model",
                    "connectionId": "local",
                    "model": "big-tool-model",
                    "contextWindow": 256000,
                    "tools": True,
                }
            )
            service.configure_defaults({"idleCompact": True, "idleCompactMinutes": 60, "autoCompact": False}, WORKSPACE, kind="general")
            cid = service.store.create(WORKSPACE, model="big-model")["id"]

            await service.send(cid, WORKSPACE, "Load all 24 datasets and save note.", include_view=False)
            await settled(service, cid)
            turn1 = service.store.db.execute("SELECT id FROM turns WHERE conversation=? ORDER BY created LIMIT 1", (cid,)).fetchone()[0]
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT INTO approvals VALUES (?,?,?,?,?,?)",
                    (
                        "appr_1",
                        cid,
                        turn1,
                        "tc_approved_01",
                        "consumed",
                        json.dumps(
                            {
                                "id": "appr_1",
                                "version": 2,
                                "turnId": turn1,
                                "conversationId": cid,
                                "toolCallId": "tc_approved_01",
                                "callId": "tc_approved_01",
                                "action": "write_file",
                                "input": {},
                                "proposal": {"risks": ["write"]},
                                "state": "consumed",
                                "decision": "allow",
                                "reason": "",
                                "createdAt": time.time(),
                            }
                        ),
                    ),
                )

            req_after_t1 = service.model_runtime.chat_model.requests[-1]
            tokens_t1 = count_tokens_approximately(req_after_t1)
            assert tokens_t1 > 80_000, f"Expected >80K tokens, got {tokens_t1}"
            prefix_len = len(req_after_t1)

            active_prefixes = []
            for idx in range(1, 4):
                await service.send(cid, WORKSPACE, f"Active question {idx}", include_view=False)
                await settled(service, cid)
                sent = service.model_runtime.chat_model.requests[-1]
                active_prefixes.append(_serialize_prefix(sent, prefix_len))
            assert active_prefixes[0] == active_prefixes[1] == active_prefixes[2]
            assert service.store.db.execute("SELECT 1 FROM context_trim_boundaries WHERE conversation=?", (cid,)).fetchone() is None
            assert not (service.root / "files" / cid / ".agent" / "tool_outputs").exists()

            two_hours_ago = time.time() - 7200
            with service.store.transaction():
                for (tid, raw) in service.store.db.execute("SELECT id, value FROM turns WHERE conversation=?", (cid,)).fetchall():
                    val = json.loads(raw)
                    val["finishedAt"] = two_hours_ago
                    val["createdAt"] = two_hours_ago - 10
                    service.store.db.execute("UPDATE turns SET created=?, value=? WHERE id=?", (val["createdAt"], json.dumps(val), tid))

            model_calls_before_wake = len(service.model_runtime.chat_model.requests)
            await service.send(cid, WORKSPACE, "Wake after 2 hours idle.", include_view=False)
            await settled(service, cid)
            model_calls_after_wake = len(service.model_runtime.chat_model.requests)
            assert model_calls_after_wake == model_calls_before_wake + 1

            wake_req = service.model_runtime.chat_model.requests[-1]
            tokens_after_wake = count_tokens_approximately(wake_req)
            assert tokens_after_wake < tokens_t1 * 0.25

            by_tc = {m.tool_call_id: m for m in wake_req if isinstance(m, ToolMessage)}
            for i in range(24):
                tc_id = f"tc_big_{i:02d}"
                assert by_tc[tc_id].content == tool_output_placeholder(tc_id)
                assert f'read_file("/.agent/tool_outputs/{tc_id}.txt")' in by_tc[tc_id].content
                saved_file = service.root / "files" / cid / ".agent" / "tool_outputs" / f"{tc_id}.txt"
                assert saved_file.is_file()
                saved_text = saved_file.read_text(encoding="utf-8")
                assert f"CHUNK-{i:02d}-LINE-000:" in saved_text
                assert f"CHUNK-{i:02d}-LINE-099:" in saved_text

            assert "Keep Sharpe above 1.2" in str(by_tc["tc_mem_01"].content)
            assert by_tc["tc_approved_01"].content != tool_output_placeholder("tc_approved_01")
            human_texts = [str(m.content) for m in wake_req if isinstance(m, HumanMessage)]
            assert any("Load all 24 datasets" in txt for txt in human_texts)
            assert any("Active question 1" in txt for txt in human_texts)

            boundary_row = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert boundary_row is not None
            assert len(json.loads(boundary_row["trimmed_tool_calls"])) == 24

            post_prefix_len = len(wake_req)
            post_prefixes = []
            for idx in range(1, 4):
                await service.send(cid, WORKSPACE, f"Post-idle active {idx}", include_view=False)
                await settled(service, cid)
                sent = service.model_runtime.chat_model.requests[-1]
                post_prefixes.append(_serialize_prefix(sent, post_prefix_len))
            assert post_prefixes[0] == post_prefixes[1] == post_prefixes[2]

            await service.copy_workspace(WORKSPACE, COPY)
            [copied_conv] = service.store.list(COPY)["items"]
            copied_cid = copied_conv["id"]
            assert copied_cid != cid

            copied_file = service.root / "files" / copied_cid / ".agent" / "tool_outputs" / "tc_big_00.txt"
            original_file = service.root / "files" / cid / ".agent" / "tool_outputs" / "tc_big_00.txt"
            assert copied_file.is_file()
            assert copied_file.read_text(encoding="utf-8") == original_file.read_text(encoding="utf-8")

            await service.send(copied_cid, COPY, "Read back trimmed tool output tc_big_00.", include_view=False)
            async with asyncio.timeout(30):
                while copied_cid in service.runners:
                    await asyncio.sleep(0.02)
            copy_req = service.model_runtime.chat_model.requests[-1]
            copy_read_msg = next(m for m in copy_req if isinstance(m, ToolMessage) and m.tool_call_id == "tc_copy_read")
            assert "CHUNK-00-LINE-000:" in str(copy_read_msg.content)
            assert "CHUNK-00-LINE-099:" in str(copy_read_msg.content)

    asyncio.run(scenario())


def test_runtime_working_set_uses_shared_trimming_core(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "Tune params")
            messages = [HumanMessage(content="Tune params", id=turn["messageId"])]
            for i in range(6):
                tc_id = f"ws_tc_{i}"
                messages.append(AIMessage(content="", tool_calls=[{"name": "run_python", "args": {}, "id": tc_id}]))
                messages.append(ToolMessage(content=f"RESULT_{i}_" + ("Z" * 16000), tool_call_id=tc_id, name="run_python"))

            trimmer = ContextTrimmer(
                service,
                turn,
                working_set_enabled=True,
                working_set_trigger_tokens=8000,
                working_set_keep_recent_tools=2,
            )
            advanced = await trimmer.maybe_advance(messages)
            assert advanced is True
            applied = trimmer.apply(messages)
            by_tc = {m.tool_call_id: m for m in applied if isinstance(m, ToolMessage)}
            for i in range(4):
                assert by_tc[f"ws_tc_{i}"].content == tool_output_placeholder(f"ws_tc_{i}")
                saved = service.root / "files" / cid / ".agent" / "tool_outputs" / f"ws_tc_{i}.txt"
                assert saved.read_text(encoding="utf-8").startswith(f"RESULT_{i}_")
            for i in (4, 5):
                assert str(by_tc[f"ws_tc_{i}"].content).startswith(f"RESULT_{i}_")

    asyncio.run(scenario())


def test_trimming_post_compaction_fork_and_parallel_working_set_cutoff(tmp_path):
    """_clamped_trim_boundary resolves shifted post-compaction boundary by boundary_message_id and filters
    surviving ToolMessage IDs; _working_set_cutoff never trims unread parallel ToolMessages after latest AIMessage."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            conv = service.store.create(WORKSPACE, kind="chat", title="trim-compact", model="m1")
            cid = conv["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "test")

            trimmer = ContextTrimmer(
                service,
                turn,
                working_set_enabled=True,
                working_set_keep_recent_tools=2,
                min_chars=50,
            )
            parallel_msgs = [
                HumanMessage(content="Run 5 tools", id="h1"),
                AIMessage(
                    content="",
                    id="ai-latest",
                    tool_calls=[{"id": f"tc-{i}", "name": "read_file", "args": {}} for i in range(5)],
                ),
                *(ToolMessage(content="X" * 200, tool_call_id=f"tc-{i}", name="read_file", id=f"tm-{i}") for i in range(5)),
            ]
            assert trimmer._working_set_cutoff(parallel_msgs) <= 1

            after_reply = [*parallel_msgs, AIMessage(content="Read all 5.", id="ai-after")]
            assert trimmer._working_set_cutoff(after_reply) == 5

            service.store.db.execute(
                "INSERT OR REPLACE INTO context_trim_boundaries VALUES (?,?,?,?,?,?)",
                (cid, 12, "tm-1", json.dumps(["tc-dropped", "tc-1", "tc-2"]), turn["id"], time.time()),
            )
            service.store.db.commit()

            compacted_msgs = [
                HumanMessage(content="[Summary of earlier turns]", id="summary-0"),
                ToolMessage(content="trimmed", tool_call_id="tc-1", name="read_file", id="tm-1"),
                AIMessage(content="next", id="ai-2"),
                ToolMessage(content="live", tool_call_id="tc-2", name="read_file", id="tm-2"),
            ]

            async def _fake_thread_msgs(_thread):
                return compacted_msgs

            service.history._thread_messages = _fake_thread_msgs
            clamped = await service.history._clamped_trim_boundary(cid, "branch-1")
            assert clamped is not None
            idx, msg_id, trimmed_json, _, _ = clamped
            assert idx == 2
            assert msg_id == "tm-1"
            assert json.loads(trimmed_json) == ["tc-1"]

            service.history._thread_messages = lambda _t: asyncio.sleep(
                0,
                result=[
                    HumanMessage(content="Summary only", id="summary-only"),
                    AIMessage(content="Fresh turn", id="ai-fresh"),
                ],
            )
            assert await service.history._clamped_trim_boundary(cid, "branch-2") is None

    asyncio.run(scenario())


def test_history_rewrite_prunes_and_clamps_trim_boundary(tmp_path):
    """history.rewrite prunes/clamps context_trim_boundaries when rewinding before boundary_index."""

    async def scenario():
        ws_dir = tmp_path / "workspace"
        ws_dir.mkdir(parents=True, exist_ok=True)
        for idx in (1, 2):
            body = "\n".join(f"TURN{idx}-LINE-{j:03d}: " + ("Z" * 120) for j in range(30))
            (ws_dir / f"doc_{idx}.txt").write_text(body, encoding="utf-8")

        responses = [
            native("read_file", {"file_path": "/workspace/doc_1.txt", "offset": 0, "limit": 50}, "tc_t1"),
            AIMessage(content="Turn 1 done."),
            native("read_file", {"file_path": "/workspace/doc_2.txt", "offset": 0, "limit": 50}, "tc_t2"),
            AIMessage(content="Turn 2 done."),
            AIMessage(content="Turn 3 post-idle wake."),
            AIMessage(content="Rewritten turn 2."),
            AIMessage(content="Rewritten turn 1."),
        ]

        async with agent(tmp_path, responses) as (service, _):
            service.configure_defaults({"idleCompact": True, "idleCompactMinutes": 60, "autoCompact": False}, WORKSPACE, kind="general")
            cid = service.store.create(WORKSPACE, model="model")["id"]

            t1 = await service.send(cid, WORKSPACE, "Read doc 1", include_view=False)
            await settled(service, cid)
            t2 = await service.send(cid, WORKSPACE, "Read doc 2", include_view=False)
            await settled(service, cid)

            two_hours_ago = time.time() - 7200
            with service.store.transaction():
                for (tid, raw) in service.store.db.execute("SELECT id, value FROM turns WHERE conversation=?", (cid,)).fetchall():
                    val = json.loads(raw)
                    val["finishedAt"] = two_hours_ago
                    val["createdAt"] = two_hours_ago - 10
                    service.store.db.execute("UPDATE turns SET created=?, value=? WHERE id=?", (val["createdAt"], json.dumps(val), tid))

            await service.send(cid, WORKSPACE, "Wake after idle", include_view=False)
            await settled(service, cid)

            row_before = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert row_before is not None
            assert set(json.loads(row_before["trimmed_tool_calls"])) == {"tc_t1", "tc_t2"}
            index_before = row_before["boundary_index"]

            await service.history.rewrite(cid, WORKSPACE, t2["messageId"], "Edited turn 2", undo=False)
            await settled(service, cid)
            row_after_t2 = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert row_after_t2 is not None
            assert row_after_t2["boundary_index"] < index_before
            assert json.loads(row_after_t2["trimmed_tool_calls"]) == ["tc_t1"]

            await service.history.rewrite(cid, WORKSPACE, t1["messageId"], "Edited turn 1", undo=False)
            await settled(service, cid)
            row_after_t1 = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert row_after_t1 is None

    asyncio.run(scenario())
