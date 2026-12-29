import { afterEach, describe, expect, it, vi } from "vitest";
import { keepsCenterOnTimeframe, visibleCenterTime } from "./timeframeCenter";
import { createPendingFeedBatch, flushFeedBatch, type FeedFlushHost } from "./bindingStream";
import { ChartFeed } from "../feed";
import { store, type ChartEntry } from "../store";
import type { ChartDocument } from "../wire";

function doc(overrides: { instrumentId?: string; timeframe?: string; seriesId?: string; keepCenter?: boolean } = {}): ChartDocument {
  const instrumentId = overrides.instrumentId ?? "binance:BTCUSDT";
  const timeframe = overrides.timeframe ?? "1d";
  const seriesId = overrides.seriesId ?? `${instrumentId}:${timeframe}`;
  return {
    id: "c1",
    instrument: { instrumentId, displaySymbol: "BTCUSDT", venueId: "binance", calendarId: "24_7" },
    series: { seriesId, instrumentId, timeframe },
    chartType: "candles",
    projection: {},
    panes: [{ id: "price", height: 3, collapsed: false }],
    indicators: [],
    drawings: {},
    comparisons: [],
    display: overrides.keepCenter === undefined ? {} : { keepCenterOnTimeframe: overrides.keepCenter },
    layers: [],
  } as unknown as ChartDocument;
}

afterEach(() => {
  store.setState({ charts: {} });
});

describe("timeframeCenter and flushFeedBatch ordering", () => {
  it("enables centering only on same-instrument timeframe changes when keepCenterOnTimeframe is true", () => {
    const d1d = doc({ timeframe: "1d", keepCenter: true });
    expect(keepsCenterOnTimeframe(d1d, { instrumentId: "binance:BTCUSDT", timeframe: "1h" })).toBe(true);
    expect(keepsCenterOnTimeframe(d1d, { instrumentId: "binance:BTCUSDT", timeframe: "1d" })).toBe(false);
    expect(keepsCenterOnTimeframe(d1d, { instrumentId: "binance:ETHUSDT", timeframe: "1h" })).toBe(false);
    expect(keepsCenterOnTimeframe(d1d, { instrumentId: "binance:BTCUSDT", timeframe: "" })).toBe(false);
    expect(keepsCenterOnTimeframe(doc({ timeframe: "1d", keepCenter: false }), { instrumentId: "binance:BTCUSDT", timeframe: "1h" })).toBe(false);
  });

  it("reads the midpoint time of the visible logical range rounded to integer ms", () => {
    const view = {
      visibleRange: () => ({ from: 10, to: 30 }),
      timeMap: { toTime: (logical: number) => logical * 1_000 + 0.4 },
    };
    expect(visibleCenterTime(view)).toBe(20_000);
  });

  it("calls build() BEFORE overwriting barsTimeframe/keepCenterAt when scaleStale() triggers (1h -> 1d)", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [10_000, 20_000], closeTime: [11_000, 21_000],
      open: [100, 101], high: [105, 106], low: [99, 100], close: [102, 104], volume: [10, 20],
      hasMoreBefore: false, limitReached: false, windowRows: 2,
    });
    store.setState({
      charts: {
        c1: {
          chart: null, feed, status: null, indicatorErrors: {}, replay: null, error: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const seenAtBuild: { barsTimeframe: string; keepCenterAt: number | null; resetAfterBuild?: boolean }[] = [];
    let keepCenterAt: number | null = 15_000;
    const host: FeedFlushHost = {
      chartId: "c1",
      view: {} as never,
      document: doc({ timeframe: "1d", keepCenter: true }),
      futureFor: "binance:BTCUSDT:1d",
      barsSeries: "binance:BTCUSDT:1h",
      barsTimeframe: "1h",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: false,
      get keepCenterAt() { return keepCenterAt; },
      clearKeepCenter() { keepCenterAt = null; },
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(),
      scaleStale: () => true,
      build(resetAfterBuild) {
        seenAtBuild.push({ barsTimeframe: host.barsTimeframe, keepCenterAt: host.keepCenterAt, resetAfterBuild });
      },
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };

    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, null);

    expect(seenAtBuild).toEqual([{ barsTimeframe: "1h", keepCenterAt: 15_000, resetAfterBuild: true }]);
    expect(host.barsTimeframe).toBe("1d");
    expect(host.keepCenterAt).toBeNull();
  });

  it("calls view.centerOn(center, false) programmatically so multi-pane sync is never yanked", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [10_000, 20_000], closeTime: [11_000, 21_000],
      open: [100, 101], high: [105, 106], low: [99, 100], close: [102, 104], volume: [10, 20],
      hasMoreBefore: false, limitReached: false, windowRows: 2,
    });
    store.setState({
      charts: {
        c1: {
          chart: null, feed, status: null, indicatorErrors: {}, replay: null, error: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const setBars = vi.fn();
    const setScale = vi.fn();
    const centerOn = vi.fn(() => true);
    const resetView = vi.fn();
    let keepCenterAt: number | null = 15_000;
    const host: FeedFlushHost = {
      chartId: "c1",
      view: { setFormat: vi.fn(), setBars, setScale, centerOn, resetView } as never,
      document: doc({ timeframe: "1h", keepCenter: true }),
      futureFor: "binance:BTCUSDT:1h",
      barsSeries: "binance:BTCUSDT:15m",
      barsTimeframe: "15m",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: false,
      get keepCenterAt() { return keepCenterAt; },
      clearKeepCenter() { keepCenterAt = null; },
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };

    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, null);

    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, { centerAt: 15_000, interactive: false });
    expect(setScale).toHaveBeenCalledWith({ auto: true });
    expect(centerOn).not.toHaveBeenCalled();
    expect(resetView).not.toHaveBeenCalled();
  });

  it("does not double-call setBars when documentChanged already rebuilt the view on the same frame", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [10_000, 20_000], closeTime: [11_000, 21_000],
      open: [100, 101], high: [105, 106], low: [99, 100], close: [102, 104], volume: [10, 20],
      hasMoreBefore: false, limitReached: false, windowRows: 2,
    });
    store.setState({
      charts: {
        c1: {
          chart: null, feed, status: null, indicatorErrors: {}, replay: null, error: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const oldView = { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() };
    const rebuiltView = { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() };
    let currentView = oldView;
    const onBarsReplaced = vi.fn();
    const host: FeedFlushHost = {
      chartId: "c1",
      get view() { return currentView as never; },
      document: doc({ timeframe: "1d", keepCenter: true }),
      futureFor: "binance:BTCUSDT:1d",
      barsSeries: "binance:BTCUSDT:1h",
      barsTimeframe: "1h",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: true,
      keepCenterAt: 15_000,
      clearKeepCenter: vi.fn(),
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(() => { currentView = rebuiltView; }),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced,
    };

    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, { chartId: "c1", revision: 2, drawingGroup: "g", canUndo: false, canRedo: false, document: doc({ timeframe: "1d", keepCenter: true }) });

    expect(rebuiltView.setBars).not.toHaveBeenCalled();
    expect(rebuiltView.resetView).not.toHaveBeenCalled();
    expect(host.backfilling).toBe(false);
    expect(onBarsReplaced).toHaveBeenCalledTimes(1);
  });

  it("defers keepCenter across a partial filling page and backfills when target precedes initial window", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [90_000, 100_000], closeTime: [95_000, 105_000],
      open: [100, 101], high: [105, 106], low: [99, 100], close: [102, 104], volume: [10, 20],
      hasMoreBefore: true, limitReached: false, partial: true, windowRows: 2,
    });
    store.setState({
      charts: {
        c1: {
          chart: null, feed, status: null, indicatorErrors: {}, replay: null, error: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const setBars = vi.fn();
    const setScale = vi.fn();
    const centerOn = vi.fn(() => true);
    const resetView = vi.fn();
    const fetchOlder = vi.fn();
    let keepCenterAt: number | null = 15_000;
    const host: FeedFlushHost = {
      chartId: "c1",
      view: { setFormat: vi.fn(), setBars, setScale, centerOn, resetView } as never,
      document: doc({ timeframe: "15m", keepCenter: true }),
      futureFor: "binance:BTCUSDT:15m",
      barsSeries: "binance:BTCUSDT:1h",
      barsTimeframe: "1h",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: false,
      get keepCenterAt() { return keepCenterAt; },
      setKeepCenter: (value: number | null) => { keepCenterAt = value; },
      clearKeepCenter: () => { keepCenterAt = null; },
      fetchOlder,
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };

    // Frame 1: temporary 2-bar filling page does not consume keepCenterAt or advance barsTimeframe.
    const partialBatch = createPendingFeedBatch();
    partialBatch.replace = true;
    flushFeedBatch(host, partialBatch, null);
    expect(setBars).toHaveBeenLastCalledWith(feed.bars, feed.boxSize, undefined);
    expect(fetchOlder).not.toHaveBeenCalled();
    expect(keepCenterAt).toBe(15_000);
    expect(host.barsTimeframe).toBe("1h");

    // Frame 2: full initial window arrives (50_000..100_000), newer than 15_000 -> triggers backfill to 15_000.
    feed.takeBars({
      type: "bars", op: "replace",
      time: [50_000, 75_000, 100_000], closeTime: [55_000, 80_000, 105_000],
      open: [100, 101, 102], high: [105, 106, 107], low: [99, 100, 101], close: [102, 104, 105], volume: [10, 20, 30],
      hasMoreBefore: true, limitReached: false, windowRows: 3,
    });
    const fullBatch = createPendingFeedBatch();
    fullBatch.replace = true;
    flushFeedBatch(host, fullBatch, null);
    expect(fetchOlder).toHaveBeenCalledWith({ to: 15_000 });
    expect(setBars).toHaveBeenLastCalledWith(feed.bars, feed.boxSize, undefined);
    expect(keepCenterAt).toBe(15_000);
    expect(host.barsTimeframe).toBe("15m");

    // Frame 3: backfilled window reaches 10_000..100_000 -> passes centerAt into setBars once and clears keepCenterAt.
    feed.takeBars({
      type: "bars", op: "replace",
      time: [10_000, 15_000, 50_000, 100_000], closeTime: [15_000, 20_000, 55_000, 105_000],
      open: [98, 99, 100, 102], high: [100, 101, 105, 107], low: [97, 98, 99, 101], close: [99, 100, 102, 105], volume: [5, 8, 10, 30],
      hasMoreBefore: true, limitReached: false, windowRows: 4,
    });
    const backfilledBatch = createPendingFeedBatch();
    backfilledBatch.replace = true;
    flushFeedBatch(host, backfilledBatch, null);
    expect(setBars).toHaveBeenLastCalledWith(feed.bars, feed.boxSize, { centerAt: 15_000, interactive: false });
    expect(setScale).toHaveBeenCalledWith({ auto: true });
    expect(centerOn).not.toHaveBeenCalled();
    expect(keepCenterAt).toBeNull();
  });

  it("immediately triggers jump_to backfill on 0-bar initial 1s replace instead of stalling for a live bar", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [], closeTime: [],
      open: [], high: [], low: [], close: [], volume: [],
      hasMoreBefore: true, limitReached: false, windowRows: 0,
    });
    store.setState({
      charts: {
        c1: {
          chart: null, feed, status: null, indicatorErrors: {}, replay: null, error: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const fetchOlder = vi.fn();
    const resetView = vi.fn();
    let keepCenterAt: number | null = 1_700_000_000_000;
    const host: FeedFlushHost = {
      chartId: "c1",
      view: { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView } as never,
      document: doc({ timeframe: "1s", keepCenter: true }),
      futureFor: "binance:BTCUSDT:1s",
      barsSeries: "binance:BTCUSDT:1d",
      barsTimeframe: "1d",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: false,
      get keepCenterAt() { return keepCenterAt; },
      setKeepCenter: (value: number | null) => { keepCenterAt = value; },
      clearKeepCenter: () => { keepCenterAt = null; },
      fetchOlder,
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };

    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, null);

    expect(fetchOlder).toHaveBeenCalledWith({ to: 1_700_000_000_000 });
    expect(keepCenterAt).toBe(1_700_000_000_000);
    expect(host.barsTimeframe).toBe("1s");
    expect(resetView).not.toHaveBeenCalled();
  });

  it("preserves backfilling=true when documentChanged rebuilds on an empty 1s feed and initiates keepCenter jump_to", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [], closeTime: [],
      open: [], high: [], low: [], close: [], volume: [],
      hasMoreBefore: true, limitReached: false, windowRows: 0,
    });
    store.setState({
      charts: {
        c1: {
          chart: null, feed, status: null, indicatorErrors: {}, replay: null, error: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    });

    const oldView = { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() };
    const rebuiltView = { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() };
    let currentView = oldView;
    const host: FeedFlushHost = {
      chartId: "c1",
      get view() { return currentView as never; },
      document: doc({ timeframe: "1s", keepCenter: true }),
      futureFor: "binance:BTCUSDT:1s",
      barsSeries: "binance:BTCUSDT:1d",
      barsTimeframe: "1d",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: false,
      keepCenterAt: 1_700_000_000_000,
      clearKeepCenter: vi.fn(),
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(() => {
        currentView = rebuiltView;
        host.backfilling = true; // simulates build() starting jump_to backfill on empty feed
      }),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };

    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, { chartId: "c1", revision: 2, drawingGroup: "g", canUndo: false, canRedo: false, document: doc({ timeframe: "1s", keepCenter: true }) });

    expect(host.backfilling).toBe(true);
  });
});
