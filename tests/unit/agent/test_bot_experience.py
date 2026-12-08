"""Agent Bot self-evolving experience tests: permissions, clean Markdown folder,
promotion/approval atomicity, semantic idle consolidation, rollback, and quiet runs."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from deepagents.middleware.filesystem import _permission_error
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.bots.api import project_bot, thread
from modules.agent.backend.bots.experience import (
    CONSOLIDATION_IDLE_SECONDS,
    CONSOLIDATION_MIN_NEW_RECORDS,
    STANDING_LIMIT,
    parse_lessons_markdown,
)
from modules.agent.backend.bots.tools import bot_tools
from tests.unit.test_agent_runtime import WORKSPACE, agent, settled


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

            chat_id = service.store.create(WORKSPACE, model="model")["id"]
            chat_turn = service.store.new_turn(chat_id, WORKSPACE, "Hello")
            assert await service.bots.experience.wake_prompt_section(service.store.conversation(chat_id)) == ""
            chat_tool_names = {tool.name for tool in bot_tools(service, chat_turn)}
            assert "experience_record_ledger" not in chat_tool_names
            assert "experience_record_lesson" not in chat_tool_names

            bot1_id = service.bots.make_bot(WORKSPACE, {"name": "Researcher A", "duty": "Backtest factors"})["id"]
            bot2_id = service.bots.make_bot(WORKSPACE, {"name": "Researcher B", "duty": "Verify factors"})["id"]
            bot1 = service.bots.entry(WORKSPACE, bot1_id, "bot")
            assert bot1["experienceMode"] == "off"
            assert bot1["experienceFolder"] == "/workspace"
            with pytest.raises(ContractError):
                await service.bots.patch(WORKSPACE, bot1_id, {"experienceFolder": f"/knowledge/{ro_id}"})

            line1 = service.bots.line(WORKSPACE, bot1, bot1_id)
            t1 = service.store.new_turn(line1, WORKSPACE, "Check")
            assert "experience_record_ledger" not in {tool.name for tool in bot_tools(service, t1)}
            _, fs_off = await service.files.mount(t1)
            assert _permission_error(fs_off._permissions, "write", fs_off.backend, f"/knowledge/{rw_id}/experience/ledger.md") is not None

            await service.bots.patch(WORKSPACE, bot1_id, {"experienceMode": "ask", "experienceFolder": f"/knowledge/{rw_id}"})
            await service.bots.patch(WORKSPACE, bot2_id, {"experienceMode": "auto", "experienceFolder": f"/knowledge/{rw_id}"})

            _, fs_on = await service.files.mount(t1)
            assert _permission_error(fs_on._permissions, "read", fs_on.backend, f"/knowledge/{rw_id}/experience/ledger.md") is None
            assert _permission_error(fs_on._permissions, "write", fs_on.backend, f"/knowledge/{rw_id}/experience/ledger.md") is not None
            assert "experience_record_ledger" in {tool.name for tool in bot_tools(service, t1)}

            await service.bots.experience.record_ledger(
                WORKSPACE,
                service.bots.entry(WORKSPACE, bot1_id, "bot"),
                turn_id=t1["id"],
                hypothesis="H1",
                done="Backtest A",
                result="Sharpe 1.4",
                event="backtest",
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

            service.runtime_card(
                turn_ask,
                {
                    "id": "summary_bt_481",
                    "type": "summary",
                    "title": "CSI 300 Index Enhancement",
                    "subtitle": "Backtest 481",
                    "openTarget": {"module": "quant", "panelType": "quant.main", "objectId": "run-481"},
                    "keyNumbers": [
                        {"label": "Annual return", "value": "11.6", "unit": "%", "direction": "up"},
                        {"label": "Sharpe", "value": "0.94", "unit": "", "direction": "up"},
                    ],
                },
            )
            assert not hasattr(service.bots.experience, "on_turn_finished")
            await service.bots.experience.record_ledger(
                WORKSPACE,
                bot_ask,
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

            base_now = time.time()
            for r in range(3):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE,
                    bot_ask,
                    text="Always include funding rates in perp backtests",
                    when="Crypto perps · 1h",
                    task_id="task-single",
                    run_id=f"run-s{r}",
                    turn=turn_ask,
                    now=base_now - 3600 + r * 60,
                )
                assert res["promoted"] is False
                assert res["approvalRequested"] is False

            res_ask = await service.bots.experience.record_lesson(
                WORKSPACE,
                bot_ask,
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
            await service.decide(approval_id, WORKSPACE, 1, "allow")
            lessons_after_approve = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            assert sum(1 for item in lessons_after_approve if item["loaded"]) == 1

            for idx, task_id in enumerate(("task-a", "task-a", "task-b")):
                res_auto = await service.bots.experience.record_lesson(
                    WORKSPACE,
                    bot_auto,
                    text="Use historical CSI 300 members by date",
                    when="CSI 300 · daily",
                    task_id=task_id,
                    run_id=f"run-m{idx}",
                    turn=turn_auto,
                    now=base_now + idx * 10,
                )
            assert res_auto["promoted"] is True
            assert res_auto["cardId"]
            await service.card_decision(
                "experience_decision",
                {"conversationId": line_auto, "cardId": res_auto["cardId"], "direction": "undo"},
                WORKSPACE,
            )
            assert sum(1 for item in parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8")) if item["loaded"]) == 1
            await service.card_decision(
                "experience_decision",
                {"conversationId": line_auto, "cardId": res_auto["cardId"], "direction": "redo"},
                WORKSPACE,
            )
            assert sum(1 for item in parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8")) if item["loaded"]) == 2

            for n in range(15):
                for occ_i, task_id in enumerate((f"cap-t1-{n}", f"cap-t2-{n}", f"cap-t2-{n}")):
                    await service.bots.experience.record_lesson(
                        WORKSPACE,
                        bot_auto,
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

            old_ts = base_now - 45 * 86400
            await service.bots.experience.record_lesson(
                WORKSPACE,
                bot_auto,
                text="Baostock times out at night",
                when="Baostock",
                task_id="old-task",
                run_id="run-old",
                now=old_ts,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE,
                bot_auto,
                text="Duplicate funding check rule for perps",
                when="Perps",
                task_id="dup-1",
                run_id="run-d1",
                now=base_now + 200,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE,
                bot_auto,
                text="Duplicate funding check rule for perps!",
                when="Perps",
                task_id="dup-2",
                run_id="run-d2",
                now=base_now + 201,
            )
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot_auto, tmp_path / "workspace", now=base_now + 300) is False
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot_auto, tmp_path / "workspace", now=base_now + 8000) is True

            lessons_pre_consolidate = (ws_exp / "lessons.md").read_text(encoding="utf-8")
            report = await service.bots.experience.consolidate(WORKSPACE, bot_auto_id, now=base_now + 8000, force=False)
            assert report["ran"] is True
            assert report["backupId"]
            assert report["stale"] >= 1
            assert report["ledgerUntouched"] is True
            assert (ws_exp / "ledger.md").read_text(encoding="utf-8") == ledger_before
            assert {p.name for p in ws_exp.iterdir()} == {"lessons.md", "ledger.md"}
            assert report["backupId"] in service.bots.experience._log_path(ws_exp).read_text(encoding="utf-8")
            second = await service.bots.experience.consolidate(WORKSPACE, bot_auto_id, now=base_now + 9000, force=False)
            assert second["ran"] is False and second["reason"] == "no_new_notes"

            rb = await service.bots.experience.rollback(WORKSPACE, bot_auto_id)
            assert rb["rolledBackTo"] == report["backupId"]
            assert (ws_exp / "lessons.md").read_text(encoding="utf-8") == lessons_pre_consolidate

    asyncio.run(scenario())


def test_clean_knowledge_folder_only_two_markdown_files_and_external_edits(tmp_path):
    """Knowledge folder contains ONLY lessons.md and ledger.md; internal state/backups/logs
    live in Agent's private experience_state directory."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "CleanBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Backtest")
            ws_exp = tmp_path / "workspace" / "experience"
            now = time.time()

            await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H", done="Run", result="Sharpe 1.2", turn=turn, now=now
            )
            for i in range(5):
                lesson_ts = (now - 40 * 86400) if i == 0 else (now + i)
                await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text=f"Rule {i}", when="FX", task_id=f"t-{i}", run_id=f"r-{i}", turn=turn, now=lesson_ts
                )
            report = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=now + 8000, force=False)
            assert report["ran"] is True
            await service.bots.experience.rollback(WORKSPACE, bot_id)

            assert {p.name for p in ws_exp.iterdir()} == {"lessons.md", "ledger.md"}
            assert not (ws_exp / ".lessons.json").exists()
            assert not (ws_exp / ".state.json").exists()
            assert not (ws_exp / ".backups").exists()
            assert not (ws_exp / "consolidation.log.md").exists()

            state_dir = service.bots.experience._state_dir(ws_exp)
            assert state_dir.is_relative_to(service.root / "experience_state")
            assert (state_dir / "lessons_meta.json").is_file()
            assert (state_dir / "state.json").is_file()
            assert (state_dir / "consolidation.log.md").is_file()
            assert (state_dir / "backups").is_dir()

            (ws_exp / "lessons.md").unlink()
            read_after_delete = await service.bots.experience.read(WORKSPACE, bot_id)
            assert read_after_delete["lessonsCount"] == 0
            assert read_after_delete["lessons"] == []

            import modules.agent.backend.files as files_mod

            assert not hasattr(files_mod, "PROTECTED_EXPERIENCE_FILES")
            assert not hasattr(files_mod, "is_protected_experience_path")

    asyncio.run(scenario())


def test_natural_trigger_no_mechanical_hook_quiet_tail_cards_and_contradicted_demote(tmp_path):
    """Routine chat writes nothing; natural record_ledger/record_lesson emit quiet experience_note tail cards;
    contradicted lessons demote out of standing."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="BTC is at $95,000.")]) as (service, _):
            assert not hasattr(service.bots.experience, "on_turn_finished")
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "NaturalBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)

            await service.send(line_id, WORKSPACE, "What is BTC price?", include_view=False)
            await settled(service, line_id)
            ws_exp = tmp_path / "workspace" / "experience"
            assert not (ws_exp / "ledger.md").exists()
            assert not (ws_exp / "lessons.md").exists()

            turn = service.store.new_turn(line_id, WORKSPACE, "Compare momentum variants")
            led = await service.bots.experience.record_ledger(
                WORKSPACE,
                bot,
                turn_id=turn["id"],
                hypothesis="20d beats 5d",
                done="Compared 20d vs 5d",
                result="20d Sharpe 1.5 vs 0.8",
                turn=turn,
            )
            assert led["appended"] is True
            assert led.get("cardId")
            les = await service.bots.experience.record_lesson(
                WORKSPACE,
                bot,
                text="Avoid 5m noise on daily trend filters",
                when="Crypto trend",
                task_id="task-1",
                run_id="run-1",
                turn=turn,
            )
            assert les.get("cardId")
            cards = [
                json.loads(r[0])
                for r in service.store.db.execute("SELECT value FROM cards WHERE turn_id=?", (turn["id"],))
            ]
            note_cards = [c for c in cards if c["type"] == "experience_note"]
            assert {c["file"] for c in note_cards} == {"ledger", "lessons"}

            lid = les["lesson"]["id"]
            await service.bots.experience.set_standing(WORKSPACE, bot_id, lid, loaded=True)
            assert any(x["id"] == lid and x["loaded"] for x in parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8")))
            await service.bots.experience.record_lesson(
                WORKSPACE,
                bot,
                text="Avoid 5m noise on daily trend filters",
                when="Crypto trend",
                task_id="task-9",
                run_id="run-9",
                lesson_id=lid,
                state="contradicted",
                note="5m filter helped in high-vol regime",
                turn=turn,
            )
            parsed = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            updated = next(x for x in parsed if x["id"] == lid)
            assert updated["state"] == "contradicted"
            assert updated["loaded"] is False

    asyncio.run(scenario())


def test_semantic_idle_consolidation_thresholds_model_merge_and_rollback(tmp_path):
    """Consolidation requires >=5 new records AND >=2h idle, calls the Bot's configured model
    to semantically merge synonyms, preserves ledger.md verbatim, and rolls back cleanly."""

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
                WORKSPACE, bot, turn_id="t-led", hypothesis="Base", done="Backtest", result="OK", now=base
            )
            ledger_before = (ws_exp / "ledger.md").read_text(encoding="utf-8")

            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="A股回测必须剔除ST与停牌股", when="CN equities", task_id="t1", run_id="r1", now=base + 1
            )
            await service.bots.experience.record_lesson(
                WORKSPACE,
                bot,
                text="Exclude delisted-risk and halted tickers in China A-shares",
                when="CN equities",
                task_id="t2",
                run_id="r2",
                now=base + 2,
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Old forgotten tip", when="Legacy", task_id="t-old", run_id="r-old", now=base - 40 * 86400
            )
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot, tmp_path / "workspace", now=base + 11000) is False
            skip_res = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=base + 11000, force=False)
            assert skip_res["ran"] is False and skip_res["reason"] == "too_few_records"

            await service.bots.experience.record_lesson(
                WORKSPACE,
                bot,
                text="Check overnight swap on triple-swap Wednesdays",
                when="FX CFD",
                task_id="t3",
                run_id="r3",
                now=base + 10,
            )
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot, tmp_path / "workspace", now=base + 3700) is False
            assert service.bots.experience.should_consolidate_sync(WORKSPACE, bot, tmp_path / "workspace", now=base + 7300) is True

            model_calls = []

            @asynccontextmanager
            async def semantic_model(model_id, **kwargs):
                async def invoke(messages, **ikw):
                    model_calls.append((model_id, messages))
                    return AIMessage(
                        content=json.dumps(
                            {
                                "merges": [
                                    {
                                        "keep": "L-001",
                                        "drop": ["L-002"],
                                        "text": "A股回测必须剔除ST、退市风险与停牌股",
                                        "when": "CN equities",
                                    }
                                ],
                                "updates": [],
                                "demote": [],
                            },
                            ensure_ascii=False,
                        )
                    )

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
            assert {p.name for p in ws_exp.iterdir()} == {"lessons.md", "ledger.md"}

            rb = await service.bots.experience.rollback(WORKSPACE, bot_id)
            assert rb["rolledBackTo"] == report["backupId"]
            assert (ws_exp / "lessons.md").read_text(encoding="utf-8") == lessons_before

    asyncio.run(scenario())


def test_wake_prompt_degrades_gracefully_when_folder_unbound_or_readonly(tmp_path):
    """Unbinding or switching a bot's knowledge folder to read-only must NOT crash wake_prompt_section() or Bot chat."""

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

            prompt_ok = await service.bots.experience.wake_prompt_section(conv)
            assert "Experience" in prompt_ok

            with service.store.transaction():
                service.store.db.execute("UPDATE knowledge_folders SET writable=0 WHERE id=?", (fid,))
            assert await service.bots.experience.wake_prompt_section(conv) == ""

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


def test_promotion_approval_atomicity_dedup_turn_state_and_expiry(tmp_path):
    """Standalone promotion approvals deduplicate per (botId, lessonId), commit atomically,
    never overwrite finished turn state, and never wake finished conversations on expiry."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "AskPromBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            now = time.time()

            turn = service.store.new_turn(line_id, WORKSPACE, "Run check", wake={"kind": "schedule"})
            for idx, tid in enumerate(("t1", "t1", "t2")):
                res1 = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text="Verify FX conversion pairs", when="CFD", task_id=tid, run_id=f"r{idx}", turn=turn, now=now + idx
                )
            assert res1["approvalRequested"] is True
            first_approval_id = res1["approvalId"]
            assert service.store.approval(first_approval_id, WORKSPACE)["expiresAt"] is None

            res2 = await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Verify FX conversion pairs", when="CFD", task_id="t3", run_id="r3", turn=turn, now=now + 10
            )
            assert res2["approvalRequested"] is True
            assert res2["approvalId"] == first_approval_id
            assert res2.get("deduplicated") is True
            waiting_count = service.store.db.execute(
                "SELECT COUNT(*) FROM approvals WHERE state='waiting' AND json_extract(value,'$.action')='experience_promote_lesson'"
            ).fetchone()[0]
            assert waiting_count == 1

            normal_appr = service.store.request_approval(
                turn["id"], "tc_normal", "call_normal", "write_file", {"file_path": "/workspace/a.txt"}, {"risks": ["write"]}
            )
            assert service.store.turn(turn["id"])["state"] == "waiting_approval"
            service.store.decide(normal_appr["id"], WORKSPACE, 1, "allow")
            assert service.store.turn(turn["id"])["state"] == "running"

            service.store.state(turn["id"], "completed")

            for i in range(STANDING_LIMIT):
                r_cap = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text=f"Standing cap rule {i}", when="All", task_id=f"cap-{i}", run_id=f"rc-{i}", now=now + 20 + i
                )
                await service.bots.experience.set_standing(WORKSPACE, bot_id, r_cap["lesson"]["id"], loaded=True)
            with pytest.raises(ContractError):
                await service.decide(first_approval_id, WORKSPACE, 1, "allow")
            still_waiting = service.store.approval(first_approval_id, WORKSPACE)
            assert still_waiting["state"] == "waiting"
            assert still_waiting["version"] == 1
            assert service.store.turn(turn["id"])["state"] == "completed"

            scheduled_calls = []
            orig_schedule = service.schedule
            service.schedule = lambda cid, **kw: scheduled_calls.append((cid, kw))
            try:
                appr_val = service.store.approval(first_approval_id, WORKSPACE)
                appr_val["expiresAt"] = now - 60
                with service.store.transaction():
                    service.store.db.execute("UPDATE approvals SET value=? WHERE id=?", (json.dumps(appr_val), first_approval_id))
                service.bots.worker.tick(WORKSPACE, now + 100, False, [], {})
                expired_appr = service.store.approval(first_approval_id, WORKSPACE)
                assert expired_appr["state"] == "expired"
                assert service.store.turn(turn["id"])["state"] == "completed"
                assert scheduled_calls == []
            finally:
                service.schedule = orig_schedule

    asyncio.run(scenario())


def test_experience_zero_lessons_multi_ledger_permissions_schema_and_proxy_errors(tmp_path):
    """Verify 0-lesson skip, multi-experiment per turn ledger, CreateBot schema fields,
    files.py mount permissions, trimming compaction boundary, and proxy error mapping."""
    import httpx
    from deepagents.middleware.filesystem import _check_fs_permission
    from langchain_core.messages import HumanMessage, ToolMessage

    from modules.agent.backend.action_inputs import CreateBot
    from modules.agent.backend.providers.errors import provider_error, transport_proxy_url
    from modules.agent.backend.trimming import ContextTrimmer

    parsed = CreateBot(op="create", name="ExpBot", experienceMode="auto", experienceFolder="/workspace")
    assert parsed.experienceMode == "auto" and parsed.experienceFolder == "/workspace"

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
                WORKSPACE,
                {"name": "MultiExp", "duty": "Research", "experienceMode": "auto", "experienceFolder": f"/knowledge/{fid}"},
            )["id"]
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Run two experiments")

            assert not (ext_dir / "experience").exists()
            _backend, middleware = await service.files.mount(turn)
            assert not (ext_dir / "experience").exists()
            assert _check_fs_permission(middleware._permissions, "write", f"/knowledge/{fid}/experience/lessons.md") == "deny"
            assert _check_fs_permission(middleware._permissions, "read", f"/knowledge/{fid}/experience/lessons.md") == "allow"

            empty_res = await service.bots.experience.consolidate(WORKSPACE, bot_id, force=True)
            assert empty_res == {"ran": False, "reason": "no_lessons"}
            assert not (ext_dir / "experience" / "lessons.md").exists()

            r1 = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H1", done="Exp 1", result="Sharpe 1.1", run_label="run-1"
            )
            r2 = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H2", done="Exp 2", result="Sharpe 1.4", run_label="run-2"
            )
            r2_dup = await service.bots.experience.record_ledger(
                WORKSPACE, bot, turn_id=turn["id"], hypothesis="H2", done="Exp 2", result="Sharpe 1.4", run_label="run-2"
            )
            assert r1["appended"] is True and r2["appended"] is True and r2_dup["appended"] is False

            conv = service.store.create(WORKSPACE, kind="chat", title="TrimTest", model="m1")
            service.store.configure_defaults({"idleCompact": True, "idleCompactMinutes": 1}, WORKSPACE, kind="chat")
            t1 = service.store.new_turn(conv["id"], WORKSPACE, "turn 1")
            service.store.save_turn({**t1, "state": "completed", "finishedAt": 1000.0})
            t2 = service.store.new_turn(conv["id"], WORKSPACE, "turn 2")
            trimmer = ContextTrimmer(service, t2)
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
            service.bots.worker.schedule_idle_consolidation(WORKSPACE, 2001.0, entries)
            assert service.bots.worker.consolidators.get(WORKSPACE) is bg
            release.set()
            await bg
            assert WORKSPACE not in service.bots.worker.consolidators

    asyncio.run(scenario())


def test_invalidate_approvals_exempts_experience_promote_lesson(tmp_path):
    """Stopping or timing out a turn must NOT interrupt standalone experience_promote_lesson cards."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            conv = service.store.create(WORKSPACE, kind="chat", title="promo", model="m1")
            turn = service.store.new_turn(conv["id"], WORKSPACE, "hi")
            regular = service.store.request_approval(
                turn["id"], "call-1", "req-1", "chart.write_chart", {"op": "create"}, {"risks": ["write"]}
            )
            promo = service.store.request_approval(
                turn["id"],
                "call-2",
                "req-2",
                "experience_promote_lesson",
                {"botId": "b1", "lessonId": "L1"},
                {"risks": ["write"]},
                pause_turn=False,
            )
            service.store.invalidate_approvals(turn["id"], "stopped")
            assert service.store.approval(regular["id"], WORKSPACE)["state"] == "interrupted"
            assert service.store.approval(promo["id"], WORKSPACE)["state"] == "waiting"

    asyncio.run(scenario())


def test_experience_promotion_concurrency_summary_manual_edit_rollback_and_hygiene(tmp_path, monkeypatch):
    """Verify decide_promotion TOCTOU lock, async cached summary, manual lessons.md edit preserving meta,
    0-change consolidation skip, pre-rollback backup, experience_md rules, null experienceFolder,
    workspace_copy *.tmp handling, LAN local direct policy, and log redaction."""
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

    parsed = parse_lessons_markdown(
        "## Always loaded (1 / 12)\n\n"
        "| ID | Lesson | Holds when | State | In 30 days | Last seen | Runs |\n"
        "|---|---|---|---|---|---|---|\n"
        "| L-001 | Check fees | Crypto | verified (see note (v2)) | 3 times · 2 tasks | 2026-01-01 | r1 |\n"
    )
    assert parsed[0]["note"] == "see note (v2)"

    lessons_list: list[dict] = []
    entry, *_ = upsert_lesson(
        lessons_list,
        bot_id="b1",
        text="Bad pattern",
        when="FX",
        task_id="t1",
        run_id="r1",
        source="bot:b1",
        state="contradicted",
        lesson_id=None,
        note="refuted",
        supersedes_id=None,
        ts=1000.0,
        auto_promote=False,
    )
    assert entry["occurrences"] == []
    entry2, *_ = upsert_lesson(
        lessons_list,
        bot_id="b1",
        text="Good pattern",
        when="FX",
        task_id="t1",
        run_id="r1",
        source="bot:b1",
        state="pending",
        lesson_id=None,
        note="",
        supersedes_id=None,
        ts=1000.0,
        auto_promote=False,
    )
    assert len(entry2["occurrences"]) == 1
    upsert_lesson(
        lessons_list,
        bot_id="b1",
        text="Good pattern",
        when="FX",
        task_id="t2",
        run_id="r2",
        source="bot:b1",
        state="superseded",
        lesson_id=entry2["id"],
        note="replaced",
        supersedes_id=None,
        ts=1010.0,
        auto_promote=False,
    )
    assert len(entry2["occurrences"]) == 1

    l1 = {"id": "L-001", "text": "Original 1", "when": "FX", "state": "pending", "note": "", "loaded": False, "date": "2026-01-01", "runs": [], "occurrences": []}
    l2 = {"id": "L-002", "text": "Original 2", "when": "FX", "state": "pending", "note": "", "loaded": False, "date": "2026-01-01", "runs": [], "occurrences": []}
    snap_sigs = {l1["id"]: lesson_signature(l1), l2["id"]: lesson_signature(l2)}
    l1["text"] = "User edited L-001 concurrently"
    plan = {"merges": [{"keep": "L-001", "drop": ["L-002"], "text": "Stale merge"}]}
    out, merged_n, _, _ = apply_consolidation_items([l1, l2], plan, snap_sigs, 1770000000.0)
    assert merged_n == 0
    assert {item["id"] for item in out} == {"L-001", "L-002"}
    assert out[0]["text"] == "User edited L-001 concurrently"

    assert _redact_url_creds("ProxyError http://user:s3cret@127.0.0.1:7890 failed") == "ProxyError http://***@127.0.0.1:7890 failed"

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

    assert is_local_network("http://192.168.1.50:11434") is True
    assert is_local_network("http://10.0.0.5:1234") is True
    assert is_local_network("http://127.0.0.1:11434") is True
    assert is_local_network("http://192.0.2.1:1") is False

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            null_bot_id = service.bots.make_bot(
                WORKSPACE, {"name": "NullExpBot", "duty": "Check", "experienceFolder": None, "look": None}
            )["id"]
            assert service.bots.entry(WORKSPACE, null_bot_id, "bot")["experienceFolder"] == "/workspace"

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "RaceBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            line_id = service.bots.line(WORKSPACE, bot, bot_id)
            turn = service.store.new_turn(line_id, WORKSPACE, "Promote race")
            now = time.time()

            for i, tid in enumerate(("t1", "t2", "t2")):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE, bot, text="Verify tick size before placing stops", when="FX", task_id=tid, run_id=f"r-{i}", turn=turn, now=now + i
                )
            assert res["approvalRequested"] is True
            approval_id = res["approvalId"]
            approval = service.store.approval(approval_id, WORKSPACE)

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
            assert lessons_after[0]["loaded"] is True

            listed = await bots_api.dispatch(service.bots, WORKSPACE, "list", {})
            race_bot = next(b for b in listed["bots"] if b["id"] == bot_id)
            assert race_bot["experience"]["lessonsCount"] == 1
            assert race_bot["experience"]["standingCount"] == 1
            state_json = service.bots.experience._read_json(service.bots.experience._state_dir(ws_exp) / "state.json")
            assert "summaryCache" in state_json

            meta_before = service.bots.experience._read_json(service.bots.experience._lessons_meta_path(ws_exp))
            assert len(meta_before["lessons"]) == 1
            await service.bots.experience.save_file(WORKSPACE, bot_id, "lessons", "# Working notes\nDrafting new rules.\n")
            meta_after = service.bots.experience._read_json(service.bots.experience._lessons_meta_path(ws_exp))
            assert meta_after == meta_before

            saved_bullets = await service.bots.experience.save_file(
                WORKSPACE,
                bot_id,
                "lessons",
                "## Always loaded\n- L-001: Always check slippage\n\n## The rest\n- L-002: Log fill latency\n",
            )
            assert saved_bullets["lessonsCount"] == 2
            assert saved_bullets["standingCount"] == 1

            backups_before = len(service.bots.experience.list_backups(ws_exp))
            no_chg = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=now + 100, force=True)
            assert no_chg["ran"] is False and no_chg["reason"] == "no_changes"
            assert len(service.bots.experience.list_backups(ws_exp)) == backups_before

            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Stale legacy rule", when="EQ", task_id="old", run_id="r-old", now=now - 45 * 86400
            )
            did_consolidate = await service.bots.experience.consolidate(WORKSPACE, bot_id, now=now + 200, force=True)
            assert did_consolidate["ran"] is True
            backups_after_c = len(service.bots.experience.list_backups(ws_exp))
            rb = await service.bots.experience.rollback(WORKSPACE, bot_id, did_consolidate["backupId"])
            assert rb["rolledBackTo"] == did_consolidate["backupId"]
            assert rb.get("preRollbackBackupId")
            assert len(service.bots.experience.list_backups(ws_exp)) == backups_after_c + 1

    asyncio.run(scenario())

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

            cat.put_connection(
                {
                    "id": "lan-ollama",
                    "name": "LAN",
                    "providerId": "ollama",
                    "kind": "local",
                    "protocol": "ollama",
                    "baseUrl": "http://192.168.1.50:11434",
                }
            )
            cat.put_model({"id": "lan-m", "connectionId": "lan-ollama", "model": "qwen", "contextWindow": 8192, "tools": True})
            async with rt.model("lan-m") as lease:
                assert lease.route.loopback is True
            cat.close()
            led.close()
        finally:
            sdk_network.set_global_proxy_policy({"mode": "system"})

    asyncio.run(lan_scenario())


def test_decide_promotion_rollback_restores_pending_state_and_loaded_false(tmp_path):
    """When store.decide fails inside decide_promotion, rollback restores BOTH loaded=False AND state='pending'."""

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
                    WORKSPACE, bot, text="Keep stop buffer wide around CPI", when="FX", task_id=tid, run_id=f"r-{i}", turn=turn, now=now + i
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
    """delete_state_sync waits for active locked writer before rmtree and never mutates _async_locks in worker thread."""
    from modules.agent.backend.bots.experience_store import ExperienceStore

    store = ExperienceStore(tmp_path / "agent_root")
    exp_dir = tmp_path / "ws" / "experience"
    exp_dir.mkdir(parents=True)
    with store.locked(exp_dir):
        store.write_json(store.state_path(exp_dir), {"lastNoteAt": 1.0})
    sdir = store.state_dir(exp_dir)
    assert sdir.is_dir()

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
        assert not delete_done.wait(timeout=0.1)
        release_lock.set()
        t_hold.join(timeout=2.0)
        t_del.join(timeout=2.0)
        assert delete_done.is_set()
        assert not sdir.exists()
        assert key in store._async_locks
        store.drop_async_lock(exp_dir)
        assert key not in store._async_locks

    asyncio.run(scenario())


def test_parse_lessons_markdown_avoids_duplicate_ids_with_mixed_explicit_and_implicit_bullets():
    """Mixing explicit L-NNN and implicit bullet items never generates duplicate IDs."""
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


def test_lessons_md_user_edits_preserved_across_save_record_and_consolidate(tmp_path):
    """lessons.md is authoritative when present, preserving manual edits, reordering, Always loaded moves,
    additions, deletions, and clearing while merging occurrences/source from internal metadata."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "EditorBot", "duty": "Research"})["id"]
            await service.bots.patch(WORKSPACE, bot_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            bot = service.bots.entry(WORKSPACE, bot_id, "bot")
            ws_exp = tmp_path / "workspace" / "experience"
            now = time.time()

            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Lesson one original", when="Scope A", task_id="task-1", run_id="run-1", source="bot:custom_source", now=now - 100
            )
            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Lesson two to delete", when="Scope B", task_id="task-2", run_id="run-2", now=now - 90
            )

            edited_md = "\n".join(
                [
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
                ]
            )
            saved = await service.bots.experience.save_file(WORKSPACE, bot_id, "lessons", edited_md)
            assert saved["lessonsCount"] == 2
            assert saved["standingCount"] == 1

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

            await service.bots.experience.record_lesson(
                WORKSPACE, bot, text="Third lesson added later", when="Scope C", task_id="task-3", run_id="run-3", now=now
            )
            after_record = parse_lessons_markdown((ws_exp / "lessons.md").read_text(encoding="utf-8"))
            ids_after = [item["id"] for item in after_record]
            assert "L-002" not in ids_after
            assert "L-001" in ids_after and "L-099" in ids_after
            l1 = next(item for item in after_record if item["id"] == "L-001")
            assert l1["loaded"] is True
            assert l1["text"] == "Lesson one refined by user"

            cleared = await service.bots.experience.save_file(WORKSPACE, bot_id, "lessons", "")
            assert cleared["lessonsCount"] == 0
            assert cleared["standingCount"] == 0
            meta_cleared = json.loads(service.bots.experience._lessons_meta_path(ws_exp).read_text(encoding="utf-8"))
            assert meta_cleared["lessons"] == []

    asyncio.run(scenario())


def test_quiet_no_reply_experience_approvals_notices_and_restart_survival(tmp_path):
    """Standalone Ask-first promotion approvals and Auto undo cards survive NO_REPLY (quiet) runs,
    surface in thread/project_bot/worker.finish(needsYou), and survive ConversationStore.recover()."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            notifications: list[tuple] = []

            async def fake_notify(ws, bot_id, line_id, kind, key, text, *, run=None):
                notifications.append((ws, bot_id, line_id, kind, key, text, run))

            service.bots.notify = fake_notify

            ask_id = service.bots.make_bot(WORKSPACE, {"name": "QuietAskBot", "duty": "Watch"})["id"]
            await service.bots.patch(WORKSPACE, ask_id, {"experienceMode": "ask", "experienceFolder": "/workspace"})
            ask_bot = service.bots.entry(WORKSPACE, ask_id, "bot")
            ask_line = service.bots.line(WORKSPACE, ask_bot, ask_id)

            wake_id = service.bots.worker.queue(
                WORKSPACE, ask_id, ask_id, ask_line, {"kind": "schedule", "routine": "Nightly"}, "Check signals", time.time()
            )
            turn = service.store.new_turn(ask_line, WORKSPACE, "Check signals", wake={"kind": "schedule"})
            with service.store.transaction():
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (turn["id"], wake_id))

            now = time.time()
            for idx, task_id in enumerate(("t1", "t1", "t2")):
                res = await service.bots.experience.record_lesson(
                    WORKSPACE, ask_bot, text="Always check margin requirement", when="Futures", task_id=task_id, run_id=f"r{idx}", turn=turn, now=now + idx
                )
            assert res["approvalRequested"] is True
            approval_id = res["approvalId"]

            service.store.card(
                ask_line,
                turn["id"],
                {"id": "ans_quiet_ask", "type": "answer", "role": "assistant", "text": "NO_REPLY", "references": [], "sources": []},
            )
            service.store.state(turn["id"], "completed")

            await service.bots.worker.finish(WORKSPACE)
            wake_row = service.store.db.execute("SELECT result FROM bot_wakes WHERE id=?", (wake_id,)).fetchone()
            assert wake_row["result"] == "quiet"
            assert any(n[1] == ask_id and n[3] == "needsYou" and n[4] == approval_id for n in notifications)

            proj_before = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, ask_id, "bot"), tmp_path / "workspace")
            assert proj_before["state"] == "approval"

            ask_thread = thread(service.bots, WORKSPACE, ask_id)
            assert len(ask_thread["blocks"]) == 1
            cards = ask_thread["blocks"][0]["snapshot"]["cards"]
            assert any(c["type"] == "approval" and c["id"] == approval_id for c in cards)
            assert not any(c.get("role") == "assistant" and c.get("text", "").strip() == "NO_REPLY" for c in cards)

            service.store.recover()
            recovered = service.store.approval(approval_id, WORKSPACE)
            assert recovered["state"] == "waiting"

            await service.decide(approval_id, WORKSPACE, recovered["version"], "allow")
            proj_after = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, ask_id, "bot"), tmp_path / "workspace")
            assert proj_after["state"] == "idle"
            assert proj_after["experience"]["standingCount"] == 1

            auto_id = service.bots.make_bot(WORKSPACE, {"name": "QuietAutoBot", "duty": "Watch"})["id"]
            await service.bots.patch(WORKSPACE, auto_id, {"experienceMode": "auto", "experienceFolder": "/workspace"})
            auto_bot = service.bots.entry(WORKSPACE, auto_id, "bot")
            auto_line = service.bots.line(WORKSPACE, auto_bot, auto_id)

            w_promo = service.bots.worker.queue(
                WORKSPACE, auto_id, auto_id, auto_line, {"kind": "schedule", "routine": "Nightly"}, "Auto check", time.time()
            )
            t_promo = service.store.new_turn(auto_line, WORKSPACE, "Auto check", wake={"kind": "schedule"})
            with service.store.transaction():
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (t_promo["id"], w_promo))
            for idx, task_id in enumerate(("a1", "a1", "a2")):
                res_auto = await service.bots.experience.record_lesson(
                    WORKSPACE, auto_bot, text="Normalize timestamps to UTC ms", when="All markets", task_id=task_id, run_id=f"ar{idx}", turn=t_promo, now=now + 10 + idx
                )
            assert res_auto["promoted"] is True
            service.store.card(
                auto_line,
                t_promo["id"],
                {"id": "ans_quiet_auto", "type": "answer", "role": "assistant", "text": "NO_REPLY", "references": [], "sources": []},
            )
            service.store.state(t_promo["id"], "completed")

            w_plain = service.bots.worker.queue(
                WORKSPACE, auto_id, auto_id, auto_line, {"kind": "schedule", "routine": "Nightly"}, "Plain quiet check", time.time() + 1
            )
            t_plain = service.store.new_turn(auto_line, WORKSPACE, "Plain quiet check", wake={"kind": "schedule"})
            with service.store.transaction():
                service.store.db.execute("UPDATE bot_wakes SET turn_id=? WHERE id=?", (t_plain["id"], w_plain))
            service.store.card(
                auto_line,
                t_plain["id"],
                {"id": "ans_plain_quiet", "type": "answer", "role": "assistant", "text": "NO_REPLY", "references": [], "sources": []},
            )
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
    """Auto-grant only scopes read access to /knowledge/<id>/experience, avoids eager mkdir on mount,
    and blocks raw file-tool writes to experience/**."""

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

            _, fs = await service.files.mount(turn)
            assert not (shared_dir / "experience").exists()
            assert _permission_error(fs._permissions, "read", fs.backend, f"/knowledge/{rw_id}/experience/ledger.md") is None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/experience/ledger.md") is not None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/experience/lessons.md") is not None
            assert _permission_error(fs._permissions, "read", fs.backend, f"/knowledge/{rw_id}/secret.txt") is not None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/secret.txt") is not None
            assert _permission_error(fs._permissions, "read", fs.backend, f"/knowledge/{rw_id}/other/doc.md") is not None
            assert _permission_error(fs._permissions, "write", fs.backend, f"/knowledge/{rw_id}/other/doc.md") is not None

            assert service.decision(turn, "write_file", ["write"], target="/workspace/experience/lessons.md") == "run"
            assert service.decision(turn, "edit_file", ["write"], target="/workspace/experience/ledger.md") == "run"

    asyncio.run(scenario())


def test_experience_off_zero_disk_io(tmp_path):
    """summary_sync performs zero disk I/O when experienceMode == 'off'."""

    async def scenario():
        ws_dir = tmp_path / "workspace"
        ws_dir.mkdir(parents=True, exist_ok=True)
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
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

    asyncio.run(scenario())
