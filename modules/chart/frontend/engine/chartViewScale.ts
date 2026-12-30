/* Pure price/time scale math, chart option builders, and price-scale controller for ChartView. */
import {
  CrosshairMode, PriceScaleMode,
  type AutoscaleInfo, type ChartOptionsImpl, type DeepPartial, type IChartApiBase, type ISeriesApi, type SeriesType,
} from "lightweight-charts";
import { tokenValue } from "@talyx/sdk";
import type { TimeScaleZone } from "./timeScale";
import { upperBound, type FutureBars } from "./timeMap";
import type { ChartType, MainSeries } from "./mainSeries";
import { ScaleUnit, type PriceFormat } from "./precision";
import type { ChartColors } from "./theme";
import type { PaneRect } from "./paneLayout";

export type ScaleMode = "regular" | "log" | "percent" | "indexed";
export type ScaleSide = "left" | "right";
/** In Percent and Indexed to 100 the price pane's indicator outputs go on this overlay scale, drawn in prices with the
    main scale's mapping, so they are measured from the main series' value as on TradingView (Lightweight Charts measures
    every series from its own first value). Comparisons stay on the main scale, measured from their own. */
export const MEASURED_SCALE = "measured";

export const PRICE_SCALE_MODES: Record<ScaleMode, PriceScaleMode> = {
  regular: PriceScaleMode.Normal,
  log: PriceScaleMode.Logarithmic,
  percent: PriceScaleMode.Percentage,
  indexed: PriceScaleMode.IndexedTo100,
};

export interface SetBarsOptions {
  /** Anchor viewport to newest bar (preserving current or footprint bar spacing). */
  anchorLatest?: boolean;
  /** Reset viewport to newest bar with default spacing and auto-scale (e.g. symbol/brick change). */
  resetView?: boolean;
  /** Center viewport on this timestamp (ms), preserving current visible width (clamped to bar bounds). */
  centerAt?: number;
  /** Whether explicit target positioning emits an interactive range change (default false). */
  interactive?: boolean;
}

export interface ChartViewOptions {
  zone: TimeScaleZone;
  type: ChartType;
  format: PriceFormat;
  colors: ChartColors;
  magnet: boolean;
  /** The box of the bars (a brick type's), null when they have none. */
  box: number | null;
  future?: FutureBars;
  panePositions?(rects: Map<string, PaneRect>): void;
  snapshot?: boolean;
  /** Clamp regular-mode Y-axis bottom margins so assets whose prices cannot be negative never show negative ticks. */
  nonNegativePrice?: boolean;
  /** Called when the user finishes dragging a single-value alert price line on the chart. */
  onAlertMoved?(alertId: string, price: number): void;
  /** Whether alert price lines may be dragged (off while a drawing tool is armed). */
  alertEditing?: boolean;
  /** Initial viewport target applied during the constructor's first `setBars` pass so `firstRow` is exact from frame 0. */
  initialViewport?: SetBarsOptions;
}

/** Wheel zoom sensitivity bounds (Settings → Chart). 1.0 is the standard speed. */
export const MIN_WHEEL_ZOOM = 0.1;
export const MAX_WHEEL_ZOOM = 3;
export const DEFAULT_WHEEL_ZOOM = 1;

export function clampWheelZoom(value: unknown): number {
  const numeric = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(numeric)) return DEFAULT_WHEEL_ZOOM;
  return Math.max(MIN_WHEEL_ZOOM, Math.min(MAX_WHEEL_ZOOM, numeric));
}

export function wheelZoomFactor(deltaY: number, deltaMode: number, sensitivity = DEFAULT_WHEEL_ZOOM): number {
  return Math.exp(-deltaY * (deltaMode === 1 ? 0.05 : 0.0015) * clampWheelZoom(sensitivity));
}

/** Lightweight Charts 5.3.0 internal logarithmic coordinate transform parameters. */
export interface LogFormula {
  logicalOffset: number;
  coordOffset: number;
}

export const DEF_LOG_FORMULA: LogFormula = { logicalOffset: 4, coordOffset: 0.0001 };

/** Exact mirror of Lightweight Charts 5.3.0 `logFormulaForPriceRange`. */
export function logFormulaForPriceRange(from: number, to: number): LogFormula {
  const diff = Math.abs(to - from);
  if (!Number.isFinite(diff) || diff >= 1 || diff < 1e-15) return DEF_LOG_FORMULA;
  const digits = Math.ceil(Math.abs(Math.log10(diff)));
  const logicalOffset = DEF_LOG_FORMULA.logicalOffset + digits;
  return { logicalOffset, coordOffset: 1 / Math.pow(10, logicalOffset) };
}

/** Exact mirror of Lightweight Charts 5.3.0 `toLog`. */
export function toLogPrice(price: number, formula: LogFormula): number {
  const m = Math.abs(price);
  if (m < 1e-15) return 0;
  const res = Math.log10(m + formula.coordOffset) + formula.logicalOffset;
  return price < 0 ? -res : res;
}

/** Exact mirror of Lightweight Charts 5.3.0 `fromLog`. */
export function fromLogPrice(logical: number, formula: LogFormula): number {
  const m = Math.abs(logical);
  if (m < 1e-15) return 0;
  const res = Math.pow(10, m - formula.logicalOffset) - formula.coordOffset;
  return logical < 0 ? -res : res;
}

/** Vertical span multiplier for a price-axis wheel event: scroll up (`deltaY < 0`) shrinks price span (< 1,
    taller candles); scroll down (`deltaY > 0`) expands price span (> 1, shorter candles). */
export function priceWheelSpanFactor(deltaY: number, deltaMode: number, sensitivity = DEFAULT_WHEEL_ZOOM): number {
  const factor = 1 / wheelZoomFactor(deltaY, deltaMode, sensitivity);
  return Math.max(0.2, Math.min(5, factor));
}

/** Scale a normal-mode price range around its midpoint, preserving finite bounds and strictly positive span. */
export function computeScaledPriceRange(
  range: { from: number; to: number },
  spanFactor: number,
): { from: number; to: number } | null {
  if (!Number.isFinite(range.from) || !Number.isFinite(range.to) || range.to <= range.from) return null;
  const center = (range.from + range.to) / 2;
  const half = (range.to - range.from) / 2;
  const minHalf = Math.max(Math.abs(center) * 1e-9, 1e-12);
  const maxHalf = Math.max(Math.abs(center) * 1e6, 1e12);
  const nextHalf = Math.max(minHalf, Math.min(maxHalf, half * spanFactor));
  const from = center - nextHalf;
  const to = center + nextHalf;
  if (!Number.isFinite(from) || !Number.isFinite(to) || to <= from) return null;
  return { from, to };
}

/** Scale a logarithmic-mode range in LWC's internal log space so passing `{ from, to }` to LWC 5.3.0's
    `setVisibleRange` (which skips `toLog`) is strictly monotonic and jump-free. */
export function computeScaledLogRange(
  logRange: { from: number; to: number },
  spanFactor: number,
  formula: LogFormula,
): { from: number; to: number } | null {
  if (!Number.isFinite(logRange.from) || !Number.isFinite(logRange.to) || logRange.to <= logRange.from) return null;
  const center = (logRange.from + logRange.to) / 2;
  const half = (logRange.to - logRange.from) / 2;
  const nextHalf = Math.max(1e-7, Math.min(15, half * spanFactor));
  const from = center - nextHalf;
  const to = center + nextHalf;
  const rawFrom = fromLogPrice(from, formula);
  const rawTo = fromLogPrice(to, formula);
  if (!Number.isFinite(rawFrom) || !Number.isFinite(rawTo) || rawTo <= rawFrom) return null;
  return { from, to };
}

/** Future whitespace kept ahead of the newest bar so the crosshair and ticks reach into the future. */
export const FUTURE_AHEAD = 500;
/** Empty bars right of the newest one (TradingView's right margin). */
export const RIGHT_MARGIN = 10;
export const MIN_BAR_SPACING = 0.05;
export const DEFAULT_BAR_SPACING = 6;
export const FOOTPRINT_MIN_INITIAL_SPACING = 28;
export const FOOTPRINT_DEFAULT_SPACING = 56;
/** Normal and footprint main-pane price scale margins (footprint keeps clusters & footers above bottom 20% Volume bars). */
export const MAIN_SCALE_MARGINS = { top: 0.1, bottom: 0.08 } as const;
export const FOOTPRINT_SCALE_MARGINS = { top: 0.08, bottom: 0.25 } as const;
/** Extra vertical breathing room for indicator sub-panes (CVD/Delta/Volume) so top ticks never clip against the pane divider. */
export const SUBPANE_SCALE_MARGINS = { top: 0.16, bottom: 0.14 } as const;
/** Bars the series hold to the left of the view: at least this many, or the view's own width when wider. The window
    moves when the view comes within one margin of its start or is more than four margins past it. */
export const WINDOW_MARGIN = 1000;

/** Where the view is, kept across a new window: following the newest bar (`right` bars of margin), else from a time. */
export interface TimeWindow {
  following: boolean;
  right: number;
  width: number;
  from: number | null;
}

export interface WheelRangeState {
  from: number;
  to: number;
  spacing: number;
}

export interface WheelZoomInput {
  range: { from: number; to: number };
  spacing: number;
  width: number;
  appliedBars: number;
  deltaX: number;
  deltaY: number;
  deltaMode: number;
  /** Chart setting `wheelZoomSensitivity` (0.1..3.0, default 1.0). */
  sensitivity?: number;
  /** Logical bar under the pointer; when provided with `anchorRatio`, zoom stays anchored under the pointer. */
  anchor?: number | null;
  /** Pointer horizontal position as a fraction of plot width (`0` at left edge, `1` at right edge). */
  anchorRatio?: number;
}

/** Decide whether leaving Footprint should restore normal candlestick barSpacing, including on narrow/860px viewports. */
export function shouldRestoreNormalBarSpacing(
  currentSpacing: number,
  targetSpacing: number,
  hasSavedSpacing: boolean,
): boolean {
  if (!Number.isFinite(currentSpacing) || !Number.isFinite(targetSpacing)) return false;
  if (hasSavedSpacing) return currentSpacing > targetSpacing * 1.25;
  return currentSpacing > Math.max(targetSpacing * 1.5, FOOTPRINT_MIN_INITIAL_SPACING - 1);
}

/** Clamp bottom scale margin on non-negative instruments (e.g. equities) so Lightweight Charts never renders negative Y-axis ticks. */
export function clampNonNegativeScaleMargins(
  minValue: number,
  maxValue: number,
  desiredTop: number,
  desiredBottom: number,
  nonNegative: boolean,
): { top: number; bottom: number } {
  if (!nonNegative || !Number.isFinite(minValue) || !Number.isFinite(maxValue) || minValue < 0 || maxValue <= minValue) {
    return { top: desiredTop, bottom: desiredBottom };
  }
  if (minValue === 0) return { top: desiredTop, bottom: 0 };
  const maxSafeBottom = (minValue * (1 - desiredTop)) / maxValue;
  return { top: desiredTop, bottom: Math.max(0, Math.min(desiredBottom, maxSafeBottom)) };
}

/** Compute the next logical range and target barSpacing for a wheel event, aligned with Lightweight Charts'
    `barSpacing = width / (to - from + 1)` and `fixLeftEdge` (`from >= 0`) so zooming is strictly monotonic. */
export function computeWheelRange({
  range, spacing, width, appliedBars, deltaX, deltaY, deltaMode, sensitivity = DEFAULT_WHEEL_ZOOM, anchor, anchorRatio,
}: WheelZoomInput): WheelRangeState {
  const safeWidth = Math.max(1, width);
  const safeSpacing = Math.max(MIN_BAR_SPACING, spacing);
  if (Math.abs(deltaX) > Math.abs(deltaY)) {
    const shift = deltaX / safeSpacing;
    const span = Math.max(0, range.to - range.from);
    const minFrom = Math.min(0, appliedBars - 1 + RIGHT_MARGIN - span);
    const maxFrom = appliedBars >= 2 ? appliedBars - 2 : Math.max(0, range.from);
    const from = Math.max(minFrom, Math.min(Math.max(range.from, maxFrom), range.from + shift));
    return { from, to: from + span, spacing: safeSpacing };
  }
  if (deltaY === 0) return { from: range.from, to: range.to, spacing: safeSpacing };

  const factor = wheelZoomFactor(deltaY, deltaMode, sensitivity);
  // Zooming out stops once every bar and the right margin fit (TradingView); then the left edge is the first bar.
  const fit = safeWidth / Math.max(1, appliedBars + RIGHT_MARGIN);
  const minSpacing = Math.max(MIN_BAR_SPACING, Math.min(safeSpacing, fit));
  // Stay strictly below Lightweight Charts' 0.5 * width hard cap so _correctBarSpacing() never fights wheel zoom.
  const engineMax = Math.max(minSpacing, safeWidth * 0.48);
  const maxSpacing = Math.min(engineMax, Math.max(240, safeWidth * 0.45));
  const upperSpacing = Math.max(minSpacing, Math.min(engineMax, Math.max(safeSpacing, maxSpacing)));
  if (deltaY < 0 && safeSpacing >= upperSpacing - 1e-9) {
    return { from: range.from, to: range.to, spacing: safeSpacing };
  }
  if (deltaY > 0 && safeSpacing <= minSpacing + 1e-9 && range.from <= 1e-9) {
    return { from: range.from, to: range.to, spacing: safeSpacing };
  }
  const targetSpacing = Math.max(minSpacing, Math.min(upperSpacing, safeSpacing * factor));
  if (Math.abs(targetSpacing - safeSpacing) <= 1e-12) {
    return { from: range.from, to: range.to, spacing: safeSpacing };
  }
  const span = Math.max(0, safeWidth / targetSpacing - 1);
  const minFrom = Math.min(0, appliedBars - 1 + RIGHT_MARGIN - span);
  if (anchor !== undefined && anchor !== null && Number.isFinite(anchor) && anchorRatio !== undefined && Number.isFinite(anchorRatio)) {
    // Exact Lightweight Charts coordinate formula: x=0 -> from - 0.5, x=width -> to + 0.5, visibleBars = span + 1.
    // Clamp from >= minFrom (0 when bars fill viewport) so zooming near the left edge never fights fixLeftEdge.
    const ratio = Math.max(0, Math.min(1, anchorRatio));
    const from = Math.max(minFrom, anchor + 0.5 - ratio * (span + 1));
    return { from, to: from + span, spacing: targetSpacing };
  }
  const to = Math.max(range.to, minFrom + span);
  return { from: to - span, to, spacing: targetSpacing };
}

/** Whether a wheel event pushes past the left edge (sideways scroll left or zoom out when already at bar 0). */
export function isLeftEdgeWheelDemand(
  range: { from: number; to: number },
  deltaX: number,
  deltaY: number,
): boolean {
  if (range.from > 1) return false;
  if (Math.abs(deltaX) > Math.abs(deltaY)) return deltaX < 0;
  return deltaY > 0;
}

/** Compute the logical start to reveal an intuitive slice of newly prepended bars after a left-edge backfill. */
export function computeLeftEdgeRevealFrom(
  oldStartLogical: number,
  anchorLogical: number,
  visibleWidth: number,
): number {
  const prepended = Math.max(0, oldStartLogical);
  const reveal = Math.min(prepended, Math.max(8, Math.round(Math.max(visibleWidth, 10) * 0.35)));
  return Math.max(0, anchorLogical - reveal);
}

/** Comfortable TradingView-like initial footprint bar spacing (~18–26 columns on screen). */
export function footprintInitialSpacing(viewportWidth: number): number {
  const width = Math.max(120, Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 800);
  return Math.max(FOOTPRINT_MIN_INITIAL_SPACING, Math.min(FOOTPRINT_DEFAULT_SPACING, Math.floor(width / 22)));
}

/** Upper spacing cap for fitting short histories from logical 0; tinier counts (e.g. 1–20 live bars) keep sane spacing with negative `from`. */
const MAX_SHORT_FIT_SPACING = 36;

/** Compute a logical range anchored at the newest real bar with bounded right whitespace and sane spacing on short counts. */
export function computeAnchoredRange(
  barCount: number,
  viewportWidth: number,
  barSpacing: number,
  maxRightMargin = RIGHT_MARGIN,
): { from: number; to: number; rightMargin: number } | null {
  if (barCount <= 0) return null;
  const last = barCount - 1;
  const width = Math.max(120, Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 800);
  const spacing = Math.max(0.5, Number.isFinite(barSpacing) && barSpacing > 0 ? barSpacing : DEFAULT_BAR_SPACING);
  const visibleBars = Math.max(1, width / spacing);
  // Keep right margin within 10%-15% of visible width (never scrolling into future whitespace).
  const targetMargin = Math.min(maxRightMargin, Math.max(1, Math.round(visibleBars * 0.1)));
  const rightMargin = Math.min(targetMargin, Math.max(1, Math.floor(visibleBars * 0.15)));
  const to = last + rightMargin;
  // Lightweight Charts computes barSpacing = width / (to - from + 1), so logical span is visibleBars - 1.
  const span = Math.max(0, visibleBars - 1);
  const from = to - span;
  if (from < 0) {
    // Medium short history (e.g. 40 weekly/monthly bars): fit from 0 only when spacing stays comfortable.
    // Tiny live counts (e.g. 1–20 live 1s bars): keep sane spacing and bounded right margin with negative `from`
    // so bars sit cleanly on the right instead of pinning left behind 98% future whitespace or giant bricks.
    const clampedMargin = Math.min(rightMargin, Math.max(1, Math.floor(barCount * 0.15)));
    const fitTotal = Math.max(last + clampedMargin, 1) + 1;
    const fitSpacing = width / fitTotal;
    const maxComfortSpacing = Math.max(MAX_SHORT_FIT_SPACING, spacing * 1.5);
    if (fitSpacing <= maxComfortSpacing) {
      return { from: 0, to: Math.max(last + clampedMargin, 1), rightMargin: clampedMargin };
    }
    return { from, to, rightMargin };
  }
  return { from, to, rightMargin };
}

/** Cap future whitespace slots for tiny bar counts so a fresh 1s chart doesn't append +8m20s of empty future ticks. */
export function futureWhitespaceLimit(barCount: number): number {
  if (barCount <= 0) return 0;
  return Math.min(FUTURE_AHEAD, Math.max(RIGHT_MARGIN * 2, barCount * 2));
}

/** Build whitespace points covering bars before `firstRow` and bounded future bar slots past the latest bar. */
export function computeFutureWhitespaceTimes(
  barTimes: readonly number[],
  firstRow: number,
  future: FutureBars,
  isSnapshot: boolean,
  isBrick: boolean,
): { time: number }[] {
  const last = barTimes[barTimes.length - 1];
  if (last === undefined) return [];
  const times: { time: number }[] = [];
  for (let index = 0; index < firstRow; index++) times.push({ time: barTimes[index] });
  const ahead = futureWhitespaceLimit(barTimes.length);
  if (!isSnapshot && !isBrick && ahead > 0) {
    if (future.kind === "continuous") {
      for (let step = 1; step <= ahead; step++) times.push({ time: last + step * future.step });
    } else {
      for (
        let index = upperBound(future.open, last), end = times.length + ahead;
        index < future.open.length && times.length < end;
        index++
      ) {
        times.push({ time: future.open[index] });
      }
    }
  }
  return times;
}

export function buildChartOptions(
  element: HTMLElement,
  options: ChartViewOptions,
  initialMargins: { top: number; bottom: number },
): DeepPartial<ChartOptionsImpl<number>> {
  const { colors } = options;
  return {
    width: element.clientWidth,
    height: element.clientHeight,
    layout: {
      background: { color: colors.background },
      textColor: colors.text,
      fontSize: colors.fontSize,
      fontFamily: tokenValue("--tx-font"),
      attributionLogo: false,
      panes: { separatorColor: colors.separator, separatorHoverColor: colors.separator, enableResize: true },
    },
    grid: { vertLines: { color: colors.vertGrid }, horzLines: { color: colors.horzGrid } },
    crosshair: {
      mode: options.magnet ? CrosshairMode.MagnetOHLC : CrosshairMode.Normal,
      vertLine: { color: colors.crosshair, labelBackgroundColor: colors.crosshairLabel, style: 2, width: 1 },
      horzLine: { color: colors.crosshair, labelBackgroundColor: colors.crosshairLabel, style: 2, width: 1 },
    },
    rightPriceScale: { borderVisible: false, scaleMargins: { ...initialMargins } },
    leftPriceScale: { borderVisible: false },
    timeScale: {
      borderVisible: false,
      rightOffset: options.snapshot ? 0 : RIGHT_MARGIN,
      minBarSpacing: MIN_BAR_SPACING,
      // Keep LWC 5.3 conflation off: it merges across session/archive gaps into fake giant candles,
      // colors merged candles from the first raw bar, throws on historicalUpdate=true (IndicatorView/repaintBars),
      // and throws "Value is null" mid-paint when windowed firstRow > 0 shifts indices.
      enableConflation: false,
      shiftVisibleRangeOnNewBar: false,
      fixLeftEdge: true,
      fixRightEdge: !!options.snapshot,
      lockVisibleTimeRangeOnResize: !!options.snapshot,
    },
    kineticScroll: { mouse: true, touch: true },
    handleScale: { mouseWheel: false, pinch: true, axisPressedMouseMove: true, axisDoubleClickReset: true },
    handleScroll: { mouseWheel: false, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: true },
  } as DeepPartial<ChartOptionsImpl<number>>;
}

export function buildRestyleOptions(colors: ChartColors): DeepPartial<ChartOptionsImpl<number>> {
  return {
    layout: {
      background: { color: colors.background },
      textColor: colors.text,
      panes: { separatorColor: colors.separator, separatorHoverColor: colors.separator },
    },
    grid: { vertLines: { color: colors.vertGrid }, horzLines: { color: colors.horzGrid } },
    crosshair: {
      vertLine: { color: colors.crosshair, labelBackgroundColor: colors.crosshairLabel },
      horzLine: { color: colors.crosshair, labelBackgroundColor: colors.crosshairLabel },
    },
  };
}

/** Half the widest time label ("00:00" or "00:00:00"): a label whose half would pass an end of the axis is left out. */
export function measureTimeLabelHalfWidth(colors: ChartColors, showSeconds = false): number {
  const measure = document.createElement("canvas").getContext("2d")!;
  measure.font = `${colors.fontSize}px ${colors.font}`;
  return measure.measureText(showSeconds ? "00:00:00" : "00:00").width / 2;
}

export interface ScaleControllerHost {
  chart: IChartApiBase<number>;
  getMain(): MainSeries;
  getPricePane(): number;
  getChartType(): ChartType;
}

/** Manages the main price scale mode, side, margins, measured overlay scale, and shared ScaleUnits. */
export class ChartScaleController {
  /** The side of the price scale the main series and the price pane's indicators are on. */
  side: ScaleSide = "right";
  private scaleMode: ScaleMode = "regular";
  private nonNegativePrice: boolean;
  private appliedMargins: { top: number; bottom: number };
  private marginFrame = 0;
  private measured = false;
  /** The series on the measured scale and their own fits. */
  private readonly measuredFits = new Map<ISeriesApi<SeriesType, number>, AutoscaleInfo | null>();
  private readonly units = new Map<string, ScaleUnit>();

  constructor(
    private readonly host: ScaleControllerHost,
    nonNegativePrice: boolean,
    initialMargins: { top: number; bottom: number },
  ) {
    this.nonNegativePrice = nonNegativePrice;
    this.appliedMargins = { ...initialMargins };
  }

  dispose(): void {
    if (this.marginFrame) {
      cancelAnimationFrame(this.marginFrame);
      this.marginFrame = 0;
    }
  }

  /** The unit the series on this series' price scale share (precision.ts). */
  scaleUnit(series: ISeriesApi<SeriesType, number>): ScaleUnit {
    const key = `${series.getPane().paneIndex()}/${series.options().priceScaleId}`;
    let unit = this.units.get(key);
    if (!unit) {
      unit = new ScaleUnit();
      this.units.set(key, unit);
    }
    return unit;
  }

  desiredMainMargins(): { top: number; bottom: number } {
    return this.host.getChartType() === "footprint" ? { ...FOOTPRINT_SCALE_MARGINS } : { ...MAIN_SCALE_MARGINS };
  }

  isNonNegativePrice(): boolean { return this.nonNegativePrice; }

  setNonNegativePrice(flag: boolean): void {
    if (this.nonNegativePrice === flag) return;
    this.nonNegativePrice = flag;
    this.applyMainScaleMargins(this.desiredMainMargins());
  }

  applyMainScaleMargins(margins: { top: number; bottom: number }): void {
    if (
      Math.abs(margins.top - this.appliedMargins.top) < 1e-4
      && Math.abs(margins.bottom - this.appliedMargins.bottom) < 1e-4
    ) {
      return;
    }
    this.appliedMargins = { ...margins };
    this.host.getMain().priceScale().applyOptions({ scaleMargins: this.appliedMargins });
  }

  private scheduleMainScaleMargins(margins: { top: number; bottom: number }): void {
    if (
      Math.abs(margins.top - this.appliedMargins.top) < 0.004
      && Math.abs(margins.bottom - this.appliedMargins.bottom) < 0.004
    ) {
      return;
    }
    if (this.marginFrame) cancelAnimationFrame(this.marginFrame);
    this.marginFrame = requestAnimationFrame(() => {
      this.marginFrame = 0;
      this.applyMainScaleMargins(margins);
    });
  }

  /** The main price scale: its mode, auto fit, inversion and side (moving it moves every pane's scale; indicators follow). */
  setScale(change: { mode?: ScaleMode; auto?: boolean; invert?: boolean; side?: ScaleSide }): void {
    if (change.side && change.side !== this.side) {
      this.side = change.side;
      const desired = this.desiredMainMargins();
      this.appliedMargins = { ...desired };
      const margins = { scaleMargins: desired };
      this.host.chart.applyOptions({
        leftPriceScale: { visible: this.side === "left", ...margins },
        rightPriceScale: { visible: this.side === "right", ...margins },
      });
      this.host.getMain().applyOptions({ priceScaleId: this.side });
      const pricePane = this.host.getPricePane();
      this.host.chart.panes().forEach((_, index) => {
        if (index !== pricePane) {
          for (const side of ["left", "right"]) {
            this.host.chart.priceScale(side, index).applyOptions({ scaleMargins: SUBPANE_SCALE_MARGINS });
          }
        }
      });
    }
    if (change.mode) {
      this.scaleMode = change.mode;
      this.measured = change.mode === "percent" || change.mode === "indexed";
    }
    this.host.getMain().priceScale().applyOptions({
      ...(change.mode ? { mode: PRICE_SCALE_MODES[change.mode] } : {}),
      ...(change.auto === undefined ? {} : { autoScale: change.auto }),
      ...(change.invert === undefined ? {} : { invertScale: change.invert }),
    });
    this.measuredScale();
  }

  /** The scale the price pane's indicator outputs go on. */
  indicatorScale(): string { return this.measured ? MEASURED_SCALE : this.side; }

  /** A series put on the measured scale: the scale takes the main scale's price range (no margins, the same inversion),
      so a price is at the same height on both; the series' own fit goes into the main scale's. */
  measure(series: ISeriesApi<SeriesType, number>): void {
    this.measuredFits.set(series, null);
    series.applyOptions({
      autoscaleInfoProvider: (own: () => AutoscaleInfo | null) => {
        this.measuredFits.set(series, own());
        const main = this.host.getMain();
        const height = main.getPane().getHeight();
        const top = main.coordinateToPrice(0);
        const bottom = main.coordinateToPrice(height);
        return top === null || bottom === null
          ? null
          : { priceRange: { minValue: Math.min(top, bottom), maxValue: Math.max(top, bottom) } };
      },
    });
    this.measuredScale();
  }

  forgetSeries(series: ISeriesApi<SeriesType, number>): void {
    this.measuredFits.delete(series);
  }

  private measuredScale(): void {
    if (!this.measuredFits.size) return;
    this.host.chart.priceScale(MEASURED_SCALE, this.host.getPricePane()).applyOptions({
      scaleMargins: { top: 0, bottom: 0 },
      invertScale: this.host.getMain().priceScale().options().invertScale,
    });
  }

  /** The main scale fits the measured indicator outputs too, as it fits them on its own scale otherwise. Their fits are
      from the last frame (the main scale is fitted before overlays), which no one sees. */
  readonly mainAutoscale = (own: () => AutoscaleInfo | null): AutoscaleInfo | null => {
    const base = own();
    let range = base?.priceRange ?? null;
    if (this.measured) {
      for (const [series, fitOwn] of this.measuredFits) {
        const fit = series.options().visible ? fitOwn?.priceRange : null;
        if (fit) {
          range = range
            ? { minValue: Math.min(range.minValue, fit.minValue), maxValue: Math.max(range.maxValue, fit.maxValue) }
            : fit;
        }
      }
    }
    if (range && this.nonNegativePrice && this.scaleMode === "regular") {
      if (range.minValue < 0 && range.maxValue > 0) range = { minValue: 0, maxValue: range.maxValue };
      const desired = this.desiredMainMargins();
      const clamped = clampNonNegativeScaleMargins(range.minValue, range.maxValue, desired.top, desired.bottom, true);
      this.scheduleMainScaleMargins(clamped);
    }
    return range ? { ...base, priceRange: range } : base;
  };

  autoScale(): boolean { return this.host.getMain().priceScale().options().autoScale; }
}
