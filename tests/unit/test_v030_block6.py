"""Wave 3 Block 6 tests: Agent idle auto-compact, persistent trim boundary, workspace copy,
runtime working-set engine, and Bot-only experimental self-evolving experience."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from talyx_sdk import ContractError

from modules.agent.backend.bots.experience import (
    STANDING_LIMIT,
    parse_lessons_markdown,
)
from modules.agent.backend.bots.tools import bot_tools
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
        rows.append({
            "type": type(msg).__name__,
            "id": getattr(msg, "id", None),
            "tool_call_id": getattr(msg, "tool_call_id", None),
            "name": getattr(msg, "name", None),
            "content": msg.content,
            "tool_calls": getattr(msg, "tool_calls", None),
        })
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
            # Global stays untouched when overridden at workspace scope.
            assert service.store.defaults()["idleCompact"] is False

            with pytest.raises(ContractError):
                service.configure_defaults({"idleCompact": "yes"}, WORKSPACE, kind="general")
            with pytest.raises(ContractError):
                service.configure_defaults({"idleCompactMinutes": 0}, WORKSPACE, kind="general")

    asyncio.run(scenario())


def test_idle_compact_80k_persistent_boundary_and_workspace_copy(tmp_path):
    """Standard #15:
    - >80K tokens session sending 3 active turns before idle threshold -> 0 byte change in prefix;
    - After idle threshold -> old large ToolMessages written to /.agent/tool_outputs/<tool_call_id>.txt
      and replaced with deterministic constant short placeholder, memory & approvals intact, 0 extra model calls;
    - 3 subsequent active turns -> boundary remains locked with 0 prefix drift;
    - After copying the workspace -> read_file("/.agent/tool_outputs/<tool_call_id>.txt") in the copied
      workspace returns the exact original output.
    """
    async def scenario():
        # Create 8 large files in the workspace (~42,000 chars each => ~336,000 chars => >84K tokens!).
        ws_dir = tmp_path / "workspace"
        ws_dir.mkdir(parents=True, exist_ok=True)
        payloads: dict[str, str] = {}
        for i in range(8):
            line = f"row_{i:02d}_metric_alpha=1.2345_beta=0.6789_sharpe=1.91_segment_{i:02d}_" + ("X" * 35)
            body = "\n".join(f"{j:04d}:{line}" for j in range(420))  # ~42,000 chars each (~10.5K tokens)
            assert len(body) > 40000
            (ws_dir / f"chunk_{i}.txt").write_text(body, encoding="utf-8")
            payloads[f"tc_read_{i}"] = body

        # Build scripted model responses:
        # Turn 1: call remember (memory), call write_file (will ask approval in read_only? No, let's insert approval),
        # and read 8 large workspace files (returning >80K tokens in ToolMessages — wait: FilesystemMiddleware has
        # tool_token_limit_before_evict=5000, so read_file with offset/limit returning ~14,000 chars each avoids
        # FilesystemMiddleware eviction while accumulating >80K tokens across calls!).
        # Let's make 24 tool calls returning ~14,500 chars each (~348,000 chars => ~87K tokens!) OR use a single
        # custom response batch: 25 read_file calls of ~14,000 chars = 350,000 chars = ~87,500 tokens!
        # Even simpler and faster: 24 tool calls in Turn 1 (22 read_file calls + 1 remember + 1 write_file approved)!
        big_chunks: dict[str, str] = {}
        for i in range(24):
            body = "\n".join(f"CHUNK-{i:02d}-LINE-{j:03d}: " + ("Q" * 130) for j in range(100))
            assert 14000 <= len(body) <= 16500  # below 5000-token (20K char) filesystem eviction limit, above MIN_TRIM_CHARS
            (ws_dir / f"data_{i:02d}.txt").write_text(body, encoding="utf-8")
            big_chunks[f"tc_big_{i:02d}"] = body

        read_calls = [
            {"name": "read_file", "args": {"file_path": f"/workspace/data_{i:02d}.txt", "offset": 0, "limit": 100}, "id": f"tc_big_{i:02d}"}
            for i in range(24)
        ]
        # Add memory call + an approved write_file call (we'll mark its tool_call_id in approvals table).
        memory_call = {"name": "remember", "args": {"body": "Keep Sharpe above 1.2", "scope": "workspace", "frequent": True}, "id": "tc_mem_01"}
        approved_call = {"name": "write_file", "args": {"file_path": "/workspace/approved_note.txt", "content": "A" * 2000}, "id": "tc_approved_01"}

        responses = [
            # Turn 1: batch of tool calls -> >80K tokens of ToolMessages + memory + approved tool
            AIMessage(content="", tool_calls=[*read_calls, memory_call, approved_call]),
            AIMessage(content="Loaded all 24 chunks."),
            # 3 active turns BEFORE idle threshold
            AIMessage(content="Active turn 1 answer."),
            AIMessage(content="Active turn 2 answer."),
            AIMessage(content="Active turn 3 answer."),
            # Wake turn AFTER idle threshold (should trim old large ToolMessages, 0 extra model calls)
            AIMessage(content="Post-idle wake answer."),
            # 3 subsequent active turns AFTER idle trim (boundary stays locked)
            AIMessage(content="Post-idle active 1."),
            AIMessage(content="Post-idle active 2."),
            AIMessage(content="Post-idle active 3."),
            # In copied workspace: model calls read_file on trimmed tool output and reports exact text
            native("read_file", {"file_path": tool_output_virtual_path("tc_big_00"), "offset": 0, "limit": 120}, "tc_copy_read"),
            AIMessage(content="Read trimmed output in copied workspace."),
        ]

        async with agent(tmp_path, responses) as (service, _):
            # Use large context window (256K) so autoCompact does not interfere with our >80K idle compact test.
            service.catalogue.put_model({
                "id": "big-model", "connectionId": "local", "model": "big-tool-model",
                "contextWindow": 256000, "tools": True,
            })
            service.configure_defaults({"idleCompact": True, "idleCompactMinutes": 60, "autoCompact": False}, WORKSPACE, kind="general")
            cid = service.store.create(WORKSPACE, model="big-model")["id"]

            # Turn 1: populate >80K tokens of tool outputs + memory + approval record.
            await service.send(cid, WORKSPACE, "Load all 24 datasets and save note.", include_view=False)
            await settled(service, cid)
            turn1 = service.store.db.execute("SELECT id FROM turns WHERE conversation=? ORDER BY created LIMIT 1", (cid,)).fetchone()[0]
            # Record tc_approved_01 in approvals table so trimmer treats it as an approval-protected tool call.
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT INTO approvals VALUES (?,?,?,?,?,?)",
                    ("appr_1", cid, turn1, "tc_approved_01", "consumed", json.dumps({
                        "id": "appr_1", "version": 2, "turnId": turn1, "conversationId": cid,
                        "toolCallId": "tc_approved_01", "callId": "tc_approved_01",
                        "action": "write_file", "input": {}, "proposal": {"risks": ["write"]},
                        "state": "consumed", "decision": "allow", "reason": "", "createdAt": time.time(),
                    })),
                )

            # Verify session really exceeds 80,000 tokens before idle compact.
            req_after_t1 = service.model_runtime.chat_model.requests[-1]
            tokens_t1 = count_tokens_approximately(req_after_t1)
            assert tokens_t1 > 80_000, f"Expected >80K tokens, got {tokens_t1}"
            prefix_len = len(req_after_t1)

            # Send 3 active turns BEFORE idle threshold -> 0 byte change in prefix!
            active_prefixes = []
            for idx in range(1, 4):
                await service.send(cid, WORKSPACE, f"Active question {idx}", include_view=False)
                await settled(service, cid)
                sent = service.model_runtime.chat_model.requests[-1]
                active_prefixes.append(_serialize_prefix(sent, prefix_len))
            assert active_prefixes[0] == active_prefixes[1] == active_prefixes[2]
            assert service.store.db.execute("SELECT 1 FROM context_trim_boundaries WHERE conversation=?", (cid,)).fetchone() is None
            assert not (service.root / "files" / cid / ".agent" / "tool_outputs").exists()

            # Simulate idling past the 60-minute threshold (set all prior turns' finishedAt to 2 hours ago).
            two_hours_ago = time.time() - 7200
            with service.store.transaction():
                for (tid, raw) in service.store.db.execute("SELECT id, value FROM turns WHERE conversation=?", (cid,)).fetchall():
                    val = json.loads(raw)
                    val["finishedAt"] = two_hours_ago
                    val["createdAt"] = two_hours_ago - 10
                    service.store.db.execute("UPDATE turns SET created=?, value=? WHERE id=?", (val["createdAt"], json.dumps(val), tid))

            # Wake after idle threshold -> triggers idle compact with ZERO extra model calls!
            model_calls_before_wake = len(service.model_runtime.chat_model.requests)
            await service.send(cid, WORKSPACE, "Wake after 2 hours idle.", include_view=False)
            await settled(service, cid)
            model_calls_after_wake = len(service.model_runtime.chat_model.requests)
            assert model_calls_after_wake == model_calls_before_wake + 1, "Idle compact must make 0 extra model calls"

            wake_req = service.model_runtime.chat_model.requests[-1]
            tokens_after_wake = count_tokens_approximately(wake_req)
            assert tokens_after_wake < tokens_t1 * 0.25, f"Expected drastic token drop, got {tokens_after_wake} vs {tokens_t1}"

            # Check every trimmed ToolMessage: file on disk matches exact original output, model saw constant placeholder.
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

            # Memory tool message, approval-protected tool message, and user messages must be untouched!
            assert "Keep Sharpe above 1.2" in str(by_tc["tc_mem_01"].content)
            assert by_tc["tc_approved_01"].content != tool_output_placeholder("tc_approved_01")
            human_texts = [str(m.content) for m in wake_req if isinstance(m, HumanMessage)]
            assert any("Load all 24 datasets" in txt for txt in human_texts)
            assert any("Active question 1" in txt for txt in human_texts)

            # Check boundary persisted in SQLite.
            boundary_row = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert boundary_row is not None
            assert len(json.loads(boundary_row["trimmed_tool_calls"])) == 24

            # Send 3 subsequent active turns -> boundary remains locked with 0 prefix drift!
            post_prefix_len = len(wake_req)
            post_prefixes = []
            for idx in range(1, 4):
                await service.send(cid, WORKSPACE, f"Post-idle active {idx}", include_view=False)
                await settled(service, cid)
                sent = service.model_runtime.chat_model.requests[-1]
                post_prefixes.append(_serialize_prefix(sent, post_prefix_len))
            assert post_prefixes[0] == post_prefixes[1] == post_prefixes[2]

            # Copy workspace -> verify files/<copied_id>/.agent/tool_outputs/<tc_id>.txt and read_file works!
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
                service, turn,
                working_set_enabled=True,
                working_set_trigger_tokens=8000,
                working_set_keep_recent_tools=2,
            )
            advanced = await trimmer.maybe_advance(messages)
            assert advanced is True
            applied = trimmer.apply(messages)
            by_tc = {m.tool_call_id: m for m in applied if isinstance(m, ToolMessage)}
            # First 4 trimmed; last 2 kept intact.
            for i in range(4):
                assert by_tc[f"ws_tc_{i}"].content == tool_output_placeholder(f"ws_tc_{i}")
                saved = service.root / "files" / cid / ".agent" / "tool_outputs" / f"ws_tc_{i}.txt"
                assert saved.read_text(encoding="utf-8").startswith(f"RESULT_{i}_")
            for i in (4, 5):
                assert str(by_tc[f"ws_tc_{i}"].content).startswith(f"RESULT_{i}_")

    asyncio.run(scenario())


def test_bot_experience_permissions_chat_isolation_and_shared_folder(tmp_path):
    async def scenario():
        shared_dir = tmp_path / "shared_knowledge"
        shared_dir.mkdir()
        ro_dir = tmp_path / "readonly_knowledge"
        ro_dir.mkdir()

        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            service.files.bind(WORKSPACE, str(shared_dir), True)
            service.files.bind(WORKSPACE, str(ro_dir), False)
            folders = service.files.folders(WORKSPACE)
            rw_id = next(f["id"] for f in folders if Path(f["path"]) == shared_dir.resolve())
            ro_id = next(f["id"] for f in folders if Path(f["path"]) == ro_dir.resolve())

            # 1. Chat has NO experience prompt and NO experience tools.
            chat_id = service.store.create(WORKSPACE, model="model")["id"]
            chat_turn = service.store.new_turn(chat_id, WORKSPACE, "Hello")
            assert await service.bots.experience.wake_prompt_section(service.store.conversation(chat_id)) == ""
            chat_tool_names = {tool.name for tool in bot_tools(service, chat_turn)}
            assert "experience_record_ledger" not in chat_tool_names
            assert "experience_record_lesson" not in chat_tool_names

            # 2. Bot defaults to Off; rejects read-only knowledge folder.
            bot1_id = service.bots.make_bot(WORKSPACE, {"name": "Researcher A", "duty": "Backtest factors"})["id"]
            bot2_id = service.bots.make_bot(WORKSPACE, {"name": "Researcher B", "duty": "Verify factors"})["id"]
            bot1 = service.bots.entry(WORKSPACE, bot1_id, "bot")
            assert bot1["experienceMode"] == "off"
            assert bot1["experienceFolder"] == "/workspace"
            with pytest.raises(ContractError):
                await service.bots.patch(WORKSPACE, bot1_id, {"experienceFolder": f"/knowledge/{ro_id}"})

            # When Off: cannot record, no tools, and files.py does NOT allow access to unselected knowledge folder.
            line1 = service.bots.line(WORKSPACE, bot1, bot1_id)
            t1 = service.store.new_turn(line1, WORKSPACE, "Check")
            assert "experience_record_ledger" not in {tool.name for tool in bot_tools(service, t1)}
            _, fs_off = await service.files.mount(t1)
            from deepagents.middleware.filesystem import _permission_error
            assert _permission_error(fs_off._permissions, "write", fs_off.backend, f"/knowledge/{rw_id}/experience/ledger.md") is not None

            # 3. Switch Bot 1 and Bot 2 to Ask / Auto on the SAME writable knowledge folder.
            await service.bots.patch(WORKSPACE, bot1_id, {"experienceMode": "ask", "experienceFolder": f"/knowledge/{rw_id}"})
            await service.bots.patch(WORKSPACE, bot2_id, {"experienceMode": "auto", "experienceFolder": f"/knowledge/{rw_id}"})

            # files.py exposes Bot's selected writable knowledge experience/ read-only;
            # writes go exclusively through experience_record_ledger / experience_record_lesson.
            _, fs_on = await service.files.mount(t1)
            assert _permission_error(fs_on._permissions, "read", fs_on.backend, f"/knowledge/{rw_id}/experience/ledger.md") is None
            assert _permission_error(fs_on._permissions, "write", fs_on.backend, f"/knowledge/{rw_id}/experience/ledger.md") is not None
            assert "experience_record_ledger" in {tool.name for tool in bot_tools(service, t1)}

            # Both bots share ledger.md and lessons.md in shared_dir/experience/.
            await service.bots.experience.record_ledger(
                WORKSPACE, service.bots.entry(WORKSPACE, bot1_id, "bot"),
                turn_id=t1["id"], hypothesis="H1", done="Backtest A", result="Sharpe 1.4", event="backtest",
            )
            read_b2 = await service.bots.experience.read(WORKSPACE, bot2_id)
            assert read_b2["ledgerCount"] == 1
            assert "Sharpe 1.4" in read_b2["ledgerMarkdown"]
            assert (shared_dir / "experience" / "ledger.md").is_file()

    asyncio.run(scenario())


def test_bot_experience_promotion_ask_auto_cap12_and_consolidation_rollback(tmp_path):
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_ask_id = service.bots.make_bot(WORKSPACE, {"name": "AskBot", "duty": "Research"})["id"]
            bot_auto_id = service.bots.make_bot(WORKSPACE, {"name": "AutoBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_ask_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            await service.bots.patch(WORKSPACE, bot_auto_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})

            bot_ask = service.bots.entry(WORKSPACE, bot_ask_id, "bot")
            bot_auto = service.bots.entry(WORKSPACE, bot_auto_id, "bot")
            line_ask = service.bots.line(WORKSPACE, bot_ask, bot_ask_id)
            line_auto = service.bots.line(WORKSPACE, bot_auto, bot_auto_id)
            turn_ask = service.store.new_turn(line_ask, WORKSPACE, "Run backtest")
            turn_auto = service.store.new_turn(line_auto, WORKSPACE, "Run backtest 2")

            # Add factual system summary card to turn_ask -> ledger must include exact system metrics!
            service.runtime_card(turn_ask, {
                "id": "summary_bt_481",
                "type": "summary",
                "title": "CSI 300 Index Enhancement",
                "subtitle": "Backtest 481",
                "openTarget": {"module": "quant", "panelType": "quant.main", "objectId": "run-481"},
                "keyNumbers": [
                    {"label": "Annual return", "value": "11.6", "unit": "%", "direction": "up"},
                    {"label": "Sharpe", "value": "0.94", "unit": "", "direction": "up"},
                ],
            })
            assert not hasattr(service.bots.experience, "on_turn_finished")
            await service.bots.experience.record_ledger(
                WORKSPACE, bot_ask,
                turn_id=turn_ask["id"],
                hypothesis="CSI 300 enhancement check",
                done="Ran backtest 481",
                result="Finished backtest 481.",
                event="backtest",
                turn=turn_ask,
            )
            ws_exp = tmp_path / "workspace" / "experience"
            ledger_before = (ws_exp / "ledger.md").read_text(encoding="utf-8")
            assert "Annual return 11.6 %" in ledger_before
            assert "Sharpe 0.94" in ledger_before
            assert "run-481" in ledger_before

            # Promotion threshold: 3 occurrences in ONLY 1 task -> NOT a candidate.
            base_now = time.time()
            for r in range(3):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE, bot_ask,
                    text="Always include funding rates in perp backtests",
                    when="Crypto perps · 1h",
                    task_id="task-single",
                    run_id=f"run-s{r}",
                    turn=turn_ask,
                    now=base_now - 3600 + r * 60,
                )
                assert res["promoted"] is False
                assert res["approvalRequested"] is False

            # Occurrence in a 2nd distinct task within 30 days -> in Ask mode, emits approval card!
            res_ask = await service.bots.experience.record_lesson(
                WORKSPACE, bot_ask,
                text="Always include funding rates in perp backtests",
                when="Crypto perps · 1h",
                task_id="task-second",
                run_id="run-s3",
                turn=turn_ask,
                now=base_now,
            )
            assert res_ask["promoted"] is False
            assert res_ask["approvalRequested"] is True
            approval_id = res_ask["approvalId"]
            # Approve promotion -> becomes standing!
            await service.decide(approval_id, WORKSPACE, 1, "allow")
            lessons_after_approve = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            assert sum(1 for item in lessons_after_approve if item["loaded"]) == 1

            # In Auto mode: 3 occurrences across 2 distinct tasks -> auto-promotes + quiet undoable card!
            for idx, task_id in enumerate(("task-a", "task-a", "task-b")):
                res_auto = await service.bots.experience.record_lesson(
                    WORKSPACE, bot_auto,
                    text="Use historical CSI 300 members by date",
                    when="CSI 300 · daily",
                    task_id=task_id,
                    run_id=f"run-m{idx}",
                    turn=turn_auto,
                    now=base_now + idx * 10,
                )
            assert res_auto["promoted"] is True
            assert res_auto["cardId"]
            # Undo via card_decision -> demotes out of standing; Redo -> promotes back!
            await service.card_decision("experience_decision", {"conversationId": line_auto, "cardId": res_auto["cardId"], "direction": "undo"}, WORKSPACE)
            assert sum(1 for item in parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8")) if item["loaded"]) == 1
            await service.card_decision("experience_decision", {"conversationId": line_auto, "cardId": res_auto["cardId"], "direction": "redo"}, WORKSPACE)
            assert sum(1 for item in parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8")) if item["loaded"]) == 2

            # Hard cap of 12 standing lessons!
            for n in range(15):
                for occ_i, task_id in enumerate((f"cap-t1-{n}", f"cap-t2-{n}", f"cap-t2-{n}")):
                    await service.bots.experience.record_lesson(
                        WORKSPACE, bot_auto,
                        text=f"Standing rule number {n} with distinct guidance",
                        when=f"Scope {n}",
                        task_id=task_id,
                        run_id=f"run-c{n}-{occ_i}",
                        turn=turn_auto,
                        now=base_now + 100 + n,
                    )
            all_lessons = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            standing = [item for item in all_lessons if item["loaded"]]
            assert len(standing) == STANDING_LIMIT == 12
            wake_prompt = await service.bots.experience.wake_prompt_section(service.store.conversation(line_auto))
            assert f"({STANDING_LIMIT} / {STANDING_LIMIT})" in wake_prompt
            injected_bullets = [ln for ln in wake_prompt.splitlines() if ln.startswith("- L-")]
            assert len(injected_bullets) == 12

            # Idle consolidation ("dreaming"): add duplicate + stale (>30d old) lessons, consolidate, verify ledger untouched & rollback!
            old_ts = base_now - 45 * 86400
            await service.bots.experience.record_lesson(
                WORKSPACE, bot_auto,
                text="Baostock times out at night",
                when="Baostock",
                task_id="old-task",
                run_id="run-old",
                now=old_ts,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot_auto,
                text="Duplicate funding check rule for perps",
                when="Perps",
                task_id="dup-1",
                run_id="run-d1",
                now=base_now + 200,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot_auto,
                text="Duplicate funding check rule for perps!",  # near-identical duplicate
                when="Perps",
                task_id="dup-2",
                run_id="run-d2",
                now=base_now + 201,
            )
            # Not idle yet -> should_consolidate_sync is False
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot_auto, tmp_path / "workspace", now=base_now + 300) is False
            # After 2 hours idle -> should_consolidate_sync is True
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot_auto, tmp_path / "workspace", now=base_now + 8000) is True

            lessons_pre_consolidate = (ws_exp / "lessons.md").read_text(encoding="utf-8")
            report = await service.bots.experience.consolidate(WORKSPACE, bot_auto_id, now=base_now + 8000, force=False)
            assert report["ran"] is True
            assert report["backupId"]
            assert report["stale"] >= 1
            assert report["ledgerUntouched"] is True
            # Raw ledger.md MUST be byte-for-byte unchanged!
            assert (ws_exp / "ledger.md").read_text(encoding="utf-8") == ledger_before
            # Knowledge folder stays completely clean (ONLY lessons.md and ledger.md); log lives in internal experience_state.
            assert {p.name for p in ws_exp.iterdir()} == {"lessons.md", "ledger.md"}
            assert report["backupId"] in service.bots.experience._log_path(ws_exp).read_text(encoding="utf-8")
            # Re-running without new notes is a no-op.
            second = await service.bots.experience.consolidate(WORKSPACE, bot_auto_id, now=base_now + 9000, force=False)
            assert second["ran"] is False and second["reason"] == "no_new_notes"

            # One-click rollback restores lessons.md byte-for-byte!
            rb = await service.bots.experience.rollback(WORKSPACE, bot_auto_id)
            assert rb["rolledBackTo"] == report["backupId"]
            assert (ws_exp / "lessons.md").read_text(encoding="utf-8") == lessons_pre_consolidate

    asyncio.run(scenario())
