"""v0.3.0 Rework Block B Part 2 — Agent Bot Experience Self-Evolution & P1-13/P1-14 tests."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.bots.experience import (
    CONSOLIDATION_IDLE_SECONDS,
    CONSOLIDATION_MIN_NEW_RECORDS,
    STANDING_LIMIT,
    parse_lessons_markdown,
)
from tests.unit.test_agent_runtime import WORKSPACE, agent, settled

ROOT = Path(__file__).resolve().parents[2]


def test_clean_knowledge_folder_only_two_markdown_files_and_external_edits(tmp_path):
    """Knowledge folder contains ONLY lessons.md and ledger.md; internal state/backups/logs
    live in Agent's private experience_state directory, and manual external edits or deletions
    of lessons.md are always the single source of truth."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "CleanBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Backtest")
            ws_exp = tmp_path / "workspace" / "experience"
            now = time.time()

            # Write both ledger and lessons + run consolidation + rollback
            await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H", done="Run", result="Sharpe 1.2", turn=turn, now=now,
            )
            for i in range(5):
                # Make the first lesson older than 30 days so consolidation performs a real stale transition.
                lesson_ts = (now - 40 * 86400) if i == 0 else (now + i)
                await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text=f"Rule {i}", when="FX", task_id=f"t-{i}", run_id=f"r-{i}", turn=turn, now=lesson_ts,
                )
            report = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=now + 8000, force=False)
            assert report["ran"] is True
            await service.bots.experience.rollback(WORKSPACE, bot_id)

            # Knowledge folder MUST contain ONLY plain Markdown files (lessons.md and ledger.md)
            assert {p.name for p in ws_exp.iterdir()} == {"lessons.md", "ledger.md"}
            assert not (ws_exp / ".lessons.json").exists()
            assert not (ws_exp / ".state.json").exists()
            assert not (ws_exp / ".backups").exists()
            assert not (ws_exp / "consolidation.log.md").exists()

            # Internal state/backups/log live inside service.root / "experience_state"
            state_dir = service.bots.experience._state_dir(ws_exp)
            assert state_dir.is_relative_to(service.root / "experience_state")
            assert (state_dir / "lessons_meta.json").is_file()
            assert (state_dir / "state.json").is_file()
            assert (state_dir / "consolidation.log.md").is_file()
            assert (state_dir / "backups").is_dir()

            # External deletion of lessons.md -> returns [] (never resurrects from internal metadata)
            (ws_exp / "lessons.md").unlink()
            read_after_delete = await service.bots.experience.read(WORKSPACE, bot_id)
            assert read_after_delete["lessonsCount"] == 0
            assert read_after_delete["lessons"] == []

            # files.py no longer blocks direct edits to lessons.md/ledger.md
            import modules.agent.backend.files as files_mod
            assert not hasattr(files_mod, "PROTECTED_EXPERIENCE_FILES")
            assert not hasattr(files_mod, "is_protected_experience_path")

    asyncio.run(scenario())


def test_natural_trigger_no_mechanical_hook_quiet_tail_cards_and_contradicted_demote(tmp_path):
    """Routine chat writes nothing (on_turn_finished deleted); natural record_ledger/record_lesson
    emit quiet experience_note tail cards; contradicted/superseded lessons demote out of standing."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="BTC is at $95,000.")]) as (service, _):
            assert not hasattr(service.bots.experience, "on_turn_finished")
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "NaturalBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)

            # Routine chat writes nothing to experience folder
            await service.send(line_id, WORKSPACE, "What is BTC price?", include_view=False)
            await settled(service, line_id)
            ws_exp = tmp_path / "workspace" / "experience"
            assert not (ws_exp / "ledger.md").exists()
            assert not (ws_exp / "lessons.md").exists()

            # Natural ledger & pending lesson emit quiet experience_note tail cards
            turn = service.store.new_turn(line_id, WORKSPACE, "Compare momentum variants")
            led = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="20d beats 5d",
                done="Compared 20d vs 5d", result="20d Sharpe 1.5 vs 0.8", turn=turn,
            )
            assert led["appended"] is True
            assert led.get("cardId")
            les = await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Avoid 5m noise on daily trend filters",
                when="Crypto trend", task_id="task-1", run_id="run-1", turn=turn,
            )
            assert les.get("cardId")
            cards = [
                json.loads(r[0])
                for r in service.store.db.execute("SELECT value FROM cards WHERE turn_id=?", (turn["id"],))
            ]
            note_cards = [c for c in cards if c["type"] == "experience_note"]
            assert {c["file"] for c in note_cards} == {"ledger", "lessons"}

            # Promote lesson to standing, then contradict it -> automatically demotes from standing!
            lid = les["lesson"]["id"]
            await service.bots.experience.set_standing(WORKSPACE, bot_id, lid, loaded=True)
            assert any(x["id"] == lid and x["loaded"] for x in parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8")))
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Avoid 5m noise on daily trend filters",
                when="Crypto trend", task_id="task-9", run_id="run-9",
                lesson_id=lid, state="contradicted", note="5m filter helped in high-vol regime", turn=turn,
            )
            parsed = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            updated = next(x for x in parsed if x["id"] == lid)
            assert updated["state"] == "contradicted"
            assert updated["loaded"] is False

    asyncio.run(scenario())


def test_plan_a_semantic_idle_consolidation_thresholds_model_merge_and_rollback(tmp_path):
    """Plan A consolidation requires >=5 new records AND >=2h (7200s) idle, calls the Bot's
    configured model to semantically merge synonyms with zero word overlap, preserves ledger.md
    verbatim, enforces standing cap 12, and rolls back cleanly."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            assert CONSOLIDATION_IDLE_SECONDS == 7200
            assert CONSOLIDATION_MIN_NEW_RECORDS == 5

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "DreamBot", "duty": "Quant"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            ws_exp = tmp_path / "workspace" / "experience"
            base = time.time()

            await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id="t-led", hypothesis="Base", done="Backtest", result="OK", now=base,
            )
            ledger_before = (ws_exp / "ledger.md").read_text(encoding="utf-8")

            # Add 3 lessons (total 4 records: 1 ledger + 3 lessons -> < 5 new records!)
            # Notice L-001 and L-002 have ZERO word overlap (Chinese vs English synonym) to prove semantic merge!
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="A股回测必须剔除ST与停牌股", when="CN equities",
                task_id="t1", run_id="r1", now=base + 1,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Exclude delisted-risk and halted tickers in China A-shares", when="CN equities",
                task_id="t2", run_id="r2", now=base + 2,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Old forgotten tip", when="Legacy",
                task_id="t-old", run_id="r-old", now=base - 40 * 86400,
            )
            # 4 records (< 5) -> must NOT trigger even after 3 hours idle!
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot, tmp_path / "workspace", now=base + 11000) is False
            skip_res = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=base + 11000, force=False)
            assert skip_res["ran"] is False and skip_res["reason"] == "too_few_records"

            # 5th record -> reaches >=5 records threshold!
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Check overnight swap on triple-swap Wednesdays", when="FX CFD",
                task_id="t3", run_id="r3", now=base + 10,
            )
            # Idle only 1 hour (3600s < 7200s) -> must NOT trigger!
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot, tmp_path / "workspace", now=base + 3700) is False
            # Idle >= 2 hours (7200s) -> MUST trigger!
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot, tmp_path / "workspace", now=base + 7300) is True

            # Wire a semantic consolidation model response that merges L-001 and L-002
            model_calls = []

            @asynccontextmanager
            async def semantic_model(model_id, **kwargs):
                async def invoke(messages, **ikw):
                    model_calls.append((model_id, messages))
                    return AIMessage(content=json.dumps({
                        "merges": [{
                            "keep": "L-001",
                            "drop": ["L-002"],
                            "text": "A股回测必须剔除ST、退市风险与停牌股",
                            "when": "CN equities",
                        }],
                        "updates": [],
                        "demote": [],
                    }, ensure_ascii=False))
                yield SimpleNamespace(invoke=invoke)

            service.model_runtime.model = semantic_model
            lessons_before = (ws_exp / "lessons.md").read_text(encoding="utf-8")

            report = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=base + 7300, force=False)
            assert report["ran"] is True
            assert report["semanticModelUsed"] is True
            assert len(model_calls) == 1
            assert report["merged"] == 1
            assert report["stale"] == 1
            assert report["ledgerUntouched"] is True
            assert (ws_exp / "ledger.md").read_text(encoding="utf-8") == ledger_before

            after_lessons = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            ids = [item["id"] for item in after_lessons]
            assert "L-001" in ids and "L-002" not in ids
            l1 = next(item for item in after_lessons if item["id"] == "L-001")
            assert "退市风险" in l1["text"]
            assert set(l1["runs"]) == {"r1", "r2"}

            # Knowledge folder stays clean after consolidation
            assert {p.name for p in ws_exp.iterdir()} == {"lessons.md", "ledger.md"}

            # Rollback restores lessons.md byte-for-byte
            rb = await service.bots.experience.rollback(WORKSPACE, bot_id)
            assert rb["rolledBackTo"] == report["backupId"]
            assert (ws_exp / "lessons.md").read_text(encoding="utf-8") == lessons_before

    asyncio.run(scenario())


def test_p1_13_wake_prompt_degrades_gracefully_when_folder_unbound_or_readonly(tmp_path):
    """[P1-13] Unbinding or switching a bot's knowledge folder to read-only must NOT crash
    wake_prompt_section() or Bot chat turns."""

    async def scenario():
        ext_dir = tmp_path / "ext_knowledge"
        ext_dir.mkdir()
        async with agent(tmp_path, [AIMessage(content="Still alive!")]) as (service, _):
            service.files.bind(WORKSPACE, str(ext_dir), True)
            fid = next(f["id"] for f in service.files.folders(WORKSPACE) if Path(f["path"]) == ext_dir.resolve())

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "ResilientBot", "duty": "Assist"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": f"/knowledge/{fid}"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            conv = service.store.conversation(line_id)

            # While writable: prompt section is populated
            prompt_ok = await service.bots.experience.wake_prompt_section(conv)
            assert "Experience" in prompt_ok

            # Switch folder to read-only -> wake_prompt_section degrades quietly to ""
            with service.store.transaction():
                service.store.db.execute("UPDATE knowledge_folders SET writable=0 WHERE id=?", (fid,))
            assert await service.bots.experience.wake_prompt_section(conv) == ""

            # Unbind folder completely -> wake_prompt_section degrades quietly to "" and Bot chat succeeds!
            service.files.unbind(WORKSPACE, fid)
            assert await service.bots.experience.wake_prompt_section(conv) == ""
            await service.send(line_id, WORKSPACE, "Hello after unbind", include_view=False)
            await settled(service, line_id)
            cards = [
                json.loads(r[0])
                for r in service.store.db.execute("SELECT value FROM cards WHERE conversation=?", (line_id,))
            ]
            assert any(c.get("type") == "answer" and c.get("role") == "assistant" and "Still alive!" in c.get("text", "") for c in cards)

    asyncio.run(scenario())


def test_p1_14_promotion_approval_atomicity_dedup_turn_state_and_expiry(tmp_path):
    """[P1-14] Fix experience_promote_lesson approval card:
    1) Deduplicate waiting approvals per (botId, lessonId);
    2) Atomic decide + set_standing (if set_standing fails, approval stays waiting);
    3) Standalone promotion approval never sets a finished turn back to waiting_approval
       and never blocks normal tool approval turn transition;
    4) Expiring a standalone promotion approval never wakes a finished conversation."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "AskPromBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            now = time.time()

            turn = service.store.new_turn(line_id, WORKSPACE, "Run check", wake={"kind": "schedule"})
            # Trigger promotion candidate (3 times across 2 tasks)
            for idx, tid in enumerate(("t1", "t1", "t2")):
                res1 = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text="Verify FX conversion pairs", when="CFD",
                    task_id=tid, run_id=f"r{idx}", turn=turn, now=now + idx,
                )
            assert res1["approvalRequested"] is True
            first_approval_id = res1["approvalId"]
            # Unattended promotion approval cards must NOT auto-expire after 30 minutes!
            assert service.store.approval(first_approval_id, WORKSPACE)["expiresAt"] is None

            # 1) Deduplication: calling record_lesson again for same (botId, lessonId) reuses waiting approval!
            res2 = await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Verify FX conversion pairs", when="CFD",
                task_id="t3", run_id="r3", turn=turn, now=now + 10,
            )
            assert res2["approvalRequested"] is True
            assert res2["approvalId"] == first_approval_id
            assert res2.get("deduplicated") is True
            waiting_count = service.store.db.execute(
                "SELECT COUNT(*) FROM approvals WHERE state='waiting' AND json_extract(value,'$.action')='experience_promote_lesson'"
            ).fetchone()[0]
            assert waiting_count == 1

            # 3) Normal tool approval on same running turn transitions to 'running' (NOT stuck in 'waiting_approval')!
            normal_appr = service.store.request_approval(
                turn["id"], "tc_normal", "call_normal", "write_file", {"file_path": "/workspace/a.txt"}, {"risks": ["write"]},
            )
            assert service.store.turn(turn["id"])["state"] == "waiting_approval"
            service.store.decide(normal_appr["id"], WORKSPACE, 1, "allow")
            assert service.store.turn(turn["id"])["state"] == "running"

            # Mark turn completed; deciding standalone approval later must NOT turn completed -> waiting_approval
            service.store.state(turn["id"], "completed")

            # 2) Atomicity: fill standing limit to 12 so set_standing fails -> approval MUST stay 'waiting'!
            for i in range(STANDING_LIMIT):
                r_cap = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text=f"Standing cap rule {i}", when="All",
                    task_id=f"cap-{i}", run_id=f"rc-{i}", now=now + 20 + i,
                )
                await service.bots.experience.set_standing(WORKSPACE, bot_id, r_cap["lesson"]["id"], loaded=True)
            with pytest.raises(ContractError):
                await service.decide(first_approval_id, WORKSPACE, 1, "allow")
            still_waiting = service.store.approval(first_approval_id, WORKSPACE)
            assert still_waiting["state"] == "waiting"
            assert still_waiting["version"] == 1
            assert service.store.turn(turn["id"])["state"] == "completed"

            # 4) Expiring standalone promotion approval must NOT call agent.schedule(..., resume=True)!
            scheduled_calls = []
            orig_schedule = service.schedule
            service.schedule = lambda cid, **kw: scheduled_calls.append((cid, kw))
            try:
                # Force expiresAt into the past
                appr_val = service.store.approval(first_approval_id, WORKSPACE)
                appr_val["expiresAt"] = now - 60
                with service.store.transaction():
                    service.store.db.execute(
                        "UPDATE approvals SET value=? WHERE id=?", (json.dumps(appr_val), first_approval_id),
                    )
                service.bots.worker.tick(WORKSPACE, now + 100, False, [], {})
                expired_appr = service.store.approval(first_approval_id, WORKSPACE)
                assert expired_appr["state"] == "expired"
                assert service.store.turn(turn["id"])["state"] == "completed"
                assert scheduled_calls == []
            finally:
                service.schedule = orig_schedule

    asyncio.run(scenario())


def test_agent_ui_and_guide_constraints():
    """Verify Rail.tsx restores clean 4 rows, BotPanel keeps Rollback in lessons.md viewer,
    live.ts hides experience tool steps & appends quiet tail, and GUIDE.md <= 2500 chars."""
    rail_src = (ROOT / "modules/agent/frontend/bot/Rail.tsx").read_text(encoding="utf-8")
    assert 't("Learn from finished work")' in rail_src
    assert 't("Write to")' in rail_src
    assert 't("Lessons")' in rail_src
    assert 't("Ledger")' in rail_src
    assert 't("Consolidation")' not in rail_src
    assert 't("Consolidate")' not in rail_src

    panel_src = (ROOT / "modules/agent/frontend/bot/BotPanel.tsx").read_text(encoding="utf-8")
    assert 'expView.file === "lessons" && !!expData?.backups.length' in panel_src
    assert "openExperience" in panel_src

    live_src = (ROOT / "modules/agent/frontend/chat/live.ts").read_text(encoding="utf-8")
    assert "experience_record_ledger" in live_src
    assert "experience_record_lesson" in live_src
    assert 'case "experience_note"' in live_src

    agent_guide = (ROOT / "modules/agent/GUIDE.md").read_text(encoding="utf-8")
    quant_guide = (ROOT / "modules/quant/GUIDE.md").read_text(encoding="utf-8")
    assert len(agent_guide) <= 2500
    assert len(quant_guide) <= 2500


def test_experience_zero_lessons_multi_ledger_permissions_schema_and_proxy_errors(tmp_path):
    """Verify 0-lesson skip, multi-experiment per turn ledger, CreateBot schema fields,
    files.py mount permissions, trimming compaction boundary, and proxy error mapping."""
    import httpx
    from deepagents.middleware.filesystem import _check_fs_permission
    from langchain_core.messages import HumanMessage, ToolMessage

    from modules.agent.backend.action_inputs import CreateBot
    from modules.agent.backend.providers.errors import provider_error, transport_proxy_url
    from modules.agent.backend.trimming import ContextTrimmer

    # 1. CreateBot schema includes experienceMode and experienceFolder
    parsed = CreateBot(op="create", name="ExpBot", experienceMode="auto", experienceFolder="/workspace")
    assert parsed.experienceMode == "auto" and parsed.experienceFolder == "/workspace"

    # 2. Proxy error mapping returns clear network_proxy_error without leaking creds,
    #    and transport_proxy_url forwards auth_url (with credentials) when SDK provides it
    from types import SimpleNamespace
    assert transport_proxy_url(SimpleNamespace(proxy="http://127.0.0.1:7890", auth_url="http://u:p@127.0.0.1:7890")) == "http://u:p@127.0.0.1:7890"
    assert transport_proxy_url(SimpleNamespace(proxy="http://127.0.0.1:7890")) == "http://127.0.0.1:7890"
    assert transport_proxy_url(SimpleNamespace(proxy=None, auth_url=None)) is None
    err = provider_error(httpx.ProxyError("407 Proxy Authentication Required"))
    assert err["code"] == "network_proxy_error"

    async def scenario():
        ext_dir = tmp_path / "ext_exp"
        ext_dir.mkdir()
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            service.files.bind(WORKSPACE, str(ext_dir), True)
            fid = next(f["id"] for f in service.files.folders(WORKSPACE) if Path(f["path"]) == ext_dir.resolve())
            bot_id = service.bots.make_bot(
                WORKSPACE, {"name": "MultiExp", "duty": "Research", "experienceMode": "auto", "experienceFolder": f"/knowledge/{fid}"},
            )["id"]
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Run two experiments")

            # 3. files.py mount denies raw writes to experience/** and does NOT eagerly mkdir experience/
            assert not (ext_dir / "experience").exists()
            _backend, middleware = await service.files.mount(turn)
            assert not (ext_dir / "experience").exists()
            assert _check_fs_permission(middleware._permissions, "write", f"/knowledge/{fid}/experience/lessons.md") == "deny"
            assert _check_fs_permission(middleware._permissions, "read", f"/knowledge/{fid}/experience/lessons.md") == "allow"

            # 4. 0-lesson consolidation must skip without creating lessons.md or backups
            empty_res = await service.bots.experience.consolidate(WORKSPACE, bot_id, force=True)
            assert empty_res == {"ran": False, "reason": "no_lessons"}
            assert not (ext_dir / "experience" / "lessons.md").exists()

            # 5. Multiple distinct ledger entries in the SAME turn are both recorded, while exact dup is skipped
            r1 = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H1", done="Exp 1", result="Sharpe 1.1", run_label="run-1",
            )
            r2 = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H2", done="Exp 2", result="Sharpe 1.4", run_label="run-2",
            )
            r2_dup = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H2", done="Exp 2", result="Sharpe 1.4", run_label="run-2",
            )
            assert r1["appended"] is True and r2["appended"] is True and r2_dup["appended"] is False

            # 6. trimming.py compaction boundary resets cleanly when messages shrink after summarization
            conv = service.store.create(WORKSPACE, kind="chat", title="TrimTest", model="m1")
            service.store.configure_defaults({"idleCompact": True, "idleCompactMinutes": 1}, WORKSPACE, kind="chat")
            t1 = service.store.new_turn(conv["id"], WORKSPACE, "turn 1")
            service.store.save_turn({**t1, "state": "completed", "finishedAt": 1000.0})
            t2 = service.store.new_turn(conv["id"], WORKSPACE, "turn 2")
            trimmer = ContextTrimmer(service, t2)
            # Simulate a pre-compaction boundary at index 30 with a message id no longer present
            trimmer.save_boundary(30, "summarized-away-id", ["tc-old"], t1["id"], 1000.0)
            post_compact_msgs = [
                HumanMessage(id="summary-1", content="Summary"),
                ToolMessage(id="tm-1", content="x" * 1500, tool_call_id="tc-new", name="read_data"),
                HumanMessage(id=t2["messageId"], content="turn 2"),
            ]
            advanced = await trimmer.maybe_advance(post_compact_msgs, now=2000.0)
            assert advanced is True
            saved = trimmer.load_boundary()
            assert saved["boundaryIndex"] == 2
            assert saved["boundaryMessageId"] == "tm-1"
            assert "tc-new" in saved["trimmedToolCalls"]

            # 7. BotWorker idle consolidation runs in a background task without blocking caller
            started = asyncio.Event()
            release = asyncio.Event()

            async def _slow_should_consolidate(ws_id, group_bots, ws_path, *, now=None):
                started.set()
                await release.wait()
                return None

            service.bots.experience.should_consolidate = _slow_should_consolidate
            entries = {b["id"]: b for b in service.bots.entries(WORKSPACE) if "duty" in b}
            service.bots.worker.schedule_idle_consolidation(WORKSPACE, 2000.0, entries)
            bg = service.bots.worker.consolidators.get(WORKSPACE)
            assert bg is not None and not bg.done()
            await asyncio.wait_for(started.wait(), timeout=2.0)
            # Calling schedule_idle_consolidation again while in-flight is a no-op (single task per workspace)
            service.bots.worker.schedule_idle_consolidation(WORKSPACE, 2001.0, entries)
            assert service.bots.worker.consolidators.get(WORKSPACE) is bg
            release.set()
            await bg
            assert WORKSPACE not in service.bots.worker.consolidators

    asyncio.run(scenario())


def test_invalidate_approvals_exempts_experience_promote_lesson(tmp_path):
    """#11 #13: stopping or timing out a turn must NOT interrupt standalone experience_promote_lesson cards."""
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            conv = service.store.create(WORKSPACE, kind="chat", title="promo", model="m1")
            turn = service.store.new_turn(conv["id"], WORKSPACE, "hi")
            regular = service.store.request_approval(
                turn["id"], "call-1", "req-1", "chart.write_chart", {"op": "create"}, {"risks": ["write"]},
            )
            promo = service.store.request_approval(
                turn["id"], "call-2", "req-2", "experience_promote_lesson",
                {"botId": "b1", "lessonId": "L1"}, {"risks": ["write"]}, pause_turn=False,
            )
            service.store.invalidate_approvals(turn["id"], "stopped")
            assert service.store.approval(regular["id"], WORKSPACE)["state"] == "interrupted"
            assert service.store.approval(promo["id"], WORKSPACE)["state"] == "waiting"

    asyncio.run(scenario())


def test_reviews_effect_branches_schema_default_fallback():
    """Reviews.operation resolves omitted effectBranches fields from inputSchema defaults (including $defs/$ref)."""
    from modules.agent.backend.reviews import Reviews

    catalog = {
        "market.screen": {
            "effects": ["read"],
            "target": None,
            "effectBranches": {
                "path": "mode",
                "branches": {
                    "formula": {"effects": ["read"]},
                    "script": {"effects": ["read", "code"]},
                },
            },
            "inputSchema": {
                "type": "object",
                "properties": {"mode": {"type": "string", "default": "formula"}},
            },
        },
        "market.fetch": {
            "effects": ["read"],
            "target": None,
            "effectBranches": {
                "path": "billing",
                "branches": {
                    "free": {"effects": ["read", "external"]},
                    "paid": {"effects": ["read", "external", "spend"]},
                },
            },
            "inputSchema": {
                "$defs": {
                    "BillingMode": {"type": "string", "default": "free"},
                },
                "type": "object",
                "properties": {"billing": {"$ref": "#/$defs/BillingMode"}},
            },
        },
        "nested.op": {
            "effects": ["read"],
            "target": None,
            "effectBranches": {
                "path": "operation.op",
                "branches": {
                    "list": {"effects": ["read"]},
                    "delete": {"effects": ["delete"], "target": "operation.id"},
                },
            },
            "inputSchema": {
                "$defs": {
                    "OpBody": {
                        "type": "object",
                        "properties": {"op": {"type": "string", "default": "list"}, "id": {"type": "string"}},
                    }
                },
                "type": "object",
                "properties": {"operation": {"$ref": "#/$defs/OpBody"}},
            },
        },
    }
    reviews = Reviews(SimpleNamespace(), {}, catalog)

    _, _, eff_screen, _ = reviews.operation("talyx_call_action", {"name": "market.screen", "input": {}})
    assert eff_screen == ["read"]
    _, _, eff_script, _ = reviews.operation("talyx_call_action", {"name": "market.screen", "input": {"mode": "script"}})
    assert eff_script == ["read", "code"]
    _, _, eff_fetch, _ = reviews.operation("talyx_call_action", {"name": "market.fetch", "input": {}})
    assert eff_fetch == ["read", "external"]
    _, _, eff_nested, _ = reviews.operation("talyx_call_action", {"name": "nested.op", "input": {"operation": {}}})
    assert eff_nested == ["read"]
    with pytest.raises(ContractError) as bad_branch:
        reviews.operation("talyx_call_action", {"name": "market.screen", "input": {"mode": "unknown"}})
    assert bad_branch.value.code == "invalid_input"


def test_web_reader_proxy_remote_dns_and_proxy_error_mapping(monkeypatch):
    """WebReader skips local getaddrinfo when a proxy is active (Clash TUN Fake-IP / remote DNS)
    and maps NetworkConfigurationError / proxy failures accurately."""
    import talyx_sdk.network as sdk_network

    from modules.agent.backend.search.web import WebReader
    from tests.unit.test_v030_two_layer_proxy import _LocalHttpProxy, _LocalHttpTarget

    async def scenario():
        target = _LocalHttpTarget()
        target_port = await target.start()
        proxy_auth = _LocalHttpProxy(required_auth=("u", "p"))
        auth_port = await proxy_auth.start()

        seen_targets: list[str] = []

        async def _remote_dns_proxy_handle(reader, writer):
            first = await reader.readline()
            if not first:
                writer.close()
                return
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
            parts = first.decode("latin1").split()
            seen_targets.append(parts[1])
            body = (
                b"<html><head><title>Proxy Page</title></head><body><main>"
                b"<p>Remote DNS succeeded through proxy without local getaddrinfo resolution.</p>"
                b"</main></body></html>"
            )
            resp = (
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + body
            )
            writer.write(resp)
            await writer.drain()
            writer.close()

        open_server = await asyncio.start_server(_remote_dns_proxy_handle, "127.0.0.1", 0)
        open_port = open_server.sockets[0].getsockname()[1]
        try:
            sdk_network.set_global_proxy_policy({
                "mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": open_port,
            })

            # Simulate Clash TUN Fake-IP (198.18.0.1) in local getaddrinfo — MUST be skipped when proxy is set!
            async def fake_getaddrinfo(*_a, **_kw):
                return [(2, 1, 6, "", ("198.18.0.1", 80))]

            monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)

            reader = WebReader()
            page = await reader.read("http://example.invalid/report")
            assert page["title"] == "Proxy Page"
            assert "Remote DNS succeeded" in page["text"]
            assert seen_targets == ["http://example.invalid/report"]

            # Literal loopback / private IP MUST still be rejected as invalid_input even with proxy configured
            with pytest.raises(ContractError) as loopback_err:
                await reader.read(f"http://127.0.0.1:{target_port}/secret")
            assert loopback_err.value.code == "invalid_input"

            # Proxy 407 auth failure maps to network_proxy_error (NOT generic network_error or invalid_input)
            sdk_network.set_global_proxy_policy({
                "mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": auth_port,
                "username": "u", "password": "wrong",
            })
            with pytest.raises(ContractError) as proxy_err:
                await reader.read("http://example.invalid/report")
            assert proxy_err.value.code == "network_proxy_error"

            # NetworkConfigurationError maps to network_proxy_unsupported (NOT invalid_input)
            sdk_network.set_global_proxy_policy_error("Invalid proxy config")
            with pytest.raises(ContractError) as cfg_err:
                await reader.read("http://example.invalid/report")
            assert cfg_err.value.code == "network_proxy_unsupported"
        finally:
            sdk_network.set_global_proxy_policy({"mode": "system"})
            open_server.close()
            await open_server.wait_closed()
            await proxy_auth.stop()
            await target.stop()

    asyncio.run(scenario())


def test_exa_unwraps_exception_group_for_proxy_and_retry(tmp_path, monkeypatch):
    """_exa unwraps anyio TaskGroup BaseExceptionGroup for httpx.ProxyError and retryable httpx.HTTPError."""
    import httpx
    import talyx_sdk.network as sdk_network

    import modules.agent.backend.search.service as search_mod
    from modules.agent.backend.usage import UsageContext, UsageLedger

    async def scenario():
        sdk_network.set_global_proxy_policy({"mode": "direct"})
        ledger = UsageLedger(tmp_path / "usage.sqlite")
        svc = search_mod.SearchService(tmp_path / "search.json", lambda _ref: None, ledger)
        try:
            # 1. ProxyError wrapped in ExceptionGroup -> ContractError("network_proxy_error")
            @asynccontextmanager
            async def proxy_fail_client(*_a, **_kw):
                raise ExceptionGroup("TaskGroup failed", [httpx.ProxyError("407 Proxy Authentication Required")])
                yield  # pragma: no cover

            monkeypatch.setattr(search_mod, "streamable_http_client", proxy_fail_client)
            with pytest.raises(ContractError) as proxy_exc:
                await svc.search("btc flow")
            assert proxy_exc.value.code == "network_proxy_error"

            # 2. Transient ConnectError wrapped in ExceptionGroup triggers retry_request under unattended context
            attempts = {"n": 0}

            class _FakeSession:
                def __init__(self, *_a, **_kw):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

                async def initialize(self):
                    return None

                async def list_tools(self):
                    return SimpleNamespace(tools=[SimpleNamespace(name="web_search_exa", inputSchema={"properties": {}})])

                async def call_tool(self, _name, _args):
                    return SimpleNamespace(
                        isError=False,
                        content=[SimpleNamespace(type="text", text="See https://example.org/ok for details.")],
                    )

            @asynccontextmanager
            async def flaky_client(*_a, **_kw):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise ExceptionGroup("TaskGroup failed", [httpx.ConnectError("transient drop")])
                yield (None, None, None)

            monkeypatch.setattr(search_mod, "streamable_http_client", flaky_client)
            monkeypatch.setattr(search_mod, "ClientSession", _FakeSession)
            res = await svc.search("btc flow", usage_context=UsageContext(unattended=True))
            assert attempts["n"] == 2
            assert res["provider"] == "exa"
            assert res["sources"][0]["url"] == "https://example.org/ok"
        finally:
            ledger.close()
            sdk_network.set_global_proxy_policy({"mode": "system"})

    asyncio.run(scenario())


def test_skill_target_case_insensitive_and_delete_workspace_cleans_experience_state(tmp_path):
    """_is_skill_target blocks Windows case-variant bypasses and delete_workspace removes experience_state/<hash>."""
    from modules.agent.backend.service import AgentService

    assert AgentService._is_skill_target("/workspace/Skills/risk.md") is True
    assert AgentService._is_skill_target("/SKILLS/risk.md") is True
    assert AgentService._is_skill_target(r"workspace\Skills\risk.md") is True
    assert AgentService._is_skill_target("/workspace/notes/../Skills/risk.md") is True
    assert AgentService._is_skill_target("/workspace/skills_backup/risk.md") is False

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            conv = service.store.create(WORKSPACE, kind="chat", title="skill-case", model="m1")
            service.store.update(conv["id"], WORKSPACE, {"permission": "full"})
            turn = service.store.new_turn(conv["id"], WORKSPACE, "write skill")
            assert service.decision(turn, "write_file", ["write"], target="/workspace/Skills/evil.md") == "ask"

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "CleanUpBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Keep state tidy", when="Always", task_id="t1", run_id="r1",
            )
            ws_exp = tmp_path / "workspace" / "experience"
            state_dir = service.bots.experience._state_dir(ws_exp)
            assert state_dir.is_dir()

            await service.delete_workspace(WORKSPACE, preview=False)
            assert not state_dir.exists()

    asyncio.run(scenario())


def test_experience_promotion_concurrency_summary_manual_edit_rollback_and_hygiene(tmp_path, monkeypatch):
    """Verify decide_promotion TOCTOU lock, async cached summary, manual lessons.md edit preserving meta,
    0-change consolidation skip, pre-rollback backup, experience_md rules, null experienceFolder,
    workspace_copy *.tmp/symlink handling, LAN local direct policy, and log redaction."""
    import httpx2
    import talyx_sdk.network as sdk_network

    from modules.agent.backend.bots import api as bots_api
    from modules.agent.backend.bots.experience import _redact_url_creds
    from modules.agent.backend.bots.experience_md import (
        apply_consolidation_items,
        lesson_signature,
        upsert_lesson,
    )
    from modules.agent.backend.providers.catalog import ProviderCatalog
    from modules.agent.backend.providers.runtime import ProviderRuntime, is_local_network
    from modules.agent.backend.providers.service import ProviderService
    from modules.agent.backend.usage import UsageLedger
    from modules.agent.backend.workspace_copy import copy_workspace_files

    # 1. experience_md rules: removesuffix(")"), no occurrences on contradicted/superseded, kid in unchanged
    parsed = parse_lessons_markdown(
        "## Always loaded (1 / 12)\n\n"
        "| ID | Lesson | Holds when | State | In 30 days | Last seen | Runs |\n"
        "|---|---|---|---|---|---|---|\n"
        "| L-001 | Check fees | Crypto | verified (see note (v2)) | 3 times · 2 tasks | 2026-01-01 | r1 |\n"
    )
    assert parsed[0]["note"] == "see note (v2)"

    lessons_list: list[dict] = []
    entry, *_ = upsert_lesson(
        lessons_list, bot_id="b1", text="Bad pattern", when="FX", task_id="t1", run_id="r1",
        source="bot:b1", state="contradicted", lesson_id=None, note="refuted", supersedes_id=None,
        ts=1000.0, auto_promote=False,
    )
    assert entry["occurrences"] == []
    entry2, *_ = upsert_lesson(
        lessons_list, bot_id="b1", text="Good pattern", when="FX", task_id="t1", run_id="r1",
        source="bot:b1", state="pending", lesson_id=None, note="", supersedes_id=None,
        ts=1000.0, auto_promote=False,
    )
    assert len(entry2["occurrences"]) == 1
    upsert_lesson(
        lessons_list, bot_id="b1", text="Good pattern", when="FX", task_id="t2", run_id="r2",
        source="bot:b1", state="superseded", lesson_id=entry2["id"], note="replaced", supersedes_id=None,
        ts=1010.0, auto_promote=False,
    )
    assert len(entry2["occurrences"]) == 1  # NOT incremented by superseded!

    # apply_consolidation_items skips merge if keep (kid) was edited after snapshot
    l1 = {"id": "L-001", "text": "Original 1", "when": "FX", "state": "pending", "note": "", "loaded": False, "date": "2026-01-01", "runs": [], "occurrences": []}
    l2 = {"id": "L-002", "text": "Original 2", "when": "FX", "state": "pending", "note": "", "loaded": False, "date": "2026-01-01", "runs": [], "occurrences": []}
    snap_sigs = {l1["id"]: lesson_signature(l1), l2["id"]: lesson_signature(l2)}
    l1["text"] = "User edited L-001 concurrently"
    plan = {"merges": [{"keep": "L-001", "drop": ["L-002"], "text": "Stale merge"}]}
    out, merged_n, _, _ = apply_consolidation_items([l1, l2], plan, snap_sigs, 1770000000.0)
    assert merged_n == 0
    assert {item["id"] for item in out} == {"L-001", "L-002"}
    assert out[0]["text"] == "User edited L-001 concurrently"

    # Proxy credential redaction
    assert _redact_url_creds("ProxyError http://user:s3cret@127.0.0.1:7890 failed") == "ProxyError http://***@127.0.0.1:7890 failed"

    # workspace_copy_files ignores *.tmp files and tolerates symlinks
    copy_root = tmp_path / "ws_copy"
    (copy_root / "attachments").mkdir(parents=True)
    src_conv = copy_root / "files" / "c1"
    src_conv.mkdir(parents=True)
    (src_conv / "keep.txt").write_text("hello", encoding="utf-8")
    (src_conv / "write.tmp").write_text("temp", encoding="utf-8")
    (src_conv / "a.tmp.123").write_text("temp2", encoding="utf-8")
    copy_workspace_files(copy_root, {"c1": "c2"}, [])
    assert (copy_root / "files" / "c2" / "keep.txt").read_text(encoding="utf-8") == "hello"
    assert not (copy_root / "files" / "c2" / "write.tmp").exists()
    assert not (copy_root / "files" / "c2" / "a.tmp.123").exists()

    # LAN local direct-connection policy unified across ProviderService.discover and ProviderRuntime.model
    assert is_local_network("http://192.168.1.50:11434") is True
    assert is_local_network("http://10.0.0.5:1234") is True
    assert is_local_network("http://127.0.0.1:11434") is True
    assert is_local_network("http://192.0.2.1:1") is False

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            # CreateBot explicit experienceFolder: null & look: null
            null_bot_id = service.bots.make_bot(
                WORKSPACE, {"name": "NullExpBot", "duty": "Check", "experienceFolder": None, "look": None},
            )["id"]
            assert service.bots.entry(WORKSPACE, null_bot_id, "bot")["experienceFolder"] == "/workspace"

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "RaceBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Promote race")
            now = time.time()

            # Trigger ask-mode promotion approval
            for i, tid in enumerate(("t1", "t2", "t2")):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text="Verify tick size before placing stops", when="FX",
                    task_id=tid, run_id=f"r-{i}", turn=turn, now=now + i,
                )
            assert res["approvalRequested"] is True
            approval_id = res["approvalId"]
            approval = service.store.approval(approval_id, WORKSPACE)

            # Concurrent decide_promotion: exactly 1 succeeds, 1 conflicts, lesson STAYS standing!
            r1, r2 = await asyncio.gather(
                service.bots.experience.decide_promotion(approval, WORKSPACE, approval["version"], "allow"),
                service.bots.experience.decide_promotion(approval, WORKSPACE, approval["version"], "allow"),
                return_exceptions=True,
            )
            outcomes = [r1, r2]
            ok_results = [o for o in outcomes if isinstance(o, dict)]
            err_results = [o for o in outcomes if isinstance(o, ContractError)]
            assert len(ok_results) == 1 and len(err_results) == 1
            assert err_results[0].code == "conflict"
            ws_exp = tmp_path / "workspace" / "experience"
            lessons_after = service.bots.experience._load_lessons(ws_exp)
            assert lessons_after[0]["loaded"] is True  # NEVER rolled back!

            # Async list dispatch uses cached summary counts & refreshes on external edit
            listed = await bots_api.dispatch(service.bots, WORKSPACE, "list", {})
            race_bot = next(b for b in listed["bots"] if b["id"] == bot_id)
            assert race_bot["experience"]["lessonsCount"] == 1
            assert race_bot["experience"]["standingCount"] == 1
            state_json = service.bots.experience._read_json(service.bots.experience._state_dir(ws_exp) / "state.json")
            assert "summaryCache" in state_json

            # Manual edit of lessons.md with freeform non-empty Markdown (0 parsed lessons) preserves lessons_meta.json!
            meta_before = service.bots.experience._read_json(service.bots.experience._lessons_meta_path(ws_exp))
            assert len(meta_before["lessons"]) == 1
            await service.bots.experience.save_file(WORKSPACE, bot_id, "lessons", "# Working notes\nDrafting new rules.\n")
            meta_after = service.bots.experience._read_json(service.bots.experience._lessons_meta_path(ws_exp))
            assert meta_after == meta_before

            # Manual edit with simple Markdown bullets parses into lessons & updates summary count
            saved_bullets = await service.bots.experience.save_file(
                WORKSPACE, bot_id, "lessons",
                "## Always loaded\n- L-001: Always check slippage\n\n## The rest\n- L-002: Log fill latency\n",
            )
            assert saved_bullets["lessonsCount"] == 2
            assert saved_bullets["standingCount"] == 1

            # 0-change consolidation skips backup & rewrite
            backups_before = len(service.bots.experience.list_backups(ws_exp))
            no_chg = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=now + 100, force=True)
            assert no_chg["ran"] is False and no_chg["reason"] == "no_changes"
            assert len(service.bots.experience.list_backups(ws_exp)) == backups_before

            # Real consolidation followed by rollback creates a pre-rollback backup and writes meta atomically
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Stale legacy rule", when="EQ", task_id="old", run_id="r-old", now=now - 45 * 86400,
            )
            did_consolidate = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=now + 200, force=True)
            assert did_consolidate["ran"] is True
            backups_after_c = len(service.bots.experience.list_backups(ws_exp))
            rb = await service.bots.experience.rollback(WORKSPACE, bot_id, did_consolidate["backupId"])
            assert rb["rolledBackTo"] == did_consolidate["backupId"]
            assert rb.get("preRollbackBackupId")
            assert len(service.bots.experience.list_backups(ws_exp)) == backups_after_c + 1

    asyncio.run(scenario())

    # LAN local direct-connection check with custom global proxy active (isolated event loop)
    async def lan_scenario():
        sdk_network.set_global_proxy_policy({"mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": 1})
        try:
            seen_proxies: list = []

            class _CaptureClient:
                def __init__(self, *a, proxy=None, **kw):
                    seen_proxies.append(proxy)

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

                async def get(self, *_a, **_kw):
                    raise httpx2.ConnectError("stub")

            monkeypatch.setattr(httpx2, "AsyncClient", _CaptureClient)
            cat = ProviderCatalog(tmp_path / "lan_models.sqlite")
            led = UsageLedger(tmp_path / "lan_usage.sqlite")
            rt = ProviderRuntime(cat, led, lambda _r: None)
            ps = ProviderService(cat, rt)
            await ps.discover("ollama", base_url="http://192.168.1.50:11434")
            assert seen_proxies == [None]

            cat.put_connection({"id": "lan-ollama", "name": "LAN", "providerId": "ollama", "kind": "local",
                                "protocol": "ollama", "baseUrl": "http://192.168.1.50:11434"})
            cat.put_model({"id": "lan-m", "connectionId": "lan-ollama", "model": "qwen", "contextWindow": 8192, "tools": True})
            async with rt.model("lan-m") as lease:
                assert lease.route.loopback is True
            cat.close()
            led.close()
        finally:
            sdk_network.set_global_proxy_policy({"mode": "system"})

    asyncio.run(lan_scenario())


def test_trimming_post_compaction_fork_and_parallel_working_set_cutoff(tmp_path):
    """_clamped_trim_boundary resolves shifted post-compaction boundary by boundary_message_id and filters
    surviving ToolMessage IDs; _working_set_cutoff never trims unread parallel ToolMessages after latest AIMessage."""
    from langchain_core.messages import HumanMessage, ToolMessage

    from modules.agent.backend.trimming import ContextTrimmer

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            conv = service.store.create(WORKSPACE, kind="chat", title="trim-compact", model="m1")
            cid = conv["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "test")

            # 1. _working_set_cutoff caps at latest AIMessage so 5 unread parallel ToolMessages are never trimmed
            trimmer = ContextTrimmer(
                service, turn,
                working_set_enabled=True, working_set_keep_recent_tools=2, min_chars=50,
            )
            parallel_msgs = [
                HumanMessage(content="Run 5 tools", id="h1"),
                AIMessage(content="", id="ai-latest", tool_calls=[
                    {"id": f"tc-{i}", "name": "read_file", "args": {}} for i in range(5)
                ]),
                *(ToolMessage(content="X" * 200, tool_call_id=f"tc-{i}", name="read_file", id=f"tm-{i}") for i in range(5)),
            ]
            assert trimmer._working_set_cutoff(parallel_msgs) <= 1

            # Once the model replies with a newer AIMessage, older tools before it can be considered
            after_reply = [
                *parallel_msgs,
                AIMessage(content="Read all 5.", id="ai-after"),
            ]
            assert trimmer._working_set_cutoff(after_reply) == 5

            # 2. _clamped_trim_boundary locates shifted boundary_message_id after compaction (never mixes indices)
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
            assert idx == 2  # Located at tm-1 + 1, NOT min(12, 4) == 4!
            assert msg_id == "tm-1"
            assert json.loads(trimmed_json) == ["tc-1"]  # tc-dropped and post-boundary tc-2 excluded!

            # When compaction removed both boundary_message_id and all trimmed ToolMessages -> returns None
            service.history._thread_messages = lambda _t: asyncio.sleep(0, result=[
                HumanMessage(content="Summary only", id="summary-only"),
                AIMessage(content="Fresh turn", id="ai-fresh"),
            ])
            assert await service.history._clamped_trim_boundary(cid, "branch-2") is None

    asyncio.run(scenario())


def test_reviews_schema_default_handles_recursive_refs_and_strict_anyof_oneof():
    """R1 #1: schema_default handles recursive $defs cycles without stack overflow and requires
    all matching anyOf/oneOf branches to agree on the full dotted-path default."""
    from modules.agent.backend.reviews import schema_default

    # 1. Recursive $defs.Node -> anyOf -> $ref #/$defs/Node must NOT raise RecursionError
    recursive_schema = {
        "$defs": {
            "Node": {
                "anyOf": [
                    {"$ref": "#/$defs/Node"},
                    {"type": "object", "properties": {"op": {"type": "string", "default": "read"}}},
                ]
            }
        },
        "$ref": "#/$defs/Node",
    }
    assert schema_default(recursive_schema, "op") is None

    # 2. anyOf where one branch has default and another matching branch has NO default -> None (regardless of order)
    partial_default_a = {
        "anyOf": [
            {"type": "object", "properties": {"op": {"type": "string", "default": "read"}}},
            {"type": "object", "properties": {"op": {"type": "string"}}},
        ]
    }
    partial_default_b = {"anyOf": list(reversed(partial_default_a["anyOf"]))}
    assert schema_default(partial_default_a, "op") is None
    assert schema_default(partial_default_b, "op") is None

    # 3. Dotted path across anyOf: disagreeing defaults -> None; unanimous defaults -> resolved
    nested_conflict = {
        "oneOf": [
            {"type": "object", "properties": {"operation": {"type": "object", "properties": {"op": {"default": "read"}}}}},
            {"type": "object", "properties": {"operation": {"type": "object", "properties": {"op": {"default": "delete"}}}}},
        ]
    }
    assert schema_default(nested_conflict, "operation.op") is None

    nested_unanimous = {
        "oneOf": [
            {"type": "object", "properties": {"operation": {"type": "object", "properties": {"op": {"default": "read"}}}}},
            {"type": "object", "properties": {"operation": {"type": "object", "properties": {"op": {"default": "read"}}}}},
        ]
    }
    assert schema_default(nested_unanimous, "operation.op") == "read"

    # 4. Discriminated union where the other branch requires `op` (non-nullable) cannot match omitted `op`
    discriminated = {
        "anyOf": [
            {"type": "object", "properties": {"op": {"const": "read", "default": "read"}}},
            {"type": "object", "properties": {"op": {"const": "delete"}}, "required": ["op"]},
        ]
    }
    assert schema_default(discriminated, "op") == "read"


def test_decide_promotion_rollback_restores_pending_state_and_loaded_false(tmp_path):
    """R1 #3: When store.decide fails inside decide_promotion, rollback restores BOTH
    loaded=False AND state='pending' (never leaves state='verified')."""
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "RollbackBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Promote fail")
            now = time.time()

            for i, tid in enumerate(("t1", "t1", "t2")):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text="Keep stop buffer wide around CPI", when="FX",
                    task_id=tid, run_id=f"r-{i}", turn=turn, now=now + i,
                )
            approval_id = res["approvalId"]
            approval = service.store.approval(approval_id, WORKSPACE)
            ws_exp = tmp_path / "workspace" / "experience"
            before = service.bots.experience._load_lessons(ws_exp)[0]
            assert before["state"] == "pending" and before["loaded"] is False

            orig_decide = service.store.decide

            def failing_decide(*_a, **_kw):
                raise RuntimeError("simulated sqlite failure")

            service.store.decide = failing_decide
            try:
                with pytest.raises(RuntimeError, match="simulated sqlite failure"):
                    await service.bots.experience.decide_promotion(approval, WORKSPACE, approval["version"], "allow")
            finally:
                service.store.decide = orig_decide

            after = service.bots.experience._load_lessons(ws_exp)[0]
            assert after["loaded"] is False
            assert after["state"] == "pending"

    asyncio.run(scenario())


def test_experience_delete_state_drains_lock_and_drops_async_lock_on_event_loop(tmp_path):
    """R1 #4: delete_state_sync waits for active locked writer before rmtree and never mutates
    _async_locks in worker thread; delete_workspace_state removes the async lock on event loop."""
    import threading

    from modules.agent.backend.bots.experience_store import ExperienceStore

    store = ExperienceStore(tmp_path / "agent_root")
    exp_dir = tmp_path / "ws" / "experience"
    exp_dir.mkdir(parents=True)
    with store.locked(exp_dir):
        store.write_json(store.state_path(exp_dir), {"lastNoteAt": 1.0})
    sdir = store.state_dir(exp_dir)
    assert sdir.is_dir()

    # Hold lock in another thread, start delete_state_sync, verify delete waits until lock is released.
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    delete_done = threading.Event()

    def holder():
        with store.locked(exp_dir):
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    def deleter():
        store.delete_state_sync(exp_dir)
        delete_done.set()

    async def scenario():
        _ = store.async_lock(exp_dir)
        key = str(exp_dir.resolve())
        assert key in store._async_locks

        t_hold = threading.Thread(target=holder)
        t_hold.start()
        assert lock_acquired.wait(timeout=2.0)

        t_del = threading.Thread(target=deleter)
        t_del.start()
        assert not delete_done.wait(timeout=0.1)  # Must still be waiting for holder to drain!
        release_lock.set()
        t_hold.join(timeout=2.0)
        t_del.join(timeout=2.0)
        assert delete_done.is_set()
        assert not sdir.exists()
        # Worker thread MUST NOT mutate _async_locks!
        assert key in store._async_locks
        store.drop_async_lock(exp_dir)
        assert key not in store._async_locks

    asyncio.run(scenario())


def test_parse_lessons_markdown_avoids_duplicate_ids_with_mixed_explicit_and_implicit_bullets():
    """R1 #5: Mixing explicit L-NNN and implicit bullet items never generates duplicate IDs."""
    md = (
        "## Always loaded\n"
        "- Implicit rule before explicit L-001\n"
        "- L-001: Explicit rule one\n"
        "\n"
        "## The rest\n"
        "- L-002: Explicit rule two\n"
        "- Implicit rule after explicit L-002\n"
        "- Another implicit rule\n"
    )
    parsed = parse_lessons_markdown(md)
    ids = [item["id"] for item in parsed]
    assert len(ids) == 5
    assert len(set(ids)) == 5
    assert "L-001" in ids and "L-002" in ids
    by_id = {item["id"]: item["text"] for item in parsed}
    assert by_id["L-001"] == "Explicit rule one"
    assert by_id["L-002"] == "Explicit rule two"
