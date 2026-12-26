"""Signal Research run execution, artifact persistence, lookahead analysis, and snapshot publication.

Connects ``SignalAdapter`` to the unified 3-stage ``native.signal_engine`` pipeline,
the global read-only freeze layer (``data_freeze.py``), the unified ``RunStore``, and
the 3-table immutable ``LibraryStore``.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native.market_facts import column_aliases, released_indices
from ..native.signal_engine import (
    SignalPanel,
    check_signal_lookahead,
    evaluate_signal,
    execute_signal_code,
    generate_formula,
    generate_multi_factor,
    generate_tabular_ml,
    parse_industry_extra,
    parse_shares_extra,
    preprocess_cross_section,
)
from ..native.signal_engine.evaluator import _format_bar_dates
from ..native.signal_values import align_signal_values, expiry_ms
from .allocation_prep import money
from .data_freeze import universe_request
from .object_params import check_project_inputs
from .public_runs import build_run_summary_card
from .research_calendar import require_clocks
from .run_flow import COMPLETED
from .signal_settings import resolve


def _align_causal_extra_matrix(
    extra: dict[str, Any] | None,
    panel: SignalPanel,
    value_keys: tuple[str, ...],
) -> np.ndarray | None:
    """Align a frozen derivative or derived_value extra into a causal (T, N) float64 array."""
    if not isinstance(extra, dict):
        return None
    by_inst = extra.get("byInstrument")
    if not isinstance(by_inst, dict) or not by_inst:
        return None
    aliases = column_aliases(panel.info.get("instruments") or [], panel.columns)
    grid = np.full(panel.shape, np.nan, dtype=np.float64)
    any_val = False
    for key, rows in by_inst.items():
        if not isinstance(rows, list) or not rows:
            continue
        target_cols = (
            list(range(panel.shape[1]))
            if key == "__global__"
            else ([aliases[str(key)]] if str(key) in aliases else [])
        )
        if not target_cols:
            continue
        parsed: list[tuple[int, float]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            ts = int(row.get("knownAt") or row.get("time") or 0)
            val = None
            for vk in value_keys:
                if vk in row and row[vk] is not None:
                    fv = float(row[vk])
                    if np.isfinite(fv):
                        val = fv
                        break
            if val is not None:
                parsed.append((ts, val))
        if not parsed:
            continue
        parsed.sort(key=lambda item: item[0])
        times = np.asarray([p[0] for p in parsed], dtype=np.int64)
        vals = np.asarray([p[1] for p in parsed], dtype=np.float64)
        pos = released_indices(times, panel.close_times)
        aligned = np.where(pos >= 0, vals[np.maximum(pos, 0)], np.nan)
        for c_idx in target_cols:
            grid[:, c_idx] = aligned
            any_val = True
    return grid if any_val else None


def _apply_panel_fx(panel: SignalPanel, info: dict, fx: dict | None) -> None:
    codes = [money(inst.get("currency") or inst.get("quote")) for inst in info["instruments"]]
    if len(set(codes)) <= 1:
        return
    cutoff = np.where(np.isfinite(panel.fields["raw_close"]), panel.bar_closes, -1).max(axis=1)
    by_inst = (fx or {}).get("byInstrument") or {}
    for j, code in enumerate(codes):
        if code == "USD":
            continue
        cand_keys = [f"FX:{code}_USD"]
        if code in ("CNH", "CNY"):
            cand_keys.append("FX:CNY_USD" if code == "CNH" else "FX:CNH_USD")
        key = next((k for k in cand_keys if k in by_inst), None)
        if key is None:
            raise ContractError("no_data", t("No exchange rate is available for {code} and USD.", code=code))
        leg = by_inst[key]
        rows = leg["rows"]
        pos = released_indices([r["knownAt"] for r in rows], cutoff)
        if not rows or ((pos < 0) & np.isfinite(panel.fields["raw_close"][:, j])).any():
            raise ContractError("no_data", t("No exchange rate is available for {code} and USD.", code=code))
        quote = np.asarray([r["close"] for r in rows])[np.maximum(pos, 0)]
        panel.fx[:, j] = np.where(pos < 0, np.nan, 1 / quote if leg["invert"] else quote)


def _attach_panel_extras(
    panel: SignalPanel,
    industry_extra,
    shares_extra,
    deriv_extras: dict,
    *,
    ca_extra: dict[str, Any] | None = None,
) -> None:
    if industry_extra is not None:
        panel.industry = parse_industry_extra(
            industry_extra, panel.dates, panel.columns, panel.info, close_times=panel.close_times,
        )
    if shares_extra is not None:
        panel.shares = parse_shares_extra(
            shares_extra, panel.dates, panel.columns, panel.info, close_times=panel.close_times,
            ca_extra=ca_extra,
        )
    from .run_data_plan import DERIVATIVE_SIGNAL_VALUE_KEYS

    for dkind, vkeys in DERIVATIVE_SIGNAL_VALUE_KEYS.items():
        mat = _align_causal_extra_matrix(deriv_extras.get(dkind), panel, vkeys)
        if mat is not None:
            panel.fields[dkind] = mat
    derived_blob = (deriv_extras.get("derived_value") or {}).get("byInstrument")
    if isinstance(derived_blob, dict):
        for alias, spec_payload in derived_blob.items():
            mat = _align_causal_extra_matrix(spec_payload, panel, ("value",))
            if mat is not None:
                panel.fields[f"derived.{alias}"] = mat


def _load_freeze_panel(
    services,
    freeze_id: str,
    *,
    adjustment: str = "split_dividend",
    membership_root=None,
    requested_metrics: list[str] | tuple[str, ...] | set[str] | None = None,
) -> SignalPanel:
    """Load frozen bars + info + optional industry/shares/financials/derivative/derived extras into a ``SignalPanel``."""
    from ..native.fundamentals import align_fundamentals_panel, build_fundamentals_dataset

    deriv_kinds = (
        "open_interest", "long_short_account_ratio", "top_trader_account_ratio",
        "top_trader_position_ratio", "taker_volume", "derived_value",
    )
    with services.freeze_store.lease(freeze_id):
        bars, info = services.freeze_store.read_bars(freeze_id)
        require_clocks(info, bars)
        industry_extra = services.freeze_store.read_extra(freeze_id, "industry")
        extras_meta = info.get("extras") or {}
        if hasattr(services.freeze_store, "read_shares_extra"):
            shares_extra: Any = services.freeze_store.read_shares_extra(freeze_id, info=info)
        else:
            sh_meta = extras_meta.get("shares")
            if isinstance(sh_meta, dict) and sh_meta.get("format") == "parquet":
                shares_extra = services.freeze_store.read_extra_table(freeze_id, "shares")
            else:
                shares_extra = services.freeze_store.read_extra(freeze_id, "shares")
        fx = services.freeze_store.read_extra(freeze_id, "fx")
        ca_extra = services.freeze_store.read_extra(freeze_id, "corporate_actions")
        fin_table = (
            services.freeze_store.read_extra_table(freeze_id, "financials")
            if "financials" in extras_meta
            else None
        )
        deriv_extras = {kind: services.freeze_store.read_extra(freeze_id, kind) for kind in deriv_kinds}

    panel = SignalPanel.from_bars(bars, info, adjustment=adjustment)
    _apply_panel_fx(panel, info, fx)
    if (info.get("requested") or {}).get("byCode") and membership_root is not None:
        from .code_universe import membership

        ids = {item["column"]: item["instrumentId"] for item in info["instruments"]}
        mask = membership(membership_root, panel.close_times, [ids[col] for col in panel.columns])
        panel.raw_member &= mask
        panel.member &= mask
    _attach_panel_extras(panel, industry_extra, shares_extra, deriv_extras, ca_extra=ca_extra)
    if fin_table is not None:
        fin_dataset = build_fundamentals_dataset(
            financials_table=fin_table,
            info=info,
            shares_extra=shares_extra,
            ca_extra=ca_extra,
            fx_extra=fx,
        )
        fin_grids, fin_meta = align_fundamentals_panel(
            fin_dataset,
            columns=panel.columns,
            bar_closes_ms=panel.bar_closes,
            close_times_ms=panel.close_times,
            raw_close=panel.fields["raw_close"],
            requested_metrics=requested_metrics,
        )
        for key, grid in fin_grids.items():
            panel.fields[key] = grid
        panel.fundamentals_meta = fin_meta
    return panel


def _align_library_version_to_panel(services, version_id: str, panel: SignalPanel) -> tuple[str, np.ndarray]:
    item, _ = services.library.store.require_kind(version_id, {"signal"})
    frame = services.library.store.read_values_frame(version_id)
    aliases = column_aliases(panel.info["instruments"], panel.columns)
    if "field" in frame and frame["field"].nunique() > 1:
        raise ContractError("invalid_input", t("Use a snapshot with one signal field."))
    grid = align_signal_values(frame, panel.close_times * 1_000_000, aliases, panel.shape[1],
                               first_open_ns=int(panel.open_times[0]) * 1_000_000)
    grid[~panel.member] = np.nan
    return item["name"], grid


def _upstream(services, settings, panel):
    factors = {}
    if settings["mode"] in ("multi_factor", "tabular_ml"):
        for idx, item in enumerate(settings["params"].get("inputs") or []):
            name, values = _align_library_version_to_panel(services, item["versionId"], panel)
            factors[f"{item.get('name') or name} #{idx + 1}"] = values
    for key, vid in settings.get("libraryInputs", {}).items():
        _, values = _align_library_version_to_panel(services, vid, panel)
        panel.library[key] = values
        if settings["mode"] == "tabular_ml":
            factors[key] = values
    return factors


def _collect_signal_extras(run: dict, settings: dict, data_cfg: dict) -> list[str]:
    extras = set(data_cfg.get("extras") or [])
    mode = str(settings.get("mode") or "formula")
    resolved = resolve(settings, mode)
    run_cfg, params_cfg = resolved["run"], resolved["params"]
    code_text = None
    if mode == "code" and run.get("directory"):
        base_dir = Path(run["directory"])
        source_dir = (base_dir / "source") if (base_dir / "source").is_dir() else base_dir
        code_text = CAP.read_project_python_source(source_dir) or None
    probe_cfg = {
        "mode": mode,
        "formula": settings.get("formula") or "",
        "labelFormula": params_cfg.get("labelFormula") or "",
        "neutralize": run_cfg.get("neutralize") or "none",
        "params": params_cfg,
        "data": data_cfg,
    }
    extras.update(CAP.required_signal_extras(probe_cfg, code_text=code_text))
    if mode == "tabular_ml" and "styles" in str(params_cfg.get("featureSet") or ""):
        extras.update(("industry", "shares"))
    if data_cfg.get("universe") == "code":
        extras.update(("shares", "st", "fx"))
    formula_text = str(settings.get("formula") or "")
    for dkind in (
        "open_interest", "long_short_account_ratio", "top_trader_account_ratio",
        "top_trader_position_ratio", "taker_volume",
    ):
        if f"${dkind}" in formula_text or (code_text and dkind in code_text):
            extras.add(dkind)
    if data_cfg.get("derivedSeries"):
        extras.add("derived_value")
    return sorted(extras)


def _requested_signal_metrics(settings: dict[str, Any], mode: str) -> list[str] | None:
    """Extract only the fundamental metrics referenced by formula/tabular_ml runs (None for code mode)."""
    if mode == "code":
        return None
    from ..native.fundamentals import STANDARD_FINANCIAL_SET

    fields: set[str] = set()
    fields |= CAP.detect_formula_fields(str(settings.get("formula") or ""))
    params = settings.get("params") or {}
    if isinstance(params, dict):
        if isinstance(params.get("labelFormula"), str):
            fields |= CAP.detect_formula_fields(params["labelFormula"])
        custom = params.get("customFormulas")
        if isinstance(custom, dict):
            for expr in custom.values():
                if isinstance(expr, str):
                    fields |= CAP.detect_formula_fields(expr)
        elif isinstance(custom, list):
            for item in custom:
                if isinstance(item, str):
                    fields |= CAP.detect_formula_fields(item)
                elif isinstance(item, dict) and isinstance(item.get("formula"), str):
                    fields |= CAP.detect_formula_fields(item["formula"])
    used = {f for f in fields if f in STANDARD_FINANCIAL_SET or f.startswith("raw_fin.")}
    for spec in ((settings.get("data") or {}).get("rawFinancials") or ()):
        if isinstance(spec, dict) and spec.get("alias"):
            used.add(f"raw_fin.{str(spec['alias']).strip()}")
    return sorted(used) if used else None


async def prepare_signal(run, args, services, call) -> str:
    """Reuse an existing valid ``freezeId`` or materialize a fresh freeze via ``FreezeService``."""
    settings = run["settings"]
    freeze_id = settings.get("freezeId") or (settings.get("data") or {}).get("freezeId")
    if freeze_id:
        if services.freeze_store.get(freeze_id) is None:
            raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=freeze_id))
        return str(freeze_id)
    from .run_data_plan import build_run_data_plan

    args_dict = args if isinstance(args, dict) else {}
    data_cfg = dict(settings.get("data") or {})
    if args_dict.get("filingDateMode") is not None:
        data_cfg["filingDateMode"] = args_dict["filingDateMode"]
    if args_dict.get("rawFinancials") is not None:
        data_cfg["rawFinancials"] = args_dict["rawFinancials"]
    cache_only = bool(args_dict.get("cacheOnly") or data_cfg.get("cacheOnly"))
    plan = build_run_data_plan(
        data_cfg=data_cfg,
        run_cfg=settings.get("run") or {},
        object_kind="signal",
        resolved_source=args_dict.get("resolvedSource") or args_dict.get("source"),
        depth_conflict_resolution=args_dict.get("depthConflictResolution"),
        cache_only=cache_only,
    )
    extras = _collect_signal_extras(run, settings, data_cfg)
    res = await services.freeze.freeze_bars(
        **universe_request(data_cfg),
        timeframe=plan.timeframe,
        start=plan.start or "2020-01-01",
        end=plan.end,
        signal=settings["run"],
        extras=extras,
        derived_series=list(plan.derived_series) or None,
        filing_date_mode=plan.filing_date_mode,
        raw_financials=list(plan.raw_financials) or None,
        export=False,
        call=call,
        source=plan.source,
        replace_source=plan.replace_source,
        cache_only=plan.cache_only,
    )
    return str(res["freezeId"])


def _eligible(panel, run):
    filters = run["filters"]
    min_keep = max(int(run.get("groups") or 5), int(run.get("minNames") or 5))
    panel.eligible, _ = panel.filter_mask(
        filter_halted=filters["halted"],
        new_listing_days=filters["newListingDays"],
        illiquid_percentile=filters["illiquidPercentile"],
        min_keep=min_keep,
    )
    return panel.eligible


def _model(panel, params, upstream, fwd, decisions, settlement, *, preflight=False):
    return generate_tabular_ml(
        panel, fwd, decisions, settlement, panel.eligible,
        algorithm=params["algorithm"], feature_set=params["featureSet"],
        only_columns=params.get("onlyColumns"), custom_formulas=params.get("customFormulas"),
        label_formula=params.get("labelFormula"), library_features=upstream,
        train_bars=params["trainBars"], val_bars=params["valBars"], test_bars=params["testBars"],
        step_bars=params.get("stepBars"), expanding=params["expanding"], hyperparams=params.get("hyperparams"),
        seed=params["seed"], preflight=preflight,
    )


def _execute_signal_pipeline(
    panel: SignalPanel,
    *,
    mode: str,
    settings: dict[str, Any],
    code_source: str | None,
    upstream_factors: dict[str, np.ndarray],
) -> dict[str, Any]:
    """Run Stages 1 -> 2 -> 3 synchronously (executed in worker thread)."""
    settings = resolve(settings, mode)
    run_cfg, params_cfg = settings["run"], settings["params"]
    return_clock, holding, delay = run_cfg["returnClock"], run_cfg["holding"], run_cfg["delay"]
    eligible = _eligible(panel, run_cfg)
    fwd_returns, decision_times, settlement_times = panel.forward_returns(
        holding=holding, delay=delay, return_clock=return_clock,
    )
    extremes, scale, neutralize_mode = run_cfg["extremes"], run_cfg["scale"], run_cfg["neutralize"]

    if mode == "formula":
        formula_text = settings.get("formula") or ""
        gen = generate_formula(
            panel,
            formula_text,
            eligible,
            extremes=extremes,
            scale=scale,
            neutralize_mode=neutralize_mode,
        )
    elif mode == "multi_factor":
        gen = generate_multi_factor(
            panel,
            upstream_factors,
            fwd_returns,
            eligible,
            delay=delay,
            holding=holding,
            return_clock=return_clock,
            settlement_times=settlement_times,
            weighting=params_cfg["weighting"],
            window=params_cfg["window"],
            min_valid_days=params_cfg["minValidDays"],
            negative_ic=params_cfg["negativeIc"],
            min_coverage=params_cfg["minCoverage"],
            pre_extremes=extremes,
            pre_scale=scale,
            pre_neutralize=neutralize_mode,
            post_scale=params_cfg["postScale"],
        )
    elif mode == "tabular_ml":
        gen = _model(panel, params_cfg, upstream_factors, fwd_returns, decision_times, settlement_times)
        if extremes != "none" or scale != "none" or neutralize_mode != "none":
            gen["raw"] = gen["signal"].copy()
            gen["signal"] = preprocess_cross_section(
                gen["signal"],
                eligible,
                extremes=extremes,
                scale=scale,
                neutralize_mode=neutralize_mode,
                panel=panel,
            )
    elif mode == "code":
        if not code_source:
            raise ValueError("Signal code mode requires a source file defining compute(data).")
        raw_sig = execute_signal_code(code_source, panel, params=params_cfg)
        sig = preprocess_cross_section(
            raw_sig,
            eligible,
            extremes=extremes,
            scale=scale,
            neutralize_mode=neutralize_mode,
            panel=panel,
        )
        gen = {"mode": "code", "raw": raw_sig, "signal": sig}
    else:
        raise ValueError(f"Unsupported signal mode: {mode!r}")

    if not np.isfinite(gen["signal"]).any():
        raise ValueError(t("No usable scores. Check the data, filters and lookback."))
    ev = evaluate_signal(
        panel,
        gen["signal"],
        fwd_returns,
        holding=holding,
        delay=delay,
        return_clock=return_clock,
        n_groups=run_cfg["groups"],
        cost_bps=run_cfg["costBps"],
        borrow_pct=run_cfg["borrowPct"],
        generator_extra=gen,
        settings_snapshot=settings,
    )
    return {"forward": fwd_returns, "generator": gen, "evaluation": ev, "panel": panel, "returnClock": return_clock}


def _persist_signal_artifacts(run_dir: Path, pipeline_out: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Write the durable numeric tables. The run owns the report projection."""
    tables_dir = run_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)

    panel: SignalPanel = pipeline_out["panel"]
    gen = pipeline_out["generator"]
    ev = pipeline_out["evaluation"]
    sig = gen["signal"]

    ev["dailyTable"].to_parquet(tables_dir / "daily.parquet", index=False)

    # Expiry is computed from the expected calendar, including omissions. The
    # evaluation table is the only table carrying future outcomes.
    rows, cols = np.nonzero(np.isfinite(sig))
    inst_ids = np.array([i["instrumentId"] for i in panel.info["instruments"]])
    expiry = np.column_stack([expiry_ms(panel, j) for j in range(panel.shape[1])])
    values = pd.DataFrame({
        "date": np.asarray(_format_bar_dates(panel))[rows],
        "instrument": inst_ids[cols],
        "symbol": np.asarray(panel.columns)[cols],
        "value": sig[rows, cols],
        "barOpenAt": pd.to_datetime(panel.bar_opens[rows, cols], unit="ms", utc=True),
        "availableAt": pd.to_datetime(panel.close_times[rows], unit="ms", utc=True),
        "validUntil": pd.to_datetime(expiry[rows, cols], unit="ms", utc=True),
    })
    values.to_parquet(tables_dir / "values.parquet", index=False, row_group_size=8192)
    values["forwardReturn"] = pipeline_out["forward"][rows, cols]
    if "sourceWindow" in gen:
        values["sourceWindow"] = gen["sourceWindow"][rows]
    values.sort_values(["date", "value"], ascending=[True, False], inplace=True)
    values.to_parquet(tables_dir / "crossSection.parquet", index=False, row_group_size=8192)

    if gen.get("windows"):
        pd.DataFrame(gen["windows"]).to_parquet(tables_dir / "windows.parquet", index=False)

    warnings_out: list[dict[str, Any]] = []
    ic_tab = ev["tabs"]["ic"]
    if ic_tab.get("constantDayNotice"):
        warnings_out.append({"kind": "constant_predictions", "message": ic_tab["constantDayNotice"]})
    if panel.stale_removed:
        warnings_out.append({
            "kind": "stale_symbols_removed",
            "symbols": sorted(panel.stale_removed.keys()),
            "message": t("{count} symbol(s) removed after >= 20 trading days without updates.", count=len(panel.stale_removed)),
        })
    if panel.delisted_last_bar:
        warnings_out.append({
            "kind": "delisted_symbols",
            "symbols": sorted(panel.delisted_last_bar.keys()),
            "message": t("{count} delisted symbol(s) settled at last valid close.", count=len(panel.delisted_last_bar)),
        })
    return ev["metrics"], warnings_out


async def compute_signal(record, args, services):
    mode = record["settings"]["mode"]
    settings = resolve(record["settings"], mode)
    if mode == "code":
        check_project_inputs(services.source, record["entry"], settings["params"])
    freeze_id = record["freezeId"]
    coverage = services.freeze_store.get(freeze_id)["meta"].get("coverage") or {}
    run_dir = services.run_store.run_dir(record["id"])
    req_metrics = _requested_signal_metrics(settings, mode)
    panel = await asyncio.to_thread(
        _load_freeze_panel,
        services,
        freeze_id,
        membership_root=services.root,
        adjustment=settings["data"]["adjustment"],
        requested_metrics=req_metrics,
    )

    upstream_factors = await asyncio.to_thread(_upstream, services, settings, panel)
    code_source = services.entry(record) if mode == "code" else None
    pipeline_out = await asyncio.to_thread(
        _execute_signal_pipeline,
        panel,
        mode=mode,
        settings=settings,
        code_source=code_source,
        upstream_factors=upstream_factors,
    )
    metrics, warnings_out = await asyncio.to_thread(_persist_signal_artifacts, run_dir, pipeline_out)

    symbols_info = {
        "requested": coverage.get("requested", len(panel.columns)),
        "used": len(panel.columns),
        "dropped": coverage.get("droppedSample") or [],
        "instruments": panel.info.get("instruments") or [],
    }
    return {"metrics": metrics, "symbols": symbols_info, "warnings": warnings_out,
            "sections": pipeline_out["evaluation"]["tabs"], "effectiveSettings": settings}


async def analyze_signal_lookahead(run: dict[str, Any], services, call) -> dict[str, Any]:
    """On-demand truncation lookahead check for Signal `code` mode, persisted as a non-blocking badge."""
    settings = run.get("settings") or {}
    mode = settings.get("mode")
    if mode != "code":
        raise ContractError("invalid_input", t("Lookahead check applies to Signal code mode runs only."))
    freeze_id = run.get("freezeId")
    if not freeze_id:
        raise ContractError("conflict", t("This run does not have a frozen data snapshot."))

    code_source = services.entry(run)
    panel = await asyncio.to_thread(_load_freeze_panel, services, freeze_id, membership_root=services.root,
                                    adjustment=(settings.get("data") or {}).get("adjustment", "split_dividend"))
    await asyncio.to_thread(_upstream, services, settings, panel)
    _eligible(panel, resolve(settings, mode)["run"])

    badge = await asyncio.to_thread(
        check_signal_lookahead,
        code_source,
        panel,
        params=settings.get("params") or {},
    )
    return {
        "runId": run["id"],
        "kind": "lookahead",
        "data": badge,
        "summary": build_run_summary_card(run, run.get("metrics") or {}),
    }


async def publish_signal_run(
    run: dict[str, Any],
    args: dict[str, Any],
    services,
    *,
    source_kind: str = "run",
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish a completed Signal run's `values.parquet` into the 3-table immutable snapshot library."""
    if run.get("state") != COMPLETED:
        raise ContractError("conflict", t("Only a completed signal run can be published."))
    values_path = services.run_store.run_dir(run["id"]) / "tables" / "values.parquet"
    if not values_path.is_file():
        raise ContractError("not_found", t("Signal values table for this run is missing."))
    frame = await asyncio.to_thread(pd.read_parquet, values_path)
    if frame.empty or not np.isfinite(frame["value"]).any():
        raise ContractError("invalid_input", t("A signal without finite scores cannot be published."))
    src_dir = services.run_store.run_dir(run["id"]) / "source"
    return services.library.publish_from_frame(
        kind="signal",
        name=args.get("name") or run.get("name"),
        item_id=args.get("itemId"),
        values=frame,
        source_kind=source_kind,
        object_id=run.get("objectId"),
        run_id=run["id"],
        workspace_id=run.get("workspaceId"),
        freeze_id=run.get("freezeId"),
        meta={
            "settings": run.get("settings") or {},
            "entry": run.get("entry") or "signal.py",
            "metrics": run.get("metrics") or {},
            "note": args.get("note"),
            **(extra_meta or {}),
        },
        source_dir=src_dir if src_dir.is_dir() else None,
        report=run.get("sections"),
    )
