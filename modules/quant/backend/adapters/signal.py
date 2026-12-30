"""Signal Research ``DomainAdapter`` (Wave 2 B2b complete implementation).

Unifies former factor & tabular model lines under 4 explicit modes:
``"formula"`` | ``"multi_factor"`` | ``"tabular_ml"`` | ``"code"``.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
from pathlib import Path
from typing import Any

import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import mark, t

from ...native import capabilities as CAP
from ...native import formula as F
from ...native.fundamentals import (
    RAW_FIN_FIELD_PREFIX,
    raw_financial_aliases,
)
from ...native.signal_engine import (
    ALPHA158_NAMES,
    MIN_NAMES,
    factor_correlation_matrix,
)
from .. import public_pages, strategy_capabilities
from ..chart_layers import build_chart_layer
from ..data_freeze import normalize_symbol_list
from ..domain_registry import DomainAdapter
from ..market_inputs import table_rows
from ..object_params import project_parameters
from ..public_runs import compact_sections_bundle, project_run_part
from ..signal_runs import (
    _eligible,
    _load_freeze_panel,
    _model,
    _upstream,
    analyze_signal_lookahead,
    compute_signal,
    hydrate_and_validate_signal_rules,
    prepare_signal,
    publish_signal_run,
)
from ..signal_settings import ALGORITHMS, memory_bytes, resolve
from .signal_fields import signal_field_specs

SIGNAL_MODES: tuple[str, ...] = ("formula", "multi_factor", "tabular_ml", "code")
SIGNAL_OPERATORS_47: tuple[str, ...] = F.OPERATOR_NAMES
SIGNAL_FIELDS: tuple[str, ...] = (
    *F.PRICE_FIELDS.keys(),
    "$industry",
    "$size",
    "$shares",
    *F.FUNDAMENTAL_FIELDS.keys(),
)

DEFAULT_SIGNAL_CODE = '''"""TALYX Quant custom signal template."""
import talyx_quant as q

WINDOW = q.param("window", 20, min=2, max=250, step=1, label="Lookback window")


def compute(data):
    return data.close.pct_change(WINDOW)
'''

PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "signal_momentum_20d",
        "kind": "signal",
        "mode": "formula",
        "name": mark("20-Day Momentum"),
        "description": mark("Cross-sectional 20-bar price return ranked daily."),
        "formula": "CSRank($close / Ref($close, 20) - 1)",
    },
    {
        "id": "signal_reversal_5d",
        "kind": "signal",
        "mode": "formula",
        "name": mark("5-Day Short-Term Reversal"),
        "description": mark("Negative 5-bar return capturing short-horizon mean reversion."),
        "formula": "-CSRank($close / Ref($close, 5) - 1)",
    },
    {
        "id": "signal_lightgbm_alpha158",
        "kind": "signal",
        "mode": "tabular_ml",
        "name": mark("LightGBM Alpha158"),
        "description": mark("Rolling LightGBM cross-sectional ranker over the 157-column Alpha158 feature set."),
    },
)


def _check_formula_syntax(formula: str, *, raw_aliases: set[str] | None = None) -> dict[str, Any]:
    """Validate a signal formula against the canonical 47-operator parser (`native/formula.py`)."""
    text = (formula or "").strip()
    if not text:
        return {
            "valid": False,
            "errors": [{"kind": "syntax", "at": 0, "length": 0, "offset": 0, "message": t("Formula cannot be empty.")}],
            "operators": [],
            "fields": [],
        }
    known_fields = {fld: {} for fld in SIGNAL_FIELDS}
    for alias in raw_aliases or ():
        known_fields[f"{RAW_FIN_FIELD_PREFIX}{alias}"] = {}
    for match in re.finditer(r"\$lib\.[A-Za-z0-9_]+", text):
        known_fields[match.group(0)] = {}
    for match in re.finditer(r"\$derived\.[A-Za-z0-9_.-]+", text):
        known_fields[match.group(0)] = {}
    try:
        tree = F.parse(text, fields=known_fields)
    except F.FormulaError as error:
        err = error.to_dict()
        err["offset"] = err["at"]
        return {"valid": False, "errors": [err], "operators": [], "fields": []}

    ops_used = sorted({node.value for node in F._walk(tree) if node.kind == "call"})
    fields_used = F.leaves(tree)
    return {"valid": True, "errors": [], "operators": ops_used, "fields": fields_used}


class SignalAdapter(DomainAdapter):
    kind = "signal"
    modes = SIGNAL_MODES
    default_mode = "formula"
    default_name = "Signal"
    default_entry = "signal.py"

    def presets(self) -> list[dict[str, Any]]:
        return [dict(item) for item in PRESETS]

    def create_defaults(self, args: dict[str, Any], *, preset: dict[str, Any] | None = None) -> dict[str, Any]:
        mode = self.validate_mode(args.get("mode") or (preset.get("mode") if preset else None))
        formula = (
            args.get("formula")
            or (preset.get("formula") if preset else None)
            or ("CSRank($close / Ref($close, 20) - 1)" if mode == "formula" else None)
        )
        code = args.get("code") or DEFAULT_SIGNAL_CODE
        data_cfg = dict(args.get("data") or {"timeframe": "1d"})
        run_cfg = dict(args.get("run") or {})
        params_cfg = dict(args.get("params") or {})
        lib_inputs = dict(args.get("libraryInputs") or {})
        if args.get("fromVersion"):
            if mode == "multi_factor":
                upstream = list(params_cfg.get("inputs") or [])
                upstream.append({"versionId": args["fromVersion"]})
                params_cfg["inputs"] = upstream
            else:
                lib_inputs.setdefault("upstream", args["fromVersion"])
        settings = {
            "mode": mode,
            "formula": formula,
            "data": data_cfg,
            "params": params_cfg,
            "run": run_cfg,
            "libraryInputs": lib_inputs,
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
        if "heldOutFrom" in (out.get("data") or {}):
            raise ContractError("invalid_input", t("Global heldOutFrom has been removed; use ML rolling splits instead."))
        return resolve(out, effective_mode)

    def switch_mode(self, settings, mode):
        previous = settings["mode"]
        if previous == mode:
            return settings
        # Keep the single active parameter bag in place for existing objects.
        # Only an explicit change of mode creates an inactive draft.
        inactive = dict(settings.get("inactiveParams") or {})
        inactive[previous] = settings.get("params") or {}
        return {**settings, "mode": mode, "params": inactive.pop(mode, {}), "inactiveParams": inactive}

    def convert_to_code(self, obj: dict[str, Any]) -> dict[str, Any]:
        settings = obj["settings"]
        formula = settings.get("formula")
        if obj["mode"] != "formula" or not formula:
            raise ContractError("invalid_input", t("Only a signal formula can be converted to equivalent code."))
        try:
            generated = F.to_code(formula, name=obj["name"])
        except F.FormulaError as error:
            raise ContractError("invalid_input", str(error), {"formulaError": error.to_dict()}) from error
        return {"mode": "code", "files": {self.default_entry: generated}, "settings": self.switch_mode(settings, "code")}

    def seed_code_files(self, obj: dict[str, Any]) -> dict[str, str]:
        if obj["mode"] == "formula":
            return self.convert_to_code(obj)["files"]
        return {self.default_entry: DEFAULT_SIGNAL_CODE}

    def extract_refs(self, settings: dict[str, Any]) -> list[tuple[str, str]]:
        bindings = super().extract_refs(settings)
        for mode, params in self._factor_modes(settings):
            for idx, item in enumerate(params.get("inputs") or []):
                bindings.append((item["versionId"], f"{mode}:{idx}"))
        return bindings

    @staticmethod
    def _factor_modes(settings):
        for mode, params in {**settings.get("inactiveParams", {}), settings["mode"]: settings.get("params", {})}.items():
            if mode in ("multi_factor", "tabular_ml"):
                yield mode, params

    def rewrite_refs(self, settings, from_version_id, to_version_id):
        updated, changed = super().rewrite_refs(settings, from_version_id, to_version_id)
        for mode, params in self._factor_modes(settings):
            inputs = params.get("inputs") or []
            if not any(item["versionId"] == from_version_id for item in inputs):
                continue
            values = [{**{k: v for k, v in item.items() if k != "version"}, "versionId": to_version_id}
                      if item["versionId"] == from_version_id else item for item in inputs]
            new = {**params, "inputs": values}
            if mode == settings["mode"]:
                updated["params"] = new
            else:
                updated["inactiveParams"] = {**updated["inactiveParams"], mode: new}
            changed = True
        return updated, changed

    async def read_options(self, obj: dict[str, Any], services: Any) -> dict[str, Any]:
        mode = obj.get("mode") or self.default_mode
        effective = resolve(obj.get("settings") or {}, mode)
        params, errors = [], []
        if mode == "code" and obj.get("directory"):
            params, errors = project_parameters(obj["directory"], obj["entry"])
        timeframes = await strategy_capabilities.signal_timeframe_capabilities(obj, services)
        data_cfg = (obj.get("settings") or {}).get("data") or {}
        raw_specs = data_cfg.get("rawFinancials") or []
        derived_specs = data_cfg.get("derivedSeries") or []
        insts = await strategy_capabilities.resolve_object_instruments(obj, services, include_index_fallback=True)
        resolved_markets = list(dict.fromkeys(
            CAP.classify_instrument(item).market
            for item in insts
            if isinstance(item, dict)
        ))
        return {
            "kind": self.kind,
            "mode": mode,
            "modes": list(self.modes),
            "operators": list(SIGNAL_OPERATORS_47),
            "operatorSpecs": F.declared_operators(),
            "fields": list(SIGNAL_FIELDS),
            "fieldSpecs": signal_field_specs(raw_specs, derived_series=derived_specs, markets=resolved_markets or None),
            "markets": resolved_markets,
            "universeResolved": bool(resolved_markets),
            "alpha158Count": len(ALPHA158_NAMES),
            "returnClocks": ["close_to_close", "next_open_to_next_open"],
            "algorithms": list(ALGORITHMS),
            "effective": {"params": effective["params"], "run": effective["run"]},
            "minNames": MIN_NAMES,
            "timeframes": timeframes,
            "parameters": params,
            "codeErrors": errors,
        }

    async def validate_object(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any) -> dict[str, Any]:
        if mode == "formula":
            formula = args.get("formula")
            if formula is None and obj is not None:
                formula = (obj.get("settings") or {}).get("formula")
            if formula is None:
                raise ContractError("invalid_input", t("Provide formula or objectId to validate a signal formula."))
            data_cfg = (obj.get("settings") or {}).get("data") if obj else {}
            raw_specs = args.get("rawFinancials") if args.get("rawFinancials") is not None else (data_cfg or {}).get("rawFinancials")
            res = {"mode": "formula", **_check_formula_syntax(formula, raw_aliases=raw_financial_aliases(raw_specs))}
            # Capability pre-check against universe instruments if available
            insts = await strategy_capabilities.resolve_object_instruments(obj, services, include_index_fallback=True)
            caps = [CAP.classify_instrument(item) for item in insts if isinstance(item, dict)]
            if caps:
                res["warnings"] = CAP.check_formula_capabilities(formula, caps)
            return res

        if mode == "code":
            code = args.get("code")
            if code is None and obj is not None:
                entry = Path(obj["directory"]) / (obj.get("entry") or self.default_entry)
                code = entry.read_text(encoding="utf-8") if entry.is_file() else ""
            if code is None:
                raise ContractError("invalid_input", t("Provide code or objectId to validate code."))
            params, errors = project_parameters(obj["directory"] if obj and obj.get("directory") else None, self.default_entry, code)
            return {"mode": "code", "valid": not errors, "parameters": params, "errors": errors}

        if mode == "signal_inputs":
            # Pure read-only precheck: NEVER downloads remote bars or creates a new freeze!
            settings = dict((obj.get("settings") or {}) if obj is not None else {})
            obj_mode = (obj.get("mode") if obj is not None else None) or settings.get("mode") or "formula"
            settings = resolve(settings, obj_mode)
            run_cfg, params_cfg, data_cfg = settings["run"], settings["params"], settings["data"]
            issues: list[dict[str, Any]] = []
            return_clock, delay, holding = run_cfg["returnClock"], run_cfg["delay"], run_cfg["holding"]
            purge_gap = max(delay, int(return_clock == "next_open_to_next_open")) + holding - 1
            is_ml = obj_mode == "tabular_ml"
            ml_extras = getattr(services, "ml_extras", None)
            if is_ml and ml_extras is not None:
                pkg_issue = ml_extras.validation_issue_for_settings(settings, kind="signal", mode=obj_mode)
                if pkg_issue is not None:
                    issues.append(pkg_issue)
            min_required_bars = None
            if is_ml:
                if params_cfg.get("labelFormula"):
                    label = params_cfg["labelFormula"]
                    purge_gap = F.reach(F.parse(label, ahead=True), label)["ahead"] - 1
                gap = purge_gap
                min_required_bars = (params_cfg["trainBars"] + params_cfg["valBars"] + 1
                                     + gap * (2 if params_cfg["valBars"] else 1))
            freeze_id = settings.get("freezeId") or data_cfg.get("freezeId")
            manifest = services.freeze_store.get(freeze_id) if freeze_id else None
            has_local_freeze = manifest is not None
            budget = services.queue.budget
            estimate = None
            windows = []

            # Read-only Market coverage inspection (never downloads remote bars).
            coverage_summary: dict[str, Any] | None = None
            sym_list = normalize_symbol_list(data_cfg.get("symbols"))
            if sym_list:
                cov_rows = []
                try:
                    for first in range(0, len(sym_list), 25):
                        cov_req = {"symbols": sym_list[first:first + 25], "data": "bars",
                                   "limit": 500, "timeframe": data_cfg["timeframe"]}
                        while True:
                            page = await services.ctx.call("market.read_coverage", cov_req)
                            cov_rows.extend(table_rows(page))
                            if not page["nextCursor"]:
                                break
                            cov_req["cursor"] = page["nextCursor"]
                    covered_syms = sorted({str(r.get("symbol") or r.get("instrumentId") or "") for r in cov_rows if r.get("symbol") or r.get("instrumentId")})
                    starts = [str(r["start"]) for r in cov_rows if r.get("start")]
                    ends = [str(r["end"]) for r in cov_rows if r.get("end")]
                    coverage_summary = {
                        "requested": len(sym_list),
                        "covered": len(covered_syms),
                        "start": min(starts) if starts else None,
                        "end": max(ends) if ends else None,
                    }
                    if not cov_rows and not has_local_freeze:
                        issues.append({"field": "data", "message": t("Market has no local bar coverage for the selected symbols.")})
                except ContractError as error:
                    issues.append({"field": "data", "message": str(error)})

            # Local-freeze checks: rolling split feasibility + upstream factor collinearity.
            rolling_split_count: int | None = None
            bar_count: int | None = None
            collinear_pairs: list[dict[str, Any]] = []
            correlation_matrix: dict[str, Any] | None = None
            if manifest:
                meta = manifest["meta"]
                rows = meta["panelRows"] if "panelRows" in meta else sum(x["count"] for x in meta["partitions"])
                estimate = memory_bytes(settings, rows * len(meta["instruments"]))
                if estimate > budget:
                    issues.append({"field": "data", "message": t("This calculation exceeds the research memory budget.")})
            if obj_mode == "multi_factor" and not params_cfg["inputs"]:
                issues.append({"field": "inputs", "message": t("Select a signal version for each input.")})
            if manifest and estimate <= budget:
                panel = await asyncio.to_thread(_load_freeze_panel, services, str(freeze_id),
                                                 adjustment=data_cfg["adjustment"])
                bar_count = panel.shape[0]
                eligible = await asyncio.to_thread(_eligible, panel, run_cfg)
                upstream_factors = await asyncio.to_thread(_upstream, services, settings, panel)
                if is_ml:
                    try:
                        labels = await asyncio.to_thread(panel.forward_returns, holding=holding,
                                                         delay=delay, return_clock=return_clock)
                        model = await asyncio.to_thread(_model, panel, params_cfg, upstream_factors,
                                                       *labels, preflight=True)
                        windows = model["windows"]
                        rolling_split_count = sum(not w["skipped"] for w in windows)
                        if not rolling_split_count:
                            issues.append({"field": "trainBars", "message": windows[0]["skipped"]})
                    except ValueError as error:
                        rolling_split_count = 0
                        issues.append({"field": "trainBars", "message": str(error)})
                if not is_ml and "industry" in run_cfg["neutralize"] and panel.industry is None:
                    issues.append({"field": "neutralize", "message": t("Industry neutralization requires historical industry data.")})
                if not is_ml and "size" in run_cfg["neutralize"] and panel.shares is None:
                    issues.append({"field": "neutralize", "message": t("Size neutralization requires historical shares outstanding.")})
                if len(upstream_factors) >= 2:
                    correlation_matrix = await asyncio.to_thread(factor_correlation_matrix, upstream_factors, eligible)
                    names = correlation_matrix["names"]
                    mat = correlation_matrix["matrix"]
                    for i in range(len(names)):
                        for j in range(i + 1, len(names)):
                            val = mat[i][j]
                            if val is not None and math.isfinite(float(val)) and abs(float(val)) >= 0.85:
                                collinear_pairs.append({"left": names[i], "right": names[j], "correlation": float(val)})

            return {
                "mode": "signal_inputs",
                "valid": len(issues) == 0,
                "issues": issues,
                "frozen": has_local_freeze,
                "freezeId": freeze_id if has_local_freeze else None,
                "barCount": bar_count,
                "purgeGapBars": purge_gap,
                "minRequiredBars": min_required_bars,
                "rollingSplitCount": rolling_split_count,
                "coverage": coverage_summary,
                "correlationMatrix": correlation_matrix,
                "collinearPairs": collinear_pairs,
                "memoryBudgetBytes": budget,
                "estimatedBytes": estimate,
                "windows": windows[:10],
                "notice": None if has_local_freeze else t("Local freeze not found; call freeze_research_bars or start_run to materialize bars."),
            }

        return await super().validate_object(mode, args, obj, services)

    async def start_run(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any, call: Any) -> dict[str, Any]:
        if mode != "single":
            raise ContractError("invalid_input", t("Signal runs support mode='single'."))
        if obj is None:
            raise ContractError("not_found", t("Signal object was not found."))
        settings = resolve(obj["settings"], obj["mode"])
        obj = {**obj, "settings": settings}
        return await services.run_store.jobs.start(self, mode, args, obj, services, call)

    prepare = staticmethod(prepare_signal)
    compute = staticmethod(compute_signal)

    async def prepare_evaluation(
        self,
        run: dict[str, Any],
        args: dict[str, Any],
        services: Any,
        *,
        analysis: str | None = None,
    ) -> dict[str, Any]:
        """Hot-hydrate missing ST/limits/funding rule extras in memory (free/cache only) and block true absence."""
        del analysis
        out = dict(args or {})
        freeze_id = run.get("freezeId")
        if not freeze_id:
            return out
        raw_settings = run.get("settings") or {}
        mode = raw_settings.get("mode") or self.default_mode
        resolved = resolve(raw_settings, mode)
        cache_only = bool(out.get("cacheOnly") or (resolved.get("data") or {}).get("cacheOnly"))
        hydrated = await hydrate_and_validate_signal_rules(
            str(freeze_id),
            resolved["run"],
            services,
            cache_only=cache_only,
            existing_overrides=out.get("hydratedSignalExtras"),
        )
        if hydrated:
            out["hydratedSignalExtras"] = hydrated
        return out

    async def analyze(self, kind, args, run, services):
        if kind == "lookahead":
            return await analyze_signal_lookahead(run, services, None, args=args)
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
        if part == "lookahead":
            badge = run.get("lookaheadBadge")
            return {"runId": run["id"], "part": "lookahead", "data": badge if badge is not None else {"computed": False}}

        sections = run.get("sections") or {}
        if not sections:
            sec_path = services.run_store.run_dir(run["id"]) / "sections.json"
            if sec_path.is_file():
                sections = json.loads(sec_path.read_text(encoding="utf-8"))

        async def _daily_records() -> list[dict[str, Any]]:
            daily_path = services.run_store.run_dir(run["id"]) / "tables" / "daily.parquet"
            if not daily_path.is_file():
                return []
            frame = await asyncio.to_thread(pd.read_parquet, daily_path)
            return public_pages.dataframe_records(frame)

        if part == "work":
            work_doc = {
                "metrics": run.get("metrics") or {},
                "warnings": list(run.get("warnings") or []),
                "symbols": run.get("symbols"),
                "tabs": list(sections.keys()),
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
            daily = await _daily_records() if uncompacted else []
            full_resp = {
                "runId": run["id"],
                "part": "results",
                "data": {
                    "sections": sections,
                    "metrics": run.get("metrics") or {},
                    "warnings": list(run.get("warnings") or []),
                    "lookaheadBadge": run.get("lookaheadBadge"),
                    **({"work": {"metrics": run.get("metrics") or {}, "warnings": list(run.get("warnings") or []), "symbols": run.get("symbols"), "daily": daily}} if uncompacted else {}),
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
                        "warnings": list(run.get("warnings") or []),
                        "lookaheadBadge": run.get("lookaheadBadge"),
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
        allowed = {"crossSection", "values", "windows", "daily", "log"}
        if table not in allowed:
            raise ContractError("invalid_input", t("Table '{table}' is not available for signal runs.", table=table))
        return await public_pages.run_table(services, run, table, args)

    async def build_chart_layer(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        return await build_chart_layer(run, args, services)

    async def publish_from_run(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        return await publish_signal_run(run, args, services)

    def representative_key_numbers(self, run: dict[str, Any]) -> dict[str, Any]:
        """Neutral unified Signal Research headline numbers (`Rank IC`, `ICIR`, `Long-short net` / `Top group net`, `Turnover`)."""
        metrics = run.get("metrics") or {}
        keys = ("rankIc", "icir", "longShortNet", "turnover")
        if metrics.get("effectivePortfolioMode") == "long_only":
            keys = ("rankIc", "icir", "topGroupNet", "excessReturn", "longShortNet", "turnover", "effectivePortfolioMode")
        return {k: metrics.get(k) for k in keys if k in metrics}
