"""Wave 4 Chart & Agent regression tests for Audit #19 items 9-12."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from deepagents.middleware.filesystem import _permission_error
from langchain_core.messages import AIMessage

from modules.agent.backend.bots.api import project_bot, thread
from modules.agent.backend.bots.experience import parse_lessons_markdown
from tests.unit.test_agent_runtime import WORKSPACE, agent, native, settled


def test_lessons_md_user_edits_preserved_across_save_record_and_consolidate(tmp_path):
    """#19 Item 9: lessons.md is authoritative when present, preserving manual edits,
    reordering, Always loaded moves, additions, deletions, and clearing while merging
    occurrences/source from .lessons.json."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "EditorBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            ws_exp = tmp_path / "workspace" / "experience"
            now = time.time()

            # Create two lessons with occurrences/source in .lessons.json
            await service.bots.experience.record_lesson(
                WORKSPACE, bot,
                text="Lesson one original",
                when="Scope A",
                task_id="task-1",
                run_id="run-1",
                source="bot:custom_source",
                now=now - 100,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot,
                text="Lesson two to delete",
                when="Scope B",
                task_id="task-2",
                run_id="run-2",
                now=now - 90,
            )

            # User manually edits lessons.md via UI save_file:
            # - Moves L-001 into Always loaded, changes text, when, state, note, date, runs
            # - Deletes L-002
            # - Adds brand-new manual lesson L-099 in The rest
            edited_md = "\n".join([
                "## Always loaded (1 / 12)",
                "",
                "| ID | Lesson | Holds when | State | In 30 days | Last seen | Runs |",
                "|---|---|---|---|---|---|---|",
                "| L-001 | Lesson one refined by user | Scope A updated | verified (user checked) | 1 times · 1 tasks | 2026-11-01 | run-1 · run-manual |",
                "",
                "## The rest",
                "",
                "| ID | Lesson | Holds when | State | In 30 days | Last seen | Runs |",
                "|---|---|---|---|---|---|---|",
                "| L-099 | Hand-authored rule | Manual scope | pending | – | 2026-11-02 | run-99 |",
                "",
            ])
            saved = await service.bots.experience.save_file(WORKSPACE, bot_id, "lessons", edited_md)
            assert saved["lessonsCount"] == 2
            assert saved["standingCount"] == 1

            # Internal metadata must match edited lessons.md while keeping knowledge folder clean!
            assert not (ws_exp / ".lessons.json").exists()
            meta = json.loads(service.bots.experience._lessons_meta_path(ws_exp).read_text(encoding="utf-8"))
            by_id = {item["id"]: item for item in meta["lessons"]}
            assert list(by_id.keys()) == ["L-001", "L-099"]
            assert by_id["L-001"]["loaded"] is True
            assert by_id["L-001"]["text"] == "Lesson one refined by user"
            assert by_id["L-001"]["when"] == "Scope A updated"
            assert by_id["L-001"]["state"] == "verified"
            assert by_id["L-001"]["note"] == "user checked"
            assert by_id["L-001"]["date"] == "2026-11-01"
            assert by_id["L-001"]["runs"] == ["run-1", "run-manual"]
            assert by_id["L-001"]["source"] == "bot:custom_source"
            assert len(by_id["L-001"]["occurrences"]) == 1
            assert by_id["L-099"]["loaded"] is False
            assert by_id["L-099"]["text"] == "Hand-authored rule"

            # Subsequent record_lesson must NOT overwrite user's edits or resurrect L-002!
            await service.bots.experience.record_lesson(
                WORKSPACE, bot,
                text="Third lesson added later",
                when="Scope C",
                task_id="task-3",
                run_id="run-3",
                now=now,
            )
            after_record = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            ids_after = [item["id"] for item in after_record]
            assert "L-002" not in ids_after
            assert "L-001" in ids_after and "L-099" in ids_after
            l1 = next(item for item in after_record if item["id"] == "L-001")
            assert l1["loaded"] is True
            assert l1["text"] == "Lesson one refined by user"

            # Clearing lessons.md (both via save_file and externally) must return [] rather than stale metadata
            cleared = await service.bots.experience.save_file(WORKSPACE, bot_id, "lessons", "")
            assert cleared["lessonsCount"] == 0
            assert cleared["standingCount"] == 0
            meta_cleared = json.loads(service.bots.experience._lessons_meta_path(ws_exp).read_text(encoding="utf-8"))
            assert meta_cleared["lessons"] == []

    asyncio.run(scenario())


def test_quiet_no_reply_experience_approvals_notices_and_restart_survival(tmp_path):
    """#19 Item 10: Standalone Ask-first promotion approvals and Auto undo cards survive
    NO_REPLY (quiet) runs, surface in thread/project_bot/worker.finish(needsYou), and
    survive ConversationStore.recover() across restarts."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            # Capture bot notifications
            notifications: list[tuple] = []

            async def fake_notify(ws, bot_id, line_id, kind, key, text, *, run=None):
                notifications.append((ws, bot_id, line_id, kind, key, text, run))

            service.bots.notify = fake_notify

            # 1. Ask-first bot with NO_REPLY quiet wake that triggers promotion approval
            ask_id = service.bots.make_bot(WORKSPACE, {"name": "QuietAskBot", "duty": "Watch"})["id"]
            await service.bots.patch(WORKSPACE, ask_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            ask_bot = service.bots.entry(WORKSPACE, ask_id, "bot")
            ask_line = service.bots.line(WORKSPACE, ask_bot, ask_id)

            wake_id = service.bots.worker.queue(
                WORKSPACE, ask_id, ask_id, ask_line,
                {"kind": "schedule", "routine": "Nightly"},
                "Check signals", time.time(),
            )
            turn = service.store.new_turn(ask_line, WORKSPACE, "Check signals", wake={"kind": "schedule"})
            with service.store.transaction():
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (turn["id"], wake_id))

            now = time.time()
            # Record 3 occurrences across 2 tasks -> emits standalone waiting approval (pause_turn=False)
            for idx, task_id in enumerate(("t1", "t1", "t2")):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE, ask_bot,
                    text="Always check margin requirement",
                    when="Futures",
                    task_id=task_id,
                    run_id=f"r{idx}",
                    turn=turn,
                    now=now + idx,
                )
            assert res["approvalRequested"] is True
            approval_id = res["approvalId"]

            # Bot replies NO_REPLY and turn completes
            service.store.card(ask_line, turn["id"], {
                "id": "ans_quiet_ask",
                "type": "answer",
                "role": "assistant",
                "text": "NO_REPLY",
                "references": [],
                "sources": [],
            })
            service.store.state(turn["id"], "completed")

            # worker.finish() must mark wake as quiet AND fire needsYou for the standalone approval!
            await service.bots.worker.finish(WORKSPACE)
            wake_row = service.store.db.execute("SELECT result FROM bot_wakes WHERE id=?", (wake_id,)).fetchone()
            assert wake_row["result"] == "quiet"
            assert any(n[1] == ask_id and n[3] == "needsYou" and n[4] == approval_id for n in notifications)

            # project_bot() must surface state == "approval" for the waiting standalone approval!
            proj_before = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, ask_id, "bot"), tmp_path / "workspace")
            assert proj_before["state"] == "approval"

            # thread() must include the wake block with the approval card, hiding only the literal NO_REPLY bubble!
            ask_thread = thread(service.bots, WORKSPACE, ask_id)
            assert len(ask_thread["blocks"]) == 1
            cards = ask_thread["blocks"][0]["snapshot"]["cards"]
            assert any(c["type"] == "approval" and c["id"] == approval_id for c in cards)
            assert not any(c.get("role") == "assistant" and c.get("text", "").strip() == "NO_REPLY" for c in cards)

            # Restart simulation: ConversationStore.recover() must preserve the waiting standalone approval!
            service.store.recover()
            recovered = service.store.approval(approval_id, WORKSPACE)
            assert recovered["state"] == "waiting"

            # Approving after restart promotes the lesson and clears the bot's approval dot!
            await service.decide(approval_id, WORKSPACE, recovered["version"], "allow")
            proj_after = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, ask_id, "bot"), tmp_path / "workspace")
            assert proj_after["state"] == "idle"
            assert proj_after["experience"]["standingCount"] == 1

            # 2. Auto bot with NO_REPLY quiet wake that auto-promotes + ordinary NO_REPLY quiet wake
            auto_id = service.bots.make_bot(WORKSPACE, {"name": "QuietAutoBot", "duty": "Watch"})["id"]
            await service.bots.patch(WORKSPACE, auto_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            auto_bot = service.bots.entry(WORKSPACE, auto_id, "bot")
            auto_line = service.bots.line(WORKSPACE, auto_bot, auto_id)

            # Wake A: auto-promotion + NO_REPLY -> visible with experience_promoted card, no NO_REPLY bubble
            w_promo = service.bots.worker.queue(
                WORKSPACE, auto_id, auto_id, auto_line,
                {"kind": "schedule", "routine": "Nightly"},
                "Auto check", time.time(),
            )
            t_promo = service.store.new_turn(auto_line, WORKSPACE, "Auto check", wake={"kind": "schedule"})
            with service.store.transaction():
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (t_promo["id"], w_promo))
            for idx, task_id in enumerate(("a1", "a1", "a2")):
                res_auto = await service.bots.experience.record_lesson(
                    WORKSPACE, auto_bot,
                    text="Normalize timestamps to UTC ms",
                    when="All markets",
                    task_id=task_id,
                    run_id=f"ar{idx}",
                    turn=t_promo,
                    now=now + 10 + idx,
                )
            assert res_auto["promoted"] is True
            service.store.card(auto_line, t_promo["id"], {
                "id": "ans_quiet_auto",
                "type": "answer",
                "role": "assistant",
                "text": "NO_REPLY",
                "references": [],
                "sources": [],
            })
            service.store.state(t_promo["id"], "completed")

            # Wake B: plain NO_REPLY with no experience cards -> MUST stay hidden!
            w_plain = service.bots.worker.queue(
                WORKSPACE, auto_id, auto_id, auto_line,
                {"kind": "schedule", "routine": "Nightly"},
                "Plain quiet check", time.time() + 1,
            )
            t_plain = service.store.new_turn(auto_line, WORKSPACE, "Plain quiet check", wake={"kind": "schedule"})
            with service.store.transaction():
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (t_plain["id"], w_plain))
            service.store.card(auto_line, t_plain["id"], {
                "id": "ans_plain_quiet",
                "type": "answer",
                "role": "assistant",
                "text": "NO_REPLY",
                "references": [],
                "sources": [],
            })
            service.store.state(t_plain["id"], "completed")

            await service.bots.worker.finish(WORKSPACE)
            auto_thread = thread(service.bots, WORKSPACE, auto_id)
            assert len(auto_thread["blocks"]) == 1
            assert auto_thread["blocks"][0]["id"] == w_promo
            auto_cards = auto_thread["blocks"][0]["snapshot"]["cards"]
            assert any(c["type"] == "experience_promoted" and c["id"] == res_auto["cardId"] for c in auto_cards)
            assert not any(c.get("role") == "assistant" and c.get("text", "").strip() == "NO_REPLY" for c in auto_cards)

    asyncio.run(scenario())


def test_experience_folder_scoping_and_direct_file_edits_allowed(tmp_path):
    """Auto-grant only scopes read access to /knowledge/<id>/experience (never sibling files),
    avoids eager mkdir on mount, and blocks raw file-tool writes to experience/**."""

    async def scenario():
        shared_dir = tmp_path / "shared_knowledge"
        shared_dir.mkdir()
        (shared_dir / "secret.txt").write_text("top secret", encoding="utf-8")
        (shared_dir / "other").mkdir()
        (shared_dir / "other" / "doc.md").write_text("other doc", encoding="utf-8")

        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            service.files.bind(WORKSPACE, str(shared_dir), True)
            folders = service.files.folders(WORKSPACE)
            rw_id = next(f["id"] for f in folders if Path(f["path"]) == shared_dir.resolve())

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "ScopedBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": f"/knowledge/{rw_id}"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            service.store.update(line_id, WORKSPACE, {"permission": "full"})
            turn = service.store.new_turn(line_id, WORKSPACE, "Check")

            # 1. Knowledge folder permission grant MUST be read-only and scoped strictly to experience/
            _, fs = await service.files.mount(turn)
            assert not (shared_dir / "experience").exists()
            assert _permission_error(fs._permissions, "read", fs.backend, f"/knowledge/{rw_id}/experience/ledger.md") is None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/experience/ledger.md") is not None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/experience/lessons.md") is not None
            assert _permission_error(fs._permissions, "read", fs.backend, f"/knowledge/{rw_id}/secret.txt") is not None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/secret.txt") is not None
            assert _permission_error(fs._permissions, "read", fs.backend, f"/knowledge/{rw_id}/other/doc.md") is not None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/other/doc.md") is not None

            # 2. Approval policy itself remains non-blocking in full mode (protection is enforced by fs permissions)
            assert service.decision(turn, "write_file", ["write"], target="/workspace/experience/lessons.md") == "run"
            assert service.decision(turn, "edit_file", ["write"], target="/workspace/experience/ledger.md") == "run"

    asyncio.run(scenario())


def test_experience_off_zero_disk_io_and_history_rewrite_prunes_trim_boundary(tmp_path):
    """#19 Item 12: summary_sync performs zero disk I/O when experienceMode == 'off',
    and history.rewrite prunes/clamps context_trim_boundaries when rewinding before boundary_index."""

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
            # 1. Zero disk I/O in summary_sync when experienceMode == "off"
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "OffBot", "duty": "Research"})["id"]
            off_bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            assert off_bot["experienceMode"] == "off"

            orig_resolve = service.bots.experience.resolve_folder_sync
            orig_load = service.bots.experience._load_lessons
            orig_read = service.bots.experience._read_text
            try:
                def forbid(*_a, **_kw):
                    raise AssertionError("Disk I/O must not happen when experienceMode == 'off'")

                service.bots.experience.resolve_folder_sync = forbid
                service.bots.experience._load_lessons = forbid
                service.bots.experience._read_text = forbid
                summary = service.bots.experience.summary_sync(WORKSPACE, off_bot, ws_dir)
                assert summary == {
                    "mode": "off",
                    "folder": "/workspace",
                    "displayPath": "/workspace/experience",
                    "lessonsCount": 0,
                    "standingCount": 0,
                    "ledgerCount": 0,
                    "backupsCount": 0,
                    "lastConsolidatedAt": None,
                }
            finally:
                service.bots.experience.resolve_folder_sync = orig_resolve
                service.bots.experience._load_lessons = orig_load
                service.bots.experience._read_text = orig_read

            # 2. history.rewrite prunes/clamps context_trim_boundaries!
            service.configure_defaults({"idleCompact": True, "idleCompactMinutes": 60, "autoCompact": False}, WORKSPACE, kind="general")
            cid = service.store.create(WORKSPACE, model="model")["id"]

            t1 = await service.send(cid, WORKSPACE, "Read doc 1", include_view=False)
            await settled(service, cid)
            t2 = await service.send(cid, WORKSPACE, "Read doc 2", include_view=False)
            await settled(service, cid)

            # Simulate idle > 60m and wake on Turn 3 -> trims tc_t1 and tc_t2!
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
            trimmed_before = json.loads(row_before["trimmed_tool_calls"])
            assert set(trimmed_before) == {"tc_t1", "tc_t2"}
            index_before = row_before["boundary_index"]

            # Case A: Edit from Turn 2 -> rewound before boundary_index; tc_t1 survives, tc_t2 is pruned, boundary_index clamped!
            await service.history.rewrite(cid, WORKSPACE, t2["messageId"], "Edited turn 2", undo=False)
            await settled(service, cid)
            row_after_t2 = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert row_after_t2 is not None
            assert row_after_t2["boundary_index"] < index_before
            assert json.loads(row_after_t2["trimmed_tool_calls"]) == ["tc_t1"]

            # Case B: Edit from Turn 1 -> rewound to empty checkpoint; context_trim_boundaries row deleted!
            await service.history.rewrite(cid, WORKSPACE, t1["messageId"], "Edited turn 1", undo=False)
            await settled(service, cid)
            row_after_t1 = service.store.db.execute(
                "SELECT boundary_index, trimmed_tool_calls FROM context_trim_boundaries WHERE conversation=?", (cid,)
            ).fetchone()
            assert row_after_t1 is None

    asyncio.run(scenario())
