/* The Chart frontend's one store: what the backend confirmed (chart documents, workspace objects) plus local
   state (layouts, the pointer, open menus). Chart data streams live in each chart's feed; the store holds the feed. */
import { createStore } from "zustand/vanilla";
import { useStore as useZustand } from "zustand";
import { Platform, type Json, type ModuleContext } from "@talyx/sdk";
import { t } from "./i18n";
import { onPageVisible, post, reconnectDelay, subscribeChart, subscribeWorkspace } from "./api";
import { DEFAULT_TERMINAL_STREAM_CODES, ManagedStream } from "./managedStream";
import { ARRANGEMENTS, arrangement, validTrackWeights } from "./chart/layouts";
import { canonicalTimeframe, isDailyOrLonger, isDrawingVisibleOnTimeframe, normalizeTimeframeList, sameTimeframe } from "./chart/timeframes";
import { ChartFeed } from "./feed";
import type { Magnet } from "./drawings/controller";
import { clampMagnetRange, DEFAULT_STRONG_RANGE, DEFAULT_WEAK_RANGE, MAX_MAGNET_RANGE } from "./drawings/magnet";
import type { OverlayType } from "./drawings/registry";
import type { Drawing } from "./drawings/types";
import { PRICE_PANE } from "./wire";
import type { Alert, AlertDefaults, CatalogEntry, ChartItem, ChartMutationState, ChartState, Command, Fired, Health, IndicatorRef, MarketProblem, MarketState, PanelCommand, ProblemRemedy, Template, Watchlist, WorkspaceItem } from "./wire";
import type { ContractTypes as MarketTypes } from "../../market/public/ts/types";

export interface InstrumentCapabilities {
  trades: boolean;
  orderBook: boolean;
  liveOrderBook: boolean;
  subMinute?: boolean;
  subMinuteReason?: string | null;
  supportsFootprint?: boolean;
  barTimeframes?: string[];
  subMinuteTimeframes?: string[];
  supportedCapabilities?: ReadonlySet<string>;
  priceBases?: ReadonlySet<string>;
  loaded: boolean;
}

export interface DomBookSnapshot {
  bids: [number, number][];
  asks: [number, number][];
  status: "connecting" | "live" | "error";
  error: string | null;
  updatedAt: number;
}

export type HeatmapNoteState = "loading" | "ready" | "no_data" | "daily" | "subminute" | "unsupported" | null;

/** Why newer data is being loaded in the background: Market's older bars for a history backfill ("history"), or a
    series the user switched to whose document the backend has not answered yet ("series"). */
export type DataLoadingReason = "history" | "series";

export interface ChartEntry {
  chart: ChartState | null;
  status: { state: MarketState; problem: MarketProblem | null; since: number; delayMinutes?: number | null } | null;
  indicatorErrors: Record<string, { code: string; message: string; line?: number }>;
  replay: { active: boolean; at: number | null; end: boolean } | null;
  /** The stream ended with an error, or a change was refused; shown on the chart until the next good news. */
  error: string | null;
  errorCode?: string | null;
  errorRemedy?: ProblemRemedy | null;
  errorRemedyDirection?: "backward" | "forward" | null;
  retryOperation?: () => void;
  feed: ChartFeed;
  selectedDrawing: string | null;
  /** Drawing IDs created or edited during the current active replay session (in-memory only, cleared on replay exit). */
  replayAllowedDrawings?: readonly string[];
  /** Incremented whenever drawings are explicitly cleared so open bindings cancel any active preview/making stroke. */
  drawingsClearedSeq?: number;
  /** What to bring into view once the bars reach it: a time to centre (go to date, a dated open target) or a range
      (the bottom bar's 1D…All); cleared when shown. */
  focus: Focus | null;
  /** The exchange's time zone from Market's calendar (UTC for 24/7 markets); null until known. */
  exchangeZone: string | null;
  /** The view reaches the oldest loaded bar (the legend then says when no older bars will come). */
  atStart: boolean;
  /** The price scale fits the visible bars (TradingView's Auto); dragging the scale turns it off. */
  autoScale: boolean;
  /** When chartType is "footprint": why it is currently drawn as standard candles, or null when footprint clusters render. */
  footprintDegraded: "zoom" | "no_trades" | null;
  /** Whether historical tick trades for the visible footprint range are currently being fetched. */
  footprintLoading?: boolean;
  /** Background data load hint ("history" or "series"), or null: shows a quiet pill while keeping the chart usable. */
  dataLoading?: DataLoadingReason | null;
  /** Quiet status note for the Liquidity Heatmap legend row. */
  heatmapState: HeatmapNoteState;
  /** Live order-book state for the independent right-hand DOM Ladder panel. */
  domBook: DomBookSnapshot | null;
  /** Whether the chart's ChartView canvas instance is mounted and ready for snapshots. */
  viewReady?: boolean;
}

/** `seriesId` / `instrumentId`: wait for that target's bars so an old symbol never consumes a pending focus. */
export type Focus = ({ at: number } | { from: number; to: number | null; research?: boolean }) & { seriesId?: string; instrumentId?: string };

export interface SyncOptions {
  symbol: boolean;
  interval: boolean;
  crosshair: boolean;
  time: boolean;
  dateRange: boolean;
  drawings: boolean;
  replay?: boolean;
  timeZone?: boolean;
}
/** Starred timeframes sit on the top bar; starred chart types head the chart type menu; starred drawing tools float. */
export interface Favorites { timeframes: string[]; chartTypes: string[]; indicators: string[]; drawingTools: string[] }
/** The floating favorite-tools toolbar's position in its chart area (top-left, pixels) and whether it is hidden. */
export interface FavoriteToolsUi { x: number; y: number; hidden: boolean }
export const DEFAULT_FAVORITE_TOOLS: FavoriteToolsUi = { x: 8, y: 84, hidden: true };
/** Default OHLC snap radii in pixels for weak and strong magnets (Chart settings › Magnet). */
export { DEFAULT_WEAK_RANGE, DEFAULT_STRONG_RANGE };
export const MAGNET_RANGE_MAX = MAX_MAGNET_RANGE;

export interface Layout {
  arrangement: string;
  charts: string[];
  active: string;
  sync: SyncOptions;
  favorites: Favorites;
  customTimeframes?: string[];
  lockedCharts?: Record<string, boolean>;
  colWeights?: number[];
  rowWeights?: number[];
  magnet?: Magnet;
  weakRange?: number;
  strongRange?: number;
  favoriteTools?: FavoriteToolsUi;
  /** Hide pre-existing drawings anchored strictly after the replay cutoff during bar replay (default true). */
  replayHideFutureDrawings?: boolean;
  /** Selected global watchlist ID persisted per Chart panel. */
  watchlistId?: string | null;
}

export const DEFAULT_FAVORITES: Favorites = {
  timeframes: ["1m", "5m", "15m", "1h", "4h", "1d", "1w"],
  chartTypes: ["candles", "line", "area"],
  indicators: [],
  drawingTools: ["trendline", "hline", "rect", "brush"],
};
export const MAX_WORKSPACE_CHARTS = 8;

export function magnetOf(value: unknown): Magnet {
  return value === "weak" || value === "strong" ? value : "off";
}

export function magnetRangeOf(value: unknown, fallback: number): number {
  if (typeof value !== "number") return fallback;
  return clampMagnetRange(value) ?? fallback;
}

/** Normalize weak/strong magnet ranges: both within 0..500 px and strong >= weak (never shrinking weak). */
export function magnetRanges(weak: unknown, strong: unknown): { weakRange: number; strongRange: number } {
  const first = magnetRangeOf(weak, DEFAULT_WEAK_RANGE);
  const second = magnetRangeOf(strong, DEFAULT_STRONG_RANGE);
  return { weakRange: first, strongRange: Math.max(first, second) };
}

/** Normalize a layout (including pre-PR saved workspaces) so favorites, magnet, ranges, and favoriteTools are always valid. */
export function withLayoutDefaults(layout: Layout): Layout {
  const rawFavorites = layout.favorites ?? DEFAULT_FAVORITES;
  const favorites: Favorites = {
    timeframes: Array.isArray(rawFavorites.timeframes)
      ? normalizeTimeframeList(rawFavorites.timeframes)
      : [...DEFAULT_FAVORITES.timeframes],
    chartTypes: Array.isArray(rawFavorites.chartTypes) ? rawFavorites.chartTypes : [...DEFAULT_FAVORITES.chartTypes],
    indicators: Array.isArray(rawFavorites.indicators) ? rawFavorites.indicators : [...DEFAULT_FAVORITES.indicators],
    drawingTools: Array.isArray(rawFavorites.drawingTools) ? rawFavorites.drawingTools : [...DEFAULT_FAVORITES.drawingTools],
  };
  const customTimeframes = Array.isArray(layout.customTimeframes)
    ? normalizeTimeframeList(layout.customTimeframes)
    : [];
  const { customTimeframes: _ignoredCustom, colWeights: rawColWeights, rowWeights: rawRowWeights, ...restLayout } = layout;
  const shape = arrangement(layout.arrangement);
  const colWeights = shape ? validTrackWeights(rawColWeights, shape.cols) : undefined;
  const rowWeights = shape ? validTrackWeights(rawRowWeights, shape.rowsCount) : undefined;
  const place = layout.favoriteTools;
  const rawSync = layout.sync as Partial<SyncOptions> | undefined;
  return {
    ...restLayout,
    ...(customTimeframes.length ? { customTimeframes } : {}),
    ...(colWeights ? { colWeights } : {}),
    ...(rowWeights ? { rowWeights } : {}),
    sync: {
      symbol: Boolean(rawSync?.symbol),
      interval: Boolean(rawSync?.interval),
      crosshair: rawSync?.crosshair !== false,
      time: Boolean(rawSync?.time),
      dateRange: Boolean(rawSync?.dateRange),
      drawings: Boolean(rawSync?.drawings),
      replay: Boolean(rawSync?.replay),
      timeZone: Boolean(rawSync?.timeZone),
    },
    favorites,
    magnet: magnetOf(layout.magnet),
    ...magnetRanges(layout.weakRange, layout.strongRange),
    favoriteTools: place && Number.isFinite(place.x) && Number.isFinite(place.y) && place.x >= 0 && place.y >= 0
      ? { x: place.x, y: place.y, hidden: place.hidden === true }
      : { ...DEFAULT_FAVORITE_TOOLS },
    replayHideFutureDrawings: layout.replayHideFutureDrawings !== false,
  };
}

/** Total charts open across all mounted Chart panels in this workspace (optionally excluding one panel). */
export function workspaceChartCount(excludePanelId?: string): number {
  let total = 0;
  for (const [id, layout] of Object.entries(store.getState().layouts)) {
    if (id !== excludePanelId) total += layout.charts.length;
  }
  return total;
}

export interface PanelUi {
  tool: OverlayType | null;
  magnet: Magnet;
  weakRange: number;
  strongRange: number;
  keepDrawing: boolean;
  drawingsLocked: boolean;
  drawingsHidden: boolean;
  /** Hide pre-existing drawings anchored strictly after the replay cutoff during bar replay (persisted in Layout). */
  replayHideFutureDrawings: boolean;
  rightPanel: "watchlist" | "alerts" | "objects" | null;
  /** The bottom panel's open tab (script editor), and its height in pixels. */
  bottomPanel: "editor" | null;
  bottomHeight: number;
  /** The indicator open in the editor: one of the user's (editable) or a built-in (its code, read-only). */
  script: IndicatorRef | null;
  /** Width of the right panel in pixels (dragged on its edge). */
  rightWidth: number;
  /** The chart whose replay start is being picked (Replay in the top bar). */
  replayPick: string | null;
  /** Per-chart normalized relative position [0..1] of the floating replay toolbar inside its pane (absent = default bottom-center). */
  replayBarPosByChart: Record<string, { rx: number; ry: number }>;
  /** Whether the live DOM ladder overlay is shown inside the active chart's price axis. */
  dom: boolean;
  /** The floating favorite-tools toolbar position and visibility. */
  favoriteTools: FavoriteToolsUi;
}

/** The one overlay a panel has open (a dialog or a large popover); menus keep their own open state. */
export type Overlay =
  | { kind: "symbol"; mode: "symbol" | "compare"; query: string }
  | { kind: "symbol"; mode: "watchlist"; query: string; watchlistId: string }
  | { kind: "indicators" }
  | { kind: "indicatorSettings"; chartId: string; indicatorId: string }
  | { kind: "drawingSettings"; chartId: string; drawingId: string; tab?: "text" }
  | { kind: "alert"; chartId: string; alertId?: string; cloneFromAlertId?: string; initialError?: string; price?: number; drawingId?: string }
  | { kind: "settings"; chartId: string }
  | { kind: "goto"; chartId: string }
  | { kind: "replayDate"; chartId: string }
  | { kind: "remedy"; chartId: string; remedy: ProblemRemedy; onCompleted?: () => void };

export interface State {
  charts: Record<string, ChartEntry>;
  /** Bar index under the pointer per chart (null/absent: newest bar), decoupled from ChartEntry to avoid tree re-renders on mousemove. */
  hoverByChart: Record<string, number | null>;
  /** Crosshair position and price in the price pane per chart for PricePlus, decoupled from ChartEntry. */
  pricePointerByChart: Record<string, PricePointer | null>;
  overlays: Record<string, Overlay | null>;
  layouts: Record<string, Layout>;
  ui: Record<string, PanelUi>;
  alerts: Record<string, Alert>;
  watchlists: Record<string, Watchlist>;
  templates: Record<string, Template>;
  fired: Fired[];
  firedClearedAll: number;
  clearedFiringIds: Record<string, true>;
  alertDefaults: AlertDefaults | null;
  catalog: CatalogEntry[] | null;
  /** Loading lifecycle for the indicator catalog, decoupled from the workspace stream error banner. */
  catalogStatus: "idle" | "loading" | "ready" | "error";
  catalogError: string | null;
  /** The absolute path of the user's indicators folder (from the catalog). */
  indicatorsFolder: string | null;
  health: Health | null;
  /** The workspace stream could not be had: watchlists, alerts and templates wait. */
  workspaceError: string | null;
  /** Charts that differ from the revision the workspace was last saved with. */
  unsaved: Record<string, boolean>;
  /** Cached real per-instrument data capabilities from market.read_coverage. */
  capabilities: Record<string, InstrumentCapabilities>;
  /** Platform external signal channels keyed by channelId (for display names in legend and settings). */
  signalChannels: Record<string, Platform.SignalChannel>;
  signalChannelsLoaded: boolean;
}

export const store = createStore<State>(() => ({ charts: {}, hoverByChart: {}, pricePointerByChart: {}, overlays: {}, layouts: {}, ui: {}, alerts: {}, watchlists: {}, templates: {}, fired: [], firedClearedAll: 0, clearedFiringIds: {}, alertDefaults: null, catalog: null, catalogStatus: "idle", catalogError: null, indicatorsFolder: null, health: null, workspaceError: null, unsaved: {}, capabilities: {}, signalChannels: {}, signalChannelsLoaded: false }));
export const useStore = <T,>(select: (state: State) => T): T => useZustand(store, select);

export function newPanelUi(layout?: Layout): PanelUi {
  const kept = layout ? withLayoutDefaults(layout) : null;
  return {
    tool: null,
    magnet: kept?.magnet ?? "off",
    weakRange: kept?.weakRange ?? DEFAULT_WEAK_RANGE,
    strongRange: kept?.strongRange ?? DEFAULT_STRONG_RANGE,
    keepDrawing: false,
    drawingsLocked: false,
    drawingsHidden: false,
    replayHideFutureDrawings: kept?.replayHideFutureDrawings ?? true,
    rightPanel: null,
    rightWidth: 300,
    bottomPanel: null,
    bottomHeight: 300,
    script: null,
    replayPick: null,
    replayBarPosByChart: {},
    dom: false,
    favoriteTools: { ...(kept?.favoriteTools ?? DEFAULT_FAVORITE_TOOLS) },
  };
}

const setChart = (chartId: string, change: (entry: ChartEntry) => Partial<ChartEntry>) =>
  store.setState(state => {
    const entry = state.charts[chartId];
    return entry ? { charts: { ...state.charts, [chartId]: { ...entry, ...change(entry) } } } : {};
  });

export const chartEntry = (chartId: string): ChartEntry => store.getState().charts[chartId];

/** Unified observation cutoff for a chart: `null` in live mode; exact inclusive end ms in replay mode. */
export function effectiveCutoff(entry: ChartEntry | undefined): number | null {
  if (!entry?.replay?.active) return null;
  const times = entry.feed.bars.time;
  const closes = entry.feed.bars.closeTime;
  if (times.length > 0) {
    const lastOpen = times[times.length - 1];
    const lastClose = closes[times.length - 1];
    const barEnd = Number.isFinite(lastClose) && lastClose > lastOpen ? lastClose - 1 : lastOpen;
    if (entry.replay.at !== null && Number.isFinite(entry.replay.at)) {
      return Math.max(barEnd, entry.replay.at);
    }
    return barEnd;
  }
  return entry.replay.at ?? null;
}

/** Record drawing IDs created or edited during an active replay session so anti-spoiler keeps them visible
    until replay exits or the chart switches/closes. Pure in-memory state (never persisted to Drawing). */
export function allowReplaySessionDrawings(chartId: string, ids: readonly string[]): void {
  if (!ids.length) return;
  const entry = store.getState().charts[chartId];
  if (!entry?.replay?.active) return;
  const existing = entry.replayAllowedDrawings ?? [];
  const added = ids.filter(id => id && !existing.includes(id));
  if (!added.length) return;
  setChart(chartId, current => {
    if (!current.replay?.active) return {};
    const cur = current.replayAllowedDrawings ?? [];
    const merged = [...cur];
    for (const id of added) {
      if (!merged.includes(id)) merged.push(id);
    }
    return { replayAllowedDrawings: merged };
  });
}

/** Whether a drawing is currently hidden by replay anti-spoiler (pre-existing & strictly after replay cutoff). */
export function isDrawingHiddenByReplay(
  entry: ChartEntry | undefined,
  ui: Pick<PanelUi, "replayHideFutureDrawings"> | undefined,
  drawing: Pick<Drawing, "id" | "points">,
): boolean {
  if (ui?.replayHideFutureDrawings === false) return false;
  const cutoff = effectiveCutoff(entry);
  if (cutoff === null) return false;
  if (entry?.replayAllowedDrawings?.includes(drawing.id)) return false;
  return drawing.points.length > 0 && drawing.points.every(point => point.time > cutoff);
}

/** Whether a drawing is currently hidden in the chart (explicitly, globally, by timeframe, or by replay anti-spoiler). */
export function isDrawingEffectivelyHidden(
  entry: ChartEntry | undefined,
  ui: Pick<PanelUi, "drawingsHidden" | "replayHideFutureDrawings"> | undefined,
  drawing: Pick<Drawing, "id" | "points"> & { visible?: boolean; visibility?: Drawing["visibility"] },
): boolean {
  if (drawing.visible === false || ui?.drawingsHidden) return true;
  const timeframe = entry?.chart?.document.series.timeframe;
  if (!isDrawingVisibleOnTimeframe(drawing.visibility, timeframe)) return true;
  if (isDrawingHiddenByReplay(entry, ui, drawing)) return true;
  return false;
}

/** The zone the chart's times are shown in: the one chosen in its display, else the exchange's. */
export function shownZone(entry: ChartEntry | undefined): string {
  const chosen = entry?.chart?.document.display.timeZone ?? "exchange";
  return chosen === "exchange" ? entry?.exchangeZone ?? "UTC" : chosen;
}

/** The zone the chart's bars are labelled in (matching ChartBinding.zone): daily+ bars always use exchange timezone. */
export function chartBarZone(entry: ChartEntry | undefined): string {
  const tf = entry?.chart?.document.series.timeframe;
  if (tf && isDailyOrLonger(tf)) return entry?.exchangeZone ?? "UTC";
  return shownZone(entry);
}

/** Newer document wins; commits and the stream both deliver one. */
function takeChart(chartId: string, chart: ChartState): void {
  const entry = store.getState().charts[chartId];
  if (!entry || (entry.chart && entry.chart.revision >= chart.revision)) return;
  lastSyncErrors.delete(chartId);
  // Another series: the old one's bars, rows, order-flow caches and data state go at once; the new series' items follow on the stream.
  const seriesChanged = Boolean(entry.chart && entry.chart.document.series.seriesId !== chart.document.series.seriesId);
  if (seriesChanged) {
    const instrumentChanged = entry.chart!.document.instrument.instrumentId !== chart.document.instrument.instrumentId;
    setHover(chartId, null);
    setPricePointer(chartId, null);
    setChart(chartId, () => ({
      status: null,
      indicatorErrors: {},
      footprintDegraded: null,
      footprintLoading: false,
      heatmapState: null,
      dataLoading: null,
      ...(instrumentChanged ? { domBook: null, exchangeZone: null, replayAllowedDrawings: [] } : {}),
    }));
    entry.feed.reset(chart.revision);
  } else if (entry.chart) {
    // Clear stale indicator data/status and indicator errors when an indicator is removed or its
    // params/definition change so the legend immediately returns to "calculating" during recomputation.
    const prevById = new Map((entry.chart.document.indicators ?? []).map(ind => [ind.id, ind]));
    const nextById = new Map((chart.document.indicators ?? []).map(ind => [ind.id, ind]));
    let pruned: Record<string, { code: string; message: string; line?: number }> | null = null;
    for (const [id, before] of prevById.entries()) {
      const after = nextById.get(id);
      const changed =
        !after
        || JSON.stringify(before.params ?? null) !== JSON.stringify(after.params)
        || JSON.stringify(before.definition ?? null) !== JSON.stringify(after.definition);
      if (!changed) continue;
      entry.feed.clearIndicator(id);
      if (entry.indicatorErrors && id in entry.indicatorErrors) {
        if (!pruned) pruned = { ...entry.indicatorErrors };
        delete pruned[id];
      }
    }
    if (entry.indicatorErrors) {
      for (const id of Object.keys(entry.indicatorErrors)) {
        if (!nextById.has(id)) {
          if (!pruned) pruned = { ...entry.indicatorErrors };
          delete pruned[id];
        }
      }
    }
    if (pruned) setChart(chartId, () => ({ indicatorErrors: pruned! }));
  }
  const keepPaymentError = !seriesChanged && isPaymentErrorRemedy(entry);
  setChart(chartId, () => ({
    chart,
    ...(keepPaymentError ? {} : { error: null, errorCode: null, errorRemedy: null, retryOperation: undefined }),
  }));
}

// ── charts ───────────────────────────────────────────────────────────────

interface ChartStreamHandle {
  ctx: ModuleContext;
  stream: ManagedStream<ChartItem>;
}

/** Each open chart's stream, and the module context (one activation of Chart) that opened it. */
const streams = new Map<string, ChartStreamHandle>();
const commitQueues = new Map<string, Promise<unknown>>();
/** Changes of a typed field (chart and field) that wait behind another change of their chart. */
const waitingCommits = new Map<string, { commands: Command[]; done: Promise<boolean> }>();
/** Pending initial `/charts/open` requests, awaited by `prepareSave()` so newly opening charts have a revision. */
const openPromises = new Map<string, Promise<unknown>>();
/** Most recent unresolved open/commit failure per chart, propagated by `settleCharts` so `prepareSave()` never silently saves stale revisions. */
const lastSyncErrors = new Map<string, Error>();

export type NavigateCommand = Extract<ChartItem, { type: "navigate" }>;
export type PanelCommander = (command: PanelCommand) => Promise<Record<string, unknown>>;
export type ChartNavigator = (command: NavigateCommand) => Promise<Record<string, unknown>>;

interface PanelCommanderEntry {
  handler: PanelCommander;
  isActive?: () => boolean;
}

const panelCommanders = new Map<string, PanelCommanderEntry>();
const chartNavigators = new Map<string, ChartNavigator>();
const panelEmptyHandlers = new Map<string, () => void>();
const handledPanelCommands = new Set<string>();
const MAX_HANDLED_PANEL_COMMANDS = 256;

export function registerPanelCommander(
  panelId: string,
  handler: PanelCommander,
  isActive?: () => boolean,
): () => void {
  const entry: PanelCommanderEntry = { handler, isActive };
  panelCommanders.set(panelId, entry);
  return () => { if (panelCommanders.get(panelId) === entry) panelCommanders.delete(panelId); };
}

function defaultPanelCommanderId(): string | undefined {
  for (const [panelId, entry] of panelCommanders) {
    if (entry.isActive?.()) return panelId;
  }
  return panelCommanders.keys().next().value;
}

function markPanelCommandHandled(requestId: string): boolean {
  if (handledPanelCommands.has(requestId)) return false;
  handledPanelCommands.add(requestId);
  if (handledPanelCommands.size > MAX_HANDLED_PANEL_COMMANDS) {
    const oldest = handledPanelCommands.values().next().value;
    if (oldest !== undefined) handledPanelCommands.delete(oldest);
  }
  return true;
}

export function registerChartNavigator(chartId: string, handler: ChartNavigator): () => void {
  chartNavigators.set(chartId, handler);
  return () => { if (chartNavigators.get(chartId) === handler) chartNavigators.delete(chartId); };
}

export function registerPanelEmptyHandler(panelId: string, handler: () => void): () => void {
  panelEmptyHandlers.set(panelId, handler);
  return () => { if (panelEmptyHandlers.get(panelId) === handler) panelEmptyHandlers.delete(panelId); };
}

export function errorCodeOf(error: unknown): string {
  const code = (error as { code?: unknown })?.code;
  return typeof code === "string" && code ? code : "unavailable";
}

/** True when a chart carries an unresolved payment-related error remedy (`payment_required` / `cost_exceeded`). */
export function isPaymentErrorRemedy(entry: Pick<ChartEntry, "errorCode" | "errorRemedy"> | undefined): boolean {
  if (!entry?.errorRemedy) return false;
  if (entry.errorCode === "payment_required" || entry.errorCode === "cost_exceeded") return true;
  const remedy = entry.errorRemedy;
  if (remedy.view === "market.fetch_confirm") return true;
  const input = remedy.input as Record<string, unknown> | undefined;
  if (input?.billing === "paid") return true;
  const op = input?.operation as Record<string, unknown> | undefined;
  if (op?.op === "resume_paid") return true;
  const req = (remedy.props as Record<string, unknown> | undefined)?.request as Record<string, unknown> | undefined;
  return req?.billing === "paid";
}

function dispatchChartNavigation(ctx: ModuleContext, chartId: string, item: NavigateCommand): void {
  const handler = chartNavigators.get(chartId);
  if (!handler) {
    void post(ctx, "/panel/ack", {
      requestId: item.requestId,
      ok: false,
      errorCode: "ui_required",
      errorMessage: t("Chart {chartId} view is not ready", { chartId }),
    }).catch(() => undefined);
    return;
  }
  void Promise.resolve()
    .then(() => handler(item))
    .then(
      result => post(ctx, "/panel/ack", { requestId: item.requestId, ok: true, result }),
      error => post(ctx, "/panel/ack", {
        requestId: item.requestId,
        ok: false,
        errorCode: errorCodeOf(error),
        errorMessage: message(error),
      }),
    )
    .catch(() => undefined);
}

export function dispatchPanelCommand(ctx: ModuleContext, requestId: string, command: PanelCommand): void {
  if (!markPanelCommandHandled(requestId)) {
    void post(ctx, "/panel/ack", { requestId, ok: false, ignored: true }).catch(() => undefined);
    return;
  }
  const targetId = command.panelId ?? defaultPanelCommanderId();
  const entry = targetId ? panelCommanders.get(targetId) : undefined;
  if (!entry) {
    void post(ctx, "/panel/ack", {
      requestId,
      ok: false,
      ignored: true,
      errorCode: command.panelId ? "not_found" : "ui_required",
      errorMessage: command.panelId
        ? t("No Chart panel {panelId} is mounted", { panelId: command.panelId })
        : t("No Chart panel is mounted in this workspace"),
    }).catch(() => undefined);
    return;
  }
  void Promise.resolve()
    .then(() => entry.handler(command))
    .then(
      result => post(ctx, "/panel/ack", { requestId, ok: true, result }),
      error => post(ctx, "/panel/ack", {
        requestId,
        ok: false,
        errorCode: errorCodeOf(error),
        errorMessage: message(error),
      }),
    )
    .catch(() => undefined);
}

export function removeChartFromPanels(chartId: string): void {
  closeChart(chartId);
  const state = store.getState();
  const emptyPanels: string[] = [];
  for (const [panelId, layout] of Object.entries(state.layouts)) {
    if (!layout.charts.includes(chartId)) continue;
    const remaining = layout.charts.filter(id => id !== chartId);
    if (remaining.length === 0) {
      setLayout(panelId, current => {
        const { lockedCharts: _dropped, ...rest } = current;
        return { ...rest, charts: [], active: "" };
      });
      emptyPanels.push(panelId);
      continue;
    }
    const nextArr = ARRANGEMENTS.find(item => item.count === remaining.length) ?? ARRANGEMENTS[0];
    setLayout(panelId, current => {
      const { lockedCharts: previousLocked, colWeights: _droppedCols, rowWeights: _droppedRows, ...rest } = current;
      const lockedCharts = previousLocked
        ? Object.fromEntries(Object.entries(previousLocked).filter(([id, locked]) => locked && id !== chartId))
        : null;
      return {
        ...rest,
        arrangement: nextArr.id,
        charts: remaining,
        active: remaining.includes(current.active) ? current.active : remaining[0],
        ...(lockedCharts && Object.keys(lockedCharts).length ? { lockedCharts } : {}),
      };
    });
    const ui = store.getState().ui[panelId];
    const uiPatch: Partial<PanelUi> = {};
    if (ui?.replayPick === chartId) uiPatch.replayPick = null;
    if (ui?.replayBarPosByChart && chartId in ui.replayBarPosByChart) {
      const nextPos = { ...ui.replayBarPosByChart };
      delete nextPos[chartId];
      uiPatch.replayBarPosByChart = nextPos;
    }
    if (Object.keys(uiPatch).length) setUi(panelId, uiPatch);
  }
  for (const panelId of emptyPanels) {
    panelEmptyHandlers.get(panelId)?.();
  }
}

function disposeStreamHandle(handle: ChartStreamHandle | undefined): void {
  handle?.stream.close();
}

/** A refused subscription (the module stopping, a missing chart) is shown on the chart; transient drops auto-reconnect. */
function openStream(ctx: ModuleContext, chartId: string): void {
  disposeStreamHandle(streams.get(chartId));
  let handle: ChartStreamHandle;
  const stream = new ManagedStream<ChartItem>({
    connect: (onItem, onEnd) => subscribeChart(ctx, chartId, onItem, onEnd),
    onItem: item => {
      if (streams.get(chartId) !== handle) return;
      receive(ctx, chartId, item);
    },
    onError: error => {
      if (streams.get(chartId) !== handle) return;
      setChart(chartId, () => ({ error: message(error) }));
    },
  });
  handle = { ctx, stream };
  streams.set(chartId, handle);
  stream.start();
}

/** Opens a chart of this workspace: its document and its stream, started together. A chart a previous activation of
    Chart opened (the module was restarted) is opened again: its stream ended with that activation. */
export function openChart(ctx: ModuleContext, chartId: string): void {
  if (store.getState().charts[chartId]) {
    if (streams.get(chartId)?.ctx === ctx) return;
    closeChart(chartId);
  }
  lastSyncErrors.delete(chartId);
  const feed = new ChartFeed();
  store.setState(state => ({ charts: { ...state.charts, [chartId]: { chart: null, status: null, indicatorErrors: {}, replay: null, error: null, feed, selectedDrawing: null, replayAllowedDrawings: [], focus: null, exchangeZone: null, atStart: false, autoScale: true, footprintDegraded: null, footprintLoading: false, dataLoading: null, heatmapState: null, domBook: null } } }));
  const opened = Promise.resolve().then(async () => {
    try {
      const chart = await post(ctx, "/charts/open", { chartId });
      lastSyncErrors.delete(chartId);
      takeChart(chartId, chart);
    } catch (error) {
      lastSyncErrors.set(chartId, error instanceof Error ? error : new Error(message(error)));
      setChart(chartId, () => ({ error: message(error) }));
    } finally {
      if (openPromises.get(chartId) === opened) openPromises.delete(chartId);
    }
  });
  openPromises.set(chartId, opened);
  openStream(ctx, chartId);
}

/** Wait until all in-flight opens and commits (including follow-up commits queued while waiting) finish,
    then rethrow the most recent unresolved open/commit failure so `prepareSave()` never saves stale revisions. */
export async function settleCharts(chartIds: readonly string[]): Promise<void> {
  while (true) {
    const pending: Promise<unknown>[] = [];
    for (const chartId of chartIds) {
      const opening = openPromises.get(chartId);
      if (opening) pending.push(opening);
      const committing = commitQueues.get(chartId);
      if (committing) pending.push(committing);
    }
    if (!pending.length) break;
    await Promise.allSettled(pending);
  }
  for (const chartId of chartIds) {
    const syncError = lastSyncErrors.get(chartId);
    if (syncError) throw syncError;
  }
}

/** Whether this activation of Chart opened the chart (a panel of a stopped activation leaves it to the new one). */
export function opensChart(ctx: ModuleContext, chartId: string): boolean { return streams.get(chartId)?.ctx === ctx; }

const lastRefreshAt = new Map<string, number>();
const REFRESH_THROTTLE_MS = 3_000;

/** Drop cached instrument capabilities (including price-basis variants) so subsequent sync re-checks Market coverage. */
export function invalidateInstrumentCapabilities(instrumentId: string): void {
  if (!instrumentId) return;
  const prefix = `${instrumentId}|`;
  store.setState(state => {
    const keys = Object.keys(state.capabilities).filter(key => key === instrumentId || key.startsWith(prefix));
    if (!keys.length) return {};
    const capabilities = { ...state.capabilities };
    for (const key of keys) delete capabilities[key];
    return { capabilities };
  });
}

/** A failed source stays failed until the user retries; when `force` is set on a live/partial chart (e.g. after paid
    fetch confirmation), trigger a forced backend refresh in place and clear stale payment problems. */
export function retryChart(ctx: ModuleContext, chartId: string, options?: { force?: boolean }): void {
  lastSyncErrors.delete(chartId);
  const entry = store.getState().charts[chartId];
  const instId = entry?.chart?.document.instrument.instrumentId;
  if (instId) invalidateInstrumentCapabilities(instId);
  const handle = streams.get(chartId);
  const canForceRefreshInPlace = Boolean(
    options?.force
    && entry
    && handle
    && !handle.stream.disconnected
    && entry.feed.bars.time.length > 0
    && entry.status?.state !== "failed"
    && !entry.replay?.active,
  );
  if (canForceRefreshInPlace) {
    setChart(chartId, current => ({
      error: null,
      errorCode: null,
      errorRemedy: null,
      errorRemedyDirection: null,
      retryOperation: undefined,
      status: current.status && (current.status.problem?.code === "payment_required" || current.status.problem?.code === "cost_exceeded")
        ? { ...current.status, problem: null }
        : current.status,
    }));
    void post(ctx, "/charts/refresh", { chartId, force: true }).catch(() => {
      openStream(ctx, chartId);
    });
    return;
  }
  setChart(chartId, () => ({ error: null, errorCode: null, errorRemedy: null, errorRemedyDirection: null, status: null, indicatorErrors: {}, retryOperation: undefined }));
  openStream(ctx, chartId);
}

/** Active chart refresh: reconnects when failed/disconnected, or triggers a throttled backend re-sync when healthy. */
export function refreshChart(ctx: ModuleContext, chartId: string): void {
  const entry = store.getState().charts[chartId];
  const instId = entry?.chart?.document.instrument.instrumentId;
  if (instId) invalidateInstrumentCapabilities(instId);
  const handle = streams.get(chartId);
  const state = entry?.status?.state;
  const needsReconnect = !entry || !handle || handle.stream.disconnected || Boolean(entry.error)
    || state === "failed" || entry.feed.bars.time.length === 0;
  if (needsReconnect) {
    retryChart(ctx, chartId);
    return;
  }
  if (entry.replay?.active) return;
  const now = Date.now();
  if (now - (lastRefreshAt.get(chartId) ?? 0) < REFRESH_THROTTLE_MS) return;
  lastRefreshAt.set(chartId, now);
  void post(ctx, "/charts/refresh", { chartId }).catch(error => {
    reportChartError(chartId, message(error));
  });
}

/** Recompute one indicator (or all indicators when `instanceId` is omitted) on an open chart. */
export async function retryIndicator(ctx: ModuleContext, chartId: string, instanceId?: string): Promise<void> {
  setChart(chartId, current => {
    if (!instanceId) return { indicatorErrors: {} };
    if (!current.indicatorErrors[instanceId]) return {};
    const next = { ...current.indicatorErrors };
    delete next[instanceId];
    return { indicatorErrors: next };
  });
  try {
    await post(ctx, "/charts/retry-indicator", instanceId ? { chartId, instanceId } : { chartId });
  } catch (error) {
    if (instanceId) {
      setChart(chartId, current => ({
        indicatorErrors: { ...current.indicatorErrors, [instanceId]: { code: "unavailable", message: message(error) } },
      }));
    } else {
      reportChartError(chartId, message(error));
    }
  }
}

export function closeChart(chartId: string): void {
  disposeStreamHandle(streams.get(chartId));
  streams.delete(chartId);
  openPromises.delete(chartId);
  commitQueues.delete(chartId);
  lastSyncErrors.delete(chartId);
  for (const key of waitingCommits.keys()) if (key.startsWith(`${chartId}\n`)) waitingCommits.delete(key);
  store.setState(state => {
    const charts = { ...state.charts };
    delete charts[chartId];
    const next: Partial<State> = { charts };
    if (chartId in state.hoverByChart) {
      const hoverByChart = { ...state.hoverByChart };
      delete hoverByChart[chartId];
      next.hoverByChart = hoverByChart;
    }
    if (chartId in state.pricePointerByChart) {
      const pricePointerByChart = { ...state.pricePointerByChart };
      delete pricePointerByChart[chartId];
      next.pricePointerByChart = pricePointerByChart;
    }
    return next;
  });
}

export function receiveChartItem(ctx: ModuleContext, chartId: string, item: ChartItem): void {
  receive(ctx, chartId, item);
}

function receive(ctx: ModuleContext, chartId: string, item: ChartItem): void {
  const entry = store.getState().charts[chartId];
  if (!entry) return;
  if (item.type === "navigate") {
    dispatchChartNavigation(ctx, chartId, item);
    return;
  }
  // What the stream sends before the document of the series shown now belongs to the old series (see ChartFeed.current).
  if (item.type === "document") entry.feed.streamReached(item.revision);
  else if (item.type !== "replay" && !entry.feed.current) return;
  switch (item.type) {
    case "document": takeChart(chartId, { chartId, revision: item.revision, document: item.document, drawingGroup: item.drawingGroup, canUndo: item.canUndo, canRedo: item.canRedo }); break;
    case "bars":
      entry.feed.takeBars(item);
      if (item.time.length > 0 && entry.error && !isPaymentErrorRemedy(entry)) {
        setChart(chartId, () => ({ error: null, errorCode: null, errorRemedy: null, retryOperation: undefined }));
      }
      break;
    case "update":
      // Isolate racing live forming updates from replay streams (and vice versa).
      if (Boolean(item.replay) !== Boolean(entry.replay?.active)) return;
      entry.feed.takeUpdate(item);
      break;
    case "price_format": entry.feed.takePriceFormat(item.priceFormat); break;
    case "status": {
      const healthy = item.state === "live" || item.state === "delayed" || item.state === "history_only" || item.state === "market_closed";
      const clearError = healthy && !isPaymentErrorRemedy(entry);
      setChart(chartId, () => ({
        status: { state: item.state, problem: item.problem, since: item.since, delayMinutes: item.delayMinutes },
        ...(clearError ? { error: null, errorCode: null, errorRemedy: null, retryOperation: undefined } : {}),
      }));
      break;
    }
    case "indicator":
      entry.feed.takeIndicator(item);
      if (entry.indicatorErrors[item.instanceId] && entry.indicatorErrors[item.instanceId].code !== "signal_channel_degraded") {
        setChart(chartId, current => {
          const errors = { ...current.indicatorErrors };
          if (errors[item.instanceId]?.code !== "signal_channel_degraded") delete errors[item.instanceId];
          return { indicatorErrors: errors };
        });
      }
      break;
    case "indicator_error":
      if (item.code === "signal_channel_ok") {
        if (entry.indicatorErrors[item.instanceId]?.code === "signal_channel_degraded") {
          setChart(chartId, current => {
            const errors = { ...current.indicatorErrors };
            if (errors[item.instanceId]?.code === "signal_channel_degraded") delete errors[item.instanceId];
            return { indicatorErrors: errors };
          });
        }
        break;
      }
      if (item.code !== "worker_restarted" && item.code !== "signal_channel_degraded") entry.feed.clearIndicator(item.instanceId);
      setChart(chartId, current => ({ indicatorErrors: { ...current.indicatorErrors, [item.instanceId]: { code: item.code, message: item.message, line: item.line } } }));
      break;
    case "comparison": entry.feed.takeComparison(item); break;
    case "replay":
      setChart(chartId, current => {
        const wasActive = Boolean(current.replay?.active);
        if (item.active) {
          return {
            replay: { active: true, at: item.at, end: item.end },
            ...(wasActive ? {} : { replayAllowedDrawings: [] }),
          };
        }
        return { replay: null, replayAllowedDrawings: [] };
      });
      break;
  }
}

/** Peer chart ids sharing a panel layout with `chartId`, for layout drawing sync. */
export function syncPeersOf(chartId: string): string[] {
  const peers = new Set<string>();
  for (const layout of Object.values(store.getState().layouts)) {
    if (!layout.charts.includes(chartId) || layout.charts.length < 2) continue;
    for (const id of layout.charts) {
      if (id !== chartId) peers.add(id);
    }
  }
  return [...peers];
}

/** Peer chart ids sharing a layout with `chartId` where layout replay sync is enabled. */
export function replaySyncPeersOf(chartId: string): string[] {
  const peers = new Set<string>();
  for (const layout of Object.values(store.getState().layouts)) {
    if (!layout.sync.replay || !layout.charts.includes(chartId) || layout.charts.length < 2) continue;
    for (const id of layout.charts) {
      if (id !== chartId) peers.add(id);
    }
  }
  return [...peers];
}

/** Peer chart ids sharing a layout with `chartId` where timezone sync is enabled. */
export function timeZoneSyncPeersOf(chartId: string): string[] {
  const peers = new Set<string>();
  for (const layout of Object.values(store.getState().layouts)) {
    if (!layout.sync.timeZone || !layout.charts.includes(chartId) || layout.charts.length < 2) continue;
    for (const id of layout.charts) {
      if (id !== chartId) peers.add(id);
    }
  }
  return [...peers];
}

function collectReplaySessionDrawingIds(
  commands: readonly Command[],
  before: ChartState | null | undefined,
  after: ChartState,
  primaryAllowed?: readonly string[],
): string[] {
  const ids = new Set<string>();
  const afterList = after.document.drawings?.[after.drawingGroup] ?? [];
  const afterIds = new Set(afterList.map(item => item.id));
  const beforeIds = new Set((before?.document.drawings?.[before.drawingGroup] ?? []).map(item => item.id));
  for (const cmd of commands) {
    if (cmd.type === "drawing.add" && afterIds.has(cmd.value.id)) {
      ids.add(cmd.value.id);
    } else if (cmd.type === "drawing.update" && afterIds.has(cmd.id)) {
      if (cmd.patch.points !== undefined || (primaryAllowed?.includes(cmd.id) && !beforeIds.has(cmd.id))) {
        ids.add(cmd.id);
      }
    }
  }
  if (commands.some(cmd => cmd.type === "drawing.duplicate")) {
    for (const id of afterIds) {
      if (!beforeIds.has(id)) ids.add(id);
    }
  }
  return [...ids];
}

function takeChartMutation(chartId: string, result: ChartMutationState, commands?: readonly Command[]): void {
  if (commands && touchesDrawings(commands)) {
    const primaryEntry = chartEntry(chartId);
    if (primaryEntry?.replay?.active) {
      const primaryIds = collectReplaySessionDrawingIds(commands, primaryEntry.chart, result);
      allowReplaySessionDrawings(chartId, primaryIds);
    }
    if (result.syncedCharts) {
      const primaryAllowed = chartEntry(chartId)?.replayAllowedDrawings;
      for (const peer of result.syncedCharts) {
        const peerEntry = chartEntry(peer.chartId);
        if (!peerEntry?.replay?.active) continue;
        const peerIds = collectReplaySessionDrawingIds(commands, peerEntry.chart, peer, primaryAllowed);
        allowReplaySessionDrawings(peer.chartId, peerIds);
      }
    }
  }
  takeChart(chartId, result);
  if (result.syncedCharts) {
    for (const peer of result.syncedCharts) takeChart(peer.chartId, peer);
  }
}

/** Whether these commands make the chart load a different series (including changing the adjustment anchor). */
function loadsAnotherSeries(commands: Command[]): boolean {
  return commands.some(command => command.type === "selection.set"
    && (command.instrumentId !== undefined
      || command.timeframe !== undefined
      || command.priceBasis !== undefined
      || command.adjustment !== undefined
      || command.importId !== undefined
      || command.adjustmentAnchor !== undefined));
}

function touchesDrawings(commands: readonly Command[]): boolean {
  return commands.some(command => command.type.startsWith("drawing"));
}

/** Serialize an async chart mutation across all chart ids it can update (one chart, or the whole layout for drawing
    commits and undo/redo) so concurrent edits on synced peers never race on stale base revisions. */
function enqueueChartOp<T>(chartIds: readonly string[], run: () => Promise<T>): Promise<T> {
  const keys = [...new Set(chartIds)];
  const pending: Promise<unknown>[] = [];
  for (const key of keys) {
    const prev = commitQueues.get(key);
    if (prev && !pending.includes(prev)) pending.push(prev);
  }
  const after = pending.length ? Promise.allSettled(pending) : Promise.resolve();
  const done = after.then(run);
  const settled = done.then(() => undefined, () => undefined);
  for (const key of keys) commitQueues.set(key, settled);
  void settled.finally(() => {
    for (const key of keys) {
      if (commitQueues.get(key) === settled) commitQueues.delete(key);
    }
  });
  return done;
}

/** One group of commands on the chart's current revision; changes of one chart (and drawing changes across a synced
    layout) go one after another. A refused change is shown on the chart and resolves false. `field` names a value the
    user is typing: a change of that field still waiting its turn takes the newer value instead of queueing one change
    per keystroke. */
export function commit(ctx: ModuleContext, chartId: string, commands: Command[], field?: string): Promise<boolean> {
  const slot = field === undefined ? null : `${chartId}\n${field}`;
  const waiting = slot === null ? undefined : waitingCommits.get(slot);
  if (waiting) { waiting.commands = commands; return waiting.done; }
  const change: { commands: Command[]; done: Promise<boolean> } = { commands, done: Promise.resolve(true) };
  const keys = touchesDrawings(commands) ? [chartId, ...syncPeersOf(chartId)] : [chartId];
  const done = enqueueChartOp(keys, async () => {
    if (slot !== null) waitingCommits.delete(slot);
    const current = chartEntry(chartId)?.chart;
    if (!current) return false;
    const otherSeries = loadsAnotherSeries(change.commands);
    if (otherSeries) setDataLoading(chartId, "series");
    try {
      const syncChartIds = touchesDrawings(change.commands) ? syncPeersOf(chartId) : [];
      const body = syncChartIds.length
        ? { chartId, baseRevision: current.revision, commands: change.commands, syncChartIds }
        : { chartId, baseRevision: current.revision, commands: change.commands };
      const next = await post(ctx, "/charts/commit", body);
      lastSyncErrors.delete(chartId);
      takeChartMutation(chartId, next, change.commands);
      return true;
    } catch (error) {
      lastSyncErrors.set(chartId, error instanceof Error ? error : new Error(message(error)));
      reportChartError(chartId, message(error), () => { void commit(ctx, chartId, change.commands, field); });
      return false;
    } finally {
      if (otherSeries) clearDataLoading(chartId, "series");
    }
  });
  change.done = done;
  if (slot !== null) waitingCommits.set(slot, change);
  return done;
}

/** Delete a comparison symbol; when the last comparison is removed while in percent mode, reset scale back to regular. */
export function removeComparison(ctx: ModuleContext, chartId: string, comparisonId: string): Promise<boolean> {
  const document = chartEntry(chartId)?.chart?.document;
  if (!document) return Promise.resolve(false);
  const remaining = document.comparisons.filter(item => item.id !== comparisonId);
  const scale = document.display.scale ?? {};
  const resetScale = remaining.length === 0 && scale.mode === "percent";
  return commit(ctx, chartId, [
    { type: "comparison.delete", id: comparisonId },
    ...(resetScale ? [{ type: "display.update" as const, patch: { scale: { ...scale, mode: "regular" } } }] : []),
  ]);
}

/** Remove objects (the drawing toolbar and the chart menu): the shown drawing group, every indicator with its panes,
    or both. */
export function removeObjects(ctx: ModuleContext, chartId: string, what: "drawings" | "indicators" | "all"): Promise<boolean> {
  const chart = chartEntry(chartId).chart!, document = chart.document;
  if (what !== "indicators") {
    setChart(chartId, current => ({
      selectedDrawing: null,
      drawingsClearedSeq: (current.drawingsClearedSeq ?? 0) + 1,
    }));
  }
  return commit(ctx, chartId, [
    ...(what !== "indicators" && (document.drawings[chart.drawingGroup] ?? []).length ? [{ type: "drawing.bulk" as const, remove: true as const }] : []),
    ...(what !== "drawings" && document.indicators.length ? [{ type: "indicators.replace" as const, indicators: [], panes: document.panes.filter(pane => pane.id === PRICE_PANE) }] : []),
  ]);
}

/** The active chart shows this symbol; with symbol sync on, every unlocked chart of the layout follows (TradingView's layout sync). */
export function switchSymbol(ctx: ModuleContext, panelId: string, instrumentId: string): void {
  const layout = store.getState().layouts[panelId];
  const targets = layout.sync.symbol
    ? layout.charts.filter(id => id === layout.active || !layout.lockedCharts?.[id])
    : [layout.active];
  for (const chartId of targets) void commit(ctx, chartId, [{ type: "selection.set", instrumentId, importId: null }], "selection.symbol");
}

export function undo(ctx: ModuleContext, chartId: string, redo = false): Promise<void> {
  const keys = [chartId, ...syncPeersOf(chartId)];
  return enqueueChartOp(keys, async () => {
    const syncChartIds = syncPeersOf(chartId);
    const body = syncChartIds.length ? { chartId, syncChartIds } : { chartId };
    takeChartMutation(chartId, await post(ctx, redo ? "/charts/redo" : "/charts/undo", body));
  });
}

export async function createChart(ctx: ModuleContext, input: { instrumentId?: string; timeframe?: string; priceBasis?: "last" | "mark" | "index"; importId?: string; copyOf?: string }): Promise<string> {
  const chart = await post(ctx, "/charts/create", input);
  openChart(ctx, chart.chartId);
  takeChart(chart.chartId, chart);
  return chart.chartId;
}

let pendingHoverBatch: Record<string, number | null> | null = null;

/** Coalesce multiple `setHover` calls (e.g. synced multi-chart crosshair fan-out) into one store notification. */
export function batchHoverUpdates(fn: () => void): void {
  if (pendingHoverBatch !== null) {
    fn();
    return;
  }
  const batch: Record<string, number | null> = {};
  pendingHoverBatch = batch;
  try {
    fn();
  } finally {
    pendingHoverBatch = null;
    const keys = Object.keys(batch);
    if (keys.length > 0) {
      store.setState(state => {
        let changed = false;
        const next = { ...state.hoverByChart };
        for (const id of keys) {
          if (!(id in state.charts)) continue;
          const prev = next[id] ?? null;
          if (prev !== batch[id]) {
            next[id] = batch[id];
            changed = true;
          }
        }
        return changed ? { hoverByChart: next } : state;
      });
    }
  }
}

export function setHover(chartId: string, hover: number | null): void {
  if (pendingHoverBatch !== null) {
    const current = chartId in pendingHoverBatch ? pendingHoverBatch[chartId] : (store.getState().hoverByChart[chartId] ?? null);
    if (current !== hover) pendingHoverBatch[chartId] = hover;
    return;
  }
  const state = store.getState();
  if (!(chartId in state.charts)) return;
  const current = state.hoverByChart[chartId] ?? null;
  if (current === hover) return;
  store.setState(s => (chartId in s.charts ? { hoverByChart: { ...s.hoverByChart, [chartId]: hover } } : s));
}

export interface PricePointer { y: number; price: number }
export function setPricePointer(chartId: string, pointer: PricePointer | null): void {
  const state = store.getState();
  if (!(chartId in state.charts)) return;
  const current = state.pricePointerByChart[chartId] ?? null;
  if (current?.y === pointer?.y && current?.price === pointer?.price) return;
  store.setState(s => (chartId in s.charts ? { pricePointerByChart: { ...s.pricePointerByChart, [chartId]: pointer } } : s));
}

export function selectDrawing(chartId: string, id: string | null): void { setChart(chartId, () => ({ selectedDrawing: id })); }

export function setAtStart(chartId: string, atStart: boolean): void { if (chartEntry(chartId)?.atStart !== atStart) setChart(chartId, () => ({ atStart })); }

export function setAutoScale(chartId: string, autoScale: boolean): void { if (chartEntry(chartId).autoScale !== autoScale) setChart(chartId, () => ({ autoScale })); }

export function setFootprintDegraded(chartId: string, footprintDegraded: "zoom" | "no_trades" | null): void {
  if (chartEntry(chartId)?.footprintDegraded !== footprintDegraded) setChart(chartId, () => ({ footprintDegraded }));
}

export function setFootprintLoading(chartId: string, footprintLoading: boolean): void {
  if (Boolean(chartEntry(chartId)?.footprintLoading) !== footprintLoading) setChart(chartId, () => ({ footprintLoading }));
}

export function setDataLoading(chartId: string, dataLoading: DataLoadingReason | null): void {
  if ((chartEntry(chartId)?.dataLoading ?? null) !== dataLoading) setChart(chartId, () => ({ dataLoading }));
}

export function clearDataLoading(chartId: string, reason: DataLoadingReason): void {
  if (chartEntry(chartId)?.dataLoading === reason) setChart(chartId, () => ({ dataLoading: null }));
}

/** Update an alert in the store immediately from `/alerts/update` so rapid consecutive drags never hit stale revisions. */
export function upsertAlert(alert: Alert): void {
  store.setState(state => {
    const existing = state.alerts[alert.id];
    if (existing && existing.revision > alert.revision) return {};
    return { alerts: { ...state.alerts, [alert.id]: alert } };
  });
}

export function setHeatmapState(chartId: string, heatmapState: HeatmapNoteState): void {
  if (chartEntry(chartId)?.heatmapState !== heatmapState) setChart(chartId, () => ({ heatmapState }));
}

export function setDomBook(chartId: string, domBook: DomBookSnapshot | null): void {
  setChart(chartId, () => ({ domBook }));
}

export function setViewReady(chartId: string, viewReady: boolean): void {
  setChart(chartId, current => (current.viewReady === viewReady ? {} : { viewReady }));
}

export function toggleChartLock(panelId: string, chartId: string): void {
  setLayout(panelId, layout => {
    const { lockedCharts, ...rest } = layout;
    const locked = { ...(lockedCharts ?? {}) };
    if (locked[chartId]) delete locked[chartId];
    else locked[chartId] = true;
    return Object.keys(locked).length ? { ...rest, lockedCharts: locked } : rest;
  });
}

export function setExchangeZone(chartId: string, zone: string): void { setChart(chartId, () => ({ exchangeZone: zone })); }

export function focusChart(chartId: string, focus: Focus | null): void { setChart(chartId, () => ({ focus })); }

export async function chartAction(chartId: string, operation: () => Promise<unknown>): Promise<boolean> {
  try {
    await operation();
    const current = chartEntry(chartId);
    if (current?.error && !isPaymentErrorRemedy(current)) {
      setChart(chartId, () => ({ error: null, errorCode: null, errorRemedy: null, errorRemedyDirection: null, retryOperation: undefined }));
    }
    return true;
  } catch (error) {
    reportChartError(chartId, message(error), () => { void chartAction(chartId, operation); }, extractRemedyFromError(error), errorCodeOf(error));
    return false;
  }
}

export function extractRemedyFromError(error: unknown): ProblemRemedy | null {
  if (!error || typeof error !== "object") return null;
  const errRec = error as { value?: { details?: unknown }; details?: unknown };
  const details = errRec.value?.details ?? errRec.details;
  if (!details || typeof details !== "object") return null;
  const raw = (details as Record<string, unknown>).remedy;
  if (!raw || typeof raw !== "object") return null;
  const rec = raw as Record<string, unknown>;
  if (typeof rec.label !== "string" || (!rec.view && typeof rec.action !== "string")) return null;
  return {
    label: rec.label,
    action: typeof rec.action === "string" ? rec.action : "",
    ...(rec.input && typeof rec.input === "object" ? { input: rec.input as Record<string, unknown> } : {}),
    ...(typeof rec.view === "string" ? { view: rec.view } : {}),
    ...(rec.props && typeof rec.props === "object" ? { props: rec.props as Record<string, unknown> } : {}),
  };
}

export function reportChartError(
  chartId: string,
  text: string,
  retryOperation?: () => void,
  errorRemedy?: ProblemRemedy | null,
  errorCode?: string | null,
  errorRemedyDirection?: "backward" | "forward" | null,
): void {
  setChart(chartId, () => ({
    error: text,
    errorCode: errorCode ?? null,
    retryOperation,
    errorRemedy: errorRemedy ?? null,
    errorRemedyDirection: errorRemedy ? (errorRemedyDirection ?? null) : null,
  }));
}

export function clearChartError(chartId: string): void {
  if (chartEntry(chartId)?.error || chartEntry(chartId)?.errorRemedy || chartEntry(chartId)?.errorCode) {
    setChart(chartId, () => ({ error: null, errorCode: null, errorRemedy: null, errorRemedyDirection: null, retryOperation: undefined }));
  }
}

const activeRemedies = new Set<string>();

export interface ExecuteChartRemedyOptions {
  /** True when the remedy originated from `status.problem.remedy` (stream-level), false when from `errorRemedy`. */
  fromStreamProblem?: boolean;
  /** Invoked before opening a remedy view overlay (e.g. closing an open popover). */
  onBeforeOverlay?: () => void;
  /** Invoked once a direct remedy action settles (`succeeded` is true on success). */
  onActionSettled?: (succeeded: boolean) => void;
  /** Invoked when a direct remedy action enters or leaves its in-flight busy state. */
  onBusyChange?: (busy: boolean) => void;
  /** Skip retrying the main chart feed after the remedy action finishes (e.g. navigation remedies on an indicator). */
  skipRetry?: boolean;
}

/** Single unified Remedy executor for ChartCell and Legend: opens view overlay or calls direct action with busy guard. */
export async function executeChartRemedy(
  ctx: ModuleContext,
  panelId: string,
  chartId: string,
  remedy: ProblemRemedy,
  options?: ExecuteChartRemedyOptions,
): Promise<boolean> {
  const retryAfter = () => {
    if (options?.skipRetry) return;
    const latest = chartEntry(chartId);
    if (!options?.fromStreamProblem && latest?.retryOperation) {
      setChart(chartId, () => ({ error: null, errorCode: null, errorRemedy: null, errorRemedyDirection: null }));
      latest.retryOperation();
    } else {
      retryChart(ctx, chartId, { force: true });
    }
  };
  if (remedy.view) {
    options?.onBeforeOverlay?.();
    openOverlay(panelId, {
      kind: "remedy",
      chartId,
      remedy,
      onCompleted: retryAfter,
    });
    return true;
  }
  if (!remedy.action || activeRemedies.has(chartId)) return false;
  activeRemedies.add(chartId);
  options?.onBusyChange?.(true);
  try {
    await ctx.actions.call(remedy.action, (remedy.input ?? {}) as Json);
    retryAfter();
    options?.onActionSettled?.(true);
    return true;
  } catch (error) {
    reportChartError(chartId, message(error), () => {
      void executeChartRemedy(ctx, panelId, chartId, remedy, options);
    });
    options?.onActionSettled?.(false);
    return false;
  } finally {
    activeRemedies.delete(chartId);
    options?.onBusyChange?.(false);
  }
}

// ── layouts and panel state ──────────────────────────────────────────────

export function setLayout(panelId: string, change: (layout: Layout) => Layout): void {
  store.setState(state => ({ layouts: { ...state.layouts, [panelId]: change(state.layouts[panelId]) } }));
}

/** Whether two layouts differ only in which chart is active (a derived change that leaves the workspace saved). */
export function onlyActiveChanged(before: Layout, next: Layout): boolean {
  return before.arrangement === next.arrangement
    && before.charts === next.charts
    && before.sync === next.sync
    && before.favorites === next.favorites
    && before.customTimeframes === next.customTimeframes
    && before.lockedCharts === next.lockedCharts
    && before.colWeights === next.colWeights
    && before.rowWeights === next.rowWeights
    && before.magnet === next.magnet
    && before.weakRange === next.weakRange
    && before.strongRange === next.strongRange
    && before.favoriteTools === next.favoriteTools
    && (before.replayHideFutureDrawings !== false) === (next.replayHideFutureDrawings !== false);
}

export function toggleFavorite(panelId: string, key: keyof Favorites, id: string): void {
  const normalizedId = key === "timeframes" ? canonicalTimeframe(id) : id;
  const currentList = store.getState().layouts[panelId]?.favorites?.[key] ?? DEFAULT_FAVORITES[key];
  const hasItem = key === "timeframes"
    ? currentList.some(item => sameTimeframe(item, normalizedId))
    : currentList.includes(normalizedId);
  const adding = !hasItem;
  setLayout(panelId, layout => {
    const list = layout.favorites[key] ?? DEFAULT_FAVORITES[key];
    const nextList = key === "timeframes"
      ? (list.some(item => sameTimeframe(item, normalizedId))
          ? normalizeTimeframeList(list).filter(item => !sameTimeframe(item, normalizedId))
          : normalizeTimeframeList([...list, normalizedId]))
      : (list.includes(normalizedId) ? list.filter(item => item !== normalizedId) : [...list, normalizedId]);
    return { ...layout, favorites: { ...layout.favorites, [key]: nextList } };
  });
  if (key === "drawingTools" && adding) {
    const current = store.getState().ui[panelId]?.favoriteTools ?? DEFAULT_FAVORITE_TOOLS;
    if (current.hidden) {
      setUi(panelId, { favoriteTools: { ...current, hidden: false } });
    }
  }
}

export function addCustomTimeframe(panelId: string, timeframe: string): boolean {
  const canonical = canonicalTimeframe(timeframe);
  const existing = store.getState().layouts[panelId]?.customTimeframes ?? [];
  if (existing.some(item => sameTimeframe(item, canonical))) return false;
  setLayout(panelId, layout => ({
    ...layout,
    customTimeframes: normalizeTimeframeList([...(layout.customTimeframes ?? []), canonical]),
  }));
  return true;
}

export function removeCustomTimeframe(panelId: string, timeframe: string): void {
  const canonical = canonicalTimeframe(timeframe);
  setLayout(panelId, layout => {
    const { customTimeframes: currentCustom, ...rest } = layout;
    const nextCustom = (currentCustom ?? []).filter(item => !sameTimeframe(item, canonical));
    const nextFavorites = {
      ...layout.favorites,
      timeframes: normalizeTimeframeList(layout.favorites.timeframes).filter(item => !sameTimeframe(item, canonical)),
    };
    return {
      ...rest,
      ...(nextCustom.length ? { customTimeframes: nextCustom } : {}),
      favorites: nextFavorites,
    };
  });
}

export function openOverlay(panelId: string, overlay: Overlay | null): void {
  store.setState(state => ({ overlays: { ...state.overlays, [panelId]: overlay } }));
}

const KEPT_IN_LAYOUT = ["magnet", "weakRange", "strongRange", "favoriteTools", "replayHideFutureDrawings"] as const;

function samePlace(before: FavoriteToolsUi | undefined, next: FavoriteToolsUi): boolean {
  return before !== undefined && before.x === next.x && before.y === next.y && before.hidden === next.hidden;
}

export function setUi(panelId: string, change: Partial<PanelUi>): void {
  store.setState(state => {
    const next = { ...state.ui[panelId], ...change };
    const ui = { ui: { ...state.ui, [panelId]: next } };
    const layout = state.layouts[panelId];
    if (!layout || !KEPT_IN_LAYOUT.some(key => key in change)) return ui;
    const kept = {
      magnet: magnetOf(next.magnet),
      ...magnetRanges(next.weakRange, next.strongRange),
      favoriteTools: next.favoriteTools ?? { ...DEFAULT_FAVORITE_TOOLS },
      replayHideFutureDrawings: next.replayHideFutureDrawings !== false,
    };
    if (layout.magnet === kept.magnet && layout.weakRange === kept.weakRange && layout.strongRange === kept.strongRange
      && samePlace(layout.favoriteTools, kept.favoriteTools)
      && (layout.replayHideFutureDrawings !== false) === kept.replayHideFutureDrawings) return ui;
    return { ...ui, layouts: { ...state.layouts, [panelId]: { ...layout, ...kept } } };
  });
}

/** TradingView's Source code: the indicator's code in the editor tab of the bottom panel. */
export function openSource(panelId: string, script: IndicatorRef): void {
  if (script.source === "derived") return;
  setUi(panelId, { bottomPanel: "editor", script });
}

// ── workspace objects ────────────────────────────────────────────────────

type ChartChanged = (chartId: string, saved: boolean) => void;
/** The workspace stream of one activation of Chart, with every open panel's listener. */
let workspace: {
  ctx: ModuleContext;
  listeners: Set<ChartChanged>;
  workspaceStream: ManagedStream<WorkspaceItem>;
  watchlistStream: ManagedStream<unknown>;
  signalStream: ManagedStream<unknown>;
  catalogTimer: ReturnType<typeof setTimeout> | null;
  catalogAttempt: number;
  stopVisibility: (() => void) | null;
  closed: boolean;
} | null = null;

/** Singleflight state for /indicators/catalog scoped by ctx, with tail-coalescing for forced refreshes after disk saves. */
let catalogFlight: {
  ctx: ModuleContext;
  generation: number;
  promise: Promise<void>;
  needsRefetch: boolean;
  nextPromise: Promise<void> | null;
} | null = null;
let catalogGenSeq = 0;

/** Refresh the cached platform external signal channels list (for legend display names and settings dropdowns). */
export async function refreshSignalChannels(ctx: ModuleContext): Promise<Platform.SignalChannel[]> {
  try {
    const list = await Platform.createClient(ctx)["signals.channels"]({});
    const map: Record<string, Platform.SignalChannel> = {};
    for (const item of list) map[item.channelId] = item;
    store.setState({ signalChannels: map, signalChannelsLoaded: true });
    return list;
  } catch {
    return Object.values(store.getState().signalChannels);
  }
}

function takeSignalChannelChange(item: Platform.SignalChannelChange): void {
  if (item.kind === "deleted") {
    store.setState(state => {
      if (!(item.channelId in state.signalChannels)) return { signalChannelsLoaded: true };
      const next = { ...state.signalChannels };
      delete next[item.channelId];
      return { signalChannels: next, signalChannelsLoaded: true };
    });
  } else if (item.channel) {
    const channel = item.channel;
    store.setState(state => ({
      signalChannels: { ...state.signalChannels, [channel.channelId]: channel },
      signalChannelsLoaded: true,
    }));
  }
}

function createCatalogLoader(
  ctx: ModuleContext,
  holder: { closed: boolean; catalogTimer: ReturnType<typeof setTimeout> | null; catalogAttempt: number },
): (force?: boolean) => void {
  const loadCatalog = (force = false): void => {
    if (holder.closed) return;
    if (holder.catalogTimer !== null) {
      clearTimeout(holder.catalogTimer);
      holder.catalogTimer = null;
    }
    void refreshCatalog(ctx, { force }).then(() => {
      if (!holder.closed) holder.catalogAttempt = 0;
    }, error => {
      if (holder.closed) return;
      const rawCode = (error as { code?: string })?.code;
      if (rawCode && DEFAULT_TERMINAL_STREAM_CODES.has(rawCode)) return;
      if (holder.catalogTimer !== null) return;
      const delay = reconnectDelay(holder.catalogAttempt++);
      holder.catalogTimer = setTimeout(() => {
        holder.catalogTimer = null;
        loadCatalog(false);
      }, delay);
    });
  };
  return loadCatalog;
}

/** The workspace stream runs while any Chart panel of this activation is open; a restarted Chart opens its own. */
export function watchWorkspace(ctx: ModuleContext, onChartChanged: ChartChanged): () => void {
  if (workspace?.ctx !== ctx) {
    const listeners = new Set<ChartChanged>();
    store.setState({ workspaceError: null });
    const catalogHolder = {
      catalogTimer: null as ReturnType<typeof setTimeout> | null,
      catalogAttempt: 0,
      closed: false,
    };
    const loadCatalog = createCatalogLoader(ctx, catalogHolder);
    const workspaceStream = new ManagedStream<WorkspaceItem>({
      connect: (onItem, onEnd) => subscribeWorkspace(ctx, onItem, onEnd),
      onItem: item => {
        if (store.getState().workspaceError) store.setState({ workspaceError: null });
        if (item.type === "catalog") loadCatalog(true);
        else if (item.type === "panel_command") dispatchPanelCommand(ctx, item.requestId, item.command);
        else if (item.type === "chart_removed") removeChartFromPanels(item.chartId);
        else takeWorkspace(item, listeners);
      },
      onError: error => {
        store.setState({ workspaceError: message(error) });
      },
    });
    const watchlistStream = new ManagedStream<unknown>({
      connect: (onItem, onEnd) => ctx.streams.subscribe("market.watchlists", {}, onItem, { onEnd }),
      onItem: item => takeWatchlistItem(item as unknown as MarketTypes["stream:watchlists"]["item"]),
    });
    const signalStream = new ManagedStream<unknown>({
      connect: (onItem, onEnd) => ctx.streams.subscribe("platform.signals.changes", {}, onItem, { onEnd }),
      onItem: item => takeSignalChannelChange(item as unknown as Platform.SignalChannelChange),
      onOpen: reconnecting => {
        if (reconnecting) void refreshSignalChannels(ctx);
      },
    });
    const holder = {
      ctx,
      listeners,
      workspaceStream,
      watchlistStream,
      signalStream,
      get catalogTimer() { return catalogHolder.catalogTimer; },
      set catalogTimer(value: ReturnType<typeof setTimeout> | null) { catalogHolder.catalogTimer = value; },
      get catalogAttempt() { return catalogHolder.catalogAttempt; },
      set catalogAttempt(value: number) { catalogHolder.catalogAttempt = value; },
      stopVisibility: null as (() => void) | null,
      get closed() { return catalogHolder.closed; },
      set closed(value: boolean) { catalogHolder.closed = value; },
    };
    holder.stopVisibility = onPageVisible(() => {
      if (holder.closed) return;
      if (store.getState().catalogStatus === "error" || holder.catalogTimer !== null) loadCatalog(false);
    });
    workspaceStream.start();
    watchlistStream.start();
    signalStream.start();
    workspace = holder;
    loadCatalog(false);
    void refreshSignalChannels(ctx);
  }
  const mine = workspace;
  mine.listeners.add(onChartChanged);
  return () => {
    mine.listeners.delete(onChartChanged);
    if (mine.listeners.size) return;
    mine.closed = true;
    if (mine.catalogTimer !== null) {
      clearTimeout(mine.catalogTimer);
      mine.catalogTimer = null;
    }
    mine.stopVisibility?.();
    mine.stopVisibility = null;
    mine.workspaceStream.close();
    mine.watchlistStream.close();
    mine.signalStream.close();
    if (workspace === mine) workspace = null;
  };
}

function takeWatchlistItem(item: MarketTypes["stream:watchlists"]["item"]): void {
  if (item.type === "snapshot") {
    store.setState({ watchlists: byId(item.watchlists as unknown as Watchlist[]) });
  } else if (item.type === "watchlist") {
    const value = item.value as unknown as Watchlist;
    store.setState(state => ({ watchlists: { ...state.watchlists, [value.id]: value } }));
  } else if (item.type === "watchlist_removed") {
    store.setState(state => {
      const next = { ...state.watchlists };
      delete next[item.id];
      return { watchlists: next };
    });
  }
}

/** Fetch the indicator catalog with singleflight dedupe and optional forced tail-refetch after disk edits. */
export async function refreshCatalog(ctx: ModuleContext, options?: { force?: boolean }): Promise<void> {
  const force = Boolean(options?.force);
  if (catalogFlight && catalogFlight.ctx === ctx) {
    if (!force) return catalogFlight.promise;
    const current = catalogFlight;
    current.needsRefetch = true;
    await current.promise.then(() => undefined, () => undefined);
    if (current.nextPromise) return current.nextPromise;
    if (catalogFlight && catalogFlight.ctx === ctx) return catalogFlight.promise;
  }
  if (workspace && workspace.ctx === ctx && workspace.catalogTimer !== null) {
    clearTimeout(workspace.catalogTimer);
    workspace.catalogTimer = null;
  }
  const generation = ++catalogGenSeq;
  store.setState({ catalogStatus: "loading" });
  const run = async (): Promise<void> => {
    try {
      const catalog = await post(ctx, "/indicators/catalog", {});
      if (generation === catalogGenSeq) {
        if (workspace && workspace.ctx === ctx && !workspace.closed) {
          workspace.catalogAttempt = 0;
          if (workspace.catalogTimer !== null) {
            clearTimeout(workspace.catalogTimer);
            workspace.catalogTimer = null;
          }
        }
        store.setState({ catalog: catalog.entries, indicatorsFolder: catalog.folder, catalogStatus: "ready", catalogError: null });
      }
    } catch (error) {
      if (generation === catalogGenSeq) {
        store.setState({ catalogStatus: "error", catalogError: message(error) });
      }
      throw error;
    } finally {
      const finished = catalogFlight;
      if (finished && finished.generation === generation) {
        catalogFlight = null;
        if (finished.needsRefetch && generation === catalogGenSeq) {
          const next = refreshCatalog(ctx, { force: false });
          finished.nextPromise = next;
          void next.catch(() => undefined);
        }
      }
    }
  };
  const promise = run();
  catalogFlight = { ctx, generation, promise, needsRefetch: false, nextPromise: null };
  return promise;
}

/** Notify backend to hot-reload changed user indicators on all open charts and refresh the catalog. */
export async function reloadIndicators(ctx: ModuleContext): Promise<void> {
  await post(ctx, "/indicators/reload", {});
  await refreshCatalog(ctx, { force: true });
}

const byId = <T extends { id: string }>(items: T[]) => Object.fromEntries(items.map(item => [item.id, item]));
type Keyed = "alerts" | "templates";
const COLLECTIONS: Record<string, Keyed> = { alert: "alerts", template: "templates" };

function takeWorkspace(item: Exclude<WorkspaceItem, { type: "catalog" | "panel_command" | "chart_removed" }>, listeners: Set<ChartChanged>): void {
  switch (item.type) {
    case "snapshot": store.setState({ alerts: byId(item.alerts), templates: byId(item.templates), alertDefaults: item.alertDefaults, health: item.health }); return;
    case "health": store.setState({ health: { pine: item.pine, alertStore: item.alertStore } }); return;
    case "alert_defaults": store.setState({ alertDefaults: item.value }); return;
    case "chart":
      store.setState(state => ({ unsaved: { ...state.unsaved, [item.chartId]: !item.saved } }));
      for (const listener of listeners) listener(item.chartId, item.saved);
      return;
    // A fire comes again once its notifications are delivered: the newer copy replaces it (unless already cleared).
    case "fired": store.setState(state => (state.clearedFiringIds[item.event.id]
      ? {}
      : { fired: [item.event, ...state.fired.filter(event => event.id !== item.event.id)].slice(0, 500) })); return;
    case "fired_cleared":
      if (item.id === null) {
        store.setState(state => ({ fired: [], firedClearedAll: state.firedClearedAll + 1, clearedFiringIds: {} }));
      } else {
        const clearedId = item.id;
        store.setState(state => ({
          fired: state.fired.filter(event => event.id !== clearedId),
          clearedFiringIds: { ...state.clearedFiringIds, [clearedId]: true },
        }));
      }
      return;
    case "alert": case "template": {
      const key = COLLECTIONS[item.type];
      store.setState(state => ({ [key]: { ...state[key], [item.value.id]: item.value } }) as Partial<State>);
      return;
    }
    default: {
      const key = COLLECTIONS[item.type.replace("_removed", "")];
      if (!key) return;
      store.setState(state => { const next = { ...state[key] }; delete next[item.id]; return { [key]: next } as Partial<State>; });
    }
  }
}

export function message(error: unknown): string { return error instanceof Error ? error.message : String(error); }
