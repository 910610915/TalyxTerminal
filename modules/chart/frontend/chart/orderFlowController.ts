/* Unified order-flow coordinator routing mode, sessionScope, and replay effectiveCutoff to Footprint, Heatmap, and DOM. */
import type { ModuleContext, Subscription } from "@talyx/sdk";
import type { SeriesId } from "@talyx/vocab";
import type { ChartView } from "../engine/ChartView";
import type { FootprintPrimitive } from "../engine/footprintPrimitive";
import type { HeatmapPrimitive } from "../engine/heatmapPrimitive";
import { chartColorsWith } from "../engine/theme";
import { chartEntry, effectiveCutoff, invalidateInstrumentCapabilities, store } from "../store";
import type { ChartDocument } from "../wire";
import { ensureInstrumentCapabilities } from "./capabilities";
import { DomController } from "./domController";
import {
  FootprintController,
  findUncoveredVisibleGap,
  footprintWindowBudget,
  inferFootprintPriceStep,
  isFootprintSupportedForInstrument,
  isInEmptyRanges,
  mergeEmptyRanges,
  type FootprintWindowBudget,
  type TimeSpan,
} from "./footprintController";
import { HeatmapController, extractOrderBookColumns, parseBookPairs } from "./heatmapController";

export interface OrderFlowState {
  mode: "auto" | "trades";
  sessionScope: SeriesId["sessionScope"];
  effectiveCutoff: number | null;
}

export {
  extractOrderBookColumns,
  findUncoveredVisibleGap,
  footprintWindowBudget,
  inferFootprintPriceStep,
  isFootprintSupportedForInstrument,
  isInEmptyRanges,
  mergeEmptyRanges,
  parseBookPairs,
  type FootprintWindowBudget,
  type TimeSpan,
};

export class OrderFlowController {
  readonly footprint: FootprintPrimitive;
  readonly heatmap: HeatmapPrimitive;

  private readonly footprintCtrl: FootprintController;
  private readonly heatmapCtrl: HeatmapController;
  private readonly domCtrl: DomController;

  private document: ChartDocument | null = null;
  private domEnabled = false;
  private disposed = false;
  private feedStop: (() => void) | null = null;
  private storeStop: (() => void) | null = null;
  private settingsSub: Promise<Subscription | null> | null = null;
  private lastCutoff: number | null = null;

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly view: ChartView,
    document: ChartDocument,
    domEnabled: boolean,
  ) {
    const colors = chartColorsWith(document.display.appearance);
    const resolveWindow = (barTimes: readonly number[], barCloseTimes: readonly number[], tfMs: number) =>
      this.resolveVisibleTimeWindow(barTimes, barCloseTimes, tfMs);

    this.footprintCtrl = new FootprintController(ctx, chartId, view, colors, resolveWindow);
    this.heatmapCtrl = new HeatmapController(
      ctx,
      chartId,
      view,
      colors,
      resolveWindow,
      book => this.domCtrl.seedFromHistory(book),
    );
    this.domCtrl = new DomController(
      ctx,
      chartId,
      snap => this.heatmapCtrl.onLiveSnapshot(snap),
      snaps => this.heatmapCtrl.onLiveSnapshots(snaps),
    );

    this.footprint = this.footprintCtrl.primitive;
    this.heatmap = this.heatmapCtrl.primitive;

    const feed = chartEntry(this.chartId)?.feed;
    if (feed) {
      this.feedStop = feed.listen(ev => {
        if (ev.kind === "bars" && !ev.replace) {
          const cutoff = effectiveCutoff(chartEntry(this.chartId));
          if (cutoff !== null) {
            this.lastCutoff = cutoff;
            this.footprintCtrl.onReplayStep(cutoff);
            this.heatmapCtrl.onReplayStep(cutoff);
            this.domCtrl.onReplayStep(cutoff);
          } else {
            this.footprintCtrl.onLiveBarUpdate();
          }
        }
      });
    }

    // Watch replay state transitions and capability cache invalidations (e.g., manual Refresh or newly enabled recording).
    let prevReplay = chartEntry(this.chartId)?.replay ?? null;
    let prevCapLoaded = Boolean(store.getState().capabilities[document.instrument.instrumentId]?.loaded);
    this.storeStop = store.subscribe(state => {
      if (this.disposed || !this.document) return;
      const entry = state.charts[this.chartId];
      const nextReplay = entry?.replay ?? null;
      const instId = this.document.instrument.instrumentId;
      const capLoaded = Boolean(state.capabilities[instId]?.loaded);
      const replayChanged = nextReplay?.active !== prevReplay?.active || nextReplay?.at !== prevReplay?.at;
      const capsCleared = prevCapLoaded && !capLoaded;
      prevReplay = nextReplay;
      prevCapLoaded = capLoaded;
      if (capsCleared) {
        this.footprintCtrl.clearEmptyRanges();
        this.sync(this.document, this.domEnabled);
      } else if (replayChanged) {
        this.sync(this.document, this.domEnabled);
      }
    });

    // When Market settings change (e.g. user enables trade/orderbook recording after opening a chart), clear caches and refresh.
    const subscribeEvents = (ctx as unknown as { events?: { subscribe?: (name: string, handler: (payload: unknown) => void) => Promise<Subscription> } }).events?.subscribe;
    if (subscribeEvents) {
      this.settingsSub = Promise.resolve(
        subscribeEvents("platform.settings.changes", raw => {
          if (this.disposed || !this.document) return;
          const change = raw as { module?: string } | null;
          if (change?.module === "market") {
            this.invalidateAndRefresh();
          }
        }),
      ).then(
        sub => {
          if (this.disposed) {
            void sub.close();
            return null;
          }
          return sub;
        },
        () => null,
      );
    }

    this.sync(document, domEnabled);
  }

  /** Current unified order-flow state derived from Chart document and replay clock. */
  state(): OrderFlowState {
    const doc = this.document;
    return {
      mode: doc?.display.footprint?.mode ?? "auto",
      sessionScope: doc?.series.sessionScope ?? "continuous",
      effectiveCutoff: effectiveCutoff(chartEntry(this.chartId)),
    };
  }

  /** Clear cached empty ranges & instrument capabilities and re-fetch footprint/heatmap (e.g. after recording starts). */
  invalidateAndRefresh(): void {
    if (this.disposed || !this.document) return;
    this.footprintCtrl.clearEmptyRanges();
    invalidateInstrumentCapabilities(this.document.instrument.instrumentId);
    this.sync(this.document, this.domEnabled);
    this.onBarsReplaced();
  }

  private capabilitiesOf(instrumentId: string) {
    const cached = store.getState().capabilities[instrumentId];
    if (!cached?.loaded) {
      void ensureInstrumentCapabilities(this.ctx, instrumentId).then(() => {
        if (!this.disposed && this.document?.instrument.instrumentId === instrumentId) {
          this.sync(this.document, this.domEnabled);
        }
      });
    }
    return cached;
  }

  private resolveVisibleTimeWindow(
    barTimes: readonly number[],
    barCloseTimes: readonly number[],
    tfMs: number,
  ): { fromMs: number; toMs: number } | null {
    const visible = this.view.chart.timeScale().getVisibleRange();
    if (visible) {
      const fromMs = Number(visible.from);
      const toMs = Number(visible.to);
      if (Number.isFinite(fromMs) && Number.isFinite(toMs) && toMs > fromMs) {
        return { fromMs, toMs };
      }
    }
    const logical = this.view.chart.timeScale().getVisibleLogicalRange?.();
    if (logical && barTimes.length) {
      const lastIdx = barTimes.length - 1;
      const fromIdx = Math.max(0, Math.min(lastIdx, Math.floor(logical.from)));
      const toIdx = Math.max(0, Math.min(lastIdx, Math.ceil(logical.to)));
      const fromMs = barTimes[fromIdx];
      const toMs = barCloseTimes[toIdx] ?? (barTimes[toIdx] + tfMs);
      if (Number.isFinite(fromMs) && Number.isFinite(toMs) && toMs > fromMs) {
        return { fromMs, toMs };
      }
    }
    return null;
  }

  sync(document: ChartDocument, domEnabled: boolean): void {
    if (this.disposed) return;
    this.document = document;
    this.domEnabled = domEnabled;
    const colors = chartColorsWith(document.display.appearance);
    const caps = this.capabilitiesOf(document.instrument.instrumentId);
    const cutoff = effectiveCutoff(chartEntry(this.chartId));
    const sessionScope = document.series.sessionScope ?? "continuous";
    this.lastCutoff = cutoff;

    this.footprintCtrl.sync(document, colors, caps, cutoff);
    this.heatmapCtrl.sync(document, colors, caps, cutoff, sessionScope);
    this.domCtrl.sync(document, domEnabled, this.heatmapCtrl.needsLiveBook(document, caps, cutoff), caps, cutoff, sessionScope);
  }

  onVisibleRangeChanged(): void {
    if (this.disposed || !this.document) return;
    this.footprintCtrl.onVisibleRangeChanged();
    this.heatmapCtrl.onVisibleRangeChanged();
  }

  onBarsReplaced(): void {
    if (this.disposed || !this.document) return;
    const cutoff = effectiveCutoff(chartEntry(this.chartId));
    if (cutoff !== this.lastCutoff) {
      this.sync(this.document, this.domEnabled);
      return;
    }
    this.footprintCtrl.onBarsReplaced();
    this.heatmapCtrl.onBarsReplaced();
  }

  restyle(document: ChartDocument): void {
    this.sync(document, this.domEnabled);
  }

  dispose(): void {
    this.disposed = true;
    this.feedStop?.();
    this.feedStop = null;
    this.storeStop?.();
    this.storeStop = null;
    if (this.settingsSub) {
      const sub = this.settingsSub;
      this.settingsSub = null;
      void sub.then(s => s?.close()).catch(() => undefined);
    }
    this.footprintCtrl.dispose();
    this.heatmapCtrl.dispose();
    this.domCtrl.dispose();
  }
}
