/* One pane's drawings as one series primitive: it paints every drawing of the pane, puts the
   focused drawing's anchors on both axes, and answers hit tests. `updateAllViews` runs several times per data update, so it
   only marks the geometry stale; geometry is built the first time a frame, an axis or a hit test needs it, off-screen
   drawings dropped (spike pitfall 2). Expensive bar-dependent runtime data (e.g. Volume Profile, Regression, AVWAP) is
   memoized per drawing and bars identity so pan/zoom/hover never recomputes it; heavy multi-bar drawings carry compact
   bounding-box hit regions so mousemove never scans hundreds of histogram rectangles. */
import type {
  IChartApiBase, IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesApi, ISeriesPrimitive, ISeriesPrimitiveAxisView,
  Logical, PrimitiveHoveredItem, SeriesAttachedParameter, SeriesType,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import { buildOverlayGeometry, buildOverlayRuntimeData, type OverlayGeometryFigure, type OverlayPixelPoint, type OverlayRuntimeData } from "../drawings/geometry";
import {
  anchorHandlesAtY,
  hitTestOverlayInteractionSurface,
  overlayControlHandles,
  overlayHandleCursor,
  positionEdgeSegments,
  type OverlayControlHandle,
  type OverlayHitRegion,
  type OverlayInteractionHit,
} from "../drawings/interactionGeometry";
import { overlayInteraction, type OverlayType } from "../drawings/registry";
import { POSITION_TOOLS } from "../drawings/defaults";
import { regressionValueAt, type AnchoredVwapPrefix } from "../drawings/statisticalOverlays";
import { volumeProfilePocPrice } from "../drawings/volumeProfile";
import type { Drawing, GeometryBar, OverlaySettings, Point } from "../drawings/types";
import { logicalToX, type TimeMap } from "./timeMap";
import { withAlpha, type ChartColors } from "./theme";
import { contrastInk, tokenValue } from "@talyx/sdk";

/** What the pointer is doing with one pane's drawings. `dragCursor` holds the active drag cursor even if the pointer
    leaves the shape (a position edge keeps its resize direction; whole-drawing drag keeps grabbing). */
export interface DrawingFocus {
  selected: string | null;
  hovered: string | null;
  hoveredHandle: string | null;
  dragging: boolean;
  dragCursor: string | null;
  /** True while a drawing tool is armed or a new drawing is being placed (suppresses hover/move cursor hijack). */
  drawing?: boolean;
}

export interface DrawingLayerContext {
  timeMap(): TimeMap;
  /** Bars as objects, built only when a drawing reads them (regression, anchored VWAP, volume profile, ranges). */
  geometryBars(): readonly GeometryBar[];
  formatTime(time: number): string;
  formatPrice(price: number): string;
  colors: ChartColors;
  /** Position size readouts: the value of one price unit, when the instrument says it. */
  pointValue: number | null;
  /** Optional pre-window VWAP accumulator prefix when an Anchored VWAP anchor precedes bars[0]. */
  avwapPrefix?(drawing: Drawing): AnchoredVwapPrefix | null;
}

interface Surface {
  drawing: Drawing;
  pixels: OverlayPixelPoint[];
  exactMask: readonly boolean[];
  figures: OverlayGeometryFigure[];
  handles: OverlayControlHandle[];
  hitRegions?: readonly OverlayHitRegion[];
}

interface CachedRuntime {
  tool: Drawing["tool"];
  pointsRef: Drawing["points"];
  settingsRef: Drawing["settings"];
  text: Drawing["text"];
  pointValue: number | null;
  barsRef: readonly GeometryBar[] | null;
  barsLength: number;
  barsFirstTime: number;
  barsLastTime: number;
  barsLastHigh: number;
  barsLastLow: number;
  barsLastClose: number;
  barsLastVolume: number | null;
  avwapPrefix: AnchoredVwapPrefix | null;
  signature: string | null;
  base: OverlayRuntimeData;
}

const READS_BARS = new Set(["regression_trend", "anchored_vwap", "volume_profile", "info_line", "measure", "date_range", "date_price_range", "trendline", "ray", "extended_line", "arrow"]);
/** TradingView's default Fibonacci level colours, as the nearest colours of the user palette. */
const LEVEL_COLORS: Record<string, string> = {
  "0": "--tx-user-palette-3", "0.236": "--tx-user-palette-5", "0.382": "--tx-user-palette-6", "0.5": "--tx-user-palette-8", "0.618": "--tx-user-palette-9",
  "0.786": "--tx-user-palette-11", "1": "--tx-user-palette-3", "1.618": "--tx-user-palette-12", "2.618": "--tx-user-palette-5", "3.618": "--tx-user-palette-13",
  "4.236": "--tx-user-palette-14",
};
const LEVEL_TOOLS = new Set(["fib", "fib_extension", "fib_channel", "gann_box", "gann_fan", "fib_time"]);
export const HIT_TOLERANCE = 5;
/** Control handle hit radius: matches the 6px hot circle + 1.5px stroke rim so outer clicks never fall through to body drag. */
export const HANDLE_HIT_TOLERANCE = 8;

function volumeProfileHitRegions(figures: readonly OverlayGeometryFigure[], pixels: readonly OverlayPixelPoint[]): OverlayHitRegion[] | undefined {
  if (pixels.length < 2) return undefined;
  let binMinX = Infinity, binMinY = Infinity, binMaxX = -Infinity, binMaxY = -Infinity;
  let hasBins = false;
  const regions: OverlayHitRegion[] = [];
  for (const figure of figures) {
    if (figure.type === "rect" && figure.key?.startsWith("bin:")) {
      const { x, y, width, height } = figure.attrs as { x: number; y: number; width: number; height: number };
      binMinX = Math.min(binMinX, x, x + width);
      binMaxX = Math.max(binMaxX, x, x + width);
      binMinY = Math.min(binMinY, y, y + height);
      binMaxY = Math.max(binMaxY, y, y + height);
      hasBins = true;
    } else if (figure.type === "line" && figure.key === "poc") {
      const coords = figure.attrs.coordinates as OverlayPixelPoint[] | undefined;
      if (coords && coords.length >= 2) {
        regions.push({
          minX: Math.min(coords[0].x, coords[1].x),
          maxX: Math.max(coords[0].x, coords[1].x),
          minY: Math.min(coords[0].y, coords[1].y),
          maxY: Math.max(coords[0].y, coords[1].y),
          figureKey: "poc",
        });
      }
    }
  }
  if (hasBins) {
    regions.unshift({ minX: binMinX, minY: binMinY, maxX: binMaxX, maxY: binMaxY, figureKey: "volume_profile" });
  }
  return regions.length ? regions : undefined;
}

export class DrawingLayer implements ISeriesPrimitive<number> {
  private chart!: IChartApiBase<number>;
  series!: ISeriesApi<SeriesType, number>;
  private request: () => void = () => undefined;
  private drawings: Drawing[] = [];
  private preview: Drawing | null = null;
  private surfaces: Surface[] = [];
  /** The magnet's preview point under the pointer before a tool's first click; painted, never hit-tested. */
  private anchor: OverlayPixelPoint | null = null;
  private stale = true;
  private priceViews: AxisLabel[] = [];
  private timeViews: AxisLabel[] = [];
  /** Per-drawing memoization of bar-dependent runtime computations (Volume Profile, Regression, AVWAP). */
  private readonly runtimeCache = new Map<string, CachedRuntime>();
  readonly focus: DrawingFocus = { selected: null, hovered: null, hoveredHandle: null, dragging: false, dragCursor: null, drawing: false };
  private readonly view: IPrimitivePaneView;

  constructor(private readonly context: DrawingLayerContext) {
    this.view = { zOrder: () => "top", renderer: () => { this.ensure(); return new DrawingRenderer(this.surfaces, this.focus, context.colors, this.anchor); } };
  }

  attached(param: SeriesAttachedParameter<number>) { this.chart = param.chart; this.series = param.series as ISeriesApi<SeriesType, number>; this.request = param.requestUpdate; }
  detached() {}
  updateAllViews() { this.stale = true; }
  paneViews() { return [this.view]; }
  priceAxisViews() { this.ensure(); return this.priceViews; }
  timeAxisViews() { this.ensure(); return this.timeViews; }

  /** The pane's drawings, in z-order; `preview` is a drawing being made or dragged (shown in place of its committed self). */
  show(drawings: Drawing[], preview: Drawing | null = this.preview): void {
    this.drawings = drawings; this.preview = preview; this.redraw();
  }
  setPreview(preview: Drawing | null): void { this.preview = preview; this.redraw(); }
  /** The magnet's preview point in pane pixels, or null to clear it. A repaint only: the geometry stays as it is. */
  setAnchor(pixel: OverlayPixelPoint | null): void {
    const next = pixel === null ? null : { x: Math.round(pixel.x), y: Math.round(pixel.y) };
    const same = next === null ? this.anchor === null : this.anchor !== null && this.anchor.x === next.x && this.anchor.y === next.y;
    if (same) return;
    this.anchor = next;
    this.request();
  }
  get previewDrawing(): Drawing | null { return this.preview; }
  drawing(id: string): Drawing | undefined { return this.preview?.id === id ? this.preview : this.drawings.find(item => item.id === id); }
  redraw(): void { this.stale = true; this.request(); }

  get width(): number { return this.chart.timeScale().width(); }
  get height(): number { try { return this.series ? this.series.getPane().getHeight() : 0; } catch { return 0; } }
  barSpacing(): number { return this.chart.timeScale().options().barSpacing; }

  toLogical(time: number): number | null {
    return this.context.timeMap().toLogical(time);
  }

  maxLogical(): number | null {
    return this.context.timeMap().maxLogical();
  }

  logicalAt(x: number): number | null {
    return this.chart.timeScale().coordinateToLogical(x);
  }

  priceAtY(y: number): number | null {
    return this.series.coordinateToPrice(y);
  }

  timeAtLogical(logical: number, clamped = false): number | null {
    const map = this.context.timeMap();
    return clamped ? map.toTimeClamped(logical) : map.toTime(logical);
  }

  snapTimeAtLogical(logical: number, clamped = false): number | null {
    const map = this.context.timeMap();
    return clamped ? map.snapTimeClamped(logical) : map.snapTime(logical);
  }

  toPixel(point: Point): OverlayPixelPoint | null {
    const logical = this.context.timeMap().toLogical(point.time);
    if (logical === null) return null;
    const x = logicalToX(this.chart.timeScale(), logical), y = this.series.priceToCoordinate(point.price);
    return x === null || y === null ? null : { x, y };
  }

  /** Exact pixel when covered, or an extrapolated future pixel when `point.time` extends past loaded calendar bars
      (still returning `null` if the price itself cannot be projected, e.g. non-positive price on a log scale). */
  toPixelProjected(point: Point): { pixel: OverlayPixelPoint; exact: boolean } | null {
    const exact = this.toPixel(point);
    if (exact !== null) return { pixel: exact, exact: true };
    const y = this.series.priceToCoordinate(point.price);
    if (y === null) return null;
    const map = this.context.timeMap();
    const projected = map.toLogicalProjected(point.time);
    if (projected === null) return null;
    const scale = this.chart.timeScale();
    let x = logicalToX(scale, projected.logical);
    if (x === null) {
      const maxLogical = map.maxLogical();
      const baseX = maxLogical !== null && Number.isFinite(maxLogical) ? logicalToX(scale, maxLogical) : null;
      if (baseX !== null && maxLogical !== null) {
        x = baseX + (projected.logical - maxLogical) * this.barSpacing();
      } else {
        x = this.width + 2;
      }
    }
    return { pixel: { x, y }, exact: false };
  }

  /** A pixel back to a point; the time lands on a whole bar (TradingView anchors to bars). */
  fromPixel(x: number, y: number): Point | null {
    const logical = this.chart.timeScale().coordinateToLogical(x), price = this.series.coordinateToPrice(y);
    if (logical === null || price === null) return null;
    const time = this.context.timeMap().snapTime(logical);
    return time === null ? null : { time, price };
  }

  /** Like `fromPixel`, but clamps the time to the furthest loaded calendar bar instead of returning null past the future edge. */
  fromPixelClamped(x: number, y: number): Point | null {
    const logical = this.chart.timeScale().coordinateToLogical(x), price = this.series.coordinateToPrice(y);
    if (logical === null || price === null) return null;
    const time = this.context.timeMap().snapTimeClamped(logical);
    return time === null ? null : { time, price };
  }

  /** The bar under a pixel, for the OHLC magnet. */
  barAt(x: number): GeometryBar | null {
    const logical = this.chart.timeScale().coordinateToLogical(x);
    if (logical === null) return null;
    const index = Math.round(logical), bars = this.context.geometryBars();
    return index >= 0 && index < bars.length ? bars[index] : null;
  }
  priceToY(price: number): number | null { return this.series.priceToCoordinate(price); }

  /** A volume profile's point of control, from the pane's own bars and the drawing's time range; null without volume in it.
      The drawing controller writes this back into the profile's two anchor prices when it is done placing or dragging. */
  volumeProfilePoc(tool: OverlayType, points: readonly Point[], settings?: OverlaySettings): number | null {
    if (tool !== "volume_profile") return null;
    return volumeProfilePocPrice(points.map(point => ({ timestamp: point.time, value: point.price })), this.context.geometryBars(), settings);
  }

  /** Topmost drawing under the pointer; the selected drawing's handles win. */
  hit(x: number, y: number): { drawing: Drawing; hit: OverlayInteractionHit } | null {
    this.ensure();
    const point = { x, y };
    const selected = this.surfaces.find(surface => surface.drawing.id === this.focus.selected);
    if (selected) {
      const hit = hitTestOverlayInteractionSurface({
        type: selected.drawing.tool,
        figures: selected.figures,
        handles: selected.handles,
        tolerance: 8,
        handleTolerance: HANDLE_HIT_TOLERANCE,
        hitRegions: selected.hitRegions,
      }, point);
      if (hit) return { drawing: selected.drawing, hit };
    }
    for (let index = this.surfaces.length - 1; index >= 0; index--) {
      const surface = this.surfaces[index];
      const hit = hitTestOverlayInteractionSurface({
        type: surface.drawing.tool,
        figures: surface.figures,
        handles: surface.drawing.id === this.focus.hovered ? surface.handles : [],
        tolerance: HIT_TOLERANCE,
        handleTolerance: HANDLE_HIT_TOLERANCE,
        hitRegions: surface.hitRegions,
      }, point);
      if (hit) return { drawing: surface.drawing, hit };
    }
    return null;
  }

  hitTest(x: number, y: number): PrimitiveHoveredItem | null {
    // While a drawing tool is armed or placing points, never hijack the crosshair cursor.
    if (this.focus.drawing) return null;
    // A drag holds the grabbed edge's own cursor under the pointer, even once the pointer leaves the drawing.
    if (this.focus.dragging && this.focus.dragCursor) {
      return { externalId: this.focus.selected ?? "", zOrder: "top", cursorStyle: this.focus.dragCursor };
    }
    const found = this.hit(x, y);
    if (!found) return null;
    const cursorStyle = found.hit.kind === "handle" ? overlayHandleCursor(found.hit.handle)
      : this.focus.dragging ? "grabbing" : "move";
    return { externalId: found.drawing.id, zOrder: "top", cursorStyle };
  }

  private ensure(): void {
    if (!this.stale) return;
    this.stale = false;
    const width = this.width, height = this.height, bounds = { width, height };
    const shown = this.preview ? [...this.drawings.filter(item => item.id !== this.preview!.id), this.preview] : this.drawings;
    const activeIds = new Set<string>();
    this.surfaces = [];
    for (const drawing of shown) {
      activeIds.add(drawing.id);
      if (!drawing.visible) continue;
      const exactPixels = drawing.points.map(point => this.toPixel(point));
      const hasNull = exactPixels.some(pixel => pixel === null);
      let placed: OverlayPixelPoint[];
      let exactMask: boolean[];
      if (!hasNull) {
        placed = exactPixels as OverlayPixelPoint[];
        exactMask = exactPixels.map(() => true);
      } else {
        const anyExact = exactPixels.some(pixel => pixel !== null);
        const bars = drawing.tool === "anchored_vwap" ? this.context.geometryBars() : null;
        const preWindowAvwap = Boolean(
          drawing.tool === "anchored_vwap"
          && bars
          && bars.length > 0
          && drawing.points.length > 0
          && drawing.points[0].time < bars[0].time,
        );
        if (!anyExact && drawing.tool !== "hline" && !preWindowAvwap) continue;
        const resolved: OverlayPixelPoint[] = [];
        exactMask = [];
        let ok = true;
        for (let index = 0; index < drawing.points.length; index++) {
          const exact = exactPixels[index];
          if (exact !== null) {
            resolved.push(exact);
            exactMask.push(true);
            continue;
          }
          const projected = this.toPixelProjected(drawing.points[index]);
          if (projected === null) {
            if (drawing.tool === "hline" || preWindowAvwap) {
              const y = this.series.priceToCoordinate(drawing.points[index].price);
              if (y !== null) { resolved.push({ x: 0, y }); exactMask.push(false); continue; }
              if (preWindowAvwap) { resolved.push({ x: 0, y: 0 }); exactMask.push(false); continue; }
            }
            ok = false;
            break;
          }
          resolved.push(projected.pixel);
          exactMask.push(projected.exact);
        }
        if (!ok) continue;
        placed = resolved;
      }
      const runtime = this.runtime(drawing);
      const figures = buildOverlayGeometry(drawing.tool, placed, bounds, runtime);
      if (!onScreen(figures, placed, width, height)) continue;
      // A volume profile's two anchors ride its point-of-control line while idle; dragging keeps them under the pointer.
      const pocY = drawing.tool === "volume_profile" && !this.focus.dragging ? runtime.projectedVolumeProfile?.poc ?? null : null;
      const handles = anchorHandlesAtY(overlayControlHandles(drawing.tool, placed), pocY);
      const hitRegions = drawing.tool === "volume_profile" ? volumeProfileHitRegions(figures, placed) : undefined;
      this.surfaces.push({ drawing, pixels: placed, exactMask, figures, handles, hitRegions });
    }
    for (const id of this.runtimeCache.keys()) {
      if (!activeIds.has(id)) this.runtimeCache.delete(id);
    }
    this.axisViews();
  }

  private baseRuntime(drawing: Drawing, bars: readonly GeometryBar[], readsBars: boolean): OverlayRuntimeData {
    const pointValue = this.context.pointValue;
    const firstBar = readsBars && bars.length > 0 ? bars[0] : null;
    const lastBar = readsBars && bars.length > 0 ? bars[bars.length - 1] : null;
    const barsLength = readsBars ? bars.length : 0;
    const barsFirstTime = firstBar ? firstBar.time : Number.NaN;
    const barsLastTime = lastBar ? lastBar.time : Number.NaN;
    const barsLastHigh = lastBar ? lastBar.high : Number.NaN;
    const barsLastLow = lastBar ? lastBar.low : Number.NaN;
    const barsLastClose = lastBar ? lastBar.close : Number.NaN;
    const barsLastVolume = lastBar ? lastBar.volume : null;
    const avwapPrefix = drawing.tool === "anchored_vwap" ? (this.context.avwapPrefix?.(drawing) ?? null) : null;
    const cached = this.runtimeCache.get(drawing.id);
    const sameBars = !readsBars || (
      cached !== undefined
      && cached.barsRef === bars
      && cached.barsLength === barsLength
      && Object.is(cached.barsFirstTime, barsFirstTime)
      && Object.is(cached.barsLastTime, barsLastTime)
      && Object.is(cached.barsLastHigh, barsLastHigh)
      && Object.is(cached.barsLastLow, barsLastLow)
      && Object.is(cached.barsLastClose, barsLastClose)
      && Object.is(cached.barsLastVolume, barsLastVolume)
      && cached.avwapPrefix === avwapPrefix
    );
    if (
      cached
      && sameBars
      && cached.tool === drawing.tool
      && cached.pointsRef === drawing.points
      && cached.settingsRef === drawing.settings
      && cached.text === drawing.text
      && cached.pointValue === pointValue
    ) {
      return cached.base;
    }
    const signature = JSON.stringify([drawing.tool, drawing.points, drawing.text ?? null, drawing.settings, pointValue]);
    if (cached && sameBars && (cached.signature ??= JSON.stringify([cached.tool, cached.pointsRef, cached.text ?? null, cached.settingsRef, cached.pointValue])) === signature) {
      cached.pointsRef = drawing.points;
      cached.settingsRef = drawing.settings;
      cached.text = drawing.text;
      cached.pointValue = pointValue;
      return cached.base;
    }
    const points = drawing.points.map(point => ({ timestamp: point.time, value: point.price }));
    const base = buildOverlayRuntimeData(
      drawing.tool, points, bars, drawing.text ?? undefined, drawing.settings, pointValue, avwapPrefix,
    );
    this.runtimeCache.set(drawing.id, {
      tool: drawing.tool,
      pointsRef: drawing.points,
      settingsRef: drawing.settings,
      text: drawing.text,
      pointValue,
      barsRef: readsBars ? bars : null,
      barsLength,
      barsFirstTime,
      barsLastTime,
      barsLastHigh,
      barsLastLow,
      barsLastClose,
      barsLastVolume,
      avwapPrefix,
      signature,
      base,
    });
    return base;
  }

  private runtime(drawing: Drawing): OverlayRuntimeData {
    const readsBars = READS_BARS.has(drawing.tool);
    const bars = readsBars ? this.context.geometryBars() : [];
    const base = this.baseRuntime(drawing, bars, readsBars);
    const runtime: OverlayRuntimeData = { ...base, selected: drawing.id === this.focus.selected, style: drawing.style };
    const scale = this.chart.timeScale();
    if (runtime.levelValues) {
      runtime.projectedLevels = runtime.levelValues.map(value => {
        const y = this.series.priceToCoordinate(value);
        return y === null ? null : { x: 0, y };
      });
    }
    if (drawing.tool === "anchored_vwap") {
      const curve = (base.anchoredVwap ?? []).flatMap(point => {
        if (point.value === null) return [];
        const x = scale.logicalToCoordinate(point.dataIndex as Logical), y = this.series.priceToCoordinate(point.value);
        return x === null || y === null ? [] : [{ x, y }];
      });
      runtime.projectedCurve = curve;
    }
    if (runtime.volumeProfile) {
      const profile = runtime.volumeProfile;
      // Preserve null from priceToCoordinate (e.g. non-positive prices on log scale) so geometry skips unprojectable bins.
      const y = (price: number) => this.series.priceToCoordinate(price);
      runtime.projectedVolumeProfile = {
        bins: profile.bins.map(bin => ({ top: y(bin.high), bottom: y(bin.low) })),
        poc: y(profile.pocPrice),
        valueAreaTop: y(profile.valueAreaHigh),
        valueAreaBottom: y(profile.valueAreaLow),
      };
    }
    const result = runtime.regression;
    if (result) {
      const range = scale.getVisibleLogicalRange();
      const end = result.settings.extendRight && range ? Math.max(result.toIndex, Math.ceil(range.to)) : result.toIndex;
      const segment = (offset: number): [OverlayPixelPoint, OverlayPixelPoint] | null => {
        const startX = scale.logicalToCoordinate(result.fromIndex as Logical);
        const endX = scale.logicalToCoordinate(end as Logical);
        const startY = this.series.priceToCoordinate(regressionValueAt(result, result.fromIndex) + offset);
        const endY = this.series.priceToCoordinate(regressionValueAt(result, end) + offset);
        if (startX === null || endX === null || startY === null || endY === null) return null;
        return [{ x: startX, y: startY }, { x: endX, y: endY }];
      };
      const baseSegment = segment(0);
      if (baseSegment) {
        const upperSegment = result.settings.upperEnabled ? segment(result.sigma * result.settings.upperDeviation) : null;
        const lowerSegment = result.settings.lowerEnabled ? segment(-result.sigma * result.settings.lowerDeviation) : null;
        runtime.projectedRegression = {
          base: baseSegment,
          ...(upperSegment ? { upper: upperSegment } : {}),
          ...(lowerSegment ? { lower: lowerSegment } : {}),
        };
      }
    }
    return runtime;
  }

  /** Every anchor of the focused drawing on both axes, like TradingView; horizontal lines always show their price. */
  private axisViews(): void {
    this.priceViews = []; this.timeViews = [];
    const focus = this.focus.selected ?? this.focus.hovered;
    const placedY: number[] = [];
    for (const surface of this.surfaces) {
      const { drawing } = surface, focused = drawing.id === focus;
      const horizontal = drawing.tool === "hline" || drawing.tool === "horizontal_ray";
      if (!focused && !(horizontal && drawing.settings.showPriceLabels !== false)) continue;
      const back = focused ? this.context.colors.accent : drawing.style.color ?? this.context.colors.series[0];
      // A continuous stroke holds hundreds of samples: like its two anchors, only its ends are labelled on the axes.
      const labelled = overlayInteraction(drawing.tool) === "continuous" && drawing.points.length > 2
        ? [0, drawing.points.length - 1]
        : drawing.points.map((_, index) => index);
      for (const index of labelled) {
        const point = drawing.points[index];
        const y = this.series.priceToCoordinate(point.price);
        if (y === null || placedY.some(prev => Math.abs(prev - y) < 18)) continue;
        placedY.push(y);
        this.priceViews.push(new AxisLabel(y, this.context.formatPrice(point.price), back));
      }
      if (focused && !horizontal) for (const index of labelled) {
        if (!surface.exactMask[index]) continue;
        this.timeViews.push(new AxisLabel(surface.pixels[index].x, this.context.formatTime(drawing.points[index].time), back));
      }
    }
  }
}

export function onScreen(figures: OverlayGeometryFigure[], pixels: OverlayPixelPoint[], width: number, height: number): boolean {
  if (pixels.some(point => point.x >= -50 && point.x <= width + 50 && point.y >= -50 && point.y <= height + 50)) return true;
  // A line or rect crossing the screen with anchors outside still shows: keep anything whose bounding box intersects viewport.
  for (const figure of figures) {
    if (figure.type === "rect") {
      const { x, y, width: w, height: h } = figure.attrs as { x: number; y: number; width: number; height: number };
      const left = Math.min(x, x + w), right = Math.max(x, x + w);
      const top = Math.min(y, y + h), bottom = Math.max(y, y + h);
      if (right >= 0 && left <= width && bottom >= 0 && top <= height) return true;
      continue;
    }
    if (figure.type === "circle") {
      const { x, y, r } = figure.attrs as { x: number; y: number; r: number };
      if (x + r >= 0 && x - r <= width && y + r >= 0 && y - r <= height) return true;
      continue;
    }
    const coordinates = (figure.attrs.coordinates as OverlayPixelPoint[] | undefined) ?? [{ x: Number(figure.attrs.x), y: Number(figure.attrs.y) }];
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const point of coordinates) { minX = Math.min(minX, point.x); maxX = Math.max(maxX, point.x); minY = Math.min(minY, point.y); maxY = Math.max(maxY, point.y); }
    if (maxX >= 0 && minX <= width && maxY >= 0 && minY <= height) return true;
  }
  return false;
}

class AxisLabel implements ISeriesPrimitiveAxisView {
  constructor(private readonly at: number, private readonly label: string, private readonly back: string) {}
  coordinate() { return this.at; }
  text() { return this.label; }
  textColor() { return contrastInk(this.back); }
  backColor() { return this.back; }
  visible() { return true; }
  tickVisible() { return true; }
}

const DASHES = { dashed: [6, 4], dotted: [1.5, 3] } as const;

class DrawingRenderer implements IPrimitivePaneRenderer {
  constructor(
    private readonly surfaces: Surface[],
    private readonly focus: DrawingFocus,
    private readonly colors: ChartColors,
    private readonly anchor: OverlayPixelPoint | null = null,
  ) {}

  draw(target: CanvasRenderingTarget2D) {
    target.useMediaCoordinateSpace(({ context }) => {
      context.save();
      context.lineCap = "round"; context.lineJoin = "round";
      for (const surface of this.surfaces) this.paint(context, surface);
      if (this.anchor) this.paintAnchor(context, this.anchor);
      context.restore();
    });
  }

  /** The magnet's snapped point: a small accent ring with a one-pixel dot, pixel-aligned so it stays crisp at any zoom. */
  private paintAnchor(context: CanvasRenderingContext2D, at: OverlayPixelPoint) {
    const x = Math.round(at.x), y = Math.round(at.y);
    context.save();
    context.setLineDash([]);
    context.beginPath(); context.arc(x + 0.5, y + 0.5, 4, 0, Math.PI * 2);
    context.lineWidth = 1.5; context.strokeStyle = this.colors.accent; context.stroke();
    context.fillStyle = this.colors.accent; context.fillRect(x, y, 1, 1);
    context.restore();
  }

  private paint(context: CanvasRenderingContext2D, surface: Surface) {
    const { drawing, figures, handles } = surface;
    const style = drawing.style;
    const color = style.color ?? this.colors.series[0];
    const width = style.lineWidth ?? (drawing.tool === "fib" || drawing.tool === "fib_extension" ? 1 : 2);
    const fill = style.fillColor ?? color, opacity = style.fillOpacity ?? 0.15;
    const levelled = LEVEL_TOOLS.has(drawing.tool);
    for (const figure of figures) {
      const styles = figure.styles ?? {};
      const level = levelled && figure.key ? /^(?:level|background):(.+)$/.exec(figure.key)?.[1] : undefined;
      const stroke = (styles.color as string | undefined) ?? (level !== undefined && LEVEL_COLORS[level] ? tokenValue(LEVEL_COLORS[level]) : color);
      const figureOpacity = typeof styles.opacity === "number" ? styles.opacity : undefined;
      context.strokeStyle = stroke;
      context.lineWidth = (styles.size as number | undefined) ?? width;
      const dashed = styles.style === "dashed" ? (styles.dashedValue as number[] | undefined) ?? DASHES.dashed : style.lineStyle && style.lineStyle !== "solid" ? DASHES[style.lineStyle] : [];
      context.setLineDash(dashed as number[]);
      switch (figure.type) {
        case "line": {
          const points = figure.attrs.coordinates as OverlayPixelPoint[];
          context.beginPath();
          points.forEach((point, index) => index ? context.lineTo(point.x, point.y) : context.moveTo(point.x, point.y));
          context.stroke();
          break;
        }
        case "polygon": {
          const points = figure.attrs.coordinates as OverlayPixelPoint[];
          context.beginPath();
          points.forEach((point, index) => index ? context.lineTo(point.x, point.y) : context.moveTo(point.x, point.y));
          context.closePath();
          if (drawing.tool === "brush") {
            context.fillStyle = color;
            context.fill();
          } else if (drawing.tool === "highlighter") {
            const highlighterColor = style.color ?? style.fillColor ?? (styles.color as string | undefined) ?? color;
            context.fillStyle = style.color || style.fillColor
              ? withAlpha(highlighterColor, figureOpacity ?? style.fillOpacity ?? 0.35)
              : (styles.color as string | undefined) ?? withAlpha(highlighterColor, figureOpacity ?? style.fillOpacity ?? 0.35);
            context.fill();
          } else {
            context.fillStyle = (styles.color as string | undefined) ?? withAlpha(fill, figureOpacity ?? opacity);
            context.fill();
            context.stroke();
          }
          break;
        }
        case "rect": {
          const { x, y, width: w, height: h } = figure.attrs as { x: number; y: number; width: number; height: number };
          const backColor = level !== undefined ? (LEVEL_COLORS[level] ? tokenValue(LEVEL_COLORS[level]) : fill) : (styles.color as string | undefined) ?? fill;
          if (styles.style !== "stroke") { context.fillStyle = withAlpha(backColor, figureOpacity ?? (level !== undefined ? 0.12 : opacity)); context.fillRect(x, y, w, h); }
          if (level === undefined && styles.stroke !== false) context.strokeRect(x, y, w, h);
          break;
        }
        case "circle": {
          const { x, y, r } = figure.attrs as { x: number; y: number; r: number };
          context.beginPath(); context.arc(x, y, r, 0, Math.PI * 2); context.fillStyle = color; context.fill();
          break;
        }
        case "text": {
          const { x, y, text, align, baseline, angle } = figure.attrs as { x: number; y: number; text: string; align?: CanvasTextAlign; baseline?: CanvasTextBaseline; angle?: number };
          context.font = `${style.fontStyle === "italic" ? "italic " : ""}${style.fontWeight ?? 400} ${style.fontSize ?? 12}px ${this.colors.font}`;
          context.fillStyle = (styles.color as string | undefined) ?? style.textColor ?? stroke;
          context.textAlign = align ?? "left"; context.textBaseline = baseline ?? "bottom";
          // A line's text turns with the line about its anchor.
          context.save(); context.translate(x, y); context.rotate(angle ?? 0);
          context.fillText(text, 0, 0);
          context.restore();
          break;
        }
      }
    }
    context.setLineDash([]);
    const focused = drawing.id === this.focus.selected || drawing.id === this.focus.hovered;
    if (!focused) return;
    if (POSITION_TOOLS.has(drawing.tool)) { this.paintPositionEdges(context, surface); return; }
    for (const handle of handles) {
      const hot = drawing.id === this.focus.hovered && this.focus.hoveredHandle === handle.id;
      context.beginPath(); context.arc(handle.point.x, handle.point.y, hot ? 6 : 5, 0, Math.PI * 2);
      context.fillStyle = hot ? this.colors.accent : this.colors.handleFill; context.fill();
      context.lineWidth = 1.5; context.strokeStyle = this.colors.accent; context.stroke();
    }
  }

  /** A position tool outlines its five draggable edges (target, stop, entry, left, right), highlighting the hovered edge. */
  private paintPositionEdges(context: CanvasRenderingContext2D, { drawing, pixels }: Surface) {
    const lines = positionEdgeSegments(pixels);
    if (!lines) return;
    const hot = drawing.id === this.focus.hovered ? this.focus.hoveredHandle : null;
    context.setLineDash([]);
    for (const edge of ["top", "bottom", "entry", "left", "right"] as const) {
      const [start, end] = lines[edge], hovered = hot === `derived:edge:${edge}`;
      context.beginPath(); context.moveTo(start.x, start.y); context.lineTo(end.x, end.y);
      context.lineWidth = hovered ? 2 : 1;
      context.strokeStyle = hovered ? this.colors.accent : withAlpha(this.colors.accent, 0.45);
      context.stroke();
    }
  }
}
