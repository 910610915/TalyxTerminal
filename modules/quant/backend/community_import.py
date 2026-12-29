"""Quant Community Discover import: strict private-ref rejection, multi-file ObjectStore write, and package checks."""

from __future__ import annotations

import ast
import importlib.metadata
import ntpath
import re
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import edit_files
from .ml_extras import OPTIONAL_ML_PACKAGES, required_ml_extra_for_settings
from .packages import normalized, requirement_key

ALLOWED_COMMUNITY_KINDS = frozenset({"strategy", "signal", "allocation"})
ALLOWED_PAYLOAD_KEYS = frozenset({"kind", "name", "folder", "mode", "entry", "formula", "data", "params", "run"})
FORBIDDEN_TOP_KEYS = frozenset({"fromRun", "fromVersion", "fromNotebook", "copyOf", "libraryInputs", "writeAsCode"})
FORBIDDEN_DATA_KEYS = frozenset({"list", "listId", "freezeId", "importId", "derivedSeries", "source"})
FORBIDDEN_CANDIDATE_KEYS = frozenset({"list", "listId", "freezeId", "importId", "derivedSeries", "source"})
PRIVATE_BROKER_PREFIX_RE = re.compile(r"^(?:mt5|import|imported|local):", re.IGNORECASE)
LIB_FORMULA_REF_RE = re.compile(r"\$lib\b")


def _reject_private_symbol(raw: Any, where: str) -> None:
    if isinstance(raw, str) and PRIVATE_BROKER_PREFIX_RE.match(raw.strip()):
        raise ContractError(
            "invalid_input",
            t("Community item contains a private broker or local symbol reference in {where}: {symbol}", where=where, symbol=raw),
        )


def _reject_lib_formula(raw: Any, where: str) -> None:
    if isinstance(raw, str) and LIB_FORMULA_REF_RE.search(raw):
        raise ContractError(
            "invalid_input",
            t("Community item formula in {where} cannot reference private snapshot library ($lib.*).", where=where),
        )


def _scan_nested_strings(value: Any, path: str) -> None:
    """Defense-in-depth recursive scan rejecting nested $lib.* refs or private broker prefixes."""
    if isinstance(value, str):
        _reject_lib_formula(value, path)
        _reject_private_symbol(value, path)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _scan_nested_strings(item, f"{path}.{key}")
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_nested_strings(item, f"{path}[{idx}]")


def _validate_rel_path(rel_path: Any) -> str:
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or rel_path.startswith("/") or rel_path.endswith("/"):
        raise ContractError("invalid_input", t("A project file is outside its directory."))
    parts = rel_path.split("/")
    for part in parts:
        if not part or part in (".", "..") or ":" in part or ntpath.isreserved(part) or ntpath.isreserved(Path(part).stem):
            raise ContractError("invalid_input", t("A project file is outside its directory."))
    return rel_path


def validate_community_payload(category: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and sanitize a Quant community item payload against all private-reference blacklists."""
    if category == "notebook" or payload.get("kind") == "notebook":
        raise ContractError("invalid_input", t("Notebooks cannot be imported from Community."))
    if category not in ALLOWED_COMMUNITY_KINDS:
        raise ContractError("invalid_input", t("Unsupported Quant community category: {category}", category=category))
    if "kind" in payload and payload["kind"] is not None and payload["kind"] != category:
        raise ContractError(
            "invalid_input",
            t("Community payload kind {kind} does not match category {category}.", kind=payload["kind"], category=category),
        )

    for key in FORBIDDEN_TOP_KEYS:
        if key in payload and payload[key] is not None:
            raise ContractError("invalid_input", t("Community item cannot include private reference field '{field}'.", field=key))

    unknown_keys = set(payload) - ALLOWED_PAYLOAD_KEYS
    if unknown_keys:
        raise ContractError(
            "invalid_input",
            t("Community item contains unsupported payload field(s): {fields}", fields=", ".join(sorted(unknown_keys))),
        )

    _reject_lib_formula(payload.get("formula"), "formula")

    data = payload.get("data")
    if data is not None:
        if not isinstance(data, dict):
            raise ContractError("invalid_input", t("Community item data must be an object."))
        for key in FORBIDDEN_DATA_KEYS:
            if key in data and data[key] is not None:
                raise ContractError("invalid_input", t("Community item cannot include private data reference 'data.{field}'.", field=key))
        symbols = data.get("symbols")
        if isinstance(symbols, list):
            for sym in symbols:
                _reject_private_symbol(sym, "data.symbols")
        candidates = data.get("candidates")
        if isinstance(candidates, dict):
            for key in FORBIDDEN_CANDIDATE_KEYS:
                if key in candidates and candidates[key] is not None:
                    raise ContractError(
                        "invalid_input",
                        t("Community item cannot include private candidate reference 'data.candidates.{field}'.", field=key),
                    )
            cand_symbols = candidates.get("symbols")
            if isinstance(cand_symbols, list):
                for sym in cand_symbols:
                    _reject_private_symbol(sym, "data.candidates.symbols")
        _scan_nested_strings(data, "data")

    params = payload.get("params")
    if params is not None:
        if not isinstance(params, dict):
            raise ContractError("invalid_input", t("Community item params must be an object."))
        feature_set = params.get("featureSet")
        if isinstance(feature_set, str) and feature_set.strip().lower() == "library":
            raise ContractError(
                "invalid_input",
                t("Community item cannot use private snapshot library featureSet ('library')."),
            )
        _reject_lib_formula(params.get("formula"), "params.formula")
        _reject_lib_formula(params.get("labelFormula"), "params.labelFormula")
        custom_formulas = params.get("customFormulas")
        if isinstance(custom_formulas, dict):
            for fname, fexpr in custom_formulas.items():
                _reject_lib_formula(fexpr, f"params.customFormulas.{fname}")
        for list_key in ("factors", "features"):
            items = params.get(list_key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        _reject_lib_formula(item.get("formula"), f"params.{list_key}")
                        _reject_lib_formula(item.get("expression"), f"params.{list_key}")
                    elif isinstance(item, str):
                        _reject_lib_formula(item, f"params.{list_key}")

        pool = params.get("pool")
        if isinstance(pool, list):
            for idx, entry in enumerate(pool):
                if not isinstance(entry, dict):
                    continue
                for forbidden in ("strategyObjectId", "versionId"):
                    if forbidden in entry and entry[forbidden] is not None:
                        raise ContractError(
                            "invalid_input",
                            t("Community item cannot include private pool reference 'params.pool[{idx}].{field}'.", idx=idx, field=forbidden),
                        )
                for sym_key in ("instrumentId", "ticker", "symbol"):
                    _reject_private_symbol(entry.get(sym_key), f"params.pool[{idx}].{sym_key}")

        inputs_list = params.get("inputs")
        if isinstance(inputs_list, list):
            for idx, entry in enumerate(inputs_list):
                if not isinstance(entry, dict):
                    continue
                for forbidden in ("versionId", "strategyObjectId"):
                    if forbidden in entry and entry[forbidden] is not None:
                        raise ContractError(
                            "invalid_input",
                            t("Community item cannot include private input reference 'params.inputs[{idx}].{field}'.", idx=idx, field=forbidden),
                        )

        for nested in ("signal", "allocation"):
            sub = params.get(nested)
            if isinstance(sub, dict):
                for forbidden in ("versionId", "objectId"):
                    if forbidden in sub and sub[forbidden] is not None:
                        raise ContractError(
                            "invalid_input",
                            t("Community item cannot include private reference 'params.{nested}.{field}'.", nested=nested, field=forbidden),
                        )
        _scan_nested_strings(params, "params")

    run = payload.get("run")
    if run is not None:
        if not isinstance(run, dict):
            raise ContractError("invalid_input", t("Community item run must be an object."))
        benchmark = run.get("benchmark")
        if isinstance(benchmark, dict):
            _reject_private_symbol(benchmark.get("symbol"), "run.benchmark.symbol")
        _scan_nested_strings(run, "run")

    return {k: v for k, v in payload.items() if v is not None}


def validate_community_files(
    files: dict[str, str],
    entry: str | None = None,
    *,
    require_entry: bool = False,
) -> dict[str, str]:
    """Validate relative paths, UTF-8 text, and Python syntax for community Quant project files."""
    if not isinstance(files, dict):
        raise ContractError("invalid_input", t("Community files must be an object."))
    validated: dict[str, str] = {}
    for rel_path, content in files.items():
        clean_path = _validate_rel_path(rel_path)
        if not isinstance(content, str) or "\x00" in content:
            raise ContractError("invalid_input", t("Project file {path} must be valid UTF-8 text.", path=clean_path))
        if Path(clean_path).suffix.lower() == ".py":
            try:
                ast.parse(content, filename=clean_path)
            except SyntaxError as exc:
                raise ContractError(
                    "invalid_input",
                    t("Python file {path} has a syntax error on line {line}: {msg}", path=clean_path, line=exc.lineno or 1, msg=exc.msg or str(exc)),
                ) from exc
        validated[clean_path] = content

    if entry is not None:
        clean_entry = _validate_rel_path(entry)
        if (require_entry or validated) and clean_entry not in validated:
            raise ContractError("invalid_input", t("Declared entry file {entry} is missing from community files.", entry=clean_entry))
    elif require_entry:
        raise ContractError("invalid_input", t("Community code item requires an entry file."))
    return validated


def detect_missing_packages(services, extra_packages: list[str], *, settings: dict[str, Any], kind: str, mode: str | None) -> list[str]:
    """Return requested packages not currently available in host .venv, Quant overlay, or optional ML extras."""
    wanted: list[str] = []
    seen_keys: set[str] = set()
    for raw in extra_packages:
        spec = raw.strip()
        if not spec:
            continue
        key = requirement_key(spec)
        if key and key not in seen_keys:
            seen_keys.add(key)
            wanted.append(spec)
    ml_needed = required_ml_extra_for_settings(settings, kind=kind, mode=mode)
    if ml_needed and normalized(ml_needed) not in seen_keys:
        seen_keys.add(normalized(ml_needed))
        wanted.append(ml_needed)
    if not wanted:
        return []

    host_installed = {
        normalized(dist.metadata["Name"])
        for dist in importlib.metadata.distributions()
        if dist.metadata.get("Name")
    }
    overlay_installed: set[str] = set()
    packages_svc = getattr(services, "packages", None)
    if packages_svc is not None:
        try:
            st = packages_svc.status()
            for item in st.get("installed") or ():
                if isinstance(item, str) and item.strip():
                    overlay_installed.add(requirement_key(item))
        except ContractError:
            pass

    ml_extras = getattr(services, "ml_extras", None)
    missing: list[str] = []
    for spec in wanted:
        key = requirement_key(spec)
        if key in OPTIONAL_ML_PACKAGES and ml_extras is not None:
            pkg_st = ml_extras.package_status(key)
            if pkg_st.get("status") in ("installed", "user_overlay"):
                continue
            missing.append(spec)
            continue
        if key in host_installed or key in overlay_installed:
            continue
        missing.append(spec)
    return missing


async def import_community(ctx, services, args: dict[str, Any]) -> dict[str, Any]:
    ws = ctx.workspace()
    if not ws:
        raise ContractError("invalid_input", t("Importing a Quant community item requires an open workspace."))

    category = str(args.get("category") or "")
    payload = args.get("payload") if isinstance(args.get("payload"), dict) else {}
    sanitized = validate_community_payload(category, payload)
    adapter = services.store.registry.get(category)
    effective_mode = sanitized.get("mode") if sanitized.get("mode") is not None else adapter.default_mode
    needs_code_entry = category == "strategy" or effective_mode == "code"
    entry = sanitized.get("entry")
    effective_entry = entry or adapter.default_entry if needs_code_entry else entry
    validated_files = validate_community_files(
        args.get("files") or {},
        entry=effective_entry,
        require_entry=needs_code_entry,
    )

    create_args: dict[str, Any] = {
        "kind": category,
        "name": sanitized.get("name") or args.get("title") or args.get("itemId"),
    }
    for key in ("folder", "mode", "formula", "data", "params", "run", "entry"):
        if key in sanitized:
            create_args[key] = sanitized[key]

    # When files provide code for a code-mode object, validate every path before writing inside ObjectStore.
    created = services.store.create(create_args, workspace_id=ws, extra_files=validated_files)

    # Confirm all written files stay strictly within the object directory via edit_files.file_path.
    obj_dir = Path(created["directory"])
    for rel in validated_files:
        edit_files.file_path(obj_dir, rel)

    extra_packages = [p for p in (args.get("extraPackages") or []) if isinstance(p, str) and p.strip()]
    missing = detect_missing_packages(
        services,
        extra_packages,
        settings=created.get("settings") or {},
        kind=category,
        mode=created.get("mode"),
    )
    notice = None
    if missing:
        notice = {
            "message": t(
                "Imported {name}. Install extra packages ({packages}) before running it.",
                name=created["name"],
                packages=", ".join(missing),
            ),
            "actionLabel": t("Open Packages"),
            "actionTarget": {
                "module": "quant",
                "panelType": "workspace",
                "objectId": "packages",
            },
        }
    return {
        "status": "imported",
        "conflict": None,
        "importedName": created["name"],
        "openTarget": {
            "module": "quant",
            "panelType": "workspace",
            "objectId": f"object:{created['id']}",
        },
        "missingPackages": missing,
        "notice": notice,
    }
