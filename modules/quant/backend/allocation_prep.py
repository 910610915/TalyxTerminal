"""Allocation settings preparation & validation (exact 42-field closure, zero legacy dropped fields)."""
from __future__ import annotations

import math
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import allocation_options as O
from ..native.allocation_limits import (
    DEFAULTS,
    LIMITS,
    SHARED,
    SettingsError,
    group_costs,
    resolve,
    validate_settings,
)
from ..native.allocation_prices import money as money
from .object_params import read_parameters
from .project_paths import MODULE

STANDARD = MODULE / "native" / "allocation_standard.py"
GROUP_BY_CLASS = {"equity": "Stocks", "fund": "Funds", "crypto": "Crypto", "commodity": "Commodities", "fx": "Currencies", "index": "Indices"}
DERIVED = {"benchmarkColumns", "benchmarkLabel", "benchmarkUnavailable", "fxColumns", "covAnnual", "annualization"}


def standard_declarations() -> dict[str, Any]:
    return read_parameters(STANDARD.read_text(encoding="utf-8"), "allocation_standard.py")


def capabilities() -> dict[str, dict[str, Any]]:
    return O.SPEC["methods"]


def validate_allocation_settings(params, *, code=False, expand=False):
    """Keep user inputs apart from frozen identities, model diagnostics and FX mappings."""
    raw = {k: v for k, v in params.items() if k not in DERIVED and v is not None}
    if not isinstance(raw.get("benchmark", ""), str):
        raise ContractError("invalid_input", t("Benchmark: name a Market symbol, such as SPY"))
    if "benchmark" in raw and raw["benchmark"]:
        benchmark_parts(raw["benchmark"])
    if code:
        raw = {k: v for k, v in raw.items() if k in SHARED | LIMITS or k not in DEFAULTS}
    else:
        unknown = set(raw) - DEFAULTS.keys()
        if unknown:
            raise ContractError("invalid_input", t("Unknown setting {key}.", key=sorted(unknown)[0]))
    try:
        if expand:
            return resolve(raw, code=code)
        checked = validate_settings(raw)
        if code:
            checked.pop("objective")
        return checked
    except SettingsError as error:
        raise ContractError("invalid_input", str(error), {"fields": error.fields}) from error


def values_of(store, obj, changes=None):
    settings = obj["settings"]
    return validate_allocation_settings({**settings["params"], **(changes or {})},
                                        code=settings["mode"] == "code", expand=True)


def resolved_benchmark(params: dict[str, Any]) -> dict[str, Any]:
    raw = (params.get("benchmark") or "").strip()
    if raw:
        return {"mode": "symbols", "label": raw, "text": raw, "parts": benchmark_parts(raw), "auto": False}
    return {"mode": "equal", "label": t("Equal weight"), "text": "", "parts": [], "auto": True}


def benchmark_parts(text: str) -> list[tuple[str, float]]:
    parts: list[tuple[str, float | None]] = []
    for piece in (text or "").split(","):
        words = piece.split()
        if not words:
            continue
        if len(words) > 2 or (len(words) == 2 and not words[1].endswith("%")):
            raise ContractError(
                "invalid_input",
                t("Benchmark: write each symbol with its weight, such as SPY 60%, not {strip}", strip=piece.strip()),
                {"fields": ["benchmark"]},
            )
        try:
            weight = float(words[1][:-1]) if len(words) == 2 else None
        except ValueError:
            raise ContractError("invalid_input", t("Benchmark: {words} is not a percent", words=words[1]), {"fields": ["benchmark"]}) from None
        if (weight is not None and (not math.isfinite(weight) or weight <= 0)) or any(sym == words[0] for sym, _ in parts):
            raise ContractError("invalid_input", t("Benchmark weights must be positive and symbols unique."))
        parts.append((words[0], weight))
    if not parts:
        raise ContractError("invalid_input", t("Benchmark: name a Market symbol, such as SPY"), {"fields": ["benchmark"]})
    if len(parts) == 1 and parts[0][1] is None:
        return [(parts[0][0], 100.0)]
    if any(w is None for _, w in parts) or abs(sum(float(w) for _, w in parts if w is not None) - 100.0) > 1e-6:
        raise ContractError("invalid_input", t("Benchmark: the weights add up to 100%, such as SPY 60%, IEF 40%"), {"fields": ["benchmark"]})
    return [(sym, float(w)) for sym, w in parts if w is not None]


def pool_of(obj: dict[str, Any], params: dict[str, Any], columns: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Build pool rows: Market symbols + immutable ``strategy_returns`` snapshots via ``versionId`` + workspace strategies via ``strategyObjectId``."""
    given_by_ticker = {
        row.get("ticker"): row
        for row in params.get("pool") or []
        if isinstance(row, dict) and not row.get("versionId") and not row.get("strategyObjectId") and not row.get("instrumentId")
    }
    given_by_id = {
        row.get("instrumentId"): row
        for row in params.get("pool") or []
        if isinstance(row, dict) and not row.get("versionId") and not row.get("strategyObjectId") and row.get("instrumentId")
    }
    rows: list[dict[str, Any]] = []
    seen_market: set[str] = set()
    for item in ((obj.get("settings") or {}).get("data") or {}).get("symbols") or []:
        if isinstance(item, str):
            ticker = (columns or {}).get(item) or item
            row = given_by_id.get(item) or given_by_ticker.get(ticker) or given_by_ticker.get(item) or {}
            rows.append({
                "ticker": ticker,
                "name": row.get("name") or ticker,
                "instrumentId": item,
                "group": row.get("group") or "",
                "currency": row.get("currency") or "",
                "from": row.get("from", ""),
            })
            seen_market.add(item)
            seen_market.add(ticker)
            continue
        if not isinstance(item, dict):
            continue
        instrument = item.get("instrument") if isinstance(item.get("instrument"), dict) else item
        iid = instrument.get("instrumentId")
        ticker = (columns or {}).get(iid) or instrument.get("displaySymbol") or instrument.get("symbol") or iid
        if not ticker:
            continue
        row = (
            (given_by_id.get(iid) if iid else None)
            or given_by_ticker.get(ticker)
            or given_by_ticker.get(instrument.get("displaySymbol"))
            or given_by_ticker.get(instrument.get("symbol"))
            or {}
        )
        rows.append({
            "ticker": ticker,
            "name": instrument.get("name") or ticker,
            "instrumentId": iid,
            "group": row.get("group") or GROUP_BY_CLASS.get(instrument.get("assetClass"), "Other"),
            "currency": row.get("currency") or instrument.get("currency") or instrument.get("quote") or "",
            "from": row.get("from", ""),
        })
        if iid:
            seen_market.add(str(iid))
        seen_market.add(str(ticker))
    # Also retain any explicit Market rows stored directly in params.pool that weren't in data.symbols.
    for row in params.get("pool") or []:
        if not isinstance(row, dict) or row.get("versionId") or row.get("strategyObjectId"):
            continue
        iid = row.get("instrumentId")
        ticker = row.get("ticker") or row.get("symbol") or iid
        if not ticker:
            continue
        if (iid and str(iid) in seen_market) or (not iid and str(ticker) in seen_market):
            continue
        rows.append({
            "ticker": str(ticker),
            "name": row.get("name") or str(ticker),
            "instrumentId": iid,
            "group": row.get("group") or "",
            "currency": row.get("currency") or "",
            "from": row.get("from", ""),
        })
        if iid:
            seen_market.add(str(iid))
        seen_market.add(str(ticker))
    # Immutable snapshot strategy_returns versions referenced via versionId (single-track!).
    for row in params.get("pool") or []:
        if isinstance(row, dict) and row.get("versionId"):
            ticker = row.get("ticker") or row.get("name") or row["versionId"]
            rows.append({
                "ticker": str(ticker),
                "name": row.get("name") or str(ticker),
                "kind": "strategy_returns",
                "versionId": str(row["versionId"]),
                "group": row.get("group") or "Strategies",
                "currency": row.get("currency") or "",
                "from": row.get("from", ""),
            })
    # Workspace strategy objects referenced via strategyObjectId (resolved at prepare to latest completed single run).
    for row in params.get("pool") or []:
        if isinstance(row, dict) and row.get("strategyObjectId") and not row.get("versionId"):
            soid = str(row["strategyObjectId"])
            ticker = row.get("ticker") or row.get("name") or soid
            entry: dict[str, Any] = {
                "ticker": str(ticker),
                "name": row.get("name") or str(ticker),
                "kind": "workspace_strategy",
                "strategyObjectId": soid,
                "group": row.get("group") or "Strategies",
                "currency": row.get("currency") or "",
                "from": row.get("from", ""),
            }
            if row.get("resolvedRunId"):
                entry["resolvedRunId"] = str(row["resolvedRunId"])
            rows.append(entry)
    return rows


def costs_of(params, pool):
    return group_costs(validate_allocation_settings({"costs": params.get("costs", [])}), pool)
