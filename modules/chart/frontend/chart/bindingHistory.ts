/* Chart history backfill, go-to-date focus, exchange calendar future bar loading, and backend visible-range sync. */
import { t } from "../i18n";
import type { ModuleContext } from "@talyx/sdk";
import { createClient as marketClient } from "../../../market/public/ts/types";
import type { ChartView } from "../engine/ChartView";
import type { FutureBars } from "../engine/timeMap";
import { upperBound } from "../engine/timeMap";
import { post } from "../api";
import { chartAction, chartEntry, clearChartError, clearDataLoading, errorCodeOf, extractRemedyFromError, focusChart, message, reportChartError, setDataLoading, type Focus } from "../store";
import type { ChartDocument } from "../wire";
import { timeframeMs } from "./timeframes";

const NON_NEGATIVE_ASSET_CLASSES = new Set(["equity", "tokenized_equity", "fund", "crypto", "fx", "precious_metal", "index"]);

export const FUTURE_BARS = 600;
/** Refill threshold: when live bars consume future calendar slots below this count, page more future bars in. */
export const FUTURE_LOW_WATER = 200;
/** Page size per `calendar.bar_times` call (contract max is 5000). */
export const CALENDAR_PAGE_LIMIT = 2000;
/** Upper safety bound on cached future calendar bars per chart. */
export const MAX_FUTURE_BARS = 20_000;
export const BACKFILL_BARS = 5000;
const DAY_MS = 86_400_000;
/** Minimum calendar lookahead span so 1m charts never stall inside a 48h weekend or multi-day holiday closure. */
const MIN_FUTURE_SPAN_MS = 14 * DAY_MS;
const MAX_FUTURE_SPAN_MS = 366 * DAY_MS;

/** Whether prices for this asset class are strictly non-negative so Y-axis auto margins should not show negative ticks. */
export function isNonNegativeAsset(assetClass?: string | null): boolean {
  return Boolean(assetClass && NON_NEGATIVE_ASSET_CLASSES.has(assetClass));
}

/** Whether a pending focus instruction matches the currently loaded chart document and series (prevents old symbol consuming new symbol's focus). */
export function focusMatchesChart(
  focus: Focus,
  document: Pick<ChartDocument, "instrument" | "series"> | null,
  barsSeries: string,
): boolean {
  if (focus.seriesId && focus.seriesId !== barsSeries) return false;
  if (focus.instrumentId && focus.instrumentId !== document?.instrument.instrumentId) return false;
  if (document && barsSeries !== document.series.seriesId) return false;
  return true;
}

export type BackfillRequest = { to: number } | { bars: number; direction?: "backward" | "forward" };

const historyNotices = new Map<string, string>();
const historyNoticeListeners = new Set<() => void>();

export function getHistoryNotice(chartId: string): string | null {
  return historyNotices.get(chartId) ?? null;
}

export function setHistoryNotice(chartId: string, notice: string | null): void {
  const prev = historyNotices.get(chartId) ?? null;
  if (prev === notice) return;
  if (notice) historyNotices.set(chartId, notice);
  else historyNotices.delete(chartId);
  for (const listener of historyNoticeListeners) listener();
}

export function subscribeHistoryNotice(listener: () => void): () => void {
  historyNoticeListeners.add(listener);
  return () => historyNoticeListeners.delete(listener);
}

export interface HistoryHost {
  readonly ctx: ModuleContext;
  readonly chartId: string;
  readonly document: ChartDocument | null;
  readonly barsSeries: string;
  readonly view: (Pick<ChartView, "centerOn" | "showTimes"> & { clearLeftEdgeReveal?(): void }) | null;
  readonly disposed: boolean;
  backfilling: boolean;
  backfillToken?: number;
  showFocus(): void;
  settleKeepCenter?(completedRange?: BackfillRequest, failed?: boolean): void;
  fetchOlder(range: BackfillRequest): boolean | void;
  updateAwayFromLatest?(): void;
  onNotice?(title: string, detail: string): void;
}

/** Brings the focus time to the middle of the view, the visible width kept; outside the active sliding window,
    Market's bars around it come first (the replace that follows calls this again). */
export function showChartFocus(host: HistoryHost): void {
  const view = host.view, entry = chartEntry(host.chartId), focus = entry?.focus;
  if (!view || !focus || !entry.feed.loaded || !focusMatchesChart(focus, host.document, host.barsSeries)) return;
  const feed = entry.feed, start = "at" in focus ? focus.at : focus.from;
  const count = feed.bars.time.length;
  if (count && start < feed.bars.time[0]) {
    if (feed.hasMoreBefore) {
      host.fetchOlder({ to: start });
      return;
    }
    if ("at" in focus) {
      const earliest = new Date(feed.bars.time[0]).toISOString().slice(0, 10);
      host.onNotice?.(
        t("Go to date"),
        t("No earlier history available; earliest bar shown is {date}", { date: earliest }),
      );
    }
  } else if (!entry.replay?.active && count && feed.hasMoreAfter && start > feed.bars.time[count - 1]) {
    host.fetchOlder({ to: start });
    return;
  }
  focusChart(host.chartId, null);
  if ("at" in focus) {
    const target = Math.max(focus.at, feed.bars.time[0] ?? focus.at);
    if (!view.centerOn(target) && count > 0) view.centerOn(feed.bars.time[count - 1]);
  } else {
    view.showTimes(Math.max(focus.from, feed.bars.time[0] ?? focus.from), focus.to ?? feed.bars.time[count - 1], focus.research);
  }
}

/** Scrolled near the oldest bar: Market's older bars come back as a replace of a sliding window. */
export function backfillChartHistory(host: HistoryHost, interactive = true): boolean {
  if (host.disposed) return false;
  const entry = chartEntry(host.chartId);
  if (!entry?.chart || (entry.errorRemedy && entry.errorRemedyDirection !== "forward")) return false;
  const feed = entry.feed;
  if (!feed.loaded || !feed.current || feed.partial || !feed.hasMoreBefore) return false;
  if (!interactive) {
    if (entry.error || feed.liveOnly) return false;
    const tf = entry.chart.document.series.timeframe;
    if (tf && timeframeMs(tf) < 60_000) return false;
  }
  return host.fetchOlder({ bars: BACKFILL_BARS, direction: "backward" }) !== false;
}

/** Scrolled near the right edge of a historical sliding window: newer bars come back and smoothly re-attach at live.
    Blocked during active bar replay so replay never pulls unrevealed future bars or re-attaches live. */
export function backfillChartForward(host: HistoryHost): void {
  if (host.disposed) return;
  const entry = chartEntry(host.chartId);
  if (!entry?.chart || entry.replay?.active || (entry.errorRemedy && entry.errorRemedyDirection !== "backward")) return;
  const feed = entry.feed;
  if (!feed.loaded || !feed.current || feed.partial || !feed.hasMoreAfter) return;
  host.fetchOlder({ bars: BACKFILL_BARS, direction: "forward" });
}

export function fetchOlderHistory(host: HistoryHost, range: BackfillRequest): boolean {
  if (host.backfilling) return false;
  const entry = chartEntry(host.chartId);
  if (entry?.replay?.active && "direction" in range && range.direction === "forward") return false;
  const feed = entry.feed;
  if (!feed.loaded || !feed.current || feed.partial) return false;
  const token = (host.backfillToken ?? 0) + 1;
  host.backfillToken = token;
  host.backfilling = true;
  const isCurrent = () => host.backfillToken === undefined || host.backfillToken === token;
  const seriesId = host.document?.series.seriesId;
  setDataLoading(host.chartId, "history");
  const body = "to" in range
    ? { to: Math.round(range.to) }
    : { bars: Math.round(range.bars), ...(range.direction ? { direction: range.direction } : {}) };
  post(host.ctx, "/charts/backfill", { chartId: host.chartId, ...body }, { timeoutMs: 60_000 }).then((result: {
    loaded: number;
    reachedStart: boolean;
    limitReached: boolean;
    hasMoreAfter?: boolean;
    reattached?: boolean;
    historyNotice?: string | null;
  }) => {
    if (host.disposed || !isCurrent() || feed !== chartEntry(host.chartId)?.feed || seriesId !== host.document?.series.seriesId) return;
    clearChartError(host.chartId);
    if (result.loaded) {
      setHistoryNotice(host.chartId, null);
    } else {
      host.view?.clearLeftEdgeReveal?.();
      feed.hasMoreBefore = !result.reachedStart;
      feed.limitReached = result.limitReached;
      if (result.hasMoreAfter !== undefined) {
        feed.hasMoreAfter = result.hasMoreAfter;
        host.updateAwayFromLatest?.();
      }
      if (result.historyNotice) {
        const prevNotice = getHistoryNotice(host.chartId);
        setHistoryNotice(host.chartId, result.historyNotice);
        if (prevNotice !== result.historyNotice) {
          host.onNotice?.(t("Go to date"), result.historyNotice);
        }
      }
      host.backfilling = false;
      if ("to" in range) {
        const pending = chartEntry(host.chartId)?.focus;
        if (pending && focusMatchesChart(pending, host.document, host.barsSeries)) {
          if (result.reachedStart || result.hasMoreAfter === false) host.showFocus();
          else focusChart(host.chartId, null);
        }
      }
      host.settleKeepCenter?.(range, false);
    }
  }).catch(error => {
    const current = chartEntry(host.chartId)?.feed;
    if (!host.disposed && isCurrent() && current === feed && current.loaded && seriesId === host.document?.series.seriesId) {
      host.view?.clearLeftEdgeReveal?.();
      host.backfilling = false;
      const direction = "direction" in range ? (range.direction ?? "backward") : "backward";
      reportChartError(
        host.chartId,
        message(error),
        () => host.fetchOlder(range),
        extractRemedyFromError(error),
        errorCodeOf(error),
        direction,
      );
      host.settleKeepCenter?.(range, true);
    }
  }).finally(() => {
    if (!isCurrent()) return;
    host.backfilling = false;
    // Clear even if this binding unmounted/remounted while the request was in flight, as long as the chart still owns
    // the same feed and series so a stale request never wipes a newer series' loading pill.
    const current = chartEntry(host.chartId);
    if (current?.feed === feed && (seriesId === undefined || current.chart?.document.series.seriesId === seriesId)) {
      clearDataLoading(host.chartId, "history");
    }
  });
  return true;
}

export interface CalendarLoadResult {
  seriesId: string;
  zone: string;
  future: FutureBars;
  anchoredOnBars: boolean;
  last: number;
  /** True when Market's calendar returned no further bars up to the requested horizon / `coveredUntil`. */
  exhausted: boolean;
}

export interface CalendarLoadOptions {
  anchorMs?: number;
  /** Furthest future drawing timestamp (ms) that must be covered when within Market's calendar range. */
  minUntilMs?: number | null;
  /** Previously loaded calendar bars to extend incrementally without re-fetching from scratch. */
  existing?: FutureBars | null;
  /** Anchor timestamp (ms) that `existing` was originally fetched from; discarded if `anchorMs < existingAnchoredAt`. */
  existingAnchoredAt?: number | null;
  existingZone?: string;
  drawingGroup?: string;
}

/** Furthest point timestamp across the chart's drawings (in the active group if given, else all groups). */
export function maxDrawingFutureTime(document: Pick<ChartDocument, "drawings">, drawingGroup?: string): number | null {
  const groups = drawingGroup !== undefined
    ? [document.drawings[drawingGroup] ?? []]
    : Object.values(document.drawings);
  let furthest: number | null = null;
  for (const list of groups) {
    for (const drawing of list) {
      if (!drawing.visible) continue;
      for (const point of drawing.points) {
        if (Number.isFinite(point.time) && (furthest === null || point.time > furthest)) {
          furthest = point.time;
        }
      }
    }
  }
  return furthest;
}

/** Merge two sorted calendar future slices while pruning bars already superseded by `lastLoadedMs`. */
export function mergeCalendarFuture(
  existing: Extract<FutureBars, { kind: "calendar" }> | null,
  incoming: { open: readonly number[]; close: readonly number[]; coveredUntil: number },
  lastLoadedMs: number,
): Extract<FutureBars, { kind: "calendar" }> {
  const open: number[] = [];
  const close: number[] = [];
  if (existing) {
    const start = upperBound(existing.open, lastLoadedMs);
    for (let index = start; index < existing.open.length; index++) {
      open.push(existing.open[index]);
      close.push(existing.close[index]);
    }
  }
  let tail = open.length > 0 ? open[open.length - 1] : lastLoadedMs;
  for (let index = 0; index < incoming.open.length; index++) {
    const tOpen = incoming.open[index];
    if (tOpen <= tail) continue;
    open.push(tOpen);
    close.push(incoming.close[index]);
    tail = tOpen;
  }
  const coveredUntil = existing ? Math.max(existing.coveredUntil, incoming.coveredUntil) : incoming.coveredUntil;
  return { kind: "calendar", open, close, coveredUntil };
}

/** Future bar times and the exchange's zone, from Market's calendar (24/7 markets step by the timeframe).
    Dynamically pages past weekends/holidays and extends to cover the furthest future drawing endpoint. */
export async function loadCalendarFuture(
  ctx: ModuleContext,
  chartId: string,
  document: ChartDocument,
  anchorOrOptions?: number | CalendarLoadOptions,
): Promise<CalendarLoadResult> {
  const options: CalendarLoadOptions = typeof anchorOrOptions === "number"
    ? { anchorMs: anchorOrOptions }
    : (anchorOrOptions ?? {});
  const seriesId = document.series.seriesId, step = timeframeMs(document.series.timeframe!);
  const entry = chartEntry(chartId), bars = entry?.feed.bars;
  const barLast = bars?.time[bars.time.length - 1];
  const replayAt = entry?.replay?.active && entry.replay.at !== null ? entry.replay.at : null;
  const explicitOrBar = options.anchorMs ?? barLast ?? replayAt;
  const last = explicitOrBar ?? Date.now();
  const anchoredOnBars = explicitOrBar !== null;
  if (document.instrument.calendarId === "24_7") {
    return { seriesId, zone: "UTC", future: { kind: "continuous", step }, anchoredOnBars, last, exhausted: true };
  }

  const rawExisting = options.existing?.kind === "calendar" ? options.existing : null;
  const existingAnchoredAt = options.existingAnchoredAt;
  // Never reuse a future slice fetched from a later anchor (0-day backward blindspot) or with no remaining slots after `last`.
  const existingCalendar = rawExisting
    && (existingAnchoredAt === undefined || (existingAnchoredAt !== null && last >= existingAnchoredAt))
    && upperBound(rawExisting.open, last) < rawExisting.open.length
    ? rawExisting
    : null;
  let zone = options.existingZone ?? "UTC";
  const drawingMax = options.minUntilMs !== undefined
    ? options.minUntilMs
    : maxDrawingFutureTime(document, options.drawingGroup ?? entry?.chart?.drawingGroup);
  // Narrow sub-minute calendar lookahead so each bar_times query stays well below Market's 100k-row cap.
  const isSubMinute = step < 60_000;
  const maxSingleSpan = isSubMinute ? Math.min(MAX_FUTURE_SPAN_MS, step * 86_400) : MAX_FUTURE_SPAN_MS;
  const minFutureSpan = isSubMinute ? Math.min(maxSingleSpan, Math.max(DAY_MS, step * FUTURE_BARS * 3)) : MIN_FUTURE_SPAN_MS;
  const baseHorizon = last + Math.min(maxSingleSpan, Math.max(step * FUTURE_BARS * 3, minFutureSpan));
  const drawingHorizon = drawingMax !== null && drawingMax > last
    ? drawingMax + Math.max(step * 60, isSubMinute ? step * 600 : 2 * DAY_MS)
    : last;
  const maxEnd = last + (isSubMinute ? Math.min(MAX_FUTURE_SPAN_MS, maxSingleSpan * 7) : MAX_FUTURE_SPAN_MS);
  let targetEnd = Math.min(maxEnd, Math.max(baseHorizon, drawingHorizon));

  const keptOpen: number[] = [];
  const keptClose: number[] = [];
  if (existingCalendar) {
    const startIdx = upperBound(existingCalendar.open, last);
    for (let index = startIdx; index < existingCalendar.open.length; index++) {
      keptOpen.push(existingCalendar.open[index]);
      keptClose.push(existingCalendar.close[index]);
    }
  }
  const hasEnough = (opens: readonly number[]) => {
    if (opens.length >= MAX_FUTURE_BARS) return true;
    const countOk = opens.length >= FUTURE_BARS;
    const drawingOk = drawingMax === null || drawingMax <= last || (opens.length > 0 && opens[opens.length - 1] >= drawingMax);
    return countOk && drawingOk;
  };
  if (existingCalendar && hasEnough(keptOpen)) {
    return {
      seriesId,
      zone,
      future: { kind: "calendar", open: keptOpen, close: keptClose, coveredUntil: existingCalendar.coveredUntil },
      anchoredOnBars,
      last,
      exhausted: false,
    };
  }

  const client = marketClient(ctx);
  let queryStart = keptOpen.length > 0 ? Math.max(last + 1, keptOpen[keptOpen.length - 1] + 1) : last + 1;
  let coveredUntil = existingCalendar?.coveredUntil ?? targetEnd;
  let exhausted = false;
  const fetchedOpen: number[] = [];
  const fetchedClose: number[] = [];
  const totalCount = () => keptOpen.length + fetchedOpen.length;
  const lastLoadedOpen = () => (fetchedOpen.length > 0 ? fetchedOpen[fetchedOpen.length - 1] : keptOpen[keptOpen.length - 1] ?? last);

  while (queryStart < maxEnd && totalCount() < MAX_FUTURE_BARS) {
    let after: string | undefined;
    let windowEnd = Math.min(maxEnd, queryStart + maxSingleSpan, Math.max(targetEnd, queryStart + minFutureSpan));
    let hitCalendarCeiling = false;
    while (true) {
      const remainingBudget = Math.max(1, MAX_FUTURE_BARS - totalCount());
      const pageLimit = Math.min(CALENDAR_PAGE_LIMIT, remainingBudget);
      const page = await client["calendar.bar_times"]({
        calendarId: document.instrument.calendarId,
        timeframe: document.series.timeframe!,
        sessionScope: document.series.sessionScope,
        start: `${queryStart}000000`,
        end: `${windowEnd - 1}999999`,
        ...(after ? { after } : {}),
        limit: pageLimit,
      });
      if (page.timezone) zone = page.timezone;
      const pageCovered = page.coveredUntil === null ? windowEnd : Date.parse(`${page.coveredUntil}T00:00:00Z`) + DAY_MS;
      coveredUntil = existingCalendar ? Math.max(coveredUntil, pageCovered) : pageCovered;
      for (let index = 0; index < page.open.length; index++) {
        const tOpen = Math.round(Number(page.open[index]) / 1e6);
        const tClose = Math.round(Number(page.close[index]) / 1e6);
        if (tOpen <= lastLoadedOpen()) continue;
        fetchedOpen.push(tOpen);
        fetchedClose.push(tClose);
      }
      if (page.coveredUntil !== null && windowEnd >= pageCovered) hitCalendarCeiling = true;
      const allOpenSatisfied = totalCount() >= FUTURE_BARS
        && (drawingMax === null || drawingMax <= last || (totalCount() > 0 && lastLoadedOpen() >= drawingMax));
      if (allOpenSatisfied || totalCount() >= MAX_FUTURE_BARS) {
        break;
      }
      if (!page.next) break;
      after = page.next;
    }
    const satisfied = totalCount() >= FUTURE_BARS
      && (drawingMax === null || drawingMax <= last || (totalCount() > 0 && lastLoadedOpen() >= drawingMax));
    if (satisfied || totalCount() >= MAX_FUTURE_BARS) break;
    if (hitCalendarCeiling || windowEnd >= maxEnd) {
      exhausted = true;
      break;
    }
    // Extended closure (e.g. long holiday) or sparse timeframe (1d/1w): widen the horizon and continue paging.
    queryStart = Math.max(windowEnd, lastLoadedOpen() + 1);
    targetEnd = Math.min(maxEnd, windowEnd + Math.max(30 * DAY_MS, step * FUTURE_BARS * 3));
  }

  const future = mergeCalendarFuture(existingCalendar, { open: fetchedOpen, close: fetchedClose, coveredUntil }, last);
  return { seriesId, zone, future, anchoredOnBars, last, exhausted };
}

export type ViewSyncPayload =
  | { left: number; right: number; rightMargin?: number }
  | { bars: number; rightMargin?: number };

export function buildViewSyncPayload(
  shown: { from: number; to: number; following: boolean; rightMargin: number },
  times: readonly number[],
  hasMoreAfter = false,
): ViewSyncPayload | null {
  const margin = shown.rightMargin > 0 ? { rightMargin: shown.rightMargin } : {};
  if (shown.following && !hasMoreAfter) {
    const bars = shown.to - shown.from + 1;
    return Number.isFinite(bars) && bars >= 1 ? { bars, ...margin } : null;
  }
  const left = times[shown.from];
  const right = times[shown.to];
  if (typeof left !== "number" || typeof right !== "number" || !Number.isFinite(left) || !Number.isFinite(right) || left > right) {
    return null;
  }
  return { left, right, ...margin };
}

/** The visible range for the indicators that read it (Pine's chart.left/right_visible_bar_time): the first and last visible bar
    times, or the newest bars while the right edge is on the newest bar (new bars then move it without a new run). One request at
    a time; while dragging, the newest range goes next. */
export class ChartViewSync {
  private sent = "";
  private next: ViewSyncPayload | null = null;
  private posting = false;
  private timer: ReturnType<typeof setTimeout> | null = null;

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly isDisposed: () => boolean,
  ) {}

  dispose(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this.next = null;
  }

  send(view: ChartView | null, immediate = false): void {
    const shown = view?.visibleBars();
    const entry = chartEntry(this.chartId);
    const times = view?.barTimes?.() ?? entry?.feed.bars.time;
    if (!shown || !times || times.length === 0) return;
    const payload = buildViewSyncPayload(shown, times, Boolean(entry?.feed.hasMoreAfter));
    if (!payload) return;
    this.next = payload;
    if (immediate) {
      if (this.timer !== null) {
        clearTimeout(this.timer);
        this.timer = null;
      }
      this.postNext();
      return;
    }
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.timer = null;
      this.postNext();
    }, 120);
  }

  /** A new window (or a new stream behind it): the range goes again, whatever was sent before. */
  resend(view: ChartView | null): void {
    this.sent = "";
    this.send(view, true);
  }

  private postNext(): void {
    const view = this.next;
    if (this.posting || this.isDisposed() || !view) return;
    this.next = null;
    const key = JSON.stringify(view);
    if (key === this.sent) return;
    this.posting = true;
    void chartAction(this.chartId, () => post(this.ctx, "/charts/view", { chartId: this.chartId, ...view }).then(() => { this.sent = key; }))
      .finally(() => { this.posting = false; this.postNext(); });
  }
}
