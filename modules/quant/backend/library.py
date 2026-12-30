"""Passive immutable snapshot library service (3-table store + A1 queries + import + ref management).

All legacy auto-refresh daemons (``LibraryLoop``), attention queues, monthly reviews,
health degradation monitoring, and in-place incremental appends have been removed.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from weakref import WeakValueDictionary

import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import metrics as M
from . import ai_views, public_pages
from .library_store import LibraryStore, filter_snapshot_values
from .snapshot_impact import DeletionReview
from .snapshot_import import SnapshotImporter


def _summary_card(item: dict, version: dict) -> dict:
    """Build a Vocabulary ``Summary`` object for ``publish_snapshot`` top-level ``summary``."""
    return {
        "title": f"{item['name']} v{version['version']}",
        "subtitle": t(
            "Published {kind} snapshot ({rows} rows)",
            kind=item["kind"],
            rows=version["rowCount"],
        ),
        "openTarget": {
            "module": "quant",
            "panelType": "workspace",
            "objectId": f"library:{item['itemId']}:{version['versionId']}",
        },
        "keyNumbers": [
            {"label": t("Version"), "value": f"v{version['version']}", "unit": "", "direction": "none"},
            {"label": t("Rows"), "value": str(version["rowCount"]), "unit": "", "direction": "none"},
        ],
    }


class Library:
    """Passive global immutable snapshot library facade."""

    def __init__(self, ctx, records, data_dir: Path | None = None, *, freeze_store=None):
        self.ctx = ctx
        self.freeze_store = freeze_store
        self.records = records
        self.root = (Path(data_dir) if data_dir is not None else records.root) / "library"
        self.store = LibraryStore(self.root)
        self.deletions = DeletionReview(records, self.store)
        self.publications = WeakValueDictionary()
        self.importer = SnapshotImporter(self)

    def close(self) -> None:
        self.store.close()

    def _emit_changed(self, item: dict, version: dict | None, action: str, *, fact=None) -> None:
        payload = {
            "itemId": item["itemId"],
            "name": item["name"],
            "kind": item["kind"],
            "action": action,
        }
        if version is not None:
            payload["versionId"] = version["versionId"]
            payload["version"] = version["version"]
        if fact is not None and self.records.on_trigger is not None:
            self.records.on_trigger(fact)
            return
        self.ctx.publish("library_changed", payload)

    def _resolve_item_and_version(self, args: dict) -> tuple[dict, dict]:
        version_id = args.get("versionId")
        item_id = args.get("itemId")
        name = args.get("name")
        version_num = args.get("version")

        if version_id:
            ver = self.store.get_version(version_id)
            if ver is None:
                raise ContractError("not_found", t("Snapshot version {version_id} does not exist.", version_id=version_id))
            item = self.store.get_item(item_id=ver["itemId"])
            if item is None:
                raise ContractError("not_found", t("Snapshot item does not exist."))
            if ((item_id and item_id != item["itemId"]) or (name and name != item["name"])
                    or (version_num is not None and version_num != ver["version"])):
                raise ContractError("invalid_input", t("The selected snapshot version does not exist."))
            return item, ver

        item = self.store.get_item(item_id=item_id, name=name)
        if item is None:
            raise ContractError("not_found", t("Snapshot item was not found."))
        ver = self.store.get_version_by_item(item["itemId"], version=version_num)
        if ver is None or (name and name != item["name"]):
            raise ContractError("not_found", t("The selected snapshot version does not exist."))
        return item, ver

    def _version_info(self, version):
        meta = version["meta"]
        reason = None
        if version["sourceKind"] == "import":
            reason = t("Imported snapshots require a new file.")
        elif not meta.get("execution") or not (self.store.values_root / version["versionId"] / "source").is_dir():
            reason = t("The project files for this run are no longer available.")
        return {"baseVersionId": meta.get("rerunOf"), "sourceRunId": meta.get("sourceRunId", version["runId"]),
                "canRerun": reason is None, "rerunReason": reason, "start": meta.get("start"), "end": meta.get("end"),
                "skippedRows": (meta.get("import") or {}).get("skippedRows", 0)}

    def _project_version(self, version, full):
        meta = version["meta"]
        fields = {k: v for k, v in version.items() if k not in ("valuesPath", "meta")}
        run = self.records.find("qrun", version["runId"]) if version["runId"] else None
        label = meta.get("runLabel")
        if not label and run:
            label = f"{run['name']} #{run['number']}"
        available = bool(run and not run.get("deleted") and run["workspaceId"] == self.ctx.workspace())
        brief = {key: ai_views.head(meta[key], 256) for key in ("note", "cell", "unit", "sha256") if key in meta}
        if "calcEpoch" in meta:
            brief["calcEpoch"] = meta["calcEpoch"]
        if "import" in meta:
            brief["import"] = {"filename": meta["import"]["filename"]}
        raw_epoch = meta.get("calcEpoch")
        if raw_epoch is None and run is not None:
            raw_epoch = run.get("calcEpoch")
        epoch_int = raw_epoch if (isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool)) else None
        is_legacy = (
            version.get("sourceKind") != "import"
            and (epoch_int is None or epoch_int < M.CALC_EPOCH)
        )
        return {**fields, **self._version_info(version), "runAvailable": available, "runLabel": label,
                "calcEpoch": epoch_int, "legacyCalc": is_legacy,
                "meta": meta if full else brief}

    # ── public #13 read_library ────────────────────────────────────────────────

    async def read_library(self, args: dict, *, uncompacted: bool = False, call=None) -> dict:
        if not args.get("itemId") and not args.get("name") and not args.get("versionId"):
            if args.get("part", "summary") != "summary":
                raise ContractError("invalid_input", t("The selected snapshot version does not exist."))
            items = self.store.list_items(kind=args.get("kind"), query=args.get("query"))
            enriched = []
            for item in items:
                versions = self.store.list_versions(item["itemId"])
                latest = versions[0] if versions else None
                refs = self.store.item_refs(item["itemId"])
                enriched.append({
                    **item,
                    "latestVersion": latest["version"] if latest else None,
                    "latestVersionId": latest["versionId"] if latest else None,
                    "versionCount": len(versions),
                    "refCount": len(refs),
                    "rowCount": latest["rowCount"] if latest else 0,
                    "currency": latest["currency"] if latest else None,
                    "calendarId": latest["calendarId"] if latest else None,
                    "netOfCost": latest["netOfCost"] if latest else None,
                })
            return public_pages.page(enriched, args)

        item, selected = self._resolve_item_and_version(args)
        versions = self.store.list_versions(item["itemId"])
        part = args.get("part") or "summary"

        if part == "delete_impact":
            if not args.get("versionId"):
                raise ContractError("invalid_input", t("The selected snapshot version does not exist."))
            refs, impact = self.deletions.preview(selected["versionId"], self.ctx.workspace(), call)
            return public_pages.page(refs, args, impact=impact)
        if part == "refs":
            return public_pages.page(self.store.item_refs(item["itemId"]), args)
        if part == "summary":
            refs = self.store.item_refs(item["itemId"])
            compare = None
            if args.get("compareTo") and selected is not None:
                other = self.store.get_version(args["compareTo"])
                if other is None or other["itemId"] != item["itemId"]:
                    raise ContractError("not_found", t("Comparison version {vid} does not exist.", vid=args["compareTo"]))
                compare = {
                    "baseVersionId": selected["versionId"],
                    "otherVersionId": other["versionId"],
                    "rowCountDelta": selected["rowCount"] - other["rowCount"],
                    "sameFreeze": selected["freezeId"] == other["freezeId"],
                }
            brief = [self._project_version(v, False) for v in versions]
            def build(rows, more, total):
                return {"item": item, "selectedVersion": self._project_version(selected, uncompacted),
                        "versions": rows, "total": total, "nextCursor": str(more) if more is not None else None,
                        "refs": refs if uncompacted else refs[:10], "refCount": len(refs), "compare": compare}
            if uncompacted:
                return build(brief, None, len(brief))
            return ai_views.page(brief, public_pages.offset(args), build, limit=args.get("limit", 25))

        ver_dir = self.store.values_root / selected["versionId"]
        if part == "source":
            src_dir = ver_dir / "source"
            if not src_dir.is_dir():
                return {"item": item, "versionId": selected["versionId"], "files": [], "chars": 0, "nextOffset": None}
            files = []
            for p in sorted(src_dir.rglob("*")):
                if p.is_file():
                    files.append({"file": p.relative_to(src_dir).as_posix(), "text": p.read_text(encoding="utf-8", errors="replace")})
            chunked = ai_views.chunk_files(files, offset=public_pages.offset(args), limit=12_000)
            return {"item": item, "versionId": selected["versionId"], **chunked}

        if part == "report":
            report_path = ver_dir / "report.json"
            if not report_path.is_file():
                return {"item": item, "versionId": selected["versionId"], "report": None}
            report_data = json.loads(report_path.read_text(encoding="utf-8"))
            payload = {"item": item, "versionId": selected["versionId"], "report": report_data}
            if uncompacted:
                return payload
            return await public_pages.complete_json(self.ctx, payload, "report.json")

        if part == "file":
            fname = args.get("fileName") or "values.parquet"
            target = (ver_dir / fname).resolve()
            if not target.is_relative_to(ver_dir.resolve()) or not target.is_file():
                raise ContractError("not_found", t("Library file {name} was not found.", name=fname))
            ref = await self.ctx.hand_over(target, target.name, move=False)
            return {"item": item, "versionId": selected["versionId"], "file": ref}

        if part == "table":
            table_name = args.get("table")
            if table_name not in (None, "values"):
                raise ContractError("not_found", t("Library table {name} was not found.", name=table_name))
            frame = await asyncio.to_thread(self.store.read_values_frame, selected["versionId"])
            records = await asyncio.to_thread(public_pages.dataframe_records, frame)
            return await public_pages.table(self.ctx, records, args)

        raise ContractError("invalid_input", t("Unsupported library part: {part}", part=part))

    # ── public #14 read_library_values ─────────────────────────────────────────

    async def read_values(self, args: dict) -> dict:
        item, version = self._resolve_item_and_version(args)

        frame = await asyncio.to_thread(self.store.read_values_frame, version["versionId"])
        filtered = await asyncio.to_thread(
            filter_snapshot_values,
            frame,
            start=args.get("start"),
            end=args.get("end"),
            date=args.get("date"),
            as_of=args.get("asOf"),
            symbols=args.get("symbols"),
            field=args.get("field"),
            order=args.get("order"),
        )
        records = await asyncio.to_thread(public_pages.dataframe_records, filtered)

        columns = list(filtered.columns) if len(filtered.columns) else ["date", "field", "value", "availableAt"]
        page_res = await public_pages.table(self.ctx, records, args, columns=columns)
        meta = {
            "itemId": item["itemId"],
            "versionId": version["versionId"],
            "version": version["version"],
            "kind": item["kind"],
            "publishedAt": version["createdAt"],
            "producedByRun": version["runId"],
            "currency": version["currency"],
            "calendarId": version["calendarId"],
            "netOfCost": version["netOfCost"],
        }
        return {**page_res, "meta": meta}

    # ── public #15 preview_snapshot_import & #16 publish_snapshot ──────────────

    async def preview_import(self, args: dict, *, workspace_id: str, call=None, allow_outside_workspace: bool = False) -> dict:
        return await self.importer.preview(
            args,
            workspace_id=workspace_id,
            call=call,
            allow_outside_workspace=allow_outside_workspace,
        )

    async def publish_from_import(
        self,
        args: dict,
        *,
        workspace_id: str,
        call=None,
        allow_outside_workspace: bool = False,
    ) -> dict:
        preview_id = args.get("previewId")
        if not preview_id:
            preview = await self.importer.preview(
                args, workspace_id=workspace_id, call=call, allow_outside_workspace=allow_outside_workspace)
            preview_id = preview["previewId"]
        return await self.importer.publish_from_preview(
            preview_id=preview_id, call=call, workspace_id=workspace_id,
            name=args.get("name"), item_id=args.get("itemId"), resolutions=args.get("resolutions"),
            skip_unmatched=args.get("skipUnmatched", False) or args.get("onUnmatched") == "skip",
            note=args.get("note"), allow_outside_workspace=allow_outside_workspace,
        )

    def receipt(self, item, version):
        return {
            "itemId": item["itemId"],
            "versionId": version["versionId"],
            "name": item["name"],
            "kind": item["kind"],
            "version": version["version"],
            "rowCount": version["rowCount"],
            "publishedAt": version["createdAt"],
            "runId": version["runId"],
            **self._version_info(version),
            "summary": _summary_card(item, version),
        }

    def publish_from_frame(
        self,
        *,
        kind: str,
        values: pd.DataFrame,
        source_kind: str,
        workspace_id: str,
        name: str | None = None,
        item_id: str | None = None,
        object_id: str | None = None,
        run_id: str | None = None,
        freeze_id: str | None = None,
        currency: str | None = None,
        calendar_id: str | None = None,
        net_of_cost: bool | None = None,
        meta: dict | None = None,
        source_dir: Path | None = None,
        report: dict | None = None,
    ) -> dict:
        """Publish an immutable version from an already computed DataFrame (used by ``from_run`` and ``rerun``)."""
        run = self.records.find("qrun", run_id) if run_id is not None else None
        execution = None
        if run:
            if run["state"] != "completed" or run.get("deleted"):
                raise ContractError("conflict", t("Only complete results with all dependencies can be published."))
            meta = {**(meta or {}), "runLabel": f"{run['name']} #{run['number']}"}
            run_epoch = run.get("calcEpoch")
            if isinstance(run_epoch, int) and not isinstance(run_epoch, bool):
                meta["calcEpoch"] = run_epoch
        elif source_kind != "import":
            meta = {**(meta or {}), "calcEpoch": M.CALC_EPOCH}
        if (run and run.get("executionId") and run["runKind"] != "notebook_backtest"
                and source_dir and source_dir.is_dir() and (source_dir.parent / "common").is_dir()
                and not self.store.missing_versions([v for v, _ in run["bindings"]])):
            execution = {key: run[key] for key in ("objectVersion", "environment", "bindings", "runKind",
                                                   "invocation", "sourceIdentity", "commonCodeSnapshot", "dataRequest")}
            if run["runKind"] == "sweep":
                execution["runKind"] = "single"
                execution["invocation"] = {"mode": "single", "objectId": run["objectId"]}
            meta = {**(meta or {}), "execution": execution}
            if run["invocation"].get("baseVersionId"):
                meta["rerunOf"] = run["invocation"]["baseVersionId"]
                base = self.store.get_version(meta["rerunOf"])
                if not base or base["itemId"] != item_id:
                    raise ContractError("conflict", t("The selected snapshot version does not exist."))
                meta["sourceRunId"] = base["runId"]
                source_kind = "rerun"
        prep = execution["environment"]["preparationId"] if execution else None
        version = None
        try:
            with self.records.edit(self.store, freeze_store=self.freeze_store) as db:
                item, version = self.store.publish_version(
                    kind=kind, name=name, item_id=item_id, values=values, source_kind=source_kind,
                    object_id=object_id, run_id=run_id, workspace_id=workspace_id, freeze_id=freeze_id,
                    currency=currency, calendar_id=calendar_id, net_of_cost=net_of_cost, meta=meta,
                    source_dir=source_dir, report=report,
                )
                if execution and freeze_id and self.freeze_store is not None:
                    self.freeze_store.add_ref(freeze_id, "snapshot", version["versionId"])
                if prep:
                    self.ctx.environments.hold(prep, "quant-version:" + version["versionId"])
                fact = self.records.triggers.record_snapshot_published(
                    db, workspace_id=workspace_id, item=item, version=version)
        finally:
            if version and not self.store.get_version(version["versionId"]):
                if prep:
                    self.ctx.environments.release(prep, "quant-version:" + version["versionId"])
                version_dir = self.store.values_root / version["versionId"]
                if version_dir.exists():
                    shutil.rmtree(version_dir, ignore_errors=True)
        self._emit_changed(item, version, "published", fact=fact)
        return self.receipt(item, version)

    # ── public #17 manage_library ──────────────────────────────────────────────

    def delete_version(self, version_id: str, *, workspace=None, call=None, token=None) -> dict:
        ver = self.store.get_version(version_id)
        if ver is None:
            raise ContractError("not_found", t("Snapshot version {version_id} does not exist.", version_id=version_id))
        item = self.store.get_item(item_id=ver["itemId"])
        result = self.deletions.commit(version_id, workspace, call, token, freeze_store=self.freeze_store)
        version_dir = self.store.values_root / version_id
        if version_dir.exists():
            shutil.rmtree(version_dir)
        execution = ver["meta"].get("execution")
        if execution and execution["environment"]["preparationId"]:
            self.ctx.environments.release(execution["environment"]["preparationId"], "quant-version:" + version_id)
        if item is not None:
            self._emit_changed(item, ver, "deleted")
        return result
