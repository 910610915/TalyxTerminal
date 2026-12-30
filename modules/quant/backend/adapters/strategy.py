"""Thin Strategy ``DomainAdapter`` with ZERO top-level ``strategy_engine`` imports.

Main-process isolation invariant (v0.4.0):
- Quant's main process NEVER imports ``_talyx_quant_engine`` or ``strategy_compute``.
- Heavy compute/analyze work lazily imports ``strategy_compute`` exclusively inside ``engine_worker.py`` subprocesses.
"""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ...native.strategy_presets import (
    DEFAULT_PRESET_ID,
    STRATEGY_MA_CROSS,
    default_since_2y,
    preset_list,
)
from ...native.strategy_presets import preset_by_id as _native_preset_by_id
from .. import public_pages, strategy_capabilities, strategy_read, strategy_settings
from ..chart_layers import build_chart_layer
from ..data_freeze import universe_request, validate_real_tick_coverage
from ..domain_registry import DomainAdapter
from ..object_params import check_project_inputs, project_parameters
from ..public_runs import build_run_summary_card
from ..run_flow import COMPLETED
from ..snapshot_import import resolve_import_path, run_staging_dir
from ..strategy_chart_layer import build_chart_viewport_slice

SECTION_IDS = strategy_read.SECTION_IDS
ALLOWED_TABLES = strategy_read.ALLOWED_TABLES
STRATEGY_FREEZE_EXTRAS = ["corporate_actions", "limits", "funding", "industry"]
VALID_STRATEGY_HANDLERS = frozenset({"on_bars", "on_bar", "on_tick", "on_trade", "on_aggregated_bar", "on_timer"})


def _safe_unlink_staging(path: Path, staging_root: Path) -> None:
    """Recheck the run boundary before removing a validated staging file."""
    target = path.resolve()
    if target.is_relative_to(staging_root) and target != staging_root:
        path.unlink(missing_ok=True)


def _register_verify_freeze_ref(services: Any, run: dict[str, Any], freeze_id: str | None) -> None:
    fstore = getattr(services, "freeze_store", None)
    if fstore is not None and run.get("id") and freeze_id and fstore.get(freeze_id) is not None:
        fstore.add_ref(freeze_id, "run", run["id"], run.get("workspaceId"))


class StrategyAdapter(DomainAdapter):
    kind = "strategy"
    modes = ()
    default_mode = None
    default_name = "Strategy"
    default_entry = "strategy.py"

    def presets(self) -> list[dict[str, Any]]:
        return preset_list()

    def create_defaults(self, args: dict[str, Any], *, preset: dict[str, Any] | None = None) -> dict[str, Any]:
        from_ver = args.get("fromVersion")
        from_kind = args.get("_fromVersionKind")
        inherited_data = dict(args.get("_fromVersionData") or {})
        default_from_preset = (
            "strategy_allocation_rebalance"
            if from_ver and from_kind == "allocation"
            else ("strategy_signal_long_only" if from_ver else DEFAULT_PRESET_ID)
        )
        chosen_preset = (
            _native_preset_by_id(preset["id"])
            if preset and preset.get("id")
            else (_native_preset_by_id(default_from_preset) if not args.get("code") else None)
        )
        base_code = chosen_preset["code"] if chosen_preset else STRATEGY_MA_CROSS
        code = args.get("code") or base_code

        user_data = dict(args.get("data") or {})
        universe_keys = ("symbols", "list", "listId", "index", "freezeId", "universe")
        has_user_universe = any(user_data.get(k) for k in universe_keys)
        has_inherited_universe = any(inherited_data.get(k) for k in universe_keys)
        preset_data = dict(chosen_preset.get("data") or {}) if chosen_preset else {}
        if has_user_universe or has_inherited_universe:
            for k in universe_keys:
                preset_data.pop(k, None)
        if has_user_universe:
            for k in universe_keys:
                inherited_data.pop(k, None)
        data_cfg: dict[str, Any] = {"timeframe": "1d", **preset_data, **inherited_data, **user_data}
        if not has_user_universe and not any(data_cfg.get(k) for k in universe_keys):
            data_cfg["symbols"] = ["US:SPY"]
        if not data_cfg.get("since") and not data_cfg.get("start"):
            data_cfg["since"] = default_since_2y()
        if not data_cfg.get("until") and not data_cfg.get("end"):
            data_cfg["until"] = "latest"

        run_cfg = dict(chosen_preset.get("run") or {}) if chosen_preset else {}
        if args.get("run"):
            run_cfg.update(args["run"])
        run_cfg.setdefault("riskFree", dict(strategy_settings.RISK_FREE_DEFAULT))

        params_cfg = dict(chosen_preset.get("params") or {}) if chosen_preset else {}
        if args.get("params"):
            params_cfg.update(args["params"])

        lib_inputs = dict(args.get("libraryInputs") or {})
        if from_ver:
            if from_kind == "allocation":
                params_cfg["allocation"] = {"versionId": from_ver}
                lib_inputs.setdefault("allocation", from_ver)
            else:
                params_cfg["signal"] = {"versionId": from_ver}

        settings = {"data": data_cfg, "params": params_cfg, "run": run_cfg, "libraryInputs": lib_inputs}
        return {
            "mode": None,
            "entry": self.default_entry,
            "settings": self.validate_settings(settings),
            "files": {self.default_entry: code},
        }

    def validate_settings(self, settings: dict[str, Any], *, mode: str | None = None) -> dict[str, Any]:
        return strategy_settings.validate_settings(settings)

    async def _resolve_object_instruments(self, obj: dict[str, Any], services: Any) -> list[dict[str, Any]]:
        """Resolve a strategy object's actual universe instruments for accurate ``options`` capabilities (AIQ-01)."""
        return await strategy_capabilities.resolve_object_instruments(obj, services)

    async def read_options(self, obj: dict[str, Any], services: Any) -> dict[str, Any]:
        from ...native.strategy_engine.indicators import SUPPORTED_INDICATORS

        params, errors = project_parameters(obj["directory"], obj["entry"])
        source = strategy_capabilities.read_strategy_source(obj)
        settings = obj.get("settings") or {}
        tf = (settings.get("data") or {}).get("timeframe")
        run_cfg = settings.get("run") if isinstance(settings.get("run"), dict) else None
        instruments = await self._resolve_object_instruments(obj, services)
        if instruments and getattr(services, "ctx", None) is not None:
            caps = await strategy_capabilities.capabilities_for_instruments(
                instruments,
                services,
                timeframe=tf,
                source=source,
                run_cfg=run_cfg,
            )
        else:
            caps = strategy_capabilities.build_strategy_capabilities(
                instruments or None,
                timeframe=tf,
                source=source,
                run_cfg=run_cfg,
            )
        return {
            "kind": self.kind,
            "parameters": params,
            "codeErrors": errors,
            "markets": list(caps["markets"]),
            "indicators": list(SUPPORTED_INDICATORS),
            "orderTypes": caps["orderTypes"],
            "executionRules": {
                "halted": ["hold"],
                "fillModes": ["nextOpen", "nextClose"],
                "eventModes": ["bars", "quotes", "trades"],
                "intrabarModes": ["ohlc", "magnifier", "tick"],
                "positionModes": ["net", "dual_side", "ticket"],
            },
            "strategyCapabilities": caps,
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
            if not errors:
                try:
                    tree = ast.parse(code)
                    has_legacy_on_quote = any(
                        isinstance(node, ast.ClassDef)
                        and any(isinstance(item, ast.FunctionDef) and item.name == "on_quote" for item in node.body)
                        for node in tree.body
                    )
                    if has_legacy_on_quote:
                        errors.append({
                            "line": 1,
                            "message": t("on_quote is not supported; define on_tick(ctx, tick) for Bid/Ask quote ticks instead."),
                        })
                    has_strategy = any(
                        isinstance(node, ast.ClassDef)
                        and any(
                            isinstance(item, ast.FunctionDef) and item.name in VALID_STRATEGY_HANDLERS
                            for item in node.body
                        )
                        for node in tree.body
                    )
                    if not has_strategy and not has_legacy_on_quote:
                        errors.append({
                            "line": 1,
                            "message": t("Strategy code must define a Strategy class with on_bars, on_bar, on_tick, on_trade, on_aggregated_bar, or on_timer."),
                        })
                except SyntaxError as exc:
                    errors.append({"line": exc.lineno or 1, "column": exc.offset or 0, "message": str(exc.msg)})
            return {"mode": "code", "valid": not errors, "parameters": params, "errors": errors}

        if mode in ("sweep", "walk_forward"):
            axes = args.get("axes") or []
            if not axes:
                raise ContractError("invalid_input", t("Provide at least one axis to estimate."))
            combos = strategy_settings.combinations(axes)
            if obj:
                check_project_inputs(obj["directory"], obj["entry"], obj["settings"].get("params") or {}, axes)
            settings = (obj or {}).get("settings") or {}
            data = settings.get("data") or {}
            meta = services.freeze_store.get(data["freezeId"])["meta"] if data.get("freezeId") else {}
            rows = meta.get("panelRows", sum(part["count"] for part in meta.get("partitions", [])))
            est_mem = strategy_settings.memory_bytes(
                {**settings, "axes": axes},
                len(meta.get("instruments", [])),
                rows,
                manifest=meta,
            )
            budget = services.queue.budget if services.queue is not None else 4 * 1024**3
            out: dict[str, Any] = {
                "mode": mode,
                "valid": combos > 0 and est_mem <= budget,
                "combinations": combos,
                "softCap": 1000,
                "exceedsSoftCap": combos > 1000,
                "estimatedMemoryBytes": est_mem,
                "memoryBudgetBytes": budget,
            }
            if mode == "walk_forward":
                out["window"] = args.get("window") or {}
            return out

        return await super().validate_object(mode, args, obj, services)

    # ── Run Execution & Host-Side Preparation ─────────────────────────────────

    async def start_run(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any, call: Any) -> dict[str, Any]:
        if mode not in ("single", "sweep", "walk_forward", "notebook_backtest"):
            raise ContractError("invalid_input", t("Unsupported strategy run mode: {mode}", mode=mode))

        staging = None
        if mode == "notebook_backtest" and (temp := args.get("tempSignal")):
            ctx = services.ctx
            workspace = await ctx.platform.workspace_folder(ctx.workspace())
            root = run_staging_dir(ctx.data_dir, call)
            path, is_staging = resolve_import_path(
                temp["path"], workspace_root=Path(workspace) if workspace else None,
                data_dir=ctx.data_dir, run_staging_root=root,
            )
            if is_staging:
                staging = path, root
            args = {**args, "tempSignal": {**temp, "path": str(path)}}
        try:
            if mode == "notebook_backtest":
                obj = await self._notebook_strategy(args, services)
            assert obj is not None
            settings = self.validate_settings(dict(obj.get("settings") or {}))
            if args.get("ofRunId") and getattr(services, "run_store", None) is not None:
                saved_run = services.run_store.get(args["ofRunId"])
                saved_entry = services.run_store.run_dir(saved_run["id"]) / "source" / (saved_run.get("entry") or self.default_entry)
                run_source = saved_entry.read_text(encoding="utf-8", errors="replace") if saved_entry.is_file() else None
                saved_em = ((saved_run.get("settings") or {}).get("run") or {}).get("eventMode")
                strategy_settings.validate_event_mode_against_code(run_source, saved_em)
            else:
                run_source = strategy_capabilities.read_strategy_source(obj)
                strategy_settings.validate_event_mode_against_code(
                    run_source,
                    (settings.get("run") or {}).get("eventMode"),
                )
            if mode in ("walk_forward", "sweep"):
                strategy_settings.combinations(args["axes"])
            return await services.run_store.jobs.start(self, mode, args, {**obj, "settings": settings}, services, call)
        finally:
            if staging:
                _safe_unlink_staging(*staging)

    @staticmethod
    async def _notebook_strategy(args, services):
        from ..edit_files import check_project

        ref = str(args.get("strategy") or "")
        if not ref:
            raise ContractError("invalid_input", t("Provide a strategy objectId or name for notebook_backtest."))
        try:
            obj = services.store.get(ref)
        except ContractError as error:
            if error.code != "not_found":
                raise
            found = [o for o in services.store.list(workspace_id=services.ctx.workspace(), kind="strategy") if o["name"] == ref]
            if len(found) != 1:
                raise ContractError("not_found", t("Strategy '{ref}' was not found.", ref=ref)) from None
            obj = found[0]
        if obj["kind"] != "strategy" or obj["workspaceId"] != services.ctx.workspace():
            raise ContractError("invalid_input", t("notebook_backtest target must be a strategy object."))
        await check_project(services.ctx, obj)
        await check_project(services.ctx, {"directory": str(services.common.root)})
        return obj

    async def _check_tick_coverage(
        self,
        *,
        selection: dict[str, Any],
        start_str: str,
        end_str: str | None,
        tick_kind: str,
        auto_fill: bool,
        services: Any,
        allow_bar_fallback: bool = True,
        cache_only: bool = False,
    ) -> None:
        if (auto_fill and not cache_only) or getattr(services, "ctx", None) is None:
            return
        mock_actions = getattr(services.ctx, "actions", None)
        if isinstance(mock_actions, dict) and "market.read_coverage" not in mock_actions:
            return
        universe_kw = {"cache_only": True} if cache_only else {}
        insts, _ = await services.freeze._universe(
            selection["symbols"], selection["list_id"], selection["index"],
            {"start": start_str, **({"end": end_str} if end_str else {})},
            **universe_kw,
        )
        await validate_real_tick_coverage(
            services.ctx, insts, tick_kind=tick_kind, start=start_str, end=end_str,
            allow_auto_fill=False if cache_only else auto_fill, allow_bar_fallback=allow_bar_fallback,
        )

    async def _prepare_tick_freeze(
        self,
        selection,
        data_cfg,
        run_cfg,
        start_str,
        end_str,
        event_mode,
        req_extras,
        services,
        *,
        auto_fill: bool | None = None,
        source: str | None = None,
        replace_source: bool = False,
        skip_coverage_check: bool = False,
        call: Any = None,
        cache_only: bool = False,
        filing_date_mode: str = "strict",
        raw_financials: list[dict[str, Any]] | None = None,
    ):
        if "liquidations" in (req_extras or ()):
            raise ContractError(
                "unsupported",
                t(
                    "Liquidations extra is only supported in bar mode (without intrabar tick simulation) in this release; "
                    "switch to bar mode or remove 'liquidations' from extras."
                ),
                details={"code": "liquidations_unsupported_in_tick_mode", "eventMode": event_mode},
            )
        if selection.get("by_code"):
            raise ContractError(
                "unsupported",
                t(
                    "Code-selected universes (universe='code') are not supported in pure-tick eventMode ({mode}); select explicit symbols, a list, or switch eventMode to 'bars'.",
                    mode=event_mode,
                ),
                details={"code": "code_universe_unsupported_in_tick_mode", "eventMode": event_mode},
            )
        eff_auto_fill = False if cache_only else (bool(data_cfg.get("autoFillTicks")) if auto_fill is None else bool(auto_fill))
        if not skip_coverage_check:
            await self._check_tick_coverage(
                selection=selection,
                start_str=start_str,
                end_str=end_str,
                tick_kind=event_mode,
                auto_fill=eff_auto_fill,
                services=services,
                allow_bar_fallback=False,
                cache_only=cache_only,
            )
        frozen = await services.freeze.freeze_ticks(
            **selection,
            tick_kind=event_mode,
            start=start_str,
            end=end_str,
            extras=req_extras,
            strategy=run_cfg,
            fill="missing" if eff_auto_fill else "none",
            derived_series=data_cfg.get("derivedSeries"),
            source=source,
            replace_source=replace_source,
            filing_date_mode=filing_date_mode,
            raw_financials=raw_financials,
            call=call,
            cache_only=cache_only,
        )
        return frozen["freezeId"]

    async def prepare(self, run, args, services, call):
        from ...native import capabilities as CAP
        from ..run_data_plan import build_run_data_plan, default_magnifier_timeframe

        settings = run["settings"]
        args_dict = args if isinstance(args, dict) else {}
        data_cfg = dict(settings.get("data") or {})
        if args_dict.get("filingDateMode") is not None:
            data_cfg["filingDateMode"] = args_dict["filingDateMode"]
        if args_dict.get("rawFinancials") is not None:
            data_cfg["rawFinancials"] = args_dict["rawFinancials"]
        run_cfg = dict(settings.get("run") or {})
        freeze_id = data_cfg.get("freezeId") or settings.get("freezeId")
        if freeze_id:
            fstore = getattr(services, "freeze_store", None)
            if fstore is not None:
                row = fstore.get(freeze_id)
                if isinstance(row, dict):
                    from .. import strategy_inputs

                    read_extra_fn = getattr(fstore, "read_extra", None)
                    if callable(read_extra_fn):
                        strategy_inputs.require_corporate_actions_for_freeze(
                            row,
                            ca_extra=read_extra_fn(freeze_id, "corporate_actions"),
                            freeze_id=str(freeze_id),
                        )
                    else:
                        strategy_inputs.require_corporate_actions_for_freeze(
                            row,
                            freeze_id=str(freeze_id),
                        )
            return freeze_id

        cache_only = bool(args_dict.get("cacheOnly") or data_cfg.get("cacheOnly"))
        selection = universe_request(data_cfg)
        plan = build_run_data_plan(
            data_cfg=data_cfg,
            run_cfg=run_cfg,
            object_kind="strategy",
            resolved_source=args_dict.get("resolvedSource") or args_dict.get("source"),
            auto_fill_ticks=bool(args_dict.get("autoFillTicks")),
            depth_conflict_resolution=args_dict.get("depthConflictResolution"),
            cache_only=cache_only,
        )
        start_str = plan.start or "2020-01-01"
        end_str = plan.end
        mode = plan.execution_mode
        extra_seed = [*STRATEGY_FREEZE_EXTRAS, *plan.extras]
        raw_dir = run.get("directory")
        strategy_dir: Path | str | None = None
        if raw_dir:
            cand_src = Path(raw_dir) / "source"
            strategy_dir = cand_src if cand_src.is_dir() else Path(raw_dir)
        elif run.get("objectId") and getattr(services, "store", None) is not None:
            try:
                strategy_dir = services.store.get(run["objectId"]).get("directory")
            except ContractError:
                strategy_dir = None
        uses_fundamentals = (
            "financials" in extra_seed
            or bool(plan.raw_financials)
            or CAP.detect_strategy_fundamentals_usage(strategy_dir)
        )
        if uses_fundamentals:
            extra_seed.extend(("financials", "shares", "corporate_actions"))
        if selection.get("by_code"):
            extra_seed.extend(("shares", "st", "fx"))
        req_extras = list(dict.fromkeys(extra_seed))
        if "liquidations" in req_extras and (mode.is_tick_driven or mode.uses_intrabar_tick):
            raise ContractError(
                "unsupported",
                t(
                    "Liquidations extra is only supported in bar mode (without intrabar tick simulation) in this release; "
                    "switch to bar mode or remove 'liquidations' from extras."
                ),
                details={
                    "code": "liquidations_unsupported_in_tick_mode",
                    "eventMode": mode.event_mode,
                    "intrabar": mode.intrabar,
                },
            )
        skip_cov = bool(args_dict.get("tickCoverageChecked"))

        if mode.is_tick_driven:
            return await self._prepare_tick_freeze(
                selection, data_cfg, run_cfg, start_str, end_str, mode.event_mode, req_extras, services,
                auto_fill=plan.auto_fill_ticks, source=plan.source, replace_source=plan.replace_source,
                skip_coverage_check=skip_cov, call=call, cache_only=plan.cache_only,
                filing_date_mode=plan.filing_date_mode, raw_financials=list(plan.raw_financials) or None,
            )

        intrabar_tick_kind = mode.tick_kind if mode.uses_intrabar_tick else None
        if mode.uses_intrabar_tick and not run_cfg.get("tickKind") and getattr(services, "ctx", None) is not None:
            mock_actions = getattr(services.ctx, "actions", None)
            if not isinstance(mock_actions, dict) or "market.read_coverage" in mock_actions:
                universe_kw = {"cache_only": True} if plan.cache_only else {}
                insts, _ = await services.freeze._universe(
                    selection["symbols"], selection["list_id"], selection["index"],
                    {"start": start_str, **({"end": end_str} if end_str else {})},
                    **universe_kw,
                )
                run_cfg = await strategy_capabilities.resolve_intrabar_tick_kind(services.ctx, insts, run_cfg)
                intrabar_tick_kind = run_cfg.get("tickKind") or intrabar_tick_kind
        if intrabar_tick_kind in ("quotes", "trades") and not skip_cov:
            await self._check_tick_coverage(
                selection=selection,
                start_str=start_str,
                end_str=end_str,
                tick_kind=intrabar_tick_kind,
                auto_fill=plan.auto_fill_ticks,
                services=services,
                cache_only=plan.cache_only,
            )

        mag_tf: str | None = None
        if mode.uses_magnifier:
            mag_tf = mode.magnifier_timeframe or default_magnifier_timeframe(plan.timeframe)
            if not mag_tf:
                raise ContractError(
                    "invalid_input",
                    t(
                        "Magnifier mode is not available for '{primary}' bars because no finer bar timeframe exists.",
                        primary=plan.timeframe,
                    ),
                )

        frozen = await services.freeze.freeze_bars(
            **selection,
            timeframe=plan.timeframe,
            start=start_str,
            end=end_str,
            extras=req_extras,
            strategy=run_cfg,
            export=False,
            call=call,
            derived_series=list(plan.derived_series) or None,
            magnifier_timeframe=mag_tf,
            tick_kind=intrabar_tick_kind,
            fill_ticks=plan.auto_fill_ticks,
            source=plan.source,
            replace_source=plan.replace_source,
            cache_only=plan.cache_only,
            filing_date_mode=plan.filing_date_mode,
            raw_financials=list(plan.raw_financials) or None,
        )
        return frozen["freezeId"]

    async def _prepare_verify_on_ticks_freeze(
        self,
        run: dict[str, Any],
        args: dict[str, Any],
        instruments: list[dict[str, Any]],
        *,
        tick_kind: str,
        start: str | None,
        end: str | None,
        auto_fill: bool,
        services: Any,
        resolved_source: str | None = None,
        replace_source: bool = False,
        call: Any = None,
        cache_only: bool = False,
    ) -> dict[str, Any]:
        eff_auto_fill = False if cache_only else bool(auto_fill)
        if getattr(services, "ctx", None) is not None:
            mock_actions = getattr(services.ctx, "actions", None)
            if not isinstance(mock_actions, dict) or "market.read_coverage" in mock_actions:
                await validate_real_tick_coverage(
                    services.ctx, instruments, tick_kind=tick_kind, start=start, end=end, allow_auto_fill=eff_auto_fill,
                )
        if args.get("verifyFreezeId"):
            return {**args, "tickKind": tick_kind}

        symbols = [inst["instrumentId"] for inst in instruments if inst.get("instrumentId")]
        run_data_cfg = (run.get("settings") or {}).get("data") or {}
        run_cfg = (run.get("effectiveSettings") or run.get("settings") or {}).get("run") or {}
        filing_date_mode = str(args.get("filingDateMode") or run_data_cfg.get("filingDateMode") or "strict")
        raw_fin_src = args.get("rawFinancials") if args.get("rawFinancials") is not None else run_data_cfg.get("rawFinancials")
        raw_financials = list(raw_fin_src or ()) or None
        extra_seed = [
            *STRATEGY_FREEZE_EXTRAS,
            *(str(x) for x in (run_data_cfg.get("extras") or ()) if x),
        ]
        from ..market_precheck import verify_on_ticks_needs_fundamentals

        orig_meta = None
        orig_fid = run.get("freezeId")
        if orig_fid and getattr(services, "freeze_store", None) is not None:
            orig_row = services.freeze_store.get(orig_fid)
            if orig_row is not None:
                orig_meta = orig_row.get("meta")
        if verify_on_ticks_needs_fundamentals(run, args, orig_meta, services):
            extra_seed.extend(("financials", "shares", "corporate_actions"))
        req_extras = list(dict.fromkeys(extra_seed))
        derived_series = [item for item in (run_data_cfg.get("derivedSeries") or ()) if isinstance(item, dict)] or None
        raw_src = resolved_source or args.get("source") or run_data_cfg.get("source")
        src = raw_src.strip() if isinstance(raw_src, str) and raw_src.strip() else None
        eff_replace = bool(replace_source) or bool(
            src and args.get("depthConflictResolution") in ("use_deeper_free_source", "use_deeper_free")
        )
        frozen = await services.freeze.freeze_ticks(
            symbols=symbols,
            tick_kind=tick_kind,
            start=start,
            end=end,
            extras=req_extras,
            derived_series=derived_series,
            strategy=run_cfg,
            fill="missing" if eff_auto_fill else "none",
            source=src,
            replace_source=eff_replace,
            call=call,
            cache_only=cache_only,
            filing_date_mode=filing_date_mode,
            raw_financials=raw_financials,
        )
        _register_verify_freeze_ref(services, run, frozen.get("freezeId"))
        return {**args, "verifyFreezeId": frozen["freezeId"], "tickKind": tick_kind}

    async def prepare_analysis(
        self,
        kind: str,
        args: dict[str, Any],
        run: dict[str, Any],
        services: Any,
        call: Any,
    ) -> dict[str, Any]:
        """Prepare host-side prerequisites before launching ``engine_worker`` (e.g. ``verify_on_ticks``)."""
        if kind != "verify_on_ticks":
            return dict(args)

        from .. import market_precheck

        precheck_info = await market_precheck.precheck_verify_on_ticks(run, args, services, call)
        if (
            args.get("autoFillFinancials")
            and precheck_info.get("autoFillFinancialRequests")
            and not args.get("cacheOnly")
        ):
            await market_precheck.run_auto_fill_financials(
                services.ctx,
                precheck_info["autoFillFinancialRequests"],
                call=call,
            )
        freeze_id = run.get("freezeId")
        if not freeze_id or services.freeze_store is None:
            raise ContractError("unavailable", t("This run has no recorded freezeId to reproduce."))
        row = services.freeze_store.get(freeze_id)
        if row is None:
            raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
        meta = row["meta"]
        data_req = run.get("dataRequest") or {}
        instruments = meta.get("instruments") or []
        tick_kind = precheck_info.get("resolvedTickKind") or await strategy_capabilities.resolve_verify_tick_kind(
            getattr(services, "ctx", None), run, instruments, args.get("tickKind"),
        )
        resolved_source = precheck_info.get("resolvedSource") or args.get("source")
        replace_source = bool(precheck_info.get("resolvedSource")) or bool(
            resolved_source and args.get("depthConflictResolution") in ("use_deeper_free_source", "use_deeper_free")
        )
        cache_only = bool(args.get("cacheOnly") or ((run.get("settings") or {}).get("data") or {}).get("cacheOnly"))
        eff_start = args.get("start") or meta.get("start") or data_req.get("start") or data_req.get("since")
        eff_end = args.get("end") or meta.get("end") or run.get("resolvedUntil")
        return await self._prepare_verify_on_ticks_freeze(
            run,
            args,
            instruments,
            tick_kind=str(tick_kind),
            start=eff_start,
            end=eff_end,
            auto_fill=False if cache_only else bool(args.get("autoFillTicks")),
            services=services,
            resolved_source=resolved_source,
            replace_source=replace_source,
            call=call,
            cache_only=cache_only,
        )

    @staticmethod
    def _strip_stock_sessions(item: dict[str, Any]) -> dict[str, Any]:
        stock = item.get("stock")
        if not isinstance(stock, dict) or "sessions" not in stock:
            return dict(item)
        return {**item, "stock": {k: v for k, v in stock.items() if k != "sessions"}}

    async def prepare_evaluation(
        self,
        run: dict[str, Any],
        args: dict[str, Any],
        services: Any,
        *,
        analysis: str | None = None,
    ) -> dict[str, Any]:
        """Pre-hydrate legacy freeze statutory rules in the host process before spawning ``engine_worker``.

        ``engine_worker.py`` runs isolated without a host ``ctx`` connection. Hydrating missing
        ``stock.tickSchedule`` / ``fx`` terms here keeps frozen files on disk byte-identical
        (``keyHash`` untouched) and surfaces Decision 1A deleted-instrument errors before spawn.
        """
        fstore = getattr(services, "freeze_store", None)
        ctx = getattr(services, "ctx", None)
        if fstore is None or ctx is None or not hasattr(ctx, "call"):
            return dict(args)

        from .. import strategy_specs

        prehydrated_in = args.get("hydratedTermsById")
        existing_prehydrated = dict(prehydrated_in) if isinstance(prehydrated_in, dict) else {}
        primary_fid = run.get("freezeId")
        verify_fid = args.get("verifyFreezeId") if analysis == "verify_on_ticks" else None
        freeze_ids = [
            fid for fid in (primary_fid, verify_fid)
            if isinstance(fid, str) and fid
        ]
        freeze_ids = list(dict.fromkeys(freeze_ids))
        if not freeze_ids:
            return dict(args)

        instruments_by_id: dict[str, dict[str, Any]] = {}
        limits_by_freeze: dict[str, dict[str, dict[str, Any]]] = {}
        merged_limits: dict[str, dict[str, Any]] = {}
        for fid in freeze_ids:
            row = fstore.get(fid)
            if not isinstance(row, dict):
                continue
            for inst in ((row.get("meta") or {}).get("instruments") or ()):
                if isinstance(inst, dict) and inst.get("instrumentId"):
                    instruments_by_id.setdefault(str(inst["instrumentId"]), inst)
            extra = fstore.read_extra(fid, "limits")
            raw_map = (
                extra.get("byInstrument")
                if isinstance(extra, dict) and "byInstrument" in extra
                else (extra if isinstance(extra, dict) else None)
            )
            per_freeze: dict[str, dict[str, Any]] = {}
            if isinstance(raw_map, dict):
                for iid, item in raw_map.items():
                    if isinstance(item, dict):
                        sid = str(iid)
                        per_freeze[sid] = dict(item)
                        prev = merged_limits.get(sid)
                        merged_limits[sid] = (
                            strategy_specs._merge_hydrated_item(prev, item)
                            if prev is not None
                            else dict(item)
                        )
            limits_by_freeze[fid] = per_freeze

        if not instruments_by_id:
            return dict(args)

        hydrated = await strategy_specs.hydrate_terms_by_id(
            ctx,
            list(instruments_by_id.values()),
            merged_limits or None,
            prehydrated=existing_prehydrated or None,
        )
        if not isinstance(hydrated, dict):
            return dict(args)

        # Only serialize newly hydrated (or cross-freeze upgraded) entries into request.json so modern freezes add 0 bytes.
        delta: dict[str, dict[str, Any]] = dict(existing_prehydrated)
        for iid, item in hydrated.items():
            needs_inject = any(
                iid not in flimits or flimits[iid] != item
                for flimits in limits_by_freeze.values()
            )
            if needs_inject:
                has_local_sessions = any(
                    isinstance((flimits.get(iid) or {}).get("stock"), dict)
                    and bool((flimits[iid]["stock"]).get("sessions"))
                    for flimits in limits_by_freeze.values()
                )
                delta[iid] = self._strip_stock_sessions(item) if has_local_sessions else dict(item)
        if not delta:
            return dict(args)
        return {**args, "hydratedTermsById": delta}

    async def compute(self, run_record, args, services):
        """Subprocess-only entry point: lazily imports ``strategy_compute`` inside ``engine_worker.py``."""
        from ..strategy_compute import compute_strategy_run

        return await compute_strategy_run(run_record, args, services)

    @staticmethod
    def _cell_result(run, cell, expanded):
        stats = expanded["work"]["stats"]
        return {
            "runId": run["id"], "kind": "expand_cell", "cell": cell,
            "data": {"cell": cell, "params": expanded["params"], "reportBuilt": True,
                     "metrics": stats, "toc": expanded["toc"]},
            "summary": build_run_summary_card(run, stats),
        }

    async def analyze_run(self, kind, args, run, services, call):
        if kind != "expand_cell" or run["state"] != COMPLETED or run["runKind"] != "sweep":
            return await super().analyze_run(kind, args, run, services, call)

        from filelock import AsyncFileLock

        cell = args["cell"]
        directory = services.run_store.cell_dir(run["id"], cell)
        directory.parent.mkdir(parents=True, exist_ok=True)
        async with AsyncFileLock(directory.parent / f".cell-{cell}.lock", run_in_executor=False):
            report = directory / "report.json"
            if report.is_file() and (directory / "tables" / "daily.parquet").is_file():
                return self._cell_result(run, cell, json.loads(await asyncio.to_thread(report.read_bytes)))
            return await super().analyze_run(kind, args, run, services, call)

    async def analyze(self, kind, args, run, services):
        """Subprocess-only entry point: lazily imports ``strategy_compute`` inside ``engine_worker.py``."""
        from ..strategy_compute import analyze_strategy_run

        return await analyze_strategy_run(kind, args, run, services)

    async def read_run_part(
        self,
        part: str,
        args: dict[str, Any],
        run: dict[str, Any],
        services: Any,
        *,
        uncompacted: bool = False,
    ) -> dict[str, Any]:
        result = await strategy_read.read_strategy_run_part(part, args, run, services, uncompacted=uncompacted)
        if result is not None:
            return result
        return await super().read_run_part(part, args, run, services)

    async def read_run_table(self, table: str, args: dict[str, Any], run: dict[str, Any], services: Any) -> dict[str, Any]:
        if table not in ALLOWED_TABLES:
            raise ContractError("invalid_input", t("Table '{table}' is not available for strategy runs.", table=table))
        return await public_pages.run_table(services, run, table, args)

    async def build_chart_layer(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        return await build_chart_layer(run, args, services)

    async def publish_from_run(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        return await strategy_read.publish_strategy_from_run(run, args, services, default_entry=self.default_entry)

    def mount_routes(self, router: Any, services: Any) -> None:
        """Mount Strategy capability registry and fast embedded-chart viewport slice private HTTP routes."""

        @router.get("/strategy/capabilities")
        async def get_strategy_capabilities(
            symbols: str | None = None,
            listId: str | None = None,
            objectId: str | None = None,
            timeframe: str | None = None,
        ):
            sym_list = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
            return await strategy_capabilities.capabilities_for_symbols(
                sym_list,
                services,
                list_id=listId,
                object_id=objectId,
                timeframe=timeframe,
            )

        @router.post("/strategy/capabilities")
        async def post_strategy_capabilities(body: dict[str, Any]):
            payload = body if isinstance(body, dict) else {}
            return await strategy_capabilities.capabilities_for_symbols(
                payload.get("symbols"),
                services,
                list_id=payload.get("listId") or payload.get("list"),
                object_id=payload.get("objectId"),
                source=payload.get("source"),
                timeframe=payload.get("timeframe"),
                run_cfg=payload.get("run") if isinstance(payload.get("run"), dict) else None,
            )

        @router.get("/runs/{run_id}/chart/slice")
        async def get_run_chart_slice(
            run_id: str,
            instrumentId: str | None = None,
            cell: int | None = None,
            fromMs: int | None = None,
            toMs: int | None = None,
            maxBars: int = 2000,
            maxMarkers: int = 2000,
            chartAdjustment: str | None = None,
        ):
            run = services.run_store.get(run_id)
            return await asyncio.to_thread(
                build_chart_viewport_slice,
                run,
                services=services,
                instrument_id=instrumentId,
                cell=cell,
                from_ms=fromMs,
                to_ms=toMs,
                max_bars=maxBars,
                max_markers=maxMarkers,
                chart_adjustment=chartAdjustment,
            )
