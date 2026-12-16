"""Prepare a complete run restoration before touching any editor, file or binding."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files, public_pages
from .project_paths import source_identity


def selected_cell(run_dir, run, index, adapter):
    import pandas as pd

    cells = run_dir / "tables" / "cells.parquet"
    if run["runKind"] != "sweep" or not cells.is_file():
        raise ContractError("invalid_input", t("Choose a sweep with a saved grid."))
    frame = pd.read_parquet(cells)
    selected = frame[frame["cell"] == index]
    if len(selected) != 1:
        raise ContractError("not_found", t("Sweep cell {cell} was not found.", cell=index))
    row = public_pages.dataframe_records(selected)[0]
    settings = run["settings"]
    axes = settings.get("axes") or (run.get("sweepSummary") or {}).get("axes")
    if not axes or row["state"] != "completed":
        raise ContractError("conflict", t("This cell has no completed result and restorable parameters."))
    keys = {axis["name"]: "param." + axis["name"] if "param." + axis["name"] in row else axis["name"]
            for axis in axes}
    values = {name: row[key] for name, key in keys.items()}
    if None in values.values():
        raise ContractError("conflict", t("A saved sweep parameter is missing."))
    metrics = {k: v for k, v in row.items()
               if k not in keys.values() and k not in {"cell", "state", "error", "reportBuilt", "row", "col"}}
    return adapter.sweep_params(settings.get("params") or {}, values), metrics, row


def cell_params(run_dir, run, index, adapter):
    return selected_cell(run_dir, run, index, adapter)[0]


def cell_view(run_dir, run, index, adapter):
    """One immutable input and report selection for both reading and publication."""
    params, metrics, row = selected_cell(run_dir, run, index, adapter)
    settings = {**run["settings"], "params": params}
    settings.pop("axes", None)
    selected = {**run, "settings": settings, "metrics": metrics, "selectedCell": index,
                "effectiveSettings": {**(run.get("effectiveSettings") or settings), "params": params}}
    if run["objectKind"] == "allocation":
        directory = run_dir / "cells" / str(index)
        path = directory / "report.json"
        if not path.is_file():
            raise ContractError("unavailable", t("This cell has no completed result and restorable parameters."))
        report = json.loads(path.read_bytes())
        for key in ("metrics", "sections", "symbols", "warnings", "currentWeights", "scenarios", "riskFreeSpec", "effectiveSettings"):
            selected[key] = report[key]
        selected["directory"] = str(directory)
    return selected, row


def restore_files(obj, source, common, common_root, *, expected):
    root = Path(obj["directory"])
    old_common = {item["path"]: item["sha256"] for item in common["files"]} if common else {}
    now_common = source_identity(common_root)
    report = {"extraFiles": [], "nonTextFiles": [],
              "commonCodeDiff": sorted(key for key in old_common.keys() | now_common.keys()
                                       if old_common.get(key) != now_common.get(key))}
    frozen, current = source_identity(source), source_identity(root)
    if expected is not None and frozen != expected:
        raise ContractError("conflict", t("The code saved with this run changed. It cannot be restored."))
    report["extraFiles"] = sorted(current.keys() - frozen.keys())
    files = {}
    for name in sorted(frozen):
        data = edit_files.file_path(source, name).read_bytes()
        if edit_files.sha(data) != frozen[name]:
            raise ContractError("conflict", t("The code saved with this run changed. It cannot be restored."))
        if not is_text(data) or (name in current and not is_text(edit_files.file_path(root, name).read_bytes())):
            report["nonTextFiles"].append(name)
        else:
            files[name] = data
    return files, report


def is_text(data):
    try:
        return "\x00" not in data.decode("utf-8")
    except UnicodeDecodeError:
        return False


async def apply(services, run, args):
    store = services.store
    if not services.run_store.editable_object_id(run):
        raise ContractError("conflict", t("This run has no editable project in its workspace."))
    obj = store.baseline(run["objectId"], args)
    if args.get("expectedVersion") is None and run.get("objectVersion") != obj["version"]:
        raise ContractError("conflict", t("Read the object's current version before applying a run."))
    if run["state"] != "completed":
        raise ContractError("conflict", t("Only a completed run can be applied."))
    adapter = store.registry.get(obj["kind"])
    run_dir = services.run_store.run_dir(run["id"])
    settings = dict(run["settings"])
    if run["runKind"] == "sweep" and args.get("cell") is None:
        raise ContractError("invalid_input", t("Choose a sweep with a saved grid."))
    if args.get("cell") is not None:
        settings["params"] = await asyncio.to_thread(cell_params, run_dir, run, args["cell"], adapter)
    settings.pop("axes", None)
    mode = adapter.validate_mode(settings.get("mode"))
    updated = {**obj, "settings": adapter.validate_settings(settings, mode=mode), "mode": mode,
               "entry": run.get("entry") or adapter.default_entry}
    store.check_bindings(updated, restoring=True)
    files, report = await asyncio.to_thread(
        restore_files, obj, run_dir / "source", run.get("commonCodeSnapshot"), services.common.root,
        expected=run.get("sourceIdentity"),
    )
    if (mode == "code" or not adapter.modes) and updated["entry"] not in files:
        raise ContractError("unavailable", t("The project files for this run are no longer available."), report)
    if services.run_store.get(run["id"])["objectId"] != obj["id"]:
        raise ContractError("conflict", t("This run belongs to a different project."))
    saved = await store.save(obj, updated, files, args)
    return {"runId": run["id"], "op": "apply", "objectId": saved["id"], "version": saved["version"],
            "projectDigest": edit_files.project_digest(saved), **report}
