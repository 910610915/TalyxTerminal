"""Read a run's frozen materials (unified ``runs/<run_id>/`` + global ``data-freeze/<freeze_id>/``)."""
from __future__ import annotations

from typing import Any


class RunMaterials:
    """Resolve frozen paths and metadata of a run for ``read_run(part='materials')`` and ``q.run()``."""

    def __init__(self, run_store, freeze_store):
        self.run_store = run_store
        self.freeze_store = freeze_store

    def read(self, run_id: str) -> dict[str, Any]:
        run = self.run_store.get(run_id)
        run_dir = self.run_store.run_dir(run_id)
        freeze_id = run.get("freezeId")
        freeze_meta = self.freeze_store.get(freeze_id) if freeze_id else None
        bars_path = self.freeze_store.bars_path(freeze_id) if freeze_id else None
        info_path = self.freeze_store.info_path(freeze_id) if freeze_id else None

        files: list[dict[str, Any]] = []
        if run_dir.is_dir():
            for p in sorted(run_dir.rglob("*")):
                if p.is_file():
                    files.append({
                        "name": p.relative_to(run_dir).as_posix(),
                        "path": str(p),
                        "bytes": p.stat().st_size,
                    })

        return {
            "runId": run["id"],
            "objectId": run["objectId"],
            "objectKind": run["objectKind"],
            "runKind": run.get("runKind", "single"),
            "state": run["state"],
            "workspaceId": run["workspaceId"],
            **{key: run[key] for key in (
                "executionId", "objectVersion", "entry", "sourceIdentity", "environment", "commonCodeSnapshot",
                "bindings", "inputDigest", "invocation", "startedAt", "endedAt", "effectiveSettings",
            ) if key in run},
            "freezeId": freeze_id,
            "barsPath": str(bars_path) if bars_path and bars_path.is_file() else None,
            "infoPath": str(info_path) if info_path and info_path.is_file() else None,
            "freezeMeta": freeze_meta["meta"] if freeze_meta else None,
            "runDirectory": str(run_dir),
            "files": files,
        }
