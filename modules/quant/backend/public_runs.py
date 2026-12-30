"""Public action handlers for Group 2 (runs/analysis/reads) and Group 3 (library/import).

Bridges ``_TASK_ACTIVITY`` (`openTarget`, `set_result`, explicit subprocess kill + DB ``cancelled``
on ``asyncio.CancelledError``), enforces workspace access,
and dispatches domain work cleanly via ``services.registry`` (``DomainAdapter``).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import metrics as M
from . import ai_views, public_pages, run_restore, strategy_ai
from .object_history import metrics_of
from .runtime import attach_task_target, finalize_task_activity


def build_run_summary_card(run: dict[str, Any], numbers: dict[str, Any]) -> dict[str, Any]:
    """Build Vocabulary ``Summary`` object for top-level ``summary`` on ``start_run`` / ``read_run`` / ``analyze_run``."""
    key_numbers = []
    for k, v in list(numbers.items())[:4]:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            key_numbers.append({"label": str(k), "value": f"{v:.4g}", "unit": "", "direction": "none"})
    return {
        "title": f"{run.get('name', 'Run')} #{run.get('number', 1)}",
        "subtitle": f"{run.get('objectKind', 'research')} · {run.get('state', 'completed')}",
        "openTarget": {
            "module": "quant",
            "panelType": "workspace",
            "objectId": f"run:{run['id']}",
        },
        "keyNumbers": key_numbers,
    }


def _compact_run_settings(settings: dict[str, Any], *, max_bytes: int = 4_000) -> dict[str, Any]:
    """Keep run settings verbatim when compact; lean oversized symbol lists so public responses stay <= 18 KB."""
    if ai_views.size(settings) <= max_bytes:
        return settings
    leaned = ai_views.short_lists(ai_views.lean(settings))
    if ai_views.size(leaned) <= max_bytes:
        return leaned
    return strategy_ai.lean(leaned, 12)


def _compact_run_error(error: Any) -> Any:
    if isinstance(error, str):
        return ai_views.head(error, 1000)
    if isinstance(error, dict):
        return {k: (ai_views.head(v, 1000) if isinstance(v, str) else v) for k, v in error.items()}
    return error


def _run_extra_fields(
    run: dict[str, Any],
    *,
    uncompacted: bool = False,
    settings_max_bytes: int = 4_000,
) -> dict[str, Any]:
    """Extract persisted run metadata fields needed by UI/callers while keeping public payloads compact."""
    extra: dict[str, Any] = {}
    if run.get("releasedVersions"):
        extra["releasedVersions"] = run["releasedVersions"]
    for key in ("createdAt", "startedAt", "endedAt", "stage", "objectVersion", "executionId", "engineBuildId", "calcEpoch", "sweepSummary", "selectedCell"):
        val = run.get(key)
        if val is not None:
            extra[key] = val
    calc_epoch = run.get("calcEpoch")
    epoch_int = calc_epoch if (isinstance(calc_epoch, int) and not isinstance(calc_epoch, bool)) else None
    extra["legacyCalc"] = (
        run.get("state") == "completed"
        and (epoch_int is None or epoch_int < M.CALC_EPOCH)
    )
    msg = run.get("message")
    if msg:
        extra["message"] = msg if uncompacted else ai_views.head(str(msg), 1000)
    err = run.get("error")
    if err is not None:
        extra["error"] = err if uncompacted else _compact_run_error(err)
    settings = run.get("effectiveSettings") or run.get("settings")
    if settings is not None:
        extra["settings"] = settings if uncompacted else _compact_run_settings(settings, max_bytes=settings_max_bytes)
    return extra


async def project_run_part(
    full_resp: dict[str, Any],
    args: dict[str, Any],
    services: Any,
    *,
    file_name: str,
    uncompacted: bool = False,
    compact_builder: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Return full uncompacted UI projection when ``uncompacted=True``; otherwise enforce the 18 KB budget."""
    if uncompacted:
        return full_resp
    if args.get("format") == "file":
        return await public_pages.complete_json(services.ctx, full_resp, file_name)
    if ai_views.size(full_resp) <= ai_views.BUDGET:
        return full_resp
    if compact_builder is not None:
        compacted = compact_builder()
        if compacted is not None and ai_views.size(compacted) <= ai_views.BUDGET:
            return compacted
    fitted = ai_views.fit_cap(
        lambda cap: {
            **full_resp,
            "compact": True,
            "data": strategy_ai.lean(full_resp.get("data"), cap),
        },
        budget=ai_views.BUDGET,
    )
    if fitted is not None and ai_views.size(fitted) <= ai_views.BUDGET:
        return fitted
    bounded = ai_views.bound(
        {**full_resp, "compact": True, "data": strategy_ai.lean(full_resp.get("data"), ai_views.CAPS[-1])},
        budget=ai_views.BUDGET,
    )
    if ai_views.size(bounded) <= ai_views.BUDGET:
        return bounded
    return await public_pages.complete_json(services.ctx, full_resp, file_name)


def compact_sections_bundle(
    base_data: dict[str, Any],
    sections: dict[str, Any],
    *,
    envelope: dict[str, Any],
    budget: int = ai_views.BUDGET,
) -> dict[str, Any]:
    """Fit a multi-section results bundle inside ``budget``, dropping overflow sections into ``notShown``."""

    def _build(cap: int, names: list[str] | None = None) -> dict[str, Any]:
        out_sections = {
            name: strategy_ai.lean(part, cap)
            for name, part in sections.items()
            if names is None or name in names
        }
        return {
            **envelope,
            "compact": True,
            "data": {**base_data, "sections": out_sections},
        }

    fitted = ai_views.fit_cap(lambda cap: _build(cap), budget=budget)
    if fitted is not None and ai_views.size(fitted) <= budget:
        return fitted

    kept: list[str] = []
    for name in sections:
        candidate = _build(ai_views.CAPS[-1], [*kept, name])
        if ai_views.size(candidate) <= budget:
            kept.append(name)
    final = _build(ai_views.CAPS[-1], kept)
    final["data"]["notShown"] = [name for name in sections if name not in kept]
    return final


def format_run_summary(
    run: dict[str, Any],
    services,
    *,
    compare: list[dict[str, Any]] | None = None,
    uncompacted: bool = False,
) -> dict[str, Any]:
    numbers = metrics_of(run, services.registry)
    pub_versions = [
        {"itemId": v["itemId"], "versionId": v["versionId"], "version": v["version"]}
        for v in services.library.store.versions_for_run(run["id"])
    ]
    out: dict[str, Any] = {
        "runId": run["id"],
        "objectId": run["objectId"],
        "workspaceId": run["workspaceId"],
        "editableObjectId": services.run_store.editable_object_id(run),
        "objectKind": run["objectKind"],
        "number": int(run.get("number", 1)),
        "runKind": run.get("runKind", "single"),
        "state": run["state"],
        "name": run.get("name"),
        "freezeId": run.get("freezeId"),
        "untilLatest": bool(run.get("untilLatest", True)),
        "resolvedUntil": run.get("resolvedUntil"),
        "metrics": numbers,
        "tested": run.get("tested"),
        "symbols": run.get("symbols"),
        "warnings": list(run.get("warnings") or []),
        "lookaheadBadge": run.get("lookaheadBadge"),
        "note": run.get("note"),
        "starred": bool(run.get("starred", False)),
        "publishedVersions": pub_versions,
        "reportBuilt": run["state"] == "completed" and bool(run.get("reportBuilt", True)),
        **_run_extra_fields(run, uncompacted=uncompacted, settings_max_bytes=4_000),
        "summary": build_run_summary_card(run, numbers),
    }
    if compare is not None:
        out["compare"] = compare
    if not uncompacted and ai_views.size(out) > ai_views.BUDGET:
        if isinstance(out.get("symbols"), dict) and isinstance(out["symbols"].get("instruments"), list):
            insts = out["symbols"]["instruments"]
            out["symbols"] = {
                **out["symbols"],
                "instruments": [ai_views.symbol_of(item) for item in insts[:20]],
                "instrumentsTotal": len(insts),
            }
        if isinstance(out.get("warnings"), list) and len(out["warnings"]) > 20:
            out["warnings"] = out["warnings"][:20]
        if ai_views.size(out) > ai_views.BUDGET and "settings" in out:
            out["settings"] = strategy_ai.lean(out["settings"], 8)
        if ai_views.size(out) > ai_views.BUDGET:
            out = ai_views.bound(out, budget=ai_views.BUDGET)
    return out


async def read_run_projection(
    args: dict[str, Any],
    services,
    *,
    uncompacted: bool = False,
) -> dict[str, Any]:
    """Read a run part; private HTTP UI route passes ``uncompacted=True``, public ``read_run`` passes ``False``."""
    run = services.run_store.get(args["runId"])
    part = args.get("part", "summary")
    adapter = services.registry.get(run["objectKind"])

    if args.get("cell") is not None:
        run, cell_row = await asyncio.to_thread(
            run_restore.cell_view, services.run_store.run_dir(run["id"]), run, args["cell"], adapter)
    raw_compare = args.get("compareTo")
    if raw_compare:
        ids = [raw_compare] if isinstance(raw_compare, str) else raw_compare
        if len(ids) > 3 or len(set(ids)) != len(ids) or run["id"] in ids:
            raise ContractError("invalid_input", t("Choose up to three different runs to compare."))
        for identity in ids:
            other = services.run_store.get(identity)
            if other["workspaceId"] != run["workspaceId"] or other["objectId"] != run["objectId"]:
                raise ContractError("conflict", t("This run belongs to a different project."))
    if part == "summary":
        compare = None
        raw_cmp = args.get("compareTo")
        if raw_cmp:
            cmp_ids = [raw_cmp] if isinstance(raw_cmp, str) else list(raw_cmp)[:3]
            compare = []
            for other_id in cmp_ids:
                other = services.run_store.get(other_id)
                compare.append({
                    "runId": other["id"],
                    "number": other.get("number"),
                    "metrics": metrics_of(other, services.registry),
                })
        summary_out = format_run_summary(run, services, compare=compare, uncompacted=uncompacted)
        cell = args.get("cell")
        if cell is not None and run.get("runKind") == "sweep":
            cell_idx = int(cell)
            cell_report = services.run_store.cell_dir(run["id"], cell_idx) / "report.json"
            summary_out["cell"] = cell_idx
            summary_out["reportBuilt"] = cell_report.is_file()
            summary_out["cellSummary"] = {**cell_row, "reportBuilt": cell_report.is_file()}
        return summary_out

    if part == "chartLayer":
        from .chart_layers import project_chart

        layer = await adapter.build_chart_layer(run, args, services)
        return await project_chart(layer, args, services.ctx)

    if part == "materials":
        data = services.materials.read(run["id"])
        if not uncompacted:
            data = await public_pages.complete_json(services.ctx, data, "materials.json")
        return {"runId": run["id"], "part": "materials", "data": data}

    if part == "code":
        src_dir = services.run_store.run_dir(run["id"]) / "source"
        if not src_dir.is_dir():
            raise ContractError("unavailable", t("The project files for this run are no longer available."))
        files = []
        if src_dir.is_dir():
            for p in sorted(src_dir.rglob("*")):
                if p.is_file() and p.suffix.lower() in {".py", ".ipynb", ".json"}:
                    files.append({"file": p.relative_to(src_dir).as_posix(), "text": p.read_text(encoding="utf-8", errors="replace")})
        if uncompacted and args.get("cursor") is None:
            total_chars = sum(len(item["text"]) for item in files)
            return {
                "runId": run["id"],
                "part": "code",
                "data": {
                    "files": [{**item, "from": 0} for item in files],
                    "chars": total_chars,
                    "nextOffset": None,
                },
            }
        chunked = ai_views.chunk_files(files, offset=public_pages.offset(args), limit=12_000)
        return {"runId": run["id"], "part": "code", "data": chunked}

    return await adapter.read_run_part(part, args, run, services, uncompacted=uncompacted)


def register_run_and_library_actions(ctx, services) -> None:
    """Register Group 2 and Group 3 public action handlers on ``ctx.handlers``."""

    # ── Group 2: Runs, Analysis & Results ─────────────────────────────────────

    async def start_run(args: dict[str, Any], call) -> dict[str, Any]:
        mode = args.get("mode", "single")
        ws = ctx.workspace()

        if mode == "notebook_backtest":
            adapter = services.registry.get("strategy")
            obj = None
        else:
            obj = services.store.get(args["objectId"])
            adapter = services.registry.get(obj["kind"])

        if obj is not None and obj["workspaceId"] != ws:
            raise ContractError("conflict", t("This run belongs to a different project."))
        if obj is not None and not args.get("ofRunId"):
            from .edit_files import check_project

            await check_project(ctx, obj)
            await check_project(ctx, {"directory": str(services.common.root)})
        result = await adapter.start_run(mode, args, obj, services, call)
        finalize_task_activity(result)
        return result

    async def analyze_run(args: dict[str, Any], call) -> dict[str, Any]:
        run = services.run_store.get(args["runId"])
        adapter = services.registry.get(run["objectKind"])
        kind = args["kind"]
        if kind == "expand_cell" and args.get("cell") is None:
            raise ContractError("invalid_input", t("cell is required for analyze_run(kind='expand_cell')."))
        result = await adapter.analyze_run(kind, args, run, services, call)
        finalize_task_activity(result)
        return result

    async def list_runs(args: dict[str, Any], call) -> dict[str, Any]:
        obj = services.store.get(args["objectId"])
        ws = None if args.get("scope") == "all" else ctx.workspace()
        runs = services.run_store.list_for_object(
            obj["id"],
            workspace_id=ws,
            run_kind=args.get("runKind"),
            state=args.get("state"),
            starred=args.get("starred"),
            batch=args.get("batch"),
        )
        items = []
        for run in runs:
            pub_versions = [
                {"itemId": v["itemId"], "versionId": v["versionId"], "version": v["version"]}
                for v in services.library.store.versions_for_run(run["id"])
            ]
            items.append({
                "runId": run["id"],
                "number": int(run.get("number", 1)),
                "runKind": run.get("runKind", "single"),
                "state": run["state"],
                "numbers": metrics_of(run, services.registry),
                "tested": run.get("tested"),
                "lookaheadBadge": run.get("lookaheadBadge"),
                "note": run.get("note"),
                "starred": bool(run.get("starred", False)),
                "publishedVersions": pub_versions,
                **_run_extra_fields(run, uncompacted=False, settings_max_bytes=2_000),
            })
        return public_pages.page(items, args)

    async def archived(args, error):
        if error.code != "not_found":
            raise error
        from .legacy_reads import lookup
        try:
            result = await asyncio.to_thread(lookup, getattr(ctx, "user_dir", None), args)
        except (ValueError, KeyError, OSError, IndexError, TypeError) as exc:
            raise error from exc
        if result is None:
            raise error
        return result

    async def read_run(args: dict[str, Any], call) -> dict[str, Any]:
        try:
            return await read_run_projection(args, services, uncompacted=False)
        except ContractError as exc:
            return await archived(args, exc)

    async def read_run_table(args: dict[str, Any], call) -> dict[str, Any]:
        try:
            run = services.run_store.get(args["runId"])
        except ContractError as exc:
            rows = await archived(args, exc)
            return await public_pages.table(ctx, rows, args)
        adapter = services.registry.get(run["objectKind"])
        table_name = args["table"]
        return await adapter.read_run_table(table_name, args, run, services)

    async def manage_run(args: dict[str, Any], call) -> dict[str, Any]:
        op = args["op"]
        run_id = args["runId"]
        run = services.run_store.get(run_id)

        if op == "cancel":
            updated = await services.task_links.cancel_run(run_id, ctx, services.run_store)
            return {"runId": updated["id"], "op": "cancel", "state": updated["state"]}

        if op == "annotate":
            patch: dict[str, Any] = {}
            if "starred" in args:
                patch["starred"] = bool(args["starred"])
            if "note" in args:
                patch["note"] = args["note"]
            updated = services.run_store.update(run_id, **patch)
            ctx.publish(
                "object_run_changed",
                {"runId": run_id, "objectId": updated["objectId"], "workspaceId": updated["workspaceId"], "state": updated["state"]},
            )
            return {"runId": updated["id"], "op": "annotate", "starred": updated["starred"], "note": updated["note"]}

        if op == "apply":
            return await run_restore.apply(services, run, args)

        if op == "save_shock":
            adapter = services.registry.get(run["objectKind"])
            return await adapter.save_shock(run, args, services)

        if op == "delete":
            res = services.run_store.delete(run_id, library_store=services.library.store, freeze_store=services.freeze_store)
            ctx.publish(
                "object_run_changed",
                {"runId": run_id, "objectId": run["objectId"], "workspaceId": run["workspaceId"], "state": "deleted"},
            )
            return {"op": "delete", **res}

        raise ContractError("invalid_input", t("manage_run op must be cancel, annotate, apply, save_shock, or delete."))

    # ── Group 3: Global Immutable Snapshot Library & Import ───────────────────

    async def read_library(args: dict[str, Any], call) -> dict[str, Any]:
        return await services.library.read_library(args, call=call)

    async def read_library_values(args: dict[str, Any], call) -> dict[str, Any]:
        return await services.library.read_values(args)

    async def preview_snapshot_import(args: dict[str, Any], call) -> dict[str, Any]:
        return await services.library.preview_import(
            args,
            workspace_id=ctx.workspace(),
            call=call,
            allow_outside_workspace=False,
        )

    async def publish_snapshot(args, call):
        from .library_store import PUBLICATION
        from .work_records import digest

        ws = ctx.workspace()
        request_id = args.get("requestId")
        if request_id:
            request = {"key": digest([ws, request_id]), "inputs": digest(args)}
            lock = services.library.publications.setdefault(request["key"], asyncio.Lock())
            async with lock:
                previous = services.library.store.published_request(request)
                if previous:
                    item = services.library.store.get_item(item_id=previous["itemId"])
                    result = services.library.receipt(item, previous)
                else:
                    token = PUBLICATION.set(request)
                    try:
                        result = await _publish(args, ws, call)
                    finally:
                        PUBLICATION.reset(token)
        else:
            result = await _publish(args, ws, call)
        attach_task_target({"module": "quant", "panelType": "workspace",
                            "objectId": f"library:{result['itemId']}:{result['versionId']}"})
        finalize_task_activity(result)
        return result

    async def _publish(args, ws, call):
        source = args["source"]
        if source == "from_import":
            return await services.library.publish_from_import(
                args, workspace_id=ws, call=call, allow_outside_workspace=False,
            )
        if source == "from_run":
            run = services.run_store.get(args["runId"])
            adapter = services.registry.get(run["objectKind"])
            cell = args.get("cell")
            if run["state"] != "completed":
                raise ContractError("conflict", t("Only complete results with all dependencies can be published."))
            if run["runKind"] == "sweep" or cell is not None:
                if cell is None:
                    raise ContractError("invalid_input", t("Choose a sweep with a saved grid."))
                directory = services.run_store.run_dir(run["id"])
                run, _ = await asyncio.to_thread(run_restore.cell_view, directory, run, cell, adapter)
            return await adapter.publish_from_run(run, args, services)
        if source == "rerun":
            item = services.library.store.get_item(item_id=args["itemId"])
            if item is None:
                raise ContractError("not_found", t("Library item {item_id} does not exist.", item_id=args["itemId"]))
            base_ver = (services.library.store.get_version(args["baseVersionId"]) if args.get("baseVersionId")
                        else services.library.store.get_version_by_item(item["itemId"]))
            if base_ver is None or base_ver["itemId"] != item["itemId"]:
                raise ContractError("not_found", t("Base snapshot version was not found."))
            if base_ver["sourceKind"] == "import":
                raise ContractError("invalid_input", t("Imported snapshots cannot be rerun automatically; publish a new file with source='from_import'."))
            domain_kind = "strategy" if item["kind"] == "strategy_returns" else item["kind"]
            adapter = services.registry.get(domain_kind)
            return await adapter.rerun_snapshot(item, base_ver, args, services, call)

        raise ContractError("invalid_input", t("publish_snapshot source must be from_run, from_import, or rerun."))

    async def manage_library(args: dict[str, Any], call) -> dict[str, Any]:
        op = args["op"]
        if op == "switch_refs":
            result = services.store.switch_library_refs(
                from_version_id=args["fromVersionId"],
                to_version_id=args["toVersionId"],
                workspace_id=ctx.workspace(),
                object_ids=args.get("objectIds"),
                call=call,
            )
            ver = services.library.store.get_version(args["toVersionId"])
            item = services.library.store.get_item(item_id=ver["itemId"]) if ver else None
            if item is not None:
                services.library._emit_changed(item, ver, "refs_switched")
            return result

        if op == "delete_version":
            return {"op": "delete_version", **services.library.delete_version(
                args["versionId"], workspace=ctx.workspace(), call=call, token=args.get("confirmationToken"))}

        raise ContractError("invalid_input", t("manage_library op must be switch_refs or delete_version."))

    ctx.handlers.update({
        "start_run": start_run,
        "analyze_run": analyze_run,
        "list_runs": list_runs,
        "read_run": read_run,
        "read_run_table": read_run_table,
        "manage_run": manage_run,
        "read_library": read_library,
        "read_library_values": read_library_values,
        "preview_snapshot_import": preview_snapshot_import,
        "publish_snapshot": publish_snapshot,
        "manage_library": manage_library,
    })
