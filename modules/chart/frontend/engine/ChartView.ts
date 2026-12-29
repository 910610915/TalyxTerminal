/* One chart on Lightweight Charts. This folder is the only code that touches the engine.
   - Times are real UTC seconds everywhere; the display zone lives in the horizontal scale.
   - The view reads the bars it is given in place: appends and the forming bar are applied at most once per frame.
   - The engine's visible series hold only a window of the bars around the view (from `firstRow`); the bars before it
     stay on the time scale as whitespace, so logical indexes are bar indexes everywhere. Lightweight Charts walks every
     row of a series on each paint after a data change, so 8 live charts of 10,000 bars would cost ~100 ms a tick.
   - Following the newest bar and pointer-anchored wheel zoom are done here (the engine's own wheel handling is off;
     the view stops following once the right end is whitespace, engine spike pitfalls 5 and 6). */
import {
  createChartEx, CrosshairMode, LineSeries, PriceScaleMode,
  type IChartApiBase, type ISeriesApi, type ISeriesPrimitive, type LogicalRange, type SeriesType,
} from "lightweight-charts";
import type { Bars } from "./bars";
import { ZonedTimeScale } from "./timeScale";
import { TimeMap, type FutureBars } from "./timeMap";
import { baselineValue, BRICK_CHART_TYPES, createMainSeries, isBaseline, mainPoint, type ChartType, type MainSeries } from "./mainSeries";
import { ScaleUnit, seriesFormat, type PriceFormat } from "./precision";
import type { ChartColors } from "./theme";
import type { DrawingLayer } from "./drawingLayer";
import type { PriceLabels } from "./priceLabels";
import { PaneLayout } from "./paneLayout";
import type { DrawingSurface, PaneHit } from "../drawings/controller";
import type { Drawing, Point } from "../drawings/types";
import type { AnchoredVwapPrefix } from "../drawings/statisticalOverlays";
import {
  ChartScaleController,
  DEFAULT_BAR_SPACING,
  FOOTPRINT_SCALE_MARGINS,
  MAIN_SCALE_MARGINS,
  SUBPANE_SCALE_MARGINS,
  WINDOW_MARGIN,
  buildChartOptions,
  buildRestyleOptions,
  computeAnchoredRange,
  computeFutureWhitespaceTimes,
  computeLeftEdgeRevealFrom,
  footprintInitialSpacing,
  measureTimeLabelHalfWidth,
  type ChartViewOptions,
  type ScaleMode,
  type ScaleSide,
  type SetBarsOptions,
  type TimeWindow,
} from "./chartViewScale";
import { ChartOverlayManager, type AlertLook } from "./chartViewOverlays";
import { ALERT_GRAB, AlertLineDrag } from "./alertLineDrag";
import type { AlertLine } from "./alertLines";
import { ChartNavigationController, centeredRange, observeSize, unobserveSize, type CrosshairAt, type CrosshairShowOptions } from "./chartViewNavigation";

export {
  DEFAULT_WHEEL_ZOOM,
  FOOTPRINT_DEFAULT_SPACING,
  FOOTPRINT_MIN_INITIAL_SPACING,
  MAX_WHEEL_ZOOM,
  MEASURED_SCALE,
  MIN_WHEEL_ZOOM,
  clampNonNegativeScaleMargins,
  clampWheelZoom,
  computeAnchoredRange,
  computeWheelRange,
  footprintInitialSpacing,
  shouldRestoreNormalBarSpacing,
  wheelZoomFactor,
  type ChartViewOptions,
  type ScaleMode,
  type ScaleSide,
  type SetBarsOptions,
  type WheelRangeState,
  type WheelZoomInput,
} from "./chartViewScale";
export type { AlertLook } from "./chartViewOverlays";
export { centeredRange, type CrosshairAt, type CrosshairShowOptions } from "./chartViewNavigation";

/** Above this many newly appended bars in one frame, rewrite main series data once (`setData`) instead of calling
    `main.update()` in a loop (which walks the series on every call in LWC 5.3) while still preserving the viewport. */
export const BULK_BAR_FLUSH_THRESHOLD = 32;

/** Whether `ChartView.flushBars` should reset the full window (initial 0 -> 1+ arrival or truncation)
    so initial anchoring runs instead of incremental `main.update()`. Multi-bar appends stay incremental. */
export function shouldResetWindowOnFlush(applied: number, count: number): boolean {
  return count > 0 && (applied === 0 || count < applied);
}

/** Whether a saved non-following viewport window (`mappedFrom`, `width`) overlaps the new bar window `[0, barCount - 1]`.
    Drops stale/extrapolated windows across multi-year jumps on both continuous 24/7 and trading-calendar markets. */
export function isKeptWindowInRange(mappedFrom: number | null, width: number, barCount: number): boolean {
  if (mappedFrom === null || !Number.isFinite(mappedFrom) || barCount <= 0) return false;
  const span = Math.max(0, Number.isFinite(width) ? width : 0);
  return mappedFrom + span >= 0 && mappedFrom <= barCount - 1;
}

/** Whether `ChartView.followWindow` should keep the current render window, defer a shift to rAF, or shift immediately. */
export function chartWindowMoveAction(
  range: { from: number; to: number } | null,
  firstRow: number,
  applied: number,
  movingWindow = false,
): "none" | "defer" | "immediate" {
  if (!range || applied === 0 || movingWindow) return "none";
  const margin = Math.max(WINDOW_MARGIN, range.to - range.from);
  const ahead = range.from - firstRow;
  if ((ahead >= margin || firstRow === 0) && ahead <= 4 * margin) return "none";
  return ahead < 0 && firstRow > 0 ? "immediate" : "defer";
}

/** Shared bar-flush transition used by `ChartView.flushBars`: resets window on 0 -> 1+ or truncation,
    otherwise clears/rebuilds future whitespace before applying incremental tail updates (or a single
    viewport-preserving `replaceSeriesData` on large bursts) and restores the exact logical range shifted
    by `count - before` when following (0 when not following) so whitespace shrinkage never teleports the viewport. */
export function flushChartBarsWindow(host: {
  bars: Bars;
  applied: number;
  firstRow: number;
  box: number | null;
  windowListeners: Iterable<() => void>;
  setBars(bars: Bars, box: number | null): void;
  updateBar(index: number): void;
  replaceSeriesData?(): void;
  setApplied(count: number): void;
  syncMainPriceLineColor(): void;
  isFollowing(): boolean;
  extendFuture(): void;
  shift(delta: number): void;
  snapshotRange?(): { from: number; to: number } | null;
  restoreRange?(range: { from: number; to: number }, delta: number): void;
  withMutedRange?(fn: () => void): void;
}): void {
  const { bars } = host;
  const count = bars.time.length;
  if (count === 0) return;
  if (shouldResetWindowOnFlush(host.applied, count)) {
    host.setBars(bars, host.box);
    for (const listener of host.windowListeners) listener();
    return;
  }
  const following = host.isFollowing();
  const savedRange = host.snapshotRange?.() ?? null;
  const before = host.applied;
  const appended = count > before;
  const mutate = () => {
    if (appended) {
      // Rebuild whitespace BEFORE mutating main so obsolete future timestamps <= newBar.time are removed
      // instead of interleaving before newly appended bars.
      host.extendFuture();
    }
    if (count - before > BULK_BAR_FLUSH_THRESHOLD && host.replaceSeriesData) {
      host.setApplied(count);
      host.replaceSeriesData();
    } else {
      for (let index = Math.max(host.firstRow, before - 1); index < count; index++) host.updateBar(index);
      host.setApplied(count);
    }
  };
  if (appended && host.withMutedRange) host.withMutedRange(mutate);
  else mutate();
  host.syncMainPriceLineColor();
  if (appended) {
    const shiftDelta = following ? count - before : 0;
    if (savedRange && host.restoreRange) {
      host.restoreRange(savedRange, shiftDelta);
    } else if (following) {
      host.shift(shiftDelta);
    }
  }
}

export class ChartView implements DrawingSurface {
  readonly chart: IChartApiBase<number>;
  readonly scale: ZonedTimeScale;
  main: MainSeries;
  private readonly whitespace: ISeriesApi<"Line", number>;
  private bars: Bars;
  private future: FutureBars = { kind: "continuous", step: 60_000 };
  timeMap: TimeMap;
  private type: ChartType;
  private readonly barColorSources = new Map<object, (index: number) => string | null>();
  private applied = 0;
  /** First bar index the visible series hold; earlier bars are whitespace on the time scale. */
  firstRow = 0;
  private movingWindow = false;
  private readonly windowListeners = new Set<() => void>();
  private readonly autoScaleListeners = new Set<(auto: boolean) => void>();
  private frame = 0;
  private futureFrom = Number.NaN;
  private readonly frameTasks = new Set<() => void>();
  private footprintCanvasActive = false;
  private mainPriceLineColor = "";
  private paneIds: string[] = ["price"];
  get pricePane(): number { return this.paneIds.indexOf("price"); }
  paneIdAt(index: number): string | null { return this.paneIds[index] ?? null; }
  private readonly paneLayout: PaneLayout;
  private readonly priceScale: ChartScaleController;
  private readonly overlays: ChartOverlayManager;
  private readonly nav: ChartNavigationController;
  /** Alert price lines can be dragged; a drawing tool being armed takes the pointer instead. */
  private readonly alertDrag: AlertLineDrag;
  /** The chart pans with the pointer; temporarily disabled while dragging an alert price line. */
  private chartPanning = true;
  /** Every label on the price scales; the main series' labels are its last price with the countdown, and the alert lines. */
  readonly labels: PriceLabels;
  /** The side of the price scale the main series and the price pane's indicators are on. */
  get side(): ScaleSide { return this.priceScale.side; }
  set side(value: ScaleSide) { this.priceScale.side = value; }
  /** Value of one price unit for position readouts, when the instrument says it. */
  pointValue: number | null = null;
  /** Optional pre-window VWAP prefix resolver for long Anchored VWAP drawings. */
  avwapPrefixResolver: ((drawing: Drawing) => AnchoredVwapPrefix | null) | null = null;

  constructor(readonly element: HTMLElement, private options: ChartViewOptions, bars: Bars) {
    this.paneLayout = new PaneLayout(element, tops => this.options.panePositions?.(tops));
    const initialMargins = options.type === "footprint" ? FOOTPRINT_SCALE_MARGINS : MAIN_SCALE_MARGINS;
    const { colors } = options;
    this.scale = new ZonedTimeScale(options.zone);
    this.chart = createChartEx<number, ZonedTimeScale>(
      element,
      this.scale,
      buildChartOptions(element, options, initialMargins),
    );
    const half = measureTimeLabelHalfWidth(colors, Boolean(options.zone.showSeconds));
    this.scale.fits = time => {
      const x = this.chart.timeScale().timeToCoordinate(time);
      return x === null || (x - half >= 0 && x + half <= this.chart.timeScale().width());
    };
    this.type = options.type;
    this.bars = bars;
    if (options.future) this.future = options.future;
    this.timeMap = new TimeMap(bars, this.future);
    this.priceScale = new ChartScaleController(
      { chart: this.chart, getMain: () => this.main, getPricePane: () => this.pricePane, getChartType: () => this.type },
      options.nonNegativePrice === true,
      initialMargins,
    );
    this.main = createMainSeries(this.chart, this.type, colors, options.format, this.side);
    this.overlays = new ChartOverlayManager(this.overlayHost(), colors);
    this.alertDrag = new AlertLineDrag(this.alertDragHost(), options.alertEditing !== false);
    this.labels = this.overlays.labels;
    this.main.applyOptions({ autoscaleInfoProvider: this.priceScale.mainAutoscale });
    // On a scale of its own: a price scale formats its labels with its first series, and this one must never be that.
    this.whitespace = this.chart.addSeries(LineSeries, {
      visible: false, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false,
      autoscaleInfoProvider: () => null, priceScaleId: "whitespace",
    });
    this.chart.panes()[0].setStretchFactor(3);
    this.nav = new ChartNavigationController(this.navigationHost(element));
    this.chart.timeScale().subscribeVisibleLogicalRangeChange(this.followWindow);
    observeSize(element, this);
    element.tabIndex = -1;
    element.style.outline = "none";
    this.setBars(bars, options.box, options.initialViewport);
    this.attachDrawingLayers();
  }

  private overlayHost() {
    return {
      chart: this.chart, scale: this.scale, getMain: () => this.main, getPricePane: () => this.pricePane,
      getWhitespace: () => this.whitespace, getColors: () => this.options.colors, getBars: () => this.bars,
      getTimeMap: () => this.timeMap, getType: () => this.type, isFootprintCanvasActive: () => this.footprintCanvasActive,
      getSide: () => this.side, getPointValue: () => this.pointValue,
      getAvwapPrefix: (drawing: Drawing) => this.avwapPrefixResolver?.(drawing) ?? null,
    };
  }

  private alertDragHost() {
    return {
      element: this.element,
      paneAt: (clientX: number, clientY: number) => { const hit = this.paneAt(clientX, clientY); return hit ? { pane: hit.pane, y: hit.y } : null; },
      localY: (clientX: number, clientY: number) => this.local(this.pricePane, clientX, clientY).y,
      pricePane: () => this.pricePane,
      yToPrice: (y: number) => this.main.coordinateToPrice(y),
      priceToY: (price: number) => this.main.priceToCoordinate(price),
      lineAt: (y: number) => this.overlays.alertLineNear(y, ALERT_GRAB),
      hasLine: (key: string) => this.overlays.hasAlertLine(key),
      preview: (key: string, price: number) => this.overlays.previewAlertPrice(key, price),
      precision: () => this.options.format.precision,
      nonNegativePrice: () => this.priceScale.isNonNegativePrice(),
      setPanning: (on: boolean) => this.setChartPanning(on),
      onMoved: (alertId: string, price: number) => this.options.onAlertMoved?.(alertId, price),
    };
  }

  private setChartPanning(on: boolean): void {
    if (on === this.chartPanning) return;
    this.chartPanning = on;
    this.chart.applyOptions(on
      ? { handleScroll: { pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: true }, handleScale: { axisPressedMouseMove: true } }
      : { handleScroll: { pressedMouseMove: false, horzTouchDrag: false, vertTouchDrag: false }, handleScale: { axisPressedMouseMove: false } });
  }

  private navigationHost(element: HTMLElement) {
    return {
      element, chart: this.chart, getMain: () => this.main, getBars: () => this.bars,
      getTimeMap: () => this.timeMap, getType: () => this.type, getBox: () => this.options.box,
      getApplied: () => this.applied, getPricePaneHeight: () => this.chart.panes()[this.pricePane]?.getHeight() ?? 0,
      setAutoScale: () => this.setScale({ auto: true }),
      onPriceScaleWheel: (paneIndex: number, side: ScaleSide) => {
        this.overlays.notifyPaint();
        if (paneIndex === this.pricePane && side === this.side) {
          const auto = this.autoScale();
          for (const listener of this.autoScaleListeners) listener(auto);
        }
      },
    };
  }

  dispose(): void {
    this.alertDrag.dispose();
    this.nav.dispose();
    this.paneLayout.dispose();
    cancelAnimationFrame(this.frame);
    this.priceScale.dispose();
    unobserveSize(this.element, this);
    this.chart.timeScale().unsubscribeVisibleLogicalRangeChange(this.followWindow);
    this.chart.remove();
  }

  // ── data ──────────────────────────────────────────────────────────────

  /** A whole new window of bars (open, replace, scrolled back) and their box. Computes `firstRow` once against the
      final target viewport (`centerAt` / `resetView` / `anchorLatest` / kept window) BEFORE writing series data, and
      guards all main/whitespace writes against synchronous LWC 5.3 `followWindow` re-entry. */
  setBars(bars: Bars, box: number | null, options?: SetBarsOptions): void {
    this.nav.resetPendingWheel();
    this.nav.resetPriceWheelCache();
    const prevFirst = this.bars.time[0];
    const revealLeft = this.nav.consumeLeftEdgeReveal();
    const hasExplicitTarget = Boolean(options?.anchorLatest || options?.resetView || options?.centerAt !== undefined);
    const prevKeep = this.nav.keptWindow();
    const rawKeep = hasExplicitTarget ? null : prevKeep;
    this.bars = bars;
    this.overlays.invalidateGeometry();
    this.options = { ...this.options, box };
    this.timeMap = new TimeMap(bars, this.future);
    const count = bars.time.length;
    const last = count - 1;
    const defaultSpacing = this.type === "footprint" ? footprintInitialSpacing(this.viewportWidth()) : DEFAULT_BAR_SPACING;
    const anchorSpacing = this.type === "footprint"
      ? Math.max(this.nav.anchorBaseSpacing(), defaultSpacing)
      : this.nav.anchorBaseSpacing();

    let targetCenterRange: { from: number; to: number } | null = null;
    let targetKeep: TimeWindow | null = null;
    let revealedFrom: number | null = null;
    let from: number;
    let marginWidth = 0;

    if (options?.centerAt !== undefined && count > 0) {
      const at = this.timeMap.toLogical(options.centerAt);
      if (at !== null) {
        const fallbackSpacing = this.applied > 0 ? anchorSpacing : defaultSpacing;
        const width = prevKeep?.width ?? Math.max(1, this.viewportWidth() / fallbackSpacing - 1);
        targetCenterRange = centeredRange(at, { from: 0, to: width }, count);
        targetKeep = {
          following: targetCenterRange.to >= last,
          right: last - targetCenterRange.to,
          width: targetCenterRange.to - targetCenterRange.from,
          from: this.timeMap.toTime(targetCenterRange.from),
        };
        from = targetCenterRange.from;
        marginWidth = targetKeep.width;
      } else {
        const anchored = computeAnchoredRange(count, this.viewportWidth(), anchorSpacing);
        from = anchored ? anchored.from : last - 200;
        marginWidth = anchored ? anchored.to - anchored.from : 0;
      }
    } else if (options?.resetView || options?.anchorLatest) {
      const spacing = options.resetView ? defaultSpacing : anchorSpacing;
      const anchored = computeAnchoredRange(count, this.viewportWidth(), spacing);
      from = anchored ? anchored.from : last - 200;
      marginWidth = anchored ? anchored.to - anchored.from : 0;
    } else {
      if (revealLeft && rawKeep && prevFirst !== undefined && count > 0 && bars.time[0] < prevFirst) {
        const oldStartLogical = this.timeMap.toLogical(prevFirst);
        if (oldStartLogical !== null && oldStartLogical > 0) {
          const anchorLogical = rawKeep.from !== null
            ? (this.timeMap.toLogical(rawKeep.from) ?? oldStartLogical)
            : oldStartLogical;
          revealedFrom = computeLeftEdgeRevealFrom(oldStartLogical, anchorLogical, rawKeep.width);
        }
      }
      const mappedKeepFrom = rawKeep && !rawKeep.following && rawKeep.from !== null
        ? this.timeMap.toLogical(rawKeep.from)
        : null;
      // Drop a stale/future/past keptWindow when its saved range has zero overlap with the new bars (e.g. multi-year jump).
      const keep = rawKeep && revealedFrom === null && !rawKeep.following && rawKeep.from !== null
        && !isKeptWindowInRange(mappedKeepFrom, rawKeep.width, count)
        ? null
        : rawKeep;
      targetKeep = keep;
      if (revealedFrom !== null) {
        from = revealedFrom;
        marginWidth = keep?.width ?? 0;
      } else if (keep) {
        from = keep.following || keep.from === null
          ? last - keep.right - keep.width
          : mappedKeepFrom ?? 0;
        marginWidth = keep.width;
      } else {
        const anchored = computeAnchoredRange(count, this.viewportWidth(), anchorSpacing);
        from = anchored ? anchored.from : last - 200;
        marginWidth = anchored ? anchored.to - anchored.from : 0;
      }
    }

    // An empty window (another series loading) has no place of its own: the next one opens at the newest bar.
    const placing = this.nav.beginPlacing(count ? targetKeep : null);
    this.firstRow = Math.max(0, Math.floor(from - Math.max(WINDOW_MARGIN, marginWidth) * 2));
    this.applied = count;
    this.withMovingWindow(() => {
      this.main.setData(this.allPoints());
      this.syncMainPriceLineColor();
      if (isBaseline(this.type) && count) this.main.applyOptions({ baseValue: { type: "price", price: baselineValue(bars) } });
      this.futureFrom = Number.NaN;
      this.extendFuture();
      if (targetCenterRange) {
        this.nav.applyCenteredRange(targetCenterRange, Boolean(options?.interactive));
      } else if (options?.resetView) {
        this.nav.resetView(Boolean(options.interactive));
      } else if (options?.anchorLatest) {
        if (count) this.anchorToLatest(undefined, Boolean(options.interactive));
      } else if (targetKeep) {
        this.nav.restoreWindow(targetKeep, revealedFrom);
      } else if (count) {
        this.anchorToLatest();
      }
    });
    this.nav.finishPlacing(placing);
  }

  /** The bars object grew or its last bar changed in place; drawn on the next frame. */
  barsChanged(): void { this.schedule(this.flushBars); }

  /** What follows the loaded bars (Market's bar times, or a fixed step). */
  setFuture(future: FutureBars): void {
    const savedRange = this.applied > 0 ? this.nav.logicalRangeForUpdate() : null;
    this.future = future;
    this.timeMap = new TimeMap(this.bars, future);
    this.futureFrom = Number.NaN;
    this.withMutedRange(() => {
      this.extendFuture();
    });
    if (savedRange) this.nav.restoreLogicalRange(savedRange, 0);
    this.overlays.redrawDrawingLayers();
    this.overlays.notifyPaint();
  }

  private withMovingWindow<T>(fn: () => T): T {
    const prevMoving = this.movingWindow;
    this.movingWindow = true;
    try {
      return fn();
    } finally {
      this.movingWindow = prevMoving;
    }
  }

  private withMutedRange(fn: () => void): void {
    const prevMoving = this.movingWindow;
    this.movingWindow = true;
    this.nav.setRangeEventsMuted(true);
    try {
      fn();
    } finally {
      this.nav.setRangeEventsMuted(false);
      this.movingWindow = prevMoving;
    }
  }

  fitSnapshot(): void { this.nav.fitSnapshot(); }

  private barColorAt(index: number): string | null {
    let chosen: string | null = null;
    for (const source of this.barColorSources.values()) {
      const color = source(index);
      if (color) chosen = color;
    }
    return chosen;
  }

  private point(index: number) {
    const point = mainPoint(this.type, this.bars, index, this.options.colors, this.options.box);
    if (this.type === "footprint" && this.footprintCanvasActive) return point;
    const color = this.barColorSources.size ? this.barColorAt(index) : null;
    if (!color) return point;
    if (this.type === "hollow_candles") {
      const rising = this.bars.close[index] >= this.bars.open[index];
      return { ...point, color: rising ? this.options.colors.clear : color, wickColor: color, borderColor: color };
    }
    return { ...point, color, wickColor: color, borderColor: color };
  }

  /** The series' points are the applied rows: bars that came since are the next flush's (setting them here would put
      the series ahead of what the flush updates from). */
  private allPoints() {
    const points = [];
    for (let index = this.firstRow; index < this.applied; index++) points.push(this.point(index));
    return points;
  }

  /** The unit the series on this series' price scale share (precision.ts). */
  scaleUnit(series: ISeriesApi<SeriesType, number>): ScaleUnit { return this.priceScale.scaleUnit(series); }

  /** The series window follows the view (see the header): set again from a new first row, the indicators with it. */
  private readonly followWindow = (range: LogicalRange | null) => {
    const action = chartWindowMoveAction(range, this.firstRow, this.applied, this.movingWindow);
    if (action === "none") return;
    if (action === "immediate") {
      this.moveWindow();
      return;
    }
    this.schedule(this.moveWindow);
  };

  private readonly moveWindow = () => {
    if (this.movingWindow) return;
    const range = this.chart.timeScale().getVisibleLogicalRange();
    if (!range) return;
    const first = Math.max(0, Math.floor(range.from - 2 * Math.max(WINDOW_MARGIN, range.to - range.from)));
    if (first === this.firstRow) return;
    // Every time stays on the scale throughout (else the view would slide): the whitespace grows before the series give
    // up their first rows, and shrinks after they took them.
    this.withMovingWindow(() => {
      const grow = first > this.firstRow;
      this.firstRow = first;
      const whitespace = () => { this.futureFrom = Number.NaN; this.extendFuture(); };
      if (grow) whitespace();
      this.main.setData(this.allPoints());
      for (const listener of this.windowListeners) listener();
      if (!grow) whitespace();
    });
  };

  /** The series window moved: series that follow the bars set their data again from `firstRow`. */
  onWindow(listener: () => void): () => void {
    this.windowListeners.add(listener);
    return () => this.windowListeners.delete(listener);
  }

  private readonly flushBars = () => {
    flushChartBarsWindow({
      bars: this.bars,
      applied: this.applied,
      firstRow: this.firstRow,
      box: this.options.box,
      windowListeners: this.windowListeners,
      setBars: (bars, box) => this.setBars(bars, box),
      updateBar: index => this.main.update(this.point(index)),
      replaceSeriesData: () => this.main.setData(this.allPoints()),
      setApplied: count => { this.applied = count; },
      syncMainPriceLineColor: () => this.syncMainPriceLineColor(),
      isFollowing: () => this.nav.isFollowing(),
      extendFuture: () => this.extendFuture(),
      shift: delta => this.nav.shift(delta),
      snapshotRange: () => this.nav.logicalRangeForUpdate(),
      restoreRange: (range, delta) => this.nav.restoreLogicalRange(range, delta),
      withMutedRange: fn => this.withMutedRange(fn),
    });
  };

  /** Whitespace over the bars before the window and the next future bar times; rebuilt from the newest bar so stale
      points never add positions. */
  private extendFuture(): void {
    const last = this.bars.time[this.bars.time.length - 1];
    if (last === undefined) {
      if (!Number.isNaN(this.futureFrom)) {
        this.futureFrom = Number.NaN;
        this.whitespace.setData([]);
      }
      return;
    }
    if (last === this.futureFrom) return;
    this.futureFrom = last;
    this.whitespace.setData(
      computeFutureWhitespaceTimes(this.bars.time, this.firstRow, this.future, !!this.options.snapshot, BRICK_CHART_TYPES.has(this.type)),
    );
  }

  /** Resize called by the shared ResizeObserver; does not broadcast range changes to other charts. */
  resize(width: number, height: number): void {
    this.nav.resize(width, height);
    this.overlays.notifyPaint();
  }

  // ── look ──────────────────────────────────────────────────────────────

  setType(type: ChartType, format: PriceFormat): void {
    if (type === this.type) return;
    const leavingFootprint = this.type === "footprint" && type !== "footprint";
    const brickChanged = BRICK_CHART_TYPES.has(type) !== BRICK_CHART_TYPES.has(this.type);
    this.type = type;
    if (leavingFootprint) this.footprintCanvasActive = false;
    this.replaceMain(format);
    this.priceScale.applyMainScaleMargins(this.priceScale.desiredMainMargins());
    if (leavingFootprint) this.restoreNormalBarSpacing();
    if (brickChanged) {
      const savedRange = this.applied > 0 ? this.nav.logicalRangeForUpdate() : null;
      this.futureFrom = Number.NaN;
      this.withMutedRange(() => {
        this.extendFuture();
      });
      if (savedRange) this.nav.restoreLogicalRange(savedRange, 0);
    }
  }

  /** Chart settings › Symbol and Canvas, or global theme, changed colours: canvas, scales, panes, crosshair,
      watermark, drawing layers and the main series all update in place while keeping the visible range. */
  restyle(colors: ChartColors): void {
    this.options = { ...this.options, colors };
    this.chart.applyOptions(buildRestyleOptions(colors));
    this.overlays.restyleWatermark();
    this.overlays.redrawDrawingLayers();
    this.replaceMain(this.options.format);
  }

  /** The view keeps its place in time: while the old series is gone its bars leave the time scale, and the engine keeps
      the logical range over what is left, which puts the view on other bars. */
  private replaceMain(format: PriceFormat): void {
    const type = this.type, keep = this.nav.keptWindow();
    this.overlays.beforeReplaceMain();
    this.withMovingWindow(() => {
      this.withMutedRange(() => {
        this.removeSeries(this.main);
        this.main = createMainSeries(this.chart, type, this.options.colors, format, this.side);
        this.mainPriceLineColor = "";
        if (this.pricePane !== 0) this.main.moveToPane(this.pricePane);
        this.main.applyOptions({ priceLineVisible: this.overlays.isLastPriceLineVisible(), autoscaleInfoProvider: this.priceScale.mainAutoscale });
        this.overlays.reattachMainLabels();
        this.main.setData(this.allPoints());
        this.syncMainPriceLineColor();
      });
      if (keep) this.nav.restoreWindow(keep);
    });
    this.overlays.afterReplaceMain();
    if (this.type !== "footprint") this.footprintCanvasActive = false;
    else if (this.footprintCanvasActive) this.applyMainFootprintVisibility();
    if (isBaseline(type) && this.bars.time.length) this.main.applyOptions({ baseValue: { type: "price", price: baselineValue(this.bars) } });
  }

  attachMainPrimitive(primitive: ISeriesPrimitive<number>): void { this.overlays.attachMainPrimitive(primitive); }
  detachMainPrimitive(primitive: ISeriesPrimitive<number>): void { this.overlays.detachMainPrimitive(primitive); }

  private applyMainFootprintVisibility(): void {
    if (this.type !== "footprint") return;
    const colors = this.options.colors;
    const clear = colors.clear;
    this.main.applyOptions(this.footprintCanvasActive
      ? { upColor: clear, downColor: clear, borderUpColor: clear, borderDownColor: clear, wickUpColor: clear, wickDownColor: clear }
      : { upColor: colors.up, downColor: colors.down, borderUpColor: colors.borderUp, borderDownColor: colors.borderDown, wickUpColor: colors.wickUp, wickDownColor: colors.wickDown });
  }

  /** Toggle full canvas takeover for Footprint via a single O(1) `applyOptions` call (zero `main.setData()` rebuilds). */
  setFootprintCanvasMode(active: boolean): void {
    const next = this.type === "footprint" && active;
    if (next === this.footprintCanvasActive) return;
    this.footprintCanvasActive = next;
    this.applyMainFootprintVisibility();
    if (this.barColorSources.size) this.withMovingWindow(() => { this.main.setData(this.allPoints()); });
    this.syncMainPriceLineColor();
    this.overlays.updateMainLabels();
  }

  /** Keep the main horizontal last-price line visible when the main candlestick bodies are hidden by Footprint canvas mode. */
  private syncMainPriceLineColor(): void {
    const idx = this.applied - 1;
    let next = "";
    if (this.type === "footprint" && this.footprintCanvasActive && idx >= this.firstRow) {
      next = this.bars.close[idx] >= this.bars.open[idx] ? this.options.colors.up : this.options.colors.down;
    }
    if (next !== this.mainPriceLineColor) {
      this.mainPriceLineColor = next;
      this.main.applyOptions({ priceLineColor: next });
    }
  }

  barSpacing(): number { return this.nav.barSpacing(); }
  hasUserInteracted(): boolean { return this.nav.hasUserInteracted(); }
  viewportWidth(): number { return this.nav.viewportWidth(); }
  isAwayFromLatest(): boolean { return this.nav.isAwayFromLatest(); }
  anchorToLatest(spacing?: number, interactive?: boolean): void { this.nav.anchorToLatest(spacing, interactive); }
  ensureMinBarSpacing(minSpacing: number): void { this.nav.ensureMinBarSpacing(minSpacing); }
  restoreNormalBarSpacing(): void { this.nav.restoreNormalBarSpacing(); }

  setFormat(format: PriceFormat): void {
    this.options = { ...this.options, format };
    this.main.applyOptions({ priceFormat: seriesFormat(format) });
  }

  /** Pine `barcolor`: per-indicator colour provider so disposing one indicator never wipes another's bar colours. */
  setBarColors(owner: object, color: ((index: number) => string | null) | null): void {
    if (color === null) {
      if (!this.barColorSources.delete(owner)) return;
    } else {
      this.barColorSources.set(owner, color);
    }
    this.withMovingWindow(() => { this.main.setData(this.allPoints()); });
  }

  /** Bars from `start` drawn again (their colours changed). */
  repaintBars(start: number): void {
    const last = this.applied - 1;
    for (let index = Math.max(this.firstRow, start); index < this.applied; index++) {
      this.main.update(this.point(index), index < last);
    }
  }

  barCount(): number { return this.applied; }

  /** The document's panes, the price pane first: kept even while empty so indexes stay put; a collapsed pane keeps a sliver. */
  layoutPanes(panes: readonly { id: string; height: number; collapsed: boolean }[]): void {
    this.nav.resetPriceWheelCache();
    this.paneIds = panes.map(pane => pane.id);
    while (this.chart.panes().length < panes.length) {
      // A new pane's scales start from the chart's options, where the main scale's mode, inversion and fit also went:
      // TradingView changes those on the main pane only.
      const index = this.chart.addPane(true).paneIndex();
      for (const side of ["left", "right"]) {
        this.chart.priceScale(side, index).applyOptions({
          mode: PriceScaleMode.Normal, invertScale: false, autoScale: true, scaleMargins: SUBPANE_SCALE_MARGINS,
        });
      }
    }
    const price = this.main.getPane();
    // swapPanes accepts newly allocated panes before their first paint.
    if (price.paneIndex() !== this.pricePane) this.chart.swapPanes(price.paneIndex(), this.pricePane);
    while (this.chart.panes().length > panes.length) this.chart.removePane(this.chart.panes().length - 1);
    this.chart.panes().forEach((pane, index) => {
      pane.setPreserveEmptyPane(true);
      pane.setStretchFactor(panes[index].collapsed ? 0.05 : panes[index].height);
      if (index !== this.pricePane) {
        for (const side of ["left", "right"]) {
          this.chart.priceScale(side, index).applyOptions({
            mode: PriceScaleMode.Normal, invertScale: false, autoScale: true, scaleMargins: SUBPANE_SCALE_MARGINS,
          });
        }
      }
    });
    this.schedule(this.observePanes);
  }

  /** A logical position's time: the bar's own inside the window, the time map's past it (null past the calendar). */
  timeAtLogical(logical: number): number | null {
    return logical >= 0 && logical < this.bars.time.length ? this.bars.time[logical] : this.timeMap.toTime(logical);
  }

  /** A freehand stroke sample as a document point: interpolates the exact fractional logical position using LWC's
      edge mapping (`from - 0.5` to `to + 0.5`) so strokes stay directly under the pointer even when tightly zoomed.
      Brick charts address points by display key instead of continuous bar intervals, so they land on whole bricks. */
  freehandPoint(pane: number, x: number, y: number): Point | null {
    const layer = this.layer(pane);
    if (!layer) return null;
    if (BRICK_CHART_TYPES.has(this.type)) return layer.fromPixel(x, y);
    const time = this.chart.timeScale(), range = time.getVisibleLogicalRange(), width = time.width();
    const price = layer.series.coordinateToPrice(y);
    if (!range || width <= 0 || price === null) return null;
    const logical = (range.from - 0.5) + (x / width) * (range.to - range.from + 1);
    const instant = this.timeMap.toTimeClamped(logical);
    return instant === null ? null : { time: Math.round(instant), price };
  }

  get font(): string { return this.options.colors.font; }
  get colors(): ChartColors { return this.options.colors; }

  // ── drawings, coordinates & overlays ──────────────────────────────────

  attachDrawingLayers(): void { this.overlays.attachDrawingLayers(); }
  layer(pane: number): DrawingLayer | null { return this.overlays.layer(pane); }
  layers(): DrawingLayer[] { return this.overlays.layers(); }
  redrawDrawingLayers(): void { this.overlays.redrawDrawingLayers(); }

  /** The price at a height in the price pane. */
  priceAt(y: number): number | null { return this.main.coordinateToPrice(y); }
  /** The right price scale's width (the "+" sits just inside it). */
  axisWidth(): number { return this.chart.priceScale(this.side).width(); }
  /** Whether a client x is on the main price scale (its right-click menu). */
  onPriceScale(clientX: number): boolean {
    const rect = this.element.getBoundingClientRect(), width = this.axisWidth();
    return this.side === "right" ? clientX >= rect.right - width : clientX <= rect.left + width;
  }
  /** The time of the bar under a pane x (replay picks its start this way). */
  timeAtX(x: number): number | null {
    const logical = this.chart.timeScale().coordinateToLogical(x);
    return logical === null ? null : this.timeAtLogical(Math.round(logical));
  }

  /** Resolve the bar timestamp (ms) at a client point in any chart pane plot area or the bottom time scale.
      Returns null on price scales, pane separators, outside the chart bounds, or when no bars are loaded. */
  timeAtClient(clientX: number, clientY: number): number | null {
    if (this.bars.time.length === 0) return null;
    const hit = this.paneAt(clientX, clientY);
    if (hit) return this.timeAtX(hit.x);
    const timeScale = this.chart.timeScale();
    const plotWidth = timeScale.width();
    const timeHeight = timeScale.height();
    if (plotWidth <= 0 || timeHeight <= 0) return null;
    const rect = this.element.getBoundingClientRect();
    const leftWidth = this.chart.priceScale("left").width();
    const x = clientX - rect.left - leftWidth;
    if (x < 0 || x > plotWidth) return null;
    if (clientY < rect.bottom - timeHeight || clientY > rect.bottom) return null;
    return this.timeAtX(x);
  }

  /** Whether a client point sits on a draggable alert price line in the price pane. */
  hasAlertLineAt(clientX: number, clientY: number): boolean {
    const hit = this.paneAt(clientX, clientY);
    return Boolean(hit && hit.pane === this.pricePane && this.overlays.alertLineNear(hit.y, ALERT_GRAB) !== null);
  }

  paneAt(clientX: number, clientY: number): PaneHit | null {
    const panes = this.chart.panes();
    for (let index = 0; index < panes.length; index++) {
      const hit = this.local(index, clientX, clientY);
      if (hit.y >= 0 && hit.y <= panes[index].getHeight() && hit.x >= 0 && hit.x <= this.chart.timeScale().width()) return hit;
    }
    return null;
  }

  local(pane: number, clientX: number, clientY: number): PaneHit {
    const rect = this.chart.panes()[pane].getHTMLElement()!.getBoundingClientRect();
    return { pane, paneId: this.paneIds[pane], x: clientX - rect.left - this.chart.priceScale("left").width(), y: clientY - rect.top };
  }

  private readonly observePanes = () => {
    this.paneLayout.set(new Map(this.chart.panes().flatMap((pane, index) => {
      const element = pane.getHTMLElement();
      return element ? [[this.paneIds[index], element] as const] : [];
    })));
  };

  setMagnet(on: boolean): void {
    this.chart.applyOptions({ crosshair: { mode: on ? CrosshairMode.MagnetOHLC : CrosshairMode.Normal } });
  }
  setNonNegativePrice(flag: boolean): void { this.priceScale.setNonNegativePrice(flag); }
  setScale(change: { mode?: ScaleMode; auto?: boolean; invert?: boolean; side?: ScaleSide }): void {
    this.nav.resetPriceWheelCache();
    this.priceScale.setScale(change);
    this.overlays.notifyPaint();
  }
  indicatorScale(): string { return this.priceScale.indicatorScale(); }
  measure(series: ISeriesApi<SeriesType, number>): void { this.priceScale.measure(series); }

  /** Every series leaves the chart through here: the labels, drawing layers, and the measured scale know their series. */
  removeSeries(series: ISeriesApi<SeriesType, number>): void {
    this.overlays.forgetSeries(series);
    this.priceScale.forgetSeries(series);
    this.withMovingWindow(() => { this.chart.removeSeries(series); });
  }

  autoScale(): boolean { return this.priceScale.autoScale(); }
  onAutoScaleChange(listener: (auto: boolean) => void): () => void {
    this.autoScaleListeners.add(listener);
    return () => this.autoScaleListeners.delete(listener);
  }
  resetView(interactive?: boolean): void { this.nav.resetPriceWheelCache(); this.nav.resetView(interactive); }
  onCrosshair(listener: (at: CrosshairAt | null) => void): () => void { return this.nav.onCrosshair(listener); }
  onReadout(listener: (index: number | null) => void): () => void { return this.nav.onReadout(listener); }
  onVisibleRange(listener: (range: LogicalRange | null, interactive: boolean) => void): () => void { return this.nav.onVisibleRange(listener); }
  onLeftEdgeDemand(listener: (range: LogicalRange) => void): () => void { return this.nav.onLeftEdgeDemand(listener); }
  markLeftEdgeBackfill(): void { this.nav.markLeftEdgeBackfill(); }
  clearLeftEdgeReveal(): void { this.nav.clearLeftEdgeReveal(); }
  showCrosshairAt(time: number | null, options?: CrosshairShowOptions): void { this.nav.showCrosshairAt(time, options); }
  visibleRange(): LogicalRange | null { return this.nav.visibleRange(); }
  visibleBars(): { from: number; to: number; following: boolean; rightMargin: number } | null { return this.nav.visibleBars(); }
  barTimes(): readonly number[] { return this.bars.time; }
  showTimes(from: number, to: number): void { this.nav.showTimes(from, to); }
  syncDateRange(from: number, to: number): void { this.nav.syncDateRange(from, to); }
  centerOn(time: number, interactive = true): boolean { return this.nav.centerOn(time, interactive); }
  syncCenterOn(time: number): boolean { return this.nav.syncCenterOn(time); }
  /** Chart settings › Wheel zoom sensitivity: how fast the wheel zooms (1.0 is the standard speed). */
  setWheelZoom(value: number): void { this.nav.setWheelZoom(value); }
  setAlertLines(lines: AlertLine[]): void { this.overlays.setAlertLines(lines); this.alertDrag.linesChanged(); }
  /** Whether the pointer may drag alert lines: off while a drawing tool is armed and owns the pointer. */
  setAlertEditing(enabled: boolean): void { this.alertDrag.setEditing(enabled); }
  /** Whether this view's alert-drag controller currently owns the chart cursor. */
  alertLineOwnsCursor(): boolean { return this.alertDrag.ownsCursor(); }
  /** Where each alert line is in the price pane (its y), for the settings button beside its price label. */
  alertLinePositions(): { key: string; alertId: string; y: number | null }[] { return this.overlays.alertLinePositions(); }
  /** Subscribe to main-pane paint/scale/resize events that can move alert line buttons. */
  onAlertLayout(listener: () => void): () => void { return this.overlays.onPaint(listener); }
  setAlertLook(look: AlertLook): void { this.overlays.setAlertLook(look); }
  setLastPrice(label: boolean, line: boolean): void { this.overlays.setLastPrice(label, line); }
  setWatermark(text: string | null): void { this.overlays.setWatermark(text); }
  setCountdown(closeTime: number | null, subMinute = false): void { this.overlays.setCountdown(closeTime, subMinute); }
  screenshot(): HTMLCanvasElement { return this.chart.takeScreenshot(true); }

  /** Run a task on the next frame, once however often it is asked for. */
  schedule(task: () => void): void {
    this.frameTasks.add(task);
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      const tasks = [...this.frameTasks];
      this.frameTasks.clear();
      for (const run of tasks) run();
    });
  }
}
