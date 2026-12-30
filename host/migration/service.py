"""Host configuration migration orchestrator: export, preflight, backup, swap, reboot, recovery, and post-import."""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from talyx_sdk import upgrade, wire
from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.migration import (
    is_symlink_or_junction,
    paths_overlap,
    validate_migration_path,
)

from .. import catalog as catalog_module
from ..module_packages import normalize_repository_slug, rmtree_with_retry
from ..supervisor import wait_process_ready
from ..zip_safety import WINDOWS_RESERVED_NAMES
from .archive import inspect_and_stage_zip, parse_format_version
from .export import (
    MODULE_HOOK_TIMEOUT as MODULE_HOOK_TIMEOUT,
)
from .export import (
    build_backup_or_export_zip,
    copy_workspace_split,
    estimate_platform_sizes_sync,
    inspect_export,
    split_workspace_folder_bytes,
    timestamp_slug,
)
from .finalize import (
    CORE_READY_TIMEOUT as CORE_READY_TIMEOUT,
)
from .finalize import (
    THIRD_PARTY_READY_TIMEOUT as THIRD_PARTY_READY_TIMEOUT,
)
from .finalize import (
    _incompatible_platforms_for_manifest,
)
from .finalize import (
    finalize_pending_import as _finalize_pending_import,
)
from .swap import (
    BACKUPS_DIR_NAME,
    JOURNAL_NAME,
    LAST_REPORT_NAME,
    PENDING_NAME,
    check_disk_space_for_roots,
    execute_atomic_swap,
    make_rollback_report,
    prune_old_backups,
    rollback_from_journal,
)

if TYPE_CHECKING:
    from ..app import Host

log = logging.getLogger("talyx.migration")

STAGE_TTL_SECONDS = 1800.0

_split_workspace_folder_bytes = split_workspace_folder_bytes
_copy_workspace_split = copy_workspace_split


@dataclass
class _StagedImport:
    token: str
    stage_dir: Path
    archive_path: Path
    profile: dict[str, Any]
    unpacked_bytes: int
    module_specs: dict[str, dict[str, Any]]
    skipped_modules: list[dict[str, Any]]
    contains_third_party_source: bool
    estimated_backup_bytes: int
    estimated_backup_base_bytes: int
    estimated_backup_extras_bytes: int
    compatible: bool
    needs_reextract: bool = False
    created_at: float = field(default_factory=time.monotonic)


def _is_safe_folder_name(name: Any) -> bool:
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or ":" in name or "\x00" in name:
        return False
    if name.endswith((" ", ".")):
        return False
    return name.split(".", 1)[0].upper() not in WINDOWS_RESERVED_NAMES


def _validate_bundled_3m_spec(mod_name: str, meta: dict[str, Any]) -> dict[str, Any]:
    raw_replace = meta.get("replacePaths")
    raw_preserve = meta.get("preservePaths")
    raw_extra = meta.get("extraReplacePaths")
    if raw_replace is not None and not isinstance(raw_replace, list):
        raise ContractError("invalid_input", t("Archive contains invalid migration paths for {name}.", name=mod_name))
    if raw_preserve is not None and not isinstance(raw_preserve, list):
        raise ContractError("invalid_input", t("Archive contains invalid migration paths for {name}.", name=mod_name))
    if raw_extra is not None and not isinstance(raw_extra, dict):
        raise ContractError("invalid_input", t("Archive contains invalid migration paths for {name}.", name=mod_name))
    try:
        replace_paths = [validate_migration_path(p) for p in (raw_replace or [])]
        preserve_paths = [validate_migration_path(p) for p in (raw_preserve or [])]
        extra_paths: dict[str, list[str]] = {}
        for extra_id, paths in (raw_extra or {}).items():
            if not isinstance(extra_id, str) or not extra_id or not isinstance(paths, list):
                raise ValueError("invalid extraReplacePaths")
            extra_paths[extra_id] = [validate_migration_path(p) for p in paths]
    except (TypeError, ValueError) as exc:
        raise ContractError("invalid_input", t("Archive contains invalid migration paths for {name}.", name=mod_name)) from exc

    all_replace = list(replace_paths)
    for paths in extra_paths.values():
        all_replace.extend(paths)
    for idx, first in enumerate(all_replace):
        for second in all_replace[idx + 1 :]:
            if paths_overlap(first, second):
                raise ContractError("invalid_input", t("Archive contains invalid migration paths for {name}.", name=mod_name))
        for kept in preserve_paths:
            if paths_overlap(first, kept):
                raise ContractError("invalid_input", t("Archive contains invalid migration paths for {name}.", name=mod_name))
    return {
        "replacePaths": replace_paths,
        "preservePaths": preserve_paths,
        "extraReplacePaths": extra_paths,
    }


def _skipped_preview(mod_id: str, name: str, archive_ver: int, meta: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "id": mod_id,
        "name": name,
        "status": "skipped",
        "formatVersion": archive_ver,
        "currentFormatVersion": None,
        "willUpgrade": False,
        "includedExtras": list(meta.get("includedExtras") or []),
        "summary": reason,
        "warnings": [],
    }


def topological_module_order(module_ids: list[str], catalog: catalog_module.Catalog) -> list[str]:
    """Order ``module_ids`` so dependencies in manifest ``requires`` always run before their dependents."""
    present = set(module_ids)
    in_degree: dict[str, int] = {mid: 0 for mid in present}
    dependents: dict[str, list[str]] = {mid: [] for mid in present}
    for mid in sorted(present):
        item = catalog.modules.get(mid)
        if item is None:
            continue
        for dep in sorted(item.requires):
            if dep in present and dep != mid:
                dependents[dep].append(mid)
                in_degree[mid] += 1
    heap = [mid for mid, deg in in_degree.items() if deg == 0]
    heapq.heapify(heap)
    ordered: list[str] = []
    while heap:
        current = heapq.heappop(heap)
        ordered.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(heap, nxt)
    if len(ordered) < len(present):
        remaining = sorted(present - set(ordered))
        log.warning("Fallback ordering for remaining modules during post_import: %s", remaining)
        ordered.extend(remaining)
    return ordered


class MigrationService:
    """Manages configuration export, preflight inspection, automatic backup, atomic import, and post-import recovery."""

    def __init__(self, host: Host):
        self.host = host
        self._lock = asyncio.Lock()
        self._staged: dict[str, _StagedImport] = {}
        self._platform_dir = host.config.data_dir / "platform"
        self._backups_dir = self._platform_dir / BACKUPS_DIR_NAME
        self._last_report_path = self._platform_dir / LAST_REPORT_NAME

    def cleanup_stale_dirs(self) -> None:
        """Remove leftover export/import staging directories and orphan post-commit markers on Host startup."""
        if not self._platform_dir.is_dir():
            return
        for entry in sorted(self._platform_dir.iterdir()):
            if entry.is_dir() and entry.name.startswith((".migration-stage-", ".migration-export-")):
                rmtree_with_retry(entry, ignore_errors=True)
        pending = self._platform_dir / PENDING_NAME
        journal = self._platform_dir / JOURNAL_NAME
        if pending.is_file() and not journal.is_file():
            with contextlib.suppress(OSError):
                pending.unlink(missing_ok=True)

    def _sweep_staged(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, item in self._staged.items() if now - item.created_at > STAGE_TTL_SECONDS]
        for tok in expired:
            self._discard_staged(tok)

    def _discard_staged(self, token: str) -> None:
        item = self._staged.pop(token, None)
        if item is not None:
            rmtree_with_retry(item.stage_dir, ignore_errors=True)

    def close(self) -> None:
        for tok in list(self._staged):
            self._discard_staged(tok)

    def _workspace_light_patterns(self) -> tuple[str, ...]:
        patterns: list[str] = []
        for item in self.host.catalog.modules.values():
            decl = item.contract.get("migration")
            if isinstance(decl, dict):
                patterns.extend(decl.get("workspaceLightPaths") or [])
        return tuple(dict.fromkeys(patterns))

    def _owned_workspace_folders(self) -> dict[str, Path]:
        folders_root = self.host.workspaces.folders_root.resolve()
        owned: dict[str, Path] = {}
        for ws_id, raw_path in self.host.workspaces.folders.items():
            candidate = Path(raw_path)
            if candidate.parent.resolve() == folders_root and candidate.is_dir() and not is_symlink_or_junction(candidate):
                owned[ws_id] = candidate
        return owned

    def _third_party_modules_metadata(self, *, include_source: bool) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in sorted(self.host.catalog.modules.values(), key=lambda m: m.id):
            if item.source != "installed":
                continue
            stored = self.host.module_sources.get(item.id)
            repo = (stored.repo if stored else None) or normalize_repository_slug(item.manifest.get("repository"))
            rows.append({
                "id": item.id,
                "name": item.manifest["name"],
                "version": item.manifest["version"],
                "repo": repo,
                "sourceType": stored.sourceType if stored else "local",
                "sourceKind": stored.sourceKind if stored else None,
                "installedRef": stored.installedRef if stored else None,
                "includedSource": include_source,
            })
        return rows

    def _active_mcp_write_calls(self) -> int:
        count = 0
        for call in self.host.router.calls.values():
            if call.caller.get("origin") == "ai" and set(call.effects) - {"read"}:
                count += 1
        return count

    def import_readiness(self) -> dict[str, Any]:
        open_workspaces = [
            {"workspaceId": w["workspaceId"], "name": w["name"], "unsaved": w.get("unsaved")}
            for w in self.host.workspaces.list_open()
        ]
        return {
            "openWorkspaces": open_workspaces,
            "activeMcpSessionCount": len(self.host.mcp.sessions),
            "activeMcpWriteCalls": self._active_mcp_write_calls(),
        }

    def _estimate_platform_sizes_sync(self) -> dict[str, Any]:
        return estimate_platform_sizes_sync(self)

    def _platform_format_version(self) -> int:
        from ..app import PLATFORM_FORMAT
        return PLATFORM_FORMAT

    async def _ready_migration_modules(self, *, strict: bool = False) -> list[tuple[catalog_module.Installed, Any]]:
        pairs: list[tuple[catalog_module.Installed, Any]] = []
        for mid in sorted(self.host.catalog.modules):
            item = self.host.catalog.modules[mid]
            if not item.enabled or not item.contract.get("migration"):
                continue
            if self.host.config.only is not None and mid not in self.host.config.only:
                continue
            proc = self.host.supervisor.processes.get(mid)
            if proc is not None and proc.state == "starting":
                await wait_process_ready(proc, 30.0)
            if proc is not None and proc.state == "ready" and proc.endpoint is not None:
                pairs.append((item, proc))
            elif strict:
                raise ContractError(
                    "unavailable",
                    t("{name} is not running; fix or disable it before exporting.", name=item.manifest["name"]),
                )
        return pairs

    # ── 1 & 2. Export inspection and packaging ───────────────────────────

    async def inspect_export(self) -> dict[str, Any]:
        return await inspect_export(self)

    def _validate_output_path(self, raw_path: str) -> Path:
        path = Path(raw_path.strip()).expanduser()
        if not path.is_absolute():
            raise ContractError("invalid_input", t("Choose an absolute file path ending in .zip."))
        if path.suffix.lower() != ".zip":
            raise ContractError("invalid_input", t("Configuration export filename must end in .zip."))
        resolved = path.resolve(strict=False)
        if resolved.is_dir():
            raise ContractError("invalid_input", t("Output path points to a directory."))
        for parent in resolved.parents:
            if parent.name.startswith((".migration-stage-", ".migration-export-", ".migration-rollback-")):
                raise ContractError("invalid_input", t("Output path cannot be inside a temporary migration folder."))
        return resolved

    async def _build_backup_or_export_zip(
        self,
        output_path: Path,
        selected_extras: dict[str, list[str]],
        *,
        strict_modules: bool = True,
        call=None,
    ) -> dict[str, Any]:
        return await build_backup_or_export_zip(
            self, output_path, selected_extras, strict_modules=strict_modules, call=call
        )

    async def export_config(self, output_path: str, selected_extras: dict[str, list[str]], call) -> dict[str, Any]:
        resolved = self._validate_output_path(output_path)
        async with self._lock:
            return await self._build_backup_or_export_zip(resolved, selected_extras, strict_modules=True, call=call)

    # ── 3. Import preflight inspection ───────────────────────────────────

    def _validate_staged_third_party_dir(
        self, stage_dir: Path, included_platform_extras: list[str]
    ) -> set[str]:
        staged_3m_dir = stage_dir / "platform" / "installed-modules"
        if staged_3m_dir.exists() and "third_party_modules" not in included_platform_extras:
            raise ContractError(
                "invalid_input",
                t("Archive contains third-party module files without declaring them in the manifest."),
            )
        bundled_3m_ids: set[str] = set()
        if "third_party_modules" in included_platform_extras and staged_3m_dir.exists():
            if not staged_3m_dir.is_dir():
                raise ContractError("invalid_input", t("Archive contains invalid third-party module entries."))
            for entry in sorted(staged_3m_dir.iterdir()):
                if not entry.is_dir() or entry.name.startswith(".") or not _is_safe_folder_name(entry.name):
                    raise ContractError(
                        "invalid_input",
                        t("Archive contains an invalid third-party module entry: {name}", name=entry.name),
                    )
                existing = self.host.catalog.modules.get(entry.name)
                if existing is not None and existing.source == "official":
                    raise ContractError(
                        "invalid_input",
                        t("Archive third-party module '{name}' collides with an official module.", name=entry.name),
                    )
                bundled_3m_ids.add(entry.name)
        return bundled_3m_ids

    async def _inspect_archive_modules(
        self,
        stage_dir: Path,
        archive_modules: dict[str, Any],
        bundled_3m_ids: set[str],
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str], bool]:
        module_specs: dict[str, dict[str, Any]] = {}
        module_previews: list[dict[str, Any]] = []
        skipped_modules: list[dict[str, Any]] = []
        warnings: list[str] = []
        compatible = True

        staged_disabled: set[str] = set()
        staged_modules_json = stage_dir / "platform" / "modules.json"
        if staged_modules_json.is_file():
            with contextlib.suppress(OSError, ValueError):
                raw_mods = json.loads(staged_modules_json.read_text(encoding="utf-8"))
                if isinstance(raw_mods, dict) and isinstance(raw_mods.get("disabled"), list):
                    staged_disabled = {m for m in raw_mods["disabled"] if isinstance(m, str)}

        for mod_id in sorted(archive_modules):
            if not _is_safe_folder_name(mod_id):
                raise ContractError(
                    "invalid_input",
                    t("Archive contains an invalid module identifier: {name}", name=str(mod_id)),
                )
            meta = archive_modules[mod_id]
            if not isinstance(meta, dict):
                continue
            mod_name = str(meta.get("name") or mod_id)
            archive_ver = parse_format_version(meta.get("formatVersion", upgrade.FIRST), mod_name)
            installed = self.host.catalog.modules.get(mod_id)

            if installed is None and mod_id in bundled_3m_ids:
                module_specs[mod_id] = _validate_bundled_3m_spec(mod_name, meta)
                bundled_warnings: list[str] = []
                staged_manifest = stage_dir / "platform" / "installed-modules" / mod_id / "talyx.module.json"
                if staged_manifest.is_file():
                    with contextlib.suppress(OSError, ValueError):
                        raw_manifest = json.loads(staged_manifest.read_text(encoding="utf-8"))
                        if isinstance(raw_manifest, dict) and _incompatible_platforms_for_manifest(raw_manifest):
                            bundled_warnings.append(
                                t(
                                    "Third-party module {name} is not compatible with this operating system ({platform}) and will be disabled after import.",
                                    name=mod_name,
                                    platform=sys.platform,
                                )
                            )
                module_previews.append({
                    "id": mod_id,
                    "name": mod_name,
                    "status": "bundled",
                    "formatVersion": archive_ver,
                    "currentFormatVersion": archive_ver,
                    "willUpgrade": False,
                    "includedExtras": list(meta.get("includedExtras") or []),
                    "summary": str(meta.get("summary") or ""),
                    "warnings": bundled_warnings,
                })
                warnings.extend(bundled_warnings)
                continue

            if installed is None:
                reason = t("Not installed on this computer")
                skipped_modules.append({"id": mod_id, "name": mod_name, "reason": reason})
                module_previews.append(_skipped_preview(mod_id, mod_name, archive_ver, meta, reason))
                continue

            if not installed.enabled:
                enabled_in_archive = mod_id not in staged_disabled
                if not (installed.source == "official" and enabled_in_archive):
                    reason = t("Disabled on this computer")
                    skipped_modules.append({"id": mod_id, "name": installed.manifest["name"], "reason": reason})
                    module_previews.append(_skipped_preview(mod_id, installed.manifest["name"], archive_ver, meta, reason))
                    continue

            mig_decl = installed.contract.get("migration")
            if not isinstance(mig_decl, dict):
                reason = t("This version of {name} does not declare configuration migration", name=installed.manifest["name"])
                skipped_modules.append({"id": mod_id, "name": installed.manifest["name"], "reason": reason})
                module_previews.append(_skipped_preview(mod_id, installed.manifest["name"], archive_ver, meta, reason))
                continue

            current_ver = int(mig_decl.get("formatVersion", upgrade.FIRST))
            if archive_ver > current_ver:
                raise ContractError(
                    "data_too_new",
                    t(
                        "{name} data in this archive was written by a newer TALYX (format {stored}; this version reads up to {current}). "
                        "Upgrade TALYX first before importing.",
                        name=installed.manifest["name"],
                        stored=archive_ver,
                        current=current_ver,
                    ),
                )

            mod_stage_dir = stage_dir / "modules" / mod_id
            mod_warnings: list[str] = []
            mod_summary = str(meta.get("summary") or "")
            will_upgrade = archive_ver < current_ver
            proc = self.host.supervisor.processes.get(mod_id)
            if proc is not None and proc.state == "starting":
                await wait_process_ready(proc, 30.0)
            if proc is not None and proc.state == "ready" and proc.endpoint is not None:
                checked = await self.host._ask_module(
                    proc,
                    {"t": "migration_inspect_import"},
                    30.0,
                    wire.encode({"srcDir": str(mod_stage_dir), "meta": meta}),
                )
                if not checked.get("compatible", True):
                    compatible = False
                if checked.get("summary"):
                    mod_summary = str(checked["summary"])
                will_upgrade = bool(checked.get("willUpgrade", will_upgrade))
                mod_warnings = [str(w) for w in (checked.get("warnings") or [])]
            else:
                compatible = False
                if not installed.enabled:
                    mod_warnings.append(
                        t(
                            "{name} is currently disabled and not running; enable it before importing so its archive data can be validated.",
                            name=installed.manifest["name"],
                        )
                    )
                else:
                    state_label = proc.state if proc is not None else "stopped"
                    problem = (proc.problem if proc is not None else None) or ""
                    if problem:
                        mod_warnings.append(
                            t(
                                "{name} is not running ({state}: {problem}); fix or restart it before importing so its archive data can be validated.",
                                name=installed.manifest["name"],
                                state=state_label,
                                problem=problem,
                            )
                        )
                    else:
                        mod_warnings.append(
                            t(
                                "{name} is not running ({state}); fix or restart it before importing so its archive data can be validated.",
                                name=installed.manifest["name"],
                                state=state_label,
                            )
                        )

            module_specs[mod_id] = {
                "replacePaths": list(mig_decl.get("replacePaths") or []),
                "preservePaths": list(mig_decl.get("preservePaths") or []),
                "extraReplacePaths": dict(mig_decl.get("extraReplacePaths") or {}),
            }
            module_previews.append({
                "id": mod_id,
                "name": installed.manifest["name"],
                "status": "upgrade" if will_upgrade else "ready",
                "formatVersion": archive_ver,
                "currentFormatVersion": current_ver,
                "willUpgrade": will_upgrade,
                "includedExtras": list(meta.get("includedExtras") or []),
                "summary": mod_summary,
                "warnings": mod_warnings,
            })
            warnings.extend(mod_warnings)

        return module_specs, module_previews, skipped_modules, warnings, compatible

    async def inspect_import(self, path: str) -> dict[str, Any]:
        self._sweep_staged()
        archive_path = Path(path.strip()).expanduser()
        if not archive_path.is_file():
            raise ContractError("not_found", t("Configuration archive does not exist: {path}", path=path))
        token = uuid4().hex
        stage_dir = self._platform_dir / f".migration-stage-{token}"
        try:
            profile, unpacked_bytes = await asyncio.to_thread(inspect_and_stage_zip, archive_path, stage_dir)
            archive_platform_ver = parse_format_version(profile.get("platformFormatVersion", upgrade.FIRST), "platform")
            current_platform_ver = self._platform_format_version()
            if archive_platform_ver > current_platform_ver:
                raise ContractError(
                    "data_too_new",
                    t(
                        "This archive was exported by a newer TALYX (platform format {stored}; this version reads up to {current}). "
                        "Upgrade TALYX first before importing.",
                        stored=archive_platform_ver,
                        current=current_platform_ver,
                    ),
                )

            included_platform_extras = list(profile.get("includedPlatformExtras") or [])
            bundled_3m_ids = self._validate_staged_third_party_dir(stage_dir, included_platform_extras)
            contains_3m_source = bool(bundled_3m_ids)

            raw_modules = profile.get("modules")
            if raw_modules is not None and not isinstance(raw_modules, dict):
                raise ContractError("invalid_input", t("The archive manifest contains an invalid modules field."))
            archive_modules: dict[str, Any] = raw_modules or {}

            module_specs, module_previews, skipped_modules, warnings, compatible = await self._inspect_archive_modules(
                stage_dir, archive_modules, bundled_3m_ids
            )

            backup_extras: dict[str, list[str]] = {"platform": list(included_platform_extras)}
            for mod_id, meta in archive_modules.items():
                if isinstance(meta, dict) and meta.get("includedExtras"):
                    backup_extras[mod_id] = list(meta["includedExtras"])
            backup_base_bytes, backup_extras_bytes = await self._estimate_backup_breakdown(backup_extras)
            estimated_backup_bytes = backup_base_bytes + backup_extras_bytes
            disk_roots = (self.host.config.data_dir, self.host.config.user_dir)
            required_disk = self._required_disk_bytes(backup_base_bytes, backup_extras_bytes, unpacked_bytes)
            free_bytes, sufficient_space = await asyncio.to_thread(
                check_disk_space_for_roots, disk_roots, required_disk
            )
            if not sufficient_space:
                warnings.append(t("Not enough free disk space for automatic backup and extraction."))

            open_workspaces = [
                {"workspaceId": w["workspaceId"], "name": w["name"], "unsaved": w.get("unsaved")}
                for w in self.host.workspaces.list_open()
            ]
            current_saved = await self.host.workspaces.list_saved()

            staged = _StagedImport(
                token=token,
                stage_dir=stage_dir,
                archive_path=archive_path.resolve(),
                profile=profile,
                unpacked_bytes=unpacked_bytes,
                module_specs=module_specs,
                skipped_modules=skipped_modules,
                contains_third_party_source=contains_3m_source,
                estimated_backup_bytes=estimated_backup_bytes,
                estimated_backup_base_bytes=backup_base_bytes,
                estimated_backup_extras_bytes=backup_extras_bytes,
                compatible=compatible,
            )
            self._staged[token] = staged
            return {
                "stagingToken": token,
                "schemaVersion": int(profile.get("schemaVersion", 1)),
                "appVersion": str(profile.get("appVersion") or ""),
                "exportedAt": str(profile.get("exportedAt") or ""),
                "platformFormatVersion": archive_platform_ver,
                "currentPlatformFormatVersion": current_platform_ver,
                "willUpgradePlatform": archive_platform_ver < current_platform_ver,
                "compatible": compatible and sufficient_space,
                "includedPlatformExtras": included_platform_extras,
                "modules": module_previews,
                "skippedModules": skipped_modules,
                "containsThirdPartySource": contains_3m_source,
                "thirdPartyModules": list(profile.get("thirdPartyModules") or []),
                "openWorkspaces": open_workspaces,
                "currentWorkspaceCount": len(current_saved["saved"]),
                "activeMcpSessionCount": len(self.host.mcp.sessions),
                "activeMcpWriteCalls": self._active_mcp_write_calls(),
                "estimatedBackupBytes": estimated_backup_bytes,
                "estimatedUnpackedBytes": unpacked_bytes,
                "freeDiskBytes": free_bytes,
                "sufficientSpace": sufficient_space,
                "warnings": warnings,
            }
        except BaseException:
            await asyncio.to_thread(rmtree_with_retry, stage_dir, ignore_errors=True)
            raise

    async def _estimate_backup_breakdown(self, selected_extras: dict[str, list[str]]) -> tuple[int, int]:
        inspection = await self.inspect_export()
        base = int(inspection["baseEstimatedBytes"])
        extras_total = 0
        chosen = {(owner, eid) for owner, eids in selected_extras.items() for eid in eids}
        for extra in inspection["extras"]:
            if (extra["owner"], extra["id"]) in chosen:
                extras_total += int(extra["estimatedBytes"])
        return base, extras_total

    async def _estimate_backup_bytes(self, selected_extras: dict[str, list[str]]) -> int:
        base, extras_total = await self._estimate_backup_breakdown(selected_extras)
        return base + extras_total

    @staticmethod
    def _required_disk_bytes(backup_base_bytes: int, backup_extras_bytes: int, unpacked_bytes: int) -> int:
        """Estimate 1x peak working bytes before check_disk_space applies its 2x safety factor.

        Base bytes are mostly compressed SQLite (~0.18x of raw), while extras and unpacked_bytes are already uncompressed.
        """
        return backup_base_bytes * 2 + backup_extras_bytes + unpacked_bytes

    async def _ensure_stage_dir_ready(self, staged: _StagedImport) -> None:
        if not staged.needs_reextract and staged.stage_dir.is_dir():
            return
        if not staged.archive_path.is_file():
            self._staged.pop(staged.token, None)
            raise ContractError(
                "not_found",
                t("The inspected configuration package is no longer available; inspect the archive again."),
            )
        fresh_stage = self._platform_dir / f".migration-stage-{uuid4().hex}"
        try:
            fresh_profile, fresh_unpacked = await asyncio.to_thread(
                inspect_and_stage_zip, staged.archive_path, fresh_stage
            )
            if fresh_profile != staged.profile:
                raise ContractError(
                    "conflict",
                    t("The configuration archive changed on disk since inspection; inspect the archive again."),
                )
        except BaseException:
            await asyncio.to_thread(rmtree_with_retry, fresh_stage, ignore_errors=True)
            raise
        old_stage = staged.stage_dir
        staged.stage_dir = fresh_stage
        staged.unpacked_bytes = fresh_unpacked
        staged.needs_reextract = False
        if old_stage != fresh_stage and old_stage.exists():
            await asyncio.to_thread(rmtree_with_retry, old_stage, ignore_errors=True)

    # ── 4. apply_import (task=True) ──────────────────────────────────────

    async def apply_import(
        self,
        staging_token: str,
        *,
        accept_third_party_warning: bool = False,
        call=None,
    ) -> dict[str, Any]:
        self._sweep_staged()
        if self._lock.locked():
            raise ContractError("conflict", t("Another configuration migration is already in progress."))
        async with self._lock:
            staged = self._staged.get(staging_token)
            if staged is None or (not staged.needs_reextract and not staged.stage_dir.is_dir()):
                self._staged.pop(staging_token, None)
                raise ContractError(
                    "not_found",
                    t("The inspected configuration package has expired; inspect the archive again."),
                )
            if not staged.compatible:
                raise ContractError(
                    "invalid_input",
                    t("This configuration archive is not compatible with this computer."),
                )
            if staged.contains_third_party_source and not accept_third_party_warning:
                raise ContractError(
                    "invalid_input",
                    t("Confirm the third-party module code warning before importing this archive."),
                )
            if self.host.workspaces.list_open():
                raise ContractError(
                    "conflict",
                    t("Close all open workspaces before importing a configuration archive."),
                )
            if self._active_mcp_write_calls() > 0:
                raise ContractError(
                    "conflict",
                    t("Wait for active external AI write operations to finish before importing."),
                )

            required = self._required_disk_bytes(
                staged.estimated_backup_base_bytes,
                staged.estimated_backup_extras_bytes,
                staged.unpacked_bytes,
            )
            disk_roots = (self.host.config.data_dir, self.host.config.user_dir)
            free_bytes, sufficient = await asyncio.to_thread(check_disk_space_for_roots, disk_roots, required)
            if not sufficient:
                raise ContractError(
                    "insufficient_space",
                    t(
                        "Not enough free disk space ({free} MB free; at least {need} MB required for automatic backup and import).",
                        free=free_bytes // (1024 * 1024),
                        need=(required * 2) // (1024 * 1024),
                    ),
                )

            await self._ensure_stage_dir_ready(staged)

            if call is not None:
                call.progress(1, 5, t("Backing up current configuration…"))
            self._backups_dir.mkdir(parents=True, exist_ok=True)
            backup_path = self._backups_dir / f"pre-import-{timestamp_slug()}.zip"
            if backup_path.exists():
                backup_path = self._backups_dir / f"pre-import-{timestamp_slug()}-{uuid4().hex[:6]}.zip"

            backup_extras: dict[str, list[str]] = {
                "platform": list(staged.profile.get("includedPlatformExtras") or []),
            }
            for mod_id, meta in (staged.profile.get("modules") or {}).items():
                if isinstance(meta, dict) and meta.get("includedExtras"):
                    backup_extras[mod_id] = list(meta["includedExtras"])
            await self._build_backup_or_export_zip(backup_path, backup_extras, strict_modules=False)
            await asyncio.to_thread(prune_old_backups, self._backups_dir)

            light_patterns = self._workspace_light_patterns()
            previous_3m_accepted = self.host.catalog.third_party_warning_accepted

            async def _commit_swap() -> dict[str, Any]:
                if call is not None:
                    call.progress(2, 5, t("Stopping running modules…"))
                for task in (
                    self.host.update_checks,
                    self.host.module_update_checks,
                    self.host.updates.checking,
                    self.host.updates.downloading,
                ):
                    if task is not None and not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                for session_id in list(self.host.mcp.sessions):
                    with contextlib.suppress(Exception):
                        await self.host.mcp.disconnect_session(session_id)

                await self.host.stop_runtime_services()

                if call is not None:
                    call.progress(3, 5, t("Replacing configuration files…"))
                # execute_atomic_swap moves files out of stage_dir; mark needs_reextract so retry re-extracts safely.
                staged.needs_reextract = True
                try:
                    await asyncio.to_thread(
                        execute_atomic_swap,
                        data_dir=self.host.config.data_dir,
                        user_dir=self.host.config.user_dir,
                        stage_dir=staged.stage_dir,
                        profile=staged.profile,
                        module_specs=staged.module_specs,
                        backup_path=backup_path,
                        skipped_modules=staged.skipped_modules,
                        light_patterns=light_patterns,
                        accept_third_party_warning=accept_third_party_warning,
                        previous_third_party_warning_accepted=previous_3m_accepted,
                    )
                except BaseException:
                    await asyncio.to_thread(rmtree_with_retry, staged.stage_dir, ignore_errors=True)
                    await self.host.reload_platform_state_after_rollback()
                    raise
                self._staged.pop(staging_token, None)
                await asyncio.to_thread(rmtree_with_retry, staged.stage_dir, ignore_errors=True)

                can_auto_restart = self.host.can_restart()
                if call is not None:
                    call.progress(
                        4,
                        5,
                        t("Restarting background service…") if can_auto_restart else t("Configuration applied; restart required"),
                    )
                if can_auto_restart:
                    loop = asyncio.get_running_loop()
                    loop.call_later(0.35, self.host.request_restart)
                if call is not None:
                    call.progress(5, 5, t("Configuration applied"))
                return {
                    "backupPath": str(backup_path),
                    "restarted": can_auto_restart,
                    "restartMode": "auto" if can_auto_restart else "manual",
                    "skippedModules": staged.skipped_modules,
                }

            commit_task = asyncio.create_task(_commit_swap())
            while not commit_task.done():
                try:
                    await asyncio.shield(commit_task)
                except asyncio.CancelledError:
                    pass
            return commit_task.result()

    # ── 5. Startup post-import finalization & report state ───────────────

    def has_pending_import(self) -> bool:
        return (self._platform_dir / PENDING_NAME).is_file() and (self._platform_dir / JOURNAL_NAME).is_file()

    def write_last_report(self, report: dict[str, Any]) -> None:
        write_json_atomic(self._last_report_path, report)

    def read_last_report(self) -> dict[str, Any] | None:
        if not self._last_report_path.is_file():
            return None
        try:
            data = json.loads(self._last_report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def acknowledge_last_report(self) -> dict[str, Any] | None:
        current = self.read_last_report()
        if current is None:
            return None
        current["acknowledged"] = True
        self.write_last_report(current)
        return current

    async def _full_rollback_and_restore(self, pending: dict[str, Any], reason: str) -> None:
        log.error("Core startup/post-import failed after configuration import (%s); rolling back completely", reason)
        journal_path = Path(pending.get("journalPath") or (self._platform_dir / JOURNAL_NAME))
        backup_path = pending.get("backupPath")
        await self.host.stop_runtime_services()
        restored_backup = await asyncio.to_thread(rollback_from_journal, journal_path)
        report = make_rollback_report(
            backup_path=backup_path or restored_backup,
            error=reason,
            skipped_modules=list(pending.get("skippedModules") or []),
        )
        self.write_last_report(report)
        await self.host.reload_platform_state_after_rollback()

    async def finalize_pending_import(self) -> bool:
        return await _finalize_pending_import(
            self,
            topological_order=topological_module_order,
            is_safe_folder_name=_is_safe_folder_name,
        )
