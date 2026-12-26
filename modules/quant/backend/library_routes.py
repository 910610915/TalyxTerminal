"""Private HTTP routes for the passive 3-table snapshot library, research lists, common code, and packages.

Includes controlled desktop-session private routes (``/library/import/desktop-preview`` and
``/library/import/desktop-publish``) for outside-workspace local file selection via the
desktop file picker, reusing the exact same ``SnapshotImporter`` engine.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from fastapi import Request
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .object_routes import Services


def mount_library(router, services: Services) -> None:
    """Mount passive snapshot library, research list, common code, and package routes."""
    ctx = services.ctx

    @router.get("/library")
    async def list_library_route(
        kind: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = 25,
    ):
        return await ctx.handlers["read_library"]({"kind": kind, "query": query, "cursor": cursor, "limit": limit}, None)

    @router.get("/library/items/{item_id}")
    async def read_library_item_route(item_id: str, part: str = "summary", compareTo: str | None = None, cursor: str | None = None):
        return await services.library.read_library(
            {"itemId": item_id, "part": part, "compareTo": compareTo, "cursor": cursor},
            uncompacted=True,
        )

    @router.get("/library/versions/{version_id}")
    async def read_library_version_route(version_id: str, part: str = "summary", compareTo: str | None = None, cursor: str | None = None):
        return await services.library.read_library(
            {"versionId": version_id, "part": part, "compareTo": compareTo, "cursor": cursor},
            uncompacted=True,
        )

    @router.get("/library/versions/{version_id}/values")
    async def read_library_values_route(
        version_id: str,
        start: str | None = None,
        end: str | None = None,
        asOf: str | None = None,
        date: str | None = None,
        order: str | None = None,
        field: str | None = None,
        format: str = "rows",
        cursor: str | None = None,
        limit: int = 50,
    ):
        return await ctx.handlers["read_library_values"](
            {
                "versionId": version_id,
                "start": start,
                "end": end,
                "asOf": asOf,
                "date": date,
                "order": order,
                "field": field,
                "format": format,
                "cursor": cursor,
                "limit": limit,
            },
            None,
        )

    @router.post("/library/publish")
    async def publish_snapshot_route(body: dict[str, Any]):
        return await ctx.handlers["publish_snapshot"](body, None)

    @router.post("/library/import/preview")
    async def preview_import_route(body: dict[str, Any]):
        return await ctx.handlers["preview_snapshot_import"](body, None)

    @router.post("/library/import/desktop-file")
    async def desktop_import_file(request: Request, filename: str):
        return await services.library.importer.receive_file(ctx.workspace(), filename, request.stream())

    @router.post("/library/import/discard")
    async def discard_preview(body: dict[str, Any]):
        importer = services.library.importer
        path, pid = body.get("filePath"), body.get("previewId")
        workspace = ctx.workspace()
        if pid and importer.previews.get(pid):
            importer._get(pid, workspace, bool(path))
            importer.previews.delete(pid)
        if path and importer.desktop_path(workspace, path):
            target = Path(path)
            if target.is_file():
                target.unlink(missing_ok=True)
            if target.parent.is_dir():
                shutil.rmtree(target.parent, ignore_errors=True)
        return {"discarded": True}

    @router.post("/library/import/desktop-preview")
    async def desktop_preview_import_route(body: dict[str, Any]):
        """Controlled desktop-session route for previewing a local CSV/Parquet file chosen outside the workspace."""
        if not services.library.importer.desktop_path(ctx.workspace(), body.get("filePath")):
            raise ContractError("permission_denied", t("Choose the file again."))
        return await services.library.preview_import(
            body,
            workspace_id=ctx.workspace(),
            call=None,
            allow_outside_workspace=True,
        )

    @router.post("/library/import/desktop-publish")
    async def desktop_publish_import_route(body: dict[str, Any]):
        """Controlled desktop-session route for publishing a local CSV/Parquet file chosen outside the workspace."""
        if not body.get("previewId"):
            raise ContractError("permission_denied", t("Choose the file again."))
        return await services.library.publish_from_import(
            body,
            workspace_id=ctx.workspace(),
            call=None,
            allow_outside_workspace=True,
        )

    @router.post("/library/switch-refs")
    async def switch_refs_route(body: dict[str, Any]):
        return await ctx.handlers["manage_library"]({**body, "op": "switch_refs"}, None)

    @router.delete("/library/versions/{version_id}")
    async def delete_version_route(
        version_id: str,
        confirmationToken: str | None = None,
        body: dict[str, Any] | None = None,
    ):
        token = confirmationToken if confirmationToken is not None else (body or {}).get("confirmationToken")
        payload: dict[str, Any] = {"op": "delete_version", "versionId": version_id}
        if token is not None:
            payload["confirmationToken"] = token
        return await ctx.handlers["manage_library"](payload, None)

    # ── research lists ────────────────────────────────────────────────────────
    @router.get("/research-lists")
    async def list_research_lists_route(cursor: str | None = None, limit: int = 25):
        return await ctx.handlers["read_resources"]({"part": "research_lists", "cursor": cursor, "limit": limit}, None)

    @router.get("/research-lists/{list_id}")
    async def read_research_list_route(list_id: str):
        return await ctx.handlers["read_resources"]({"part": "research_lists", "listId": list_id}, None)

    @router.post("/research-lists")
    async def create_research_list_route(body: dict[str, Any]):
        return await ctx.handlers["write_research_list"]({**body, "op": "create"}, None)

    @router.patch("/research-lists/{list_id}")
    async def update_research_list_route(list_id: str, body: dict[str, Any]):
        return await ctx.handlers["write_research_list"]({**body, "op": "update", "listId": list_id}, None)

    @router.delete("/research-lists/{list_id}")
    async def delete_research_list_route(list_id: str):
        return await ctx.handlers["write_research_list"]({"op": "delete", "listId": list_id}, None)

    # ── common code & packages ────────────────────────────────────────────────
    @router.get("/common-code")
    async def read_common_code_route():
        return await ctx.handlers["read_resources"]({"part": "common_code"}, None)

    @router.get("/packages")
    async def read_packages_route():
        return await ctx.handlers["read_resources"]({"part": "packages"}, None)

    @router.post("/packages/install")
    async def install_packages_route(body: dict[str, Any]):
        return await ctx.handlers["install_packages"](body, None)
