/* Canvas pieces for Pine outputs the engine has no series for:
   - BandFill: `fill()` between two plots or hlines, a custom series so the price scale and conflation include it;
   - BarBackground: `bgcolor()` columns behind the series;
   - PineDrawings: `line`, `label`, `box`, `polyline`, `linefill` and `table` objects of one indicator. */
import {
  customSeriesDefaultOptions, PriceScaleMode,
  type CustomData, type CustomSeriesOptions, type CustomSeriesWhitespaceData, type IChartApiBase, type ICustomSeriesPaneRenderer, type ICustomSeriesPaneView,
  type IPrimitivePaneRenderer, type IPrimitivePaneView, type ISeriesApi, type ISeriesPrimitive, type Logical, type PaneRendererCustomData,
  type PriceToCoordinateConverter, type SeriesAttachedParameter, type SeriesType,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import { contrastInk, tokenValue } from "@talyx/sdk";
import type { TimeMap } from "./timeMap";

/** The script's na colour in meta records and colour rows (the worker's encoding): that output, or that bar of it, draws
    nothing (Pine). */
export const NA_COLOR = "na";
/** PyneCore writes colours as `#RRGGBBAA` (alpha 255 opaque). Read every frame for every drawing, so each is read once.
    na is no colour. */
const COLORS = new Map<string, string>();
export function pineColor(value: string | null | undefined): string | null {
  if (!value || value === NA_COLOR) return null;
  if (value.length !== 9) return value;
  let color = COLORS.get(value);
  if (color === undefined) {
    const alpha = parseInt(value.slice(7, 9), 16) / 255;
    color = `rgba(${parseInt(value.slice(1, 3), 16)}, ${parseInt(value.slice(3, 5), 16)}, ${parseInt(value.slice(5, 7), 16)}, ${Math.round(alpha * 1000) / 1000})`;
    // Gradients make many colours; the map starts over rather than grow without end.
    if (COLORS.size >= 4096) COLORS.clear();
    COLORS.set(value, color);
  }
  return color;
}

/** The script's colour for one part of an output on one row: the row's own while the colour varies (`row` is its entry in
    the output's colour column: a colour, NA_COLOR, a list of parts, or null), else the meta's (`fallback`). */
export function scriptColor(row: unknown, fallback: string | undefined, part = 0): string | undefined {
  const own = (Array.isArray(row) ? row[part] : row) as string | null | undefined;
  return own ?? fallback;
}

/** What a row of an output is drawn in: nothing (null) where the script's colour is na; else the colour the user chose
    for the output, the whole output in it; else the script's (undefined when it names none). Reset to defaults clears the
    user's, and the script's colours, per bar too, come back. */
export function drawnColor(user: string | null | undefined, script: string | undefined): string | null | undefined {
  if (script === NA_COLOR) return null;
  return user ?? pineColor(script) ?? undefined;
}

// ── fill ─────────────────────────────────────────────────────────────────

export interface BandPoint extends CustomData<number> {
  a: number;
  b: number;
  fill: string;
  logical?: number;
}
export interface BandOptions extends CustomSeriesOptions { fillColor: string; fillgaps: boolean }

export class BandFill implements ICustomSeriesPaneView<number, BandPoint, BandOptions> {
  private data: PaneRendererCustomData<number, BandPoint> | null = null;
  private options: BandOptions | null = null;
  renderer(): ICustomSeriesPaneRenderer { return { draw: (target, toY) => this.draw(target, toY) }; }
  update(data: PaneRendererCustomData<number, BandPoint>, options: BandOptions) {
    this.data = data;
    this.options = options;
  }
  priceValueBuilder(point: BandPoint) {
    const low = Math.min(point.a, point.b), high = Math.max(point.a, point.b);
    return [low, high, (low + high) / 2];
  }
  isWhitespace(point: BandPoint | CustomSeriesWhitespaceData<number>): point is CustomSeriesWhitespaceData<number> {
    return (point as BandPoint).a === undefined;
  }
  defaultOptions(): BandOptions {
    return {
      ...customSeriesDefaultOptions,
      fillColor: tokenValue("--tx-clear"),
      fillgaps: false,
      lastValueVisible: false,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
    } as BandOptions;
  }
  private draw(target: CanvasRenderingTarget2D, toY: PriceToCoordinateConverter) {
    const data = this.data;
    if (!data?.visibleRange || !data.bars.length) return;
    const visFrom = data.visibleRange.from, visTo = data.visibleRange.to;
    if (visTo <= visFrom) return;
    const fillgaps = this.options?.fillgaps === true;
    const bars = data.bars, spacing = data.barSpacing;
    const xAt = (idx: number): number => {
      if (idx < visFrom) return bars[visFrom].x - (visFrom - idx) * spacing;
      if (idx >= visTo) return bars[visTo - 1].x + (idx - (visTo - 1)) * spacing;
      return bars[idx].x;
    };
    const maxStep = Math.max(1, data.conflationFactor ?? 1);
    target.useBitmapCoordinateSpace(({ context, horizontalPixelRatio: hr, verticalPixelRatio: vr }) => {
      const end = Math.min(bars.length - 1, visTo);
      // Batch contiguous same-color segments into one polygon path so zoomed-out charts issue O(color-runs) fills instead of O(bars).
      let runColor: string | null = null;
      const runTopX: number[] = [];
      const runTopY: number[] = [];
      const runBotX: number[] = [];
      const runBotY: number[] = [];
      const flushRun = () => {
        if (runColor === null || runTopX.length < 2) {
          runColor = null;
          runTopX.length = 0;
          runTopY.length = 0;
          runBotX.length = 0;
          runBotY.length = 0;
          return;
        }
        context.fillStyle = runColor;
        context.beginPath();
        context.moveTo(runTopX[0], runTopY[0]);
        for (let i = 1; i < runTopX.length; i++) context.lineTo(runTopX[i], runTopY[i]);
        for (let i = runBotX.length - 1; i >= 0; i--) context.lineTo(runBotX[i], runBotY[i]);
        context.closePath();
        context.fill();
        runColor = null;
        runTopX.length = 0;
        runTopY.length = 0;
        runBotX.length = 0;
        runBotY.length = 0;
      };
      const pushSegment = (ax: number, aa: number, ab: number, bx: number, ba: number, bb: number, color: string) => {
        const axp = ax * hr, bxp = bx * hr, aap = aa * vr, abp = ab * vr, bap = ba * vr, bbp = bb * vr;
        const canContinue = runColor === color
          && runTopX.length > 0
          && runTopX[runTopX.length - 1] === axp
          && runTopY[runTopY.length - 1] === aap
          && runBotY[runBotY.length - 1] === abp;
        if (!canContinue) {
          flushRun();
          runColor = color;
          runTopX.push(axp, bxp);
          runTopY.push(aap, bap);
          runBotX.push(axp, bxp);
          runBotY.push(abp, bbp);
        } else {
          runTopX.push(bxp);
          runTopY.push(bap);
          runBotX.push(bxp);
          runBotY.push(bbp);
        }
      };

      if (!fillgaps) {
        // Default Pine behavior: break fill cleanly on any na/whitespace or non-adjacent logical index.
        const start = Math.max(1, visFrom);
        for (let index = start; index <= end; index++) {
          const first = bars[index - 1].originalData as Partial<BandPoint> | undefined;
          const second = bars[index].originalData as Partial<BandPoint> | undefined;
          if (!first || !second || first.a === undefined || second.a === undefined) { flushRun(); continue; }
          if (first.logical !== undefined && second.logical !== undefined) {
            const delta = second.logical - first.logical;
            if (delta < 1 || delta > maxStep) { flushRun(); continue; }
          }
          const ax = xAt(index - 1), bx = xAt(index);
          const aa = toY(first.a), ab = toY(first.b!), ba = toY(second.a), bb = toY(second.b!);
          if (aa === null || ab === null || ba === null || bb === null) { flushRun(); continue; }
          pushSegment(ax, aa, ab, bx, ba, bb, second.fill!);
        }
        flushRun();
        return;
      }
      // fillgaps=true: bridge across na gaps using exact logical spacing (never reading stale bar.x).
      let prevIdx = -1;
      for (let i = visFrom - 1; i >= 0; i--) {
        const d = bars[i].originalData as Partial<BandPoint> | undefined;
        if (d && d.a !== undefined) { prevIdx = i; break; }
      }
      for (let index = visFrom; index <= end; index++) {
        const second = bars[index].originalData as Partial<BandPoint> | undefined;
        if (!second || second.a === undefined) continue;
        if (prevIdx >= 0) {
          const first = bars[prevIdx].originalData as Partial<BandPoint>;
          const bx = xAt(index);
          const ax = prevIdx < visFrom
            ? bx - ((second.logical !== undefined && first.logical !== undefined) ? (second.logical - first.logical) : (index - prevIdx)) * spacing
            : xAt(prevIdx);
          const aa = toY(first.a!), ab = toY(first.b!), ba = toY(second.a), bb = toY(second.b!);
          if (aa !== null && ab !== null && ba !== null && bb !== null) {
            pushSegment(ax, aa, ab, bx, ba, bb, second.fill!);
          } else {
            flushRun();
          }
        }
        prevIdx = index;
      }
      flushRun();
    });
  }
}

// ── bgcolor ──────────────────────────────────────────────────────────────

export class BarBackground implements ISeriesPrimitive<number> {
  private chart!: IChartApiBase<number>;
  requestUpdate: () => void = () => undefined;
  constructor(private readonly colorAt: (index: number) => string | null, private readonly count: () => number) {}
  attached(param: SeriesAttachedParameter<number>) { this.chart = param.chart; this.requestUpdate = param.requestUpdate; }
  paneViews(): IPrimitivePaneView[] {
    return [{ zOrder: () => "bottom", renderer: () => ({ draw: () => undefined, drawBackground: target => this.draw(target) }) as IPrimitivePaneRenderer }];
  }
  private draw(target: CanvasRenderingTarget2D) {
    const scale = this.chart.timeScale(), range = scale.getVisibleLogicalRange();
    if (!range) return;
    const spacing = scale.options().barSpacing;
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      const start = Math.max(0, Math.floor(range.from));
      const last = Math.min(this.count() - 1, Math.ceil(range.to));
      const half = spacing / 2;
      let runColor: string | null = null;
      let runLeft = 0;
      let runRight = 0;
      const flush = () => {
        if (runColor !== null && runRight > runLeft) {
          context.fillStyle = runColor;
          context.fillRect(runLeft, 0, runRight - runLeft, mediaSize.height);
        }
        runColor = null;
      };
      for (let index = start; index <= last; index++) {
        const color = this.colorAt(index);
        if (!color) { flush(); continue; }
        const x = scale.logicalToCoordinate(index as Logical);
        if (x === null) { flush(); continue; }
        const left = x - half;
        const right = x + half;
        if (color === runColor && left <= runRight + 0.5) {
          runRight = Math.max(runRight, right);
        } else {
          flush();
          runColor = color;
          runLeft = left;
          runRight = right;
        }
      }
      flush();
    });
  }
}

// ── line / label / box / polyline / linefill / table ─────────────────────

export interface PineLine { id: number; x1: number | null; y1: number | null; x2: number | null; y2: number | null; xloc: string; extend: string; color: string | null; style: string; width: number; force_overlay?: boolean }
export interface PineLabel { id: number; x: number | null; y: number | null; text: string; xloc: string; yloc: string; color: string | null; style: string; textcolor: string | null; size: string; textalign: string; tooltip?: string | null; force_overlay?: boolean }
export interface PineLabelHit { label: PineLabel; tooltip: string; x: number; y: number; left: number; top: number; right: number; bottom: number }
export interface PineBox { id: number; left: number | null; top: number | null; right: number | null; bottom: number | null; xloc: string; extend: string; border_color: string | null; border_width: number; border_style: string; bgcolor: string | null; text: string; text_color: string | null; text_halign: string; text_valign: string; force_overlay?: boolean }
export interface PinePolyline { id: number; points: { index: number | null; time: number | null; price: number | null }[]; closed: boolean; xloc: string; line_color: string | null; fill_color: string | null; line_style: string; line_width: number; force_overlay?: boolean }
export interface PineLinefill { id: number; color: string | null; line1_state: PineLine; line2_state: PineLine }
export interface PineTableCell { col: number; row: number; text: string; text_color: string | null; bgcolor: string | null; text_halign: string; text_valign?: string; text_size?: string | number; merge?: [number, number, number, number] }
export interface PineTable { id: number; position: string; columns: number; rows: number; bgcolor: string | null; frame_color: string | null; frame_width: number; border_color: string | null; border_width: number; cells: PineTableCell[]; force_overlay?: boolean }
export interface PineDrawingSet { lines: PineLine[]; labels: PineLabel[]; boxes: PineBox[]; polylines: PinePolyline[]; linefills: PineLinefill[]; tables: PineTable[] }
/** Per family, the drawings made or changed since the last step and the ids gone. */
export type PineDrawingChanges = Partial<{ [Family in keyof PineDrawingSet]: { set: PineDrawingSet[Family]; drop: number[] } }>;

/** `set` with `changes` folded in, as a new set: a changed drawing keeps its place, a new one goes on top. */
export function withDrawingChanges(set: PineDrawingSet, changes: PineDrawingChanges): PineDrawingSet {
  const next = { ...set };
  for (const [family, change] of Object.entries(changes) as [keyof PineDrawingSet, { set: { id: number }[]; drop: number[] }][]) {
    const items = new Map<number, { id: number }>(next[family].map(item => [item.id, item]));
    for (const item of change.set) items.set(item.id, item);
    for (const id of change.drop) items.delete(id);
    (next[family] as { id: number }[]) = [...items.values()];
  }
  return next;
}

const TEXT_SIZES: Record<string, number> = { tiny: 9, small: 10, normal: 12, auto: 12, large: 15, huge: 20 };
const DASH: Record<string, number[]> = { dashed: [6, 4], dotted: [1, 3] };

export class PineDrawings implements ISeriesPrimitive<number> {
  private chart!: IChartApiBase<number>;
  private series!: ISeriesApi<SeriesType, number>;
  private labelHits: PineLabelHit[] = [];
  requestUpdate: () => void = () => undefined;
  /** `behind`: Pine's `behind_chart` on the price pane, the drawings under the bars (tables stay on top). */
  constructor(
    private set: PineDrawingSet,
    private readonly timeMap: () => TimeMap,
    private readonly font: string,
    private readonly behind: boolean,
    private readonly textColor: () => string = () => tokenValue("--tx-text"),
    private readonly barIndexOffset: () => number = () => 0,
  ) {}
  attached(param: SeriesAttachedParameter<number>) { this.chart = param.chart; this.series = param.series as ISeriesApi<SeriesType, number>; this.requestUpdate = param.requestUpdate; }
  replace(set: PineDrawingSet) { this.set = set; this.labelHits = []; this.requestUpdate(); }

  /** Hit-test rendered Pine labels with non-empty tooltips in reverse z-order (topmost label first). */
  hitLabel(x: number, y: number): PineLabelHit | null {
    for (let index = this.labelHits.length - 1; index >= 0; index--) {
      const box = this.labelHits[index];
      if (x >= box.left && x <= box.right && y >= box.top && y <= box.bottom) return box;
    }
    return null;
  }

  private isLineTrimmed(line: PineLine): boolean {
    if (line.xloc === "bar_time" || line.extend === "right" || line.extend === "both") return false;
    const offset = this.barIndexOffset();
    return line.x1 !== null && line.x2 !== null && (line.x1 - offset) < 0 && (line.x2 - offset) < 0;
  }

  private isBoxTrimmed(box: PineBox): boolean {
    if (box.xloc === "bar_time" || box.extend === "right" || box.extend === "both") return false;
    const offset = this.barIndexOffset();
    return box.left !== null && box.right !== null && Math.max(box.left - offset, box.right - offset) < 0;
  }

  private isLabelTrimmed(label: PineLabel): boolean {
    if (label.xloc === "bar_time") return false;
    return label.x !== null && (label.x - this.barIndexOffset()) < 0;
  }

  /** Prices the drawings reach, for the price scale of a pane that has nothing else. */
  priceRange(): { min: number; max: number } | null {
    const prices = [
      ...this.set.lines.filter(line => !this.isLineTrimmed(line)).flatMap(line => [line.y1, line.y2]),
      ...this.set.boxes.filter(box => !this.isBoxTrimmed(box)).flatMap(box => [box.top, box.bottom]),
      ...this.set.labels.filter(label => !this.isLabelTrimmed(label)).map(label => label.y),
      ...this.set.polylines.flatMap(polyline => polyline.points.map(point => point.price)),
    ].filter((price): price is number => price !== null);
    return prices.length ? { min: Math.min(...prices), max: Math.max(...prices) } : null;
  }

  paneViews(): IPrimitivePaneView[] {
    if (!this.behind) return [{ zOrder: () => "normal", renderer: () => ({ draw: target => { this.draw(target); this.drawTables(target); } }) }];
    return [
      { zOrder: () => "bottom", renderer: () => ({ draw: () => undefined, drawBackground: target => this.draw(target) }) as IPrimitivePaneRenderer },
      { zOrder: () => "normal", renderer: () => ({ draw: target => this.drawTables(target) }) },
    ];
  }

  /** `bar_index` counts rows from the indicator's start minus `barIndexOffset`; `bar_time` goes through the time map. */
  private logicalX(x: number | null, xloc: string): number | null {
    if (x === null) return null;
    return xloc === "bar_time" ? this.timeMap().toLogical(x) : x - this.barIndexOffset();
  }
  private y(price: number | null): number | null { return price === null ? null : this.toY(price); }

  /** The pane's scales as straight lines, read once a frame. The engine's price conversion reads the whole price scale
      on every call, which hundreds of boxes (a volume profile) made the largest cost of a frame; and its time
      conversion places whole bars only, while a Pine time falls anywhere inside a bar. A log scale is not a line and
      keeps the engine's conversion. */
  private toX: (logical: number) => number = () => 0;
  private toY: (price: number) => number | null = () => null;
  private measure(height: number): boolean {
    const scale = this.chart.timeScale(), origin = scale.logicalToCoordinate(0 as Logical), spacing = scale.options().barSpacing;
    if (origin === null) return false;
    this.toX = logical => origin + logical * spacing;
    const top = this.series.coordinateToPrice(0), bottom = this.series.coordinateToPrice(height);
    if (top === null || bottom === null) return false;
    if (this.series.priceScale().options().mode === PriceScaleMode.Logarithmic || top === bottom) this.toY = price => this.series.priceToCoordinate(price);
    else this.toY = price => (price - top) / (bottom - top) * height;
    return true;
  }

  private draw(target: CanvasRenderingTarget2D) {
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      this.labelHits = [];
      if (!this.measure(mediaSize.height)) return;
      context.save();
      context.textBaseline = "middle";
      for (const fill of this.set.linefills) this.linefill(context, fill, mediaSize.width, mediaSize.height);
      for (const box of this.set.boxes) this.box(context, box, mediaSize.width, mediaSize.height);
      for (const line of this.set.lines) this.line(context, line, mediaSize.width, mediaSize.height);
      for (const polyline of this.set.polylines) this.polyline(context, polyline);
      for (const label of this.set.labels) this.label(context, label);
      context.restore();
    });
  }

  private drawTables(target: CanvasRenderingTarget2D) {
    if (!this.set.tables.length) return;
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      context.save();
      context.textBaseline = "middle";
      for (const table of this.set.tables) this.table(context, table, mediaSize);
      context.restore();
    });
  }

  private ends(line: PineLine, width: number, height: number): [number, number, number, number] | null {
    const l1 = this.logicalX(line.x1, line.xloc), l2 = this.logicalX(line.x2, line.xloc);
    const oy1 = this.y(line.y1), oy2 = this.y(line.y2);
    if (l1 === null || l2 === null || oy1 === null || oy2 === null) return null;
    if (line.xloc !== "bar_time" && l1 < 0 && l2 < 0 && line.extend !== "right" && line.extend !== "both") return null;
    const ox1 = this.toX(l1), ox2 = this.toX(l2);
    if (ox2 === ox1) {
      // Vertical line: extend vertically, never turn horizontal.
      if (line.extend === "both") return [ox1, 0, ox2, height];
      if (line.extend === "right") return [ox1, oy1, ox2, oy2 >= oy1 ? Math.max(oy2, height) : Math.min(oy2, 0)];
      if (line.extend === "left") return [ox1, oy1 >= oy2 ? Math.max(oy1, height) : Math.min(oy1, 0), ox2, oy2];
      return [ox1, oy1, ox2, oy2];
    }
    const dx = ox2 - ox1;
    const slope = (oy2 - oy1) / dx;
    if (line.extend === "both") {
      return [0, oy1 + slope * (0 - ox1), width, oy1 + slope * (width - ox1)];
    }
    let x1 = ox1, y1 = oy1, x2 = ox2, y2 = oy2;
    if (line.extend === "right") {
      const targetX = dx > 0 ? Math.max(ox2, width) : Math.min(ox2, 0);
      x2 = targetX;
      y2 = oy1 + slope * (targetX - ox1);
    } else if (line.extend === "left") {
      const targetX = dx > 0 ? Math.min(ox1, 0) : Math.max(ox1, width);
      x1 = targetX;
      y1 = oy2 + slope * (targetX - ox2);
    }
    return [x1, y1, x2, y2];
  }

  private line(context: CanvasRenderingContext2D, line: PineLine, width: number, height: number) {
    const ends = this.ends(line, width, height), color = pineColor(line.color);
    if (!ends || !color) return;
    const [x1, y1, x2, y2] = ends;
    context.strokeStyle = color; context.lineWidth = line.width; context.setLineDash(DASH[line.style] ?? []);
    context.beginPath(); context.moveTo(x1, y1); context.lineTo(x2, y2); context.stroke();
    context.setLineDash([]);
    const head = (fromX: number, fromY: number, toX: number, toY: number) => {
      const angle = Math.atan2(toY - fromY, toX - fromX), size = 6 + line.width * 2;
      context.fillStyle = color; context.beginPath(); context.moveTo(toX, toY);
      context.lineTo(toX - size * Math.cos(angle - 0.45), toY - size * Math.sin(angle - 0.45));
      context.lineTo(toX - size * Math.cos(angle + 0.45), toY - size * Math.sin(angle + 0.45)); context.closePath(); context.fill();
    };
    if (line.style === "arrow_right" || line.style === "arrow_both") head(x1, y1, x2, y2);
    if (line.style === "arrow_left" || line.style === "arrow_both") head(x2, y2, x1, y1);
  }

  private linefill(context: CanvasRenderingContext2D, fill: PineLinefill, width: number, height: number) {
    const a = this.ends(fill.line1_state, width, height), b = this.ends(fill.line2_state, width, height), color = pineColor(fill.color);
    if (!a || !b || !color) return;
    context.fillStyle = color; context.beginPath();
    context.moveTo(a[0], a[1]); context.lineTo(a[2], a[3]); context.lineTo(b[2], b[3]); context.lineTo(b[0], b[1]); context.closePath(); context.fill();
  }

  /** Profiles are drawn as hundreds of boxes: one off the screen costs two coordinate reads and nothing else. */
  private box(context: CanvasRenderingContext2D, box: PineBox, width: number, height: number) {
    const l1 = this.logicalX(box.left, box.xloc), l2 = this.logicalX(box.right, box.xloc);
    if (l1 === null || l2 === null) return;
    if (box.xloc !== "bar_time" && Math.max(l1, l2) < 0 && box.extend !== "right" && box.extend !== "both") return;
    let left = this.toX(l1), right = this.toX(l2);
    if (left > right) [left, right] = [right, left];
    if (box.extend === "left" || box.extend === "both") left = 0;
    if (box.extend === "right" || box.extend === "both") right = width;
    if (right < 0 || left > width) return;
    const top = this.y(box.top), bottom = this.y(box.bottom);
    if (top === null || bottom === null || Math.max(top, bottom) < 0 || Math.min(top, bottom) > height) return;
    const background = pineColor(box.bgcolor), border = pineColor(box.border_color);
    if (background) { context.fillStyle = background; context.fillRect(left, top, right - left, bottom - top); }
    if (border && box.border_width > 0) {
      context.strokeStyle = border; context.lineWidth = box.border_width; context.setLineDash(DASH[box.border_style] ?? []);
      context.strokeRect(left + 0.5, top + 0.5, right - left, bottom - top); context.setLineDash([]);
    }
    const text = pineColor(box.text_color);
    if (box.text && text) {
      context.fillStyle = text; context.font = `12px ${this.font}`;
      context.textAlign = box.text_halign === "left" ? "left" : box.text_halign === "right" ? "right" : "center";
      const x = box.text_halign === "left" ? left + 4 : box.text_halign === "right" ? right - 4 : (left + right) / 2;
      const y = box.text_valign === "top" ? Math.min(top, bottom) + 9 : box.text_valign === "bottom" ? Math.max(top, bottom) - 9 : (top + bottom) / 2;
      context.fillText(box.text, x, y);
    }
  }

  private polyline(context: CanvasRenderingContext2D, polyline: PinePolyline) {
    const logicals = polyline.points.map(point => this.logicalX(polyline.xloc === "bar_time" ? point.time : point.index, polyline.xloc));
    if (logicals.length < 2 || logicals.some(logical => logical === null)) return;
    if (polyline.xloc !== "bar_time" && logicals.every(logical => logical! < 0)) return;
    const points = polyline.points.map((point, idx) => [this.toX(logicals[idx]!), this.y(point.price)]);
    if (points.some(([, y]) => y === null)) return;
    context.beginPath();
    points.forEach(([x, y], index) => index ? context.lineTo(x!, y!) : context.moveTo(x!, y!));
    if (polyline.closed) context.closePath();
    const fill = pineColor(polyline.fill_color), stroke = pineColor(polyline.line_color);
    if (fill) { context.fillStyle = fill; context.fill(); }
    if (stroke) { context.strokeStyle = stroke; context.lineWidth = polyline.line_width; context.setLineDash(DASH[polyline.line_style] ?? []); context.stroke(); context.setLineDash([]); }
  }

  private label(context: CanvasRenderingContext2D, label: PineLabel) {
    const logical = this.logicalX(label.x, label.xloc);
    if (logical === null) return;
    if (label.xloc !== "bar_time" && logical < 0) return;
    const x = this.toX(logical);
    const usesBar = label.yloc === "abovebar" || label.yloc === "belowbar";
    if (!usesBar && label.y === null) return;
    const index = Math.round(logical);
    const price = label.yloc === "abovebar" ? this.barPrice(index, "high") : label.yloc === "belowbar" ? this.barPrice(index, "low") : label.y;
    const y = this.y(price);
    if (y === null) return;
    const size = TEXT_SIZES[label.size] ?? 12, background = pineColor(label.color);
    const style = label.style.replace(/^label_/, "");
    const hasBg = Boolean(background && style !== "none" && style !== "text_outline");
    const text = pineColor(label.textcolor) ?? (hasBg ? contrastInk(background!) : this.textColor());
    context.font = `${size}px ${this.font}`;
    const lines = (label.text ?? "").split("\n"), textWidth = Math.max(...lines.map(line => context.measureText(line).width));
    const boxWidth = textWidth + 12, boxHeight = lines.length * (size + 3) + 6;
    const direction = style === "up" || label.yloc === "belowbar" ? 1 : style === "down" || label.yloc === "abovebar" ? -1 : 0;
    let left = x - boxWidth / 2, top = y - boxHeight / 2;
    if (style === "left") left = x + 6; else if (style === "right") left = x - boxWidth - 6;
    else if (direction !== 0) top = direction > 0 ? y + 6 : y - 6 - boxHeight;
    if (hasBg && background) {
      context.fillStyle = background; context.beginPath();
      context.roundRect(left, top, boxWidth, boxHeight, 3); context.fill();
      if (direction !== 0 && style !== "center") { context.beginPath(); context.moveTo(x, y); context.lineTo(x - 5, direction > 0 ? top : top + boxHeight); context.lineTo(x + 5, direction > 0 ? top : top + boxHeight); context.closePath(); context.fill(); }
    }
    context.fillStyle = text; context.textAlign = label.textalign === "left" ? "left" : label.textalign === "right" ? "right" : "center";
    const textX = context.textAlign === "left" ? left + 6 : context.textAlign === "right" ? left + boxWidth - 6 : left + boxWidth / 2;
    lines.forEach((line, row) => context.fillText(line, textX, top + 3 + (size + 3) * row + (size + 3) / 2));
    const tip = typeof label.tooltip === "string" ? label.tooltip.trim() : "";
    if (tip) {
      const hasPointer = hasBg && Boolean(background) && direction !== 0 && style !== "center";
      const hitTop = hasPointer ? Math.min(top, y) : top;
      const hitBottom = hasPointer ? Math.max(top + boxHeight, y) : top + boxHeight;
      this.labelHits.push({
        label,
        tooltip: tip,
        x,
        y,
        left,
        top: hitTop,
        right: left + boxWidth,
        bottom: hitBottom,
      });
    }
  }

  private barPrice(index: number, field: "high" | "low"): number | null {
    const data = this.series.dataByIndex(index) as { high?: number; low?: number; value?: number } | null;
    return data ? (data[field] ?? data.value ?? null) : null;
  }

  private table(context: CanvasRenderingContext2D, table: PineTable, size: { width: number; height: number }) {
    const cellFontSize = (cell: PineTableCell): number => {
      if (typeof cell.text_size === "number" && Number.isFinite(cell.text_size) && cell.text_size > 0) return cell.text_size;
      return TEXT_SIZES[String(cell.text_size ?? "normal")] ?? 12;
    };
    const widths = Array.from({ length: table.columns }, () => 0);
    const heights = Array.from({ length: table.rows }, () => 20);
    const mergedCells: { cell: PineTableCell; neededW: number; neededH: number }[] = [];

    for (const cell of table.cells) {
      const merge = cell.merge;
      if (merge && (merge[0] !== cell.col || merge[1] !== cell.row)) continue;
      const fontSize = cellFontSize(cell);
      context.font = `${fontSize}px ${this.font}`;
      const lines = (cell.text ?? "").split("\n");
      const maxLineW = lines.reduce((m, line) => Math.max(m, context.measureText(line).width), 0);
      const neededW = maxLineW + 12;
      const lineStep = fontSize + 4;
      const neededH = Math.max(20, lines.length * lineStep + 6);
      if (merge && (merge[2] > merge[0] || merge[3] > merge[1])) {
        mergedCells.push({ cell, neededW, neededH });
      } else {
        if (cell.col < widths.length) widths[cell.col] = Math.max(widths[cell.col], neededW);
        if (cell.row < heights.length) heights[cell.row] = Math.max(heights[cell.row], neededH);
      }
    }
    // Distribute any excess size required by merged cells across their spanned columns/rows (no single-col inflation).
    for (const { cell, neededW, neededH } of mergedCells) {
      const [c0, r0, c1, r1] = cell.merge!;
      const colSpan = Math.max(1, c1 - c0 + 1);
      const curW = widths.slice(c0, c1 + 1).reduce((s, w) => s + w, 0);
      if (neededW > curW) {
        const extra = (neededW - curW) / colSpan;
        for (let c = c0; c <= c1 && c < widths.length; c++) widths[c] += extra;
      }
      const rowSpan = Math.max(1, r1 - r0 + 1);
      const curH = heights.slice(r0, r1 + 1).reduce((s, h) => s + h, 0);
      if (neededH > curH) {
        const extra = (neededH - curH) / rowSpan;
        for (let r = r0; r <= r1 && r < heights.length; r++) heights[r] += extra;
      }
    }

    const total = widths.reduce((sum, width) => sum + width, 0);
    const tall = heights.reduce((sum, h) => sum + h, 0);
    const [vertical, horizontal] = table.position.split("_");
    const left = horizontal === "left" ? 8 : horizontal === "right" ? size.width - total - 8 : (size.width - total) / 2;
    const top = vertical === "top" ? 8 : vertical === "bottom" ? size.height - tall - 8 : (size.height - tall) / 2;
    const background = pineColor(table.bgcolor);
    if (background) { context.fillStyle = background; context.fillRect(left, top, total, tall); }
    const colOffsets = widths.map((_, col) => widths.slice(0, col).reduce((sum, w) => sum + w, 0));
    const rowOffsets = heights.map((_, row) => heights.slice(0, row).reduce((sum, h) => sum + h, 0));
    const cellBorder = pineColor(table.border_color);
    const cellBorderWidth = table.border_width ?? 0;

    for (const cell of table.cells) {
      const merge = cell.merge;
      if (merge && (merge[0] !== cell.col || merge[1] !== cell.row)) continue;
      const cellWidth = merge ? widths.slice(merge[0], merge[2] + 1).reduce((sum, w) => sum + w, 0) : (widths[cell.col] ?? 0);
      const cellHeight = merge ? heights.slice(merge[1], merge[3] + 1).reduce((sum, h) => sum + h, 0) : (heights[cell.row] ?? 20);
      const x = left + (colOffsets[cell.col] ?? 0), y = top + (rowOffsets[cell.row] ?? 0);
      const fill = pineColor(cell.bgcolor);
      if (fill) { context.fillStyle = fill; context.fillRect(x, y, cellWidth, cellHeight); }
      if (cellBorder && cellBorderWidth > 0) {
        context.strokeStyle = cellBorder;
        context.lineWidth = cellBorderWidth;
        context.strokeRect(x + 0.5, y + 0.5, cellWidth, cellHeight);
      }
      const fontSize = cellFontSize(cell);
      const lineStep = fontSize + 4;
      const lines = (cell.text ?? "").split("\n");
      const blockHeight = lines.length * lineStep;
      const cellBg = fill ?? background;
      context.font = `${fontSize}px ${this.font}`;
      context.fillStyle = pineColor(cell.text_color) ?? (cellBg ? contrastInk(cellBg) : this.textColor());
      context.textAlign = cell.text_halign === "left" ? "left" : cell.text_halign === "right" ? "right" : "center";
      const textX = context.textAlign === "left" ? x + 6 : context.textAlign === "right" ? x + cellWidth - 6 : x + cellWidth / 2;
      const startY = cell.text_valign === "top"
        ? y + 3 + lineStep / 2
        : cell.text_valign === "bottom"
          ? y + cellHeight - 3 - blockHeight + lineStep / 2
          : y + (cellHeight - blockHeight) / 2 + lineStep / 2;
      lines.forEach((lineText, idx) => context.fillText(lineText, textX, startY + idx * lineStep));
    }
    const frame = pineColor(table.frame_color);
    if (frame && table.frame_width > 0) { context.strokeStyle = frame; context.lineWidth = table.frame_width; context.strokeRect(left + 0.5, top + 0.5, total, tall); }
  }
}
