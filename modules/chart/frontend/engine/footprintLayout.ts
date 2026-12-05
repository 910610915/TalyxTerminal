/* Pure, DOM/Canvas-free Volume Footprint layout, auto-step, text-fit/LOD, formatting, and visible-bar classification. */
import type { FootprintSettings } from "../wire";
import {
  hasBarTradeData,
  isPartialHistoricalFootprintBar,
  type FootprintBarData,
  type FootprintLevelData,
  type FootprintOhlcBar,
  type FootprintSeriesBars,
} from "./footprintAggregation";

export * from "./footprintAggregation";

export type FootprintDegradeReason = "zoom" | "no_trades" | null;
export type ResolvedFootprintSettings = Required<FootprintSettings>;

export interface FootprintColumnLayout {
  colW: number;
  candleW: number;
  clusterOffset: number;
  clusterW: number;
  halfW: number;
  showBidAskNumbers: boolean;
  showDeltaNumbers: boolean;
  showSummaryFooter: boolean;
  imbalanceBarW: number;
}

export interface VisibleFootprintBar {
  bar: FootprintBarData;
  x: number;
  ohlc: FootprintOhlcBar | null;
}

export interface SkeletonOhlcBar {
  ohlc: FootprintOhlcBar;
  x: number;
}

export interface FootprintLevelMetrics {
  maxSide: number;
  maxTotal: number;
  maxAbsDelta: number;
}

export interface FootprintRowGeometry {
  top: number;
  rawH: number;
  cellH: number;
  midY: number;
  rowDetailed: boolean;
}

export interface FootprintRenderDecision {
  degrade: FootprintDegradeReason;
  canvasActive: boolean;
  mode: "zoom_candles" | "empty" | "footprint";
}

export const MIN_FOOTPRINT_SPACING = 18;
export const MIN_AUTO_CELL_PX = 15;
export const MID_AUTO_CELL_PX = 7;
export const MIN_NUMBERED_HALF_W = 22;
export const MIN_NUMBERED_CELL_H = 13;
export const MAX_FOOTPRINT_BARS = 600;

export const DEFAULT_FOOTPRINT_SETTINGS: ResolvedFootprintSettings = {
  mode: "auto",
  cluster: "bidAsk",
  step: null,
  poc: true,
  stacked: true,
  imbalanceRatio: 3,
  minImbalanceRun: 3,
  showCandle: true,
};

export function normalizeFootprintSettings(settings?: FootprintSettings): ResolvedFootprintSettings {
  if (!settings) return { ...DEFAULT_FOOTPRINT_SETTINGS };
  return {
    mode: settings.mode ?? "auto",
    cluster: settings.cluster ?? "bidAsk",
    step: settings.step ?? null,
    poc: settings.poc !== false,
    stacked: settings.stacked !== false,
    imbalanceRatio: settings.imbalanceRatio ?? 3,
    minImbalanceRun: settings.minImbalanceRun ?? 3,
    showCandle: settings.showCandle !== false,
  };
}

/** Compute symmetric TradingView-style footprint column geometry centered on `x` with center OHLC spine. */
export function computeFootprintColumnLayout(spacing: number, showCandle = true): FootprintColumnLayout {
  const colW = Math.max(6, Math.min(spacing - 2, spacing * 0.86));
  const candleW = showCandle ? (colW >= 32 ? 3 : colW >= 14 ? 2.5 : 2) : 0;
  const dividerW = showCandle ? candleW : 1;
  const halfW = Math.max(2, (colW - dividerW) / 2);
  const clusterW = dividerW + halfW * 2;
  const showBidAskNumbers = halfW >= MIN_NUMBERED_HALF_W;
  const showDeltaNumbers = colW >= 32;
  return {
    colW,
    candleW,
    clusterOffset: 0,
    clusterW,
    halfW,
    showBidAskNumbers,
    showDeltaNumbers,
    showSummaryFooter: showBidAskNumbers,
    imbalanceBarW: 2,
  };
}

/** Compact order-flow quantity formatter that preserves significant decimals for fractional crypto sizes (e.g. 0.0042 BTC). */
export function fmtCompactQty(n: number): string {
  if (!Number.isFinite(n) || n === 0) return "0";
  const abs = Math.abs(n);
  if (abs >= 1e9) return `${(n / 1e9).toFixed(1)}G`;
  if (abs >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (abs >= 1e4) return `${(n / 1e3).toFixed(0)}k`;
  if (abs >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  if (abs >= 100) return `${Math.round(n)}`;
  if (abs >= 10) return n.toFixed(1).replace(/\.0$/, "");
  if (abs >= 1) return n.toFixed(2).replace(/\.?0+$/, "");
  if (abs >= 0.01) return n.toFixed(3).replace(/\.?0+$/, "");
  if (abs >= 0.001) return n.toFixed(4).replace(/\.?0+$/, "");
  if (abs >= 0.0001) return n.toFixed(5).replace(/\.?0+$/, "");
  if (abs >= 1e-6) return n.toFixed(6).replace(/\.?0+$/, "");
  return n.toExponential(1);
}

/** TradingView-style tabular Footprint cell formatter: scales precision to `refMax` so tiny dust never creates 8-char squashed strings. */
export function fmtFootprintCellQty(n: number, refMax = 1): string {
  if (!Number.isFinite(n) || n === 0) return "0";
  const abs = Math.abs(n);
  if (abs >= 1e9) return `${(n / 1e9).toFixed(1).replace(/\.0$/, "")}B`;
  if (abs >= 1e6) return `${(n / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
  if (abs >= 1e4) return `${(n / 1e3).toFixed(0)}K`;
  if (abs >= 1e3) return `${(n / 1e3).toFixed(1).replace(/\.0$/, "")}K`;
  if (abs >= 100) return `${Math.round(n)}`;
  if (abs >= 10) return n.toFixed(1).replace(/\.0$/, "");
  if (abs >= 1) return n.toFixed(2).replace(/\.?0+$/, "");
  if (refMax >= 0.2) return abs < 0.005 ? "0" : n.toFixed(2).replace(/\.?0+$/, "");
  if (refMax >= 0.02) return abs < 0.0005 ? "0" : n.toFixed(3).replace(/\.?0+$/, "");
  if (abs >= 0.001) return n.toFixed(4).replace(/\.?0+$/, "");
  return n.toPrecision(2);
}

/** Choose a clean integer multiple of `baseStep` whose on-screen height is >= `targetCellPx` (auto tick-step). */
export function computeAutoFootprintStep(
  baseStep: number,
  pricePerPx: number,
  targetCellPx = MIN_AUTO_CELL_PX,
): number {
  const base = Number.isFinite(baseStep) && baseStep > 0 ? baseStep : 0.01;
  if (!Number.isFinite(pricePerPx) || pricePerPx <= 0 || targetCellPx <= 0) return base;
  const needed = pricePerPx * targetCellPx;
  if (needed <= base * (1 + 1e-9)) return base;

  const rawMult = needed / base;
  let mult: number;
  if (rawMult <= 10) {
    if (rawMult <= 2) mult = 2;
    else if (rawMult <= 3) mult = 3;
    else if (rawMult <= 4) mult = 4;
    else if (rawMult <= 5) mult = 5;
    else if (rawMult <= 6) mult = 6;
    else if (rawMult <= 8) mult = 8;
    else mult = 10;
  } else {
    const exp = Math.floor(Math.log10(rawMult));
    const pow = 10 ** exp;
    const norm = rawMult / pow;
    const nice = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 4 ? 4 : norm <= 5 ? 5 : 10;
    mult = Math.max(1, Math.round(nice * pow));
    if (mult < rawMult) mult = Math.ceil(rawMult);
  }
  return Number((mult * base).toPrecision(10));
}

export function isDarkHex(hex: string): boolean {
  const m = /^#?([0-9a-f]{6})/i.exec(hex.trim());
  if (!m) return true;
  const v = parseInt(m[1], 16);
  const lum = 0.299 * ((v >> 16) & 255) + 0.587 * ((v >> 8) & 255) + 0.114 * (v & 255);
  return lum < 140;
}

export function lowerBoundTimes(times: ArrayLike<number>, target: number): number {
  let lo = 0;
  let hi = times.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (times[mid] < target) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

export function resolveTargetCellPx(
  cluster: ResolvedFootprintSettings["cluster"],
  layout: FootprintColumnLayout,
): number {
  const wantDetailedStep = cluster === "bidAsk"
    ? layout.showBidAskNumbers
    : cluster === "delta"
      ? layout.showDeltaNumbers
      : false;
  return wantDetailedStep ? MIN_AUTO_CELL_PX : MID_AUTO_CELL_PX;
}

export function resolveBarStep(effectiveStep: number, barBase: number): number {
  return effectiveStep <= barBase * 1.0001
    ? barBase
    : Number((Math.ceil((effectiveStep - barBase * 1e-9) / barBase) * barBase).toPrecision(10));
}

export function computeLevelMetrics(levels: readonly FootprintLevelData[]): FootprintLevelMetrics {
  let maxSide = 1e-12;
  let maxTotal = 1e-12;
  let maxAbsDelta = 1e-12;
  for (const lvl of levels) {
    if (lvl.buyVolume > maxSide) maxSide = lvl.buyVolume;
    if (lvl.sellVolume > maxSide) maxSide = lvl.sellVolume;
    if (lvl.totalVolume > maxTotal) maxTotal = lvl.totalVolume;
    if (Math.abs(lvl.delta) > maxAbsDelta) maxAbsDelta = Math.abs(lvl.delta);
  }
  return { maxSide, maxTotal, maxAbsDelta };
}

export function computeRowGeometry(yTop: number, yBot: number): FootprintRowGeometry {
  const top = Math.min(yTop, yBot);
  const rawH = Math.abs(yBot - yTop);
  const rowGap = rawH >= 6 ? 1 : rawH >= 3.5 ? 0.5 : 0;
  const cellH = Math.max(1.5, rawH - rowGap);
  return { top, rawH, cellH, midY: top + cellH / 2, rowDetailed: cellH >= MIN_NUMBERED_CELL_H };
}

export function computeBidAskCellAlpha(
  volume: number,
  maxSide: number,
  inVA: boolean,
  detailed: boolean,
  imbalance: boolean,
): number {
  if (volume <= 0) return inVA ? 0.06 : 0.025;
  const curve = Math.pow(Math.min(1, volume / maxSide), 0.58);
  if (detailed) {
    if (imbalance) return inVA ? 0.62 : 0.44;
    return inVA ? 0.18 + 0.46 * curve : 0.06 + 0.18 * curve;
  }
  return inVA ? 0.30 + 0.62 * curve : 0.09 + 0.22 * curve;
}

export function computeDeltaCellAlpha(
  delta: number,
  maxAbsDelta: number,
  inVA: boolean,
  detailed: boolean,
): number {
  const curve = Math.pow(Math.min(1, Math.abs(delta) / maxAbsDelta), 0.58);
  return detailed
    ? (inVA ? 0.20 + 0.44 * curve : 0.08 + 0.20 * curve)
    : (inVA ? 0.30 + 0.58 * curve : 0.10 + 0.24 * curve);
}

/** Partition visible bars into renderable footprint trade bars vs skeleton candlestick bars. */
export function classifyVisibleFootprintBars(params: {
  allOhlc: FootprintSeriesBars | null;
  bars: ReadonlyMap<number, FootprintBarData>;
  barTimes: readonly number[];
  fromTime: number;
  toTime: number;
  timeToX: (time: number) => number | null;
  ohlcAt?: (time: number) => FootprintOhlcBar | null;
}): {
  hasOhlcFeed: boolean;
  visibleTradeBars: VisibleFootprintBar[];
  skeletonOhlcBars: SkeletonOhlcBar[];
} {
  const { allOhlc, bars, barTimes, fromTime, toTime, timeToX, ohlcAt } = params;
  const hasOhlcFeed = Boolean(allOhlc && allOhlc.time.length > 0);
  const visibleTradeBars: VisibleFootprintBar[] = [];
  const skeletonOhlcBars: SkeletonOhlcBar[] = [];

  if (hasOhlcFeed && allOhlc) {
    const lastBarIdx = allOhlc.time.length - 1;
    const startIdx = Math.max(0, lowerBoundTimes(allOhlc.time, fromTime - 86_400_000) - 1);
    for (let i = startIdx; i < allOhlc.time.length; i++) {
      const time = allOhlc.time[i];
      if (time > toTime + 86_400_000) break;
      const x = timeToX(time);
      if (x === null) continue;
      const ohlc: FootprintOhlcBar = {
        open: allOhlc.open[i], high: allOhlc.high[i], low: allOhlc.low[i], close: allOhlc.close[i],
        volume: allOhlc.volume ? allOhlc.volume[i] : null,
      };
      const fpBar = bars.get(time);
      if (fpBar && hasBarTradeData(fpBar) && !isPartialHistoricalFootprintBar(fpBar, ohlc, i === lastBarIdx)) {
        visibleTradeBars.push({ bar: fpBar, x, ohlc });
      } else {
        skeletonOhlcBars.push({ ohlc, x });
      }
    }
    return { hasOhlcFeed, visibleTradeBars, skeletonOhlcBars };
  }

  const lastTime = barTimes.length ? barTimes[barTimes.length - 1] : null;
  for (const time of barTimes) {
    if (time < fromTime - 86_400_000 || time > toTime + 86_400_000) continue;
    const x = timeToX(time);
    if (x === null) continue;
    const bar = bars.get(time);
    if (!bar || !hasBarTradeData(bar)) continue;
    const ohlc = ohlcAt?.(time) ?? null;
    if (isPartialHistoricalFootprintBar(bar, ohlc, time === lastTime)) {
      if (ohlc) skeletonOhlcBars.push({ ohlc, x });
      continue;
    }
    visibleTradeBars.push({ bar, x, ohlc });
  }
  return { hasOhlcFeed, visibleTradeBars, skeletonOhlcBars };
}

/** Decide degradation reason, canvas-takeover flag, and render mode from spacing & visible bars. */
export function decideFootprintRenderMode(params: {
  spacing: number;
  hasOhlcFeed: boolean;
  visibleTradeCount: number;
  skeletonCount: number;
  loading: boolean;
}): FootprintRenderDecision {
  const { spacing, hasOhlcFeed, visibleTradeCount, skeletonCount, loading } = params;
  if (spacing < MIN_FOOTPRINT_SPACING) {
    return { degrade: "zoom", canvasActive: hasOhlcFeed, mode: "zoom_candles" };
  }
  if (visibleTradeCount === 0 && skeletonCount === 0) {
    return {
      degrade: hasOhlcFeed && !loading ? "no_trades" : null,
      canvasActive: hasOhlcFeed,
      mode: "empty",
    };
  }
  return {
    degrade: visibleTradeCount > 0 || !hasOhlcFeed || loading ? null : "no_trades",
    canvasActive: hasOhlcFeed || visibleTradeCount > 0,
    mode: "footprint",
  };
}
