"""Notebook ``DomainAdapter`` (Python 3.13 single environment).

Provides:
- Default notebook creation (including ``fromRun`` review template and ``fromVersion`` inspection)
- Cell CRUD (``write_cell``: ``add|replace|delete|move`` with explicit ``position`` + ``afterCellId``)
- Pure read-only ``validate_object(mode="notebook_extract")`` wired to ``notebook_extract.py``
- ``extract_for_create(...)`` helper producing valid ``code``/``mode``/``data``/``libraryInputs``/``notTaken``
  for ``create_object(fromNotebook=...)`` and ``POST /notebooks/{object_id}/extract``.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .. import ai_views, notebook_extract, notebook_file, public_pages
from ..domain_registry import DomainAdapter


def empty_notebook_doc(cells: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"display_name": "Python 3.13", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.13"},
        },
        "cells": cells or [],
    }


def make_cell(cell_type: str, source: str, *, cell_id: str | None = None) -> dict[str, Any]:
    if cell_type not in ("code", "markdown"):
        raise ContractError("invalid_input", t("cellType must be 'code' or 'markdown'."))
    cell: dict[str, Any] = {
        "id": cell_id or f"cell-{uuid4().hex[:10]}",
        "cell_type": cell_type,
        "metadata": {},
        "source": source,
    }
    if cell_type == "code":
        cell["execution_count"] = None
        cell["outputs"] = []
    return cell


def review_source(run):
    cell = f", cell={int(run['cell'])}" if run.get("cell") is not None else ""
    return f"import talyx_quant as q\nrun = q.run({run['runId']!r}{cell})\nrun\n"


class NotebookAdapter(DomainAdapter):
    kind = "notebook"
    modes = ()
    default_mode = None
    default_name = "Notebook"
    default_entry = "notebook.ipynb"

    def create_defaults(self, args: dict[str, Any], *, preset: dict[str, Any] | None = None) -> dict[str, Any]:
        cells: list[dict[str, Any]] = []
        from_run = args.get("fromRun")
        if isinstance(from_run, dict) and from_run.get("runId"):
            cells.append(make_cell("code", review_source(from_run)))
        elif args.get("fromVersion"):
            vid = args["fromVersion"]
            cells.append(
                make_cell(
                    "code",
                    f"import talyx_quant as q\nvalues = q.library.read(version_id={vid!r})\nvalues\n",
                )
            )
        else:
            cells.append(make_cell("code", "import talyx_quant as q\n"))
        doc = empty_notebook_doc(cells)
        settings: dict[str, Any] = {}
        if from_run:
            settings["fromRun"] = from_run
            settings["reviewCellId"] = cells[0]["id"]
        if args.get("fromVersion"):
            settings["fromVersion"] = args["fromVersion"]
        return {
            "mode": None,
            "entry": self.default_entry,
            "settings": settings,
            "files": {self.default_entry: json.dumps(doc, ensure_ascii=False, indent=1) + "\n"},
        }

    def extract_refs(self, settings):
        refs = super().extract_refs(settings)
        if settings.get("fromVersion"):
            refs.append((settings["fromVersion"], "fromVersion"))
        return refs

    def extract_for_create(
        self,
        nb: dict[str, Any],
        *,
        target_kind: str,
        cells: list[str] | None = None,
        library_store: Any | None = None,
    ) -> dict[str, Any]:
        """Extract selected notebook cells into a schema-valid payload for ``create_object``."""
        if target_kind not in notebook_extract.KINDS:
            raise ContractError(
                "invalid_input",
                t("Extract targetKind must be signal, allocation, or strategy."),
            )
        model, baseline = notebook_file.read(nb)
        result = notebook_extract.preview(cells, model["cells"], target_kind, library_store=library_store)
        preview_digest = hashlib.sha256(json.dumps(
            [cells, result["createPayload"]], sort_keys=True, ensure_ascii=False,
        ).encode()).hexdigest()
        return {**result, "mode": result["createPayload"].get("mode"), "previewDigest": preview_digest,
                "expectedVersion": baseline["version"], "expectedProjectDigest": baseline["projectDigest"]}

    async def validate_object(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any) -> dict[str, Any]:
        if mode == "notebook_extract":
            if obj is None:
                raise ContractError("invalid_input", t("objectId is required for notebook_extract validation."))
            target_kind = args.get("targetKind") or "strategy"
            library_store = services.library.store if services is not None and services.library is not None else None
            extracted = self.extract_for_create(
                obj,
                target_kind=target_kind,
                cells=args.get("cells"),
                library_store=library_store,
            )
            return {**extracted, "mode": "notebook_extract", "targetKind": target_kind}
        return await super().validate_object(mode, args, obj, services)

    async def read_cells(self, obj, args, ctx):
        model, baseline = notebook_file.read(obj)
        cells = model["cells"]
        start = public_pages.offset(args)
        page = []
        for cell in cells[start:start + args.get("limit", 25)]:
            item = {"cellId": cell["id"], "cellType": cell["type"], **{
                key: cell[key] for key in ("source", "executionCount", "outputs", "metadata", "attachments") if key in cell
            }}
            if ai_views.size([*page, item]) > ai_views.BUDGET - 600:
                if page:
                    break
                file = await public_pages.complete_json(ctx, item, "cell.json", budget=0)
                item = {"cellId": cell["id"], "cellType": cell["type"], "sourcePreview": cell["source"][:500],
                        **file}
            page.append(item)
        end = start + len(page)
        return {"objectId": obj["id"], **baseline, "cells": page, "total": len(cells),
                "nextCursor": str(end) if end < len(cells) else None}

    async def write_cell(self, obj, args, store):
        op = args["op"]
        doc, baseline = notebook_file.read(obj)
        notebook_file.check_baseline(args, baseline)
        cells = doc["cells"]

        def find_index(cid: str | None) -> int:
            if not cid:
                raise ContractError("invalid_input", t("cellId is required for operation '{op}'.", op=op))
            for idx, c in enumerate(cells):
                if c["id"] == cid:
                    return idx
            raise ContractError("not_found", t("Cell {cell_id} does not exist.", cell_id=cid))

        def insert_index(position: str | None, after_id: str | None) -> int:
            pos = position or "end"
            if pos == "start":
                return 0
            if pos == "end":
                return len(cells)
            if pos == "after":
                if not after_id:
                    raise ContractError("invalid_input", t("afterCellId is required when position='after'."))
                return find_index(after_id) + 1
            raise ContractError("invalid_input", t("position must be 'start', 'end', or 'after'."))

        acted_id: str | None = None
        if op == "add":
            cell_type = args.get("cellType") or "code"
            source = args.get("source") if args.get("source") is not None else ""
            new_cell = notebook_file.new_cell(cell_type, source)
            if args.get("cellId") is not None:
                new_cell["id"] = args["cellId"]
            idx = insert_index(args.get("position"), args.get("afterCellId"))
            cells.insert(idx, new_cell)
            acted_id = new_cell["id"]
        elif op == "replace":
            idx = find_index(args.get("cellId"))
            if args.get("source") is None:
                raise ContractError("invalid_input", t("source is required for op='replace'."))
            cells[idx].update(source=args["source"], outputs=[], executionCount=None)
            if args.get("cellType"):
                cells[idx]["type"] = args["cellType"]
            acted_id = cells[idx]["id"]
        elif op == "delete":
            idx = find_index(args.get("cellId"))
            acted_id = cells.pop(idx)["id"]
        elif op == "move":
            idx = find_index(args.get("cellId"))
            moving = cells.pop(idx)
            target_idx = insert_index(args.get("position"), args.get("afterCellId"))
            cells.insert(target_idx, moving)
            acted_id = moving["id"]
        else:
            raise ContractError("invalid_input", t("write_cell op must be add, replace, delete, or move."))

        saved = await notebook_file.save(store, obj, doc, args)
        return ai_views.bound({**saved, "op": op, "cellId": acted_id,
                               "cells": [{"cellId": c["id"], "cellType": c["type"]} for c in cells]})
