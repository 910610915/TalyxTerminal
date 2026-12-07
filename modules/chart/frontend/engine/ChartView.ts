/* One chart on Lightweight Charts. This folder is the only code that touches the engine.
   - Times are real UTC seconds everywhere; the display zone lives in the horizontal scale.
   - The view reads the bars it is given in place: appends and the forming bar are applied at most once per frame.
   - The engine's visible series hold only a window of the bars around the view (from `firstRow`); the bars before it
     stay on the time scale as whitespace, so logical indexes are bar indexes everywhere. Lightweight Charts walks every
     row of a series on each paint after a data change, so 8 live charts of 10,000 bars would cost ~100 ms a tick.
   - Following the newest bar and wheel zoom anchored on it are done here (the engine anchors zoom at the cursor and stops
     following once the right end is whitespace, engine spike pitfalls 5 and 6). */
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
import {
  ChartScaleController,
  FOOTPRINT_SCALE_MARGINS,
  MAIN_SCALE_MARGINS,
  SUBPANE_SCALE_MARGINS,
  WINDOW_MARGIN,
  buildChartOptions,
  buildRestyleOptions,
  computeFutureWhitespaceTimes,
  footprintInitialSpacing,
  measureTimeLabelHalfWidth,
  type ChartViewOptions,
  type ScaleMode,
  type ScaleSide,
} from "./chartViewScale";
import { ChartOverlayManager, type AlertLook } from "./chartViewOverlays";
import { ChartNavigationController, observeSize, unobserveSize, type CrosshairAt } from "./chartViewNavigation";

export {
  FOOTPRINT_DEFAULT_SPACING,
  FOOTPRINT_MIN_INITIAL_SPACING,
  MEASURED_SCALE,
  clampNonNegativeScaleMargins,
  computeAnchoredRange,
  computeWheelRange,
  footprintInitialSpacing,
  shouldRestoreNormalBarSpacing,
  type ChartViewOptions,
  type ScaleMode,
  type ScaleSide,
  type WheelRangeState,
  type WheelZoomInput,
} from "./chartViewScale";
export type { AlertLook } from "./chartViewOverlays";
export type { CrosshairAt } from "./chartViewNavigation";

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
  private readonly windowListeners = new Set<() => void>();
  private frame = 0;
  private futureFrom = Number.NaN;
  private readonly frameTasks = new Set<() => void>();
  private footprintCanvasActive = false;
  private mainPriceLineColor = "";
  private paneIds: string[] = ["price"];
  get pricePane(): number { return this.paneIds.indexOf("price"); }
  private readonly paneLayout: PaneLayout;
  private readonly priceScale: ChartScaleController;
  private readonly overlays: ChartOverlayManager;
  private readonly nav: ChartNavigationController;
  /** Every label on the price scales; the main series' labels are its last price with the countdown, and the alert lines. */
  readonly labels: PriceLabels;
  /** The side of the price scale the main series and the price pane's indicators are on. */
  get side(): ScaleSide { return this.priceScale.side; }
  set side(value: ScaleSide) { this.priceScale.side = value; }
  /** Value of one price unit for position readouts, when the instrument says it. */
  pointValue: number | null = null;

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
    const half = measureTimeLabelHalfWidth(colors);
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
    this.setBars(bars, options.box);
    this.attachDrawingLayers();
  }

  private overlayHost() {
    return {
      chart: this.chart, scale: this.scale, getMain: () => this.main, getPricePane: () => this.pricePane,
      getWhitespace: () => this.whitespace, getColors: () => this.options.colors, getBars: () => this.bars,
      getTimeMap: () => this.timeMap, getType: () => this.type, isFootprintCanvasActive: () => this.footprintCanvasActive,
      getSide: () => this.side, getPointValue: () => this.pointValue,
    };
  }

  private navigationHost(element: HTMLElement) {
    return {
      element, chart: this.chart, getMain: () => this.main, getBars: () => this.bars,
      getTimeMap: () => this.timeMap, getType: () => this.type, getBox: () => this.options.box,
      getApplied: () => this.applied, setAutoScale: () => this.setScale({ auto: true }),
    };
  }

  dispose(): void {
    this.nav.dispose();
    this.paneLayout.dispose();
    cancelAnimationFrame(this.frame);
    this.priceScale.dispose();
    unobserveSize(this.element, this);
    this.chart.timeScale().unsubscribeVisibleLogicalRangeChange(this.followWindow);
    this.chart.remove();
  }

  // ── data ──────────────────────────────────────────────────────────────

  /** A whole new window of bars (open, replace, scrolled back) and their box. The view keeps its place in time. */
  setBars(bars: Bars, box: number | null): void {
    this.nav.resetPendingWheel();
    const keep = this.nav.keptWindow();
    // An empty window (another series loading) has no place of its own: the next one opens at the newest bar.
    const placing = this.nav.beginPlacing(bars.time.length ? keep : null);
    this.bars = bars;
    this.options = { ...this.options, box };
    this.timeMap = new TimeMap(bars, this.future);
    const last = bars.time.length - 1;
    const from = !keep ? last - 200 : keep.following || keep.from === null ? last - keep.right - keep.width : this.timeMap.toLogical(keep.from) ?? 0;
    this.firstRow = Math.max(0, Math.floor(from - Math.max(WINDOW_MARGIN, keep?.width ?? 0) * 2));
    this.applied = bars.time.length;
    this.main.setData(this.allPoints());
    this.syncMainPriceLineColor();
    if (isBaseline(this.type) && bars.time.length) this.main.applyOptions({ baseValue: { type: "price", price: baselineValue(bars) } });
    this.futureFrom = Number.NaN;
    this.extendFuture();
    // The first bars of a window open at the newest bar; later windows keep the user's place in time. Not animated: a
    // window that comes during the animation would take its passing place for the user's.
    if (keep) this.nav.restoreWindow(keep);
    else if (bars.time.length) this.anchorToLatest(this.type === "footprint" ? footprintInitialSpacing(this.viewportWidth()) : undefined);
    this.nav.finishPlacing(placing);
  }

  /** The bars object grew or its last bar changed in place; drawn on the next frame. */
  barsChanged(): void { this.schedule(this.flushBars); }

  /** What follows the loaded bars (Market's bar times, or a fixed step). */
  setFuture(future: FutureBars): void {
    this.future = future;
    this.timeMap = new TimeMap(this.bars, future);
    this.futureFrom = Number.NaN;
    this.extendFuture();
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
    if (!range || this.applied === 0) return;
    const margin = Math.max(WINDOW_MARGIN, range.to - range.from), ahead = range.from - this.firstRow;
    if ((ahead >= margin || this.firstRow === 0) && ahead <= 4 * margin) return;
    this.schedule(this.moveWindow);
  };

  private readonly moveWindow = () => {
    const range = this.chart.timeScale().getVisibleLogicalRange();
    if (!range) return;
    const first = Math.max(0, Math.floor(range.from - 2 * Math.max(WINDOW_MARGIN, range.to - range.from)));
    if (first === this.firstRow) return;
    // Every time stays on the scale throughout (else the view would slide): the whitespace grows before the series give
    // up their first rows, and shrinks after they took them.
    const grow = first > this.firstRow;
    this.firstRow = first;
    const whitespace = () => { this.futureFrom = Number.NaN; this.extendFuture(); };
    if (grow) whitespace();
    this.main.setData(this.allPoints());
    for (const listener of this.windowListeners) listener();
    if (!grow) whitespace();
  };

  /** The series window moved: series that follow the bars set their data again from `firstRow`. */
  onWindow(listener: () => void): () => void {
    this.windowListeners.add(listener);
    return () => this.windowListeners.delete(listener);
  }

  private readonly flushBars = () => {
    const bars = this.bars, count = bars.time.length;
    if (count === 0) return;
    // More than the forming bar and the next: the rest of a window sent in pieces (a replace of its first rows, then
    // appends), or bars missed while the source was away. Set as one window, which keeps the place the replace asked for.
    if (count - this.applied > 1) {
      this.setBars(bars, this.options.box);
      for (const listener of this.windowListeners) listener();
      return;
    }
    const following = this.nav.isFollowing();
    const before = this.applied;
    for (let index = Math.max(this.firstRow, this.applied - 1); index < count; index++) this.main.update(this.point(index));
    this.applied = count;
    this.syncMainPriceLineColor();
    if (count > before) {
      this.extendFuture();
      if (following) this.nav.shift(count - before);
    }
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
  resize(width: number, height: number): void { this.nav.resize(width, height); }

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
      this.futureFrom = Number.NaN;
      this.extendFuture();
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
    this.removeSeries(this.main);
    this.main = createMainSeries(this.chart, type, this.options.colors, format, this.side);
    this.mainPriceLineColor = "";
    if (this.pricePane !== 0) this.main.moveToPane(this.pricePane);
    this.main.applyOptions({ priceLineVisible: this.overlays.isLastPriceLineVisible(), autoscaleInfoProvider: this.priceScale.mainAutoscale });
    this.overlays.reattachMainLabels();
    this.main.setData(this.allPoints());
    this.syncMainPriceLineColor();
    if (keep) this.nav.restoreWindow(keep);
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
    if (this.barColorSources.size) this.main.setData(this.allPoints());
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
    this.main.setData(this.allPoints());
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

  get font(): string { return this.options.colors.font; }
  get colors(): ChartColors { return this.options.colors; }

  // ── drawings, coordinates & overlays ──────────────────────────────────

  attachDrawingLayers(): void { this.overlays.attachDrawingLayers(); }
  layer(pane: number): DrawingLayer | null { return this.overlays.layer(pane); }
  layers(): DrawingLayer[] { return this.overlays.layers(); }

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
  setScale(change: { mode?: ScaleMode; auto?: boolean; invert?: boolean; side?: ScaleSide }): void { this.priceScale.setScale(change); }
  indicatorScale(): string { return this.priceScale.indicatorScale(); }
  measure(series: ISeriesApi<SeriesType, number>): void { this.priceScale.measure(series); }

  /** Every series leaves the chart through here: the labels, drawing layers, and the measured scale know their series. */
  removeSeries(series: ISeriesApi<SeriesType, number>): void {
    this.overlays.forgetSeries(series);
    this.priceScale.forgetSeries(series);
    this.chart.removeSeries(series);
  }

  autoScale(): boolean { return this.priceScale.autoScale(); }
  resetView(interactive?: boolean): void { this.nav.resetView(interactive); }
  onCrosshair(listener: (at: CrosshairAt | null) => void): () => void { return this.nav.onCrosshair(listener); }
  onReadout(listener: (index: number | null) => void): () => void { return this.nav.onReadout(listener); }
  onVisibleRange(listener: (range: LogicalRange | null, interactive: boolean) => void): () => void { return this.nav.onVisibleRange(listener); }
  showCrosshairAt(time: number | null): void { this.nav.showCrosshairAt(time); }
  visibleRange(): LogicalRange | null { return this.nav.visibleRange(); }
  visibleBars(): { from: number; to: number; following: boolean; rightMargin: number } | null { return this.nav.visibleBars(); }
  showTimes(from: number, to: number): void { this.nav.showTimes(from, to); }
  syncDateRange(from: number, to: number): void { this.nav.syncDateRange(from, to); }
  centerOn(time: number): void { this.nav.centerOn(time); }
  syncCenterOn(time: number): void { this.nav.syncCenterOn(time); }
  setAlertLines(prices: number[]): void { this.overlays.setAlertLines(prices); }
  setAlertLook(look: AlertLook): void { this.overlays.setAlertLook(look); }
  setLastPrice(label: boolean, line: boolean): void { this.overlays.setLastPrice(label, line); }
  setWatermark(text: string | null): void { this.overlays.setWatermark(text); }
  setCountdown(closeTime: number | null): void { this.overlays.setCountdown(closeTime); }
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
