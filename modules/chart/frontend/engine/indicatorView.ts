/* One indicator instance on a chart: PyneCore's plot-family meta turned into engine series.
   plot → line / broken-line / histogram / area series (per-point colours when dynamic); hline → price line;
   fill → BandFill; shape, char, arrow → series markers; bgcolor → BarBackground; barcolor → the main series'
   bar colours; candle, bar → candlestick / bar series; drawings → PineDrawings. Rows line up one to one with
   the chart's bars; an `offset` moves a plot that many bars, into the future through the time map. */
import {
  AreaSeries, BarSeries, CandlestickSeries, HistogramSeries, LineSeries, LineStyle, LineType, createSeriesMarkers,
  type AutoscaleInfo, type IPriceLine, type ISeriesApi, type ISeriesMarkersPluginApi, type SeriesMarker, type SeriesType,
} from "lightweight-charts";
import { tokenValue } from "@talyx/sdk";
import { MEASURED_SCALE, type ChartView } from "./ChartView";
import { BrokenLineSeries, type BrokenLineMode } from "./brokenLine";
import { lastValueLabel } from "./priceLabels";
import { VOLUME_FORMAT, dynamicVolumeFormat, formatPrice, percentFormat, seriesFormat, unitFormat, type PriceFormat } from "./precision";
import type { HeatmapGridData, PlotStyle, ProblemRemedy, RealizedLiquidationColors, RealizedLiquidationRow } from "../wire";
import { BandFill, BarBackground, NA_COLOR, PineDrawings, drawnColor, pineColor, scriptColor, type PineDrawingSet, type PineLabelHit } from "./pinePrimitives";
import { HeatmapPrimitive } from "./heatmapPrimitive";
import { logicalToX } from "./timeMap";
import { defaultRealizedLiqColors, RealizedLiquidationsPrimitive } from "./realizedLiquidationsPrimitive";

export interface PineMeta {
  id: string; kind: "plot" | "shape" | "char" | "arrow" | "candle" | "bar" | "bgcolor" | "barcolor" | "hline" | "fill";
  title?: string; display?: string; force_overlay?: boolean; offset?: number; show_last?: number; precision?: number; format?: string;
  style?: string; color?: string; linewidth?: number; trackprice?: boolean; histbase?: number; join?: boolean;
  location?: string; size?: string; text?: string; textcolor?: string; char?: string; colorup?: string; colordown?: string;
  wickcolor?: string; bordercolor?: string; price?: number; linestyle?: string;
  plot1?: string; plot2?: string; hline1?: string; hline2?: string; fillgaps?: boolean; dynamic?: boolean; invert?: boolean; stackWith?: string;
}

/** What the chart stream has delivered for one instance, held in place and grown row by row. */
export interface IndicatorData {
  meta: PineMeta[];
  values: Record<string, (number | null)[]>;
  colors: Record<string, unknown[]>;
  drawings: PineDrawingSet | null;
  /** Cumulative left-side bars trimmed from this indicator's window since its last replace (maps Pine bar_index to logical index). */
  barIndexOffset?: number;
  /** Signed offset between indicator replace row 0 and the chart bar index it aligned to (e.g. negative for `calc_bars_count`). */
  barIndexShift?: number;
  /** Number of aligned chart bars this indicator has computed (shared across all plots so omitted conditional plots don't keep stale labels). */
  computedBars?: number;
  /** The script's `indicator(behind_chart=…)` (true unless it says otherwise): on the price pane its plots, fills,
      bgcolor and drawings go under the bars. */
  behindChart: boolean;
  /** The script's `indicator(scale=scale.none)`: on the price pane its plots are on a scale of their own that is not
      shown, in the pane's bottom fifth (TradingView's Volume). */
  noScale: boolean;
  /** Optional concise plain status note shown inline in the indicator legend row. */
  statusText?: string | null;
  /** Optional hover detail tooltip for `statusText`. */
  statusDetail?: string | null;
  /** Optional generic remedy button rendered inline next to `statusText`. */
  remedy?: ProblemRemedy | null;
  /** Price-binned realized liquidation bars for `realized_liquidations`. */
  profileRows?: RealizedLiquidationRow[] | null;
  /** Horizontal dock edge for `realized_liquidations`. */
  profileDock?: "left" | "right";
  /** Optional customized bar colors forwarded from `realized_liquidations` indicator params. */
  profileColors?: RealizedLiquidationColors | null;
  /** Dual-channel estimated liquidation heatmap grid for `liquidation_heatmap`. */
  heatmapGrid?: HeatmapGridData | null;
  /** True once at least one replace frame has arrived for the current symbol/window (distinguishes pure-drawing scripts from loading). */
  received?: boolean;
}

export interface IndicatorPlacement {
  /** Engine pane index. */
  pane: number;
  visible: boolean;
  styles: Record<string, PlotStyle>;
  /** Colours for outputs that name none, from the data palette. */
  palette: string[];
  /** Each plot's last value as a label on the price scale (Chart settings › Scales and lines). */
  labels: boolean;
  /** The symbol's price format: plots on the price pane that name no precision show prices like the bars (TradingView),
      and the price scale reads the same whichever series it takes its format from. */
  format: PriceFormat;
  /** The main price scale's side: every output is on that side (TradingView moves every pane's scale). */
  side: "left" | "right";
  /** The scale the price pane's outputs go on (ChartView.indicatorScale). */
  scale: string;
}

const LINE_STYLES = { solid: LineStyle.Solid, dashed: LineStyle.Dashed, dotted: LineStyle.Dotted } as const;
const BROKEN_STYLES = new Set<string>(["linebr", "areabr", "steplinebr"]);
let ownScales = 0;
/** Past this many rows, a change is set as a whole: a single update walks the whole series (Lightweight Charts 5.3). */
const BULK_ROWS = 8;

interface Output { from(index: number): void; all(): void; dispose(): void; markers?: true }

function isNonEmptyDrawings(set: PineDrawingSet): boolean {
  return set.lines.length > 0 || set.labels.length > 0 || set.boxes.length > 0
    || set.polylines.length > 0 || set.linefills.length > 0 || set.tables.length > 0;
}

export function splitDrawingsByOverlay(set: PineDrawingSet, subpane: boolean): { local: PineDrawingSet | null; overlay: PineDrawingSet | null } {
  if (!subpane) return { local: set, overlay: null };
  const local: PineDrawingSet = { lines: [], labels: [], boxes: [], polylines: [], linefills: [], tables: [] };
  const overlay: PineDrawingSet = { lines: [], labels: [], boxes: [], polylines: [], linefills: [], tables: [] };
  for (const item of set.lines) (item.force_overlay ? overlay.lines : local.lines).push(item);
  for (const item of set.labels) (item.force_overlay ? overlay.labels : local.labels).push(item);
  for (const item of set.boxes) (item.force_overlay ? overlay.boxes : local.boxes).push(item);
  for (const item of set.polylines) (item.force_overlay ? overlay.polylines : local.polylines).push(item);
  for (const item of set.tables) (item.force_overlay ? overlay.tables : local.tables).push(item);
  for (const item of set.linefills) {
    const isOverlay = Boolean(item.line1_state.force_overlay || item.line2_state.force_overlay);
    (isOverlay ? overlay.linefills : local.linefills).push(item);
  }
  return {
    local: isNonEmptyDrawings(local) ? local : null,
    overlay: isNonEmptyDrawings(overlay) ? overlay : null,
  };
}

export class IndicatorView {
  private outputs: Output[] = [];
  private host: ISeriesApi<SeriesType, number> | null = null;
  private markerPlugins: ISeriesMarkersPluginApi<number>[] = [];
  private localDrawings: PineDrawings | null = null;
  private overlayDrawings: PineDrawings | null = null;
  private drawingPrimitives: { target: ISeriesApi<SeriesType, number>; primitive: PineDrawings }[] = [];
  private backgroundPrimitives: { target: ISeriesApi<SeriesType, number>; primitive: BarBackground }[] = [];
  private profilePrimitive: { target: ISeriesApi<SeriesType, number>; primitive: RealizedLiquidationsPrimitive } | null = null;
  private heatmapPrimitive: { target: ISeriesApi<SeriesType, number>; primitive: HeatmapPrimitive } | null = null;
  private hlines: IPriceLine[] = [];
  private hiddenOutput: Output | null = null;
  private hiddenAnchor: number | null = null;
  private applied = 0;
  private stopWindow: (() => void) | null = null;
  /** The hidden scale of a `scale.none` script on the price pane. */
  private readonly ownScale = `own-${++ownScales}`;

  constructor(private readonly view: ChartView, private readonly data: IndicatorData, private readonly placement: IndicatorPlacement) {
    this.build();
  }

  /** Rows from `from` on were added or changed in place (a row can come after the bars moved past it). */
  changed(from: number): void { this.dirtyFrom = Math.min(this.dirtyFrom, from); this.view.schedule(this.flush); }
  private dirtyFrom = Infinity;

  /** The drawing snapshot was replaced. */
  drawingsChanged(): void {
    if (!this.placement.visible) return;
    if (!this.data.drawings) {
      if (this.drawingPrimitives.length) this.rebuild();
      return;
    }
    const subpane = this.placement.pane !== this.view.pricePane;
    const { local, overlay } = splitDrawingsByOverlay(this.data.drawings, subpane);
    if (Boolean(local) === Boolean(this.localDrawings) && Boolean(overlay) === Boolean(this.overlayDrawings)) {
      if (local && this.localDrawings) {
        this.localDrawings.replace(local);
        if (this.hiddenOutput) {
          const nextAnchor = this.hlines.length ? this.hiddenAnchor : (this.localDrawings.priceRange()?.min ?? null);
          if (nextAnchor !== this.hiddenAnchor) {
            this.hiddenAnchor = nextAnchor;
            this.hiddenOutput.all();
          }
        }
      }
      if (overlay && this.overlayDrawings) this.overlayDrawings.replace(overlay);
    } else {
      this.rebuild();
    }
  }

  /** Hit-test Pine labels with tooltips drawn by this indicator on `paneIndex`. */
  hitLabel(paneIndex: number, x: number, y: number): PineLabelHit | null {
    if (!this.placement.visible) return null;
    if (paneIndex === this.view.pricePane && this.overlayDrawings) {
      const hit = this.overlayDrawings.hitLabel(x, y);
      if (hit) return hit;
    }
    if (paneIndex === this.placement.pane && this.localDrawings) {
      const hit = this.localDrawings.hitLabel(x, y);
      if (hit) return hit;
    }
    return null;
  }

  private resolveProfileColors(): { longColor: string; shortColor: string } {
    const defaults = defaultRealizedLiqColors();
    const longRaw = this.data.profileColors?.long ?? null;
    const shortRaw = this.data.profileColors?.short ?? null;
    return {
      longColor: pineColor(longRaw) ?? defaults.longColor,
      shortColor: pineColor(shortRaw) ?? defaults.shortColor,
    };
  }

  /** Realized liquidation price profile rows changed. */
  profileChanged(): void {
    if (!this.placement.visible) return;
    const rows = this.data.profileRows;
    if (!rows) {
      if (this.profilePrimitive) this.rebuild();
      return;
    }
    const { longColor, shortColor } = this.resolveProfileColors();
    if (this.profilePrimitive) {
      this.profilePrimitive.primitive.update({
        rows,
        dock: this.data.profileDock ?? "left",
        longColor,
        shortColor,
      });
    } else {
      this.rebuild();
    }
  }

  /** Dual-channel liquidation heatmap grid changed. */
  heatmapChanged(): void {
    if (!this.placement.visible) return;
    const grid = this.data.heatmapGrid;
    if (!grid) {
      if (this.heatmapPrimitive) this.rebuild();
      return;
    }
    if (this.heatmapPrimitive) {
      this.heatmapPrimitive.primitive.configure({
        enabled: true,
        colors: this.view.colors,
        colorMode: grid.colorMode === "intensity" ? "intensity" : "bipolar",
        priceStep: grid.priceStep,
      });
      this.heatmapPrimitive.primitive.setDualChannelGrid(grid);
    } else {
      this.rebuild();
    }
  }

  /** New meta, a replace, or other look: everything again. */
  rebuild(): void { this.dispose(); this.build(); }

  /** What hangs on the host goes first, then the series; the host of an indicator pane is one of the outputs (its first
      plot, or the hidden series added for it), so removing the outputs removes it once. */
  dispose(): void {
    for (const plugin of this.markerPlugins) plugin.detach();
    this.markerPlugins = [];
    for (const entry of this.drawingPrimitives) entry.target.detachPrimitive(entry.primitive);
    this.drawingPrimitives = [];
    this.localDrawings = null;
    this.overlayDrawings = null;
    for (const entry of this.backgroundPrimitives) entry.target.detachPrimitive(entry.primitive);
    this.backgroundPrimitives = [];
    if (this.profilePrimitive) {
      this.profilePrimitive.target.detachPrimitive(this.profilePrimitive.primitive);
      this.profilePrimitive = null;
    }
    if (this.heatmapPrimitive) {
      this.heatmapPrimitive.target.detachPrimitive(this.heatmapPrimitive.primitive);
      this.heatmapPrimitive = null;
    }
    for (const line of this.hlines) this.host?.removePriceLine(line);
    this.hlines = [];
    this.stopWindow?.(); this.stopWindow = null;
    for (const output of this.outputs) output.dispose();
    this.outputs = [];
    this.hiddenOutput = null;
    this.hiddenAnchor = null;
    this.host = null;
    this.firstSeries = null;
    this.view.setBarColors(this, null);
  }

  private readonly flush = () => {
    const rows = this.view.barCount();
    const start = Math.max(this.view.firstRow, Math.min(this.applied - 1, this.dirtyFrom));
    this.dirtyFrom = Infinity;
    for (const output of this.outputs) output.from(start);
    this.applied = rows;
  };

  private paneOf(meta: PineMeta): number { return meta.force_overlay ? this.view.pricePane : this.placement.pane; }

  /** Drawn in its pane: Pine's display.all or display.pane (a display.data_window plot, like Derivatives Basis's mark and
      index, only has values). */
  private shown(meta: PineMeta): boolean {
    return this.placement.visible && (meta.display === undefined || meta.display === "all" || meta.display === "pane")
      && this.placement.styles[meta.id]?.visible !== false;
  }

  /** Pine's `behind_chart` applies to the price pane only. */
  private behind(pane: number): boolean { return pane === this.view.pricePane && this.data.behindChart; }

  /** A series of the price pane goes just under the bars when the script is behind them. The price scale reads its
      format from the lowest series, so price-pane outputs carry the symbol's format unless they name their own. */
  private placed<T extends ISeriesApi<SeriesType, number>>(series: T, pane: number): T {
    if (this.behind(pane)) series.setSeriesOrder(this.view.main.seriesOrder());
    if (this.scaleOf(pane) === MEASURED_SCALE) this.view.measure(series);
    return series;
  }
  private paneFormat(pane: number) { return { priceScaleId: this.scaleOf(pane), ...(pane === this.view.pricePane ? { priceFormat: seriesFormat(this.placement.format) } : {}) }; }

  private scaleOf(pane: number): string { return pane !== this.view.pricePane ? this.placement.side : this.data.noScale ? this.ownScale : this.placement.scale; }

  /** The unit of the host's scale: the price pane's main scale is in prices, never scaled. */
  private hostUnit(): number { return this.host && this.host !== this.view.main ? this.view.scaleUnit(this.host).value : 1; }

  /** The series the indicator's price lines, markers and drawings hang on in its pane. */
  private attachTarget(): ISeriesApi<SeriesType, number> { return this.host ?? this.view.main; }

  private hasComputedPlotValues(): boolean {
    for (const meta of this.data.meta) {
      if (meta.kind !== "plot" && meta.kind !== "candle" && meta.kind !== "bar") continue;
      const col = meta.kind === "plot" ? this.data.values[meta.id] : this.data.values[`${meta.id} (close)`];
      if (col && col.some(v => v !== null && v !== undefined)) return true;
    }
    return false;
  }

  private build(): void {
    const { meta } = this.data;
    const pane = this.placement.pane;
    // An hline in na draws nothing (Pine), whatever colour the user chose.
    const hlines = meta.filter(item => item.kind === "hline" && this.shown(item) && item.color !== NA_COLOR && item.price != null && Number.isFinite(item.price));
    let colorIndex = 0;
    const nextColor = (item: PineMeta) => this.placement.styles[item.id]?.color ?? pineColor(item.color) ?? this.placement.palette[colorIndex++ % this.placement.palette.length];
    // Fills first: a pane draws its series in the order they were added, and Pine draws fills under the plots.
    for (const item of meta) if (item.kind === "fill" && this.shown(item)) this.outputs.push(this.fill(item));
    for (const item of meta) {
      if (!this.shown(item)) continue;
      if (item.kind === "plot") this.outputs.push(this.plot(item, nextColor(item)));
      else if (item.kind === "candle" || item.kind === "bar") this.outputs.push(this.candles(item, nextColor(item)));
    }
    if (pane === this.view.pricePane) this.host = this.view.main;
    else {
      const first = this.firstSeries;
      // Keep fallback host visible with lineVisible:false so attached primitives (drawings/bgcolor/hlines) render.
      this.host = first ?? this.view.chart.addSeries(LineSeries, {
        visible: true, lineVisible: false, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false,
        priceScaleId: this.placement.side,
      }, pane);
      const extra = () => { const range = this.extraRange(hlines), unit = this.hostUnit(); return range && { min: range.min / unit, max: range.max / unit }; };
      this.host.applyOptions({ autoscaleInfoProvider: (base: () => AutoscaleInfo | null) => widen(base(), extra()) });
      if (!first) {
        const anchor = () => {
          const value = hlines[0]?.price ?? this.localDrawings?.priceRange()?.min ?? null;
          this.hiddenAnchor = value;
          return value;
        };
        this.hiddenOutput = this.hidden(this.host as ISeriesApi<"Line", number>, anchor);
        this.outputs.push(this.hiddenOutput);
      }
    }
    for (const item of hlines) {
      const look = this.placement.styles[item.id] ?? {};
      this.hlines.push(this.host.createPriceLine({
        price: item.price! / this.hostUnit(), color: look.color ?? pineColor(item.color) ?? this.placement.palette[0],
        lineWidth: (look.lineWidth ?? item.linewidth ?? 1) as 1, lineStyle: LINE_STYLES[(look.lineStyle ?? item.linestyle ?? "solid") as keyof typeof LINE_STYLES],
        axisLabelVisible: false, title: "",
      }));
    }
    const markerMeta = meta.filter(item => (item.kind === "shape" || item.kind === "char" || item.kind === "arrow") && this.shown(item));
    if (markerMeta.length) {
      const overlayMarkers = pane !== this.view.pricePane ? markerMeta.filter(m => m.force_overlay) : [];
      const localMarkers = pane !== this.view.pricePane ? markerMeta.filter(m => !m.force_overlay) : markerMeta;
      if (localMarkers.length) this.outputs.push(this.markerOutput(localMarkers, this.attachTarget(), pane));
      if (overlayMarkers.length) this.outputs.push(this.markerOutput(overlayMarkers, this.view.main, this.view.pricePane));
    }
    // Price lines and absolute markers hang on the host in its scale's unit: placed again when it changes (first to go
    // on dispose, before the series leaving the scale can change it).
    if (pane !== this.view.pricePane) {
      const leave = this.view.scaleUnit(this.host).join(this, () => {
        hlines.forEach((item, index) => this.hlines[index].applyOptions({ price: item.price! / this.hostUnit() }));
        for (const output of this.outputs) if (output.markers) output.all();
      });
      this.outputs.unshift({ from: () => undefined, all: () => undefined, dispose: leave });
    }
    const bg = meta.filter(item => item.kind === "bgcolor" && this.shown(item));
    if (bg.length) {
      const overlayBg = pane !== this.view.pricePane ? bg.filter(m => m.force_overlay) : [];
      const localBg = pane !== this.view.pricePane ? bg.filter(m => !m.force_overlay) : bg;
      const attachBg = (items: PineMeta[], target: ISeriesApi<SeriesType, number>) => {
        const primitive = new BarBackground(index => this.colorOf(items, index), () => this.view.barCount());
        target.attachPrimitive(primitive);
        this.backgroundPrimitives.push({ target, primitive });
        this.outputs.push({ from: () => primitive.requestUpdate(), all: () => undefined, dispose: () => undefined });
      };
      if (localBg.length) attachBg(localBg, this.attachTarget());
      if (overlayBg.length) attachBg(overlayBg, this.view.main);
    }
    const bars = meta.filter(item => item.kind === "barcolor" && this.shown(item));
    if (bars.length) this.outputs.push(this.barColors(bars));
    // A hidden indicator draws nothing: its drawings too. Split force_overlay drawings onto price pane when in subpane.
    if (this.data.drawings && this.placement.visible) {
      const { local, overlay } = splitDrawingsByOverlay(this.data.drawings, pane !== this.view.pricePane);
      if (local) {
        const target = this.attachTarget();
        this.localDrawings = new PineDrawings(local, () => this.view.timeMap, this.view.font, this.behind(pane), () => this.view.colors.text, () => this.data.barIndexOffset ?? 0);
        target.attachPrimitive(this.localDrawings);
        this.drawingPrimitives.push({ target, primitive: this.localDrawings });
      }
      if (overlay) {
        this.overlayDrawings = new PineDrawings(overlay, () => this.view.timeMap, this.view.font, this.behind(this.view.pricePane), () => this.view.colors.text, () => this.data.barIndexOffset ?? 0);
        this.view.main.attachPrimitive(this.overlayDrawings);
        this.drawingPrimitives.push({ target: this.view.main, primitive: this.overlayDrawings });
      }
    }
    if (this.data.profileRows && this.placement.visible) {
      const target = this.attachTarget();
      const { longColor, shortColor } = this.resolveProfileColors();
      const primitive = new RealizedLiquidationsPrimitive({
        rows: this.data.profileRows,
        dock: this.data.profileDock ?? "left",
        longColor,
        shortColor,
      });
      target.attachPrimitive(primitive);
      this.profilePrimitive = { target, primitive };
    }
    if (this.data.heatmapGrid && this.placement.visible) {
      const target = this.attachTarget();
      const grid = this.data.heatmapGrid;
      const primitive = new HeatmapPrimitive(this.view.colors, t => {
        const logical = this.view.timeMap?.toLogical?.(t);
        if (logical !== null && logical !== undefined) return logicalToX(this.view.chart.timeScale(), logical);
        return this.view.chart.timeScale().timeToCoordinate(t);
      });
      primitive.configure({
        enabled: true,
        colors: this.view.colors,
        colorMode: grid.colorMode === "intensity" ? "intensity" : "bipolar",
        priceStep: grid.priceStep,
      });
      primitive.setDualChannelGrid(grid);
      target.attachPrimitive(primitive);
      this.heatmapPrimitive = { target, primitive };
    }
    for (const output of this.outputs) output.all();
    this.applied = this.view.barCount();
    // The chart's series window moved: the same rows as the bars.
    this.stopWindow = this.view.onWindow(() => { for (const output of this.outputs) output.all(); });
  }

  private firstSeries: ISeriesApi<SeriesType, number> | null = null;

  private volumeRangeFor(
    series: ISeriesApi<SeriesType, number>,
    valueAt: ((index: number) => number | null | undefined) | (number | null)[] | undefined,
  ): () => { min: number; max: number } | null {
    return () => {
      try {
        const height = series.getPane().getHeight();
        if (height > 0) {
          const top = series.coordinateToPrice(0), bottom = series.coordinateToPrice(height);
          if (top !== null && bottom !== null && Number.isFinite(top) && Number.isFinite(bottom) && top !== bottom) {
            return { min: Math.min(top, bottom), max: Math.max(top, bottom) };
          }
        }
      } catch {
        // Fall back to visible values when the pane is not laid out yet.
      }
      const visible = this.view.visibleBars();
      if (!visible || !valueAt) return null;
      const read = typeof valueAt === "function" ? valueAt : (idx: number) => valueAt[idx];
      let min = Infinity, max = -Infinity;
      for (let i = visible.from; i <= visible.to; i++) {
        const v = read(i);
        if (v !== null && v !== undefined && Number.isFinite(v)) {
          if (v < min) min = v;
          if (v > max) max = v;
        }
      }
      return Number.isFinite(min) && Number.isFinite(max) && max > min ? { min, max } : null;
    };
  }

  private plot(item: PineMeta, color: string): Output {
    const look = this.placement.styles[item.id] ?? {};
    const style = item.style ?? "line", pane = this.paneOf(item), offset = item.offset ?? 0, clear = tokenValue("--tx-clear");
    const rawWidth = look.lineWidth ?? item.linewidth ?? 1;
    const width = rawWidth as 1;
    const lineStyle = LINE_STYLES[look.lineStyle ?? "solid"];
    const format = item.precision !== undefined ? { precision: item.precision, minMove: 10 ** -item.precision } : pane === this.view.pricePane ? this.placement.format : null;
    const values = this.data.values[item.id], colors = item.dynamic ? this.data.colors[item.id] : undefined;
    const stackValues = item.stackWith && this.placement.styles[item.stackWith]?.visible !== false
      ? this.data.values[item.stackWith]
      : undefined;
    const isVolume = item.format === "volume";
    const isPercent = item.format === "percent";
    const isBroken = BROKEN_STYLES.has(style);
    let volumeRange: (() => { min: number; max: number } | null) | undefined;
    const priceFormat = isVolume
      ? VOLUME_FORMAT
      : isPercent
        ? percentFormat(item.precision ?? format?.precision ?? 2)
        : format
          ? (item.precision !== undefined
            ? { type: "custom" as const, minMove: format.minMove, formatter: (p: number) => formatPrice(p, format.precision) }
            : seriesFormat(format))
          : undefined;
    const common = { lastValueVisible: false, priceLineVisible: item.trackprice === true, crosshairMarkerVisible: false, title: "",
      priceScaleId: this.scaleOf(pane), ...(priceFormat ? { priceFormat } : {}) };
    let series: ISeriesApi<SeriesType, number>;
    if (isBroken) {
      series = this.view.chart.addCustomSeries(new BrokenLineSeries(), {
        ...common, color, lineWidth: Math.max(1, rawWidth), lineStyle, mode: style as BrokenLineMode,
        clearColor: clear, histbase: item.histbase ?? 0,
      }, pane) as unknown as ISeriesApi<SeriesType, number>;
    } else if (style === "histogram" || style === "columns") {
      series = this.view.chart.addSeries(HistogramSeries, { ...common, color, base: item.histbase ?? 0 }, pane);
    } else if (style === "area") {
      series = this.view.chart.addSeries(AreaSeries, { ...common, lineColor: color, topColor: color, bottomColor: clear, lineWidth: width, lineStyle }, pane);
    } else {
      const isPointMarker = style === "circles" || style === "cross";
      const showMarker = isPointMarker ? rawWidth > 0 : style === "stepline_diamond";
      series = this.view.chart.addSeries(LineSeries, {
        ...common, color, lineWidth: width, lineStyle,
        lineType: style.startsWith("stepline") ? LineType.WithSteps : LineType.Simple,
        lineVisible: !isPointMarker,
        pointMarkersVisible: showMarker,
        pointMarkersRadius: isPointMarker && rawWidth > 0 ? rawWidth + 1 : undefined,
      }, pane);
    }
    const plottedValueAt = (index: number): number | null => {
      const rawValue = values?.[index];
      if (rawValue === null || rawValue === undefined) return null;
      const stackAdd = stackValues?.[index];
      const stacked = stackAdd !== null && stackAdd !== undefined ? rawValue + stackAdd : rawValue;
      return item.invert ? -stacked : stacked;
    };
    const volumeFormatOpts = item.invert ? { abs: true } : undefined;
    if (isVolume) {
      volumeRange = this.volumeRangeFor(series, plottedValueAt);
      series.applyOptions({ priceFormat: dynamicVolumeFormat(volumeRange, 1, volumeFormatOpts) as never });
    }
    if (pane === this.view.pricePane && this.data.noScale) this.view.chart.priceScale(this.ownScale, this.view.pricePane).applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
    // A last bar in na (drawn clear or missing at the visible/terminal edge) has no label either.
    // Behind-stacked sum series (e.g. stacked short_liq plotted at short+long) omit right-axis pill so the axis never mislabels the sum as short_liq.
    else if (this.placement.labels && !stackValues) {
      this.view.labels.attach(series, shown =>
        lastValueLabel(shown, this.view.labels.terminalIndex(offset, this.data.computedBars ?? this.data.values[item.id]?.length))
          .filter(label => label.color !== clear),
      );
    }
    this.placed(series, pane);
    if (pane === this.placement.pane && !this.firstSeries) this.firstSeries = series;
    const area = style === "area";
    const paint = (c: string) => area ? { lineColor: c, topColor: c, bottomColor: clear } : { color: c };
    // A bar the script colours na is drawn clear (Pine: as a colour of 100 transparency), not left out: a missing value
    // is bridged by continuous lines and broken cleanly by BrokenLineSeries. Negative offsets < 0 are clipped so LWC's
    // time scale never shifts bar 0.
    const point = (index: number) => {
      const logical = index + offset;
      if (logical < 0) return null;
      const time = this.view.timeAtLogical(logical);
      if (time === null) return null;
      const value = plottedValueAt(index);
      if (value === null) return { time };
      const drawn = drawnColor(look.color, scriptColor(colors?.[index], item.color));
      const base = isBroken ? { time, value, logical } : { time, value };
      if (drawn === null) return { ...base, ...paint(clear) };
      return colors && drawn ? { ...base, ...paint(drawn) } : base;
    };
    return this.seriesOutput(series, point, item.show_last, volumeRange, 0, 0, volumeFormatOpts);
  }

  /** plotcandle and plotbar, coloured like a plot: per bar while the script's colour varies, the whole output in the
      colour the user chose, static/dynamic na body keeping visible wick/border on candles. */
  private candles(item: PineMeta, color: string): Output {
    const pane = this.paneOf(item), offset = item.offset ?? 0;
    const user = this.placement.styles[item.id]?.color, clear = tokenValue("--tx-clear");
    const isVolume = item.format === "volume";
    const isPercent = item.format === "percent";
    const format = item.precision !== undefined ? { precision: item.precision, minMove: 10 ** -item.precision } : pane === this.view.pricePane ? this.placement.format : null;
    const bodyStatic = item.color === NA_COLOR ? clear : color;
    const wick = item.wickcolor === NA_COLOR ? clear : (user ?? pineColor(item.wickcolor) ?? bodyStatic);
    const border = item.bordercolor === NA_COLOR ? clear : (user ?? pineColor(item.bordercolor) ?? bodyStatic);
    const common = {
      lastValueVisible: false, priceLineVisible: false,
      priceScaleId: this.scaleOf(pane),
      ...(isVolume
        ? { priceFormat: VOLUME_FORMAT }
        : isPercent
          ? { priceFormat: percentFormat(item.precision ?? format?.precision ?? 2) }
          : format
            ? { priceFormat: seriesFormat(format) }
            : {}),
    };
    const series = this.placed(item.kind === "candle"
      ? this.view.chart.addSeries(CandlestickSeries, { ...common, upColor: bodyStatic, downColor: bodyStatic, wickColor: wick, borderColor: border }, pane)
      : this.view.chart.addSeries(BarSeries, { ...common, upColor: bodyStatic, downColor: bodyStatic }, pane), pane);
    const column = (part: string) => this.data.values[`${item.id} (${part})`];
    let volumeRange: (() => { min: number; max: number } | null) | undefined;
    if (isVolume) {
      volumeRange = this.volumeRangeFor(series, column("close"));
      series.applyOptions({ priceFormat: dynamicVolumeFormat(volumeRange, 1) as never });
    }
    if (pane === this.view.pricePane && this.data.noScale) {
      this.view.chart.priceScale(this.ownScale, this.view.pricePane).applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
    } else if (this.placement.labels) {
      this.view.labels.attach(series, shown =>
        lastValueLabel(shown, this.view.labels.terminalIndex(offset, this.data.computedBars ?? column("close")?.length))
          .filter(label => label.color !== clear),
      );
    }
    if (pane === this.placement.pane && !this.firstSeries) this.firstSeries = series;
    // Rows are [body, wick, border] for candles, a colour for bars; a wick or border the script names no colour for takes the
    // body's (or clear when body is na).
    const colors = item.dynamic ? this.data.colors[item.id] : undefined;
    const partColor = (row: unknown, fallback: string | undefined, idx: number, otherwise: string) => {
      const drawn = drawnColor(user, scriptColor(row, fallback, idx));
      return drawn === null ? clear : drawn ?? otherwise;
    };
    const point = (index: number) => {
      const logical = index + offset;
      if (logical < 0) return null;
      const time = this.view.timeAtLogical(logical);
      if (time === null) return null;
      const [open, high, low, close] = ["open", "high", "low", "close"].map(p => column(p)?.[index]);
      if (open == null || high == null || low == null || close == null) return { time };
      if (!colors) {
        if (item.kind === "bar" && bodyStatic === clear) return { time };
        if (item.kind === "candle" && bodyStatic === clear && wick === clear && border === clear) return { time };
        return { time, open, high, low, close };
      }
      const row = colors[index], body = drawnColor(user, scriptColor(row, item.color));
      if (item.kind === "bar") {
        if (body === null) return { time };
        return { time, open, high, low, close, color: body ?? color };
      }
      const bodyFallback = body === null ? clear : (body ?? color);
      const wickCol = partColor(row, item.wickcolor, 1, bodyFallback);
      const borderCol = partColor(row, item.bordercolor, 2, bodyFallback);
      if (body === null && wickCol === clear && borderCol === clear) return { time };
      return { time, open, high, low, close, color: body ?? clear, wickColor: wickCol, borderColor: borderCol };
    };
    return this.seriesOutput(series, point, item.show_last, volumeRange);
  }

  private hidden(series: ISeriesApi<"Line", number>, anchor: () => number | null): Output {
    return this.seriesOutput(series, index => {
      const time = this.view.timeAtLogical(index);
      if (time === null) return null;
      const value = anchor();
      return value === null ? { time } : { time, value };
    }, undefined);
  }

  /** A series fed by `point`, its values in its scale's unit (precision.ts ScaleUnit): the format it was made with while
      the unit is 1, labels multiplied back otherwise. */
  private seriesOutput(
    series: ISeriesApi<SeriesType, number>,
    point: (index: number) => { time: number } | null,
    showLast: number | undefined,
    volumeRange?: () => { min: number; max: number } | null,
    extraBars = 0,
    minOffset = 0,
    volumeFormatOpts?: { abs?: boolean },
  ): Output {
    const endRow = () => this.view.barCount() + extraBars;
    const first = () => Math.max(this.view.firstRow, showLast === undefined ? 0 : this.view.barCount() - showLast);
    const scale = this.view.scaleUnit(series), format = series.options().priceFormat;
    let unit = 1;
    const use = (next: number) => {
      if (next !== unit) {
        unit = next;
        const nextFormat = volumeRange ? dynamicVolumeFormat(volumeRange, unit, volumeFormatOpts) : unitFormat(format, unit);
        series.applyOptions({ priceFormat: nextFormat as never });
      }
    };
    // The series' newest time: an earlier row (its values came after the bars moved on) is a historical update.
    let last = -Infinity;
    const all = () => {
      const data: { time: number }[] = [];
      let values = 0, largest = 0;
      const limit = endRow();
      for (let index = first(); index < limit; index++) {
        const item = point(index);
        if (item) { data.push(item); if (Object.keys(item).length > 1) { values++; largest = Math.max(largest, magnitude(item)); } }
      }
      use(scale.unitFor(series, largest, true));
      // Only whitespace (rows emptied while a new window loads) is set as no data: the engine's bar colouring reads a
      // real bar for every series it paints.
      series.setData((values ? data.map(item => inUnit(item, unit)) : []) as never);
      last = values && data.length ? data[data.length - 1].time : -Infinity;
    };
    const leave = scale.join(series, all);
    return {
      all,
      // A plot showing only its last bars drops its oldest point as bars come in, so it is set again.
      // Many rows at once (the rest of a replace sent in pieces) are set together: each update walks the whole series.
      // A value that no longer fits the unit sets the series again in a new one.
      from: start => {
        const limit = endRow();
        const begin = minOffset < 0 ? Math.max(first(), start + minOffset) : start;
        if (showLast !== undefined || extraBars > 0 || limit - begin > BULK_ROWS) { all(); return; }
        for (let index = begin; index < limit; index++) {
          const item = point(index);
          if (!item) continue;
          if (scale.unitFor(series, magnitude(item), false) !== unit) { all(); return; }
          series.update(inUnit(item, unit) as never, item.time < last);
          last = Math.max(last, item.time);
        }
      },
      dispose: () => { leave(); this.view.removeSeries(series); },
    };
  }

  private fill(item: PineMeta): Output {
    const meta1 = item.plot1 !== undefined ? this.data.meta.find(m => m.kind === "plot" && m.id === item.plot1) : undefined;
    const meta2 = item.plot2 !== undefined ? this.data.meta.find(m => m.kind === "plot" && m.id === item.plot2) : undefined;
    const offset1 = meta1?.offset ?? 0, offset2 = meta2?.offset ?? 0;
    const isOverlay = Boolean(item.force_overlay || meta1?.force_overlay || meta2?.force_overlay);
    const pane = isOverlay ? this.view.pricePane : this.placement.pane;
    const series = this.placed(
      this.view.chart.addCustomSeries(new BandFill(), { ...this.paneFormat(pane), fillColor: tokenValue("--tx-clear"), fillgaps: item.fillgaps === true }, pane),
      pane,
    );
    const bothHlines = item.plot1 === undefined && item.plot2 === undefined;
    const hasPlots = this.data.meta.some(m => m.kind === "plot" || m.kind === "candle" || m.kind === "bar");
    const level = (plot: string | undefined, hline: string | undefined, offset: number): ((logical: number) => number | null) => {
      if (plot !== undefined) {
        const values = this.data.values[plot];
        return logical => {
          const src = logical - offset;
          return src >= 0 ? (values?.[src] ?? null) : null;
        };
      }
      const price = this.data.meta.find(meta => meta.id === hline)?.price ?? null;
      return () => price;
    };
    const a = level(item.plot1, item.hline1, offset1), b = level(item.plot2, item.hline2, offset2);
    const user = this.placement.styles[item.id]?.color, clear = tokenValue("--tx-clear");
    const colors = item.dynamic ? this.data.colors[item.id] : undefined;
    const colorOffset = offset1 === offset2 ? offset1 : 0;
    const maxFuture = Math.max(0, offset1, offset2);
    const minOffset = Math.min(0, offset1, offset2);
    // Evaluate once per pass (not per bar) to keep O(N) performance on 10k-bar indicators and redraw full band on warmup completion.
    let fillAllowed = !bothHlines || !hasPlots;
    const checkFillAllowed = () => !bothHlines || !hasPlots || this.hasComputedPlotValues();
    const point = (logical: number) => {
      if (logical < 0) return null;
      const time = this.view.timeAtLogical(logical);
      if (time === null) return null;
      if (!fillAllowed) return { time };
      const valA = a(logical), valB = b(logical);
      if (valA === null || valB === null) return { time };
      // A gradient's row is [top value, bottom value, top colour, bottom colour]: the band takes the top colour.
      const colorIdx = logical - colorOffset;
      const fill = drawnColor(user, scriptColor(colorIdx >= 0 ? colors?.[colorIdx] : undefined, item.color, 2));
      if (fill === null) return { time };
      return { time, a: valA, b: valB, fill: fill ?? clear, logical };
    };
    const inner = this.seriesOutput(series as unknown as ISeriesApi<SeriesType, number>, point, item.show_last, undefined, maxFuture, minOffset);
    return {
      all: () => {
        fillAllowed = checkFillAllowed();
        inner.all();
      },
      from: start => {
        const nextAllowed = checkFillAllowed();
        if (nextAllowed !== fillAllowed) {
          fillAllowed = nextAllowed;
          inner.all();
          return;
        }
        inner.from(start);
      },
      dispose: inner.dispose,
    };
  }

  private markerOutput(items: PineMeta[], target: ISeriesApi<SeriesType, number>, pane: number): Output {
    const plugin = createSeriesMarkers(target, []);
    this.markerPlugins.push(plugin);
    const byIndex = new Map<number, SeriesMarker<number>[]>();
    const unitForPane = () => (pane === this.view.pricePane ? 1 : this.hostUnit());

    const rowMarkers = (index: number, barCount: number): SeriesMarker<number>[] => items.flatMap((item): SeriesMarker<number>[] => {
      if (item.show_last !== undefined && index < barCount - item.show_last) return [];
      const value = this.data.values[item.id]?.[index];
      if (value === null || value === undefined || value === 0) return [];
      const logical = index + (item.offset ?? 0);
      if (logical < 0) return [];
      const time = this.view.timeAtLogical(logical);
      if (time === null) return [];
      // Rows are [colour, text colour] for shapes and characters, [up, down] for arrows; a marker in na is not drawn.
      const channel = item.dynamic ? this.data.colors[item.id]?.[index] : undefined;
      if (item.kind === "arrow") {
        const up = value > 0, script = scriptColor(channel, up ? item.colorup : item.colordown, up ? 0 : 1);
        if (script === NA_COLOR) return [];
        return [{ time, position: up ? "belowBar" : "aboveBar", shape: up ? "arrowUp" : "arrowDown", color: pineColor(script) ?? this.placement.palette[0] }];
      }
      const script = scriptColor(channel, item.color);
      if (script === NA_COLOR) return [];
      const color = pineColor(script) ?? this.placement.palette[0];
      const location = item.location ?? "abovebar";
      const shape = item.kind === "char" ? "circle" : SHAPES[item.style ?? "xcross"] ?? "circle";
      const text = item.kind === "char" ? `${item.char ?? ""}${item.text ? ` ${item.text}` : ""}` : item.text;
      const size = MARKER_SIZES[item.size ?? "auto"] ?? 1;
      if (location === "absolute") return [{ time, position: "atPriceMiddle", price: value / unitForPane(), shape, color, text, size }];
      return [{ time, position: location === "belowbar" || location === "bottom" ? "belowBar" : "aboveBar", shape, color, text, size }];
    });

    const publish = () => {
      const flat: SeriesMarker<number>[] = [];
      for (const rows of byIndex.values()) for (const m of rows) flat.push(m);
      flat.sort((a, b) => a.time - b.time);
      plugin.setMarkers(flat);
    };

    const hasShowLast = items.some(item => item.show_last !== undefined);
    const all = () => {
      byIndex.clear();
      const barCount = this.view.barCount();
      for (let index = this.view.firstRow; index < barCount; index++) {
        const rows = rowMarkers(index, barCount);
        if (rows.length) byIndex.set(index, rows);
      }
      publish();
    };

    return {
      markers: true,
      all,
      from: start => {
        if (hasShowLast) { all(); return; }
        const barCount = this.view.barCount();
        for (const key of [...byIndex.keys()]) {
          if (key >= start || key < this.view.firstRow) byIndex.delete(key);
        }
        for (let index = Math.max(this.view.firstRow, start); index < barCount; index++) {
          const rows = rowMarkers(index, barCount);
          if (rows.length) byIndex.set(index, rows);
        }
        publish();
      },
      dispose: () => { byIndex.clear(); },
    };
  }

  /** A bar's background or bar colour: the last call that paints the bar (na and null leave it to the earlier ones), in
      the colour the user chose for that call if any. */
  private colorOf(items: PineMeta[], index: number): string | null {
    for (let at = items.length - 1; at >= 0; at--) {
      const item = items[at], row = index - (item.offset ?? 0);
      if (row < 0) continue;
      const script = this.data.colors[item.id]?.[row] as string | null | undefined;
      const color = script ? drawnColor(this.placement.styles[item.id]?.color, script) : null;
      if (color) return color;
    }
    return null;
  }

  private barColors(items: PineMeta[]): Output {
    const minOffset = Math.min(0, ...items.map(i => i.offset ?? 0));
    return {
      all: () => this.view.setBarColors(this, index => this.colorOf(items, index)),
      from: start => this.view.repaintBars(Math.max(this.view.firstRow, start + minOffset)),
      dispose: () => this.view.setBarColors(this, null),
    };
  }

  private extraRange(hlines: PineMeta[]): { min: number; max: number } | null {
    const prices = hlines.map(item => item.price!);
    const drawings = this.localDrawings?.priceRange();
    if (drawings) prices.push(drawings.min, drawings.max);
    return prices.length ? { min: Math.min(...prices), max: Math.max(...prices) } : null;
  }
}

const SHAPES: Record<string, SeriesMarker<number>["shape"]> = {
  xcross: "square", cross: "square", circle: "circle", triangleup: "arrowUp", triangledown: "arrowDown", flag: "square",
  arrowup: "arrowUp", arrowdown: "arrowDown", square: "square", diamond: "square", labelup: "arrowUp", labeldown: "arrowDown",
};
const MARKER_SIZES: Record<string, number> = { tiny: 0.5, small: 0.75, normal: 1, auto: 1, large: 1.5, huge: 2 };

const VALUE_FIELDS = ["value", "open", "high", "low", "close", "a", "b", "upper", "lower"] as const;
type Point = { time: number } & Partial<Record<(typeof VALUE_FIELDS)[number], number>>;
/** The largest magnitude among a point's values. */
function magnitude(item: Point): number { let largest = 0; for (const field of VALUE_FIELDS) if (item[field] !== undefined) largest = Math.max(largest, Math.abs(item[field]!)); return largest; }
/** A point with its values divided by the unit. */
function inUnit<T extends Point>(item: T, unit: number): T {
  if (unit === 1) return item;
  const scaled: Point = { ...item };
  for (const field of VALUE_FIELDS) if (item[field] !== undefined) scaled[field] = item[field]! / unit;
  return scaled as T;
}

export function widen(base: AutoscaleInfo | null, extra: { min: number; max: number } | null): AutoscaleInfo | null {
  if (!base?.priceRange) return null;
  let minValue = base.priceRange.minValue;
  let maxValue = base.priceRange.maxValue;
  if (extra) {
    minValue = Math.min(minValue, extra.min);
    maxValue = Math.max(maxValue, extra.max);
  }
  if (minValue === 0 && maxValue === 0) {
    return { ...base, priceRange: { minValue: 0, maxValue: 1 } };
  }
  return { ...base, priceRange: { minValue, maxValue } };
}
