"""Tests for Chart write_indicator(op='delete') path safety, broken indicators, and Developer dirty/conflict guard."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from talyx_sdk import ContractError
from talyx_sdk.process import Caller

from modules.chart.backend import actions
from modules.chart.backend.app import ChartApp
from modules.developer.backend.documents import actions as dev_doc_actions
from modules.developer.backend.documents.service import DocumentService
from modules.developer.backend.models import DocumentList, ListDocumentsInput
from modules.developer.backend.projects.service import ProjectService
from tests.unit.chart.fake_market import FakeMarket

USER = SimpleNamespace(caller=Caller("platform", "w1", "user"), workspace_id="w1")


class PagedDeveloperStub(FakeMarket):
    """Simulates developer.documents.list validated against Developer's real contract models."""

    def __init__(self, pages: list[dict] | None = None, unavailable: bool = False):
        super().__init__()
        self.pages = pages or [{"documents": [], "nextCursor": None}]
        self.unavailable = unavailable
        self.list_calls: list[dict] = []

    async def call(self, name, value, *, workspace=None):
        if name == "developer.documents.list":
            ListDocumentsInput.model_validate(value)
            self.list_calls.append(dict(value))
            if self.unavailable:
                raise ContractError("unknown_capability", "Developer is not enabled")
            cursor = value.get("cursor")
            idx = 0 if cursor is None else int(cursor)
            page = self.pages[idx]
            return DocumentList.model_validate(page).model_dump(mode="json")
        return await super().call(name, value, workspace=workspace)


def _call(app, payload):
    return actions.handlers(app)["write_indicator"](payload, USER)


def test_delete_rejects_path_traversal_and_symlinks_before_touching_disk(tmp_path):
    async def scenario():
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir()
        outside = tmp_path / "outside.py"
        outside.write_text("# do not delete\n", encoding="utf-8")
        app = ChartApp(PagedDeveloperStub(), tmp_path / "data", ind_dir)
        try:
            for bad in ("../outside.py", "..\\outside.py", str(outside), "", ".", "..", "sub/nested.py"):
                with pytest.raises(ContractError) as exc:
                    await _call(app, {"operation": {"op": "delete", "name": bad}})
                assert exc.value.code in ("invalid_input", "not_found"), bad
            assert outside.exists()

            # Windows directory junction (no admin required) or POSIX symlink must be rejected without touching target
            outside_dir = tmp_path / "outside_pkg"
            outside_dir.mkdir()
            (outside_dir / "main.py").write_text("# keep\n", encoding="utf-8")
            link_dir = ind_dir / "linked_pkg"
            if os.name == "nt":
                import subprocess
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link_dir), str(outside_dir)], check=True, capture_output=True)
            else:
                os.symlink(outside_dir, link_dir, target_is_directory=True)
            try:
                with pytest.raises(ContractError) as exc_link:
                    await _call(app, {"operation": {"op": "delete", "name": "linked_pkg"}})
                assert exc_link.value.code == "invalid_input"
                assert (outside_dir / "main.py").exists()
            finally:
                if os.name == "nt" and link_dir.is_junction():
                    os.rmdir(link_dir)
                elif link_dir.is_symlink():
                    link_dir.unlink()

            link_path = ind_dir / "linked.py"
            try:
                os.symlink(outside, link_path)
            except OSError:
                return
            with pytest.raises(ContractError) as exc_sym:
                await _call(app, {"operation": {"op": "delete", "name": "linked.py"}})
            assert exc_sym.value.code == "invalid_input"
            assert outside.exists()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_delete_removes_syntactically_broken_user_file_and_folder_indicators(tmp_path):
    async def scenario():
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir()
        broken_file = ind_dir / "broken_syntax.py"
        broken_file.write_text('"""@pyne"""\ndef main(:\n    pass\n', encoding="utf-8")
        broken_folder = ind_dir / "broken_pkg"
        broken_folder.mkdir()
        (broken_folder / "main.py").write_text('"""@pyne"""\nclass (\n', encoding="utf-8")

        app = ChartApp(PagedDeveloperStub(), tmp_path / "data", ind_dir)
        try:
            res1 = await _call(app, {"operation": {"op": "delete", "name": "broken_syntax.py"}})
            assert res1["name"] == "broken_syntax.py"
            assert not broken_file.exists()

            res2 = await _call(app, {"operation": {"op": "delete", "name": "broken_pkg"}})
            assert res2["name"] == "broken_pkg"
            assert not broken_folder.exists()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_delete_blocks_on_dirty_or_conflict_buffer_across_pages(tmp_path):
    async def scenario():
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir()
        pkg = ind_dir / "multi_ind"
        pkg.mkdir()
        (pkg / "main.py").write_text('"""@pyne"""\n', encoding="utf-8")
        (pkg / "helper.py").write_text("X = 1\n", encoding="utf-8")

        dev_dirty = PagedDeveloperStub(pages=[
            {"documents": [{"documentId": "d1", "uri": (pkg / "main.py").as_uri(), "version": 1, "dirty": False, "conflict": False}], "nextCursor": "1"},
            {"documents": [{"documentId": "d2", "uri": (pkg / "helper.py").as_uri(), "version": 2, "dirty": True, "conflict": False}], "nextCursor": None},
        ])
        app = ChartApp(dev_dirty, tmp_path / "data", ind_dir)
        try:
            with pytest.raises(ContractError) as exc:
                await _call(app, {"operation": {"op": "delete", "name": "multi_ind"}})
            assert exc.value.code == "conflict"
            assert len(dev_dirty.list_calls) == 2
            assert dev_dirty.list_calls[0] == {"rootUris": [pkg.resolve().as_uri()]}
            assert dev_dirty.list_calls[1] == {"rootUris": [pkg.resolve().as_uri()], "cursor": "1"}
            assert pkg.exists()

            # Conflict-only buffer also blocks deletion
            dev_conflict = PagedDeveloperStub(pages=[
                {"documents": [{"documentId": "d1", "uri": (pkg / "main.py").as_uri(), "version": 1, "dirty": False, "conflict": True}], "nextCursor": None},
            ])
            app.ctx = dev_conflict
            with pytest.raises(ContractError) as exc2:
                await _call(app, {"operation": {"op": "delete", "name": "multi_ind"}})
            assert exc2.value.code == "conflict"
            assert pkg.exists()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_delete_degrades_safely_when_developer_is_unavailable(tmp_path):
    async def scenario():
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir()
        target = ind_dir / "standalone.py"
        target.write_text('"""@pyne"""\n', encoding="utf-8")
        app = ChartApp(PagedDeveloperStub(unavailable=True), tmp_path / "data", ind_dir)
        try:
            res = await _call(app, {"operation": {"op": "delete", "name": "standalone.py"}})
            assert res["name"] == "standalone.py"
            assert not target.exists()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_delete_integrates_with_real_developer_document_service_for_file_and_folder(tmp_path):
    """Cross-module contract check against real Developer DocumentService + ProjectService (incl. Windows URI casing)."""
    async def scenario():
        ind_dir = tmp_path / "indicators"
        ind_dir.mkdir()
        single = ind_dir / "single.py"
        single.write_text('"""@pyne"""\nX = 1\n', encoding="utf-8")
        pkg = ind_dir / "pkg_ind"
        pkg.mkdir()
        (pkg / "main.py").write_text('"""@pyne"""\n', encoding="utf-8")
        helper = pkg / "helper.py"
        helper.write_text("Y = 1\n", encoding="utf-8")

        dev_host = SimpleNamespace(publish=lambda *_args, **_kw: None)
        projects = ProjectService(tmp_path / "dev-data")
        docs = DocumentService(dev_host, projects, tmp_path / "dev-data")
        project = projects.open(str(ind_dir), name="Indicators")

        single_doc = await docs.open({"source": {"kind": "file", "uri": single.as_uri(), "projectId": project["projectId"]}})
        edited_single = await docs.edit({"documentId": single_doc["documentId"], "expectedVersion": single_doc["version"], "content": '"""@pyne"""\nX = 2\n'}, USER)
        helper_doc = await docs.open({"source": {"kind": "file", "uri": helper.as_uri(), "projectId": project["projectId"]}})
        edited_helper = await docs.edit({"documentId": helper_doc["documentId"], "expectedVersion": helper_doc["version"], "content": "Y = 2\n"}, USER)

        class RealDeveloperBridge(FakeMarket):
            async def call(self, name, value, *, workspace=None):
                if name == "developer.documents.list":
                    req = ListDocumentsInput.model_validate(value)
                    items = await docs.list(req.rootUris or [])
                    selected, cursor = dev_doc_actions.page(items, req.rootUris, req.cursor, req.limit)
                    return DocumentList.model_validate({"documents": selected, "nextCursor": cursor}).model_dump(mode="json")
                return await super().call(name, value, workspace=workspace)

        app = ChartApp(RealDeveloperBridge(), tmp_path / "chart-data", ind_dir)
        try:
            # Unsaved single file and unsaved helper inside folder are both blocked by real DocumentService.list
            with pytest.raises(ContractError) as exc_single:
                await _call(app, {"operation": {"op": "delete", "name": "single.py"}})
            assert exc_single.value.code == "conflict"
            assert single.exists()

            with pytest.raises(ContractError) as exc_pkg:
                await _call(app, {"operation": {"op": "delete", "name": "pkg_ind"}})
            assert exc_pkg.value.code == "conflict"
            assert pkg.exists()

            # Once saved in Developer, both delete cleanly
            await docs.save({"documentId": edited_single["documentId"], "expectedVersion": edited_single["version"]}, USER)
            await docs.save({"documentId": edited_helper["documentId"], "expectedVersion": edited_helper["version"]}, USER)

            await _call(app, {"operation": {"op": "delete", "name": "single.py"}})
            assert not single.exists()
            await _call(app, {"operation": {"op": "delete", "name": "pkg_ind"}})
            assert not pkg.exists()
        finally:
            await app.close()

    asyncio.run(scenario())
