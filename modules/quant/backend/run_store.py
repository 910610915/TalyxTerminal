"""Unified run storage (`<dataDir>/runs/<run_id>/`),
`untilLatest`/`resolvedUntil` separation (C11), and bidirectional `taskId <-> runId` cancellation registry.
"""
from __future__ import annotations

import inspect
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import metrics as M
from .run_flow import ACTIVE, PREPARING, RUN, next_number

# Strict progress payload keys (host/records.py keeps progress on completed tasks and counts it toward 20k chars).
PROGRESS_KEYS = ("runId", "number", "stage", "progress", "done", "total")


def compact_progress(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly tiny progress payload (<500 bytes, never containing curves or arrays)."""
    out: dict[str, Any] = {}
    for key in PROGRESS_KEYS:
        if key in payload and payload[key] is not None:
            val = payload[key]
            if isinstance(val, (str, int, float, bool)):
                out[key] = val[:120] if isinstance(val, str) else val
    return out


def resolve_until_intent(data_settings: dict[str, Any] | None, *, traded_coverage_end: str | None = None) -> tuple[bool, str | None]:
    """Separate user intent ``untilLatest`` from concrete ``resolvedUntil`` (A11 / C11).

    When the user requests ``until="latest"`` (or leaves ``end``/``until`` unset), ``untilLatest``
    is ``True`` and ``resolvedUntil`` records the actual traded-symbol coverage cutoff date.
    Static snapshots paired with ``until="latest"`` clamp to ``traded_coverage_end``.
    """
    cfg = data_settings or {}
    raw_end = cfg.get("end") if "end" in cfg else cfg.get("until")
    if raw_end is None or str(raw_end).strip().lower() in ("", "latest"):
        return True, traded_coverage_end
    explicit = str(raw_end).strip()[:10]
    if traded_coverage_end and explicit > traded_coverage_end:
        return False, traded_coverage_end
    return False, explicit


class RunFiles:
    """The computation process may build outputs but never commit research records."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def run_dir(self, run_id: str) -> Path:
        target = (self.root / run_id).resolve()
        if target.parent != self.root.resolve():
            raise ContractError("invalid_input", t("Invalid run identifier."))
        return target

    def cell_dir(self, run_id: str, cell: int) -> Path:
        if not isinstance(cell, int) or cell < 0:
            raise ContractError("invalid_input", t("Cell index must be a non-negative integer."))
        return self.run_dir(run_id) / "cells" / str(cell)


class RunStore(RunFiles):
    def __init__(self, records, *, queue=None, packages=None, common_root=None, ml_extras=None):
        from .execution import RunController

        super().__init__(records.root / "runs")
        self.records = records
        self.jobs = RunController(self, queue, packages, common_root, ml_extras=ml_extras)

    def create_record(
        self,
        *,
        object_record: dict[str, Any],
        run_kind: str,
        settings: dict[str, Any],
        freeze_id: str | None = None,
        traded_coverage_end: str | None = None,
        extra: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Create and persist a unified run record with separate ``untilLatest`` and ``resolvedUntil``."""
        run_id = run_id or f"run-{uuid4().hex[:16]}"
        now = int(time.time() * 1000)
        until_latest, resolved_until = resolve_until_intent(
            settings.get("data"), traded_coverage_end=traded_coverage_end
        )
        number = next_number(self.records, object_record["id"], object_record["workspaceId"])
        folder = self.run_dir(run_id)
        folder.mkdir(parents=True, exist_ok=True)
        record = {
            "id": run_id,
            "number": number,
            "objectId": object_record["id"],
            "objectKind": object_record["kind"],
            "name": object_record["name"],
            "workspaceId": object_record["workspaceId"],
            "runKind": run_kind,
            "state": PREPARING,
            "stage": "preparing",
            "settings": settings,
            "freezeId": freeze_id,
            "untilLatest": until_latest,
            "resolvedUntil": resolved_until,
            "starred": False,
            "note": None,
            "lookaheadBadge": None,
            "metrics": {},
            "warnings": [],
            "calcEpoch": M.CALC_EPOCH,
            "createdAt": now,
            "updatedAt": now,
            "directory": str(folder),
            **(extra or {}),
        }
        return self.records.put(RUN, record)

    def get(self, run_id: str) -> dict[str, Any]:
        record = self.records.get(RUN, run_id)
        if record.get("deleted"):
            raise ContractError("not_found", t("Run {run_id} was not found.", run_id=run_id))
        return record

    def update(self, run_id: str, **changes: Any) -> dict[str, Any]:
        current = self.get(run_id)
        return self.records.put(RUN, {**current, **changes})

    def editable_object_id(self, run: dict[str, Any]) -> str | None:
        """A rerun keeps its source id for lineage, even when the source belongs elsewhere."""
        obj = self.records.find("qobject", run["objectId"])
        if (obj and not obj.get("deleted") and obj["workspaceId"] == run["workspaceId"]
                and obj["kind"] == run["objectKind"]):
            return obj["id"]
        return None

    def list_for_object(
        self,
        object_id: str,
        *,
        workspace_id: str | None = None,
        run_kind: str | None = None,
        state: str | None = None,
        starred: bool | None = None,
        batch: str | None = None,
    ) -> list[dict[str, Any]]:
        obj = self.records.find("qobject", object_id)
        rows = [
            r
            for r in self.records.list(RUN)
            if not r.get("deleted") and r.get("objectId") == object_id
            and (obj is None or r["workspaceId"] == obj["workspaceId"])
        ]
        if workspace_id is not None:
            rows = [r for r in rows if r.get("workspaceId") == workspace_id]
        if run_kind is not None:
            rows = [r for r in rows if r.get("runKind") == run_kind]
        if state is not None:
            rows = [r for r in rows if r.get("state") == state]
        if starred is not None:
            rows = [r for r in rows if bool(r.get("starred")) is bool(starred)]
        if batch is not None:
            rows = [r for r in rows if r.get("batchId") == batch or r.get("batch") == batch]
        return sorted(rows, key=lambda r: (r.get("createdAt", 0), r.get("number", 0)), reverse=True)

    def delete(self, run_id: str, *, library_store=None, freeze_store=None) -> dict[str, Any]:
        """Delete a non-active run only if no snapshot version references it."""
        with self.records.edit(library_store, freeze_store=freeze_store):
            record = self.get(run_id)
            if record["state"] in ACTIVE or run_id in self.jobs.analyses:
                raise ContractError("conflict", t("Cannot delete an active run; cancel it first."))
            reviews = [obj["id"] for obj in self.records.list("qobject")
                       if obj["kind"] == "notebook" and not obj["deleted"]
                       and (obj["settings"].get("fromRun") or {}).get("runId") == run_id]
            if reviews:
                raise ContractError("conflict", t("This run is used by a review notebook."), {"objectIds": reviews})
            alloc_refs = [
                r["id"]
                for r in self.records.list(RUN)
                if not r.get("deleted")
                and r.get("objectKind") == "allocation"
                and r.get("workspaceId") == record["workspaceId"]
                and any(
                    isinstance(ref, dict) and ref.get("resolvedRunId") == run_id
                    for ref in r.get("workspaceStrategyRefs") or []
                )
            ]
            if alloc_refs:
                raise ContractError(
                    "conflict",
                    t("This run is referenced by Allocation run(s) and cannot be deleted."),
                    {"runIds": alloc_refs},
                )
            if library_store is not None:
                versions = library_store.versions_for_run(run_id)
                if versions:
                    raise ContractError(
                        "conflict",
                        t("This run produced published snapshot version(s) and cannot be deleted."),
                        {"versions": [v["versionId"] for v in versions]},
                    )
                library_store.delete_owner_refs(run_id)
            if freeze_store is not None:
                freeze_store.remove_ref("run", run_id)
            self.records.put(RUN, {**record, "deleted": True})
        self.jobs.release_environment(record)
        folder = self.run_dir(run_id)
        if folder.is_dir():
            shutil.rmtree(folder)
        return {"runId": run_id, "deleted": True}

class TaskLinkRegistry:
    """Bidirectional ``taskId <-> runId`` (and Notebook ``objectId -> run_cell taskId``) cancellation index."""

    def __init__(self):
        self._lock = threading.RLock()
        self._task_to_run: dict[str, str] = {}
        self._run_to_task: dict[str, str] = {}
        self._run_cancel_hooks: dict[str, Callable[[], Any]] = {}
        self._notebook_tasks: dict[str, set[str]] = {}

    def bind_run(self, *, run_id: str, task_id: str | None = None, cancel_hook: Callable[[], Any] | None = None) -> None:
        with self._lock:
            if task_id:
                self._task_to_run[task_id] = run_id
                self._run_to_task[run_id] = task_id
            if cancel_hook is not None:
                self._run_cancel_hooks[run_id] = cancel_hook

    def unbind_run(self, *, run_id: str | None = None, task_id: str | None = None) -> None:
        with self._lock:
            if run_id is None and task_id is not None:
                run_id = self._task_to_run.get(task_id)
            if run_id is not None:
                linked_task = self._run_to_task.pop(run_id, None)
                if linked_task:
                    self._task_to_run.pop(linked_task, None)
                self._run_cancel_hooks.pop(run_id, None)
            if task_id is not None:
                self._task_to_run.pop(task_id, None)

    def task_for_run(self, run_id: str) -> str | None:
        with self._lock:
            return self._run_to_task.get(run_id)

    def run_for_task(self, task_id: str) -> str | None:
        with self._lock:
            return self._task_to_run.get(task_id)

    def bind_notebook_cell(self, object_id: str, task_id: str) -> None:
        with self._lock:
            self._notebook_tasks.setdefault(object_id, set()).add(task_id)

    def unbind_notebook_cell(self, object_id: str, task_id: str) -> None:
        with self._lock:
            bucket = self._notebook_tasks.get(object_id)
            if bucket is not None:
                bucket.discard(task_id)
                if not bucket:
                    self._notebook_tasks.pop(object_id, None)

    def notebook_tasks(self, object_id: str) -> list[str]:
        with self._lock:
            return list(self._notebook_tasks.get(object_id, ()))

    async def cancel_run(self, run_id: str, ctx, run_store: RunStore) -> dict[str, Any]:
        """Only the execution owner can commit a terminal state after its workers stop."""
        record = run_store.get(run_id)
        if record["state"] not in ACTIVE:
            return record
        with self._lock:
            task_id = self._run_to_task.get(run_id)
            hook = self._run_cancel_hooks.get(run_id)

        if hook is not None:
            res = hook()
            if inspect.isawaitable(res):
                await res
            return run_store.get(run_id)

        if task_id:
            await ctx.call("platform.tasks.cancel", {"taskId": task_id}, workspace=record["workspaceId"])
        else:
            await ctx.processes.cancel_run(run_id)
        return run_store.get(run_id)

    async def cancel_notebook_cells(self, object_id: str, workspace_id: str, ctx) -> list[str]:
        """Cancel all active ``run_cell`` SDK tasks linked to notebook ``object_id``."""
        task_ids = self.notebook_tasks(object_id)
        cancelled: list[str] = []
        for task_id in task_ids:
            await ctx.call("platform.tasks.cancel", {"taskId": task_id}, workspace=workspace_id)
            cancelled.append(task_id)
        return cancelled
