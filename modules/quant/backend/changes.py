"""Record Quant edits alongside objects. Replay only fields the original call changed."""
from __future__ import annotations

import asyncio
import json
import shutil
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files
from .workspace import directories

_active = ContextVar("quant_change_call", default=None)


@contextmanager
def recording(records, call, action):
    token = _active.set((records, call, asyncio.current_task(), action))
    try:
        yield
    finally:
        _active.reset(token)


def active():
    here = _active.get()
    if here is not None:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is None or task is here[2]:
            return here
    return None


def install(db):
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS quant_changes (
            call_id TEXT, run_id TEXT, workspace TEXT, kind TEXT, object_id TEXT, current_id TEXT,
            original TEXT, changed TEXT NOT NULL, PRIMARY KEY(call_id, kind, object_id)
        );
        CREATE TABLE IF NOT EXISTS child_changes (parent TEXT, workspace TEXT, child TEXT PRIMARY KEY);
        """
    )


def copy_project(source, target):
    for item in source.rglob("*"):
        if item.is_symlink() or item.is_junction():
            raise ContractError("invalid_input", t("A project link cannot be copied safely."))
    shutil.copytree(source, target, dirs_exist_ok=True)


def backup_object_source(records, call_id, object_id, source_dir=None):
    source = source_dir if source_dir is not None else next(directories(records.root, "qobject", object_id))
    if not source.is_dir():
        raise ContractError("conflict", t("The project is missing."))
    target = records.root / "change-sources" / call_id / object_id
    target.mkdir(parents=True)
    copy_project(source, target)
    return target


def remember(db, kind, previous, record):
    context = active()
    if not context or context[1].caller.origin == "user" or context[3] == "run_cell":
        return
    records, call, _, action = context
    if record.get("deleted") and action not in {"manage_folders", "delete_object", "write_research_list"}:
        return
    if kind == "qrun":
        if not previous or all(record.get(k) == previous.get(k) for k in ("starred", "note")):
            return
        previous = {k: previous.get(k) for k in ("note", "starred")}
        after = {k: record.get(k) for k in ("note", "starred")}
    elif kind == "qobject":
        if record.get("deleted") and action == "delete_object":
            # Recorded explicitly with refs via remember_object_delete; skip duplicate generic row.
            return
        after = record
        if previous is None:
            backup_object_source(records, call.call_id, record["id"])
    elif kind in ("qlist", "qfolder"):
        after = record
    else:
        return

    db.execute(
        """INSERT INTO quant_changes VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(call_id, kind, object_id) DO UPDATE SET changed=excluded.changed""",
        (
            call.call_id,
            call.caller.run["id"] if call.caller.run else None,
            record.get("workspaceId", call.workspace_id),
            kind,
            record["id"],
            record["id"],
            json.dumps(previous) if previous is not None else None,
            json.dumps(after),
        ),
    )


def remember_object_delete(records, record: dict, previous_refs: list[dict], *, call=None) -> None:
    """Back up source dir to ``change-sources/<callId>/<objectId>/`` and record a restorable ``delete_object`` change."""
    if call is None:
        context = active()
        if not context:
            return
        call = context[1]
    if call.caller.origin == "user":
        return
    source_dir = Path(record["directory"]) if record.get("directory") else None
    backup_object_source(records, call.call_id, record["id"], source_dir=source_dir)
    original = {"record": record, "refs": previous_refs}
    changed = {"id": record["id"], "name": record["name"], "kind": record["kind"], "deleted": True}
    records.db.execute(
        "INSERT INTO quant_changes VALUES (?,?,?,?,?,?,?,?)",
        (call.call_id, call.caller.run["id"] if call.caller.run else None, record["workspaceId"],
         "qobject_deleted", record["id"], record["id"], json.dumps(original), json.dumps(changed)),
    )


def remember_child(context, child):
    records, call = context[:2]
    with records.db as db:
        db.execute("INSERT INTO child_changes VALUES (?,?,?)", (call.call_id, call.workspace_id, child))


def remember_files(db, obj, files):
    context = active()
    if not context or context[1].caller.origin == "user" or context[3] == "run_cell":
        return
    call = context[1]
    for relative, (before, after) in files.items():
        if before == after:
            continue
        path = edit_files.file_path(Path(obj["directory"]), relative)
        key = {"object": obj["id"], "name": path.name, "relative": relative}
        db.execute(
            """INSERT INTO quant_changes VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(call_id, kind, object_id) DO UPDATE SET changed=excluded.changed""",
            (call.call_id, call.caller.run["id"] if call.caller.run else None, obj["workspaceId"],
             "file", path.as_uri(), path.as_uri(),
             json.dumps({**key, "bytes": edit_files.pack(before)}) if before is not None else None,
             json.dumps({**key, "bytes": edit_files.pack(after)})),
        )


def target(kind, identity):
    if kind not in ("qobject", "qobject_deleted", "qrun", "refs"):
        return None
    return {
        "module": "quant",
        "panelType": "workspace",
        "objectId": ("run:" if kind == "qrun" else "object:") + identity,
    }


def _change_kind(row, value: dict) -> str:
    if row["kind"] == "qobject_deleted":
        return "deleted"
    if row["original"] is None:
        return "created"
    if value.get("deleted") is True:
        return "deleted"
    return "updated"


async def listed(app, ids, run_id):
    db = app.store.records.db
    rows = db.execute(
        """SELECT * FROM quant_changes WHERE call_id IN (SELECT value FROM json_each(?))
           AND (? IS NULL OR run_id=?) ORDER BY rowid""",
        (json.dumps(ids), run_id, run_id),
    )
    items = []
    for row in rows:
        value = json.loads(row["changed"])
        items.append({
            "callId": row["call_id"],
            "objectId": row["current_id"],
            "label": value.get("name", "Run annotation"),
            "kind": _change_kind(row, value),
            "openTarget": target(row["kind"], row["current_id"]),
        })
    for parent, ws, child in db.execute(
        "SELECT * FROM child_changes WHERE parent IN (SELECT value FROM json_each(?)) ORDER BY rowid",
        (json.dumps(ids),),
    ).fetchall():
        children = await app.store.ctx.call("platform.changes.list", {"callIds": [child]}, workspace=ws)
        items.extend({**item, "callId": parent} for item in children)
    return items



_MISSING = object()


def _patch(current, expected, wanted, field=""):
    """A three-way edit. Missing and explicitly null are distinct values."""
    if expected == wanted:
        return current
    if all(isinstance(value, dict) for value in (expected, wanted, current)):
        result = dict(current)
        for key in expected.keys() | wanted.keys():
            value = _patch(current.get(key, _MISSING), expected.get(key, _MISSING), wanted.get(key, _MISSING),
                           f"{field}.{key}" if field else key)
            if value is _MISSING:
                result.pop(key, None)
            else:
                result[key] = value
        return result
    if current != expected:
        raise ContractError("conflict", t("A later edit changed {field}.", field=field), {"field": field})
    return wanted


def _editable(value):
    return {key: item for key, item in value.items()
            if key not in {"id", "version", "updatedAt", "directory", "developer"}}


def _tree(root):
    return {path.relative_to(root): edit_files.sha(path.read_bytes()) if path.is_file() else None
            for path in root.rglob("*")}


async def _restore_project(store, row, record, remove):
    records = store.records
    identity = row["current_id"]
    backup = records.root / "change-sources" / row["call_id"] / row["object_id"]
    if not backup.is_dir():
        raise ContractError("conflict", t("The original project is missing."))
    if remove:
        current = store.get(identity)
        await edit_files.check_project(store.ctx, current)
        project = next(directories(records.root, "qobject", identity))
        if (_editable(current) != _editable(record) or not project.is_dir()
                or _tree(project) != _tree(backup)):
            raise ContractError("conflict", t("The project has later edits and cannot be removed by this undo."))
        store.delete(identity, expected=current)
        return
    store.check_bindings(record, restoring=True)
    current = records.get("qobject", identity)
    if not current["deleted"]:
        raise ContractError("conflict", t("This project is already present."))
    restore_id = uuid4().hex if row["kind"] == "qobject" else identity
    project = next(directories(records.root, "qobject", restore_id))
    if project.exists():
        raise ContractError("conflict", t("This project directory already exists."))
    project.mkdir()
    try:
        copy_project(backup, project)
        with records.edit(store.references) as db:
            if current != records.get("qobject", identity):
                raise ContractError("conflict", t("This project was restored in another window."))
            store._ensure_folder(record["kind"], record.get("folder"))
            restored = records.put("qobject", {**record, "id": restore_id, "directory": str(project),
                                               "version": current["version"] + 1, "developer": None})
            store._sync_refs(restored)
            db.execute("UPDATE quant_changes SET current_id=? WHERE kind IN ('qobject','qobject_deleted','refs') AND current_id=?",
                       (restore_id, identity))
    finally:
        result = records.find("qobject", restore_id)
        if result is None or result["deleted"]:
            shutil.rmtree(project)
    store.publish(restored)


async def revert(app, call_id, direction):
    store = app.store
    records = store.records
    undo = direction == "undo"
    rows = records.db.execute("SELECT * FROM quant_changes WHERE call_id=? ORDER BY rowid", (call_id,)).fetchall()
    children = records.db.execute("SELECT workspace, child FROM child_changes WHERE parent=?", (call_id,)).fetchall()
    if not rows and not children:
        raise ContractError("not_found", t("Quant has no restorable change for this call."))
    if children:
        # Legacy calls split one project update across independently undoable edits.
        if rows or len(children) != 1:
            raise ContractError("conflict", t("This older edit has no shared baseline. Restore it in Developer."))
        workspace, child = children[0]
        await store.ctx.call("platform.changes.revert", {"callId": child, "direction": direction}, workspace=workspace)
        return

    updates = []
    files = {}
    for row in rows:
        kind = row["kind"]
        identity = row["current_id"]
        original = json.loads(row["original"]) if row["original"] is not None else None
        changed = json.loads(row["changed"])
        expected, wanted = (changed, original) if undo else (original, changed)

        if kind == "qobject_deleted":
            return await _restore_project(store, row, original["record"], not undo)
        if kind == "qobject" and original is None:
            return await _restore_project(store, row, changed, undo)

        if kind == "file":
            files[changed["relative"]] = (edit_files.unpack(expected["bytes"]) if expected else None,
                                          edit_files.unpack(wanted["bytes"]) if wanted else None)
            continue
        if kind == "refs":
            # Version 3 stored a separate shadow of object settings. Rebuild once from the merged object.
            continue
        if kind == "refs_switch":
            # Old batches contain settings snapshots instead of regular per-object changes.
            for before, after in zip(expected["entries"], wanted["entries"], strict=True):
                current = store.get(before["ownerId"])
                settings = _patch(current["settings"], before["settings"], after["settings"])
                updates.append(("qobject", current, {**current, "settings": settings}))
            continue

        current = records.get(kind, identity)
        if kind == "qobject" and current["deleted"]:
            raise ContractError("conflict", t("The project has since been deleted."))
        if original is None:
            expected, wanted = ({**changed, "deleted": not undo}, {**changed, "deleted": undo})
        updated = _patch(current, _editable(expected), _editable(wanted))
        updates.append((kind, current, updated))

    for kind, _, updated in updates:
        if kind == "qobject":
            store.check_bindings(updated, restoring=True)

    def save(edit=None):
        committed = []
        with records.edit(store.references) as db:
            if edit is not None:
                edit.finish(db, store.references)
            for kind, current, updated in updates:
                if kind == "qobject":
                    edit_files.check_available(db, current["id"])
                    result = store.save_record(current, updated)
                else:
                    if records.get(kind, current["id"]) != current:
                        raise ContractError("conflict", t("This item changed while undoing an edit."))
                    result = records.put(kind, updated)
                committed.append((kind, result))
        for kind, result in committed:
            if kind == "qobject":
                store.publish(result)
            elif kind == "qrun":
                store.ctx.publish("object_run_changed",
                                  {k: result[k] for k in ("objectId", "workspaceId", "state")} | {"runId": result["id"]})
            elif kind == "qlist":
                app.lists.publish(result)
            else:
                store.ctx.publish("object_changed", {"objectId": "", "kind": "folder",
                                                     "workspaceId": rows[0]["workspace"], "version": 0})

    if files:
        objects = [(current, updated) for kind, current, updated in updates if kind == "qobject"]
        if len(objects) != 1:
            raise ContractError("conflict", t("This file edit has no unique object baseline."))
        previous, updated = objects[0]
        project = edit_files.ProjectEdit(records, previous, {key: data for key, (_, data) in files.items()},
                                         overwrite=True)
        if project.files != files:
            raise ContractError("conflict", t("A project file has later edits."))
        await project.commit(store, updated, save)
    else:
        save()
