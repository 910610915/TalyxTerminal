/* Liquidity Heatmap historical/live snapshot session, eye-icon snapshot preservation, and loading/empty state. */
import type { ModuleContext } from "@talyx/sdk";
import { seriesId, type SeriesId } from "@talyx/vocab";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import type { ChartView } from "../engine/ChartView";
import { HeatmapPrimitive, type HeatmapSnapshot } from "../engine/heatmapPrimitive";
import type { ChartColors } from "../engine/theme";
import { logicalToX } from "../engine/timeMap";
import { chartEntry, setHeatmapState, store, type InstrumentCapabilities } from "../store";
import type { ChartDocument } from "../wire";
import { parseTimeMs } from "./footprintController";
import { isDailyOrLonger, isSubMinuteTimeframe, timeframeMs } from "./timeframes";

export function parseBookPairs(raw: unknown): [number, number][] {
  if (typeof raw === "string") {
    try { return parseBookPairs(JSON.parse(raw)); } catch { return []; }
  }
  if (!Array.isArray(raw)) return [];
  const out: [number, number][] = [];
  for (const pair of raw) {
    if (Array.isArray(pair) && pair.length >= 2) {
      const p = Number(pair[0]), s = Number(pair[1]);
      if (Number.isFinite(p) && Number.isFinite(s) && s > 0) out.push([p, s]);
    } else if (pair && typeof pair === "object") {
      const obj = pair as Record<string, unknown>;
      const p = Number(obj.price ?? obj.p), s = Number(obj.qty ?? obj.size ?? obj.q ?? obj.volume);
      if (Number.isFinite(p) && Number.isFinite(s) && s > 0) out.push([p, s]);
    }
  }
  return out;
}

export function parseHeatmapSnapshot(timeMs: number, payload: unknown): HeatmapSnapshot | null {
  let obj: Record<string, unknown> | null = null;
  if (typeof payload === "string") {
    try { obj = JSON.parse(payload) as Record<string, unknown>; } catch { return null; }
  } else if (payload && typeof payload === "object") {
    obj = payload as Record<string, unknown>;
  }
  if (!obj) return null;
  const levels: HeatmapSnapshot["levels"] = [];
  for (const [p, s] of parseBookPairs(obj.bids)) levels.push({ price: p, qty: s, side: "bid" });
  for (const [p, s] of parseBookPairs(obj.asks)) levels.push({ price: p, qty: s, side: "ask" });
  return levels.length ? { time: timeMs, levels } : null;
}

/** Extract heatmap snapshots and latest bids/asks from Market order_book column payloads (both `levels` and `bids`/`asks`). */
export function extractOrderBookColumns(cols: Record<string, unknown[]>): {
  snapshots: HeatmapSnapshot[];
  lastBook: { bids: [number, number][]; asks: [number, number][] } | null;
} {
  const times = Array.isArray(cols.time) ? cols.time : [];
  const levelsCol = Array.isArray(cols.levels) ? cols.levels : null;
  const bidsCol = Array.isArray(cols.bids) ? cols.bids : null;
  const asksCol = Array.isArray(cols.asks) ? cols.asks : null;
  const snapshots: HeatmapSnapshot[] = [];
  let lastBook: { bids: [number, number][]; asks: [number, number][] } | null = null;

  if (levelsCol && levelsCol.length) {
    const count = times.length ? Math.min(times.length, levelsCol.length) : levelsCol.length;
    for (let i = 0; i < count; i++) {
      const ms = times.length ? parseTimeMs(times[i]) : Date.now();
      if (ms === null) continue;
      const snap = parseHeatmapSnapshot(ms, levelsCol[i]);
      if (snap) snapshots.push(snap);
    }
    if (snapshots.length) {
      const last = snapshots[snapshots.length - 1];
      const bids: [number, number][] = [];
      const asks: [number, number][] = [];
      for (const lvl of last.levels) {
        if (lvl.side === "bid") bids.push([lvl.price, lvl.qty]);
        else asks.push([lvl.price, lvl.qty]);
      }
      if (bids.length || asks.length) lastBook = { bids, asks };
    }
  } else if (bidsCol || asksCol) {
    const count = Math.max(bidsCol?.length ?? 0, asksCol?.length ?? 0);
    for (let i = 0; i < count; i++) {
      const bids = bidsCol && i < bidsCol.length ? parseBookPairs(bidsCol[i]) : [];
      const asks = asksCol && i < asksCol.length ? parseBookPairs(asksCol[i]) : [];
      if (!bids.length && !asks.length) continue;
      lastBook = { bids, asks };
      const ms = i < times.length ? parseTimeMs(times[i]) : Date.now();
      if (ms !== null) {
        const snap = parseHeatmapSnapshot(ms, { bids, asks });
        if (snap) snapshots.push(snap);
      }
    }
  }

  return { snapshots, lastBook };
}

export async function orderBookSeries(
  instrumentId: string,
  sessionScope: SeriesId["sessionScope"] = "continuous",
): Promise<SeriesId> {
  const base: SeriesId = {
    identityVersion: 1,
    seriesId: "",
    instrumentId,
    capability: "order_book",
    timeframe: "1m",
    priceBasis: "last",
    sessionScope,
    adjustment: "not_applicable",
    adjustmentAnchor: null,
    importId: null,
  };
  return { ...base, seriesId: await seriesId(base) };
}

export class HeatmapController {
  readonly primitive: HeatmapPrimitive;

  private document: ChartDocument | null = null;
  private disposed = false;
  private effectiveCutoff: number | null = null;
  private sessionScope: SeriesId["sessionScope"] = "continuous";
  /** Active visible heatmap session key (`instrumentId + timeframe + sessionScope`). */
  private hmKey = "";
  /** Series key for the snapshots currently buffered inside `primitive` (preserved across eye-icon hide/show). */
  private cacheKey = "";
  private hmLoading = false;
  private hmReqSeq = 0;
  private hmTimer: ReturnType<typeof setTimeout> | null = null;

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
    private readonly onHistoryBook?: (book: { bids: [number, number][]; asks: [number, number][] }) => void,
  ) {
    // Prefer logicalToX interpolation so 1m snapshots map smoothly across higher-timeframe bars (5m/15m/1h/4h).
    this.primitive = new HeatmapPrimitive(colors, t => {
      const logical = this.view.timeMap.toLogical(t);
      if (logical !== null) return logicalToX(this.view.chart.timeScale(), logical);
      return this.view.chart.timeScale().timeToCoordinate(t);
    });
    this.view.attachMainPrimitive(this.primitive);
  }

  isActive(): boolean {
    return Boolean(this.hmKey);
  }

  /** Whether live order_book snapshots should be streamed into this heatmap (disabled during replay). */
  needsLiveBook(
    document: ChartDocument,
    caps: InstrumentCapabilities | undefined,
    effectiveCutoff: number | null = this.effectiveCutoff,
  ): boolean {
    if (effectiveCutoff !== null) return false;
    const ind = document.indicators.find(
      item => item.visible && item.definition.source === "builtin" && item.definition.id === "liquidity_heatmap",
    );
    const tf = document.series.timeframe ?? "1d";
    return Boolean(ind && caps?.loaded && caps.orderBook && caps.liveOrderBook && !isDailyOrLonger(tf) && !isSubMinuteTimeframe(tf));
  }

  updateNote(): void {
    if (this.disposed || !this.document) {
      setHeatmapState(this.chartId, null);
      return;
    }
    const hmIndicator = this.document.indicators.find(
      ind => ind.visible && ind.definition.source === "builtin" && ind.definition.id === "liquidity_heatmap",
    );
    if (!hmIndicator) {
      setHeatmapState(this.chartId, null);
      return;
    }
    const caps = store.getState().capabilities[this.document.instrument.instrumentId];
    if (!caps?.loaded) {
      setHeatmapState(this.chartId, "loading");
      return;
    }
    if (!caps.orderBook) {
      setHeatmapState(this.chartId, "unsupported");
      return;
    }
    const tf = this.document.series.timeframe ?? "1d";
    if (isDailyOrLonger(tf)) {
      setHeatmapState(this.chartId, "daily");
      return;
    }
    if (isSubMinuteTimeframe(tf)) {
      setHeatmapState(this.chartId, "subminute");
      return;
    }
    if (!this.hmKey) {
      setHeatmapState(this.chartId, null);
      return;
    }
    const marginMs = Math.max(60_000, timeframeMs(tf));
    const visible = this.view.chart.timeScale().getVisibleRange();
    if (visible) {
      const fromMs = Number(visible.from);
      const toMs = Number(visible.to);
      if (Number.isFinite(fromMs) && Number.isFinite(toMs) && toMs >= fromMs) {
        if (this.primitive.hasSnapshotInRange(fromMs, toMs, marginMs)) {
          setHeatmapState(this.chartId, "ready");
        } else {
          setHeatmapState(this.chartId, this.hmLoading ? "loading" : "no_data");
        }
        return;
      }
    }
    if (this.primitive.snapshotCount() > 0) {
      setHeatmapState(this.chartId, "ready");
    } else {
      setHeatmapState(this.chartId, this.hmLoading ? "loading" : "no_data");
    }
  }

  sync(
    document: ChartDocument,
    colors: ChartColors,
    caps: InstrumentCapabilities | undefined,
    effectiveCutoff: number | null = null,
    sessionScope?: SeriesId["sessionScope"],
  ): void {
    if (this.disposed) return;
    this.document = document;
    const prevCutoff = this.effectiveCutoff;
    this.effectiveCutoff = effectiveCutoff;
    const cutoffChanged = prevCutoff !== effectiveCutoff;
    this.sessionScope = sessionScope ?? document.series.sessionScope ?? "continuous";
    const capsLoaded = Boolean(caps?.loaded);
    const hmAny = document.indicators.find(
      ind => ind.definition.source === "builtin" && ind.definition.id === "liquidity_heatmap",
    );
    const hmVisible = hmAny?.visible ? hmAny : undefined;
    const obAllowed = capsLoaded && Boolean(caps?.orderBook);
    const tf = document.series.timeframe ?? "1d";
    const hmDaily = isDailyOrLonger(tf);
    const hmSubMinute = isSubMinuteTimeframe(tf);
    const hmOn = Boolean(hmVisible && obAllowed && !hmDaily && !hmSubMinute);
    const hmStep = typeof hmAny?.params?.price_step === "number" ? hmAny.params.price_step : 0;
    const hmIntensity = typeof hmAny?.params?.intensity === "number" ? hmAny.params.intensity : 1;
    const nextCacheKey = JSON.stringify([document.instrument.instrumentId, document.series.timeframe, this.sessionScope]);

    // Clear cached snapshots ONLY when the indicator is removed or instrument/timeframe/sessionScope changed —
    // NOT when temporarily hidden via the eye icon.
    if (!hmAny) {
      this.primitive.configure({ enabled: false, priceStep: hmStep, intensity: hmIntensity, colors });
      this.stop(true, true);
      return;
    }
    if (this.cacheKey && this.cacheKey !== nextCacheKey) {
      this.primitive.clear();
      this.cacheKey = "";
    }

    this.primitive.configure({ enabled: hmOn, priceStep: hmStep, intensity: hmIntensity, colors });

    if (!hmVisible) {
      // Eye icon hid heatmap: pause fetching & hide layer, but preserve received snapshots for instant unhide!
      this.stop(true, false);
      return;
    }
    if (!capsLoaded) {
      this.stop(false, false);
      setHeatmapState(this.chartId, "loading");
      return;
    }
    if (!caps?.orderBook) {
      this.stop(false, true);
      setHeatmapState(this.chartId, "unsupported");
      return;
    }
    if (hmDaily) {
      this.stop(false, false);
      setHeatmapState(this.chartId, "daily");
      return;
    }
    if (hmSubMinute) {
      this.stop(false, false);
      setHeatmapState(this.chartId, "subminute");
      return;
    }

    if (nextCacheKey !== this.hmKey) {
      const sameCache = this.cacheKey === nextCacheKey && this.primitive.snapshotCount() > 0 && effectiveCutoff === null;
      this.stop(false, !sameCache);
      this.hmKey = nextCacheKey;
      this.cacheKey = nextCacheKey;
      if (!sameCache) this.hmLoading = true;
      this.updateNote();
      void this.loadHistory(document);
    } else if (cutoffChanged) {
      if (effectiveCutoff !== null && (prevCutoff === null || effectiveCutoff < prevCutoff)) {
        this.primitive.clear();
      }
      this.updateNote();
      void this.loadHistory(document);
    } else {
      this.updateNote();
    }
  }

  onReplayStep(cutoffMs: number): void {
    if (this.disposed || !this.document || !this.hmKey) return;
    const prev = this.effectiveCutoff;
    this.effectiveCutoff = cutoffMs;
    if (prev !== null && cutoffMs < prev) {
      this.primitive.clear();
    }
    void this.loadHistory(this.document);
  }

  onVisibleRangeChanged(): void {
    if (this.disposed || !this.document || !this.hmKey) return;
    this.updateNote();
    if (this.hmTimer) clearTimeout(this.hmTimer);
    this.hmTimer = setTimeout(() => {
      this.hmTimer = null;
      if (!this.disposed && this.document && this.hmKey) {
        void this.loadHistory(this.document);
      }
    }, 220);
  }

  onBarsReplaced(): void {
    if (this.disposed || !this.document || !this.hmKey) return;
    this.updateNote();
    void this.loadHistory(this.document);
  }

  onLiveSnapshot(snap: HeatmapSnapshot): void {
    if (this.disposed || !this.hmKey || this.effectiveCutoff !== null) return;
    this.hmLoading = false;
    this.primitive.upsertSnapshot(snap);
    this.updateNote();
  }

  onLiveSnapshots(snapshots: HeatmapSnapshot[]): void {
    if (this.disposed || !this.hmKey || !snapshots.length || this.effectiveCutoff !== null) return;
    this.hmLoading = false;
    this.primitive.mergeSnapshots(snapshots);
    this.updateNote();
  }

  stop(clearNote = true, clearSnapshots = true): void {
    this.hmKey = "";
    this.hmLoading = false;
    this.hmReqSeq++;
    if (this.hmTimer) { clearTimeout(this.hmTimer); this.hmTimer = null; }
    if (clearSnapshots) {
      this.cacheKey = "";
      this.primitive.clear();
    }
    if (clearNote) setHeatmapState(this.chartId, null);
  }

  dispose(): void {
    this.disposed = true;
    this.stop(true, true);
    this.view.detachMainPrimitive(this.primitive);
  }

  private async loadHistory(document: ChartDocument): Promise<void> {
    const seq = ++this.hmReqSeq;
    const key = this.hmKey;
    if (this.primitive.snapshotCount() === 0) {
      this.hmLoading = true;
      this.updateNote();
    }
    try {
      const cutoff = this.effectiveCutoff;
      const obSeries = await orderBookSeries(document.instrument.instrumentId, this.sessionScope);
      if (this.disposed || seq !== this.hmReqSeq || this.hmKey !== key) return;
      const entry = chartEntry(this.chartId);
      const barTimes = entry?.feed.bars.time ?? [];
      const barCloseTimes = entry?.feed.bars.closeTime ?? [];
      const tfMs = Math.max(1_000, timeframeMs(document.series.timeframe ?? "1m"));
      const win = this.resolveVisibleWindow(barTimes, barCloseTimes, tfMs);
      let startNs: string | null = null;
      let endNs: string | null = null;
      if (win) {
        const fromMs = Math.floor(win.fromMs);
        const rawToMs = Math.ceil(win.toMs);
        const toMs = cutoff !== null ? Math.min(rawToMs, cutoff) : rawToMs;
        if (Number.isFinite(fromMs) && Number.isFinite(toMs) && toMs >= fromMs) {
          startNs = `${Math.max(0, fromMs)}000000`;
          endNs = cutoff !== null ? `${cutoff + 1}000000` : `${toMs + 60_000}000000`;
        }
      } else if (cutoff !== null) {
        endNs = `${cutoff + 1}000000`;
      }
      const page = await marketClient(this.ctx).read_series({
        instrumentId: document.instrument.instrumentId,
        series: obSeries as unknown as MarketTypes["read_series"]["input"]["series"],
        start: startNs,
        end: endNs,
        limit: 5000,
        fill: "none",
      });
      if (this.disposed || seq !== this.hmReqSeq || this.hmKey !== key) return;
      const extracted = extractOrderBookColumns(page.columns as Record<string, unknown[]>);
      const snapshots = cutoff !== null
        ? extracted.snapshots.filter(s => s.time <= cutoff)
        : extracted.snapshots;
      this.primitive.mergeSnapshots(snapshots);
      if (snapshots.length) {
        const latest = snapshots[snapshots.length - 1];
        const bids: [number, number][] = [];
        const asks: [number, number][] = [];
        for (const lvl of latest.levels) {
          if (lvl.side === "bid") bids.push([lvl.price, lvl.qty]);
          else asks.push([lvl.price, lvl.qty]);
        }
        if (bids.length || asks.length) this.onHistoryBook?.({ bids, asks });
      } else if (cutoff === null && extracted.lastBook) {
        this.onHistoryBook?.(extracted.lastBook);
      }
    } catch {
      // Unrecorded or unavailable historical order book: preserve any live snapshots and transition to quiet state.
    } finally {
      if (!this.disposed && seq === this.hmReqSeq && this.hmKey === key) {
        this.hmLoading = false;
        this.updateNote();
      }
    }
  }
}
