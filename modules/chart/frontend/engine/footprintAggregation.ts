/* Pure, DOM/Canvas-free Volume Footprint data types, bucketing, Value Area, POC, and diagonal imbalance math. */

export interface FootprintLevelData {
  price: number;
  buyVolume: number;
  sellVolume: number;
  totalVolume: number;
  delta: number;
  buyImbalance: boolean;
  sellImbalance: boolean;
}

export interface ImbalanceRunData {
  fromPrice: number;
  toPrice: number;
  count: number;
}

export interface FootprintOhlcBar {
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number | null;
}

export interface FootprintSeriesBars {
  time: ArrayLike<number>;
  open: ArrayLike<number>;
  high: ArrayLike<number>;
  low: ArrayLike<number>;
  close: ArrayLike<number>;
  volume?: ArrayLike<number | null>;
}

export interface FootprintBarData {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  buyVolume: number;
  sellVolume: number;
  delta: number;
  poc: number | null;
  sideKind: string;
  buyImbalanceRuns: ImbalanceRunData[];
  sellImbalanceRuns: ImbalanceRunData[];
  levels: FootprintLevelData[];
}

export interface AggregatedFootprint {
  step: number;
  levels: FootprintLevelData[];
  poc: number | null;
  vah: number | null;
  val: number | null;
  buyImbalanceRuns: ImbalanceRunData[];
  sellImbalanceRuns: ImbalanceRunData[];
}

export function hasBarTradeData(bar: FootprintBarData): boolean {
  return bar.levels.length > 0 && (bar.buyVolume > 0 || bar.sellVolume > 0 || bar.volume > 0);
}

/** Detect a closed historical bar whose partial footprint trades cover < 35% of candle range and < 30% of candle volume.
    Such incomplete historical bars render as standard candlesticks until full data arrives (never floating numbers). */
export function isPartialHistoricalFootprintBar(
  bar: FootprintBarData,
  ohlc: FootprintOhlcBar | null,
  isLastBar: boolean,
): boolean {
  if (isLastBar || !ohlc) return false;
  const ohlcRange = ohlc.high - ohlc.low;
  if (!(ohlcRange > 0)) return false;
  let fpLow = bar.low;
  let fpHigh = bar.high;
  if (bar.levels.length > 0) {
    let minLvl = Infinity;
    let maxLvl = -Infinity;
    for (const lvl of bar.levels) {
      if (lvl.price < minLvl) minLvl = lvl.price;
      if (lvl.price > maxLvl) maxLvl = lvl.price;
    }
    if (Number.isFinite(minLvl) && Number.isFinite(maxLvl)) {
      fpLow = Math.min(fpLow, minLvl);
      fpHigh = Math.max(fpHigh, maxLvl);
    }
  }
  const coveredRange = Math.max(0, fpHigh - fpLow);
  const rangeInsufficient = coveredRange < ohlcRange * 0.35;
  const klineVol = ohlc.volume;
  const volumeInsufficient = typeof klineVol === "number" && Number.isFinite(klineVol) && klineVol > 0
    ? bar.volume < klineVol * 0.30
    : bar.levels.length <= 1;
  return rangeInsufficient && volumeInsufficient;
}

/** Merge a footprint bar with its underlying chart OHLC bar so an unclosed live bar (e.g. 1D) retains full-bar amplitude. */
export function resolveFootprintCandleRange(
  bar: FootprintOhlcBar,
  ohlc: FootprintOhlcBar | null,
  effectiveStep: number,
): { open: number; high: number; low: number; close: number; partialCoverage: boolean } {
  if (!ohlc) return { open: bar.open, high: bar.high, low: bar.low, close: bar.close, partialCoverage: false };
  const high = Math.max(ohlc.high, bar.high);
  const low = Math.min(ohlc.low, bar.low);
  const tol = Math.max(effectiveStep * 0.5, (high - low) * 0.05);
  const partialCoverage = (high - low) > effectiveStep && ((high - bar.high) > tol || (bar.low - low) > tol);
  return { open: ohlc.open, high, low, close: ohlc.close, partialCoverage };
}

/** Compute standard 70% Value Area (`val`..`vah`) expanding outward from the POC row toward higher volume. */
export function computeValueArea(
  levels: readonly FootprintLevelData[],
  poc: number | null,
  valueAreaFraction = 0.7,
): { vah: number | null; val: number | null } {
  if (!levels.length) return { vah: null, val: null };
  const vols = levels.map(l => (l.totalVolume > 0 ? l.totalVolume : Math.max(0, l.buyVolume + l.sellVolume)));
  let total = 0;
  let pocIdx = 0;
  let bestDist = Infinity;
  let maxVol = -1;
  for (let i = 0; i < levels.length; i++) {
    total += vols[i];
    if (poc !== null) {
      const dist = Math.abs(levels[i].price - poc);
      if (dist < bestDist) {
        bestDist = dist;
        pocIdx = i;
      }
    } else if (vols[i] > maxVol) {
      maxVol = vols[i];
      pocIdx = i;
    }
  }
  if (total <= 0) return { vah: levels[pocIdx].price, val: levels[pocIdx].price };
  const target = total * valueAreaFraction;
  let lo = pocIdx;
  let hi = pocIdx;
  let acc = vols[pocIdx];
  while (acc < target && (lo > 0 || hi < levels.length - 1)) {
    const downVol = lo > 0 ? vols[lo - 1] : -1;
    const upVol = hi < levels.length - 1 ? vols[hi + 1] : -1;
    if (upVol >= downVol) {
      hi++;
      acc += vols[hi];
    } else {
      lo--;
      acc += vols[lo];
    }
  }
  return { val: levels[lo].price, vah: levels[hi].price };
}

function roundToStepDecimals(value: number, step: number): number {
  const decimals = step > 0 ? Math.max(0, Math.min(10, Math.ceil(-Math.log10(step)) + 2)) : 8;
  const scale = 10 ** decimals;
  return Math.round(value * scale) / scale;
}

function computeImbalanceRuns(
  buckets: { idx: number; price: number; flag: boolean }[],
  minRun: number,
): ImbalanceRunData[] {
  const runs: ImbalanceRunData[] = [];
  let start = -1;
  let prevIdx = -1;
  const flush = (end: number) => {
    if (start >= 0 && end - start >= minRun) {
      runs.push({ fromPrice: buckets[start].price, toPrice: buckets[end - 1].price, count: end - start });
    }
  };
  for (let i = 0; i < buckets.length; i++) {
    const item = buckets[i];
    const contiguous = start >= 0 && item.idx === prevIdx + 1;
    if (item.flag) {
      if (start < 0 || !contiguous) {
        flush(i);
        start = i;
      }
      prevIdx = item.idx;
    } else {
      flush(i);
      start = -1;
      prevIdx = -1;
    }
  }
  flush(buckets.length);
  return runs;
}

interface BinnedLevel {
  idx: number;
  price: number;
  buy: number;
  sell: number;
  total: number;
}

function binFootprintLevels(levels: readonly FootprintLevelData[], effectiveStep: number): BinnedLevel[] {
  const map = new Map<number, BinnedLevel>();
  for (const lvl of levels) {
    // Match backend microstructure_calc.py: floor(price / step + 1e-9) * step
    const idx = Math.floor(lvl.price / effectiveStep + 1e-9);
    let slot = map.get(idx);
    if (!slot) {
      slot = { idx, price: roundToStepDecimals(idx * effectiveStep, effectiveStep), buy: 0, sell: 0, total: 0 };
      map.set(idx, slot);
    }
    slot.buy += lvl.buyVolume;
    slot.sell += lvl.sellVolume;
    slot.total += lvl.totalVolume > 0 ? lvl.totalVolume : lvl.buyVolume + lvl.sellVolume;
  }
  return [...map.values()].sort((a, b) => a.idx - b.idx);
}

function findPocPrice(sorted: readonly BinnedLevel[], maxTot: number): number | null {
  if (!sorted.length || maxTot <= 0) return null;
  const mid = 0.5 * (sorted[0].price + sorted[sorted.length - 1].price);
  let bestDist = Infinity;
  let poc: number | null = null;
  for (const b of sorted) {
    if (Math.abs(b.total - maxTot) <= Math.max(1e-12, maxTot * 1e-9)) {
      const dist = Math.abs(b.price - mid);
      if (dist < bestDist || (dist === bestDist && (poc === null || b.price < poc))) {
        bestDist = dist;
        poc = b.price;
      }
    }
  }
  return poc;
}

/** Merge fine footprint levels into `effectiveStep` buckets and recompute POC & diagonal imbalances. */
export function aggregateFootprintBar(
  bar: FootprintBarData,
  effectiveStep: number,
  baseStep: number,
  imbalanceRatio = 3,
  minImbalanceRun = 3,
): AggregatedFootprint {
  const base = baseStep > 0 ? baseStep : 0.01;
  if (!bar.levels.length || effectiveStep <= base * 1.0001) {
    const va = computeValueArea(bar.levels, bar.poc);
    return {
      step: base,
      levels: bar.levels,
      poc: bar.poc,
      vah: va.vah,
      val: va.val,
      buyImbalanceRuns: bar.buyImbalanceRuns,
      sellImbalanceRuns: bar.sellImbalanceRuns,
    };
  }

  const sorted = binFootprintLevels(bar.levels, effectiveStep);
  const byIdx = new Map(sorted.map(b => [b.idx, b]));
  const ratio = Math.max(1.01, imbalanceRatio);
  const totalVol = sorted.reduce((acc, b) => acc + b.total, 0);
  const minImbVol = sorted.length > 0 ? Math.max(0.01 * (totalVol / sorted.length), 1e-9) : 0;
  const levels: FootprintLevelData[] = [];
  const buyFlags: { idx: number; price: number; flag: boolean }[] = [];
  const sellFlags: { idx: number; price: number; flag: boolean }[] = [];
  let maxTot = -1;
  for (const b of sorted) {
    const below = byIdx.get(b.idx - 1);
    const above = byIdx.get(b.idx + 1);
    const buyImbalance = b.buy >= minImbVol && b.buy > 0 && below !== undefined && (below.sell === 0 || b.buy >= ratio * below.sell);
    const sellImbalance = b.sell >= minImbVol && b.sell > 0 && above !== undefined && (above.buy === 0 || b.sell >= ratio * above.buy);
    buyFlags.push({ idx: b.idx, price: b.price, flag: buyImbalance });
    sellFlags.push({ idx: b.idx, price: b.price, flag: sellImbalance });
    levels.push({
      price: b.price, buyVolume: b.buy, sellVolume: b.sell, totalVolume: b.total,
      delta: b.buy - b.sell, buyImbalance, sellImbalance,
    });
    if (b.total > maxTot) maxTot = b.total;
  }

  const poc = findPocPrice(sorted, maxTot);
  const va = computeValueArea(levels, poc);
  return {
    step: effectiveStep,
    levels,
    poc,
    vah: va.vah,
    val: va.val,
    buyImbalanceRuns: computeImbalanceRuns(buyFlags, Math.max(1, minImbalanceRun)),
    sellImbalanceRuns: computeImbalanceRuns(sellFlags, Math.max(1, minImbalanceRun)),
  };
}

/** Resolve the base price step strictly from the currently visible footprint bars so stale history or another symbol cannot skew step size. */
export function resolveVisibleFootprintBaseStep(
  visibleBarTimes: readonly number[],
  barSteps: ReadonlyMap<number, number>,
  fallbackStep: number,
): number {
  let visibleMax = 0;
  for (const time of visibleBarTimes) {
    const s = barSteps.get(time);
    if (s && Number.isFinite(s) && s > visibleMax) visibleMax = s;
  }
  if (visibleMax > 0) return visibleMax;
  return fallbackStep > 0 && Number.isFinite(fallbackStep) ? fallbackStep : 0.01;
}
