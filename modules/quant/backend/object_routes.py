"""Shared ``Services`` container and unified private HTTP routes for Quant objects, runs, and home.

Legacy factor-runs, model-runs, held-out, run-queue, and attention routes have been removed.
All domain engines plug in via ``Services.registry`` (``AdapterRegistry``).
"""
from __future__ import annotations

import asyncio
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .adapters import register_default_adapters
from .common_code import CommonCode
from .data_freeze import DataFreezeStore, FreezeService
from .domain_registry import AdapterRegistry
from .library import Library
from .ml_extras import MlExtrasManager
from .object_store import ObjectStore
from .packages import UserPackages
from .public_objects import register_object_actions
from .public_runs import read_run_projection, register_run_and_library_actions
from .quant_home import build_home
from .research_lists import ResearchLists
from .run_materials import RunMaterials
from .run_queue import RunQueue
from .run_store import RunStore, TaskLinkRegistry


class Services:
    """Central dependency container shared across Quant's public actions and private routes."""

    def __init__(self, ctx, records):
        self.ctx = ctx
        self.records = records
        self.registry = register_default_adapters(AdapterRegistry())
        self.queue = RunQueue()
        self.task_links = TaskLinkRegistry()
        self.freeze_store = DataFreezeStore(records.root / "data-freeze")
        self.lists = ResearchLists(ctx, records)
        self.freeze = FreezeService(ctx, self.freeze_store, self.lists)
        self.library = Library(ctx, records, records.root, freeze_store=self.freeze_store)
        self.store = ObjectStore(ctx, records, self.registry, self.library)
        self.common = CommonCode(ctx, records)
        self.packages = UserPackages(ctx, records, self.common, self.store)
        self.ml_extras = MlExtrasManager(ctx, records.root, self.packages, records=records)
        self.run_store = RunStore(
            records,
            queue=self.queue,
            packages=self.packages,
            common_root=self.common.root,
            ml_extras=self.ml_extras,
        )
        self.ml_extras.run_store = self.run_store
        self.ml_extras.run_controller = self.run_store.jobs
        self.run_store.jobs.recover(self.library.store, self.freeze_store)
        self.materials = RunMaterials(self.run_store, self.freeze_store)
        self.notifications = self.run_store.jobs.notifications
        self.notebooks = None  # attached by entry.py on_start

        def _list_used_by(list_id: str) -> list[str]:
            users = []
            for obj in self.store.list(scope="all"):
                data = (obj.get("settings") or {}).get("data") or {}
                if data.get("list") == list_id or data.get("listId") == list_id:
                    users.append(obj["name"])
            return users

        self.lists.used_by = _list_used_by
        ctx.register_workspace_closer(self.run_store.jobs.stop_workspace)

    async def close(self) -> None:
        await self.run_store.jobs.stop_workspace(None)
        self.library.close()
        self.freeze_store.close()


def handle_actions(ctx, services: Services) -> None:
    """Register all 29 public Quant actions onto ``ctx.handlers``."""
    register_object_actions(ctx, services)
    register_run_and_library_actions(ctx, services)


def mount(ctx, records, router, services: Services) -> None:
    """Mount unified private HTTP routes for QuantShell objects, runs, and home."""

    @router.get("/home")
    async def get_home(scope: str = "workspace", limit: int = 20):
        return build_home(services, workspace_id=ctx.workspace(), scope=scope, limit=limit)

    @router.get("/objects")
    async def list_objects_route(
        scope: str = "workspace",
        kind: str | None = None,
        folder: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = 25,
    ):
        return await ctx.handlers["list_objects"](
            {"scope": scope, "kind": kind, "folder": folder, "query": query, "cursor": cursor, "limit": limit},
            None,
        )

    @router.post("/objects")
    async def create_object_route(body: dict[str, Any]):
        return await ctx.handlers["create_object"](body, None)

    @router.get("/objects/{object_id}")
    async def read_object_route(object_id: str, part: str = "summary", cursor: str | None = None, limit: int = 25):
        return await ctx.handlers["read_object"]({"objectId": object_id, "part": part, "cursor": cursor, "limit": limit}, None)

    @router.patch("/objects/{object_id}")
    async def update_object_route(object_id: str, body: dict[str, Any]):
        return await ctx.handlers["update_object"]({**body, "objectId": object_id}, None)

    @router.delete("/objects/{object_id}")
    async def delete_object_route(object_id: str):
        return await ctx.handlers["delete_object"]({"objectId": object_id}, None)

    @router.post("/objects/{object_id}/validate")
    async def validate_object_route(object_id: str, body: dict[str, Any]):
        return await ctx.handlers["validate_object"]({**body, "objectId": object_id}, None)

    @router.post("/folders")
    async def manage_folders_route(body: dict[str, Any]):
        return await ctx.handlers["manage_folders"](body, None)

    @router.get("/objects/{object_id}/runs")
    async def list_runs_route(
        object_id: str,
        scope: str = "workspace",
        runKind: str | None = None,
        state: str | None = None,
        starred: bool | None = None,
        cursor: str | None = None,
        limit: int = 25,
    ):
        return await ctx.handlers["list_runs"](
            {
                "objectId": object_id,
                "scope": scope,
                "runKind": runKind,
                "state": state,
                "starred": starred,
                "cursor": cursor,
                "limit": limit,
            },
            None,
        )

    @router.post("/objects/{object_id}/runs")
    async def start_run_route(object_id: str, body: dict[str, Any]):
        return await ctx.handlers["start_run"]({**body, "objectId": object_id}, None)

    @router.get("/runs/{run_id}")
    async def read_run_route(
        run_id: str,
        part: str = "summary",
        cell: int | None = None,
        compareTo: str | None = None,
        chartAdjustment: str | None = None,
        instrumentId: str | None = None,
        around: str | None = None,
        includeInstruments: bool = False,
        simulations: int | None = None,
        seed: int | None = None,
        costMultiples: str | None = None,
        shockTarget: str | None = None,
        shockPct: float | None = None,
        cursor: str | None = None,
    ):
        args: dict[str, Any] = {
            "runId": run_id,
            "part": part,
            "cell": cell,
            "chartAdjustment": chartAdjustment,
            "instrumentId": instrumentId,
            "around": around,
            "includeInstruments": includeInstruments,
            "simulations": simulations,
            "seed": seed,
            "shockTarget": shockTarget,
            "shockPct": shockPct,
            "cursor": cursor,
        }
        if compareTo:
            args["compareTo"] = compareTo.split(",") if "," in compareTo else compareTo
        if costMultiples is not None:
            parsed_mults: list[float] = []
            for token in costMultiples.split(","):
                stripped = token.strip()
                if stripped:
                    try:
                        parsed_mults.append(float(stripped))
                    except ValueError as err:
                        raise ContractError("invalid_input", t("costMultiples must be comma-separated numbers.")) from err
            if parsed_mults:
                args["costMultiples"] = parsed_mults
        return await read_run_projection(args, services, uncompacted=True)

    @router.post("/runs/{run_id}/analyze")
    async def analyze_run_route(run_id: str, body: dict[str, Any]):
        return await ctx.handlers["analyze_run"]({**body, "runId": run_id}, None)

    @router.post("/runs/{run_id}/table")
    async def read_run_table_route(run_id: str, body: dict[str, Any]):
        return await ctx.handlers["read_run_table"]({**body, "runId": run_id}, None)

    @router.post("/runs/{run_id}/manage")
    async def manage_run_route(run_id: str, body: dict[str, Any]):
        return await ctx.handlers["manage_run"]({**body, "runId": run_id}, None)

    @router.post("/runs/{run_id}/sweep/select")
    async def select_sweep_cell_route(run_id: str, body: dict[str, Any]):
        """UI-only temporary highlight selection inside a sweep grid (userOnly)."""
        run = services.run_store.get(run_id)
        cell = body.get("cell")
        from .run_restore import cell_params

        if cell is not None:
            if type(cell) is not int or cell < 0:
                raise ContractError("invalid_input", t("Cell index must be a non-negative integer."))
            await asyncio.to_thread(cell_params, services.run_store.run_dir(run_id), run, cell,
                                    services.registry.get(run["objectKind"]))
        updated = services.run_store.update(run["id"], selectedCell=cell)
        return {"runId": updated["id"], "selectedCell": updated.get("selectedCell")}

    @router.get("/resources/{part}")
    async def read_resources_route(part: str, listId: str | None = None, cursor: str | None = None, limit: int = 25):
        return await ctx.handlers["read_resources"](
            {"part": part, "listId": listId, "cursor": cursor, "limit": limit},
            None,
        )

    services.registry.mount_all_routes(router, services)
