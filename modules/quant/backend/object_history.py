"""Neutral representative-run selection & headline metric extraction via ``AdapterRegistry``.

Selection rule: published > starred > latest completed (no red/green Checks).
"""
from __future__ import annotations

from typing import Any

from .domain_registry import AdapterRegistry
from .run_flow import COMPLETED

ACCOUNT_FIELDS = (
    "totalPnL",
    "realizedPnL",
    "unrealizedPnL",
    "returnPct",
    "sharpe",
    "sortino",
    "maxDrawdown",
    "winRate",
    "profitFactor",
)


def metrics_of(run: dict[str, Any], registry: AdapterRegistry | None = None) -> dict[str, Any]:
    """Extract clean neutral headline numbers for a run (keeps legacy strategyReport fallback if present)."""
    if isinstance(run.get("strategyReport"), dict) and isinstance(run["strategyReport"].get("stats"), dict):
        return {k: v for k, v in run["strategyReport"]["stats"].items() if v is not None}

    if registry is not None and run.get("objectKind") and registry.has(run["objectKind"]):
        adapter = registry.get(run["objectKind"])
        found = adapter.representative_key_numbers(run)
        if found:
            return {k: v for k, v in found.items() if v is not None}

    stored = run.get("metrics") or {}
    if stored:
        return {k: v for k, v in stored.items() if v is not None}

    # Preserve settlement-currency winRate extraction if a unit nativeStatistics block is supplied.
    units = run.get("units") or []
    if units and isinstance(units[0], dict) and isinstance(units[0].get("nativeStatistics"), dict):
        native = units[0]["nativeStatistics"]
        accounts = native.get("accountPerformance") or []
        stats_pnls = native.get("stats_pnls") or {}
        out: dict[str, Any] = {}
        if len(accounts) == 1:
            ccy = accounts[0].get("currency")
            wr = (stats_pnls.get(ccy) or {}).get("Win Rate")
            if wr is not None:
                out["winRate"] = wr
        else:
            for acc in accounts:
                ccy = acc.get("currency")
                wr = (stats_pnls.get(ccy) or {}).get("Win Rate")
                if wr is not None:
                    out[f"{acc.get('account')}.{ccy}.winRate"] = wr
        return out
    return {}


def representative_run(
    runs: list[dict[str, Any]],
    *,
    published_run_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Pick the representative run for an object: published > starred > latest completed."""
    completed = [r for r in runs if not r.get("deleted") and r.get("state") == COMPLETED and r.get("runKind") != "notebook_backtest"]
    if not completed:
        return None
    published_ids = published_run_ids or set()
    completed.sort(key=lambda r: (r.get("createdAt", 0), r.get("number", 0)), reverse=True)
    for run in completed:
        if run["id"] in published_ids:
            return run
    for run in completed:
        if run.get("starred"):
            return run
    return completed[0]


def latest_run(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [r for r in runs if not r.get("deleted") and r.get("runKind") != "notebook_backtest"]
    if not valid:
        return None
    valid.sort(key=lambda r: (r.get("createdAt", 0), r.get("number", 0)), reverse=True)
    return valid[0]
