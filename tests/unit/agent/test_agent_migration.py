"""Unit tests for Agent declarative configuration migration hooks."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import time
from pathlib import Path

import pytest
from talyx_sdk import ContractError
from talyx_sdk.contract import build
from talyx_sdk.migration import PostImportContext

from host.migration.archive import matches_workspace_light_path
from modules.agent.backend import entry
from modules.agent.backend.activities import Activities
from modules.agent.backend.bots.experience_store import ExperienceStore
from modules.agent.backend.bots.service import Bots
from modules.agent.backend.changes import Changes
from modules.agent.backend.completions import Completions
from modules.agent.backend.files import Files
from modules.agent.backend.history import History
from modules.agent.backend.knowledge import AgentKnowledge
from modules.agent.backend.memory import MemoryService
from modules.agent.backend.migration import (
    CHAT_HISTORY_EXTRA,
    EXTRA_REPLACE_PATHS,
    PRESERVE_PATHS,
    REPLACE_PATHS,
    WORKSPACE_LIGHT_PATHS,
    make_migration_handlers,
)
from modules.agent.backend.permissions import ConversationPermissions
from modules.agent.backend.providers.catalog import ProviderCatalog
from modules.agent.backend.search import SearchService
from modules.agent.backend.store import ConversationStore
from modules.agent.backend.usage import UsageLedger

WORKSPACE = "ws_mig_1"
FAKE_OPENAI_KEY = "sk-test-super-secret-openai-99887766"
FAKE_TAVILY_KEY = "tvly-test-super-secret-tavily-55443322"


class _FakePlatform:
    def __init__(self, data_dir: Path, user_dir: Path, secrets: dict[str, str] | None = None):
        self._data_dir = data_dir
        self._user_dir = user_dir
        self._secrets = dict(secrets or {})

    async def storage(self) -> dict[str, str]:
        return {
            "dataDir": str(self._data_dir),
            "userDir": str(self._user_dir),
            "environmentsDir": str(self._data_dir.parent / "envs"),
            "modulesDir": str(self._user_dir.parent / "installed-modules"),
        }

    async def secret(self, key: str) -> str | None:
        return self._secrets.get(key)

    async def secret_configured(self, key: str) -> bool:
        return bool(self._secrets.get(key))


class _FakeContext:
    def __init__(self, data_dir: Path, user_dir: Path, secrets: dict[str, str] | None = None):
        from types import SimpleNamespace

        from talyx_sdk.process import Codec

        self.module_id = "agent"
        self.platform = _FakePlatform(data_dir, user_dir, secrets)
        self.events: list[tuple[dict, bytes]] = []
        self.process = SimpleNamespace(
            send=lambda header, payload: self.events.append((header, payload)),
            codec=lambda schema: Codec(schema),
            module=entry.module,
        )


class _MiniService:
    """Minimal real-storage AgentService bundle without network/LangGraph startup."""

    def __init__(self, ctx: _FakeContext, data_dir: Path, user_dir: Path):
        self.ctx = ctx
        self.root = data_dir
        self.user_root = user_dir
        self.store = ConversationStore(data_dir)
        self.memory = MemoryService(self.store)
        self.permissions = ConversationPermissions(self.store)
        self.changes = Changes(self)
        self.history = History(self)
        self.files = Files(self)
        self.catalogue = ProviderCatalog(data_dir / "models.sqlite")
        self.usage = UsageLedger(data_dir / "usage.sqlite")
        self.search = SearchService(
            data_dir / "search.json",
            ctx.platform.secret,
            self.usage,
            catalog=self.catalogue,
        )
        self.knowledge = AgentKnowledge(self)
        self.completions = Completions(self)
        self.activities = Activities(self)
        self.bots = Bots(self)

    def update_conversation(self, conversation_id, workspace, changes):
        return self.store.update(conversation_id, workspace, changes)

    def close(self) -> None:
        self.store.close()
        self.catalogue.close()
        self.usage.close()


def _seed_agent_state(root: Path) -> dict:
    data_dir = root / "data"
    user_dir = root / "user"
    ws_dir = root / "workspaces" / WORKSPACE
    kf_in_ws = ws_dir / "notes"
    kf_ext_keep = root / "external-keep"
    kf_ext_missing = root / "external-missing-later"
    for folder in (data_dir, user_dir, ws_dir, kf_in_ws, kf_ext_keep, kf_ext_missing):
        folder.mkdir(parents=True, exist_ok=True)

    ctx = _FakeContext(
        data_dir,
        user_dir,
        secrets={
            "model.openai": FAKE_OPENAI_KEY,
            "model.relay": "sk-relay-secret-1122",
            "search.tavily": FAKE_TAVILY_KEY,
        },
    )
    svc = _MiniService(ctx, data_dir, user_dir)

    # 1. Model connections + models + cached test results
    svc.catalogue.put_connection({
        "id": "conn_openai",
        "name": "OpenAI Official",
        "kind": "official",
        "providerId": "openai",
        "protocol": "openai",
        "baseUrl": "https://api.openai.com/v1",
        "secretRef": "model.openai",
    })
    svc.catalogue.put_connection({
        "id": "conn_relay",
        "name": "My Relay",
        "kind": "relay",
        "providerId": "openai",
        "protocol": "openai",
        "baseUrl": "https://relay.example.com/v1",
        "secretRef": "model.relay",
    })
    svc.catalogue.put_connection({
        "id": "conn_local",
        "name": "Local Ollama",
        "kind": "local",
        "providerId": "ollama",
        "protocol": "ollama",
        "baseUrl": "http://127.0.0.1:11434",
        "secretRef": None,
    })
    svc.catalogue.put_model({
        "id": "mod_gpt",
        "connectionId": "conn_openai",
        "model": "gpt-4.1",
        "contextWindow": 128000,
        "tools": True,
    })
    svc.catalogue.put_model({
        "id": "mod_relay",
        "connectionId": "conn_relay",
        "model": "gpt-4.1-mini",
        "contextWindow": 128000,
        "tools": True,
    })
    svc.catalogue.save_test("mod_gpt", svc.catalogue.fingerprint("mod_gpt"), {"state": "ok", "checks": {}})
    svc.catalogue.save_test("mod_relay", svc.catalogue.fingerprint("mod_relay"), {"state": "ok", "checks": {}})

    # 2. Search settings (Tavily)
    svc.search.configure(provider="tavily", secret_ref="search.tavily", mode="fixed")

    # 3. Runtime defaults + scoped defaults
    svc.store.configure_defaults({"modelId": "mod_gpt", "memoryTokens": 3000})
    svc.store.configure_defaults({"defaultPermission": "full"}, WORKSPACE, kind="chat")

    # 4. Global AGENTS.md & global skills
    (user_dir / "AGENTS.md").write_text("Always verify market units.\n", encoding="utf-8")
    skill_dir = user_dir / "skills" / "risk-check"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: risk-check\ndescription: Check risk\n---\nBody\n", encoding="utf-8")

    # 5. Knowledge folders
    svc.files.bind(WORKSPACE, str(kf_in_ws), True)
    svc.files.bind(None, str(kf_ext_keep), False)
    svc.files.bind(WORKSPACE, str(kf_ext_missing), False)

    # 6. Regular chat with history (turns, cards, events, approvals, calls, attachments, allowances)
    chat = svc.store.create(WORKSPACE, title="Ordinary Chat", model="mod_gpt")
    turn = svc.store.new_turn(chat["id"], WORKSPACE, "Analyze BTC trend " + ("x" * 2048))
    svc.store.call(turn["id"], "tc_1", "call_1", "market.get", {"symbols": ["BTC"]})
    approval = svc.store.request_approval(
        turn["id"], "tc_1", "call_1", "quant.run", {"id": "q1"}, {"risks": ["code"]}, pause_turn=False
    )
    svc.store.decide(approval["id"], WORKSPACE, approval["version"], "allow_conversation")
    svc.permissions.remember(svc.store.approval(approval["id"], WORKSPACE))
    svc.store.seen(chat["id"])

    att_dir = data_dir / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    att_bytes = b"sample attachment payload"
    (att_dir / "att_1").write_bytes(att_bytes)
    with svc.store.transaction():
        svc.store.db.execute(
            "INSERT INTO attachments VALUES (?,?,?)",
            ("att_1", chat["id"], json.dumps({"id": "att_1", "name": "note.txt", "mime": "text/plain", "size": len(att_bytes), "state": "complete"})),
        )

    # 7. Chat with a scheduled routine (should preserve its skeleton conversation row!)
    scheduled_chat = svc.store.create(WORKSPACE, title="Daily Brief Chat", model="mod_gpt")
    sched_chat_turn = svc.store.new_turn(scheduled_chat["id"], WORKSPACE, "Old scheduled run text")
    svc.store.state(sched_chat_turn["id"], "completed")

    # 8. Bots, section, group, routines, messages, wakes, bot tool allowance
    svc.bots.section(WORKSPACE, "", "Research")
    bot_a_id = svc.bots.make_bot(WORKSPACE, {"name": "Alpha Bot", "duty": "Track markets", "model": "mod_gpt"})["id"]
    bot_b_id = svc.bots.make_bot(WORKSPACE, {"name": "Beta Bot", "duty": "Review risk", "model": "mod_relay"})["id"]
    svc.bots.write(WORKSPACE, bot_a_id, {"section": "Research"})
    group_id = svc.bots.make_group(WORKSPACE, [bot_a_id, bot_b_id])["id"]

    bot_a_conv = svc.bots.line(WORKSPACE, svc.bots.entry(WORKSPACE, bot_a_id, "bot"), bot_a_id)
    with svc.store.transaction():
        conv_obj = svc.store.conversation(bot_a_conv)
        conv_obj["context"] = {"estimatedInputTokens": 4200, "providerInputTokens": 4200, "window": 128000}
        svc.store.save_conversation(conv_obj)
    bot_turn = svc.store.new_turn(bot_a_conv, WORKSPACE, "Bot history turn")
    bot_approval = svc.store.request_approval(
        bot_turn["id"], "tc_b1", "call_b1", "chart.write", {"id": "c1"}, {"risks": ["write"]}, pause_turn=False
    )
    svc.store.decide(bot_approval["id"], WORKSPACE, bot_approval["version"], "allow_conversation")
    svc.permissions.remember(svc.store.approval(bot_approval["id"], WORKSPACE))

    svc.bots.sources = {
        "platform.signals.events": {
            "name": "signals.events",
            "moduleName": "TALYX",
            "description": "External signals",
            "params": {
                "type": "object",
                "properties": {"channelId": {"type": ["string", "null"]}},
                "additionalProperties": False,
            },
        }
    }
    r_sched = svc.bots.save_routine(WORKSPACE, {
        "botId": bot_a_id,
        "name": "Morning Scan",
        "instruction": "Scan futures",
        "when": "Weekdays at 09:00",
        "rrule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0",
        "zone": "UTC",
        "active": True,
    })["id"]
    r_event = svc.bots.save_routine(WORKSPACE, {
        "botId": bot_a_id,
        "name": "Signal Watcher",
        "instruction": "React to external signal",
        "when": "On signal",
        "source": "platform.signals.events",
        "params": {"channelId": "sig_12345678"},
        "active": True,
    })["id"]
    with svc.store.transaction():
        ev_rule = svc.bots.routine(WORKSPACE, r_event)
        ev_rule["cursor"] = 42
        svc.bots.write_routine(WORKSPACE, ev_rule)
    r_paused = svc.bots.save_routine(WORKSPACE, {
        "botId": bot_b_id,
        "name": "Disabled Routine",
        "instruction": "Stay off",
        "when": "Daily at 10:00",
        "rrule": "FREQ=DAILY;BYHOUR=10;BYMINUTE=0",
        "zone": "UTC",
        "active": False,
    })["id"]
    r_chat = svc.bots.save_routine(WORKSPACE, {
        "conversationId": scheduled_chat["id"],
        "name": "Chat Schedule",
        "instruction": "Summarize day",
        "when": "Daily at 18:00",
        "rrule": "FREQ=DAILY;BYHOUR=18;BYMINUTE=0",
        "zone": "UTC",
        "active": True,
    })["id"]

    with svc.store.transaction():
        svc.bots.message(WORKSPACE, bot_a_id, bot_a_id, "Historical bot message")
        svc.bots.worker.queue(
            WORKSPACE, bot_a_id, bot_a_id, bot_a_conv,
            {"kind": "schedule", "routineId": r_sched, "routine": "Morning Scan"},
            "Scan futures",
            time.time(),
        )

    # 9. Memories (global, workspace, bot)
    svc.memory.write(WORKSPACE, chat["id"], "User prefers concise metrics", scope="global", frequent=True)
    svc.memory.write(WORKSPACE, chat["id"], "Workspace focuses on US equities", scope="workspace")
    svc.memory.write(WORKSPACE, bot_a_conv, "Alpha Bot checks VIX first", scope="bot")

    # 10. Experience state (workspace & knowledge folder) + .lock file
    exp_store = ExperienceStore(data_dir)
    ws_exp_dir = ws_dir / "experience"
    ws_exp_dir.mkdir(parents=True, exist_ok=True)
    exp_store.save_lessons(ws_exp_dir, [{"id": "L-001", "text": "Check earnings dates", "when": "always", "state": "verified", "loaded": True, "date": "2026-12-01"}], time.time())
    (exp_store.state_dir(ws_exp_dir) / ".lock").write_text("", encoding="utf-8")

    kf_exp_dir = kf_in_ws / "experience"
    kf_exp_dir.mkdir(parents=True, exist_ok=True)
    exp_store.update_state(kf_exp_dir, lastConsolidatedAt=1700000000.0)

    # 11. engine.sqlite (LangGraph checkpoints)
    engine_db = data_dir / "engine.sqlite"
    econn = sqlite3.connect(str(engine_db))
    try:
        econn.execute("CREATE TABLE checkpoints (thread_id TEXT PRIMARY KEY, payload BLOB)")
        econn.execute("INSERT INTO checkpoints VALUES (?, ?)", (chat["id"], b"checkpoint-bytes-" * 100))
        econn.commit()
    finally:
        econn.close()

    # 12. Preserved / excluded local-only files
    (data_dir / ".agent" / "tool_outputs").mkdir(parents=True, exist_ok=True)
    (data_dir / ".agent" / "tool_outputs" / "tc_0.txt").write_text("tool output", encoding="utf-8")
    (data_dir / "files" / chat["id"] / ".agent" / "tool_outputs").mkdir(parents=True, exist_ok=True)
    (data_dir / "files" / chat["id"] / ".agent" / "tool_outputs" / "tc_1.txt").write_text("conv output", encoding="utf-8")
    (data_dir / "result-files").mkdir(parents=True, exist_ok=True)
    (data_dir / "result-files" / "tmp.json").write_text("{}", encoding="utf-8")

    return {
        "ctx": ctx,
        "svc": svc,
        "data_dir": data_dir,
        "user_dir": user_dir,
        "ws_dir": ws_dir,
        "kf_in_ws": kf_in_ws,
        "kf_ext_keep": kf_ext_keep,
        "kf_ext_missing": kf_ext_missing,
        "chat_id": chat["id"],
        "scheduled_chat_id": scheduled_chat["id"],
        "bot_a_id": bot_a_id,
        "bot_b_id": bot_b_id,
        "bot_a_conv": bot_a_conv,
        "group_id": group_id,
        "r_sched": r_sched,
        "r_event": r_event,
        "r_paused": r_paused,
        "r_chat": r_chat,
        "ws_exp_hash": exp_store.state_dir(ws_exp_dir).name,
        "kf_exp_hash": exp_store.state_dir(kf_exp_dir).name,
    }


def test_agent_migration_declaration_and_contract():
    spec = entry.module.migration
    assert spec is not None
    assert spec.replace_paths == REPLACE_PATHS
    assert spec.preserve_paths == PRESERVE_PATHS
    assert spec.extra_replace_paths == EXTRA_REPLACE_PATHS
    assert spec.workspace_light_paths == WORKSPACE_LIGHT_PATHS

    contract = json.loads((Path(__file__).resolve().parents[3] / "modules/agent/public/contract.json").read_text(encoding="utf-8"))
    built = build(entry.module)
    assert contract["migration"] == built["migration"]

    patterns = spec.workspace_light_paths
    assert matches_workspace_light_path("AGENTS.md", patterns)
    assert matches_workspace_light_path("skills/my-skill/SKILL.md", patterns)
    assert matches_workspace_light_path("experience/lessons.md", patterns)
    assert matches_workspace_light_path("experience/nested/lessons.md", patterns)
    assert not matches_workspace_light_path("experience/ledger.md", patterns)
    assert not matches_workspace_light_path("notes/report.pdf", patterns)


def test_agent_inspect_and_pruned_export_keeps_bots_memories_settings_and_omits_secrets(tmp_path):
    seeded = _seed_agent_state(tmp_path / "src")
    handlers = make_migration_handlers(format_version=entry.module.format_version, get_service=lambda: seeded["svc"])
    try:
        inspected = asyncio.run(handlers["inspect_export"](seeded["ctx"]))
        assert inspected.formatVersion == 2
        assert inspected.estimatedBytes > 0
        assert "2 models" in inspected.summary
        assert "2 bots" in inspected.summary
        assert len(inspected.extras) == 1
        extra = inspected.extras[0]
        assert extra.id == CHAT_HISTORY_EXTRA
        assert extra.defaultSelected is False
        assert extra.estimatedBytes > 0

        dest = tmp_path / "bundle_base"
        meta = asyncio.run(handlers["export_bundle"](seeded["ctx"], dest, []))
        assert meta.includedExtras == []
        assert meta.formatVersion == 2

        # Required exported files exist; excluded files do NOT exist.
        assert (dest / "data" / "models.sqlite").is_file()
        assert (dest / "data" / "search.json").is_file()
        assert (dest / "data" / "conversations.sqlite").is_file()
        assert (dest / "data" / "experience_state" / seeded["ws_exp_hash"] / "lessons_meta.json").is_file()
        assert not (dest / "data" / "experience_state" / seeded["ws_exp_hash"] / ".lock").exists()
        assert (dest / "user" / "AGENTS.md").read_text(encoding="utf-8") == "Always verify market units.\n"
        assert (dest / "user" / "skills" / "risk-check" / "SKILL.md").is_file()

        assert not (dest / "data" / "engine.sqlite").exists()
        assert not (dest / "data" / "usage.sqlite").exists()
        assert not (dest / "data" / "attachments").exists()
        assert not (dest / "data" / ".agent").exists()
        assert not (dest / "data" / "files").exists()
        assert not (dest / "data" / "result-files").exists()
        assert not (dest / "data" / "conversations.sqlite-wal").exists()

        # Zero secret plaintext anywhere in exported files.
        for path in dest.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                assert FAKE_OPENAI_KEY.encode() not in blob
                assert FAKE_TAVILY_KEY.encode() not in blob

        # Verify pruned conversations.sqlite keeps bots/routines/memories/settings/skeletons and clears history.
        conn = sqlite3.connect(str(dest / "data" / "conversations.sqlite"))
        try:
            conn.row_factory = sqlite3.Row
            assert conn.execute("SELECT COUNT(*) FROM runtime_defaults").fetchone()[0] == 1
            assert json.loads(conn.execute("SELECT value FROM runtime_defaults WHERE id=1").fetchone()[0])["memoryTokens"] == 3000
            assert conn.execute("SELECT COUNT(*) FROM scoped_defaults").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM agent_memories").fetchone()[0] == 3
            assert conn.execute("SELECT COUNT(*) FROM agent_memory_search WHERE agent_memory_search MATCH '\"VIX\"'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM knowledge_folders").fetchone()[0] == 3
            assert conn.execute("SELECT COUNT(*) FROM bot_entries").fetchone()[0] == 3  # 2 bots + 1 group
            assert conn.execute("SELECT COUNT(*) FROM bot_sections").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM bot_routines").fetchone()[0] == 4
            assert conn.execute("SELECT COUNT(*) FROM bot_lines").fetchone()[0] == 4  # 2 direct + 2 group lines

            conv_ids = {row[0] for row in conn.execute("SELECT id FROM conversations").fetchall()}
            assert seeded["chat_id"] not in conv_ids
            assert seeded["bot_a_conv"] in conv_ids
            assert seeded["scheduled_chat_id"] in conv_ids
            # Preserved skeleton conversation had stale context cleared
            bot_conv_val = json.loads(
                conn.execute("SELECT value FROM conversations WHERE id=?", (seeded["bot_a_conv"],)).fetchone()[0]
            )
            assert bot_conv_val["context"] is None

            # Allowances kept for bot line, dropped for pruned chat
            allowed_cids = {row[0] for row in conn.execute("SELECT conversation FROM conversation_allowances").fetchall()}
            assert seeded["bot_a_conv"] in allowed_cids
            assert seeded["chat_id"] not in allowed_cids

            # All history tables cleared
            for table in ("turns", "cards", "events", "conversation_seen", "approvals", "calls",
                          "attachments", "bot_messages", "bot_wakes", "bot_edits"):
                assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, f"{table} should be empty"
        finally:
            conn.close()
    finally:
        seeded["svc"].close()


def test_agent_export_with_chat_history_extra_keeps_full_history_and_engine(tmp_path):
    seeded = _seed_agent_state(tmp_path / "src")
    handlers = make_migration_handlers(format_version=entry.module.format_version, get_service=lambda: seeded["svc"])
    try:
        dest = tmp_path / "bundle_full"
        meta = asyncio.run(handlers["export_bundle"](seeded["ctx"], dest, [CHAT_HISTORY_EXTRA]))
        assert meta.includedExtras == [CHAT_HISTORY_EXTRA]
        assert (dest / "data" / "engine.sqlite").is_file()
        assert (dest / "data" / "attachments" / "att_1").read_bytes() == b"sample attachment payload"
        assert not (dest / "data" / "usage.sqlite").exists()
        assert not (dest / "data" / ".agent").exists()
        assert not (dest / "data" / "files").exists()

        econn = sqlite3.connect(str(dest / "data" / "engine.sqlite"))
        try:
            assert econn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 1
        finally:
            econn.close()

        conn = sqlite3.connect(str(dest / "data" / "conversations.sqlite"))
        try:
            conv_ids = {row[0] for row in conn.execute("SELECT id FROM conversations").fetchall()}
            assert seeded["chat_id"] in conv_ids
            assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= 3
            assert conn.execute("SELECT COUNT(*) FROM bot_messages").fetchone()[0] >= 1
            assert conn.execute("SELECT COUNT(*) FROM bot_wakes").fetchone()[0] >= 1
            assert conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        seeded["svc"].close()


def test_agent_inspect_import_enforces_format_version(tmp_path):
    seeded = _seed_agent_state(tmp_path / "src")
    handlers = make_migration_handlers(format_version=entry.module.format_version, get_service=lambda: seeded["svc"])
    try:
        dest = tmp_path / "bundle"
        asyncio.run(handlers["export_bundle"](seeded["ctx"], dest, []))

        ok_v1 = asyncio.run(handlers["inspect_import"](seeded["ctx"], dest, {"formatVersion": 1}))
        assert ok_v1.compatible is True
        assert ok_v1.willUpgrade is True
        assert ok_v1.currentFormatVersion == 2
        assert "2 models" in ok_v1.summary

        ok_v2 = asyncio.run(handlers["inspect_import"](seeded["ctx"], dest, {"formatVersion": 2}))
        assert ok_v2.compatible is True
        assert ok_v2.willUpgrade is False
        assert ok_v2.currentFormatVersion == 2
        assert "2 models" in ok_v2.summary

        with pytest.raises(ContractError) as exc_info:
            asyncio.run(handlers["inspect_import"](seeded["ctx"], dest, {"formatVersion": 99}))
        assert exc_info.value.code == "data_too_new"
    finally:
        seeded["svc"].close()


def test_agent_post_import_pauses_routines_rehashes_experience_fixes_folders_and_reports_secrets(tmp_path):
    seeded = _seed_agent_state(tmp_path / "src")
    old_ws_dir = seeded["ws_dir"]
    old_kf_missing = seeded["kf_ext_missing"]
    old_kf_keep = seeded["kf_ext_keep"]

    # Export full bundle (including a pending bot_wake) then "import" into target machine directories
    handlers_src = make_migration_handlers(format_version=1, get_service=lambda: seeded["svc"])
    bundle_dir = tmp_path / "bundle"
    asyncio.run(handlers_src["export_bundle"](seeded["ctx"], bundle_dir, [CHAT_HISTORY_EXTRA]))
    seeded["svc"].close()

    # Remove old_kf_missing to simulate a folder that does not exist on the target machine
    old_kf_missing.rmdir()

    target_root = tmp_path / "target"
    target_data = target_root / "data"
    target_user = target_root / "user"
    target_ws_dir = target_root / "workspaces" / WORKSPACE
    target_kf_in_ws = target_ws_dir / "notes"
    target_kf_in_ws.mkdir(parents=True, exist_ok=True)
    (target_ws_dir / "experience").mkdir(parents=True, exist_ok=True)
    (target_kf_in_ws / "experience").mkdir(parents=True, exist_ok=True)

    # Copy exported bundle into target data/user
    shutil.copytree(bundle_dir / "data", target_data)
    shutil.copytree(bundle_dir / "user", target_user)

    # Target machine only has the relay key configured; OpenAI and Tavily keys are missing!
    target_ctx = _FakeContext(target_data, target_user, secrets={"model.relay": "sk-target-relay-key"})
    target_svc = _MiniService(target_ctx, target_data, target_user)

    async def run_post_import():
        # Simulate a live running event subscription task in BotWorker before post_import runs
        dummy_sub_task = asyncio.create_task(asyncio.sleep(60))
        target_svc.bots.worker.subs[(WORKSPACE, seeded["r_event"])] = (("sig",), dummy_sub_task)
        target_svc.bots.worker.sub_retry[(WORKSPACE, seeded["r_event"])] = {"attempts": 1, "next_at": time.time() + 10, "signature": ("sig",)}
        signal_event = asyncio.Event()
        target_svc.bots.worker.signals[WORKSPACE] = signal_event

        handlers_dst = make_migration_handlers(format_version=1, get_service=lambda: target_svc)
        post_ctx = PostImportContext(
            sourceWorkspaceFolders={WORKSPACE: str(old_ws_dir)},
            targetWorkspaceFolders={WORKSPACE: str(target_ws_dir)},
            includedExtras=[CHAT_HISTORY_EXTRA],
        )
        part = await handlers_dst["post_import"](target_ctx, post_ctx)
        assert dummy_sub_task.cancelled()
        assert (WORKSPACE, seeded["r_event"]) not in target_svc.bots.worker.subs
        assert (WORKSPACE, seeded["r_event"]) not in target_svc.bots.worker.sub_retry
        assert signal_event.is_set()
        return part

    try:
        report = asyncio.run(run_post_import())

        # 1. All 3 active routines paused (bot schedule, bot event, chat schedule); already-inactive routine untouched.
        assert len(report.pausedItems) == 1
        assert report.pausedItems[0].owner == "agent"
        assert report.pausedItems[0].count == 3
        for rid in (seeded["r_sched"], seeded["r_event"], seeded["r_paused"], seeded["r_chat"]):
            rule = target_svc.bots.routine(WORKSPACE, rid)
            assert rule["active"] is False
        assert target_svc.bots.routine(WORKSPACE, seeded["r_event"])["cursor"] is None

        # Pending wake settled to 'stopped'
        pending_wakes = target_svc.store.db.execute(
            "SELECT COUNT(*) FROM bot_wakes WHERE turn_id IS NULL AND result IS NULL"
        ).fetchone()[0]
        assert pending_wakes == 0

        # 2. experience_state hashes recomputed for both workspace and remapped knowledge folder
        exp_store = ExperienceStore(target_data)
        new_ws_state = exp_store.state_dir(target_ws_dir / "experience")
        new_kf_state = exp_store.state_dir(target_kf_in_ws / "experience")
        assert (new_ws_state / "lessons_meta.json").is_file()
        assert (new_kf_state / "state.json").is_file()
        assert not (target_data / "experience_state" / seeded["ws_exp_hash"]).exists()
        assert not (target_data / "experience_state" / seeded["kf_exp_hash"]).exists()

        # 3. knowledge_folders remapped / kept / unbound accurately
        remaining_paths = {row["path"] for row in target_svc.files.folders(WORKSPACE)}
        assert str(target_kf_in_ws.resolve()) in remaining_paths
        assert str(old_kf_keep.resolve()) in remaining_paths
        assert len(remaining_paths) == 2

        assert len(report.unboundPaths) == 1
        assert report.unboundPaths[0].owner == "agent"
        assert report.unboundPaths[0].oldPath == str(old_kf_missing.resolve())

        # 4. Missing secrets reported with accurate settingsTarget (excluding configured relay and local connection)
        missing_by_target = {(m.settingsTarget, m.title): m for m in report.missingSecrets}
        assert ("agent.models", "OpenAI Official") in missing_by_target
        assert ("agent.search", "Web search (Tavily)") in missing_by_target
        assert len(report.missingSecrets) == 2

        # Stale connection test cleared for unconfigured OpenAI model, retained for configured relay model
        assert target_svc.catalogue.read_test("mod_gpt")["state"] == "not_tested"
        assert target_svc.catalogue.read_test("mod_relay")["state"] == "ok"
    finally:
        target_svc.close()


def test_agent_post_import_offline_without_live_service(tmp_path):
    """post_import also works cleanly when get_service() returns None."""
    seeded = _seed_agent_state(tmp_path / "src")
    old_ws = seeded["ws_dir"]
    old_missing = seeded["kf_ext_missing"]
    bundle = tmp_path / "bundle"
    handlers_src = make_migration_handlers(format_version=1, get_service=lambda: seeded["svc"])
    asyncio.run(handlers_src["export_bundle"](seeded["ctx"], bundle, []))
    seeded["svc"].close()
    old_missing.rmdir()

    target_data = tmp_path / "dst" / "data"
    target_user = tmp_path / "dst" / "user"
    target_ws = tmp_path / "dst" / "ws"
    (target_ws / "notes").mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle / "data", target_data)
    shutil.copytree(bundle / "user", target_user)

    ctx = _FakeContext(target_data, target_user, secrets={})
    handlers_offline = make_migration_handlers(format_version=1, get_service=lambda: None)
    report = asyncio.run(
        handlers_offline["post_import"](
            ctx,
            PostImportContext(
                sourceWorkspaceFolders={WORKSPACE: str(old_ws)},
                targetWorkspaceFolders={WORKSPACE: str(target_ws)},
            ),
        )
    )
    assert report.pausedItems[0].count == 3
    assert len(report.unboundPaths) == 1
    assert len(report.missingSecrets) == 3  # OpenAI + Relay + Tavily
    exp_store = ExperienceStore(target_data)
    assert (exp_store.state_dir(target_ws / "experience") / "lessons_meta.json").is_file()

    # Offline post_import must also clear stale connection test results for missing-secret connections
    mconn = sqlite3.connect(str(target_data / "models.sqlite"))
    try:
        assert mconn.execute("SELECT COUNT(*) FROM tests").fetchone()[0] == 0
    finally:
        mconn.close()


def test_agent_migration_clears_paused_event_cursor_overdue_schedule_and_pruned_bot_state(tmp_path):
    seeded = _seed_agent_state(tmp_path / "src")
    svc = seeded["svc"]
    try:
        # Add an already-paused event routine with a stale Machine A cursor & error
        r_paused_ev = svc.bots.save_routine(WORKSPACE, {
            "botId": seeded["bot_b_id"],
            "name": "Paused Signal",
            "instruction": "Wait",
            "when": "On signal",
            "source": "platform.signals.events",
            "params": {"channelId": "sig_12345678"},
            "active": False,
        })["id"]
        with svc.store.transaction():
            ev = svc.bots.routine(WORKSPACE, r_paused_ev)
            ev["cursor"] = 9999
            ev["subscriptionError"] = "old error"
            ev["subscriptionErrorCode"] = "channel_disabled"
            svc.bots.write_routine(WORKSPACE, ev)

            # Set an overdue nextDue on active schedule routine
            sched = svc.bots.routine(WORKSPACE, seeded["r_sched"])
            sched["nextDue"] = time.time() - 3600
            svc.bots.write_routine(WORKSPACE, sched)

            # Set stale unread/failures on bot and rounds/limitNotified on group
            bot_a = svc.bots.entry(WORKSPACE, seeded["bot_a_id"], "bot")
            bot_a["unread"] = True
            bot_a["failures"] = 3
            svc.bots.put(WORKSPACE, "bot", bot_a)
            grp = svc.bots.entry(WORKSPACE, seeded["group_id"], "group")
            grp["rounds"] = 50
            grp["limitNotified"] = True
            grp["unread"] = True
            svc.bots.put(WORKSPACE, "group", grp)

            # Inject a corrupt relative knowledge folder path
            svc.store.db.execute("INSERT INTO knowledge_folders VALUES ('kf_bad', ?, '', 0)", (WORKSPACE,))

        handlers = make_migration_handlers(format_version=1, get_service=lambda: svc)
        bundle = tmp_path / "bundle"
        asyncio.run(handlers["export_bundle"](seeded["ctx"], bundle, []))
    finally:
        svc.close()

    # Pruned bundle must reset bot/group transient history counters and clear agent_memory_changes
    pconn = sqlite3.connect(str(bundle / "data" / "conversations.sqlite"))
    try:
        assert pconn.execute("SELECT COUNT(*) FROM agent_memory_changes").fetchone()[0] == 0
        assert pconn.execute("SELECT COUNT(*) FROM agent_memories").fetchone()[0] == 3
        bot_row = json.loads(pconn.execute("SELECT value FROM bot_entries WHERE id=?", (seeded["bot_a_id"],)).fetchone()[0])
        assert bot_row["unread"] is False
        assert bot_row["failures"] == 0
        grp_row = json.loads(pconn.execute("SELECT value FROM bot_entries WHERE id=?", (seeded["group_id"],)).fetchone()[0])
        assert grp_row["rounds"] == 0
        assert grp_row["limitNotified"] is False
        assert grp_row["unread"] is False
    finally:
        pconn.close()

    # Copy bundle to target and run post_import
    target_data = tmp_path / "dst" / "data"
    target_user = tmp_path / "dst" / "user"
    target_ws = tmp_path / "dst" / "ws"
    target_ws.mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle / "data", target_data)
    shutil.copytree(bundle / "user", target_user)

    ctx_dst = _FakeContext(target_data, target_user, secrets={})
    handlers_dst = make_migration_handlers(format_version=1, get_service=lambda: None)
    now_before = time.time()
    report = asyncio.run(
        handlers_dst["post_import"](
            ctx_dst,
            PostImportContext(
                sourceWorkspaceFolders={WORKSPACE: str(seeded["ws_dir"])},
                targetWorkspaceFolders={WORKSPACE: str(target_ws)},
            ),
        )
    )
    # Paused count still 3 (does not recount already-paused event routine)
    assert report.pausedItems[0].count == 3
    # Empty knowledge folder path must be unbound (not treated as cwd)
    assert any(item.oldPath == "" for item in report.unboundPaths)

    dconn = sqlite3.connect(str(target_data / "conversations.sqlite"))
    try:
        ev_after = json.loads(dconn.execute("SELECT value FROM bot_routines WHERE id=?", (r_paused_ev,)).fetchone()[0])
        assert ev_after["active"] is False
        assert ev_after["cursor"] is None
        assert "subscriptionError" not in ev_after
        assert "subscriptionErrorCode" not in ev_after

        sched_after = json.loads(dconn.execute("SELECT value FROM bot_routines WHERE id=?", (seeded["r_sched"],)).fetchone()[0])
        assert sched_after["active"] is False
        assert sched_after["nextDue"] > now_before
    finally:
        dconn.close()


def test_agent_migration_preserves_usage_history_merges_budget_caps_clears_local_tests_and_stale_attachments(tmp_path):
    """data/usage.sqlite stays preserved on target while global & per-bot budget caps (without paused_month) merge
    via moduleMetadata; local model test caches are cleared on export/import; stale attachments are cleaned when
    chat_history is not imported; old archives without budgets metadata still import cleanly."""
    from modules.agent.backend.usage import Price, UsageContext

    seeded = _seed_agent_state(tmp_path / "src")
    svc = seeded["svc"]
    try:
        # Add a local Ollama model with a cached passing test result on Machine A
        svc.catalogue.put_model({
            "id": "mod_local",
            "connectionId": "conn_local",
            "model": "llama3",
            "contextWindow": 8192,
            "tools": True,
        })
        svc.catalogue.save_test("mod_local", svc.catalogue.fingerprint("mod_local"), {"state": "ok", "checks": {}})

        # Configure global monthly budget and per-bot budget + simulate paused_month on Machine A
        svc.usage.configure(timezone_name="UTC", monthly_limit="50", currency="EUR")
        svc.bots.write(WORKSPACE, seeded["bot_a_id"], {"limit": 12.5})
        with svc.usage.lock, svc.usage.db:
            svc.usage.db.execute(
                "UPDATE group_budgets SET paused_month='2026-12', reason='budget_exceeded' WHERE id=?",
                (seeded["bot_a_id"],),
            )

        handlers_src = make_migration_handlers(format_version=1, get_service=lambda: svc)
        bundle = tmp_path / "bundle_budgets"
        meta = asyncio.run(handlers_src["export_bundle"](seeded["ctx"], bundle, []))
    finally:
        svc.close()

    # 1. Export bundle excludes usage.sqlite, carries budget caps in metadata (without paused_month), clears local test cache
    assert "data/usage.sqlite" in PRESERVE_PATHS
    assert not (bundle / "data" / "usage.sqlite").exists()
    budgets = meta.metadata["budgets"]
    assert budgets["usageSettings"] == {"timezone": "UTC", "monthlyLimit": "50", "currency": "EUR"}
    by_gid = {g["id"]: g for g in budgets["groupBudgets"]}
    assert by_gid[seeded["bot_a_id"]]["monthlyLimit"] == "12.5"
    assert "paused_month" not in by_gid[seeded["bot_a_id"]]

    mconn = sqlite3.connect(str(bundle / "data" / "models.sqlite"))
    try:
        tested_ids = {r[0] for r in mconn.execute("SELECT model_id FROM tests").fetchall()}
        assert "mod_local" not in tested_ids
        assert "mod_gpt" in tested_ids  # cloud tests kept in export, invalidated on import if secret missing
    finally:
        mconn.close()

    # 2. Target machine has pre-existing billing history in usage.sqlite AND stale data/attachments/old.bin
    target_data = tmp_path / "dst" / "data"
    target_user = tmp_path / "dst" / "user"
    target_ws = tmp_path / "dst" / "ws"
    target_ws.mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle / "data", target_data)
    shutil.copytree(bundle / "user", target_user)

    stale_att = target_data / "attachments" / "stale_old_att"
    stale_att.parent.mkdir(parents=True, exist_ok=True)
    stale_att.write_bytes(b"orphaned attachment")

    # Seed target's own preserved usage.sqlite with existing billing request history
    target_ctx = _FakeContext(target_data, target_user, secrets={"model.relay": "sk-relay"})
    target_svc = _MiniService(target_ctx, target_data, target_user)
    try:
        price = Price(input="1000", output="0", version="v1", currency="USD")
        uctx = UsageContext(workspace_id="ws_local", conversation_id="conv_local", unattended=False)
        target_svc.usage.start("existing_target_req", "conn_x", "mod_x", price=price, context=uctx)
        target_svc.usage.finish("existing_target_req", {"input_tokens": 500, "output_tokens": 0})

        # Simulate stale local test slipping in from an older archive
        target_svc.catalogue.save_test(
            "mod_local", target_svc.catalogue.fingerprint("mod_local"), {"state": "ok", "checks": {}}
        )

        handlers_dst = make_migration_handlers(format_version=1, get_service=lambda: target_svc)
        report = asyncio.run(
            handlers_dst["post_import"](
                target_ctx,
                PostImportContext(
                    sourceWorkspaceFolders={WORKSPACE: str(seeded["ws_dir"])},
                    targetWorkspaceFolders={WORKSPACE: str(target_ws)},
                    includedExtras=[],
                    moduleMetadata=meta.metadata,
                ),
            )
        )

        # Existing target billing request history is 100% preserved!
        req_count = target_svc.usage.db.execute(
            "SELECT COUNT(*) FROM requests WHERE id='existing_target_req'"
        ).fetchone()[0]
        assert req_count == 1

        # Global & per-bot budget caps merged, without paused_month
        assert target_svc.usage.settings() == {"timezone": "UTC", "monthlyLimit": "50", "currency": "EUR"}
        gstatus = target_svc.usage.group_status(seeded["bot_a_id"])
        assert gstatus["monthlyLimit"] == "12.5"
        assert gstatus["paused"] is False

        # Stale local model test cleared, local connection NOT reported as missing secret
        assert target_svc.catalogue.read_test("mod_local")["state"] == "not_tested"
        assert all(m.title != "Local Ollama" for m in report.missingSecrets)

        # Stale target attachments cleaned because chat_history was not imported
        assert not stale_att.exists()

        # 3. Old archive without moduleMetadata.budgets still imports cleanly without crashing
        report_legacy = asyncio.run(
            handlers_dst["post_import"](
                target_ctx,
                PostImportContext(
                    sourceWorkspaceFolders={WORKSPACE: str(seeded["ws_dir"])},
                    targetWorkspaceFolders={WORKSPACE: str(target_ws)},
                    includedExtras=[],
                    moduleMetadata={},
                ),
            )
        )
        assert isinstance(report_legacy.missingSecrets, list)
        assert target_svc.usage.settings()["monthlyLimit"] == "50"
    finally:
        target_svc.close()


def test_legacy_import_reconciles_missing_group_budgets_and_clears_coalesce_timers(tmp_path: Path):
    """Importing a legacy archive (moduleMetadata={}) onto a fresh target usage.sqlite must never
    crash Bots.start(), bots/list, settings/spending, workspace_copy, or BotWorker.run(ws) with
    ContractError('target_gone'), and post_import must clear pending event coalesce timers."""
    from modules.agent.backend.bots.api import dispatch as bot_dispatch
    from modules.agent.backend.settings_pages import page_request
    from modules.agent.backend.workspace_copy import copy_workspace

    seeded = _seed_agent_state(tmp_path / "src")
    handlers_src = make_migration_handlers(format_version=1, get_service=lambda: None)
    bundle = tmp_path / "bundle_legacy"
    asyncio.run(handlers_src["export_bundle"](seeded["ctx"], bundle, []))

    # 1. Offline post_import with empty moduleMetadata onto fresh usage.sqlite reconciles group_budgets
    offline_data = tmp_path / "offline_dst" / "data"
    offline_user = tmp_path / "offline_dst" / "user"
    shutil.copytree(bundle / "data", offline_data)
    shutil.copytree(bundle / "user", offline_user)
    offline_ctx = _FakeContext(offline_data, offline_user, secrets={"model.openai": FAKE_OPENAI_KEY})
    handlers_offline = make_migration_handlers(format_version=1, get_service=lambda: None)
    asyncio.run(
        handlers_offline["post_import"](
            offline_ctx,
            PostImportContext(
                sourceWorkspaceFolders={WORKSPACE: str(seeded["ws_dir"])},
                targetWorkspaceFolders={WORKSPACE: str(tmp_path / "offline_ws")},
                includedExtras=[],
                moduleMetadata={},
            ),
        )
    )
    offline_ledger = UsageLedger(offline_data / "usage.sqlite")
    try:
        status = offline_ledger.group_status(seeded["bot_a_id"])
        assert status["monthlyLimit"] is None
        assert status["paused"] is False
    finally:
        offline_ledger.close()

    # 2. Live target with fresh usage.sqlite (zero group_budgets rows):
    #    both Bots.reconcile_budgets() (startup-before-post_import) and post_import(moduleMetadata={}) succeed.
    live_data = tmp_path / "live_dst" / "data"
    live_user = tmp_path / "live_dst" / "user"
    live_ws = tmp_path / "live_dst" / "ws"
    live_ws.mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle / "data", live_data)
    shutil.copytree(bundle / "user", live_user)

    class _FakeWorkspacesCtx(_FakeContext):
        def __init__(self, data_dir: Path, user_dir: Path, secrets: dict[str, str] | None = None):
            super().__init__(data_dir, user_dir, secrets)

            async def _workspace_folder(_ws: str) -> str:
                return str(live_ws)

            self.platform.workspace_folder = _workspace_folder

        async def call(self, cap: str, payload: dict, **kwargs):
            if cap == "platform.workspace.list_open":
                return [{"workspaceId": WORKSPACE, "name": "Imported WS"}]
            if cap == "platform.signals.channels":
                return []
            if cap == "platform.notifications.channels":
                return []
            return {}

        def activity(self, ws: str, label: str, *, origin: str = "ai"):
            class _Act:
                def add_task(self, task):
                    return task

            return _Act()

    live_ctx = _FakeWorkspacesCtx(live_data, live_user, secrets={"model.openai": FAKE_OPENAI_KEY})
    live_svc = _MiniService(live_ctx, live_data, live_user)
    try:
        # Confirm fresh usage.sqlite initially lacks group_budgets for the imported bot
        with pytest.raises(ContractError) as missing_exc:
            live_svc.usage.group_status(seeded["bot_a_id"])
        assert missing_exc.value.code == "target_gone"

        async def scenario() -> None:
            from modules.agent.backend.bots.records import decode_rows

            def _load_routines() -> list[dict]:
                return decode_rows(
                    live_svc.store.db.execute("SELECT value FROM bot_routines WHERE workspace=?", (WORKSPACE,))
                )

            # Startup-before-post_import path: reconcile_budgets() runs before BotWorker.run(ws)
            assert live_svc.bots.reconcile_budgets() >= 1
            live_svc.bots.worker.open.add(WORKSPACE)
            routines_before = await live_svc.bots.worker.subscriptions(WORKSPACE, _load_routines())
            assert isinstance(routines_before, list)
            await live_svc.bots.worker.cancel_bot_subscriptions(WORKSPACE, seeded["bot_a_id"])

            # Clear group_budgets again to independently verify post_import reconciliation + coalesce timer cleanup
            with live_svc.usage.lock, live_svc.usage.db:
                live_svc.usage.db.execute("DELETE FROM group_budgets")
            # Re-activate event routine and plant a pending event coalesce timer before post_import
            ev_rid = seeded["r_event"]
            ev_r = live_svc.bots.routine(WORKSPACE, ev_rid)
            live_svc.bots.write_routine(WORKSPACE, {**ev_r, "active": True})
            live_svc.bots.worker._schedule_event_coalesce(WORKSPACE, ev_rid)
            assert (WORKSPACE, ev_rid) in live_svc.bots.worker.event_coalesce_until
            assert (WORKSPACE, ev_rid) in live_svc.bots.worker.coalesce_timers

            handlers_live = make_migration_handlers(format_version=1, get_service=lambda: live_svc)
            await handlers_live["post_import"](
                live_ctx,
                PostImportContext(
                    sourceWorkspaceFolders={WORKSPACE: str(seeded["ws_dir"])},
                    targetWorkspaceFolders={WORKSPACE: str(live_ws)},
                    includedExtras=[],
                    moduleMetadata={},
                ),
            )
            # Coalesce timer cleared by post_import
            assert (WORKSPACE, ev_rid) not in live_svc.bots.worker.event_coalesce_until
            assert (WORKSPACE, ev_rid) not in live_svc.bots.worker.coalesce_timers

            # Every consumer (bots/list, settings/spending, workspace_copy, worker.subscriptions) works cleanly
            listed = await bot_dispatch(live_svc.bots, WORKSPACE, "list", {})
            assert any(b["id"] == seeded["bot_a_id"] for b in listed["bots"])
            spending = await page_request(live_svc, "spending", {"scope": "global", "kind": "general"}, WORKSPACE)
            assert "bots" in spending
            await live_svc.bots.worker.subscriptions(WORKSPACE, _load_routines())
            copy_workspace(live_svc, WORKSPACE, "ws_copy_after_legacy")
            copied_bots = live_svc.bots.entries("ws_copy_after_legacy")
            assert len(copied_bots) >= 1

            # Clean up any worker task started by ensure()
            for task in list(live_svc.bots.worker.tasks.values()):
                task.cancel()
            if live_svc.bots.worker.tasks:
                await asyncio.gather(*list(live_svc.bots.worker.tasks.values()), return_exceptions=True)

        asyncio.run(scenario())
    finally:
        live_svc.close()
