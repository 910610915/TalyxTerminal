/* Viewport navigation, wheel zoom accumulation, ResizeObserver coordination, crosshair & range events for ChartView. */
import { PriceScaleMode, type IChartApiBase, type LogicalRange, type MouseEventParams } from "lightweight-charts";
import type { Bars } from "./bars";
import { upperBound, type TimeMap } from "./timeMap";
import type { ChartType, MainSeries } from "./mainSeries";
import {
  DEFAULT_BAR_SPACING,
  DEFAULT_WHEEL_ZOOM,
  DEF_LOG_FORMULA,
  FOOTPRINT_MIN_INITIAL_SPACING,
  RIGHT_MARGIN,
  clampWheelZoom,
  computeAnchoredRange,
  computeScaledLogRange,
  computeScaledPriceRange,
  computeWheelRange,
  footprintInitialSpacing,
  fromLogPrice,
  isLeftEdgeWheelDemand,
  logFormulaForPriceRange,
  priceWheelSpanFactor,
  shouldRestoreNormalBarSpacing,
  toLogPrice,
  type LogFormula,
  type ScaleSide,
  type TimeWindow,
  type WheelRangeState,
} from "./chartViewScale";

/** Reserve screen space for the first and last fill labels without shifting any bar timestamps. */
export function researchRange(first: number, last: number, width: number) {
  // The indicator readout also occupies the lower left of the price pane.
  const left = Math.min(80, width * 0.12), right = Math.min(26, width * 0.08);
  const barsPerPixel = (last - first + 1) / Math.max(1, width - left - right);
  return { from: first - left * barsPerPixel, to: last + right * barsPerPixel };
}

/** Compute a logical range centered on `at` that preserves `range`'s width while clamping left of bar 0 and preventing
    short histories (e.g. switching 1m -> 1w) from pushing dozens of empty future bars onto the right edge. */
export function centeredRange(
  at: number,
  range: { from: number; to: number },
  barCount?: number,
): { from: number; to: number } {
  const width = Math.max(0, range.to - range.from);
  const half = width / 2;
  let from = at - half;
  if (from < 0) from = 0;
  let to = from + width;
  if (barCount !== undefined && barCount > 0) {
    const last = barCount - 1;
    const maxMargin = Math.min(RIGHT_MARGIN, Math.max(1, Math.floor(barCount * 0.15)));
    const maxRight = last + maxMargin;
    if (to > maxRight) {
      to = Math.max(maxRight, 1);
      from = Math.max(0, to - width);
      if (from === 0) to = Math.max(maxRight, 1);
    }
  }
  return { from, to };
}

export interface CrosshairAt {
  index: number | null;
  time: number | null;
  x: number;
  y: number;
  paneIndex: number;
  fromPointer: boolean;
}

export interface CrosshairShowOptions {
  /** Explicit price level to project the horizontal line to, or null when no comparable price exists. */
  price?: number | null;
  /** When true, hide the horizontal line and price label unless `price` falls inside the price pane. */
  hideHorzWithoutPrice?: boolean;
}

export interface ResizableChart {
  resize(width: number, height: number): void;
}

/** One observer sizes every chart, on the next frame: resizing a canvas inside the observer's callback (the engine's
    own autoSize) changes layout under it and the browser reports a resize loop. */
const sizing = new Map<Element, ResizableChart>();
let sizes = new Map<ResizableChart, { width: number; height: number }>();
let sizeFrame = 0;
let resizer: ResizeObserver | null = null;

export function observeSize(element: Element, view: ResizableChart): void {
  resizer ??= new ResizeObserver(entries => {
    for (const entry of entries) {
      const owner = sizing.get(entry.target);
      if (owner) sizes.set(owner, entry.contentRect);
    }
    if (sizeFrame) return;
    sizeFrame = requestAnimationFrame(() => {
      sizeFrame = 0;
      const due = sizes;
      sizes = new Map();
      for (const [owner, size] of due) owner.resize(Math.floor(size.width), Math.floor(size.height));
    });
  });
  sizing.set(element, view);
  resizer.observe(element);
}

export function unobserveSize(element: Element, view: ResizableChart): void {
  sizing.delete(element);
  sizes.delete(view);
  resizer?.unobserve(element);
}

export interface NavigationHost {
  element: HTMLElement;
  chart: IChartApiBase<number>;
  getMain(): MainSeries;
  getBars(): Bars;
  getTimeMap(): TimeMap;
  getType(): ChartType;
  getBox(): number | null;
  getApplied(): number;
  getPricePaneHeight(): number;
  setAutoScale(): void;
  onPriceScaleWheel?(paneIndex: number, side: ScaleSide): void;
}

export interface PlacingToken {
  keep: TimeWindow | null;
  frame: number;
  interactive: boolean;
}

export class ChartNavigationController {
  private readonly crosshairListeners = new Set<(at: CrosshairAt | null) => void>();
  private readonly readoutListeners = new Set<(index: number | null) => void>();
  private readonly rangeListeners = new Set<(range: LogicalRange | null, interactive: boolean) => void>();
  private readonly leftEdgeDemandListeners = new Set<(range: LogicalRange) => void>();
  /** A new window is being put on the scale. Lightweight Charts moves the scale at its next paint, so until then the
      ranges it reports are old indexes over the new bars: they are not the user's and are not passed on, and a window
      that comes meanwhile takes the place asked for (`keep`, or the newest bar), not the one shown. */
  private placing: PlacingToken | null = null;
  /** Async suppression for programmatic range changes (multi-chart sync, resize, shift, restore) so deferred rAF
      callbacks from Lightweight Charts never echo back to other charts. */
  private syncSuppressed = false;
  private syncSuppressFrame = 0;
  /** Synchronous mute while mutating whitespace/main before restoring the target logical range. */
  private rangeEventsMuted = false;
  private userDriven = false;
  /** True while the user actively holds primary pointer/touch on the chart canvas so live 1s shifts never kill drag intent. */
  private pointerDragging = false;
  private dragStartX = 0;
  private dragLeftEdgeTriggered = false;
  /** Set when the user actively demands older data while clamped at the left edge; consumed on the next prepending replace. */
  private pendingLeftEdgeReveal = false;
  /** True when the current viewport was clamped narrow only because a tiny initial/filling page had fewer bars than
      fit on screen; until the user zooms/pans, a subsequent full replace re-anchors at normal spacing instead of
      locking the chart to a 2-candle zoom. */
  private anchoredShort = false;
  /** Pre-clamp barSpacing saved when a tiny/partial page stretches barSpacing across the viewport, restored on full replace. */
  private preShortSpacing: number | null = null;
  /** Target range/spacing accumulated from wheel events in the current animation frame before LWC paints. */
  private pendingWheelRange: WheelRangeState | null = null;
  private wheelFrame = 0;
  /** Target logical range queued by a programmatic navigation call before LWC's deferred paint applies it. */
  private pendingLogicalRange: { from: number; to: number } | null = null;
  private pendingRangeFrame = 0;
  private preFootprintSpacing: number | null = null;
  /** Wheel zoom sensitivity against standard speed (`wheelZoomSensitivity`, default 1.0). */
  private wheelZoom = DEFAULT_WHEEL_ZOOM;
  /** Per-(pane, side) cached log-space range & formula across consecutive price-axis wheel ticks so LWC 5.3.0
      `minMove` rounding and frozen `_logFormula` never cause jumps or stalls. */
  private readonly logScaleCache = new Map<string, { formula: LogFormula; logRange: { from: number; to: number } }>();
  /** True while synced crosshair temporarily hides the horizontal line & price label (non-comparable or off-screen price). */
  private horzLineSuppressed = false;

  constructor(private readonly host: NavigationHost) {
    const { chart, element } = host;
    chart.subscribeCrosshairMove(this.crosshair);
    chart.timeScale().subscribeVisibleLogicalRangeChange(this.range);
    element.addEventListener("wheel", this.wheel, { capture: true, passive: false });
    element.addEventListener("pointerenter", this.onPointerEnter, { capture: true, passive: true });
    element.addEventListener("pointerdown", this.onPointerDown, { capture: true, passive: true });
    element.addEventListener("touchstart", this.onTouchStart, { capture: true, passive: true });
    element.addEventListener("dblclick", this.onPointerInteraction, { capture: true, passive: true });
    const dragTarget: EventTarget = typeof window !== "undefined" ? window : element;
    dragTarget.addEventListener("pointermove", this.onWindowPointerMove as EventListener, { passive: true });
    dragTarget.addEventListener("pointerup", this.onWindowPointerEnd as EventListener, { passive: true });
    dragTarget.addEventListener("pointercancel", this.onWindowPointerEnd as EventListener, { passive: true });
    dragTarget.addEventListener("touchmove", this.onWindowTouchMove as EventListener, { passive: true });
    dragTarget.addEventListener("touchend", this.onWindowPointerEnd as EventListener, { passive: true });
    dragTarget.addEventListener("touchcancel", this.onWindowPointerEnd as EventListener, { passive: true });
  }

  dispose(): void {
    this.resetPendingWheel();
    this.clearPendingLogicalRange();
    if (this.placing) cancelAnimationFrame(this.placing.frame);
    if (this.syncSuppressFrame) cancelAnimationFrame(this.syncSuppressFrame);
    const { chart, element } = this.host;
    element.removeEventListener("wheel", this.wheel, { capture: true });
    element.removeEventListener("pointerenter", this.onPointerEnter, { capture: true });
    element.removeEventListener("pointerdown", this.onPointerDown, { capture: true });
    element.removeEventListener("touchstart", this.onTouchStart, { capture: true });
    element.removeEventListener("dblclick", this.onPointerInteraction, { capture: true });
    const dragTarget: EventTarget = typeof window !== "undefined" ? window : element;
    dragTarget.removeEventListener("pointermove", this.onWindowPointerMove as EventListener);
    dragTarget.removeEventListener("pointerup", this.onWindowPointerEnd as EventListener);
    dragTarget.removeEventListener("pointercancel", this.onWindowPointerEnd as EventListener);
    dragTarget.removeEventListener("touchmove", this.onWindowTouchMove as EventListener);
    dragTarget.removeEventListener("touchend", this.onWindowPointerEnd as EventListener);
    dragTarget.removeEventListener("touchcancel", this.onWindowPointerEnd as EventListener);
    chart.unsubscribeCrosshairMove(this.crosshair);
    chart.timeScale().unsubscribeVisibleLogicalRangeChange(this.range);
  }

  private readonly onPointerEnter = () => {
    this.setHorzLineVisible(true);
  };

  private setHorzLineVisible(visible: boolean): void {
    const suppressed = !visible;
    if (suppressed === this.horzLineSuppressed) return;
    this.horzLineSuppressed = suppressed;
    this.host.chart.applyOptions({ crosshair: { horzLine: { visible, labelVisible: visible } } });
  }

  /** Chart settings › Wheel zoom sensitivity (0.1 to 3.0; 1 is the standard speed). */
  setWheelZoom(value: number | undefined): void { this.wheelZoom = clampWheelZoom(value); }

  resetPendingWheel(): void {
    this.pendingWheelRange = null;
    if (this.wheelFrame) {
      cancelAnimationFrame(this.wheelFrame);
      this.wheelFrame = 0;
    }
  }

  private clearPendingLogicalRange(): void {
    this.pendingLogicalRange = null;
    if (this.pendingRangeFrame) {
      cancelAnimationFrame(this.pendingRangeFrame);
      this.pendingRangeFrame = 0;
    }
  }

  private applyLogicalRange(range: { from: number; to: number }): void {
    this.pendingLogicalRange = { from: range.from, to: range.to };
    this.host.chart.timeScale().setVisibleLogicalRange(range);
    if (this.pendingLogicalRange !== null) {
      if (this.pendingRangeFrame) cancelAnimationFrame(this.pendingRangeFrame);
      this.pendingRangeFrame = requestAnimationFrame(() => {
        this.pendingRangeFrame = 0;
        this.pendingLogicalRange = null;
      });
    }
  }

  /** Clear cached log-space price ranges whenever autoScale, mode, side, or bars change. */
  resetPriceWheelCache(): void {
    this.logScaleCache.clear();
  }

  beginPlacing(keep: TimeWindow | null): PlacingToken {
    if (this.placing) cancelAnimationFrame(this.placing.frame);
    const placing: PlacingToken = { keep, frame: 0, interactive: false };
    this.placing = placing;
    return placing;
  }

  finishPlacing(placing: PlacingToken): void {
    // Lightweight Charts asked for its paint during setBars, so this frame comes after it.
    placing.frame = requestAnimationFrame(() => {
      const interactive = placing.interactive;
      this.placing = null;
      this.clearPendingLogicalRange();
      const range = this.host.chart.timeScale().getVisibleLogicalRange();
      for (const listener of this.rangeListeners) listener(range, interactive);
    });
  }

  fitSnapshot(hasFills = false): void {
    this.resetPendingWheel();
    this.clearPendingLogicalRange();
    const count = this.host.getBars().time.length;
    if (count === 0) return;
    const scale = this.host.chart.timeScale();
    scale.applyOptions({ minBarSpacing: Math.min(0.05, Math.max(1, this.host.element.clientWidth / 2) / count) });
    if (!hasFills) { scale.fitContent(); return; }
    scale.applyOptions({ fixLeftEdge: false, fixRightEdge: false });
    scale.setVisibleLogicalRange(researchRange(0, count - 1, this.viewportWidth()));
  }

  isFollowing(): boolean {
    const range = this.pendingWheelRange ?? this.pendingLogicalRange ?? this.host.chart.timeScale().getVisibleLogicalRange();
    return range !== null && range.to >= this.host.getApplied() - 1;
  }

  isAwayFromLatest(): boolean {
    const applied = this.host.getApplied();
    if (applied === 0) return false;
    const range = this.host.chart.timeScale().getVisibleLogicalRange();
    return range !== null && range.to < applied - 2;
  }

  setRangeEventsMuted(muted: boolean): void {
    this.rangeEventsMuted = muted;
  }

  logicalRangeForUpdate(): { from: number; to: number } | null {
    // While setBars() is placing a new window, LWC has not painted the queued ApplyRange yet:
    // reading getVisibleLogicalRange() would return stale pre-setBars indexes and clobber it.
    if (this.placing) return null;
    const base = this.pendingWheelRange ?? this.pendingLogicalRange ?? this.host.chart.timeScale().getVisibleLogicalRange();
    return base ? { from: base.from, to: base.to } : null;
  }

  restoreLogicalRange(base: { from: number; to: number }, delta = 0): void {
    const scale = this.host.chart.timeScale();
    if (delta === 0) {
      // If a wheel or programmatic ApplyRange is already queued for LWC's next paint, keep it intact without
      // clearing userDriven or cancelling kinetic scroll; otherwise only restore when LWC actually drifted.
      if (this.pendingWheelRange || this.pendingLogicalRange) return;
      const current = scale.getVisibleLogicalRange();
      if (current && Math.abs(current.from - base.from) < 1e-6 && Math.abs(current.to - base.to) < 1e-6) {
        return;
      }
    }
    const nextFrom = base.from + delta;
    const nextTo = base.to + delta;
    if (this.pendingWheelRange) {
      this.pendingWheelRange = {
        from: nextFrom,
        to: nextTo,
        spacing: this.pendingWheelRange.spacing,
      };
    }
    this.suppressRangeSync(this.pointerDragging);
    if (base.from < 0 && nextFrom >= 0) {
      scale.applyOptions({ fixLeftEdge: true });
    }
    if (this.pendingWheelRange) {
      scale.setVisibleLogicalRange({ from: nextFrom, to: nextTo });
    } else {
      this.applyLogicalRange({ from: nextFrom, to: nextTo });
    }
  }

  shift(bars: number): void {
    const base = this.logicalRangeForUpdate();
    if (!base) return;
    this.restoreLogicalRange(base, bars);
  }

  /** Resize called by the shared ResizeObserver; does not broadcast range changes to other charts. */
  resize(width: number, height: number): void {
    this.resetPendingWheel();
    this.clearPendingLogicalRange();
    this.suppressRangeSync();
    this.host.chart.resize(width, height);
  }

  private suppressRangeSync(preserveUserDrag = false): void {
    this.syncSuppressed = true;
    if (!preserveUserDrag) this.userDriven = false;
    if (this.syncSuppressFrame) cancelAnimationFrame(this.syncSuppressFrame);
    // Two rAFs cover both the engine's deferred paint and any fixLeftEdge clamp that follows it.
    this.syncSuppressFrame = requestAnimationFrame(() => {
      this.syncSuppressFrame = requestAnimationFrame(() => {
        this.syncSuppressFrame = 0;
        this.syncSuppressed = false;
      });
    });
  }

  private readonly onPointerInteraction = () => {
    this.resetPendingWheel();
    this.clearPendingLogicalRange();
    this.resetPriceWheelCache();
    this.markUserDriven();
  };

  private isInsidePlotArea(clientX: number, clientY: number): boolean {
    const timeScale = this.host.chart.timeScale();
    const width = timeScale.width();
    const rect = this.host.element.getBoundingClientRect();
    if (width <= 0 || rect.width <= 0 || rect.height <= 0) return false;
    const left = this.host.chart.priceScale("left").width();
    const localX = clientX - rect.left - left;
    if (localX < 0 || localX > width) return false;
    if (!Number.isFinite(clientY)) return true;
    const timeHeight = typeof timeScale.height === "function" ? timeScale.height() : 0;
    const localY = clientY - rect.top;
    const plotHeight = Math.max(0, rect.height - timeHeight);
    return localY >= 0 && localY <= plotHeight;
  }

  private readonly onPointerDown = (event: PointerEvent) => {
    if (event.button === 0 && this.isInsidePlotArea(event.clientX, event.clientY)) {
      this.pointerDragging = true;
      this.dragStartX = event.clientX;
      this.dragLeftEdgeTriggered = false;
    } else {
      this.pointerDragging = false;
      this.dragLeftEdgeTriggered = false;
    }
    this.onPointerInteraction();
  };

  private readonly onTouchStart = (event: TouchEvent) => {
    const touch = event.touches[0];
    if (touch && this.isInsidePlotArea(touch.clientX, touch.clientY)) {
      this.pointerDragging = true;
      this.dragStartX = touch.clientX;
      this.dragLeftEdgeTriggered = false;
    } else {
      this.pointerDragging = false;
      this.dragLeftEdgeTriggered = false;
    }
    this.onPointerInteraction();
  };

  private handleDragMove(clientX: number): void {
    if (!this.pointerDragging) return;
    // Active drag always remains user-driven even if a live 1s bar tick fired shift(1) mid-drag.
    this.markUserDriven();
    if (this.dragLeftEdgeTriggered) return;
    if (clientX - this.dragStartX < 12) return;
    const range = this.host.chart.timeScale().getVisibleLogicalRange();
    if (range && range.from <= 1) {
      this.dragLeftEdgeTriggered = true;
      this.emitLeftEdgeDemand(range);
    }
  }

  private readonly onWindowPointerMove = (event: PointerEvent) => {
    this.handleDragMove(event.clientX);
  };

  private readonly onWindowTouchMove = (event: TouchEvent) => {
    const touch = event.touches[0];
    if (touch) this.handleDragMove(touch.clientX);
  };

  private readonly onWindowPointerEnd = () => {
    this.pointerDragging = false;
    this.dragLeftEdgeTriggered = false;
  };

  private emitLeftEdgeDemand(range: LogicalRange): void {
    for (const listener of this.leftEdgeDemandListeners) listener(range);
  }

  markLeftEdgeBackfill(): void { this.pendingLeftEdgeReveal = true; }
  clearLeftEdgeReveal(): void { this.pendingLeftEdgeReveal = false; }
  consumeLeftEdgeReveal(): boolean {
    const had = this.pendingLeftEdgeReveal;
    this.pendingLeftEdgeReveal = false;
    return had;
  }

  private readonly markUserDriven = () => {
    this.userDriven = true;
    this.anchoredShort = false;
    this.preShortSpacing = null;
    if (this.syncSuppressFrame) {
      cancelAnimationFrame(this.syncSuppressFrame);
      this.syncSuppressFrame = 0;
    }
    this.syncSuppressed = false;
  };

  /** The place to keep across a change of the series: the one a window being placed asked for, else the view's. */
  keptWindow(): TimeWindow | null {
    if (this.anchoredShort && !this.userDriven) return null;
    return this.placing ? this.placing.keep : this.host.getApplied() > 0 ? this.timeWindow() : null;
  }

  private timeWindow(): TimeWindow | null {
    const range = this.host.chart.timeScale().getVisibleLogicalRange();
    if (!range) return null;
    const right = this.host.getApplied() - 1 - range.to;
    return { following: this.isFollowing(), right, width: range.to - range.from, from: this.host.getTimeMap().toTime(range.from) };
  }

  restoreWindow(keep: TimeWindow, overrideFrom?: number | null): void {
    this.resetPendingWheel();
    this.anchoredShort = false;
    this.preShortSpacing = null;
    const last = this.host.getBars().time.length - 1;
    const from = overrideFrom !== undefined && overrideFrom !== null
      ? overrideFrom
      : keep.following || keep.from === null
        ? last - keep.right - keep.width
        : this.host.getTimeMap().toLogical(keep.from);
    if (from === null) return;
    this.suppressRangeSync();
    this.applyLogicalRange({ from, to: from + keep.width });
  }

  barSpacing(): number { return this.host.chart.timeScale().options().barSpacing; }

  /** Bar spacing used when anchoring to latest bars (restores pre-short spacing if temporarily stretched on a tiny page). */
  anchorBaseSpacing(): number {
    return this.preShortSpacing ?? (this.host.chart.timeScale().options().barSpacing || DEFAULT_BAR_SPACING);
  }

  /** Apply a precomputed centered logical range during `ChartView.setBars` without recomputing from stale scale state. */
  applyCenteredRange(target: { from: number; to: number }, interactive = false): void {
    this.resetPendingWheel();
    this.anchoredShort = false;
    this.preShortSpacing = null;
    if (interactive) {
      this.markUserDriven();
      if (this.placing) this.placing.interactive = true;
    } else {
      if (this.placing) this.placing.interactive = false;
      this.suppressRangeSync();
    }
    this.host.chart.timeScale().applyOptions({ fixLeftEdge: target.from >= 0 });
    this.applyLogicalRange(target);
  }

  hasUserInteracted(): boolean { return this.userDriven; }

  viewportWidth(): number {
    return this.host.chart.timeScale().width() || this.host.element.clientWidth || 800;
  }

  /** Anchor the viewport cleanly to the newest real bar with bounded right whitespace (never jumping into future whitespace). */
  anchorToLatest(spacing?: number, interactive = false): void {
    this.resetPendingWheel();
    const scale = this.host.chart.timeScale();
    const width = this.viewportWidth();
    const baseSpacing = this.preShortSpacing ?? scale.options().barSpacing;
    const targetSpacing = spacing ?? (this.host.getType() === "footprint"
      ? Math.max(baseSpacing, footprintInitialSpacing(width))
      : baseSpacing || DEFAULT_BAR_SPACING);
    const barCount = this.host.getBars().time.length;
    const anchored = computeAnchoredRange(barCount, width, targetSpacing);
    if (!anchored) {
      this.anchoredShort = false;
      this.preShortSpacing = null;
      scale.applyOptions({ barSpacing: targetSpacing, rightOffset: RIGHT_MARGIN });
      return;
    }
    const short = !interactive && anchored.from <= 0 && barCount <= Math.max(1, width / Math.max(0.5, targetSpacing));
    this.anchoredShort = short;
    this.preShortSpacing = short ? (this.preShortSpacing ?? targetSpacing) : null;
    if (interactive) {
      this.markUserDriven();
      if (this.placing) this.placing.interactive = true;
    } else {
      if (this.placing) this.placing.interactive = false;
      this.suppressRangeSync();
    }
    scale.applyOptions({ fixLeftEdge: anchored.from >= 0, rightOffset: anchored.rightMargin });
    this.applyLogicalRange({ from: anchored.from, to: anchored.to });
  }

  ensureMinBarSpacing(minSpacing: number): void {
    const scale = this.host.chart.timeScale();
    const width = this.viewportWidth();
    const cappedMin = Math.min(minSpacing, Math.max(FOOTPRINT_MIN_INITIAL_SPACING, Math.floor(width * 0.42)));
    const current = scale.options().barSpacing;
    if (this.preFootprintSpacing === null && current > 0 && current < cappedMin) {
      this.preFootprintSpacing = Math.max(2, Math.min(36, current));
    }
    if (current < cappedMin) {
      if (this.host.getBars().time.length) {
        this.anchorToLatest(cappedMin);
      } else {
        this.suppressRangeSync();
        scale.applyOptions({ barSpacing: cappedMin, rightOffset: 2 });
      }
    }
  }

  restoreNormalBarSpacing(): void {
    this.resetPendingWheel();
    const saved = this.preFootprintSpacing;
    this.preFootprintSpacing = null;
    const scale = this.host.chart.timeScale();
    const target = saved ?? DEFAULT_BAR_SPACING;
    if (!shouldRestoreNormalBarSpacing(scale.options().barSpacing, target, saved !== null)) return;
    if (!this.host.getBars().time.length) {
      this.suppressRangeSync();
      scale.applyOptions({ barSpacing: target, rightOffset: RIGHT_MARGIN });
      return;
    }
    if (this.isFollowing()) {
      this.anchorToLatest(target);
      return;
    }
    const range = scale.getVisibleLogicalRange();
    if (!range) return;
    const width = scale.width() || this.host.element.clientWidth || 800;
    const span = Math.max(0, width / target - 1);
    const center = (range.from + range.to) / 2;
    const from = Math.max(0, center - span / 2);
    this.suppressRangeSync();
    scale.applyOptions({ rightOffset: RIGHT_MARGIN });
    this.applyLogicalRange({ from, to: from + span });
  }

  /** TradingView's Reset chart view: newest bars at the default spacing (preserving footprint width when active), price scale back on auto. */
  resetView(interactive = true): void {
    this.resetPendingWheel();
    this.anchoredShort = false;
    this.preShortSpacing = null;
    if (interactive) this.markUserDriven();
    const spacing = this.host.getType() === "footprint" ? footprintInitialSpacing(this.viewportWidth()) : DEFAULT_BAR_SPACING;
    if (this.host.getBars().time.length) {
      this.anchorToLatest(spacing, interactive);
    } else {
      this.host.chart.timeScale().applyOptions({ barSpacing: spacing, rightOffset: RIGHT_MARGIN });
    }
    this.host.setAutoScale();
  }

  /** Logical position under the pointer and its fraction across the plot, or a null anchor outside the plot (over a
      price scale), where wheel zoom falls back to keeping the right edge fixed. Uses LWC's exact edge mapping:
      x = 0 -> from - 0.5, x = width -> to + 0.5, visibleBars = to - from + 1. */
  private pointerAnchor(event: WheelEvent, range: { from: number; to: number }): { anchor: number | null; anchorRatio: number } {
    const width = this.host.chart.timeScale().width();
    const left = this.host.chart.priceScale("left").width();
    const local = event.clientX - this.host.element.getBoundingClientRect().left - left;
    if (width <= 0 || local < 0 || local > width) return { anchor: null, anchorRatio: 0 };
    const ratio = local / width;
    return { anchor: (range.from - 0.5) + ratio * (range.to - range.from + 1), anchorRatio: ratio };
  }

  /** Hit-test the left or right price axis of any pane, strictly excluding the bottom time axis. */
  hitPriceAxis(clientX: number, clientY: number): { paneIndex: number; side: ScaleSide } | null {
    const rect = this.host.element.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const timeScale = this.host.chart.timeScale();
    const timeHeight = typeof timeScale.height === "function" ? timeScale.height() : 0;
    if (clientY < rect.top || clientY > rect.bottom - timeHeight) return null;

    const panes = typeof this.host.chart.panes === "function" ? this.host.chart.panes() : [];
    let paneIndex = -1;
    let cursorTop = rect.top;
    for (let index = 0; index < panes.length; index++) {
      const paneEl = panes[index].getHTMLElement?.();
      const paneRect = paneEl ? paneEl.getBoundingClientRect() : null;
      if (paneRect && paneRect.height > 0) {
        if (clientY >= paneRect.top && clientY <= paneRect.bottom) {
          paneIndex = index;
          break;
        }
      } else {
        const height = panes[index].getHeight();
        if (height > 0 && clientY >= cursorTop && clientY <= cursorTop + height) {
          paneIndex = index;
          break;
        }
        cursorTop += height;
      }
    }
    if (paneIndex < 0) return null;

    const leftScale = this.host.chart.priceScale("left", paneIndex);
    const leftWidth = leftScale.width();
    if (leftWidth > 0 && leftScale.options().visible !== false && clientX >= rect.left && clientX <= rect.left + leftWidth) {
      return { paneIndex, side: "left" };
    }
    const rightScale = this.host.chart.priceScale("right", paneIndex);
    const rightWidth = rightScale.width();
    if (rightWidth > 0 && rightScale.options().visible !== false && clientX >= rect.right - rightWidth && clientX <= rect.right) {
      return { paneIndex, side: "right" };
    }
    return null;
  }

  /** Vertically zoom a pane's price scale on wheel events over its axis.
      Handles Normal, Logarithmic (working around LWC 5.3.0's `setVisibleRange` skipping `toLog`),
      and Percentage / IndexedTo100 (consume and no-op so the event never leaks to time-axis zoom). */
  private handlePriceAxisWheel(hit: { paneIndex: number; side: ScaleSide }, event: WheelEvent): void {
    if (event.deltaY === 0) return;
    const scale = this.host.chart.priceScale(hit.side, hit.paneIndex);
    const opts = scale.options();
    const mode = opts.mode;
    if (mode === PriceScaleMode.Percentage || mode === PriceScaleMode.IndexedTo100) return;
    if (typeof scale.getVisibleRange !== "function" || typeof scale.setVisibleRange !== "function") return;

    const spanFactor = priceWheelSpanFactor(event.deltaY, event.deltaMode, this.wheelZoom);
    const cacheKey = `${hit.paneIndex}:${hit.side}`;
    if (mode === PriceScaleMode.Logarithmic) {
      const wasAuto = opts.autoScale !== false;
      const cached = wasAuto ? undefined : this.logScaleCache.get(cacheKey);
      if (!cached) {
        const raw = scale.getVisibleRange();
        if (!raw || !Number.isFinite(raw.from) || !Number.isFinite(raw.to) || raw.to <= raw.from) return;
        let formula = logFormulaForPriceRange(raw.from, raw.to);
        let logRange = { from: toLogPrice(raw.from, formula), to: toLogPrice(raw.to, formula) };
        const nextLog = computeScaledLogRange(logRange, spanFactor, formula);
        if (!nextLog) return;
        scale.setVisibleRange(nextLog);
        const check = scale.getVisibleRange();
        if (check) {
          const expectedFrom = fromLogPrice(nextLog.from, formula);
          const expectedTo = fromLogPrice(nextLog.to, formula);
          const useTo = Math.abs(expectedTo) >= Math.abs(expectedFrom);
          const expectedRef = useTo ? expectedTo : expectedFrom;
          const actualRef = useTo ? check.to : check.from;
          if (Math.abs(expectedRef) > 1e-12) {
            let correctedOffset: number | null = null;
            if (Math.abs(actualRef) > 1e-12 && Math.sign(actualRef) === Math.sign(expectedRef)) {
              const ratioLog = Math.log10(Math.abs(actualRef) / Math.abs(expectedRef));
              if (Math.abs(ratioLog) > 0.5) {
                correctedOffset = Math.max(DEF_LOG_FORMULA.logicalOffset, formula.logicalOffset - Math.round(ratioLog));
              }
            } else if (actualRef === 0) {
              // LWC's frozen logicalOffset exceeded our guess enough that fromLog rounded to 0; probe upward to recover it.
              for (let delta = 1; delta <= 12; delta++) {
                const probeOffset = formula.logicalOffset + delta;
                const probeFormula: LogFormula = { logicalOffset: probeOffset, coordOffset: 1 / Math.pow(10, probeOffset) };
                const probeLog = computeScaledLogRange(
                  { from: toLogPrice(raw.from, probeFormula), to: toLogPrice(raw.to, probeFormula) },
                  spanFactor,
                  probeFormula,
                );
                if (!probeLog) break;
                scale.setVisibleRange(probeLog);
                const probeCheck = scale.getVisibleRange();
                const probeActual = useTo ? (probeCheck?.to ?? 0) : (probeCheck?.from ?? 0);
                if (Math.abs(probeActual) > 1e-12 && Math.sign(probeActual) === Math.sign(expectedRef)) {
                  const probeRatio = Math.log10(Math.abs(probeActual) / Math.abs(expectedRef));
                  correctedOffset = Math.max(DEF_LOG_FORMULA.logicalOffset, probeOffset - Math.round(probeRatio));
                  break;
                }
              }
            }
            if (correctedOffset !== null && correctedOffset !== formula.logicalOffset) {
              formula = { logicalOffset: correctedOffset, coordOffset: 1 / Math.pow(10, correctedOffset) };
              logRange = { from: toLogPrice(raw.from, formula), to: toLogPrice(raw.to, formula) };
              const fixed = computeScaledLogRange(logRange, spanFactor, formula);
              if (!fixed) return;
              scale.setVisibleRange(fixed);
              this.logScaleCache.set(cacheKey, { formula, logRange: fixed });
              this.host.onPriceScaleWheel?.(hit.paneIndex, hit.side);
              return;
            }
          }
        }
        this.logScaleCache.set(cacheKey, { formula, logRange: nextLog });
      } else {
        const nextLog = computeScaledLogRange(cached.logRange, spanFactor, cached.formula);
        if (!nextLog) return;
        scale.setVisibleRange(nextLog);
        this.logScaleCache.set(cacheKey, { formula: cached.formula, logRange: nextLog });
      }
    } else {
      this.logScaleCache.delete(cacheKey);
      const range = scale.getVisibleRange();
      if (!range) return;
      const next = computeScaledPriceRange(range, spanFactor);
      if (!next) return;
      scale.setVisibleRange(next);
    }
    this.host.onPriceScaleWheel?.(hit.paneIndex, hit.side);
  }

  /** Wheel zoom keeps the bar under the pointer where it is on the plot (falling back to the right edge outside the
      plot); sideways wheel scrolls. Wheel events over a pane's price axis vertically zoom that price scale instead.
      Multiple time-axis wheel events in the same animation frame accumulate against `pendingWheelRange` before
      Lightweight Charts applies its deferred paint. */
  private readonly wheel = (event: WheelEvent) => {
    event.preventDefault();
    event.stopPropagation();
    if (event.deltaX === 0 && event.deltaY === 0) return;
    const axisHit = this.hitPriceAxis(event.clientX, event.clientY);
    if (axisHit !== null) {
      this.handlePriceAxisWheel(axisHit, event);
      return;
    }
    this.markUserDriven();
    const time = this.host.chart.timeScale();
    const baseRange = this.pendingWheelRange ?? time.getVisibleLogicalRange();
    if (!baseRange) return;
    const baseSpacing = this.pendingWheelRange ? this.pendingWheelRange.spacing : time.options().barSpacing;
    const width = time.width();
    if (width <= 0) return;
    const rangeSpan = baseRange.to - baseRange.from + 1;
    const effectiveWidth = !this.pendingWheelRange && rangeSpan > 0 && baseSpacing > 0 && Math.abs(rangeSpan * baseSpacing - width) < 2
      ? rangeSpan * baseSpacing
      : width;
    const next = computeWheelRange({
      range: baseRange, spacing: baseSpacing, width: effectiveWidth,
      appliedBars: this.host.getApplied(), deltaX: event.deltaX, deltaY: event.deltaY, deltaMode: event.deltaMode,
      sensitivity: this.wheelZoom, ...this.pointerAnchor(event, baseRange),
    });
    if (Math.abs(next.from - baseRange.from) < 1e-7 && Math.abs(next.to - baseRange.to) < 1e-7) {
      if (isLeftEdgeWheelDemand(baseRange, event.deltaX, event.deltaY)) {
        this.emitLeftEdgeDemand({ from: baseRange.from, to: baseRange.to } as LogicalRange);
      }
      return;
    }
    this.clearPendingLogicalRange();
    this.pendingWheelRange = next;
    time.setVisibleLogicalRange({ from: next.from, to: next.to });
    // Schedule AFTER setVisibleLogicalRange so FIFO rAF ordering guarantees LWC paints first.
    if (this.wheelFrame) cancelAnimationFrame(this.wheelFrame);
    this.wheelFrame = requestAnimationFrame(() => {
      this.wheelFrame = 0;
      this.pendingWheelRange = null;
    });
  };

  private readonly crosshair = (param: MouseEventParams<number>) => {
    if (param.sourceEvent !== undefined) this.setHorzLineVisible(true);
    const applied = this.host.getApplied();
    const at = param.point && param.logical !== undefined
      ? {
          index: param.logical >= 0 && param.logical < applied ? Math.round(param.logical) : null,
          time: param.time ?? null,
          x: param.point.x,
          y: param.point.y,
          paneIndex: param.paneIndex ?? 0,
          fromPointer: param.sourceEvent !== undefined,
        }
      : null;
    for (const listener of this.crosshairListeners) listener(at);
    for (const listener of this.readoutListeners) listener(at?.index ?? null);
  };

  private readonly range = (range: LogicalRange | null) => {
    if (this.placing || this.rangeEventsMuted) return;
    this.clearPendingLogicalRange();
    const interactive = this.userDriven && !this.syncSuppressed;
    for (const listener of this.rangeListeners) listener(range, interactive);
  };

  onCrosshair(listener: (at: CrosshairAt | null) => void): () => void {
    this.crosshairListeners.add(listener);
    return () => this.crosshairListeners.delete(listener);
  }

  /** Includes programmatic crosshairs, which never emit a pointer move from Lightweight Charts. */
  onReadout(listener: (index: number | null) => void): () => void {
    this.readoutListeners.add(listener);
    return () => this.readoutListeners.delete(listener);
  }

  onVisibleRange(listener: (range: LogicalRange | null, interactive: boolean) => void): () => void {
    this.rangeListeners.add(listener);
    return () => this.rangeListeners.delete(listener);
  }

  onLeftEdgeDemand(listener: (range: LogicalRange) => void): () => void {
    this.leftEdgeDemandListeners.add(listener);
    return () => this.leftEdgeDemandListeners.delete(listener);
  }

  /** Another chart's crosshair, matched by time to the last bar at or before it (hidden when outside bar span or viewport). */
  showCrosshairAt(time: number | null, options?: CrosshairShowOptions): void {
    const bars = this.host.getBars(), main = this.host.getMain();
    const index = time === null ? -1 : upperBound(bars.time, time) - 1;
    const applied = this.host.getApplied();
    const withinBar = index >= 0 && index < applied && (
      !(bars.closeTime[index] > bars.time[index]) || (time !== null && time < bars.closeTime[index])
    );
    const visible = withinBar ? this.visibleBars() : null;
    const inView = visible !== null && index >= visible.from && index <= visible.to;
    const fallbackClose = withinBar ? bars.close[index] : Number.NaN;
    const canTime = withinBar && inView
      && !(this.host.getType() === "point_figure" && this.host.getBox() === null);

    let targetPrice = fallbackClose;
    let targetCoord: number | null = null;
    let showHorz = true;
    if (options?.hideHorzWithoutPrice) {
      const syncedPrice = options.price;
      if (canTime && syncedPrice !== undefined && syncedPrice !== null && Number.isFinite(syncedPrice)) {
        const coord = main.priceToCoordinate(syncedPrice);
        const paneHeight = this.host.getPricePaneHeight();
        if (paneHeight > 0 && coord !== null && Number.isFinite(coord) && coord >= 0 && coord <= paneHeight) {
          targetPrice = syncedPrice;
          targetCoord = coord;
          showHorz = true;
        } else {
          showHorz = false;
        }
      } else {
        showHorz = false;
      }
    }

    const canPlace = canTime && Number.isFinite(targetPrice)
      && (targetCoord !== null || main.priceToCoordinate(targetPrice) !== null);
    if (!canPlace) {
      this.setHorzLineVisible(true);
      this.host.chart.clearCrosshairPosition();
    } else {
      this.setHorzLineVisible(showHorz);
      this.host.chart.setCrosshairPosition(targetPrice, bars.time[index], main);
    }
    for (const listener of this.readoutListeners) listener(canPlace ? index : null);
  }

  visibleRange(): LogicalRange | null { return this.host.chart.timeScale().getVisibleLogicalRange(); }

  /** The first and last visible bars (indexes), whether the view follows the newest bar, and empty bar slots visible to
      the right of the last bar. Counted on the bars applied to the engine: a new bar is in the data a frame before the
      view follows it. */
  visibleBars(): { from: number; to: number; following: boolean; rightMargin: number } | null {
    const range = this.host.chart.timeScale().getVisibleLogicalRange(), last = this.host.getApplied() - 1;
    if (!range || last < 0) return null;
    const from = Math.min(last, Math.max(0, Math.ceil(range.from)));
    const to = Math.max(from, Math.min(last, Math.floor(range.to)));
    return { from, to, following: this.isFollowing(), rightMargin: Math.max(0, Math.floor(range.to) - to) };
  }

  /** Show the bars between two times (time range buttons, go to date). */
  showTimes(from: number, to: number, research = false): void {
    const timeMap = this.host.getTimeMap();
    const start = timeMap.toLogical(from), end = timeMap.toLogical(to);
    if (start === null || end === null) return;
    this.resetPendingWheel();
    this.markUserDriven();
    if (this.placing) this.placing.interactive = true;
    this.applyLogicalRange(research
      ? researchRange(start, end, this.viewportWidth()) : { from: start, to: end + 2 });
  }

  /** Sync exact visible date range across multi-chart panes without extra padding drift or echo bounce. */
  syncDateRange(from: number, to: number): void {
    const timeMap = this.host.getTimeMap();
    const start = timeMap.toLogical(from), end = timeMap.toLogical(to);
    if (start === null || end === null || end <= start) return;
    this.resetPendingWheel();
    this.suppressRangeSync();
    const cur = this.host.chart.timeScale().getVisibleLogicalRange();
    if (cur && Math.abs(cur.from - start) < 1e-4 && Math.abs(cur.to - end) < 1e-4) return;
    this.applyLogicalRange({ from: start, to: end });
  }

  /** Puts a time in the middle of the view, keeping how many bars are shown (clamped to available history); returns
      false when the chart has no bar to place it on. Pass `interactive = false` for programmatic timeframe centering so
      multi-pane sync is not triggered. */
  centerOn(time: number, interactive = true): boolean {
    const at = this.host.getTimeMap().toLogical(time), range = this.host.chart.timeScale().getVisibleLogicalRange();
    if (at === null || !range) return false;
    const applied = this.host.getApplied();
    const target = centeredRange(at, range, applied);
    if (this.placing) {
      this.placing.keep = {
        following: target.to >= applied - 1,
        right: applied - 1 - target.to,
        width: target.to - target.from,
        from: this.host.getTimeMap().toTime(target.from),
      };
    }
    this.applyCenteredRange(target, interactive);
    return true;
  }

  /** Sync time center across multi-chart panes without echoing back to other charts. */
  syncCenterOn(time: number): boolean {
    const at = this.host.getTimeMap().toLogical(time), range = this.host.chart.timeScale().getVisibleLogicalRange();
    if (at === null || !range) return false;
    const applied = this.host.getApplied();
    const target = centeredRange(at, range, applied);
    this.resetPendingWheel();
    this.anchoredShort = false;
    this.preShortSpacing = null;
    if (this.placing) this.placing.interactive = false;
    this.suppressRangeSync();
    if (this.placing) {
      this.placing.keep = {
        following: target.to >= applied - 1,
        right: applied - 1 - target.to,
        width: target.to - target.from,
        from: this.host.getTimeMap().toTime(target.from),
      };
    }
    if (Math.abs((range.from + range.to) / 2 - (target.from + target.to) / 2) < 1e-4) return true;
    this.applyLogicalRange(target);
    return true;
  }
}
