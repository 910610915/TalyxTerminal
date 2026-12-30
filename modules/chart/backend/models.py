"""Chart's public types (inputs of its actions). The contract is generated from these; edit here, then run the generator."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, RootModel
from talyx_sdk.declare import Model

from vocabulary.python.types import FileRef


class AlertFilter(Model):
    alertId: str | None = None
    instrumentId: str | None = None


class AlertOpenTarget(Model):
    module: Literal["chart"]
    panelType: Literal["main"]
    objectId: str


class AlertFired(Model):
    alertId: str
    instrumentId: str
    triggeredAt: str
    barOpen: str
    condition: str = Field(description="A readable description of the condition, empty string on legacy log entries")
    openTarget: AlertOpenTarget


class ReadChartInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    view: Literal["list", "one", "workspace", "templates", "layer"]
    layerId: Annotated[str | None, Field(min_length=1)] = None
    """view=layer: the saved research snapshot to read from chartId."""
    templateId: str | None = None
    chartId: Annotated[str | None, Field(min_length=1)] = None
    cursor: str | None = None
    """
    nextCursor of the previous page
    """
    limit: Annotated[int | None, Field(ge=1, le=200)] = None


class IndicatorRequest(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    name: Annotated[str, Field(min_length=1)]
    params: dict[str, Any] | None = None
    id: Annotated[str | None, Field(min_length=1)] = None
    source: Literal["builtin", "user", "derived"] | None = None


class ColumnName(RootModel[str]):
    root: Annotated[str, Field(min_length=1)]


class ReadDataInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    chartId: Annotated[str | None, Field(min_length=1)] = None
    symbol: Annotated[str | None, Field(min_length=1)] = None
    timeframe: Annotated[str | None, Field(min_length=2)] = None
    """
    1m 5m 15m 1h 4h 1d 1w 1mo ...
    """
    indicators: Annotated[list[IndicatorRequest] | None, Field(max_length=10)] = None
    columns: Annotated[list[ColumnName] | None, Field(max_length=64)] = None
    limit: Annotated[int | None, Field(ge=1, le=500)] = None
    cursor: str | None = None
    """
    nextCursor of the previous page
    """


class DrawingPoint(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    time: Annotated[str, Field(min_length=1)]
    price: float


class ResearchWindow(Model):
    start: str = Field(alias="from", description="First bar open in the snapshot, ISO-8601 UTC.")
    to: str = Field(description="Inclusive end of the snapshot, ISO-8601 UTC.")


class ResearchPane(Model):
    key: str
    title: str
    position: Literal["above", "below"]


class ResearchPoint(Model):
    time: str = Field(description="ISO-8601 UTC. A point belongs to the last bar opened at or before this time.")
    value: float | None


class ResearchSeries(Model):
    key: str
    name: str
    pane: str = Field(description="price or a declared pane key.")
    style: Literal["line", "step", "area"]
    role: Literal["main", "benchmark", "compare", "data"]
    points: list[ResearchPoint]


class ResearchMarker(Model):
    time: str = Field(description="Actual fill time, ISO-8601 UTC.")
    side: Literal["buy", "sell"]
    price: float
    quantity: float
    positionId: str | None = Field(default=None, description="Optional position identifier linking entry/exit fills.")
    label: str | None = Field(default=None, description="Optional concise fill label.")


class ResearchLayer(Model):
    id: str = Field(min_length=1, description="Stable caller-supplied snapshot id.")
    label: str
    instrumentId: str
    timeframe: str
    adjustment: Literal["raw", "split", "split_dividend"]
    window: ResearchWindow
    panes: list[ResearchPane]
    series: list[ResearchSeries]
    markers: list[ResearchMarker] = Field(default_factory=list)
    markerFile: FileRef | None = Field(
        default=None,
        description="Optional Parquet sidecar file for large trade markers (columns: time int64 ns/ms, side 'buy'|'sell', price float64, quantity float64, optional positionId/label).",
    )
    markerCount: Annotated[int | None, Field(ge=0)] = Field(
        default=None,
        description="Total marker count in markerFile (or inline markers) for display and viewport slicing.",
    )


class ChartChange(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    kind: Literal["selection", "chart_type", "indicator", "drawing", "comparison", "layer"]
    layer: ResearchLayer | FileRef | None = None
    id: Annotated[str | None, Field(min_length=1)] = None
    symbol: Annotated[str | None, Field(min_length=1)] = None
    timeframe: Annotated[str | None, Field(min_length=2)] = None
    """
    1m 5m 15m 1h 4h 1d 1w 1mo ...
    """
    priceBasis: Literal["last", "mark", "index"] | None = None
    adjustment: Literal["raw", "split", "split_dividend"] | None = None
    adjustmentAnchor: Literal["latest", "earliest"] | None = None
    chartType: Literal["candles", "hollow_candles", "bars", "line", "line_markers", "step_line", "area", "hlc_area", "baseline", "columns", "high_low", "heikin_ashi", "footprint", "renko", "kagi", "point_figure", "line_break", "range"] | None = (
        None
    )
    projection: dict[str, Any] | None = None
    name: Annotated[str | None, Field(min_length=1)] = None
    source: Literal["builtin", "user", "derived"] | None = None
    params: dict[str, Any] | None = None
    paneId: Annotated[str | None, Field(min_length=1)] = None
    label: Annotated[str | None, Field(min_length=1)] = None
    visible: bool | None = None
    styles: dict[str, Any] | None = None
    tool: Annotated[str | None, Field(min_length=1)] = None
    points: list[DrawingPoint] | None = None
    text: Annotated[str | None, Field(min_length=1)] = None
    style: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None
    visibility: dict[str, Any] | None = None
    locked: bool | None = None
    sync: Literal["layout"] | None = None
    scale: Literal["same_percent", "new_left", "new_right"] | None = None
    color: Annotated[str | None, Field(min_length=1)] = None


class ChartEdit(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["edit"]
    chartId: Annotated[str, Field(min_length=1)]
    baseRevision: int
    changes: Annotated[list[ChartChange], Field(max_length=100, min_length=1)] | None = None
    commands: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=500)] | None = None


class IndicatorId(RootModel[str]):
    root: Annotated[str, Field(min_length=1)]


class DrawingId(RootModel[str]):
    root: Annotated[str, Field(min_length=1)]


class ComparisonId(RootModel[str]):
    root: Annotated[str, Field(min_length=1)]


class ChartRemove(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["remove"]
    chartId: Annotated[str, Field(min_length=1)]
    baseRevision: int
    commands: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=500)] | None = None
    indicators: Annotated[list[IndicatorId] | None, Field(max_length=500)] = None
    drawings: Annotated[list[DrawingId] | None, Field(max_length=500)] = None
    comparisons: Annotated[list[ComparisonId] | None, Field(max_length=500)] = None
    layers: list[str] | None = Field(default=None, description="Research layer ids to remove.")


class CreateIndicator(Model):
    name: str
    source: Literal["builtin", "user", "derived"] = "builtin"
    params: dict[str, Any] = {}


class ChartCreate(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["create"]
    symbol: str | None = Field(default=None, min_length=1)
    timeframe: str | None = Field(default=None, min_length=1)
    chartType: Literal["candles", "hollow_candles", "bars", "line", "line_markers", "step_line", "area", "hlc_area", "baseline", "columns", "high_low", "heikin_ashi", "footprint", "renko", "kagi", "point_figure", "line_break", "range"] | None = None
    priceBasis: Literal["last", "mark", "index"] | None = None
    adjustment: Literal["raw", "split", "split_dividend"] | None = None
    importId: str | None = Field(default=None, min_length=1)
    copyOf: str | None = Field(default=None, min_length=1)
    indicators: list[CreateIndicator] = Field(default_factory=list, max_length=100)
    layers: list[ResearchLayer | FileRef] = Field(default_factory=list)


class ChartDelete(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["delete"]
    chartId: Annotated[str, Field(min_length=1)]


class ChartUndoRedo(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["undo", "redo"]
    chartId: Annotated[str, Field(min_length=1)]


class ChartChangeResult(Model):
    layerIds: list[str] | None = None
    """For create with research layers, the stable layer IDs on the committed chart."""
    chartId: str
    revision: int
    added: dict[str, list[str]] | None = None
    openTarget: dict[str, str] | None = None
    deleted: bool | None = None
    canUndo: bool | None = None
    canRedo: bool | None = None


class WriteChartInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    operation: ChartCreate | ChartEdit | ChartRemove | ChartDelete | ChartUndoRedo


class PanelSyncPatch(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    symbol: bool | None = None
    interval: bool | None = None
    crosshair: bool | None = None
    time: bool | None = None
    dateRange: bool | None = None
    drawings: bool | None = None
    replay: bool | None = None
    timeZone: bool | None = None


class ChartSlotId(RootModel[str]):
    root: Annotated[str, Field(min_length=1)]


ArrangementId = Literal[
    "1", "2h", "2v", "3h", "3v", "3l", "3r", "3t", "3b",
    "4", "4h", "4v", "4l", "4t", "5", "5h", "5l",
    "6", "6v", "6h", "7", "8", "8v",
]


class ManagePanelInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    panelId: Annotated[str | None, Field(min_length=1)] = None
    arrangement: ArrangementId | None = None
    charts: Annotated[list[ChartSlotId] | None, Field(min_length=1, max_length=8)] = None
    activeChartId: Annotated[str | None, Field(min_length=1)] = None
    sync: PanelSyncPatch | None = None
    lockedCharts: dict[str, bool] | None = None
    dom: bool | None = None
    rightPanel: Literal["watchlist", "alerts", "objects"] | None = None


class PanelLayoutState(Model):
    panelId: str
    arrangement: str
    charts: list[str]
    activeChartId: str
    sync: dict[str, bool]
    lockedCharts: dict[str, bool]
    dom: bool
    rightPanel: str | None = None


class NavigateChartInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    chartId: Annotated[str, Field(min_length=1)]
    op: Literal["goto_time", "goto_range", "jump_latest", "reset_view", "set_auto_scale"]
    at: str | int | None = None
    from_: str | int | None = Field(default=None, alias="from")
    to: str | int | None = None
    autoScale: bool | None = None


class NavigateChartResult(Model):
    chartId: str
    op: str
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    autoScale: bool
    backfilling: bool = False


class RetryIndicatorInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    chartId: Annotated[str, Field(min_length=1)]
    instanceId: Annotated[str | None, Field(min_length=1)] = None


class RetryIndicatorResult(Model):
    chartId: str
    instanceId: str | None = None


class ExportedChart(Model):
    filename: str
    mediaType: str
    rows: int
    file: FileRef


class ReplayBegin(Model):
    op: Literal["start"]
    chartId: str
    at: str = Field(description="ISO-8601 date or time in the chart's loaded window")


class ReplayAdvance(Model):
    op: Literal["step"]
    chartId: str
    bars: int = Field(default=1, ge=1, le=1000)


class ReplayEnd(Model):
    op: Literal["stop"]
    chartId: str


class ReplayInput(Model):
    operation: ReplayBegin | ReplayAdvance | ReplayEnd


class BackfillChart(Model):
    chartId: str
    to: str | None = Field(default=None, description="ISO-8601 date or time, instead of bars")
    bars: int | None = Field(default=None, ge=1, le=50000)
    direction: Literal["backward", "forward"] = "backward"


class TemplateSave(Model):
    op: Literal["save"]
    chartId: str
    templateId: str | None = None
    name: str = Field(min_length=1, max_length=64)
    kind: Literal["indicators", "chart", "drawing"]
    drawingId: str | None = None


class TemplateApply(Model):
    op: Literal["apply"]
    chartId: str
    baseRevision: int
    templateId: str
    drawingId: str | None = None


class TemplateDelete(Model):
    op: Literal["delete"]
    templateId: str


class WriteTemplate(Model):
    operation: TemplateSave | TemplateApply | TemplateDelete


class ReadIndicatorInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    view: Literal["list", "one"]
    name: Annotated[str | None, Field(min_length=1)] = None
    source: Literal["builtin", "user", "derived"] | None = None
    query: str | None = None
    category: Annotated[str | None, Field(min_length=1)] = None
    includeSource: bool = False
    file: Annotated[str | None, Field(min_length=1)] = None
    startChar: Annotated[int | None, Field(ge=0)] = None
    """
    Starting character offset into sourceCode when view=one with includeSource=true or file
    """
    maxChars: Annotated[int | None, Field(ge=1, le=20_000)] = None
    """
    Maximum sourceCode characters to return in one page (bounded by the 20,000-character response limit)
    """
    cursor: str | None = None
    """
    nextCursor of the previous page
    """
    limit: Annotated[int | None, Field(ge=1, le=300)] = None


class IndicatorSave(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["create", "update"]
    name: Annotated[str, Field(pattern=r"^[^/\\:]+(/[^/\\:]+)?\.py$")]
    """
    The file in the user's indicators folder: chan.py (an indicator of one file), or chan/main.py and chan/helpers.py
    (an indicator of a folder, named chan).
    """
    content: Annotated[str, Field(min_length=1, max_length=1_000_000)]
    """
    The file's whole text.
    """


class IndicatorDelete(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["delete"]
    name: Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^/\\:]+$")]
    """
    A user indicator's name as read_indicator lists it: chan.py, or chan for a folder (deleted whole).
    """


class IndicatorReload(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["reload"]


class WriteIndicatorInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    operation: IndicatorSave | IndicatorDelete | IndicatorReload


class IndicatorCheck(Model):
    title: str
    shortTitle: str
    overlay: bool
    inputs: list[dict[str, Any]]
    alertConditions: list[str]
    error: str | None = Field(description="Why the indicator does not load or fails smoke run; null when clean.")
    line: int | None = Field(description="Line of the error in the indicator's code, when known.")
    warnings: list[str] = Field(default_factory=list, description="Non-fatal PyneCore/TALYX semantic warnings.")
    outputs: list[str] = Field(default_factory=list, description="Plot output column ids discovered.")
    allNaOutputs: list[str] = Field(default_factory=list, description="Outputs that stayed na on every bar of the smoke run.")
    smokeRun: dict[str, Any] | None = Field(default=None, description="Synthetic 80-bar 1h smoke-run summary.")


class IndicatorWritten(Model):
    name: str | None = Field(default=None, description="The indicator's name, as read_indicator, read_data and write_chart take it; null after reload.")
    file: str | None = Field(default=None, description="The file written; null after delete or reload.")
    check: IndicatorCheck | None = Field(default=None, description="How Chart loads and smoke-runs the indicator now; null after delete or reload.")
    reloaded: bool | None = Field(default=None, description="True after op=reload.")


class ReadAlertInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    view: Literal["list", "one", "log"]
    alertId: Annotated[str | None, Field(min_length=1)] = None
    state: Literal["active", "paused", "triggered", "expired"] | None = None
    cursor: str | None = None
    """
    nextCursor of the previous page
    """
    limit: Annotated[int | None, Field(ge=1, le=100)] = None


class AlertTarget(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    chartId: Annotated[str | None, Field(min_length=1)] = None
    symbol: Annotated[str | None, Field(min_length=1)] = None
    timeframe: Annotated[str | None, Field(min_length=2)] = None
    """
    1m 5m 15m 1h 4h 1d 1w 1mo ...
    """
    watchlistId: Annotated[str | None, Field(min_length=1)] = None


class Operand(Model):
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, source, params, output} (source is builtin|user|derived; output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """

    model_config = ConfigDict(extra="allow")

    kind: Literal["price", "indicator", "drawing", "value", "alertcondition"]


class AlertCondition(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    left: Operand
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, source, params, output} (source is builtin|user|derived; output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """
    op: Literal["crossing", "crossing_up", "crossing_down", "greater", "less", "entering_channel", "exiting_channel", "inside_channel", "outside_channel", "moving_up", "moving_down", "moving_up_percent", "moving_down_percent", "triggered"]
    right: Operand | None = None
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, source, params, output} (source is builtin|user|derived; output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """
    right2: Operand | None = None
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, source, params, output} (source is builtin|user|derived; output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """
    amount: float | None = None
    bars: Annotated[int | None, Field(ge=1, le=5000)] = None


class AlertChannels(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    toast: bool | None = None
    sound: bool | None = None
    mobile: bool | None = None
    soundId: str | None = None
    soundDuration: Annotated[int | None, Field(ge=0, le=60)] = None
    soundVolume: Annotated[int | None, Field(ge=0, le=100)] = None


class AlertCreate(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["create"]
    target: AlertTarget
    conditions: Annotated[list[AlertCondition], Field(max_length=5, min_length=1)]
    frequency: Literal["once", "once_per_bar", "once_per_bar_close", "once_per_minute"] | None = (
        None
    )
    expiresAt: str | None = None
    """
    ISO-8601; omit for never
    """
    message: Annotated[str | None, Field(max_length=2000)] = None
    name: Annotated[str | None, Field(max_length=64)] = None
    channels: AlertChannels | None = None


class AlertConditionUpdate(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    left: Operand
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, params, output} (output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """
    op: Literal["crossing", "crossing_up", "crossing_down", "greater", "less", "entering_channel", "exiting_channel", "inside_channel", "outside_channel", "moving_up", "moving_down", "moving_up_percent", "moving_down_percent", "triggered"]
    right: Operand | None = None
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, params, output} (output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """
    right2: Operand | None = None
    """
    price {field: close|open|high|low|hl2|hlc3|ohlc4|volume}; indicator {name, params, output} (output is the output id read_data lists); drawing {chartId, drawingId}; value {value}; alertcondition {name, params, condition} (with op triggered).
    """
    amount: float | None = None
    bars: Annotated[int | None, Field(ge=1, le=5000)] = None


class AlertUpdate(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["update"]
    alertId: Annotated[str, Field(min_length=1)]
    revision: int
    target: AlertTarget | None = None
    conditions: Annotated[list[AlertConditionUpdate], Field(max_length=5, min_length=1)] | None = None
    frequency: Literal["once", "once_per_bar", "once_per_bar_close", "once_per_minute"] | None = (
        None
    )
    expiresAt: str | None = None
    """
    ISO-8601; omit for never
    """
    message: Annotated[str | None, Field(max_length=2000)] = None
    name: Annotated[str | None, Field(max_length=64)] = None
    channels: AlertChannels | None = None


class AlertUpdateLatest(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["update_latest"]
    alertId: Annotated[str, Field(min_length=1)]
    revision: int


class AlertPause(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["pause"]
    alertId: Annotated[str, Field(min_length=1)]
    revision: int


class AlertResume(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["resume"]
    alertId: Annotated[str, Field(min_length=1)]
    revision: int


class AlertDelete(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["delete"]
    alertId: Annotated[str, Field(min_length=1)]


class AlertClearLog(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    op: Literal["clear_log"]
    firingId: Annotated[str | None, Field(min_length=1)] = None


class WriteAlertInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    operation: AlertCreate | AlertUpdate | AlertUpdateLatest | AlertPause | AlertResume | AlertDelete | AlertClearLog


class RestartIndicatorsInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )


class CommunityPanelTarget(Model):
    module: str
    panelType: str
    objectId: str


class CommunityCheckConflictInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    itemId: Annotated[str, Field(min_length=1, max_length=64)]
    category: Annotated[str, Field(min_length=1, max_length=64)]
    title: Annotated[str, Field(min_length=1, max_length=200)]
    payload: dict[str, Any] = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)


class CommunityCheckConflictOutput(Model):
    hasConflict: bool
    existingName: str | None = None
    hasUnsavedEdits: bool = False
    message: str | None = None


class CommunityConflictInfo(Model):
    existingName: str
    hasUnsavedEdits: bool = False
    message: str


class CommunityNoticeInfo(Model):
    message: str
    actionLabel: str | None = None
    actionTarget: CommunityPanelTarget | None = None


class CommunityImportInput(Model):
    model_config = ConfigDict(
        extra="forbid",
    )
    itemId: Annotated[str, Field(min_length=1, max_length=64)]
    category: Annotated[str, Field(min_length=1, max_length=64)]
    title: Annotated[str, Field(min_length=1, max_length=200)]
    payload: dict[str, Any] = Field(default_factory=dict)
    files: dict[str, str] = Field(default_factory=dict)
    extraPackages: list[str] = Field(default_factory=list)
    conflictResolution: Literal["ask", "overwrite", "copy"] = "ask"
    openInWorkspace: bool = False


class CommunityImportOutput(Model):
    status: Literal["imported", "conflict"]
    conflict: CommunityConflictInfo | None = None
    importedName: str | None = None
    openTarget: CommunityPanelTarget | None = None
    missingPackages: list[str] = Field(default_factory=list)
    notice: CommunityNoticeInfo | None = None
