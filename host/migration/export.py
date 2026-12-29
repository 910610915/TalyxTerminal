"""Configuration export helpers: workspace size estimation, inspection, and ZIP staging."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from talyx_sdk import wire
from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    SKIP_DIR_NAMES,
    copy_safe_file,
    copy_safe_tree,
    is_symlink_or_junction,
    safe_tree_size,
)

from ..module_packages import rmtree_with_retry
from ..updates import current_version
from .archive import (
    SCHEMA_VERSION,
    build_archive_zip,
    is_secret_vault_filename,
    matches_workspace_light_path,
)

if TYPE_CHECKING:
    from .service import MigrationService

log = logging.getLogger("talyx.migration")

MODULE_HOOK_TIMEOUT = 120.0


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def timestamp_slug() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def split_workspace_folder_bytes(folder: Path, light_patterns: tuple[str, ...]) -> tuple[int, int]:
    """Return ``(light_bytes, extra_files_bytes)`` for one owned workspace directory."""
    if not folder.is_dir() or is_symlink_or_junction(folder):
        return 0, 0
    light_bytes = 0
    extra_bytes = 0
    for dirpath, dirnames, filenames in os.walk(folder, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames
            if name not in SKIP_DIR_NAMES and not is_symlink_or_junction(current / name)
        ]
        for filename in filenames:
            item = current / filename
            if is_symlink_or_junction(item):
                continue
            try:
                size = item.stat().st_size
            except OSError:
                continue
            rel = item.relative_to(folder).as_posix()
            if matches_workspace_light_path(rel, light_patterns):
                light_bytes += size
            else:
                extra_bytes += size
    return light_bytes, extra_bytes


def copy_workspace_split(
    folder: Path,
    *,
    light_patterns: tuple[str, ...],
    light_dst: Path,
    files_dst: Path | None,
) -> None:
    if not folder.is_dir() or is_symlink_or_junction(folder):
        return
    for dirpath, dirnames, filenames in os.walk(folder, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in sorted(dirnames)
            if name not in SKIP_DIR_NAMES and not is_symlink_or_junction(current / name)
        ]
        for filename in sorted(filenames):
            item = current / filename
            if is_symlink_or_junction(item):
                continue
            rel = item.relative_to(folder)
            if matches_workspace_light_path(rel.as_posix(), light_patterns):
                copy_safe_file(item, light_dst / rel)
            elif files_dst is not None:
                copy_safe_file(item, files_dst / rel)


def estimate_platform_sizes_sync(service: MigrationService) -> dict[str, Any]:
    platform_dir = service._platform_dir
    base_bytes = 0
    for rel in ("settings.json", "workspaces.json", "modules.json", "module-sources.json"):
        candidate = platform_dir / rel
        if candidate.is_file() and not is_symlink_or_junction(candidate):
            with contextlib.suppress(OSError):
                base_bytes += candidate.stat().st_size
    snapshots_dir = platform_dir / "snapshots"
    snapshot_count = 0
    if snapshots_dir.is_dir():
        for snap in snapshots_dir.glob("*.json"):
            if snap.is_file() and not is_symlink_or_junction(snap):
                snapshot_count += 1
                with contextlib.suppress(OSError):
                    base_bytes += snap.stat().st_size
    # Compressed SQLite skeletons for notification and external signal channel definitions
    base_bytes = int(base_bytes * 0.45) + 4 * 1024

    light_patterns = service._workspace_light_patterns()
    ws_light_bytes = 0
    ws_files_bytes = 0
    seen_folders: set[Path] = set()
    for folder in service._owned_workspace_folders().values():
        resolved = folder.resolve()
        if resolved in seen_folders:
            continue
        seen_folders.add(resolved)
        l_bytes, e_bytes = split_workspace_folder_bytes(folder, light_patterns)
        ws_light_bytes += l_bytes
        ws_files_bytes += e_bytes
    base_bytes += ws_light_bytes

    third_party_bytes = 0
    third_party_count = 0
    for item in service.host.catalog.modules.values():
        if item.source == "installed":
            third_party_count += 1
            third_party_bytes += safe_tree_size(item.directory)

    return {
        "baseBytes": base_bytes,
        "workspaceCount": snapshot_count,
        "workspaceFilesBytes": ws_files_bytes,
        "thirdPartyCount": third_party_count,
        "thirdPartyBytes": third_party_bytes,
    }


async def inspect_export(service: MigrationService) -> dict[str, Any]:
    stats = await asyncio.to_thread(estimate_platform_sizes_sync, service)
    notif_channels = await service.host.notifications.channels()
    sig_channels = await service.host.signals.channels()

    extras: list[dict[str, Any]] = []
    if stats["workspaceFilesBytes"] > 0:
        extras.append({
            "owner": "platform",
            "ownerName": "TALYX",
            "id": "workspace_files",
            "title": t("Additional workspace files"),
            "description": t("Personal documents, datasets, and output files stored inside workspace folders."),
            "estimatedBytes": stats["workspaceFilesBytes"],
            "defaultSelected": False,
        })
    if stats["thirdPartyCount"] > 0:
        extras.append({
            "owner": "platform",
            "ownerName": "TALYX",
            "id": "third_party_modules",
            "title": t("Installed third-party module code"),
            "description": t("Bundle local source folders of {count} installed third-party modules.", count=stats["thirdPartyCount"]),
            "estimatedBytes": stats["thirdPartyBytes"],
            "defaultSelected": False,
        })

    modules_out: list[dict[str, Any]] = []
    base_bytes = int(stats["baseBytes"])

    for item, proc in await service._ready_migration_modules():
        try:
            info = await service.host._ask_module(proc, {"t": "migration_inspect_export"}, 30.0)
        except (TimeoutError, ContractError) as exc:
            log.warning("migration_inspect_export failed for %s: %s", item.id, exc)
            continue
        mod_bytes = max(0, int(info.get("estimatedBytes", 0)))
        base_bytes += mod_bytes
        modules_out.append({
            "id": item.id,
            "name": item.manifest["name"],
            "version": item.manifest["version"],
            "source": item.source,
            "formatVersion": int(info.get("formatVersion") or item.contract["migration"]["formatVersion"]),
            "summary": str(info.get("summary") or ""),
            "estimatedBytes": mod_bytes,
        })
        for extra in info.get("extras") or []:
            extras.append({
                "owner": item.id,
                "ownerName": item.manifest["name"],
                "id": extra["id"],
                "title": extra["title"],
                "description": extra.get("description", ""),
                "estimatedBytes": max(0, int(extra.get("estimatedBytes", 0))),
                "defaultSelected": False,
            })

    default_name = f"talyx-config-{timestamp_slug()}.zip"
    default_output = str((service.host.config.user_dir / default_name).resolve())
    return {
        "appVersion": current_version(),
        "platformFormatVersion": service._platform_format_version(),
        "defaultFileName": default_name,
        "defaultOutputPath": default_output,
        "baseEstimatedBytes": base_bytes,
        "workspaceCount": stats["workspaceCount"],
        "notificationChannelCount": len(notif_channels),
        "signalChannelCount": len(sig_channels),
        "thirdPartyModuleCount": stats["thirdPartyCount"],
        "modules": modules_out,
        "extras": extras,
    }


async def build_backup_or_export_zip(
    service: MigrationService,
    output_path: Path,
    selected_extras: dict[str, list[str]],
    *,
    strict_modules: bool = True,
    call=None,
) -> dict[str, Any]:
    stage_dir = service._platform_dir / f".migration-export-{uuid4().hex[:12]}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    platform_extras = sorted(set(selected_extras.get("platform") or []))
    include_ws_files = "workspace_files" in platform_extras
    include_3m = "third_party_modules" in platform_extras
    light_patterns = service._workspace_light_patterns()

    try:
        ready_modules = await service._ready_migration_modules(strict=strict_modules)
        total_steps = 2 + len(ready_modules)
        step = 0
        if call is not None:
            call.progress(step, total_steps, t("Exporting platform settings…"))

        ws_folders_copy = dict(service.host.workspaces.folders)
        folders_root = service.host.workspaces.folders_root.resolve()
        own_ws_folders: dict[str, str] = {}
        for ws_id, raw_folder in ws_folders_copy.items():
            p = Path(raw_folder)
            if p.parent.resolve() == folders_root:
                own_ws_folders[ws_id] = p.name

        def write_platform_stage() -> None:
            p_stage = stage_dir / "platform"
            p_stage.mkdir(parents=True, exist_ok=True)
            for rel in ("settings.json", "modules.json", "module-sources.json"):
                if is_secret_vault_filename(rel):
                    continue
                src = service._platform_dir / rel
                if src.is_file():
                    copy_safe_file(src, p_stage / rel)
            write_json_atomic(p_stage / "workspaces.json", {"opened": {}, "folders": ws_folders_copy})
            snaps_src = service._platform_dir / "snapshots"
            if snaps_src.is_dir():
                copy_safe_tree(snaps_src, p_stage / "snapshots")

            seen_names: set[str] = set()
            for folder_name in sorted(set(own_ws_folders.values())):
                if folder_name in seen_names:
                    continue
                seen_names.add(folder_name)
                src_ws_dir = folders_root / folder_name
                if src_ws_dir.is_dir():
                    copy_workspace_split(
                        src_ws_dir,
                        light_patterns=light_patterns,
                        light_dst=p_stage / "workspaces-light" / folder_name,
                        files_dst=(p_stage / "workspaces-files" / folder_name) if include_ws_files else None,
                    )
            if include_3m:
                for item in sorted(service.host.catalog.modules.values(), key=lambda m: m.id):
                    if item.source == "installed" and item.directory.is_dir():
                        copy_safe_tree(item.directory, p_stage / "installed-modules" / item.id)

        await asyncio.to_thread(write_platform_stage)
        await service.host.notifications.export_skeleton(
            stage_dir / "platform" / "notifications" / "notifications.sqlite"
        )
        await service.host.signals.store.io(
            service.host.signals.store.export_skeleton,
            stage_dir / "platform" / "signals" / "signals.sqlite",
        )
        step += 1

        exported_modules: dict[str, Any] = {}
        for item, proc in ready_modules:
            if call is not None:
                call.progress(step, total_steps, t("Exporting {name}…", name=item.manifest["name"]))
            mod_dest = stage_dir / "modules" / item.id
            mod_extras = sorted(set(selected_extras.get(item.id) or []))
            meta = await service.host._ask_module(
                proc,
                {"t": "migration_export_bundle"},
                MODULE_HOOK_TIMEOUT,
                wire.encode({"destDir": str(mod_dest), "selectedExtras": mod_extras}),
            )
            decl = item.contract["migration"]
            exported_modules[item.id] = {
                "name": item.manifest["name"],
                "version": item.manifest["version"],
                "source": item.source,
                "enabled": item.enabled,
                "formatVersion": int(meta.get("formatVersion") or decl["formatVersion"]),
                "includedExtras": list(meta.get("includedExtras") or []),
                "summary": str(meta.get("summary") or ""),
                "replacePaths": list(decl.get("replacePaths") or []),
                "preservePaths": list(decl.get("preservePaths") or []),
                "extraReplacePaths": dict(decl.get("extraReplacePaths") or {}),
                "metadata": dict(meta.get("metadata") or {}),
            }
            step += 1

        if call is not None:
            call.progress(step, total_steps, t("Packaging configuration archive…"))

        exported_at = now_iso()
        profile = {
            "schemaVersion": SCHEMA_VERSION,
            "sourcePlatform": sys.platform,
            "appVersion": current_version(),
            "exportedAt": exported_at,
            "platformFormatVersion": service._platform_format_version(),
            "sourcePaths": {
                "dataDir": str(service.host.config.data_dir.resolve()),
                "userDir": str(service.host.config.user_dir.resolve()),
                "workspaceFolders": ws_folders_copy,
                "ownWorkspaceFolders": own_ws_folders,
            },
            "includedPlatformExtras": platform_extras,
            "modules": exported_modules,
            "thirdPartyModules": service._third_party_modules_metadata(include_source=include_3m),
        }
        zip_bytes, file_count = await asyncio.to_thread(build_archive_zip, stage_dir, profile, output_path)
        if call is not None:
            call.progress(total_steps, total_steps, t("Export complete"))
        return {
            "outputPath": str(output_path),
            "bytes": zip_bytes,
            "fileCount": file_count,
            "moduleCount": len(exported_modules),
            "exportedAt": exported_at,
        }
    finally:
        await asyncio.to_thread(rmtree_with_retry, stage_dir, ignore_errors=True)
