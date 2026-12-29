import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { MismatchDirection, type ISeriesApi, type SeriesType } from "lightweight-charts";
import type { ModuleContext } from "@talyx/sdk";
import { PriceLabels, lastValueLabel } from "../engine/priceLabels";
import { ChartFeed } from "../feed";
import {
  DEFAULT_FAVORITES,
  chartBarZone,
  chartEntry,
  newPanelUi,
  removeObjects,
  setUi,
  store,
  withLayoutDefaults,
  type ChartEntry,
} from "../store";
import {
  BindingSeriesManager,
  createPendingFeedBatch,
  flushFeedBatch,
  recordFeedEvent,
  type FeedFlushHost,
} from "../chart/bindingStream";
import { backfillChartForward, fetchOlderHistory, type HistoryHost } from "../chart/bindingHistory";
import {
  BULK_BAR_FLUSH_THRESHOLD,
  flushChartBarsWindow,
  isKeptWindowInRange,
  shouldResetWindowOnFlush,
} from "../engine/ChartView";
import {
  clearReplayPick,
  resolveReplayPickTime,
  startChartReplay,
  stopChartReplay,
  toggleReplayPick,
} from "../chart/Replay";
import { buildReplayMenuItems } from "../panel/ChartMenu";
import { parseGoToDateTime } from "../panel/GoToDialog";
import { resolveReplayDateTarget } from "../panel/ReplayDateDialog";
import type { ChartDocument, ChartState } from "../wire";

function fakeSeries(options: {
  points: Map<number, number>;
  lastVisible?: { noData: boolean; price: number; color: string };
  lastGlobal?: { noData: boolean; price: number; color: string };
}): ISeriesApi<SeriesType, number> {
  return {
    dataByIndex(logicalIndex: number, mismatch: MismatchDirection) {
      if (mismatch === MismatchDirection.None) {
        const val = options.points.get(logicalIndex);
        return val === undefined ? null : { time: logicalIndex, value: val };
      }
      return null;
    },
    lastValueData(globalLast: boolean) {
      if (globalLast) return options.lastGlobal ?? { noData: true, price: 0, color: "" };
      return options.lastVisible ?? { noData: true, price: 0, color: "" };
    },
  } as unknown as ISeriesApi<SeriesType, number>;
}

describe("F1: ghost price labels & clear-drawings cleanup", () => {
  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {} });
  });

  it("omits indicator price labels when the terminal bar is na, but keeps active, offset, scrolled-back, and main labels", () => {
    // Historical plot: valid on bars 0..50, na on bars 51..99.
    const historicalOnly = fakeSeries({
      points: new Map([[40, 105.5], [50, 106.0]]),
      lastVisible: { noData: false, price: 106.0, color: "#ef5350" },
      lastGlobal: { noData: false, price: 106.0, color: "#ef5350" },
    });
    // At live right edge (terminalIndex=99), bar 99 is na -> no ghost label!
    expect(lastValueLabel(historicalOnly, { terminalIndex: 99, visibleFrom: 50 })).toEqual([]);
    // When scrolled left to bars 10..40 (terminalIndex=40), bar 40 has a point -> label shown.
    expect(lastValueLabel(historicalOnly, { terminalIndex: 40, visibleFrom: 10 })).toEqual([
      { price: 106.0, color: "#ef5350" },
    ]);
    // Main series (`globalLast: true`) always shows its global last value.
    expect(lastValueLabel(historicalOnly, { globalLast: true })).toEqual([
      { price: 106.0, color: "#ef5350" },
    ]);

    // Negative offset plot (e.g. Chikou Span, offset=-26) has point at 99-26=73.
    const chikou = fakeSeries({
      points: new Map([[73, 101.2]]),
      lastVisible: { noData: false, price: 101.2, color: "#26a69a" },
    });
    expect(lastValueLabel(chikou, { terminalIndex: 73, visibleFrom: 50 })).toEqual([
      { price: 101.2, color: "#26a69a" },
    ]);
    // Zoomed into bars 80..99 -> terminalIndex 73 < visibleFrom 80 -> hidden.
    expect(lastValueLabel(chikou, { terminalIndex: 73, visibleFrom: 80 })).toEqual([]);

    // PriceLabels.terminalIndex handles offset & visibleTo clamping.
    vi.stubGlobal("document", { createElement: () => ({ getContext: () => ({}) }) });
    try {
      const labels = new PriceLabels(12, "sans-serif", {
        visibleFrom: () => 50,
        visibleTo: () => 105.8,
        lastBarIndex: () => 99,
        side: () => "right",
        measure: s => s,
      });
      expect(labels.terminalIndex(0, 100)).toEqual({ terminalIndex: 99, visibleFrom: 50 });
      expect(labels.terminalIndex(10, 100)).toEqual({ terminalIndex: 105, visibleFrom: 50 });
      expect(labels.terminalIndex(-26, 100)).toEqual({ terminalIndex: 73, visibleFrom: 50 });
      expect(labels.terminalIndex(0, 0)).toEqual({ terminalIndex: -1, visibleFrom: 50 });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("clears selectedDrawing and bumps drawingsClearedSeq in removeObjects('drawings'), and clears preview in showDrawings", async () => {
    const drawing = {
      id: "d-1",
      kind: "trendline",
      paneId: "price",
      points: [{ time: 1000, price: 100 }, { time: 2000, price: 110 }],
      style: {},
    };
    const doc = {
      instrument: { instrumentId: "okx:BTC/USDT", calendarId: "24_7" },
      series: { seriesId: "s-1", timeframe: "1m" },
      panes: [{ id: "price", height: 1 }],
      layers: [],
      indicators: [],
      comparisons: [],
      drawings: { g1: [drawing] },
    } as unknown as ChartDocument;
    const chartState: ChartState = {
      chartId: "c1",
      revision: 1,
      drawingGroup: "g1",
      canUndo: false,
      canRedo: false,
      document: doc,
    };
    store.setState({
      charts: {
        c1: {
          chart: chartState,
          feed: new ChartFeed(),
          selectedDrawing: "d-1",
          drawingsClearedSeq: 0,
        } as unknown as ChartEntry,
      },
    });

    const ctx = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          json: async () => ({
            ...chartState,
            revision: 2,
            document: { ...doc, drawings: { g1: [] } },
          }),
        })),
      },
    } as unknown as ModuleContext;

    // First render with 1 committed drawing: passes 1 argument (keeps active preview intact).
    const layerShow = vi.fn();
    const fakeView = { layer: () => ({ show: layerShow }) } as unknown as Parameters<BindingSeriesManager["showDrawings"]>[0];
    const mgr = new BindingSeriesManager("c1");
    mgr.showDrawings(fakeView, newPanelUi(), []);
    expect(layerShow).toHaveBeenLastCalledWith([drawing]);

    // Clearing all drawings clears selectedDrawing and increments drawingsClearedSeq.
    await removeObjects(ctx, "c1", "drawings");
    expect(chartEntry("c1").selectedDrawing).toBeNull();
    expect(chartEntry("c1").drawingsClearedSeq).toBe(1);

    // Subsequent showDrawings detects >0 -> 0 transition and passes explicit `null` preview to clear ghost draft stroke.
    mgr.showDrawings(fakeView, newPanelUi(), []);
    expect(layerShow).toHaveBeenLastCalledWith([], null);

    // Explicit clearPreview=true always clears preview even when committed list is already empty.
    layerShow.mockClear();
    mgr.showDrawings(fakeView, newPanelUi(), [], true);
    expect(layerShow).toHaveBeenLastCalledWith([], null);
  });

  it("advances indicator-level computedBars when a conditional plot is omitted on live bars so ghost labels clear", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      time: [1000, 2000, 3000],
      closeTime: [2000, 3000, 4000],
      open: [10, 11, 12],
      high: [12, 13, 14],
      low: [9, 10, 11],
      close: [11, 12, 13],
      volume: [1, 1, 1],
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "cond",
      op: "replace",
      replay: false,
      time: [1000, 2000, 3000],
      values: { level: [100, 100, 100], active: [11, 12, 13] },
      colors: {},
    });
    expect(feed.indicators.get("cond")?.computedBars).toBe(3);

    // Live bar 4 arrives; script stops emitting `level` (omitted from values) while `active` continues.
    feed.takeBars({
      type: "bars",
      op: "append",
      time: [4000],
      closeTime: [5000],
      open: [13],
      high: [14],
      low: [12],
      close: [13.5],
      volume: [1],
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "cond",
      op: "append",
      replay: false,
      time: [4000],
      values: { active: [13.5] },
      colors: {},
    });
    const ind = feed.indicators.get("cond")!;
    // `level` array still has length 3, but indicator-level `computedBars` is 4!
    expect(ind.values.level).toHaveLength(3);
    expect(ind.computedBars).toBe(4);
    vi.stubGlobal("document", { createElement: () => ({ getContext: () => ({}) }) });
    try {
      const labels = new PriceLabels(12, "sans-serif", {
        visibleFrom: () => 0,
        visibleTo: () => 5,
        lastBarIndex: () => 3,
        side: () => "right",
        measure: s => s,
      });
      // Checking index 3 (from computedBars=4) sees `null` for `level` and omits the ghost label!
      const levelSeries = fakeSeries({
        points: new Map([[0, 100], [1, 100], [2, 100]]),
        lastVisible: { noData: false, price: 100, color: "#83B1F7" },
      });
      expect(lastValueLabel(levelSeries, labels.terminalIndex(0, ind.computedBars))).toEqual([]);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("F4A & F4B frontend: replay anchor, forward backfill block, incremental multi-bar flush, warnings, calc_bars_count shift", () => {
  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {} });
  });

  it("anchors viewport to replay tail and drops stale keepCenterAt on replayReplace while preserving scroll on prepend", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: true,
      time: [1000, 2000, 3000],
      closeTime: [2000, 3000, 4000],
      open: [10, 11, 12],
      high: [12, 13, 14],
      low: [9, 10, 11],
      close: [11, 12, 13],
      volume: [1, 1, 1],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    store.setState({
      charts: {
        c1: {
          chart: null,
          feed,
          replay: { active: true, at: 3000, end: false },
        } as unknown as ChartEntry,
      },
    });

    const setBars = vi.fn();
    const setScale = vi.fn();
    const clearKeepCenter = vi.fn();
    const host: FeedFlushHost = {
      chartId: "c1",
      view: {
        setFormat: vi.fn(),
        setBars,
        setScale,
        centerOn: vi.fn(() => false),
        resetView: vi.fn(),
      } as unknown as FeedFlushHost["view"],
      document: {
        instrument: { instrumentId: "okx:BTC/USDT", calendarId: "24_7" },
        series: { seriesId: "s1", instrumentId: "okx:BTC/USDT", timeframe: "1h" },
        chartType: "candles",
        panes: [{ id: "price", height: 1 }],
        layers: [],
        indicators: [],
        comparisons: [],
      } as unknown as ChartDocument,
      futureFor: "s1",
      barsSeries: "s1",
      barsTimeframe: "1h",
      barsInstrument: "okx:BTC/USDT",
      barsBrick: false,
      replayLastBar: null,
      backfilling: false,
      keepCenterAt: 9_999_999,
      clearKeepCenter,
      series: {
        rebuildAllIndicators: vi.fn(),
        resetAllComparisons: vi.fn(),
        getIndicator: () => undefined,
        getComparison: () => undefined,
      } as unknown as BindingSeriesManager,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ minMove: 0.01, precision: 2, unit: "price" as never }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };

    const batch = createPendingFeedBatch();
    recordFeedEvent(batch, { kind: "bars", replace: true, replay: true });
    flushFeedBatch(host, batch, null);

    expect(clearKeepCenter).toHaveBeenCalled();
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, { anchorLatest: true });
    expect(host.replayLastBar).toBe(3000);

    // Prepending older history during replay keeps the same lastBar (3000) -> does NOT force anchorLatest.
    setBars.mockClear();
    const prependBatch = createPendingFeedBatch();
    recordFeedEvent(prependBatch, { kind: "bars", replace: true, replay: true });
    flushFeedBatch(host, prependBatch, null);
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, undefined);

    // Heikin Ashi / brick chart replay step (`op="splice"` rewriting prior bar) emits `replayStep: true`
    // -> MUST NOT force `{ anchorLatest: true }` (preserves user viewport & zoom) while still updating replayLastBar!
    const spliceEvents: Parameters<typeof recordFeedEvent>[1][] = [];
    const unlisten = feed.listen(ev => spliceEvents.push(ev));
    feed.takeBars({
      type: "bars",
      op: "splice",
      replay: true,
      start: 1,
      time: [2000, 3000, 4000],
      closeTime: [3000, 4000, 5000],
      open: [11, 12, 13],
      high: [13, 14, 15],
      low: [10, 11, 12],
      close: [12, 13, 14],
      volume: [1, 1, 1],
    });
    unlisten();
    expect(spliceEvents).toEqual([{ kind: "bars", replace: true, replay: true, replayStep: true }]);
    setBars.mockClear();
    const spliceBatch = createPendingFeedBatch();
    for (const ev of spliceEvents) recordFeedEvent(spliceBatch, ev);
    flushFeedBatch(host, spliceBatch, null);
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, undefined);
    expect(host.replayLastBar).toBe(4000);

    // Backend cap-trim replace (`op="replace", replay=true, replayStep=true`) also preserves viewport & zoom!
    const capEvents: Parameters<typeof recordFeedEvent>[1][] = [];
    const unlistenCap = feed.listen(ev => capEvents.push(ev));
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: true,
      replayStep: true,
      time: [2000, 3000, 4000, 5000],
      closeTime: [3000, 4000, 5000, 6000],
      open: [11, 12, 13, 14],
      high: [13, 14, 15, 16],
      low: [10, 11, 12, 13],
      close: [12, 13, 14, 15],
      volume: [1, 1, 1, 1],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    unlistenCap();
    expect(capEvents).toEqual([{ kind: "bars", replace: true, replay: true, replayStep: true }]);
    setBars.mockClear();
    const capBatch = createPendingFeedBatch();
    for (const ev of capEvents) recordFeedEvent(capBatch, ev);
    flushFeedBatch(host, capBatch, null);
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, undefined);
    expect(host.replayLastBar).toBe(5000);
  });

  it("blocks backfillChartForward and forward fetchOlderHistory while replay is active", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: true,
      time: [1000, 2000, 3000],
      closeTime: [2000, 3000, 4000],
      open: [10, 11, 12],
      high: [12, 13, 14],
      low: [9, 10, 11],
      close: [11, 12, 13],
      volume: [1, 1, 1],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    store.setState({
      charts: {
        c1: {
          chart: { document: { series: { seriesId: "s1", timeframe: "5m" } } },
          feed,
          replay: { active: true, at: 5000, end: false },
        } as unknown as ChartEntry,
      },
    });
    const fetchOlder = vi.fn(() => true);
    const fetchRoute = vi.fn();
    const host: HistoryHost = {
      ctx: { routes: { fetch: fetchRoute } } as unknown as ModuleContext,
      chartId: "c1",
      document: { series: { seriesId: "s1" } } as unknown as ChartDocument,
      barsSeries: "s1",
      view: null,
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder,
    };

    backfillChartForward(host);
    expect(fetchOlder).not.toHaveBeenCalled();

    expect(fetchOlderHistory(host, { bars: 5000, direction: "forward" })).toBe(false);
    expect(fetchRoute).not.toHaveBeenCalled();
  });

  it("uses incremental updates for small multi-bar appends and viewport-preserving bulk setData for large bursts", () => {
    expect(shouldResetWindowOnFlush(100, 105)).toBe(false);
    expect(shouldResetWindowOnFlush(100, 101)).toBe(false);
    expect(shouldResetWindowOnFlush(100, 100)).toBe(false);
    expect(shouldResetWindowOnFlush(0, 100)).toBe(true);
    expect(shouldResetWindowOnFlush(100, 80)).toBe(true);

    // Burst append (> BULK_BAR_FLUSH_THRESHOLD) uses one replaceSeriesData call without calling setBars.
    const count = 100 + BULK_BAR_FLUSH_THRESHOLD + 20;
    const bars = {
      time: Array.from({ length: count }, (_, i) => (i + 1) * 1000),
      closeTime: Array.from({ length: count }, (_, i) => (i + 2) * 1000),
      open: new Array(count).fill(10),
      high: new Array(count).fill(11),
      low: new Array(count).fill(9),
      close: new Array(count).fill(10.5),
      volume: new Array(count).fill(1),
    };
    let applied = 100;
    const setBars = vi.fn();
    const updateBar = vi.fn();
    const replaceSeriesData = vi.fn();
    const shift = vi.fn();
    flushChartBarsWindow({
      bars,
      applied,
      firstRow: 0,
      box: null,
      windowListeners: [],
      setBars,
      updateBar,
      replaceSeriesData,
      setApplied: c => { applied = c; },
      syncMainPriceLineColor: vi.fn(),
      isFollowing: () => true,
      extendFuture: vi.fn(),
      shift,
    });
    expect(setBars).not.toHaveBeenCalled();
    expect(updateBar).not.toHaveBeenCalled();
    expect(replaceSeriesData).toHaveBeenCalledTimes(1);
    expect(applied).toBe(count);
    expect(shift).toHaveBeenCalledWith(BULK_BAR_FLUSH_THRESHOLD + 20);
  });

  it("drops stale non-overlapping keptWindow across multi-year jumps (both continuous and calendar markets)", () => {
    // 1000-bar window [0..999], visible width = 100.
    expect(isKeptWindowInRange(null, 100, 1000)).toBe(false);
    expect(isKeptWindowInRange(500, 100, 1000)).toBe(true);
    expect(isKeptWindowInRange(-50, 100, 1000)).toBe(true); // partially overlaps [0..50]
    expect(isKeptWindowInRange(-35_000, 100, 1000)).toBe(false); // jumped forward from 2022 -> 2026
    expect(isKeptWindowInRange(420_000, 100, 1000)).toBe(false); // jumped backward 2026 -> 2022 on 24/7 crypto
    expect(isKeptWindowInRange(1000, 100, 1000)).toBe(false); // strictly past last bar
    expect(isKeptWindowInRange(0, 100, 0)).toBe(false);
  });

  it("updates replayLastBar during scaleStale() replay replace so subsequent backward prepend does not re-anchor", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: true,
      time: [1000, 2000, 3000],
      closeTime: [2000, 3000, 4000],
      open: [10, 11, 12],
      high: [12, 13, 14],
      low: [9, 10, 11],
      close: [11, 12, 13],
      volume: [1, 1, 1],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    store.setState({
      charts: { c1: { chart: null, feed, replay: { active: true, at: 3000, end: false } } as unknown as ChartEntry },
    });
    const host: FeedFlushHost = {
      chartId: "c1",
      view: { setFormat: vi.fn(), setBars: vi.fn(), setScale: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() } as unknown as FeedFlushHost["view"],
      document: {
        instrument: { instrumentId: "okx:BTC/USDT", calendarId: "24_7" },
        series: { seriesId: "s1", instrumentId: "okx:BTC/USDT", timeframe: "1h" },
        chartType: "candles",
        panes: [{ id: "price", height: 1 }],
        layers: [],
        indicators: [],
        comparisons: [],
      } as unknown as ChartDocument,
      futureFor: "s1",
      barsSeries: "s-old",
      barsTimeframe: "1d",
      barsInstrument: "okx:BTC/USDT",
      barsBrick: false,
      replayLastBar: null,
      backfilling: false,
      keepCenterAt: null,
      clearKeepCenter: vi.fn(),
      series: {
        rebuildAllIndicators: vi.fn(),
        resetAllComparisons: vi.fn(),
        getIndicator: () => undefined,
        getComparison: () => undefined,
      } as unknown as BindingSeriesManager,
      documentChanged: vi.fn(),
      scaleStale: () => true,
      build: vi.fn(),
      format: () => ({ minMove: 0.01, precision: 2 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };
    const batch = createPendingFeedBatch();
    recordFeedEvent(batch, { kind: "bars", replace: true, replay: true });
    flushFeedBatch(host, batch, null);
    expect(host.build).toHaveBeenCalled();
    expect(host.replayLastBar).toBe(3000);
  });

  it("surfaces backend warnings from /replay/start via startChartReplay", async () => {
    store.setState({
      charts: { c1: { chart: null, feed: new ChartFeed() } as unknown as ChartEntry },
      layouts: {},
    });
    const ctx = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          json: async () => ({ warnings: ["Synced chart ETH/USDT 5m could not start replay: no history"] }),
        })),
      },
    } as unknown as ModuleContext;
    const warnings: string[] = [];
    const ok = await startChartReplay(ctx, "c1", 1_700_000_000_000, msg => warnings.push(msg));
    expect(ok).toBe(true);
    expect(warnings).toEqual(["Synced chart ETH/USDT 5m could not start replay: no history"]);
  });

  it("preserves negative calc_bars_count barIndexOffset across subsequent live appends in ChartFeed", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      time: [1000, 2000, 3000, 4000, 5000],
      closeTime: [2000, 3000, 4000, 5000, 6000],
      open: [1, 2, 3, 4, 5],
      high: [2, 3, 4, 5, 6],
      low: [1, 2, 3, 4, 5],
      close: [1.5, 2.5, 3.5, 4.5, 5.5],
      volume: [1, 1, 1, 1, 1],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });
    // Indicator with calc_bars_count=2 starts at bar index 3 (t=4000) -> barIndexOffset = -3.
    feed.takeIndicator({
      type: "indicator",
      instanceId: "ind1",
      op: "replace",
      time: [4000, 5000],
      values: { v: [40, 50] },
      colors: {},
      outputs: [],
      barIndexOffset: 0,
    });
    expect(feed.indicators.get("ind1")?.barIndexOffset).toBe(-3);

    // Live bar arrives at t=6000; indicator appends with item.barIndexOffset = 0.
    feed.takeBars({
      type: "bars",
      op: "append",
      time: [6000],
      closeTime: [7000],
      open: [6],
      high: [7],
      low: [6],
      close: [6.5],
      volume: [1],
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "ind1",
      op: "append",
      time: [6000],
      values: { v: [60] },
      colors: {},
      barIndexOffset: 0,
    });
    // Must stay -3 (NOT overwritten by 0 > -3)!
    expect(feed.indicators.get("ind1")?.barIndexOffset).toBe(-3);
  });
});

describe("Bar replay re-selection without exiting replay", () => {
  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {} });
  });

  it("sends /replay/stop with synced peers and clears replayPick for target and synced peers only", async () => {
    const syncedLayout = withLayoutDefaults({
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false, replay: true },
      favorites: { ...DEFAULT_FAVORITES },
    });
    const otherLayout = withLayoutDefaults({
      arrangement: "1",
      charts: ["c3"],
      active: "c3",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false, replay: false },
      favorites: { ...DEFAULT_FAVORITES },
    });
    store.setState({
      charts: {
        c1: { chart: null, feed: new ChartFeed(), replay: { active: true, at: 5_000, end: false } } as unknown as ChartEntry,
        c2: { chart: null, feed: new ChartFeed(), replay: { active: true, at: 5_000, end: false } } as unknown as ChartEntry,
        c3: { chart: null, feed: new ChartFeed(), replay: null } as unknown as ChartEntry,
      },
      layouts: { p1: syncedLayout, p2: otherLayout },
      ui: {
        p1: { ...newPanelUi(syncedLayout), replayPick: "c2" },
        p2: { ...newPanelUi(otherLayout), replayPick: "c3" },
      },
    });

    const calls: { path: string; body: unknown }[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (path: string, init?: { body?: string }) => {
          calls.push({ path, body: init?.body ? JSON.parse(init.body) : null });
          return { ok: true, json: async () => ({}) };
        }),
      },
    } as unknown as ModuleContext;

    const ok = await stopChartReplay(ctx, "c1");
    expect(ok).toBe(true);
    expect(calls).toEqual([{ path: "/replay/stop", body: { chartId: "c1", syncChartIds: ["c2"] } }]);
    expect(store.getState().ui.p1.replayPick).toBeNull();
    // Unrelated panel picking another chart stays intact.
    expect(store.getState().ui.p2.replayPick).toBe("c3");

    clearReplayPick("c3");
    expect(store.getState().ui.p2.replayPick).toBeNull();
  });

  it("blocks extrapolated future timestamps > replay.at while allowing <= replay.at and live picks", () => {
    const view = {
      timeAtClient: (x: number) => (x < 0 ? null : x * 1_000),
      timeAtX: (x: number) => x * 1_000,
    };
    const activeReplay = { active: true, at: 5_000 };

    expect(resolveReplayPickTime(view, 3, 10, 3, activeReplay)).toBe(3_000);
    expect(resolveReplayPickTime(view, 5, 10, 5, activeReplay)).toBe(5_000);
    expect(resolveReplayPickTime(view, 6, 10, 6, activeReplay)).toBeNull();
    expect(resolveReplayPickTime(view, -1, 10, 0, activeReplay)).toBeNull();
    // Outside replay (live mode), timestamps past 5_000 are allowed as normal.
    expect(resolveReplayPickTime(view, 6, 10, 6, null)).toBe(6_000);
    // Fallback to timeAtX when timeAtClient is absent.
    expect(resolveReplayPickTime({ timeAtX: x => x * 1_000 }, 0, 0, 6, activeReplay)).toBeNull();
    expect(resolveReplayPickTime({ timeAtX: x => x * 1_000 }, 0, 0, 4, activeReplay)).toBe(4_000);
  });

  it("keeps active replay alive when entering pick mode via toggleReplayPick or ChartMenu 'Select replay bar'", async () => {
    const layout = withLayoutDefaults({
      arrangement: "1",
      charts: ["c1"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false, replay: false },
      favorites: { ...DEFAULT_FAVORITES },
    });
    store.setState({
      charts: {
        c1: { chart: null, feed: new ChartFeed(), replay: { active: true, at: 5_000, end: false } } as unknown as ChartEntry,
      },
      layouts: { p1: layout },
      ui: { p1: newPanelUi(layout) },
    });

    const calls: { path: string; body: unknown }[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (path: string, init?: { body?: string }) => {
          calls.push({ path, body: init?.body ? JSON.parse(init.body) : null });
          return { ok: true, json: async () => ({}) };
        }),
      },
    } as unknown as ModuleContext;

    expect(toggleReplayPick("p1", "c1")).toBe(true);
    expect(store.getState().ui.p1.replayPick).toBe("c1");
    expect(calls).toEqual([]);
    expect(toggleReplayPick("p1", "c1")).toBe(false);
    expect(store.getState().ui.p1.replayPick).toBeNull();
    expect(calls).toEqual([]);

    const items = buildReplayMenuItems({
      ctx,
      panelId: "p1",
      chartId: "c1",
      replaying: true,
      clickTime: 4_000,
      onWarning: () => undefined,
    });
    expect(items.map(item => [item.id, item.label])).toEqual([
      ["replay-pick", "Select replay bar"],
      ["replay-date", "Replay from date…"],
      ["replay-stop", "Exit replay"],
    ]);
    const pickItem = items.find(item => item.id === "replay-pick")!;
    const dateItem = items.find(item => item.id === "replay-date")!;
    const stopItem = items.find(item => item.id === "replay-stop")!;
    pickItem.onSelect?.();
    expect(store.getState().ui.p1.replayPick).toBe("c1");
    expect(calls).toEqual([]);

    dateItem.onSelect?.();
    expect(store.getState().overlays.p1).toEqual({ kind: "replayDate", chartId: "c1" });

    stopItem.onSelect?.();
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(store.getState().ui.p1.replayPick).toBeNull();
    expect(calls).toEqual([{ path: "/replay/stop", body: { chartId: "c1" } }]);

    // Not replaying: offers both "Replay from here" (when clickTime is set) and "Replay from date…".
    const liveWithClick = buildReplayMenuItems({
      ctx,
      panelId: "p1",
      chartId: "c1",
      replaying: false,
      clickTime: 4_000,
      onWarning: () => undefined,
    });
    expect(liveWithClick.map(item => [item.id, item.label])).toEqual([
      ["replay-from-here", "Replay from here"],
      ["replay-date", "Replay from date…"],
    ]);
    const liveWithoutClick = buildReplayMenuItems({
      ctx,
      panelId: "p1",
      chartId: "c1",
      replaying: false,
      clickTime: null,
      onWarning: () => undefined,
    });
    expect(liveWithoutClick.map(item => [item.id, item.label])).toEqual([
      ["replay-date", "Replay from date…"],
    ]);

    // Ensure cancelling replayPick manually leaves active replay untouched.
    setUi("p1", { replayPick: "c1" });
    setUi("p1", { replayPick: null });
    expect(store.getState().charts.c1.replay).toEqual({ active: true, at: 5_000, end: false });
  });

  it("preserves historical viewport center on exit-replay replace in flushFeedBatch and updates awayFromLatest", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_000, 2_000, 3_000, 4_000, 5_000, 6_000],
      closeTime: [2_000, 3_000, 4_000, 5_000, 6_000, 7_000],
      open: [10, 11, 12, 13, 14, 15],
      high: [12, 13, 14, 15, 16, 17],
      low: [9, 10, 11, 12, 13, 14],
      close: [11, 12, 13, 14, 15, 16],
      volume: [1, 1, 1, 1, 1, 1],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    store.setState({
      charts: {
        c1: {
          chart: null,
          feed,
          replay: null,
        } as unknown as ChartEntry,
      },
    });

    const setBars = vi.fn();
    const setScale = vi.fn();
    const centerOn = vi.fn(() => true);
    const resetView = vi.fn();
    const updateAwayFromLatest = vi.fn();
    let visibleCenter: number | null = 2_000;
    const host: FeedFlushHost = {
      chartId: "c1",
      view: {
        setFormat: vi.fn(),
        setBars,
        setScale,
        centerOn,
        resetView,
        visibleRange: () => (visibleCenter === null ? null : { from: 0, to: 2 }),
        timeMap: { toTime: () => visibleCenter },
      } as unknown as FeedFlushHost["view"],
      document: {
        instrument: { instrumentId: "okx:BTC/USDT", calendarId: "24_7" },
        series: { seriesId: "s1", instrumentId: "okx:BTC/USDT", timeframe: "1h" },
        chartType: "candles",
        panes: [{ id: "price", height: 1 }],
        layers: [],
        indicators: [],
        comparisons: [],
      } as unknown as ChartDocument,
      futureFor: "s1",
      barsSeries: "s1",
      barsTimeframe: "1h",
      barsInstrument: "okx:BTC/USDT",
      barsBrick: false,
      replayLastBar: 3_000,
      backfilling: false,
      keepCenterAt: null,
      clearKeepCenter: vi.fn(),
      series: {
        rebuildAllIndicators: vi.fn(),
        resetAllComparisons: vi.fn(),
        getIndicator: () => undefined,
        getComparison: () => undefined,
      } as unknown as BindingSeriesManager,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ minMove: 0.01, precision: 2 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
      updateAwayFromLatest,
    };

    // 1. Exiting replay while viewing historical center 2_000 (<= replayLastBar 3_000) passes centerAt=2_000 into setBars and syncs autoScale.
    const exitBatch = createPendingFeedBatch();
    recordFeedEvent(exitBatch, { kind: "bars", replace: true, replay: false });
    flushFeedBatch(host, exitBatch, null);
    expect(host.replayLastBar).toBeNull();
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, { centerAt: 2_000, interactive: false });
    expect(setScale).toHaveBeenCalledWith({ auto: true });
    expect(centerOn).not.toHaveBeenCalled();
    expect(resetView).not.toHaveBeenCalled();
    expect(updateAwayFromLatest).toHaveBeenCalled();

    // 2. When visibleCenter extrapolates into future whitespace (> replayLastBar), clamps to replayLastBar.
    setBars.mockClear();
    host.replayLastBar = 3_000;
    visibleCenter = 5_000;
    const clampedBatch = createPendingFeedBatch();
    recordFeedEvent(clampedBatch, { kind: "bars", replace: true, replay: false });
    flushFeedBatch(host, clampedBatch, null);
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, { centerAt: 3_000, interactive: false });

    // 3. When exiting replay at the latest live bar (6_000), clamps cleanly to latest (6_000).
    setBars.mockClear();
    host.replayLastBar = 6_000;
    visibleCenter = null;
    const atLatestBatch = createPendingFeedBatch();
    recordFeedEvent(atLatestBatch, { kind: "bars", replace: true, replay: false });
    flushFeedBatch(host, atLatestBatch, null);
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, { centerAt: 6_000, interactive: false });

    // 4. Stepping forward during replay updates host.replayLastBar via incremental bars flush so
    //    exiting replay afterward stays at the stepped position instead of jumping back to initial start,
    //    and backward prepend preserves scroll while re-cutting back to initial start re-anchors.
    const stepFeed = new ChartFeed();
    stepFeed.takeBars({
      type: "bars",
      op: "replace",
      replay: true,
      time: [1_000, 2_000],
      closeTime: [2_000, 3_000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [1, 1],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    store.setState({
      charts: {
        c1: { chart: null, feed: stepFeed, replay: { active: true, at: 2_000, end: false } } as unknown as ChartEntry,
      },
    });
    const setBarsSpy = vi.fn();
    const barsChangedSpy = vi.fn();
    host.view = {
      ...host.view!,
      setBars: setBarsSpy,
      barsChanged: barsChangedSpy,
    } as unknown as FeedFlushHost["view"];
    host.replayLastBar = null;

    const startBatch = createPendingFeedBatch();
    recordFeedEvent(startBatch, { kind: "bars", replace: true, replay: true });
    flushFeedBatch(host, startBatch, null);
    expect(host.replayLastBar).toBe(2_000);
    expect(setBarsSpy).toHaveBeenLastCalledWith(stepFeed.bars, stepFeed.boxSize, { anchorLatest: true });

    // Step forward 2 bars (incremental append).
    stepFeed.takeBars({
      type: "bars",
      op: "append",
      replay: true,
      time: [3_000, 4_000],
      closeTime: [4_000, 5_000],
      open: [12, 13],
      high: [14, 15],
      low: [11, 12],
      close: [13, 14],
      volume: [1, 1],
    });
    const stepBatch = createPendingFeedBatch();
    recordFeedEvent(stepBatch, { kind: "bars", replace: false, replay: true });
    flushFeedBatch(host, stepBatch, null);
    expect(barsChangedSpy).toHaveBeenCalledTimes(1);
    expect(host.replayLastBar).toBe(4_000);

    // Prepend older history with same tail (4_000) -> does NOT force anchorLatest.
    setBarsSpy.mockClear();
    const prependAfterStep = createPendingFeedBatch();
    recordFeedEvent(prependAfterStep, { kind: "bars", replace: true, replay: true });
    flushFeedBatch(host, prependAfterStep, null);
    expect(setBarsSpy).toHaveBeenLastCalledWith(stepFeed.bars, stepFeed.boxSize, undefined);

    // Exit replay while viewing stepped bar 3_500 -> centers on 3_500 (NOT clamped to stale start bar 2_000!).
    stepFeed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_000, 2_000, 3_000, 4_000, 5_000, 6_000],
      closeTime: [2_000, 3_000, 4_000, 5_000, 6_000, 7_000],
      open: [10, 11, 12, 13, 14, 15],
      high: [12, 13, 14, 15, 16, 17],
      low: [9, 10, 11, 12, 13, 14],
      close: [11, 12, 13, 14, 15, 16],
      volume: [1, 1, 1, 1, 1, 1],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
    });
    store.setState({
      charts: { c1: { chart: null, feed: stepFeed, replay: null } as unknown as ChartEntry },
    });
    setBarsSpy.mockClear();
    visibleCenter = 3_500;
    const exitAfterStep = createPendingFeedBatch();
    recordFeedEvent(exitAfterStep, { kind: "bars", replace: true, replay: false });
    flushFeedBatch(host, exitAfterStep, null);
    expect(setBarsSpy).toHaveBeenCalledWith(stepFeed.bars, stepFeed.boxSize, { centerAt: 3_500, interactive: false });
    expect(host.replayLastBar).toBeNull();
  });

  it("parses chart-timezone date/time across DST boundaries in resolveReplayDateTarget and chartBarZone", () => {
    const now = Date.UTC(2026, 5, 15, 14, 0, 0); // 2026-06-15 14:00:00 UTC (10:00:00 EDT)
    // Past date with explicit time in America/New_York (EDT = UTC-4).
    expect(resolveReplayDateTarget("2024-06-15", "09:30:00", "America/New_York", now)).toEqual({
      ok: true,
      at: Date.UTC(2024, 5, 15, 13, 30, 0),
    });
    // Today with empty time uses current wall-clock time so morning submissions never falsely reject as future.
    expect(resolveReplayDateTarget("2026-06-15", "", "America/New_York", now)).toEqual({
      ok: true,
      at: now,
    });
    // DST Spring Forward (America/New_York 2024-03-10 03:30:00 EDT = 07:30:00 UTC):
    // must resolve to 07:30Z (not 08:30Z) and must NOT falsely reject today with empty time as future.
    const springNow = Date.UTC(2024, 2, 10, 7, 30, 0);
    expect(parseGoToDateTime("2024-03-10", "03:30:00", "America/New_York")).toBe(springNow);
    expect(resolveReplayDateTarget("2024-03-10", "", "America/New_York", springNow)).toEqual({
      ok: true,
      at: springNow,
    });
    // DST Fall Back (America/New_York 2024-11-03 03:00:00 EST = 08:00:00 UTC).
    expect(parseGoToDateTime("2024-11-03", "03:00:00", "America/New_York")).toBe(Date.UTC(2024, 10, 3, 8, 0, 0));
    // Positive-offset DST transition (Australia/Sydney 2024-10-06 01:00:00 AEST = 2024-10-05 15:00:00 UTC).
    expect(parseGoToDateTime("2024-10-06", "01:00:00", "Australia/Sydney")).toBe(Date.UTC(2024, 9, 5, 15, 0, 0));
    // Future date rejected cleanly.
    expect(resolveReplayDateTarget("2026-06-16", "09:30:00", "America/New_York", now)).toEqual({
      ok: false,
      error: "Choose a date and time in the past",
    });
    // Today with future time rejected cleanly.
    expect(resolveReplayDateTarget("2026-06-15", "11:00:00", "America/New_York", now)).toEqual({
      ok: false,
      error: "Choose a date and time in the past",
    });
    // chartBarZone matches ChartBinding.zone: daily+ uses exchangeZone even when display.timeZone differs.
    const dailyEntry = {
      exchangeZone: "Asia/Shanghai",
      chart: { document: { series: { timeframe: "1d" }, display: { timeZone: "America/New_York" } } },
    } as unknown as ChartEntry;
    const intradayEntry = {
      exchangeZone: "Asia/Shanghai",
      chart: { document: { series: { timeframe: "1h" }, display: { timeZone: "America/New_York" } } },
    } as unknown as ChartEntry;
    expect(chartBarZone(dailyEntry)).toBe("Asia/Shanghai");
    expect(chartBarZone(intradayEntry)).toBe("America/New_York");
  });
});

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const chartFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/chart/frontend`;

describe("Bar replay re-selection real Chromium DOM behavior", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const replayFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import { chartStyles } from "${chartFs}/styles.ts";
    import { ChartFeed } from "${chartFs}/feed.ts";
    import { DEFAULT_FAVORITES, newPanelUi, store, useStore, withLayoutDefaults } from "${chartFs}/store.ts";
    import { ReplayBar, ReplayPicker } from "${chartFs}/chart/Replay.tsx";
    import { DrawingToolGlyph } from "${chartFs}/chart/icons.tsx";
    import { ChartMenu } from "${chartFs}/panel/ChartMenu.tsx";
    import { Overlays } from "${chartFs}/panel/Overlays.tsx";
    import { TopBar } from "${chartFs}/panel/TopBar.tsx";

    const styleEl = document.createElement("style");
    styleEl.textContent = "html,body,#root{margin:0;padding:0;width:800px;height:520px;}" + chartStyles;
    document.head.appendChild(styleEl);

    const calls = [];
    window.__replayCalls = calls;
    window.__replayStore = store;
    window.__replayStartError = null;

    const ctx = {
      routes: {
        fetch: async (path, init) => {
          const body = init?.body ? JSON.parse(init.body) : null;
          calls.push({ path, body });
          if (path === "/replay/start" && window.__replayStartError) {
            return {
              ok: false,
              status: 400,
              json: async () => ({
                error: { code: "invalid_input", message: window.__replayStartError, execution: "not_started", effects: "none" },
              }),
            };
          }
          return { ok: true, json: async () => ({ warnings: [] }) };
        },
      },
      platform: { settings: { open: async () => undefined } },
      actions: { call: async () => ({}) },
    };

    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: true,
      time: [1_700_000_000_000, 1_700_000_060_000, 1_700_000_120_000, 1_700_000_180_000, 1_700_000_240_000],
      closeTime: [1_700_000_060_000, 1_700_000_120_000, 1_700_000_180_000, 1_700_000_240_000, 1_700_000_300_000],
      open: [100, 101, 102, 103, 104],
      high: [105, 106, 107, 108, 109],
      low: [99, 100, 101, 102, 103],
      close: [101, 102, 103, 104, 105],
      volume: [10, 10, 10, 10, 10],
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });

    const doc = {
      id: "c1",
      instrument: {
        identityVersion: 2,
        instrumentId: "okx:BTC/USDT",
        venueId: "okx",
        symbol: "BTC/USDT",
        displaySymbol: "BTC/USDT",
        marketType: "spot",
        assetClass: "crypto",
        calendarId: "24_7",
        adjustmentEligible: false,
      },
      series: {
        identityVersion: 1,
        seriesId: "s1",
        instrumentId: "okx:BTC/USDT",
        capability: "ohlcv",
        timeframe: "1m",
        priceBasis: "last",
        sessionScope: "regular",
        adjustment: "not_applicable",
        adjustmentAnchor: null,
        importId: null,
      },
      chartType: "candles",
      projection: {},
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [],
      comparisons: [],
      drawings: {},
      display: {},
      layers: [],
    };

    const layout = withLayoutDefaults({
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false, replay: true },
      favorites: { ...DEFAULT_FAVORITES },
    });

    store.setState({
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc },
          status: null,
          indicatorErrors: {},
          replay: { active: true, at: 1_700_000_240_000, end: false },
          error: null,
          feed,
          selectedDrawing: null,
          focus: null,
          exchangeZone: "UTC",
          atStart: false,
          autoScale: true,
          footprintDegraded: null,
          heatmapState: null,
          domBook: null,
        },
        c2: {
          chart: { chartId: "c2", revision: 1, drawingGroup: "g2", canUndo: false, canRedo: false, document: { ...doc, id: "c2" } },
          status: null,
          indicatorErrors: {},
          replay: { active: true, at: 1_700_000_240_000, end: false },
          error: null,
          feed: new ChartFeed(),
          selectedDrawing: null,
          focus: null,
          exchangeZone: "UTC",
          atStart: false,
          autoScale: true,
          footprintDegraded: null,
          heatmapState: null,
          domBook: null,
        },
      },
      layouts: { p1: layout },
      ui: { p1: newPanelUi(layout) },
      templates: {},
      capabilities: {},
    });

    // Left half of the 600px chart cell maps to visible replayed bars <= replay.at;
    // right half (x > 300) extrapolates future timestamps > replay.at.
    const fakeView = {
      timeAtClient: (clientX) => {
        const el = document.getElementById("cell-host");
        const rect = el.getBoundingClientRect();
        const x = clientX - rect.left;
        if (x <= 300) return 1_700_000_120_000;
        return 1_700_000_360_000;
      },
      timeAtX: (x) => (x <= 300 ? 1_700_000_120_000 : 1_700_000_360_000),
      resetView: () => undefined,
      setScale: () => undefined,
    };
    const binding = { view: fakeView };

    function Harness() {
      const picking = useStore(state => state.ui.p1?.replayPick === "c1");
      const [menuOpen, setMenuOpen] = useState(false);
      return React.createElement(
        TxRoot,
        null,
        React.createElement(
          TxTooltipProvider,
          null,
          React.createElement(
            TxToastProvider,
            null,
            React.createElement("div", { style: { display: "flex", flexDirection: "column", width: 640, height: 420 } },
              React.createElement(TopBar, { ctx, panelId: "p1", chartId: "c1", binding: () => binding }),
              React.createElement("button", { type: "button", "data-testid": "open-menu", onClick: () => setMenuOpen(true) }, "Open menu"),
              React.createElement(
                "div",
                { id: "cell-host", className: "chart-cell", style: { position: "relative", width: 600, height: 320 } },
                picking ? React.createElement(ReplayPicker, { ctx, panelId: "p1", chartId: "c1", binding: () => binding }) : null,
                React.createElement(ReplayBar, { ctx, panelId: "p1", chartId: "c1" }),
              ),
              React.createElement("div", { id: "icon-probe", style: { display: "flex", gap: 8 } },
                React.createElement("span", { "data-testid": "icon-long" }, React.createElement(DrawingToolGlyph, { type: "long_position" })),
                React.createElement("span", { "data-testid": "icon-short" }, React.createElement(DrawingToolGlyph, { type: "short_position" })),
              ),
              React.createElement(Overlays, { ctx, panelId: "p1" }),
              React.createElement(ChartMenu, {
                open: menuOpen,
                ctx,
                panelId: "p1",
                at: { chartId: "c1", x: 120, y: 120, price: 102 },
                onClose: () => setMenuOpen(false),
                view: () => fakeView,
              }),
            ),
          ),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-chart-replay-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "chart-replay-fixtures",
        configureServer(dev) {
          dev.middlewares.use("/__chart_replay__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, replayFixture));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 0, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("Expected TCP server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext();
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    try {
      rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      // Windows Vite/esbuild may briefly retain a handle inside the temp cache directory.
    }
  }, 60_000);

  it("re-selects bars in replay via ReplayBar & ChartMenu without calling /replay/stop, pauses playback, guards future whitespace, and cancels on Esc/right-click", async () => {
    const page = await context.newPage();
    const pageErrors: string[] = [];
    page.on("pageerror", err => pageErrors.push(`pageerror: ${String(err)}`));
    page.on("console", msg => {
      if (msg.type() === "error") pageErrors.push(`console.error: ${msg.text()}`);
    });
    await page.goto(`${origin}/__chart_replay__`);
    const toolbar = page.getByRole("toolbar", { name: "Replay" });
    await toolbar.waitFor({ timeout: 10_000 });
    expect(pageErrors).toEqual([]);

    const getCalls = () => page.evaluate(() => (window as unknown as { __replayCalls: { path: string; body: unknown }[] }).__replayCalls);
    const getReplayPick = () => page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayPick ?? null);

    const playBtn = toolbar.getByRole("button", { name: "Play", exact: true });
    const pauseBtn = toolbar.getByRole("button", { name: "Pause", exact: true });
    const selectBarBtn = toolbar.getByRole("button", { name: "Select bar", exact: true });

    // 1. Start auto-playback, then click ReplayBar "Select bar": pauses playback, enters pick mode, ZERO /replay/stop.
    await playBtn.click();
    await pauseBtn.waitFor({ timeout: 3_000 });
    await selectBarBtn.click();
    expect(await selectBarBtn.getAttribute("aria-pressed")).toBe("true");
    await playBtn.waitFor({ timeout: 3_000 }); // playback paused
    expect(await getReplayPick()).toBe("c1");
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toEqual([]);

    // 2. ReplayBar stays clickable above ReplayPicker (z-index 5 > 4): clicking "Select bar" toggles pick mode off.
    await selectBarBtn.click();
    expect(await selectBarBtn.getAttribute("aria-pressed")).toBe("false");
    expect(await getReplayPick()).toBeNull();
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toEqual([]);

    // 3. Start playback again, then open ChartMenu and click "Select replay bar": pauses ReplayBar, sets replayPick, ZERO /replay/stop.
    await playBtn.click();
    await pauseBtn.waitFor({ timeout: 3_000 });
    await page.getByTestId("open-menu").click();
    await page.getByRole("menuitem", { name: "Select replay bar", exact: true }).click();
    expect(await getReplayPick()).toBe("c1");
    await playBtn.waitFor({ timeout: 3_000 }); // paused via ReplayBar picking effect
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toEqual([]);

    // 4. ReplayPicker rejects hovering & clicking hidden future whitespace (x > 300 -> timestamp > replay.at).
    const picker = page.locator(".chart-replay-pick");
    await picker.waitFor({ timeout: 3_000 });
    const box = (await picker.boundingBox())!;
    await page.mouse.move(box.x + 450, box.y + 80);
    expect(await picker.locator(".chart-replay-line").count()).toBe(0);
    await page.mouse.click(box.x + 450, box.y + 80);
    expect(await getReplayPick()).toBe("c1"); // still picking
    expect((await getCalls()).filter(c => c.path === "/replay/start" || c.path === "/replay/stop")).toEqual([]);

    // 5. Pressing Escape cancels pick mode while staying in replay (ZERO /replay/stop).
    await page.keyboard.press("Escape");
    expect(await getReplayPick()).toBeNull();
    expect(await picker.count()).toBe(0);
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toEqual([]);

    // 6. Re-enter pick mode and right-click on ReplayPicker: cancels pick mode while staying in replay.
    await selectBarBtn.click();
    await picker.waitFor({ timeout: 3_000 });
    await page.mouse.click(box.x + 150, box.y + 80, { button: "right" });
    expect(await getReplayPick()).toBeNull();
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toEqual([]);

    // 7. Re-enter pick mode, hover & click visible bar <= replay.at (x <= 300): shows line, clears replayPick, calls /replay/start (ZERO /replay/stop).
    await selectBarBtn.click();
    await picker.waitFor({ timeout: 3_000 });
    await page.mouse.move(box.x + 150, box.y + 80);
    expect(await picker.locator(".chart-replay-line").count()).toBe(1);
    await page.mouse.click(box.x + 150, box.y + 80);
    expect(await getReplayPick()).toBeNull();
    const afterPick = await getCalls();
    expect(afterPick.filter(c => c.path === "/replay/stop")).toEqual([]);
    expect(afterPick.filter(c => c.path === "/replay/start")).toEqual([
      { path: "/replay/start", body: { chartId: "c1", at: 1_700_000_120_000, syncChartIds: ["c2"] } },
    ]);

    // 8. Re-enter pick mode, then click ReplayBar "Exit replay": clears replayPick and calls /replay/stop with synced peers.
    await selectBarBtn.click();
    expect(await getReplayPick()).toBe("c1");
    await toolbar.getByRole("button", { name: "Exit replay", exact: true }).click();
    expect(await getReplayPick()).toBeNull();
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toEqual([
      { path: "/replay/stop", body: { chartId: "c1", syncChartIds: ["c2"] } },
    ]);

    // 9. Re-enter pick mode, then click TopBar "Replay" button while replaying: clears replayPick and calls /replay/stop.
    await selectBarBtn.click();
    expect(await getReplayPick()).toBe("c1");
    await page.getByRole("toolbar", { name: "Chart", exact: true }).getByRole("button", { name: "Replay", exact: true }).click();
    expect(await getReplayPick()).toBeNull();
    expect((await getCalls()).filter(c => c.path === "/replay/stop")).toHaveLength(2);
    expect(pageErrors).toEqual([]);
    await page.close();
  }, 30_000);

  it("renders ReplayBar at bottom-center with unified icons, drag threshold >= 5px, per-chart normalized resize positioning, double-click reset, and ReplayDateDialog", async () => {
    const page = await context.newPage();
    const pageErrors: string[] = [];
    page.on("pageerror", err => pageErrors.push(`pageerror: ${String(err)}`));
    page.on("console", msg => {
      if (msg.type() === "error") pageErrors.push(`console.error: ${msg.text()}`);
    });
    await page.goto(`${origin}/__chart_replay__`);
    const toolbar = page.getByRole("toolbar", { name: "Replay" });
    await toolbar.waitFor({ timeout: 10_000 });

    // 1. Long Position & Short Position SVG icons are distinct.
    const longHtml = await page.getByTestId("icon-long").innerHTML();
    const shortHtml = await page.getByTestId("icon-short").innerHTML();
    expect(longHtml).not.toBe(shortHtml);
    expect(longHtml).toContain("fill-opacity");
    expect(shortHtml).toContain("fill-opacity");

    // 1b. All icon SVGs inside ReplayBar share the exact same unified visual box size.
    const iconSizes = await toolbar.locator("button svg").evaluateAll(els =>
      els.map(el => {
        const rect = el.getBoundingClientRect();
        return { w: Math.round(rect.width), h: Math.round(rect.height) };
      }),
    );
    expect(iconSizes.length).toBeGreaterThanOrEqual(5);
    for (const sz of iconSizes) {
      expect(sz).toEqual(iconSizes[0]);
    }

    // 2. Default ReplayBar placement is bottom-center with clean clearance (~36px) above the time axis.
    const cellBox = (await page.locator("#cell-host").boundingBox())!;
    const defaultBarBox = (await toolbar.boundingBox())!;
    const bottomClearance = (cellBox.y + cellBox.height) - (defaultBarBox.y + defaultBarBox.height);
    expect(bottomClearance).toBeGreaterThanOrEqual(30);
    expect(bottomClearance).toBeLessThanOrEqual(44);
    expect(Math.abs((defaultBarBox.x + defaultBarBox.width / 2) - (cellBox.x + cellBox.width / 2))).toBeLessThan(4);

    // 2b. Selecting an item from the portalled Replay speed TxMenu updates speed without triggering floating-bar drag.
    await toolbar.getByRole("button", { name: "Replay speed", exact: true }).click();
    const speedItem = page.getByRole("menuitemcheckbox", { name: "5 bars a second", exact: true });
    await speedItem.waitFor({ timeout: 3_000 });
    const speedItemBox = (await speedItem.boundingBox())!;
    await page.mouse.move(speedItemBox.x + speedItemBox.width / 2, speedItemBox.y + speedItemBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(speedItemBox.x + speedItemBox.width / 2 + 10, speedItemBox.y + speedItemBox.height / 2 + 10);
    await page.mouse.up();
    expect(await toolbar.getByRole("button", { name: "Replay speed", exact: true }).textContent()).toBe("5×");
    expect(await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayBarPosByChart?.c1 ?? null)).toBeNull();

    // 2c. Opening ReplayDateDialog via ChartMenu while playing pauses ReplayBar playback.
    await toolbar.getByRole("button", { name: "Play", exact: true }).click();
    await toolbar.getByRole("button", { name: "Pause", exact: true }).waitFor({ timeout: 3_000 });
    await page.getByTestId("open-menu").click();
    await page.getByRole("menuitem", { name: "Replay from date…", exact: true }).click();
    const menuDateDialog = page.getByRole("dialog", { name: "Replay from date" });
    await menuDateDialog.waitFor({ timeout: 3_000 });
    // Radix marks background content aria-hidden while the modal is open, so inspect the button attribute directly.
    await page.locator('.chart-replay-bar button[aria-label="Play"]').waitFor({ state: "attached", timeout: 3_000 });
    await page.keyboard.press("Escape");
    await menuDateDialog.waitFor({ state: "detached", timeout: 3_000 });
    await toolbar.getByRole("button", { name: "Play", exact: true }).waitFor({ timeout: 3_000 });

    // 3a. Micro-jitter (< 5px) on the grip handle does NOT enter drag mode or commit replayBarPosByChart.
    const handle = toolbar.locator(".chart-replay-handle");
    const handleBox0 = (await handle.boundingBox())!;
    await page.mouse.move(handleBox0.x + handleBox0.width / 2, handleBox0.y + handleBox0.height / 2);
    await page.mouse.down();
    await page.mouse.move(handleBox0.x + handleBox0.width / 2 + 3, handleBox0.y + handleBox0.height / 2 + 2);
    await page.mouse.up();
    expect(await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayBarPosByChart?.c1 ?? null)).toBeNull();

    // 3b. Drag ReplayBar by its grip handle to bottom-center shifted slightly up, verify per-chart normalized persistence,
    //     and verify narrowing #cell-host keeps it centered proportionally (NEVER pinning to top-right!).
    await page.mouse.move(handleBox0.x + handleBox0.width / 2, handleBox0.y + handleBox0.height / 2);
    await page.mouse.down();
    await page.mouse.move(handleBox0.x + handleBox0.width / 2, handleBox0.y + handleBox0.height / 2 - 40, { steps: 5 });
    await page.mouse.up();
    const savedPos = await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayBarPosByChart ?? {});
    expect(savedPos.c1).toBeDefined();
    expect(savedPos.c2).toBeUndefined();
    expect(savedPos.c1.rx).toBeGreaterThan(0.4);
    expect(savedPos.c1.rx).toBeLessThan(0.6);

    // Shrink #cell-host width from 600px to 380px -> ReplayBar stays centered instead of slamming into right edge!
    await page.evaluate(() => {
      const host = document.getElementById("cell-host")!;
      host.style.width = "380px";
    });
    await page.waitForTimeout(80);
    const narrowedCell = (await page.locator("#cell-host").boundingBox())!;
    const narrowedBar = (await toolbar.boundingBox())!;
    expect(narrowedBar.x).toBeGreaterThanOrEqual(narrowedCell.x - 1);
    expect(narrowedBar.x + narrowedBar.width).toBeLessThanOrEqual(narrowedCell.x + narrowedCell.width + 1);
    expect(Math.abs((narrowedBar.x + narrowedBar.width / 2) - (narrowedCell.x + narrowedCell.width / 2))).toBeLessThan(8);

    // Restore #cell-host width and double-click handle -> resets back to default bottom-center!
    await page.evaluate(() => {
      document.getElementById("cell-host")!.style.width = "600px";
    });
    await page.waitForTimeout(80);
    await handle.dblclick();
    expect(await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayBarPosByChart?.c1 ?? null)).toBeNull();
    const resetBarBox = (await toolbar.boundingBox())!;
    expect(Math.abs(resetBarBox.y - defaultBarBox.y)).toBeLessThan(2);

    // 3c. Drag far past bottom-right corner -> clamps strictly inside #cell-host.
    const resetHandleBox = (await handle.boundingBox())!;
    await page.mouse.move(resetHandleBox.x + resetHandleBox.width / 2, resetHandleBox.y + resetHandleBox.height / 2);
    await page.mouse.down();
    await page.mouse.move(cellBox.x + cellBox.width + 200, cellBox.y + cellBox.height + 200, { steps: 5 });
    await page.mouse.up();
    const clampedBarBox = (await toolbar.boundingBox())!;
    expect(clampedBarBox.x).toBeGreaterThanOrEqual(cellBox.x - 1);
    expect(clampedBarBox.y).toBeGreaterThanOrEqual(cellBox.y - 1);
    expect(clampedBarBox.x + clampedBarBox.width).toBeLessThanOrEqual(cellBox.x + cellBox.width + 1);
    expect(clampedBarBox.y + clampedBarBox.height).toBeLessThanOrEqual(cellBox.y + cellBox.height + 1);

    // 4. Switch to NOT replaying, click TopBar "Replay" -> ReplayBar renders in armed state with Play/Forward disabled,
    //    Select bar pressed, and Exit replay clears replayPick with ZERO /replay/stop request.
    await page.evaluate(() => {
      const s = (window as unknown as { __replayStore: typeof store }).__replayStore;
      const calls = (window as unknown as { __replayCalls: unknown[] }).__replayCalls;
      calls.length = 0;
      s.setState(state => ({
        charts: { ...state.charts, c1: { ...state.charts.c1, replay: null } },
        ui: { ...state.ui, p1: { ...state.ui.p1, replayPick: null, replayBarPosByChart: {} } },
      }));
    });
    expect(await toolbar.count()).toBe(0);
    await page.getByRole("toolbar", { name: "Chart", exact: true }).getByRole("button", { name: "Replay", exact: true }).click();
    await toolbar.waitFor({ timeout: 3_000 });
    expect(await toolbar.getByRole("button", { name: "Select bar", exact: true }).getAttribute("aria-pressed")).toBe("true");
    expect(await toolbar.getByRole("button", { name: "Play", exact: true }).isDisabled()).toBe(true);
    expect(await toolbar.getByRole("button", { name: "Forward", exact: true }).isDisabled()).toBe(true);
    await toolbar.getByRole("button", { name: "Exit replay", exact: true }).click();
    expect(await toolbar.count()).toBe(0);
    const armedCalls = await page.evaluate(() => (window as unknown as { __replayCalls: { path: string }[] }).__replayCalls);
    expect(armedCalls.filter(c => c.path === "/replay/stop")).toEqual([]);

    // 5. Re-arm via TopBar "Replay", click "Select date…" on ReplayBar -> opens ReplayDateDialog.
    await page.getByRole("toolbar", { name: "Chart", exact: true }).getByRole("button", { name: "Replay", exact: true }).click();
    await toolbar.waitFor({ timeout: 3_000 });
    await toolbar.getByRole("button", { name: "Select date…", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Replay from date" });
    await dialog.waitFor({ timeout: 3_000 });

    // 5-esc. Pressing Escape closes ONLY ReplayDateDialog and preserves armed replayPick / ReplayBar.
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "detached", timeout: 3_000 });
    expect(await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayPick ?? null)).toBe("c1");
    expect(await toolbar.isVisible()).toBe(true);
    // Re-open dialog for validation & submission checks.
    await toolbar.getByRole("button", { name: "Select date…", exact: true }).click();
    await dialog.waitFor({ timeout: 3_000 });

    const dateInput = dialog.locator('input[type="date"]');
    const timeInput = dialog.locator('input[type="time"]');
    const startBtn = dialog.getByRole("button", { name: "Start replay", exact: true });

    // 5a. Future date is rejected inline without calling /replay/start.
    await dateInput.fill("2099-01-01");
    await timeInput.fill("12:00:00");
    await startBtn.click();
    await dialog.getByRole("alert").waitFor({ timeout: 3_000 });
    expect(await dialog.getByRole("alert").textContent()).toContain("Choose a date and time in the past");
    expect(await page.evaluate(() => (window as unknown as { __replayCalls: unknown[] }).__replayCalls.length)).toBe(0);

    // 5b. Backend earliest-date rejection stays inside the dialog (dialog remains open AND armed replayPick stays intact!).
    await page.evaluate(() => {
      (window as unknown as { __replayStartError: string | null }).__replayStartError = "Earliest available data for this chart starts on 2020-01-01";
    });
    await dateInput.fill("2018-01-01");
    await timeInput.fill("00:00:00");
    await startBtn.click();
    await dialog.getByRole("alert").waitFor({ timeout: 3_000 });
    expect(await dialog.getByRole("alert").textContent()).toContain("Earliest available data for this chart starts on 2020-01-01");
    expect(await dialog.isVisible()).toBe(true);
    expect(await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayPick ?? null)).toBe("c1");

    // 5c. Adjusting to a valid past date and pressing Enter clears replayPick, submits /replay/start, and closes dialog.
    await page.evaluate(() => {
      (window as unknown as { __replayStartError: string | null }).__replayStartError = null;
      (window as unknown as { __replayCalls: unknown[] }).__replayCalls.length = 0;
    });
    await dateInput.fill("2024-06-15");
    await timeInput.fill("09:30:00");
    await timeInput.press("Enter");
    await dialog.waitFor({ state: "detached", timeout: 3_000 });
    const startCalls = await page.evaluate(() => (window as unknown as { __replayCalls: { path: string; body: unknown }[] }).__replayCalls);
    expect(startCalls).toEqual([{
      path: "/replay/start",
      body: { chartId: "c1", at: Date.UTC(2024, 5, 15, 9, 30, 0), syncChartIds: ["c2"] },
    }]);
    const finalPick = await page.evaluate(() => (window as unknown as { __replayStore: typeof store }).__replayStore.getState().ui.p1?.replayPick ?? null);
    expect(finalPick).toBeNull();
    expect(pageErrors).toEqual([]);
    await page.close();
  }, 30_000);
});
