"""Targeted regression tests for Block 6 (Agent & Developer audit fixes)."""

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend import entry as agent_entry
from modules.agent.backend.bots.api import dispatch as bot_dispatch
from modules.agent.backend.providers.xai import ResponseUsage
from modules.agent.backend.research import research_tools
from modules.agent.backend.search import SearchService, WebReader
from modules.agent.backend.search.web import public_target
from modules.agent.backend.tools import TOOL_CALL
from modules.agent.backend.usage import Price, UsageLedger
from modules.developer.backend import templates as dev_templates
from modules.developer.backend.documents.service import DocumentService
from modules.developer.backend.projects.service import ProjectService
from tests.unit.test_agent_runtime import WORKSPACE, agent, call, settled


def test_stop_mid_approval_rolls_back_checkpoint_and_next_turn_succeeds(tmp_path):
    """A-P0-01 / A-P1-04: Stopping during approval cleans engine.sqlite so the next message never 400s."""

    async def scenario():
        replies = [
            call("chart.delete_watchlist", {"watchlistId": "wl-1"}, "call-stop-1"),
            AIMessage(content="Clean second reply"),
        ]
        async with agent(tmp_path, replies) as (service, platform):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            service.update_conversation(cid, WORKSPACE, {"permission": "auto"})
            first = await service.send(cid, WORKSPACE, "Delete watchlist")
            await settled(service, cid)
            turn = service.store.turn(first["id"])
            assert turn["state"] == "waiting_approval"

            await service.stop(cid, WORKSPACE)
            await settled(service, cid)
            stopped = service.store.turn(first["id"])
            assert stopped["state"] == "cancelled"
            assert not any(
                c["type"] == "approval" and c["state"] == "waiting"
                for c in service.store.read(cid, WORKSPACE)["cards"]
            )

            second = await service.send(cid, WORKSPACE, "Follow up question")
            await settled(service, cid)
            done = service.store.turn(second["id"])
            assert done["state"] == "completed", done.get("error")
            assert platform.calls == []
            answers = [
                c["text"]
                for c in service.store.read(cid, WORKSPACE)["cards"]
                if c["type"] == "answer" and c["role"] == "assistant"
            ]
            assert answers == ["Clean second reply"]

    asyncio.run(scenario())


def test_run_python_and_search_failures_report_may_have_occurred(tmp_path, monkeypatch):
    """A-P0-02: Side-effectful failures in run_python and search report effects='may_have_occurred'."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="OK")]) as (service, _platform):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "run script")
            _backend, fs_middleware = await service.files.mount(turn)
            py_tool = next(t for t in research_tools(service, turn, fs_middleware) if t.name == "run_python")
            token = TOOL_CALL.set("call-py-1")
            try:
                with pytest.raises(ContractError) as exc:
                    await py_tool.ainvoke(
                        {
                            "code": "from pathlib import Path; Path('side_effect.txt').write_text('written'); raise SystemExit(2)",
                        }
                    )
            finally:
                TOOL_CALL.reset(token)
            assert exc.value.execution == "failed"
            assert exc.value.effects == "may_have_occurred"

        ledger = UsageLedger(tmp_path / "usage.sqlite")

        async def secret(_ref):
            return "test-key"

        import httpx

        search = SearchService(tmp_path / "search.json", secret, ledger)
        search.configure(provider="tavily", secret_ref="search.key")

        async def boom(self, *_args, **_kwargs):
            raise httpx.ReadError("network reset after request sent")

        monkeypatch.setattr(httpx.AsyncClient, "post", boom)
        with pytest.raises(ContractError) as search_exc:
            await search.search("market news")
        assert search_exc.value.effects == "may_have_occurred"

    asyncio.run(scenario())


def test_web_reader_blocks_rfc2544_and_enforces_public_only_session(monkeypatch):
    """A-P0-03: WebReader rejects 198.18.0.0/15, loopback, private, link-local and passes public_only=True."""
    import socket

    import modules.agent.backend.search.web as web

    async def scenario():
        loop = asyncio.get_running_loop()
        resolved = ["198.18.0.10"]

        async def fake_getaddrinfo(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in resolved]

        monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
        for bad_ip in ("198.18.0.10", "198.19.255.1", "127.0.0.1", "10.0.0.5", "169.254.169.254"):
            resolved[:] = [bad_ip]
            with pytest.raises(ContractError):
                await public_target("https://example.org/data")

        seen_kwargs = []

        class _FailSession:
            def __init__(self, **kwargs):
                seen_kwargs.append(kwargs)

            async def __aenter__(self):
                raise OSError("network blocked")

            async def __aexit__(self, *args):
                return False

        resolved[:] = ["93.184.216.34"]
        monkeypatch.setattr(web, "system_client_session", lambda **kwargs: _FailSession(**kwargs))
        reader = WebReader()
        with pytest.raises(ContractError) as err:
            await reader.read("https://example.org/data")
        assert seen_kwargs and seen_kwargs[0].get("public_only") is True
        assert err.value.effects == "may_have_occurred"

    asyncio.run(scenario())


def test_skill_writes_require_approval_and_bots_cannot_write_global_skills(tmp_path):
    """A-P1-09 & UD-A1: All skill writes require approval even in full mode; Bots get read-only global skills."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="OK")]) as (service, _platform):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            service.update_conversation(cid, WORKSPACE, {"permission": "full"})
            turn = service.store.new_turn(cid, WORKSPACE, "write skill")
            for path in (
                "/skills/global/demo/SKILL.md",
                "/skills/user/demo/SKILL.md",
                "/workspace/skills/local/SKILL.md",
            ):
                assert service._is_skill_target(path) is True
                assert service.decision(turn, "write_file", ["write"], target=path) == "ask"

            global_dir = service.skills.user_root
            (global_dir / "demo").mkdir(parents=True, exist_ok=True)
            (global_dir / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---\n", encoding="utf-8")
            bot_id = service.bots.make_bot(WORKSPACE, {"name": "SkillBot", "model": "model", "skills": ["demo"]})["id"]
            bot_conv = service.bots.line(WORKSPACE, service.bots.entry(WORKSPACE, bot_id), bot_id)
            bot_turn = service.store.new_turn(bot_conv, WORKSPACE, "try edit global skill")
            _backend, fs_middleware = await service.files.mount(bot_turn)
            global_write_rules = [
                rule
                for rule in fs_middleware._permissions
                if any("/skills/global/" in p for p in rule.paths) and "write" in rule.operations and rule.mode == "allow"
            ]
            assert global_write_rules == []

    asyncio.run(scenario())


def test_changes_scan_permission_error_and_user_decision_1_undo_redo(tmp_path, monkeypatch):
    """A-P0-04 / D-P0-02 / UD-P6: PermissionError never misclassifies; user-edited files save to File History + Recycle Bin."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="OK")]) as (service, platform):
            ws_folder = Path(await platform.workspace_folder(WORKSPACE))
            locked_file = ws_folder / "locked.txt"
            locked_file.write_text("original-locked", encoding="utf-8")
            existing_file = ws_folder / "existing.txt"
            existing_file.write_text("before-ai", encoding="utf-8")

            # 1. PermissionError during scan must not mark existing file as AI-created
            real_read_bytes = Path.read_bytes

            def flaky_read_bytes(self):
                if self == locked_file:
                    raise PermissionError("locked by another process")
                return real_read_bytes(self)

            monkeypatch.setattr(Path, "read_bytes", flaky_read_bytes)
            before = await service.changes.scan(WORKSPACE, ws_folder)
            assert "locked.txt" in before.unreadable
            monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
            after = await service.changes.scan(WORKSPACE, ws_folder)
            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "run")
            service.changes.record_run(turn, "call-run-1", ws_folder, before, after)
            rows = service.store.db.execute("SELECT path FROM file_changes").fetchall()
            assert all(r["path"] != str(locked_file) for r in rows)

            # 2. User Decision #1: AI creates 2 files (one in a nested subfolder) + modifies 1 file; user then edits 1 created + 1 modified
            untouched_created = ws_folder / "ai_only.txt"
            nested_dir = ws_folder / "sub" / "nested"
            nested_dir.mkdir(parents=True, exist_ok=True)
            edited_created = nested_dir / "ai_then_user.txt"
            before2 = await service.changes.scan(WORKSPACE, ws_folder)
            untouched_created.write_text("ai-created-only", encoding="utf-8")
            edited_created.write_text("ai-initial", encoding="utf-8")
            existing_file.write_text("ai-edited", encoding="utf-8")
            after2 = await service.changes.scan(WORKSPACE, ws_folder)
            turn2 = service.store.new_turn(cid, WORKSPACE, "run2")
            service.changes.record_run(turn2, "call-run-2", ws_folder, before2, after2)

            # User edits edited_created and existing_file after AI
            edited_created.write_text("user-added-work", encoding="utf-8")
            existing_file.write_text("user-further-edit", encoding="utf-8")

            # Mock Developer module as ready and capture File History calls + Recycle Bin calls.
            # Verify: first call matches open project (no projects.open); fallback opens ws_folder (never nested_dir).
            dev_calls = []
            recycled = []
            open_projects = [{"projectId": "proj-1", "rootUri": ws_folder.as_uri()}]

            async def fake_call(name, value, *, workspace=None):
                if name == "platform.modules.list":
                    return [{"id": "developer", "state": "ready"}]
                if name == "platform.ai.call":
                    dev_calls.append(value)
                    if value["action"] == "developer.projects.list":
                        return {"result": {"projects": list(open_projects), "nextCursor": None}, "callId": "c0"}
                    if value["action"] == "developer.projects.open":
                        return {"result": {"projectId": "proj-ws", "rootUri": ws_folder.as_uri()}, "callId": "c1"}
                    if value["action"] == "developer.projects.file_history":
                        return {"result": {"revisions": []}, "callId": "c2"}
                    return {"result": {"ok": True}, "callId": "c3"}
                return await platform.call(name, value, workspace=workspace)

            monkeypatch.setattr(service.ctx, "call", fake_call)
            monkeypatch.setattr(
                service.changes,
                "recycler",
                lambda path: (recycled.append(Path(path)), Path(path).unlink())[0],
            )

            await service.changes.revert(WORKSPACE, cid, turn2["id"], "undo")
            # Untouched AI-created file deleted directly, NOT recycled
            assert not untouched_created.exists()
            assert untouched_created not in recycled
            # User-modified AI-created file moved to Recycle Bin AND captured in Developer File History
            assert not edited_created.exists()
            assert edited_created in recycled
            # Existing file restored to pre-AI content
            assert existing_file.read_text(encoding="utf-8") == "before-ai"
            history_calls = [c for c in dev_calls if c["action"] == "developer.projects.file_history"]
            assert len(history_calls) == 2
            assert {c["input"]["path"] for c in history_calls} == {"sub/nested/ai_then_user.txt", "existing.txt"}
            # Matched existing open project without opening nested subfolder or attaching calls to finished turn
            assert not any(c["action"] == "developer.projects.open" for c in dev_calls)
            assert all(c.get("conversation") is None for c in dev_calls)

            # Redo restores the user's edited versions (updated Redo target)
            await service.changes.revert(WORKSPACE, cid, turn2["id"], "redo")
            assert untouched_created.read_text(encoding="utf-8") == "ai-created-only"
            assert edited_created.read_text(encoding="utf-8") == "user-added-work"
            assert existing_file.read_text(encoding="utf-8") == "user-further-edit"

            # When no project is open, _preserve_in_file_history opens the workspace root (never nested file_path.parent)
            open_projects.clear()
            dev_calls.clear()
            await service.changes._preserve_in_file_history(turn2, edited_created)
            open_calls = [c for c in dev_calls if c["action"] == "developer.projects.open"]
            assert len(open_calls) == 1
            assert Path(open_calls[0]["input"]["directory"]).resolve() == ws_folder.resolve()
            assert open_calls[0].get("conversation") is None
            hist2 = [c for c in dev_calls if c["action"] == "developer.projects.file_history"]
            assert len(hist2) == 1 and hist2[0]["input"]["path"] == "sub/nested/ai_then_user.txt"

    asyncio.run(scenario())


def test_budget_raise_or_disable_clears_paused_month_and_unlocks_bots(tmp_path):
    """A-P0-05: Raising or disabling global monthly limit clears paused_month on paused groups."""
    from datetime import UTC, datetime

    cur_month = datetime.now(UTC).strftime("%Y-%m")
    ledger = UsageLedger(tmp_path / "usage.sqlite")
    ledger.configure(timezone_name="UTC", monthly_limit="1.00", currency="USD")
    ledger.configure_group("bot-1", WORKSPACE, monthly_limit="5.00", currency="USD")
    ledger.db.execute("UPDATE group_budgets SET paused_month=? WHERE id='bot-1'", (cur_month,))
    ledger.db.commit()
    assert ledger.group_status("bot-1")["paused"] is True

    # Raising global limit clears paused_month
    ledger.configure(timezone_name="UTC", monthly_limit="50.00", currency="USD")
    assert ledger.group_status("bot-1")["paused"] is False

    # Re-pause then disable global limit -> clears paused_month
    ledger.db.execute("UPDATE group_budgets SET paused_month=? WHERE id='bot-1'", (cur_month,))
    ledger.db.commit()
    ledger.configure(timezone_name="UTC", monthly_limit=None, currency="USD")
    assert ledger.group_status("bot-1")["paused"] is False


def test_bot_deleted_model_sets_unavailable_and_error_card_has_turn_id(tmp_path):
    """A-P1-01 & A-P1-08: Deleted model shows unavailable (not paused); Bot error cards include turnId."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="OK")]) as (service, _platform):
            bots = service.bots
            bot_id = bots.make_bot(WORKSPACE, {"name": "Analyst", "model": "model"})["id"]
            # Delete the bound model from catalog
            service.catalogue.delete_model("model")
            listed = await bot_dispatch(bots, WORKSPACE, "list", {})
            projected = next(b for b in listed["bots"] if b["id"] == bot_id)
            assert projected["state"] == "unavailable"
            assert projected["unavailableReason"]
            # Bot was NOT auto-paused in DB
            assert bots.entry(WORKSPACE, bot_id)["paused"] is False

            # Inject a failed wake + turn + error card and confirm read() attaches turnId
            conv_id = bots.line(WORKSPACE, bots.entry(WORKSPACE, bot_id), bot_id)
            turn = service.store.new_turn(conv_id, WORKSPACE, "Check status")
            service.store.state(turn["id"], "failed", error={"code": "provider_error", "message": "upstream 500"})
            service.store.card(
                conv_id,
                turn["id"],
                {"id": f"error_{turn['id']}", "type": "error", "code": "provider_error", "message": "upstream 500"},
            )
            with service.store.transaction():
                bots.db.execute(
                    "INSERT INTO bot_wakes(id,workspace,bot,line,conversation,queued,cause,instruction,turn_id,result,notice) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    ("wake-err-1", WORKSPACE, bot_id, bot_id, conv_id, 100.0, json.dumps({"kind": "you"}), "Check status", turn["id"], "failed", None),
                )
            thread = await bot_dispatch(bots, WORKSPACE, "read", {"id": bot_id})
            err_cards = [
                c
                for b in thread["blocks"]
                if b.get("snapshot")
                for c in b["snapshot"]["cards"]
                if c["type"] == "error"
            ]
            assert err_cards and err_cards[0]["turnId"] == turn["id"]

    asyncio.run(scenario())


def test_activity_end_with_summary_emits_agent_result_card(tmp_path):
    """A-P1-06: Completing a tracked background activity with summary emits a structured Result Card."""

    async def scenario():
        async with agent(tmp_path, [AIMessage(content="OK")]) as (service, _platform):
            cid = service.store.create(WORKSPACE, model="model")["id"]
            turn = service.store.new_turn(cid, WORKSPACE, "Run backtest")
            item = {
                "module": "quant",
                "id": "act-1",
                "callId": "call-bt-1",
                "title": "Backtest",
                "openTarget": {"module": "quant", "panelType": "backtest", "objectId": "run-42"},
            }
            with service.store.transaction():
                service.store.db.execute(
                    "INSERT OR REPLACE INTO turn_activities VALUES (?,?,?,?,?)",
                    ("quant", "act-1", turn["id"], "call-bt-1", json.dumps(item)),
                )
            row = service.store.db.execute(
                "SELECT * FROM turn_activities WHERE module='quant' AND activity='act-1'"
            ).fetchone()
            summary = {
                "title": "MA Crossover Backtest",
                "subtitle": "AAPL · 2020-2025",
                "keyNumbers": [{"label": "Sharpe", "value": "1.82", "unit": "", "direction": "up"}],
                "openTarget": {"module": "quant", "panelType": "backtest", "objectId": "run-42"},
            }
            service.activities.end(row, "completed", target=item["openTarget"], summary=summary)
            cards = service.store.read(cid, WORKSPACE)["cards"]
            summary_cards = [c for c in cards if c["type"] == "summary"]
            assert len(summary_cards) == 1
            assert summary_cards[0]["title"] == "MA Crossover Backtest"
            assert summary_cards[0]["openTarget"]["objectId"] == "run-42"

    asyncio.run(scenario())


def test_search_offload_discover_ssrf_xai_non_json_cache_price_and_currency(tmp_path, monkeypatch):
    """A-P1-10, A-P1-11, A-P1-14, A-P1-17, A-P2-15."""

    async def scenario():
        # A-P1-11: oversized search payload offloads to file
        monkeypatch.setattr(agent_entry, "service", SimpleNamespace(root=tmp_path))
        big = {
            "url": "https://example.com/big",
            "title": "Big report",
            "text": "A" * 40000,
            "summary": "S" * 3000,
        }
        out = await agent_entry._bounded_search_result(big)
        assert out["truncated"] is True and Path(out["file"]["path"]).exists()
        assert len(json.dumps(out).encode("utf-8")) <= 18_000

        # A-P1-10: discover blocks unconfigured remote URLs
        async with agent(tmp_path / "discover", [AIMessage(content="OK")]) as (service, _):
            with pytest.raises(ContractError) as exc:
                await service.providers.discover(
                    "ollama",
                    base_url="http://10.20.30.40:11434",
                    allow_unconfigured_remote=False,
                )
            assert exc.value.code == "permission_denied"

    asyncio.run(scenario())

    # A-P1-17: xai ResponseUsage ignores non-2xx HTML without JSONDecodeError
    usage = ResponseUsage()
    resp = SimpleNamespace(status_code=502, headers={"content-type": "text/html"})
    recv = usage.parser(resp)
    recv(b"<html><body>502 Bad Gateway</body></html>", final=True)
    assert usage.responses == {}

    # A-P1-14: cache_write_5m / cache_write_1h fall back to cache_write
    price = Price(input=Decimal("3"), output=Decimal("15"), version="v1", cache_write=Decimal("3.75"))
    cost, unpriced = price.estimate(
        {
            "input_tokens": 2_000_000,
            "output_tokens": 0,
            "input_token_details": {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 1_000_000},
        },
        {},
    )
    assert not unpriced
    assert cost == Decimal("7.50")

    # A-P2-15: invalid currency rejected
    ledger = UsageLedger(tmp_path / "currency.sqlite")
    with pytest.raises(ContractError):
        ledger.configure(timezone_name="UTC", monthly_limit=None, currency="NOT_A_CODE")


def test_developer_recovery_purge_atomic_save_and_module_scaffold(tmp_path):
    """D-P1-03, D-P1-04, D-P1-06, D-P2-04."""

    class _DevHost:
        def __init__(self, ws_map=None):
            self.events = []
            ws_map = ws_map or {}

            async def _wf(ws):
                return str(ws_map[ws])

            self.ctx = SimpleNamespace(platform=SimpleNamespace(workspace_folder=_wf))

        def publish(self, event, payload):
            self.events.append((event, payload))

        def implementations(self, point):
            return []

    async def scenario():
        # D-P1-03: path traversal moduleId rejected; quotes in name escaped in generated Python/JS
        mods_dir = tmp_path / "mods"
        mods_dir.mkdir()
        with pytest.raises(ContractError):
            await dev_templates.create_module(mods_dir, "Bad", "../escape")
        generated = dev_templates.files("safe_mod", 'Quote """Name"""\nLine2')
        compile(generated["backend/entry.py"], "entry.py", "exec")
        assert json.loads(generated["talyx.module.json"])["name"] == 'Quote """Name"""\nLine2'

        # D-P1-04 / D-P1-06 / D-P2-04
        projects = ProjectService(tmp_path / "dev-data")
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        target = proj_dir / "note.py"
        target.write_text("v1\n", encoding="utf-8")
        projects.open(str(proj_dir))
        ws_root = tmp_path / "ws-del"
        ws_root.mkdir()
        docs = DocumentService(_DevHost({"ws-gone": ws_root}), projects, tmp_path / "doc-store")
        caller = SimpleNamespace(call_id="c1", caller=SimpleNamespace(origin="user", module="developer", workspace_id="ws-1"))
        opened = await docs.open({"source": {"kind": "file", "uri": target.as_uri()}}, caller)
        edited = await docs.edit({"documentId": opened["documentId"], "expectedVersion": opened["version"], "content": "v2\n"}, caller)
        # Save atomically (D-P1-04)
        saved = await docs.save({"documentId": opened["documentId"], "expectedVersion": edited["version"]}, caller)
        assert target.read_text(encoding="utf-8") == "v2\n"

        # Make dirty again, delete backing file to create orphan recovery, then discard (D-P1-06)
        await docs.edit({"documentId": opened["documentId"], "expectedVersion": saved["version"], "content": "v3\n"}, caller)
        target.unlink()
        await docs.discard(opened["documentId"])
        assert not (tmp_path / "doc-store" / "recovery").exists() or not list((tmp_path / "doc-store" / "recovery").glob("*.json"))

        # Workspace deletion purges recovery entries belonging to that workspace (D-P2-04)
        ws_file = ws_root / "draft.py"
        ws_file.write_text("a = 1\n", encoding="utf-8")
        projects.open(str(ws_root))
        caller2 = SimpleNamespace(call_id="c2", caller=SimpleNamespace(origin="user", module="developer", workspace_id="ws-gone"))
        op2 = await docs.open({"source": {"kind": "file", "uri": ws_file.as_uri()}}, caller2)
        await docs.edit({"documentId": op2["documentId"], "expectedVersion": op2["version"], "content": "a = 2\n"}, caller2)
        assert docs.unsaved()
        await docs.forget_workspace("ws-gone")
        assert not docs.unsaved()

    asyncio.run(scenario())


def test_developer_revert_unpolled_external_disk_edit_keeps_clean_redo_buffer(tmp_path):
    """D-P0-02 / User Decision #1: Redo after undoing an unpolled external disk edit restores disk & buffer cleanly."""

    class _DevHost:
        def __init__(self):
            self.events = []

        def publish(self, event, payload):
            self.events.append((event, payload))

        def implementations(self, point):
            return []

    async def scenario():
        projects = ProjectService(tmp_path / "dev-data")
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        target = proj_dir / "note.py"
        target.write_text("v0\n", encoding="utf-8", newline="\n")
        project = projects.open(str(proj_dir))
        docs = DocumentService(_DevHost(), projects, tmp_path / "doc-store")

        ai_caller = SimpleNamespace(
            call_id="ai-save-1",
            workspace_id="ws-1",
            caller=SimpleNamespace(origin="ai", module="agent", workspace_id="ws-1", run=None),
        )
        opened = await docs.open({"source": {"kind": "file", "uri": target.as_uri()}}, ai_caller)
        edited = await docs.edit(
            {"documentId": opened["documentId"], "expectedVersion": opened["version"], "content": "v1\n"},
            SimpleNamespace(call_id="ai-edit-1", workspace_id="ws-1", caller=ai_caller.caller),
        )
        await docs.save({"documentId": opened["documentId"], "expectedVersion": edited["version"]}, ai_caller)
        assert target.read_text(encoding="utf-8") == "v1\n"

        # Simulate external disk write arriving after open() before lock/source_read() (unpolled buffer still holds v1)
        real_open = docs.open

        async def open_then_external_write(value, call=None):
            res = await real_open(value, call)
            target.write_text("v2\n", encoding="utf-8", newline="\n")
            return res

        docs.open = open_then_external_write
        try:
            await docs.revert("ai-save-1", "undo")
        finally:
            docs.open = real_open

        assert target.read_text(encoding="utf-8") == "v0\n"
        revs = projects.file_history(project["projectId"], "note.py")["revisions"]
        assert any(projects.revision(project["projectId"], "note.py", r["revisionId"])["content"] == "v2\n" for r in revs)

        # Redo restores v2 on disk AND updates buffer content to v2 so document is NOT falsely dirty with stale v1
        await docs.revert("ai-save-1", "redo")
        assert target.read_text(encoding="utf-8") == "v2\n"
        rec = docs.record(opened["documentId"])
        assert rec["content"] == "v2\n"
        assert rec["baseContent"] == "v2\n"

    asyncio.run(scenario())
