"""nbformat conversion and conditional commits for notebook cells, panels and outputs."""
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files

OUTPUT_LIMIT = 2 * 1024 * 1024
TOO_LARGE = "Output too large, not saved. Run the cell again to see it."
KERNELSPEC = {"display_name": "Python 3.13", "language": "python", "name": "python3"}
CELL_TYPES = {"code", "markdown", "raw"}
# nbformat stores these as lists of lines; every other value is kept as it is.
LINE_MIMES = ("application/javascript", "image/svg+xml")


def new_cell(kind="code", source=""):
    return {"id": uuid4().hex[:12], "type": kind, "source": source, "outputs": [], "executionCount": None, "metadata": {}}


def joined(value):
    return "".join(value) if isinstance(value, list) else value


def source_text(value):
    return joined(value).replace('\r\n', '\n').replace('\r', '\n')


def read_output(output):
    """An output with its multi-line strings joined; text and display data keep their nbformat shape."""
    kind = output["output_type"]
    if kind == "stream":
        return {**output, "text": joined(output["text"])}
    if kind in {"display_data", "execute_result"}:
        data = {mime: value if mime == "application/json" or mime.endswith("+json") else joined(value) for mime, value in output["data"].items()}
        return {**output, "data": data, "metadata": output["metadata"] if "metadata" in output else {}}
    return output


def parse(text):
    """The panel's model of an .ipynb file: cells with source, outputs and execution count, and the notebook's own metadata."""
    try:
        raw = json.loads(text)
        if type(raw.get("nbformat_minor", 0)) is not int:
            raise ValueError("nbformat_minor")
        if raw["nbformat"] != 4:
            raise ContractError("unavailable", t("This notebook is nbformat {nbformat}; only nbformat 4 is supported.", nbformat=raw['nbformat']))
        cells = []
        used = {cell["id"] for cell in raw["cells"] if "id" in cell}
        for index, item in enumerate(raw["cells"]):
            kind = item["cell_type"]
            if kind not in CELL_TYPES:
                raise ContractError("invalid_input", t("A cell has the unknown type {kind}.", kind=kind))
            cell_id = item.get("id")
            if cell_id is None:
                cell_id = f"cell-{index}"
                while cell_id in used:
                    cell_id += "-"
                used.add(cell_id)
            cell = {"id": cell_id, "type": kind, "source": source_text(item["source"]),
                    "outputs": [], "executionCount": None, "metadata": item["metadata"] if "metadata" in item else {}}
            if kind == "code":
                cell["outputs"] = [read_output(output) for output in item["outputs"]] if "outputs" in item else []
                cell["executionCount"] = item["execution_count"] if "execution_count" in item else None
            if "attachments" in item:
                cell["attachments"] = item["attachments"]
            extra = {k: v for k, v in item.items() if k not in {
                "id", "cell_type", "source", "execution_count", "outputs", "metadata", "attachments"
            }}
            if extra:
                cell["extra"] = extra
            cells.append(cell)
        metadata = {key: value for key, value in (raw["metadata"] if "metadata" in raw else {}).items() if key != "kernelspec" or value != KERNELSPEC}
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ContractError("invalid_input", t("This file is not a notebook Quant can read."), {"reason": str(error)}) from error
    model = {"cells": cells, "metadata": metadata}
    extra = {k: v for k, v in raw.items() if k not in {"nbformat", "nbformat_minor", "cells", "metadata"}}
    if raw.get("nbformat_minor", 5) > 5:
        extra["nbformat_minor"] = raw["nbformat_minor"]
    if extra:
        model["extra"] = extra
    check_model(model)
    return model


def split(text):
    return text.splitlines(True) if isinstance(text, str) else text


def write_output(output):
    """The output as nbformat stores it; one over 2 MB is replaced by a line saying so."""
    if len(json.dumps(output, ensure_ascii=False, allow_nan=False).encode("utf-8")) > OUTPUT_LIMIT:
        return {"output_type": "stream", "name": "stderr", "text": split(TOO_LARGE)}
    kind = output["output_type"]
    if kind == "stream":
        return {**output, "text": split(output["text"])}
    if kind in {"display_data", "execute_result"}:
        data = {mime: split(value) if mime.startswith("text/") or mime in LINE_MIMES else value for mime, value in output["data"].items()}
        return {**output, "data": data}
    return output


def check_model(model):
    if (not isinstance(model, dict) or not isinstance(model.get("cells"), list)
            or not isinstance(model.get("extra", {}), dict) or not isinstance(model.get("metadata", {}), dict)):
        raise ContractError("invalid_input", t("A notebook needs a list of cells."))
    seen = set()
    for cell in model["cells"]:
        if (not isinstance(cell, dict) or cell.get("type") not in CELL_TYPES or not isinstance(cell.get("id"), str) or not cell["id"]
                or not isinstance(cell.get("extra", {}), dict) or not isinstance(cell.get("metadata", {}), dict)
                or not isinstance(cell.get("source"), str) or not isinstance(cell.get("outputs"), list)):
            raise ContractError("invalid_input", t("Each cell needs an id, a type (code, markdown or raw), its source text and a list of outputs."))
        if cell["id"] in seen:
            raise ContractError("invalid_input", t("Cell ids must be unique."), {"id": cell["id"]})
        seen.add(cell["id"])
        if cell["type"] != "code" and cell["outputs"]:
            raise ContractError("invalid_input", t("Only code cells can have outputs."))
        if "attachments" in cell and (cell["type"] == "code" or not isinstance(cell["attachments"], dict)):
            raise ContractError("invalid_input", t("Only Markdown and raw cells can contain an attachment bundle."))
        for output in cell["outputs"]:
            if not isinstance(output, dict) or output.get("output_type") not in {"stream", "display_data", "execute_result", "error"}:
                raise ContractError("invalid_input", t("An output needs an output_type: stream, display_data, execute_result or error."))
            kind = output["output_type"]
            if kind == "stream" and (output.get("name") not in ("stdout", "stderr", "stdin") or not isinstance(output.get("text"), str)):
                raise ContractError("invalid_input", t("Stream output needs stdout, stderr or stdin and its text."))
            if kind in {"display_data", "execute_result"} and not isinstance(output.get("data"), dict):
                raise ContractError("invalid_input", t("Display output needs its MIME data bundle."))
            if kind == "error" and not (isinstance(output.get("ename"), str) and isinstance(output.get("evalue"), str)
                                         and isinstance(output.get("traceback"), list)):
                raise ContractError("invalid_input", t("Error output needs ename, evalue and traceback."))


def serialize(model):
    """The .ipynb text of the panel's model."""
    check_model(model)
    cells = []
    for cell in model["cells"]:
        item = {**cell.get("extra", {}), "cell_type": cell["type"], "id": cell["id"], "metadata": cell.get("metadata") or {}, "source": split(source_text(cell["source"]))}
        if cell["type"] == "code":
            item.update(execution_count=cell.get("executionCount"), outputs=[write_output(output) for output in cell["outputs"]])
        if "attachments" in cell and cell["type"] in {"markdown", "raw"}:
            item["attachments"] = cell["attachments"]
        cells.append(item)
    metadata = {"kernelspec": KERNELSPEC, **(model.get("metadata") or {})}
    return json.dumps({"nbformat_minor": 5, **model.get("extra", {}), "cells": cells, "metadata": metadata, "nbformat": 4}, ensure_ascii=False, indent=1, allow_nan=False) + "\n"


def code_of(model, cell_id):
    cell = next((item for item in model["cells"] if item["id"] == cell_id), None)
    if cell is None or cell["type"] != "code":
        raise ContractError("not_found", t("This notebook has no code cell with that id."), {"cellId": cell_id})
    return cell["source"]


def read(obj):
    if obj["kind"] != "notebook":
        raise ContractError("invalid_input", t("This Quant object is not a notebook."))
    digest = edit_files.project_digest(obj)
    path = edit_files.file_path(Path(obj["directory"]), obj["entry"])
    try:
        model = parse(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError) as error:
        raise ContractError("unavailable", t("This file is not a notebook Quant can read.")) from error
    if edit_files.project_digest(obj) != digest:
        raise ContractError("conflict", t("The project changed while reading."))
    return model, {"version": obj["version"], "projectDigest": digest}


def check_baseline(args, baseline):
    if (args.get("expectedVersion") != baseline["version"]
            or args.get("expectedProjectDigest") != baseline["projectDigest"]):
        raise ContractError("conflict", t("This object was edited in another window."), baseline)


async def save(store, obj, model, args):
    check_baseline(args, {"version": obj["version"], "projectDigest": edit_files.project_digest(obj)})
    saved = await store.save(obj, obj, {obj["entry"]: serialize(model).encode()}, args)
    return {"objectId": obj["id"], "version": saved["version"], "projectDigest": edit_files.project_digest(saved)}
