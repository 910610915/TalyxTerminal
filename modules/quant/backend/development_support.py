"""Quant's contribution to Developer's editing language under the Python 3.13 single environment."""
from __future__ import annotations

from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .project_paths import MODULE, local_path


class SourceLanguage:
    """Provides Python 3.13 interpreter and ``talyx_quant`` / common-code paths for Quant folders."""

    def __init__(self, ctx, records, store, common, packages, ml_extras=None):
        self.ctx = ctx
        self.records = records
        self.store = store
        self.common = common
        self.packages = packages
        self.ml_extras = ml_extras

    def owns_folder(self, root: Path) -> bool:
        resolved = root.resolve()
        if resolved == self.common.root.resolve():
            return True
        for record in self.records.list("qobject"):
            if not record.get("deleted") and record.get("directory") and Path(record["directory"]).resolve() == resolved:
                return True
        return False

    async def invoke(self, request, call):
        capability = request.get("capability")
        if capability == "entry":
            if request.get("command") != "open":
                raise ContractError("invalid_input", t("Unsupported Quant development support command."))
            entry_id = (request.get("target") or {}).get("entryId")
            if entry_id != "research_code":
                raise ContractError("not_found", t("Unknown Quant creation entry."))
            return {"openTarget": {"module": "quant", "panelType": "workspace", "objectId": "objects"}}
        if capability != "language":
            raise ContractError("unknown_capability", t("Quant provides only editing language for its own code folders."))
        project, document = request.get("project") or {}, request.get("document") or {}
        root = project.get("root") or project.get("rootPath") or project.get("rootUri") or (document.get("context") or {}).get("rootUri")
        if not root:
            return {"languageMaterials": []}
        folder = local_path(root)
        if not self.owns_folder(folder):
            return {"languageMaterials": []}

        materials = [
            {"kind": "python-path-scope", "scope": "declared"},
            {"kind": "python-path", "path": str(folder)},
            {"kind": "python-path", "path": str(MODULE)},
            {"kind": "python-path", "path": str(self.common.root)},
        ]
        if self.ml_extras is not None:
            for extra_path in self.ml_extras.installed_site_packages():
                materials.append({"kind": "python-path", "path": str(extra_path)})
        project_id = project.get("projectId") or (document.get("context") or {}).get("projectId")
        if not project_id:
            return {"languageMaterials": materials}

        env = self.packages.active_environment()
        resolved = {
            "projectId": project_id,
            "rootPath": str(folder),
            "python": {
                "interpreterPath": env["interpreterPath"],
                "environmentPath": env["environmentPath"],
                "version": env["pythonVersion"],
            },
        }
        return {"environment": resolved, "languageMaterials": materials}

    async def close(self) -> None:
        return None


def install(ctx, records, store, common, packages, ml_extras=None):
    """Install Quant's ``developer.development_support:source_language`` provider."""
    return SourceLanguage(ctx, records, store, common, packages, ml_extras=ml_extras)
