"""Shared types, SQLite snapshot/sanitize helpers, and path remapping utilities for module configuration migration."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from pydantic import Field

from .declare import Model
from .errors import ContractError
from .i18n import platform_t

SKIP_DIR_NAMES = frozenset({".git", ".venv", "__pycache__", ".tmp", ".pytest_cache", "node_modules"})
SQLITE_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db"})
SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class MigrationExtra(Model):
    """An optional heavy item a module can bundle on export, unselected by default."""

    id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    estimatedBytes: int = Field(default=0, ge=0)
    defaultSelected: bool = False


class ExportInspect(Model):
    """Export preview reported by one module."""

    summary: str = ""
    estimatedBytes: int = Field(default=0, ge=0)
    extras: list[MigrationExtra] = Field(default_factory=list)
    formatVersion: int | None = None


class ExportBundleMeta(Model):
    """Metadata recorded into the profile archive after a module exports its bundle."""

    formatVersion: int | None = None
    summary: str = ""
    includedExtras: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ImportInspect(Model):
    """Import preflight preview reported by one module."""

    compatible: bool = True
    summary: str = ""
    formatVersion: int = Field(default=1, ge=1)
    currentFormatVersion: int = Field(default=1, ge=1)
    willUpgrade: bool = False
    warnings: list[str] = Field(default_factory=list)


class MissingSecretItem(Model):
    """A credential that must be re-entered on the target machine after import."""

    owner: str = ""
    title: str
    detail: str = ""
    settingsTarget: str | None = None


class UnboundPathItem(Model):
    """An external filesystem path that no longer exists on the target machine."""

    owner: str = ""
    label: str
    oldPath: str


class PausedItem(Model):
    """Background triggers or schedules automatically paused after import for safety."""

    owner: str = ""
    count: int = Field(default=1, ge=0)
    label: str


class PostImportContext(Model):
    """Context handed to a module's ``post_import`` hook after Host restart and data-format upgrades."""

    schemaVersion: int = 1
    sourcePlatform: str = "win32"
    sourceAppVersion: str = ""
    sourceDataDir: str = ""
    sourceUserDir: str = ""
    sourceModuleDataDir: str = ""
    sourceModuleUserDir: str = ""
    sourceWorkspaceFolders: dict[str, str] = Field(default_factory=dict)
    targetWorkspaceFolders: dict[str, str] = Field(default_factory=dict)
    includedExtras: list[str] = Field(default_factory=list)
    moduleMetadata: dict[str, Any] = Field(default_factory=dict)
    archiveFormatVersion: int = 1
    currentFormatVersion: int = 1


class PostImportReportPart(Model):
    """Checklist items returned by one module's ``post_import`` hook."""

    missingSecrets: list[MissingSecretItem] = Field(default_factory=list)
    unboundPaths: list[UnboundPathItem] = Field(default_factory=list)
    pausedItems: list[PausedItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def is_symlink_or_junction(path: Path) -> bool:
    """True if ``path`` is a symbolic link or Windows directory junction / reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_POINT_ATTR)


def validate_migration_path(raw: str) -> str:
    """Validate a declared module migration path (``data/<rel>`` or ``user/<rel>``)."""
    if not isinstance(raw, str) or "\\" in raw or raw.startswith("/") or _DRIVE_RE.match(raw):
        raise ValueError(f"Migration path must be a relative POSIX path under data/ or user/: {raw!r}")
    normalized = raw.rstrip("/")
    parts = normalized.split("/")
    if len(parts) < 2 or parts[0] not in ("data", "user"):
        raise ValueError(f"Migration path must start with 'data/' or 'user/': {raw!r}")
    for part in parts[1:]:
        if not part or part in (".", ".."):
            raise ValueError(f"Invalid segment in migration path: {raw!r}")
    return normalized


def validate_workspace_light_path(raw: str) -> str:
    """Validate a relative path or pattern declared inside an owned workspace folder."""
    if not isinstance(raw, str) or not raw.strip() or "\\" in raw or raw.startswith("/") or _DRIVE_RE.match(raw):
        raise ValueError(f"Workspace light path must be a relative POSIX path: {raw!r}")
    normalized = raw.strip().rstrip("/")
    parts = normalized.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise ValueError(f"Invalid segment in workspace light path: {raw!r}")
    return normalized


def paths_overlap(a: str, b: str) -> bool:
    """True when two normalized POSIX relative paths are equal or one is an ancestor of the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def inspect_import_version(
    meta: dict[str, Any],
    current_version: int,
    *,
    default_summary: str = "",
    summary_override: str | None = None,
    fallback_version: int = 1,
    warnings: list[str] | None = None,
) -> ImportInspect:
    """Validate ``formatVersion <= current_version`` and build a standard ``ImportInspect`` result."""
    archive_ver = int(meta.get("formatVersion") or fallback_version)
    if archive_ver > current_version:
        raise ContractError(
            "data_too_new",
            platform_t(
                "Its data was written by a newer TALYX (format {stored}; this version reads up to {current}). "
                "Install the newer TALYX again; the data is left as it is.",
                stored=archive_ver,
                current=current_version,
            ),
        )
    summary = summary_override if summary_override is not None else str(meta.get("summary") or default_summary)
    return ImportInspect(
        compatible=True,
        summary=summary,
        formatVersion=archive_ver,
        currentFormatVersion=current_version,
        willUpgrade=archive_ver < current_version,
        warnings=list(warnings or ()),
    )


def unlink_sqlite_sidecars(db_path: Path) -> None:
    """Delete any ``-wal``, ``-shm``, or ``-journal`` sidecar files next to ``db_path``."""
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


def is_sqlite_sidecar(name: str) -> bool:
    """True if ``name`` is a WAL/SHM/journal sidecar for a SQLite database filename."""
    lower = name.lower()
    return any(lower.endswith(base + side) for base in SQLITE_SUFFIXES for side in SQLITE_SIDECAR_SUFFIXES)


def open_sqlite_ro(path: Path, timeout: float = 10.0) -> sqlite3.Connection:
    """Open an existing SQLite database in read-only URI mode (percent-encoding #, ?, % in paths)."""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout)


def sqlite_tables(conn: sqlite3.Connection) -> set[str]:
    """Return the set of table names defined in ``conn``."""
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def sqlite_size_with_wal(path: Path) -> int:
    """Return regular-file byte size of ``path`` plus its ``-wal`` sidecar when present."""
    return safe_tree_size(path) + safe_tree_size(Path(f"{path}-wal"))


def sqlite_has_rows(path: Path, tables: Sequence[str] | None = None) -> bool:
    """True when ``path`` is a SQLite database containing at least one row in ``tables`` (or any non-internal table)."""
    if not path.is_file() or is_symlink_or_junction(path):
        return False
    try:
        with contextlib.closing(open_sqlite_ro(path, timeout=5.0)) as conn:
            existing = sqlite_tables(conn)
            targets = (
                [tbl for tbl in tables if tbl in existing]
                if tables is not None
                else [tbl for tbl in existing if not tbl.startswith("sqlite_")]
            )
            for tbl in targets:
                with contextlib.suppress(sqlite3.Error):
                    if conn.execute(f'SELECT 1 FROM "{tbl}" LIMIT 1').fetchone() is not None:
                        return True
    except sqlite3.Error:
        return False
    return False


def sqlite_estimated_export_bytes(path: Path, *, compress_ratio: float = 0.18) -> int:
    """Estimate compressed archive bytes for an exported SQLite copy using active page count (excluding WAL bloat)."""
    if not path.is_file() or is_symlink_or_junction(path):
        return 0
    try:
        with contextlib.closing(open_sqlite_ro(path, timeout=5.0)) as conn:
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
            effective = max(0, (page_count - freelist) * page_size)
            if effective == 0:
                return 0
            return max(min(effective, 2048), int(effective * compress_ratio))
    except sqlite3.Error:
        return int(safe_tree_size(path) * compress_ratio)


def backup_sqlite(src: Path, dst: Path) -> bool:
    """Consistently snapshot a live (possibly WAL-mode) SQLite database into a standalone file via ``backup()``."""
    if not src.is_file() or is_symlink_or_junction(src):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    unlink_sqlite_sidecars(dst)
    src_conn = sqlite3.connect(str(src), timeout=30.0)
    try:
        dst_conn = sqlite3.connect(str(dst), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode=DELETE")
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    unlink_sqlite_sidecars(dst)
    return True


def sanitize_exported_sqlite(
    db_path: Path,
    mutate: Callable[[sqlite3.Connection, set[str]], None] | None = None,
    *,
    clear_tables: Sequence[str] = (),
    sequence_tables: Sequence[str] | None = None,
    row_factory: Any = None,
) -> None:
    """Clean tables/rows in an exported SQLite copy, ``VACUUM`` to reclaim pages, switch to DELETE mode, and remove sidecars."""
    if not db_path.is_file():
        return
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=30.0)) as conn:
        if row_factory is not None:
            conn.row_factory = row_factory
        tables = sqlite_tables(conn)
        with conn:
            for table in clear_tables:
                if table in tables:
                    conn.execute(f"DELETE FROM {table}")
            if mutate is not None:
                mutate(conn, tables)
            seq_targets = clear_tables if sequence_tables is None else sequence_tables
            if seq_targets and "sqlite_sequence" in tables:
                for table in seq_targets:
                    conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
        conn.commit()
    unlink_sqlite_sidecars(db_path)


def safe_tree_size(root: Path, *, skip_dirs: frozenset[str] = SKIP_DIR_NAMES) -> int:
    """Compute total regular-file bytes under ``root``, skipping symlinks, junctions, and cache directories."""
    if not root.exists() or is_symlink_or_junction(root):
        return 0
    if root.is_file():
        try:
            return root.stat().st_size
        except OSError:
            return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if name not in skip_dirs and not is_symlink_or_junction(current / name)
        ]
        for filename in filenames:
            item = current / filename
            if is_symlink_or_junction(item):
                continue
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


def copy_safe_file(src: Path, dst: Path) -> int:
    """Copy a single regular file (skipping symlinks/junctions) and return bytes copied."""
    if not src.is_file() or is_symlink_or_junction(src):
        return 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    try:
        return dst.stat().st_size
    except OSError:
        return 0


def copy_safe_tree(
    src: Path,
    dst: Path,
    *,
    skip_dirs: frozenset[str] = SKIP_DIR_NAMES,
    skip_files: frozenset[str] = frozenset(),
) -> int:
    """Recursively copy ``src`` into ``dst``, skipping symlinks, junctions, excluded directories, and excluded filenames."""
    if not src.is_dir() or is_symlink_or_junction(src):
        return 0
    copied = 0
    for dirpath, dirnames, filenames in os.walk(src, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel = current.relative_to(src)
        dirnames[:] = [
            name for name in sorted(dirnames)
            if name not in skip_dirs and not is_symlink_or_junction(current / name)
        ]
        for filename in sorted(filenames):
            if filename in skip_files:
                continue
            item = current / filename
            if is_symlink_or_junction(item):
                continue
            copied += copy_safe_file(item, dst / rel / filename)
    return copied


def copy_tree_with_sqlite_backup(
    src: Path,
    dst: Path,
    *,
    skip_dirs: frozenset[str] = SKIP_DIR_NAMES,
    skip_files: frozenset[str] = frozenset(),
) -> int:
    """Copy a directory tree safely, snapshotting any SQLite databases via ``backup_sqlite`` and skipping sidecars."""
    if not src.is_dir() or is_symlink_or_junction(src):
        return 0
    copied = 0
    for dirpath, dirnames, filenames in os.walk(src, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel = current.relative_to(src)
        dirnames[:] = [
            name for name in sorted(dirnames)
            if name not in skip_dirs and not is_symlink_or_junction(current / name)
        ]
        for filename in sorted(filenames):
            if filename in skip_files or is_sqlite_sidecar(filename):
                continue
            item = current / filename
            if is_symlink_or_junction(item):
                continue
            target = dst / rel / filename
            if item.suffix.lower() in SQLITE_SUFFIXES:
                if backup_sqlite(item, target):
                    with contextlib.suppress(OSError):
                        copied += target.stat().st_size
            else:
                copied += copy_safe_file(item, target)
    return copied


def normalize_path_slash(raw: str) -> str:
    """Normalize a local filesystem path string into forward-slash form without trailing slashes or ``\\\\?\\`` prefixes."""
    text = raw.strip()
    if text.startswith("\\\\?\\UNC\\"):
        text = "//" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return text.replace("\\", "/").rstrip("/")


def is_windows_style_path(norm: str) -> bool:
    """True when a slash-normalized path uses a Windows drive letter or UNC prefix."""
    return bool(_DRIVE_RE.match(norm)) or norm.startswith("//")


def build_path_replacements(
    context: PostImportContext,
    target_mod_data: Path,
    target_mod_user: Path,
) -> list[tuple[str, Path]]:
    """Build longest-prefix-first ``(old_norm_prefix, new_base_path)`` rules from ``PostImportContext``."""
    resolved_mod_data = target_mod_data.resolve()
    resolved_mod_user = target_mod_user.resolve()
    pairs: list[tuple[str, Path]] = []

    def add(old_raw: str, new_path: Path) -> None:
        norm = normalize_path_slash(old_raw)
        if norm and normalize_path_slash(str(new_path)) != norm:
            pairs.append((norm, new_path))

    add(context.sourceModuleDataDir, resolved_mod_data)
    add(context.sourceModuleUserDir, resolved_mod_user)
    if context.sourceDataDir and len(resolved_mod_data.parents) >= 2:
        add(context.sourceDataDir, resolved_mod_data.parents[1])
    if context.sourceUserDir and len(resolved_mod_user.parents) >= 2:
        add(context.sourceUserDir, resolved_mod_user.parents[1])
    for ws_id, old_ws in (context.sourceWorkspaceFolders or {}).items():
        new_ws = (context.targetWorkspaceFolders or {}).get(ws_id)
        if old_ws and new_ws:
            add(old_ws, Path(new_ws).resolve())

    seen: set[str] = set()
    ordered: list[tuple[str, Path]] = []
    for old_norm, new_path in sorted(pairs, key=lambda item: len(item[0]), reverse=True):
        key = old_norm.casefold() if is_windows_style_path(old_norm) else old_norm
        if key not in seen:
            seen.add(key)
            ordered.append((old_norm, new_path))
    return ordered


def remap_path_prefix(value: str, replacements: Sequence[tuple[str, Path | str]]) -> str | None:
    """Remap ``value`` (plain path or ``file://`` URI) against ordered ``(old_prefix, target_base)`` rules.

    Returns the rewritten string if a prefix matched, or ``None`` if no prefix matched.
    """
    if not value or not replacements:
        return None
    is_file_uri = value.startswith("file://")
    if is_file_uri:
        parsed = urlparse(value)
        raw_path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc != "localhost":
            raw_path = "//" + parsed.netloc + raw_path
        elif len(raw_path) > 2 and raw_path[0] == "/" and raw_path[2] == ":":
            raw_path = raw_path[1:]
        norm = normalize_path_slash(raw_path)
    else:
        norm = normalize_path_slash(value)
    if not norm:
        return None

    val_is_win = is_windows_style_path(norm)
    norm_parts = norm.split("/")
    ordered = sorted(
        ((normalize_path_slash(src), Path(dst)) for src, dst in replacements if src and dst),
        key=lambda item: (len(item[0].split("/")), len(item[0])),
        reverse=True,
    )
    for old_prefix, target_base in ordered:
        src_is_win = is_windows_style_path(old_prefix)
        if val_is_win != src_is_win:
            continue
        old_parts = old_prefix.split("/")
        if len(norm_parts) < len(old_parts):
            continue
        if src_is_win:
            matched = [p.casefold() for p in norm_parts[: len(old_parts)]] == [p.casefold() for p in old_parts]
        else:
            matched = norm_parts[: len(old_parts)] == old_parts
        if not matched:
            continue
        tail_parts = [p for p in norm_parts[len(old_parts) :] if p]
        new_path = (target_base.joinpath(*tail_parts) if tail_parts else target_base).resolve()
        if is_file_uri:
            posix = new_path.as_posix()
            return ("file:///" if _DRIVE_RE.match(posix) else "file://") + quote(posix, safe="/:")
        return str(new_path)
    return None


def rewrite_path_string(value: str, replacements: Sequence[tuple[str, Path | str]]) -> str:
    """Return ``remap_path_prefix(value, replacements)`` when matched, otherwise ``value`` unchanged."""
    rewritten = remap_path_prefix(value, replacements)
    return value if rewritten is None else rewritten


def rewrite_paths_recursive(node: Any, replacements: Sequence[tuple[str, Path | str]]) -> tuple[Any, bool]:
    """Recursively rewrite path strings inside nested dicts/lists; returns ``(updated_node, changed)``."""
    if isinstance(node, str):
        updated = rewrite_path_string(node, replacements)
        return updated, updated != node
    if isinstance(node, list):
        changed = False
        out_list = []
        for item in node:
            new_item, item_changed = rewrite_paths_recursive(item, replacements)
            out_list.append(new_item)
            changed = changed or item_changed
        return out_list, changed
    if isinstance(node, dict):
        changed = False
        out_dict = {}
        for k, v in node.items():
            new_v, v_changed = rewrite_paths_recursive(v, replacements)
            out_dict[k] = new_v
            changed = changed or v_changed
        return out_dict, changed
    return node, False
