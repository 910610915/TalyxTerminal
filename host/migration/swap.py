"""Disk space checks, rolling pre-import backup pruning, atomic directory/file swap, and crash-safe rollback."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk import upgrade
from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    SKIP_DIR_NAMES,
    SQLITE_SUFFIXES,
    copy_safe_file,
    copy_safe_tree,
    is_symlink_or_junction,
    paths_overlap,
    validate_migration_path,
)

from ..module_packages import rename_with_retry, rmtree_with_retry
from .archive import is_secret_vault_filename, matches_workspace_light_path, parse_format_version

log = logging.getLogger("talyx.migration.swap")

BACKUPS_DIR_NAME = "migration-backups"
PENDING_NAME = "pending-post-import.json"
JOURNAL_NAME = ".migration-swap-journal.json"
LAST_REPORT_NAME = "last-migration-report.json"
MAX_ROLLING_BACKUPS = 5
_WIN_ERROR_NOT_SAME_DEVICE = 17


@dataclass(frozen=True)
class SwapItem:
    target: Path
    staged: Path | None
    volume: str  # "data" | "user"


def is_protected_vault_path(target: Path, data_dir: Path) -> bool:
    """True if ``target`` is the local machine's ``platform/secrets.enc`` vault or a temp sidecar."""
    platform_root = (data_dir / "platform").resolve(strict=False)
    resolved = target.resolve(strict=False)
    return resolved.is_relative_to(platform_root) and is_secret_vault_filename(resolved.name)


def make_rollback_report(
    *,
    backup_path: str | None,
    error: str,
    skipped_modules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a uniform ``rolled_back`` post-import report shared across startup recovery and rollback paths."""
    return {
        "id": uuid4().hex,
        "status": "rolled_back",
        "acknowledged": False,
        "completedAt": datetime.now(UTC).isoformat(),
        "backupPath": backup_path,
        "error": error,
        "missingSecrets": [],
        "reinstallModules": [],
        "unboundPaths": [],
        "pausedItems": [],
        "skippedModules": list(skipped_modules or []),
        "warnings": [],
    }


def _existing_ancestor(target_dir: Path) -> Path:
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


def check_disk_space(target_dir: Path, required_bytes: int) -> tuple[int, bool]:
    """Return ``(free_bytes, sufficient)`` requiring at least 2x ``required_bytes`` of free disk space."""
    free = shutil.disk_usage(_existing_ancestor(target_dir)).free
    needed = max(0, int(required_bytes)) * 2
    return free, free >= needed


def check_disk_space_for_roots(roots: tuple[Path, ...], required_bytes: int) -> tuple[int, bool]:
    """Check free space across every distinct volume in ``roots`` and return ``(min_free_bytes, all_sufficient)``."""
    checked_devs: set[int] = set()
    min_free: int | None = None
    all_ok = True
    for root in roots:
        probe = _existing_ancestor(root)
        try:
            dev = os.stat(probe).st_dev
        except OSError:
            dev = None
        if dev is not None:
            if dev in checked_devs:
                continue
            checked_devs.add(dev)
        free, ok = check_disk_space(probe, required_bytes)
        min_free = free if min_free is None else min(min_free, free)
        all_ok = all_ok and ok
    return (min_free if min_free is not None else 0), all_ok


def prune_old_backups(backups_dir: Path, *, keep: int = MAX_ROLLING_BACKUPS) -> None:
    """Keep the ``keep`` most recent ``pre-import-*.zip`` archives in ``backups_dir``."""
    if not backups_dir.is_dir():
        return
    entries = sorted(
        (item for item in backups_dir.iterdir() if item.is_file() and item.name.startswith("pre-import-") and item.suffix == ".zip"),
        key=lambda item: (item.name, item.stat().st_mtime),
        reverse=True,
    )
    for stale in entries[keep:]:
        with contextlib.suppress(OSError):
            stale.unlink(missing_ok=True)


def _remove_path(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_dir() and not path.is_symlink():
        rmtree_with_retry(path)
    else:
        path.unlink(missing_ok=True)


def _move_into_place(src: Path, dst: Path) -> None:
    """Move ``src`` to ``dst``, falling back to same-volume staged copy + rename across drives."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        rename_with_retry(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != _WIN_ERROR_NOT_SAME_DEVICE:
            raise
    temp_sibling = dst.parent / f".mig-tmp-{uuid4().hex}"
    try:
        if src.is_dir():
            temp_sibling.mkdir(parents=True, exist_ok=True)
            copy_safe_tree(src, temp_sibling)
        else:
            copy_safe_file(src, temp_sibling)
        rename_with_retry(temp_sibling, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            _remove_path(temp_sibling)
        raise
    with contextlib.suppress(OSError):
        _remove_path(src)


def _expand_sqlite_sidecars(items: list[SwapItem]) -> list[SwapItem]:
    expanded: list[SwapItem] = []
    seen: set[Path] = set()
    for item in items:
        resolved = item.target.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        expanded.append(item)
        if item.target.suffix.lower() in SQLITE_SUFFIXES:
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(str(item.target) + suffix)
                sidecar_resolved = sidecar.resolve(strict=False)
                if sidecar_resolved not in seen:
                    seen.add(sidecar_resolved)
                    expanded.append(SwapItem(target=sidecar, staged=None, volume=item.volume))
    return expanded


def _prepare_merged_workspaces(stage_dir: Path) -> Path:
    merged = stage_dir / "_merged_workspaces"
    if merged.exists():
        rmtree_with_retry(merged, ignore_errors=True)
    merged.mkdir(parents=True, exist_ok=True)
    files_root = stage_dir / "platform" / "workspaces-files"
    if files_root.is_dir():
        copy_safe_tree(files_root, merged)
    light_root = stage_dir / "platform" / "workspaces-light"
    if light_root.is_dir():
        copy_safe_tree(light_root, merged)
    return merged


def _build_swap_items(
    *,
    data_dir: Path,
    user_dir: Path,
    stage_dir: Path,
    profile: dict[str, Any],
    module_specs: dict[str, dict[str, Any]],
    light_patterns: tuple[str, ...] = (),
) -> list[SwapItem]:
    items: list[SwapItem] = []
    platform_live = data_dir / "platform"
    platform_stage = stage_dir / "platform"

    included_platform_extras = set(profile.get("includedPlatformExtras") or [])
    local_3m_ids: set[str] = set()
    installed_3m_root = user_dir / "installed-modules"
    if "third_party_modules" not in included_platform_extras and installed_3m_root.is_dir():
        for entry in installed_3m_root.iterdir():
            if entry.is_dir() and not entry.name.startswith(".") and not is_symlink_or_junction(entry):
                local_3m_ids.add(entry.name)

    def _read_json_dict(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return loaded if isinstance(loaded, dict) else {}

    # Platform data files
    for rel in (
        "settings.json",
        "workspaces.json",
        "snapshots",
        "notifications/notifications.sqlite",
        "signals/signals.sqlite",
    ):
        src = platform_stage / rel
        items.append(SwapItem(target=platform_live / rel, staged=src if src.exists() else None, volume="data"))

    # Preserve target local third-party module enabled/disabled state and source metadata when 3m code is not bundled.
    if local_3m_ids:
        staged_mods = _read_json_dict(platform_stage / "modules.json")
        live_mods = _read_json_dict(platform_live / "modules.json")
        staged_disabled = {m for m in (staged_mods.get("disabled") or []) if isinstance(m, str)}
        live_disabled = {m for m in (live_mods.get("disabled") or []) if isinstance(m, str)}
        for mid in local_3m_ids:
            if mid in live_disabled:
                staged_disabled.add(mid)
            else:
                staged_disabled.discard(mid)
        merged_mods = {**staged_mods, "disabled": sorted(staged_disabled)}
        merged_mods_path = stage_dir / "_merged_modules.json"
        write_json_atomic(merged_mods_path, merged_mods)
        items.append(SwapItem(target=platform_live / "modules.json", staged=merged_mods_path, volume="data"))

        staged_sources = _read_json_dict(platform_stage / "module-sources.json")
        live_sources = _read_json_dict(platform_live / "module-sources.json")
        merged_sources = dict(staged_sources)
        for mid in local_3m_ids:
            if mid in live_sources:
                merged_sources[mid] = live_sources[mid]
        merged_sources_path = stage_dir / "_merged_module_sources.json"
        write_json_atomic(merged_sources_path, merged_sources)
        items.append(SwapItem(target=platform_live / "module-sources.json", staged=merged_sources_path, volume="data"))
    else:
        for rel in ("modules.json", "module-sources.json"):
            src = platform_stage / rel
            items.append(SwapItem(target=platform_live / rel, staged=src if src.exists() else None, volume="data"))

    # Platform format.json so upgrade.bring_up_to_date_now upgrades older archives on boot
    platform_format = parse_format_version(profile.get("platformFormatVersion", upgrade.FIRST), "platform")
    staged_platform_fmt = stage_dir / "_platform_format.json"
    write_json_atomic(staged_platform_fmt, {"version": platform_format})
    items.append(SwapItem(target=platform_live / upgrade.FILE, staged=staged_platform_fmt, volume="data"))

    # Platform userDir items
    if "workspace_files" in included_platform_extras:
        merged_ws = _prepare_merged_workspaces(stage_dir)
        items.append(SwapItem(target=user_dir / "workspaces", staged=merged_ws, volume="user"))
    else:
        light_root = platform_stage / "workspaces-light"
        staged_light_rel: set[str] = set()
        if light_root.is_dir():
            for dirpath, _dirnames, filenames in os.walk(light_root, topdown=True, followlinks=False):
                current = Path(dirpath)
                for filename in sorted(filenames):
                    src_file = current / filename
                    rel_path = src_file.relative_to(light_root)
                    staged_light_rel.add(rel_path.as_posix().lower())
                    items.append(
                        SwapItem(
                            target=user_dir / "workspaces" / rel_path,
                            staged=src_file,
                            volume="user",
                        )
                    )
        # Remove stale light rule files inside colliding target workspace folders so deleted rules do not linger
        own_ws_names = set(((profile.get("sourcePaths") or {}).get("ownWorkspaceFolders") or {}).values())
        ws_root = user_dir / "workspaces"
        if light_patterns and ws_root.is_dir():
            ws_root_resolved = ws_root.resolve()
            for folder_name in sorted(
                name for name in own_ws_names
                if isinstance(name, str) and name and "/" not in name and "\\" not in name and ":" not in name and name not in (".", "..")
            ):
                existing_ws = ws_root / folder_name
                if not existing_ws.is_dir() or is_symlink_or_junction(existing_ws):
                    continue
                if existing_ws.resolve().parent != ws_root_resolved:
                    continue
                for dirpath, dirnames, filenames in os.walk(existing_ws, topdown=True, followlinks=False):
                    current = Path(dirpath)
                    dirnames[:] = [
                        name for name in sorted(dirnames)
                        if name not in SKIP_DIR_NAMES and not is_symlink_or_junction(current / name)
                    ]
                    for filename in sorted(filenames):
                        existing_file = current / filename
                        if is_symlink_or_junction(existing_file):
                            continue
                        rel_inside = existing_file.relative_to(existing_ws).as_posix()
                        rel_from_ws = existing_file.relative_to(ws_root).as_posix()
                        if matches_workspace_light_path(rel_inside, light_patterns) and rel_from_ws.lower() not in staged_light_rel:
                            items.append(SwapItem(target=existing_file, staged=None, volume="user"))

    if "third_party_modules" in included_platform_extras:
        staged_3m = platform_stage / "installed-modules"
        if staged_3m.is_dir() and any(staged_3m.iterdir()):
            items.append(SwapItem(target=user_dir / "installed-modules", staged=staged_3m, volume="user"))

    # Module dataDir and userDir declared replacePaths
    archive_modules = profile.get("modules") or {}
    for module_id in sorted(module_specs):
        if not isinstance(module_id, str) or not module_id or "/" in module_id or "\\" in module_id or ":" in module_id or module_id in (".", ".."):
            raise ContractError("invalid_input", t("Module migration path escapes module directory."))
        spec = module_specs[module_id]
        archive_meta = archive_modules.get(module_id)
        if not isinstance(archive_meta, dict):
            continue
        raw_replace = list(spec.get("replacePaths") or [])
        raw_preserve = list(spec.get("preservePaths") or [])
        extra_map = spec.get("extraReplacePaths") or {}
        included_mod_extras = set(archive_meta.get("includedExtras") or [])
        for extra_id in sorted(included_mod_extras):
            raw_replace.extend(extra_map.get(extra_id) or [])

        try:
            preserve_paths = [validate_migration_path(p) for p in raw_preserve]
            normalized_replace = [validate_migration_path(p) for p in raw_replace]
        except ValueError as exc:
            raise ContractError("invalid_input", t("Module migration path escapes module directory.")) from exc
        deduped = [p for p in dict.fromkeys(normalized_replace) if p != f"data/{upgrade.FILE}"]

        for i, first in enumerate(deduped):
            for second in deduped[i + 1 :]:
                if paths_overlap(first, second):
                    raise ContractError("invalid_input", t("Module migration path escapes module directory."))

        mod_data_live = data_dir / "modules" / module_id
        mod_user_live = user_dir / "module-files" / module_id
        mod_stage = stage_dir / "modules" / module_id

        for rel_spec in deduped:
            if any(paths_overlap(rel_spec, p) for p in preserve_paths):
                log.warning("Skipping %s path %s because it overlaps preservePaths", module_id, rel_spec)
                continue
            bucket, _, sub = rel_spec.partition("/")
            if bucket == "data":
                live_root, staged_root, volume = mod_data_live, mod_stage / "data", "data"
            elif bucket == "user":
                live_root, staged_root, volume = mod_user_live, mod_stage / "user", "user"
            else:
                continue
            live_resolved = live_root.resolve(strict=False)
            dst = (live_root / sub).resolve(strict=False)
            if dst == live_resolved or not dst.is_relative_to(live_resolved):
                raise ContractError("invalid_input", t("Module migration path escapes module directory."))
            src = staged_root / sub
            items.append(SwapItem(target=dst, staged=src if src.exists() else None, volume=volume))

        # Write archive's formatVersion so talyx_sdk.upgrade brings old archives up to date on startup
        if deduped or (mod_stage / "data").is_dir():
            mod_fmt = parse_format_version(archive_meta.get("formatVersion", upgrade.FIRST), module_id)
            staged_mod_fmt = stage_dir / f"_mod_format_{module_id}.json"
            write_json_atomic(staged_mod_fmt, {"version": mod_fmt})
            items.append(SwapItem(target=mod_data_live / upgrade.FILE, staged=staged_mod_fmt, volume="data"))

    expanded = _expand_sqlite_sidecars(items)
    for item in expanded:
        if is_protected_vault_path(item.target, data_dir):
            raise ContractError("invalid_input", t("Configuration import cannot modify local secret vault files."))
    return expanded


def execute_atomic_swap(
    *,
    data_dir: Path,
    user_dir: Path,
    stage_dir: Path,
    profile: dict[str, Any],
    module_specs: dict[str, dict[str, Any]],
    backup_path: Path,
    skipped_modules: list[dict[str, Any]],
    light_patterns: tuple[str, ...] = (),
    accept_third_party_warning: bool = False,
    previous_third_party_warning_accepted: bool = False,
) -> dict[str, Any]:
    """Atomically swap staged platform and module files into ``data_dir`` and ``user_dir``.

    Writes a durable swap journal before mutating disk. If any move fails mid-flight, rolls back every
    already-mutated path immediately and re-raises.
    """
    swap_items = _build_swap_items(
        data_dir=data_dir,
        user_dir=user_dir,
        stage_dir=stage_dir,
        profile=profile,
        module_specs=module_specs,
        light_patterns=light_patterns,
    )
    token = uuid4().hex[:12]
    same_root = data_dir.resolve() == user_dir.resolve()
    data_rollback = data_dir / f".migration-rollback-{token}"
    user_rollback = data_rollback if same_root else (user_dir / f".migration-rollback-{token}")
    data_rollback.mkdir(parents=True, exist_ok=True)
    if not same_root:
        user_rollback.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for index, item in enumerate(swap_items):
        rb_root = data_rollback if item.volume == "data" else user_rollback
        rb_path = rb_root / item.volume / f"{index:05d}_{item.target.name}"
        entries.append({
            "target": str(item.target),
            "rollback": str(rb_path),
            "existed": item.target.exists() or item.target.is_symlink(),
            "volume": item.volume,
        })

    journal_path = data_dir / "platform" / JOURNAL_NAME
    journal = {
        "token": token,
        "backupPath": str(backup_path),
        "dataRollbackDir": str(data_rollback),
        "userRollbackDir": str(user_rollback),
        "entries": entries,
    }
    write_json_atomic(journal_path, journal)

    try:
        for item, entry in zip(swap_items, entries, strict=True):
            rb_path = Path(entry["rollback"])
            if item.target.exists() or item.target.is_symlink():
                rb_path.parent.mkdir(parents=True, exist_ok=True)
                rename_with_retry(item.target, rb_path)
            if item.staged is not None and item.staged.exists():
                _move_into_place(item.staged, item.target)
    except BaseException as exc:
        log.error("Atomic swap failed mid-flight (%s); rolling back immediately", exc)
        rollback_from_journal(journal_path)
        raise ContractError(
            "unavailable",
            t("Could not replace configuration files ({exc}). Previous configuration was restored.", exc=exc),
        ) from exc

    pending_payload = {
        "token": token,
        "backupPath": str(backup_path),
        "journalPath": str(journal_path),
        "dataRollbackDir": str(data_rollback),
        "userRollbackDir": str(user_rollback),
        "swappedModules": sorted(module_specs.keys()),
        "acceptThirdPartyWarning": bool(accept_third_party_warning),
        "previousThirdPartyWarningAccepted": bool(previous_third_party_warning_accepted),
        "profile": {
            "schemaVersion": profile.get("schemaVersion", 1),
            "sourcePlatform": str(profile.get("sourcePlatform") or "win32"),
            "appVersion": profile.get("appVersion", ""),
            "exportedAt": profile.get("exportedAt", ""),
            "platformFormatVersion": profile.get("platformFormatVersion", upgrade.FIRST),
            "sourcePaths": profile.get("sourcePaths") or {},
            "includedPlatformExtras": list(profile.get("includedPlatformExtras") or []),
            "modules": profile.get("modules") or {},
            "thirdPartyModules": list(profile.get("thirdPartyModules") or []),
        },
        "skippedModules": skipped_modules,
    }
    write_json_atomic(data_dir / "platform" / PENDING_NAME, pending_payload)
    return pending_payload


def rollback_from_journal(journal_path: Path) -> str | None:
    """Restore every path recorded in ``journal_path`` in reverse order, then clean rollback folders.

    Preserves rollback folders and journal if any restore step fails so no original files are lost.
    Returns the backup path recorded in the journal (if readable).
    """
    if not journal_path.is_file():
        return None
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("Could not read swap journal %s: %s", journal_path, exc)
        return None

    backup_path = journal.get("backupPath")
    entries = list(journal.get("entries") or [])
    data_dir = journal_path.parent.parent
    failures = 0
    for entry in reversed(entries):
        target = Path(entry["target"])
        rb_path = Path(entry["rollback"])
        existed = bool(entry.get("existed"))
        if is_protected_vault_path(target, data_dir):
            log.warning("Skipping protected secret vault path during rollback: %s", target)
            continue
        try:
            if existed and (rb_path.exists() or rb_path.is_symlink()):
                _remove_path(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                rename_with_retry(rb_path, target)
            elif not existed and (target.exists() or target.is_symlink()):
                _remove_path(target)
        except OSError as exc:
            failures += 1
            log.error("Rollback step failed for %s: %s", target, exc)

    pending_path = journal_path.parent / PENDING_NAME
    with contextlib.suppress(OSError):
        pending_path.unlink(missing_ok=True)
    if failures > 0:
        log.error("Preserving rollback artifacts because %d restore step(s) failed", failures)
        return str(backup_path) if backup_path else None
    with contextlib.suppress(OSError):
        journal_path.unlink(missing_ok=True)
    for key in ("dataRollbackDir", "userRollbackDir"):
        raw = journal.get(key)
        if raw:
            rmtree_with_retry(Path(raw), ignore_errors=True)
    return str(backup_path) if backup_path else None


def cleanup_rollback_artifacts(pending: dict[str, Any], data_dir: Path) -> None:
    """Remove swap journal, pending marker, and rollback directories after a successful import.

    Unlinks the swap journal FIRST so a crash mid-cleanup can never misclassify a completed import as
    an interrupted swap.
    """
    for path in (
        data_dir / "platform" / JOURNAL_NAME,
        data_dir / "platform" / PENDING_NAME,
    ):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    for key in ("dataRollbackDir", "userRollbackDir"):
        raw = pending.get(key)
        if raw:
            rmtree_with_retry(Path(raw), ignore_errors=True)


def recover_interrupted_swap(data_dir: Path) -> dict[str, Any] | None:
    """Recover from a crash that occurred mid-swap (journal present without pending marker).

    Returns a rollback report dict if recovery ran, else ``None``.
    """
    platform_dir = data_dir / "platform"
    journal_path = platform_dir / JOURNAL_NAME
    pending_path = platform_dir / PENDING_NAME
    if journal_path.is_file() and not pending_path.is_file():
        log.warning("Detected interrupted configuration swap without pending marker; rolling back")
        backup_path = rollback_from_journal(journal_path)
        return make_rollback_report(
            backup_path=backup_path,
            error=t("Configuration import was interrupted before completion. Previous configuration was restored."),
        )
    return None
