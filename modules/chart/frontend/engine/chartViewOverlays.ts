/* Overlay lifecycle manager for ChartView: main primitives, alert lines, price/countdown labels, watermark, and drawing layers. */
import { t } from "../i18n";
import {
  createTextWatermark, LineStyle,
  type IChartApiBase, type IPriceLine, type IPrimitivePaneRenderer, type IPrimitivePaneView, type ISeriesApi, type ISeriesPrimitive, type ITextWatermarkPluginApi, type SeriesType,
} from "lightweight-charts";
import { tokenValue } from "@talyx/sdk";
import type { Bars } from "./bars";
import type { ZonedTimeScale } from "./timeScale";
import type { TimeMap } from "./timeMap";
import type { ChartType, MainSeries } from "./mainSeries";
import type { ChartColors } from "./theme";
import { DrawingLayer } from "./drawingLayer";
import { countdownText } from "./countdown";
import { PriceLabels, lastValueLabel, type PriceLabel, type SeriesLabels } from "./priceLabels";
import { MEASURED_SCALE, type ScaleSide } from "./chartViewScale";
import type { AlertLine } from "./alertLines";
import type { Drawing, GeometryBar } from "../drawings/types";
import type { AnchoredVwapPrefix } from "../drawings/statisticalOverlays";

export interface AlertLook { color?: string; width?: number; style?: "solid" | "dashed" | "dotted" }
const ALERT_STYLES = { solid: LineStyle.Solid, dashed: LineStyle.Dashed, dotted: LineStyle.Dotted } as const;

/** Zero-draw series primitive that notifies DOM overlays only when Lightweight Charts paints the main pane. */
class PaintHookPrimitive implements ISeriesPrimitive<number> {
  private readonly view: IPrimitivePaneView;
  constructor(notify: () => void) {
    const renderer: IPrimitivePaneRenderer = { draw: () => { notify(); } };
    this.view = { zOrder: () => "bottom", renderer: () => renderer };
  }
  paneViews(): readonly IPrimitivePaneView[] { return [this.view]; }
}

export interface OverlayManagerHost {
  chart: IChartApiBase<number>;
  scale: ZonedTimeScale;
  getMain(): MainSeries;
  getPricePane(): number;
  getWhitespace(): ISeriesApi<"Line", number>;
  getColors(): ChartColors;
  getBars(): Bars;
  getTimeMap(): TimeMap;
  getType(): ChartType;
  isFootprintCanvasActive(): boolean;
  getSide(): ScaleSide;
  getPointValue(): number | null;
  getAvwapPrefix?(drawing: Drawing): AnchoredVwapPrefix | null;
}

export interface GeometryBarCache {
  count: number;
  firstTime: number | undefined;
  lastTime: number | undefined;
  open: number | undefined;
  high: number | undefined;
  low: number | undefined;
  close: number | undefined;
  volume: number | null | undefined;
  bars: GeometryBar[];
}

/** Incrementally maintain GeometryBar[] in O(1) on forming ticks and O(delta) on appends,
    rebuilding cleanly when invalidated (`prev === null`) or on window replace/trim. */
export function syncGeometryBarsCache(
  bars: Bars,
  prev: GeometryBarCache | null,
): GeometryBarCache {
  const count = bars.time.length;
  const firstTime = bars.time[0], lastTime = bars.time[count - 1];
  const open = bars.open[count - 1], high = bars.high[count - 1], low = bars.low[count - 1], close = bars.close[count - 1], volume = bars.volume[count - 1];
  if (prev) {
    if (
      prev.count === count
      && prev.firstTime === firstTime
      && prev.lastTime === lastTime
      && prev.open === open
      && prev.high === high
      && prev.low === low
      && prev.close === close
      && prev.volume === volume
    ) return prev;
    // O(1) forming tick update on the tail bar.
    if (
      count > 0
      && prev.count === count
      && prev.firstTime === firstTime
      && prev.lastTime === lastTime
      && (count < 2 || prev.bars[count - 2]?.time === bars.time[count - 2])
    ) {
      const tail = prev.bars[count - 1];
      tail.open = open;
      tail.high = high;
      tail.low = low;
      tail.close = close;
      tail.volume = volume;
      prev.open = open;
      prev.high = high;
      prev.low = low;
      prev.close = close;
      prev.volume = volume;
      return prev;
    }
    // O(delta) append of new tail bars without reallocating the 50k array.
    if (
      prev.count > 0
      && count > prev.count
      && prev.firstTime === firstTime
      && bars.time[prev.count - 1] === prev.lastTime
    ) {
      const prevIdx = prev.count - 1;
      const prevTail = prev.bars[prevIdx];
      prevTail.open = bars.open[prevIdx];
      prevTail.high = bars.high[prevIdx];
      prevTail.low = bars.low[prevIdx];
      prevTail.close = bars.close[prevIdx];
      prevTail.volume = bars.volume[prevIdx];
      for (let index = prev.count; index < count; index++) {
        prev.bars.push({
          time: bars.time[index],
          open: bars.open[index],
          high: bars.high[index],
          low: bars.low[index],
          close: bars.close[index],
          volume: bars.volume[index],
        });
      }
      prev.count = count;
      prev.lastTime = lastTime;
      prev.open = open;
      prev.high = high;
      prev.low = low;
      prev.close = close;
      prev.volume = volume;
      return prev;
    }
  }
  const list: GeometryBar[] = new Array(count);
  for (let index = 0; index < count; index++) {
    list[index] = {
      time: bars.time[index],
      open: bars.open[index],
      high: bars.high[index],
      low: bars.low[index],
      close: bars.close[index],
      volume: bars.volume[index],
    };
  }
  return { count, firstTime, lastTime, open, high, low, close, volume, bars: list };
}

export class ChartOverlayManager {
  /** Every label on the price scales; the main series' labels are its last price with the countdown, and the alert lines. */
  readonly labels: PriceLabels;
  private mainLabels: SeriesLabels;
  private drawingLayers: { layer: DrawingLayer; host: ISeriesApi<SeriesType, number> | null }[] = [];
  private readonly mainPrimitives = new Set<ISeriesPrimitive<number>>();
  private readonly paintListeners = new Set<() => void>();
  private readonly paintHook: PaintHookPrimitive;
  private geometry: GeometryBarCache | null = null;
  private closeTime: number | null = null;
  private watermark: ITextWatermarkPluginApi<number> | null = null;
  private watermarkText: string | null = null;
  private lastPrice = { label: true, line: true };
  private alertLook: AlertLook = {};
  /** The alert lines drawn: one per active price level, with the alert each belongs to. */
  private alertData: AlertLine[] = [];
  private alertLines: IPriceLine[] = [];

  constructor(private readonly host: OverlayManagerHost, colors: ChartColors) {
    this.paintHook = new PaintHookPrimitive(() => this.notifyPaint());
    this.labels = new PriceLabels(colors.fontSize, colors.font, {
      visibleFrom: () => this.host.chart.timeScale().getVisibleLogicalRange()?.from ?? null,
      visibleTo: () => this.host.chart.timeScale().getVisibleLogicalRange()?.to ?? null,
      lastBarIndex: () => this.host.getBars().time.length - 1,
      side: () => this.host.getSide(),
      measure: series => (series.options().priceScaleId === MEASURED_SCALE ? this.host.getMain() : series),
    });
    this.mainLabels = this.labels.attach(this.host.getMain(), this.mainLabelsOf, true);
  }

  /** Subscribe to main-pane paint/layout events (pan, zoom, price-scale drag, bar update, alert change, resize). */
  onPaint(listener: () => void): () => void {
    const first = this.paintListeners.size === 0;
    this.paintListeners.add(listener);
    if (first) this.attachMainPrimitive(this.paintHook);
    return () => {
      if (!this.paintListeners.delete(listener)) return;
      if (this.paintListeners.size === 0) this.detachMainPrimitive(this.paintHook);
    };
  }

  notifyPaint(): void {
    for (const listener of this.paintListeners) listener();
  }

  isLastPriceLineVisible(): boolean { return this.lastPrice.line; }

  updateMainLabels(): void { this.mainLabels.update(); }

  reattachMainLabels(): void {
    this.mainLabels = this.labels.attach(this.host.getMain(), this.mainLabelsOf, true);
  }

  /** Detach main-series primitives and the price-pane drawing layer before swapping the main series. */
  beforeReplaceMain(): void {
    const drawing = this.drawingLayers[this.host.getPricePane()];
    drawing?.host?.detachPrimitive(drawing.layer);
    if (drawing) drawing.host = null;
    const main = this.host.getMain();
    for (const primitive of this.mainPrimitives) main.detachPrimitive(primitive);
  }

  /** Rebuild alert price lines, reattach drawing layers, and reattach main primitives after swapping the main series. */
  afterReplaceMain(): void {
    // Price lines went with the old series.
    this.alertLines = [];
    this.setAlertLines(this.alertData);
    this.attachDrawingLayers();
    const main = this.host.getMain();
    for (const primitive of this.mainPrimitives) main.attachPrimitive(primitive);
    this.notifyPaint();
  }

  /** Attach a canvas primitive (footprint, heatmap, event marks) to the main series so it survives type/style rebuilds. */
  attachMainPrimitive(primitive: ISeriesPrimitive<number>): void {
    if (this.mainPrimitives.has(primitive)) return;
    this.mainPrimitives.add(primitive);
    this.host.getMain().attachPrimitive(primitive);
  }

  detachMainPrimitive(primitive: ISeriesPrimitive<number>): void {
    if (!this.mainPrimitives.delete(primitive)) return;
    this.host.getMain().detachPrimitive(primitive);
  }

  /** One drawing layer per pane, on the price series or the first series of an indicator pane; call after panes change. */
  attachDrawingLayers(): void {
    const panes = this.host.chart.panes();
    const pricePane = this.host.getPricePane();
    const main = this.host.getMain();
    const whitespace = this.host.getWhitespace();
    while (this.drawingLayers.length < panes.length) {
      this.drawingLayers.push(this.newLayer());
    }
    while (this.drawingLayers.length > panes.length) {
      const gone = this.drawingLayers.pop()!;
      gone.host?.detachPrimitive(gone.layer);
    }
    panes.forEach((pane, index) => {
      const entry = this.drawingLayers[index];
      const host = index === pricePane ? main : pane.getSeries().find(series => series !== whitespace) ?? null;
      if (host === entry.host) return;
      entry.host?.detachPrimitive(entry.layer);
      host?.attachPrimitive(entry.layer);
      entry.host = host;
    });
  }

  private newLayer(): { layer: DrawingLayer; host: ISeriesApi<SeriesType, number> | null } {
    const host = this.host;
    const entry: { layer: DrawingLayer; host: ISeriesApi<SeriesType, number> | null } = { layer: null!, host: null };
    entry.layer = new DrawingLayer({
      timeMap: () => host.getTimeMap(),
      geometryBars: () => this.geometryBars(),
      get colors() { return host.getColors(); },
      formatTime: time => host.scale.formatHorzItem(host.scale.convertHorzItemToInternal(time)),
      formatPrice: price => this.labels.formatValue(entry.host ?? host.getMain(), price),
      get pointValue() { return host.getPointValue(); },
      avwapPrefix: drawing => host.getAvwapPrefix?.(drawing) ?? null,
    });
    return entry;
  }

  /** Invalidate cached GeometryBar[] on full window replace/splice so interior bar revisions never stay stale. */
  invalidateGeometry(): void {
    this.geometry = null;
  }

  /** Bars as objects for drawings that read them; incrementally updated in O(1) on forming ticks
      and O(delta) on appends, rebuilding only on window replaces/trims. */
  private geometryBars(): GeometryBar[] {
    this.geometry = syncGeometryBarsCache(this.host.getBars(), this.geometry);
    return this.geometry.bars;
  }

  layer(pane: number): DrawingLayer | null {
    return this.drawingLayers[pane]?.host ? this.drawingLayers[pane].layer : null;
  }

  layers(): DrawingLayer[] {
    return this.drawingLayers.filter(entry => entry.host).map(entry => entry.layer);
  }

  redrawDrawingLayers(): void {
    for (const entry of this.drawingLayers) entry.layer.redraw();
  }

  forgetSeries(series: ISeriesApi<SeriesType, number>): void {
    this.labels.forget(series);
    for (const entry of this.drawingLayers) {
      if (entry.host === series) {
        entry.host.detachPrimitive(entry.layer);
        entry.host = null;
      }
    }
  }

  /** The prices active alerts on this symbol watch (TradingView draws each as a dashed line with its label on the scale). */
  setAlertLines(lines: AlertLine[]): void {
    this.alertData = lines;
    const main = this.host.getMain();
    for (const line of this.alertLines) main.removePriceLine(line);
    const { color, width, style } = this.alertLook;
    this.alertLines = lines.map(line => main.createPriceLine({
      price: line.price,
      color: color ?? this.host.getColors().accent,
      lineWidth: (width ?? 1) as 1,
      lineStyle: ALERT_STYLES[style ?? "dashed"],
      axisLabelVisible: false,
      title: t("Alert"),
    }));
    this.mainLabels.update();
    this.notifyPaint();
  }

  /** Where each alert line is in the price pane (its y), for the settings button beside its price label. Each line has
      its own key: one alert can have a line at each of its values. */
  alertLinePositions(): { key: string; alertId: string; y: number | null }[] {
    return this.alertData.map(line => ({ key: line.key, alertId: line.alertId, y: this.host.getMain().priceToCoordinate(line.price) }));
  }

  /** The draggable alert line within `grab` pixels of a y in the price pane. */
  alertLineNear(y: number, grab: number): AlertLine | null {
    let found: AlertLine | null = null, nearest = grab;
    for (const line of this.alertData) {
      if (!line.draggable) continue;
      const at = this.host.getMain().priceToCoordinate(line.price);
      if (at === null) continue;
      const distance = Math.abs(at - y);
      if (distance <= nearest) { nearest = distance; found = line; }
    }
    return found;
  }

  /** A line being dragged: the line and its price line move, the label with them; nothing reaches the document yet. */
  previewAlertPrice(key: string, price: number): void {
    const index = this.alertData.findIndex(line => line.key === key);
    if (index < 0) return;
    this.alertData = this.alertData.map((line, at) => at === index ? { ...line, price } : line);
    this.alertLines[index]?.applyOptions({ price });
    this.mainLabels.update();
    this.notifyPaint();
  }

  hasAlertLine(key: string): boolean { return this.alertData.some(line => line.key === key); }

  /** Chart settings › Alerts: the alert lines' colour, width and style. */
  setAlertLook(look: AlertLook): void {
    if (JSON.stringify(look) === JSON.stringify(this.alertLook)) return;
    this.alertLook = look;
    this.setAlertLines(this.alertData);
  }

  /** Chart settings › Scales and lines: the main series' last price label on the scale and its line across the chart. */
  setLastPrice(label: boolean, line: boolean): void {
    this.lastPrice = { label, line };
    this.host.getMain().applyOptions({ priceLineVisible: line });
    this.mainLabels.update();
  }

  private readonly mainLabelsOf = (series: ISeriesApi<SeriesType, number>): PriceLabel[] => {
    const last = this.lastPrice.label ? lastValueLabel(series, { globalLast: true }) : [], closeTime = this.closeTime;
    const bars = this.host.getBars(), colors = this.host.getColors();
    if (last.length && this.host.getType() === "footprint" && this.host.isFootprintCanvasActive() && bars.time.length) {
      const idx = bars.time.length - 1;
      last[0].color = bars.close[idx] >= bars.open[idx] ? colors.up : colors.down;
    }
    if (last.length && closeTime !== null && closeTime > Date.now()) {
      last[0].under = { text: countdownText(closeTime - Date.now(), this.countdownSubMinute) };
    }
    const alert = this.alertLook.color ?? colors.accent;
    return [...last, ...this.alertData.map(line => ({ price: line.price, color: alert }))];
  };

  /** The symbol and interval drawn faintly in the middle of the price pane (Canvas › Watermark), or none. */
  setWatermark(text: string | null): void {
    this.watermarkText = text;
    if (text === null) {
      this.watermark?.detach();
      this.watermark = null;
      return;
    }
    const options = {
      horzAlign: "center" as const,
      vertAlign: "center" as const,
      lines: [{ text, color: this.host.getColors().watermark, fontSize: 48, fontFamily: tokenValue("--tx-font") }],
    };
    if (this.watermark) this.watermark.applyOptions(options);
    else this.watermark = createTextWatermark(this.host.getMain().getPane(), options);
  }

  restyleWatermark(): void {
    if (this.watermarkText !== null) this.setWatermark(this.watermarkText);
  }

  private countdownSubMinute = false;

  /** The countdown under the last price label to this close time (the forming bar's), or none. */
  setCountdown(closeTime: number | null, subMinute = false): void {
    if (closeTime === null && this.closeTime === null) return;
    this.closeTime = closeTime;
    this.countdownSubMinute = subMinute;
    this.mainLabels.update();
  }
}
