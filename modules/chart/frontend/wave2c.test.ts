import { afterEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartFeed } from "./feed";
import {
  effectiveCutoff,
  replaySyncPeersOf,
  store,
  timeZoneSyncPeersOf,
  withLayoutDefaults,
  type ChartEntry,
  type Layout,
} from "./store";
import { FootprintPrimitive } from "./engine/footprintPrimitive";
import { aggregateFootprintBar, type FootprintBarData } from "./engine/footprintAggregation";
import { drawFootprintScene } from "./engine/footprintRenderer";
import { bucketEventsToBars, type ChartEventItem } from "./engine/eventMarksPrimitive";
import { computeEventQueryWindow } from "./chart/bindingOverlays";
import { alignedMarkers, alignedPoints } from "./engine/researchLayer";
import { BindingSeriesManager } from "./chart/bindingStream";
import { ChartNavigationController } from "./engine/chartViewNavigation";
import { createLayoutSyncDispatcher, type SyncableBinding } from "./chart/layoutSync";
import { orderBookSeries } from "./chart/heatmapController";
import { OrderFlowController } from "./chart/orderFlowController";
import { formatDeleteWatchlistConfirm } from "./rail/watchlistHelpers";
import { fileOf } from "./bottom/EditorTab";
import { chartColors } from "./engine/theme";
import { closeChart, openChart } from "./store";
import { FootprintController } from "./chart/footprintController";
import zhCn from "../locales/zh-CN.json";
import type { ChartDocument, ChartState } from "./wire";

function makeDoc(overrides: Partial<ChartDocument> = {}): ChartDocument {
  return {
    id: "c1",
    instrument: {
      instrumentId: "us:AAPL",
      identityVersion: 2,
      venueId: "US",
      symbol: "AAPL",
      displaySymbol: "AAPL",
      marketType: "spot",
      assetClass: "equity",
      contractOrientation: "none",
      calendarId: "XNYS",
      adjustmentEligible: true,
    },
    series: {
      identityVersion: 1,
      seriesId: "us:AAPL:5m",
      instrumentId: "us:AAPL",
      capability: "ohlcv",
      timeframe: "5m",
      priceBasis: "last",
      sessionScope: "regular",
      adjustment: "split",
      adjustmentAnchor: null,
      importId: null,
    },
    chartType: "candles",
    projection: { source: "close", boxSize: null, reversalBoxes: 3, lineCount: 3, rangeTicks: null },
    panes: [{ id: "price", height: 3, collapsed: false }],
    indicators: [],
    drawings: {},
    comparisons: [],
    display: {},
    layers: [],
    ...overrides,
  };
}

function seedEntry(chartId: string, times: number[], opts: { replay?: { active: boolean; at: number | null; end: boolean } | null; doc?: ChartDocument } = {}) {
  const feed = new ChartFeed();
  feed.takeBars({
    type: "bars",
    op: "replace",
    replay: Boolean(opts.replay?.active),
    time: times,
    closeTime: times.map(t => t + 60_000),
    open: times.map(() => 100),
    high: times.map(() => 105),
    low: times.map(() => 95),
    close: times.map(() => 102),
    volume: times.map(() => 10),
    hasMoreBefore: false,
    limitReached: false,
    partial: false,
    windowRows: times.length,
  });
  const doc = opts.doc ?? makeDoc({ id: chartId });
  const chart: ChartState = {
    chartId,
    revision: 1,
    document: doc,
    drawingGroup: "g",
    canUndo: false,
    canRedo: false,
  };
  store.setState(state => ({
    charts: {
      ...state.charts,
      [chartId]: {
        chart,
        status: null,
        indicatorErrors: {},
        replay: opts.replay ?? null,
        error: null,
        feed,
        selectedDrawing: null,
        focus: null,
        exchangeZone: "UTC",
        atStart: false,
        autoScale: true,
        footprintDegraded: null,
        footprintLoading: false,
        dataLoading: null,
        heatmapState: null,
        domBook: null,
      } as ChartEntry,
    },
  }));
}

afterEach(() => {
  store.setState({ charts: {}, layouts: {}, alerts: {}, capabilities: {} });
});

describe("Wave 2 Block 2C regressions", () => {
  it("translates OI as 未平仓合约量 in zh-CN locale", () => {
    expect((zhCn as Record<string, string>)["OI"]).toBe("未平仓合约量");
  });

  it("computes unified effectiveCutoff and layout sync peer lists for replay and timeZone", () => {
    const t0 = 1_700_000_000_000;
    seedEntry("c1", [t0, t0 + 60_000], { replay: null });
    expect(effectiveCutoff(store.getState().charts.c1)).toBeNull();

    seedEntry("c1", [t0, t0 + 60_000], { replay: { active: true, at: t0 + 60_000, end: false } });
    // Last bar [t0+60_000, t0+120_000) -> inclusive end = t0 + 119_999.
    expect(effectiveCutoff(store.getState().charts.c1)).toBe(t0 + 119_999);

    const layout: Layout = withLayoutDefaults({
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false, replay: true, timeZone: true },
      favorites: { timeframes: ["5m"], chartTypes: ["candles"], indicators: [], drawingTools: [] },
    });
    store.setState({ layouts: { p1: layout } });
    expect(replaySyncPeersOf("c1")).toEqual(["c2"]);
    expect(timeZoneSyncPeersOf("c1")).toEqual(["c2"]);
  });

  it("orderBookSeries uses the chart's real sessionScope instead of hardcoding continuous", async () => {
    const regular = await orderBookSeries("us:AAPL", "regular");
    const continuous = await orderBookSeries("us:AAPL", "continuous");
    expect(regular.sessionScope).toBe("regular");
    expect(continuous.sessionScope).toBe("continuous");
    expect(regular.seriesId).not.toBe(continuous.seriesId);
  });

  it("FootprintPrimitive lets real exchange trades replace inferred live bars and supports truncateAfter", () => {
    const fp = new FootprintPrimitive(chartColors());
    fp.configure({ enabled: true, settings: { mode: "trades" } });
    const inferredBar: FootprintBarData = {
      time: 1000,
      open: 10, high: 12, low: 9, close: 11,
      volume: 500, buyVolume: 300, sellVolume: 200, delta: 100,
      poc: 10, sideKind: "inferred",
      buyImbalanceRuns: [], sellImbalanceRuns: [],
      levels: [{ price: 10, buyVolume: 300, sellVolume: 200, totalVolume: 500, delta: 100, buyImbalance: false, sellImbalance: false }],
    };
    const realBar: FootprintBarData = {
      ...inferredBar,
      volume: 200, buyVolume: 120, sellVolume: 80, delta: 40, sideKind: "exchange",
      levels: [{ price: 10, buyVolume: 120, sellVolume: 80, totalVolume: 200, delta: 40, buyImbalance: false, sellImbalance: false }],
    };
    const futureBar: FootprintBarData = { ...realBar, time: 2000 };

    fp.upsertBar(inferredBar, 1);
    fp.upsertBar(futureBar, 1);
    // Incoming real exchange trades bar has smaller volume than inferred bar, yet MUST replace it!
    fp.mergeData([realBar], 1);
    expect(fp.getBar(1000)?.sideKind).toBe("exchange");
    expect(fp.getBar(1000)?.volume).toBe(200);

    // Replay truncation drops bars strictly after cutoff.
    fp.truncateAfter(1000);
    expect(fp.getBar(1000)).toBeDefined();
    expect(fp.getBar(2000)).toBeUndefined();
  });

  it("footprint bucketing aligns with floor(price/step + 1e-9) and Volume Profile does not paint neutral volume green", () => {
    const bar: FootprintBarData = {
      time: 1000,
      open: 100, high: 101, low: 100, close: 100.5,
      volume: 100, buyVolume: 0, sellVolume: 0, delta: 0,
      poc: 100, sideKind: "exchange",
      buyImbalanceRuns: [], sellImbalanceRuns: [],
      levels: [
        { price: 100.2, buyVolume: 0, sellVolume: 0, totalVolume: 50, delta: 0, buyImbalance: false, sellImbalance: false },
        { price: 100.8, buyVolume: 0, sellVolume: 0, totalVolume: 50, delta: 0, buyImbalance: false, sellImbalance: false },
      ],
    };
    const agg = aggregateFootprintBar(bar, 1.0, 0.1);
    expect(agg.levels).toHaveLength(1);
    expect(agg.levels[0].price).toBe(100);

    // Render profile row with pure neutral volume (buy=0, sell=0, total=100) and verify colors.up is NOT used!
    const fillStyles: string[] = [];
    const fakeCtx = {
      save: vi.fn(),
      restore: vi.fn(),
      beginPath: vi.fn(),
      rect: vi.fn(),
      clip: vi.fn(),
      moveTo: vi.fn(),
      lineTo: vi.fn(),
      stroke: vi.fn(),
      strokeRect: vi.fn(),
      fillText: vi.fn(),
      set fillStyle(val: string) { fillStyles.push(val); },
      get fillStyle() { return fillStyles[fillStyles.length - 1] ?? ""; },
      fillRect: vi.fn(),
      strokeStyle: "",
      lineWidth: 1,
      font: "",
      textAlign: "left",
      textBaseline: "middle",
    };
    const colors = chartColors();
    drawFootprintScene(
      { useMediaCoordinateSpace: (fn: (arg: { context: unknown; mediaSize: { width: number; height: number } }) => void) => fn({ context: fakeCtx, mediaSize: { width: 400, height: 300 } }) } as never,
      {
        skeletonOhlcBars: [],
        visibleTradeBars: [{ bar, x: 100, ohlc: bar }],
        spacing: 60,
        layout: { candleW: 0, clusterW: 40, halfW: 20, showBidAskNumbers: false, showDeltaNumbers: false, showSummaryFooter: false, imbalanceBarW: 2 },
        settings: { mode: "auto", cluster: "profile", step: 1, poc: false, stacked: false, imbalanceRatio: 3, minImbalanceRun: 3, showCandle: false },
        colors,
        baseStep: 1,
        effectiveStep: 1,
        barSteps: new Map([[1000, 1]]),
        priceToY: (p: number) => 200 - (p - 100) * 40,
        getAggregated: () => ({
          step: 1,
          levels: [{ price: 100, buyVolume: 0, sellVolume: 0, totalVolume: 100, delta: 0, buyImbalance: false, sellImbalance: false }],
          poc: null,
          vah: 100,
          val: 100,
          buyImbalanceRuns: [],
          sellImbalanceRuns: [],
        }),
      },
    );
    // Neutral bar must NOT use colors.up (green) fill!
    expect(fillStyles.some(style => style.toLowerCase().includes("38, 166, 154") || style.toLowerCase().includes(colors.up.toLowerCase()))).toBe(false);
  });

  it("OrderFlowController passes mode to market.footprint_session and disables live streams during replay", () => {
    const subscribed: { stream: string; params: Record<string, unknown> }[] = [];
    const doc = makeDoc({
      instrument: {
        instrumentId: "binance:BTCUSDT",
        identityVersion: 1,
        venueId: "binance",
        symbol: "BTC/USDT",
        displaySymbol: "BTCUSDT",
        marketType: "spot",
        assetClass: "crypto",
        contractOrientation: "none",
        calendarId: "24_7",
        adjustmentEligible: false,
      },
      series: {
        identityVersion: 1,
        seriesId: "binance:BTCUSDT:4h",
        instrumentId: "binance:BTCUSDT",
        capability: "ohlcv",
        timeframe: "4h",
        priceBasis: "last",
        sessionScope: "continuous",
        adjustment: "raw",
        adjustmentAnchor: null,
        importId: null,
      },
      chartType: "footprint",
      display: { footprint: { mode: "trades" } },
    });
    seedEntry("c1", [1_700_000_000_000], { doc });
    store.setState({
      capabilities: {
        "binance:BTCUSDT": { trades: true, orderBook: true, liveOrderBook: true, loaded: true },
      },
    });
    const fakeCtx = {
      streams: {
        subscribe: vi.fn((stream: string, params: Record<string, unknown>) => {
          subscribed.push({ stream, params });
          return Promise.resolve({ close: vi.fn() });
        }),
      },
      actions: {
        call: vi.fn(() => Promise.resolve({ bars: [], priceStep: 1, nextCursor: null })),
      },
    } as unknown as ModuleContext;
    const fakeView = {
      chart: { timeScale: () => ({ getVisibleRange: () => null, getVisibleLogicalRange: () => null, timeToCoordinate: () => 0 }) },
      timeMap: { toLogical: () => 0 },
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn(),
      ensureMinBarSpacing: vi.fn(),
      viewportWidth: () => 800,
    };

    const ctrl = new OrderFlowController(fakeCtx, "c1", fakeView as never, doc, false);
    // Live 4h in trades mode MUST subscribe to market.footprint_session AND forward mode="trades".
    const fpSub = subscribed.find(s => s.stream === "market.footprint_session");
    expect(fpSub).toBeDefined();
    expect(fpSub?.params.mode).toBe("trades");
    expect(ctrl.state()).toEqual({ mode: "trades", sessionScope: "continuous", effectiveCutoff: null });

    // Entering replay closes live stream and exposes effectiveCutoff.
    subscribed.length = 0;
    store.setState(state => ({
      charts: {
        ...state.charts,
        c1: { ...state.charts.c1, replay: { active: true, at: 1_700_000_000_000, end: false } },
      },
    }));
    expect(ctrl.state().effectiveCutoff).toBe(1_700_000_059_999);
    expect(subscribed.filter(s => s.stream === "market.footprint_session")).toHaveLength(0);
    ctrl.dispose();
  });

  it("truncates event marks, research layers, and future drawings at replay effectiveCutoff", () => {
    const t0 = Date.parse("2026-06-01T00:00:00Z");
    const t1 = t0 + 86_400_000;
    const t2 = t0 + 2 * 86_400_000;
    const cutoff = t1 - 1;

    // 1. Event query window & bucketing never leak future events during replay.
    const win = computeEventQueryWindow({ time: [t0], closeTime: [t1] }, "1d", t2, cutoff);
    expect(win.end).toBe("2026-06-01");
    const events: ChartEventItem[] = [
      { id: "e1", kind: "earnings", time: new Date(t0 + 3600_000).toISOString(), instrumentId: "us:AAPL", importance: 3, title: "Past" } as ChartEventItem,
      { id: "e2", kind: "earnings", time: new Date(t1 + 3600_000).toISOString(), instrumentId: "us:AAPL", importance: 3, title: "Future" } as ChartEventItem,
    ];
    const bucketed = bucketEventsToBars(
      events,
      [t0],
      [t1],
      { enabled: true, earnings: true },
      { instrumentId: "us:AAPL", timeframe: "1d", future: { kind: "continuous", step: 86_400_000 }, cutoffMs: cutoff },
    );
    expect(bucketed.standing).toHaveLength(1);
    expect(bucketed.standing[0].events[0].id).toBe("e1");

    // 2. Research layer points & markers truncate strictly at cutoff.
    const pts = alignedPoints(
      [t0, t1, t2],
      [
        { time: new Date(t0 + 1000).toISOString(), value: 10 },
        { time: new Date(t1 + 1000).toISOString(), value: 99 },
      ],
      t0,
      t2,
      [t1, t2, t2 + 86_400_000],
      cutoff,
    );
    expect(pts).toHaveLength(1);
    const marks = alignedMarkers(
      [t0, t1, t2],
      [
        { time: new Date(t0 + 1000).toISOString(), side: "buy", price: 100, quantity: 1 },
        { time: new Date(t1 + 1000).toISOString(), side: "sell", price: 200, quantity: 1 },
      ],
      t0,
      t2,
      [t1, t2, t2 + 86_400_000],
      cutoff,
    );
    expect(marks).toHaveLength(1);

    // 3. Drawings whose anchors are all strictly after cutoff are hidden during replay when replayHideFutureDrawings is on,
    //    shown when toggled off, and session-created/edited drawings are allowed while replay remains active.
    const doc = makeDoc({
      id: "c1",
      drawings: {
        g: [
          { id: "d-past", tool: "trendline", paneId: "price", points: [{ time: t0, price: 100 }, { time: t0 + 1000, price: 101 }], style: {}, visible: true, locked: false } as never,
          { id: "d-future", tool: "trendline", paneId: "price", points: [{ time: t1 + 1000, price: 100 }, { time: t2, price: 105 }], style: {}, visible: true, locked: false } as never,
          { id: "d-session", tool: "rect", paneId: "price", points: [{ time: t1 + 2000, price: 100 }, { time: t2, price: 108 }], style: {}, visible: true, locked: false } as never,
        ],
      },
    });
    seedEntry("c1", [t0], { replay: { active: true, at: t0, end: false }, doc });
    store.setState(state => ({
      charts: { ...state.charts, c1: { ...state.charts.c1, replayAllowedDrawings: ["d-session"] } },
    }));
    const shown: unknown[] = [];
    const fakeView = { layer: () => ({ show: (items: unknown[]) => shown.push(...items) }) };
    const mgr = new BindingSeriesManager("c1");
    mgr.showDrawings(fakeView as never, { drawingsHidden: false, replayHideFutureDrawings: true } as never, []);
    expect((shown as { id: string }[]).map(d => d.id)).toEqual(["d-past", "d-session"]);

    shown.length = 0;
    mgr.showDrawings(fakeView as never, { drawingsHidden: false, replayHideFutureDrawings: false } as never, []);
    expect((shown as { id: string }[]).map(d => d.id)).toEqual(["d-past", "d-future", "d-session"]);
  });

  it("showCrosshairAt hides crosshair and clears readout when target is out of visible range or past closeTime", () => {
    const cleared = vi.fn();
    const placed = vi.fn();
    const readouts: (number | null)[] = [];
    const bars = {
      time: [1000, 2000, 3000, 4000, 5000],
      closeTime: [2000, 3000, 4000, 5000, 6000],
      open: [10, 11, 12, 13, 14],
      high: [11, 12, 13, 14, 15],
      low: [9, 10, 11, 12, 13],
      close: [10.5, 11.5, 12.5, 13.5, 14.5],
      volume: [1, 1, 1, 1, 1],
    };
    const fakeElement = {
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    const fakeChart = {
      subscribeCrosshairMove: vi.fn(),
      unsubscribeCrosshairMove: vi.fn(),
      applyOptions: vi.fn(),
      clearCrosshairPosition: cleared,
      setCrosshairPosition: placed,
      timeScale: () => ({
        subscribeVisibleLogicalRangeChange: vi.fn(),
        unsubscribeVisibleLogicalRangeChange: vi.fn(),
        // Only bars 2..4 are visible on screen!
        getVisibleLogicalRange: () => ({ from: 2, to: 4 }),
      }),
    };
    const nav = new ChartNavigationController({
      element: fakeElement as never,
      chart: fakeChart as never,
      getMain: () => ({ priceToCoordinate: () => 50 }) as never,
      getBars: () => bars,
      getTimeMap: () => ({}) as never,
      getType: () => "candles",
      getBox: () => null,
      getApplied: () => bars.time.length,
      getPricePaneHeight: () => 200,
      setAutoScale: vi.fn(),
    });
    nav.onReadout(idx => readouts.push(idx));

    // Inside visible range (bar 3 at t=4500): places crosshair and emits readout 3.
    nav.showCrosshairAt(4500);
    expect(placed).toHaveBeenCalledTimes(1);
    expect(readouts.at(-1)).toBe(3);

    // Off-screen bar 0 (t=1500, index 0 < visible.from 2): MUST hide crosshair and emit null readout!
    nav.showCrosshairAt(1500);
    expect(cleared).toHaveBeenCalledTimes(1);
    expect(readouts.at(-1)).toBeNull();

    // Future time strictly past last bar closeTime (t=99_000 >= 6000): MUST hide crosshair and emit null readout!
    nav.showCrosshairAt(99_000);
    expect(cleared).toHaveBeenCalledTimes(2);
    expect(readouts.at(-1)).toBeNull();

    nav.dispose();
  });

  it("layoutSync visibleRange clamps synced range to target chart's replay effectiveCutoff", () => {
    const t0 = 1_700_000_000_000;
    seedEntry("replayPane", [t0], { replay: { active: true, at: t0, end: false } });
    const cutoff = effectiveCutoff(store.getState().charts.replayPane)!;
    const syncRange = vi.fn();
    const bindings = new Map<string, SyncableBinding>([
      ["livePane", { view: { syncDateRange: vi.fn() }, syncCrosshair: vi.fn(), syncTimeTo: vi.fn(), anchorToLatest: vi.fn() }],
      ["replayPane", { view: { syncDateRange: syncRange }, syncCrosshair: vi.fn(), syncTimeTo: vi.fn(), anchorToLatest: vi.fn() }],
    ]);
    const dispatch = createLayoutSyncDispatcher(bindings, () => ({
      symbol: false, interval: false, crosshair: false, time: false, dateRange: true, drawings: false,
    }));
    dispatch.visibleRange("livePane", { fromTime: cutoff + 10_000, toTime: cutoff + 60_000, centerTime: cutoff + 35_000 });
    expect(syncRange).toHaveBeenCalledWith(cutoff - 50_000, cutoff);
  });

  it("formats watchlist delete confirmation with linked alert count and percent-encodes Chinese indicator URIs", () => {
    const noAlerts = formatDeleteWatchlistConfirm("Tech", 3, 0);
    const withOne = formatDeleteWatchlistConfirm("Tech", 3, 1);
    const withMany = formatDeleteWatchlistConfirm("Tech", 3, 4);
    expect(noAlerts).not.toContain("paused");
    expect(withOne).toContain("1 linked alert");
    expect(withMany).toContain("4 linked alerts");

    expect(fileOf("file:///C:/user/indicators", "双均线 策略.py")).toBe(
      "file:///C:/user/indicators/%E5%8F%8C%E5%9D%87%E7%BA%BF%20%E7%AD%96%E7%95%A5.py",
    );
    expect(fileOf("file:///C:/user/indicators/", "中文 指标")).toBe(
      "file:///C:/user/indicators/%E4%B8%AD%E6%96%87%20%E6%8C%87%E6%A0%87/main.py",
    );
  });

  it("retains synthesized replay forming update when replay item precedes update and clamps FootprintController closedCutoff", async () => {
    const t0 = 1_700_000_400_000;
    const m30 = 1_800_000;
    const m5 = 300_000;
    const doc = makeDoc({
      id: "c-stream",
      instrument: {
        instrumentId: "binance:BTCUSDT",
        identityVersion: 1,
        venueId: "binance",
        symbol: "BTC/USDT",
        displaySymbol: "BTCUSDT",
        marketType: "spot",
        assetClass: "crypto",
        contractOrientation: "none",
        calendarId: "24_7",
        adjustmentEligible: false,
      },
      series: {
        identityVersion: 1,
        seriesId: "binance:BTCUSDT:30m",
        instrumentId: "binance:BTCUSDT",
        capability: "ohlcv",
        timeframe: "30m",
        priceBasis: "last",
        sessionScope: "continuous",
        adjustment: "raw",
        adjustmentAnchor: null,
        importId: null,
      },
      chartType: "footprint",
    });
    const chartState: ChartState = {
      chartId: "c-stream",
      revision: 1,
      document: doc,
      drawingGroup: "g",
      canUndo: false,
      canRedo: false,
    };

    const socket: Record<string, unknown> = {
      binaryType: "arraybuffer",
      close: vi.fn(),
      onmessage: null,
      onopen: null,
      onerror: null,
      onclose: null,
    };
    const fakeCtx = {
      routes: {
        fetch: vi.fn(async () => ({ ok: true, json: async () => chartState })),
        websocket: vi.fn(() => socket),
      },
    } as unknown as ModuleContext;

    openChart(fakeCtx, "c-stream");
    await vi.waitFor(() => expect(socket.onopen).toBeTypeOf("function"));
    (socket.onopen as () => void)();
    const push = (payload: unknown) => (socket.onmessage as (ev: { data: string }) => void)({ data: JSON.stringify(payload) });

    push({ type: "document", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false });
    push({
      type: "bars",
      op: "replace",
      replay: true,
      time: [t0 - m30, t0],
      closeTime: [t0, t0 + m30],
      open: [100, 101],
      high: [105, 106],
      low: [99, 100],
      close: [101, 102],
      volume: [50, 60],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: false,
      limitReached: false,
      partial: false,
      windowRows: 2,
    });
    push({ type: "replay", active: true, at: t0 + m30, end: false });
    // Developing bar [t0+m30, t0+m30+2*m5) arrived after replay(active=true) must be kept; live update must be ignored.
    push({
      type: "update",
      replay: true,
      bar: { time: t0 + m30, closeTime: t0 + m30 + 2 * m5, open: 102, high: 104, low: 101, close: 103, volume: 20 },
    });
    push({
      type: "update",
      replay: false,
      bar: { time: t0 + m30, closeTime: t0 + 2 * m30, open: 102, high: 9999, low: 101, close: 9999, volume: 999 },
    });

    const entry = store.getState().charts["c-stream"];
    expect(entry.replay?.active).toBe(true);
    expect(entry.feed.formingTime).toBe(t0 + m30);
    expect(entry.feed.bars.time).toEqual([t0 - m30, t0, t0 + m30]);
    expect(entry.feed.bars.close.at(-1)).toBe(103);

    // FootprintController MUST exclude the unclosed developing bar [t0 + m30] (closedCutoff = t0 + m30 - 1)!
    const seenEndIsos: string[] = [];
    const sampleLevels = [
      { price: 102, buyVolume: 35, sellVolume: 25, totalVolume: 60, delta: 10, buyImbalance: false, sellImbalance: false },
    ];
    const fpClientCtx = {
      actions: {
        call: vi.fn(async (_action: string, req: { end: string }) => {
          seenEndIsos.push(req.end);
          return {
            priceStep: 1,
            nextCursor: null,
            bars: [
              { time: t0 - m30, open: 100, high: 105, low: 99, close: 101, volume: 50, buyVolume: 30, sellVolume: 20, delta: 10, poc: 101, sideKind: "exchange", levels: sampleLevels },
              { time: t0, open: 101, high: 106, low: 100, close: 102, volume: 60, buyVolume: 35, sellVolume: 25, delta: 10, poc: 102, sideKind: "exchange", levels: sampleLevels },
              // Simulate Market returning the full 30m developing bar because start <= t0+m30: FootprintController must reject it!
              { time: t0 + m30, open: 102, high: 9999, low: 101, close: 9999, volume: 999, buyVolume: 900, sellVolume: 99, delta: 801, poc: 9999, sideKind: "exchange", levels: sampleLevels },
            ],
          };
        }),
      },
      streams: { subscribe: vi.fn() },
    } as unknown as ModuleContext;
    const fpView = {
      chart: { timeScale: () => ({ getVisibleRange: () => null, getVisibleLogicalRange: () => null, timeToCoordinate: () => 0 }) },
      timeMap: { toLogical: (ms: number) => entry.feed.bars.time.indexOf(ms) },
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn(),
      ensureMinBarSpacing: vi.fn(),
      viewportWidth: () => 800,
    };
    const fpCtrl = new FootprintController(fpClientCtx, "c-stream", fpView as never, chartColors(), () => null);
    fpCtrl.sync(doc, chartColors(), { trades: true, orderBook: false, liveOrderBook: false, loaded: true }, effectiveCutoff(entry));
    await vi.waitFor(() => {
      expect(seenEndIsos).toHaveLength(1);
      expect(fpCtrl.primitive.getBar(t0)).toBeDefined();
    });
    expect(Date.parse(seenEndIsos[0])).toBe(t0 + m30 - 1);
    expect(fpCtrl.primitive.getBar(t0 + m30)).toBeUndefined();

    // Closing the developing bar via append clears formingTime so closedCutoff advances to replay.at and loads [t0 + m30]!
    push({
      type: "bars",
      op: "append",
      replay: true,
      time: [t0 + m30],
      closeTime: [t0 + 2 * m30],
      open: [102],
      high: [110],
      low: [101],
      close: [109],
      volume: [200],
    });
    push({ type: "replay", active: true, at: t0 + 2 * m30, end: false });
    expect(entry.feed.formingTime).toBeNull();
    fpCtrl.onReplayStep(effectiveCutoff(store.getState().charts["c-stream"])!);
    await vi.waitFor(() => {
      expect(seenEndIsos).toHaveLength(2);
      expect(fpCtrl.primitive.getBar(t0 + m30)).toBeDefined();
    });
    expect(Date.parse(seenEndIsos[1])).toBe(t0 + 2 * m30 - 1);

    fpCtrl.dispose();
    closeChart("c-stream");
  });
});
