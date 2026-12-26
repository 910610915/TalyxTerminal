import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { ChartFeed } from "../feed";
import { ChartView, flushChartBarsWindow, shouldResetWindowOnFlush } from "../engine/ChartView";
import {
  computeAnchoredRange,
  computeFutureWhitespaceTimes,
  FUTURE_AHEAD,
  futureWhitespaceLimit,
  measureTimeLabelHalfWidth,
} from "../engine/chartViewScale";
import { countdownText } from "../engine/countdown";
import { ZonedTimeScale } from "../engine/timeScale";
import { barTimeText, tickText, tickWeight, Weight } from "../engine/timeZone";
import { elapsedLabel } from "../drawings/geometry";
import {
  backfillChartForward,
  backfillChartHistory,
  type HistoryHost,
} from "../chart/bindingHistory";
import { BindingResearchManager } from "../chart/bindingOverlays";
import {
  capabilityCacheKey,
  parseCoverageCapabilities,
  resetCapabilitiesCache,
} from "../chart/capabilities";
import { HeatmapController } from "../chart/heatmapController";
import { formatBarsRange } from "../chart/Legend";
import {
  canonicalTimeframe,
  normalizeTimeframeList,
  sameTimeframe,
  validateCustomTimeframe,
} from "../chart/timeframes";
import { supportsFootprintAlertTimeframe } from "../panel/AlertDialog";
import {
  DRAWING_VISIBILITY_UNITS,
  formatWallDateTime,
  parseWallDateTime,
} from "../panel/DrawingSettings";
import { parseGoToDateTime } from "../panel/GoToDialog";
import { StarList } from "../panel/StarList";
import { longName, setTimeframe, TIMEFRAME_GROUPS } from "../panel/TimeframeMenu";
import {
  addCustomTimeframe,
  chartAction,
  DEFAULT_FAVORITES,
  executeChartRemedy,
  invalidateInstrumentCapabilities,
  openChart,
  removeCustomTimeframe,
  reportChartError,
  retryChart,
  store,
  toggleFavorite,
  withLayoutDefaults,
  closeChart,
  type ChartEntry,
  type Layout,
} from "../store";
import type { ChartDocument, ProblemRemedy } from "../wire";

function makeInstrument(overrides: Partial<Instrument> = {}): Instrument {
  return {
    identityVersion: 1,
    instrumentId: "vi1_okx_btc",
    venueId: "okx",
    symbol: "BTC/USDT",
    displaySymbol: "BTC/USDT",
    marketType: "swap",
    assetClass: "crypto",
    calendarId: "24_7",
    adjustmentEligible: false,
    ...overrides,
  } as Instrument;
}

function makeDoc(overrides: Partial<ChartDocument> = {}): ChartDocument {
  const inst = overrides.instrument ?? makeInstrument();
  return {
    id: "c1",
    instrument: inst,
    series: {
      identityVersion: 1,
      seriesId: `vs1_${inst.instrumentId}_1s`,
      instrumentId: inst.instrumentId,
      capability: "ohlcv",
      timeframe: "1s",
      priceBasis: "last",
      sessionScope: "continuous",
      adjustment: "not_applicable",
      adjustmentAnchor: null,
      importId: null,
    },
    chartType: "candles",
    panes: [{ id: "price", height: 3, collapsed: false }],
    indicators: [],
    comparisons: [],
    layers: [],
    drawings: {},
    display: {},
    ...overrides,
  };
}

describe("C-01: Sub-minute state machine, 0->1 anchor, bounded future whitespace, and :SS axis/crosshair", () => {
  it("clears stale partial flag when first live bar arrives after empty replace and tracks liveOnly", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [], closeTime: [], open: [], high: [], low: [], close: [], volume: [],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true, hasMoreAfter: false, limitReached: false,
      partial: true, liveOnly: true,
    });
    expect(feed.loaded).toBe(true);
    expect(feed.partial).toBe(true);
    expect(feed.liveOnly).toBe(true);

    // Live forming tick transitions 0 -> 1 bars and clears stale partial pill.
    feed.takeUpdate({
      type: "update", replay: false,
      bar: { time: 1_700_000_000_000, closeTime: 1_700_000_001_000, open: 100, high: 101, low: 99, close: 100.5, volume: 3 },
    });
    expect(feed.bars.time).toEqual([1_700_000_000_000]);
    expect(feed.partial).toBe(false);
    expect(feed.liveOnly).toBe(true);

    // Same clearing path on closed append from empty replace.
    const feed2 = new ChartFeed();
    feed2.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [], closeTime: [], open: [], high: [], low: [], close: [], volume: [],
      priceFormat: { precision: 2, minMove: 0.01 },
      partial: true, liveOnly: true,
    });
    feed2.takeBars({
      type: "bars", op: "append", replay: false,
      time: [1_700_000_000_000], closeTime: [1_700_000_001_000],
      open: [100], high: [101], low: [99], close: [100.5], volume: [3],
    });
    expect(feed2.partial).toBe(false);

    feed2.reset(2);
    expect(feed2.liveOnly).toBe(false);
  });

  it("triggers full setBars/anchoring on 0 -> 1 bar arrival inside ChartView flushBars helper", () => {
    expect(shouldResetWindowOnFlush(0, 0)).toBe(false);
    expect(shouldResetWindowOnFlush(0, 1)).toBe(true);
    expect(shouldResetWindowOnFlush(1, 2)).toBe(false);
    expect(shouldResetWindowOnFlush(1, 3)).toBe(false);
    expect(shouldResetWindowOnFlush(5, 3)).toBe(true);

    const setBars = vi.fn();
    const updateBar = vi.fn();
    const syncMainPriceLineColor = vi.fn();
    const extendFuture = vi.fn();
    const shift = vi.fn();
    const windowListener = vi.fn();
    const oneBar = {
      time: [1_700_000_000_000],
      closeTime: [1_700_000_001_000],
      open: [100], high: [101], low: [99], close: [100.5], volume: [2],
    };
    let applied = 0;

    // 0 -> 1 bar arrival must run setBars (full initial anchor) instead of incremental updateBar.
    flushChartBarsWindow({
      bars: oneBar,
      applied,
      firstRow: 0,
      box: null,
      windowListeners: new Set([windowListener]),
      setBars: (b, box) => {
        setBars(b, box);
        applied = b.time.length;
      },
      updateBar,
      setApplied: c => { applied = c; },
      syncMainPriceLineColor,
      isFollowing: () => true,
      extendFuture,
      shift,
    });
    expect(ChartView.prototype).toBeDefined();
    expect(setBars).toHaveBeenCalledTimes(1);
    expect(windowListener).toHaveBeenCalledTimes(1);
    expect(updateBar).not.toHaveBeenCalled();

    // Subsequent 1 -> 2 bar arrival updates incrementally and shifts viewport while following.
    const twoBars = {
      time: [1_700_000_000_000, 1_700_000_001_000],
      closeTime: [1_700_000_001_000, 1_700_000_002_000],
      open: [100, 100.5], high: [101, 102], low: [99, 100], close: [100.5, 101.5], volume: [2, 3],
    };
    flushChartBarsWindow({
      bars: twoBars,
      applied,
      firstRow: 0,
      box: null,
      windowListeners: new Set([windowListener]),
      setBars,
      updateBar,
      setApplied: c => { applied = c; },
      syncMainPriceLineColor,
      isFollowing: () => true,
      extendFuture,
      shift,
    });
    expect(setBars).toHaveBeenCalledTimes(1);
    expect(updateBar).toHaveBeenCalledWith(0);
    expect(updateBar).toHaveBeenCalledWith(1);
    expect(applied).toBe(2);
    expect(extendFuture).toHaveBeenCalledTimes(1);
    expect(shift).toHaveBeenCalledWith(1);
  });

  it("bounds future whitespace and keeps sane bar spacing on tiny live 1s bar counts", () => {
    // 2 live 1s bars on 1000px viewport: must NOT inject 500 future ticks or pin at left behind 98% future whitespace.
    expect(futureWhitespaceLimit(1)).toBe(20);
    expect(futureWhitespaceLimit(2)).toBe(20);
    expect(futureWhitespaceLimit(15)).toBe(30);
    expect(futureWhitespaceLimit(300)).toBe(FUTURE_AHEAD);

    const ws2 = computeFutureWhitespaceTimes([1000, 2000], 0, { kind: "continuous", step: 1000 }, false, false);
    expect(ws2).toHaveLength(20);
    expect(ws2[ws2.length - 1]).toEqual({ time: 22_000 });

    const anchored2 = computeAnchoredRange(2, 1000, 6);
    expect(anchored2).not.toBeNull();
    // Keeps sane 6px spacing (span ~165.7) with negative `from` and bounded rightMargin (10 slots, ~6% of viewport).
    expect(anchored2!.from).toBeLessThan(0);
    expect(anchored2!.rightMargin).toBeLessThanOrEqual(10);
    expect(anchored2!.to).toBe(1 + anchored2!.rightMargin);

    // Medium short history (e.g. 35 weekly/monthly bars) still fits cleanly from logical 0.
    const anchored35 = computeAnchoredRange(35, 1000, 6);
    expect(anchored35).not.toBeNull();
    expect(anchored35!.from).toBe(0);
    expect(anchored35!.rightMargin).toBeLessThanOrEqual(5);
  });

  it("formats :SS ticks and crosshair labels on sub-minute scales with Second5/15/30 weights", () => {
    const t0 = Date.parse("2026-06-01T10:00:00Z");
    const t5 = Date.parse("2026-06-01T10:00:05Z");
    const t15 = Date.parse("2026-06-01T10:00:15Z");
    const t30 = Date.parse("2026-06-01T10:00:30Z");

    expect(tickWeight(new Date(t5), new Date(t0))).toBe(Weight.Second5);
    expect(tickWeight(new Date(t15), new Date(t5))).toBe(Weight.Second15);
    expect(tickWeight(new Date(t30), new Date(t15))).toBe(Weight.Second30);

    expect(tickText("UTC", t15, Weight.Second15, false, false)).toBe("10:00:15");
    expect(tickText("UTC", t0, Weight.Minute1, false, true)).toBe("10:00:00");
    expect(tickText("UTC", t0, Weight.Minute1, false, false)).toBe("10:00");
    expect(barTimeText("UTC", t15, false, true)).toContain("10:00:15");
    expect(barTimeText("UTC", t15, false, false)).toContain("10:00");
    expect(barTimeText("UTC", t15, false, false)).not.toContain("10:00:15");

    const subScale = new ZonedTimeScale({ zone: "UTC", dateOnly: false, showSeconds: true });
    const item = subScale.convertHorzItemToInternal(t15);
    const itemMin = subScale.convertHorzItemToInternal(t0);
    expect(subScale.formatHorzItem(item)).toContain("10:00:15");
    expect(subScale.formatTickmark({ time: item, weight: Weight.Second15 as never, coord: 100 as never }, {} as never)).toBe("10:00:15");
    expect(subScale.formatTickmark({ time: itemMin, weight: Weight.Minute1 as never, coord: 100 as never }, {} as never)).toBe("10:00:00");

    // measureTimeLabelHalfWidth measures wider "00:00:00" string when showSeconds is true.
    const measured: string[] = [];
    const origDoc = globalThis.document;
    globalThis.document = {
      createElement: () => ({
        getContext: () => ({
          font: "",
          measureText: (txt: string) => {
            measured.push(txt);
            return { width: txt.length * 8 };
          },
        }),
      }),
    } as unknown as Document;
    try {
      const wMin = measureTimeLabelHalfWidth({ fontSize: 11, font: "sans-serif" } as never, false);
      const wSec = measureTimeLabelHalfWidth({ fontSize: 11, font: "sans-serif" } as never, true);
      expect(measured).toEqual(["00:00", "00:00:00"]);
      expect(wSec).toBeGreaterThan(wMin);
    } finally {
      globalThis.document = origDoc;
    }
  });
});

describe("C-02: Both 402 payment remedy paths and directional backfill gating", () => {
  beforeEach(() => {
    store.setState({ charts: {}, layouts: {}, overlays: {} });
  });

  afterEach(() => {
    closeChart("c-402");
    closeChart("c-402-live");
    vi.restoreAllMocks();
  });

  it("preserves active 402 errorRemedy across unrelated chartAction calls while clearing non-payment errors", async () => {
    const remedy: ProblemRemedy = {
      label: "Check cost and fetch",
      action: "market.fetch_confirm",
      view: "market.fetch_confirm",
      props: { request: { billing: "paid" } },
    };
    store.setState({
      charts: {
        "c-402": {
          chart: { chartId: "c-402", revision: 1, document: makeDoc({ id: "c-402" }), drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null,
          error: null, feed: new ChartFeed(), selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });
    reportChartError("c-402", "Paid data requires confirmation", vi.fn(), remedy, "payment_required", "backward");
    // Unrelated /charts/view success via chartAction MUST NOT wipe active 402 payment remedy!
    await chartAction("c-402", async () => ({}));
    expect(store.getState().charts["c-402"].errorRemedy).toEqual(remedy);
    expect(store.getState().charts["c-402"].error).toBe("Paid data requires confirmation");

    // Non-payment errors still clear normally on chartAction success.
    reportChartError("c-402", "Temporary hiccup", vi.fn(), null, "unavailable");
    await chartAction("c-402", async () => ({}));
    expect(store.getState().charts["c-402"].error).toBeNull();
  });

  it("forces backend /charts/refresh reload on live/partial feed after 402 remedy completes", async () => {
    const posted: { path: string; body: unknown }[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (path: string, init?: { body?: string }) => {
          const body = init?.body ? JSON.parse(init.body) : {};
          posted.push({ path, body });
          if (path === "/charts/open") {
            return { ok: true, status: 200, json: async () => ({ chartId: "c-402-live", revision: 1, document: makeDoc({ id: "c-402-live" }), drawingGroup: "g", canUndo: false, canRedo: false }) };
          }
          return { ok: true, status: 200, json: async () => ({}) };
        }),
        websocket: vi.fn(() => {
          const ws = { binaryType: "", onopen: null as (() => void) | null, onmessage: null, onerror: null, onclose: null, close: vi.fn() };
          queueMicrotask(() => ws.onopen?.());
          return ws;
        }),
      },
      actions: { call: vi.fn(async () => ({})) },
    } as unknown as ModuleContext;

    openChart(ctx, "c-402-live");
    await new Promise(resolve => setTimeout(resolve, 10));
    const entry = store.getState().charts["c-402-live"];
    entry.feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [1000, 2000], closeTime: [2000, 3000], open: [1, 2], high: [2, 3], low: [1, 1], close: [2, 2], volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    store.setState(s => ({
      charts: {
        ...s.charts,
        "c-402-live": {
          ...s.charts["c-402-live"],
          status: { state: "live", since: Date.now(), problem: { code: "payment_required", message: "Paid required" } },
        },
      },
    }));

    const remedy: ProblemRemedy = { label: "Pay & fetch", action: "market.fetch_confirm", input: { billing: "paid" } };
    await executeChartRemedy(ctx, "p1", "c-402-live", remedy, { fromStreamProblem: true });

    expect(ctx.actions.call).toHaveBeenCalledWith("market.fetch_confirm", { billing: "paid" });
    expect(posted).toContainEqual({ path: "/charts/refresh", body: { chartId: "c-402-live", force: true } });
    expect(store.getState().charts["c-402-live"].status?.problem).toBeNull();

    // Direct forced retry also hits /charts/refresh { force: true }.
    retryChart(ctx, "c-402-live", { force: true });
    expect(posted.filter(p => p.path === "/charts/refresh")).toHaveLength(2);
  });

  it("allows forward backfill while backward 402 remedy is active", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [1000, 2000], closeTime: [2000, 3000], open: [1, 2], high: [2, 3], low: [1, 1], close: [2, 2], volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true, hasMoreAfter: true,
    });
    const doc = makeDoc({ id: "c-402" });
    store.setState({
      charts: {
        "c-402": {
          chart: { chartId: "c-402", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null,
          error: "402", errorCode: "payment_required",
          errorRemedy: { label: "Pay", action: "market.fetch_confirm" },
          errorRemedyDirection: "backward",
          feed, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });
    const fetchOlder = vi.fn();
    const host: HistoryHost = {
      ctx: {} as ModuleContext, chartId: "c-402", document: doc, barsSeries: doc.series.seriesId,
      view: null, disposed: false, backfilling: false, showFocus: vi.fn(), fetchOlder,
    };
    backfillChartHistory(host);
    expect(fetchOlder).not.toHaveBeenCalled();

    backfillChartForward(host);
    expect(fetchOlder).toHaveBeenCalledWith({ bars: 5000, direction: "forward" });
  });
});

describe("C-03 + U-01: 1mo/1M normalization, StarList frameless filled star, expanded & custom timeframes", () => {
  beforeEach(() => {
    store.setState({
      layouts: {
        p1: withLayoutDefaults({
          arrangement: "1",
          charts: ["c1"],
          active: "c1",
          sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
          favorites: { ...DEFAULT_FAVORITES, timeframes: ["1m", "1M", "1mo"] },
        } as Layout),
      },
    });
  });

  it("normalizes 1mo vs 1M with zero duplicates, formats longName('1mo') without RangeError, and exposes expanded built-ins", () => {
    expect(canonicalTimeframe("1M")).toBe("1mo");
    expect(canonicalTimeframe("1mo")).toBe("1mo");
    expect(sameTimeframe("1M", "1mo")).toBe(true);
    expect(normalizeTimeframeList(["1m", "1M", "1mo", "3M"])).toEqual(["1m", "1mo", "3mo"]);

    // Saved layout defaults deduplicated ["1m", "1M", "1mo"] -> ["1m", "1mo"].
    expect(store.getState().layouts.p1.favorites.timeframes).toEqual(["1m", "1mo"]);

    // Toggling "1M" removes canonical "1mo"; toggling "1mo" adds canonical "1mo" without duplicates.
    toggleFavorite("p1", "timeframes", "1M");
    expect(store.getState().layouts.p1.favorites.timeframes).toEqual(["1m"]);
    toggleFavorite("p1", "timeframes", "1mo");
    expect(store.getState().layouts.p1.favorites.timeframes).toEqual(["1m", "1mo"]);

    expect(longName("1mo")).toBeTruthy();
    expect(longName("3mo")).toBeTruthy();
    expect(longName("12mo")).toBeTruthy();
    expect(longName("10s")).toBeTruthy();

    const allBuiltins = TIMEFRAME_GROUPS.flatMap(([, list]) => list);
    for (const expected of ["1s", "5s", "10s", "15s", "30s", "2m", "10m", "20m", "6h", "8h", "12h", "2d", "3d", "2w", "1mo", "3mo", "6mo", "12mo"]) {
      expect(allBuiltins).toContain(expected);
    }
  });

  it("validates and persists custom timeframes cleanly and removes associated favorites on delete", () => {
    expect(validateCustomTimeframe("7", "m")).toEqual({ ok: true, timeframe: "7m" });
    expect(validateCustomTimeframe("20", "s")).toEqual({ ok: true, timeframe: "20s" });
    expect(validateCustomTimeframe("0", "m")).toMatchObject({ ok: false, reason: "range" });
    expect(validateCustomTimeframe("60", "s")).toMatchObject({ ok: false, reason: "range", max: 59 });
    expect(validateCustomTimeframe("24", "h")).toMatchObject({ ok: false, reason: "range", max: 23 });
    expect(validateCustomTimeframe("abc", "d")).toMatchObject({ ok: false, reason: "invalid" });

    expect(addCustomTimeframe("p1", "7m")).toBe(true);
    expect(addCustomTimeframe("p1", "7m")).toBe(false);
    expect(store.getState().layouts.p1.customTimeframes).toEqual(["7m"]);

    toggleFavorite("p1", "timeframes", "7m");
    expect(store.getState().layouts.p1.favorites.timeframes).toContain("7m");

    removeCustomTimeframe("p1", "7m");
    expect("customTimeframes" in store.getState().layouts.p1).toBe(false);
    expect(store.getState().layouts.p1.favorites.timeframes).not.toContain("7m");
  });

  it("renders StarList starred rows with frameless accent star (no grey active button background / aria-pressed)", () => {
    const html = renderToStaticMarkup(createElement(StarList, {
      groups: [{
        name: "Days",
        rows: [
          { id: "1mo", label: "1 month", starred: true },
          { id: "7m", label: "7 minutes", starred: false, removable: true },
        ],
      }],
      current: "1M",
      matchId: sameTimeframe,
      onPick: () => undefined,
      onStar: () => undefined,
      onRemove: () => undefined,
    }));
    expect(html).toContain('data-starred="true"');
    expect(html).toContain('aria-selected="true"');
    expect(html).toContain("chart-starlist-star");
    expect(html).toContain("chart-starlist-remove");
    // Must NEVER apply tone="active" (grey circle background) on the star button!
    expect(html).not.toContain('data-tone="active"');
  });
});

describe("C-04: Complete sub-minute subsystem adaptation", () => {
  afterEach(() => {
    resetCapabilitiesCache();
  });

  it("formats sub-minute countdowns with tenths, drawing visibility seconds, :SS inputs, GoToDialog, and elapsedLabel", () => {
    expect(countdownText(4_600, true)).toBe("4.6s");
    expect(countdownText(12_100, true)).toBe("00:13");
    expect(countdownText(4_600, false)).toBe("00:04");

    expect(DRAWING_VISIBILITY_UNITS[0]).toMatchObject({ key: "seconds", max: 59 });

    const exactMs = Date.parse("2026-06-01T09:30:45Z");
    expect(formatWallDateTime(exactMs, "UTC")).toBe("2026-06-01T09:30:45");
    expect(parseWallDateTime("2026-06-01T09:30:45", "UTC")).toBe(exactMs);
    expect(parseWallDateTime("2026-06-01T09:30", "UTC")).toBe(Date.parse("2026-06-01T09:30:00Z"));

    expect(parseGoToDateTime("2026-06-01", "09:30:45", "UTC")).toBe(exactMs);
    expect(parseGoToDateTime("2026-06-01", "09:30", "UTC")).toBe(Date.parse("2026-06-01T09:30:00Z"));
    expect(parseGoToDateTime("2026-06-01", "", "UTC")).toBe(Date.parse("2026-06-01T12:00:00Z"));

    expect(elapsedLabel(20_000)).toBe("20s");
    expect(elapsedLabel(90_000)).toBe("1m 30s");
    expect(elapsedLabel(120_000)).toBe("2m");
    expect(elapsedLabel(3_600_000)).toBe("1.0h");
  });

  it("gates Footprint alerts, Heatmap, Legend rangeText, priceBasis capabilities, and multi-pane sync.interval on sub-minute", async () => {
    expect(supportsFootprintAlertTimeframe("1s")).toBe(false);
    expect(supportsFootprintAlertTimeframe("30s")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1m")).toBe(true);
    expect(supportsFootprintAlertTimeframe("1d")).toBe(true);

    const t0 = Date.parse("2026-06-01T09:30:05Z");
    const t1 = Date.parse("2026-06-01T09:35:42Z");
    expect(formatBarsRange(t0, t1, "1s", "UTC")).toBe("2026-06-01 09:30:05 – 09:35:42");
    expect(formatBarsRange(t0, t1, "5m", "UTC")).toBe("2026-06-01 09:30 – 09:35");
    expect(formatBarsRange(t0, t1, "1d", "UTC")).toBe("2026-06-01 – 2026-06-01");

    // Heatmap blocks sub-minute cleanly
    const hmView = {
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      timeMap: { toLogical: () => null },
      chart: { timeScale: () => ({ timeToCoordinate: () => null, getVisibleRange: () => null }) },
    };
    const hmDoc = makeDoc({
      id: "c-hm",
      indicators: [{ id: "hm1", definition: { source: "builtin", id: "liquidity_heatmap" }, params: {}, paneId: "price", visible: true }],
    });
    store.setState({
      charts: {
        "c-hm": {
          chart: { chartId: "c-hm", revision: 1, document: hmDoc, drawingGroup: "g", canUndo: false, canRedo: false },
          feed: new ChartFeed(), status: null, indicatorErrors: {}, replay: null, error: null,
          selectedDrawing: null, focus: null, exchangeZone: "UTC", atStart: false, autoScale: true,
          footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
      capabilities: {
        [hmDoc.instrument.instrumentId]: { trades: true, orderBook: true, liveOrderBook: true, subMinute: true, loaded: true },
      },
    });
    const hmCtrl = new HeatmapController({} as ModuleContext, "c-hm", hmView as never, {} as never, () => null);
    expect(hmCtrl.needsLiveBook(hmDoc, store.getState().capabilities[hmDoc.instrument.instrumentId])).toBe(false);
    hmCtrl.sync(hmDoc, {} as never, store.getState().capabilities[hmDoc.instrument.instrumentId]);
    expect(store.getState().charts["c-hm"].heatmapState).toBe("subminute");
    hmCtrl.dispose();

    // Capabilities keyed by (instrumentId, priceBasis): mark/index disables subMinute even when last supports 1s.
    const table = {
      columns: [
        { name: "data", type: "string" },
        { name: "timeframe", type: "string" },
        { name: "source", type: "string" },
        { name: "local", type: "object" },
        { name: "available", type: "object" },
      ],
      rows: [
        ["bars", "1s", "okx", null, { live: "realtime" }],
      ],
      capabilities: {
        vi1_okx_btc: { supportsSubMinute: true, subMinuteTimeframes: ["1s"] },
      },
    };
    expect(capabilityCacheKey("vi1_okx_btc", "last")).toBe("vi1_okx_btc");
    expect(capabilityCacheKey("vi1_okx_btc", "mark")).toBe("vi1_okx_btc|mark");
    expect(parseCoverageCapabilities(table as never, "vi1_okx_btc", "last").subMinute).toBe(true);
    const markCaps = parseCoverageCapabilities(table as never, "vi1_okx_btc", "mark");
    expect(markCaps.subMinute).toBe(false);
    expect(markCaps.subMinuteReason).toContain("Last price");

    // invalidateInstrumentCapabilities removes both base and mark/index keys.
    store.setState({
      capabilities: {
        vi1_okx_btc: { trades: true, orderBook: false, liveOrderBook: false, subMinute: true, loaded: true },
        "vi1_okx_btc|mark": markCaps,
      },
    });
    invalidateInstrumentCapabilities("vi1_okx_btc");
    expect(store.getState().capabilities).toEqual({});

    // Multi-pane sync.interval skips incompatible equity pane when switching active crypto pane to 1s.
    const btcDoc = makeDoc({ id: "c-btc", instrument: makeInstrument({ instrumentId: "vi1_okx_btc" }) });
    const aaplDoc = makeDoc({
      id: "c-aapl",
      instrument: makeInstrument({ instrumentId: "vi2_aapl", assetClass: "equity", venueId: "US", displaySymbol: "AAPL" }),
      series: { ...btcDoc.series, seriesId: "vs_aapl_1m", instrumentId: "vi2_aapl", timeframe: "1m" },
    });
    store.setState({
      charts: {
        "c-btc": { chart: { chartId: "c-btc", revision: 1, document: btcDoc, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
        "c-aapl": { chart: { chartId: "c-aapl", revision: 1, document: aaplDoc, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
      },
      layouts: {
        p1: withLayoutDefaults({
          arrangement: "2h",
          charts: ["c-btc", "c-aapl"],
          active: "c-btc",
          sync: { symbol: false, interval: true, crosshair: true, time: false, dateRange: false, drawings: false },
          favorites: DEFAULT_FAVORITES,
        } as Layout),
      },
      capabilities: {
        vi1_okx_btc: { trades: true, orderBook: false, liveOrderBook: false, subMinute: true, loaded: true },
        vi2_aapl: { trades: false, orderBook: false, liveOrderBook: false, subMinute: false, loaded: true },
      },
    });
    const committedIds: string[] = [];
    const syncCtx = {
      routes: {
        fetch: vi.fn(async (_path: string, init?: { body?: string }) => {
          const body = JSON.parse(init?.body ?? "{}");
          committedIds.push(body.chartId);
          return {
            ok: true,
            status: 200,
            json: async () => ({
              chartId: body.chartId,
              revision: body.baseRevision + 1,
              document: store.getState().charts[body.chartId].chart!.document,
              drawingGroup: "g",
              canUndo: false,
              canRedo: false,
            }),
          };
        }),
      },
    } as unknown as ModuleContext;
    const ok = await setTimeframe(syncCtx, "p1", "1s");
    expect(ok).toBe(true);
    expect(committedIds).toEqual(["c-btc"]);
  });
});

describe("C-05: BindingResearchManager live append stability and marker failure surfacing", () => {
  it("does not teardown or re-fetch markers on live bar appends, and surfaces /layers/markers failures to UI state", async () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [1000, 2000], closeTime: [2000, 3000], open: [10, 11], high: [12, 13], low: [9, 10], close: [11, 12], volume: [1, 2],
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    const layerMeta = {
      id: "l1", label: "Strat", instrumentId: "vi1_okx_btc", timeframe: "1s",
      adjustment: "not_applicable" as const,
      window: { from: "1970-01-01T00:00:01Z", to: "1970-01-01T00:00:05Z" },
      panes: [], visible: true, version: "v1", symbol: "BTC/USDT", digest: "b".repeat(64),
      markerCount: 5000, hasMarkerFile: true,
    };
    const doc = makeDoc({ id: "c-res", layers: [layerMeta] });
    store.setState({
      charts: {
        "c-res": {
          chart: { chartId: "c-res", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          feed, status: null, indicatorErrors: {}, replay: null, error: null,
          selectedDrawing: null, focus: null, exchangeZone: "UTC", atStart: false, autoScale: true,
          footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    let failMarkers = false;
    const markerCalls: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (path: string, init?: { body?: string }) => {
          const body = init?.body ? JSON.parse(init.body) : {};
          if (path === "/layers/markers") {
            markerCalls.push(body);
            if (failMarkers) {
              return { ok: false, status: 500, json: async () => ({ error: { code: "unavailable", message: "Marker parquet read failed" } }) };
            }
            return { ok: true, status: 200, json: async () => ({ markers: [], total: 0, sampled: false }) };
          }
          return { ok: true, status: 200, json: async () => ({}) };
        }),
      },
    } as unknown as ModuleContext;

    const addMarkers = vi.fn(() => ({ setMarkers: vi.fn(), detach: vi.fn() }));
    const fakePane = {
      attachPrimitive: vi.fn(),
      detachPrimitive: vi.fn(),
      getHeight: () => 300,
    };
    const view = {
      side: "right" as const,
      visibleBars: () => ({ from: 0, to: 1, following: true, rightMargin: 0 }),
      onReadout: () => () => undefined,
      barSpacing: () => 6,
      setMarkers: vi.fn(),
      addResearchMarkers: addMarkers,
      layoutPanes: vi.fn(),
      addOverlaySeries: vi.fn(() => ({ setData: vi.fn(), remove: vi.fn() })),
      chart: {
        panes: () => [fakePane],
        timeScale: () => ({ getVisibleRange: () => ({ from: 1000, to: 2000 }),
          subscribeVisibleLogicalRangeChange: vi.fn(), unsubscribeVisibleLogicalRangeChange: vi.fn() }),
      },
      main: { attachPrimitive: vi.fn(), detachPrimitive: vi.fn() },
    };

    const mgr = new BindingResearchManager(ctx, "c-res", () => false, () => doc);
    // Inject preloaded snapshot directly to isolate sync() + fetchViewportMarkers().
    (mgr as unknown as { snapshots: Map<string, unknown>; researchRequest: string }).snapshots.set("v1", {
      ...layerMeta, series: [], markers: [],
    });
    (mgr as unknown as { researchRequest: string }).researchRequest = JSON.stringify([["l1", "v1"]]);

    mgr.sync(view as never, doc, true);
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(markerCalls).toHaveLength(1);

    // Live 1s bar appends grow bars.time.length and lastBar: sync(force=false) MUST NOT tear down or re-read markers!
    feed.takeBars({
      type: "bars", op: "append", replay: false,
      time: [3000], closeTime: [4000], open: [12], high: [13], low: [11], close: [12.5], volume: [3],
    });
    mgr.sync(view as never, doc, false);
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(markerCalls).toHaveLength(1);

    // Surface /layers/markers failure cleanly via reportChartError instead of silent swallow.
    failMarkers = true;
    mgr.sync(view as never, doc, true);
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(store.getState().charts["c-res"].error).toBe("Marker parquet read failed");
    expect(store.getState().charts["c-res"].retryOperation).toBeTypeOf("function");
  });

  it("skips non-interactive auto-backfill on sub-minute / liveOnly / errored feeds while allowing interactive scroll", () => {
    const id = "c-submin-bf";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [1000, 16000], closeTime: [16000, 31000], open: [10, 11], high: [12, 13], low: [9, 10], close: [11, 12], volume: [1, 2],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      liveOnly: true,
    });
    const doc = makeDoc({ id, timeframe: "15s" });
    store.setState({
      charts: {
        [id]: {
          chart: { chartId: id, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          feed, status: null, indicatorErrors: {}, replay: null, error: null,
          selectedDrawing: null, focus: null, exchangeZone: "UTC", atStart: false, autoScale: true,
          footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const fetchOlder = vi.fn();
    const host: HistoryHost = {
      ctx: {} as never,
      chartId: id,
      document: doc,
      barsSeries: doc.series.seriesId,
      view: null,
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder,
    };

    backfillChartHistory(host, false);
    expect(fetchOlder).not.toHaveBeenCalled();

    backfillChartHistory(host, true);
    expect(fetchOlder).toHaveBeenCalledTimes(1);
    expect(fetchOlder).toHaveBeenCalledWith({ bars: 5000, direction: "backward" });
  });
});
