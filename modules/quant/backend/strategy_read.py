"""Strategy read projections (14-section report, sweep, walk_forward, analyses, monte_carlo, publish).

Runs inside Quant's main process without importing ``_talyx_quant_engine``.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views, public_pages, strategy_ai
from .public_runs import project_run_part
from .run_flow import COMPLETED
from .run_store import resolve_until_intent

SECTION_IDS: frozenset[str] = frozenset({
    "summary", "equity", "periods", "rolling", "longShort", "trades",
    "orders", "account", "sectors", "instruments", "style", "costs", "crisis", "settings",
})
ALLOWED_TABLES: frozenset[str] = frozenset({"trades", "orders", "fills", "ledger", "daily", "rebalances", "log", "cells", "windows"})
ANALYSIS_PARTS: frozenset[str] = frozenset({"lookahead", "by_year", "strategy_cost_sensitivity", "verify_on_ticks"})


def _sweep_edges(axes: list[dict[str, Any]], best_params: dict[str, Any]) -> list[dict[str, Any]]:
    edges = []
    for axis in axes:
        name = axis["name"]
        vals = axis.get("values") or []
        if len(vals) < 2 or name not in best_params:
            continue
        cur = best_params[name]
        if cur == vals[0]:
            edges.append({"axis": name, "at": "low", "value": cur})
        elif cur == vals[-1]:
            edges.append({"axis": name, "at": "high", "value": cur})
    return edges


def _sweep_neighbours(axes: list[dict[str, Any]], cells: list[dict[str, Any]], index: int, metric: str) -> dict[str, Any]:
    target = cells[index]["params"]
    axis_vals = {a["name"]: list(a.get("values") or []) for a in axes}
    scores: list[float] = []
    for i, c in enumerate(cells):
        if i == index or c.get("state") != "completed":
            continue
        dist = 0
        for name, vals in axis_vals.items():
            try:
                d = abs(vals.index(c["params"].get(name)) - vals.index(target.get(name)))
            except ValueError:
                dist = 99
                break
            dist += d
        if dist == 1:
            val = (c.get("metrics") or {}).get(metric)
            if isinstance(val, (int, float)):
                scores.append(float(val))
    return {"ran": len(scores), "mean": (sum(scores) / len(scores)) if scores else None}


def _monte_carlo_pure(pnls: list[float], capital: float, *, simulations: int, seed: int) -> dict[str, Any]:
    """Pure-numpy Monte Carlo resampling (never loads ``_talyx_quant_engine`` in main process)."""
    from ..native.strategy_engine.analysis import run_monte_carlo

    return run_monte_carlo(pnls, capital, simulations=simulations, seed=seed)


def _read_monte_carlo_part(args: dict[str, Any], run: dict[str, Any], services: Any, cell: int | None) -> dict[str, Any]:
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
    mc = _monte_carlo_pure(pnls, capital, simulations=simulations, seed=seed)
    return {"runId": run["id"], "part": "monte_carlo", "data": mc, **mc}


async def _read_sweep_part(args: dict[str, Any], run: dict[str, Any], services: Any, run_dir: Any, cell: int | None, uncompacted: bool) -> dict[str, Any]:
    spath = run_dir / "sweep.json"
    if not spath.is_file():
        raise ContractError("not_found", t("Sweep data was not found for this run."))
    sweep_doc = json.loads(spath.read_text(encoding="utf-8"))
    selected = cell if cell is not None else run.get("selectedCell")
    if selected is not None:
        picked = sweep_doc["cells"][selected]
        picked["edges"] = _sweep_edges(sweep_doc["axes"], picked["params"])
        near = _sweep_neighbours(sweep_doc["axes"], sweep_doc["cells"], selected, sweep_doc["metric"])
        picked["neighbours"], picked["neighbourCount"] = near["mean"], near["ran"]
        picked["reportBuilt"] = (services.run_store.cell_dir(run["id"], selected) / "report.json").is_file()
    full_resp = {"runId": run["id"], "part": "sweep", "data": sweep_doc}
    if uncompacted or (args.get("format") != "file" and ai_views.size(full_resp) <= ai_views.BUDGET):
        return full_resp
    if args.get("format") == "file":
        return await public_pages.complete_json(services.ctx, full_resp, "sweep.json")
    cells = sweep_doc.get("cells") or []
    base_doc = {k: v for k, v in sweep_doc.items() if k != "cells"}
    kept = ai_views.fit(
        cells,
        lambda subset: {"runId": run["id"], "part": "sweep", "compact": True, "data": {**base_doc, "cells": subset, "cellsTotal": len(cells), "cellsTruncated": True}},
        budget=ai_views.BUDGET,
    )
    compact = {"runId": run["id"], "part": "sweep", "compact": True, "data": {**base_doc, "cells": kept, "cellsTotal": len(cells), "cellsTruncated": len(kept) < len(cells)}}
    if ai_views.size(compact) <= ai_views.BUDGET:
        return compact
    return await public_pages.complete_json(services.ctx, full_resp, "sweep.json")


async def _read_wf_or_analysis_part(part: str, args: dict[str, Any], run: dict[str, Any], services: Any, run_dir: Any, cell: int | None, uncompacted: bool) -> dict[str, Any]:
    if part == "walk_forward":
        wpath = run_dir / "walk_forward.json"
        if not wpath.is_file():
            raise ContractError("not_found", t("Walk-Forward data was not found for this run."))
        doc = json.loads(wpath.read_text(encoding="utf-8"))
        full_resp = {"runId": run["id"], "part": "walk_forward", "data": doc}
        if uncompacted or (args.get("format") != "file" and ai_views.size(full_resp) <= ai_views.BUDGET):
            return full_resp
        if args.get("format") == "file":
            return await public_pages.complete_json(services.ctx, full_resp, "walk_forward.json")
        base_wf = {k: v for k, v in doc.items() if k not in ("stitched", "stitchedDates", "stitchedCloseTimes")}
        base_wf["stitchedSummary"] = strategy_ai.series_of(doc.get("stitched"))
        fitted = ai_views.fit_cap(lambda cap: {"runId": run["id"], "part": "walk_forward", "compact": True, "data": strategy_ai.lean(base_wf, cap)}, budget=ai_views.BUDGET)
        return fitted if (fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET) else await public_pages.complete_json(services.ctx, full_resp, "walk_forward.json")

    parent = services.run_store.cell_dir(run["id"], int(cell)) if cell is not None else run_dir
    apath = parent / "analyses" / f"{part}.json"
    if not apath.is_file():
        return {"runId": run["id"], "part": part, **({"cell": int(cell)} if cell is not None else {}), "data": {"computed": False}}
    doc = json.loads(apath.read_text(encoding="utf-8"))
    resp = {"runId": run["id"], "part": part, **({"cell": int(cell)} if cell is not None else {}), "data": doc}
    if uncompacted or ai_views.size(resp) <= ai_views.BUDGET:
        return resp
    fitted = ai_views.fit_cap(lambda cap: {"runId": run["id"], "part": part, "compact": True, "data": strategy_ai.lean(doc, cap)}, budget=ai_views.BUDGET)
    return fitted if (fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET) else await public_pages.complete_json(services.ctx, resp, f"{part}.json")


def _normalize_work_doc(work_raw: dict[str, Any], report_doc: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    work_doc = dict(work_raw or {})
    if "byInstrument" not in work_doc:
        inst_rows = ((report_doc.get("sections") or {}).get("instruments") or {}).get("rows")
        if isinstance(inst_rows, list):
            work_doc["byInstrument"] = inst_rows
    if work_doc.get("barCount") is None:
        fallback = (
            (run.get("tested") or {}).get("bars")
            or (work_doc.get("intradayMetrics") or {}).get("barCount")
            or len(work_doc.get("equity") or [])
        )
        work_doc["barCount"] = int(fallback)
    else:
        work_doc["barCount"] = int(work_doc["barCount"])
    return work_doc


async def _read_report_section(part: str, args: dict[str, Any], run: dict[str, Any], services: Any, report_doc: dict[str, Any], cell: int | None, uncompacted: bool) -> dict[str, Any] | None:
    if part == "work":
        work_doc = _normalize_work_doc(report_doc.get("work") or {}, report_doc, run)
        full_resp = {"runId": run["id"], "part": "work", "reportBuilt": True, "data": work_doc}

        def _compact_work() -> dict[str, Any] | None:
            base = {k: v for k, v in work_doc.items() if k not in ("equity", "drawdown", "benchmark", "plots")}
            base["equitySummary"] = strategy_ai.series_of(work_doc.get("equity"))
            base["drawdownSummary"] = strategy_ai.series_of(work_doc.get("drawdown"))
            base["benchmarkSummary"] = strategy_ai.series_of(work_doc.get("benchmark"))
            if isinstance(work_doc.get("plots"), list):
                base["plots"] = [{"name": p.get("name"), "pane": p.get("pane"), "style": p.get("style"), "points": len(p.get("values") or [])} for p in work_doc["plots"] if isinstance(p, dict)]
            return ai_views.fit_cap(lambda cap: {"runId": run["id"], "part": "work", "reportBuilt": True, "compact": True, "data": strategy_ai.lean(base, cap)}, budget=ai_views.BUDGET)

        return await project_run_part(full_resp, args, services, file_name="work.json", uncompacted=uncompacted, compact_builder=_compact_work)

    if part == "results":
        cpath = (services.run_store.cell_dir(run["id"], int(cell)) / "report.json") if cell is not None else None
        return await _read_results_bundle(run, args, services, report_doc, cell=cell, cpath=cpath, uncompacted=uncompacted)

    if part in SECTION_IDS:
        sec_data = (report_doc.get("sections") or {}).get(part)
        resp = {"runId": run["id"], "part": part, "reportBuilt": True, "data": sec_data}
        if uncompacted or (args.get("format") != "file" and ai_views.size(resp) <= ai_views.BUDGET):
            return resp
        if args.get("format") == "file":
            return await public_pages.complete_json(services.ctx, resp, f"{part}.json")
        fitted = ai_views.fit_cap(lambda cap: {"runId": run["id"], "part": part, "reportBuilt": True, "compact": True, "data": strategy_ai.lean(sec_data, cap)}, budget=ai_views.BUDGET)
        return fitted if (fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET) else await public_pages.complete_json(services.ctx, resp, f"{part}.json")
    return None


async def read_strategy_run_part(
    part: str,
    args: dict[str, Any],
    run: dict[str, Any],
    services: Any,
    *,
    uncompacted: bool = False,
) -> dict[str, Any] | None:
    """Return projected Strategy run part, or ``None`` if ``part`` is not handled here."""
    run_dir = services.run_store.run_dir(run["id"])
    cell = args.get("cell")
    if part == "monte_carlo":
        return _read_monte_carlo_part(args, run, services, cell)
    if part == "sweep":
        return await _read_sweep_part(args, run, services, run_dir, cell, uncompacted)
    if part == "walk_forward" or part in ANALYSIS_PARTS:
        return await _read_wf_or_analysis_part(part, args, run, services, run_dir, cell, uncompacted)

    if cell is not None:
        cpath = services.run_store.cell_dir(run["id"], int(cell)) / "report.json"
        if not cpath.is_file():
            return {"runId": run["id"], "part": part, "cell": int(cell), "reportBuilt": False, "data": None}
        report_doc = json.loads(cpath.read_text(encoding="utf-8"))
    else:
        rpath = run_dir / "report.json"
        if rpath.is_file():
            report_doc = json.loads(rpath.read_text(encoding="utf-8"))
        elif part in (run.get("sections") or {}):
            return await project_run_part(
                {"runId": run["id"], "part": part, "data": run["sections"][part]},
                args, services, file_name=f"{part}.json", uncompacted=uncompacted,
            )
        else:
            raise ContractError("not_found", t("This run has no report yet."))
    return await _read_report_section(part, args, run, services, report_doc, cell, uncompacted)


def _diff_run_settings(base_settings: dict[str, Any], other_settings: dict[str, Any]) -> list[str]:
    base_data = base_settings.get("data") or {}
    other_data = other_settings.get("data") or {}
    diffs: list[str] = []
    b_start = base_data.get("start") or base_data.get("since")
    o_start = other_data.get("start") or other_data.get("since")
    b_until = resolve_until_intent(base_data)
    o_until = resolve_until_intent(other_data)
    if b_start != o_start or b_until != o_until:
        diffs.append(t("period"))
    if base_data.get("timeframe") != other_data.get("timeframe"):
        diffs.append(t("timeframe"))
    if any(base_data.get(k) != other_data.get(k) for k in ("symbol", "symbols", "list", "index")):
        diffs.append(t("instruments"))
    if (base_settings.get("params") or {}) != (other_settings.get("params") or {}):
        diffs.append(t("parameters"))
    if (base_settings.get("run") or {}).get("capital") != (other_settings.get("run") or {}).get("capital"):
        diffs.append(t("capital"))
    if (base_data.get("filingDateMode") or "strict") != (other_data.get("filingDateMode") or "strict"):
        diffs.append(t("filing date mode"))
    if (base_data.get("rawFinancials") or []) != (other_data.get("rawFinancials") or []):
        diffs.append(t("raw financial fields"))
    return diffs


def _compare_single_run(base_settings: dict[str, Any], other_run: dict[str, Any], services: Any) -> dict[str, Any]:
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
    return {
        "runId": other_run["id"],
        "number": int(other_run.get("number") or 0),
        "label": f"#{other_run.get('number') or '?'}",
        "stats": (other_doc.get("work") or {}).get("stats") or other_run.get("stats"),
        "rows": other_rows,
        "against": other_summary.get("againstBenchmark") or {},
        "tradeStats": (other_trades.get("split") or {}).get("all") or {},
        "whatDiffers": _diff_run_settings(base_settings, other_settings),
    }


async def _read_results_bundle(
    run: dict[str, Any],
    args: dict[str, Any],
    services: Any,
    report_doc: dict[str, Any],
    *,
    cell: int | None,
    cpath: Any,
    uncompacted: bool,
) -> dict[str, Any]:
    raw_compare = args.get("compareTo")
    compare_ids = (
        [raw_compare.strip()]
        if isinstance(raw_compare, str) and raw_compare.strip()
        else [str(cid).strip() for cid in (raw_compare if isinstance(raw_compare, list) else []) if str(cid).strip()]
    )
    base_settings = run.get("effectiveSettings") or run["settings"]
    badge = run.get("lookaheadBadge")
    if cell is not None and cpath is not None:
        analysis_file = cpath.parent / "analyses" / "lookahead.json"
        badge = json.loads(analysis_file.read_text(encoding="utf-8")) if analysis_file.is_file() else None
    seen_ids = {run["id"]}
    compared: list[dict[str, Any]] = []
    for other_id in compare_ids:
        if other_id in seen_ids or len(compared) >= 3:
            continue
        seen_ids.add(other_id)
        compared.append(_compare_single_run(base_settings, services.run_store.get(other_id), services))
    full_data: dict[str, Any] = {
        "toc": report_doc.get("toc") or [],
        "sections": report_doc.get("sections") or {},
        "work": _normalize_work_doc(report_doc.get("work") or {}, report_doc, run),
        "lookaheadBadge": badge,
        **({"compared": compared} if compared else {}),
    }
    full_resp = {"runId": run["id"], "part": "results", "reportBuilt": True, "data": full_data}
    if uncompacted or (args.get("format") != "file" and ai_views.size(full_resp) <= ai_views.BUDGET):
        return full_resp
    if args.get("format") == "file":
        return await public_pages.complete_json(services.ctx, full_resp, "results.json")
    compact = strategy_ai.compact_report_for_ai(report_doc, budget=ai_views.BUDGET - 400)
    compact_data = {**compact, "lookaheadBadge": badge, **({"compared": compared} if compared else {})}
    compact_resp = {"runId": run["id"], "part": "results", "reportBuilt": True, "compact": True, "data": compact_data}
    if ai_views.size(compact_resp) <= ai_views.BUDGET:
        return compact_resp
    return await public_pages.complete_json(services.ctx, full_resp, "results.json")


def _validate_publish_metadata(run: dict[str, Any], work: dict[str, Any], daily_df: pd.DataFrame) -> tuple[str, str, pd.Series]:
    insts = work.get("instruments") or ((run.get("symbols") or {}).get("instruments") or [])
    currencies = {inst.get("currency") for inst in insts if inst.get("currency")}
    calendars = [inst.get("calendarId") for inst in insts if inst.get("calendarId")]
    eff_run = (run.get("effectiveSettings") or run.get("settings") or {}).get("run") or {}
    base_currency = work.get("currency") or eff_run.get("currency") or (next(iter(currencies)) if len(currencies) == 1 else None)
    base_calendar = calendars[0] if calendars else None
    if not base_currency or not base_calendar or "closeTime" not in daily_df or daily_df["closeTime"].isna().any():
        raise ContractError("unavailable", t("The report lacks a verified currency, calendar or availability time."))
    available = daily_df["availableAt"] if "availableAt" in daily_df else daily_df["closeTime"]
    if available.isna().any() or (available < daily_df["closeTime"]).any():
        raise ContractError("unavailable", t("The report lacks a verified currency, calendar or availability time."))
    if (work.get("costs") or {}).get("incomplete") or any(w.get("code") == "funding_gap" for w in run.get("warnings", [])):
        raise ContractError("unavailable", t("This run has incomplete settlement data."))
    return str(base_currency), str(base_calendar), pd.to_datetime(available, unit="ms", utc=True)


async def publish_strategy_from_run(run: dict[str, Any], args: dict[str, Any], services: Any, *, default_entry: str) -> dict[str, Any]:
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
    base_currency, base_calendar, avail_series = _validate_publish_metadata(run, work, daily_df)
    out_df = pd.DataFrame({
        "date": daily_df["date"].astype("string"),
        "value": pd.to_numeric(daily_df["return"], errors="coerce").astype("float64"),
        "equity": pd.to_numeric(daily_df["equity"], errors="coerce").astype("float64"),
        "availableAt": avail_series,
    })
    return services.library.publish_from_frame(
        kind="strategy_returns", values=out_df, source_kind="strategy_run", workspace_id=run["workspaceId"],
        name=args.get("name") or run.get("name"), item_id=args.get("itemId"), object_id=run.get("objectId"),
        run_id=run["id"], freeze_id=run.get("freezeId"), currency=base_currency, calendar_id=base_calendar,
        net_of_cost=True,
        meta={
            "settings": {**run["settings"], "run": (run.get("effectiveSettings") or run["settings"])["run"]},
            "entry": run.get("entry") or default_entry, "cell": cell,
            "metrics": work.get("stats") or run.get("metrics") or {}, "note": args.get("note"),
        },
        source_dir=run_dir / "source", report=report_doc,
    )
