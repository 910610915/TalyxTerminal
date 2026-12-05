/* Thin order-flow coordinator delegating Footprint, Liquidity Heatmap, and live DOM to dedicated sub-controllers. */
import type { ModuleContext } from "@talyx/sdk";
import type { ChartView } from "../engine/ChartView";
import type { FootprintPrimitive } from "../engine/footprintPrimitive";
import type { HeatmapPrimitive } from "../engine/heatmapPrimitive";
import { chartColorsWith } from "../engine/theme";
import { chartEntry, store } from "../store";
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
        if (ev.kind === "bars" && !ev.replace) this.footprintCtrl.onLiveBarUpdate();
      });
    }
    this.sync(document, domEnabled);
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

    this.footprintCtrl.sync(document, colors, caps);
    this.heatmapCtrl.sync(document, colors, caps);
    this.domCtrl.sync(document, domEnabled, this.heatmapCtrl.needsLiveBook(document, caps), caps);
  }

  onVisibleRangeChanged(): void {
    if (this.disposed || !this.document) return;
    this.footprintCtrl.onVisibleRangeChanged();
    this.heatmapCtrl.onVisibleRangeChanged();
  }

  onBarsReplaced(): void {
    if (this.disposed || !this.document) return;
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
    this.footprintCtrl.dispose();
    this.heatmapCtrl.dispose();
    this.domCtrl.dispose();
  }
}
