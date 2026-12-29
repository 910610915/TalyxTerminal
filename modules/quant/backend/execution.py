"""Accept immutable run inputs, own each job through cancellation, then commit its result."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.atomic import read_bytes_shared, write_json_atomic
from talyx_sdk.i18n import t
from talyx_sdk.jobs import spawn

from . import edit_files, research_process
from .notifications import Notifications
from .object_params import pick_bindings
from .packages import host_environment_info
from .project_paths import MODULE, REPO_ROOT, source_identity
from .project_snapshots import capture, common_identity
from .run_flow import (
    ACTIVE,
    CANCELLED,
    COMPLETED,
    FAILED,
    INTERRUPTED,
    PREPARING,
    QUEUED,
    RUNNING,
    terminal_state,
)
from .run_queue import RunQueue
from .run_store import compact_progress, resolve_until_intent
from .runtime import attach_task_target, current_task_activity


def _now():
    return int(time.time() * 1000)


def _bind(library, run, kind):
    library.sync_owner_refs(owner_id=run["id"], owner_name=run["name"], workspace_id=run["workspaceId"],
                            owner_kind=kind, bindings=run["bindings"])


def _publish(services, record):
    services.library.ctx.publish("object_run_changed", {
        "runId": record["id"], "objectId": record["objectId"],
        "workspaceId": record["workspaceId"], "state": record["state"],
    })


def _memory(run, manifest):
    # Dense signal panels and training arrays scale with the rectangular panel,
    # including missing observations. Four copies cover fits, masks and held-out predictions.
    count = len(manifest.get("instruments") or [])
    rows = sum(part["count"] for part in manifest.get("partitions") or [])
    cells = max(rows, count * int((manifest.get("coverage") or {}).get("bars") or 0))
    settings = run["settings"]
    if run["objectKind"] == "signal":
        from .signal_settings import memory_bytes

        # Earlier manifests did not count the union of time labels. Sum of partition
        # lengths is a safe upper bound for those frozen experiments.
        return memory_bytes(settings, count * manifest.get("panelRows", rows))
    if run["objectKind"] == "strategy":
        from .strategy_settings import memory_bytes

        return memory_bytes(settings, count, manifest.get("panelRows", rows), manifest=manifest)
    return 256 * 1024**2 + cells * 8 * 64


def _progress(call, record, stage, **values):
    if call is not None:
        call.progress(compact_progress({"runId": record["id"], "number": record["number"],
                                        "stage": stage, **values}))


class _PrepareStageCall:
    """Wrap ``call`` during prepare so fine-grained stages persist to ``run['stage']`` and emit run events."""

    def __init__(
        self,
        call: Any,
        store: Any,
        services: Any,
        run: dict[str, Any],
        *,
        min_progress_interval: float = 0.2,
    ):
        self._call = call
        self._store = store
        self._services = services
        self._run_id = run["id"]
        self._number = run["number"]
        self._last_stage: str | None = run.get("stage")
        self._min_progress_interval = float(min_progress_interval)
        self._last_progress_emit: float = 0.0

    def __getattr__(self, name: str) -> Any:
        if self._call is None:
            raise AttributeError(name)
        return getattr(self._call, name)

    def progress(self, payload: dict[str, Any]) -> None:
        if isinstance(payload, dict):
            stage = payload.get("stage")
            stage_changed = isinstance(stage, str) and bool(stage) and stage != self._last_stage
            if stage_changed:
                self._last_stage = stage
                updated = self._store.update(self._run_id, stage=stage)
                _publish(self._services, updated)
            if self._call is not None:
                now = time.monotonic()
                done = payload.get("done")
                total = payload.get("total")
                is_terminal_step = done is None or total is None or (
                    isinstance(done, (int, float)) and isinstance(total, (int, float)) and done >= total
                )
                if (
                    stage_changed
                    or is_terminal_step
                    or self._min_progress_interval <= 0.0
                    or (now - self._last_progress_emit) >= self._min_progress_interval
                ):
                    self._last_progress_emit = now
                    self._call.progress(compact_progress({
                        "runId": self._run_id,
                        "number": self._number,
                        **payload,
                    }))
        elif self._call is not None:
            self._call.progress(payload)


async def _stop_tree(starting):
    proc, job = await starting
    try:
        job.terminate()
        if not await job.ended(seconds=3):
            raise ContractError("execution_failed", t("The calculation process did not stop."))
        await proc.wait()
    finally:
        job.close()


async def _launch(work, executable, call, *, ml_extras_paths=()):
    env = research_process.environment(ml_extras_paths=ml_extras_paths)
    env["PYTHONPATH"] = os.pathsep.join(map(str, (MODULE.parent, REPO_ROOT, REPO_ROOT / "sdk")))
    command = [executable, "-B", "-s", "-m", f"{MODULE.name}.backend.engine_worker", str(work)]
    log = work / "engine.log"
    with log.open("wb") as stream:
        starting = asyncio.create_task(spawn(command, cwd=work, env=env, stdin=asyncio.subprocess.DEVNULL,
                                             stdout=stream, stderr=stream))
        try:
            proc, job = await asyncio.shield(starting)
            activity = current_task_activity()
            if activity is not None:
                activity.add_job(job)
            progress_path = work / "progress.json"
            previous = None
            while proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 0.2)
                except TimeoutError:
                    if call is not None and progress_path.is_file():
                        current = read_bytes_shared(progress_path)
                        if current != previous:
                            call.progress(compact_progress(json.loads(current)))
                            previous = current
        finally:
            if not starting.cancelled() and (not starting.done() or starting.exception() is None):
                stopping = asyncio.create_task(_stop_tree(starting))
                cancelled = False
                while not stopping.done():
                    try:
                        await asyncio.shield(stopping)
                    except asyncio.CancelledError:
                        # A concurrent workspace close and task cancellation must
                        # still await the same process tree before releasing inputs.
                        cancelled = True
                stopping.result()
                if cancelled:
                    raise asyncio.CancelledError
    path = work / "response.json"
    if proc.returncode or not path.exists():
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 2000))
            detail = stream.read().decode(errors="replace")
        raise ContractError("execution_failed", detail or t("The calculation process stopped without a result."))
    response = json.loads(path.read_bytes())
    if "error" in response:
        raise ContractError.from_dict(response["error"])
    return response["result"]


async def _stop(task):
    if not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _merge_precheck_args(args: dict[str, Any], precheck_info: dict[str, Any]) -> dict[str, Any]:
    out = dict(args)
    if precheck_info.get("depthConflictNote"):
        out["depthConflictNote"] = precheck_info["depthConflictNote"]
    if precheck_info.get("resolvedSource"):
        out["resolvedSource"] = precheck_info["resolvedSource"]
    if precheck_info.get("tickCoverageChecked"):
        out["tickCoverageChecked"] = True
    if precheck_info.get("autoFillFinancialRequests"):
        out["autoFillFinancialRequests"] = precheck_info["autoFillFinancialRequests"]
    if precheck_info.get("liquidationsWarning"):
        out["liquidationsWarning"] = precheck_info["liquidationsWarning"]
    return out


class RunController:
    """A run has one owner from queue admission until workers stop and outputs are committed."""

    def __init__(self, store, queue, packages, common_root, *, ml_extras=None):
        self.store = store
        self.queue = queue or RunQueue()
        self.packages = packages
        self.common_root = common_root
        self.ml_extras = ml_extras
        self.notifications = Notifications(packages.ctx, store.records) if packages else None
        self.active = {}
        self.active_runs: dict[str, str] = {}
        self.active_ml_extras: dict[str, set[str]] = {}
        self.analyses = set()
        self.scratch = store.records.root / "computations"
        self.scratch.mkdir(exist_ok=True)

    def recover(self, library, freezes):
        library.release_interrupted_tasks()
        for run in self.store.records.list("qrun"):
            if run["state"] == INTERRUPTED and run.get("executionId"):
                with self.store.records.edit(library, freeze_store=freezes):
                    library.delete_owner_refs(run["id"])
                    freezes.remove_ref("run", run["id"])
                self.release_environment(run)
        for path in self.scratch.glob("job-*"):
            shutil.rmtree(path, ignore_errors=True)
        mmap_root = self.scratch / "mmap"
        if mmap_root.is_dir():
            for child in list(mmap_root.iterdir()):
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except OSError:
                    continue

    def check_environment(self, run):
        environment = run["environment"]
        preparation = environment["preparationId"]
        if preparation:
            environments = self.packages.ctx.environments
            current = environments.get(preparation)
            if (current["state"] != "completed" or current["lockDigest"] != environment["lockDigest"]
                    or current["interpreterPath"] != environment["interpreterPath"]):
                raise ContractError("unavailable", t("Package environment preparation failed."))

        elif host_environment_info()["baseDigest"] != environment["baseDigest"]:
            raise ContractError("unavailable", t("Package environment preparation failed."))

    def hold_environment(self, run):
        self.check_environment(run)
        preparation = run["environment"]["preparationId"]
        if preparation:
            self.packages.ctx.environments.hold(preparation, "quant-run:" + run["id"])

    def release_environment(self, run):
        preparation = (run.get("environment") or {}).get("preparationId")
        if preparation:
            self.packages.ctx.environments.release(preparation, "quant-run:" + run["id"])

    async def stop_workspace(self, workspace_id):
        targets = [task for workspace, task in self.active.values() if workspace_id is None or workspace == workspace_id]
        await asyncio.gather(*(_stop(task) for task in targets))

    @contextmanager
    def _track(self, services, run, call, execution_id, *, extras=None):
        task = asyncio.current_task()
        task_id = call.task_id if call is not None else None
        extras_mgr = extras or getattr(services, "ml_extras", None) or self.ml_extras
        self.active[execution_id] = (run["workspaceId"], task)
        self.active_runs[execution_id] = run["id"]
        if execution_id not in self.active_ml_extras:
            self.active_ml_extras[execution_id] = (
                set(extras_mgr.installed_package_ids()) if extras_mgr is not None else set()
            )
        services.task_links.bind_run(run_id=execution_id, task_id=task_id, cancel_hook=lambda: _stop(task))
        try:
            attach_task_target({"module": "quant", "panelType": "workspace", "objectId": "run:" + run["id"]},
                               run_id=run["id"])
            yield
        except ContractError as error:
            # Admission already persisted the run or registered an analysis.
            # A nested validation failure describes a step, not the whole task.
            if error.execution == "not_started":
                error.execution = "failed"
            error.effects = "may_have_occurred"
            raise
        finally:
            services.task_links.unbind_run(run_id=execution_id)
            self.active.pop(execution_id, None)
            self.active_runs.pop(execution_id, None)
            self.active_ml_extras.pop(execution_id, None)

    def _admit(self, adapter, mode, args, obj, services, saved):
        run_id = "run-" + uuid4().hex[:16]
        root = self.store.run_dir(run_id)
        source = Path(obj["directory"]) if obj.get("directory") else None
        settings = dict(obj["settings"])
        settings.pop("inactiveParams", None)
        if saved is None and isinstance(args, dict) and (
            args.get("filingDateMode") is not None or args.get("rawFinancials") is not None
        ):
            eff_data = dict(settings.get("data") or {})
            if args.get("filingDateMode") is not None:
                eff_data["filingDateMode"] = args["filingDateMode"]
            if args.get("rawFinancials") is not None:
                eff_data["rawFinancials"] = args["rawFinancials"]
            settings["data"] = eff_data
        if mode == "notebook_backtest":
            settings["params"] = {**settings.get("params", {}), **(args.get("params") or {})}
        if mode in ("sweep", "walk_forward"):
            settings["axes"] = args["axes"]
        if saved is not None:
            common = source.parent / "common"
            environment = saved["environment"]
        else:
            common = self.common_root
            environment = self.packages.active_environment() if self.packages is not None else host_environment_info()
        captured = None
        try:
            source_id = capture(source, root / "source", saved["sourceIdentity"] if saved is not None else None)
            common_id = capture(common, root / "common", common_identity(saved["commonCodeSnapshot"]) if saved is not None else None)
            if args.get("tempSignal"):
                temp = args["tempSignal"]
                source_file = Path(temp["path"])
                filename = "signal" + source_file.suffix
                shutil.copyfile(source_file, root / filename)
                args = {**args, "tempSignal": {**temp, "path": filename}}
            if saved is not None and saved.get("id"):
                saved_sr = self.store.run_dir(saved["id"]) / "strategy_returns"
                if saved_sr.is_dir():
                    shutil.copytree(saved_sr, root / "strategy_returns", dirs_exist_ok=True)
            bindings = adapter.extract_refs(settings)
            entry = obj.get("entry") or adapter.default_entry
            picks, _ = pick_bindings(root / "source", entry, settings, services.library.store)
            bindings.extend(picks)
            data = dict(saved["dataRequest"] if saved is not None else settings.get("data") or {})
            scope = data.get("candidates") if data.get("universe") == "code" else data
            if saved is None and scope and (scope.get("list") or scope.get("listId")):
                list_id = scope.get("list") or scope.get("listId")
                fixed = {"symbols": services.lists.read(list_id)["members"]}
                if scope is data:
                    data = {k: v for k, v in data.items() if k not in ("list", "listId")}
                    data.update(fixed)
                else:
                    data["candidates"] = fixed
            captured = {"id": run_id, "environment": environment}
            self.hold_environment(captured)
            with self.store.records.edit(services.library.store):
                if saved is None and obj.get("version") is not None:
                    edit_files.check_available(self.store.records.db, obj["id"])
                    current = self.store.records.find("qobject", obj["id"])
                    if current is None or current["version"] != obj["version"] or current["deleted"]:
                        raise ContractError("conflict", t("This object was edited in another window."))
                extra_run = {
                    "state": QUEUED, "stage": QUEUED, "executionId": run_id, "bindings": bindings,
                    "objectVersion": obj.get("version"), "entry": entry, "dataRequest": data,
                    "sourceIdentity": source_id, "environment": environment,
                    "commonCodeSnapshot": {"files": [{"path": k, "sha256": v} for k, v in common_id.items()]},
                    "invocation": args,
                }
                if saved is not None and saved.get("workspaceStrategyRefs"):
                    extra_run["workspaceStrategyRefs"] = saved["workspaceStrategyRefs"]
                run = self.store.create_record(
                    object_record=obj, run_kind=mode, settings=settings, run_id=run_id,
                    extra=extra_run,
                )
                _bind(services.library.store, run, "run_pending")
            return run
        finally:
            if self.store.records.find("qrun", run_id) is None:
                if captured is not None:
                    self.release_environment(captured)
                if root.exists():
                    shutil.rmtree(root)

    def _finish(self, services, run, state, message="", **fields):
        library = services.library.store
        with self.store.records.edit(library, freeze_store=services.freeze_store):
            latest = self.store.get(run["id"])
            if latest["state"] not in ACTIVE:
                return latest
            if state == COMPLETED:
                from ..native import metrics as M

                existing_epoch = latest.get("calcEpoch")
                if not isinstance(existing_epoch, int) or isinstance(existing_epoch, bool):
                    existing_epoch = M.CALC_EPOCH
                fields.setdefault("calcEpoch", existing_epoch)
                _bind(library, run, "run")
            else:
                library.delete_owner_refs(run["id"])
                services.freeze_store.remove_ref("run", run["id"])
            fields["seconds"] = (_now() - latest["createdAt"]) / 1000
            result = self.store.update(run["id"], **terminal_state(latest, state, message, **fields))
        if state != COMPLETED:
            self.release_environment(run)
        _publish(services, result)
        return result

    async def start(self, adapter, mode, args, obj, services, call, *, saved=None, freeze=None):
        from .public_runs import format_run_summary

        if args.get("ofRunId"):
            saved = self.store.get(args["ofRunId"])
            if (saved["objectId"] != obj["id"] or saved["workspaceId"] != obj["workspaceId"]
                    or not saved.get("executionId") or saved["state"] != COMPLETED):
                raise ContractError("conflict", t("This run belongs to a different project."))
            obj = {**obj, "directory": str(self.store.run_dir(saved["id"]) / "source"), "entry": saved["entry"],
                   "settings": saved["settings"], "version": saved["objectVersion"]}
            freeze = saved["freezeId"]
        extras = getattr(services, "ml_extras", None) or self.ml_extras
        if extras is not None:
            extras.require_for_object(obj)
        from . import market_precheck

        # Stage-1 local paid-source, source-depth conflict & real-tick gap precheck strictly BEFORE _admit() creates any qrun record.
        precheck_info = await market_precheck.precheck_object_run(obj, args, services, call, freeze=freeze)
        if extras is not None:
            extras.require_for_object(obj)
        args = _merge_precheck_args(args, precheck_info)
        run = self._admit(adapter, mode, args, obj, services, saved)
        args = run["invocation"]
        run_id = run["id"]
        try:
            with self._track(services, run, call, run_id, extras=extras):
                _publish(services, run)
                _progress(call, run, QUEUED, progress=0)
                async with self.queue.slot(owner=run_id, label=run["name"], interactive=mode == "single",
                                           memory=_memory(run, {})):
                    run = self.store.update(run_id, state=PREPARING, stage=PREPARING, startedAt=_now())
                    _publish(services, run)
                    _progress(call, run, PREPARING)
                    prepared = {**run, "settings": {**run["settings"], "data": run["dataRequest"]}}
                    prepare_call = _PrepareStageCall(call, self.store, services, run)
                    if (
                        not freeze
                        and not args.get("cacheOnly")
                        and args.get("autoFillFinancials")
                        and args.get("autoFillFinancialRequests")
                    ):
                        await market_precheck.run_auto_fill_financials(
                            services.ctx,
                            args["autoFillFinancialRequests"],
                            call=prepare_call,
                        )
                    fid = freeze or await adapter.prepare(prepared, args, services, prepare_call)
                    manifest = services.freeze_store.get(fid) if fid else None
                    if fid and manifest is None:
                        raise ContractError("not_found", t("Freeze {freeze_id} was not found.", freeze_id=fid))
                    resolved = resolve_until_intent(run["settings"].get("data"),
                                                   traded_coverage_end=manifest["end"] if manifest else None)
                    with self.store.records.edit(freeze_store=services.freeze_store):
                        if fid:
                            services.freeze_store.add_ref(fid, "run", run_id, run["workspaceId"])
                        run = self.store.update(run_id, freezeId=fid, resolvedUntil=resolved[1],
                                                inputDigest=manifest["keyHash"] if manifest else None)
                result = await self._evaluate(run, services, args, call, run_id, adapter=adapter)
                run = self._finish(services, run, COMPLETED, **result)
                if self.notifications is not None:
                    await self.notifications.long_run(run_id, t("Run finished"), run["name"], run["seconds"])
                return format_run_summary(run, services)
        except asyncio.CancelledError:
            latest = self._finish(services, run, CANCELLED, t("Run cancelled."))
            if latest["state"] == COMPLETED:
                return format_run_summary(latest, services)
            raise
        except Exception as error:
            # Persist every failure at the task boundary; propagate the actual exception.
            failure = error.to_dict() if isinstance(error, ContractError) else ContractError(
                "execution_failed", str(error), execution="failed", effects="may_have_occurred"
            ).to_dict()
            failed = self._finish(services, run, FAILED, str(error), error=failure)
            if self.notifications is not None:
                await self.notifications.long_run(run_id, t("Run failed"), str(error), failed["seconds"])
            raise

    async def rerun(self, adapter, item, version, args, services, call):
        meta = version["meta"]
        if item["itemId"] != version["itemId"]:
            raise ContractError("conflict", t("The selected snapshot version does not exist."))
        if not meta.get("execution"):
            raise ContractError("unavailable", t("The project files for this run are no longer available."))
        saved = meta["execution"]
        settings = dict(meta["settings"])
        settings.pop("freezeId", None)
        if "data" in settings:
            settings["data"] = {k: v for k, v in settings["data"].items() if k != "freezeId"}
        root = services.library.store.values_root / version["versionId"]
        obj = {"id": version["objectId"], "kind": adapter.kind, "name": item["name"], "entry": meta["entry"],
               "version": saved["objectVersion"], "workspaceId": services.library.ctx.workspace(),
               "directory": str(root / "source"), "settings": settings}
        extras = getattr(services, "ml_extras", None) or self.ml_extras
        if extras is not None:
            extras.require_for_object(obj)
        invocation = {**saved["invocation"], "baseVersionId": version["versionId"]}
        invocation.pop("ofRunId", None)
        fixed_freeze = args.get("freezeId")
        if not fixed_freeze and saved["dataRequest"].get("freezeId"):
            fixed_freeze = version["freezeId"]
        # Keep the parent pinned through publication, including the gap after
        # the run itself has committed and released its pending references.
        owner = "rerun-" + uuid4().hex
        _bind(services.library.store, {**obj, "id": owner, "bindings": [(version["versionId"], "rerun")]}, "run_pending")
        try:
            result = await self.start(adapter, saved["runKind"], invocation, obj, services, call,
                                      saved=saved, freeze=fixed_freeze)
            run = self.store.get(result["runId"])
            return await adapter.publish_from_run(run, {**args, "itemId": item["itemId"]}, services)
        finally:
            services.library.store.delete_owner_refs(owner)

    async def analyze(self, kind, args, run, services, call):
        if run["state"] != COMPLETED or not run.get("executionId"):
            raise ContractError("unavailable", t("The project files for this run are no longer available."))
        if run.get("releasedVersions"):
            raise ContractError("unavailable", t("This report is read-only because a required version was deleted."))
        if args.get("cell") is not None and run["runKind"] != "sweep":
            raise ContractError("invalid_input", t("Choose a sweep with a saved grid."))
        self.check_environment(run)
        if run["id"] in self.analyses:
            raise ContractError("busy", t("This run is already being analyzed."))
        adapter = services.registry.get(run["objectKind"])
        if run["runKind"] == "sweep" and kind != "expand_cell":
            from .run_restore import cell_params

            if args.get("cell") is None:
                raise ContractError("invalid_input", t("Choose a sweep with a saved grid."))
            selected = cell_params(self.store.run_dir(run["id"]), run, args["cell"], adapter)
            run = {**run, "settings": {**run["settings"], "params": selected}}
        extras = getattr(services, "ml_extras", None) or self.ml_extras
        key = "analysis-" + uuid4().hex
        self.active_runs[key] = run["id"]
        self.active_ml_extras[key] = set(extras.installed_package_ids()) if extras is not None else set()
        verify_freeze_id = None
        analysis_registered = False
        try:
            # Host-side analysis preparation (e.g. paid precheck + tick coverage validation + real tick freeze for verify_on_ticks).
            prepared_args = await adapter.prepare_analysis(kind, args, run, services, call)
            verify_freeze_id = prepared_args.get("verifyFreezeId")
            _bind(services.library.store, {**run, "id": key}, "run_pending")
            self.analyses.add(run["id"])
            analysis_registered = True
            if verify_freeze_id and services.freeze_store is not None:
                services.freeze_store.add_ref(verify_freeze_id, "analysis", key, run["workspaceId"])
            with self._track(services, run, call, key, extras=extras):
                result = await self._evaluate(run, services, prepared_args, call, key, analysis=kind, adapter=adapter)
                if kind == "lookahead" and prepared_args.get("cell") is None:
                    self.store.update(run["id"], lookaheadBadge=result["data"])
                return result
        finally:
            self.active_runs.pop(key, None)
            self.active_ml_extras.pop(key, None)
            if analysis_registered:
                self.analyses.discard(run["id"])
                services.library.store.delete_owner_refs(key)
            if verify_freeze_id and services.freeze_store is not None:
                services.freeze_store.remove_ref("analysis", key)

    async def _evaluate(self, run, services, args, call, key, *, analysis=None, adapter=None):
        manifest = services.freeze_store.get(run["freezeId"]) if run["freezeId"] else None
        if run["freezeId"] and (not manifest or manifest["keyHash"] != run["inputDigest"]):
            raise ContractError("conflict", t("The frozen input manifest failed verification."))
        eval_adapter = adapter
        if eval_adapter is None and getattr(services, "registry", None) is not None:
            eval_adapter = services.registry.get(run["objectKind"])
        if eval_adapter is not None and hasattr(eval_adapter, "prepare_evaluation"):
            args = await eval_adapter.prepare_evaluation(run, args, services, analysis=analysis)
        memory = _memory(run, manifest["meta"] if manifest else {})
        folder = self.store.run_dir(run["id"])
        async with self.queue.slot(owner=key, label=run["name"], interactive=run["runKind"] == "single", memory=memory):
            if not analysis:
                run = self.store.update(run["id"], state=RUNNING, stage=RUNNING, memoryBytes=memory)
                _publish(services, run)
            _progress(call, run, analysis or RUNNING)
            with tempfile.TemporaryDirectory(dir=self.scratch, prefix="job-") as temporary:
                work = Path(temporary)
                capture(folder / "source", work / "source", run["sourceIdentity"])
                capture(folder / "common", work / "common", common_identity(run["commonCodeSnapshot"]))
                if (folder / "strategy_returns").is_dir():
                    shutil.copytree(folder / "strategy_returns", work / "strategy_returns", dirs_exist_ok=True)
                temp = run["invocation"].get("tempSignal")
                if temp:
                    path = work / temp["path"]
                    shutil.copyfile(folder / temp["path"], path)
                    args = {**args, "tempSignal": {**temp, "path": str(path)}}
                request = {"run": run, "args": args, "analysis": analysis, "freezeRoot": str(services.freeze_store.root),
                           "libraryRoot": str(services.library.root.parent)}
                executable = run["environment"]["interpreterPath"]
                extras = getattr(services, "ml_extras", None) or self.ml_extras
                ml_extras_paths = extras.installed_site_packages() if extras is not None else []
                ml_extras_pkgs = set(extras.installed_package_ids()) if extras is not None else set()
                had_tracked_extras = key in self.active_ml_extras
                had_tracked_run = key in self.active_runs
                if had_tracked_extras:
                    self.active_ml_extras[key].update(ml_extras_pkgs)
                else:
                    self.active_ml_extras[key] = ml_extras_pkgs
                if not had_tracked_run:
                    self.active_runs[key] = run["id"]
                try:
                    if manifest and (manifest["meta"].get("requested") or {}).get("byCode"):
                        meta = manifest["meta"]
                        has_bars = bool(meta.get("partitions") or (meta.get("streams") or {}).get("bars"))
                        if meta.get("eventMode") in ("quotes", "trades") or not has_bars:
                            raise ContractError(
                                "unsupported",
                                t("Code-selected universes (universe='code') are not supported in pure-tick mode; select explicit symbols, a list, or switch eventMode to 'bars'."),
                                details={"code": "code_universe_unsupported_in_tick_mode"},
                            )
                        if analysis:
                            shutil.copyfile(folder / "membership.npz", work / "membership.npz")
                        else:
                            write_json_atomic(work / "request.json", {**request, "select": True})
                            await _launch(work, executable, call, ml_extras_paths=ml_extras_paths)
                            (work / "response.json").unlink()
                            if source_identity(work / "source") != run["sourceIdentity"]:
                                raise ContractError("conflict", t("The project changed while reading."))
                            shutil.copyfile(work / "membership.npz", folder / "membership.npz")
                    elif run["dataRequest"].get("universe") == "code":
                        raise ContractError("conflict", t("The frozen input manifest failed verification."))
                    write_json_atomic(work / "request.json", {**request, "select": False})
                    result = await _launch(work, executable, call, ml_extras_paths=ml_extras_paths)
                finally:
                    if not had_tracked_extras:
                        self.active_ml_extras.pop(key, None)
                    if not had_tracked_run:
                        self.active_runs.pop(key, None)
                if not analysis:
                    self.store.update(run["id"], stage="writing")
                output = work / "outputs" / run["id"]
                if not analysis and (not result.get("metrics") or not output.is_dir()):
                    raise ContractError("execution_failed", t("The calculation process stopped without a result."))
                if analysis == "expand_cell":
                    target = self.store.cell_dir(run["id"], args["cell"])
                    built = output / "cells" / str(args["cell"])
                    if not (built / "report.json").is_file() or not (built / "tables" / "daily.parquet").is_file():
                        raise ContractError("execution_failed", t("The calculation process stopped without a result."))
                    target.parent.mkdir(exist_ok=True)
                    if not target.exists():
                        built.rename(target)
                    else:
                        # Other cell-specific analyses may already exist, or a prior
                        # expand_cell may have been interrupted before writing report.json.
                        # Replace table files individually, then expose report.json atomically.
                        tables_dst = target / "tables"
                        tables_src = built / "tables"
                        tables_dst.mkdir(parents=True, exist_ok=True)
                        built_files = set()
                        for src_file in tables_src.rglob("*"):
                            if src_file.is_file():
                                rel = src_file.relative_to(tables_src)
                                built_files.add(rel)
                                dst_file = tables_dst / rel
                                dst_file.parent.mkdir(parents=True, exist_ok=True)
                                os.replace(src_file, dst_file)
                        for stale in list(tables_dst.rglob("*")):
                            if stale.is_file() and stale.relative_to(tables_dst) not in built_files:
                                stale.unlink(missing_ok=True)
                        os.replace(built / "report.json", target / "report.json")
                elif output.exists():
                    for path in output.rglob("*"):
                        if path.is_file():
                            relative = path.relative_to(output)
                            if path.is_symlink() or relative.parts[0] in {"source", "common"}:
                                raise ContractError("conflict", t("The project changed while reading."))
                            target = edit_files.file_path(folder, relative.as_posix())
                            target.parent.mkdir(parents=True, exist_ok=True)
                            os.replace(path, target)
                return result
