"""Developer document recovery, atomic save, workspace purge, module scaffold,
and external-edit undo/redo regression tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError

from modules.developer.backend import templates as dev_templates
from modules.developer.backend.documents.service import DocumentService
from modules.developer.backend.projects.service import ProjectService


def test_developer_recovery_purge_atomic_save_and_module_scaffold(tmp_path):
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
        mods_dir = tmp_path / "mods"
        mods_dir.mkdir()
        with pytest.raises(ContractError):
            await dev_templates.create_module(mods_dir, "Bad", "../escape")
        generated = dev_templates.files("safe_mod", 'Quote """Name"""\nLine2')
        compile(generated["backend/entry.py"], "entry.py", "exec")
        assert json.loads(generated["talyx.module.json"])["name"] == 'Quote """Name"""\nLine2'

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
        saved = await docs.save({"documentId": opened["documentId"], "expectedVersion": edited["version"]}, caller)
        assert target.read_text(encoding="utf-8") == "v2\n"

        await docs.edit({"documentId": opened["documentId"], "expectedVersion": saved["version"], "content": "v3\n"}, caller)
        target.unlink()
        await docs.discard(opened["documentId"])
        assert not (tmp_path / "doc-store" / "recovery").exists() or not list((tmp_path / "doc-store" / "recovery").glob("*.json"))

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
    """Redo after undoing an unpolled external disk edit restores disk & buffer cleanly."""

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

        await docs.revert("ai-save-1", "redo")
        assert target.read_text(encoding="utf-8") == "v2\n"
        rec = docs.record(opened["documentId"])
        assert rec["content"] == "v2\n"
        assert rec["baseContent"] == "v2\n"

    asyncio.run(scenario())
