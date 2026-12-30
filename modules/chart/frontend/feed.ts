/* One chart's stream data, held in place: bars, indicator rows and comparison values grow row by row; the chart view reads
   them directly. Listeners hear what changed so each piece redraws only itself. Document, status and errors go to the store. */
import { appendBars, barAt, emptyBars, putBar, truncateBars, type Bar, type Bars } from "./engine/bars";
import type { IndicatorData } from "./engine/indicatorView";
import { withDrawingChanges } from "./engine/pinePrimitives";
import type { PriceFormat } from "./engine/precision";
import type { ChartItem } from "./wire";

export type FeedEvent =
  | { kind: "bars"; replace: boolean; replay?: boolean; replayStep?: boolean }
  | { kind: "format" }
  /** `from`: the first row that changed (rows may arrive a frame after their bar). */
  | { kind: "indicator"; id: string; rebuild: boolean; drawings: boolean; profile?: boolean; heatmap?: boolean; from: number }
  /** `from`: the first row that changed (a comparison's rows may come after their bars). */
  | { kind: "comparison"; id: string; replace: boolean; from: number };

export interface ComparisonData { value: (number | null)[]; priceFormat: PriceFormat }

type BarsItem = Extract<ChartItem, { type: "bars" }>;
type IndicatorItem = Extract<ChartItem, { type: "indicator" }>;
type ComparisonItem = Extract<ChartItem, { type: "comparison" }>;

export const MAX_BARS = 50_000;

export class ChartFeed {
  lastReceivedAt: number | null = null;
  bars: Bars = emptyBars();
  priceFormat: PriceFormat = { precision: 2, minMove: 0.01 };
  hasMoreBefore = false;
  hasMoreAfter = false;
  limitReached = false;
  /** True while the latest replace is a temporary filling page before Market's full initial window arrives. */
  partial = false;
  /** True when a sub-minute live source is streaming without full historical archive coverage yet. */
  liveOnly = false;
  /** The box of a brick type's bars (Point & figure draws its marks on it); null on other types. */
  boxSize: number | null = null;
  /** Bars arrived for this window yet (a chart shows nothing before its first replace). */
  loaded = false;
  private windowRows = 0;
  /** Live forming bar tracked separately from closed bars so delayed closed appends never collide with a newer forming tick. */
  private forming: Bar | null = null;
  private hasForming = false;
  get completeWindow(): boolean { return this.loaded && this.bars.time.length >= this.windowRows; }
  get isForming(): boolean { return this.hasForming; }
  get formingTime(): number | null { return this.hasForming && this.forming ? this.forming.time : null; }
  readonly indicators = new Map<string, IndicatorData>();
  readonly comparisons = new Map<string, ComparisonData>();
  private readonly listeners = new Set<(event: FeedEvent) => void>();

  listen(listener: (event: FeedEvent) => void): () => void { this.listeners.add(listener); return () => this.listeners.delete(listener); }
  private emit(event: FeedEvent): void { for (const listener of this.listeners) listener(event); }

  private stripForming(): void {
    if (!this.hasForming) return;
    truncateBars(this.bars, Math.max(0, this.bars.time.length - 1));
    this.hasForming = false;
  }

  private applyForming(): void {
    if (!this.forming) return;
    const last = this.bars.time.length - 1;
    if (last >= 0 && this.forming.time <= this.bars.time[last]) {
      this.forming = null;
      this.hasForming = false;
      return;
    }
    putBar(this.bars, this.forming);
    this.hasForming = true;
  }

  takeBars(item: BarsItem): void {
    if (item.op !== "replace" && !this.loaded) return;
    const wasComplete = this.completeWindow;
    const rows: Bars = { time: item.time, closeTime: item.closeTime, open: item.open, high: item.high, low: item.low, close: item.close, volume: item.volume };
    let insertedBeforeForming = false;
    if (item.op === "replace") {
      // Indicator and comparison rows line up with the old window: until their own replace for this window arrives, each
      // row stands at its bar's place in the new one (Market's newest page, then its whole window: nothing blinks out), and
      // rows of bars the new window lacks go. Drawings place themselves by bar index and wait. In place: the chart's
      // indicator views hold these objects.
      const places = placesIn(this.bars.time, rows.time);
      for (const data of this.indicators.values()) {
        for (const columns of [data.values, data.colors]) for (const id in columns) columns[id] = moved(columns[id], places);
        let maxPlaced = -1;
        for (let index = 0; index < places.length; index++) {
          if (places[index] > maxPlaced && (data.computedBars === undefined || index < data.computedBars)) {
            maxPlaced = places[index];
          }
        }
        data.computedBars = maxPlaced + 1;
        data.drawings = null;
        data.barIndexOffset = 0;
        data.barIndexShift = 0;
      }
      for (const data of this.comparisons.values()) data.value = moved(data.value, places);
      this.forming = null;
      this.hasForming = false;
      this.bars = rows;
      this.priceFormat = item.priceFormat!;
      this.hasMoreBefore = item.hasMoreBefore === true;
      this.hasMoreAfter = item.hasMoreAfter === true;
      this.limitReached = item.limitReached === true;
      this.partial = item.partial === true;
      this.liveOnly = item.liveOnly === true;
      this.boxSize = item.boxSize ?? null;
      this.loaded = true;
      this.windowRows = item.windowRows ?? rows.time.length;
    } else if (item.op === "splice") {
      const beforeLen = this.bars.time.length;
      this.forming = null;
      this.hasForming = false;
      truncateBars(this.bars, item.start!);
      appendBars(this.bars, rows);
      const drop = this.bars.time.length - MAX_BARS;
      let trimmed = false;
      if (drop > 0) {
        // Allocate fresh sliced arrays on left-trim so ChartView.setBars() reads pre-trim bar times when saving keptWindow.
        this.bars = {
          time: this.bars.time.slice(drop),
          closeTime: this.bars.closeTime.slice(drop),
          open: this.bars.open.slice(drop),
          high: this.bars.high.slice(drop),
          low: this.bars.low.slice(drop),
          close: this.bars.close.slice(drop),
          volume: this.bars.volume.slice(drop),
        };
        for (const data of this.indicators.values()) {
          for (const col of Object.values(data.values)) col.splice(0, drop);
          for (const col of Object.values(data.colors)) col.splice(0, drop);
          data.barIndexOffset = (data.barIndexOffset ?? 0) + drop;
          if (data.computedBars !== undefined) data.computedBars = Math.max(0, data.computedBars - drop);
        }
        for (const data of this.comparisons.values()) data.value.splice(0, drop);
        this.hasMoreBefore = true;
        trimmed = true;
      }
      if (trimmed || item.start! < Math.max(0, beforeLen - 1)) {
        insertedBeforeForming = true;
      }
    } else {
      const beforeLen = this.bars.time.length;
      const hadForming = this.hasForming;
      this.stripForming();
      const lastClosed = this.bars.time.length ? this.bars.time[this.bars.time.length - 1] : -Infinity;
      for (let index = 0; index < rows.time.length; index++) {
        if (rows.time[index] < lastClosed) continue;
        putBar(this.bars, barAt(rows, index));
      }
      let trimmed = false;
      const drop = this.bars.time.length - MAX_BARS;
      if (drop > 0) {
        this.bars = {
          time: this.bars.time.slice(drop),
          closeTime: this.bars.closeTime.slice(drop),
          open: this.bars.open.slice(drop),
          high: this.bars.high.slice(drop),
          low: this.bars.low.slice(drop),
          close: this.bars.close.slice(drop),
          volume: this.bars.volume.slice(drop),
        };
        for (const data of this.indicators.values()) {
          for (const col of Object.values(data.values)) col.splice(0, drop);
          for (const col of Object.values(data.colors)) col.splice(0, drop);
          data.barIndexOffset = (data.barIndexOffset ?? 0) + drop;
          if (data.computedBars !== undefined) data.computedBars = Math.max(0, data.computedBars - drop);
        }
        for (const data of this.comparisons.values()) data.value.splice(0, drop);
        this.hasMoreBefore = true;
        trimmed = true;
      }
      this.applyForming();
      if (beforeLen === 0 && this.bars.time.length > 0 && this.partial) {
        this.partial = false;
      }
      insertedBeforeForming = trimmed || (hadForming && this.hasForming);
    }
    const replayStep = Boolean(item.replay && (item.op !== "replace" || item.replayStep === true));
    this.emit({
      kind: "bars",
      replace: item.op === "replace" || insertedBeforeForming || !wasComplete && this.completeWindow,
      ...(item.replay ? { replay: true } : {}),
      ...(replayStep ? { replayStep: true } : {}),
    });
  }

  /** Market's price increment arrived after the bars: the format changes, the bars stay. */
  takePriceFormat(priceFormat: PriceFormat): void {
    this.priceFormat = priceFormat;
    this.emit({ kind: "format" });
  }

  /** The document revision that brought the series shown now, and the newest one the stream has sent. A commit's answer
      can come before the stream gets there; until it does, the stream's bars, rows and status are the old series'. */
  private seriesSince = 0;
  private streamAt = 0;
  get current(): boolean { return this.streamAt >= this.seriesSince; }
  streamReached(revision: number): void { this.streamAt = revision; }

  /** The chart now shows another series (from this document revision): nothing of the old one stays on screen while the
      new one loads. */
  reset(revision: number): void {
    this.seriesSince = revision;
    this.forming = null;
    this.hasForming = false;
    this.bars = emptyBars();
    this.hasMoreBefore = false; this.hasMoreAfter = false; this.limitReached = false; this.partial = false; this.liveOnly = false; this.loaded = false;
    for (const data of this.indicators.values()) Object.assign(data, { meta: [], values: {}, colors: {}, drawings: null, barIndexOffset: 0, barIndexShift: 0, computedBars: 0, statusText: null, statusDetail: null, remedy: null, profileRows: null, profileDock: undefined, profileColors: null, heatmapGrid: null, received: false });
    for (const data of this.comparisons.values()) data.value = [];
    this.emit({ kind: "bars", replace: true });
  }

  takeUpdate(item: Extract<ChartItem, { type: "update" }>): void {
    this.lastReceivedAt = Date.now();
    if (!this.loaded) return;
    const beforeLen = this.bars.time.length;
    const lastClosedIndex = this.hasForming ? this.bars.time.length - 2 : this.bars.time.length - 1;
    if (lastClosedIndex >= 0 && item.bar.time <= this.bars.time[lastClosedIndex]) return;
    this.stripForming();
    this.forming = item.bar;
    this.applyForming();
    if (beforeLen === 0 && this.bars.time.length > 0 && this.partial) {
      this.partial = false;
    }
    this.emit({ kind: "bars", replace: false, ...(item.replay ? { replay: true } : {}) });
  }

  takeIndicator(item: IndicatorItem): void {
    let data = this.indicators.get(item.instanceId);
    if (item.op === "replace" || !data) {
      // Every replace names behindChart and noScale; rows without a replace before them have no meta, so they draw nothing.
      let values = item.values;
      let colors = item.colors;
      let barIndexOffset = item.barIndexOffset ?? 0;
      let barIndexShift = 0;
      const barCount = this.bars.time.length;
      let computedBars = item.time.length;
      if (
        barCount > 0
        && item.time.length > 0
        && (item.time.length !== barCount || item.time[0] !== this.bars.time[0])
      ) {
        const alignedValues: Record<string, (number | null)[]> = {};
        const alignedColors: Record<string, unknown[]> = {};
        for (const id of Object.keys(item.values)) alignedValues[id] = new Array(barCount).fill(null);
        for (const id of Object.keys(item.colors)) alignedColors[id] = new Array(barCount).fill("na");
        let shift: number | null = null;
        let maxIndex = -1;
        for (let row = 0; row < item.time.length; row++) {
          const index = this.rowOf(item.time[row]);
          if (index < 0) continue;
          if (shift === null) shift = row - index;
          if (index > maxIndex) maxIndex = index;
          for (const [id, col] of Object.entries(item.values)) alignedValues[id][index] = col[row];
          for (const [id, col] of Object.entries(item.colors)) alignedColors[id][index] = col[row];
        }
        if (shift !== null) {
          barIndexShift = shift;
          barIndexOffset += shift;
        }
        computedBars = maxIndex + 1;
        values = alignedValues;
        colors = alignedColors;
      }
      const next = { meta: item.meta ?? data?.meta ?? [], values, colors, drawings: item.drawings ?? null,
        barIndexOffset, barIndexShift, computedBars,
        behindChart: item.behindChart ?? data?.behindChart ?? false, noScale: item.noScale ?? data?.noScale ?? false,
        statusText: item.statusText !== undefined ? item.statusText : (data?.statusText ?? null),
        statusDetail: item.statusDetail !== undefined ? item.statusDetail : (data?.statusDetail ?? null),
        remedy: item.remedy !== undefined ? item.remedy : (data?.remedy ?? null),
        profileRows: item.profileRows !== undefined ? item.profileRows : (data?.profileRows ?? null),
        profileDock: item.profileDock ?? data?.profileDock,
        profileColors: item.profileColors !== undefined ? item.profileColors : (data?.profileColors ?? null),
        heatmapGrid: item.heatmapGrid !== undefined ? item.heatmapGrid : (data?.heatmapGrid ?? null),
        received: true };
      // In place, so an indicator view built on this object sees the new rows when it rebuilds.
      if (data) Object.assign(data, next); else this.indicators.set(item.instanceId, next);
      const hasProfile = item.profileRows !== undefined || item.profileColors !== undefined || item.profileDock !== undefined;
      const hasHeatmap = item.heatmapGrid !== undefined;
      this.emit({ kind: "indicator", id: item.instanceId, rebuild: true, drawings: false, ...(hasProfile ? { profile: true } : {}), ...(hasHeatmap ? { heatmap: true } : {}), from: 0 });
      return;
    }
    if (item.op === "splice") {
      for (const column of [...Object.values(data.values), ...Object.values(data.colors)]) column.length = item.start!;
      data.computedBars = Math.min(data.computedBars ?? item.start!, item.start!);
    }
    let from = item.op === "splice" ? item.start! : this.bars.time.length;
    let applied = false;
    let maxApplied = -1;
    for (let row = 0; row < item.time.length; row++) {
      const index = this.rowOf(item.time[row]);
      if (index < 0) continue;
      applied = true;
      from = Math.min(from, index);
      if (index > maxApplied) maxApplied = index;
      for (const [id, values] of Object.entries(item.values)) (data.values[id] ??= [])[index] = values[row];
      for (const [id, colors] of Object.entries(item.colors)) (data.colors[id] ??= [])[index] = colors[row];
    }
    const hasMetaExtras = item.statusText !== undefined || item.statusDetail !== undefined || item.remedy !== undefined || item.profileRows !== undefined || item.profileDock !== undefined || item.profileColors !== undefined || item.heatmapGrid !== undefined;
    if (!applied && !item.meta && !item.drawings && !item.drawingChanges && !hasMetaExtras) return;
    if (maxApplied >= 0) {
      data.computedBars = Math.max(data.computedBars ?? 0, maxApplied + 1);
    }
    if (item.barIndexOffset !== undefined) {
      const shifted = item.barIndexOffset + (data.barIndexShift ?? 0);
      if (shifted > (data.barIndexOffset ?? -Infinity)) {
        data.barIndexOffset = shifted;
      }
    }
    if (item.meta) data.meta = item.meta;
    if (item.drawings) data.drawings = item.drawings;
    if (item.drawingChanges && data.drawings) data.drawings = withDrawingChanges(data.drawings, item.drawingChanges);
    if (item.statusText !== undefined) data.statusText = item.statusText;
    if (item.statusDetail !== undefined) data.statusDetail = item.statusDetail;
    if (item.remedy !== undefined) data.remedy = item.remedy;
    if (item.profileRows !== undefined) data.profileRows = item.profileRows;
    if (item.profileDock !== undefined) data.profileDock = item.profileDock;
    if (item.profileColors !== undefined) data.profileColors = item.profileColors;
    if (item.heatmapGrid !== undefined) data.heatmapGrid = item.heatmapGrid;
    const profileChanged = item.profileRows !== undefined || item.profileDock !== undefined || item.profileColors !== undefined;
    const heatmapChanged = item.heatmapGrid !== undefined;
    this.emit({ kind: "indicator", id: item.instanceId, rebuild: item.meta !== undefined, drawings: item.drawings !== undefined || item.drawingChanges !== undefined, ...(profileChanged ? { profile: true } : {}), ...(heatmapChanged ? { heatmap: true } : {}), from });
  }

  takeComparison(item: ComparisonItem): void {
    let from = 0;
    if (item.op === "replace") {
      // The same object stays: a comparison line drawn from it keeps reading it.
      const data = this.comparisons.get(item.comparisonId);
      if (data) Object.assign(data, { value: item.value, priceFormat: item.priceFormat! });
      else this.comparisons.set(item.comparisonId, { value: item.value, priceFormat: item.priceFormat! });
    } else {
      const data = this.comparisons.get(item.comparisonId);
      if (!data) return;
      from = this.bars.time.length;
      let applied = false;
      for (let row = 0; row < item.time.length; row++) {
        const index = this.rowOf(item.time[row]);
        if (index < 0) continue;
        applied = true;
        data.value[index] = item.value[row];
        from = Math.min(from, index);
      }
      if (!applied) return;
    }
    this.emit({ kind: "comparison", id: item.comparisonId, replace: item.op === "replace", from });
  }

  dropIndicator(id: string): void { this.indicators.delete(id); }

  /** Clear frozen indicator output when it enters a terminal error state and notify listeners to repaint. */
  clearIndicator(id: string): void {
    const data = this.indicators.get(id);
    if (!data) return;
    Object.assign(data, { meta: [], values: {}, colors: {}, drawings: null, barIndexOffset: 0, barIndexShift: 0, computedBars: 0, statusText: null, statusDetail: null, remedy: null, profileRows: null, profileDock: undefined, profileColors: null, heatmapGrid: null, received: false });
    this.emit({ kind: "indicator", id, rebuild: true, drawings: true, from: 0 });
  }

  /** Rows line up one to one with the bars; binary search avoids O(N^2) on chunked 30k-bar replaces (-1 if stale/out-of-window). */
  private rowOf(time: number): number {
    const times = this.bars.time;
    let low = 0, high = times.length - 1;
    while (low <= high) {
      const mid = (low + high) >>> 1;
      const value = times[mid];
      if (value === time) return mid;
      if (value < time) low = mid + 1;
      else high = mid - 1;
    }
    return -1;
  }
}

/** Where each old bar time stands among the new times (-1: not there); both ascend. */
function placesIn(old: number[], times: number[]): number[] {
  const places: number[] = [];
  let at = 0;
  for (const time of old) {
    while (at < times.length && times[at] < time) at++;
    places.push(times[at] === time ? at : -1);
  }
  return places;
}

function moved<T>(column: T[], places: number[]): T[] {
  const result: T[] = [];
  column.forEach((value, index) => { if (places[index] >= 0) result[places[index]] = value; });
  return result;
}
