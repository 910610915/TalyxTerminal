"""Deletion preview and commit share WorkRecords' transaction with the global library."""
from __future__ import annotations

import json
import secrets
import time
from dataclasses import asdict

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .work_records import digest


class DeletionReview:
    def __init__(self, records, store):
        self.records = records
        self.store = store
        self.tokens = {}

    def _independent(self, ref):
        if ref["ownerKind"] != "run":
            return False
        run = self.records.find("qrun", ref["ownerId"])
        if (not run or run["state"] != "completed" or run.get("deleted")
                or not run.get("executionId") or run["workspaceId"] != ref["workspaceId"]):
            return False
        # Only the locally materialized report is independent. Older summaries
        # lacking a complete result or the locked input manifest stay protected.
        folder = self.records.root / "runs" / run["id"]
        if run["runKind"] == "sweep":
            required = "tables/cells.parquet"
        else:
            required = {"strategy": "report.json", "signal": "tables/values.parquet",
                        "allocation": "tables/periods.parquet"}[run["objectKind"]]
        if not (run["metrics"] or run.get("sections")):
            return False
        path = folder / required
        try:
            if path.suffix == ".json":
                report = json.loads(path.read_bytes())
                return isinstance(report, dict) and bool(report)
            import pyarrow.parquet as pq

            return pq.read_metadata(path).num_rows > 0
        except (ValueError, OSError):
            return False

    def _impact(self, version_id, workspace, call):
        if not self.store.get_version(version_id):
            raise ContractError("not_found", t("The selected snapshot version does not exist."))
        refs = [{**ref, "releasable": self._independent(ref)} for ref in self.store.version_refs(version_id)]
        caller = asdict(call.caller) if call is not None else None
        blocked = any(not ref["releasable"] for ref in refs)
        return refs, {"blocked": blocked, "historical": len({r["ownerId"] for r in refs if r["releasable"]}),
                      "losses": ["apply", "rerun"] if refs and not blocked else [],
                      "digest": digest([version_id, workspace, caller, refs])}

    def preview(self, version_id, workspace, call):
        with self.records.edit(self.store):
            refs, impact = self._impact(version_id, workspace, call)
        now = time.monotonic()
        self.tokens = {k: v for k, v in self.tokens.items() if v[0] > now}
        if not impact["blocked"] and refs:
            token = secrets.token_urlsafe(32)
            self.tokens[token] = (now + 300, impact["digest"])
            impact["confirmationToken"] = token
        return refs, impact

    def commit(self, version_id, workspace, call, token, *, freeze_store=None):
        with self.records.edit(self.store, freeze_store=freeze_store):
            refs, impact = self._impact(version_id, workspace, call)
            if token or refs:
                permit = self.tokens.pop(token, None)
                if impact["blocked"] or not permit or permit[0] <= time.monotonic() or permit[1] != impact["digest"]:
                    raise ContractError("conflict", t("Review the current snapshot references before deleting."),
                                        {"impact": impact, "refs": refs[:20]})
                for run_id in {ref["ownerId"] for ref in refs}:
                    run = self.records.get("qrun", run_id)
                    self.records.put("qrun", {**run, "releasedVersions": [*run.get("releasedVersions", []), version_id]})
                self.store.release_run_refs(version_id)
            result = self.store.delete_version(version_id, remove_files=False)
            if freeze_store is not None:
                freeze_store.remove_ref("snapshot", version_id)
            return result
