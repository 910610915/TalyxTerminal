"""Subprocess-only Strategy compute & analysis worker logic (ONLY imported inside ``engine_worker.py``).

Never imported at top level by Quant's main process, ensuring ``_talyx_quant_engine`` stays
strictly isolated inside ephemeral calculation subprocesses.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t

from ..native.strategy_engine.clock import ClockEngine
from ..native.strategy_engine.loader import instantiate_strategy_from_source
from ..native.strategy_engine.market_data import build_market_data
from ..native.strategy_engine.report import build_report
from ..native.strategy_engine.runtime import RustClockEngine
from ..native.strategy_engine.sweep import (
    estimate_tick_callbacks,
    run_sweep,
    run_tick_mmap_sweep,
    run_tick_walk_forward,
    run_walk_forward,
    slice_market_data,
    window_rates,
)
from . import public_pages, strategy_inputs, strategy_settings, strategy_specs, strategy_validation
from .object_params import check_project_inputs
from .public_runs import build_run_summary_card
from .run_data_plan import resolve_execution_mode
from .run_store import compact_progress


def _write_parquet_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        pq.write_table(pa.table({}), path)
        return
    names = list(dict.fromkeys(k for row in rows for k in row))
    pq.write_table(public_pages.normalize_parquet_columns(rows, names), path)


def _persist_report_artifacts(target_dir: Path, report: dict[str, Any], *, bar_count: int | None = None, **extra) -> None:
    """Write ``report.json`` (with guaranteed integer ``work['barCount']``) and Parquet tables under ``target_dir/tables/``."""
    target_dir.mkdir(parents=True, exist_ok=True)
    tables_dir = target_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)

    work = dict(report.get("work") or {})
    if bar_count is not None:
        work["barCount"] = int(bar_count)
    elif work.get("barCount") is None:
        work["barCount"] = int(
            (work.get("intradayMetrics") or {}).get("barCount")
            or len(work.get("equity") or [])
        )
    else:
        work["barCount"] = int(work["barCount"])
    report["work"] = work

    tables = report.get("tables") or {}
    streamed_dir = work.get("streamedTablesDir")
    for name, rows in tables.items():
        if streamed_dir and name in ("trades", "orders", "fills", "ledger") and (tables_dir / f"{name}.parquet").is_file():
            continue
        _write_parquet_rows(tables_dir / f"{name}.parquet", list(rows or []))

    doc = {
        **extra,
        "work": work,
        "sections": report.get("sections") or {},
        "toc": report.get("toc") or [],
        "closedPnls": report.get("closedPnls") or [],
    }
    write_text_atomic(target_dir / "report.json", json.dumps(doc, ensure_ascii=False))


def _extract_extra_by_instrument(extra: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(extra, dict) or not extra:
        return None
    if "byInstrument" in extra:
        by_inst = extra["byInstrument"]
        return by_inst if isinstance(by_inst, dict) and by_inst else None
    return extra


async def _load_signal_frames(
    freeze_id: str,
    settings: dict[str, Any],
    bindings: list,
    services: Any,
    temp_signal: dict[str, Any] | None,
    allowed_temp_roots: list[Path] | None,
) -> dict[str, pd.DataFrame]:
    signals_frames: dict[str, pd.DataFrame] = {}
    lib_inputs = dict(settings.get("libraryInputs") or {})
    picks: dict[str, list[str]] = {}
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
        session_times = await asyncio.to_thread(strategy_inputs.session_time_bounds_from_freeze, services.freeze_store, freeze_id)
        signals_frames[param_name] = await asyncio.to_thread(
            strategy_inputs.load_temp_signal_frame, temp_signal, allowed_roots=allowed_temp_roots, session_times=session_times
        )
    return signals_frames


async def _load_run_inputs(
    *,
    freeze_id: str,
    settings: dict[str, Any],
    bindings: list,
    services: Any,
    temp_signal: dict[str, Any] | None = None,
    allowed_temp_roots: list[Path] | None = None,
    hydrated_terms: dict[str, dict[str, Any]] | None = None,
) -> tuple[Any, Any, dict[str, Any], dict[str, Any]]:
    """Load contiguous ``MarketData``, ``EngineConfig``, freeze info, and effective run settings."""
    signals_frames = await _load_signal_frames(freeze_id, settings, bindings, services, temp_signal, allowed_temp_roots)
    store = services.freeze_store
    if store is not None and bool(freeze_id):
        ca_extra = await asyncio.to_thread(store.read_extra, freeze_id, "corporate_actions")
        funding_extra = await asyncio.to_thread(store.read_extra, freeze_id, "funding")
        limits_extra = await asyncio.to_thread(store.read_extra, freeze_id, "limits")
        freeze_row = await asyncio.to_thread(store.get, freeze_id)
    else:
        ca_extra = funding_extra = limits_extra = freeze_row = None
    freeze_instruments = ((freeze_row or {}).get("meta") or {}).get("instruments") or []
    if store is not None and bool(freeze_id) and isinstance(freeze_row, dict):
        strategy_inputs.require_corporate_actions_for_freeze(
            freeze_row.get("meta"),
            ca_extra=ca_extra,
            freeze_id=str(freeze_id),
        )
    terms_by_id = await strategy_specs.hydrate_terms_by_id(
        getattr(services, "ctx", None),
        freeze_instruments,
        _extract_extra_by_instrument(limits_extra),
        prehydrated=hydrated_terms,
    )

    run_cfg = dict(settings.get("run") or {})
    md, cfg, info = await asyncio.to_thread(
        strategy_inputs.load_market_data_from_freeze,
        store, freeze_id, run_cfg,
        terms_by_id=terms_by_id,
        corporate_actions_payload=_extract_extra_by_instrument(ca_extra),
        funding_payload=_extract_extra_by_instrument(funding_extra),
        signals_frames=signals_frames or None,
        adjustment=settings["data"].get("adjustment", "split_dividend"),
        data_extras=(settings.get("data") or {}).get("extras"),
    )
    industry = await asyncio.to_thread(store.read_extra, freeze_id, "industry") if store is not None else None
    if industry and industry.get("byInstrument"):
        from ..native.signal_engine.panel import parse_industry_extra

        sectors = parse_industry_extra(
            industry, pd.to_datetime(md.open_times_ns, unit="ns", utc=True),
            [sp.symbol for sp in md.specs], info, close_times=md.open_times_ns // 1_000_000,
        )
        if sectors is not None:
            md.industry = sectors.to_numpy()
    if (info.get("requested") or {}).get("byCode") and md.known_times_ns is not None:
        from .code_universe import membership

        md.membership = membership(services.root, md.known_times_ns // 1_000_000, [spec.instrument_id for spec in md.specs])
    cfg.params = dict(settings.get("params") or {})
    for name, vid in settings.get("libraryInputs", {}).items():
        cfg.params.setdefault(name, {"versionId": vid})
    _, eff_run = strategy_settings.resolve(
        info["instruments"], run_cfg, terms_by_id=terms_by_id,
    )
    return md, cfg, info, eff_run


def _to_ns_array(col: pa.ChunkedArray | pa.Array) -> np.ndarray:
    if pa.types.is_timestamp(col.type):
        return col.cast(pa.timestamp("ns", tz="UTC")).cast(pa.int64()).to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    arr = col.to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
    if arr.size and int(np.max(np.abs(arr))) < 10**14:
        return arr * 1_000_000
    return arr


def _read_magnifier_basis_map(
    freeze_store: Any,
    freeze_id: str,
    stream_kind: str,
    specs: list[Any],
) -> list[dict[int, tuple[float, float, float, float]]]:
    """Read real sub-timeframe mark/index OHLC stream keyed by ``open_time_ns`` per symbol."""
    parts, _ = freeze_store.read_stream_files(freeze_id, stream_kind)
    iid_to_idx = {sp.instrument_id: idx for idx, sp in enumerate(specs)}
    per_sym: list[dict[int, tuple[float, float, float, float]]] = [{} for _ in range(len(specs))]
    if not parts:
        return per_sym
    for part in parts:
        tbl = pq.read_table(part["path"])
        if tbl.num_rows == 0:
            continue
        names = set(tbl.column_names)
        opens_ns = _to_ns_array(tbl.column("time"))
        o = tbl.column("open").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        h = tbl.column("high").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        lo = tbl.column("low").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        c = tbl.column("close").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        if "instrumentId" in names:
            iids = tbl.column("instrumentId").to_pylist()
            for i in range(len(opens_ns)):
                s_idx = iid_to_idx.get(str(iids[i] or ""))
                if s_idx is not None:
                    per_sym[s_idx][int(opens_ns[i])] = (float(o[i]), float(h[i]), float(lo[i]), float(c[i]))
        else:
            s_idx = iid_to_idx.get(str(part.get("instrumentId") or ""))
            if s_idx is not None:
                dest = per_sym[s_idx]
                for i in range(len(opens_ns)):
                    dest[int(opens_ns[i])] = (float(o[i]), float(h[i]), float(lo[i]), float(c[i]))
    return per_sym


def _load_magnifier_bars_from_freeze(
    freeze_store: Any,
    freeze_id: str,
    specs: list[Any],
    *,
    eff_run: dict[str, Any] | None = None,
) -> list[list[tuple[Any, ...]]] | None:
    """Load frozen v3 ``streams['magnifier']`` lower-TF OHLCV bars (plus real perp mark/index streams)."""
    parts, _ = freeze_store.read_stream_files(freeze_id, "magnifier")
    if not parts:
        return None
    iid_to_idx = {sp.instrument_id: idx for idx, sp in enumerate(specs)}
    per_sym: list[list[tuple[int, int, float, float, float, float, float]]] = [[] for _ in range(len(specs))]
    for part in parts:
        tbl = pq.read_table(part["path"])
        if tbl.num_rows == 0:
            continue
        names = set(tbl.column_names)
        opens_ns = _to_ns_array(tbl.column("time"))
        if "close_time" in names:
            closes_ns = _to_ns_array(tbl.column("close_time"))
        elif "closeTime" in names:
            closes_ns = _to_ns_array(tbl.column("closeTime"))
        else:
            closes_ns = opens_ns + 60_000_000_000
        o = tbl.column("open").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        h = tbl.column("high").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        lo = tbl.column("low").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        c = tbl.column("close").to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
        v = tbl.column("volume").to_numpy(zero_copy_only=False).astype(np.float64, copy=False) if "volume" in names else np.zeros(len(opens_ns), dtype=np.float64)
        if "instrumentId" in names:
            iids = tbl.column("instrumentId").to_pylist()
            for i in range(len(opens_ns)):
                s_idx = iid_to_idx.get(str(iids[i] or ""))
                if s_idx is not None:
                    per_sym[s_idx].append((int(opens_ns[i]), int(closes_ns[i]), float(o[i]), float(h[i]), float(lo[i]), float(c[i]), float(v[i])))
        else:
            s_idx = iid_to_idx.get(str(part.get("instrumentId") or ""))
            if s_idx is not None:
                per_sym[s_idx].extend(
                    (int(opens_ns[i]), int(closes_ns[i]), float(o[i]), float(h[i]), float(lo[i]), float(c[i]), float(v[i]))
                    for i in range(len(opens_ns))
                )
    for rows in per_sym:
        rows.sort(key=lambda item: item[0])
    if not any(per_sym):
        return None

    ex_cfg = (eff_run or {}).get("exchange") or {}
    stop_trigger = str(ex_cfg.get("stopTrigger") or "last")
    liq_enabled = bool(ex_cfg.get("liquidation", True))
    perp_indices = [i for i, sp in enumerate(specs) if getattr(sp, "market", "") == "CRYPTO_PERP"]
    if not perp_indices:
        return per_sym  # type: ignore[return-value]
    need_mark = stop_trigger == "mark" or liq_enabled
    need_index = stop_trigger == "index"

    mark_maps = _read_magnifier_basis_map(freeze_store, freeze_id, "magnifier_mark", specs)
    index_maps = _read_magnifier_basis_map(freeze_store, freeze_id, "magnifier_index", specs)
    if not need_mark and not need_index and not any(mark_maps) and not any(index_maps):
        return per_sym  # type: ignore[return-value]

    nan4 = (float("nan"), float("nan"), float("nan"), float("nan"))
    enriched: list[list[tuple[Any, ...]]] = [[] for _ in range(len(specs))]
    for s_idx, rows in enumerate(per_sym):
        is_perp = s_idx in perp_indices
        m_map = mark_maps[s_idx]
        i_map = index_maps[s_idx]
        for row in rows:
            t_open = row[0]
            m_vals = m_map.get(t_open) if is_perp else nan4
            if is_perp and need_mark:
                if m_vals is None or not all(np.isfinite(x) and x > 0.0 for x in m_vals):
                    raise ContractError(
                        "unavailable",
                        t(
                            "Magnifier mode requires real sub-timeframe {basis} bars for perpetual contract {symbol}, "
                            "which are missing in this frozen dataset. Switch stopTrigger to 'last' or use intrabar='tick'.",
                            basis="mark",
                            symbol=specs[s_idx].symbol,
                        ),
                        details={"code": "magnifier_basis_unavailable", "basis": "mark", "symbol": specs[s_idx].symbol},
                    )
            i_vals = i_map.get(t_open) if is_perp else nan4
            if is_perp and need_index:
                if i_vals is None or not all(np.isfinite(x) and x > 0.0 for x in i_vals):
                    raise ContractError(
                        "unavailable",
                        t(
                            "Magnifier mode requires real sub-timeframe {basis} bars for perpetual contract {symbol}, "
                            "which are missing in this frozen dataset. Switch stopTrigger to 'last' or use intrabar='tick'.",
                            basis="index",
                            symbol=specs[s_idx].symbol,
                        ),
                        details={"code": "magnifier_basis_unavailable", "basis": "index", "symbol": specs[s_idx].symbol},
                    )
            enriched[s_idx].append((*row, *(m_vals or nan4), *(i_vals or nan4)))
    return enriched


def _resolve_bar_intrabar_inputs(
    freeze_store: Any,
    freeze_id: str,
    cfg: Any,
    eff_run: dict[str, Any],
    specs: list[Any],
) -> tuple[Any, list[tuple[str, int]] | None, bool]:
    """Load optional ``magnifier_bars`` or ``tick_parquet_files`` via canonical ``ExecutionMode``."""
    mode = cfg.execution_mode
    if mode.uses_magnifier:
        mag_bars = _load_magnifier_bars_from_freeze(freeze_store, freeze_id, specs, eff_run=eff_run)
        return mag_bars, None, False
    if mode.uses_intrabar_tick:
        tick_kind = mode.tick_kind or str(eff_run.get("tickKind") or "quotes")
        if tick_kind not in ("quotes", "trades"):
            tick_kind = "quotes"
        tick_files, _, _ = _tick_files_for_freeze(freeze_store, freeze_id, tick_kind, specs)
        if not tick_files:
            raise ContractError(
                "no_data",
                t("No real {kind} stream files were found in freeze {freeze_id}.", kind=tick_kind, freeze_id=freeze_id),
            )
        return None, tick_files, (tick_kind == "trades")
    return None, None, False


def _tick_files_for_freeze(freeze_store: Any, freeze_id: str, stream_kind: str, specs: list[Any]) -> tuple[list[tuple[str, int]], int, float]:
    parts, _ = freeze_store.read_stream_files(freeze_id, stream_kind)
    iid_to_idx = {sp.instrument_id: idx for idx, sp in enumerate(specs)}
    files: list[tuple[str, int]] = []
    total_rows = 0
    min_ns: int | None = None
    max_ns: int | None = None
    for part in parts:
        s_idx = iid_to_idx.get(part.get("instrumentId") or "")
        if s_idx is None:
            continue
        files.append((part["path"], s_idx))
        total_rows += int(part.get("rows") or 0)
        if part.get("startNs"):
            min_ns = int(part["startNs"]) if min_ns is None else min(min_ns, int(part["startNs"]))
        if part.get("endNs"):
            max_ns = int(part["endNs"]) if max_ns is None else max(max_ns, int(part["endNs"]))
    duration_s = ((max_ns - min_ns) / 1_000_000_000.0) if (min_ns is not None and max_ns is not None and max_ns > min_ns) else 0.0
    return files, total_rows, duration_s


def _minimal_report_data_for_ticks(specs: list[Any], *, fundamentals: Any = None) -> Any:
    """Create a zero-bar MarketData shell carrying specs for report metadata on pure tick runs."""
    empty = np.empty((0, len(specs)), dtype=np.float64)
    return build_market_data(
        specs=specs,
        open_times_ns=np.empty(0, dtype=np.int64),
        close_times_ns=np.empty(0, dtype=np.int64),
        raw_open=empty,
        raw_high=empty,
        raw_low=empty,
        raw_close=empty,
        raw_volume=empty,
        fundamentals=fundamentals,
    )


def _cell_result(run: dict[str, Any], cell: int, expanded: dict[str, Any]) -> dict[str, Any]:
    stats = expanded["work"]["stats"]
    return {
        "runId": run["id"],
        "kind": "expand_cell",
        "cell": cell,
        "data": {
            "cell": cell,
            "params": expanded["params"],
            "reportBuilt": True,
            "metrics": stats,
            "toc": expanded["toc"],
        },
        "summary": build_run_summary_card(run, stats),
    }


def _build_sweep_cell_rows(cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build conflict-safe ``cells.parquet`` rows (prefixes parameter keys colliding with metric/system columns)."""
    reserved = {"cell", "state", "error", "reportBuilt", "row", "col"}
    for c in cells:
        reserved.update(c.get("metrics") or {})
    return [
        {
            "cell": c["index"],
            "state": c["state"],
            **{("param." + k if k in reserved else k): v for k, v in (c.get("params") or {}).items()},
            **(c.get("metrics") or {}),
            "error": c.get("error"),
            "reportBuilt": False,
        }
        for c in cells
    ]


def _build_sym_meta(specs: list[Any]) -> dict[str, Any]:
    return {
        "count": len(specs),
        "instruments": [
            {
                "instrumentId": sp.instrument_id, "symbol": sp.symbol, "displaySymbol": sp.symbol,
                "market": sp.market, "assetClass": sp.asset_class, "currency": sp.currency,
                "calendarId": sp.calendar_id, "sector": sp.sector,
            }
            for sp in specs
        ],
    }


async def _compute_tick_single(run_record, services, settings, eff_run, specs, cfg, tick_files, is_trade, tick_aux, tick_signals, spec_footnotes, source_code, entry_name, common_dir, run_dir, freeze_id, warnings_list, sym_meta, tested_span, emit_progress):
    emit_progress("simulating", 0, 1)

    def _run():
        tables_dir = run_dir / "tables"
        tables_dir.mkdir(parents=True, exist_ok=True)
        strat = instantiate_strategy_from_source(source_code, cfg.params, filename=entry_name, common_dir=common_dir)
        single_cfg = dataclasses.replace(cfg, lightweight=False, output_tables_dir=str(tables_dir))
        eng = RustClockEngine(
            None,
            strat,
            single_cfg,
            specs=specs,
            fx_events=tick_aux["fx_events"],
            funding_events=tick_aux["funding_events"],
            corporate_actions=tick_aux["corporate_actions"],
            session_boundaries=tick_aux["session_boundaries"],
            mark_events=tick_aux["mark_events"],
            index_events=tick_aux["index_events"],
            extra_series=tick_aux["extra_series"],
            signals=tick_signals or None,
            fundamentals=tick_aux.get("fundamentals"),
        )
        try:
            res = eng.run_tick_parquet(tick_files, is_trade=is_trade)
        finally:
            eng.dispose()
        report_cfg, rf_info, bench_prices, bench_label, bench_mode = strategy_inputs.prepare_tick_report_context(
            services.freeze_store, freeze_id, eff_run, res, single_cfg
        )
        rep = build_report(
            res, _minimal_report_data_for_ticks(specs, fundamentals=tick_aux.get("fundamentals")), report_cfg,
            settings={**settings, "run": eff_run}, freeze_id=freeze_id,
            until_latest=run_record["untilLatest"], resolved_until=run_record["resolvedUntil"],
            benchmark_prices=bench_prices, benchmark_label=bench_label, benchmark_mode=bench_mode,
            risk_free_info=rf_info, spec_footnotes=spec_footnotes,
        )
        return res, rep

    res, report = await asyncio.to_thread(_run)
    await asyncio.to_thread(_persist_report_artifacts, run_dir, report)
    return dict(
        effectiveSettings={**settings, "run": eff_run}, metrics=report["work"]["stats"], closedPnls=report["closedPnls"],
        warnings=[*warnings_list, *res.warnings], symbols=sym_meta, tested=tested_span, reportBuilt=True,
        engineBuildId=res.engine_build_id or None, assetClass=specs[0].asset_class if specs else None,
    )


async def _compute_tick_sweep(args, services, settings, eff_run, specs, cfg, tick_files, is_trade, tick_aux, tick_signals, combos, source_code, entry_name, common_dir, run_dir, warnings_list, sym_meta, tested_span, emit_progress):
    axes = list(args.get("axes") or [])
    metric = str(args.get("metric") or "sharpe")
    emit_progress("sweep", 0, combos)
    sweep_res = await asyncio.to_thread(
        run_tick_mmap_sweep, specs, axes, cfg,
        parquet_files=tick_files, scratch_root=services.root, is_trade=is_trade,
        source=source_code, filename=entry_name, common_dir=common_dir,
        base_params=cfg.params, metric=metric,
        max_workers=strategy_settings.default_worker_count(),
        fx_events=tick_aux["fx_events"],
        funding_events=tick_aux["funding_events"],
        corporate_actions=tick_aux["corporate_actions"],
        session_boundaries=tick_aux["session_boundaries"],
        mark_events=tick_aux["mark_events"],
        index_events=tick_aux["index_events"],
        extra_series=tick_aux["extra_series"],
        signals=tick_signals or None,
        fundamentals=tick_aux.get("fundamentals"),
    )
    if not sweep_res["completed"]:
        raise ContractError("execution_failed", t("No sweep cell completed successfully."), {"failed": sweep_res["failed"]})
    write_text_atomic(run_dir / "sweep.json", json.dumps(sweep_res, ensure_ascii=False))
    cell_rows = _build_sweep_cell_rows(sweep_res["cells"])
    await asyncio.to_thread(_write_parquet_rows, run_dir / "tables" / "cells.parquet", cell_rows)
    best_idx = (sweep_res.get("best") or {}).get("index")
    best_metrics = dict((sweep_res["cells"][best_idx].get("metrics") or {}) if isinstance(best_idx, int) else {})
    if sweep_res.get("dsr"):
        best_metrics["dsr"] = sweep_res["dsr"].get("dsr")
    best_metrics.update(combinations=sweep_res["total"], completed=sweep_res["completed"], failed=sweep_res["failed"])
    return dict(
        effectiveSettings={**settings, "run": eff_run}, metrics=best_metrics, warnings=warnings_list,
        symbols=sym_meta, tested=tested_span, reportBuilt=False,
        sweepSummary={"axes": axes, "metric": metric, "totalCombos": sweep_res["total"], "completedCount": sweep_res["completed"], "failedCount": sweep_res["failed"], "bestCell": best_idx},
        assetClass=specs[0].asset_class if specs else None,
    )


async def _compute_tick_wf(run_record, args, services, settings, eff_run, specs, cfg, tick_files, is_trade, tick_aux, tick_signals, spec_footnotes, source_code, entry_name, common_dir, run_dir, freeze_id, warnings_list, sym_meta, tested_span, emit_progress):
    axes = list(args.get("axes") or [])
    wf_unit = str(args.get("unit") or "hour")
    wf_train = int(args.get("trainLength") if args.get("trainLength") is not None else args.get("trainMonths") or 24)
    wf_test = int(args.get("testLength") if args.get("testLength") is not None else args.get("testMonths") or 6)
    wf_window_type = str(args.get("windowType") or "rolling")
    wf_pick_by = str(args.get("pickBy") or "sharpe")
    wf_warmup_dur = args.get("warmupDuration")
    emit_progress("walk_forward", 0, 1)
    wf_raw = await asyncio.to_thread(
        run_tick_walk_forward, specs, axes, cfg,
        parquet_files=tick_files, scratch_root=services.root, source=source_code, filename=entry_name,
        common_dir=common_dir,
        is_trade=is_trade, window_type=wf_window_type, unit=wf_unit, train_length=wf_train, test_length=wf_test,
        warmup_duration=wf_warmup_dur, pick_by=wf_pick_by, base_params=cfg.params,
        max_workers=strategy_settings.default_worker_count(),
        fx_events=tick_aux["fx_events"],
        funding_events=tick_aux["funding_events"],
        corporate_actions=tick_aux["corporate_actions"],
        session_boundaries=tick_aux["session_boundaries"],
        mark_events=tick_aux["mark_events"],
        index_events=tick_aux["index_events"],
        extra_series=tick_aux["extra_series"],
        signals=tick_signals or None,
        fundamentals=tick_aux.get("fundamentals"),
    )
    oos_res = wf_raw.pop("runResult", None)
    if oos_res is not None:
        report_cfg, rf_info, bench_prices, bench_label, bench_mode = await asyncio.to_thread(
            strategy_inputs.prepare_tick_report_context, services.freeze_store, freeze_id, eff_run, oos_res, cfg
        )
        report = build_report(
            oos_res, _minimal_report_data_for_ticks(specs, fundamentals=tick_aux.get("fundamentals")), report_cfg,
            settings={**settings, "run": eff_run}, freeze_id=freeze_id,
            until_latest=run_record["untilLatest"], resolved_until=run_record["resolvedUntil"],
            benchmark_prices=bench_prices, benchmark_label=bench_label, benchmark_mode=bench_mode,
            risk_free_info=rf_info, spec_footnotes=spec_footnotes,
        )
    else:
        report = {"work": {"stats": wf_raw.get("stitchedStats") or {}}, "sections": {}, "toc": [], "tables": {}, "closedPnls": []}
    await asyncio.to_thread(_persist_report_artifacts, run_dir, report)
    write_text_atomic(run_dir / "walk_forward.json", json.dumps(wf_raw, ensure_ascii=False))
    await asyncio.to_thread(_write_parquet_rows, run_dir / "tables" / "windows.parquet", wf_raw.get("windows") or [])
    wf_metrics = {**(wf_raw.get("stitchedStats") or report["work"]["stats"]), "windows": len(wf_raw.get("windows") or []), "efficiency": wf_raw.get("efficiency")}
    return dict(
        effectiveSettings={**settings, "run": eff_run, "walkForward": {
            "axes": axes, "windowType": wf_window_type, "unit": wf_unit,
            "trainLength": wf_train, "testLength": wf_test, "warmupDuration": wf_warmup_dur, "pickBy": wf_pick_by,
        }},
        metrics=wf_metrics, closedPnls=report.get("closedPnls") or [],
        warnings=[*warnings_list, *(oos_res.warnings if oos_res is not None else [])],
        symbols=sym_meta, tested=tested_span, reportBuilt=True,
        engineBuildId=getattr(oos_res, "engine_build_id", None) or None,
        assetClass=specs[0].asset_class if specs else None,
    )


async def _compute_tick_run(
    run_record: dict[str, Any],
    args: dict[str, Any],
    services: Any,
    *,
    source_code: str,
    entry_name: str,
    common_dir: str,
    run_dir: Path,
    freeze_id: str,
    event_mode: str,
    emit_progress: Any,
) -> dict[str, Any]:
    settings, mode = run_record["settings"], run_record["runKind"]
    run_cfg = dict(settings.get("run") or {})
    limits_extra = await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "limits")
    ca_extra = await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "corporate_actions")
    freeze_row = await asyncio.to_thread(services.freeze_store.get, freeze_id)
    if isinstance(freeze_row, dict):
        strategy_inputs.require_corporate_actions_for_freeze(
            freeze_row.get("meta"),
            ca_extra=ca_extra,
            freeze_id=str(freeze_id),
        )
    freeze_instruments = ((freeze_row or {}).get("meta") or {}).get("instruments") or []
    terms_by_id = await strategy_specs.hydrate_terms_by_id(
        getattr(services, "ctx", None),
        freeze_instruments,
        _extract_extra_by_instrument(limits_extra),
        prehydrated=args.get("hydratedTermsById"),
    )
    specs, cfg, info, eff_run = await asyncio.to_thread(
        strategy_inputs.build_tick_specs_and_config,
        services.freeze_store, freeze_id, run_cfg, terms_by_id=terms_by_id,
    )
    cfg.params = dict(settings.get("params") or {})
    for name, vid in settings.get("libraryInputs", {}).items():
        cfg.params.setdefault(name, {"versionId": vid})
    signals_frames = await _load_signal_frames(
        freeze_id,
        settings,
        run_record.get("bindings") or [],
        services,
        args.get("tempSignal"),
        [services.root] if hasattr(services, "root") else None,
    )
    tick_signals = await asyncio.to_thread(
        strategy_inputs.build_tick_signals, signals_frames, info.get("instruments") or [], specs
    )
    tick_aux = await asyncio.to_thread(
        strategy_inputs.load_tick_aux_data_from_freeze,
        services.freeze_store, freeze_id, specs, info, eff_run,
    )
    spec_footnotes = info.get("specFootnotes") or []
    tick_files, total_ticks, duration_s = await asyncio.to_thread(_tick_files_for_freeze, services.freeze_store, freeze_id, event_mode, specs)
    if not tick_files:
        raise ContractError("no_data", t("No real {kind} stream files were found in freeze {freeze_id}.", kind=event_mode, freeze_id=freeze_id))

    is_trade = cfg.execution_mode.is_trade_ticks
    combos = strategy_settings.combinations(args.get("axes") or []) if mode in ("sweep", "walk_forward") else 1
    cb_est = estimate_tick_callbacks(total_ticks, duration_seconds=duration_s, throttle_ms=int(cfg.throttle_ms), combos=combos)
    warnings_list: list[dict[str, Any]] = []
    if cb_est["overload"]:
        warnings_list.append({
            "code": "tick_callback_overload", "severity": "warn",
            "message": t("Estimated {callbacks} Python callbacks on {ticks} ticks; consider setting throttleMs to {recommended} ms.", callbacks=cb_est["estimatedTotalCallbacks"], ticks=total_ticks, recommended=cb_est["recommendedThrottleMs"] or 500),
            **cb_est,
        })
    if args.get("depthConflictNote"):
        warnings_list.append({"code": "source_depth_conflict", "severity": "info", "message": str(args["depthConflictNote"])})
    sym_meta = _build_sym_meta(specs)
    tested_span = {"start": info.get("start"), "end": info.get("end") or run_record.get("resolvedUntil"), "ticks": total_ticks, "eventMode": event_mode}

    if mode in ("single", "notebook_backtest"):
        return await _compute_tick_single(run_record, services, settings, eff_run, specs, cfg, tick_files, is_trade, tick_aux, tick_signals, spec_footnotes, source_code, entry_name, common_dir, run_dir, freeze_id, warnings_list, sym_meta, tested_span, emit_progress)
    if mode == "sweep":
        return await _compute_tick_sweep(args, services, settings, eff_run, specs, cfg, tick_files, is_trade, tick_aux, tick_signals, combos, source_code, entry_name, common_dir, run_dir, warnings_list, sym_meta, tested_span, emit_progress)
    return await _compute_tick_wf(run_record, args, services, settings, eff_run, specs, cfg, tick_files, is_trade, tick_aux, tick_signals, spec_footnotes, source_code, entry_name, common_dir, run_dir, freeze_id, warnings_list, sym_meta, tested_span, emit_progress)


async def _compute_bar_single(run_record, settings, eff_run, md, cfg, bench_prices, bench_label, bench_mode, rf_info, source_code, entry_name, common_dir, run_dir, freeze_id, extra_warnings, sym_meta, tested_span, emit_progress, *, mag_bars=None, tick_files=None, tick_is_trade: bool = False, spec_footnotes: list[dict[str, Any]] | None = None):
    emit_progress("simulating", 0, 1)

    def _run():
        tables_dir = run_dir / "tables"
        out_dir = None
        if cfg.execution_mode.uses_intrabar_tick:
            tables_dir.mkdir(parents=True, exist_ok=True)
            out_dir = str(tables_dir)
        strat = instantiate_strategy_from_source(source_code, cfg.params, filename=entry_name, common_dir=common_dir)
        run_cfg_single = dataclasses.replace(cfg, lightweight=False, output_tables_dir=out_dir)
        eng = ClockEngine(md, strat, run_cfg_single, magnifier_bars=mag_bars)
        try:
            res = eng.run(tick_parquet_files=tick_files, tick_is_trade=tick_is_trade)
        finally:
            eng.dispose()
        rep = build_report(
            res, md, run_cfg_single, settings={**settings, "run": eff_run}, freeze_id=freeze_id,
            until_latest=run_record["untilLatest"], resolved_until=run_record["resolvedUntil"],
            benchmark_prices=bench_prices, benchmark_label=bench_label, benchmark_mode=bench_mode,
            risk_free_info=rf_info, spec_footnotes=spec_footnotes,
        )
        return res, rep

    res, report = await asyncio.to_thread(_run)
    await asyncio.to_thread(_persist_report_artifacts, run_dir, report, bar_count=md.n_bars)
    return dict(
        effectiveSettings={**settings, "run": eff_run}, metrics=report["work"]["stats"], closedPnls=report["closedPnls"],
        warnings=[*extra_warnings, *res.warnings], symbols=sym_meta, tested=tested_span, reportBuilt=True,
        engineBuildId=res.engine_build_id or None, assetClass=md.specs[0].asset_class if md.specs else None,
    )


async def _compute_bar_sweep(args, settings, eff_run, md, cfg, source_code, entry_name, common_dir, run_dir, extra_warnings, sym_meta, tested_span, emit_progress, *, mag_bars=None, tick_files=None, tick_is_trade: bool = False):
    axes = list(args.get("axes") or [])
    metric = str(args.get("metric") or "sharpe")
    sweep_res = await run_sweep(
        md, axes, cfg, source=source_code, filename=entry_name, base_params=cfg.params, metric=metric,
        max_workers=strategy_settings.default_worker_count(), common_dir=common_dir,
        progress_cb=lambda done, total: emit_progress("sweep", done, total),
        magnifier_bars=mag_bars, tick_parquet_files=tick_files, tick_is_trade=tick_is_trade,
    )
    if not sweep_res["completed"]:
        raise ContractError("execution_failed", t("No sweep cell completed successfully."), {
            "failed": sweep_res["failed"],
            "examples": [{"cell": c["index"], "params": c["params"], "error": c["error"][:512]} for c in sweep_res["cells"][:10]],
        })
    write_text_atomic(run_dir / "sweep.json", json.dumps(sweep_res, ensure_ascii=False))
    cell_rows = _build_sweep_cell_rows(sweep_res["cells"])
    await asyncio.to_thread(_write_parquet_rows, run_dir / "tables" / "cells.parquet", cell_rows)
    best_idx = (sweep_res.get("best") or {}).get("index")
    best_cell_row = sweep_res["cells"][best_idx] if isinstance(best_idx, int) and 0 <= best_idx < len(sweep_res["cells"]) else None
    best_metrics = dict((best_cell_row or {}).get("metrics") or {})
    if sweep_res.get("dsr"):
        best_metrics["dsr"] = sweep_res["dsr"].get("dsr")
    best_metrics.update(combinations=sweep_res["total"], completed=sweep_res["completed"], failed=sweep_res["failed"])
    return dict(
        effectiveSettings={**settings, "run": eff_run}, metrics=best_metrics,
        warnings=[*extra_warnings, *(md.funding_warnings if cfg.funding_enabled else [])],
        symbols=sym_meta, tested=tested_span, reportBuilt=False,
        sweepSummary={"axes": axes, "metric": metric, "totalCombos": sweep_res["total"], "completedCount": sweep_res["completed"], "failedCount": sweep_res["failed"], "bestCell": best_idx},
        assetClass=md.specs[0].asset_class if md.specs else None,
    )


async def _compute_bar_wf(run_record, args, settings, eff_run, md, cfg, bench_prices, bench_label, bench_mode, rf_info, source_code, entry_name, common_dir, run_dir, freeze_id, extra_warnings, sym_meta, tested_span, emit_progress, *, mag_bars=None, tick_files=None, tick_is_trade: bool = False, spec_footnotes: list[dict[str, Any]] | None = None):
    axes = list(args.get("axes") or [])
    wf_unit = str(args.get("unit") or "month")
    wf_train = int(args.get("trainLength") if args.get("trainLength") is not None else args["trainMonths"])
    wf_test = int(args.get("testLength") if args.get("testLength") is not None else args["testMonths"])
    wf_window_type = str(args.get("windowType") or "rolling")
    wf_pick_by = str(args.get("pickBy") or "sharpe")
    wf_warmup, wf_warmup_dur = args.get("warmupBars"), args.get("warmupDuration")
    emit_progress("walk_forward", 0, 1)

    def _run():
        wf_raw = run_walk_forward(
            md, axes, cfg, source=source_code, filename=entry_name, common_dir=common_dir,
            window_type=wf_window_type, unit=wf_unit, train_length=wf_train, test_length=wf_test,
            warmup_bars=wf_warmup, warmup_duration=wf_warmup_dur, pick_by=wf_pick_by, base_params=cfg.params,
            max_workers=strategy_settings.default_worker_count(), include_run_result=True,
            magnifier_bars=mag_bars, tick_parquet_files=tick_files, tick_is_trade=tick_is_trade,
        )
        oos_res = wf_raw.pop("runResult")
        oos_s, oos_e = int(wf_raw.get("oosStartBar") or 0), int(wf_raw.get("oosEndBar") or md.n_bars)
        report_cfg = dataclasses.replace(cfg, lightweight=False, trade_from_bar=oos_s, risk_free_per_day=window_rates(md, cfg, oos_s, oos_e))
        rep = build_report(
            oos_res, md, report_cfg, settings={**settings, "run": eff_run}, freeze_id=freeze_id,
            until_latest=run_record["untilLatest"], resolved_until=run_record["resolvedUntil"],
            benchmark_prices=bench_prices, benchmark_label=bench_label, benchmark_mode=bench_mode,
            risk_free_info=rf_info, spec_footnotes=spec_footnotes,
        )
        return wf_raw, oos_res, rep

    wf_res, oos_res, report = await asyncio.to_thread(_run)
    await asyncio.to_thread(_persist_report_artifacts, run_dir, report, bar_count=md.n_bars)
    write_text_atomic(run_dir / "walk_forward.json", json.dumps(wf_res, ensure_ascii=False))
    await asyncio.to_thread(_write_parquet_rows, run_dir / "tables" / "windows.parquet", wf_res.get("windows") or [])
    wf_metrics = {**report["work"]["stats"], "windows": len(wf_res.get("windows") or []), "efficiency": wf_res.get("efficiency"), "handoffCosts": wf_res.get("totalHandoffCloseCost")}
    wf_config = {
        "axes": axes, "windowType": wf_window_type, "unit": wf_unit, "trainLength": wf_train, "testLength": wf_test,
        "trainMonths": wf_train if wf_unit == "month" else None, "testMonths": wf_test if wf_unit == "month" else None,
        "warmupBars": wf_warmup, "warmupDuration": wf_warmup_dur, "pickBy": wf_pick_by,
    }
    return dict(
        effectiveSettings={**settings, "run": eff_run, "walkForward": wf_config}, metrics=wf_metrics,
        closedPnls=report["closedPnls"], warnings=[*extra_warnings, *oos_res.warnings], symbols=sym_meta,
        tested=tested_span, reportBuilt=True, engineBuildId=oos_res.engine_build_id or None,
        assetClass=md.specs[0].asset_class if md.specs else None,
    )


async def compute_strategy_run(run_record: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
    """Execute a strategy run (single / sweep / walk_forward / notebook_backtest) in subprocess."""
    settings, mode = run_record["settings"], run_record["runKind"]
    entry_name = str(services.source / run_record["entry"])
    if not (services.source / run_record["entry"]).is_file():
        raise ContractError("not_found", t("Strategy entry file '{entry}' was not found.", entry=run_record["entry"]))
    source_code = services.entry(run_record)
    check_project_inputs(services.source, run_record["entry"], settings.get("params") or {}, args.get("axes") or ())
    common_dir, run_id, freeze_id = str(services.common), run_record["id"], run_record["freezeId"]
    run_dir = services.run_store.run_dir(run_id)
    run_dir.mkdir(parents=True)
    freeze_meta = services.freeze_store.get(freeze_id)["meta"]

    def _emit_progress(stage: str, done: int, total: int) -> None:
        services.progress(compact_progress({"runId": run_id, "number": run_record["number"], "stage": stage, "done": done, "total": total, "progress": done / max(total, 1)}))

    _emit_progress("loading", 0, 1)
    exec_mode = resolve_execution_mode(settings.get("run"), fallback_event_mode=freeze_meta.get("eventMode"))

    with services.freeze_store.lease(freeze_id):
        if exec_mode.is_tick_driven:
            return await _compute_tick_run(
                run_record, args, services, source_code=source_code, entry_name=entry_name, common_dir=common_dir,
                run_dir=run_dir, freeze_id=freeze_id, event_mode=exec_mode.event_mode, emit_progress=_emit_progress,
            )
        md, cfg, info, eff_run = await _load_run_inputs(
            freeze_id=freeze_id, settings=settings, bindings=run_record["bindings"], services=services,
            temp_signal=args.get("tempSignal"), allowed_temp_roots=[services.root],
            hydrated_terms=args.get("hydratedTermsById"),
        )
        rf_val, rf_info = await strategy_inputs.resolve_risk_free_for_run(services.freeze_store, eff_run["riskFree"], md, cfg.annualization, freeze_id)
        cfg = dataclasses.replace(cfg, risk_free_per_day=rf_val)
        bench_prices, bench_label, bench_mode = await strategy_inputs.resolve_benchmark_for_run(
            services.freeze_store, eff_run["benchmark"], md, freeze_id, account_currency=eff_run.get("currency")
        )
        mag_bars, intrabar_ticks, intrabar_is_trade = await asyncio.to_thread(
            _resolve_bar_intrabar_inputs, services.freeze_store, freeze_id, cfg, eff_run, md.specs
        )
        sym_meta = _build_sym_meta(md.specs)
        tested_span = {"start": info.get("start") or (freeze_meta.get("coverage") or {}).get("start"), "end": info.get("end") or run_record["resolvedUntil"], "bars": md.n_bars}
        extra_warnings: list[dict[str, Any]] = []
        if args.get("depthConflictNote"):
            extra_warnings.append({"code": "source_depth_conflict", "severity": "info", "message": str(args["depthConflictNote"])})
        seen_warn_codes = {str(w.get("code") or "") for w in extra_warnings}
        for fw in (info.get("warnings") or ()):
            if isinstance(fw, dict) and fw.get("message"):
                w_code = str(fw.get("code") or fw.get("kind") or "")
                if w_code and w_code in seen_warn_codes:
                    continue
                if w_code:
                    seen_warn_codes.add(w_code)
                extra_warnings.append({
                    "code": w_code or "freeze_warning",
                    "severity": str(fw.get("severity") or "warning"),
                    **{k: v for k, v in fw.items() if k not in ("code", "severity")},
                })
        if args.get("liquidationsWarning") and "liquidations_partial_coverage" not in seen_warn_codes:
            extra_warnings.append({
                "code": "liquidations_partial_coverage",
                "severity": "warning",
                "message": str(args["liquidationsWarning"]),
            })

        spec_footnotes = info.get("specFootnotes") or []
        if mode in ("single", "notebook_backtest"):
            return await _compute_bar_single(run_record, settings, eff_run, md, cfg, bench_prices, bench_label, bench_mode, rf_info, source_code, entry_name, common_dir, run_dir, freeze_id, extra_warnings, sym_meta, tested_span, _emit_progress, mag_bars=mag_bars, tick_files=intrabar_ticks, tick_is_trade=intrabar_is_trade, spec_footnotes=spec_footnotes)
        if mode == "sweep":
            return await _compute_bar_sweep(args, settings, eff_run, md, cfg, source_code, entry_name, common_dir, run_dir, extra_warnings, sym_meta, tested_span, _emit_progress, mag_bars=mag_bars, tick_files=intrabar_ticks, tick_is_trade=intrabar_is_trade)
        return await _compute_bar_wf(run_record, args, settings, eff_run, md, cfg, bench_prices, bench_label, bench_mode, rf_info, source_code, entry_name, common_dir, run_dir, freeze_id, extra_warnings, sym_meta, tested_span, _emit_progress, mag_bars=mag_bars, tick_files=intrabar_ticks, tick_is_trade=intrabar_is_trade, spec_footnotes=spec_footnotes)


def _sweep_cell_info(run: dict[str, Any], cell: int | None) -> dict[str, Any] | None:
    if cell is None or not run.get("directory"):
        return None
    sweep_path = Path(run["directory"]) / "sweep.json"
    if not sweep_path.is_file():
        return None
    cells = json.loads(sweep_path.read_text(encoding="utf-8")).get("cells") or []
    idx = int(cell)
    if 0 <= idx < len(cells) and isinstance(cells[idx], dict):
        return cells[idx]
    return None


def _baseline_metrics_for_verify(run: dict[str, Any], cell: int | None) -> dict[str, Any]:
    cell_info = _sweep_cell_info(run, cell)
    if cell_info is not None and isinstance(cell_info.get("metrics"), dict):
        return dict(cell_info["metrics"])
    return dict(run.get("metrics") or {})


def _slice_verify_bar_window(
    md: Any,
    info: dict[str, Any],
    args: dict[str, Any],
    tick_kind: str,
) -> Any:
    start_override = args.get("start")
    if start_override:
        start_ts = pd.Timestamp(str(start_override))
        start_ts = start_ts.tz_convert("UTC") if start_ts.tzinfo is not None else start_ts.tz_localize("UTC")
        start_bar = int(np.searchsorted(md.open_times_ns, int(start_ts.as_unit("ns").value), side="left"))
        if start_bar >= md.n_bars:
            raise ContractError("no_data", t("No real {kind} files found for tick verification.", kind=tick_kind))
        if start_bar > 0:
            md = slice_market_data(md, start_bar, md.n_bars)
    end_override = str(args.get("end") or "").strip()
    if end_override and end_override.lower() != "latest":
        end_ns_excl: int | None = None
        if len(end_override) == 10 and end_override[4:5] == "-" and end_override[7:8] == "-":
            cals = info.get("calendars") if isinstance(info, dict) else None
            if isinstance(cals, dict) and len(cals) == 1:
                from . import research_calendar

                cal_clock = next(iter(cals.values()))
                if isinstance(cal_clock, dict) and cal_clock.get("timezone"):
                    _, end_ns_excl = research_calendar.window_ns(cal_clock, end_override, end_override)
            if end_ns_excl is None:
                end_ns_excl = int((pd.Timestamp(f"{end_override}T00:00:00Z") + pd.Timedelta(days=1)).as_unit("ns").value)
        else:
            end_ts = pd.Timestamp(end_override)
            end_ts = end_ts.tz_convert("UTC") if end_ts.tzinfo is not None else end_ts.tz_localize("UTC")
            end_ns_excl = int(end_ts.as_unit("ns").value) + 1
        end_bar = int(np.searchsorted(md.open_times_ns, end_ns_excl, side="left"))
        if end_bar <= 0:
            raise ContractError("no_data", t("No real {kind} files found for tick verification.", kind=tick_kind))
        if end_bar < md.n_bars:
            md = slice_market_data(md, 0, end_bar)
    return md


async def _replay_bar_strategy_on_ticks(
    *,
    args: dict[str, Any],
    run: dict[str, Any],
    services: Any,
    settings: dict[str, Any],
    params: dict[str, Any],
    freeze_id: str,
    verify_freeze_id: str,
    tick_kind: str,
    source_code: str,
    entry_name: str,
    common_dir: str,
) -> tuple[Any, int]:
    verify_run_cfg = {**dict(settings.get("run") or {}), "intrabar": "tick", "tickKind": tick_kind}
    verify_run_cfg.pop("magnifierTimeframe", None)
    from .market_precheck import reject_tick_liquidations

    eff_data_cfg = dict(settings.get("data") or {})
    freeze_row = services.freeze_store.get(freeze_id) if hasattr(services.freeze_store, "get") else None
    freeze_extras = ((freeze_row or {}).get("meta") or {}).get("extras") or {}
    if "liquidations" in freeze_extras and "liquidations" not in (eff_data_cfg.get("extras") or ()):
        eff_data_cfg["extras"] = [*(eff_data_cfg.get("extras") or ()), "liquidations"]
    reject_tick_liquidations(eff_data_cfg, verify_run_cfg)
    with services.freeze_store.lease(freeze_id):
        md, bar_cfg, info, eff_run = await _load_run_inputs(
            freeze_id=freeze_id,
            settings={**settings, "params": params, "run": verify_run_cfg},
            bindings=run.get("bindings") or [],
            services=services,
            temp_signal=args.get("tempSignal"),
            allowed_temp_roots=[services.root] if hasattr(services, "root") else None,
            hydrated_terms=args.get("hydratedTermsById"),
        )
        if "liquidations" in (info.get("extras") or {}):
            reject_tick_liquidations({**eff_data_cfg, "extras": ["liquidations"]}, verify_run_cfg)
        md = _slice_verify_bar_window(md, info, args, tick_kind)
        rf_val, _ = await strategy_inputs.resolve_risk_free_for_run(
            services.freeze_store, eff_run["riskFree"], md, bar_cfg.annualization, freeze_id
        )
        bar_cfg = dataclasses.replace(bar_cfg, risk_free_per_day=rf_val)
    tick_files, total_ticks, _ = await asyncio.to_thread(_tick_files_for_freeze, services.freeze_store, verify_freeze_id, tick_kind, md.specs)
    if not tick_files:
        raise ContractError("no_data", t("No real {kind} files found for tick verification.", kind=tick_kind))

    def _run_bar_verify():
        verify_cfg = dataclasses.replace(bar_cfg, lightweight=False, intrabar="tick")
        if run.get("runKind") == "walk_forward":
            wf_dir = Path(run["directory"]) if run.get("directory") else services.run_store.run_dir(run["id"])
            wf_params = _load_wf_params(run, wf_dir)
            if wf_params is None:
                raise ContractError("not_found", t("Walk-Forward parameters were not found for this run."))
            wf_raw = run_walk_forward(
                md,
                wf_params["axes"],
                verify_cfg,
                source=source_code,
                filename=entry_name,
                common_dir=common_dir,
                window_type=str(wf_params.get("windowType") or "rolling"),
                unit=str(wf_params.get("unit") or "month"),
                train_length=int(wf_params.get("trainLength") or wf_params.get("trainMonths") or 12),
                test_length=int(wf_params.get("testLength") or wf_params.get("testMonths") or 3),
                warmup_bars=wf_params.get("warmupBars"),
                warmup_duration=wf_params.get("warmupDuration"),
                pick_by=str(wf_params.get("pickBy") or "sharpe"),
                base_params=verify_cfg.params,
                max_workers=strategy_settings.default_worker_count(),
                include_run_result=True,
                tick_parquet_files=tick_files,
                tick_is_trade=(tick_kind == "trades"),
            )
            return wf_raw["runResult"]
        strat = instantiate_strategy_from_source(source_code, bar_cfg.params, filename=entry_name, common_dir=common_dir)
        eng = ClockEngine(md, strat, verify_cfg)
        try:
            return eng.run(tick_parquet_files=tick_files, tick_is_trade=(tick_kind == "trades"))
        finally:
            eng.dispose()

    return await asyncio.to_thread(_run_bar_verify), total_ticks


async def _replay_tick_strategy_on_ticks(
    *,
    args: dict[str, Any],
    run: dict[str, Any],
    services: Any,
    settings: dict[str, Any],
    params: dict[str, Any],
    freeze_id: str,
    verify_freeze_id: str,
    tick_kind: str,
    source_code: str,
    entry_name: str,
    common_dir: str,
) -> tuple[Any, int]:
    run_cfg = {**dict(settings.get("run") or {}), "eventMode": tick_kind, "intrabar": "tick", "tickKind": tick_kind}
    run_cfg.pop("magnifierTimeframe", None)
    limits_extra = await asyncio.to_thread(services.freeze_store.read_extra, freeze_id, "limits")
    verify_limits_extra = (
        await asyncio.to_thread(services.freeze_store.read_extra, verify_freeze_id, "limits")
        if verify_freeze_id and verify_freeze_id != freeze_id
        else None
    )
    base_limits = dict(_extract_extra_by_instrument(limits_extra) or {})
    for iid, item in (_extract_extra_by_instrument(verify_limits_extra) or {}).items():
        if isinstance(item, dict):
            base_limits[str(iid)] = strategy_specs._merge_hydrated_item(base_limits.get(str(iid)), item)
    verify_row = await asyncio.to_thread(services.freeze_store.get, verify_freeze_id)
    verify_ca_extra = await asyncio.to_thread(services.freeze_store.read_extra, verify_freeze_id, "corporate_actions")
    if isinstance(verify_row, dict):
        strategy_inputs.require_corporate_actions_for_freeze(
            verify_row.get("meta"),
            ca_extra=verify_ca_extra,
            freeze_id=str(verify_freeze_id),
        )
    verify_instruments = ((verify_row or {}).get("meta") or {}).get("instruments") or []
    terms_by_id = await strategy_specs.hydrate_terms_by_id(
        getattr(services, "ctx", None),
        verify_instruments,
        base_limits or None,
        prehydrated=args.get("hydratedTermsById"),
    )
    specs, tick_cfg, info, eff_run = await asyncio.to_thread(
        strategy_inputs.build_tick_specs_and_config,
        services.freeze_store, verify_freeze_id, run_cfg, terms_by_id=terms_by_id,
        fallback_freeze_id=freeze_id,
    )
    tick_cfg.params = params
    signals_frames = await _load_signal_frames(
        verify_freeze_id,
        settings,
        run.get("bindings") or [],
        services,
        args.get("tempSignal"),
        [services.root] if hasattr(services, "root") else None,
    )
    tick_signals = await asyncio.to_thread(
        strategy_inputs.build_tick_signals, signals_frames, info.get("instruments") or [], specs
    )
    tick_aux = await asyncio.to_thread(
        strategy_inputs.load_tick_aux_data_from_freeze,
        services.freeze_store, verify_freeze_id, specs, info, eff_run,
    )
    tick_files, total_ticks, _ = await asyncio.to_thread(_tick_files_for_freeze, services.freeze_store, verify_freeze_id, tick_kind, specs)
    if not tick_files:
        raise ContractError("no_data", t("No real {kind} files found for tick verification.", kind=tick_kind))

    def _run_tick_verify():
        strat = instantiate_strategy_from_source(source_code, tick_cfg.params, filename=entry_name, common_dir=common_dir)
        eng = RustClockEngine(
            None,
            strat,
            dataclasses.replace(tick_cfg, lightweight=False),
            specs=specs,
            fx_events=tick_aux["fx_events"],
            funding_events=tick_aux["funding_events"],
            corporate_actions=tick_aux["corporate_actions"],
            session_boundaries=tick_aux["session_boundaries"],
            mark_events=tick_aux["mark_events"],
            index_events=tick_aux["index_events"],
            extra_series=tick_aux["extra_series"],
            signals=tick_signals or None,
            fundamentals=tick_aux.get("fundamentals"),
        )
        try:
            return eng.run_tick_parquet(tick_files, is_trade=(tick_kind == "trades"))
        finally:
            eng.dispose()

    return await asyncio.to_thread(_run_tick_verify), total_ticks


def _build_verify_on_ticks_payload(
    *,
    run: dict[str, Any],
    args: dict[str, Any],
    cell: int | None,
    verify_freeze_id: str,
    tick_kind: str,
    tick_res: Any,
    total_ticks: int,
    orig_meta: dict[str, Any],
    services: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    baseline_metrics = _baseline_metrics_for_verify(run, cell)
    verify_metrics = dict(tick_res.stats)
    deltas = {
        k: round(float(verify_metrics[k]) - float(baseline_metrics[k]), 6)
        for k in ("totalReturn", "cagr", "sharpe", "maxDrawdown", "winRate", "trades")
        if isinstance(verify_metrics.get(k), (int, float)) and isinstance(baseline_metrics.get(k), (int, float))
    }
    verify_meta = (services.freeze_store.get(verify_freeze_id) or {}).get("meta") or {}
    raw_verify_cov = verify_meta.get("coverage")
    verify_cov: dict[str, Any] = raw_verify_cov if isinstance(raw_verify_cov, dict) else {}
    raw_start = args.get("start") or verify_cov.get("start") or orig_meta.get("start")
    raw_end = args.get("end") or verify_cov.get("end") or orig_meta.get("end") or run.get("resolvedUntil")
    payload = {
        "computed": True,
        "verifyFreezeId": verify_freeze_id,
        "tickKind": tick_kind,
        "ticksProcessed": int(tick_res.ticks_processed or total_ticks),
        "engineBuildId": tick_res.engine_build_id or None,
        "baselineMetrics": baseline_metrics,
        "verifiedMetrics": verify_metrics,
        "deltas": deltas,
        "verifiedRange": {
            "start": str(raw_start)[:10] if raw_start else None,
            "end": str(raw_end)[:10] if raw_end else None,
        },
        "costs": tick_res.costs,
        "warnings": tick_res.warnings,
        "cell": cell,
    }
    return payload, verify_metrics


async def _analyze_verify_on_ticks(args: dict[str, Any], run: dict[str, Any], services: Any, settings: dict[str, Any], freeze_id: str, run_dir: Path, cell: int | None, source_code: str, entry_name: str, common_dir: str) -> dict[str, Any]:
    from ..native.strategy_engine.runtime import _detect_hooks

    verify_freeze_id = args.get("verifyFreezeId")
    if not verify_freeze_id:
        raise ContractError("unavailable", t("verify_on_ticks requires a prepared real tick freeze."))
    tick_kind = str(args.get("tickKind") or "quotes")
    cell_info = _sweep_cell_info(run, cell)
    params = {**dict(settings.get("params") or {}), **(dict(cell_info.get("params") or {}) if cell_info is not None else {})}
    hooks = _detect_hooks(instantiate_strategy_from_source(source_code, params, filename=entry_name, common_dir=common_dir))
    orig_meta = (services.freeze_store.get(freeze_id) or {}).get("meta") or {} if freeze_id else {}
    orig_has_bars = bool((orig_meta.get("partitions") or []) or (orig_meta.get("streams") or {}).get("bars"))
    use_bar_intrabar_tick = bool((hooks["on_bars"] or hooks["on_bar"]) and not (hooks["on_tick"] or hooks["on_trade"]) and orig_has_bars)

    with services.freeze_store.lease(verify_freeze_id):
        replay_fn = _replay_bar_strategy_on_ticks if use_bar_intrabar_tick else _replay_tick_strategy_on_ticks
        tick_res, total_ticks = await replay_fn(
            args=args, run=run, services=services, settings=settings, params=params,
            freeze_id=freeze_id, verify_freeze_id=verify_freeze_id, tick_kind=tick_kind,
            source_code=source_code, entry_name=entry_name, common_dir=common_dir,
        )

    payload, verify_metrics = _build_verify_on_ticks_payload(
        run=run, args=args, cell=cell, verify_freeze_id=verify_freeze_id,
        tick_kind=tick_kind, tick_res=tick_res, total_ticks=total_ticks,
        orig_meta=orig_meta, services=services,
    )
    target_dir = services.run_store.cell_dir(run["id"], int(cell)) if cell is not None else run_dir
    analyses_dir = target_dir / "analyses"
    analyses_dir.mkdir(parents=True, exist_ok=True)
    write_text_atomic(analyses_dir / "verify_on_ticks.json", json.dumps(payload, ensure_ascii=False))
    return {"runId": run["id"], "kind": "verify_on_ticks", "cell": cell, "data": payload, "summary": build_run_summary_card(run, verify_metrics)}


async def _analyze_expand_cell(args, run, services, settings, md, cfg, eff_run, rf_info, freeze_id, source_code, entry_name, common_dir, *, spec_footnotes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if run.get("runKind") != "sweep":
        raise ContractError("invalid_input", t("expand_cell is only supported for sweep runs."))
    cell_idx = int(args["cell"])
    sweep_path = Path(run["directory"]) / "sweep.json"
    if not sweep_path.is_file():
        raise ContractError("not_found", t("Sweep data was not found for this run."))
    cells = json.loads(sweep_path.read_text(encoding="utf-8")).get("cells") or []
    if cell_idx < 0 or cell_idx >= len(cells):
        raise ContractError("invalid_input", t("Cell index {cell} is out of range.", cell=cell_idx))
    cell_info = cells[cell_idx]
    if cell_info["state"] != "completed":
        raise ContractError("conflict", t("This cell has no completed result and restorable parameters."))
    cell_params = dict(cell_info.get("params") or {})
    bench_prices, bench_label, bench_mode = await strategy_inputs.resolve_benchmark_for_run(
        services.freeze_store, eff_run["benchmark"], md, freeze_id, account_currency=eff_run.get("currency")
    )

    def _build_cell_report() -> dict[str, Any]:
        cell_dir = services.run_store.cell_dir(run["id"], cell_idx)
        tables_dir = cell_dir / "tables"
        out_dir = None
        if cfg.execution_mode.uses_intrabar_tick:
            tables_dir.mkdir(parents=True, exist_ok=True)
            out_dir = str(tables_dir)
        cell_cfg = dataclasses.replace(cfg, lightweight=False, output_tables_dir=out_dir, params={**cfg.params, **cell_params})
        mag_bars, intrabar_ticks, intrabar_is_trade = _resolve_bar_intrabar_inputs(
            services.freeze_store, freeze_id, cell_cfg, eff_run, md.specs
        )
        strat = instantiate_strategy_from_source(source_code, cell_cfg.params, filename=entry_name, common_dir=common_dir)
        eng = ClockEngine(md, strat, cell_cfg, magnifier_bars=mag_bars)
        try:
            res = eng.run(tick_parquet_files=intrabar_ticks, tick_is_trade=intrabar_is_trade)
        finally:
            eng.dispose()
        rep = build_report(
            res, md, cell_cfg, settings={**settings, "params": cell_cfg.params, "run": eff_run}, freeze_id=freeze_id,
            until_latest=run.get("untilLatest", True), resolved_until=run.get("resolvedUntil"),
            benchmark_prices=bench_prices, benchmark_label=bench_label, benchmark_mode=bench_mode,
            risk_free_info=rf_info, spec_footnotes=spec_footnotes,
        )
        _persist_report_artifacts(cell_dir, rep, bar_count=md.n_bars, cell=cell_idx, params=cell_params, reportBuilt=True)
        return _cell_result(run, cell_idx, {**rep, "params": cell_params})

    return await asyncio.to_thread(_build_cell_report)


def _load_wf_params(run: dict[str, Any], run_dir: Path) -> dict[str, Any] | None:
    if run["runKind"] != "walk_forward":
        return None
    wf_params = (run.get("effectiveSettings") or {}).get("walkForward")
    if wf_params is not None:
        return wf_params
    wpath = run_dir / "walk_forward.json"
    if not wpath.is_file():
        raise ContractError("not_found", t("Walk-Forward parameters were not found for this run."))
    wf_doc = json.loads(wpath.read_text(encoding="utf-8"))
    return {
        "axes": wf_doc.get("axes") or [], "windowType": wf_doc.get("windowType") or "rolling",
        "unit": wf_doc.get("unit") or "month", "trainLength": wf_doc.get("trainLength") or wf_doc.get("trainMonths") or 12,
        "testLength": wf_doc.get("testLength") or wf_doc.get("testMonths") or 3,
        "warmupBars": wf_doc.get("warmupBars"), "warmupDuration": wf_doc.get("warmupDuration"),
        "pickBy": wf_doc.get("pickBy") or "sharpe",
    }


async def analyze_strategy_run(kind: str, args: dict[str, Any], run: dict[str, Any], services: Any) -> dict[str, Any]:
    """Execute on-demand analyses (`lookahead`, `by_year`, `strategy_cost_sensitivity`, `expand_cell`, `verify_on_ticks`) in subprocess."""
    if kind not in ("lookahead", "by_year", "strategy_cost_sensitivity", "expand_cell", "verify_on_ticks"):
        raise ContractError("invalid_input", t("Unsupported strategy analysis: {kind}", kind=kind))
    freeze_id = run.get("freezeId")
    if not freeze_id:
        raise ContractError("unavailable", t("This run has no recorded freezeId to reproduce."))

    run_dir = services.run_store.run_dir(run["id"])
    cell = args.get("cell")
    if cell is not None and kind != "expand_cell":
        run_dir = services.run_store.cell_dir(run["id"], int(cell))
    entry_name, source_code, common_dir = str(services.source / run["entry"]), services.entry(run), str(services.common)
    settings = dict(run["settings"])
    if run.get("effectiveSettings"):
        settings["run"] = run["effectiveSettings"]["run"]

    if kind == "verify_on_ticks":
        return await _analyze_verify_on_ticks(args, run, services, settings, freeze_id, run_dir, cell, source_code, entry_name, common_dir)

    wf_params = _load_wf_params(run, run_dir)
    cell_info = _sweep_cell_info(run, cell) if (cell is not None and kind != "expand_cell") else None
    cell_params = dict(cell_info.get("params") or {}) if cell_info is not None else None
    freeze_row = services.freeze_store.get(freeze_id)
    freeze_meta = (freeze_row or {}).get("meta") or {}
    exec_mode = resolve_execution_mode(settings.get("run"), fallback_event_mode=freeze_meta.get("eventMode"))

    with services.freeze_store.lease(freeze_id):
        if exec_mode.is_tick_driven:
            return await strategy_validation.analyze_tick_strategy_run(
                kind,
                args,
                run,
                services,
                settings,
                freeze_id=freeze_id,
                event_mode=exec_mode.event_mode,
                run_dir=run_dir,
                cell_params=cell_params,
                wf_params=wf_params,
                source_code=source_code,
                entry_name=entry_name,
                common_dir=common_dir,
                tick_files_loader=_tick_files_for_freeze,
                minimal_report_data=_minimal_report_data_for_ticks,
                persist_report=_persist_report_artifacts,
                cell_result_fn=_cell_result,
                extract_extra_fn=_extract_extra_by_instrument,
            )

        md, cfg, info, eff_run = await _load_run_inputs(
            freeze_id=freeze_id, settings=settings, bindings=run["bindings"], services=services,
            temp_signal=args.get("tempSignal"), allowed_temp_roots=[services.root],
            hydrated_terms=args.get("hydratedTermsById"),
        )
        if cell_params:
            cfg = dataclasses.replace(cfg, params={**cfg.params, **cell_params})
        rf_val, rf_info = await strategy_inputs.resolve_risk_free_for_run(services.freeze_store, eff_run["riskFree"], md, cfg.annualization, freeze_id)
        cfg = dataclasses.replace(cfg, risk_free_per_day=rf_val)
        if kind == "expand_cell":
            return await _analyze_expand_cell(
                args, run, services, settings, md, cfg, eff_run, rf_info, freeze_id,
                source_code, entry_name, common_dir, spec_footnotes=info.get("specFootnotes") or [],
            )
        mag_bars, intrabar_ticks, intrabar_is_trade = await asyncio.to_thread(
            _resolve_bar_intrabar_inputs, services.freeze_store, freeze_id, cfg, eff_run, md.specs
        )
        return await strategy_validation.run_bar_followup_analysis(
            kind, args, run, md, cfg,
            is_wf=run["runKind"] == "walk_forward", wf_params=wf_params,
            source_code=source_code, entry_name=entry_name, common_dir=common_dir, run_dir=run_dir,
            mag_bars=mag_bars, tick_files=intrabar_ticks, tick_is_trade=intrabar_is_trade,
        )
