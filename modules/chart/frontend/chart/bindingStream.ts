/* Per-frame feed event coalescing, indicator/comparison/drawing sync, and feed-flush dispatch for ChartBinding. */
import type { ChartView, SetBarsOptions } from "../engine/ChartView";
import { IndicatorView } from "../engine/indicatorView";
import type { PineLabelHit } from "../engine/pinePrimitives";
import { ComparisonView } from "../engine/comparisonView";
import { BRICK_CHART_TYPES } from "../engine/mainSeries";
import { layerPanes } from "../engine/researchLayer";
import { chartColorsWith, comparisonColor } from "../engine/theme";
import type { PriceFormat } from "../engine/precision";
import type { Drawing } from "../drawings/types";
import { chartEntry, effectiveCutoff, isDrawingEffectivelyHidden, setAutoScale, type PanelUi } from "../store";
import type { ChartDocument, ChartState } from "../wire";
import { keepsCenterOnTimeframe, visibleCenterTime } from "./timeframeCenter";
import type { FeedEvent } from "../feed";

/** Synchronize programmatic auto-scale state to both the ChartView price scale and the store button state. */
export function syncAutoScale(view: Pick<ChartView, "setScale">, chartId: string, auto: boolean): void {
  view.setScale({ auto });
  setAutoScale(chartId, auto);
}

export interface PendingFeedBatch {
  replace: boolean;
  replayReplace: boolean;
  replayJump: boolean;
  bars: boolean;
  replayBars: boolean;
  format: boolean;
  indicators: Map<string, { rebuild: boolean; drawings: boolean; profile: boolean; heatmap: boolean; from: number }>;
  comparisons: Map<string, { replace: boolean; from: number }>;
}

export function createPendingFeedBatch(): PendingFeedBatch {
  return {
    replace: false,
    replayReplace: false,
    replayJump: false,
    bars: false,
    replayBars: false,
    format: false,
    indicators: new Map(),
    comparisons: new Map(),
  };
}

/** Coalesce a single stream event into the current frame's pending batch without touching the engine. */
export function recordFeedEvent(pending: PendingFeedBatch, event: FeedEvent): void {
  if (event.kind === "bars") {
    if (event.replace) {
      pending.replace = true;
      if (event.replay) {
        pending.replayReplace = true;
        if (!event.replayStep) pending.replayJump = true;
      }
    } else {
      pending.bars = true;
      if (event.replay) pending.replayBars = true;
    }
  } else if (event.kind === "format") {
    pending.format = true;
  } else if (event.kind === "indicator") {
    const before = pending.indicators.get(event.id);
    pending.indicators.set(event.id, {
      rebuild: event.rebuild || before?.rebuild === true,
      drawings: event.drawings || before?.drawings === true,
      profile: event.profile === true || before?.profile === true,
      heatmap: event.heatmap === true || before?.heatmap === true,
      from: Math.min(event.from, before?.from ?? event.from),
    });
  } else {
    const before = pending.comparisons.get(event.id);
    pending.comparisons.set(event.id, {
      replace: event.replace || before?.replace === true,
      from: Math.min(event.from, before?.from ?? event.from),
    });
  }
}

export class BindingSeriesManager {
  private indicators = new Map<string, { view: IndicatorView; key: string }>();
  private comparisons = new Map<string, { view: ComparisonView; key: string }>();
  private paneLayout = "";
  private paneSizes = "";
  private paneIndicatorOrder = new Map<string, string[]>();
  private lastCommittedDrawingCount = 0;

  constructor(private readonly chartId: string) {}

  disposeAll(): void {
    for (const { view } of this.indicators.values()) view.dispose();
    this.indicators.clear();
    this.paneIndicatorOrder.clear();
    for (const { view } of this.comparisons.values()) view.dispose();
    this.comparisons.clear();
  }

  rebuildAllIndicators(): void {
    for (const { view } of this.indicators.values()) view.rebuild();
  }

  resetAllComparisons(): void {
    for (const { view } of this.comparisons.values()) view.all();
  }

  getIndicator(id: string) { return this.indicators.get(id); }
  getComparison(id: string) { return this.comparisons.get(id); }

  /** Reverse z-order label hit test across all visible indicators on `paneIndex`. */
  hitLabel(paneIndex: number, x: number, y: number): { indicatorId: string; hit: PineLabelHit } | null {
    const entries = [...this.indicators.entries()];
    for (let index = entries.length - 1; index >= 0; index--) {
      const [indicatorId, entry] = entries[index];
      const hit = entry.view.hitLabel(paneIndex, x, y);
      if (hit) return { indicatorId, hit };
    }
    return null;
  }

  /** Indicator views follow the document: panes laid out, then each instance kept, rebuilt when its look changed, or dropped. */
  syncIndicators(params: {
    view: ChartView;
    document: ChartDocument;
    visibleLayers: ChartDocument["layers"];
    format: PriceFormat;
    all: boolean;
    ui: PanelUi;
    onResetResearch(): void;
    onSyncResearch(): void;
  }): void {
    const { view, document, visibleLayers, format, all, ui, onResetResearch, onSyncResearch } = params;
    const feed = chartEntry(this.chartId).feed;
    const panes = layerPanes(document.panes, visibleLayers);
    const paneIndex = new Map(panes.map((pane, index) => [pane.id, index]));
    const layout = JSON.stringify(panes.map(pane => pane.id));
    if (all || layout !== this.paneLayout) {
      for (const { view: indicator } of this.indicators.values()) indicator.dispose();
      this.indicators.clear();
      this.paneIndicatorOrder.clear();
      onResetResearch();
      view.layoutPanes(panes);
      this.paneLayout = layout;
    } else if (this.paneSizes !== JSON.stringify(panes)) {
      view.layoutPanes(panes);
    }
    this.paneSizes = JSON.stringify(panes);
    const palette = chartColorsWith(document.display.appearance).series;
    for (const [id, entry] of this.indicators) {
      if (!document.indicators.some(item => item.id === id)) {
        entry.view.dispose();
        this.indicators.delete(id);
        feed.dropIndicator(id);
      }
    }
    const nextOrderByPane = new Map<string, string[]>();
    for (const indicator of document.indicators) {
      const list = nextOrderByPane.get(indicator.paneId) ?? [];
      list.push(indicator.id);
      nextOrderByPane.set(indicator.paneId, list);
    }
    for (const [paneId, nextIds] of nextOrderByPane) {
      const prevIds = this.paneIndicatorOrder.get(paneId);
      if (prevIds) {
        const nextSet = new Set(nextIds);
        const prevSet = new Set(prevIds);
        const prevCommon = prevIds.filter(id => nextSet.has(id));
        const nextCommon = nextIds.filter(id => prevSet.has(id));
        if (prevCommon.length === nextCommon.length && prevCommon.some((id, idx) => id !== nextCommon[idx])) {
          for (const id of nextIds) {
            const existing = this.indicators.get(id);
            if (existing) {
              existing.view.dispose();
              this.indicators.delete(id);
            }
          }
        }
      }
    }
    this.paneIndicatorOrder = nextOrderByPane;
    for (const indicator of document.indicators) {
      const data = feed.indicators.get(indicator.id);
      if (!data) continue;
      const labels = document.display.scales?.indicatorLabels !== false;
      const side = view.side, scale = view.indicatorScale();
      const key = JSON.stringify([indicator.paneId, indicator.visible, indicator.styles, palette, labels, format, side, scale]);
      const existing = this.indicators.get(indicator.id);
      if (existing?.key === key) continue;
      existing?.view.dispose();
      this.indicators.set(indicator.id, {
        key,
        view: new IndicatorView(view, data, {
          pane: paneIndex.get(indicator.paneId)!, visible: indicator.visible, styles: indicator.styles,
          palette, labels, format, side, scale,
        }),
      });
    }
    this.syncComparisons(view, document);
    onSyncResearch();
    view.attachDrawingLayers();
    this.showDrawings(view, ui, visibleLayers);
  }

  /** Comparison lines follow the document like indicators: kept, built again when their look changed, or dropped. On the
      main scale they share its side; a new scale is the left or right one. */
  syncComparisons(view: ChartView, document: ChartDocument): void {
    const feed = chartEntry(this.chartId).feed;
    for (const [id, entry] of this.comparisons) {
      if (!document.comparisons.some(item => item.id === id)) {
        entry.view.dispose();
        this.comparisons.delete(id);
        feed.comparisons.delete(id);
      }
    }
    document.comparisons.forEach((comparison, index) => {
      const data = feed.comparisons.get(comparison.id);
      if (!data) return;
      const color = comparison.color ?? comparisonColor(index);
      const scaleId = comparison.scale === "same_percent" ? view.side : comparison.scale === "new_left" ? "left" : "right";
      const key = JSON.stringify([color, scaleId, comparison.visible, data.priceFormat]);
      const existing = this.comparisons.get(comparison.id);
      if (existing?.key === key) return;
      existing?.view.dispose();
      this.comparisons.set(comparison.id, { key, view: new ComparisonView(view, data, { color, scaleId, visible: comparison.visible }) });
    });
  }

  /** The drawing group shown now, split by pane and filtered by per-timeframe visibility & replay cutoff; hidden when toolbar hides all.
      Pass `clearPreview = true` (or when committed drawings transition from non-empty to empty, or drawings are hidden)
      to drop any half-drawn / dragged preview stroke as well. */
  showDrawings(view: ChartView | null, ui: PanelUi, visibleLayers: ChartDocument["layers"], clearPreview = false): void {
    const entry = chartEntry(this.chartId);
    const chart = entry?.chart;
    if (!view || !chart) return;
    const committed = chart.document.drawings[chart.drawingGroup] ?? [];
    const dropPreview = clearPreview || ui.drawingsHidden || (this.lastCommittedDrawingCount > 0 && committed.length === 0);
    this.lastCommittedDrawingCount = committed.length;
    const drawings: Drawing[] = ui.drawingsHidden
      ? []
      : committed.filter(item => !isDrawingEffectivelyHidden(entry, ui, item));
    layerPanes(chart.document.panes, visibleLayers).forEach((pane, index) => {
      const paneDrawings = drawings.filter(drawing => drawing.paneId === pane.id);
      if (dropPreview) {
        view.layer(index)?.show(paneDrawings, null);
      } else {
        // Omit the second argument so DrawingLayer keeps any active making/drag preview intact across live ticks and sync pushes.
        view.layer(index)?.show(paneDrawings);
      }
    });
  }
}

export interface FeedFlushHost {
  readonly chartId: string;
  readonly view: ChartView | null;
  readonly document: ChartDocument | null;
  readonly futureFor: string;
  barsSeries: string;
  barsTimeframe: string;
  barsInstrument: string;
  barsBrick: boolean;
  partialSeriesId?: string;
  replayLastBar?: number | null;
  backfilling: boolean;
  readonly keepCenterAt: number | null;
  setKeepCenter?(time: number | null): void;
  clearKeepCenter(): void;
  consumeAnchorOnNextReplace?(): boolean;
  fetchOlder?(range: { to: number } | { bars: number }): void;
  readonly series: BindingSeriesManager;
  documentChanged(chart: ChartState): void;
  scaleStale(): boolean;
  build(resetAfterBuild?: boolean): void;
  format(): PriceFormat;
  ensureFutureCoverage?(lastBarTime?: number): void;
  syncIndicators(all: boolean): void;
  syncComparisons(): void;
  syncResearch(force?: boolean): void;
  syncEventMarks(reload: boolean): void;
  showDrawings?(): void;
  showFocus(): void;
  resendView(): void;
  onBarsReplaced(): void;
  updateAwayFromLatest?(): void;
  clearLabelHover?(): void;
}

function resolveExitReplayCenter(view: ChartView | null, replayLastBar: number): number {
  const visibleCenter = visibleCenterTime(view);
  return visibleCenter !== null ? Math.min(visibleCenter, replayLastBar) : replayLastBar;
}

/** Apply one coalesced frame of document + feed events to ChartView, indicators, comparisons, overlays, and order flow. */
export function flushFeedBatch(host: FeedFlushHost, pending: PendingFeedBatch, document: ChartState | null): void {
  const { replace, replayReplace, replayJump, bars, replayBars, format, indicators, comparisons } = pending;
  const drawingsChanged = [...indicators.values()].some(change => change.rebuild || change.drawings);
  if (replace || drawingsChanged) host.clearLabelHover?.();
  const viewBefore = host.view;
  if (document) host.documentChanged(document);
  const feed = chartEntry(host.chartId).feed;
  if (!host.view) {
    if (replace && host.document && host.futureFor === host.document.series.seriesId) {
      host.replayLastBar = replayReplace && feed.bars.time.length > 0 ? feed.bars.time[feed.bars.time.length - 1] : null;
      host.build();
    }
    return;
  }
  const syncCalendarAfterReplace = () => {
    if (!host.document || host.document.instrument.calendarId === "24_7") return;
    if (feed.bars.time.length > 0) {
      host.ensureFutureCoverage?.(feed.bars.time[feed.bars.time.length - 1]);
      return;
    }
    const entry = chartEntry(host.chartId);
    if (entry?.replay?.active && entry.replay.at !== null) {
      host.ensureFutureCoverage?.(entry.replay.at);
    }
  };
  if (replace && host.view !== viewBefore) {
    // documentChanged already rebuilt the view directly on the replaced feed.bars (including centerOn/resetView/indicators).
    const hasBars = feed.bars.time.length > 0;
    host.replayLastBar = replayReplace && hasBars ? feed.bars.time[feed.bars.time.length - 1] : null;
    const emptyJumpReady = !hasBars && feed.loaded && !feed.partial && feed.hasMoreBefore;
    const awaitingBackfill = host.keepCenterAt !== null
      && (
        emptyJumpReady
        || (hasBars && host.keepCenterAt < feed.bars.time[0] && feed.hasMoreBefore)
        || (hasBars && host.keepCenterAt > feed.bars.time[feed.bars.time.length - 1] && feed.hasMoreAfter)
      );
    if (!awaitingBackfill) host.backfilling = false;
    syncCalendarAfterReplace();
    if (hasBars) host.onBarsReplaced();
    host.updateAwayFromLatest?.();
    return;
  }
  if (replace && host.scaleStale()) {
    const hasBars = feed.bars.time.length > 0;
    const readyWindow = hasBars && !feed.partial;
    const emptyJumpReady = !hasBars && feed.loaded && !feed.partial && feed.hasMoreBefore;
    const docSeriesId = host.document?.series.seriesId ?? "";
    const brickNow = host.document ? BRICK_CHART_TYPES.has(host.document.chartType) : false;
    const seriesChanged = (readyWindow || emptyJumpReady) && host.barsSeries !== docSeriesId;
    const brickChanged = (readyWindow || emptyJumpReady) && host.barsBrick !== brickNow;
    const exitReplayCenter = !replayReplace && !seriesChanged && !brickChanged && host.replayLastBar != null
      ? resolveExitReplayCenter(host.view, host.replayLastBar)
      : null;
    if (exitReplayCenter !== null && host.keepCenterAt === null) host.setKeepCenter?.(exitReplayCenter);
    host.replayLastBar = replayReplace && hasBars ? feed.bars.time[feed.bars.time.length - 1] : null;
    // Call build() BEFORE updating barsSeries/barsTimeframe/barsInstrument so build() can still evaluate
    // keepsCenterOnTimeframe() across intraday <-> daily scale rebuilds (1h <-> 1d), and never consume
    // keepCenterAt on a temporary partial/filling page.
    host.build(seriesChanged);
    if (readyWindow || emptyJumpReady) {
      host.barsSeries = docSeriesId;
      host.barsTimeframe = host.document?.series.timeframe ?? "";
      host.barsInstrument = host.document?.series.instrumentId ?? "";
      host.barsBrick = brickNow;
      const awaitingBackfill = host.keepCenterAt !== null
        && (
          emptyJumpReady
          || (host.keepCenterAt < feed.bars.time[0] && feed.hasMoreBefore)
          || (host.keepCenterAt > feed.bars.time[feed.bars.time.length - 1] && feed.hasMoreAfter)
        );
      if (!awaitingBackfill) host.clearKeepCenter();
      if (hasBars) host.onBarsReplaced();
      host.updateAwayFromLatest?.();
    }
    syncCalendarAfterReplace();
    return;
  }
  if (replace) {
    // A new window: every series is set again in this one pass (Lightweight Charts keeps per-series caches keyed by
    // bar index; a series left with the old indexes is read at positions it no longer has).
    const hasBars = feed.bars.time.length > 0;
    const readyWindow = hasBars && !feed.partial;
    const emptyJumpReady = !hasBars && feed.loaded && !feed.partial && feed.hasMoreBefore;
    const docSeriesId = host.document?.series.seriesId ?? "";
    const seriesChanged = (readyWindow || emptyJumpReady) && host.barsSeries !== docSeriesId;
    const preservedPartialInteraction = Boolean(
      readyWindow && seriesChanged && host.partialSeriesId === docSeriesId && host.view.hasUserInteracted?.(),
    );
    if (hasBars && feed.partial && docSeriesId && host.barsSeries !== docSeriesId) {
      host.partialSeriesId = docSeriesId;
    }
    const brickNow = host.document ? BRICK_CHART_TYPES.has(host.document.chartType) : false;
    const brickChanged = (readyWindow || emptyJumpReady) && host.barsBrick !== brickNow;
    const keepCenter = seriesChanged && !brickChanged && !replayReplace && keepsCenterOnTimeframe(host.document, {
      instrumentId: host.barsInstrument,
      timeframe: host.barsTimeframe,
    });
    const pendingCenter = (readyWindow || emptyJumpReady) && !seriesChanged && !brickChanged && !replayReplace ? host.keepCenterAt : null;
    const exitReplayCenter = !replayReplace && !seriesChanged && !brickChanged && host.replayLastBar != null
      ? resolveExitReplayCenter(host.view, host.replayLastBar)
      : null;
    const center = keepCenter
      ? (host.keepCenterAt ?? visibleCenterTime(host.view))
      : (pendingCenter ?? exitReplayCenter);
    const newLastBar = hasBars ? feed.bars.time[feed.bars.time.length - 1] : null;
    const isReplayJumpAnchor = replayJump && hasBars && (host.replayLastBar == null || host.replayLastBar !== newLastBar);
    const anchorJumpLatest = hasBars && Boolean(host.consumeAnchorOnNextReplace?.());
    if (replayReplace) {
      host.replayLastBar = newLastBar;
      if (isReplayJumpAnchor) host.clearKeepCenter();
    } else {
      if (exitReplayCenter !== null && hasBars && !readyWindow && host.keepCenterAt === null) {
        host.setKeepCenter?.(exitReplayCenter);
      }
      host.replayLastBar = null;
    }
    // Resolve a single viewport target BEFORE calling setBars() so ChartView calculates firstRow once accurately.
    let setBarsOptions: SetBarsOptions | undefined;
    let centered = false;
    let awaitingBackfill = false;
    let shouldResetView = false;
    if (isReplayJumpAnchor) {
      setBarsOptions = { anchorLatest: true };
    } else if (anchorJumpLatest) {
      host.clearKeepCenter();
      setBarsOptions = { anchorLatest: true };
    } else if (center !== null && emptyJumpReady && host.fetchOlder) {
      host.setKeepCenter?.(center);
      awaitingBackfill = true;
    } else if (center !== null && readyWindow) {
      const earliest = feed.bars.time[0];
      const latest = feed.bars.time[feed.bars.time.length - 1];
      if ((center < earliest && feed.hasMoreBefore || center > latest && feed.hasMoreAfter) && host.fetchOlder) {
        host.setKeepCenter?.(center);
        awaitingBackfill = true;
      } else {
        setBarsOptions = { centerAt: Math.min(Math.max(center, earliest), latest), interactive: false };
        centered = true;
        host.clearKeepCenter();
      }
    }
    if (!setBarsOptions && (seriesChanged || brickChanged) && !awaitingBackfill && !preservedPartialInteraction) {
      setBarsOptions = { resetView: true, interactive: false };
      shouldResetView = true;
    }
    host.view.setFormat(host.format());
    host.view.setBars(feed.bars, feed.boxSize, setBarsOptions);
    if (shouldResetView || centered || isReplayJumpAnchor) {
      syncAutoScale(host.view, host.chartId, true);
    }
    if (readyWindow || (emptyJumpReady && awaitingBackfill)) {
      host.barsSeries = docSeriesId;
      host.barsTimeframe = host.document?.series.timeframe ?? "";
      host.barsInstrument = host.document?.series.instrumentId ?? "";
      host.barsBrick = brickNow;
      host.partialSeriesId = "";
      if (!awaitingBackfill) host.clearKeepCenter();
    }
    host.backfilling = false;
    if (awaitingBackfill && center !== null) host.fetchOlder?.({ to: center });
    syncCalendarAfterReplace();
    host.series.rebuildAllIndicators();
    host.series.resetAllComparisons();
    host.syncResearch(true);
    host.syncEventMarks(true);
    host.showFocus();
    host.resendView();
    if (hasBars) host.onBarsReplaced();
    host.updateAwayFromLatest?.();
  } else if (bars) {
    if ((replayBars || chartEntry(host.chartId)?.replay?.active) && feed.bars.time.length > 0) {
      host.replayLastBar = feed.bars.time[feed.bars.time.length - 1];
    }
    host.view.barsChanged();
    if (feed.bars.time.length) host.ensureFutureCoverage?.(feed.bars.time[feed.bars.time.length - 1]);
    if (effectiveCutoff(chartEntry(host.chartId)) !== null) {
      host.syncEventMarks(true);
      host.syncResearch(false);
      host.showDrawings?.();
    }
  }
  if (format && !replace) host.view.setFormat(host.format());
  // Price-pane plots show the symbol's format: a new one rebuilds them.
  if (format || replace) host.syncIndicators(false);
  for (const [id, change] of indicators) {
    const existing = host.series.getIndicator(id);
    if (!existing) { host.syncIndicators(false); continue; }
    if (replace) continue;
    if (change.rebuild) existing.view.rebuild();
    else {
      if (change.drawings) existing.view.drawingsChanged();
      if (change.profile) existing.view.profileChanged();
      if (change.heatmap) existing.view.heatmapChanged();
      existing.view.changed(change.from);
    }
  }
  for (const [id, change] of comparisons) {
    if (change.replace) host.syncComparisons();
    const existing = host.series.getComparison(id);
    if (!existing || replace) continue;
    if (change.replace) existing.view.all();
    else existing.view.changed(change.from);
  }
}
