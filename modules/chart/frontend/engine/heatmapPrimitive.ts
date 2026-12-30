/* Liquidity & Liquidation Heatmap canvas primitive on Lightweight Charts (ISeriesPrimitive inside main price pane).
   Supports both single-channel order-book snapshots ({ price, qty, side }) and dual-channel liquidation cluster grids
   ({ price, longQty, shortQty }) with per-channel P95 normalization and bipolar / intensity color ramps. */
import type {
  IChartApiBase, IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesApi, ISeriesPrimitive,
  SeriesAttachedParameter, SeriesType,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import type { HeatmapGridData } from "../wire";
import type { ChartColors } from "./theme";
import { isDarkHex } from "./footprintPrimitive";

export interface HeatmapSingleLevel {
  price: number;
  qty: number;
  side: "bid" | "ask";
  longQty?: undefined;
  shortQty?: undefined;
}

export interface HeatmapDualLevel {
  price: number;
  longQty: number;
  shortQty: number;
  qty?: number;
}

export type HeatmapLevel = HeatmapSingleLevel | HeatmapDualLevel;

/** Backward-compatible single-channel order-book snapshot consumed by HeatmapController & DomController. */
export interface HeatmapSnapshot {
  time: number;
  levels: { price: number; qty: number; side: "bid" | "ask" }[];
}

export interface HeatmapDualSnapshot {
  time: number;
  levels: HeatmapDualLevel[];
}

export type AnyHeatmapSnapshot = HeatmapSnapshot | HeatmapDualSnapshot;

export type HeatmapColorMode = "single" | "bipolar" | "intensity";

export const MAX_HEATMAP_SNAPSHOTS = 2500;
const MIN_HEATMAP_COL_PX = 2;
const HEAT_HIST_BINS = 256;
const HEAT_HIST_MIN_LOG2 = -32;
const HEAT_HIST_SCALE = 3;

function isDualLevel(lvl: HeatmapLevel): lvl is HeatmapDualLevel {
  return lvl.longQty !== undefined || lvl.shortQty !== undefined;
}

function levelTotalQty(lvl: HeatmapLevel): number {
  if (isDualLevel(lvl)) {
    return Math.max(0, lvl.longQty ?? 0) + Math.max(0, lvl.shortQty ?? 0);
  }
  return Math.max(0, lvl.qty ?? 0);
}

/** Order-book / intensity ramp: dark-blue -> teal/cyan -> bright amber (restrained translucency so legend & candles stay crisp). */
export function heatColor(ratio: number, isDark: boolean): string {
  const t = Math.max(0, Math.min(1, ratio));
  if (t < 0.04) return "transparent";
  const w = Math.pow(t, 1.3);
  const alpha = isDark ? 0.06 + w * 0.38 : 0.05 + w * 0.30;
  if (t < 0.45) {
    const k = t / 0.45;
    const r = Math.round(18 + k * 24);
    const g = Math.round(62 + k * 108);
    const b = Math.round(150 + k * 65);
    return `rgba(${r},${g},${b},${alpha.toFixed(3)})`;
  }
  const k = (t - 0.45) / 0.55;
  const r = Math.round(42 + k * 210);
  const g = Math.round(170 + k * 34);
  const b = Math.round(215 - k * 175);
  return `rgba(${r},${g},${b},${alpha.toFixed(3)})`;
}

/** Dual-channel bipolar liquidation ramp: warm red/orange for long liquidations vs cyan/teal for short liquidations. */
export function bipolarHeatColor(longRatio: number, shortRatio: number, isDark: boolean): string {
  const lr = Math.max(0, Math.min(1, longRatio));
  const sr = Math.max(0, Math.min(1, shortRatio));
  const peak = Math.max(lr, sr);
  if (peak < 0.04) return "transparent";
  if (lr >= sr) {
    // Warm red -> amber-orange ramp for long liquidation clusters below price.
    const k = lr;
    const w = Math.pow(k, 1.35);
    const r = Math.round(195 + k * 55);
    const g = Math.round(52 + k * 96);
    const b = Math.round(58 - k * 24);
    const alpha = isDark ? 0.06 + w * 0.38 : 0.05 + w * 0.30;
    return `rgba(${r},${g},${b},${alpha.toFixed(3)})`;
  }
  // Cool teal -> bright cyan ramp for short liquidation clusters above price.
  const k = sr;
  const w = Math.pow(k, 1.35);
  const r = Math.round(24 + k * 42);
  const g = Math.round(145 + k * 85);
  const b = Math.round(168 + k * 72);
  const alpha = isDark ? 0.06 + w * 0.38 : 0.05 + w * 0.30;
  return `rgba(${r},${g},${b},${alpha.toFixed(3)})`;
}

function qtyToHistBin(q: number): number {
  const b = Math.floor((Math.log2(q) - HEAT_HIST_MIN_LOG2) * HEAT_HIST_SCALE);
  return b < 0 ? 0 : b >= HEAT_HIST_BINS ? HEAT_HIST_BINS - 1 : b;
}

function histBinToQty(b: number): number {
  return 2 ** ((b + 0.5) / HEAT_HIST_SCALE + HEAT_HIST_MIN_LOG2);
}

function computeHistP95(hist: Int32Array, total: number): number {
  if (total <= 0) return 1;
  const target = Math.max(1, Math.ceil(total * 0.95));
  let acc = 0;
  for (let b = 0; b < HEAT_HIST_BINS; b++) {
    acc += hist[b];
    if (acc >= target) return histBinToQty(b) || 1;
  }
  return histBinToQty(HEAT_HIST_BINS - 1) || 1;
}

interface HeatmapEntry {
  snap: AnyHeatmapSnapshot;
  inferredStep: number;
  bins: number[];
  longBins: number[];
  shortBins: number[];
}

export interface RenderedHeatmapLevel {
  price: number;
  qty: number;
  longQty?: number;
  shortQty?: number;
}

export interface RenderedHeatmapColumn {
  x: number;
  colW: number;
  inferredStep: number;
  levels: RenderedHeatmapLevel[];
}

function buildHeatmapEntry(snap: AnyHeatmapSnapshot): HeatmapEntry {
  let inferredStep = 0;
  if (snap.levels.length >= 2) {
    const prices = snap.levels.map(l => l.price).sort((a, b) => a - b);
    let minDiff = Infinity;
    for (let i = 1; i < prices.length; i++) {
      const d = prices[i] - prices[i - 1];
      if (d > 1e-12 && d < minDiff) minDiff = d;
    }
    inferredStep = Number.isFinite(minDiff) ? minDiff : 0;
  }
  const bins: number[] = [];
  const longBins: number[] = [];
  const shortBins: number[] = [];
  for (const lvl of snap.levels) {
    const total = levelTotalQty(lvl);
    if (total > 0 && Number.isFinite(total)) bins.push(qtyToHistBin(total));
    if (isDualLevel(lvl)) {
      if (lvl.longQty > 0 && Number.isFinite(lvl.longQty)) longBins.push(qtyToHistBin(lvl.longQty));
      if (lvl.shortQty > 0 && Number.isFinite(lvl.shortQty)) shortBins.push(qtyToHistBin(lvl.shortQty));
    }
  }
  return { snap, inferredStep, bins, longBins, shortBins };
}

/** Aggregate visible snapshots into >= 2px pixel columns when zoomed out so thin bands never vanish. */
export function buildHeatmapColumns(
  visible: readonly { entry: Pick<HeatmapEntry, "snap" | "inferredStep">; x: number }[],
  spacing: number,
  mediaWidth: number,
): RenderedHeatmapColumn[] {
  if (!visible.length) return [];
  let minDx = Infinity;
  let denseCount = 0;
  for (let i = 1; i < visible.length; i++) {
    const dx = Math.abs(visible[i].x - visible[i - 1].x);
    if (dx < minDx) minDx = dx;
    if (dx < MIN_HEATMAP_COL_PX) denseCount++;
  }
  const needsBucket = visible.length >= 2 && (denseCount > 0 || (Number.isFinite(minDx) && minDx < MIN_HEATMAP_COL_PX));
  if (!needsBucket) {
    const colW = Number.isFinite(minDx)
      ? Math.max(MIN_HEATMAP_COL_PX, Math.min(Math.max(MIN_HEATMAP_COL_PX, spacing), minDx))
      : Math.max(MIN_HEATMAP_COL_PX, spacing);
    const cols: RenderedHeatmapColumn[] = [];
    for (const { entry, x } of visible) {
      if (x + colW < 0 || x - colW > mediaWidth) continue;
      cols.push({
        x,
        colW,
        inferredStep: entry.inferredStep,
        levels: entry.snap.levels.map(lvl => (
          isDualLevel(lvl)
            ? { price: lvl.price, qty: lvl.longQty + lvl.shortQty, longQty: lvl.longQty, shortQty: lvl.shortQty }
            : { price: lvl.price, qty: lvl.qty }
        )),
      });
    }
    return cols;
  }

  // Bucket dense zoomed-out snapshots by pixel column, keeping the peak liquidity/cluster per price level.
  const bucketPx = Math.max(MIN_HEATMAP_COL_PX, Math.min(4, mediaWidth > 0 ? Math.ceil(mediaWidth / 360) : MIN_HEATMAP_COL_PX));
  const buckets = new Map<number, {
    inferredStep: number;
    byPrice: Map<number, { qty: number; longQty: number; shortQty: number; dual: boolean }>;
  }>();
  for (const { entry, x } of visible) {
    if (x + bucketPx < 0 || x - bucketPx > mediaWidth) continue;
    const key = Math.floor(x / bucketPx);
    let slot = buckets.get(key);
    if (!slot) {
      slot = { inferredStep: entry.inferredStep, byPrice: new Map() };
      buckets.set(key, slot);
    } else if (entry.inferredStep > 0 && (slot.inferredStep <= 0 || entry.inferredStep < slot.inferredStep)) {
      slot.inferredStep = entry.inferredStep;
    }
    for (const lvl of entry.snap.levels) {
      const prev = slot.byPrice.get(lvl.price);
      if (isDualLevel(lvl)) {
        const lq = Math.max(0, lvl.longQty);
        const sq = Math.max(0, lvl.shortQty);
        if (!prev) {
          slot.byPrice.set(lvl.price, { qty: lq + sq, longQty: lq, shortQty: sq, dual: true });
        } else {
          prev.longQty = Math.max(prev.longQty, lq);
          prev.shortQty = Math.max(prev.shortQty, sq);
          prev.qty = Math.max(prev.qty, prev.longQty + prev.shortQty);
          prev.dual = true;
        }
      } else {
        const q = Math.max(0, lvl.qty);
        if (!prev) {
          slot.byPrice.set(lvl.price, { qty: q, longQty: 0, shortQty: 0, dual: false });
        } else if (q > prev.qty) {
          prev.qty = q;
        }
      }
    }
  }

  const cols: RenderedHeatmapColumn[] = [];
  for (const [key, slot] of buckets.entries()) {
    const levels: RenderedHeatmapLevel[] = [];
    for (const [price, rec] of slot.byPrice.entries()) {
      levels.push(rec.dual ? { price, qty: rec.qty, longQty: rec.longQty, shortQty: rec.shortQty } : { price, qty: rec.qty });
    }
    cols.push({
      x: (key + 0.5) * bucketPx,
      colW: bucketPx,
      inferredStep: slot.inferredStep,
      levels,
    });
  }
  cols.sort((a, b) => a.x - b.x);
  return cols;
}

export class HeatmapPrimitive implements ISeriesPrimitive<number> {
  private chart: IChartApiBase<number> | null = null;
  private series: ISeriesApi<SeriesType, number> | null = null;
  private request: () => void = () => undefined;
  private enabled = false;
  private colorMode: HeatmapColorMode = "single";
  /** Entries kept strictly sorted ascending by `snap.time` with precomputed step & histogram bins (zero per-frame sort). */
  private entries: HeatmapEntry[] = [];
  private liveTimes = new Set<number>();
  private qtyHist = new Int32Array(HEAT_HIST_BINS);
  private qtyTotal = 0;
  private cachedP95 = 1;
  private longHist = new Int32Array(HEAT_HIST_BINS);
  private longTotal = 0;
  private cachedLongP95 = 1;
  private shortHist = new Int32Array(HEAT_HIST_BINS);
  private shortTotal = 0;
  private cachedShortP95 = 1;
  private priceStep = 0;
  private intensity = 1;
  private colors: ChartColors;
  private readonly view: IPrimitivePaneView;

  constructor(colors: ChartColors, private readonly timeToX?: (timeMs: number) => number | null) {
    this.colors = colors;
    this.view = {
      zOrder: () => "bottom",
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
    this.chart = null;
    this.series = null;
  }

  updateAllViews(): void {}
  paneViews(): readonly IPrimitivePaneView[] { return [this.view]; }

  configure(options: {
    enabled: boolean;
    priceStep?: number;
    intensity?: number;
    colors?: ChartColors;
    colorMode?: HeatmapColorMode;
  }): void {
    this.enabled = options.enabled;
    if (options.priceStep !== undefined) this.priceStep = options.priceStep;
    if (options.intensity !== undefined) this.intensity = options.intensity;
    if (options.colors) this.colors = options.colors;
    if (options.colorMode !== undefined) this.colorMode = options.colorMode;
    this.request();
  }

  /** Load a dual-channel liquidation heatmap grid directly from backend `heatmapGrid`. */
  setDualChannelGrid(grid: HeatmapGridData | null): void {
    if (!grid || !grid.columns.length) {
      this.clear();
      return;
    }
    this.colorMode = grid.colorMode === "intensity" ? "intensity" : "bipolar";
    this.priceStep = grid.priceStep > 0 ? grid.priceStep : 0;
    const snapshots: HeatmapDualSnapshot[] = grid.columns.map(col => ({
      time: col.time,
      levels: col.levels.map(lvl => ({
        price: lvl.price,
        longQty: lvl.longQty,
        shortQty: lvl.shortQty,
      })),
    }));
    this.setEntries(snapshots);
  }

  private addEntryHist(entry: HeatmapEntry): void {
    for (const b of entry.bins) this.qtyHist[b]++;
    this.qtyTotal += entry.bins.length;
    for (const b of entry.longBins) this.longHist[b]++;
    this.longTotal += entry.longBins.length;
    for (const b of entry.shortBins) this.shortHist[b]++;
    this.shortTotal += entry.shortBins.length;
  }

  private removeEntryHist(entry: HeatmapEntry): void {
    for (const b of entry.bins) this.qtyHist[b]--;
    this.qtyTotal -= entry.bins.length;
    for (const b of entry.longBins) this.longHist[b]--;
    this.longTotal -= entry.longBins.length;
    for (const b of entry.shortBins) this.shortHist[b]--;
    this.shortTotal -= entry.shortBins.length;
  }

  private updateCachedP95(): void {
    this.cachedP95 = computeHistP95(this.qtyHist, this.qtyTotal);
    this.cachedLongP95 = computeHistP95(this.longHist, this.longTotal);
    this.cachedShortP95 = computeHistP95(this.shortHist, this.shortTotal);
  }

  private lowerBoundTime(time: number): number {
    let lo = 0;
    let hi = this.entries.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (this.entries[mid].snap.time < time) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  private rebuildHistogram(): void {
    this.qtyHist.fill(0);
    this.qtyTotal = 0;
    this.longHist.fill(0);
    this.longTotal = 0;
    this.shortHist.fill(0);
    this.shortTotal = 0;
    for (const entry of this.entries) this.addEntryHist(entry);
    this.updateCachedP95();
  }

  private setEntries(snapshots: AnyHeatmapSnapshot[]): void {
    const sorted = [...snapshots].sort((a, b) => a.time - b.time);
    const trimmed = sorted.length > MAX_HEATMAP_SNAPSHOTS ? sorted.slice(sorted.length - MAX_HEATMAP_SNAPSHOTS) : sorted;
    this.entries = trimmed.map(buildHeatmapEntry);
    this.liveTimes.clear();
    this.rebuildHistogram();
    this.request();
  }

  setSnapshots(snapshots: HeatmapSnapshot[]): void {
    this.setEntries(snapshots);
  }

  /** Merge historical snapshots with in-memory live snapshots by timestamp without clearing live data. */
  mergeSnapshots(history: HeatmapSnapshot[]): void {
    if (!history.length && !this.entries.length) return;
    const byTime = new Map<number, HeatmapEntry>();
    for (const snap of history) byTime.set(snap.time, buildHeatmapEntry(snap));
    for (const entry of this.entries) {
      if (this.liveTimes.has(entry.snap.time) || !byTime.has(entry.snap.time)) {
        byTime.set(entry.snap.time, entry);
      }
    }
    const merged = [...byTime.values()].sort((a, b) => a.snap.time - b.snap.time);
    if (merged.length > MAX_HEATMAP_SNAPSHOTS) {
      const dropCount = merged.length - MAX_HEATMAP_SNAPSHOTS;
      for (let i = 0; i < dropCount; i++) {
        this.liveTimes.delete(merged[i].snap.time);
      }
      this.entries = merged.slice(dropCount);
    } else {
      this.entries = merged;
    }
    this.rebuildHistogram();
    this.request();
  }

  upsertSnapshot(snapshot: HeatmapSnapshot): void {
    const entry = buildHeatmapEntry(snapshot);
    this.liveTimes.add(snapshot.time);
    const len = this.entries.length;
    if (len > 0 && this.entries[len - 1].snap.time === snapshot.time) {
      this.removeEntryHist(this.entries[len - 1]);
      this.entries[len - 1] = entry;
      this.addEntryHist(entry);
    } else if (len === 0 || snapshot.time > this.entries[len - 1].snap.time) {
      this.entries.push(entry);
      this.addEntryHist(entry);
    } else {
      const idx = this.lowerBoundTime(snapshot.time);
      if (idx < len && this.entries[idx].snap.time === snapshot.time) {
        this.removeEntryHist(this.entries[idx]);
        this.entries[idx] = entry;
        this.addEntryHist(entry);
      } else {
        this.entries.splice(idx, 0, entry);
        this.addEntryHist(entry);
      }
    }
    while (this.entries.length > MAX_HEATMAP_SNAPSHOTS) {
      const dropped = this.entries.shift()!;
      this.removeEntryHist(dropped);
      this.liveTimes.delete(dropped.snap.time);
    }
    this.updateCachedP95();
    this.request();
  }

  snapshotCount(): number {
    return this.entries.length;
  }

  liveTimeCount(): number {
    return this.liveTimes.size;
  }

  currentColorMode(): HeatmapColorMode {
    return this.colorMode;
  }

  channelP95(): { total: number; long: number; short: number } {
    return { total: this.cachedP95, long: this.cachedLongP95, short: this.cachedShortP95 };
  }

  hasSnapshotInRange(fromMs: number, toMs: number, marginMs = 60_000): boolean {
    if (!this.entries.length) return false;
    const lo = this.lowerBoundTime(fromMs - marginMs);
    return lo < this.entries.length && this.entries[lo].snap.time <= toMs + marginMs;
  }

  clear(): void {
    this.entries = [];
    this.liveTimes.clear();
    this.qtyHist.fill(0);
    this.qtyTotal = 0;
    this.cachedP95 = 1;
    this.longHist.fill(0);
    this.longTotal = 0;
    this.cachedLongP95 = 1;
    this.shortHist.fill(0);
    this.shortTotal = 0;
    this.cachedShortP95 = 1;
    this.request();
  }

  private levelColor(lvl: RenderedHeatmapLevel, scale: number, longScale: number, shortScale: number, dark: boolean): string {
    if (this.colorMode === "bipolar" && (lvl.longQty !== undefined || lvl.shortQty !== undefined)) {
      return bipolarHeatColor((lvl.longQty ?? 0) / longScale, (lvl.shortQty ?? 0) / shortScale, dark);
    }
    return heatColor(lvl.qty / scale, dark);
  }

  private draw(target: CanvasRenderingTarget2D): void {
    if (!this.enabled || !this.chart || !this.series || !this.entries.length) return;
    const ts = this.chart.timeScale();
    const series = this.series;
    const spacing = Math.max(MIN_HEATMAP_COL_PX, ts.options().barSpacing);
    const dark = isDarkHex(this.colors.background);

    // Slice to the visible time window via binary search (zero full-buffer scan or sort).
    const visibleRange = ts.getVisibleRange();
    let startIdx = 0;
    let endIdx = this.entries.length;
    if (visibleRange) {
      const fromMs = Number(visibleRange.from);
      const toMs = Number(visibleRange.to);
      if (Number.isFinite(fromMs) && Number.isFinite(toMs)) {
        const pad = Math.max(120_000, (toMs - fromMs) * 0.15);
        startIdx = Math.max(0, this.lowerBoundTime(fromMs - pad) - 1);
        endIdx = Math.min(this.entries.length, this.lowerBoundTime(toMs + pad) + 1);
      }
    }

    const visible: { entry: HeatmapEntry; x: number }[] = [];
    for (let i = startIdx; i < endIdx; i++) {
      const entry = this.entries[i];
      const x = this.timeToX ? this.timeToX(entry.snap.time) : ts.timeToCoordinate(entry.snap.time);
      if (x === null) continue;
      visible.push({ entry, x });
    }
    if (!visible.length) return;
    const gain = Math.max(0.2, this.intensity);
    const scale = Math.max(1e-9, this.cachedP95 / gain);
    const longScale = Math.max(1e-9, this.cachedLongP95 / gain);
    const shortScale = Math.max(1e-9, this.cachedShortP95 / gain);

    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, mediaSize.width, mediaSize.height);
      ctx.clip();

      const columns = buildHeatmapColumns(visible, spacing, mediaSize.width);
      for (const col of columns) {
        const step = this.priceStep > 0 ? this.priceStep : col.inferredStep;
        for (const lvl of col.levels) {
          const yMid = series.priceToCoordinate(lvl.price);
          if (yMid === null) continue;
          let bandH = 3;
          if (step > 0) {
            const yNext = series.priceToCoordinate(lvl.price + step);
            if (yNext !== null) bandH = Math.max(2.5, Math.abs(yMid - yNext));
          }
          const top = yMid - bandH / 2;
          if (top + bandH < 0 || top > mediaSize.height) continue;
          const color = this.levelColor(lvl, scale, longScale, shortScale, dark);
          if (color === "transparent") continue;
          ctx.fillStyle = color;
          ctx.fillRect(col.x - col.colW / 2, top, col.colW + 0.5, bandH);
        }
      }

      ctx.restore();
    });
  }
}
