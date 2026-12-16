"""Platform configuration export/import migration declarations."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, module

# ── configuration migration ──────────────────────────────────────────────────

class MigrationExtraInfo(Model):
    owner: str
    ownerName: str
    id: str
    title: str
    description: str
    estimatedBytes: int
    defaultSelected: bool


class MigrationModuleExportInfo(Model):
    id: str
    name: str
    version: str
    source: Literal["official", "installed"]
    formatVersion: int
    summary: str
    estimatedBytes: int


class MigrationExportInspectOutput(Model):
    appVersion: str
    platformFormatVersion: int
    defaultFileName: str
    defaultOutputPath: str
    baseEstimatedBytes: int
    workspaceCount: int
    notificationChannelCount: int
    signalChannelCount: int
    thirdPartyModuleCount: int
    modules: list[MigrationModuleExportInfo]
    extras: list[MigrationExtraInfo]


class MigrationExportInput(Model):
    outputPath: Annotated[str, Field(min_length=1, max_length=1000)]
    selectedExtras: dict[str, list[str]] = Field(default_factory=dict)


class MigrationExportOutput(Model):
    outputPath: str
    bytes: int
    fileCount: int
    moduleCount: int
    exportedAt: str


class MigrationInspectImportInput(Model):
    path: Annotated[str, Field(min_length=1, max_length=1000)]


class MigrationModuleImportPreview(Model):
    id: str
    name: str
    status: Literal["ready", "upgrade", "bundled", "skipped"]
    formatVersion: int
    currentFormatVersion: int | None = None
    willUpgrade: bool
    includedExtras: list[str]
    summary: str
    warnings: list[str]


class MigrationSkippedModule(Model):
    id: str
    name: str
    reason: str


class MigrationThirdPartySummary(Model):
    id: str
    name: str
    version: str
    repo: str | None = None
    sourceType: str = "local"
    sourceKind: str | None = None
    installedRef: str | None = None
    includedSource: bool = False


class MigrationOpenWorkspace(Model):
    workspaceId: str
    name: str | None = None
    unsaved: bool | None = None


class MigrationInspectImportOutput(Model):
    stagingToken: str
    schemaVersion: int
    appVersion: str
    exportedAt: str
    platformFormatVersion: int
    currentPlatformFormatVersion: int
    willUpgradePlatform: bool
    compatible: bool
    includedPlatformExtras: list[str]
    modules: list[MigrationModuleImportPreview]
    skippedModules: list[MigrationSkippedModule]
    containsThirdPartySource: bool
    thirdPartyModules: list[MigrationThirdPartySummary]
    openWorkspaces: list[MigrationOpenWorkspace]
    currentWorkspaceCount: int
    activeMcpSessionCount: int
    activeMcpWriteCalls: int
    estimatedBackupBytes: int
    estimatedUnpackedBytes: int
    freeDiskBytes: int
    sufficientSpace: bool
    warnings: list[str]


class MigrationApplyImportInput(Model):
    stagingToken: Annotated[str, Field(min_length=1, max_length=120)]
    acceptThirdPartyWarning: bool = False


class MigrationApplyImportOutput(Model):
    backupPath: str
    restarted: bool
    restartMode: Literal["auto", "manual"]
    skippedModules: list[MigrationSkippedModule]


class MigrationMissingSecret(Model):
    owner: str
    title: str
    detail: str
    settingsTarget: str | None = None


class MigrationReinstallModule(Model):
    id: str
    name: str
    version: str
    repo: str | None = None


class MigrationUnboundPath(Model):
    owner: str
    label: str
    oldPath: str


class MigrationPausedItem(Model):
    owner: str
    count: int
    label: str


class MigrationReport(Model):
    id: str
    status: Literal["completed", "rolled_back"]
    acknowledged: bool
    completedAt: str | None = None
    backupPath: str | None = None
    error: str | None = None
    missingSecrets: list[MigrationMissingSecret]
    reinstallModules: list[MigrationReinstallModule]
    unboundPaths: list[MigrationUnboundPath]
    pausedItems: list[MigrationPausedItem]
    skippedModules: list[MigrationSkippedModule]
    warnings: list[str]


class MigrationImportReadinessOutput(Model):
    openWorkspaces: list[MigrationOpenWorkspace]
    activeMcpSessionCount: int
    activeMcpWriteCalls: int


class MigrationLastReportOutput(Model):
    report: MigrationReport | None = None


@module.action("migration.inspect_export", effects=["read"], callers=["user"])
async def migration_inspect_export(input: Empty, call) -> MigrationExportInspectOutput:
    """Inspect mandatory lightweight configuration and optional heavy items with estimated sizes before export."""
    return await s.HOST.migration.inspect_export()


@module.action("migration.export", effects=["write"], task=True, callers=["user"])
async def migration_export(input: MigrationExportInput, call) -> MigrationExportOutput:
    """Export platform and module configuration (excluding secrets and caches) to a ZIP archive."""
    return await s.HOST.migration.export_config(input.outputPath, input.selectedExtras, call)


@module.action("migration.inspect_import", effects=["read"], callers=["user"], errors=["not_found", "invalid_input", "data_too_new"])
async def migration_inspect_import(input: MigrationInspectImportInput, call) -> MigrationInspectImportOutput:
    """Validate a configuration archive (ZIP safety, SHA-256, cross-version checks) and return a staged preview."""
    return await s.HOST.migration.inspect_import(input.path)


@module.action("migration.import_readiness", effects=["read"], callers=["user"])
async def migration_import_readiness(input: Empty, call) -> MigrationImportReadinessOutput:
    """Refresh live open workspaces and active external AI write operations before applying an import."""
    return s.HOST.migration.import_readiness()


@module.action(
    "migration.apply_import",
    effects=["write", "delete", "code"],
    task=True,
    callers=["user"],
    errors=["not_found", "invalid_input", "conflict", "insufficient_space", "unavailable"],
)
async def migration_apply_import(input: MigrationApplyImportInput, call) -> MigrationApplyImportOutput:
    """Automatically back up current configuration, atomically replace files from a staged archive, and restart the Host."""
    return await s.HOST.migration.apply_import(
        input.stagingToken,
        accept_third_party_warning=input.acceptThirdPartyWarning,
        call=call,
    )


@module.action("migration.last_report", effects=["read"], callers=["user"])
async def migration_last_report(input: Empty, call) -> MigrationLastReportOutput:
    """Read the latest post-import report (checklist of missing secrets, paused items, unbound paths, or rollback notice)."""
    return {"report": s.HOST.migration.read_last_report()}


@module.action("migration.acknowledge_report", effects=["write"], callers=["user"])
async def migration_acknowledge_report(input: Empty, call) -> MigrationLastReportOutput:
    """Mark the latest post-import checklist report as acknowledged so it does not auto-open again."""
    return {"report": s.HOST.migration.acknowledge_last_report()}
