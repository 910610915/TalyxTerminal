"""Pydantic output models for all 29 Quant public actions.

Key invariants:
- ``start_run`` (``RunSummary``), ``analyze_run`` (``AnalyzeRunResult``), ``read_run``
  (``RunSummary`` union branch), and ``publish_snapshot`` (``PublishSnapshotResult``)
  ALL declare top-level typed ``summary: Summary | None = None`` so ``host/ai.py``
  ``summaryPaths`` discovers ``["summary"]`` on all 4 actions.
- ``LibraryPage(TablePage)`` and ``LibraryFile(TableFile)`` preserve ``extra="forbid"``
  with explicit ``meta: LibraryValuesMeta`` (no legacy ``meta.state``).
- ``RunChartSection``, ``RunChartLayer``, ``LayerContributor``, and ``LayerAttribution``
  satisfy both Chart's ``layer_chart`` contract and existing ``RunPrice.tsx``.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from vocabulary.python.types import FileRef, Summary, TableFile, TablePage

ObjectKind = Literal["signal", "allocation", "strategy", "notebook"]
SnapshotKind = Literal["signal", "strategy_returns", "allocation"]
ChartAdjustment = Literal["raw", "split", "split_dividend"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="allow")


class _StrictOut(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Group 1 Outputs ───────────────────────────────────────────────────────────

class RunBrief(_Out):
    runId: str
    number: int
    runKind: str
    state: str
    numbers: dict[str, Any] = {}
    createdAt: int | None = None
    starred: bool = False
    lookaheadBadge: dict[str, Any] | None = None


class ObjectSummary(_Out):
    objectId: str
    projectDigest: str | None = None
    kind: ObjectKind
    name: str
    folder: str | None = None
    mode: str | None = None
    workspaceId: str
    version: int = 1
    entry: str | None = None
    settings: dict[str, Any] = {}
    libraryInputs: dict[str, Any] = {}
    refs: list[dict[str, Any]] = []
    codeErrors: list[dict[str, Any]] = []
    representativeRun: RunBrief | None = None
    latestRun: RunBrief | None = None
    createdAt: int | None = None
    updatedAt: int | None = None


class ObjectUpdated(ObjectSummary):
    changed: list[dict[str, Any]] = []


class ObjectDeleted(_Out):
    objectId: str
    kind: ObjectKind
    deleted: bool = True


class Objects(_Out):
    items: list[ObjectSummary]
    folders: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    total: int
    nextCursor: str | None = None


class ObjectReadResult(_Out):
    objectId: str
    version: int | None = None
    projectDigest: str | None = None
    part: str


class ValidationResult(_Out):
    mode: str
    valid: bool


# ── Group 2 Outputs ───────────────────────────────────────────────────────────

class RunSummary(_Out):
    runId: str
    workspaceId: str
    editableObjectId: str | None
    executionId: str | None = None
    objectVersion: int | None = None
    startedAt: int | None = None
    endedAt: int | None = None
    objectId: str
    objectKind: ObjectKind
    number: int
    runKind: str
    state: str
    name: str | None = None
    freezeId: str | None = None
    untilLatest: bool = True
    resolvedUntil: str | None = None
    metrics: dict[str, Any] = {}
    tested: dict[str, Any] | None = None
    symbols: dict[str, Any] | None = None
    warnings: list[dict[str, Any]] = []
    lookaheadBadge: dict[str, Any] | None = None
    note: str | None = None
    starred: bool = False
    publishedVersions: list[dict[str, Any]] = []
    reportBuilt: bool = True
    engineBuildId: str | None = None
    calcEpoch: int | None = None
    legacyCalc: bool = False
    summary: Summary | None = None


class AnalyzeRunResult(_Out):
    runId: str
    kind: Literal["lookahead", "by_year", "strategy_cost_sensitivity", "expand_cell", "verify_on_ticks"]
    cell: int | None = None
    data: dict[str, Any] = {}
    summary: Summary | None = None


class RunListItem(_Out):
    runId: str
    number: int
    runKind: str
    state: str
    numbers: dict[str, Any] = {}
    tested: dict[str, Any] | None = None
    lookaheadBadge: dict[str, Any] | None = None
    note: str | None = None
    starred: bool = False
    publishedVersions: list[dict[str, Any]] = []
    calcEpoch: int | None = None
    legacyCalc: bool = False


class RunsPage(_Out):
    items: list[RunListItem]
    total: int
    nextCursor: str | None = None


class LayerWindow(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    from_: str = Field(alias="from")
    to: str


class LayerContributor(_Out):
    instrumentId: str
    symbol: str
    key: str
    sector: str
    pnl: float
    trades: int
    weight: float | None = None


class LayerAttribution(_Out):
    currency: str
    net: float
    remainder: float


class RunChartLayer(_Out):
    instrumentId: str
    adjustment: ChartAdjustment
    adjustmentNormalized: bool = False
    adjustmentNote: str | None = None
    layer: FileRef | dict[str, Any]
    instrumentCount: int = 0
    nextCursor: str | None = None
    window: LayerWindow
    truncated: bool = False
    instruments: list[LayerContributor] | None = None
    attribution: LayerAttribution | None = None


class RunChartSection(_Out):
    runId: str
    part: Literal["chartLayer"] = "chartLayer"
    data: RunChartLayer


class RunPartSection(_Out):
    runId: str
    part: str
    data: Any = None


ReadRunResult = RunSummary | RunChartSection | RunPartSection
RunTableResult = TablePage | TableFile


class ManageRunResult(_Out):
    runId: str
    objectId: str | None = None
    version: int | None = None
    commonCodeDiff: list[str] | None = None
    extraFiles: list[str] | None = None
    nonTextFiles: list[str] | None = None
    projectDigest: str | None = None
    op: Literal["cancel", "annotate", "apply", "save_shock", "delete"]


# ── Group 3 Outputs ───────────────────────────────────────────────────────────

class LibraryValuesMeta(_StrictOut):
    itemId: str
    versionId: str
    version: int
    kind: SnapshotKind
    publishedAt: int
    producedByRun: str | None
    currency: str | None
    calendarId: str | None
    netOfCost: bool | None


class LibraryPage(TablePage):
    meta: LibraryValuesMeta


class LibraryFile(TableFile):
    meta: LibraryValuesMeta


ReadLibraryValuesResult = LibraryPage | LibraryFile


class LibraryReadResult(_Out):
    impact: dict[str, Any] | None = None
    refCount: int | None = None
    items: list[dict[str, Any]] | None = None
    total: int | None = None
    nextCursor: str | None = None
    item: dict[str, Any] | None = None
    selectedVersion: dict[str, Any] | None = None
    versions: list[dict[str, Any]] | None = None
    refs: list[dict[str, Any]] | None = None


class ImportPreviewResult(_Out):
    total: int
    nextCursor: str | None = None
    previewId: str
    kind: Literal["signal", "strategy_returns"]
    counts: dict[str, Any]
    matched: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    alignedNonTrading: list[dict[str, Any]] = []
    reportFile: FileRef | None = None


class PublishSnapshotResult(_Out):
    baseVersionId: str | None = None
    sourceRunId: str | None = None
    canRerun: bool
    rerunReason: str | None = None
    start: str | None = None
    end: str | None = None
    skippedRows: int = 0
    runId: str | None = None
    itemId: str
    versionId: str
    name: str
    kind: SnapshotKind
    version: int
    rowCount: int
    publishedAt: int
    summary: Summary | None = None


class ManageLibraryResult(_Out):
    op: Literal["switch_refs", "delete_version"]


# ── Group 4 Outputs ───────────────────────────────────────────────────────────

class CellWritten(_Out):
    version: int
    projectDigest: str
    objectId: str
    op: Literal["add", "replace", "delete", "move"]
    cellId: str
    cells: list[dict[str, Any]] = []


class CellRunResult(_Out):
    executionId: str
    sessionId: str
    taskId: str | None = None
    saved: bool
    version: int | None = None
    projectDigest: str | None = None
    objectId: str
    cellId: str
    status: str
    outputs: list[dict[str, Any]] = []


class KernelControlResult(_Out):
    objectId: str
    op: Literal["interrupt", "stop", "restart"]
    state: str


# ── Group 5 Outputs ───────────────────────────────────────────────────────────

class FreezeCoverage(_Out):
    requested: int
    used: int
    droppedTotal: int
    droppedSample: list[dict[str, Any]] = []
    start: str
    end: str


class FreezeBarsResult(_Out):
    freezeId: str
    bars: FileRef
    info: FileRef
    extras: dict[str, FileRef] | None = None
    coverage: FreezeCoverage


class ResearchListResult(_Out):
    id: str | None = None
    listId: str | None = None
    name: str | None = None
    deleted: bool | None = None


class ManageFoldersResult(_Out):
    op: Literal["create", "rename", "delete"]
    kind: ObjectKind
    name: str


class ResourcesResult(_Out):
    part: Literal["presets", "common_code", "packages", "research_lists"]


class PackagesStatusResult(_Out):
    pythonVersion: str
    mode: Literal["host", "overlay"]
    interpreterPath: str
    environmentPath: str
    requirementsPath: str
    requested: list[str] = []
    installed: list[str] = []
    installing: bool = False


OptionalPackageId = Literal["xgboost", "catboost"]
OptionalPackageState = Literal["not_installed", "installing", "installed", "user_overlay"]
OptionalPackageSource = Literal["ml_extras", "user_overlay", "environment", "missing"]


class OptionalPackageProgress(_Out):
    stage: str | None = None
    progress: float | None = None
    message: str | None = None


class OptionalPackageItem(_Out):
    id: OptionalPackageId
    displayName: str
    version: str
    status: OptionalPackageState
    source: OptionalPackageSource
    canUninstall: bool = False
    estimatedDownloadMb: float
    installedBytes: int | None = None
    taskId: str | None = None
    progress: OptionalPackageProgress | None = None
    error: str | None = None
    algorithms: list[str] = []


class OptionalPackagesStatusResult(_Out):
    platform: str
    pythonVersion: str
    builtInAlternatives: list[str] = []
    packages: list[OptionalPackageItem] = []


class EvaluateFormulasResult(_Out):
    freezeId: str
    symbols: int
    bars: int
    start: str | None = None
    end: str | None = None
    evaluated: int
    succeeded: int
    failed: int
    redundantCount: int = 0
    returned: int
    truncated: bool = False
    sortBy: str
    topK: int
    correlationThreshold: float
    results: list[dict[str, Any]] = []
    pairwiseCorrelation: dict[str, Any] | None = None
    pairwiseTruncated: bool = False
    libraryCompared: list[dict[str, str]] = []
    libraryComparedCount: int = 0
    libraryTruncated: bool = False
    libraryComparedTruncated: bool = False


class CommunityPanelTarget(_Out):
    module: str
    panelType: str
    objectId: str


class CommunityConflictInfo(_Out):
    existingName: str
    hasUnsavedEdits: bool = False
    message: str


class CommunityNoticeInfo(_Out):
    message: str
    actionLabel: str | None = None
    actionTarget: CommunityPanelTarget | None = None


class CommunityImportResult(_Out):
    status: Literal["imported", "conflict"]
    conflict: CommunityConflictInfo | None = None
    importedName: str | None = None
    openTarget: CommunityPanelTarget | None = None
    missingPackages: list[str] = []
    notice: CommunityNoticeInfo | None = None
