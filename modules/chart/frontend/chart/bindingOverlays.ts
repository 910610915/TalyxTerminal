/* Event marks and research layers for ChartBinding. */
import { language, type ModuleContext } from "@talyx/sdk";
import { createClient as marketClient } from "../../../market/public/ts/types";
import type { ChartView } from "../engine/ChartView";
import { drawResearch, layerPanes, matchesLayer, type ResearchDrawHandle } from "../engine/researchLayer";
import type { ResearchMarker } from "../../public/ts/types";
import { chartColorsWith } from "../engine/theme";
import type { FutureBars } from "../engine/timeMap";
import {
  bucketEventsToBars,
  EventMarksPrimitive,
  isEquityEventsAssetClass,
  isMacroEventsEnabled,
  type ChartEventItem,
  type EventBadgeHit,
} from "../engine/eventMarksPrimitive";
import { post } from "../api";
import { chartEntry, clearChartError, effectiveCutoff, errorCodeOf, extractRemedyFromError, focusChart, isPaymentErrorRemedy, message, reportChartError } from "../store";
import type { ChartDocument, StoredResearchLayer } from "../wire";
import { isDailyOrLonger } from "./timeframes";

const warmedEarningsInstruments = new Set<string>();

export interface EventMarkCallbacks {
  onHover(hit: EventBadgeHit | null): void;
  onClick(hit: EventBadgeHit | null): void;
}

export interface EventQueryWindow {
  daily: boolean;
  start: string | null;
  macroStart: string | null;
  end: string;
}

export function computeEventQueryWindow(
  bars: { time: readonly number[]; closeTime: readonly number[] } | undefined,
  timeframe: string,
  nowMs = Date.now(),
  cutoffMs: number | null = null,
  hasMoreAfter = false,
  isImported = false,
): EventQueryWindow {
  const daily = isDailyOrLonger(timeframe);
  const firstMs = bars?.time[0];
  const lastStart = bars?.time[bars.time.length - 1];
  const lastMs = bars?.closeTime[bars.closeTime.length - 1] ?? lastStart;
  const start = firstMs ? new Date(firstMs - 86_400_000).toISOString().slice(0, 10) : null;
  if (cutoffMs !== null) {
    // Replay mode: never query future events beyond the replay observation cutoff.
    const end = new Date(cutoffMs).toISOString().slice(0, 10);
    const macroStart = daily
      ? new Date(Math.min(lastStart ?? cutoffMs, cutoffMs) - 86_400_000).toISOString().slice(0, 10)
      : start;
    return { daily, start, macroStart, end };
  }
  if ((hasMoreAfter || isImported) && lastMs !== undefined) {
    // Historical sliding window or imported offline dataset: cap event query end at the dataset's
    // last bar so recent-year macro events never bleed onto historical charts.
    const end = new Date(lastMs + 86_400_000).toISOString().slice(0, 10);
    const macroStart = daily
      ? new Date((lastStart ?? lastMs) - 86_400_000).toISOString().slice(0, 10)
      : start;
    return { daily, start, macroStart, end };
  }
  const futureHorizonMs = daily ? 30 * 86_400_000 : 7 * 86_400_000;
  const end = new Date(Math.max(lastMs ?? nowMs, nowMs) + futureHorizonMs).toISOString().slice(0, 10);
  const macroStart = daily
    ? new Date(Math.min(lastStart ?? nowMs, nowMs) - 86_400_000).toISOString().slice(0, 10)
    : start;
  return { daily, start, macroStart, end };
}

export class BindingEventsManager {
  private primitive: EventMarksPrimitive | null = null;
  private loadedEvents: ChartEventItem[] = [];
  private eventsKey = "";
  private reqSeq = 0;

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly callbacks: EventMarkCallbacks | undefined,
    private readonly isDisposed: () => boolean,
    private readonly getDocument: () => ChartDocument | null,
    private readonly getFuture: () => FutureBars | null,
  ) {}

  attach(view: ChartView, document: ChartDocument, future: FutureBars | null): void {
    const colors = chartColorsWith(document.display.appearance);
    this.primitive = new EventMarksPrimitive(colors);
    this.primitive.configure({ enabled: document.display.events?.enabled !== false, colors });
    view.attachMainPrimitive(this.primitive);
    this.sync(document, true, future);
  }

  detach(view: ChartView | null): void {
    if (this.primitive && view) view.detachMainPrimitive(this.primitive);
    this.primitive = null;
  }

  restyle(document: ChartDocument): void {
    this.primitive?.configure({
      enabled: document.display.events?.enabled !== false,
      colors: chartColorsWith(document.display.appearance),
    });
  }

  setSelectedKey(key: string | null): void { this.primitive?.setSelectedKey(key); }
  badgeAt(x: number, y: number): EventBadgeHit | null { return this.primitive?.badgeAt(x, y) ?? null; }
  hasLoadedEvents(): boolean { return this.loadedEvents.length > 0; }

  clearCallbacks(): void {
    this.callbacks?.onHover(null);
    this.callbacks?.onClick(null);
  }

  sync(document: ChartDocument | null, reload: boolean, future: FutureBars | null): void {
    if (!document || !this.primitive) return;
    const enabled = document.display.events?.enabled !== false;
    this.primitive.configure({ enabled, colors: chartColorsWith(document.display.appearance) });
    if (!enabled) {
      this.loadedEvents = [];
      this.eventsKey = "";
      this.primitive.setEvents([]);
      this.clearCallbacks();
      return;
    }
    const entry = chartEntry(this.chartId);
    const bars = entry?.feed?.bars;
    const cutoffMs = effectiveCutoff(entry);
    if (bars?.time.length) {
      const inst = document.instrument;
      const { standing } = bucketEventsToBars(
        this.loadedEvents,
        bars.time,
        bars.closeTime,
        document.display.events,
        {
          instrumentId: inst.instrumentId, symbol: inst.symbol, venueId: inst.venueId,
          assetClass: inst.assetClass, calendarId: inst.calendarId,
          base: inst.base, quote: inst.quote, currency: inst.currency,
          lang: language(), timeframe: document.series.timeframe ?? "1d",
          future: cutoffMs !== null ? null : future,
          cutoffMs,
        },
      );
      this.primitive.setEvents(standing);
    } else {
      this.primitive.setEvents([]);
    }
    if (reload) void this.loadEvents(document);
  }

  private async fetchPaged(
    client: ReturnType<typeof marketClient>,
    instrumentId: string,
    end: string,
    kinds: ("actions" | "earnings" | "macro" | "central_bank")[],
    minImportance: number,
    rangeStart: string | null,
    isStale: () => boolean,
  ): Promise<ChartEventItem[]> {
    const out: ChartEventItem[] = [];
    let cursor: string | null = null;
    for (let page = 0; page < 10; page++) {
      const res = await client.read_events({
        instrumentId, start: rangeStart, end, kinds, minImportance,
        intradayMacroOnly: false, limit: 500, ...(cursor ? { cursor } : {}),
      });
      if (isStale()) return [];
      if (res.events?.length) out.push(...res.events);
      cursor = res.nextCursor ?? null;
      if (!cursor) break;
    }
    return out;
  }

  private async loadEvents(document: ChartDocument): Promise<void> {
    const entry = chartEntry(this.chartId);
    const bars = entry?.feed.bars;
    const cutoffMs = effectiveCutoff(entry);
    const { daily, start, macroStart, end } = computeEventQueryWindow(
      bars, document.series.timeframe ?? "1d", Date.now(), cutoffMs, Boolean(entry?.feed.hasMoreAfter), Boolean(document.series.importId),
    );
    const evCfg = document.display.events;
    const isEquity = isEquityEventsAssetClass(document.instrument.assetClass);
    const wantCorp = isEquity && evCfg?.corporate !== false;
    const wantEarn = isEquity && evCfg?.earnings !== false;
    const wantMacro = isMacroEventsEnabled(evCfg, document.instrument.assetClass);
    const uiLang = language();
    const key = JSON.stringify([document.instrument.instrumentId, uiLang, daily, start, macroStart, end, wantCorp, wantEarn, wantMacro]);
    if (key === this.eventsKey) return;
    this.eventsKey = key;
    const seq = ++this.reqSeq;
    const isStale = () => this.isDisposed() || seq !== this.reqSeq || this.eventsKey !== key;

    try {
      const client = marketClient(this.ctx);
      const instId = document.instrument.instrumentId;
      const tasks: Promise<ChartEventItem[]>[] = [];
      if (wantCorp) tasks.push(this.fetchPaged(client, instId, end, ["actions"], 1, start, isStale));
      if (wantEarn) {
        tasks.push((async () => {
          const initial = await this.fetchPaged(client, instId, end, ["earnings"], 1, start, isStale);
          if (isStale()) return [];
          if (initial.length > 0 || document.instrument.assetClass !== "equity") return initial;
          if (warmedEarningsInstruments.has(instId)) return initial;
          warmedEarningsInstruments.add(instId);
          try { await client.read_research({ symbols: [instId], data: "earnings_dates", limit: 100 }); } catch { return initial; }
          if (isStale()) return [];
          return this.fetchPaged(client, instId, end, ["earnings"], 1, start, isStale);
        })());
      }
      if (wantMacro) tasks.push(this.fetchPaged(client, instId, end, ["macro", "central_bank"], 3, macroStart, isStale));

      const batches = await Promise.all(tasks);
      if (isStale()) return;
      this.loadedEvents = batches.flat();
      this.sync(this.getDocument(), false, this.getFuture());
    } catch {
      if (!isStale()) {
        this.loadedEvents = [];
        this.sync(this.getDocument(), false, this.getFuture());
      }
    }
  }
}

export const MARKER_SLICE_LIMIT = 2_000;
export const MARKER_SLICE_DEBOUNCE_MS = 150;

export function hasExternalMarkers(layer: Pick<StoredResearchLayer, "hasMarkerFile" | "markerFile" | "markerCount" | "markers">): boolean {
  if (layer.hasMarkerFile || layer.markerFile) return true;
  return (layer.markerCount ?? 0) > 0 && (layer.markers?.length ?? 0) === 0;
}

export function computeViewportSliceBounds(
  view: Pick<ChartView, "visibleBars" | "barTimes">,
  fallbackTimes: readonly number[],
): { start: number; end: number } | null {
  const times = view.barTimes?.() ?? fallbackTimes;
  if (!times.length) return null;
  const shown = view.visibleBars();
  const fromIdx = shown ? Math.max(0, Math.min(times.length - 1, shown.from)) : 0;
  const toIdx = shown ? Math.max(fromIdx, Math.min(times.length - 1, shown.to)) : times.length - 1;
  const start = times[fromIdx];
  const end = times[toIdx];
  if (!Number.isFinite(start) || !Number.isFinite(end)) return null;
  const span = Math.max(60_000, end - start);
  const pad = Math.round(span * 0.25);
  return { start: Math.max(0, start - pad), end: end + pad };
}

export class BindingResearchManager {
  private snapshots = new Map<string, StoredResearchLayer>();
  private researchRequest = "";
  private clearResearch: ResearchDrawHandle | null = null;
  private researchDrawn = "";
  private readonly shownLayers = new Set<string>();
  private markerTimer: ReturnType<typeof setTimeout> | null = null;
  private markerSeq = 0;
  private lastMarkerKey = "";

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly isDisposed: () => boolean,
    private readonly getDocument: () => ChartDocument | null,
  ) {}

  visibleLayers(document: ChartDocument) {
    return document.layers.filter(layer => layer.visible && matchesLayer(layer, document.instrument.instrumentId, document.series.adjustment));
  }

  private cancelMarkerSlice(): void {
    if (this.markerTimer !== null) {
      clearTimeout(this.markerTimer);
      this.markerTimer = null;
    }
    this.markerSeq += 1;
    this.lastMarkerKey = "";
  }

  clearRendered(): void {
    this.cancelMarkerSlice();
    this.clearResearch?.();
    this.clearResearch = null;
    this.researchDrawn = "";
  }

  load(document: ChartDocument, getView: () => ChartView | null): void {
    const visible = this.visibleLayers(document), key = JSON.stringify(visible.map(item => item.version));
    if (key === this.researchRequest) return;
    this.researchRequest = key;
    const versions = new Set(visible.map(layer => layer.version));
    for (const version of this.snapshots.keys()) if (!versions.has(version)) this.snapshots.delete(version);
    // A layer new to this view opens on its own window; Market's older bars are read back to it like any focus.
    const added = visible.filter(layer => !this.shownLayers.has(layer.version));
    added.forEach(layer => this.shownLayers.add(layer.version));
    if (added.length) {
      focusChart(this.chartId, {
        research: true,
        from: Math.min(...added.map(layer => Date.parse(layer.window.from))),
        to: Math.max(...added.map(layer => Date.parse(layer.window.to))),
        seriesId: document.series.seriesId,
      });
    }
    void Promise.all(visible.filter(item => !this.snapshots.has(item.version)).map(async item => {
      const layer = await post(this.ctx, "/layers/stored", { chartId: this.chartId, id: item.id });
      if (this.researchRequest === key && !this.isDisposed()) this.snapshots.set(item.version, layer);
    })).then(() => {
      const view = getView();
      const latest = this.getDocument();
      if (this.researchRequest === key && !this.isDisposed() && view && latest) this.sync(view, latest, true);
    }, error => {
      if (!this.isDisposed() && key === this.researchRequest) {
        reportChartError(this.chartId, message(error), () => {
          const latest = this.getDocument();
          if (latest) { this.researchRequest = ""; this.load(latest, getView); }
        });
      }
    });
  }

  private lastBarCount = 0;

  sync(view: ChartView, document: ChartDocument, force = false): void {
    const visible = this.visibleLayers(document);
    const entry = chartEntry(this.chartId);
    const bars = entry.feed.bars;
    const cutoffMs = effectiveCutoff(entry);
    const firstBar = bars.time.length ? bars.time[0] : null;
    const paneLayoutKey = document.panes.map(p => p.id).join(",");
    const shrunk = bars.time.length < this.lastBarCount;
    const key = JSON.stringify([this.researchRequest, document.series.seriesId, firstBar, view.side, this.snapshots.size, cutoffMs, paneLayoutKey]);
    if (!force && !shrunk && key === this.researchDrawn) {
      this.lastBarCount = bars.time.length;
      return;
    }
    this.lastBarCount = bars.time.length;
    this.clearRendered();
    this.researchDrawn = key;
    const loaded = visible.flatMap(item => (this.snapshots.has(item.version) ? [this.snapshots.get(item.version)!] : []));
    if (loaded.length && entry.feed.completeWindow) {
      this.clearResearch = drawResearch(
        view, loaded, layerPanes(document.panes, visible),
        bars.time, bars.closeTime, chartColorsWith(document.display.appearance), cutoffMs, document.display.tradeMarkers,
      );
      if (loaded.some(hasExternalMarkers)) {
        this.scheduleViewportMarkers(view, document, true);
      }
    }
  }

  onVisibleRangeChanged(view: ChartView, document: ChartDocument | null): void {
    if (!document || !this.clearResearch) return;
    const visible = this.visibleLayers(document);
    const loaded = visible.flatMap(item => (this.snapshots.has(item.version) ? [this.snapshots.get(item.version)!] : []));
    if (!loaded.some(hasExternalMarkers)) return;
    this.scheduleViewportMarkers(view, document, false);
  }

  private scheduleViewportMarkers(view: ChartView, document: ChartDocument, immediate: boolean): void {
    if (this.markerTimer !== null) {
      clearTimeout(this.markerTimer);
      this.markerTimer = null;
    }
    const run = () => {
      this.markerTimer = null;
      void this.fetchViewportMarkers(view, document);
    };
    if (immediate) {
      run();
    } else {
      this.markerTimer = setTimeout(run, MARKER_SLICE_DEBOUNCE_MS);
    }
  }

  private async fetchViewportMarkers(view: ChartView, document: ChartDocument): Promise<void> {
    if (this.isDisposed() || !this.clearResearch) return;
    const visible = this.visibleLayers(document);
    const externalLayers = visible
      .map(item => this.snapshots.get(item.version))
      .filter((layer): layer is StoredResearchLayer => Boolean(layer && hasExternalMarkers(layer) && layer.digest));
    if (!externalLayers.length) return;
    const entry = chartEntry(this.chartId);
    const bounds = computeViewportSliceBounds(view, entry?.feed.bars.time ?? []);
    if (!bounds) return;
    const cutoffMs = effectiveCutoff(entry);
    const sliceEnd = cutoffMs != null ? Math.min(bounds.end, cutoffMs) : bounds.end;
    if (sliceEnd < bounds.start) {
      this.clearResearch.setMarkers([]);
      return;
    }
    const reqKey = JSON.stringify([externalLayers.map(l => l.digest), bounds.start, sliceEnd]);
    if (reqKey === this.lastMarkerKey) return;
    this.lastMarkerKey = reqKey;
    const seq = ++this.markerSeq;
    try {
      const slices = await Promise.all(
        externalLayers.map(layer =>
          post(this.ctx, "/layers/markers", {
            chartId: this.chartId,
            digest: layer.digest!,
            start: Math.round(bounds.start),
            end: Math.round(sliceEnd),
            limit: MARKER_SLICE_LIMIT,
          }),
        ),
      );
      if (this.isDisposed() || seq !== this.markerSeq || !this.clearResearch) return;
      const merged: ResearchMarker[] = slices.flatMap(slice => slice.markers);
      this.clearResearch.setMarkers(merged);
      const currentEntry = chartEntry(this.chartId);
      if (currentEntry?.error && !isPaymentErrorRemedy(currentEntry)) {
        clearChartError(this.chartId);
      }
    } catch (error) {
      if (seq === this.markerSeq) this.lastMarkerKey = "";
      if (!this.isDisposed()) {
        reportChartError(
          this.chartId,
          message(error),
          () => {
            this.lastMarkerKey = "";
            void this.fetchViewportMarkers(view, document);
          },
          extractRemedyFromError(error),
          errorCodeOf(error),
        );
      }
    }
  }
}
