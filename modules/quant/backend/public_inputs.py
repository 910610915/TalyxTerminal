"""Pydantic input models for all 29 Quant public actions (strictly aligned with contracts.md)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from vocabulary.python.types import Symbol, TaskState

ObjectKind = Literal["signal", "allocation", "strategy", "notebook"]
SnapshotKind = Literal["signal", "strategy_returns", "allocation"]
Timeframe = Literal[
    "1s", "5s", "10s", "15s", "30s",
    "1m", "2m", "5m", "10m", "15m", "20m", "30m",
    "1h", "4h", "6h", "8h", "12h", "1d",
]
DepthConflictResolution = Literal["shrink_start_keep_preferred", "use_deeper_free_source"]
ChartAdjustment = Literal["raw", "split", "split_dividend"]
TableFormat = Literal["rows", "file"]
FilingDateMode = Literal["strict", "statutory_lag"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class RawFinancialSpec(_Input):
    alias: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    metric: str = Field(min_length=1)
    source: str | None = None
    periodKind: Literal["TTM", "FQ", "FY", "MRQ", "YTD"] | None = None


def _validate_unique_raw_aliases(specs: list[RawFinancialSpec] | None) -> None:
    if not specs:
        return
    if len(specs) > 20:
        raise ValueError("At most 20 raw financial fields can be declared.")
    seen: set[str] = set()
    for item in specs:
        if item.alias in seen:
            raise ValueError(f"Duplicate raw financial alias: {item.alias}")
        seen.add(item.alias)


# ── Group 1: Research Objects & Folders (6) ───────────────────────────────────

class ListObjects(_Input):
    scope: Literal["workspace", "all"] = "workspace"
    kind: ObjectKind | None = None
    folder: str | None = None
    query: str | None = None
    cursor: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


class ReadObject(_Input):
    objectId: str = Field(min_length=1)
    part: Literal["summary", "options", "code", "notebook", "data_defaults", "kernel"] = "summary"
    variableName: str | None = None
    cursor: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


class FromRunRef(_Input):
    runId: str = Field(min_length=1)
    cell: int | None = Field(default=None, ge=0)


class FromNotebookRef(_Input):
    previewDigest: str = Field(min_length=1)
    expectedVersion: int = Field(ge=1)
    expectedProjectDigest: str = Field(min_length=1)
    objectId: str = Field(min_length=1)
    cells: list[str] | None = None


class CreateObject(_Input):
    kind: ObjectKind
    name: str | None = None
    folder: str | None = None
    mode: str | None = None
    preset: str | None = None
    copyOf: str | None = None
    writeAsCode: bool = False
    fromRun: FromRunRef | None = None
    fromVersion: str | None = None
    fromNotebook: FromNotebookRef | None = None
    formula: str | None = None
    code: str | None = None
    universeCode: str | None = None
    data: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    run: dict[str, Any] | None = None
    libraryInputs: dict[str, str] | None = None


class UpdateObject(_Input):
    objectId: str = Field(min_length=1)
    expectedVersion: int | None = Field(default=None, ge=1)
    expectedProjectDigest: str | None = Field(default=None, min_length=1)
    name: str | None = None
    folder: str | None = None
    mode: str | None = None
    formula: str | None = None
    code: str | None = None
    universeCode: str | None = None
    writeAsCode: bool = False
    data: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    run: dict[str, Any] | None = None
    libraryInputs: dict[str, str | None] | None = None


class DeleteObject(_Input):
    objectId: str = Field(min_length=1)


class Axis(_Input):
    name: str = Field(min_length=1)
    values: list[Any] | None = None
    start: float | None = None
    stop: float | None = None
    step: float | None = None


class WalkWindow(_Input):
    windowType: Literal["anchored", "rolling"] = "rolling"
    unit: Literal["hour", "day", "week", "month"] = "month"
    trainLength: int | None = Field(default=None, ge=1)
    testLength: int | None = Field(default=None, ge=1)
    trainMonths: int | None = Field(default=None, ge=1)
    testMonths: int | None = Field(default=None, ge=1)
    warmupBars: int | None = Field(default=None, ge=0)
    warmupDuration: str | None = None

    @model_validator(mode="after")
    def _resolve_lengths(self) -> WalkWindow:
        tr = self.trainLength if self.trainLength is not None else self.trainMonths
        te = self.testLength if self.testLength is not None else self.testMonths
        if tr is None or te is None:
            raise ValueError("Provide trainLength/testLength (or legacy trainMonths/testMonths).")
        self.trainLength = int(tr)
        self.testLength = int(te)
        if self.unit == "month":
            self.trainMonths = self.trainLength
            self.testMonths = self.testLength
        return self


class ValidateObject(_Input):
    mode: Literal["formula", "code", "universe", "signal_inputs", "sweep", "walk_forward", "notebook_extract"]
    objectId: str | None = None
    formula: str | None = None
    code: str | None = None
    axes: list[Axis] | None = None
    window: WalkWindow | None = None
    cells: list[str] | None = None
    targetKind: Literal["signal", "allocation", "strategy"] | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> ValidateObject:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self


# ── Group 2: Runs, Experiments, Analysis & Reads (6) ──────────────────────────

class StartSingleRun(_Input):
    mode: Literal["single"] = "single"
    objectId: str = Field(min_length=1)
    autoFillTicks: bool = False
    autoFillFinancials: bool = False
    cacheOnly: bool = False
    source: str | None = None
    depthConflictResolution: DepthConflictResolution | None = None
    filingDateMode: FilingDateMode | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> StartSingleRun:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self


class StartSweepRun(_Input):
    mode: Literal["sweep"]
    objectId: str = Field(min_length=1)
    axes: list[Axis] = Field(min_length=1)
    metric: str | None = None
    ofRunId: str | None = None
    autoFillTicks: bool = False
    autoFillFinancials: bool = False
    cacheOnly: bool = False
    source: str | None = None
    depthConflictResolution: DepthConflictResolution | None = None
    filingDateMode: FilingDateMode | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> StartSweepRun:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self


class StartWalkForwardRun(_Input):
    mode: Literal["walk_forward"]
    objectId: str = Field(min_length=1)
    axes: list[Axis] = Field(min_length=1)
    windowType: Literal["anchored", "rolling"]
    unit: Literal["hour", "day", "week", "month"] = "month"
    trainLength: int | None = Field(default=None, ge=1)
    testLength: int | None = Field(default=None, ge=1)
    trainMonths: int | None = Field(default=None, ge=1)
    testMonths: int | None = Field(default=None, ge=1)
    warmupBars: int | None = Field(default=None, ge=0)
    warmupDuration: str | None = None
    pickBy: Literal["sharpe", "cagr", "calmar"] = "sharpe"
    autoFillTicks: bool = False
    autoFillFinancials: bool = False
    cacheOnly: bool = False
    source: str | None = None
    depthConflictResolution: DepthConflictResolution | None = None
    filingDateMode: FilingDateMode | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> StartWalkForwardRun:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self

    @model_validator(mode="after")
    def _resolve_lengths(self) -> StartWalkForwardRun:
        tr = self.trainLength if self.trainLength is not None else self.trainMonths
        te = self.testLength if self.testLength is not None else self.testMonths
        if tr is None or te is None:
            raise ValueError("Provide trainLength/testLength (or legacy trainMonths/testMonths).")
        self.trainLength = int(tr)
        self.testLength = int(te)
        if self.unit == "month":
            self.trainMonths = self.trainLength
            self.testMonths = self.testLength
        return self


class TempSignalSpec(_Input):
    param: str = Field(min_length=1)
    path: str = Field(min_length=1)
    timingRule: Literal["closeAt", "openAt"] | None = None
    availableAtCol: str | None = None


class StartNotebookBacktest(_Input):
    mode: Literal["notebook_backtest"]
    strategy: str = Field(min_length=1)
    params: dict[str, Any] | None = None
    tempSignal: TempSignalSpec | None = None
    autoFillTicks: bool = False
    autoFillFinancials: bool = False
    cacheOnly: bool = False
    source: str | None = None
    depthConflictResolution: DepthConflictResolution | None = None
    filingDateMode: FilingDateMode | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> StartNotebookBacktest:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self


StartRun = StartSingleRun | StartSweepRun | StartWalkForwardRun | StartNotebookBacktest


class AnalyzeRun(_Input):
    runId: str = Field(min_length=1)
    kind: Literal["lookahead", "by_year", "strategy_cost_sensitivity", "expand_cell", "verify_on_ticks"]
    cell: int | None = Field(default=None, ge=0)
    costMultiples: list[float] | None = None
    capitals: list[float] | None = None
    tickKind: Literal["trades", "quotes"] | None = None
    autoFillTicks: bool = False
    autoFillFinancials: bool = False
    cacheOnly: bool = False
    source: str | None = None
    depthConflictResolution: DepthConflictResolution | None = None
    filingDateMode: FilingDateMode | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> AnalyzeRun:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self
    start: str | None = None
    end: str | None = None


class ListRuns(_Input):
    objectId: str = Field(min_length=1)
    scope: Literal["workspace", "all"] = "workspace"
    runKind: Literal["single", "sweep", "walk_forward", "notebook_backtest"] | None = None
    state: TaskState | None = None
    starred: bool | None = None
    batch: str | None = None
    cursor: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


RunPart = Literal[
    "summary",
    "chartLayer",
    "materials",
    "code",
    "work",
    "results",
    "lookahead",
    # Strategy report sections & analyses
    "equity",
    "periods",
    "rolling",
    "longShort",
    "trades",
    "orders",
    "account",
    "sectors",
    "instruments",
    "style",
    "costs",
    "crisis",
    "settings",
    "sweep",
    "walk_forward",
    "monte_carlo",
    "by_year",
    "strategy_cost_sensitivity",
    "verify_on_ticks",
    # Signal report sections
    "returns",
    "ic",
    "turnover",
    "industrySize",
    "styles",
    "overlay",
    "windows",
    # Allocation report sections & trials
    "weights",
    "risk",
    "brinson",
    "shock_preview",
    "cost_sensitivity",
]
RunTableName = Literal[
    "trades",
    "orders",
    "fills",
    "ledger",
    "daily",
    "rebalances",
    "log",
    "cells",
    "windows",
    "crossSection",
    "values",
    "periods",
]


class ReadRun(_Input):
    runId: str = Field(min_length=1)
    part: RunPart = "summary"
    cell: int | None = Field(default=None, ge=0)
    compareTo: str | list[str] | None = None
    chartAdjustment: ChartAdjustment | None = None
    instrumentId: str | None = None
    around: str | None = None
    includeInstruments: bool = False
    simulations: int | None = Field(default=None, ge=10, le=10000)
    seed: int | None = None
    costMultiples: list[float] | None = None
    shockTarget: str | None = None
    shockPct: float | None = None
    cursor: str | None = None


class ReadRunTable(_Input):
    runId: str = Field(min_length=1)
    table: RunTableName
    cell: int | None = Field(default=None, ge=0)
    start: str | None = None
    end: str | None = None
    date: str | None = None
    filter: dict[str, Any] | None = None
    format: TableFormat = "rows"
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=500)


class ManageRunCancel(_Input):
    op: Literal["cancel"]
    runId: str = Field(min_length=1)


class ManageRunAnnotate(_Input):
    op: Literal["annotate"]
    runId: str = Field(min_length=1)
    starred: bool | None = None
    note: str | None = None


class ManageRunApply(_Input):
    op: Literal["apply"]
    runId: str = Field(min_length=1)
    expectedVersion: int | None = Field(default=None, ge=1)
    expectedProjectDigest: str | None = Field(default=None, min_length=1)
    cell: int | None = Field(default=None, ge=0)


class ManageRunSaveShock(_Input):
    op: Literal["save_shock"]
    runId: str = Field(min_length=1)
    shockTarget: str = Field(min_length=1)
    shockPct: float


class ManageRunDelete(_Input):
    op: Literal["delete"]
    runId: str = Field(min_length=1)


ManageRun = ManageRunCancel | ManageRunAnnotate | ManageRunApply | ManageRunSaveShock | ManageRunDelete


# ── Group 3: Global Immutable Snapshot Library & Import (5) ───────────────────

class ReadLibrary(_Input):
    itemId: str | None = None
    name: str | None = None
    versionId: str | None = None
    kind: SnapshotKind | None = None
    query: str | None = None
    compareTo: str | None = None
    part: Literal["summary", "refs", "delete_impact", "source", "report", "file", "table"] = "summary"
    fileName: str | None = None
    table: str | None = None
    format: TableFormat = "rows"
    cursor: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


class ReadLibraryValues(_Input):
    versionId: str | None = None
    name: str | None = None
    version: int | None = Field(default=None, ge=1)
    start: str | None = None
    end: str | None = None
    asOf: str | None = None
    date: str | None = None
    order: Literal["top", "bottom", "missing"] | None = None
    symbols: list[str] | None = None
    field: str | None = None
    format: TableFormat = "rows"
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=500)


class ImportColumns(_Input):
    date: str = Field(min_length=1)
    symbol: str | None = None
    value: str = Field(min_length=1)
    field: str | None = None
    availableAt: str | None = None
    validUntil: str | None = None


class PreviewSnapshotImport(_Input):
    cursor: str | None = None
    previewId: str | None = None
    limit: int = Field(default=50, ge=1, le=200)
    filePath: str = Field(min_length=1)
    kind: Literal["signal", "strategy_returns"]
    columns: ImportColumns
    marketHint: str | None = None
    timingRule: Literal["closeAt", "openAt"] | None = None
    nonTradingDay: Literal["previous_close", "error"] = "previous_close"
    timezone: str | None = None
    currency: str | None = None
    calendarId: str | None = None
    netOfCost: bool | None = None


class PublishFromRun(_Input):
    requestId: str | None = Field(default=None, min_length=1, max_length=128)
    cell: int | None = Field(default=None, ge=0)
    source: Literal["from_run"]
    runId: str = Field(min_length=1)
    name: str | None = None
    itemId: str | None = None
    note: str | None = None


class PublishRerun(_Input):
    requestId: str | None = Field(default=None, min_length=1, max_length=128)
    source: Literal["rerun"]
    itemId: str = Field(min_length=1)
    baseVersionId: str | None = None
    note: str | None = None


class PublishFromPreview(_Input):
    requestId: str | None = Field(default=None, min_length=1, max_length=128)
    source: Literal["from_import"]
    previewId: str = Field(min_length=1)
    name: str | None = None
    itemId: str | None = None
    resolutions: dict[str, str] | None = None
    onUnmatched: Literal["error", "skip"] = "error"
    skipUnmatched: bool = False
    note: str | None = None


class PublishFromFile(_Input):
    requestId: str | None = Field(default=None, min_length=1, max_length=128)
    source: Literal["from_import"]
    filePath: str = Field(min_length=1)
    kind: Literal["signal", "strategy_returns"]
    columns: ImportColumns
    marketHint: str | None = None
    timingRule: Literal["closeAt", "openAt"] | None = None
    nonTradingDay: Literal["previous_close", "error"] = "previous_close"
    timezone: str | None = None
    currency: str | None = None
    calendarId: str | None = None
    netOfCost: bool | None = None
    name: str | None = None
    itemId: str | None = None
    onUnmatched: Literal["error", "skip"] = "error"
    resolutions: dict[str, str] | None = None
    note: str | None = None


PublishSnapshot = PublishFromRun | PublishRerun | PublishFromPreview | PublishFromFile


class ManageLibrarySwitchRefs(_Input):
    op: Literal["switch_refs"]
    fromVersionId: str = Field(min_length=1)
    toVersionId: str = Field(min_length=1)
    objectIds: list[str] | None = None


class ManageLibraryDeleteVersion(_Input):
    confirmationToken: str | None = None
    op: Literal["delete_version"]
    versionId: str = Field(min_length=1)


ManageLibrary = ManageLibrarySwitchRefs | ManageLibraryDeleteVersion


# ── Group 4: Notebook Interaction (3) ─────────────────────────────────────────

class WriteCell(_Input):
    expectedVersion: int = Field(ge=1)
    expectedProjectDigest: str = Field(min_length=1)
    objectId: str = Field(min_length=1)
    op: Literal["add", "replace", "delete", "move"]
    cellId: str | None = None
    position: Literal["end", "start", "after"] = "end"
    afterCellId: str | None = None
    cellType: Literal["code", "markdown"] | None = None
    source: str | None = None


class RunCell(_Input):
    objectId: str = Field(min_length=1)
    cellId: str = Field(min_length=1)
    timeoutSeconds: int | None = Field(default=None, ge=1, le=3600)


class ControlNotebookKernel(_Input):
    sessionId: str | None = None
    executionId: str | None = None
    objectId: str = Field(min_length=1)
    op: Literal["interrupt", "stop", "restart"]


# ── Group 5: Freeze Layer, Research Lists, Folders & Packages (5) ─────────────

class IndexSpec(_Input):
    symbol: str = Field(min_length=1)
    at: str | None = None


class FreezeResearchBars(_Input):
    symbols: list[Symbol] | None = None
    list_id: str | None = Field(default=None, alias="list")
    index: IndexSpec | None = None
    timeframe: Timeframe = "1d"
    start: str = Field(min_length=10)
    end: str | None = None
    cacheOnly: bool = False
    filingDateMode: FilingDateMode = "strict"
    rawFinancials: list[RawFinancialSpec] | None = None
    derivedSeries: list[dict[str, Any]] | None = None
    extras: list[
        Literal[
            "industry",
            "shares",
            "corporate_actions",
            "financials",
            "st",
            "margin",
            "limits",
            "funding",
            "mark",
            "index",
            "premium",
            "fx",
            "open_interest",
            "long_short_account_ratio",
            "top_trader_account_ratio",
            "top_trader_position_ratio",
            "taker_volume",
            "liquidations",
            "derived_value",
        ]
    ] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> FreezeResearchBars:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self


class WriteResearchListCreate(_Input):
    op: Literal["create"]
    name: str | None = None
    symbols: list[Symbol] | None = None
    fromWatchlist: str | None = None


class WriteResearchListUpdate(_Input):
    op: Literal["update"]
    listId: str = Field(min_length=1)
    name: str | None = None
    symbols: list[Symbol] | None = None
    add: list[Symbol] | None = None
    remove: list[Symbol] | None = None
    fromWatchlist: str | None = None


class WriteResearchListDelete(_Input):
    op: Literal["delete"]
    listId: str = Field(min_length=1)


WriteResearchList = WriteResearchListCreate | WriteResearchListUpdate | WriteResearchListDelete


class ManageFoldersCreate(_Input):
    op: Literal["create"]
    kind: ObjectKind
    name: str = Field(min_length=1)


class ManageFoldersRename(_Input):
    op: Literal["rename"]
    kind: ObjectKind
    fromName: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ManageFoldersDelete(_Input):
    op: Literal["delete"]
    kind: ObjectKind
    name: str = Field(min_length=1)


ManageFolders = ManageFoldersCreate | ManageFoldersRename | ManageFoldersDelete


class ReadResources(_Input):
    part: Literal["presets", "common_code", "packages", "research_lists"]
    listId: str | None = None
    cursor: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


class InstallPackages(_Input):
    mode: Literal["from_common_file", "replace_requirements", "add_requirements"] = "from_common_file"
    requirements: list[str] | None = None


OptionalPackageId = Literal["xgboost", "catboost"]


class OptionalPackagesStatus(_Input):
    pass


class OptionalPackageAction(_Input):
    package: OptionalPackageId


class FormulaCandidate(_Input):
    formula: str = Field(min_length=1)
    name: str | None = None


class EvaluateFormulas(_Input):
    formulas: list[str | FormulaCandidate] = Field(min_length=1, max_length=200)
    names: list[str] | None = None
    freezeId: str | None = None
    data: dict[str, Any] | None = None
    run: dict[str, Any] | None = None
    filters: dict[str, Any] | None = None
    adjustment: ChartAdjustment | None = None
    holding: int = Field(default=5, ge=1, le=252)
    delay: int = Field(default=1, ge=0, le=20)
    returnClock: Literal["close_to_close", "next_open_to_next_open"] = "close_to_close"
    nGroups: int = Field(default=5, ge=2, le=20)
    costBps: float | None = Field(default=None, ge=0.0, le=500.0)
    borrowPct: float | None = Field(default=None, ge=0.0, le=200.0)
    portfolioMode: Literal["auto", "long_short", "long_only"] = "auto"
    includeFunding: bool = True
    includeStampDuty: bool = True
    enforcePriceLimits: bool = True
    neutralize: Literal["none", "industry", "size", "industry+size"] = "none"
    winsorize: float | None = Field(default=None, ge=0.0, le=20.0)
    standardize: bool = False
    extremes: Literal["none", "pct1", "mad3"] | None = None
    scale: Literal["none", "zscore", "rank"] | None = None
    sortBy: Literal["abs_icir", "icir", "abs_rankIc", "rankIc", "longShortNet", "nwT"] = "abs_icir"
    topK: int = Field(default=50, ge=1, le=200)
    compareLibraryVersionIds: list[str] | None = None
    compareAllLibrarySignals: bool = False
    correlationThreshold: float = Field(default=0.7, ge=0.0, le=1.0)
    includePairwiseCorrelation: bool = False
    cacheOnly: bool = False
    source: str | None = None
    depthConflictResolution: DepthConflictResolution | None = None
    filingDateMode: FilingDateMode | None = None
    rawFinancials: list[RawFinancialSpec] | None = None

    @model_validator(mode="after")
    def _check_raw_aliases(self) -> EvaluateFormulas:
        _validate_unique_raw_aliases(self.rawFinancials)
        return self


class CommunityImportInput(_Input):
    itemId: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any] = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)
    extraPackages: list[str] = Field(default_factory=list)
    conflictResolution: Literal["ask", "overwrite", "copy"] = "ask"
    openInWorkspace: bool = False
