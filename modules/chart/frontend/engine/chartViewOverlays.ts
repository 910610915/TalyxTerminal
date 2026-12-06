/* Overlay lifecycle manager for ChartView: main primitives, alert lines, price/countdown labels, watermark, and drawing layers. */
import { t } from "../i18n";
import {
  createTextWatermark, LineStyle,
  type IChartApiBase, type IPriceLine, type ISeriesApi, type ISeriesPrimitive, type ITextWatermarkPluginApi, type SeriesType,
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
import type { GeometryBar } from "../drawings/types";

export interface AlertLook { color?: string; width?: number; style?: "solid" | "dashed" | "dotted" }
const ALERT_STYLES = { solid: LineStyle.Solid, dashed: LineStyle.Dashed, dotted: LineStyle.Dotted } as const;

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
}

export class ChartOverlayManager {
  /** Every label on the price scales; the main series' labels are its last price with the countdown, and the alert lines. */
  readonly labels: PriceLabels;
  private mainLabels: SeriesLabels;
  private drawingLayers: { layer: DrawingLayer; host: ISeriesApi<SeriesType, number> | null }[] = [];
  private readonly mainPrimitives = new Set<ISeriesPrimitive<number>>();
  private geometry: { count: number; close: number; bars: GeometryBar[] } | null = null;
  private closeTime: number | null = null;
  private watermark: ITextWatermarkPluginApi<number> | null = null;
  private watermarkText: string | null = null;
  private lastPrice = { label: true, line: true };
  private alertLook: AlertLook = {};
  private alertPrices: number[] = [];
  private alertLines: IPriceLine[] = [];

  constructor(private readonly host: OverlayManagerHost, colors: ChartColors) {
    this.labels = new PriceLabels(colors.fontSize, colors.font, {
      visibleFrom: () => this.host.chart.timeScale().getVisibleLogicalRange()?.from ?? null,
      side: () => this.host.getSide(),
      measure: series => (series.options().priceScaleId === MEASURED_SCALE ? this.host.getMain() : series),
    });
    this.mainLabels = this.labels.attach(this.host.getMain(), this.mainLabelsOf, true);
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
    this.setAlertLines(this.alertPrices);
    this.attachDrawingLayers();
    const main = this.host.getMain();
    for (const primitive of this.mainPrimitives) main.attachPrimitive(primitive);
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
    });
    return entry;
  }

  /** Bars as objects for drawings that read them; rebuilt only when the bars changed. */
  private geometryBars(): GeometryBar[] {
    const bars = this.host.getBars(), count = bars.time.length, close = bars.close[count - 1];
    if (this.geometry && this.geometry.count === count && this.geometry.close === close) return this.geometry.bars;
    const list = bars.time.map((time, index) => ({
      time, open: bars.open[index], high: bars.high[index], low: bars.low[index], close: bars.close[index], volume: bars.volume[index],
    }));
    this.geometry = { count, close, bars: list };
    return list;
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
  setAlertLines(prices: number[]): void {
    this.alertPrices = prices;
    const main = this.host.getMain();
    for (const line of this.alertLines) main.removePriceLine(line);
    const { color, width, style } = this.alertLook;
    this.alertLines = prices.map(price => main.createPriceLine({
      price,
      color: color ?? this.host.getColors().accent,
      lineWidth: (width ?? 1) as 1,
      lineStyle: ALERT_STYLES[style ?? "dashed"],
      axisLabelVisible: false,
      title: t("Alert"),
    }));
  }

  /** Chart settings › Alerts: the alert lines' colour, width and style. */
  setAlertLook(look: AlertLook): void {
    if (JSON.stringify(look) === JSON.stringify(this.alertLook)) return;
    this.alertLook = look;
    this.setAlertLines(this.alertPrices);
  }

  /** Chart settings › Scales and lines: the main series' last price label on the scale and its line across the chart. */
  setLastPrice(label: boolean, line: boolean): void {
    this.lastPrice = { label, line };
    this.host.getMain().applyOptions({ priceLineVisible: line });
    this.mainLabels.update();
  }

  private readonly mainLabelsOf = (series: ISeriesApi<SeriesType, number>): PriceLabel[] => {
    const last = this.lastPrice.label ? lastValueLabel(series) : [], closeTime = this.closeTime;
    const bars = this.host.getBars(), colors = this.host.getColors();
    if (last.length && this.host.getType() === "footprint" && this.host.isFootprintCanvasActive() && bars.time.length) {
      const idx = bars.time.length - 1;
      last[0].color = bars.close[idx] >= bars.open[idx] ? colors.up : colors.down;
    }
    if (last.length && closeTime !== null && closeTime > Date.now()) {
      last[0].under = { text: countdownText(closeTime - Date.now()) };
    }
    const alert = this.alertLook.color ?? colors.accent;
    return [...last, ...this.alertPrices.map(price => ({ price, color: alert }))];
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

  /** The countdown under the last price label to this close time (the forming bar's), or none. Called every second. */
  setCountdown(closeTime: number | null): void {
    if (closeTime === null && this.closeTime === null) return;
    this.closeTime = closeTime;
    this.mainLabels.update();
  }
}
