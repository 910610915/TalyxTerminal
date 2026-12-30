"""Public action handlers for Group 1 (objects/folders), Group 4 (notebook), and Group 5 (freeze/lists/resources/packages).

All domain-specific behavior dispatches cleanly through ``services.registry`` (``DomainAdapter``).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views, code_universe, edit_files, new_defaults, public_pages
from .data_formats import legacy_archive_info
from .domain_registry import OBJECT_KINDS
from .public_settings import summarize_object
from .runtime import finalize_task_activity


def register_object_actions(ctx, services) -> None:
    """Register Group 1, Group 4, and Group 5 public action handlers on ``ctx.handlers``."""

    async def list_objects(args: dict[str, Any], call) -> dict[str, Any]:
        ws = ctx.workspace()
        scope = args.get("scope", "workspace")
        kind = args.get("kind")
        items = services.store.list(
            workspace_id=ws,
            scope=scope,
            kind=kind,
            folder=args.get("folder"),
            query=args.get("query"),
        )
        counts = {k: 0 for k in OBJECT_KINDS}
        for obj in items:
            if obj["kind"] in counts:
                counts[obj["kind"]] += 1

        def _published_versions_for(obj_id: str, obj_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            by_vid: dict[str, dict[str, Any]] = {}
            for ver in services.library.store.versions_for_object(obj_id):
                by_vid[ver["versionId"]] = ver
            for run in obj_runs:
                for ver in services.library.store.versions_for_run(run["id"]):
                    by_vid.setdefault(ver["versionId"], ver)
            return list(by_vid.values())

        summaries = []
        for obj in items:
            runs = services.run_store.list_for_object(obj["id"])
            refs = services.library.store.owner_refs(obj["id"])
            pub_versions = _published_versions_for(obj["id"], runs)
            pub_ids = {v["runId"] for v in pub_versions if v.get("runId")}
            summaries.append(
                summarize_object(
                    obj,
                    registry=services.registry,
                    runs=runs,
                    refs=refs,
                    published_run_ids=pub_ids,
                    published_versions=pub_versions,
                )
            )
        folders = services.store.list_folders(kind=kind)
        return public_pages.page(summaries, args, folders=folders, counts=counts)

    async def read_object(args: dict[str, Any], call) -> dict[str, Any]:
        obj_id = args["objectId"]
        try:
            obj = services.store.get(obj_id)
        except ContractError as error:
            if error.code == "not_found":
                archive = legacy_archive_info(ctx.user_dir)
                if archive["hasLegacyArchive"]:
                    raise ContractError("not_found", error.message, {"legacyArchive": archive}) from None
            raise

        part = args.get("part", "summary")
        adapter = services.registry.get(obj["kind"])

        if part == "summary":
            runs = services.run_store.list_for_object(obj["id"])
            refs = services.library.store.owner_refs(obj["id"])
            by_vid: dict[str, dict[str, Any]] = {
                v["versionId"]: v for v in services.library.store.versions_for_object(obj["id"])
            }
            for run in runs:
                for v in services.library.store.versions_for_run(run["id"]):
                    by_vid.setdefault(v["versionId"], v)
            pub_versions = list(by_vid.values())
            pub_ids = {v["runId"] for v in pub_versions if v.get("runId")}
            return summarize_object(
                obj,
                registry=services.registry,
                runs=runs,
                refs=refs,
                published_run_ids=pub_ids,
                published_versions=pub_versions,
            ) | {"projectDigest": edit_files.project_digest(obj)}

        if part == "options":
            options = await adapter.read_options(obj, services)
            return {"objectId": obj["id"], "part": "options", **options}

        if part == "code":
            directory = Path(obj["directory"])
            baseline = edit_files.project_digest(obj)
            files = []
            if directory.is_dir():
                for p in sorted(directory.rglob("*")):
                    if p.is_file() and p.suffix.lower() in {".py", ".ipynb", ".json", ".toml", ".yaml", ".yml"}:
                        files.append({"file": p.relative_to(directory).as_posix(), "text": p.read_text(encoding="utf-8", errors="replace")})
            chunked = ai_views.chunk_files(files, offset=public_pages.offset(args), limit=12_000)
            if edit_files.project_digest(obj) != baseline:
                raise ContractError("conflict", t("The project changed while reading."))
            return {"objectId": obj["id"], "part": "code", "version": obj["version"], "projectDigest": baseline, **chunked}

        if part == "notebook":
            if obj["kind"] != "notebook":
                raise ContractError("invalid_input", t("part='notebook' is only available for notebook objects."))
            return {"part": "notebook", **await adapter.read_cells(obj, args, ctx)}

        if part == "data_defaults":
            from . import strategy_settings

            return {"objectId": obj["id"], "part": "data_defaults",
                    "timeframe": obj["settings"]["data"].get("timeframe", "1d"),
                    "defaults": await strategy_settings.data_defaults(obj, services)}

        if part == "kernel":
            if obj["kind"] != "notebook":
                raise ContractError("invalid_input", t("part='kernel' is only available for notebook objects."))
            if services.notebooks is not None:
                return {"objectId": obj["id"], "part": "kernel", **(await services.notebooks.kernel_info(obj["id"], variable_name=args.get("variableName"), args=args))}
            return {"objectId": obj["id"], "part": "kernel", "state": "stopped", "variables": []}

        raise ContractError("invalid_input", t("Unsupported read_object part: {part}", part=part))

    async def create_object(args: dict[str, Any], call) -> dict[str, Any]:
        ws = ctx.workspace()
        if args.get("copyOf"):
            await edit_files.check_project(ctx, services.store.get(args["copyOf"]))
        if args.get("fromRun"):
            run = services.run_store.get(args["fromRun"]["runId"])
            if run["workspaceId"] != ws:
                raise ContractError("conflict", t("Create the review in the run's workspace."))
        if args.get("fromNotebook"):
            await edit_files.check_project(ctx, services.store.get(args["fromNotebook"]["objectId"]))
        created = services.store.create(await new_defaults.for_creation(ctx, args), workspace_id=ws)
        return summarize_object(
            created,
            registry=services.registry,
            runs=[],
            refs=created.get("refs") or [],
        ) | {"projectDigest": edit_files.project_digest(created)} | ({"notTaken": created["notTaken"]} if "notTaken" in created else {})

    async def update_object(args: dict[str, Any], call) -> dict[str, Any]:
        updated = await services.store.save(*services.store.prepare_update(args["objectId"], args), args)
        runs = services.run_store.list_for_object(updated["id"])
        summary = summarize_object(
            updated,
            registry=services.registry,
            runs=runs,
            refs=updated.get("refs") or [],
        )
        return {**summary, "changed": updated["changed"], "projectDigest": edit_files.project_digest(updated)}

    async def delete_object(args: dict[str, Any], call) -> dict[str, Any]:
        current = services.store.get(args["objectId"])
        await edit_files.check_project(ctx, current)
        return services.store.delete(args["objectId"], call=call, expected=current)

    async def validate_object(args: dict[str, Any], call) -> dict[str, Any]:
        mode = args["mode"]
        obj = services.store.get(args["objectId"]) if args.get("objectId") else None
        if mode == "universe":
            text = args.get("code")
            if text is None and obj is not None:
                path = edit_files.file_path(Path(obj["directory"]), code_universe.ENTRY)
                if path.is_file():
                    text = path.read_text(encoding="utf-8-sig")
            return {"mode": mode, **code_universe.validate(text or "")}
        if obj is not None:
            adapter = services.registry.get(obj["kind"])
        elif mode in ("formula", "signal_inputs"):
            adapter = services.registry.get("signal")
        elif mode == "notebook_extract":
            adapter = services.registry.get("notebook")
        else:
            adapter = services.registry.get("strategy")
        return await adapter.validate_object(mode, args, obj, services)

    # ── Group 4: Notebook Interaction ─────────────────────────────────────────

    async def write_cell(args: dict[str, Any], call) -> dict[str, Any]:
        obj = services.store.get(args["objectId"])
        if obj["kind"] != "notebook":
            raise ContractError("invalid_input", t("write_cell only applies to notebook objects."))
        adapter = services.registry.get("notebook")
        return await adapter.write_cell(obj, args, services.store)

    async def run_cell(args: dict[str, Any], call) -> dict[str, Any]:
        obj = services.store.get(args["objectId"])
        if obj["kind"] != "notebook":
            raise ContractError("invalid_input", t("run_cell only applies to notebook objects."))
        await edit_files.check_project(ctx, obj)
        return await services.notebooks.run_cell(obj, args["cellId"], timeout_seconds=args.get("timeoutSeconds"), call=call)

    async def control_notebook_kernel(args: dict[str, Any], call) -> dict[str, Any]:
        obj = services.store.get(args["objectId"])
        if obj["kind"] != "notebook":
            raise ContractError("invalid_input", t("control_notebook_kernel only applies to notebook objects."))
        return await services.notebooks.control(obj["id"], args)

    # ── Group 5: Freeze Layer, Lists, Folders, Resources & Packages ───────────

    async def freeze_research_bars(args: dict[str, Any], call) -> dict[str, Any]:
        from . import market_precheck
        from .run_data_plan import resolve_universe_symbols

        cache_only = bool(args.get("cacheOnly", False))
        req_extras = list(args.get("extras") or [])
        derived_series = args.get("derivedSeries")
        if not cache_only and ("financials" in req_extras or "shares" in req_extras or args.get("rawFinancials")):
            index_arg = args.get("index")
            syms = await resolve_universe_symbols(
                ctx=ctx,
                lists=getattr(services, "lists", None),
                symbols=args.get("symbols"),
                list_id=args.get("list"),
                index=index_arg,
                start=args["start"],
                end=args.get("end"),
                cache_only=bool(index_arg),
            )
            if syms or index_arg:
                precheck_data = {
                    "timeframe": args.get("timeframe", "1d"),
                    "start": args["start"],
                    "end": args.get("end"),
                    "extras": req_extras,
                    "filingDateMode": args.get("filingDateMode", "strict"),
                    "rawFinancials": args.get("rawFinancials"),
                    **({"derivedSeries": derived_series} if derived_series else {}),
                    **({"index": index_arg} if index_arg else {}),
                }
                await market_precheck.precheck_market_fetch(
                    ctx,
                    symbols=syms,
                    data_cfg=precheck_data,
                    run_cfg={},
                    object_kind="notebook",
                    start=args["start"],
                    end=args.get("end"),
                    interactive=False,
                    cache_only=False,
                    auto_fill_financials=False,
                )
        fin_kwargs: dict[str, Any] = {}
        if args.get("filingDateMode") is not None:
            fin_kwargs["filing_date_mode"] = args["filingDateMode"]
        if args.get("rawFinancials") is not None:
            fin_kwargs["raw_financials"] = args["rawFinancials"]
        if derived_series is not None:
            fin_kwargs["derived_series"] = derived_series
        return await services.freeze.freeze_bars(
            symbols=args.get("symbols"),
            list_id=args.get("list"),
            index=args.get("index"),
            timeframe=args.get("timeframe", "1d"),
            start=args["start"],
            end=args.get("end"),
            extras=args.get("extras"),
            call=call,
            cache_only=cache_only,
            **fin_kwargs,
        )

    async def write_research_list(args: dict[str, Any], call) -> dict[str, Any]:
        op = args["op"]
        if op == "create":
            return await services.lists.create(args)
        if op == "update":
            return await services.lists.update(args["listId"], args)
        if op == "delete":
            return services.lists.delete(args["listId"])
        raise ContractError("invalid_input", t("write_research_list op must be create, update, or delete."))

    async def manage_folders(args: dict[str, Any], call) -> dict[str, Any]:
        return services.store.manage_folders(args, workspace_id=ctx.workspace())

    async def read_resources(args: dict[str, Any], call) -> dict[str, Any]:
        part = args["part"]
        if part == "presets":
            return {"part": "presets", "items": services.registry.all_presets()}
        if part == "common_code":
            common_root = services.common.root
            files = (
                [p.relative_to(common_root).as_posix() for p in sorted(common_root.rglob("*.py")) if p.is_file()]
                if common_root.is_dir()
                else []
            )
            return {"part": "common_code", "rootPath": str(common_root), "files": files}
        if part == "packages":
            return {"part": "packages", **services.packages.status()}
        if part == "research_lists":
            if args.get("listId"):
                return {"part": "research_lists", **services.lists.detail(services.lists.read(args["listId"]))}
            listed = services.lists.list()["items"]
            return {"part": "research_lists", **public_pages.page(listed, args)}
        raise ContractError("invalid_input", t("Unsupported read_resources part: {part}", part=part))

    async def install_packages(args: dict[str, Any], call) -> dict[str, Any]:
        return await services.packages.install(
            mode=args.get("mode", "from_common_file"),
            requirements=args.get("requirements"),
            call=call,
        )

    async def optional_packages_status(args: dict[str, Any], call) -> dict[str, Any]:
        return services.ml_extras.status()

    async def optional_packages_install(args: dict[str, Any], call) -> dict[str, Any]:
        result = await services.ml_extras.install(args["package"], call=call)
        finalize_task_activity(result)
        return result

    async def optional_packages_uninstall(args: dict[str, Any], call) -> dict[str, Any]:
        return await services.ml_extras.uninstall(args["package"])

    async def evaluate_formulas(args: dict[str, Any], call) -> dict[str, Any]:
        from .formula_screen import handle_evaluate_formulas

        return await handle_evaluate_formulas(args, services, call)

    async def import_community(args: dict[str, Any], call) -> dict[str, Any]:
        from .community_import import import_community as run_import

        return await run_import(ctx, services, args)

    ctx.handlers.update({
        "list_objects": list_objects,
        "read_object": read_object,
        "create_object": create_object,
        "update_object": update_object,
        "delete_object": delete_object,
        "validate_object": validate_object,
        "write_cell": write_cell,
        "run_cell": run_cell,
        "control_notebook_kernel": control_notebook_kernel,
        "freeze_research_bars": freeze_research_bars,
        "write_research_list": write_research_list,
        "manage_folders": manage_folders,
        "read_resources": read_resources,
        "install_packages": install_packages,
        "optional_packages.status": optional_packages_status,
        "optional_packages.install": optional_packages_install,
        "optional_packages.uninstall": optional_packages_uninstall,
        "evaluate_formulas": evaluate_formulas,
        "import_community": import_community,
    })
