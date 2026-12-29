"""Installed modules: their manifests and contracts, read before any of their code runs.

Official modules are the folders under ``modules/``; installed ones are folders under the user's modules
directory. Both are the same kind of thing and run the same way. A module's manifest (``talyx.module.json``) is
small and hand-written; its contract (``public/contract.json``) is generated from its code.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import shutil
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import yaml
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import read_dictionary, t

from .files import write_json

log = logging.getLogger("talyx.catalog")
MANIFEST = "talyx.module.json"
MANIFEST_VERSION = 5
MANIFEST_SCHEMA = Path(__file__).resolve().parents[1] / "contracts" / "manifest_v5.schema.json"
PREVIEW_FIELDS = ("preview", "previewLight")
MAX_PREVIEW_BYTES = 4 * 1024 * 1024


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _is_supported_bitmap_header(header: bytes) -> bool:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if header.startswith(b"\xff\xd8\xff"):
        return True
    return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"


def validate_preview_file(
    directory: Path,
    declared: str,
    field: str,
    module_id: str,
    *,
    warn: bool = True,
) -> Path | None:
    """Validate an optional module preview bitmap; warn and return ``None`` on any problem without blocking load."""
    def _reject(msg: str, *args: object) -> None:
        if warn:
            log.warning(msg, *args)

    rel = Path(declared)
    if not declared or "\\" in declared or rel.is_absolute() or ".." in rel.parts:
        _reject("%s: ignoring invalid %s (%s): path must stay inside the module", module_id, field, declared)
        return None
    cur = directory
    for part in rel.parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            _reject("%s: ignoring %s (%s): symbolic links are not allowed", module_id, field, declared)
            return None
    root = directory.resolve()
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        _reject("%s: ignoring %s (%s): resolved path escapes module directory", module_id, field, declared)
        return None
    if not resolved.is_file():
        _reject("%s: ignoring missing %s (%s)", module_id, field, declared)
        return None
    try:
        size = resolved.stat().st_size
        if size > MAX_PREVIEW_BYTES:
            _reject("%s: ignoring %s (%s): file exceeds %d bytes", module_id, field, declared, MAX_PREVIEW_BYTES)
            return None
        with resolved.open("rb") as stream:
            header = stream.read(16)
    except OSError as exc:
        _reject("%s: ignoring unreadable %s (%s): %s", module_id, field, declared, exc)
        return None
    if not _is_supported_bitmap_header(header):
        _reject("%s: ignoring %s (%s): unsupported or invalid bitmap header", module_id, field, declared)
        return None
    return resolved


@dataclass
class Installed:
    id: str
    directory: Path
    manifest: dict
    contract: dict
    source: str                     # "official" or "installed"
    digest: str
    enabled: bool = True
    python: str = sys.executable
    environment_problem: str | None = None
    guide: dict[str, str] | None = None
    docs: dict[str, dict[str, str]] = field(default_factory=dict)   # authoring docs by topic

    @property
    def package(self) -> str:
        """Import name of the module's package: its path under the platform (``modules.<id>``), or its folder's
        name for a module installed elsewhere."""
        platform = Path(__file__).resolve().parents[1]
        if self.directory.resolve().is_relative_to(platform):
            return ".".join(self.directory.resolve().relative_to(platform).parts)
        return self.directory.name

    @property
    def requires(self) -> dict:
        return self.manifest.get("requires", {})


def read_manifest(directory: Path) -> dict:
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("invalid_module", t("{name}: the manifest cannot be read ({exc})", name=directory.name, exc=exc)) from exc
    if not isinstance(manifest, dict):
        raise ContractError("invalid_module", t("{name}: the manifest must be an object", name=directory.name))
    if manifest.get("manifestVersion") != MANIFEST_VERSION:
        raise ContractError("invalid_module", t("{name}: manifest version {value} is not {MANIFEST_VERSION}", name=directory.name, value=manifest.get('manifestVersion'), MANIFEST_VERSION=MANIFEST_VERSION))
    errors = sorted(_manifest_schema().iter_errors(manifest), key=lambda error: list(error.path))
    if errors:
        raise ContractError("invalid_module", f"{directory.name}: the manifest is not valid: " + "; ".join(
            f"{'.'.join(map(str, error.path)) or 'manifest'}: {error.message}" for error in errors[:5]))
    return manifest


def _markdown(directory: Path, declared: str, field: str) -> Path:
    path = (directory / declared).resolve()
    if Path(declared).is_absolute() or not path.is_relative_to(directory.resolve()) or path.suffix.lower() != ".md":
        raise ContractError("invalid_module", t("{name}: {field} must name a Markdown file inside the module", name=directory.name, field=field))
    return path


def read_guide(directory: Path, declared: str) -> dict[str, str]:
    path = _markdown(directory, declared, "ai.guide")
    try:
        text = path.read_text(encoding="utf-8")
        header, separator, body = text.removeprefix("---\n").partition("\n---\n")
        if not text.startswith("---\n") or not separator:
            raise ValueError("expected YAML frontmatter")
        metadata = yaml.safe_load(header)
        if not isinstance(metadata, dict) or not all(isinstance(metadata.get(key), str) and
                                                     metadata[key].strip() for key in ("name", "description")):
            raise ValueError("expected name and description in frontmatter")
        if len(body) > 2500:
            raise ValueError(f"guide body is {len(body)} characters; maximum is 2500")
        return {"name": metadata["name"], "description": metadata["description"], "text": body}
    except (ValueError, OSError, yaml.YAMLError) as exc:
        raise ContractError("invalid_module", t("{name}: cannot read ai.guide {declared}: {exc}", name=directory.name, declared=declared, exc=exc)) from exc


def read_docs(directory: Path, declared: list[dict]) -> dict[str, dict[str, str]]:
    """The module's authoring docs by topic: ``{title, text}``. They are read whole and served a page at a time."""
    docs = {}
    for entry in declared:
        if entry["topic"] in docs:
            raise ContractError("invalid_module", t("{name}: ai.docs names the topic {topic} twice", name=directory.name, topic=entry['topic']))
        path = _markdown(directory, entry["file"], "ai.docs")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            raise ContractError("invalid_module", t("{name}: cannot read ai.docs {file}: {exc}", name=directory.name, file=entry['file'], exc=exc)) from exc
        docs[entry["topic"]] = {"title": entry["title"], "text": text}
    return docs


def locale_files(directory: Path, manifest: dict) -> dict[str, Path]:
    """The module's dictionaries by language, each checked to be one (a module with a broken dictionary does not load:
    its frontend and backend would show English where it says otherwise)."""
    files = {}
    for language, declared in manifest.get("locales", {}).items():
        path = (directory / declared).resolve()
        if Path(declared).is_absolute() or not path.is_relative_to(directory.resolve()):
            raise ContractError("invalid_module", t("{name}: locales.{language} must name a file inside the module", name=directory.name, language=language))
        try:
            read_dictionary(path)
        except (OSError, ValueError) as exc:
            raise ContractError("invalid_module", t("{name}: cannot read locales.{language} {declared}: {exc}", name=directory.name, language=language, declared=declared, exc=exc)) from exc
        files[language] = path
    return files


@functools.cache
def _manifest_schema():
    from jsonschema import Draft202012Validator
    return Draft202012Validator(json.loads(MANIFEST_SCHEMA.read_text(encoding="utf-8")))


def _digest(directory: Path, manifest: dict, contract: dict) -> str:
    """Changes with the declarations, the frontend entry's code and the dictionaries, so a window loads the frontend
    (and its words) again after a reload that changed them."""
    value = hashlib.sha256(json.dumps([manifest, contract], sort_keys=True).encode())
    frontend = directory / manifest["entries"]["frontend"] if "frontend" in manifest["entries"] else None
    if frontend is not None and frontend.is_file():
        value.update(frontend.read_bytes())
    for language in sorted(manifest.get("locales", {})):
        value.update((directory / manifest["locales"][language]).read_bytes())
    for preview_field in PREVIEW_FIELDS:
        declared = manifest.get(preview_field)
        if isinstance(declared, str) and declared:
            preview = directory / declared
            if preview.is_file():
                value.update(preview.read_bytes())
    return value.hexdigest()[:32]


def remove_code(directory: Path, name: str) -> None:
    """Delete an installed module's code folder; what cannot be deleted (a file another program holds) is said."""
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        raise ContractError("unavailable", t(
            "Some files of {name} could not be removed ({exc}). Close the programs using its folder {folder}, then "
            "uninstall it again.", name=name, exc=exc, folder=directory)) from exc


@dataclass
class UnreadableModule:
    directory: Path
    source: str
    name: str
    problem: str

    @property
    def key(self):
        # A folder remains identifiable even if its manifest cannot be read, or repeats another module's id.
        return f"{self.source}:{self.directory.name}"

    def state(self):
        return {"id": self.key, "name": self.name, "source": self.source, "problem": self.problem, "state": "failed",
                "enabled": True, "description": "", "version": "", "pid": None}


class Catalog:
    def __init__(self, official_root: Path, installed_root: Path, state_path: Path, environments_root: Path):
        self.official_root, self.installed_root = official_root, installed_root
        self.state_path, self.environments_root = state_path, environments_root
        self.modules: dict[str, Installed] = {}
        self.skipped: dict[str, UnreadableModule] = {}
        raw_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        self.disabled: set[str] = set(raw_state.get("disabled", []))
        self.third_party_warning_accepted: bool = bool(raw_state.get("thirdPartyWarningAccepted", False))

    def recover_incomplete_operations(self) -> None:
        """Clean leftover staging folders and restore interrupted upgrades before module discovery."""
        from .module_packages import rename_with_retry, rmtree_with_retry

        if not self.installed_root.exists():
            return
        for entry in sorted(self.installed_root.iterdir()):
            name = entry.name
            if name.startswith((".stage-", ".install-", ".copy-")):
                if entry.is_dir():
                    rmtree_with_retry(entry, ignore_errors=True)
                else:
                    with contextlib.suppress(OSError):
                        entry.unlink(missing_ok=True)
            elif name.startswith(".download-") and entry.is_file():
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)
        for entry in sorted(self.installed_root.iterdir()):
            if not entry.is_dir() or not entry.name.startswith(".backup-"):
                continue
            rest = entry.name.removeprefix(".backup-")
            module_id = rest.rsplit("-", 1)[0]
            if not module_id:
                continue
            target = self.installed_root / module_id
            if not target.exists():
                try:
                    rename_with_retry(entry, target)
                    log.info("Recovered interrupted upgrade for module %s from %s", module_id, entry.name)
                except OSError as exc:
                    log.warning("Could not restore backup %s for %s: %s", entry, module_id, exc)
            else:
                rmtree_with_retry(entry, ignore_errors=True)

    def discover(self) -> None:
        self.modules.clear()
        self.skipped.clear()
        cleared_official_disabled = False
        for source, root in (("official", self.official_root), ("installed", self.installed_root)):
            if not root.exists():
                continue
            for directory in sorted(
                path for path in root.iterdir()
                if path.is_dir() and not path.name.startswith(".") and (path / MANIFEST).exists()
            ):
                manifest = None
                try:
                    manifest = read_manifest(directory)
                    item = self.load(directory, source, manifest=manifest)
                    self.register(item)
                    if source == "official" and item.id in self.disabled:
                        self.disabled.discard(item.id)
                        cleared_official_disabled = True
                except ContractError as exc:
                    failed = UnreadableModule(directory, source, manifest["name"] if manifest else directory.name,
                                              exc.message)
                    self.skipped[failed.key] = failed
        if cleared_official_disabled:
            self.save_state()

    def register(self, item: Installed) -> None:
        if item.id in self.modules:
            raise ContractError("conflict", t("{id} is already installed", id=item.id))
        self.modules[item.id] = item
        self.skipped.pop(f"{item.source}:{item.directory.name}", None)

    def load(self, directory: Path, source: str, *, manifest: dict | None = None) -> Installed:
        if manifest is None:
            manifest = read_manifest(directory)
        manifest = dict(manifest)
        for preview_field in PREVIEW_FIELDS:
            declared_preview = manifest.get(preview_field)
            if isinstance(declared_preview, str):
                if validate_preview_file(directory, declared_preview, preview_field, manifest["id"]) is None:
                    manifest[preview_field] = None
        if source == "installed" and not manifest.get("entries", {}).get("backend"):
            raise ContractError(
                "invalid_module",
                t("{id}: external modules must declare entries.backend (frontend-only modules are not supported yet)",
                  id=manifest["id"]),
            )
        try:
            contract = json.loads((directory / "public" / "contract.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ContractError("invalid_module", t("{id}: the contract cannot be read ({exc})", id=manifest['id'], exc=exc)) from exc
        if not isinstance(contract, dict):
            raise ContractError("invalid_module", t("{name}: the contract must be an object", name=directory.name))
        if contract.get("module") != manifest["id"]:
            raise ContractError("invalid_module", t("{id}: the contract belongs to {value}", id=manifest['id'], value=contract.get('module')))
        locale_files(directory, manifest)
        # An installed entry can import arbitrary relative files, including ones outside its own folder.
        # Give the whole asset tree fresh URLs on each load without crawling the user's project.
        digest = uuid4().hex if source == "installed" else _digest(directory, manifest, contract)
        item = Installed(manifest["id"], directory, manifest, contract, source, digest,
                         enabled=True if source == "official" else manifest["id"] not in self.disabled)
        if item.enabled and "ai" in manifest:
            item.guide = read_guide(directory, manifest["ai"]["guide"])
            item.docs = read_docs(directory, manifest["ai"].get("docs", []))
        if manifest.get("python", {}).get("requirements"):
            item.python = str(self.environment_python(item))
        return item

    def environment_folder(self, module_id: str, requirements: list[str] | None = None) -> Path:
        from .module_packages import requirements_hash

        if requirements:
            return self.environments_root / f"{module_id}-{requirements_hash(requirements)}"
        return self.environments_root / module_id

    def environment_python(self, item: Installed) -> Path:
        requirements = item.manifest.get("python", {}).get("requirements") or []
        folder = self.environment_folder(item.id, requirements if requirements else None)
        return folder / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

    def cleanup_old_environments(self, module_id: str, *, keep: Path | None = None) -> None:
        from .module_packages import rmtree_with_retry

        if not self.environments_root.is_dir():
            return
        keep_resolved = keep.resolve() if keep is not None else None
        for entry in sorted(self.environments_root.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name != module_id and not entry.name.startswith(f"{module_id}-"):
                continue
            if keep_resolved is not None and entry.resolve() == keep_resolved:
                continue
            rmtree_with_retry(entry, ignore_errors=True)

    def accept_third_party_warning(self) -> None:
        self.third_party_warning_accepted = True
        self.save_state()

    def save_state(self) -> None:
        write_json(
            self.state_path,
            {
                "disabled": sorted(self.disabled),
                "thirdPartyWarningAccepted": self.third_party_warning_accepted,
            },
        )

    def get(self, module_id: str) -> Installed:
        try:
            return self.modules[module_id]
        except KeyError:
            raise ContractError("not_found", t("No module {module_id} is installed", module_id=module_id)) from None

    def dependents(self, module_id: str) -> list[str]:
        """Enabled modules that cannot work without ``module_id``."""
        return sorted(other.id for other in self.modules.values() if other.enabled and other.id != module_id
                      and module_id in other.requires and not other.requires[module_id].get("optional"))

    def check_dependencies(self, module_id: str, requires: dict, *, require_enabled: bool = True) -> None:
        """Verify required dependencies exist/are enabled and no dependency cycle is introduced."""
        if require_enabled:
            missing = [
                name for name, spec in requires.items()
                if not spec.get("optional") and not (name in self.modules and self.modules[name].enabled)
            ]
            if missing:
                raise ContractError("unavailable", t("{module_id} requires {value}", module_id=module_id, value=", ".join(missing)))
        # Detect any cycle reachable from module_id using the proposed requires map.
        graph = {mid: set(item.requires) for mid, item in self.modules.items()}
        graph[module_id] = set(requires)
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str) -> None:
            if node in visited:
                return
            visiting.add(node)
            for dep in sorted(graph.get(node, ())):
                if dep == node or dep in visiting:
                    raise ContractError("conflict", t("{module_id} has a circular dependency on {dep}", module_id=module_id, dep=dep))
                if dep in graph:
                    dfs(dep)
            visiting.discard(node)
            visited.add(node)

        dfs(module_id)

    def implementations(self, point: str) -> list[dict]:
        """``{moduleId, id, descriptor}`` of every enabled module's implementation of ``point``."""
        return [{"moduleId": item.id, "id": entry["id"], "descriptor": entry["descriptor"]}
                for item in self.modules.values() if item.enabled
                for entry in item.manifest.get("provides", {}).get(point, [])]

    # ── installing ───────────────────────────────────────────────────────

    def install(self, source: Path) -> Installed:
        """Install a module from a folder or a zip file into the user's modules directory. A module folder already
        there (one written in place) is installed where it is."""
        if source.is_dir() and source.resolve().parent == self.installed_root.resolve():
            item = self.load(source, "installed")
            if item.id in self.modules:
                raise ContractError("conflict", t("{id} is already installed; uninstall it first", id=item.id))
            if item.id != source.name:
                raise ContractError("invalid_module", t("The folder of module {id} must be named {id}", id=item.id))
            self.check_dependencies(item.id, item.requires, require_enabled=item.enabled)
            self.register(item)
            return item
        staging = self.installed_root / f".install-{uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            if source.is_dir():
                shutil.copytree(source, staging, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("__pycache__", "node_modules", ".git"))
            elif zipfile.is_zipfile(source):
                from .module_packages import extract_safe_zip
                extract_safe_zip(source, staging)
            else:
                raise ContractError("invalid_input", t("{source} is neither a folder nor a zip file", source=source))
            roots = [path for path in staging.iterdir() if (path / MANIFEST).exists()]
            root = staging if (staging / MANIFEST).exists() else roots[0] if len(roots) == 1 else None
            if root is None:
                raise ContractError("invalid_module", t("The package has no talyx.module.json"))
            item = self.load(root, "installed")
            if item.id in self.modules:
                raise ContractError("conflict", t("{id} is already installed; uninstall it first", id=item.id))
            self.check_dependencies(item.id, item.requires, require_enabled=item.enabled)
            target = self.installed_root / item.id
            skipped_key = f"installed:{target.name}"
            if target.exists() and skipped_key in self.skipped:
                remove_code(target, self.skipped[skipped_key].name)
                self.skipped.pop(skipped_key, None)
            elif target.exists():
                raise ContractError("conflict", t("{id} is already installed; uninstall it first", id=item.id))
            root.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        item.directory = target
        self.register(item)
        return item

    def uninstall(self, module_id: str) -> None:
        """Remove the module's code folder (its data folder stays: installed again, it finds its data). It stays
        installed until its folder is gone, so a folder another program holds can be uninstalled again by its id."""
        item = self.get(module_id)
        remove_code(item.directory, item.manifest["name"])
        del self.modules[module_id]
        self.cleanup_old_environments(module_id, keep=None)
        self.disabled.discard(module_id)
        self.save_state()
