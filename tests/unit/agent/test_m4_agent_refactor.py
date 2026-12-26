"""Unit and migration tests for M4 Agent structural refactor and data_format(2)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import AIMessage
from talyx_sdk import upgrade
from talyx_sdk.migration import PostImportContext

from modules.agent.backend import entry
from modules.agent.backend.bots.api import dispatch as bot_dispatch
from modules.agent.backend.bots.api import project_bot
from modules.agent.backend.changes import MAX_SNAPSHOT_BYTES, humanize_action
from modules.agent.backend.files import Folder, RecordedFiles, _match_mount
from modules.agent.backend.migration import (
    CHAT_HISTORY_EXTRA,
    make_migration_handlers,
    migrate_v1_to_v2,
)
from modules.agent.backend.store import ConversationStore, encode
from modules.agent.backend.usage import Price, UsageContext, UsageLedger
from modules.agent.backend.workspace_copy import copy_workspace
from tests.unit.agent.test_agent_migration import _FakeContext, _MiniService
from tests.unit.test_agent_runtime import WORKSPACE, agent, cards, settled


def _build_genuine_v1_data(data_dir: Path) -> dict[str, str]:
    """Construct realistic v1 conversations.sqlite (with conversation_runtime) and usage.sqlite (with member_id)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()

    chat_custom_id = "conv_chat_custom"
    chat_no_rt_id = "conv_chat_nort"
    bot_id = "bot_alpha"
    bot_conv_id = "conv_bot_alpha"
    group_id = "grp_team"
    group_conv_id = "conv_grp_alpha"

    conv_db = data_dir / "conversations.sqlite"
    conn = sqlite3.connect(str(conv_db))
    try:
        conn.executescript("""
            CREATE TABLE conversations (id TEXT PRIMARY KEY, workspace TEXT NOT NULL, updated REAL NOT NULL, value TEXT NOT NULL);
            CREATE TABLE turns (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE cards (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, turn_id TEXT NOT NULL, created REAL NOT NULL, value TEXT NOT NULL);
            CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, conversation TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE conversation_seen (conversation TEXT PRIMARY KEY, seq INTEGER NOT NULL);
            CREATE TABLE approvals (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, turn_id TEXT NOT NULL, tool_call TEXT NOT NULL, state TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE calls (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, turn_id TEXT NOT NULL, tool_call TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE send_requests (conversation TEXT NOT NULL, request_id TEXT NOT NULL, identity TEXT NOT NULL, turn_id TEXT NOT NULL, PRIMARY KEY(conversation, request_id));
            CREATE TABLE attachments (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE references_data (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, turn_id TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE runtime_defaults (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
            CREATE TABLE scoped_defaults (workspace TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(workspace, kind));
            CREATE TABLE conversation_runtime (conversation TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE child_runs (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, turn_id TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE child_details (seq INTEGER PRIMARY KEY AUTOINCREMENT, child TEXT NOT NULL, card_id TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE context_trim_boundaries (conversation TEXT PRIMARY KEY, boundary_index INTEGER NOT NULL, boundary_message_id TEXT, trimmed_tool_calls TEXT NOT NULL, turn_id TEXT, updated_at REAL NOT NULL);
            CREATE TABLE bot_entries (id TEXT PRIMARY KEY, workspace TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL);
            CREATE TABLE bot_lines (bot TEXT NOT NULL, line TEXT NOT NULL, conversation TEXT NOT NULL UNIQUE, PRIMARY KEY(bot, line));
        """)
        conn.execute(
            "INSERT INTO runtime_defaults VALUES (1, ?)",
            (encode({"modelId": "mod_v1", "summaryModelId": None, "childModelId": None, "childThinking": None,
                     "childrenEnabled": True, "memoryEnabled": True, "modelThinking": {}}),),
        )
        base_conv = {
            "workspaceId": WORKSPACE, "modelId": "mod_v1", "thinking": None, "permission": "auto",
            "createdAt": now, "updatedAt": now, "context": None, "pinned": False, "archived": False, "planMode": False,
        }
        # 1. Chat with pre-existing keys in conversations.value overridden by non-default conversation_runtime values
        conn.execute(
            "INSERT INTO conversations VALUES (?,?,?,?)",
            (chat_custom_id, WORKSPACE, now, encode({**base_conv, "id": chat_custom_id, "title": "Custom Chat", "kind": "chat", "botId": None, "lineId": None, "pinned": True, "planMode": True, "childrenEnabled": True, "memoryEnabled": True})),
        )
        conn.execute(
            "INSERT INTO conversation_runtime VALUES (?,?)",
            (chat_custom_id, encode({"childrenEnabled": False, "memoryEnabled": False, "customChannelFlag": "keep-me"})),
        )
        # 1b. Orphaned row (conversation deleted) and corrupt JSON row in conversation_runtime
        conn.execute(
            "INSERT INTO conversation_runtime VALUES (?,?)",
            ("conv_orphan_deleted", encode({"childrenEnabled": False, "memoryEnabled": False})),
        )
        conn.execute(
            "INSERT INTO conversation_runtime VALUES (?,?)",
            ("conv_corrupt_json", "{not-valid-json"),
        )
        # 2. Chat without any conversation_runtime row
        conn.execute(
            "INSERT INTO conversations VALUES (?,?,?,?)",
            (chat_no_rt_id, WORKSPACE, now, encode({**base_conv, "id": chat_no_rt_id, "title": "Default Chat", "kind": "chat", "botId": None, "lineId": None})),
        )
        # 3. Bot conversation with legacy childrenEnabled=True and memoryEnabled=False in conversation_runtime
        conn.execute(
            "INSERT INTO conversations VALUES (?,?,?,?)",
            (bot_conv_id, WORKSPACE, now, encode({**base_conv, "id": bot_conv_id, "title": "Alpha", "kind": "bot", "botId": bot_id, "lineId": bot_id})),
        )
        conn.execute(
            "INSERT INTO conversation_runtime VALUES (?,?)",
            (bot_conv_id, encode({"childrenEnabled": True, "memoryEnabled": False})),
        )
        # 4. Group conversation with memoryEnabled=True
        conn.execute(
            "INSERT INTO conversations VALUES (?,?,?,?)",
            (group_conv_id, WORKSPACE, now, encode({**base_conv, "id": group_conv_id, "title": "Alpha", "kind": "group", "botId": bot_id, "lineId": group_id})),
        )
        conn.execute(
            "INSERT INTO conversation_runtime VALUES (?,?)",
            (group_conv_id, encode({"childrenEnabled": False, "memoryEnabled": True, "groupState": "active"})),
        )
        # Bot & group records + line bindings
        conn.execute(
            "INSERT INTO bot_entries VALUES (?,?,?,?)",
            (bot_id, WORKSPACE, "bot", encode({"id": bot_id, "name": "Alpha", "duty": "Track", "model": "mod_v1", "skills": [], "knowledge": [], "permission": "auto", "thinking": "", "memoryOn": False, "paused": False, "pinned": False, "hidden": False, "unread": False, "failures": 0, "intro": "", "look": {"shape": "circle", "tint": "blue"}, "notify": {"needsYou": True, "results": True, "phone": ""}, "last": {"at": "2026-01-01T00:00+00:00", "text": ""}})),
        )
        conn.execute(
            "INSERT INTO bot_entries VALUES (?,?,?,?)",
            (group_id, WORKSPACE, "group", encode({"id": group_id, "name": "Team", "members": [bot_id], "rounds": 0, "limitNotified": False, "pinned": False, "hidden": False, "unread": False, "last": {"at": "2026-01-01T00:00+00:00", "text": ""}})),
        )
        conn.execute("INSERT INTO bot_lines VALUES (?,?,?)", (bot_id, bot_id, bot_conv_id))
        conn.execute("INSERT INTO bot_lines VALUES (?,?,?)", (bot_id, group_id, group_conv_id))
        conn.commit()
    finally:
        conn.close()

    # Genuine v1 usage.sqlite containing member_id column and historical billing rows
    usage_db = data_dir / "usage.sqlite"
    uconn = sqlite3.connect(str(usage_db))
    try:
        uconn.executescript("""
            CREATE TABLE requests (
              id TEXT PRIMARY KEY, connection_id TEXT NOT NULL, model_id TEXT NOT NULL,
              started REAL NOT NULL, finished REAL, state TEXT NOT NULL,
              usage TEXT, search_units TEXT NOT NULL, price TEXT, currency TEXT,
              amount TEXT, unpriced TEXT NOT NULL);
            CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
            CREATE TABLE budget_notifications (month TEXT PRIMARY KEY);
            CREATE TABLE request_context (
              request_id TEXT PRIMARY KEY REFERENCES requests(id), workspace_id TEXT, conversation_id TEXT,
              group_id TEXT, member_id TEXT, work_run_id TEXT, child_run_id TEXT,
              unattended INTEGER NOT NULL);
            CREATE TABLE group_budgets (
              id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, monthly_limit TEXT NOT NULL,
              currency TEXT NOT NULL, version INTEGER NOT NULL, paused_month TEXT, reason TEXT);
        """)
        uconn.execute(
            "INSERT INTO settings VALUES (1, ?)",
            (json.dumps({"timezone": "UTC", "monthlyLimit": "25", "currency": "USD"}),),
        )
        uconn.execute(
            "INSERT INTO group_budgets VALUES (?,?,?,?,?,?,?)",
            (bot_id, WORKSPACE, "10", "USD", 2, None, None),
        )
        uconn.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("req_v1_chat", "conn_1", "mod_v1", now - 100, now - 99, "final",
             json.dumps({"input_tokens": 1000, "output_tokens": 250}), "{}", None, "USD", "0.0125", "[]"),
        )
        uconn.execute(
            "INSERT INTO request_context VALUES (?,?,?,?,?,?,?,?)",
            ("req_v1_chat", WORKSPACE, chat_custom_id, None, "legacy_member_1", "turn_1", None, 0),
        )
        uconn.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("req_v1_bot", "conn_1", "mod_v1", now - 50, now - 49, "final",
             json.dumps({"input_tokens": 2000, "output_tokens": 500}), "{}", None, "USD", "0.025", "[]"),
        )
        uconn.execute(
            "INSERT INTO request_context VALUES (?,?,?,?,?,?,?,?)",
            ("req_v1_bot", WORKSPACE, bot_conv_id, bot_id, "legacy_member_2", "turn_bot_1", None, 1),
        )
        uconn.commit()
    finally:
        uconn.close()

    return {
        "chat_custom": chat_custom_id,
        "chat_no_rt": chat_no_rt_id,
        "bot_id": bot_id,
        "bot_conv": bot_conv_id,
        "group_id": group_id,
        "group_conv": group_conv_id,
    }


def test_agent_v1_to_v2_inplace_migration_preserves_runtime_flags_and_usage_history_idempotently(tmp_path: Path):
    """Genuine v1 conversations.sqlite + usage.sqlite upgrades cleanly to v2 with zero data loss and is idempotent."""
    assert entry.module.format_version == 2
    assert set(entry.module.format_steps) == {2}

    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    user_dir.mkdir(parents=True)
    ids = _build_genuine_v1_data(data_dir)
    ctx = _FakeContext(data_dir, user_dir)

    steps = {ver: (lambda s=step: s(ctx)) for ver, step in entry.module.format_steps.items()}
    reached = asyncio.run(upgrade.bring_up_to_date(data_dir, entry.module.format_version, steps))
    assert reached == [2]
    assert json.loads((data_dir / "format.json").read_text(encoding="utf-8")) == {"version": 2}

    # Verify conversation_runtime is dropped and every runtime flag is preserved inside conversations.value
    conn = sqlite3.connect(str(data_dir / "conversations.sqlite"))
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "conversation_runtime" not in tables
        custom_val = json.loads(conn.execute("SELECT value FROM conversations WHERE id=?", (ids["chat_custom"],)).fetchone()[0])
        assert custom_val["childrenEnabled"] is False
        assert custom_val["memoryEnabled"] is False
        assert custom_val["customChannelFlag"] == "keep-me"
        assert custom_val["pinned"] is True
        assert custom_val["planMode"] is True

        bot_val = json.loads(conn.execute("SELECT value FROM conversations WHERE id=?", (ids["bot_conv"],)).fetchone()[0])
        assert bot_val["childrenEnabled"] is False  # forced off for bots
        assert bot_val["memoryEnabled"] is False

        group_val = json.loads(conn.execute("SELECT value FROM conversations WHERE id=?", (ids["group_conv"],)).fetchone()[0])
        assert group_val["childrenEnabled"] is False
        assert group_val["memoryEnabled"] is True
        assert group_val["groupState"] == "active"
    finally:
        conn.close()

    # Opening ConversationStore does NOT recreate conversation_runtime and reads all settings cleanly
    store = ConversationStore(data_dir)
    try:
        tables_after_open = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "conversation_runtime" not in tables_after_open
        assert store.runtime_settings(ids["chat_custom"]) == {"childrenEnabled": False, "memoryEnabled": False}
        assert store.runtime_settings(ids["chat_no_rt"]) == {"childrenEnabled": True, "memoryEnabled": True}
        assert store.runtime_settings(ids["bot_conv"]) == {"childrenEnabled": False, "memoryEnabled": False}
        assert store.runtime_settings(ids["group_conv"]) == {"childrenEnabled": False, "memoryEnabled": True}
        # Updates persist cleanly inside conversations.value
        updated = store.update(ids["chat_custom"], WORKSPACE, {"memoryEnabled": True})
        assert updated["memoryEnabled"] is True and updated["childrenEnabled"] is False
    finally:
        store.close()

    # Verify usage.sqlite dropped member_id while keeping 100% of historical billing rows
    uconn = sqlite3.connect(str(data_dir / "usage.sqlite"))
    try:
        cols = [row[1] for row in uconn.execute("PRAGMA table_info(request_context)")]
        assert "member_id" not in cols
        assert cols == ["request_id", "workspace_id", "conversation_id", "group_id", "work_run_id", "child_run_id", "unattended"]
        assert uconn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 2
        assert uconn.execute("SELECT COUNT(*) FROM request_context").fetchone()[0] == 2
    finally:
        uconn.close()

    ledger = UsageLedger(data_dir / "usage.sqlite")
    try:
        summary = ledger.summary(group_by="model")["groups"]
        assert len(summary) == 1
        assert summary[0]["requests"] == 2
        assert summary[0]["inputTokens"] == 3000
        assert summary[0]["outputTokens"] == 750
        assert Decimal(summary[0]["amounts"]["USD"]) == Decimal("0.0375")
        # New requests write cleanly without member_id
        ledger.start(
            "req_v2_new",
            "conn_1",
            "mod_v1",
            price=Price(input="1", output="1", version="v2"),
            context=UsageContext(workspace_id=WORKSPACE, conversation_id=ids["chat_custom"]),
        )
        ledger.finish("req_v2_new", {"input_tokens": 100, "output_tokens": 50})
        assert ledger.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 3
    finally:
        ledger.close()

    # Repeated startup at format 2 AND direct re-execution of migrate_v1_to_v2 are 100% idempotent
    reached_second = asyncio.run(upgrade.bring_up_to_date(data_dir, entry.module.format_version, steps))
    assert reached_second == []
    migrate_v1_to_v2(data_dir)
    migrate_v1_to_v2(tmp_path / "empty_fresh_dir")  # fresh directory without DBs succeeds cleanly


def test_agent_v1_and_v2_archive_export_import_compatibility(tmp_path: Path):
    """Profile export writes v2 cleanly, and importing a legacy v1 backup upgrades seamlessly with zero data loss."""
    # 1. Legacy v1 archive imported offline via post_import (archiveFormatVersion=1 -> currentFormatVersion=2)
    v1_target_data = tmp_path / "import_v1" / "data"
    v1_target_user = tmp_path / "import_v1" / "user"
    v1_target_user.mkdir(parents=True)
    ids = _build_genuine_v1_data(v1_target_data)

    v1_ctx = _FakeContext(v1_target_data, v1_target_user)
    handlers_offline = make_migration_handlers(format_version=entry.module.format_version, get_service=lambda: None)
    preview = asyncio.run(handlers_offline["inspect_import"](v1_ctx, tmp_path / "import_v1", {"formatVersion": 1}))
    assert preview.compatible is True and preview.willUpgrade is True and preview.currentFormatVersion == 2

    asyncio.run(
        handlers_offline["post_import"](
            v1_ctx,
            PostImportContext(
                archiveFormatVersion=1,
                currentFormatVersion=2,
                includedExtras=[CHAT_HISTORY_EXTRA],
            ),
        )
    )
    store = ConversationStore(v1_target_data)
    try:
        tables = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "conversation_runtime" not in tables
        assert store.runtime_settings(ids["chat_custom"]) == {"childrenEnabled": False, "memoryEnabled": False}
        assert store.runtime_settings(ids["bot_conv"]) == {"childrenEnabled": False, "memoryEnabled": False}
    finally:
        store.close()
    uconn = sqlite3.connect(str(v1_target_data / "usage.sqlite"))
    try:
        cols = {row[1] for row in uconn.execute("PRAGMA table_info(request_context)")}
        assert "member_id" not in cols
        assert uconn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 2
    finally:
        uconn.close()

    # 2. Export from v2 service and import into a second v2 target
    v2_src_data = tmp_path / "v2_src" / "data"
    v2_src_user = tmp_path / "v2_src" / "user"
    v2_src_data.mkdir(parents=True)
    v2_src_user.mkdir(parents=True)
    (v2_src_user / "AGENTS.md").write_text("Verify units.\n", encoding="utf-8")
    src_ctx = _FakeContext(v2_src_data, v2_src_user)
    src_svc = _MiniService(src_ctx, v2_src_data, v2_src_user)
    try:
        bot_id = src_svc.bots.make_bot(WORKSPACE, {"name": "Exporter", "duty": "Check"})["id"]
        bot_conv = src_svc.bots.line(WORKSPACE, src_svc.bots.entry(WORKSPACE, bot_id, "bot"), bot_id)
        src_svc.store.update(bot_conv, WORKSPACE, {"memoryEnabled": False})
        bundle = tmp_path / "v2_bundle"
        handlers_v2 = make_migration_handlers(format_version=entry.module.format_version, get_service=lambda: src_svc)
        meta = asyncio.run(handlers_v2["export_bundle"](src_ctx, bundle, []))
        assert meta.formatVersion == 2
    finally:
        src_svc.close()

    v2_dst_data = tmp_path / "v2_dst" / "data"
    v2_dst_user = tmp_path / "v2_dst" / "user"
    shutil.copytree(bundle / "data", v2_dst_data)
    shutil.copytree(bundle / "user", v2_dst_user)
    dst_ctx = _FakeContext(v2_dst_data, v2_dst_user)
    dst_svc = _MiniService(dst_ctx, v2_dst_data, v2_dst_user)
    try:
        handlers_dst = make_migration_handlers(format_version=entry.module.format_version, get_service=lambda: dst_svc)
        asyncio.run(
            handlers_dst["post_import"](
                dst_ctx,
                PostImportContext(archiveFormatVersion=2, currentFormatVersion=2, moduleMetadata=meta.metadata),
            )
        )
        assert dst_svc.store.runtime_settings(bot_conv) == {"childrenEnabled": False, "memoryEnabled": False}
    finally:
        dst_svc.close()


def test_agent_bots_changed_event_emitted_and_private_bot_events_ws_removed(tmp_path: Path):
    """agent.bots_changed is declared and emitted across bot lifecycle transitions; /bot-events WS is removed."""
    assert "bots_changed" in entry.module.events
    contract = json.loads((Path(__file__).resolve().parents[3] / "modules/agent/public/contract.json").read_text(encoding="utf-8"))
    assert "bots_changed" in contract["events"]
    parity = json.loads((Path(__file__).resolve().parents[3] / "modules/agent/parity.json").read_text(encoding="utf-8"))
    assert "WS /bot-events" not in parity

    app = entry.routes(SimpleNamespace())
    route_paths = {getattr(route, "path", None) for route in app.routes}
    assert "/bot-events" not in route_paths

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="Bot reply"), AIMessage(content="Chat reply")]) as (service, platform):
            assert not hasattr(service.bots, "changes")

            def pop_caps():
                caps = [(hdr["cap"], json.loads(body.decode("utf-8"))) for hdr, body in platform.events]
                platform.events.clear()
                return caps

            # Create bot -> emits agent.bots_changed
            bot_a = service.bots.make_bot(WORKSPACE, {"name": "Alpha", "model": "model"})["id"]
            ev = pop_caps()
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in ev

            # Update bot -> emits agent.bots_changed
            await service.bots.patch(WORKSPACE, bot_a, {"duty": "Watch macro"})
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

            # Create second bot & group -> emits agent.bots_changed
            bot_b = service.bots.make_bot(WORKSPACE, {"name": "Beta", "model": "model"})["id"]
            pop_caps()
            group_id = service.bots.make_group(WORKSPACE, [bot_a, bot_b])["id"]
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

            # Section + routine save/toggle -> emits agent.bots_changed
            service.bots.section(WORKSPACE, "", "Desk")
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()
            rid = service.bots.save_routine(
                WORKSPACE,
                {"botId": bot_a, "name": "Daily", "instruction": "Check", "when": "Daily", "rrule": "FREQ=DAILY;BYHOUR=9", "zone": "UTC"},
            )["id"]
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()
            service.bots.toggle_routine(WORKSPACE, rid, False)
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

            # Send to bot (run state transitions) -> emits agent.bots_changed
            await service.bots.send(WORKSPACE, {"id": bot_a, "text": "Report now"})
            bot_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_a, "bot"), bot_a)
            await settled(service, bot_conv)
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

            # Regular chat conversation events do NOT emit agent.bots_changed (only agent.conversation_changed)
            chat = service.store.create(WORKSPACE, model="model")
            pop_caps()
            await service.send(chat["id"], WORKSPACE, "Hello chat", include_view=False)
            await settled(service, chat["id"])
            chat_caps = [cap for cap, _ in pop_caps()]
            assert "agent.conversation_changed" in chat_caps
            assert "agent.bots_changed" not in chat_caps

            # Delete group & bot -> emits agent.bots_changed
            await service.bots.delete_entry(WORKSPACE, group_id)
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

            # revert_run on a bot wake emits agent.bots_changed even when only memory/no-card changes exist
            bot_a_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_a, "bot"), bot_a)
            mem_turn = service.store.new_turn(bot_a_conv, WORKSPACE, "Remember preference")
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT INTO bot_wakes VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                    ("wake-revert-ev", WORKSPACE, bot_a, bot_a, bot_a_conv, time.time(), encode({"kind": "you"}), "Remember", mem_turn["id"], "done"),
                )
            pop_caps()
            await bot_dispatch(service.bots, WORKSPACE, "revert_run", {"id": "wake-revert-ev", "direction": "undo"})
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

            await service.bots.delete_entry(WORKSPACE, bot_a)
            assert ("agent.bots_changed", {"workspaceId": WORKSPACE}) in pop_caps()

    asyncio.run(scenario())


def test_agent_v2_workspace_copy_preserves_embedded_runtime_settings(tmp_path: Path):
    """workspace_copy duplicates conversations cleanly on v2 without conversation_runtime and preserves switches."""
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            chat = service.store.create(WORKSPACE, title="Original")
            service.store.update(chat["id"], WORKSPACE, {"childrenEnabled": False, "memoryEnabled": False})
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "Copier", "model": "model"})["id"]
            bot_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"), bot_id)
            service.store.update(bot_conv, WORKSPACE, {"memoryEnabled": False})

            copied_map = copy_workspace(service, WORKSPACE, "ws_copy")
            copied_chat = copied_map[chat["id"]]
            copied_bot_conv = copied_map[bot_conv]
            assert service.store.runtime_settings(copied_chat) == {"childrenEnabled": False, "memoryEnabled": False}
            assert service.store.runtime_settings(copied_bot_conv) == {"childrenEnabled": False, "memoryEnabled": False}

    asyncio.run(scenario())


def test_files_no_overlapping_bot_skills_mount_and_longest_prefix_match(tmp_path: Path):
    """Bot mount uses explicit physical roots without overlapping /workspace/skills/; RecordedFiles matches longest prefix."""
    from deepagents.middleware.filesystem import _permission_error

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, platform):
            ws_folder = Path(await platform.workspace_folder(WORKSPACE))
            for name in ("allowed-skill", "secret-skill"):
                sdir = ws_folder / "skills" / name
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name}\n---\n", encoding="utf-8")
                gdir = service.skills.user_root / name
                gdir.mkdir(parents=True, exist_ok=True)
                (gdir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name}\n---\n", encoding="utf-8")

            bot_id = service.bots.make_bot(WORKSPACE, {"name": "SkillBot", "model": "model", "skills": ["allowed-skill"]})["id"]
            bot_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"), bot_id)
            turn = service.store.new_turn(bot_conv, WORKSPACE, "Check skills")

            backend, fs = await service.files.mount(turn)
            # No overlapping /workspace/skills/ virtual mount!
            assert "/workspace/skills/" not in backend.routes
            assert "/workspace/skills/" not in fs.mounts
            assert "/workspace/" in fs.mounts
            assert "/skills/workspace/" in fs.mounts
            assert "/skills/global/" in fs.mounts

            # Selected skill allowed; unselected skill denied under both /workspace/skills/ and /skills/workspace/
            assert _permission_error(fs._permissions, "read", backend, "/workspace/skills/allowed-skill/SKILL.md") is None
            assert _permission_error(fs._permissions, "write", backend, "/workspace/skills/allowed-skill/SKILL.md") is None
            assert _permission_error(fs._permissions, "read", backend, "/workspace/skills/secret-skill/SKILL.md") is not None
            assert _permission_error(fs._permissions, "write", backend, "/workspace/skills/secret-skill/SKILL.md") is not None
            assert _permission_error(fs._permissions, "read", backend, "/skills/workspace/allowed-skill/SKILL.md") is None
            assert _permission_error(fs._permissions, "read", backend, "/skills/workspace/secret-skill/SKILL.md") is not None
            assert _permission_error(fs._permissions, "read", backend, "/skills/global/allowed-skill/SKILL.md") is None
            assert _permission_error(fs._permissions, "write", backend, "/skills/global/allowed-skill/SKILL.md") is not None
            assert _permission_error(fs._permissions, "read", backend, "/skills/global/secret-skill/SKILL.md") is not None

            # RecordedFiles.awrap_tool_call uses longest-prefix match even when parent prefix is inserted first
            root_parent = tmp_path / "mount_parent"
            root_nested = tmp_path / "mount_nested"
            root_parent.mkdir()
            root_nested.mkdir()
            nested_mounts = {
                "/workspace/": Folder(root_dir=root_parent, virtual_mode=True),
                "/workspace/nested/": Folder(root_dir=root_nested, virtual_mode=True),
            }
            recorder = RecordedFiles(service, turn, nested_mounts, backend=backend)

            async def write_handler(request):
                vpath = request.tool_call["args"]["file_path"]
                if vpath.startswith("/workspace/nested/"):
                    target = root_nested / vpath.removeprefix("/workspace/nested/")
                else:
                    target = root_parent / vpath.removeprefix("/workspace/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("written", encoding="utf-8")
                return "ok"

            req_nested = SimpleNamespace(
                tool_call={"name": "write_file", "id": "tc_nested", "args": {"file_path": "/workspace/nested/note.txt"}},
                state={},
            )
            await recorder.awrap_tool_call(req_nested, write_handler)
            req_sibling = SimpleNamespace(
                tool_call={"name": "write_file", "id": "tc_sibling", "args": {"file_path": "/workspace/nested_other/note.txt"}},
                state={},
            )
            await recorder.awrap_tool_call(req_sibling, write_handler)

            recorded_paths = {row[0] for row in service.store.db.execute("SELECT path FROM file_changes").fetchall()}
            assert str(root_nested / "note.txt") in recorded_paths
            assert str(root_parent / "nested" / "note.txt") not in recorded_paths
            assert str(root_parent / "nested_other" / "note.txt") in recorded_paths

            # Path edge cases: no-trailing-slash mount keys, double-slash repeated prefix, Windows backslashes, traversal
            no_slash_mounts = {"/workspace": root_parent, "/workspace/foo": root_nested}
            assert _match_mount(no_slash_mounts, "/workspace/foo_bar/a.txt") == ("/workspace", "foo_bar/a.txt")
            assert _match_mount(no_slash_mounts, "/workspace/foo/a.txt") == ("/workspace/foo", "a.txt")
            assert _match_mount(nested_mounts, "/workspace//workspace/a.txt") == ("/workspace/", "workspace/a.txt")
            assert _match_mount(nested_mounts, "/workspace\\nested\\a.txt") == ("/workspace/nested/", "a.txt")
            assert _match_mount(nested_mounts, "/workspace/./nested//a.txt") == ("/workspace/nested/", "a.txt")

            # Traversal inside a nested mount is still rejected by RecordedFiles
            req_traversal = SimpleNamespace(
                tool_call={"name": "write_file", "id": "tc_trav", "args": {"file_path": "/workspace/nested/../escape.txt"}},
                state={},
            )
            trav_res = await recorder.awrap_tool_call(req_traversal, write_handler)
            assert getattr(trav_res, "status", None) == "error"

    asyncio.run(scenario())


def test_changes_scan_10mib_cap_never_reads_or_stores_oversized_files(tmp_path: Path, monkeypatch):
    """Files > 10 MiB are never read into memory or stored in file_images; tracked by (size, mtime_ns) with reversible=False."""
    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, platform):
            ws_folder = Path(await platform.workspace_folder(WORKSPACE))
            big_existing = ws_folder / "big_existing.bin"
            exact_limit = ws_folder / "exact_10m.bin"
            small_file = ws_folder / "small.txt"

            # Sparse/fast write of >10 MiB and exact 10 MiB files
            with big_existing.open("wb") as fh:
                fh.truncate(MAX_SNAPSHOT_BYTES + 1)
            with exact_limit.open("wb") as fh:
                fh.truncate(MAX_SNAPSHOT_BYTES)
            small_file.write_text("v1", encoding="utf-8")

            read_names: list[str] = []
            real_read_bytes = Path.read_bytes

            def spy_read_bytes(self: Path) -> bytes:
                read_names.append(self.name)
                return real_read_bytes(self)

            monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

            before = await service.changes.scan(WORKSPACE, ws_folder)
            assert "big_existing.bin" not in read_names
            assert "exact_10m.bin" in read_names
            assert "small.txt" in read_names
            oversized_blobs = service.store.db.execute(
                "SELECT COUNT(*) FROM file_images WHERE length(content) > ?", (MAX_SNAPSHOT_BYTES,)
            ).fetchone()[0]
            assert oversized_blobs == 0
            exact_blobs = service.store.db.execute(
                "SELECT COUNT(*) FROM file_images WHERE length(content) = ?", (MAX_SNAPSHOT_BYTES,)
            ).fetchone()[0]
            assert exact_blobs == 1

            # Simulate a run modifying big_existing (via size/mtime), creating big_new (>10 MiB), and editing small.txt
            read_names.clear()
            with big_existing.open("ab") as fh:
                fh.write(b"Z")
            st = big_existing.stat()
            os.utime(big_existing, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

            big_new = ws_folder / "big_new.bin"
            with big_new.open("wb") as fh:
                fh.truncate(MAX_SNAPSHOT_BYTES + 128)
            small_file.write_text("v2", encoding="utf-8")

            after = await service.changes.scan(WORKSPACE, ws_folder)
            assert "big_existing.bin" not in read_names
            assert "big_new.bin" not in read_names
            assert "exact_10m.bin" not in read_names  # unchanged exact-10MiB file skipped too
            assert "small.txt" in read_names

            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "run script")
            service.changes.record_run(turn, "call-run-big", ws_folder, before, after)
            service.changes.card(turn)

            # Zero BLOBs > 10 MiB in file_images
            assert service.store.db.execute(
                "SELECT COUNT(*) FROM file_images WHERE length(content) > ?", (MAX_SNAPSHOT_BYTES,)
            ).fetchone()[0] == 0

            snap = service.store.read(cid, WORKSPACE)
            [change_card] = cards(snap, "changes")
            by_obj = {item["objectId"]: item for item in change_card["items"]}
            assert by_obj["/workspace/big_existing.bin"]["kind"] == "updated"
            assert by_obj["/workspace/big_existing.bin"]["reversible"] is False
            assert by_obj["/workspace/big_new.bin"]["kind"] == "created"
            assert by_obj["/workspace/big_new.bin"]["reversible"] is False
            assert by_obj["/workspace/small.txt"]["kind"] == "updated"
            assert by_obj["/workspace/small.txt"]["reversible"] is True

            # Undo restores small.txt cleanly and skips oversized files without reading or crashing
            read_names.clear()
            await service.changes.revert(WORKSPACE, cid, turn["id"], "undo")
            assert small_file.read_text(encoding="utf-8") == "v1"
            assert big_new.exists()
            assert big_existing.stat().st_size == MAX_SNAPSHOT_BYTES + 2
            assert "big_existing.bin" not in read_names
            assert "big_new.bin" not in read_names

            # Redo restores small.txt cleanly
            await service.changes.revert(WORKSPACE, cid, turn["id"], "redo")
            assert small_file.read_text(encoding="utf-8") == "v2"

            # Deleting an oversized file is tracked as deleted + reversible=False, and undo on an oversized-only turn is safe
            before_del = await service.changes.scan(WORKSPACE, ws_folder)
            big_new.unlink()
            after_del = await service.changes.scan(WORKSPACE, ws_folder)
            turn_del = service.store.new_turn(cid, WORKSPACE, "delete big")
            service.changes.record_run(turn_del, "call-run-del", ws_folder, before_del, after_del)
            service.changes.card(turn_del)
            snap_del = service.store.read(cid, WORKSPACE)
            del_card = next(c for c in cards(snap_del, "changes") if c["id"] == "changes_" + turn_del["id"])
            assert del_card["items"] == [
                {
                    "callId": del_card["items"][0]["callId"],
                    "objectId": "/workspace/big_new.bin",
                    "label": "big_new.bin",
                    "kind": "deleted",
                    "openTarget": None,
                    "reversible": False,
                }
            ]
            assert del_card["undone"] is False
            await service.changes.revert(WORKSPACE, cid, turn_del["id"], "undo")
            assert service.store.db.execute(
                "SELECT COUNT(*) FROM file_images WHERE length(content) > ?", (MAX_SNAPSHOT_BYTES,)
            ).fetchone()[0] == 0

            # Transition A: <=10 MiB edited then grown >10 MiB in the same turn (also via RecordedFiles.awrap_tool_call)
            read_names.clear()
            grow_file = ws_folder / "grow_then_big.bin"
            grow_file.write_bytes(b"tiny-v1")
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "BigBot", "model": "model"})["id"]
            bot_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"), bot_id)
            turn_grow = service.store.new_turn(bot_conv, WORKSPACE, "grow file")
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT INTO bot_wakes VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                    ("wake-grow", WORKSPACE, bot_id, bot_id, bot_conv, time.time(), encode({"kind": "you"}), "Grow", turn_grow["id"], "done"),
                )
            backend_grow, fs_grow = await service.files.mount(turn_grow)

            async def step1_small(_req):
                grow_file.write_bytes(b"tiny-v2")
                return "ok"

            async def step2_oversized(_req):
                with grow_file.open("wb") as fh:
                    fh.truncate(MAX_SNAPSHOT_BYTES + 64)
                return "ok"

            await fs_grow.awrap_tool_call(
                SimpleNamespace(tool_call={"name": "write_file", "id": "tc-g1", "args": {"file_path": "/workspace/grow_then_big.bin"}}, state={}),
                step1_small,
            )
            read_names.clear()
            await fs_grow.awrap_tool_call(
                SimpleNamespace(tool_call={"name": "write_file", "id": "tc-g2", "args": {"file_path": "/workspace/grow_then_big.bin"}}, state={}),
                step2_oversized,
            )
            # Only the 7-byte pre-write state was read once; the >10 MiB post-write state was never read.
            assert read_names == ["grow_then_big.bin"]
            # A subsequent RecordedFiles tool call on the already >10 MiB file reads 0 bytes before or after.
            read_names.clear()

            async def step3_still_oversized(_req):
                with grow_file.open("ab") as fh:
                    fh.write(b"!")
                st3 = grow_file.stat()
                os.utime(grow_file, ns=(st3.st_atime_ns, st3.st_mtime_ns + 1_000_000_000))
                return "ok"

            await fs_grow.awrap_tool_call(
                SimpleNamespace(tool_call={"name": "write_file", "id": "tc-g3", "args": {"file_path": "/workspace/grow_then_big.bin"}}, state={}),
                step3_still_oversized,
            )
            assert read_names == []
            service.changes.card(turn_grow)
            grow_snap = service.store.read(bot_conv, WORKSPACE)
            grow_card = next(c for c in cards(grow_snap, "changes") if c["id"] == "changes_" + turn_grow["id"])
            assert grow_card["items"][0]["reversible"] is False
            projected_grow = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"))
            grow_run = next(r for r in projected_grow["runs"] if r["id"] == "wake-grow")
            assert all(eff["reversible"] is False for eff in grow_run["effects"])
            # Undoing must NOT overwrite the >10 MiB file using step1's reversible snapshot
            await service.changes.revert(WORKSPACE, bot_conv, turn_grow["id"], "undo")
            assert grow_file.stat().st_size == MAX_SNAPSHOT_BYTES + 65

            # Transition B: >10 MiB shrinks to <=10 MiB during a turn -> reversible=False (cannot restore un-snapshotted >10 MiB)
            read_names.clear()
            before_shrink = await service.changes.scan(WORKSPACE, ws_folder)
            assert "grow_then_big.bin" not in read_names
            grow_file.write_bytes(b"shrunk")
            after_shrink = await service.changes.scan(WORKSPACE, ws_folder)
            turn_shrink = service.store.new_turn(cid, WORKSPACE, "shrink big")
            service.changes.record_run(turn_shrink, "call-shrink", ws_folder, before_shrink, after_shrink)
            service.changes.card(turn_shrink)
            shrink_snap = service.store.read(cid, WORKSPACE)
            shrink_card = next(c for c in cards(shrink_snap, "changes") if c["id"] == "changes_" + turn_shrink["id"])
            shrink_item = next(i for i in shrink_card["items"] if i["objectId"] == "/workspace/grow_then_big.bin")
            assert shrink_item["kind"] == "updated" and shrink_item["reversible"] is False

            # Transition C: reversible <=10 MiB file grown >10 MiB by user AFTER turn, then Undo -> never reads >10 MiB
            import modules.agent.backend.changes as changes_mod

            shared_reads: list[str] = []
            real_read_shared = changes_mod.read_bytes_shared

            def spy_read_shared(path: Path) -> bytes:
                shared_reads.append(path.name)
                return real_read_shared(path)

            monkeypatch.setattr(changes_mod, "read_bytes_shared", spy_read_shared)
            before_post = await service.changes.scan(WORKSPACE, ws_folder)
            small_file.write_text("v3", encoding="utf-8")
            after_post = await service.changes.scan(WORKSPACE, ws_folder)
            turn_post = service.store.new_turn(cid, WORKSPACE, "small edit")
            service.changes.record_run(turn_post, "call-post", ws_folder, before_post, after_post)
            service.changes.card(turn_post)
            with small_file.open("wb") as fh:
                fh.truncate(MAX_SNAPSHOT_BYTES + 512)
            read_names.clear()
            shared_reads.clear()
            await service.changes.revert(WORKSPACE, cid, turn_post["id"], "undo")
            assert "small.txt" not in read_names
            assert "small.txt" not in shared_reads
            assert small_file.read_text(encoding="utf-8") == "v2"
            assert service.store.db.execute(
                "SELECT COUNT(*) FROM file_images WHERE length(content) > ?", (MAX_SNAPSHOT_BYTES,)
            ).fetchone()[0] == 0

    asyncio.run(scenario())


def test_non_file_change_cards_humanize_raw_actions_and_legacy_bot_effects(tmp_path: Path):
    """Non-file changes without module change records display humanized labels rather than raw action identifiers."""
    assert humanize_action("chart.add_to_watchlist") == "Chart · Add to watchlist"
    assert humanize_action("platform.settings.write") == "Settings write"
    assert humanize_action("market.write_watchlist") == "Market · Write watchlist"

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="ok")]) as (service, _):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "Modify settings")
            await service.changes.collect(turn, "chart.add_to_watchlist", "call-1")
            await service.changes.collect(turn, "platform.settings.write", "call-2")
            service.changes.card(turn)
            snap = service.store.read(cid, WORKSPACE)
            [change_card] = cards(snap, "changes")
            labels = [(item["label"], item.get("action"), item["reversible"]) for item in change_card["items"]]
            assert labels == [
                ("Chart · Add to watchlist", "chart.add_to_watchlist", False),
                ("Settings write", "platform.settings.write", False),
            ]

            # Legacy persisted bot turn_changes row with raw action label is humanized on projection
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "AuditBot", "model": "model"})["id"]
            bot_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"), bot_id)
            bot_turn = service.store.new_turn(bot_conv, WORKSPACE, "Legacy action")
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT INTO bot_wakes VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                    ("wake-legacy", WORKSPACE, bot_id, bot_id, bot_conv, time.time(), encode({"kind": "you"}), "Legacy", bot_turn["id"], "done"),
                )
                service.changes.add(
                    bot_turn,
                    "market",
                    {"callId": "legacy-call", "objectId": None, "label": "market.write_watchlist", "openTarget": None, "kind": "updated", "reversible": False},
                )
            projected = project_bot(service.bots, WORKSPACE, service.bots.entry(WORKSPACE, bot_id, "bot"))
            assert projected["runs"][0]["effects"][0]["label"] == "Market · Write watchlist"
            assert projected["runs"][0]["effects"][0]["action"] == "market.write_watchlist"
            assert projected["runs"][0]["effects"][0]["what"] == "updated"

    asyncio.run(scenario())
