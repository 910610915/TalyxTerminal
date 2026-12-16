"""Quant home data aggregator (4 peer entries + recent research + legacy archive notice).

Legacy attention queue, library health alerts, and Checks columns have been removed.
"""
from __future__ import annotations

from typing import Any

from .data_formats import legacy_archive_info
from .domain_registry import OBJECT_KINDS
from .public_settings import summarize_object


def build_home(services: Any, *, workspace_id: str, scope: str = "workspace", limit: int = 20) -> dict[str, Any]:
    """Assemble the home overview for QuantShell (4 entry counts, recent objects, archive notice)."""
    all_objects = services.store.list(workspace_id=workspace_id, scope=scope)
    counts = {kind: 0 for kind in OBJECT_KINDS}
    for obj in all_objects:
        if obj["kind"] in counts:
            counts[obj["kind"]] += 1

    recent = []
    for obj in all_objects[:limit]:
        runs = services.run_store.list_for_object(obj["id"])
        refs = services.library.store.owner_refs(obj["id"])
        by_vid: dict[str, dict[str, Any]] = {
            v["versionId"]: v for v in services.library.store.versions_for_object(obj["id"])
        }
        for run in runs:
            for v in services.library.store.versions_for_run(run["id"]):
                by_vid.setdefault(v["versionId"], v)
        pub_versions = list(by_vid.values())
        published_ids = {v["runId"] for v in pub_versions if v.get("runId")}
        recent.append(
            summarize_object(
                obj,
                registry=services.registry,
                runs=runs,
                refs=refs,
                published_run_ids=published_ids,
                published_versions=pub_versions,
            )
        )

    library_items = services.library.store.list_items()
    return {
        "scope": scope,
        "workspaceId": workspace_id,
        "counts": counts,
        "totalObjects": len(all_objects),
        "libraryCount": len(library_items),
        "recent": recent,
        "legacyArchive": legacy_archive_info(services.ctx.user_dir),
    }
