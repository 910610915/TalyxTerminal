/* Exchange trading calendar future-bar anchor controller for one ChartBinding.
   Enforces a 0-day backward re-anchor invariant so entering replay, re-selecting any earlier bar,
   or jumping to history never leaves a stale later-anchored future slice behind (which would drift
   future-area drawing anchors by +1 bar on every step). */
import type { ModuleContext } from "@talyx/sdk";
import type { FutureBars } from "../engine/timeMap";
import { upperBound } from "../engine/timeMap";
import { chartAction, chartEntry } from "../store";
import type { ChartDocument } from "../wire";
import {
  FUTURE_LOW_WATER,
  loadCalendarFuture,
  maxDrawingFutureTime,
  type CalendarLoadOptions,
  type CalendarLoadResult,
} from "./bindingHistory";

export type CalendarSyncAction = "none" | "reanchor" | "extend";

export interface CalendarSyncDecisionInput {
  future: Extract<FutureBars, { kind: "calendar" }>;
  lastBarTime: number;
  anchoredAt: number | null;
  drawingMax: number | null;
  lowWater?: number;
}

/** Decide whether a loaded non-24/7 calendar future slice can stay as-is, must be incrementally extended forward,
    or must be discarded and re-anchored from scratch at `lastBarTime` (0-day backward blindspot). */
export function decideCalendarSync({
  future,
  lastBarTime,
  anchoredAt,
  drawingMax,
  lowWater = FUTURE_LOW_WATER,
}: CalendarSyncDecisionInput): CalendarSyncAction {
  if (anchoredAt === null || lastBarTime < anchoredAt) return "reanchor";

  const startIdx = upperBound(future.open, lastBarTime);
  const remaining = Math.max(0, future.open.length - startIdx);
  if (remaining === 0) return "reanchor";

  const lastFutureOpen = future.open[future.open.length - 1];
  const needsRefill = remaining < lowWater;
  const needsDrawingHorizon = drawingMax !== null && drawingMax > lastBarTime && drawingMax > lastFutureOpen;
  if (needsRefill || needsDrawingHorizon) return "extend";
  return "none";
}

export interface CalendarControllerHost {
  readonly ctx: ModuleContext;
  readonly chartId: string;
  isDisposed(): boolean;
  currentDocument(): ChartDocument | null;
  currentBarsSeries(): string;
  onApplied(result: CalendarLoadResult): void;
}

/** Owns all exchange-calendar future-bar state for one chart binding. */
export class BindingCalendarController {
  exchangeZone = "UTC";
  future: FutureBars | null = null;
  seriesId = "";
  anchoredAt: number | null = null;
  private loading = false;
  private inFlightSeriesId = "";
  private inFlightAnchor: number | null = null;
  private inFlightAnchoredOnBars = false;
  private inFlightDrawingMax: number | null = null;
  private pendingEnsure = false;
  private pendingLastBarTime: number | undefined = undefined;
  private exhaustedKey: string | null = null;
  private epoch = 0;

  constructor(private readonly host: CalendarControllerHost) {}

  /** Reset series-scoped anchor tracking when switching to a different series. */
  resetForSeries(): void {
    this.anchoredAt = null;
    this.exhaustedKey = null;
    this.pendingEnsure = false;
    this.pendingLastBarTime = undefined;
  }

  /** Initial calendar load triggered when a document's series changes. */
  loadForDocument(document: ChartDocument): void {
    void chartAction(this.host.chartId, () => this.load(document));
  }

  /** Align future calendar slots after bars replace/append or drawing updates on `document`. */
  ensureCoverage(document: ChartDocument | null, lastBarTime?: number): void {
    if (this.host.isDisposed() || !document || document.instrument.calendarId === "24_7") return;
    const seriesId = document.series.seriesId;
    const entry = chartEntry(this.host.chartId);
    const bars = entry?.feed.bars;
    const last = lastBarTime
      ?? (bars && bars.time.length > 0
        ? bars.time[bars.time.length - 1]
        : (entry?.replay?.active && entry.replay.at !== null ? entry.replay.at : undefined));
    if (last === undefined) return;

    const drawingGroup = entry?.chart?.drawingGroup;
    const drawingMax = maxDrawingFutureTime(document, drawingGroup);
    const shouldDeferToInFlight = () =>
      this.loading
      && this.inFlightSeriesId === seriesId
      && this.inFlightAnchoredOnBars
      && this.inFlightAnchor !== null
      && last >= this.inFlightAnchor;

    // Initial load for this series has not completed yet: supersede if unanchored (Date.now()) or anchored strictly later;
    // otherwise let the earlier/matching anchored fetch finish and re-check in `finally` so fast stepping never starves it.
    if (this.seriesId !== seriesId || this.future?.kind !== "calendar") {
      if (shouldDeferToInFlight()) {
        if (this.inFlightAnchor !== last || this.inFlightDrawingMax !== drawingMax) {
          this.pendingEnsure = true;
          this.pendingLastBarTime = last;
        }
        return;
      }
      void chartAction(this.host.chartId, () => this.load(document, {
        anchorMs: last,
        minUntilMs: drawingMax,
        existingZone: this.exchangeZone,
        drawingGroup,
      }));
      return;
    }

    const action = decideCalendarSync({
      future: this.future,
      lastBarTime: last,
      anchoredAt: this.anchoredAt,
      drawingMax,
    });
    if (action === "none") return;

    const exhaustedKey = `${seriesId}|${last}|${drawingMax ?? ""}`;
    if (this.anchoredAt === last && this.exhaustedKey === exhaustedKey) return;
    if (action === "extend" && this.exhaustedKey === exhaustedKey) return;

    if (shouldDeferToInFlight()) {
      if (!(action === "reanchor" && this.inFlightAnchor === last && this.inFlightDrawingMax === drawingMax)) {
        this.pendingEnsure = true;
        this.pendingLastBarTime = last;
      }
      return;
    }

    void chartAction(this.host.chartId, () => this.load(document, {
      anchorMs: last,
      minUntilMs: drawingMax,
      existing: action === "extend" ? this.future : undefined,
      existingAnchoredAt: action === "extend" ? this.anchoredAt : null,
      existingZone: this.exchangeZone,
      drawingGroup,
    }));
  }

  private async load(document: ChartDocument, options: CalendarLoadOptions = {}): Promise<void> {
    const targetSeriesId = document.series.seriesId;
    const entry = chartEntry(this.host.chartId);
    const barLast = entry?.feed.bars.time[entry.feed.bars.time.length - 1];
    const replayAt = entry?.replay?.active && entry.replay.at !== null ? entry.replay.at : null;
    const requestedAnchor = options.anchorMs ?? barLast ?? replayAt;
    const requestedAnchoredOnBars = requestedAnchor !== null;
    const drawingGroup = options.drawingGroup ?? entry?.chart?.drawingGroup;
    const requestedDrawingMax = options.minUntilMs !== undefined
      ? options.minUntilMs
      : maxDrawingFutureTime(document, drawingGroup);
    const effectiveOptions: CalendarLoadOptions = requestedAnchor !== null && options.anchorMs === undefined
      ? { ...options, anchorMs: requestedAnchor }
      : options;

    const epoch = ++this.epoch;
    this.loading = true;
    this.inFlightSeriesId = targetSeriesId;
    this.inFlightAnchor = requestedAnchor;
    this.inFlightAnchoredOnBars = requestedAnchoredOnBars;
    this.inFlightDrawingMax = requestedDrawingMax;
    this.pendingEnsure = false;
    this.pendingLastBarTime = undefined;

    let succeeded = false;
    try {
      const res = await loadCalendarFuture(this.host.ctx, this.host.chartId, document, effectiveOptions);
      const currentDoc = this.host.currentDocument();
      if (this.host.isDisposed() || currentDoc?.series.seriesId !== res.seriesId || epoch !== this.epoch) return;
      this.exchangeZone = res.zone;
      this.future = res.future;
      this.seriesId = res.seriesId;
      this.anchoredAt = res.anchoredOnBars ? res.last : null;
      const drawingMax = maxDrawingFutureTime(currentDoc, chartEntry(this.host.chartId)?.chart?.drawingGroup);
      this.exhaustedKey = res.exhausted ? `${res.seriesId}|${res.last}|${drawingMax ?? ""}` : null;
      this.host.onApplied(res);
      succeeded = true;
    } finally {
      if (epoch === this.epoch) {
        this.loading = false;
        this.inFlightSeriesId = "";
        this.inFlightAnchor = null;
        this.inFlightAnchoredOnBars = false;
        this.inFlightDrawingMax = null;

        const pending = this.pendingEnsure;
        const pendingTime = this.pendingLastBarTime;
        this.pendingEnsure = false;
        this.pendingLastBarTime = undefined;

        const currentDoc = this.host.currentDocument();
        if (succeeded && !this.host.isDisposed() && currentDoc && currentDoc.instrument.calendarId !== "24_7") {
          const sameBarsSeries = this.host.currentBarsSeries() === currentDoc.series.seriesId;
          const liveBars = sameBarsSeries ? chartEntry(this.host.chartId)?.feed.bars : undefined;
          const liveLast = liveBars && liveBars.time.length > 0
            ? liveBars.time[liveBars.time.length - 1]
            : undefined;
          if (pending) {
            this.ensureCoverage(currentDoc, liveLast ?? pendingTime);
          } else if (liveLast !== undefined) {
            // Re-check against the bars currently on screen in case bars replaced/moved backward mid-flight.
            this.ensureCoverage(currentDoc, liveLast);
          }
        }
      }
    }
  }
}
