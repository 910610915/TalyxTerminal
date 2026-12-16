/* Chart history backfill, go-to-date focus, exchange calendar future bar loading, and backend visible-range sync. */
import { t } from "../i18n";
import type { ModuleContext } from "@talyx/sdk";
import { createClient as marketClient } from "../../../market/public/ts/types";
import type { ChartView } from "../engine/ChartView";
import type { FutureBars } from "../engine/timeMap";
import { post } from "../api";
import { chartAction, chartEntry, clearDataLoading, focusChart, message, reportChartError, setDataLoading, type Focus } from "../store";
import type { ChartDocument } from "../wire";
import { timeframeMs } from "./timeframes";

const NON_NEGATIVE_ASSET_CLASSES = new Set(["equity", "tokenized_equity", "fund", "crypto", "fx", "precious_metal", "index"]);

export const FUTURE_BARS = 600;
export const BACKFILL_BARS = 5000;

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

export interface HistoryHost {
  readonly ctx: ModuleContext;
  readonly chartId: string;
  readonly document: ChartDocument | null;
  readonly barsSeries: string;
  readonly view: Pick<ChartView, "centerOn" | "showTimes"> | null;
  readonly disposed: boolean;
  backfilling: boolean;
  backfillToken?: number;
  showFocus(): void;
  settleKeepCenter?(completedRange?: { to: number } | { bars: number }, failed?: boolean): void;
  fetchOlder(range: { to: number } | { bars: number }): void;
  onNotice?(title: string, detail: string): void;
}

/** Brings the focus time to the middle of the view, the visible width kept; older than the window, Market's bars
    back to it come first (the replace that follows calls this again). */
export function showChartFocus(host: HistoryHost): void {
  const view = host.view, entry = chartEntry(host.chartId), focus = entry?.focus;
  if (!view || !focus || !entry.feed.loaded || !focusMatchesChart(focus, host.document, host.barsSeries)) return;
  const feed = entry.feed, start = "at" in focus ? focus.at : focus.from;
  if (feed.bars.time.length && start < feed.bars.time[0]) {
    if (feed.hasMoreBefore && !feed.limitReached) {
      host.fetchOlder({ to: start });
      return;
    }
    if ("at" in focus) {
      const earliest = new Date(feed.bars.time[0]).toISOString().slice(0, 10);
      host.onNotice?.(
        t("Go to date"),
        feed.limitReached
          ? t("Loaded window limit reached; earliest bar shown is {date}", { date: earliest })
          : t("No earlier history available; earliest bar shown is {date}", { date: earliest }),
      );
    }
  }
  focusChart(host.chartId, null);
  if ("at" in focus) view.centerOn(Math.max(focus.at, feed.bars.time[0] ?? focus.at));
  else view.showTimes(Math.max(focus.from, feed.bars.time[0] ?? focus.from), focus.to ?? feed.bars.time[feed.bars.time.length - 1], focus.research);
}

/** Scrolled near the oldest bar: Market's older bars come back as a replace of a longer window. */
export function backfillChartHistory(host: HistoryHost): void {
  if (host.disposed) return;
  const entry = chartEntry(host.chartId);
  if (!entry?.chart) return;
  const feed = entry.feed;
  if (!feed.loaded || !feed.current || feed.partial || !feed.hasMoreBefore || feed.limitReached) return;
  host.fetchOlder({ bars: BACKFILL_BARS });
}

export function fetchOlderHistory(host: HistoryHost, range: { to: number } | { bars: number }): void {
  if (host.backfilling) return;
  const feed = chartEntry(host.chartId).feed;
  if (!feed.loaded || !feed.current || feed.partial) return;
  const token = (host.backfillToken ?? 0) + 1;
  host.backfillToken = token;
  host.backfilling = true;
  const isCurrent = () => host.backfillToken === undefined || host.backfillToken === token;
  const seriesId = host.document?.series.seriesId;
  setDataLoading(host.chartId, "history");
  const body = "to" in range ? { to: Math.round(range.to) } : { bars: Math.round(range.bars) };
  post(host.ctx, "/charts/backfill", { chartId: host.chartId, ...body }).then(result => {
    if (host.disposed || !isCurrent() || feed !== chartEntry(host.chartId)?.feed || seriesId !== host.document?.series.seriesId) return;
    if (!result.loaded) {
      feed.hasMoreBefore = !result.reachedStart;
      feed.limitReached = result.limitReached;
      host.backfilling = false;
      if ("to" in range) {
        const pending = chartEntry(host.chartId)?.focus;
        if (pending && focusMatchesChart(pending, host.document, host.barsSeries)) {
          if (result.reachedStart || result.limitReached) host.showFocus();
          else focusChart(host.chartId, null);
        }
      }
      host.settleKeepCenter?.(range, false);
    }
  }).catch(error => {
    const current = chartEntry(host.chartId)?.feed;
    if (!host.disposed && isCurrent() && current === feed && current.loaded && seriesId === host.document?.series.seriesId) {
      host.backfilling = false;
      reportChartError(host.chartId, message(error), () => host.fetchOlder(range));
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
}

export interface CalendarLoadResult {
  seriesId: string;
  zone: string;
  future: FutureBars;
  anchoredOnBars: boolean;
  last: number;
}

/** Future bar times and the exchange's zone, from Market's calendar (24/7 markets step by the timeframe). */
export async function loadCalendarFuture(
  ctx: ModuleContext,
  chartId: string,
  document: ChartDocument,
  anchorMs?: number,
): Promise<CalendarLoadResult> {
  const seriesId = document.series.seriesId, step = timeframeMs(document.series.timeframe!);
  const entry = chartEntry(chartId), bars = entry.feed.bars;
  const barLast = bars.time[bars.time.length - 1];
  const last = anchorMs ?? (entry.replay?.active && entry.replay.at !== null ? entry.replay.at : barLast ?? Date.now());
  const anchoredOnBars = anchorMs !== undefined || barLast !== undefined;
  let future: FutureBars, zone = "UTC";
  if (document.instrument.calendarId === "24_7") {
    future = { kind: "continuous", step };
  } else {
    const start = last + 1, end = Math.min(start + step * FUTURE_BARS * 3, start + 366 * 86_400_000);
    const page = await marketClient(ctx)["calendar.bar_times"]({
      calendarId: document.instrument.calendarId, timeframe: document.series.timeframe!, sessionScope: document.series.sessionScope,
      start: `${start}000000`, end: `${end - 1}999999`, limit: FUTURE_BARS,
    });
    zone = page.timezone ?? "UTC";
    future = {
      kind: "calendar",
      open: page.open.map(ns => Math.round(Number(ns) / 1e6)),
      close: page.close.map(ns => Math.round(Number(ns) / 1e6)),
      coveredUntil: page.coveredUntil === null ? end : Date.parse(`${page.coveredUntil}T00:00:00Z`) + 86_400_000,
    };
  }
  return { seriesId, zone, future, anchoredOnBars, last };
}

export type ViewSyncPayload =
  | { left: number; right: number; rightMargin?: number }
  | { bars: number; rightMargin?: number };

export function buildViewSyncPayload(
  shown: { from: number; to: number; following: boolean; rightMargin: number },
  times: readonly number[],
): ViewSyncPayload | null {
  const margin = shown.rightMargin > 0 ? { rightMargin: shown.rightMargin } : {};
  if (shown.following) {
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

  constructor(
    private readonly ctx: ModuleContext,
    private readonly chartId: string,
    private readonly isDisposed: () => boolean,
  ) {}

  send(view: ChartView | null): void {
    const shown = view?.visibleBars();
    const times = view?.barTimes?.() ?? chartEntry(this.chartId)?.feed.bars.time;
    if (!shown || !times || times.length === 0) return;
    const payload = buildViewSyncPayload(shown, times);
    if (!payload) return;
    this.next = payload;
    this.postNext();
  }

  /** A new window (or a new stream behind it): the range goes again, whatever was sent before. */
  resend(view: ChartView | null): void {
    this.sent = "";
    this.send(view);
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
