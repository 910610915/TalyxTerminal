"""Portfolio Allocation ``DomainAdapter`` (Wave 2 B2b complete skfolio 1.15.15 implementation).

Modes: ``"standard"`` | ``"code"``.
"""
from __future__ import annotations

import ast
import asyncio
import math
from pathlib import Path
from typing import Any

import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import mark, t

from ...native import allocation_options as O
from .. import ai_views, public_pages
from .. import allocation_prep as P
from ..allocation_runs import (
    allocation_pool,
    analyze_allocation_lookahead,
    compute_allocation,
    compute_cost_sensitivity,
    compute_shock_preview,
    prepare_allocation,
    publish_allocation_run,
    sweep_axes,
)
from ..domain_registry import DomainAdapter
from ..object_params import project_parameters
from ..public_runs import compact_sections_bundle, project_run_part

ALLOCATION_MODES: tuple[str, ...] = ("standard", "code")

# Exact 14-method capabilities matrix from single source of truth (allocation_options.py / C9).
METHOD_CAPABILITIES: dict[str, dict[str, Any]] = P.capabilities()

DEFAULT_ALLOCATION_CODE = '''"""TALYX Quant custom portfolio weights function."""
import pandas as pd


def weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None) -> pd.Series:
    inv_vol = 1.0 / returns_window.std().replace(0.0, float("nan"))
    inv_vol = inv_vol.fillna(0.0)
    total = float(inv_vol.sum())
    return ctx.available_budget * inv_vol / total
'''

PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "allocation_equal_risk",
        "kind": "allocation",
        "mode": "standard",
        "name": mark("Risk Parity Core"),
        "description": mark("Balanced risk contribution across equities, bonds, and commodities."),
        "params": {"objective": "risk_parity", "covariance": "ledoit_wolf"},
    },
    {
        "id": "allocation_hrp",
        "kind": "allocation",
        "mode": "standard",
        "name": mark("Hierarchical Risk Parity"),
        "description": mark("Clustered inverse-variance weights robust to covariance estimation noise."),
        "params": {"objective": "hrp", "covariance": "ledoit_wolf"},
    },
)


def validate_allocation_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate allocation params against the 14-method capability matrix (field-level ``invalid_input`` rejection)."""
    return P.validate_allocation_settings(params)


class AllocationAdapter(DomainAdapter):
    kind = "allocation"
    modes = ALLOCATION_MODES
    default_mode = "standard"
    default_name = "Allocation"
    default_entry = "allocation.py"

    def presets(self) -> list[dict[str, Any]]:
        return [dict(item) for item in PRESETS]

    def create_defaults(self, args: dict[str, Any], *, preset: dict[str, Any] | None = None) -> dict[str, Any]:
        mode = self.validate_mode(args.get("mode") or (preset.get("mode") if preset else None))
        code = args.get("code") or DEFAULT_ALLOCATION_CODE
        preset_params = dict((preset or {}).get("params") or {})
        params_cfg = {**preset_params, **dict(args.get("params") or {})}
        if args.get("fromVersion"):
            pool = list(params_cfg.get("pool") or [])
            pool.append({"versionId": args["fromVersion"], "group": "Strategies"})
            params_cfg["pool"] = pool
        inherited_data = dict(args.get("_fromVersionData") or {})
        user_data = dict(args.get("data") or {})
        alloc_data: dict[str, Any] = {"timeframe": "1d"}
        for key in ("since", "start", "until", "end"):
            if inherited_data.get(key) and key not in user_data:
                alloc_data[key] = inherited_data[key]
        alloc_data.update(user_data)
        settings = {
            "mode": mode,
            "data": alloc_data,
            "params": params_cfg,
            "run": dict(args.get("run") or {}),
            "libraryInputs": dict(args.get("libraryInputs") or {}),
        }
        files = {self.default_entry: code} if mode == "code" else {}
        return {
            "mode": mode,
            "entry": self.default_entry,
            "settings": self.validate_settings(settings, mode=mode),
            "files": files,
        }

    def validate_settings(self, settings: dict[str, Any], *, mode: str | None = None) -> dict[str, Any]:
        out = dict(settings)
        effective_mode = self.validate_mode(mode or out.get("mode"))
        out["mode"] = effective_mode
        data_cfg = out.get("data")
        if isinstance(data_cfg, dict):
            if "heldOutFrom" in data_cfg or "heldOut" in data_cfg:
                raise ContractError("invalid_input", t("Global heldOutFrom has been removed."))
            if data_cfg.get("timeframe", "1d") != "1d":
                raise ContractError("invalid_input", t("Allocation requires daily observations."))
            if "adjustment" in data_cfg:
                out["data"] = {k: v for k, v in data_cfg.items() if k != "adjustment"}
        out["params"] = P.validate_allocation_settings(out.get("params") or {}, code=effective_mode == "code")
        return out

    def switch_mode(self, settings, mode):
        if settings["mode"] == mode:
            return settings
        inactive = dict(settings.get("inactiveParams") or {})
        shared = {k: v for k, v in settings["params"].items() if k in P.SHARED}
        inactive[settings["mode"]] = {k: v for k, v in settings["params"].items() if k not in P.SHARED}
        return {**settings, "mode": mode, "params": {**inactive.pop(mode, {}), **shared}, "inactiveParams": inactive}

    def seed_code_files(self, obj: dict[str, Any]) -> dict[str, str]:
        return {self.default_entry: DEFAULT_ALLOCATION_CODE}

    def sweep_params(self, params, values):
        from ..allocation_runs import group_caps

        return {**params, **group_caps(params, values)}

    def extract_refs(self, settings: dict[str, Any]) -> list[tuple[str, str]]:
        bindings = super().extract_refs(settings)
        pool = (settings.get("params") or {}).get("pool") or []
        for idx, row in enumerate(pool):
            if isinstance(row, dict) and row.get("versionId"):
                bindings.append((str(row["versionId"]), f"pool:{idx}"))
        return bindings

    def rewrite_refs(self, settings: dict[str, Any], from_version_id: str, to_version_id: str) -> tuple[dict[str, Any], bool]:
        updated, changed = super().rewrite_refs(settings, from_version_id, to_version_id)
        params = updated.get("params") or {}
        pool = params.get("pool")
        if isinstance(pool, list):
            new_pool = []
            pool_changed = False
            for row in pool:
                if isinstance(row, dict) and row.get("versionId") == from_version_id:
                    new_pool.append({**row, "versionId": to_version_id})
                    pool_changed = True
                else:
                    new_pool.append(row)
            if pool_changed:
                updated = {**updated, "params": {**params, "pool": new_pool}}
                changed = True
        return updated, changed

    async def read_options(self, obj: dict[str, Any], services: Any) -> dict[str, Any]:
        from ...native import capabilities as CAP
        from ...native.allocation_holdings import is_perpetual_instrument
        from .. import strategy_capabilities

        mode = obj.get("mode") or self.default_mode
        params, errors = [], []
        if mode == "code" and obj.get("directory"):
            params, errors = project_parameters(obj["directory"], obj["entry"])
        settings = obj.get("settings") or {}
        data_cfg = settings.get("data") or {}
        pool_rows = allocation_pool(settings)
        insts = await strategy_capabilities.resolve_object_instruments(obj, services, include_index_fallback=True)
        non_strategy_pool = [
            row for row in pool_rows
            if isinstance(row, dict)
            and not row.get("versionId")
            and not row.get("strategyObjectId")
            and row.get("kind") not in ("strategy_returns", "workspace_strategy")
            and (row.get("group") or "") != "Strategies"
        ]
        seen_keys: set[str] = set()
        all_market_items: list[dict[str, Any]] = []
        for item in insts:
            if not isinstance(item, dict):
                continue
            all_market_items.append(item)
            for k in (item.get("instrumentId"), item.get("column"), item.get("symbol"), item.get("displaySymbol")):
                if k:
                    seen_keys.add(str(k).upper())
        for row in non_strategy_pool:
            keys = [str(k).upper() for k in (row.get("instrumentId"), row.get("ticker"), row.get("symbol")) if k]
            if any(k in seen_keys for k in keys):
                continue
            seen_keys.update(keys)
            all_market_items.append({**row, "symbol": row.get("symbol") or row.get("ticker") or ""})

        markets = list(dict.fromkeys(
            CAP.classify_instrument(item).market
            for item in all_market_items
        ))
        is_code_universe = data_cfg.get("universe") == "code"
        has_dynamic = bool(
            data_cfg.get("list")
            or data_cfg.get("listId")
            or data_cfg.get("index")
            or is_code_universe
        )
        has_perpetuals = any(
            is_perpetual_instrument(
                str(item.get("symbol") or item.get("displaySymbol") or item.get("ticker") or ""),
                item,
            )
            for item in all_market_items
        )
        universe_resolved = bool(
            (all_market_items and (not has_dynamic or bool(insts)))
            or (pool_rows and not has_dynamic)
        )
        if all_market_items:
            has_borrow_eligible = any(
                not is_perpetual_instrument(
                    str(item.get("symbol") or item.get("displaySymbol") or item.get("ticker") or ""),
                    item,
                )
                for item in all_market_items
            )
        elif universe_resolved:
            has_borrow_eligible = False
        else:
            has_borrow_eligible = True
        return {
            "kind": self.kind,
            "mode": mode,
            "modes": list(self.modes),
            "capabilities": METHOD_CAPABILITIES,
            "defaults": P.DEFAULTS,
            "primaryObjectives": list(O.PRIMARY_OBJECTIVES),
            "advancedObjectives": list(O.ADVANCED_OBJECTIVES),
            "covariances": list(O.COVARIANCES.keys()),
            "frequencies": ["daily", "weekly", "monthly", "quarterly", "yearly"],
            "markets": markets,
            "universeResolved": universe_resolved,
            "hasPerpetuals": has_perpetuals,
            "hasBorrowEligible": has_borrow_eligible,
            "parameters": params,
            "codeErrors": errors,
        }

    async def validate_object(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any) -> dict[str, Any]:
        if mode == "code":
            code = args.get("code")
            if code is None and obj is not None:
                entry = Path(obj["directory"]) / (obj.get("entry") or self.default_entry)
                code = entry.read_text(encoding="utf-8") if entry.is_file() else ""
            if code is None:
                raise ContractError("invalid_input", t("Provide code or objectId to validate code."))
            params, errors = project_parameters(obj["directory"] if obj and obj.get("directory") else None, self.default_entry, code)
            if not errors and not any(isinstance(node, ast.FunctionDef) and node.name == "weights"
                                      for node in ast.parse(code).body):
                errors.append({"file": self.default_entry, "line": 1, "message": t(
                    "Define weights(returns_window, prev_weights, ctx=None) in the allocation entry.")})
            return {"mode": "code", "valid": not errors, "parameters": params, "errors": errors}
        if mode == "sweep":
            if obj is None:
                raise ContractError("invalid_input", t("Choose an allocation object for the sweep."))
            _, values = sweep_axes(args.get("axes") or [], obj["settings"], allocation_pool(obj["settings"]),
                                   obj.get("directory"), obj.get("entry"))
            return {"mode": "sweep", "valid": True, "combinations": math.prod(map(len, values))}
        return await super().validate_object(mode, args, obj, services)

    async def start_run(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any, call: Any) -> dict[str, Any]:
        if obj is None:
            raise ContractError("not_found", t("Allocation object was not found."))
        if mode not in ("single", "sweep"):
            raise ContractError("invalid_input", t("Allocation supports mode='single' or mode='sweep'."))
        return await services.run_store.jobs.start(self, mode, args, obj, services, call)

    prepare = staticmethod(prepare_allocation)
    compute = staticmethod(compute_allocation)

    async def analyze(self, kind, args, run, services):
        if kind == "lookahead":
            return await analyze_allocation_lookahead(run, services, None)
        return await super().analyze(kind, args, run, services)

    async def read_run_part(
        self,
        part: str,
        args: dict[str, Any],
        run: dict[str, Any],
        services: Any,
        *,
        uncompacted: bool = False,
    ) -> dict[str, Any]:
        if part == "shock_preview":
            if args.get("shockTarget") is None or args.get("shockPct") is None:
                raise ContractError("invalid_input", t("shockTarget and shockPct are required for shock_preview."))
            pct = float(args["shockPct"])
            if not math.isfinite(pct):
                raise ContractError("invalid_input", t("shockPct must be a finite number."))
            scenario = compute_shock_preview(run, services, str(args["shockTarget"]), pct)
            return {"runId": run["id"], "part": "shock_preview", "scenario": scenario}

        if part == "cost_sensitivity":
            cases = compute_cost_sensitivity(run, services, args.get("costMultiples"))
            return {"runId": run["id"], "part": "cost_sensitivity", "cases": cases}

        if part == "lookahead":
            badge = run.get("lookaheadBadge")
            return {"runId": run["id"], "part": "lookahead", "data": badge if badge is not None else {"computed": False}}

        sections = run.get("sections") or {}

        async def _daily_records() -> list[dict[str, Any]]:
            daily_path = Path(run["directory"]) / "tables" / "daily.parquet"
            if not daily_path.is_file():
                return []
            frame = await asyncio.to_thread(pd.read_parquet, daily_path)
            return public_pages.dataframe_records(frame)

        if part == "sweep" and "sweep" in sections:
            sweep_doc = sections["sweep"]
            full_resp = {"runId": run["id"], "part": "sweep", "data": sweep_doc}

            def _compact_alloc_sweep() -> dict[str, Any]:
                cells = sweep_doc.get("cells") or []
                base_doc = {k: v for k, v in sweep_doc.items() if k != "cells"}
                kept = ai_views.fit(
                    cells,
                    lambda subset: {
                        "runId": run["id"],
                        "part": "sweep",
                        "compact": True,
                        "data": {**base_doc, "cells": subset, "cellsTotal": len(cells), "cellsTruncated": True},
                    },
                    budget=ai_views.BUDGET,
                )
                return {
                    "runId": run["id"],
                    "part": "sweep",
                    "compact": True,
                    "data": {**base_doc, "cells": kept, "cellsTotal": len(cells), "cellsTruncated": len(kept) < len(cells)},
                }

            return await project_run_part(
                full_resp,
                args,
                services,
                file_name="sweep.json",
                uncompacted=uncompacted,
                compact_builder=_compact_alloc_sweep,
            )

        if part == "work":
            work_doc = {
                "metrics": run.get("metrics") or {},
                "currentWeights": run.get("currentWeights"),
                "warnings": list(run.get("warnings") or []),
                "symbols": run.get("symbols"),
                "daily": await _daily_records(),
            }
            return await project_run_part(
                {"runId": run["id"], "part": "work", "data": work_doc},
                args,
                services,
                file_name="work.json",
                uncompacted=uncompacted,
            )

        if part == "results":
            daily_records = await _daily_records()
            work_doc = {
                "metrics": run.get("metrics") or {},
                "currentWeights": run.get("currentWeights"),
                "warnings": list(run.get("warnings") or []),
                "symbols": run.get("symbols"),
                "daily": daily_records,
            }
            full_resp = {
                "runId": run["id"],
                "part": "results",
                "data": {
                    "sections": sections,
                    "inputSettings": run["settings"],
                    "work": work_doc,
                    "metrics": run.get("metrics") or {},
                    "currentWeights": run.get("currentWeights"),
                    "scenarios": list(run.get("scenarios") or []),
                    "lookaheadBadge": run.get("lookaheadBadge"),
                },
            }
            return await project_run_part(
                full_resp,
                args,
                services,
                file_name="results.json",
                uncompacted=uncompacted,
                compact_builder=lambda: compact_sections_bundle(
                    {
                        "metrics": run.get("metrics") or {},
                        "currentWeights": run.get("currentWeights"),
                        "scenarios": list(run.get("scenarios") or []),
                        "lookaheadBadge": run.get("lookaheadBadge"),
                        "dailyCount": len(daily_records),
                    },
                    sections,
                    envelope={"runId": run["id"], "part": "results"},
                ),
            )

        if part in sections:
            return await project_run_part(
                {"runId": run["id"], "part": part, "data": sections[part]},
                args,
                services,
                file_name=f"{part}.json",
                uncompacted=uncompacted,
            )
        return await super().read_run_part(part, args, run, services)

    async def read_run_table(self, table: str, args: dict[str, Any], run: dict[str, Any], services: Any) -> dict[str, Any]:
        allowed = {"periods", "daily", "cells", "log"}
        if table not in allowed:
            raise ContractError("invalid_input", t("Table '{table}' is not available for allocation runs.", table=table))
        return await public_pages.run_table(services, run, table, args)

    async def save_shock(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        if args.get("shockTarget") is None or args.get("shockPct") is None:
            raise ContractError("invalid_input", t("shockTarget and shockPct are required for save_shock."))
        pct = float(args["shockPct"])
        if not math.isfinite(pct):
            raise ContractError("invalid_input", t("shockPct must be a finite number."))
        scenario = compute_shock_preview(run, services, str(args["shockTarget"]), pct)
        scenarios = list(run.get("scenarios") or [])
        scenarios.append(scenario)
        sections = dict(run.get("sections") or {})
        risk_sec = dict(sections.get("risk") or {})
        risk_sec["scenarios"] = scenarios
        sections["risk"] = risk_sec
        updated = services.run_store.update(run["id"], scenarios=scenarios, sections=sections)
        return {"runId": updated["id"], "op": "save_shock", "scenario": scenario, "scenarios": scenarios}

    async def publish_from_run(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        return await publish_allocation_run(run, args, services)

    def representative_key_numbers(self, run: dict[str, Any]) -> dict[str, Any]:
        metrics = run.get("metrics") or {}
        keys = ("cagr", "vol", "sharpe", "maxDrawdown", "turnover")
        return {k: metrics.get(k) for k in keys if k in metrics}
