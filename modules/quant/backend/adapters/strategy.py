"""Strategy ``DomainAdapter`` powered by the pure-Python 4-phase ``ClockEngine`` (E1–E6).

Responsibilities:
- 5 built-in presets (``strategy_ma_cross`` cold-start runnable default)
- Static AST ``q.param``/``q.choice``/``q.pick``/``q.table`` extraction & code validation
- Strict settings validation (rejects ``halted="close"`` and global ``heldOutFrom``)
- Single, Sweep (workspace-isolated ``shared_memory`` pool + unbiased DSR), Walk-Forward
  (Anchored & Rolling with warmup + OOS handoff close cost), and Notebook Backtest execution
- On-demand analyses: ``lookahead`` (persisted non-blocking badge), ``by_year``,
  ``strategy_cost_sensitivity``, and locked ``expand_cell`` (original ``freezeId`` + frozen source)
- 14-section report reading, paginated/Parquet table reads, pure-memory ``monte_carlo``,
  Chart layer projection, ``strategy_returns`` snapshot publishing, and offline ``rerun_snapshot``
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t

from ...native.strategy_engine.analysis import (
    run_by_year,
    run_cost_sensitivity,
    run_lookahead_check,
    run_monte_carlo,
    run_walk_forward_by_year,
    run_walk_forward_cost_sensitivity,
    run_walk_forward_lookahead_check,
)
from ...native.strategy_engine.clock import ClockEngine
from ...native.strategy_engine.indicators import SUPPORTED_INDICATORS
from ...native.strategy_engine.loader import instantiate_strategy_from_source
from ...native.strategy_engine.report import SECTIONS_TOC, build_report
from ...native.strategy_engine.sweep import (
    _derive_warmup_bars,
    run_sweep,
    run_walk_forward,
    sweep_edges,
    sweep_neighbours,
    window_rates,
)
from ...native.strategy_presets import (
    DEFAULT_PRESET_ID,
    STRATEGY_MA_CROSS,
    default_since_2y,
    preset_list,
)
from ...native.strategy_presets import (
    preset_by_id as _native_preset_by_id,
)
from .. import ai_views, public_pages, strategy_ai, strategy_inputs, strategy_settings
from ..chart_layers import build_chart_layer
from ..data_freeze import universe_request
from ..domain_registry import DomainAdapter
from ..object_params import check_project_inputs, project_parameters
from ..public_runs import build_run_summary_card, project_run_part
from ..run_flow import COMPLETED
from ..run_store import compact_progress
from ..snapshot_import import resolve_import_path, run_staging_dir

SECTION_IDS = frozenset(sid for sid, _ in SECTIONS_TOC)
ALLOWED_TABLES = frozenset({"trades", "orders", "fills", "daily", "rebalances", "log", "cells", "windows"})
STRATEGY_FREEZE_EXTRAS = ["corporate_actions", "limits", "funding", "industry"]


def _write_parquet_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        pq.write_table(pa.table({}), path)
        return
    names = list(dict.fromkeys(k for row in rows for k in row))
    pq.write_table(public_pages.normalize_parquet_columns(rows, names), path)


def _persist_report_artifacts(target_dir: Path, report: dict[str, Any], **extra) -> None:
    """Write ``report.json`` and Parquet tables under ``target_dir/tables/``."""
    target_dir.mkdir(parents=True, exist_ok=True)
    tables_dir = target_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)

    tables = report.get("tables") or {}
    for name, rows in tables.items():
        _write_parquet_rows(tables_dir / f"{name}.parquet", list(rows or []))

    doc = {
        **extra,
        "work": report.get("work") or {},
        "sections": report.get("sections") or {},
        "toc": report.get("toc") or [],
        "closedPnls": report.get("closedPnls") or [],
    }
    write_text_atomic(target_dir / "report.json", json.dumps(doc, ensure_ascii=False))


def _extract_extra_by_instrument(extra: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract the ``byInstrument`` map from a ``DataFreezeStore.read_extra`` envelope."""
    if not isinstance(extra, dict) or not extra:
        return None
    if "byInstrument" in extra:
        by_inst = extra["byInstrument"]
        return by_inst if isinstance(by_inst, dict) and by_inst else None
    return extra


def _safe_unlink_staging(path: Path, staging_root: Path) -> None:
    """Recheck the run boundary before removing a validated staging file."""
    target = path.resolve()
    if target.is_relative_to(staging_root) and target != staging_root:
        path.unlink(missing_ok=True)


async def _load_run_inputs(
    *,
    freeze_id: str,
    settings: dict[str, Any],
    bindings: list,
    services: Any,
    temp_signal: dict[str, Any] | None = None,
    allowed_temp_roots: list[Path] | None = None,
) -> tuple[Any, Any, dict[str, Any], dict[str, Any]]:
    """Load contiguous ``MarketData``, ``EngineConfig``, freeze info, and effective run settings."""
    signals_frames: dict[str, pd.DataFrame] = {}
    lib_inputs = dict(settings.get("libraryInputs") or {})
    picks = {}
    for version, binding in bindings:
        if binding.startswith("pick:"):
            picks.setdefault(binding[5:], []).append(version)
    for name, versions in picks.items():
        if len(versions) == 1:
            lib_inputs[name] = versions[0]
        else:
            for version in versions:
                lib_inputs[version] = version
    for key, vid in lib_inputs.items():
        services.library.store.require_kind(vid, {"signal", "allocation"})
        signals_frames[key] = await asyncio.to_thread(services.library.store.read_values_frame, vid)

    if temp_signal is not None:
        param_name = str(temp_signal.get("param") or "signal")
        session_times = await asyncio.to_thread(
            strategy_inputs.session_time_bounds_from_freeze, services.freeze_store, freeze_id
        )
        signals_frames[param_name] = await asyncio.to_thread(
            strategy_inputs.load_temp_signal_frame,
            temp_signal,
            allowed_roots=allowed_temp_roots,
            session_times=session_times,
        )

    ca_extra = (
        await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "corporate_actions")
        if services.freeze_store is not None and freeze_id
        else None
    )
    funding_extra = (
        await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "funding")
        if services.freeze_store is not None and freeze_id
        else None
    )
    limits_extra = (
        await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "limits")
        if services.freeze_store is not None and freeze_id
        else None
    )

    terms_by_id = _extract_extra_by_instrument(limits_extra)
    ca_by_id = _extract_extra_by_instrument(ca_extra)
    funding_by_id = _extract_extra_by_instrument(funding_extra)

    run_cfg = dict(settings.get("run") or {})
    md, cfg, info = await asyncio.to_thread(
        strategy_inputs.load_market_data_from_freeze,
        services.freeze_store,
        freeze_id,
        run_cfg,
        terms_by_id=terms_by_id,
        corporate_actions_payload=ca_by_id,
        funding_payload=funding_by_id,
        signals_frames=signals_frames or None,
        adjustment=settings["data"].get("adjustment", "split_dividend"),
    )
    industry = await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "industry")
    if industry and industry["byInstrument"]:
        from ...native.signal_engine.panel import parse_industry_extra

        sectors = parse_industry_extra(industry, pd.to_datetime(md.open_times_ns, unit="ns", utc=True),
                                       [sp.symbol for sp in md.specs], info, close_times=md.open_times_ns // 1_000_000)
        if sectors is not None:
            md.industry = sectors.to_numpy()
    if (info.get("requested") or {}).get("byCode"):
        from ..code_universe import membership

        md.membership = membership(services.root, md.known_times_ns // 1_000_000,
                                   [spec.instrument_id for spec in md.specs])
    cfg.params = dict(settings.get("params") or {})
    for name, vid in settings.get("libraryInputs", {}).items():
        cfg.params.setdefault(name, {"versionId": vid})
    _, eff_run = strategy_settings.resolve(info["instruments"], run_cfg)
    return md, cfg, info, eff_run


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

        run_cfg = dict(chosen_preset.get("run") or {"capital": 100_000.0}) if chosen_preset else {"capital": 100_000.0}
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

        settings = {
            "data": data_cfg,
            "params": params_cfg,
            "run": run_cfg,
            "libraryInputs": lib_inputs,
        }
        return {
            "mode": None,
            "entry": self.default_entry,
            "settings": self.validate_settings(settings),
            "files": {self.default_entry: code},
        }

    def validate_settings(self, settings: dict[str, Any], *, mode: str | None = None) -> dict[str, Any]:
        return strategy_settings.validate_settings(settings)

    async def read_options(self, obj: dict[str, Any], services: Any) -> dict[str, Any]:
        params, errors = project_parameters(obj["directory"], obj["entry"])
        return {
            "kind": self.kind,
            "parameters": params,
            "codeErrors": errors,
            "markets": list(strategy_settings.MARKETS),
            "indicators": sorted(SUPPORTED_INDICATORS),
            "orderTypes": ["market", "limit", "stop_market", "take_profit", "stop_limit", "bracket"],
            "executionRules": {"halted": ["hold"], "fillModes": ["nextOpen", "nextClose"]},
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
                    has_strategy = any(
                        isinstance(node, ast.ClassDef)
                        and any(
                            isinstance(item, ast.FunctionDef) and item.name in ("on_bars", "on_bar")
                            for item in node.body
                        )
                        for node in tree.body
                    )
                    if not has_strategy:
                        errors.append({
                            "line": 1,
                            "message": t("Strategy code must define a Strategy class with on_bars(ctx, bars) or on_bar(ctx, bar)."),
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
            data = obj["settings"]["data"] if obj else {}
            meta = services.freeze_store.get(data["freezeId"])["meta"] if data.get("freezeId") else {}
            rows = meta.get("panelRows", sum(part["count"] for part in meta.get("partitions", [])))
            est_mem = strategy_settings.memory_bytes({"axes": axes}, len(meta.get("instruments", [])), rows)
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

    # ── Run Execution (single / sweep / walk_forward / notebook_backtest) ─────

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

    async def prepare(self, run, args, services, call):
        settings = run["settings"]
        data_cfg = settings.get("data") or {}
        freeze_id = data_cfg.get("freezeId") or settings.get("freezeId")
        if not freeze_id:
            selection = universe_request(data_cfg)
            start_str = str(data_cfg.get("start") or data_cfg.get("since") or "2020-01-01")
            raw_end = data_cfg.get("end") if "end" in data_cfg else data_cfg.get("until")
            end_str = None if (raw_end is None or str(raw_end).strip().lower() in ("", "latest")) else str(raw_end)
            timeframe = str(data_cfg.get("timeframe") or "1d")
            req_extras = list(dict.fromkeys([*STRATEGY_FREEZE_EXTRAS, *(data_cfg.get("extras") or [])]))
            if selection.get("by_code"):
                for extra_name in ("shares", "st", "fx"):
                    if extra_name not in req_extras:
                        req_extras.append(extra_name)
            frozen = await services.freeze.freeze_bars(
                **selection,
                timeframe=timeframe,
                start=start_str,
                end=end_str,
                extras=req_extras,
                strategy=settings.get("run") or {},
                export=False,
                call=call,
            )
            freeze_id = frozen["freezeId"]
        return freeze_id

    async def compute(self, run_record, args, services):
        settings = run_record["settings"]
        mode = run_record["runKind"]
        entry_name = str(services.source / run_record["entry"])
        if not (services.source / run_record["entry"]).is_file():
            raise ContractError("not_found", t("Strategy entry file '{entry}' was not found.", entry=run_record["entry"]))
        source_code = services.entry(run_record)
        check_project_inputs(services.source, run_record["entry"], settings.get("params") or {}, args.get("axes") or ())
        common_dir = str(services.common)
        run_id = run_record["id"]
        run_dir = services.run_store.run_dir(run_id)
        run_dir.mkdir(parents=True)
        freeze_id = run_record["freezeId"]
        traded_end = run_record["resolvedUntil"]
        coverage = services.freeze_store.get(freeze_id)["meta"].get("coverage")
        temp_sig = args.get("tempSignal")
        allowed_temp_roots = [services.root]

        def _emit_progress(stage: str, done: int, total: int) -> None:
            services.progress(compact_progress({
                "runId": run_id, "number": run_record["number"], "stage": stage,
                "done": done, "total": total, "progress": done / max(total, 1),
            }))

        _emit_progress("loading", 0, 1)

        with services.freeze_store.lease(freeze_id):
            md, cfg, info, eff_run = await _load_run_inputs(
                freeze_id=freeze_id,
                settings=settings, bindings=run_record["bindings"],
                services=services,
                temp_signal=temp_sig,
                allowed_temp_roots=allowed_temp_roots,
            )
            rf_val, rf_info = await strategy_inputs.resolve_risk_free_for_run(
                services.freeze_store, eff_run["riskFree"], md, cfg.annualization, freeze_id
            )
            cfg = dataclasses.replace(cfg, risk_free_per_day=rf_val)
            bench_prices, bench_label, bench_mode = await strategy_inputs.resolve_benchmark_for_run(
                services.freeze_store, eff_run["benchmark"], md, freeze_id
            )

            sym_meta = {
                "count": md.n_symbols,
                "instruments": [
                    {
                        "instrumentId": sp.instrument_id,
                        "symbol": sp.symbol,
                        "displaySymbol": sp.symbol,
                        "market": sp.market,
                        "assetClass": sp.asset_class,
                        "currency": sp.currency,
                        "calendarId": sp.calendar_id,
                        "sector": sp.sector,
                    }
                    for sp in md.specs
                ],
            }
            tested_span = {
                "start": info.get("start") or (coverage or {}).get("start"),
                "end": info.get("end") or traded_end,
                "bars": md.n_bars,
            }

            if mode in ("single", "notebook_backtest"):
                _emit_progress("simulating", 0, 1)

                def _run_single():
                    strat = instantiate_strategy_from_source(
                        source_code, cfg.params, filename=entry_name, common_dir=common_dir
                    )
                    run_cfg_single = dataclasses.replace(cfg, lightweight=False)
                    eng = ClockEngine(md, strat, run_cfg_single)
                    res = eng.run()
                    rep = build_report(
                        res,
                        md,
                        run_cfg_single,
                        settings={**settings, "run": eff_run},
                        freeze_id=freeze_id,
                        until_latest=run_record["untilLatest"],
                        resolved_until=run_record["resolvedUntil"],
                        benchmark_prices=bench_prices,
                        benchmark_label=bench_label,
                        benchmark_mode=bench_mode,
                        risk_free_info=rf_info,
                    )
                    return res, rep

                res, report = await asyncio.to_thread(_run_single)
                await asyncio.to_thread(_persist_report_artifacts, run_dir, report)

                return dict(
                    effectiveSettings={**settings, "run": eff_run},
                    metrics=report["work"]["stats"],
                    closedPnls=report["closedPnls"],
                    warnings=res.warnings,
                    symbols=sym_meta,
                    tested=tested_span,
                    reportBuilt=True,
                    assetClass=md.specs[0].asset_class if md.specs else None,
                )

            elif mode == "sweep":
                axes = list(args.get("axes") or [])
                metric = str(args.get("metric") or "sharpe")
                sweep_res = await run_sweep(
                    md,
                    axes,
                    cfg,
                    source=source_code,
                    filename=entry_name,
                    base_params=cfg.params,
                    metric=metric,
                    max_workers=2,
                    common_dir=common_dir,
                    progress_cb=lambda done, total: _emit_progress("sweep", done, total),
                )
                if not sweep_res["completed"]:
                    raise ContractError("execution_failed", t("No sweep cell completed successfully."), {
                        "failed": sweep_res["failed"],
                        "examples": [{"cell": c["index"], "params": c["params"], "error": c["error"][:512]}
                                     for c in sweep_res["cells"][:10]]})
                reserved = {"cell", "state", "error", "reportBuilt", "row", "col"}
                for c in sweep_res["cells"]:
                    reserved.update(c["metrics"])
                write_text_atomic(run_dir / "sweep.json", json.dumps(sweep_res, ensure_ascii=False))
                cell_rows = [
                    {
                        "cell": c["index"],
                        "state": c["state"],
                        **{("param." + k if k in reserved else k): v for k, v in c["params"].items()},
                        **(c.get("metrics") or {}),
                        "error": c.get("error"),
                        "reportBuilt": False,
                    }
                    for c in sweep_res["cells"]
                ]
                await asyncio.to_thread(_write_parquet_rows, run_dir / "tables" / "cells.parquet", cell_rows)
                best = sweep_res.get("best") or {}
                best_idx = best.get("index")
                best_cell_row = (
                    sweep_res["cells"][best_idx]
                    if isinstance(best_idx, int) and 0 <= best_idx < len(sweep_res["cells"])
                    else None
                )
                best_metrics = dict((best_cell_row or {}).get("metrics") or {})
                if sweep_res.get("dsr"):
                    best_metrics["dsr"] = sweep_res["dsr"].get("dsr")
                best_metrics["combinations"] = sweep_res["total"]
                best_metrics["completed"] = sweep_res["completed"]
                best_metrics["failed"] = sweep_res["failed"]

                return dict(
                    effectiveSettings={**settings, "run": eff_run},
                    metrics=best_metrics,
                    warnings=md.funding_warnings if cfg.funding_enabled else [],
                    symbols=sym_meta,
                    tested=tested_span,
                    reportBuilt=False,
                    sweepSummary={
                        "axes": axes,
                        "metric": metric,
                        "totalCombos": sweep_res["total"],
                        "completedCount": sweep_res["completed"],
                        "failedCount": sweep_res["failed"],
                        "bestCell": best_idx,
                    },
                    assetClass=md.specs[0].asset_class if md.specs else None,
                )

            else:  # walk_forward
                axes = list(args.get("axes") or [])
                wf_unit = str(args.get("unit") or "month")
                wf_train = int(args.get("trainLength") if args.get("trainLength") is not None else args["trainMonths"])
                wf_test = int(args.get("testLength") if args.get("testLength") is not None else args["testMonths"])
                wf_window_type = str(args.get("windowType") or "rolling")
                wf_pick_by = str(args.get("pickBy") or "sharpe")
                wf_warmup = args.get("warmupBars")
                _emit_progress("walk_forward", 0, 1)

                def _run_wf():
                    wf_raw = run_walk_forward(
                        md,
                        axes,
                        cfg,
                        strategy_factory=lambda p: instantiate_strategy_from_source(
                            source_code, p, filename=entry_name, common_dir=common_dir
                        ),
                        window_type=wf_window_type,
                        unit=wf_unit,
                        train_length=wf_train,
                        test_length=wf_test,
                        warmup_bars=wf_warmup,
                        pick_by=wf_pick_by,
                        base_params=cfg.params,
                        include_run_result=True,
                    )
                    oos_res = wf_raw.pop("runResult")
                    oos_start_bar = int(wf_raw.get("oosStartBar") or 0)
                    oos_end_bar = int(wf_raw.get("oosEndBar") or md.n_bars)
                    report_cfg = dataclasses.replace(
                        cfg,
                        lightweight=False,
                        trade_from_bar=oos_start_bar,
                        risk_free_per_day=window_rates(md, cfg, oos_start_bar, oos_end_bar),
                    )
                    rep = build_report(
                        oos_res,
                        md,
                        report_cfg,
                        settings={**settings, "run": eff_run},
                        freeze_id=freeze_id,
                        until_latest=run_record["untilLatest"],
                        resolved_until=run_record["resolvedUntil"],
                        benchmark_prices=bench_prices,
                        benchmark_label=bench_label,
                        benchmark_mode=bench_mode,
                        risk_free_info=rf_info,
                    )
                    return wf_raw, oos_res, rep

                wf_res, oos_res, report = await asyncio.to_thread(_run_wf)
                await asyncio.to_thread(_persist_report_artifacts, run_dir, report)
                write_text_atomic(run_dir / "walk_forward.json", json.dumps(wf_res, ensure_ascii=False))
                await asyncio.to_thread(
                    _write_parquet_rows,
                    run_dir / "tables" / "windows.parquet",
                    wf_res.get("windows") or [],
                )

                wf_metrics = dict(report["work"]["stats"])
                wf_metrics["windows"] = len(wf_res.get("windows") or [])
                wf_metrics["efficiency"] = wf_res.get("efficiency")
                wf_metrics["handoffCosts"] = wf_res.get("totalHandoffCloseCost")
                wf_config = {
                    "axes": axes,
                    "windowType": wf_window_type,
                    "unit": wf_unit,
                    "trainLength": wf_train,
                    "testLength": wf_test,
                    "trainMonths": wf_train if wf_unit == "month" else None,
                    "testMonths": wf_test if wf_unit == "month" else None,
                    "warmupBars": wf_warmup,
                    "pickBy": wf_pick_by,
                }

                return dict(
                    effectiveSettings={**settings, "run": eff_run, "walkForward": wf_config},
                    metrics=wf_metrics,
                    closedPnls=report["closedPnls"],
                    warnings=oos_res.warnings,
                    symbols=sym_meta,
                    tested=tested_span,
                    reportBuilt=True,
                    assetClass=md.specs[0].asset_class if md.specs else None,
                )

    # ── On-Demand Analyses (lookahead / by_year / cost_sensitivity / expand_cell)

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

        # Lock the persistent cell before queue admission. A second caller
        # sees the first result even though workers have separate sandboxes.
        cell = args["cell"]
        directory = services.run_store.cell_dir(run["id"], cell)
        directory.parent.mkdir(parents=True, exist_ok=True)
        async with AsyncFileLock(directory.parent / f".cell-{cell}.lock", run_in_executor=False):
            report = directory / "report.json"
            if report.is_file() and (directory / "tables" / "daily.parquet").is_file():
                return self._cell_result(run, cell, json.loads(await asyncio.to_thread(report.read_bytes)))
            return await super().analyze_run(kind, args, run, services, call)

    async def analyze(self, kind, args, run, services):
        if kind not in ("lookahead", "by_year", "strategy_cost_sensitivity", "expand_cell"):
            raise ContractError("invalid_input", t("Unsupported strategy analysis: {kind}", kind=kind))

        freeze_id = run.get("freezeId")
        if not freeze_id:
            raise ContractError("unavailable", t("This run has no recorded freezeId to reproduce."))

        run_dir = services.run_store.run_dir(run["id"])
        if args.get("cell") is not None and kind != "expand_cell":
            run_dir = services.run_store.cell_dir(run["id"], args["cell"])
        entry_name = str(services.source / run["entry"])
        source_code = services.entry(run)
        common_dir = str(services.common)
        settings = dict(run["settings"])
        if run.get("effectiveSettings"):
            settings["run"] = run["effectiveSettings"]["run"]
        is_wf = run["runKind"] == "walk_forward"
        wf_params = (run.get("effectiveSettings") or {}).get("walkForward")
        if is_wf and wf_params is None:
            wpath = run_dir / "walk_forward.json"
            if wpath.is_file():
                wf_doc = json.loads(wpath.read_text(encoding="utf-8"))
                wf_params = {
                    "axes": wf_doc.get("axes") or [],
                    "windowType": wf_doc.get("windowType") or "rolling",
                    "unit": wf_doc.get("unit") or "month",
                    "trainLength": wf_doc.get("trainLength") or wf_doc.get("trainMonths") or 12,
                    "testLength": wf_doc.get("testLength") or wf_doc.get("testMonths") or 3,
                    "warmupBars": wf_doc.get("warmupBars"),
                    "pickBy": wf_doc.get("pickBy") or "sharpe",
                }
            else:
                raise ContractError("not_found", t("Walk-Forward parameters were not found for this run."))

        with services.freeze_store.lease(freeze_id):
            md, cfg, _, eff_run = await _load_run_inputs(
                freeze_id=freeze_id, settings=settings, bindings=run["bindings"], services=services,
                temp_signal=args.get("tempSignal"), allowed_temp_roots=[services.root])
            rf_val, rf_info = await strategy_inputs.resolve_risk_free_for_run(
                services.freeze_store, eff_run["riskFree"], md, cfg.annualization, freeze_id
            )
            cfg = dataclasses.replace(cfg, risk_free_per_day=rf_val)

            if kind == "expand_cell":
                if run.get("runKind") != "sweep":
                    raise ContractError("invalid_input", t("expand_cell is only supported for sweep runs."))
                cell_idx = int(args["cell"])
                sweep_path = Path(run["directory"]) / "sweep.json"
                if not sweep_path.is_file():
                    raise ContractError("not_found", t("Sweep data was not found for this run."))
                sweep_doc = json.loads(sweep_path.read_text(encoding="utf-8"))
                cells = sweep_doc.get("cells") or []
                if cell_idx < 0 or cell_idx >= len(cells):
                    raise ContractError("invalid_input", t("Cell index {cell} is out of range.", cell=cell_idx))
                cell_info = cells[cell_idx]
                if cell_info["state"] != "completed":
                    raise ContractError("conflict", t("This cell has no completed result and restorable parameters."))
                cell_params = dict(cell_info.get("params") or {})
                bench_prices, bench_label, bench_mode = await strategy_inputs.resolve_benchmark_for_run(
                    services.freeze_store, eff_run["benchmark"], md, freeze_id
                )

                def _build_cell_report() -> dict[str, Any]:
                    cell_cfg = dataclasses.replace(cfg, lightweight=False, params={**cfg.params, **cell_params})
                    strat = instantiate_strategy_from_source(
                        source_code, cell_cfg.params, filename=entry_name, common_dir=common_dir
                    )
                    eng = ClockEngine(md, strat, cell_cfg)
                    res = eng.run()
                    rep = build_report(
                        res,
                        md,
                        cell_cfg,
                        settings={**settings, "params": cell_cfg.params, "run": eff_run},
                        freeze_id=freeze_id,
                        until_latest=run.get("untilLatest", True),
                        resolved_until=run.get("resolvedUntil"),
                        benchmark_prices=bench_prices,
                        benchmark_label=bench_label,
                        benchmark_mode=bench_mode,
                        risk_free_info=rf_info,
                    )
                    cdir = services.run_store.cell_dir(run["id"], cell_idx)
                    _persist_report_artifacts(cdir, rep, cell=cell_idx, params=cell_params, reportBuilt=True)
                    return self._cell_result(run, cell_idx, {**rep, "params": cell_params})

                return await asyncio.to_thread(_build_cell_report)

            def _factory(p: dict[str, Any]) -> Any:
                return instantiate_strategy_from_source(source_code, p, filename=entry_name, common_dir=common_dir)

            if kind == "lookahead":
                if is_wf:
                    res = await asyncio.to_thread(run_walk_forward_lookahead_check, md, _factory, cfg, wf_params)
                else:
                    res = await asyncio.to_thread(run_lookahead_check, md, _factory, cfg)
                analyses_dir = run_dir / "analyses"
                analyses_dir.mkdir(parents=True, exist_ok=True)
                write_text_atomic(analyses_dir / "lookahead.json", json.dumps(res, ensure_ascii=False))
                return {
                    "runId": run["id"],
                    "kind": "lookahead",
                    "data": res,
                    "summary": build_run_summary_card(run, {"lookahead": res["status"]}),
                }

            if kind == "by_year":
                if is_wf:
                    def _wf_by_year():
                        wf_raw = run_walk_forward(
                            md,
                            list(wf_params.get("axes") or []),
                            cfg,
                            strategy_factory=_factory,
                            window_type=str(wf_params.get("windowType") or "rolling"),
                            unit=str(wf_params.get("unit") or "month"),
                            train_length=int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12),
                            test_length=int(wf_params.get("testLength") or wf_params.get("testMonths") or 3),
                            warmup_bars=wf_params.get("warmupBars"),
                            pick_by=str(wf_params.get("pickBy") or "sharpe"),
                            base_params=cfg.params,
                            include_run_result=True,
                        )
                        return run_walk_forward_by_year(wf_raw["runResult"], cfg, data=md)
                    res = await asyncio.to_thread(_wf_by_year)
                else:
                    derived_warmup = await asyncio.to_thread(
                        _derive_warmup_bars, md, _factory, [{}], cfg.params, args.get("warmupBars")
                    )
                    res = await asyncio.to_thread(run_by_year, md, _factory, cfg, warmup_bars=derived_warmup)
                analyses_dir = run_dir / "analyses"
                analyses_dir.mkdir(parents=True, exist_ok=True)
                write_text_atomic(analyses_dir / "by_year.json", json.dumps(res, ensure_ascii=False))
                return {
                    "runId": run["id"],
                    "kind": "by_year",
                    "data": res,
                    "summary": build_run_summary_card(run, {"years": len(res.get("years") or [])}),
                }

            # strategy_cost_sensitivity
            cost_multiples = args.get("costMultiples")
            capitals = args.get("capitals")
            if is_wf:
                res = await asyncio.to_thread(
                    run_walk_forward_cost_sensitivity,
                    md,
                    _factory,
                    cfg,
                    wf_params,
                    cost_multiples=cost_multiples,
                    capitals=capitals,
                )
            else:
                res = await asyncio.to_thread(
                    run_cost_sensitivity,
                    md,
                    _factory,
                    cfg,
                    cost_multiples=cost_multiples,
                    capitals=capitals,
                )
            analyses_dir = run_dir / "analyses"
            analyses_dir.mkdir(parents=True, exist_ok=True)
            write_text_atomic(analyses_dir / "strategy_cost_sensitivity.json", json.dumps(res, ensure_ascii=False))
            return {
                "runId": run["id"],
                "kind": "strategy_cost_sensitivity",
                "data": res,
                "summary": build_run_summary_card(
                    run,
                    {"scenarios": len(res.get("costMultiples") or []) + len(res.get("capitals") or [])},
                ),
            }

    # ── Read Parts & Tables ───────────────────────────────────────────────────

    async def read_run_part(
        self,
        part: str,
        args: dict[str, Any],
        run: dict[str, Any],
        services: Any,
        *,
        uncompacted: bool = False,
    ) -> dict[str, Any]:
        run_dir = services.run_store.run_dir(run["id"])
        cell = args.get("cell")

        if part == "monte_carlo":
            pnls = [float(x) for x in (run.get("closedPnls") or [])]
            if cell is not None:
                cpath = services.run_store.cell_dir(run["id"], int(cell)) / "report.json"
                if not cpath.is_file():
                    return {"runId": run["id"], "part": "monte_carlo", "cell": int(cell), "reportBuilt": False, "data": None}
                pnls = [float(x) for x in (json.loads(cpath.read_text(encoding="utf-8")).get("closedPnls") or [])]
            settings = run.get("effectiveSettings") or run["settings"]
            if not (settings.get("run") or {}).get("capital"):
                raise ContractError("unavailable", t("The project files for this run are no longer available."))
            capital = float(settings["run"]["capital"])
            simulations = int(args.get("simulations") or 500)
            seed = int(args.get("seed") if args.get("seed") is not None else 42)
            if simulations < 10 or simulations > 10_000:
                raise ContractError("invalid_input", t("simulations must be between 10 and 10,000."))
            mc = run_monte_carlo(pnls, capital, simulations=simulations, seed=seed)
            return {"runId": run["id"], "part": "monte_carlo", "data": mc, **mc}

        if part == "sweep":
            spath = run_dir / "sweep.json"
            if not spath.is_file():
                raise ContractError("not_found", t("Sweep data was not found for this run."))
            sweep_doc = json.loads(spath.read_text(encoding="utf-8"))
            selected = cell if cell is not None else run.get("selectedCell")
            if selected is not None:
                picked = sweep_doc["cells"][selected]
                picked["edges"] = sweep_edges(sweep_doc["axes"], picked["params"])
                near = sweep_neighbours(sweep_doc["axes"], sweep_doc["cells"], selected, sweep_doc["metric"])
                picked["neighbours"], picked["neighbourCount"] = near["mean"], near["ran"]
                picked["reportBuilt"] = (services.run_store.cell_dir(run["id"], selected) / "report.json").is_file()
            full_resp = {"runId": run["id"], "part": "sweep", "data": sweep_doc}
            if uncompacted:
                return full_resp
            if args.get("format") == "file":
                return await public_pages.complete_json(services.ctx, full_resp, "sweep.json")
            if ai_views.size(full_resp) <= ai_views.BUDGET:
                return full_resp
            cells = sweep_doc.get("cells") or []
            base_doc = {k: v for k, v in sweep_doc.items() if k != "cells"}
            kept_cells = ai_views.fit(
                cells,
                lambda subset: {
                    "runId": run["id"],
                    "part": "sweep",
                    "compact": True,
                    "data": {**base_doc, "cells": subset, "cellsTotal": len(cells), "cellsTruncated": True},
                },
                budget=ai_views.BUDGET,
            )
            compact_resp = {
                "runId": run["id"],
                "part": "sweep",
                "compact": True,
                "data": {**base_doc, "cells": kept_cells, "cellsTotal": len(cells), "cellsTruncated": len(kept_cells) < len(cells)},
            }
            if ai_views.size(compact_resp) <= ai_views.BUDGET:
                return compact_resp
            return await public_pages.complete_json(services.ctx, full_resp, "sweep.json")

        if part == "walk_forward":
            wpath = run_dir / "walk_forward.json"
            if not wpath.is_file():
                raise ContractError("not_found", t("Walk-Forward data was not found for this run."))
            wf_doc = json.loads(wpath.read_text(encoding="utf-8"))
            full_resp = {"runId": run["id"], "part": "walk_forward", "data": wf_doc}
            if uncompacted:
                return full_resp
            if args.get("format") == "file":
                return await public_pages.complete_json(services.ctx, full_resp, "walk_forward.json")
            if ai_views.size(full_resp) <= ai_views.BUDGET:
                return full_resp
            base_wf = {
                k: v for k, v in wf_doc.items()
                if k not in ("stitched", "stitchedDates", "stitchedCloseTimes")
            }
            base_wf["stitchedSummary"] = strategy_ai.series_of(wf_doc.get("stitched"))
            fitted = ai_views.fit_cap(
                lambda cap: {
                    "runId": run["id"],
                    "part": "walk_forward",
                    "compact": True,
                    "data": strategy_ai.lean(base_wf, cap),
                },
                budget=ai_views.BUDGET,
            )
            if fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET:
                return fitted
            return await public_pages.complete_json(services.ctx, full_resp, "walk_forward.json")

        if part in ("lookahead", "by_year", "strategy_cost_sensitivity"):
            parent = services.run_store.cell_dir(run["id"], cell) if cell is not None else run_dir
            apath = parent / "analyses" / f"{part}.json"
            if not apath.is_file():
                return {"runId": run["id"], "part": part, "data": {"computed": False}}
            doc = json.loads(apath.read_text(encoding="utf-8"))
            resp = {"runId": run["id"], "part": part, "data": doc}
            if uncompacted:
                return resp
            if ai_views.size(resp) <= ai_views.BUDGET:
                return resp
            fitted = ai_views.fit_cap(
                lambda cap: {"runId": run["id"], "part": part, "compact": True, "data": strategy_ai.lean(doc, cap)},
                budget=ai_views.BUDGET,
            )
            if fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET:
                return fitted
            return await public_pages.complete_json(services.ctx, resp, f"{part}.json")

        # Report / section reading (supports sweep cell expansion guard)
        if cell is not None:
            cpath = services.run_store.cell_dir(run["id"], int(cell)) / "report.json"
            if not cpath.is_file():
                return {
                    "runId": run["id"],
                    "part": part,
                    "cell": int(cell),
                    "reportBuilt": False,
                    "data": None,
                }
            report_doc = json.loads(cpath.read_text(encoding="utf-8"))
        else:
            rpath = run_dir / "report.json"
            if rpath.is_file():
                report_doc = json.loads(rpath.read_text(encoding="utf-8"))
            else:
                sections_inline = run.get("sections") or {}
                if part in sections_inline:
                    return await project_run_part(
                        {"runId": run["id"], "part": part, "data": sections_inline[part]},
                        args,
                        services,
                        file_name=f"{part}.json",
                        uncompacted=uncompacted,
                    )
                raise ContractError("not_found", t("This run has no report yet."))

        if part == "work":
            work_doc = dict(report_doc.get("work") or {})
            if "byInstrument" not in work_doc:
                inst_rows = ((report_doc.get("sections") or {}).get("instruments") or {}).get("rows")
                if isinstance(inst_rows, list):
                    work_doc["byInstrument"] = inst_rows
            full_resp = {
                "runId": run["id"],
                "part": "work",
                "reportBuilt": True,
                "data": work_doc,
            }

            def _compact_work() -> dict[str, Any] | None:
                base_work = {
                    k: v
                    for k, v in work_doc.items()
                    if k not in ("equity", "drawdown", "benchmark", "plots")
                }
                base_work["equitySummary"] = strategy_ai.series_of(work_doc.get("equity"))
                base_work["drawdownSummary"] = strategy_ai.series_of(work_doc.get("drawdown"))
                base_work["benchmarkSummary"] = strategy_ai.series_of(work_doc.get("benchmark"))
                if isinstance(work_doc.get("plots"), list):
                    base_work["plots"] = [
                        {
                            "name": p.get("name"),
                            "pane": p.get("pane"),
                            "style": p.get("style"),
                            "points": len(p.get("values") or []),
                        }
                        for p in work_doc["plots"]
                        if isinstance(p, dict)
                    ]
                return ai_views.fit_cap(
                    lambda cap: {
                        "runId": run["id"],
                        "part": "work",
                        "reportBuilt": True,
                        "compact": True,
                        "data": strategy_ai.lean(base_work, cap),
                    },
                    budget=ai_views.BUDGET,
                )

            return await project_run_part(
                full_resp,
                args,
                services,
                file_name="work.json",
                uncompacted=uncompacted,
                compact_builder=_compact_work,
            )

        if part == "results":
            raw_compare = args.get("compareTo")
            compare_ids: list[str] = []
            if isinstance(raw_compare, str) and raw_compare.strip():
                compare_ids = [raw_compare.strip()]
            elif isinstance(raw_compare, list):
                compare_ids = [str(cid).strip() for cid in raw_compare if str(cid).strip()]
            seen_ids: set[str] = {run["id"]}
            compared: list[dict[str, Any]] = []
            base_settings = run.get("effectiveSettings") or run["settings"]
            badge = run.get("lookaheadBadge")
            if cell is not None:
                analysis_file = cpath.parent / "analyses" / "lookahead.json"
                badge = json.loads(analysis_file.read_text(encoding="utf8")) if analysis_file.is_file() else None
            base_data = base_settings.get("data") or {}
            base_params = base_settings.get("params") or {}
            base_run_cfg = base_settings.get("run") or {}
            for other_id in compare_ids:
                if other_id in seen_ids:
                    continue
                seen_ids.add(other_id)
                if len(compared) >= 3:
                    break
                other_run = services.run_store.get(other_id)
                other_rpath = services.run_store.run_dir(other_run["id"]) / "report.json"
                other_doc = json.loads(other_rpath.read_text(encoding="utf-8")) if other_rpath.is_file() else {}
                other_sections = other_doc.get("sections") or {}
                other_summary = other_sections.get("summary") or {}
                other_trades = other_sections.get("trades") or {}
                other_rows = {
                    row["name"]: row.get("run")
                    for row in (other_summary.get("returnStatistics") or [])
                    if isinstance(row, dict) and row.get("name")
                }
                other_settings = other_run.get("effectiveSettings") or other_run["settings"]
                other_data = other_settings.get("data") or {}
                diffs: list[str] = []
                if (
                    (base_data.get("start") or base_data.get("since")) != (other_data.get("start") or other_data.get("since"))
                    or (base_data.get("end") or base_data.get("until")) != (other_data.get("end") or other_data.get("until"))
                ):
                    diffs.append(t("period"))
                if base_data.get("timeframe") != other_data.get("timeframe"):
                    diffs.append(t("timeframe"))
                if (
                    base_data.get("symbol") != other_data.get("symbol")
                    or base_data.get("symbols") != other_data.get("symbols")
                    or base_data.get("list") != other_data.get("list")
                    or base_data.get("index") != other_data.get("index")
                ):
                    diffs.append(t("instruments"))
                if base_params != (other_settings.get("params") or {}):
                    diffs.append(t("parameters"))
                if base_run_cfg.get("capital") != (other_settings.get("run") or {}).get("capital"):
                    diffs.append(t("capital"))
                compared.append({
                    "runId": other_run["id"],
                    "number": int(other_run.get("number") or 0),
                    "label": f"#{other_run.get('number') or '?'}",
                    "stats": (other_doc.get("work") or {}).get("stats") or other_run.get("stats"),
                    "rows": other_rows,
                    "against": other_summary.get("againstBenchmark") or {},
                    "tradeStats": (other_trades.get("split") or {}).get("all") or {},
                    "whatDiffers": diffs,
                })
            full_data: dict[str, Any] = {
                "toc": report_doc.get("toc") or [],
                "sections": report_doc.get("sections") or {},
                "work": report_doc.get("work") or {},
                "lookaheadBadge": badge,
            }
            if compared:
                full_data["compared"] = compared
            full_resp = {
                "runId": run["id"],
                "part": "results",
                "reportBuilt": True,
                "data": full_data,
            }
            if uncompacted:
                return full_resp
            if args.get("format") == "file":
                return await public_pages.complete_json(services.ctx, full_resp, "results.json")
            if ai_views.size(full_resp) <= ai_views.BUDGET:
                return full_resp
            compact = strategy_ai.compact_report_for_ai(report_doc, budget=ai_views.BUDGET - 400)
            compact_data: dict[str, Any] = {
                **compact,
                "lookaheadBadge": badge,
            }
            if compared:
                compact_data["compared"] = compared
            compact_resp = {
                "runId": run["id"],
                "part": "results",
                "reportBuilt": True,
                "compact": True,
                "data": compact_data,
            }
            if ai_views.size(compact_resp) <= ai_views.BUDGET:
                return compact_resp
            return await public_pages.complete_json(services.ctx, full_resp, "results.json")

        if part in SECTION_IDS:
            sections = report_doc.get("sections") or {}
            sec_data = sections.get(part)
            resp = {
                "runId": run["id"],
                "part": part,
                "reportBuilt": True,
                "data": sec_data,
            }
            if uncompacted:
                return resp
            if args.get("format") == "file":
                return await public_pages.complete_json(services.ctx, resp, f"{part}.json")
            if ai_views.size(resp) <= ai_views.BUDGET:
                return resp
            fitted = ai_views.fit_cap(
                lambda cap: {
                    "runId": run["id"],
                    "part": part,
                    "reportBuilt": True,
                    "compact": True,
                    "data": strategy_ai.lean(sec_data, cap),
                },
                budget=ai_views.BUDGET,
            )
            if fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET:
                return fitted
            return await public_pages.complete_json(services.ctx, resp, f"{part}.json")

        return await super().read_run_part(part, args, run, services)

    async def read_run_table(self, table: str, args: dict[str, Any], run: dict[str, Any], services: Any) -> dict[str, Any]:
        if table not in ALLOWED_TABLES:
            raise ContractError("invalid_input", t("Table '{table}' is not available for strategy runs.", table=table))
        return await public_pages.run_table(services, run, table, args)

    async def build_chart_layer(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        return await build_chart_layer(run, args, services)

    # ── Snapshot Library Publish & Offline Rerun ──────────────────────────────

    async def publish_from_run(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        if run["state"] != COMPLETED:
            raise ContractError("invalid_input", t("Only completed strategy runs can be published as snapshots."))

        run_dir = services.run_store.run_dir(run["id"])
        cell = args.get("cell")
        target_dir = services.run_store.cell_dir(run["id"], int(cell)) if cell is not None else run_dir
        daily_path = target_dir / "tables" / "daily.parquet"
        if not daily_path.is_file():
            raise ContractError("not_found", t("This run has no daily returns table to publish."))

        daily_df = await asyncio.to_thread(pd.read_parquet, daily_path)
        if daily_df.empty:
            raise ContractError("invalid_input", t("Cannot publish an empty strategy returns series."))

        report_path = target_dir / "report.json"
        if cell is not None and not report_path.is_file():
            raise ContractError("unavailable", t("Expand this cell before publishing."))
        report_doc = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else None
        work = (report_doc or {}).get("work") or {}
        insts = work.get("instruments") or ((run.get("symbols") or {}).get("instruments") or [])
        currencies = {inst.get("currency") for inst in insts if inst.get("currency")}
        calendars = [inst.get("calendarId") for inst in insts if inst.get("calendarId")]
        eff_run = (run.get("effectiveSettings") or run.get("settings") or {}).get("run") or {}
        base_currency = work.get("currency") or eff_run.get("currency") or (next(iter(currencies)) if len(currencies) == 1 else None)
        base_calendar = calendars[0] if calendars else None
        if (not base_currency or not base_calendar
                or "closeTime" not in daily_df or daily_df["closeTime"].isna().any()):
            raise ContractError("unavailable", t("The report lacks a verified currency, calendar or availability time."))
        currency = str(base_currency)
        calendar_id = str(base_calendar)
        # Earlier completed reports recorded one timestamp under closeTime.
        available = daily_df["availableAt"] if "availableAt" in daily_df else daily_df["closeTime"]
        if available.isna().any() or (available < daily_df["closeTime"]).any():
            raise ContractError("unavailable", t("The report lacks a verified currency, calendar or availability time."))
        avail_series = pd.to_datetime(available, unit="ms", utc=True)
        if ((work.get("costs") or {}).get("incomplete")
                or any(w.get("code") == "funding_gap" for w in run.get("warnings", []))):
            raise ContractError("unavailable", t("This run has incomplete settlement data."))
        out_df = pd.DataFrame({
            "date": daily_df["date"].astype("string"),
            "value": pd.to_numeric(daily_df["return"], errors="coerce").astype("float64"),
            "equity": pd.to_numeric(daily_df["equity"], errors="coerce").astype("float64"),
            "availableAt": avail_series,
        })

        return services.library.publish_from_frame(
            kind="strategy_returns",
            values=out_df,
            source_kind="strategy_run",
            workspace_id=run["workspaceId"],
            name=args.get("name") or run.get("name"),
            item_id=args.get("itemId"),
            object_id=run.get("objectId"),
            run_id=run["id"],
            freeze_id=run.get("freezeId"),
            currency=currency,
            calendar_id=calendar_id,
            net_of_cost=True,
            meta={
                "settings": {**run["settings"], "run": (run.get("effectiveSettings") or run["settings"])["run"]},
                "entry": run.get("entry") or self.default_entry,
                "cell": cell,
                "metrics": work.get("stats") or run.get("metrics") or {},
                "note": args.get("note"),
            },
            source_dir=run_dir / "source",
            report=report_doc,
        )
