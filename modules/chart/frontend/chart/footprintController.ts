/* Volume Footprint session, progressive range loading, live stream, and price-step management. */
import type { Json, ModuleContext, Subscription } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { onPageVisible, reconnectDelay } from "../api";
import { footprintInitialSpacing, type ChartView } from "../engine/ChartView";
import {
  FootprintPrimitive, MAX_FOOTPRINT_BARS, hasBarTradeData, isPartialHistoricalFootprintBar,
  type FootprintBarData, type FootprintDegradeReason, type FootprintOhlcBar,
} from "../engine/footprintPrimitive";
import type { ChartColors } from "../engine/theme";
import { chartEntry, commit, setFootprintDegraded, setFootprintLoading, store, type InstrumentCapabilities } from "../store";
import type { ChartDocument, FootprintSettings } from "../wire";
import { timeframeMs } from "./timeframes";

const DAY_MS = 86_400_000;
const MAX_FOOTPRINT_TF_MS = DAY_MS;
const MAX_FOOTPRINT_PAGES = 8;
const MAX_EMPTY_RANGES = 128;
const MAX_PROGRESSIVE_FP_PASSES = 24;

export interface FootprintWindowBudget {
  maxSpanMs: number;
  maxBars: number;
}

export interface TimeSpan {
  startMs: number;
  endMs: number;
}

/** Whether Volume Footprint is supported for this instrument (disabled on HK equities lacking tick/1m orderflow). */
export function isFootprintSupportedForInstrument(
  instrument: Pick<Instrument, "venueId" | "calendarId">,
  caps?: Pick<InstrumentCapabilities, "trades" | "loaded"> | null,
): boolean {
  const venue = (instrument.venueId ?? "").toUpperCase();
  const cal = (instrument.calendarId ?? "").toUpperCase();
  if (venue === "HK" || cal === "XHKG") {
    return Boolean(caps?.loaded && caps.trades);
  }
  return true;
}

/** Per-timeframe single-gap fetch budget for footprint history (progressive 1-2 day high-TF chunks, covering 1m..1D). */
export function footprintWindowBudget(tfMs: number): FootprintWindowBudget | null {
  if (!Number.isFinite(tfMs) || tfMs <= 0 || tfMs > MAX_FOOTPRINT_TF_MS) return null;
  if (tfMs <= 5 * 60_000) return { maxSpanMs: DAY_MS, maxBars: 300 };
  if (tfMs <= 3_600_000) return { maxSpanMs: 3 * DAY_MS, maxBars: 180 };
  return { maxSpanMs: 2 * DAY_MS, maxBars: 30 };
}

/** Merge a confirmed-empty [startMs, endMs] span into a sorted, disjoint interval list. */
export function mergeEmptyRanges(ranges: readonly TimeSpan[], added: TimeSpan): TimeSpan[] {
  if (!Number.isFinite(added.startMs) || !Number.isFinite(added.endMs) || added.endMs < added.startMs) {
    return [...ranges];
  }
  const next = [...ranges, added].sort((a, b) => a.startMs - b.startMs);
  const merged: TimeSpan[] = [];
  for (const span of next) {
    const prev = merged[merged.length - 1];
    if (!prev || span.startMs > prev.endMs + 1) {
      merged.push({ startMs: span.startMs, endMs: span.endMs });
    } else if (span.endMs > prev.endMs) {
      prev.endMs = span.endMs;
    }
  }
  return merged.length > MAX_EMPTY_RANGES ? merged.slice(merged.length - MAX_EMPTY_RANGES) : merged;
}

/** Whether a bar timestamp falls inside any confirmed-empty interval. */
export function isInEmptyRanges(ranges: readonly TimeSpan[], timeMs: number): boolean {
  for (const span of ranges) {
    if (timeMs < span.startMs) return false;
    if (timeMs <= span.endMs) return true;
  }
  return false;
}

export function parseTimeMs(raw: unknown): number | null {
  if (typeof raw === "number" && Number.isFinite(raw)) {
    return raw > 1e14 ? Math.round(raw / 1e6) : raw;
  }
  if (typeof raw === "string" && raw) {
    if (/^\d+$/.test(raw)) {
      if (raw.length >= 16) return Number(BigInt(raw) / 1_000_000n);
      return Number(raw);
    }
    const parsed = Date.parse(raw);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function normalizeFootprintBar(raw: Record<string, unknown>): FootprintBarData | null {
  const time = parseTimeMs(raw.time);
  if (time === null) return null;
  const levels = Array.isArray(raw.levels) ? raw.levels.map(item => {
    const lvl = item as Record<string, unknown>;
    return {
      price: Number(lvl.price ?? 0),
      buyVolume: Number(lvl.buyVolume ?? 0),
      sellVolume: Number(lvl.sellVolume ?? 0),
      totalVolume: Number(lvl.totalVolume ?? 0),
      delta: Number(lvl.delta ?? 0),
      buyImbalance: Boolean(lvl.buyImbalance),
      sellImbalance: Boolean(lvl.sellImbalance),
    };
  }) : [];
  const runs = (list: unknown) => Array.isArray(list) ? list.map(item => {
    const r = item as Record<string, unknown>;
    return { fromPrice: Number(r.fromPrice ?? 0), toPrice: Number(r.toPrice ?? 0), count: Number(r.count ?? 0) };
  }) : [];
  return {
    time,
    open: Number(raw.open ?? 0),
    high: Number(raw.high ?? 0),
    low: Number(raw.low ?? 0),
    close: Number(raw.close ?? 0),
    volume: Number(raw.volume ?? 0),
    buyVolume: Number(raw.buyVolume ?? 0),
    sellVolume: Number(raw.sellVolume ?? 0),
    delta: Number(raw.delta ?? 0),
    poc: raw.poc === null || raw.poc === undefined ? null : Number(raw.poc),
    sideKind: String(raw.sideKind ?? "exchange"),
    buyImbalanceRuns: runs(raw.buyImbalanceRuns),
    sellImbalanceRuns: runs(raw.sellImbalanceRuns),
    levels,
  };
}

/** Find the newest contiguous gap of visible bars missing footprint trades, skipping confirmed-empty spans. */
export function findUncoveredVisibleGap(
  barTimes: readonly number[],
  barCloseTimes: readonly number[],
  fromMs: number,
  toMs: number,
  hasBar: (timeMs: number) => boolean,
  tfMs: number,
  maxSpanMs?: number,
  maxBars?: number,
  emptyRanges: readonly TimeSpan[] = [],
): { startMs: number; endMs: number; missingCount: number } | null {
  const budget = footprintWindowBudget(tfMs);
  const spanCap = maxSpanMs ?? budget?.maxSpanMs ?? DAY_MS;
  const barCap = maxBars ?? budget?.maxBars ?? 300;
  if (!barTimes.length || tfMs <= 0 || spanCap <= 0 || barCap <= 0) return null;
  const skip = (t: number) => hasBar(t) || isInEmptyRanges(emptyRanges, t);

  let lastMissing = -1;
  for (let i = barTimes.length - 1; i >= 0; i--) {
    const t = barTimes[i];
    if (t > toMs) continue;
    if (t < fromMs) break;
    if (!skip(t)) {
      lastMissing = i;
      break;
    }
  }
  if (lastMissing < 0) return null;

  let firstMissing = lastMissing;
  const endCandidate = Math.max(barTimes[lastMissing] + tfMs - 1, (barCloseTimes[lastMissing] ?? barTimes[lastMissing] + tfMs) - 1);
  let missingCount = 1;
  for (let i = lastMissing - 1; i >= 0; i--) {
    const t = barTimes[i];
    if (t < fromMs) break;
    if (skip(t)) break;
    if (missingCount >= barCap) break;
    if (endCandidate - t > spanCap) break;
    firstMissing = i;
    missingCount++;
  }
  const startMs = barTimes[firstMissing];
  const endMs = Math.min(endCandidate, startMs + spanCap);
  if (endMs <= startMs) return null;
  return { startMs, endMs, missingCount };
}

/** Infer a sensible footprint price step from level spacing, reference price, and instrument minMove (never hardcodes 1). */
export function inferFootprintPriceStep(
  source: FootprintBarData | number | null | undefined,
  minMove?: number | null,
): number {
  const tick = typeof minMove === "number" && Number.isFinite(minMove) && minMove > 0 ? minMove : 0;
  if (source && typeof source === "object") {
    if (source.levels.length >= 2) {
      const prices = source.levels.map(l => l.price).filter(Number.isFinite).sort((a, b) => a - b);
      let minGap = Infinity;
      for (let i = 1; i < prices.length; i++) {
        const gap = prices[i] - prices[i - 1];
        if (gap > 1e-12 && gap < minGap) minGap = gap;
      }
      if (Number.isFinite(minGap) && minGap > 0) return Number(minGap.toPrecision(8));
    }
    const refPrice = source.close || source.high || source.open;
    if (Number.isFinite(refPrice) && refPrice > 0) return inferFootprintPriceStep(refPrice, tick);
  }
  const price = typeof source === "number" && Number.isFinite(source) && source > 0 ? source : 0;
  if (price > 0) {
    const raw = price * 0.0005;
    const exp = Math.floor(Math.log10(raw));
    const base = 10 ** exp;
    const norm = raw / base;
    const nice = norm <= 1.5 ? 1 : norm <= 3.5 ? 2 : norm <= 7.5 ? 5 : 10;
    const step = Number((nice * base).toPrecision(6));
    return tick > 0 ? Math.max(tick, step) : step;
  }
  return tick > 0 ? tick : 0.01;
}

function symbolParam(instrument: Instrument): string {
  if (instrument.instrumentId && (instrument.instrumentId.startsWith("vi1_") || instrument.instrumentId.startsWith("vi2_"))) {
    return instrument.instrumentId;
  }
  return instrument.identityVersion === 2 ? instrument.symbol : `${instrument.venueId}:${instrument.symbol}`;
}

export class FootprintController {
  readonly primitive: FootprintPrimitive;

  private document: ChartDocument | null = null;
  private disposed = false;
  private fpKey = "";
  private fpSubKey = "";
  private effectiveCutoff: number | null = null;
  private fpSpacedKey = "";
  private revertedUnsupportedKey = "";
  private fpSub: Promise<Subscription | null> | null = null;
  private fpSubSeq = 0;
  private fpSubAttempt = 0;
  private fpSubReconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private fpSubStopVisible: (() => void) | null = null;
  private fpSubDisconnected = false;
  private fpTimer: ReturnType<typeof setTimeout> | null = null;
  private fpRetryTimer: ReturnType<typeof setTimeout> | null = null;
  private fpLiveRefreshTimer: ReturnType<typeof setTimeout> | null = null;
  private fpLastBarTime = 0;
  private fpLastLiveRefreshAt = 0;
  private fpRetriedKey = "";
  private fpProgPasses = 0;
  private fpStallCount = 0;
  private fpLastVisFrom = Number.NaN;
  private fpLastVisTo = Number.NaN;
  private fpEmptyRanges: TimeSpan[] = [];
  private fpReqSeq = 0;

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly view: ChartView,
    colors: ChartColors,
    private readonly resolveVisibleWindow: (
      barTimes: readonly number[],
      barCloseTimes: readonly number[],
      tfMs: number,
    ) => { fromMs: number; toMs: number } | null,
  ) {
    this.primitive = new FootprintPrimitive(
      colors,
      (reason, canvasActive) => this.handleFootprintState(reason, canvasActive),
      MAX_FOOTPRINT_BARS,
      time => this.ohlcAt(time),
      () => chartEntry(this.chartId)?.feed.bars ?? null,
    );
    this.view.attachMainPrimitive(this.primitive);
  }

  private setLoading(loading: boolean): void {
    this.primitive.setLoading(loading);
    setFootprintLoading(this.chartId, loading);
  }

  private lastChartClose(): number | null {
    const closes = chartEntry(this.chartId)?.feed.bars.close;
    return closes && closes.length ? closes[closes.length - 1] : null;
  }

  private ohlcAt(time: number): FootprintOhlcBar | null {
    const bars = chartEntry(this.chartId)?.feed.bars;
    if (!bars || !bars.time.length) return null;
    const logical = this.view.timeMap.toLogical(time);
    if (logical === null) return null;
    const idx = Math.round(logical);
    if (idx < 0 || idx >= bars.time.length || bars.time[idx] !== time) return null;
    return {
      open: bars.open[idx],
      high: bars.high[idx],
      low: bars.low[idx],
      close: bars.close[idx],
      volume: bars.volume[idx],
    };
  }

  private minMove(): number | null {
    return chartEntry(this.chartId)?.feed.priceFormat.minMove ?? null;
  }

  private handleFootprintState(reason: FootprintDegradeReason, canvasActive: boolean): void {
    if (this.disposed) return;
    const isFp = this.document?.chartType === "footprint";
    // Footprint mode keeps main LWC candlestick series hidden so regular candles never double-paint over clusters.
    this.view.setFootprintCanvasMode(isFp && (canvasActive || Boolean(this.fpKey)));
    setFootprintDegraded(this.chartId, isFp ? reason : null);
  }

  sync(
    document: ChartDocument,
    colors: ChartColors,
    caps: InstrumentCapabilities | undefined,
    effectiveCutoff: number | null = null,
  ): void {
    if (this.disposed) return;
    this.document = document;
    const prevCutoff = this.effectiveCutoff;
    this.effectiveCutoff = effectiveCutoff;
    const cutoffChanged = prevCutoff !== effectiveCutoff;
    const capsLoaded = Boolean(caps?.loaded);
    const wantFootprint = document.chartType === "footprint";

    // Auto-revert to regular candles if user switched to an instrument without footprint support (e.g. HK stocks).
    if (wantFootprint && !isFootprintSupportedForInstrument(document.instrument, caps)) {
      this.primitive.configure({ enabled: false, colors });
      this.view.setFootprintCanvasMode(false);
      setFootprintDegraded(this.chartId, null);
      this.stop();
      const revertKey = `${document.id}|${document.instrument.instrumentId}`;
      if (this.revertedUnsupportedKey !== revertKey && chartEntry(this.chartId)?.chart) {
        this.revertedUnsupportedKey = revertKey;
        void commit(this.ctx, this.chartId, [{ type: "chart_type.set", chartType: "candles" }]);
      }
      return;
    }
    this.revertedUnsupportedKey = "";

    const fpOn = wantFootprint;
    const fpSettings: FootprintSettings = document.display.footprint ?? {};
    const fpMode = fpSettings.mode ?? "auto";
    const fpTfMs = timeframeMs(document.series.timeframe ?? "1m");
    // In trades mode allow live updates up to 1d (4h/1d included); block all live pushes during replay.
    const liveTradesAllowed = effectiveCutoff === null
      && capsLoaded
      && Boolean(caps?.trades)
      && (fpMode === "trades" ? fpTfMs <= DAY_MS : fpTfMs <= 15 * 60_000);

    this.primitive.configure({ enabled: fpOn, settings: fpSettings, colors });
    const seriesSpaceKey = `${document.instrument.instrumentId}|${document.series.timeframe ?? "1m"}`;
    if (fpOn && this.fpSpacedKey !== seriesSpaceKey) {
      this.fpSpacedKey = seriesSpaceKey;
      this.view.ensureMinBarSpacing(footprintInitialSpacing(this.view.viewportWidth?.() ?? 800));
    } else if (!fpOn) {
      this.fpSpacedKey = "";
    }

    if (!fpOn) {
      this.view.setFootprintCanvasMode(false);
      setFootprintDegraded(this.chartId, null);
      this.stop();
      return;
    }

    this.view.setFootprintCanvasMode(true);
    const nextFpKey = JSON.stringify([
      document.instrument.instrumentId,
      document.series.timeframe,
      fpMode,
      fpSettings.step ?? null,
      fpSettings.imbalanceRatio ?? 3,
      fpSettings.minImbalanceRun ?? 3,
    ]);
    if (nextFpKey !== this.fpKey) {
      this.stop();
      this.fpKey = nextFpKey;
      void this.loadFootprintRange(document, fpSettings);
    } else if (cutoffChanged) {
      const closedCutoff = this.closedCutoff();
      if (closedCutoff !== null && (prevCutoff === null || closedCutoff < prevCutoff)) {
        this.primitive.truncateAfter(closedCutoff);
      }
      this.clearEmptyRanges();
      void this.loadFootprintRange(document, fpSettings);
    }
    if (liveTradesAllowed) {
      if (this.fpSubKey !== this.fpKey) {
        this.closeStream();
        this.fpSubKey = this.fpKey;
        this.startStream(document, fpSettings);
      }
    } else if (this.fpSub || this.fpSubKey) {
      this.closeStream();
    }
  }

  /** Exclusive cutoff before any synthesized developing replay bar so read_footprint never fetches future trades in an unclosed bar. */
  private closedCutoff(): number | null {
    if (this.effectiveCutoff === null) return null;
    const entry = chartEntry(this.chartId);
    const formingTime = entry?.replay?.active ? entry.feed.formingTime : null;
    return formingTime !== null ? Math.min(this.effectiveCutoff, formingTime - 1) : this.effectiveCutoff;
  }

  clearEmptyRanges(): void {
    this.fpEmptyRanges = [];
    this.fpStallCount = 0;
    this.fpRetriedKey = "";
    this.fpProgPasses = 0;
  }

  onReplayStep(cutoffMs: number): void {
    if (this.disposed || !this.document || !this.fpKey) return;
    const prev = this.effectiveCutoff;
    this.effectiveCutoff = cutoffMs;
    const closedCutoff = this.closedCutoff() ?? cutoffMs;
    if (prev === null || closedCutoff < prev) {
      this.primitive.truncateAfter(closedCutoff);
    }
    this.clearEmptyRanges();
    void this.loadFootprintRange(this.document, this.document.display.footprint ?? {});
  }

  onVisibleRangeChanged(): void {
    if (this.disposed || !this.document || !this.fpKey) return;
    const entry = chartEntry(this.chartId);
    const barTimes = entry?.feed.bars.time ?? [];
    const barCloseTimes = entry?.feed.bars.closeTime ?? [];
    const tfMs = Math.max(1_000, timeframeMs(this.document.series.timeframe ?? "1m"));
    const win = this.resolveVisibleWindow(barTimes, barCloseTimes, tfMs);
    const fromMs = win ? win.fromMs : Number.NaN;
    const toMs = win ? win.toMs : Number.NaN;
    const unchanged = Number.isFinite(fromMs)
      && Number.isFinite(toMs)
      && Number.isFinite(this.fpLastVisFrom)
      && Number.isFinite(this.fpLastVisTo)
      && Math.abs(fromMs - this.fpLastVisFrom) < tfMs * 0.4
      && Math.abs(toMs - this.fpLastVisTo) < tfMs * 0.4;
    if (!unchanged) {
      this.fpLastVisFrom = fromMs;
      this.fpLastVisTo = toMs;
      this.fpProgPasses = 0;
      this.fpStallCount = 0;
      if (this.fpTimer) clearTimeout(this.fpTimer);
      this.fpTimer = setTimeout(() => {
        this.fpTimer = null;
        if (!this.disposed && this.document && this.fpKey) {
          void this.loadFootprintRange(this.document, this.document.display.footprint ?? {});
        }
      }, 150);
    }
  }

  onBarsReplaced(): void {
    if (this.disposed || !this.document || !this.fpKey) return;
    this.fpLastVisFrom = Number.NaN;
    this.fpLastVisTo = Number.NaN;
    this.fpProgPasses = 0;
    this.fpStallCount = 0;
    if (this.fpTimer) { clearTimeout(this.fpTimer); this.fpTimer = null; }
    if (this.fpRetryTimer) { clearTimeout(this.fpRetryTimer); this.fpRetryTimer = null; }
    void this.loadFootprintRange(this.document, this.document.display.footprint ?? {});
  }

  /** On non-trade instruments (e.g. US equities in auto mode >= 5m), refresh the latest bars when a new bar opens/closes. */
  onLiveBarUpdate(): void {
    if (this.disposed || !this.document || !this.fpKey || this.fpSub || this.fpSubKey || this.effectiveCutoff !== null) return;
    const settings = this.document.display.footprint ?? {};
    if ((settings.mode ?? "auto") !== "auto") return;
    const tf = this.document.series.timeframe ?? "1m";
    const tfMs = timeframeMs(tf);
    if (tfMs < 5 * 60_000 || tfMs > MAX_FOOTPRINT_TF_MS) return;
    const bars = chartEntry(this.chartId)?.feed.bars;
    if (!bars || !bars.time.length) return;
    const lastIdx = bars.time.length - 1;
    const lastTime = bars.time[lastIdx];
    const now = Date.now();
    const newBarOpened = this.fpLastBarTime > 0 && lastTime !== this.fpLastBarTime;
    if (!newBarOpened && now - this.fpLastLiveRefreshAt < 30_000) return;
    this.fpLastBarTime = lastTime;
    this.fpLastLiveRefreshAt = now;
    if (this.fpLiveRefreshTimer) return;
    const key = this.fpKey;
    const doc = this.document;
    this.fpLiveRefreshTimer = setTimeout(() => {
      this.fpLiveRefreshTimer = null;
      if (this.disposed || this.fpKey !== key || this.fpSub) return;
      const curBars = chartEntry(this.chartId)?.feed.bars;
      if (!curBars || !curBars.time.length) return;
      const endIdx = curBars.time.length - 1;
      const startIdx = Math.max(0, endIdx - 1);
      const startMs = curBars.time[startIdx];
      const endMs = Math.max(curBars.time[endIdx] + tfMs - 1, (curBars.closeTime[endIdx] ?? curBars.time[endIdx] + tfMs) - 1);
      void this.fetchFootprintWindow(doc, settings, tf, startMs, endMs, this.fpReqSeq, key).catch(() => undefined);
    }, 400);
  }

  private clearStreamReconnect(): void {
    if (this.fpSubReconnectTimer) {
      clearTimeout(this.fpSubReconnectTimer);
      this.fpSubReconnectTimer = null;
    }
    this.fpSubStopVisible?.();
    this.fpSubStopVisible = null;
  }

  private scheduleStreamReconnect(document: ChartDocument, settings: FootprintSettings, subSeq: number, key: string): void {
    if (this.disposed || this.fpKey !== key || subSeq !== this.fpSubSeq || this.fpSubKey !== key) return;
    this.fpSubDisconnected = true;
    this.clearStreamReconnect();
    const delay = reconnectDelay(this.fpSubAttempt++);
    this.fpSubReconnectTimer = setTimeout(() => {
      this.fpSubReconnectTimer = null;
      if (this.disposed || this.fpKey !== key || subSeq !== this.fpSubSeq || this.fpSubKey !== key) return;
      this.startStream(document, settings);
    }, delay);
    this.fpSubStopVisible = onPageVisible(() => {
      if (this.disposed || this.fpKey !== key || subSeq !== this.fpSubSeq || this.fpSubKey !== key || !this.fpSubDisconnected) return;
      this.fpSubAttempt = 0;
      this.clearStreamReconnect();
      this.startStream(document, settings);
    });
  }

  private closeStream(): void {
    this.fpSubSeq += 1;
    this.fpSubKey = "";
    this.fpSubAttempt = 0;
    this.fpSubDisconnected = false;
    this.clearStreamReconnect();
    if (this.fpSub) {
      const sub = this.fpSub;
      this.fpSub = null;
      void sub.then(s => s?.close()).catch(() => undefined);
    }
  }

  stop(): void {
    this.fpKey = "";
    this.fpRetriedKey = "";
    this.fpProgPasses = 0;
    this.fpStallCount = 0;
    this.fpLastBarTime = 0;
    this.fpLastLiveRefreshAt = 0;
    this.fpLastVisFrom = Number.NaN;
    this.fpLastVisTo = Number.NaN;
    this.fpEmptyRanges = [];
    this.fpReqSeq++;
    this.setLoading(false);
    if (this.fpTimer) { clearTimeout(this.fpTimer); this.fpTimer = null; }
    if (this.fpRetryTimer) { clearTimeout(this.fpRetryTimer); this.fpRetryTimer = null; }
    if (this.fpLiveRefreshTimer) { clearTimeout(this.fpLiveRefreshTimer); this.fpLiveRefreshTimer = null; }
    this.closeStream();
    this.primitive.clear();
  }

  dispose(): void {
    this.disposed = true;
    this.stop();
    this.view.setFootprintCanvasMode(false);
    setFootprintDegraded(this.chartId, null);
    setFootprintLoading(this.chartId, false);
    this.view.detachMainPrimitive(this.primitive);
  }

  private startStream(document: ChartDocument, settings: FootprintSettings): void {
    if (this.effectiveCutoff !== null) return;
    const key = this.fpKey;
    const subSeq = ++this.fpSubSeq;
    this.fpSubDisconnected = false;
    this.clearStreamReconnect();
    const fpMode = settings.mode ?? "auto";
    const params: MarketTypes["stream:footprint_session"]["params"] = {
      instrument: document.instrument as unknown as MarketTypes["stream:footprint_session"]["params"]["instrument"],
      timeframe: document.series.timeframe ?? "1m",
      mode: fpMode,
      priceStep: settings.step ?? null,
      imbalanceRatio: settings.imbalanceRatio ?? 3,
      minImbalanceRun: settings.minImbalanceRun ?? 3,
    };
    const acceptStreamBar = (bar: FootprintBarData): boolean => {
      if (this.effectiveCutoff !== null && bar.time > this.effectiveCutoff) return false;
      if (fpMode === "trades" && bar.sideKind === "inferred") return false;
      if (fpMode !== "auto") return true;
      const existing = this.primitive.getBar(bar.time);
      if (existing && existing.volume > bar.volume * 2.5) return false;
      return true;
    };
    const permanent = (err: unknown) => {
      const code = err && typeof err === "object" && "code" in err ? String((err as { code?: unknown }).code ?? "") : "";
      return code === "unsupported" || code === "not_found" || code === "invalid_input";
    };
    this.fpSub = this.ctx.streams.subscribe("market.footprint_session", params as unknown as Json, raw => {
      if (this.disposed || this.fpKey !== key || subSeq !== this.fpSubSeq) return;
      const item = raw as unknown as MarketTypes["stream:footprint_session"]["item"] & { priceStep?: number | null };
      const streamStep = typeof item.priceStep === "number" && item.priceStep > 0 ? item.priceStep : undefined;
      if (item.type === "snapshot" && Array.isArray(item.bars)) {
        this.fpSubAttempt = 0;
        const parsed = item.bars.map(b => normalizeFootprintBar(b)).filter((b): b is FootprintBarData => b !== null);
        if (parsed.length) {
          const step = settings.step ?? streamStep ?? inferFootprintPriceStep(parsed[0], this.minMove());
          for (const bar of parsed) {
            if (acceptStreamBar(bar)) this.primitive.upsertBar(bar, step);
          }
        }
      } else if (item.type === "bar" && item.bar) {
        this.fpSubAttempt = 0;
        const parsed = normalizeFootprintBar(item.bar);
        if (parsed && acceptStreamBar(parsed)) {
          const barStep = typeof (item.bar as Record<string, unknown>).priceStep === "number"
            ? Number((item.bar as Record<string, unknown>).priceStep)
            : undefined;
          const step = settings.step ?? streamStep ?? (barStep && barStep > 0 ? barStep : undefined) ?? inferFootprintPriceStep(parsed, this.minMove());
          this.primitive.upsertBar(parsed, step);
        }
      }
    }, {
      onEnd: error => {
        if (this.disposed || this.fpKey !== key || subSeq !== this.fpSubSeq) return;
        this.fpSub = null;
        if (!permanent(error)) this.scheduleStreamReconnect(document, settings, subSeq, key);
      },
    }).then(sub => {
      if (this.disposed || this.fpKey !== key || subSeq !== this.fpSubSeq) {
        sub.close();
        return null;
      }
      return sub;
    }, err => {
      if (!this.disposed && this.fpKey === key && subSeq === this.fpSubSeq) {
        this.fpSub = null;
        if (!permanent(err)) this.scheduleStreamReconnect(document, settings, subSeq, key);
      }
      return null;
    });
  }

  private hasFootprintBar(timeMs: number, checkCompleteness = false, mode: "auto" | "trades" = "auto"): boolean {
    const b = this.primitive.getBar(timeMs);
    if (!b || !hasBarTradeData(b)) return false;
    if (!checkCompleteness) return true;
    const bars = chartEntry(this.chartId)?.feed.bars;
    if (!bars || !bars.time.length) return true;
    const logical = this.view.timeMap.toLogical(timeMs);
    if (logical === null) return true;
    const idx = Math.round(logical);
    if (idx < 0 || idx >= bars.time.length || bars.time[idx] !== timeMs) return true;
    if (idx === bars.time.length - 1) return true;
    const ohlc: FootprintOhlcBar = {
      open: bars.open[idx],
      high: bars.high[idx],
      low: bars.low[idx],
      close: bars.close[idx],
      volume: bars.volume[idx],
    };
    if (isPartialHistoricalFootprintBar(b, ohlc, false)) return false;
    if (mode === "trades") {
      const klineVol = bars.volume[idx];
      if (typeof klineVol === "number" && Number.isFinite(klineVol) && klineVol > 0) {
        return b.volume >= klineVol * 0.5;
      }
    }
    return true;
  }

  private async fetchFootprintWindow(
    document: ChartDocument,
    settings: FootprintSettings,
    tf: string,
    startMs: number,
    endMs: number,
    seq: number,
    key: string,
  ): Promise<{ bars: FootprintBarData[]; priceStep: number | null; hasMorePages: boolean; cancelled: boolean }> {
    const client = marketClient(this.ctx);
    const collected: FootprintBarData[] = [];
    let resolvedStep: number | null = null;
    let cursor: string | null = null;
    const cutoff = this.closedCutoff();
    const clampedEndMs = cutoff !== null ? Math.min(endMs, cutoff) : endMs;
    if (clampedEndMs < startMs) {
      return { bars: [], priceStep: null, hasMorePages: false, cancelled: false };
    }
    const startIso = new Date(startMs).toISOString();
    const endIso = new Date(clampedEndMs).toISOString();
    const mode = settings.mode ?? "auto";

    for (let page = 0; page < MAX_FOOTPRINT_PAGES; page++) {
      const result = await client.read_footprint({
        symbol: symbolParam(document.instrument),
        timeframe: tf,
        mode,
        start: startIso,
        end: endIso,
        priceStep: settings.step ?? null,
        imbalanceRatio: settings.imbalanceRatio ?? 3,
        minImbalanceRun: settings.minImbalanceRun ?? 3,
        ...(cursor ? { cursor } : {}),
      });
      if (this.disposed || seq !== this.fpReqSeq || this.fpKey !== key) {
        return { bars: [], priceStep: null, hasMorePages: false, cancelled: true };
      }
      if (result.priceStep && result.priceStep > 0) resolvedStep = result.priceStep;
      const latestCutoff = this.closedCutoff();
      const pageBars = result.bars
        .map(b => normalizeFootprintBar(b as unknown as Record<string, unknown>))
        .filter((b): b is FootprintBarData => {
          if (b === null) return false;
          if (latestCutoff !== null && b.time > latestCutoff) return false;
          if (mode === "trades" && b.sideKind === "inferred") return false;
          return true;
        });
      if (pageBars.length) {
        collected.push(...pageBars);
        const step = resolvedStep
          ?? (settings.step && settings.step > 0
            ? settings.step
            : inferFootprintPriceStep(pageBars[0] ?? this.lastChartClose(), this.minMove()));
        this.primitive.mergeData(pageBars, step);
      }
      cursor = result.nextCursor ?? null;
      if (!cursor) break;
    }

    return { bars: collected, priceStep: resolvedStep, hasMorePages: cursor !== null, cancelled: false };
  }

  private async loadFootprintRange(document: ChartDocument, settings: FootprintSettings): Promise<void> {
    const entry = chartEntry(this.chartId);
    const barTimes = entry?.feed.bars.time;
    const barCloseTimes = entry?.feed.bars.closeTime ?? [];
    if (!barTimes || barTimes.length === 0) {
      this.setLoading(false);
      return;
    }

    const seq = ++this.fpReqSeq;
    const key = this.fpKey;
    const tf = document.series.timeframe ?? "1m";
    const tfMs = timeframeMs(tf);
    const fpMode = settings.mode ?? "auto";
    const caps = store.getState().capabilities[document.instrument.instrumentId];
    const noLiveTrades = Boolean(caps?.loaded && !caps.trades);
    const baseBudget = footprintWindowBudget(tfMs);
    const fallbackStep = () => (
      settings.step && settings.step > 0
        ? settings.step
        : inferFootprintPriceStep(this.lastChartClose(), this.minMove())
    );
    if (!baseBudget || (noLiveTrades && fpMode === "auto" && tfMs < 5 * 60_000)) {
      this.primitive.mergeData([], fallbackStep());
      this.setLoading(false);
      return;
    }
    const budget: FootprintWindowBudget = fpMode === "auto"
      ? tfMs >= DAY_MS
        ? { maxSpanMs: Math.max(baseBudget.maxSpanMs, 40 * DAY_MS), maxBars: Math.max(baseBudget.maxBars, 40) }
        : tfMs > 3_600_000
          ? { maxSpanMs: Math.max(baseBudget.maxSpanMs, 21 * DAY_MS), maxBars: Math.max(baseBudget.maxBars, 90) }
          : tfMs >= 3_600_000
            ? { maxSpanMs: Math.max(baseBudget.maxSpanMs, 10 * DAY_MS), maxBars: Math.max(baseBudget.maxBars, 180) }
            : baseBudget
      : baseBudget;

    this.fpLastBarTime = barTimes[barTimes.length - 1];
    const win = this.resolveVisibleWindow(barTimes, barCloseTimes, tfMs);
    let visFromMs = barTimes[Math.max(0, barTimes.length - 40)];
    let visToMs = barCloseTimes[barTimes.length - 1] ?? (barTimes[barTimes.length - 1] + tfMs);
    if (win) {
      visFromMs = win.fromMs;
      visToMs = win.toMs;
      this.fpLastVisFrom = win.fromMs;
      this.fpLastVisTo = win.toMs;
    }
    const visSpan = Math.max(tfMs, visToMs - visFromMs);
    const pad = Math.min(visSpan * 0.25, tfMs * 6);
    const queryFromMs = Math.max(barTimes[0], Math.floor(visFromMs - pad));
    const rawQueryToMs = Math.ceil(visToMs + pad);
    const cutoff = this.closedCutoff();
    const queryToMs = cutoff !== null ? Math.min(rawQueryToMs, cutoff) : rawQueryToMs;
    if (queryToMs < queryFromMs) {
      this.setLoading(false);
      return;
    }

    const gap = findUncoveredVisibleGap(
      barTimes,
      barCloseTimes,
      queryFromMs,
      queryToMs,
      t => this.hasFootprintBar(t, true, fpMode),
      tfMs,
      budget.maxSpanMs,
      budget.maxBars,
      this.fpEmptyRanges,
    );
    if (!gap) {
      this.setLoading(false);
      return;
    }

    this.setLoading(true);
    let scheduledFollowup = false;
    try {
      const prevVolumes = new Map<number, number>();
      for (const bt of barTimes) {
        if (bt >= gap.startMs && bt <= gap.endMs) {
          const existing = this.primitive.getBar(bt);
          if (existing && hasBarTradeData(existing)) prevVolumes.set(bt, existing.volume);
        }
      }
      const res = await this.fetchFootprintWindow(document, settings, tf, gap.startMs, gap.endMs, seq, key);
      if (res.cancelled) {
        if (!this.disposed && this.fpKey !== key) this.setLoading(false);
        return;
      }

      if (res.bars.length > 0) {
        const madeProgress = res.bars.some(b => prevVolumes.get(b.time) !== b.volume);
        const rawVisTo = Math.ceil(visToMs);
        const visGap = findUncoveredVisibleGap(
          barTimes,
          barCloseTimes,
          Math.max(barTimes[0], Math.floor(visFromMs)),
          cutoff !== null ? Math.min(rawVisTo, cutoff) : rawVisTo,
          t => this.hasFootprintBar(t, true, fpMode),
          tfMs,
          budget.maxSpanMs,
          budget.maxBars,
          this.fpEmptyRanges,
        );
        if (!madeProgress) {
          if (fpMode === "trades" && visGap && this.fpStallCount < 2) {
            scheduledFollowup = true;
            this.fpStallCount += 1;
            if (this.fpRetryTimer) clearTimeout(this.fpRetryTimer);
            this.fpRetryTimer = setTimeout(() => {
              this.fpRetryTimer = null;
              if (!this.disposed && this.document && this.fpKey === key) {
                void this.loadFootprintRange(this.document, this.document.display.footprint ?? {});
              } else if (!this.disposed) {
                this.setLoading(false);
              }
            }, 1100);
          } else {
            this.fpEmptyRanges = mergeEmptyRanges(this.fpEmptyRanges, { startMs: gap.startMs, endMs: gap.endMs });
          }
        } else if (visGap && this.fpProgPasses < MAX_PROGRESSIVE_FP_PASSES && !this.fpTimer) {
          this.fpStallCount = 0;
          scheduledFollowup = true;
          this.fpProgPasses += 1;
          this.fpTimer = setTimeout(() => {
            this.fpTimer = null;
            if (!this.disposed && this.document && this.fpKey === key) {
              void this.loadFootprintRange(this.document, this.document.display.footprint ?? {});
            } else if (!this.disposed) {
              this.setLoading(false);
            }
          }, 60);
        }
      } else {
        this.primitive.mergeData([], res.priceStep ?? fallbackStep());
        if (
          ((fpMode === "trades" && this.primitive.barCount() === 0 && this.fpRetriedKey !== key)
            || (fpMode === "auto" && this.fpStallCount < 1))
        ) {
          scheduledFollowup = true;
          if (fpMode === "trades") this.fpRetriedKey = key;
          else this.fpStallCount += 1;
          if (this.fpRetryTimer) clearTimeout(this.fpRetryTimer);
          this.fpRetryTimer = setTimeout(() => {
            this.fpRetryTimer = null;
            if (!this.disposed && this.document && this.fpKey === key) {
              void this.loadFootprintRange(this.document, this.document.display.footprint ?? {});
            } else if (!this.disposed) {
              this.setLoading(false);
            }
          }, 1200);
        } else {
          this.fpEmptyRanges = mergeEmptyRanges(this.fpEmptyRanges, { startMs: gap.startMs, endMs: gap.endMs });
        }
      }
    } catch {
      if (!this.disposed && seq === this.fpReqSeq && this.fpKey === key) {
        this.primitive.mergeData([], fallbackStep());
      }
    } finally {
      if (!this.disposed && seq === this.fpReqSeq && this.fpKey === key && !scheduledFollowup) {
        this.setLoading(false);
      }
    }
  }
}
