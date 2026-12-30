"""ZIP archive creation, SHA-256 verification, path safety checks, and workspace light-file matching."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.migration import SKIP_DIR_NAMES, is_symlink_or_junction

from ..zip_safety import scan_zip_entries, validate_zip_member_path

PROFILE_NAME = "talyx-profile.json"
SCHEMA_VERSION = 1
MAX_BASE_ARCHIVE_BYTES = 200 * 1024 * 1024          # 200 MiB without optional heavy extras
MAX_FULL_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024     # 2 GiB with optional heavy extras
MAX_ARCHIVE_FILES = 50_000
MAX_PROFILE_JSON_BYTES = 16 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def is_secret_vault_filename(name: str) -> bool:
    """True for local encrypted secret vault files and atomic-write temp sidecars (never exported or overwritten)."""
    lower = name.lower()
    return lower == "secrets.enc" or lower.startswith("secrets.enc.") or lower.startswith(".secrets.enc")


def is_secret_vault_relpath(rel_posix: str) -> bool:
    """True when a normalized archive relative path points to ``platform/secrets.enc`` or any sidecar."""
    parts = [p for p in rel_posix.strip("/").split("/") if p]
    return len(parts) >= 2 and parts[0].lower() == "platform" and is_secret_vault_filename(parts[-1])


def parse_format_version(raw: Any, label: str) -> int:
    """Strictly parse a positive integer data-format version (rejecting booleans, floats, and strings)."""
    if type(raw) is not int or raw < 1:
        raise ContractError(
            "invalid_input",
            t("The archive contains an invalid format version for {label}.", label=label),
        )
    return raw


def matches_workspace_light_path(rel_posix: str, patterns: list[str] | tuple[str, ...]) -> bool:
    """True when ``rel_posix`` inside a workspace folder matches any module-declared lightweight rule pattern."""
    clean = rel_posix.strip("/")
    if not clean or not patterns:
        return False
    posix_path = PurePosixPath(clean)
    for raw in patterns:
        pat = raw.strip("/")
        if not pat:
            continue
        if any(ch in pat for ch in "*?["):
            if posix_path.full_match(pat):
                return True
        elif clean == pat or clean.startswith(pat + "/"):
            return True
    return False


def validate_archive_member_path(member: str, destination: Path) -> tuple[str, Path]:
    """Validate a ZIP member path against traversal, absolute paths, drive letters, ADS, and Windows reserved names."""
    return validate_zip_member_path(member, destination, error_code="invalid_input")


def build_archive_zip(
    staging_root: Path,
    profile: dict[str, Any],
    output_path: Path,
) -> tuple[int, int]:
    """Package ``staging_root`` and ``profile`` into an atomic ZIP archive with full SHA-256 manifest.

    Returns ``(archive_bytes, file_count)``.
    """
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ContractError("unavailable", t("Could not write configuration archive ({exc}).", exc=exc)) from exc
    tmp_path = output_path.parent / f".{output_path.name}.tmp-{uuid4().hex}"
    files_manifest: dict[str, str] = {}
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for dirpath, dirnames, filenames in os.walk(staging_root, topdown=True, followlinks=False):
                current = Path(dirpath)
                dirnames[:] = sorted(
                    name for name in dirnames
                    if name not in SKIP_DIR_NAMES and not is_symlink_or_junction(current / name)
                )
                for filename in sorted(filenames):
                    item = current / filename
                    if is_symlink_or_junction(item) or not item.is_file():
                        continue
                    rel = item.relative_to(staging_root).as_posix()
                    if rel == PROFILE_NAME or is_secret_vault_relpath(rel):
                        continue
                    hasher = hashlib.sha256()
                    info = zipfile.ZipInfo(rel)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    with item.open("rb") as src, archive.open(info, "w") as dst:
                        while chunk := src.read(65536):
                            hasher.update(chunk)
                            dst.write(chunk)
                    files_manifest[rel] = hasher.hexdigest()
            final_profile = {**profile, "schemaVersion": SCHEMA_VERSION, "files": files_manifest}
            profile_bytes = json.dumps(final_profile, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
            profile_info = zipfile.ZipInfo(PROFILE_NAME)
            profile_info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(profile_info, profile_bytes)
        os.replace(tmp_path, output_path)
        return output_path.stat().st_size, len(files_manifest)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise ContractError("unavailable", t("Could not write configuration archive ({exc}).", exc=exc)) from exc
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _archive_has_extras(profile: dict[str, Any]) -> bool:
    if profile.get("includedPlatformExtras"):
        return True
    modules = profile.get("modules")
    if isinstance(modules, dict):
        for entry in modules.values():
            if isinstance(entry, dict) and entry.get("includedExtras"):
                return True
    return False


def inspect_and_stage_zip(archive_path: Path, stage_dir: Path) -> tuple[dict[str, Any], int]:
    """Safely validate and unpack a configuration profile ZIP into ``stage_dir`` with full SHA-256 verification.

    Returns ``(profile_dict, total_extracted_bytes)``.
    """
    if not archive_path.is_file():
        raise ContractError("not_found", t("Configuration archive does not exist: {path}", path=str(archive_path)))
    try:
        zip_ctx = zipfile.ZipFile(archive_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ContractError("invalid_input", t("The file is not a valid ZIP archive ({exc}).", exc=exc)) from exc

    stage_dir.mkdir(parents=True, exist_ok=True)
    with zip_ctx as archive:
        validated = scan_zip_entries(archive, stage_dir, max_files=MAX_ARCHIVE_FILES, error_code="invalid_input")
        profile_info: zipfile.ZipInfo | None = next(
            (info for info, rel_posix, _ in validated if not info.is_dir() and rel_posix == PROFILE_NAME),
            None,
        )

        if profile_info is None:
            raise ContractError(
                "invalid_input",
                t("The archive is not a TALYX configuration package (missing {name}).", name=PROFILE_NAME),
            )
        if profile_info.file_size > MAX_PROFILE_JSON_BYTES:
            raise ContractError("invalid_input", t("The configuration manifest is too large."))
        try:
            with archive.open(profile_info, "r") as stream:
                raw_profile = stream.read(MAX_PROFILE_JSON_BYTES + 1)
            if len(raw_profile) > MAX_PROFILE_JSON_BYTES:
                raise ContractError("invalid_input", t("The configuration manifest is too large."))
            profile = json.loads(raw_profile.decode("utf-8"))
        except ContractError:
            raise
        except (OSError, UnicodeDecodeError, ValueError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
            raise ContractError(
                "invalid_input",
                t("The configuration manifest could not be read ({exc}).", exc=exc),
            ) from exc

        if not isinstance(profile, dict):
            raise ContractError("invalid_input", t("The configuration manifest must be a JSON object."))
        schema_ver = profile.get("schemaVersion")
        if type(schema_ver) is not int or schema_ver < 1:
            raise ContractError("invalid_input", t("The configuration manifest has an invalid schema version."))
        if schema_ver > SCHEMA_VERSION:
            raise ContractError(
                "data_too_new",
                t(
                    "This archive was exported by a newer TALYX (schema {stored}; this version reads up to {current}). "
                    "Upgrade TALYX first before importing.",
                    stored=schema_ver,
                    current=SCHEMA_VERSION,
                ),
            )
        declared_files = profile.get("files")
        if not isinstance(declared_files, dict):
            raise ContractError("invalid_input", t("The configuration manifest is missing its file checksums."))
        normalized_manifest: dict[str, str] = {}
        for key, digest in declared_files.items():
            if not isinstance(key, str) or not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise ContractError("invalid_input", t("The configuration manifest contains an invalid checksum entry."))
            norm_key, _ = validate_archive_member_path(key, stage_dir)
            if norm_key == PROFILE_NAME or norm_key in normalized_manifest:
                raise ContractError("invalid_input", t("The configuration manifest contains an invalid file path."))
            normalized_manifest[norm_key] = digest

        byte_limit = MAX_FULL_ARCHIVE_BYTES if _archive_has_extras(profile) else MAX_BASE_ARCHIVE_BYTES
        declared_total = sum(max(0, info.file_size) for info, _, _ in validated if not info.is_dir())
        if declared_total > byte_limit:
            raise ContractError(
                "invalid_input",
                t(
                    "The extracted archive exceeds the {limit} MB size limit.",
                    limit=byte_limit // (1024 * 1024),
                ),
            )

        extracted_files: set[str] = set()
        written = 0
        try:
            for info, rel_posix, target in validated:
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if is_secret_vault_relpath(rel_posix):
                    raise ContractError(
                        "invalid_input",
                        t("The archive contains a forbidden secret vault entry: {member}", member=rel_posix),
                    )
                if rel_posix != PROFILE_NAME and rel_posix not in normalized_manifest:
                    raise ContractError(
                        "invalid_input",
                        t("The archive contains an unlisted file: {member}", member=rel_posix),
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                hasher = hashlib.sha256()
                with archive.open(info, "r") as src, target.open("wb") as dst:
                    while chunk := src.read(65536):
                        written += len(chunk)
                        if written > byte_limit:
                            raise ContractError(
                                "invalid_input",
                                t(
                                    "The extracted archive exceeds the {limit} MB size limit.",
                                    limit=byte_limit // (1024 * 1024),
                                ),
                            )
                        if rel_posix != PROFILE_NAME:
                            hasher.update(chunk)
                        dst.write(chunk)
                if rel_posix != PROFILE_NAME:
                    if hasher.hexdigest() != normalized_manifest[rel_posix]:
                        raise ContractError(
                            "invalid_input",
                            t("Checksum mismatch for archived file: {member}", member=rel_posix),
                        )
                    extracted_files.add(rel_posix)
        except ContractError:
            raise
        except (OSError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
            raise ContractError("invalid_input", t("Could not extract archive entry ({exc}).", exc=exc)) from exc

        missing = sorted(set(normalized_manifest) - extracted_files)
        if missing:
            raise ContractError(
                "invalid_input",
                t("The archive is missing declared files (for example {member}).", member=missing[0]),
            )

    return profile, written
