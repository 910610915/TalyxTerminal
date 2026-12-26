"""Real Quant SQLite/files and the actual Developer buffers, including failed and interrupted edits."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from talyx_sdk import ContractError, i18n

from modules.developer.backend.documents.service import DocumentService
from modules.developer.backend.projects.service import ProjectService
from modules.quant.backend import changes, data_formats, edit_files, workspace
from modules.quant.backend.object_routes import Services, handle_actions
from modules.quant.backend.project_paths import MODULE, source_identity
from modules.quant.backend.work_records import WorkRecords
from tests.unit.test_quant_b3_ui_projections import _LocalCtx


class EditingContext(_LocalCtx):
    def __init__(self, root, developer):
        super().__init__(root, "A")
        self.documents = DocumentService(self, ProjectService(root / "developer"), root / "developer") if developer else None
        self.actions = {"developer.documents.list": True, "developer.documents.replace_files": True}

    async def developer(self, name, args):
        if self.documents:
            return await self.call(name, args)
        return None

    async def call(self, name, args):
        if name == "platform.settings.read":
            assert args == {"module": "quant", "workspaceId": "global", "keys": ["defaultSignal"]}
            return {"values": {"defaultSignal": {"value": "original"}}}
        if name == "developer.documents.list":
            return {"documents": await self.documents.list(args["rootUris"]), "nextCursor": None}
        assert name == "developer.documents.replace_files"
        return await self.documents.replace_files(args["files"], None)


@contextmanager
def research(root, developer=False):
    ctx = EditingContext(root, developer)
    records = WorkRecords(ctx.data_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    try:
        yield services
    finally:
        services.library.close()
        services.freeze_store.close()
        records.close()


def test_builtin_presets_follow_language_without_retranslating_user_content(tmp_path):
    previous = i18n._files, i18n.language(), i18n._platform_files
    try:
        with research(tmp_path) as app:
            def presets():
                result = asyncio.run(app.ctx.handlers["read_resources"]({"part": "presets"}, None))
                return {item["id"]: item for item in result["items"]}

            i18n.configure({"zh-CN": MODULE / "locales/zh-CN.json"}, "en")
            english = presets()
            i18n.set_language("zh-CN")
            chinese = presets()
            assert english.keys() == chinese.keys()
            assert all(chinese[k]["description"] != english[k]["description"] for k in english)
            for key in ("strategy_ma_cross", "allocation_hrp", "signal_momentum_20d"):
                assert chinese[key]["name"] != english[key]["name"]
                args = {"kind": chinese[key]["kind"], "preset": key}
                created = app.store.create(args, workspace_id="A")
                assert created["name"] == chinese[key]["name"]
                custom = app.store.create({**args, "name": english[key]["name"]}, workspace_id="A")
                assert custom["name"] == english[key]["name"]
            assert chinese["signal_momentum_20d"]["formula"] == english["signal_momentum_20d"]["formula"]
            i18n.set_language("en")
            assert presets() == english
            assert app.store.get(created["id"])["name"] == created["name"]
    finally:
        i18n.configure(*previous)


def agent(app, identity, action="update_object"):
    call = SimpleNamespace(call_id=identity, workspace_id="A", caller=SimpleNamespace(origin="agent", run=None))
    return changes.recording(app.records, call, action)


def snapshot(app, name="Signal"):
    frame = pd.DataFrame({"date": ["2026-01-01"], "availableAt": ["2026-01-01T10:00:00Z"], "value": [1.0]})
    return app.library.publish_from_frame(name=name, kind="signal", values=frame, source_kind="run",
                                          workspace_id="A")["versionId"]


def setup_run(app):
    v1, v2 = snapshot(app), snapshot(app)
    obj = app.store.create({"kind": "strategy", "code": "original", "params": {"alpha": 3},
                            "libraryInputs": {"a": v1}}, workspace_id="A")
    run = app.run_store.create_record(object_record=obj, run_kind="single", settings=obj["settings"])
    source = app.run_store.run_dir(run["id"]) / "source"
    source.mkdir()
    (source / "a.py").write_bytes(b"historical helper\r\n")
    (source / obj["entry"]).write_bytes(b"historical entry\n")
    app.run_store.update(run["id"], state="completed", sourceIdentity=source_identity(source))
    obj = app.store.update(obj["id"], {"params": {"obsolete": 7}, "libraryInputs": {"a": v2}})
    project = Path(obj["directory"])
    (project / "a.py").write_bytes(b"current helper\r\n")
    (project / "extra.txt").write_bytes(b"do not delete")
    args = {"op": "apply", "runId": run["id"], "expectedVersion": obj["version"],
            "expectedProjectDigest": edit_files.project_digest(obj)}
    return app.store.get(obj["id"]), project, args, v1, v2


@pytest.mark.parametrize("developer", [True, False])
def test_apply_checks_all_versions_first_and_recovers_second_write(tmp_path, monkeypatch, developer):
    async def scenario():
        with research(tmp_path, developer) as app:
            obj, root, args, v1, v2 = setup_run(app)
            handler = app.ctx.handlers["manage_run"]
            old = source_identity(root)
            docs = app.ctx.documents
            if developer:
                for path in (root / "a.py", root / obj["entry"]):
                    await docs.open({"source": {"kind": "file", "uri": path.as_uri()}})
                buffers = [docs.snapshot(doc) for doc in docs.records.values()]
            for mismatch in ({"expectedVersion": 1}, {"expectedProjectDigest": "stale"}, {"expectedProjectDigest": None}):
                with pytest.raises(ContractError, match=".+"):
                    await handler({**args, **mismatch}, None)
                assert source_identity(root) == old
            target = docs.projects if developer else edit_files
            method = "write" if developer else "put"
            original = getattr(target, method)
            writes = []

            def interrupt(*values):
                writes.append(values)
                if len(writes) == 2:
                    raise OSError("disk full")
                return original(*values)

            with monkeypatch.context() as patch:
                patch.setattr(target, method, interrupt)
                with pytest.raises(OSError, match="disk full"):
                    await handler(args, None)
            assert source_identity(root) == old
            if developer:
                assert [docs.snapshot(doc) for doc in docs.records.values()] == buffers
            assert app.store.get(obj["id"]) == obj
            assert app.library.store.owner_refs(obj["id"])[0]["versionId"] == v2
            assert not list(app.records.db.execute("SELECT * FROM edit_journal"))
            with agent(app, "apply", "manage_run"):
                result = await handler(args, None)
            assert result["version"] == 3 and result["projectDigest"] == edit_files.project_digest(obj)
            assert result["extraFiles"] == ["extra.txt"]
            assert (root / "a.py").read_bytes() == b"historical helper\r\n"
            assert app.store.get(obj["id"])["settings"]["params"] == {"alpha": 3}
            assert app.library.store.owner_refs(obj["id"])[0]["versionId"] == v1
            await changes.revert(app, "apply", "undo")
            assert source_identity(root) == old
            assert app.library.store.owner_refs(obj["id"])[0]["versionId"] == v2
            await changes.revert(app, "apply", "redo")
            assert app.store.get(obj["id"])["version"] == 5
            assert (root / "a.py").read_bytes() == b"historical helper\r\n"
            assert app.library.store.owner_refs(obj["id"])[0]["versionId"] == v1

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", [False, True])
def test_dirty_second_buffer_never_saved_or_overwritten(tmp_path, conflict):
    async def scenario():
        with research(tmp_path, True) as app:
            obj, root, args, _, v2 = setup_run(app)
            docs = app.ctx.documents
            for path in (root / "a.py", root / obj["entry"]):
                doc = await docs.open({"source": {"kind": "file", "uri": path.as_uri()}})
            docs.set_content(docs.record(doc["documentId"]), "unsaved", "user")
            if conflict:
                path.write_bytes(b"another editor")
                await docs.refresh()
            buffers = [docs.snapshot(doc) for doc in docs.records.values()]
            assert buffers[-1]["dirty"] and buffers[-1]["conflict"] is conflict
            old = source_identity(root)
            with pytest.raises(ContractError) as error:
                await app.ctx.handlers["manage_run"]({**args, "expectedProjectDigest": edit_files.project_digest(obj)}, None)
            assert error.value.code == "conflict"
            assert [docs.snapshot(doc) for doc in docs.records.values()] == buffers
            assert old == source_identity(root)
            assert app.store.get(obj["id"]) == obj
            assert app.library.store.owner_refs(obj["id"])[0]["versionId"] == v2

    asyncio.run(scenario())


def test_restart_recovers_exact_bytes_without_replacing_later_edits(tmp_path):
    with research(tmp_path) as app:
        obj, root, _, _, _ = setup_run(app)
        edit = edit_files.ProjectEdit(app.records, obj, {"a.py": b"changed", "new": b"new"}, overwrite=True)
        edit.begin()
        edit.apply_local()
        (root / "new").write_bytes(b"my work")
    with research(tmp_path) as app:
        asyncio.run(app.store.recover())
        with pytest.raises(ContractError) as error:
            app.store.get(obj["id"])
        other = app.store.create({"kind": "signal"}, workspace_id="B")
        assert app.store.get(other["id"])["version"] == 1
        assert error.value.details["files"] == ["new"]
        assert (root / "a.py").read_bytes() == b"current helper\r\n"
        assert (root / "new").read_bytes() == b"my work"
        assert app.records.db.execute("SELECT COUNT(*) FROM edit_journal").fetchone()[0] == 1
        (root / "new").rename(root / "later")
        asyncio.run(app.store.recover())
        assert app.records.db.execute("SELECT COUNT(*) FROM edit_journal").fetchone()[0] == 0


def test_undo_changed_fields_busy_and_creation_baseline(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            version = snapshot(app)
            with agent(app, "create", "create_object"):
                obj = app.store.create({"kind": "signal", "name": "first", "fromVersion": version}, workspace_id="A")
            key = obj["id"]
            with agent(app, "rename"):
                app.store.update(key, {"name": "second"})
            app.store.update(key, {"formula": "Mean($close, 5)"})
            await changes.revert(app, "rename", "undo")
            assert app.store.get(key)["name"] == "first"
            assert app.store.get(key)["version"] == 4
            assert app.store.get(key)["settings"]["formula"] == "Mean($close, 5)"
            app.store.update(key, {"name": "user"})
            with pytest.raises(ContractError) as error:
                await changes.revert(app, "rename", "redo")
            assert error.value.details["field"] == "name"
            app.store.update(key, {"name": "first", "formula": obj["settings"]["formula"]})
            extra = Path(obj["directory"]) / "my_file.py"
            extra.write_bytes(b"preserve")
            with pytest.raises(ContractError):
                await changes.revert(app, "create", "undo")
            assert extra.read_bytes() == b"preserve"
            extra.unlink()
            run = app.run_store.create_record(object_record=obj, run_kind="single", settings={})
            with pytest.raises(ContractError) as error:
                await changes.revert(app, "create", "undo")
            assert error.value.code == "busy"
            assert app.library.store.owner_refs(key)
            app.run_store.update(run["id"], state="failed")
            await changes.revert(app, "create", "undo")
            assert not app.library.store.owner_refs(key)
            await changes.revert(app, "create", "redo")
            restored, = app.store.list()
            assert restored["id"] != key and app.library.store.owner_refs(restored["id"])[0]["versionId"] == version

    asyncio.run(scenario())


def test_conversion_rejects_handwritten_files_and_unsupported_modes(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            actions = app.ctx.handlers
            signal = await actions["create_object"]({"kind": "signal"}, None)
            path = Path(signal["directory"]) / signal["entry"]
            path.write_bytes(b"hand-written")
            with pytest.raises(ContractError) as error:
                await actions["update_object"]({"objectId": signal["objectId"], "writeAsCode": True}, None)
            assert error.value.code == "conflict"
            copy = await actions["create_object"]({"kind": "signal", "copyOf": signal["objectId"], "writeAsCode": True}, None)
            assert path.read_bytes() == b"hand-written"
            assert b"def compute" in (Path(copy["directory"]) / copy["entry"]).read_bytes()
            for kind, mode in (("allocation", "standard"), ("signal", "multi_factor"), ("signal", "tabular_ml")):
                obj = app.store.create({"kind": kind, "mode": mode}, workspace_id="A")
                with pytest.raises(ContractError):
                    await actions["update_object"]({"objectId": obj["id"], "writeAsCode": True}, None)
                assert not (Path(obj["directory"]) / obj["entry"]).exists()

    asyncio.run(scenario())


def test_workspace_copy_rebinds_only_generated_cell_and_rolls_back_failure(tmp_path, monkeypatch):
    with research(tmp_path) as app:
        obj, _, args, _, v2 = setup_run(app)
        run = args["runId"]
        nb = app.store.create({"kind": "notebook", "fromRun": {"runId": run}}, workspace_id="A")
        with pytest.raises(ContractError):
            app.run_store.delete(run, library_store=app.library.store)
        path = Path(nb["directory"]) / nb["entry"]
        doc = json.loads(path.read_bytes())
        second = {**doc["cells"][0], "id": "user", "source": f"print({run!r})"}
        doc["cells"].append(second)
        path.write_text(json.dumps(doc), encoding="utf-8")
        with monkeypatch.context() as patch:
            original = app.library.store.copy_workspace_refs

            def fail(*args):
                original(*args)
                raise OSError("copy failed")

            patch.setattr(app.library.store, "copy_workspace_refs", fail)
            with pytest.raises(OSError):
                workspace.copy_workspace(app.records, app.library, "A", "B")
        assert not workspace.owned(app.records, "B")
        assert len(app.library.store.version_refs(v2)) == 1
        assert len(list(app.store.root.iterdir())) == 2
        workspace.copy_workspace(app.records, app.library, "A", "B")
        workspace.delete_workspace(app.records, app.library, "A", False)
        review, = app.store.list(workspace_id="B", kind="notebook")
        new_run = review["settings"]["fromRun"]["runId"]
        assert new_run != run and app.run_store.get(new_run)["workspaceId"] == "B"
        copied = json.loads((Path(review["directory"]) / review["entry"]).read_bytes())
        assert new_run in copied["cells"][0]["source"] and copied["cells"][1] == second
        assert app.library.store.version_refs(v2)[0]["workspaceId"] == "B"
        with pytest.raises(ContractError):
            app.library.delete_version(v2)


def test_reference_transaction_serializes_deletion_and_rolls_back_batch(tmp_path):
    with research(tmp_path) as app, ThreadPoolExecutor(1) as workers:
        one, two = snapshot(app), snapshot(app)
        library = app.library.store
        with app.records.edit(library):
            library.sync_owner_refs(owner_id="run", owner_kind="run_pending", owner_name="locked",
                                    workspace_id="A", bindings=[(one, "input")])
            deletion = workers.submit(library.delete_version, one)
        with pytest.raises(ContractError):
            deletion.result()
        with app.records.edit(library):
            library.sync_owner_refs(owner_id="run", owner_kind="run", owner_name="done",
                                    workspace_id="A", bindings=[(one, "input")])
        assert library.version_refs(one)[0]["ownerKind"] == "run"
        library.delete_owner_refs("run")
        first, second = (app.store.create({"kind": "strategy", "fromVersion": one}, workspace_id="A") for _ in range(2))
        with pytest.raises(ContractError):
            app.store.switch_library_refs(from_version_id=one, to_version_id=two, workspace_id="A",
                                          object_ids=[first["id"], "missing"])
        assert not library.version_refs(two)
        with pytest.raises(sqlite3.IntegrityError):
            with app.records.edit(library) as db:
                library.delete_owner_refs(first["id"])
                db.execute("INSERT INTO records SELECT * FROM records")
        assert library.owner_refs(first["id"])
        assert app.store.get(second["id"])["version"] == 1


def test_upgrade_v4_backfills_notebook_bindings_without_duplicate_references(tmp_path):
    with research(tmp_path) as app:
        version = snapshot(app)
        notebook = app.store.create({"kind": "notebook", "fromVersion": version}, workspace_id="A")
        app.library.store.delete_owner_refs(notebook["id"])
        with app.records.db as db:
            db.execute("UPDATE records SET content=json_remove(content,'$.deleted','$.createdAt') WHERE id=?",
                       (notebook["id"],))
    ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: asyncio.sleep(0, result={"dataDir": str(tmp_path / "data")})))
    for _ in range(2):
        asyncio.run(data_formats.upgrade_research_records(ctx))
    with research(tmp_path) as app:
        ref, = app.library.store.version_refs(version)
        assert ref["ownerId"] == notebook["id"] and ref["bindingKind"] == "fromVersion"


@pytest.mark.slow
def test_platform_quant_replaces_only_clean_shared_document(tmp_path):
    from tests.platform.harness import real_modules, run

    async def scenario():
        async with real_modules(tmp_path, "quant", "developer") as platform:
            ws = await platform.workspace("Research")
            obj = await platform.call("quant.create_object", {"kind": "strategy", "code": "first"}, workspace=ws)
            path = Path(obj["directory"]) / obj["entry"]
            doc = await platform.call("developer.documents.open", {"source": {"kind": "file", "uri": path.as_uri()}},
                                      workspace=ws)
            args = {"objectId": obj["objectId"], "expectedVersion": 1, "expectedProjectDigest": obj["projectDigest"],
                    "code": "second\r\n"}
            result = await platform.call("quant.update_object", args, workspace=ws)
            assert result["version"] == 2 and result["projectDigest"] != obj["projectDigest"]
            assert path.read_bytes() == b"second\r\n"
            read = await platform.call("developer.documents.read", {"documentId": doc["documentId"]}, workspace=ws)
            assert read["content"] == "second\r\n" and read["version"] == doc["version"] + 1 and not read["dirty"]
            await platform.call("developer.documents.edit", {"documentId": doc["documentId"],
                                "expectedVersion": read["version"], "content": "unsaved"}, workspace=ws)
            with pytest.raises(ContractError) as error:
                await platform.call("quant.update_object", {**args, "code": "third", "expectedVersion": 2,
                                    "expectedProjectDigest": result["projectDigest"]}, workspace=ws)
            assert error.value.code == "conflict"
            assert path.read_bytes() == b"second\r\n"
            dirty = await platform.call("developer.documents.read", {"documentId": doc["documentId"]}, workspace=ws)
            assert dirty["content"] == "unsaved" and dirty["dirty"] and not dirty["conflict"]

    run(scenario())



def test_inflight_file_edit_pins_dependencies_and_disconnect_never_writes_locally(tmp_path, monkeypatch):
    async def scenario():
        with research(tmp_path, True) as app:
            obj, root, args, v1, _ = setup_run(app)
            docs = app.ctx.documents
            await docs.open({"source": {"kind": "file", "uri": (root / obj["entry"]).as_uri()}})
            baseline = source_identity(root)

            async def disconnect(name, args):
                if name == "developer.documents.list":
                    return {"documents": await docs.list(args["rootUris"]), "nextCursor": None}
                assert name == "developer.documents.replace_files"
                assert app.library.store.version_refs(v1)[0]["ownerKind"] == "edit"
                with pytest.raises(ContractError):
                    app.library.delete_version(v1)
                raise ContractError("unavailable", "Editor disconnected")

            monkeypatch.setattr(app.ctx, "call", disconnect)
            with pytest.raises(ContractError) as error:
                await app.ctx.handlers["manage_run"](args, None)
            assert error.value.code == "unavailable"
            assert source_identity(root) == baseline
            assert app.store.get(obj["id"]) == obj
            assert not app.library.store.version_refs(v1)

    asyncio.run(scenario())


def test_apply_restores_selected_sweep_parameters_and_checks_archived_source(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            obj, root, args, _, _ = setup_run(app)
            folder = app.run_store.run_dir(args["runId"])
            app.run_store.update(args["runId"], runKind="sweep", sweepSummary={"axes": [{"name": "alpha"}]})
            (folder / "tables").mkdir()
            pd.DataFrame({"cell": [0, 1, 2], "state": ["completed", "completed", "failed"],
                          "alpha": [1, 4, 6]}).to_parquet(folder / "tables" / "cells.parquet")
            handler = app.ctx.handlers["manage_run"]
            for index in [2, 3]:
                with pytest.raises(ContractError):
                    await handler({**args, "cell": index}, None)
            source = folder / "source" / "a.py"
            old = source.read_bytes()
            source.write_bytes(b"not the original")
            with pytest.raises(ContractError):
                await handler({**args, "cell": 1}, None)
            assert edit_files.project_digest(obj) == args["expectedProjectDigest"]
            source.write_bytes(old)
            await handler({**args, "cell": 1}, None)
            assert app.store.get(obj["id"])["settings"]["params"] == {"alpha": 4}
            assert (root / "a.py").read_bytes() == old

    asyncio.run(scenario())


def test_candidate_pool_is_exclusive_and_cleared_on_mode_exit(tmp_path):
    with research(tmp_path) as app:
        obj = app.store.create({"kind": "strategy", "data": {"universe": "code", "candidates": {"list": "a"}}},
                               workspace_id="A")

        def patch(**values):
            return app.store.update(obj["id"], {"data": values})["settings"]["data"]

        assert patch(candidates={"index": {"symbol": "SPY"}})["candidates"] == {"index": {"symbol": "SPY"}}
        assert patch(candidates={"symbols": ["US:AAPL"]})["candidates"] == {"symbols": ["US:AAPL"]}
        assert patch(candidates={"listId": "b"})["candidates"] == {"list": "b"}
        assert patch(timeframe="1d")["candidates"] == {"list": "b"}
        assert "candidates" not in patch(universe=None)
        patch(universe="code", candidates={"list": "b"})
        assert "candidates" not in patch(symbols=["US:AAPL"])


def test_file_path_allows_ancestor_junction_and_blocks_inside_tree_junction(tmp_path):
    import os
    import subprocess

    def make_junction(link: Path, target: Path) -> None:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
        else:
            os.symlink(target, link, target_is_directory=True)

    real_parent = tmp_path / "real_parent"
    proj = real_parent / "proj"
    proj.mkdir(parents=True)
    (proj / "strategy.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("secret = 1\n", encoding="utf-8")
    ancestor = tmp_path / "ancestor_junction"
    make_junction(ancestor, real_parent)
    inside = proj / "escape_dir"
    make_junction(inside, outside)
    try:
        resolved = edit_files.file_path(ancestor / "proj", "strategy.py")
        assert resolved == (proj / "strategy.py").resolve()
        for bad in ("escape_dir/secret.py", "../outside/secret.py", "a:stream", "."):
            with pytest.raises(ContractError) as err:
                edit_files.file_path(ancestor / "proj", bad)
            assert err.value.code == "invalid_input", bad
    finally:
        if inside.exists() or inside.is_symlink():
            inside.rmdir() if inside.is_dir() else inside.unlink()
        if ancestor.exists() or ancestor.is_symlink():
            ancestor.rmdir() if ancestor.is_dir() else ancestor.unlink()


def test_recover_deleted_developer_file_closed_buffer_and_newly_opened_buffer(tmp_path, monkeypatch):
    async def scenario():
        # Part A: Recovering a deleted Developer-managed file when its buffer was closed and open returns not_found.
        with research(tmp_path / "a", True) as app:
            created = app.store.create({"kind": "strategy", "code": "keep"}, workspace_id="A")
            obj = app.records.get("qobject", created["id"])
            root = Path(obj["directory"])
            helper = root / "helper.py"
            helper.write_bytes(b"original helper\n")
            doc = await app.ctx.documents.open({"source": {"kind": "file", "uri": helper.as_uri()}})
            edit = edit_files.ProjectEdit(app.records, obj, {"helper.py": None}, overwrite=True)
            await edit.prepare(app.ctx)
            edit.begin(app.library.store)
            await edit.apply_managed(app.ctx)
            assert not helper.exists()
            # Close buffer in Developer and simulate open returning not_found for missing file.
            app.ctx.documents.records.pop(doc["documentId"], None)
            orig_call = app.ctx.call

            async def call_with_open(name, args):
                if name == "developer.documents.open":
                    raise ContractError("not_found", "This source does not exist.")
                return await orig_call(name, args)

            monkeypatch.setattr(app.ctx, "call", call_with_open)
            await edit_files.recover(app.records, app.ctx, obj["id"], app.library.store)
            assert helper.read_bytes() == b"original helper\n"
            assert not list(app.records.db.execute("SELECT * FROM edit_journal"))

        # Part B: Local-only journal (journal[name][2] is None) checks newly opened Developer buffer during recover().
        with research(tmp_path / "b", True) as app:
            created = app.store.create({"kind": "strategy", "code": "original\n"}, workspace_id="A")
            obj = app.records.get("qobject", created["id"])
            root = Path(obj["directory"])
            entry = root / obj["entry"]
            edit = edit_files.ProjectEdit(app.records, obj, {obj["entry"]: b"interrupted\n"}, overwrite=True)
            edit.begin(app.library.store)
            edit.apply_local()
            assert entry.read_bytes() == b"interrupted\n"
            # User opens the file in Developer AFTER the local edit and makes unsaved edits.
            doc = await app.ctx.documents.open({"source": {"kind": "file", "uri": entry.as_uri()}})
            app.ctx.documents.set_content(app.ctx.documents.record(doc["documentId"]), "unsaved user draft\n", "user")
            with pytest.raises(ContractError) as err:
                await edit_files.recover(app.records, app.ctx, obj["id"], app.library.store)
            assert err.value.details and err.value.details.get("recoveryRequired") is True
            assert entry.read_bytes() == b"interrupted\n"
            # Once user cleans/reverts their buffer, recovery writes through Developer cleanly.
            app.ctx.documents.set_content(app.ctx.documents.record(doc["documentId"]), "interrupted\n", "user")
            await edit_files.recover(app.records, app.ctx, obj["id"], app.library.store)
            assert entry.read_bytes() == b"original\n"
            assert app.ctx.documents.record(doc["documentId"])["content"] == "original\n"
            assert not list(app.records.db.execute("SELECT * FROM edit_journal"))

    asyncio.run(scenario())


def test_developer_replace_files_rollback_restores_remaining_files_after_first_mismatch(tmp_path, monkeypatch):
    async def scenario():
        with research(tmp_path, True) as app:
            docs = app.ctx.documents
            proj = tmp_path / "proj"
            proj.mkdir()
            paths = [proj / f"f{i}.py" for i in (1, 2, 3)]
            for idx, p in enumerate(paths, start=1):
                p.write_bytes(f"orig-{idx}\n".encode())
            opened = [await docs.open({"source": {"kind": "file", "uri": p.as_uri()}}) for p in paths]
            edits = [
                {
                    "documentId": d["documentId"],
                    "expectedVersion": d["version"],
                    "expectedSourceVersion": edit_files.sha(f"orig-{idx}\n".encode()),
                    "content": f"new-{idx}\n",
                }
                for idx, d in enumerate(opened, start=1)
            ]
            orig_write = docs.projects.write
            calls = []

            def fail_third(project, relative, content, expected_version):
                calls.append(relative)
                if len(calls) == 3:
                    # Externally mutate f1.py so rollback of f1 mismatches, while f2 must STILL be restored!
                    paths[0].write_bytes(b"external-concurrent-edit\n")
                    raise OSError("disk full on third")
                return orig_write(project, relative, content, expected_version)

            monkeypatch.setattr(docs.projects, "write", fail_third)
            with pytest.raises(ContractError) as err:
                await docs.replace_files(edits, None)
            assert err.value.code == "conflict"
            assert str(paths[0].resolve()) in err.value.details["files"]
            assert paths[0].read_bytes() == b"external-concurrent-edit\n"
            assert paths[1].read_bytes() == b"orig-2\n"
            assert paths[2].read_bytes() == b"orig-3\n"

    asyncio.run(scenario())


def test_changes_remember_skips_run_cell_and_restore_deleted_object_recreates_folder(tmp_path):
    async def scenario():
        with research(tmp_path) as app:
            nb = app.store.create({"kind": "notebook", "name": "NB"}, workspace_id="A")
            with agent(app, "call-run-cell", "run_cell"):
                app.store.update(nb["id"], {"name": "NB-after-cell"})
            rows = app.records.db.execute("SELECT * FROM quant_changes WHERE call_id='call-run-cell'").fetchall()
            assert rows == []

            sig = app.store.create({"kind": "signal", "name": "InFolder", "folder": "AlphaGroup"}, workspace_id="A")
            with agent(app, "call-del-obj", "delete_object"):
                app.store.delete(sig["id"])
            app.store.manage_folders({"op": "delete", "kind": "signal", "name": "AlphaGroup"}, workspace_id="A")
            assert not [f for f in app.store.list_folders(kind="signal") if f["name"] == "AlphaGroup"]
            await changes.revert(app, "call-del-obj", "undo")
            restored = app.store.get(sig["id"])
            assert restored["folder"] == "AlphaGroup"
            assert any(f["name"] == "AlphaGroup" for f in app.store.list_folders(kind="signal"))

    asyncio.run(scenario())
