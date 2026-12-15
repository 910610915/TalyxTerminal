"""Development supports other modules provide at ``developer.development_support``: which apply to a document,
dynamic creation entries, standalone module templates, and language environments."""
from __future__ import annotations

import fnmatch

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import templates as builtin_templates


class DevelopmentSupports:
    def __init__(self, developer, documents, projects):
        self.developer, self.documents, self.projects = developer, documents, projects

    def applicable(self, document_id: str) -> list[dict]:
        """The supports whose ``appliesTo`` matches this document."""
        document = self.documents.record(document_id)
        project_id = document["context"]["projectId"]
        project = self.projects.get(project_id) if project_id else None
        result = []
        for item in self.developer.implementations("development_support"):
            applies = item["descriptor"].get("appliesTo", {})
            source = document["source"]
            if applies.get("sourceKinds") and source["kind"] not in applies["sourceKinds"]:
                continue
            if applies.get("filePatterns") and not any(fnmatch.fnmatchcase(document["name"].lower(), pattern.lower())
                                                       for pattern in applies["filePatterns"]):
                continue
            if applies.get("providerIds") and source.get("providerId") not in applies["providerIds"]:
                continue
            if project and applies.get("projectKinds") and project["kind"] not in applies["projectKinds"]:
                continue
            result.append(item)
        return result

    def list_templates(self) -> list[dict]:
        """Built-in Developer templates followed by all enabled modules' declared templates."""
        result = [dict(item) for item in builtin_templates.BUILTIN_TEMPLATES]
        for item in self.developer.implementations("development_support"):
            desc = item.get("descriptor") or {}
            if "template" not in (desc.get("capabilities") or []):
                continue
            provider = f"{item['moduleId']}:{item['id']}"
            for tmpl in desc.get("templates") or []:
                result.append({
                    "provider": provider,
                    "moduleId": item["moduleId"],
                    "supportId": item["id"],
                    "templateId": tmpl["templateId"],
                    "title": tmpl["title"],
                    "help": tmpl["help"],
                    "category": tmpl.get("category") or "module",
                    "icon": tmpl.get("icon"),
                })
        return result

    def list_entries(self) -> list[dict]:
        """All enabled modules' declared code/script authoring entries."""
        result = []
        for item in self.developer.implementations("development_support"):
            desc = item.get("descriptor") or {}
            if "entry" not in (desc.get("capabilities") or []):
                continue
            provider = f"{item['moduleId']}:{item['id']}"
            for entry in desc.get("entries") or []:
                result.append({
                    "provider": provider,
                    "moduleId": item["moduleId"],
                    "supportId": item["id"],
                    "entryId": entry["id"],
                    "title": entry["title"],
                    "help": entry["help"],
                    "category": entry.get("category") or "script",
                    "icon": entry.get("icon"),
                })
        return result

    async def render_template(
        self,
        provider: str | None,
        template_id: str | None,
        identifier: str,
        name: str,
        *,
        author: str | None = None,
    ) -> tuple[dict[str, str], str]:
        prov = (provider or "developer").strip() or "developer"
        tid = (template_id or "panel_module").strip() or "panel_module"
        if prov in ("developer", "developer:builtin"):
            return builtin_templates.render_builtin_template(tid, identifier, name, author=author)
        if ":" not in prov:
            raise ContractError("invalid_input", t("Template provider must be 'developer' or '<moduleId>:<supportId>'."))
        mod_id, sup_id = prov.split(":", 1)
        match = next(
            (
                item for item in self.developer.implementations("development_support")
                if item["moduleId"] == mod_id and item["id"] == sup_id
            ),
            None,
        )
        if match is None:
            raise ContractError("not_found", t("Template provider {provider} is not available.", provider=prov))
        desc = match.get("descriptor") or {}
        if "template" not in (desc.get("capabilities") or []):
            raise ContractError("invalid_input", t("{moduleId}:{id} does not provide {capability}.",
                                                   moduleId=mod_id, id=sup_id, capability="template"))
        if not any(tmpl.get("templateId") == tid for tmpl in (desc.get("templates") or [])):
            raise ContractError("not_found", t("Template {templateId} was not found on {provider}.",
                                               templateId=tid, provider=prov))
        payload = {
            "capability": "template",
            "command": "render",
            "target": {
                "templateId": tid,
                "moduleId": identifier,
                "name": name,
                **({"author": author.strip()} if author and author.strip() else {}),
            },
            "document": None,
        }
        answer = await self.developer.extension("development_support", mod_id, sup_id, "invoke", payload)
        if not isinstance(answer, dict) or not isinstance(answer.get("files"), dict):
            raise ContractError("invalid_module", t("Template {templateId} did not return a file mapping.", templateId=tid))
        files = builtin_templates.validate_rendered_files(answer["files"])
        open_file = answer.get("openFile") if isinstance(answer.get("openFile"), str) and answer["openFile"] in files else "backend/entry.py"
        return files, open_file

    async def open_entry(self, module_id: str, support_id: str, entry_id: str) -> dict:
        match = next(
            (
                item for item in self.developer.implementations("development_support")
                if item["moduleId"] == module_id and item["id"] == support_id
            ),
            None,
        )
        if match is None:
            raise ContractError("not_found", t("Creation entry provider {moduleId}:{id} is not available.",
                                               moduleId=module_id, id=support_id))
        desc = match.get("descriptor") or {}
        if "entry" not in (desc.get("capabilities") or []):
            raise ContractError("invalid_input", t("{moduleId}:{id} does not provide {capability}.",
                                                   moduleId=module_id, id=support_id, capability="entry"))
        if not any(entry.get("id") == entry_id for entry in (desc.get("entries") or [])):
            raise ContractError("not_found", t("Creation entry {entryId} was not found.", entryId=entry_id))
        payload = {
            "capability": "entry",
            "command": "open",
            "target": {"entryId": entry_id},
            "document": None,
        }
        answer = await self.developer.extension("development_support", module_id, support_id, "invoke", payload)
        if not isinstance(answer, dict) or (not answer.get("openTarget") and not answer.get("documentSource")):
            raise ContractError("unavailable", t("Creation entry did not return an openable target."))
        return {
            "openTarget": answer.get("openTarget"),
            "documentSource": answer.get("documentSource"),
        }

    async def ask(self, item: dict, capability: str, command: str, document_id: str) -> dict:
        if capability not in item["descriptor"].get("capabilities", []):
            raise ContractError("invalid_input", t("{moduleId}:{id} does not provide {capability}.", moduleId=item['moduleId'], id=item['id'], capability=capability))
        document = self.documents.snapshot(self.documents.record(document_id))
        project_id = document["context"]["projectId"]
        payload = {"capability": capability, "command": command, "target": None, "document": document,
                   **({"project": self.projects.get(project_id)} if project_id else {})}
        return await self.developer.extension("development_support", item["moduleId"], item["id"], "invoke", payload)
