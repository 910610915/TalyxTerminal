"""Project compare-and-swap. A journal survives until settings and bindings commit."""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_atomic
from talyx_sdk.i18n import t

from .materials import plain
from .project_paths import local_path, source_identity


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS edit_journal (
        object_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, files TEXT NOT NULL
    )""")


def migrate_notebook_refs(data_dir: Path):
    """Backfill inspect-version notebooks that predate reference protection."""
    work = data_dir / "work-records.sqlite3"
    library = data_dir / "library" / "library.sqlite3"
    if not work.is_file() or not library.is_file():
        return
    with closing(sqlite3.connect(library)) as db, db:
        db.execute("ATTACH DATABASE ? AS work", (str(work),))
        db.execute("""
            INSERT OR IGNORE INTO refs
            SELECT v.id, r.id, json_extract(r.content, '$.workspaceId'), 'notebook',
                   json_extract(r.content, '$.name'), 'fromVersion', coalesce(json_extract(r.content, '$.createdAt'), json_extract(r.content, '$.updatedAt'), 0)
            FROM work.records r JOIN versions v ON v.id=json_extract(r.content,'$.settings.fromVersion')
            WHERE r.kind='qobject' AND json_extract(r.content,'$.kind')='notebook'
              AND json_extract(r.content,'$.deleted') IS NOT TRUE
        """)


def sha(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def project_digest(obj):
    return sha(json.dumps(source_identity(Path(obj["directory"])), sort_keys=True).encode())


def file_path(root, relative):
    base = Path(root).resolve()
    if not isinstance(relative, str) or not relative or ":" in relative:
        raise ContractError("invalid_input", t("A project file is outside its directory."))
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise ContractError("invalid_input", t("A project file is outside its directory."))
    path = base / rel
    if path == base or not path.is_relative_to(base):
        raise ContractError("invalid_input", t("A project file is outside its directory."))
    cur = base
    for part in path.relative_to(base).parts:
        cur = cur / part
        if cur.is_symlink() or cur.is_junction():
            raise ContractError("invalid_input", t("A project file is outside its directory."))
    resolved = path.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ContractError("invalid_input", t("A project file is outside its directory."))
    return resolved


def read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def put(path, data):
    if data is None:
        path.unlink()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, data, fsync=True)


def pack(data):
    return base64.b64encode(data).decode("ascii") if data is not None else None


def unpack(data):
    return base64.b64decode(data, validate=True) if data is not None else None


def check_clean(doc):
    if doc["dirty"] or doc["conflict"]:
        raise ContractError("conflict", t("Resolve the unsaved edits or conflict in {name} first.", name=doc["uri"]),
                            {"documentId": doc["documentId"], "version": doc["version"]})


async def buffers(ctx, roots, *, required=False):
    args = {"rootUris": [root.as_uri() for root in roots]}
    action = "developer.documents.list"
    page = plain(await (ctx.call(action, args) if required else ctx.developer(action, args)))
    documents = {}
    if page is None:
        return documents
    while True:
        for doc in page["documents"]:
            documents[local_path(doc["uri"])] = doc
        if not page["nextCursor"]:
            return documents
        page = plain(await ctx.call(action, {**args, "cursor": page["nextCursor"]}))


async def check_project(ctx, obj):
    root = Path(obj["directory"]).resolve()
    for doc in (await buffers(ctx, [root])).values():
        check_clean(doc)


def check_available(db, object_id):
    if db.execute("SELECT 1 FROM edit_journal WHERE object_id=?", (object_id,)).fetchone():
        raise ContractError("busy", t("This project has an edit in progress or awaiting recovery."),
                            {"objectId": object_id})


class ProjectEdit:
    """One object, exact before bytes, and the intended replacement bytes (None deletes)."""

    def __init__(self, records, obj, files, *, expected=None, overwrite=False):
        self.records = records
        self.obj = obj
        self.root = Path(obj["directory"]).resolve()
        self.files = {}
        self.documents = {}
        for name, data in files.items():
            previous = read(file_path(self.root, name))
            if previous is not None and previous != data and not overwrite:
                raise ContractError("conflict", t("This file already exists. Convert a copy to preserve it."),
                                    {"file": name, "copyOf": obj["id"]})
            self.files[name] = (previous, data)
        self.baseline = project_digest(obj)
        if expected is not None and expected != self.baseline:
            raise ContractError("conflict", t("The project has changed. Read it again before editing."))

    async def prepare(self, ctx, *, required=False):
        opened = await buffers(ctx, [self.root], required=required)
        for name in self.files:
            path = file_path(self.root, name)
            if path in opened:
                check_clean(opened[path])
                self.documents[name] = opened[path]

    def begin(self, references=None, bindings=()):
        with self.records.edit(references) as db:
            check_available(db, self.obj["id"])
            if self.records.get("qobject", self.obj["id"]) != self.obj or project_digest(self.obj) != self.baseline:
                raise ContractError("conflict", t("The project changed before the edit could be committed."))
            if references is not None and bindings:
                # A dependency cannot disappear while Developer is saving.
                references.sync_owner_refs(owner_id="edit:" + self.obj["id"], workspace_id=self.obj["workspaceId"],
                                           owner_kind="edit", owner_name=self.obj["name"], bindings=bindings)
            journal = {name: [pack(before), sha(after), self.documents.get(name)]
                       for name, (before, after) in self.files.items() if before != after}
            db.execute("INSERT INTO edit_journal VALUES (?,?,?)",
                       (self.obj["id"], self.obj["workspaceId"], json.dumps(journal)))

    def finish(self, db, references):
        for name, (_, data) in self.files.items():
            if read(file_path(self.root, name)) != data:
                raise ContractError("conflict", t("The project changed while saving {name}.", name=name))
        release(db, references, self.obj["id"])

    def apply_local(self):
        for name, (before, after) in self.files.items():
            if before != after and name not in self.documents:
                path = file_path(self.root, name)
                if read(path) != before:
                    raise ContractError("conflict", t("The project changed while saving {name}.", name=name))
                put(path, after)

    async def apply_managed(self, ctx):
        edits = []
        for name, doc in self.documents.items():
            before, after = self.files[name]
            if before != after:
                edits.append({"documentId": doc["documentId"], "expectedVersion": doc["version"],
                              "expectedSourceVersion": sha(before),
                              "content": after.decode("utf-8") if after is not None else None})
        if edits:
            await ctx.call("developer.documents.replace_files", {"files": edits})

    async def commit(self, store, updated, save):
        ctx = store.ctx
        await self.prepare(ctx)
        bindings = store.bindings(updated)
        self.begin(store.references, bindings)
        try:
            self.apply_local()
            await self.apply_managed(ctx)
            return save(self)
        finally:
            await recover(self.records, ctx, self.obj["id"], store.references)


def _remaining(records, object_id):
    """Undo interrupted writes only where disk still matches what this edit wrote."""
    row = records.db.execute("SELECT files FROM edit_journal WHERE object_id=?", (object_id,)).fetchone()
    if not row:
        return None, None, []
    journal = json.loads(row[0])
    obj = records.get("qobject", object_id)
    root = Path(obj["directory"]).resolve()
    conflicts = []
    originals = {}
    for name, (before, after, _) in journal.items():
        current = read(file_path(root, name))
        if current == unpack(before):
            continue
        if sha(current) == after:
            originals[name] = unpack(before)
        else:
            conflicts.append(name)
    if not originals:
        return None, journal, conflicts
    edit = ProjectEdit(records, obj, originals, overwrite=True)
    for name, (previous, _) in edit.files.items():
        if sha(previous) != journal[name][1]:
            raise recovery_error(object_id, [name])
    return edit, journal, conflicts


def release(db, references, object_id):
    if references is not None:
        references.delete_owner_refs("edit:" + object_id)
    db.execute("DELETE FROM edit_journal WHERE object_id=?", (object_id,))


def _finish_recovery(records, object_id, conflicts, references=None):
    if conflicts:
        raise recovery_error(object_id, conflicts)
    with records.edit(references) as db:
        release(db, references, object_id)


def recover_local(records, object_id):
    edit, journal, conflicts = _remaining(records, object_id)
    if edit:
        edit.apply_local()
    if journal is not None:
        _finish_recovery(records, object_id, conflicts)


async def recover(records, ctx, object_id, references):
    edit, journal, conflicts = _remaining(records, object_id)
    if edit:
        try:
            required = any(journal[name][2] for name in edit.files)
            await edit.prepare(ctx, required=required)
            for name in edit.files:
                previous = journal[name][2]
                if previous and name not in edit.documents:
                    path = file_path(edit.root, name)
                    try:
                        doc = plain(await ctx.call("developer.documents.open",
                                                  {"source": {"kind": "file", "uri": path.as_uri()}}))
                    except ContractError as error:
                        # Restoring a deleted file whose Developer buffer was closed should not trap recovery.
                        if edit.files[name][0] is None and error.code in ("not_found", "source_unavailable"):
                            continue
                        raise
                    check_clean(doc)
                    edit.documents[name] = doc
                if previous and name in edit.documents and edit.documents[name]["documentId"] == previous["documentId"]:
                    if edit.documents[name]["version"] != previous["version"] + 1:
                        raise recovery_error(object_id, [name])
            edit.apply_local()
            await edit.apply_managed(ctx)
        except (OSError, ContractError) as error:
            raise recovery_error(object_id, list(edit.files)) from error
    if journal is not None:
        _finish_recovery(records, object_id, conflicts, references)


def recovery_error(object_id, files):
    return ContractError("conflict", t("The edit was interrupted. Originals are preserved for recovery of {files}.",
                                        files=", ".join(files)),
                         {"objectId": object_id, "recoveryRequired": True, "files": files})
