/* Chart's private seam as the frontend reads it: the backend's `document.py` and `wire.py` are the source; times are UTC ms. */
import type { Instrument, SeriesId } from "@talyx/vocab";
import type { Drawing, DrawingStyle, Point, TimeframeBand, TimeUnit } from "./drawings/types";
import type { ChartType } from "./engine/mainSeries";
import type { PriceFormat } from "./engine/precision";
import type { PineMeta } from "./engine/indicatorView";
import type { PineDrawingChanges, PineDrawingSet } from "./engine/pinePrimitives";
import type { FileRef, ResearchLayer } from "../public/ts/types";
import type { Bars } from "./engine/bars";

export const PRICE_PANE = "price";
export const BRICK_TYPES: readonly ChartType[] = ["renko", "kagi", "point_figure", "line_break", "range"];

// ── document ─────────────────────────────────────────────────────────────

export interface Pane { id: string; height: number; collapsed: boolean }
export interface IndicatorRef { source: "builtin" | "user" | "derived"; id: string }
export interface PlotStyle { visible?: boolean | null; color?: string | null; lineWidth?: number | null; lineStyle?: "solid" | "dashed" | "dotted" | null }
export type Scalar = boolean | number | string;
export interface Indicator { id: string; definition: IndicatorRef; params: Record<string, Scalar>; paneId: string; visible: boolean; name?: string | null; styles: Record<string, PlotStyle> }
export interface Comparison { id: string; instrument: Instrument; series: SeriesId; scale: "same_percent" | "new_left" | "new_right"; color?: string | null; visible: boolean }
export interface Projection { source: "close" | "ohlc"; boxSize?: number | null; reversalBoxes: number; lineCount: number; rangeTicks?: number | null }

export interface Appearance {
  up?: string; down?: string; borderUp?: string; borderDown?: string; wickUp?: string; wickDown?: string;
  background?: string; vertGrid?: boolean; horzGrid?: boolean; watermark?: boolean;
}

export interface FootprintSettings {
  mode?: "auto" | "trades";
  cluster?: "bidAsk" | "delta" | "profile" | "deltaProfile";
  step?: number | null;
  poc?: boolean;
  stacked?: boolean;
  imbalanceRatio?: number;
  minImbalanceRun?: number;
  showCandle?: boolean;
}

export interface EventMarksSettings {
  enabled?: boolean;
  corporate?: boolean;
  earnings?: boolean;
  macro?: boolean;
}

/** The frontend's presentation of one chart; the backend stores it and never reads it. */
export interface Display {
  timeZone?: string;
  scale?: { mode?: "regular" | "log" | "percent" | "indexed"; invert?: boolean; side?: "left" | "right" };
  /** Chart settings › Symbol and Canvas: colours that replace the theme's, and what the canvas shows. */
  appearance?: Appearance;
  /** Chart settings › Symbol: decimals shown, instead of Market's price increment. */
  precision?: number | null;
  /** Chart settings › Scales and lines (all shown when left out). */
  scales?: { lastPriceLabel?: boolean; lastPriceLine?: boolean; countdown?: boolean; indicatorLabels?: boolean };
  /** Chart settings › Alerts: how alert lines are drawn (the accent colour, 1px, dashed when left out). */
  alertLine?: { color?: string; width?: number; style?: "solid" | "dashed" | "dotted" };
  /** Chart settings › Status line: what the legend shows (all shown when left out). */
  statusLine?: { title?: boolean; ohlc?: boolean; change?: boolean; volume?: boolean; indicatorArguments?: boolean; indicatorValues?: boolean };
  /** Volume footprint display settings (when chartType is "footprint"). */
  footprint?: FootprintSettings;
  /** Chart settings › Events: bottom-of-pane event badges (all on by default). */
  events?: EventMarksSettings;
  /** Historical fills only. Applies to this chart, including any visible backtest layers. */
  tradeMarkers?: { labels?: "en" | "zh" | "off"; size?: 1 | 1.6 | 2 };
  [key: string]: unknown;
}

export interface ChartDocument {
  id: string;
  instrument: Instrument;
  series: SeriesId;
  chartType: ChartType;
  projection: Projection;
  panes: Pane[];
  indicators: Indicator[];
  drawings: Record<string, Drawing[]>;
  comparisons: Comparison[];
  display: Display;
  layers: SavedLayer[];
}
export type SavedLayer = Omit<ResearchLayer, "markers" | "series"> & {
  visible: boolean;
  version: string;
  symbol: string;
  markerCount?: number | null;
  hasMarkerFile?: boolean;
};

export interface SlicedResearchMarker {
  time: string;
  timeMs?: number;
  side: "buy" | "sell";
  price: number;
  quantity: number;
  positionId?: string | null;
  label?: string | null;
}

export interface MarkerSliceResult {
  markers: SlicedResearchMarker[];
  total: number;
  sampled: boolean;
}

export type StoredResearchLayer = ResearchLayer & {
  digest?: string;
  hasMarkerFile?: boolean;
  markerCount?: number | null;
};

export interface ChartState { chartId: string; revision: number; document: ChartDocument; drawingGroup: string; canUndo: boolean; canRedo: boolean }
export interface ChartMutationState extends ChartState { syncedCharts?: ChartState[] }

export type Command =
  | { type: "layer.visible"; id: string; visible: boolean }
  | { type: "layer.delete"; id: string }
  | { type: "drawing.add"; value: Drawing }
  | { type: "drawing.update"; id: string; patch: Partial<Pick<Drawing, "points" | "paneId" | "text" | "style" | "settings" | "visibility" | "locked" | "visible" | "name" | "sync">> }
  | { type: "drawing.delete"; id: string }
  | { type: "drawing.bulk"; ids?: string[] | null; locked?: boolean; visible?: boolean; remove?: true }
  | { type: "drawing.duplicate"; ids: string[] }
  | { type: "drawing.reorder"; id: string; direction: -1 | 1 }
  | { type: "drawings.replace"; drawings: Drawing[] }
  | { type: "indicator.add"; value: Indicator }
  | { type: "indicator.update"; id: string; patch: Partial<Pick<Indicator, "params" | "paneId" | "visible" | "name" | "styles">> }
  | { type: "indicator.delete"; id: string }
  | { type: "indicator.duplicate"; id: string }
  | { type: "indicator.reorder"; id: string; direction: -1 | 1 }
  | { type: "indicators.replace"; indicators: Indicator[]; panes: Pane[] }
  | { type: "pane.update"; id: string; height?: number; collapsed?: boolean }
  | { type: "pane.move"; id: string; direction: -1 | 1 }
  | { type: "comparison.add"; id: string; instrumentId: string; scale?: Comparison["scale"]; color?: string | null }
  | { type: "comparison.update"; id: string; scale?: Comparison["scale"]; color?: string | null; visible?: boolean }
  | { type: "comparison.delete"; id: string }
  | { type: "display.update"; patch: Record<string, unknown> }
  | { type: "display.replace"; display: Display }
  | { type: "selection.set"; instrumentId?: string; timeframe?: string; priceBasis?: "last" | "mark" | "index"; adjustment?: "raw" | "split" | "split_dividend"; adjustmentAnchor?: "latest" | "earliest"; importId?: string | null }
  | { type: "chart_type.set"; chartType: ChartType; projection?: Projection };

// ── objects ──────────────────────────────────────────────────────────────

export interface IndicatorInput { id: string; title: string; type: string; default: unknown; min?: number | null; max?: number | null; step?: number | null; options?: unknown[] | null; group?: string | null; tooltip?: string | null }
export interface CatalogEntry { source: "builtin" | "user" | "derived"; id: string; title: string; shortTitle: string; description: string; category: string; overlay: boolean; digest: string; inputs: IndicatorInput[]; alertConditions: string[]; visibleRange: boolean; readsSignals?: boolean; codeSignalChannels?: string[]; error?: string | null; line?: number | null }

export type Operand =
  | { kind: "price"; field: "close" | "open" | "high" | "low" | "hl2" | "hlc3" | "ohlc4" | "volume" }
  | { kind: "indicator"; definition: IndicatorRef; params: Record<string, Scalar>; output: string }
  | { kind: "drawing"; chartId: string; drawingId: string }
  | { kind: "value"; value: number }
  | { kind: "alertcondition"; definition: IndicatorRef; params: Record<string, Scalar>; condition: string };
export type ConditionOp = "crossing" | "crossing_up" | "crossing_down" | "greater" | "less" | "entering_channel" | "exiting_channel" | "inside_channel" | "outside_channel" | "moving_up" | "moving_down" | "moving_up_percent" | "moving_down_percent" | "triggered";
export interface Condition { left: Operand; op: ConditionOp; right?: Operand | null; right2?: Operand | null; amount?: number | null; bars?: number | null }
export type Frequency = "once" | "once_per_bar" | "once_per_bar_close" | "once_per_minute";
export interface AlertChannels {
  toast: boolean;
  sound: boolean;
  mobile: boolean;
  soundId?: string | null;
  soundDuration?: number | null;
  soundVolume?: number | null;
}
export interface AlertSpec {
  target: { kind: "series"; instrument: Instrument; series: SeriesId; chartId?: string | null } | { kind: "watchlist"; watchlistId: string; timeframe: string };
  conditions: Condition[]; frequency: Frequency; expiresAt?: number | null; message: string; name?: string | null;
  channels: AlertChannels;
}
export interface Reason { code: string; message: string; detail?: string | null; line?: number | null }
/** What a new alert's notification starts with; global (Settings › Chart). Delivery is the platform's. */
export interface AlertDefaults { toast: boolean; sound: boolean; mobile?: boolean; soundId?: string; soundDuration?: number; soundVolume?: number }
export interface Alert extends AlertSpec {
  id: string; revision: number; state: "active" | "paused" | "triggered" | "expired"; reason?: Reason | null; source?: Reason | null;
  outdated: boolean; createdAt: number; updatedAt?: number | null; lastFiredAt?: number | null; fireCount: number;
}
export interface SoundEntry { id: string; name: string; builtin: boolean; duration: number }
export interface Fired { id: string; alertId: string; alertName?: string | null; timeframe?: string | null; at: number; barTime: number; instrumentId: string; symbol: string; message: string; value?: number | null; delivered: Record<string, "sent" | "failed"> }
export interface Section { id: string; name: string; members: { instrument: Instrument }[] }
export interface Watchlist { id: string; name: string; revision: number; sections: Section[] }
export interface Template { id: string; kind: "indicators" | "chart" | "drawing"; name: string; content: Record<string, unknown> }
/** The indicator processes and Chart's database; anything but ok is shown in the status bar. */
export interface Health {
  pine: { state: "ok" | "starting" | "restarting" | "down"; reason: string | null };
  alertStore: { state: "ok" | "failing"; reason: string | null };
}

// ── routes: path → [body, response] ──────────────────────────────────────

type Empty = Record<string, never>;
export interface Routes {
  "/layers/stored": [{ chartId: string; id: string }, StoredResearchLayer];
  "/layers/file": [FileRef, StoredResearchLayer];
  "/layers/history": [Pick<ResearchLayer, "instrumentId" | "adjustment" | "timeframe" | "window">, { bars: Bars; zone: string; priceFormat: PriceFormat }];
  "/layers/markers": [{ chartId?: string; digest?: string; markerFile?: FileRef; start?: number; end?: number; limit?: number }, MarkerSliceResult];
  "/charts/open": [{ chartId: string }, ChartState];
  /** Which chart of this workspace stands for each chart a panel names (a copied workspace's panels name the original's). */
  "/charts/adopt": [{ chartIds: string[] }, { charts: Record<string, string> }];
  "/charts/create": [{ instrumentId?: string; timeframe?: string; priceBasis?: "last" | "mark" | "index"; importId?: string; copyOf?: string }, ChartState];
  "/charts/commit": [{ chartId: string; baseRevision: number; commands: Command[]; syncChartIds?: string[] }, ChartMutationState];
  "/charts/undo": [{ chartId: string; syncChartIds?: string[] }, ChartMutationState];
  "/charts/redo": [{ chartId: string; syncChartIds?: string[] }, ChartMutationState];
  "/charts/save": [{ charts: { chartId: string; revision: number }[] }, Empty];
  "/charts/backfill": [{ chartId: string; to?: number; bars?: number; direction?: "backward" | "forward"; end?: number }, { loaded: number; reachedStart: boolean; limitReached: boolean; hasMoreAfter?: boolean; reattached?: boolean }];
  "/charts/jump-latest": [{ chartId: string }, { switched: boolean; rows: number }];
  "/charts/avwap-prefix": [{ chartId: string; anchorTime: number; windowStart: number }, { cumPV: number; cumV: number; missingVolumeCount: number; hasGap: boolean; barCount: number }];
  /** The visible range for indicators that read it: first and last visible bar times, or the newest `bars` while the
      right edge is on the newest bar, plus empty bar slots visible to the right of the last bar. */
  "/charts/view": [{ chartId: string; left: number; right: number; rightMargin?: number } | { chartId: string; bars: number; rightMargin?: number }, Empty];
  "/charts/refresh": [{ chartId: string; force?: boolean }, Empty];
  "/charts/retry-indicator": [{ chartId: string; instanceId?: string }, Empty];
  "/charts/export": [{ chartId: string; format: "csv" | "json" | "parquet" }, { filename: string; mediaType: string; rows: number; downloadId: string; file: FileRef }];
  "/panel/ack": [{ requestId: string; ok: boolean; result?: Record<string, unknown> | null; errorCode?: string | null; errorMessage?: string | null; ignored?: boolean }, Empty];
  "/replay/start": [{ chartId: string; at: number; syncChartIds?: string[] }, { warnings?: string[] }];
  "/replay/step": [{ chartId: string; bars?: number; syncChartIds?: string[] }, Empty];
  "/replay/stop": [{ chartId: string; syncChartIds?: string[] }, Empty];
  /** `folder`: the absolute path of the user's indicators folder. */
  "/indicators/catalog": [Empty, { folder: string; entries: CatalogEntry[] }];
  "/indicators/reload": [Empty, Empty];
  "/alerts/create": [{ spec: AlertSpec }, Alert];
  "/alerts/update": [{ alertId: string; revision: number; spec: AlertSpec }, Alert];
  "/alerts/update-latest": [{ alertId: string; revision: number }, Alert];
  "/alerts/check-health": [Empty, Empty];
  "/alerts/state": [{ alertId: string; revision: number; state: "active" | "paused" }, Alert];
  "/alerts/pause-all": [Empty, { paused: number }];
  "/alerts/restart-inactive": [Empty, { restarted: number; skippedExpired: number; failed: number }];
  "/alerts/delete": [{ alertId: string }, Empty];
  "/alerts/delete-inactive": [Empty, { deleted: number }];
  "/alerts/log": [{ alertId?: string; before?: number; limit?: number }, { events: Fired[]; next: number | null }];
  "/alerts/log/clear": [{ id?: string | null }, { cleared: number }];
  "/sounds/list": [Empty, { sounds: SoundEntry[] }];
  "/sounds/upload": [{ name: string; data: string }, SoundEntry];
  "/sounds/delete": [{ soundId: string }, Empty];
  "/sounds/preview": [{ soundId?: string | null; volume?: number; duration?: number }, Empty];
  "/sounds/stop": [Empty, Empty];
  "/templates/save": [{ templateId?: string; kind: Template["kind"]; name: string; content: Record<string, unknown> }, Template];
  "/templates/delete": [{ templateId: string }, Empty];
}

// ── chart stream (`chart.chart`) ─────────────────────────────────────────

export interface BarColumnsItem { time: number[]; closeTime: number[]; open: number[]; high: number[]; low: number[]; close: number[]; volume: (number | null)[]; sourceTime?: number[] }
export type MarketState = "connecting" | "live" | "delayed" | "history_only" | "market_closed" | "recovering" | "failed";
export interface ProblemRemedy {
  label: string;
  action: string;
  input?: Record<string, unknown>;
  view?: string | null;
  props?: Record<string, unknown> | null;
}
export interface MarketProblem { program?: string | null; code: string; message: string; sourceId?: string | null; status?: number | null; retryAt?: string | null; remedy?: ProblemRemedy | null }

export interface RealizedLiquidationRow {
  priceLow: number;
  priceHigh: number;
  priceMid: number;
  longUsd: number;
  shortUsd: number;
}

export interface RealizedLiquidationColors {
  long?: string | null;
  short?: string | null;
}

export interface HeatmapGridLevel {
  price: number;
  longQty: number;
  shortQty: number;
}

export interface HeatmapGridColumn {
  time: number;
  levels: HeatmapGridLevel[];
}

export interface HeatmapGridData {
  colorMode: "bipolar" | "intensity";
  priceStep: number;
  columns: HeatmapGridColumn[];
}

export type ChartItem =
  | { type: "document"; revision: number; document: ChartDocument; drawingGroup: string; canUndo: boolean; canRedo: boolean }
  | ({ type: "bars"; op: "replace" | "append" | "splice"; replay: boolean; replayStep?: boolean; start?: number; priceFormat?: PriceFormat; hasMoreBefore?: boolean; hasMoreAfter?: boolean; limitReached?: boolean; partial?: boolean; liveOnly?: boolean; windowRows?: number; boxSize?: number | null } & BarColumnsItem)
  | { type: "price_format"; priceFormat: PriceFormat }
  | { type: "update"; replay: boolean; bar: { time: number; closeTime: number; open: number; high: number; low: number; close: number; volume: number | null } }
  | { type: "status"; state: MarketState; problem: MarketProblem | null; since: number; delayMinutes?: number | null }
  | { type: "indicator"; instanceId: string; op: "replace" | "append" | "update" | "splice"; replay: boolean; start?: number; meta?: PineMeta[]; time: number[]; values: Record<string, (number | null)[]>; colors: Record<string, unknown[]>; drawings?: PineDrawingSet & { t?: string }; drawingChanges?: PineDrawingChanges; barIndexOffset?: number; behindChart?: boolean; noScale?: boolean; statusText?: string | null; statusDetail?: string | null; remedy?: ProblemRemedy | null; profileRows?: RealizedLiquidationRow[] | null; profileDock?: "left" | "right"; profileColors?: RealizedLiquidationColors | null; heatmapGrid?: HeatmapGridData | null }
  | { type: "indicator_error"; instanceId: string; code: string; message: string; line?: number }
  | { type: "comparison"; comparisonId: string; op: "replace" | "append" | "update"; time: number[]; value: (number | null)[]; priceFormat?: PriceFormat }
  | { type: "replay"; active: boolean; at: number | null; end: boolean }
  | { type: "navigate"; requestId: string; op: "goto_time" | "goto_range" | "jump_latest" | "reset_view" | "set_auto_scale"; at?: number; from?: number; to?: number | null; autoScale?: boolean };

// ── workspace stream (`chart.workspace`) ─────────────────────────────────

export interface PanelCommand {
  panelId?: string;
  arrangement?: string;
  charts?: string[];
  activeChartId?: string;
  sync?: Partial<{ symbol: boolean; interval: boolean; crosshair: boolean; time: boolean; dateRange: boolean; drawings: boolean; replay: boolean; timeZone: boolean }>;
  lockedCharts?: Record<string, boolean>;
  dom?: boolean;
  rightPanel?: "watchlist" | "alerts" | "objects" | null;
}

export type WorkspaceItem =
  | { type: "snapshot"; alerts: Alert[]; templates: Template[]; alertDefaults: AlertDefaults; health: Health }
  | ({ type: "health" } & Health)
  | { type: "alert_defaults"; value: AlertDefaults }
  | { type: "chart"; chartId: string; revision: number; saved: boolean }
  | { type: "chart_removed"; chartId: string }
  | { type: "panel_command"; requestId: string; command: PanelCommand }
  | { type: "alert"; value: Alert } | { type: "template"; value: Template }
  | { type: "alert_removed" | "template_removed"; id: string }
  | { type: "fired"; event: Fired }
  | { type: "fired_cleared"; id: string | null }
  | { type: "catalog" };

export type { Drawing, DrawingStyle, Point, TimeframeBand, TimeUnit };
