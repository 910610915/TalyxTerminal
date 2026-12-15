"""Shared ZIP archive safety primitives used by module installation and configuration migration."""

from __future__ import annotations

import re
import stat
import zipfile
from pathlib import Path

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    """True when a ZIP entry encodes a Unix symbolic link mode."""
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode) or (mode & 0o170000) == 0o120000


def validate_zip_member_path(
    member: str,
    destination: Path,
    *,
    error_code: str = "invalid_input",
) -> tuple[str, Path]:
    """Validate a ZIP member path against traversal, drive/root paths, ADS, trailing dots/spaces, and reserved names."""
    normalized = member.replace("\\", "/")
    if not normalized or normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise ContractError(error_code, t("The archive writes outside its folder: {member}", member=member))
    if "\x00" in normalized or ":" in normalized:
        raise ContractError(error_code, t("The archive contains an invalid filename: {member}", member=member))
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        raise ContractError(error_code, t("The archive contains an empty path entry."))
    for part in parts:
        if part in (".", ".."):
            raise ContractError(error_code, t("The archive writes outside its folder: {member}", member=member))
        if part.endswith((" ", ".")):
            raise ContractError(error_code, t("The archive contains an invalid filename: {member}", member=member))
        stem = part.split(".", 1)[0].rstrip(" .").upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise ContractError(
                error_code,
                t("The archive contains a reserved Windows filename: {member}", member=member),
            )
    rel_posix = "/".join(parts)
    target = (destination / Path(*parts)).resolve()
    if not target.is_relative_to(destination.resolve()):
        raise ContractError(error_code, t("The archive writes outside its folder: {member}", member=member))
    return rel_posix, target


def scan_zip_entries(
    archive: zipfile.ZipFile,
    destination: Path,
    *,
    max_files: int,
    error_code: str = "invalid_input",
    too_many_files_message: str | None = None,
) -> list[tuple[zipfile.ZipInfo, str, Path]]:
    """Validate every entry in ``archive`` for count limit, symlinks, safe paths, duplicates, and case collisions."""
    infos = archive.infolist()
    if len(infos) > max_files:
        msg = too_many_files_message or t("The archive contains too many files (maximum {limit}).", limit=max_files)
        raise ContractError(error_code, msg)

    seen_lower: dict[str, str] = {}
    validated: list[tuple[zipfile.ZipInfo, str, Path]] = []
    for info in infos:
        if is_zip_symlink(info):
            raise ContractError(
                error_code,
                t("The archive contains a symbolic link, which is not allowed: {member}", member=info.filename),
            )
        raw_stripped = info.filename.replace("\\", "/").rstrip("/")
        if not raw_stripped:
            continue
        rel_posix, target = validate_zip_member_path(info.filename, destination, error_code=error_code)
        lowered = rel_posix.lower()
        previous = seen_lower.get(lowered)
        if previous is not None:
            if previous == rel_posix:
                raise ContractError(
                    error_code,
                    t("The archive contains a duplicate path entry: {member}", member=info.filename),
                )
            raise ContractError(
                error_code,
                t(
                    "The archive contains paths that collide on case-insensitive filesystems: {member}",
                    member=info.filename,
                ),
            )
        seen_lower[lowered] = rel_posix
        validated.append((info, rel_posix, target))
    return validated
