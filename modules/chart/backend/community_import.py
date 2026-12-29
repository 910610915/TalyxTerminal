"""Chart Community Discover indicator conflict check and safe import (no smoke execution)."""

from __future__ import annotations

import ast
import asyncio
import ntpath
import re
import shutil
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.atomic import write_text_atomic
from talyx_sdk.i18n import t

from .actions import _check_unsaved_indicator_documents

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SAFE_REL_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
ALLOWED_EXTENSIONS = frozenset({".py", ".txt", ".md"})


def _validate_slug(raw: str) -> str:
    slug = raw.strip().lower().replace("-", "_")
    if not slug or not SLUG_RE.match(slug) or ntpath.isreserved(slug) or ntpath.isreserved(f"{slug}.py"):
        raise ContractError("invalid_input", t("Invalid indicator slug {slug}.", slug=raw))
    return slug


def _validate_files(files: dict[str, str], payload: dict[str, Any]) -> tuple[bool, dict[str, str]]:
    """Validate indicator files (safe paths, allowed extensions, UTF-8 + ast.parse on .py, zero smoke()).

    Returns ``(is_folder, validated_files)``.
    """
    if not isinstance(files, dict) or not files:
        raise ContractError("invalid_input", t("Community indicator package contains no files."))

    validated: dict[str, str] = {}
    for rel_path, content in files.items():
        if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or rel_path.startswith("/") or rel_path.endswith("/"):
            raise ContractError("invalid_input", t("Indicator file path is invalid: {path}", path=str(rel_path)))
        parts = rel_path.split("/")
        for part in parts:
            if (
                not part
                or part in (".", "..")
                or not SAFE_REL_PART_RE.match(part)
                or ntpath.isreserved(part)
                or ntpath.isreserved(Path(part).stem)
            ):
                raise ContractError("invalid_input", t("Use a file or folder name valid on Windows"))
        suffix = Path(parts[-1]).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise ContractError(
                "invalid_input",
                t("Unsupported indicator file type {ext}; only .py, .txt, and .md are allowed.", ext=suffix or "(none)"),
            )
        if not isinstance(content, str) or "\x00" in content:
            raise ContractError("invalid_input", t("Indicator file {path} must be valid UTF-8 text.", path=rel_path))
        try:
            content.encode("utf-8").decode("utf-8")
        except UnicodeError as exc:
            raise ContractError("invalid_input", t("Indicator file {path} must be valid UTF-8 text.", path=rel_path)) from exc
        if suffix == ".py":
            try:
                ast.parse(content, filename=rel_path)
            except SyntaxError as exc:
                raise ContractError(
                    "invalid_input",
                    t(
                        "Indicator script {path} has a syntax error on line {line}: {msg}",
                        path=rel_path,
                        line=exc.lineno or 1,
                        msg=exc.msg or str(exc),
                    ),
                ) from exc
        validated[rel_path] = content

    is_folder = (
        payload.get("layout") == "folder"
        or len(validated) > 1
        or any("/" in path for path in validated)
    )
    if is_folder:
        if "main.py" not in validated:
            raise ContractError("invalid_input", t("Multi-file indicator package must contain main.py."))
    else:
        only_path = next(iter(validated))
        if Path(only_path).suffix.lower() != ".py":
            raise ContractError("invalid_input", t("Single-file indicator package must contain a .py file."))
    return is_folder, validated


def _resolve_slug(item_id: str, payload: dict[str, Any]) -> str:
    raw_slug = payload.get("slug")
    if isinstance(raw_slug, str) and raw_slug.strip():
        return _validate_slug(raw_slug)
    return _validate_slug(item_id)


def _colliding_paths(user_dir: Path, slug: str) -> list[Path]:
    found: list[Path] = []
    single = user_dir / f"{slug}.py"
    folder = user_dir / slug
    if single.exists() or single.is_symlink():
        found.append(single)
    if folder.exists() or folder.is_symlink():
        found.append(folder)
    return found


def _next_copy_slug(user_dir: Path, base_slug: str) -> str:
    index = 2
    while True:
        candidate = f"{base_slug}_{index}"
        if not _colliding_paths(user_dir, candidate):
            return candidate
        index += 1


async def _has_unsaved_edits(ctx, paths: list[Path]) -> bool:
    for path in paths:
        try:
            await _check_unsaved_indicator_documents(ctx, path)
        except ContractError as exc:
            if exc.code == "conflict":
                return True
            raise
    return False


async def check_community_conflict(app, value: dict[str, Any]) -> dict[str, Any]:
    if value.get("category") != "indicator":
        raise ContractError("invalid_input", t("Unsupported chart community category: {category}", category=value.get("category")))
    payload = value.get("payload") if isinstance(value.get("payload"), dict) else {}
    _validate_files(value.get("files") or {}, payload)
    slug = _resolve_slug(str(value.get("itemId") or ""), payload)
    user_dir = app.catalog.user_dir
    collisions = _colliding_paths(user_dir, slug)
    if not collisions:
        return {"hasConflict": False, "existingName": None, "hasUnsavedEdits": False, "message": None}
    existing_name = collisions[0].name
    unsaved = await _has_unsaved_edits(app.ctx, collisions)
    msg = (
        t("{name} already exists and has unsaved edits in an editor.", name=existing_name)
        if unsaved
        else t("An indicator named {name} already exists in My indicators.", name=existing_name)
    )
    return {
        "hasConflict": True,
        "existingName": existing_name,
        "hasUnsavedEdits": unsaved,
        "message": msg,
    }


async def import_community(app, value: dict[str, Any]) -> dict[str, Any]:
    if value.get("category") != "indicator":
        raise ContractError("invalid_input", t("Unsupported chart community category: {category}", category=value.get("category")))
    payload = value.get("payload") if isinstance(value.get("payload"), dict) else {}
    is_folder, validated_files = _validate_files(value.get("files") or {}, payload)
    base_slug = _resolve_slug(str(value.get("itemId") or ""), payload)
    resolution = value.get("conflictResolution") or "ask"
    if resolution not in ("ask", "overwrite", "copy"):
        raise ContractError("invalid_input", t("Invalid conflictResolution: {value}", value=resolution))

    user_dir = app.catalog.user_dir
    user_dir.mkdir(parents=True, exist_ok=True)
    root = user_dir.resolve()
    collisions = _colliding_paths(user_dir, base_slug)

    target_slug = base_slug
    if collisions:
        existing_name = collisions[0].name
        unsaved = await _has_unsaved_edits(app.ctx, collisions)
        if resolution == "ask":
            msg = (
                t("{name} already exists and has unsaved edits in an editor.", name=existing_name)
                if unsaved
                else t("An indicator named {name} already exists in My indicators.", name=existing_name)
            )
            return {
                "status": "conflict",
                "conflict": {
                    "existingName": existing_name,
                    "hasUnsavedEdits": unsaved,
                    "message": msg,
                },
                "importedName": None,
                "openTarget": None,
                "missingPackages": [],
                "notice": None,
            }
        if resolution == "overwrite":
            if unsaved:
                raise ContractError(
                    "conflict",
                    t("{name} has unsaved edits in an editor; save or discard them first", name=existing_name),
                )
            for old in collisions:
                is_junction = getattr(old, "is_junction", None)
                if old.is_symlink() or (is_junction and is_junction()):
                    raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
                resolved_old = old.resolve()
                if not resolved_old.is_relative_to(root):
                    raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
                await asyncio.to_thread(shutil.rmtree if resolved_old.is_dir() else Path.unlink, resolved_old)
        else:  # copy
            target_slug = _next_copy_slug(user_dir, base_slug)

    if is_folder:
        target_dir = (user_dir / target_slug).resolve()
        if not target_dir.is_relative_to(root):
            raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))

        def _write_folder() -> None:
            target_dir.mkdir(parents=True, exist_ok=True)
            for rel_path, content in validated_files.items():
                dest = (target_dir / rel_path).resolve()
                if not dest.is_relative_to(target_dir):
                    raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                write_text_atomic(dest, content, encoding="utf-8")

        await asyncio.to_thread(_write_folder)
        indicator_id = target_slug
    else:
        only_content = next(iter(validated_files.values()))
        target_file = (user_dir / f"{target_slug}.py").resolve()
        if not target_file.is_relative_to(root):
            raise ContractError("invalid_input", t("Choose an indicator file inside the indicators folder"))
        await asyncio.to_thread(write_text_atomic, target_file, only_content, encoding="utf-8")
        indicator_id = f"{target_slug}.py"

    # Confirm the written indicator matches Catalog.refs()'s exact identifier.
    ref_ids = {ref["id"] for ref in app.catalog.refs() if ref["source"] == "user"}
    if indicator_id not in ref_ids:
        raise ContractError("invalid_input", t("Imported indicator {id} could not be indexed.", id=indicator_id))

    app.notify_indicators_changed()
    return {
        "status": "imported",
        "conflict": None,
        "importedName": indicator_id,
        "openTarget": {
            "module": "chart",
            "panelType": "main",
            "objectId": f"indicator:user:{indicator_id}",
        },
        "missingPackages": [],
        "notice": None,
    }
