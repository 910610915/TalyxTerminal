"""Post-import startup finalization: tiered module startup, workspace remapping, post_import hooks, and rollback."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from talyx_sdk import upgrade, wire
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    PostImportContext,
    is_symlink_or_junction,
    is_windows_style_path,
    normalize_path_slash,
)

from ..supervisor import wait_process_ready
from .export import MODULE_HOOK_TIMEOUT, now_iso
from .swap import PENDING_NAME, cleanup_rollback_artifacts

if TYPE_CHECKING:
    from .service import MigrationService

log = logging.getLogger("talyx.migration")

CORE_READY_TIMEOUT = 60.0
THIRD_PARTY_READY_TIMEOUT = 90.0


def _join_source_posix(base: str, *parts: str) -> str:
    """Join legacy source path segments using forward-slash normalization, independent of target OS Path rules."""
    norm = normalize_path_slash(base)
    if not norm:
        return ""
    tail = "/".join(p.strip("/") for p in parts if p)
    return f"{norm}/{tail}" if tail else norm


def _incompatible_platforms_for_manifest(manifest: dict[str, Any], target_platform: str | None = None) -> list[str] | None:
    """Return declared platforms list when ``manifest`` restricts OS platforms and excludes ``target_platform``."""
    raw = manifest.get("platforms")
    if not isinstance(raw, list) or not raw:
        return None
    declared = [str(p).strip() for p in raw if isinstance(p, str) and str(p).strip()]
    if not declared:
        return None
    current = target_platform or sys.platform
    return declared if current not in declared else None


async def _start_core_modules(service: MigrationService, pending: dict[str, Any]) -> bool:
    """Start all enabled official modules and verify each reaches ready; rollback on any failure."""
    host = service.host
    core_items = [
        item for item in sorted(host.catalog.modules.values(), key=lambda m: m.id)
        if item.source == "official" and item.enabled
        and (host.config.only is None or item.id in host.config.only)
    ]
    core_procs = []
    for item in core_items:
        try:
            host.catalog.check_dependencies(
                item.id, item.requires, require_enabled=host.config.only is None
            )
            proc = await host.start_module(item)
            if proc is not None:
                core_procs.append((item, proc))
        except Exception as exc:  # noqa: BLE001
            await service._full_rollback_and_restore(
                pending,
                t("{name} failed to start after import: {reason}", name=item.manifest["name"], reason=str(exc)),
            )
            return False

    for item, proc in core_procs:
        ok, problem = await wait_process_ready(proc, CORE_READY_TIMEOUT)
        if not ok:
            await service._full_rollback_and_restore(
                pending,
                t("{name} failed to start after import: {reason}", name=item.manifest["name"], reason=problem or ""),
            )
            return False
    return True


async def _start_third_party_modules(
    service: MigrationService,
    warnings: list[str],
    topological_order,
) -> None:
    """Start enabled third-party modules in topological order; disable individual failures without rollback."""
    host = service.host
    third_party_map = {
        item.id: item
        for item in host.catalog.modules.values()
        if item.source == "installed" and item.enabled
        and (host.config.only is None or item.id in host.config.only)
    }
    third_party_items = [
        third_party_map[mid] for mid in topological_order(list(third_party_map), host.catalog)
    ]
    for item in third_party_items:
        incompatible_platforms = _incompatible_platforms_for_manifest(item.manifest)
        if incompatible_platforms is not None:
            log.warning(
                "Third-party module %s targets %s (current platform: %s); disabling it without rollback",
                item.id,
                incompatible_platforms,
                sys.platform,
            )
            item.enabled = False
            host.catalog.disabled.add(item.id)
            host.catalog.save_state()
            warnings.append(
                t(
                    "Third-party module {name} is not compatible with this operating system ({platform}) and was disabled.",
                    name=item.manifest["name"],
                    platform=sys.platform,
                )
            )
            continue

        failed_reason: str | None = None
        proc = None
        try:
            host.catalog.check_dependencies(
                item.id, item.requires, require_enabled=host.config.only is None
            )
            proc = await host.start_module(item)
            if proc is not None:
                ok, problem = await wait_process_ready(proc, THIRD_PARTY_READY_TIMEOUT)
                if not ok:
                    failed_reason = problem or t("The module failed to start.")
        except Exception as exc:  # noqa: BLE001
            failed_reason = str(exc)
        if failed_reason is not None:
            log.warning("Third-party module %s failed after import (%s); disabling it without rollback", item.id, failed_reason)
            if proc is not None:
                with contextlib.suppress(Exception):
                    await proc.stop()
                host.supervisor.processes.pop(item.id, None)
            item.enabled = False
            host.catalog.disabled.add(item.id)
            host.catalog.save_state()
            warnings.append(
                t(
                    "Third-party module {name} could not start and was disabled: {reason}",
                    name=item.manifest["name"],
                    reason=failed_reason,
                )
            )

    for skipped_item in list(host.catalog.skipped.values()):
        if skipped_item.source == "installed":
            warnings.append(
                t(
                    "Third-party module {name} could not be loaded: {reason}",
                    name=skipped_item.name,
                    reason=skipped_item.problem,
                )
            )


async def _remap_workspace_folders(
    service: MigrationService,
    source_paths: dict[str, Any],
    unbound_paths: list[dict[str, Any]],
    is_safe_folder_name,
) -> dict[str, str]:
    """Remap owned workspace folders into target ``folders_root`` and unbind missing/forbidden external paths."""
    host = service.host
    own_ws_folders: dict[str, str] = dict(source_paths.get("ownWorkspaceFolders") or {})
    saved_listing = await host.workspaces.list_saved()
    saved_names = {entry["workspaceId"]: entry["name"] for entry in saved_listing["saved"]}
    folders_root = host.workspaces.folders_root.resolve()
    forbidden_roots = (*host.workspaces.private_roots, folders_root)
    target_ws_folders: dict[str, str] = {}
    folders_changed = False

    for ws_id, raw_old in list(host.workspaces.folders.items()):
        if ws_id in own_ws_folders:
            folder_name = own_ws_folders[ws_id]
            new_own: Path | None = None
            if is_safe_folder_name(folder_name):
                candidate_own = (folders_root / folder_name).resolve(strict=False)
                if candidate_own.parent == folders_root and (
                    not candidate_own.exists()
                    or (candidate_own.is_dir() and not is_symlink_or_junction(candidate_own))
                ):
                    new_own = candidate_own
            if new_own is not None:
                new_own.mkdir(parents=True, exist_ok=True)
                new_own_str = str(new_own)
                host.workspaces.folders[ws_id] = new_own_str
                target_ws_folders[ws_id] = new_own_str
                if raw_old != new_own_str:
                    folders_changed = True
                continue
        else:
            resolved_ext: Path | None = None
            if isinstance(raw_old, str) and raw_old:
                norm_old = normalize_path_slash(raw_old)
                if norm_old and is_windows_style_path(norm_old) == (os.name == "nt"):
                    raw_candidate = Path(raw_old)
                    if raw_candidate.is_absolute() and raw_candidate.is_dir():
                        with contextlib.suppress(OSError):
                            candidate_resolved = raw_candidate.resolve(strict=True)
                            if not any(
                                candidate_resolved.is_relative_to(root) or root.is_relative_to(candidate_resolved)
                                for root in forbidden_roots
                            ):
                                resolved_ext = candidate_resolved
            if resolved_ext is not None:
                resolved_str = str(resolved_ext)
                if raw_old != resolved_str:
                    host.workspaces.folders[ws_id] = resolved_str
                    folders_changed = True
                target_ws_folders[ws_id] = resolved_str
                continue

        host.workspaces.folders.pop(ws_id, None)
        folders_changed = True
        unbound_paths.append({
            "owner": "platform",
            "label": saved_names.get(ws_id) or ws_id,
            "oldPath": str(raw_old),
        })

    if folders_changed:
        await host.workspaces.persist()
    return target_ws_folders


async def _run_module_post_imports(
    service: MigrationService,
    pending: dict[str, Any],
    profile: dict[str, Any],
    source_paths: dict[str, Any],
    target_ws_folders: dict[str, str],
    *,
    missing_secrets: list[dict[str, Any]],
    unbound_paths: list[dict[str, Any]],
    paused_items: list[dict[str, Any]],
    warnings: list[str],
    topological_order,
) -> bool:
    """Invoke ``post_import`` on swapped modules in manifest ``requires`` order."""
    host = service.host
    archive_modules = profile.get("modules") or {}
    if isinstance(pending.get("swappedModules"), list):
        swapped_ids = {m for m in pending["swappedModules"] if isinstance(m, str)}
    else:
        skipped_ids = {m.get("id") for m in (pending.get("skippedModules") or []) if isinstance(m, dict)}
        swapped_ids = set(archive_modules) - skipped_ids

    ready_mig_ids = [
        mid for mid, item in host.catalog.modules.items()
        if item.enabled and item.contract.get("migration")
        and (proc := host.supervisor.processes.get(mid)) is not None
        and proc.state == "ready"
        and proc.endpoint is not None
    ]
    source_platform = str(profile.get("sourcePlatform") or "win32")
    source_data_dir = str(source_paths.get("dataDir") or "")
    source_user_dir = str(source_paths.get("userDir") or "")
    source_ws_folders: dict[str, str] = dict(source_paths.get("workspaceFolders") or {})

    for mid in topological_order(ready_mig_ids, host.catalog):
        item = host.catalog.modules[mid]
        proc = host.supervisor.processes[mid]
        archive_meta = archive_modules.get(mid) if isinstance(archive_modules.get(mid), dict) else {}
        if mid not in archive_modules or mid not in swapped_ids:
            continue
        ctx_payload = PostImportContext(
            schemaVersion=int(profile.get("schemaVersion", 1)),
            sourcePlatform=source_platform,
            sourceAppVersion=str(profile.get("appVersion") or ""),
            sourceDataDir=source_data_dir,
            sourceUserDir=source_user_dir,
            sourceModuleDataDir=_join_source_posix(source_data_dir, "modules", mid),
            sourceModuleUserDir=_join_source_posix(source_user_dir, "module-files", mid),
            sourceWorkspaceFolders=source_ws_folders,
            targetWorkspaceFolders=target_ws_folders,
            includedExtras=list(archive_meta.get("includedExtras") or []),
            moduleMetadata=dict(archive_meta.get("metadata") or {}),
            archiveFormatVersion=int(archive_meta.get("formatVersion", upgrade.FIRST)),
            currentFormatVersion=int(item.contract["migration"]["formatVersion"]),
        )
        try:
            part = await host._ask_module(
                proc,
                {"t": "migration_post_import"},
                MODULE_HOOK_TIMEOUT,
                wire.encode(ctx_payload.model_dump(mode="json")),
            )
        except Exception as exc:  # noqa: BLE001
            if item.source == "official":
                await service._full_rollback_and_restore(
                    pending,
                    t("{name} post-import step failed: {reason}", name=item.manifest["name"], reason=str(exc)),
                )
                return False
            log.warning("Third-party module %s post_import failed (%s); disabling it", mid, exc)
            with contextlib.suppress(Exception):
                await proc.stop()
            host.supervisor.processes.pop(mid, None)
            item.enabled = False
            host.catalog.disabled.add(mid)
            host.catalog.save_state()
            warnings.append(
                t(
                    "Third-party module {name} post-import failed and was disabled: {reason}",
                    name=item.manifest["name"],
                    reason=str(exc),
                )
            )
            continue

        if isinstance(part, dict):
            for entry in part.get("missingSecrets") or []:
                missing_secrets.append({**entry, "owner": entry.get("owner") or mid})
            for entry in part.get("unboundPaths") or []:
                unbound_paths.append({**entry, "owner": entry.get("owner") or mid})
            for entry in part.get("pausedItems") or []:
                paused_items.append({**entry, "owner": entry.get("owner") or mid})
            for msg in part.get("warnings") or []:
                warnings.append(str(msg))
    return True


async def _collect_platform_post_import_items(
    service: MigrationService,
    profile: dict[str, Any],
    *,
    missing_secrets: list[dict[str, Any]],
    reinstall_modules: list[dict[str, Any]],
) -> None:
    """Collect platform missing secrets and uninstalled third-party module entries."""
    host = service.host
    for ch in await host.notifications.channels():
        if not ch.get("configured"):
            missing_secrets.append({
                "owner": "platform",
                "title": ch["name"],
                "detail": t("Notification channel credentials need to be re-entered."),
                "settingsTarget": "notifications",
            })
    for ch in await host.signals.channels():
        if not ch.get("configured"):
            missing_secrets.append({
                "owner": "platform",
                "title": ch["name"],
                "detail": t("External signal channel credentials need to be re-entered."),
                "settingsTarget": "external_signals",
            })
    proxy_cfg = await host.read_proxy_settings()
    if proxy_cfg.get("mode") == "custom" and proxy_cfg.get("username") and not proxy_cfg.get("passwordConfigured"):
        missing_secrets.append({
            "owner": "platform",
            "title": t("Local proxy"),
            "detail": t("Proxy password needs to be re-entered."),
            "settingsTarget": "general",
        })

    disabled_changed = False
    for entry in profile.get("thirdPartyModules") or []:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        if mid not in host.catalog.modules and f"installed:{mid}" not in host.catalog.skipped:
            if mid in host.catalog.disabled:
                host.catalog.disabled.discard(mid)
                disabled_changed = True
            host.module_sources.remove(mid)
            reinstall_modules.append({
                "id": mid,
                "name": str(entry.get("name") or mid),
                "version": str(entry.get("version") or ""),
                "repo": entry.get("repo"),
            })
    if disabled_changed:
        host.catalog.save_state()


async def finalize_pending_import(
    service: MigrationService,
    *,
    topological_order,
    is_safe_folder_name,
) -> bool:
    """Start modules with core-vs-third-party rollback policy, run topological ``post_import``, and store report."""
    pending_path = service._platform_dir / PENDING_NAME
    if not pending_path.is_file():
        return True
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        await service._full_rollback_and_restore({}, t("Could not read pending import state: {exc}", exc=exc))
        return False

    profile = pending.get("profile") or {}
    if "previousThirdPartyWarningAccepted" in pending or "acceptThirdPartyWarning" in pending:
        allowed_3m_warning = bool(pending.get("previousThirdPartyWarningAccepted")) or bool(
            pending.get("acceptThirdPartyWarning")
        )
        if service.host.catalog.third_party_warning_accepted != allowed_3m_warning:
            service.host.catalog.third_party_warning_accepted = allowed_3m_warning
            service.host.catalog.save_state()

    warnings: list[str] = []
    missing_secrets: list[dict[str, Any]] = []
    unbound_paths: list[dict[str, Any]] = []
    paused_items: list[dict[str, Any]] = []
    reinstall_modules: list[dict[str, Any]] = []

    if not await _start_core_modules(service, pending):
        return False

    await _start_third_party_modules(service, warnings, topological_order)

    source_paths = profile.get("sourcePaths") or {}
    target_ws_folders = await _remap_workspace_folders(
        service, source_paths, unbound_paths, is_safe_folder_name
    )

    if not await _run_module_post_imports(
        service,
        pending,
        profile,
        source_paths,
        target_ws_folders,
        missing_secrets=missing_secrets,
        unbound_paths=unbound_paths,
        paused_items=paused_items,
        warnings=warnings,
        topological_order=topological_order,
    ):
        return False

    await _collect_platform_post_import_items(
        service,
        profile,
        missing_secrets=missing_secrets,
        reinstall_modules=reinstall_modules,
    )

    report = {
        "id": uuid4().hex,
        "status": "completed",
        "acknowledged": False,
        "completedAt": now_iso(),
        "backupPath": pending.get("backupPath"),
        "error": None,
        "missingSecrets": missing_secrets,
        "reinstallModules": reinstall_modules,
        "unboundPaths": unbound_paths,
        "pausedItems": paused_items,
        "skippedModules": list(pending.get("skippedModules") or []),
        "warnings": warnings,
    }
    service.write_last_report(report)
    await asyncio.to_thread(cleanup_rollback_artifacts, pending, service.host.config.data_dir)
    service.host.modules_changed()
    return True
