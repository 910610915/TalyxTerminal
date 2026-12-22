"""Copy and delete workspace research objects, unified runs, private files, and 3-table ``refs``."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files
from .project_paths import source_identity
from .run_flow import ACTIVE, terminal_state


def owned(records, workspace):
    rows = records.db.execute(
        "SELECT kind, content FROM records WHERE json_extract(content, '$.workspaceId')=?",
        (workspace,),
    )
    return [(k, json.loads(value)) for k, value in rows]


def directories(root, kind, identity):
    names = {"qobject": ("objects",), "qrun": ("runs",)}
    for name in names.get(kind, ()):
        parent = root.resolve() / name
        path = parent / identity
        if path.parent != parent or path.resolve() != path or parent.resolve() != parent:
            raise ContractError("invalid_input", t("Quant's workspace directory is outside its data folder."))
        yield path


def translate(value, ids, paths=()):
    if isinstance(value, str):
        if value in ids:
            return ids[value]
        for before, after in paths:
            if value == before or value.startswith((before + "/", before + "\\")):
                return after + value[len(before) :]
    if isinstance(value, list):
        return [translate(item, ids, paths) for item in value]
    if isinstance(value, dict):
        return {ids.get(k, k): translate(v, ids, paths) for k, v in value.items()}
    return value


def check_workspace(records, workspace):
    if records.db.execute("SELECT 1 FROM edit_journal WHERE workspace=?", (workspace,)).fetchone():
        raise ContractError("busy", t("A project in this workspace has an unfinished edit."))


def rebind_review(previous, copied):
    """Only rewrite the known generated cell of a system review."""
    from .adapters.notebook import review_source

    old = previous["settings"].get("fromRun")
    if not old:
        return
    new = copied["settings"]["fromRun"]
    if old["runId"] == new["runId"]:
        raise ContractError("conflict", t("The original run for this review notebook is missing."))
    target = edit_files.file_path(Path(copied["directory"]), copied["entry"])
    doc = json.loads(target.read_bytes())
    cell_id = previous["settings"].get("reviewCellId")
    cells = [cell for cell in doc["cells"] if cell.get("id") == cell_id] if cell_id else doc["cells"][:1]
    if len(cells) != 1 or "".join(cells[0]["source"]) != review_source(old):
        return
    cells[0]["source"] = review_source(new)
    target.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def copy_workspace(records, library, source, destination, *, freeze_store=None, jobs=None):
    check_workspace(records, source)
    rows = [
        (kind, value)
        for kind, value in owned(records, source)
        if kind in ("qobject", "qrun") and not value.get("deleted")
    ]
    ids = {
        item["id"]: ("run-" if kind == "qrun" else "") + uuid4().hex[:16]
        for kind, item in rows
    }

    trees = [
        (old, new, kind == "qrun" and item.get("state") == "completed")
        for kind, item in rows
        for old, new in zip(directories(records.root, kind, item["id"]), directories(records.root, kind, ids[item["id"]]))
        if old.is_dir()
    ]
    if len(trees) != len(rows):
        raise ContractError("conflict", t("The project directory is unavailable."))
    paths = [(str(old), str(new)) for old, new, _ in trees] + [(old.as_uri(), new.as_uri()) for old, new, _ in trees]
    created = []
    held = []
    committed = False
    try:
        for old, new, finished in trees:
            new.parent.mkdir(parents=True, exist_ok=True)
            new.mkdir()
            created.append(new)
            for file in old.rglob("*"):
                target = new / file.relative_to(old)
                if file.is_symlink() or file.is_junction():
                    raise ContractError("invalid_input", t("Quant cannot duplicate a project link outside its source tree."))
                if file.is_dir():
                    target.mkdir(exist_ok=True)
                elif old.parent.name == "runs" and file.relative_to(old).as_posix() in {"invocation.json", "info.json", "strategy_returns/manifest.json"}:
                    value = json.loads(file.read_bytes())
                    target.write_text(json.dumps(translate(value, ids, paths), ensure_ascii=False), encoding="utf-8")
                elif old.parent.name == "runs" and file.parent.name == "strategy_returns" and file.suffix.lower() == ".parquet":
                    new_stem = ids.get(file.stem, file.stem)
                    renamed = target.with_name(f"{new_stem}.parquet")
                    if finished:
                        try:
                            os.link(file, renamed)
                        except OSError:
                            shutil.copy2(file, renamed)
                    else:
                        shutil.copy2(file, renamed)
                elif finished and file.suffix.lower() in {".parquet", ".arrow", ".feather", ".npy", ".npz"}:
                    try:
                        os.link(file, target)
                    except OSError:
                        shutil.copy2(file, target)
                else:
                    shutil.copy2(file, target)

        for old, new, _ in trees:
            if old.parent.name == "objects" and source_identity(old) != source_identity(new):
                raise ContractError("conflict", t("The workspace changed during the copy."))
        with records.edit(library.store, freeze_store=freeze_store) as db:
            check_workspace(records, source)
            if owned(records, destination) or any(records.find(kind, item["id"]) != item for kind, item in rows):
                raise ContractError("conflict", t("The workspace changed during the copy."))
            for kind, item in rows:
                result = translate(item, ids, paths)
                if "workspaceId" in result:
                    result["workspaceId"] = destination
                if kind == "qobject":
                    result["developer"] = None
                    result["name"] = item["name"]
                    result["settings"] = dict(item["settings"])
                    if item["kind"] == "notebook" and item["settings"].get("fromRun"):
                        result["settings"]["fromRun"] = translate(item["settings"]["fromRun"], ids)
                        rebind_review(item, result)
                    elif item["kind"] == "allocation":
                        params = dict((item["settings"] or {}).get("params") or {})
                        pool = params.get("pool")
                        if isinstance(pool, list):
                            new_pool = []
                            for row in pool:
                                if isinstance(row, dict) and (row.get("strategyObjectId") or row.get("resolvedRunId")):
                                    new_row = dict(row)
                                    if new_row.get("strategyObjectId") in ids:
                                        new_id = ids[new_row["strategyObjectId"]]
                                        if new_row.get("ticker") == new_row["strategyObjectId"]:
                                            new_row["ticker"] = new_id
                                        new_row["strategyObjectId"] = new_id
                                    if new_row.get("resolvedRunId") in ids:
                                        new_row["resolvedRunId"] = ids[new_row["resolvedRunId"]]
                                    new_pool.append(new_row)
                                else:
                                    new_pool.append(row)
                            params["pool"] = new_pool
                            result["settings"] = {**result["settings"], "params": params}
                if kind == "qrun":
                    result.pop("callId", None)
                    result.pop("callOrigin", None)
                    if result.get("state") in ACTIVE:
                        result.update(
                            terminal_state(
                                result,
                                "interrupted",
                                t("The run was active when its workspace was copied."),
                                stopped={"auto": False},
                            )
                        )
                    if jobs is not None and result["state"] == "completed" and result.get("environment"):
                        jobs.hold_environment(result)
                        held.append(result)
                db.execute("INSERT INTO records VALUES (?,?,?)", (kind, result["id"], json.dumps(result)))
            previous = dict(db.execute("SELECT original, copy FROM workspace_copies WHERE workspace=?", (source,)))
            db.executemany(
                "INSERT INTO workspace_copies VALUES (?,?,?)",
                [(destination, key, value) for key, value in ids.items()]
                + [(destination, key, ids[value]) for key, value in previous.items() if value in ids],
            )

            library.store.copy_workspace_refs(source, destination, ids)
            if freeze_store is not None:
                for kind, item in rows:
                    if kind == "qrun" and item.get("freezeId") and item["state"] == "completed":
                        freeze_store.add_ref(item["freezeId"], "run", ids[item["id"]], destination)
        committed = True
    finally:
        if not committed:
            for run in held:
                jobs.release_environment(run)
            for path in created:
                shutil.rmtree(path)


def delete_workspace(records, library, workspace, preview, *, freeze_store=None, jobs=None):
    rows = owned(records, workspace)
    if preview:
        return [
            f"{item['kind'].capitalize()} · {item['name']}"
            for kind, item in rows
            if kind == "qobject" and not item.get("deleted")
        ] + [f"Run · {item['name']}" for kind, item in rows if kind == "qrun" and not item.get("deleted")]

    projects = [path for kind, item in rows for path in directories(records.root, kind, item["id"])]
    snapshots = (records.root / "change-sources").resolve()
    for (call_id,) in records.db.execute(
        "SELECT DISTINCT call_id FROM quant_changes WHERE workspace=? AND kind IN ('qobject', 'qobject_deleted')",
        (workspace,),
    ):
        path = (snapshots / call_id).resolve()
        if path.parent != snapshots or snapshots.parent != records.root.resolve():
            raise ContractError("invalid_input", t("Quant's change snapshot is outside its data folder."))
        projects.append(path)

    with records.edit(library.store, freeze_store=freeze_store) as db:
        check_workspace(records, workspace)
        if rows != owned(records, workspace):
            raise ContractError("conflict", t("The workspace changed before deletion."))
        library.store.delete_workspace_refs(workspace)
        if freeze_store is not None:
            freeze_store.remove_workspace_refs(workspace)
        db.executemany("DELETE FROM records WHERE kind=? AND id=?", [(k, v["id"]) for k, v in rows])
        db.execute("DELETE FROM quant_trigger_facts WHERE workspace=?", (workspace,))
        db.execute("DELETE FROM workspace_copies WHERE workspace=?", (workspace,))
        db.execute("DELETE FROM quant_changes WHERE workspace=?", (workspace,))
        db.execute("DELETE FROM child_changes WHERE workspace=?", (workspace,))
    if jobs is not None:
        for kind, item in rows:
            if kind == "qrun":
                jobs.release_environment(item)
    for path in projects:
        if path.is_dir():
            shutil.rmtree(path)
    return []
