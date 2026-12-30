"""Indicator authoring help in Developer: a read-only document source (the guide, ``authoring.md``,
and the built-ins' code as examples) and the development support whose descriptor lists them
for Developer's help (both declared in ``talyx.module.json``)."""
from __future__ import annotations

import hashlib
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .orderflow import NATIVE_SPECS
from .pine.indicators import BUILTIN

GUIDE = Path(__file__).with_name("authoring.md")


def _native_doc(ind_id: str) -> str:
    spec = NATIVE_SPECS[ind_id]
    inputs_lines = [
        f"#   - {item['id']} ({item['type']}, default={item.get('default')!r})"
        for item in spec.get("inputs") or ()
    ]
    alerts_lines = [f"#   - {name}" for name in spec.get("alertConditions") or ()]
    cat = spec.get("category")
    kind_label = (
        "built-in native order-flow indicator"
        if cat == "Order flow"
        else "built-in native derivatives indicator"
        if cat == "Derivatives"
        else "built-in native indicator"
    )
    parts = [
        f'"""{spec["title"]} ({kind_label})\n',
        f'{spec["description"]}\n',
        "Implemented natively in Chart's backend over Market's streams and series APIs.",
        'Read-only reference; not a Pine script."""',
    ]
    if inputs_lines:
        parts.append("\n# Inputs:\n" + "\n".join(inputs_lines))
    if alerts_lines:
        parts.append("\n# Alert conditions:\n" + "\n".join(alerts_lines))
    return "\n".join(parts) + "\n"


async def read(input: dict, call=None) -> dict:
    key = input["sourceKey"]
    if key in ("guide", "indicators"):
        path, language = GUIDE, "markdown"
        content = path.read_text(encoding="utf-8")
        name = path.name
    elif key.startswith("builtin/") and (native_id := key.removeprefix("builtin/")) in NATIVE_SPECS:
        language = "python"
        name = f"{native_id}.py"
        content = _native_doc(native_id)
    else:
        path, language = BUILTIN / (key.removeprefix("builtin/") + ".py"), "python"
        if not key.startswith("builtin/") or path.parent != BUILTIN or not path.is_file():
            raise ContractError("not_found", t("No indicator document {key}", key=key))
        content = path.read_text(encoding="utf-8")
        name = path.name
    return {"sourceKey": key, "name": name, "canonicalUri": None, "content": content,
            "version": hashlib.sha256(content.encode()).hexdigest(), "language": language, "readOnly": True,
            "context": {"contextId": "chart-indicators", "projectId": None, "rootUri": None, "languageMaterials": []}}


async def write(input: dict, call=None) -> dict:
    raise ContractError("permission_denied", t("Chart's indicator documents are read-only."))


async def invoke(request: dict, call) -> dict:
    if request.get("capability") == "entry" and request.get("command") == "open":
        entry_id = (request.get("target") or {}).get("entryId")
        if entry_id != "indicator_script":
            raise ContractError("not_found", t("Unknown Chart creation entry."))
        directories = await call.process.ctx.platform.storage()
        indicators_dir = Path(directories["userDir"]) / "indicators"
        indicators_dir.mkdir(parents=True, exist_ok=True)
        candidates: list[Path] = []
        for entry in indicators_dir.iterdir():
            if entry.is_file() and entry.suffix.lower() == ".py":
                candidates.append(entry)
            elif entry.is_dir() and (entry / "main.py").is_file():
                candidates.append(entry / "main.py")
        py_files = sorted(
            candidates,
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if py_files:
            return {"openTarget": {"module": "developer", "panelType": "main", "objectId": "file:" + py_files[0].resolve().as_uri()}}
        return {"openTarget": {"module": "developer", "panelType": "main", "objectId": "folder:" + str(indicators_dir.resolve())}}
    raise ContractError("unknown_capability", t("Chart's indicator support only lists documentation."))
