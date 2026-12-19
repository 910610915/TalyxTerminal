/* Volume Footprint canvas primitive on Lightweight Charts (ISeriesPrimitive inside the main price pane). */
import type {
  IChartApiBase, IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesApi, ISeriesPrimitive,
  SeriesAttachedParameter, SeriesType,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import type { ChartColors } from "./theme";
import type { FootprintSettings } from "../wire";
import {
  DEFAULT_FOOTPRINT_SETTINGS,
  MAX_FOOTPRINT_BARS,
  aggregateFootprintBar,
  classifyVisibleFootprintBars,
  computeAutoFootprintStep,
  computeFootprintColumnLayout,
  decideFootprintRenderMode,
  hasBarTradeData,
  normalizeFootprintSettings,
  resolveTargetCellPx,
  resolveVisibleFootprintBaseStep,
  type AggregatedFootprint,
  type FootprintBarData,
  type FootprintDegradeReason,
  type FootprintOhlcBar,
  type FootprintSeriesBars,
  type ResolvedFootprintSettings,
} from "./footprintLayout";
import { drawFootprintScene, drawZoomedOutCandles } from "./footprintRenderer";

export * from "./footprintLayout";

export class FootprintPrimitive implements ISeriesPrimitive<number> {
  private chart: IChartApiBase<number> | null = null;
  private series: ISeriesApi<SeriesType, number> | null = null;
  private request: () => void = () => undefined;
  private enabled = false;
  private loading = false;
  private settings: ResolvedFootprintSettings = { ...DEFAULT_FOOTPRINT_SETTINGS };
  private priceStep = 0;
  private hasPriceStep = false;
  private bars = new Map<number, FootprintBarData>();
  private barSteps = new Map<number, number>();
  private liveBarTimes = new Set<number>();
  private renderableTimes = new Set<number>();
  private barTimes: number[] = [];
  private aggCache = new Map<FootprintBarData, { key: string; value: AggregatedFootprint }>();
  private colors: ChartColors;
  private lastDegrade: FootprintDegradeReason = null;
  private lastCanvasActive = false;
  private degradeFrame = 0;
  private lastAutoRate = 0;
  private readonly view: IPrimitivePaneView;

  constructor(
    colors: ChartColors,
    private readonly onState?: (reason: FootprintDegradeReason, canvasActive: boolean) => void,
    private readonly maxBars = MAX_FOOTPRINT_BARS,
    private readonly ohlcAt?: (time: number) => FootprintOhlcBar | null,
    private readonly seriesBars?: () => FootprintSeriesBars | null,
  ) {
    this.colors = colors;
    this.view = {
      zOrder: () => "normal",
      renderer: (): IPrimitivePaneRenderer => ({
        draw: (target: CanvasRenderingTarget2D) => this.draw(target),
      }),
    };
  }

  attached(param: SeriesAttachedParameter<number>): void {
    this.chart = param.chart;
    this.series = param.series as ISeriesApi<SeriesType, number>;
    this.request = param.requestUpdate;
  }

  detached(): void {
    if (this.degradeFrame && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(this.degradeFrame);
      this.degradeFrame = 0;
    }
    this.chart = null;
    this.series = null;
  }

  updateAllViews(): void {}
  paneViews(): readonly IPrimitivePaneView[] { return [this.view]; }

  setLoading(loading: boolean): void {
    if (this.loading === loading) return;
    this.loading = loading;
    if (loading && this.lastDegrade === "no_trades") {
      this.scheduleState(null, this.enabled && Boolean(this.seriesBars?.()?.time.length));
    }
    this.request();
  }

  configure(options: {
    enabled: boolean;
    settings?: FootprintSettings;
    colors?: ChartColors;
  }): void {
    this.enabled = options.enabled;
    if (options.settings) {
      const next = normalizeFootprintSettings(options.settings);
      if (
        next.step !== this.settings.step
        || next.imbalanceRatio !== this.settings.imbalanceRatio
        || next.minImbalanceRun !== this.settings.minImbalanceRun
      ) {
        this.aggCache.clear();
      }
      this.settings = next;
    }
    if (options.colors) this.colors = options.colors;
    if (!this.enabled) {
      this.loading = false;
      this.scheduleState(null, false);
    }
    this.request();
  }

  private trackRenderable(bar: FootprintBarData): void {
    if (hasBarTradeData(bar)) this.renderableTimes.add(bar.time);
    else this.renderableTimes.delete(bar.time);
  }

  private pruneCapacity(anchorTime?: number): void {
    if (this.barTimes.length <= this.maxBars) return;
    const excess = this.barTimes.length - this.maxBars;
    const mid = this.barTimes[Math.floor(this.barTimes.length / 2)];
    const dropFromStart = anchorTime === undefined || anchorTime >= mid;
    const evicted = dropFromStart
      ? this.barTimes.splice(0, excess)
      : this.barTimes.splice(this.barTimes.length - excess, excess);
    for (const t of evicted) {
      const bar = this.bars.get(t);
      if (bar) this.aggCache.delete(bar);
      this.bars.delete(t);
      this.barSteps.delete(t);
      this.liveBarTimes.delete(t);
      this.renderableTimes.delete(t);
    }
  }

  setData(bars: FootprintBarData[], priceStep: number): void {
    this.bars.clear();
    this.barSteps.clear();
    this.liveBarTimes.clear();
    this.renderableTimes.clear();
    this.aggCache.clear();
    const step = priceStep > 0 ? priceStep : this.priceStep;
    for (const bar of bars) {
      this.bars.set(bar.time, bar);
      if (step > 0) this.barSteps.set(bar.time, step);
      if (hasBarTradeData(bar)) this.renderableTimes.add(bar.time);
    }
    this.barTimes = [...this.bars.keys()].sort((a, b) => a - b);
    this.pruneCapacity(this.barTimes[this.barTimes.length - 1]);
    this.priceStep = step;
    this.hasPriceStep = step > 0;
    this.request();
  }

  /** Merge historical range bars without erasing newer live-streamed bars from footprint_session. */
  mergeData(bars: FootprintBarData[], priceStep?: number): void {
    let added = false;
    let anchor: number | undefined;
    const chunkStep = priceStep && priceStep > 0 ? priceStep : this.priceStep;
    const strictTrades = this.settings.mode === "trades";
    for (const bar of bars) {
      anchor = bar.time;
      const existing = this.bars.get(bar.time);
      const existingInferred = existing?.sideKind === "inferred";
      const incomingReal = bar.sideKind === "exchange";
      if (
        existing
        && this.liveBarTimes.has(bar.time)
        && existing.volume >= bar.volume
        && !(existingInferred && (incomingReal || strictTrades))
      ) {
        continue;
      }
      if (existingInferred && (incomingReal || strictTrades)) {
        this.liveBarTimes.delete(bar.time);
      }
      if (!existing) added = true;
      else this.aggCache.delete(existing);
      this.bars.set(bar.time, bar);
      if (chunkStep > 0) this.barSteps.set(bar.time, chunkStep);
      this.trackRenderable(bar);
    }
    if (added) {
      this.barTimes = [...this.bars.keys()].sort((a, b) => a - b);
      this.pruneCapacity(anchor);
    }
    if (priceStep && priceStep > 0 && (!this.hasPriceStep || (bars.length > 0 && priceStep > this.priceStep))) {
      this.priceStep = priceStep;
      this.hasPriceStep = true;
      this.aggCache.clear();
    }
    this.request();
  }

  /** Drop all cached footprint bars strictly after `cutoffMs` (replay time boundary). */
  truncateAfter(cutoffMs: number): void {
    let changed = false;
    for (const t of this.barTimes) {
      if (t > cutoffMs) {
        const bar = this.bars.get(t);
        if (bar) this.aggCache.delete(bar);
        this.bars.delete(t);
        this.barSteps.delete(t);
        this.liveBarTimes.delete(t);
        this.renderableTimes.delete(t);
        changed = true;
      }
    }
    if (changed) {
      this.barTimes = this.barTimes.filter(t => t <= cutoffMs);
      this.request();
    }
  }

  upsertBar(bar: FootprintBarData, priceStep?: number): void {
    const existing = this.bars.get(bar.time);
    if (existing) this.aggCache.delete(existing);
    this.bars.set(bar.time, bar);
    const step = priceStep && priceStep > 0 ? priceStep : this.priceStep;
    if (step > 0) this.barSteps.set(bar.time, step);
    this.liveBarTimes.add(bar.time);
    this.trackRenderable(bar);
    if (!existing) {
      if (!this.barTimes.length || bar.time > this.barTimes[this.barTimes.length - 1]) {
        this.barTimes.push(bar.time);
      } else {
        this.barTimes.push(bar.time);
        this.barTimes.sort((a, b) => a - b);
      }
      this.pruneCapacity(bar.time);
    }
    if (priceStep && priceStep > 0 && (!this.hasPriceStep || priceStep > this.priceStep)) {
      this.priceStep = priceStep;
      this.hasPriceStep = true;
      this.aggCache.clear();
    }
    this.request();
  }

  getBar(time: number): FootprintBarData | undefined { return this.bars.get(time); }
  barCount(): number { return this.bars.size; }
  liveBarCount(): number { return this.liveBarTimes.size; }
  renderableBarTimes(): ReadonlySet<number> { return this.renderableTimes; }
  currentPriceStep(): number { return this.priceStep; }

  clear(): void {
    this.bars.clear();
    this.barSteps.clear();
    this.priceStep = 0;
    this.hasPriceStep = false;
    this.liveBarTimes.clear();
    this.renderableTimes.clear();
    this.aggCache.clear();
    this.barTimes = [];
    this.lastAutoRate = 0;
    // Never flash "no_trades" prematurely while a new symbol/timeframe session is still loading.
    this.scheduleState(
      this.enabled && !this.loading ? "no_trades" : null,
      this.enabled && Boolean(this.seriesBars?.()?.time.length),
    );
    this.request();
  }

  /** Defer degrade & canvas-takeover callbacks out of Canvas draw() so applyOptions / Zustand updates never mutate inside paint. */
  private scheduleState(reason: FootprintDegradeReason, canvasActive: boolean): void {
    if (reason === this.lastDegrade && canvasActive === this.lastCanvasActive) return;
    this.lastDegrade = reason;
    this.lastCanvasActive = canvasActive;
    const cb = this.onState;
    if (!cb) return;
    const emit = () => cb(this.lastDegrade, this.lastCanvasActive);
    if (typeof requestAnimationFrame === "function") {
      if (this.degradeFrame) cancelAnimationFrame(this.degradeFrame);
      this.degradeFrame = requestAnimationFrame(() => {
        this.degradeFrame = 0;
        emit();
      });
    } else {
      queueMicrotask(emit);
    }
  }

  /** Measure vertical price-per-pixel from the pane scale with 8% hysteresis so horizontal panning never jitters row step. */
  private measurePricePerPx(
    series: ISeriesApi<SeriesType, number>,
    visibleBars: readonly { bar: FootprintBarData }[],
    baseStep: number,
  ): number {
    let worstPricePerPx = 0;
    const probe = (p1: number, p2: number) => {
      if (!Number.isFinite(p1) || !Number.isFinite(p2) || p2 <= p1) return;
      const y1 = series.priceToCoordinate(p1);
      const y2 = series.priceToCoordinate(p2);
      if (y1 === null || y2 === null) return;
      const dy = Math.abs(y1 - y2);
      if (dy > 0.25) {
        const rate = (p2 - p1) / dy;
        if (rate > worstPricePerPx) worstPricePerPx = rate;
      }
    };
    const paneH = series.getPane().getHeight();
    if (paneH > 20) {
      const topP = series.coordinateToPrice(0);
      const botP = series.coordinateToPrice(paneH);
      if (topP !== null && botP !== null && Number.isFinite(topP) && Number.isFinite(botP) && topP !== botP) {
        const lo = Math.min(topP, botP);
        const hi = Math.max(topP, botP);
        const paneRate = (hi - lo) / paneH;
        if (paneRate > worstPricePerPx) worstPricePerPx = paneRate;
        const paneSpan = hi - lo;
        probe(lo, lo + paneSpan * 0.35);
        probe(hi - paneSpan * 0.35, hi);
      }
    }
    if (worstPricePerPx <= 0 && visibleBars.length) {
      const ref = visibleBars[visibleBars.length - 1].bar.close || visibleBars[visibleBars.length - 1].bar.open;
      probe(ref, ref + Math.max(baseStep, ref * 0.001));
    }
    if (this.lastAutoRate > 0 && worstPricePerPx > 0) {
      const relDiff = Math.abs(worstPricePerPx - this.lastAutoRate) / this.lastAutoRate;
      if (relDiff < 0.08) return this.lastAutoRate;
    }
    if (worstPricePerPx > 0) this.lastAutoRate = worstPricePerPx;
    return worstPricePerPx;
  }

  private getAggregated(bar: FootprintBarData, effectiveStep: number, baseStep: number): AggregatedFootprint {
    const key = `${effectiveStep}|${baseStep}|${this.settings.imbalanceRatio}|${this.settings.minImbalanceRun}`;
    const hit = this.aggCache.get(bar);
    if (hit && hit.key === key) return hit.value;
    const value = aggregateFootprintBar(
      bar,
      effectiveStep,
      baseStep,
      this.settings.imbalanceRatio,
      this.settings.minImbalanceRun,
    );
    this.aggCache.set(bar, { key, value });
    return value;
  }

  private draw(target: CanvasRenderingTarget2D): void {
    if (!this.enabled || !this.chart || !this.series) return;
    const ts = this.chart.timeScale();
    const visibleRange = ts.getVisibleRange();
    if (!visibleRange) return;
    const spacing = ts.options().barSpacing;
    const series = this.series;
    const priceToY = (price: number) => series.priceToCoordinate(price);

    const { hasOhlcFeed, visibleTradeBars, skeletonOhlcBars } = classifyVisibleFootprintBars({
      allOhlc: this.seriesBars?.() ?? null,
      bars: this.bars,
      barTimes: this.barTimes,
      fromTime: Number(visibleRange.from),
      toTime: Number(visibleRange.to),
      timeToX: time => ts.timeToCoordinate(time),
      ohlcAt: this.ohlcAt,
    });

    const decision = decideFootprintRenderMode({
      spacing,
      hasOhlcFeed,
      visibleTradeCount: visibleTradeBars.length,
      skeletonCount: skeletonOhlcBars.length,
      loading: this.loading,
    });
    this.scheduleState(decision.degrade, decision.canvasActive);

    if (decision.mode === "zoom_candles") {
      if (hasOhlcFeed) {
        drawZoomedOutCandles(target, skeletonOhlcBars, visibleTradeBars, spacing, priceToY, this.colors);
      }
      return;
    }
    if (decision.mode === "empty") return;

    const layout = computeFootprintColumnLayout(spacing, this.settings.showCandle);
    const baseStep = resolveVisibleFootprintBaseStep(
      visibleTradeBars.map(v => v.bar.time),
      this.barSteps,
      this.priceStep,
    );
    const manualStep = this.settings.step !== null && this.settings.step > 0 ? this.settings.step : null;
    const targetCellPx = resolveTargetCellPx(this.settings.cluster, layout);
    const effectiveStep = manualStep ?? computeAutoFootprintStep(
      baseStep,
      this.measurePricePerPx(series, visibleTradeBars, baseStep),
      targetCellPx,
    );

    drawFootprintScene(target, {
      skeletonOhlcBars,
      visibleTradeBars,
      spacing,
      layout,
      settings: this.settings,
      colors: this.colors,
      baseStep,
      effectiveStep,
      barSteps: this.barSteps,
      priceToY,
      getAggregated: (bar, barStep, barBase) => this.getAggregated(bar, barStep, barBase),
    });
  }
}
