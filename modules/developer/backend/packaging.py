"""Pure-backend TALYX module packaging: pre-flight validation, Host-delegated contract generation, and clean ZIP export."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.atomic import replace_atomic
from talyx_sdk.i18n import t

MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
BUILD_ARTIFACT_DIR_NAMES = frozenset({"dist", "build"})
ALWAYS_EXCLUDED_DIR_NAMES = frozenset({
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".vscode",
    ".idea",
    "node_modules",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".egg-info",
})
EXCLUDED_DIR_NAMES = ALWAYS_EXCLUDED_DIR_NAMES | BUILD_ARTIFACT_DIR_NAMES
EXCLUDED_FILE_NAMES = frozenset({".DS_Store", "Thumbs.db"})
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo", ".tmp"})


def _backend_entry_exists(root: Path, dotted: str) -> bool:
    parts = [part for part in dotted.split(".") if part]
    if not parts:
        return False
    base = root.joinpath(*parts)
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _validate_manifest_and_files(root: Path) -> tuple[dict, list[str]]:
    manifest_path = root / "talyx.module.json"
    if not manifest_path.is_file():
        raise ContractError("invalid_module", t("This project is not a TALYX module (missing talyx.module.json)."))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("invalid_module", t("talyx.module.json could not be parsed: {error}", error=str(exc))) from exc
    if not isinstance(manifest, dict):
        raise ContractError("invalid_module", t("talyx.module.json must be a JSON object."))
    if manifest.get("manifestVersion") != 5:
        raise ContractError("invalid_module", t("Only manifestVersion 5 modules can be packaged."))
    module_id = manifest.get("id")
    if not isinstance(module_id, str) or not MODULE_ID_RE.fullmatch(module_id):
        raise ContractError("invalid_module", t("talyx.module.json requires a valid lowercase module id."))
    version = manifest.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ContractError("invalid_module", t("talyx.module.json requires a version string."))
    entries = manifest.get("entries")
    if not isinstance(entries, dict) or not isinstance(entries.get("backend"), str) or not entries["backend"].strip():
        raise ContractError(
            "invalid_module",
            t("External modules must declare entries.backend (frontend-only modules are not supported yet)."),
        )
    if not _backend_entry_exists(root, entries["backend"].strip()):
        raise ContractError(
            "invalid_module",
            t("Backend entry file for {entry} was not found in the project.", entry=entries["backend"]),
        )
    frontend = entries.get("frontend")
    if isinstance(frontend, str) and frontend.strip():
        fe_path = (root / frontend.strip()).resolve()
        if not fe_path.is_relative_to(root) or not fe_path.is_file():
            raise ContractError("invalid_module", t("Frontend entry file {entry} was not found.", entry=frontend))
    locales = manifest.get("locales")
    if isinstance(locales, dict):
        for lang, rel in locales.items():
            if not isinstance(rel, str):
                continue
            loc_path = (root / rel).resolve()
            if not loc_path.is_relative_to(root) or not loc_path.is_file():
                raise ContractError("invalid_module", t("Locale file {path} for {lang} was not found.", path=rel, lang=lang))
            try:
                json.loads(loc_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ContractError("invalid_module", t("Locale file {path} is not valid JSON.", path=rel)) from exc
    ai = manifest.get("ai")
    if isinstance(ai, dict):
        guide = ai.get("guide")
        if isinstance(guide, str) and guide.strip():
            guide_path = (root / guide).resolve()
            if not guide_path.is_relative_to(root) or not guide_path.is_file():
                raise ContractError("invalid_module", t("AI guide file {path} was not found.", path=guide))
        for doc in ai.get("docs") or ():
            if isinstance(doc, dict) and isinstance(doc.get("file"), str):
                doc_path = (root / doc["file"]).resolve()
                if not doc_path.is_relative_to(root) or not doc_path.is_file():
                    raise ContractError("invalid_module", t("AI doc file {path} was not found.", path=doc["file"]))

    warnings: list[str] = []
    if not manifest.get("author"):
        warnings.append(t("Manifest has no author field; consider adding author before sharing."))
    if not manifest.get("repository"):
        warnings.append(t("Manifest has no repository URL; GitHub update checks require repository."))
    return manifest, warnings


def _resolve_output_path(root: Path, module_id: str, version: str, output_path: str | None) -> Path:
    safe_version = re.sub(r"[^0-9A-Za-z._+-]+", "_", version.strip()) or "0.0.0"
    default_name = f"{module_id}-{safe_version}.zip"
    if output_path is None:
        return (root / "dist" / default_name).resolve()
    raw = output_path.strip()
    if not raw:
        raise ContractError("invalid_input", t("Choose a valid output path for the ZIP package."))
    candidate = Path(raw).expanduser()
    target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    if target.exists() and target.is_dir():
        return (target / default_name).resolve()
    if target.suffix.lower() != ".zip":
        target = target.with_suffix(".zip")
    return target


def _manifest_referenced_paths(root: Path, manifest: dict) -> list[Path]:
    refs: list[Path] = []
    entries = manifest.get("entries")
    if isinstance(entries, dict):
        frontend = entries.get("frontend")
        if isinstance(frontend, str) and frontend.strip():
            refs.append((root / frontend.strip()).resolve())
        backend = entries.get("backend")
        if isinstance(backend, str) and backend.strip():
            parts = [part for part in backend.strip().split(".") if part]
            if parts:
                base = root.joinpath(*parts)
                if base.with_suffix(".py").is_file():
                    refs.append(base.with_suffix(".py").resolve())
                elif (base / "__init__.py").is_file():
                    refs.append((base / "__init__.py").resolve())
    locales = manifest.get("locales")
    if isinstance(locales, dict):
        for rel in locales.values():
            if isinstance(rel, str) and rel.strip():
                refs.append((root / rel.strip()).resolve())
    ai = manifest.get("ai")
    if isinstance(ai, dict):
        guide = ai.get("guide")
        if isinstance(guide, str) and guide.strip():
            refs.append((root / guide.strip()).resolve())
        for doc in ai.get("docs") or ():
            if isinstance(doc, dict) and isinstance(doc.get("file"), str) and doc["file"].strip():
                refs.append((root / doc["file"].strip()).resolve())
    return refs


def _preserved_build_dirs(root: Path, manifest: dict) -> set[str]:
    """Normalized paths of any ``dist``/``build`` directories referenced by manifest entries/assets."""
    preserved: set[str] = set()
    resolved_root = root.resolve()
    for target in _manifest_referenced_paths(resolved_root, manifest):
        if not target.is_relative_to(resolved_root):
            continue
        cur = target.parent
        while cur != resolved_root and cur.is_relative_to(resolved_root):
            if cur.name in BUILD_ARTIFACT_DIR_NAMES:
                preserved.add(os.path.normcase(str(cur)))
            cur = cur.parent
    return preserved


def _should_skip_dir(sub: Path, preserved_build_dirs: set[str]) -> bool:
    name = sub.name
    if (
        name in ALWAYS_EXCLUDED_DIR_NAMES
        or name.endswith(".egg-info")
        or name.startswith((".stage-", ".backup-", ".new-", ".install-"))
    ):
        return True
    if name in BUILD_ARTIFACT_DIR_NAMES:
        return os.path.normcase(str(sub.resolve())) not in preserved_build_dirs
    return False


def _should_skip_file(path: Path) -> bool:
    name = path.name
    if name in EXCLUDED_FILE_NAMES:
        return True
    if path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def _write_archive(
    root: Path,
    module_id: str,
    out_path: Path,
    warnings: list[str],
    preserved_build_dirs: set[str] | None = None,
    manifest_ref_norms: set[str] | None = None,
) -> tuple[int, int, str]:
    preserved = preserved_build_dirs or set()
    ref_norms = manifest_ref_norms or set()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / f".pkg-{uuid4().hex}.tmp"
    out_norm = os.path.normcase(str(out_path))
    tmp_norm = os.path.normcase(str(tmp_path))
    files_count = 0
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                current = Path(dirpath)
                in_build_dir = any(part in BUILD_ARTIFACT_DIR_NAMES for part in current.relative_to(root).parts)
                kept_dirs = []
                for dname in sorted(dirnames):
                    sub = current / dname
                    if sub.is_symlink():
                        warnings.append(t("Skipped symlink directory {path}.", path=sub.relative_to(root).as_posix()))
                        continue
                    if _should_skip_dir(sub, preserved):
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    fpath = current / fname
                    if fpath.is_symlink():
                        warnings.append(t("Skipped symlink file {path}.", path=fpath.relative_to(root).as_posix()))
                        continue
                    if _should_skip_file(fpath):
                        continue
                    norm_f = os.path.normcase(str(fpath.resolve()))
                    if norm_f in (out_norm, tmp_norm):
                        continue
                    if in_build_dir and fpath.suffix.lower() == ".zip" and norm_f not in ref_norms:
                        continue
                    rel_posix = fpath.relative_to(root).as_posix()
                    arcname = f"{module_id}/{rel_posix}"
                    zf.write(fpath, arcname)
                    files_count += 1
        replace_atomic(tmp_path, out_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    hasher = hashlib.sha256()
    size = 0
    with out_path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            size += len(chunk)
    return files_count, size, hasher.hexdigest()


async def package_module_dir(
    root: Path,
    *,
    output_path: str | None,
    generate_contract_fn: Callable[[Path], Awaitable[object]],
) -> dict:
    """Validate a module folder, build its contract via Host, and pack a clean ``<moduleId>/...`` ZIP."""
    resolved = root.resolve()
    manifest, warnings = await asyncio.to_thread(_validate_manifest_and_files, resolved)
    await generate_contract_fn(resolved)
    if not (resolved / "public" / "contract.json").is_file():
        raise ContractError("invalid_module", t("Host contract generation did not produce public/contract.json."))
    module_id = manifest["id"]
    version = manifest["version"].strip()
    name = str(manifest.get("name") or module_id)
    out_path = _resolve_output_path(resolved, module_id, version, output_path)
    preserved_build_dirs = _preserved_build_dirs(resolved, manifest)
    manifest_ref_norms = {os.path.normcase(str(p)) for p in _manifest_referenced_paths(resolved, manifest)}
    files_count, size, digest = await asyncio.to_thread(
        _write_archive, resolved, module_id, out_path, warnings, preserved_build_dirs, manifest_ref_norms
    )
    return {
        "moduleId": module_id,
        "name": name,
        "version": version,
        "file": {
            "path": str(out_path),
            "bytes": size,
            "sha256": digest,
        },
        "filesCount": files_count,
        "warnings": warnings,
    }
