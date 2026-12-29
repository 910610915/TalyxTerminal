"""Market Community Discover screener import: strict scope/condition/AST validation with zero code execution."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .screener_formula import condition_to_formula, conditions_to_formula
from .screens import parse_script_header

_MARKET_CODE_NORMALIZATION: dict[str, str] = {
    "cn": "CN",
    "us": "US",
    "hk": "HK",
    "tw": "TW",
    "fx": "FX",
    "crypto": "crypto",
}
_VALID_MODES = frozenset({"conditions", "formula", "script"})
_VALID_SORT_DIRS = frozenset({"asc", "desc"})


def _normalize_community_scope(raw_scope: Any) -> dict[str, Any]:
    if not isinstance(raw_scope, dict):
        raise ContractError("invalid_input", t("Community screener requires a scope object."))
    if raw_scope.get("kind") == "watchlist" or raw_scope.get("watchlistId"):
        raise ContractError("invalid_input", t("Community screeners cannot reference a private watchlist."))
    if raw_scope.get("kind") == "instruments" or raw_scope.get("instruments"):
        raise ContractError("invalid_input", t("Community screeners must target a public market scope."))

    raw_market = raw_scope.get("market")
    if not isinstance(raw_market, str) or not raw_market.strip():
        raise ContractError("invalid_input", t("Community screener scope requires a market code."))
    norm_market = _MARKET_CODE_NORMALIZATION.get(raw_market.strip().lower())
    if norm_market is None:
        raise ContractError("invalid_input", t("Unsupported screener market code: {market}", market=raw_market))

    out: dict[str, Any] = {"kind": "market", "market": norm_market}
    for key in ("universe", "pool", "venue", "marketType", "includeInactive"):
        if key in raw_scope and raw_scope[key] is not None:
            out[key] = raw_scope[key]
    return out


def _validate_optional_display_fields(payload: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    sort_by = payload.get("sortBy")
    if sort_by is not None:
        if not isinstance(sort_by, str) or not sort_by.strip() or len(sort_by) > 64:
            raise ContractError("invalid_input", t("Invalid sortBy field."))
        extra["sortBy"] = sort_by.strip()

    sort_dir = payload.get("sortDir")
    if sort_dir is not None:
        if not isinstance(sort_dir, str) or sort_dir.lower() not in _VALID_SORT_DIRS:
            raise ContractError("invalid_input", t("sortDir must be 'asc' or 'desc'."))
        extra["sortDir"] = sort_dir.lower()

    group_by = payload.get("groupBy")
    if group_by is not None:
        if not isinstance(group_by, str) or not group_by.strip() or len(group_by) > 64:
            raise ContractError("invalid_input", t("Invalid groupBy field."))
        extra["groupBy"] = group_by.strip()

    columns = payload.get("columns")
    if columns is not None:
        if (
            not isinstance(columns, list)
            or len(columns) > 50
            or any(not isinstance(col, str) or not col.strip() or len(col) > 64 for col in columns)
        ):
            raise ContractError("invalid_input", t("Invalid columns list."))
        extra["columns"] = [col.strip() for col in columns]
    return extra


async def import_community(market, value: dict[str, Any], workspace: str | None) -> dict[str, Any]:
    if not workspace:
        raise ContractError("invalid_input", t("Screens belong to a workspace"))
    if value.get("category") != "screener":
        raise ContractError("invalid_input", t("Unsupported Market community category: {category}", category=value.get("category")))

    payload = value.get("payload")
    if not isinstance(payload, dict):
        raise ContractError("invalid_input", t("Community screener payload must be an object."))

    mode = payload.get("mode")
    if mode not in _VALID_MODES:
        raise ContractError("invalid_input", t("Community screener mode must be conditions, formula, or script."))

    raw_scope = _normalize_community_scope(payload.get("scope"))
    scope = await market.screens._normalize_scope(raw_scope)
    if scope.get("kind") == "watchlist":
        raise ContractError("invalid_input", t("Community screeners cannot reference a private watchlist."))

    name = str(payload.get("name") or value.get("title") or value.get("itemId") or "").strip()
    if not name or len(name) > 120:
        raise ContractError("invalid_input", t("Screen name must be 1 to 120 characters"))

    timeframe = str(payload.get("timeframe") or "1d").strip() or "1d"
    display_fields = _validate_optional_display_fields(payload)

    spec: dict[str, Any] = {
        "name": name,
        "mode": mode,
        "scope": scope,
        "timeframe": timeframe,
        **display_fields,
    }

    if mode == "conditions":
        conditions = payload.get("conditions")
        if not isinstance(conditions, list) or not conditions:
            raise ContractError("invalid_input", t("Conditions screener requires at least one condition."))
        cleaned_conditions: list[dict[str, Any]] = []
        for cond in conditions:
            if not isinstance(cond, dict):
                raise ContractError("invalid_input", t("Each screener condition must be an object."))
            if "value" in cond and "rhs" not in cond and "lo" not in cond and "hi" not in cond:
                raise ContractError("invalid_input", t("Screener condition must use rhs or lo/hi instead of legacy value."))
            # Strictly validate every condition via condition_to_formula (checks op, rhs/lo/hi).
            condition_to_formula(cond)
            cleaned_conditions.append(dict(cond))
        compiled_formula = conditions_to_formula(cleaned_conditions)
        try:
            ast.parse(compiled_formula, mode="eval")
        except SyntaxError as exc:
            raise ContractError("invalid_input", t("Invalid screener condition formula: {msg}", msg=exc.msg or str(exc))) from exc
        spec["conditions"] = cleaned_conditions
        spec["formula"] = compiled_formula

    elif mode == "formula":
        formula = payload.get("formula")
        if not isinstance(formula, str) or not formula.strip():
            raise ContractError("invalid_input", t("Formula screener requires a non-empty formula."))
        try:
            ast.parse(formula.strip(), mode="eval")
        except SyntaxError as exc:
            raise ContractError("invalid_input", t("Invalid screener formula: {msg}", msg=exc.msg or str(exc))) from exc
        spec["formula"] = formula.strip()

    else:  # script (AST-only parse_script_header, zero execution)
        files = value.get("files") if isinstance(value.get("files"), dict) else {}
        if files:
            if len(files) != 1:
                raise ContractError("invalid_input", t("Community script screener must contain exactly one Python file."))
            rel_path, script_source = next(iter(files.items()))
            if not isinstance(rel_path, str) or Path(rel_path).suffix.lower() != ".py":
                raise ContractError("invalid_input", t("Community script screener file must have a .py extension."))
        else:
            script_source = payload.get("script")
        if not isinstance(script_source, str) or not script_source.strip() or "\x00" in script_source:
            raise ContractError("invalid_input", t("Script screen requires non-empty Python code"))
        # Pure AST header validation (zero execution).
        parse_script_header(script_source)
        spec["script"] = script_source

    saved = market.screens.save(workspace, None, None, spec)
    return {
        "status": "imported",
        "conflict": None,
        "importedName": saved["name"],
        "openTarget": {
            "module": "market",
            "panelType": "main",
            "objectId": f"screen:{saved['id']}",
        },
        "missingPackages": [],
        "notice": None,
    }
