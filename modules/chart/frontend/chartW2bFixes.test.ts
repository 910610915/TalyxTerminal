/* Wave 2 Track 2B Chart frontend regression tests covering P0/P1/P2 fixes and refactored sub-controllers. */
import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import {
  clampNonNegativeScaleMargins,
  shouldRestoreNormalBarSpacing,
  type ChartView,
} from "./engine/ChartView";
import {
  FootprintPrimitive,
  resolveVisibleFootprintBaseStep,
  type FootprintBarData,
} from "./engine/footprintPrimitive";
import { buildHeatmapColumns } from "./engine/heatmapPrimitive";
import { clusterVisibleBadges, type StandingBadge } from "./engine/eventMarksPrimitive";
import { lookupResearchValue } from "./engine/researchLayer";
import { OrderFlowController } from "./chart/orderFlowController";
import { DomController } from "./chart/domController";
import { isFootprintSupportedForInstrument } from "./chart/footprintController";
import { ChartBinding, focusMatchesChart } from "./chart/binding";
import { fmtYoY } from "./chart/EventMarks";
import { formatInstrumentTitle } from "./chart/Legend";
import { ChartFeed } from "./feed";
import { resolveTargetChartId } from "./module";
import { parseExpiryInput, replacePrimaryCondition, supportsFootprintAlertTimeframe } from "./panel/AlertDialog";
import { resolveRangeTimeframe } from "./panel/BottomBar";
import { supportsPriceBasis } from "./panel/TopBar";
import { kindOf, percent } from "./rail/WatchlistPanel";
import { watchlistAlertLabel, watchlistDisplayName } from "./rail/watchlists";
import { DEFAULT_FAVORITES, store, type Layout } from "./store";
import type { ChartDocument } from "./wire";
import { chartColorsWith } from "./engine/theme";

function fakeInstrument(overrides: Partial<Instrument> = {}): Instrument {
  return {
    identityVersion: 1,
    instrumentId: "vi1_okx_btc_usdt",
    venueId: "okx",
    symbol: "BTC/USDT",
    displaySymbol: "BTCUSDT",
    marketType: "spot",
    assetClass: "crypto",
    calendarId: "24_7",
    adjustmentEligible: false,
    ...overrides,
  } as Instrument;
}

function fakeDoc(overrides: Partial<ChartDocument> = {}): ChartDocument {
  const inst = overrides.instrument ?? fakeInstrument();
  return {
    id: "chart-w2b",
    instrument: inst,
    series: {
      identityVersion: 1,
      seriesId: `ser-${inst.instrumentId}-1m`,
      instrumentId: inst.instrumentId,
      capability: "ohlcv",
      timeframe: "1m",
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

function fakeView() {
  return {
    chart: {
      timeScale: () => ({
        getVisibleRange: () => ({ from: 1_700_000_000_000, to: 1_700_003_600_000 }),
        getVisibleLogicalRange: () => ({ from: 0, to: 10 }),
        timeToCoordinate: () => 100,
        options: () => ({ barSpacing: 40 }),
      }),
    },
    timeMap: { toLogical: () => 0 },
    viewportWidth: () => 800,
    attachMainPrimitive: vi.fn(),
    detachMainPrimitive: vi.fn(),
    setFootprintCanvasMode: vi.fn(),
    ensureMinBarSpacing: vi.fn(),
  } as unknown as ChartView;
}

function initChartStore(chartId: string, doc: ChartDocument) {
  const feed = new ChartFeed();
  feed.takeBars({
    type: "bars",
    op: "replace",
    time: [1_700_000_000_000, 1_700_000_060_000],
    closeTime: [1_700_000_060_000, 1_700_000_120_000],
    open: [100, 101],
    high: [102, 103],
    low: [99, 100],
    close: [101, 102],
    volume: [50, 60],
    hasMoreBefore: false,
    limitReached: false,
    boxSize: null,
  });
  store.setState(state => ({
    charts: {
      ...state.charts,
      [chartId]: {
        chart: { chartId, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
        status: null,
        indicatorErrors: {},
        replay: null,
        error: null,
        feed,
        hover: null,
        pricePointer: null,
        selectedDrawing: null,
        focus: null,
        exchangeZone: "UTC",
        atStart: false,
        autoScale: true,
        footprintDegraded: null,
        footprintLoading: false,
        heatmapState: null,
        domBook: null,
      },
    },
  }));
}

describe("Wave 2B Chart frontend fixes", () => {
  it("P0 #3: Liquidity Heatmap exposes loading -> no_data, preserves snapshots across eye-icon hide/show, and aggregates zoomed-out columns", async () => {
    const chartId = "chart-hm-w2b";
    const btc = fakeInstrument();
    const hmInd = {
      id: "hm1",
      definition: { source: "builtin" as const, id: "liquidity_heatmap" },
      params: { price_step: 0, intensity: 1 },
      paneId: "price",
      visible: true,
      styles: {},
    };
    const docVisible = fakeDoc({ id: chartId, instrument: btc, indicators: [hmInd] });
    initChartStore(chartId, docVisible);
    store.setState(state => ({
      capabilities: {
        ...state.capabilities,
        [btc.instrumentId]: { trades: true, orderBook: true, liveOrderBook: true, loaded: true },
      },
    }));

    let resolveReadSeries!: (value: unknown) => void;
    const readSeriesPromise = new Promise(resolve => { resolveReadSeries = resolve; });
    const ctx = {
      actions: {
        call: vi.fn((action: string) => {
          if (action === "market.read_series") return readSeriesPromise;
          return Promise.resolve({});
        }),
      },
      streams: {
        subscribe: vi.fn(() => Promise.resolve({ close: vi.fn() })),
      },
    } as unknown as ModuleContext;

    const ctrl = new OrderFlowController(ctx, chartId, fakeView(), docVisible, false);
    // While initial history fetch is pending and 0 snapshots exist, legend MUST expose loading state (never silent blank).
    expect(store.getState().charts[chartId].heatmapState).toBe("loading");

    // Backend returns 0 snapshots -> transitions cleanly to explicit empty state "no_data".
    resolveReadSeries({ columns: { time: [], levels: [] } });
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(store.getState().charts[chartId].heatmapState).toBe("no_data");

    // Seed a received snapshot, then click eye icon (visible: false) -> snapshots MUST be preserved!
    ctrl.heatmap.upsertSnapshot({
      time: 1_700_000_000_000,
      levels: [{ price: 100, qty: 25, side: "bid" }, { price: 101, qty: 30, side: "ask" }],
    });
    expect(ctrl.heatmap.snapshotCount()).toBe(1);

    const docHidden = { ...docVisible, indicators: [{ ...hmInd, visible: false }] };
    ctrl.sync(docHidden, false);
    expect(ctrl.heatmap.snapshotCount()).toBe(1);
    expect(store.getState().charts[chartId].heatmapState).toBeNull();

    // Unhide via eye icon -> immediately ready from preserved snapshots without blank wipe!
    ctrl.sync(docVisible, false);
    expect(ctrl.heatmap.snapshotCount()).toBe(1);
    expect(store.getState().charts[chartId].heatmapState).toBe("ready");
    ctrl.dispose();

    // Zoomed-out column aggregation merges sub-pixel dense snapshots into >= 2px columns keeping peak liquidity.
    const dense = Array.from({ length: 20 }, (_, i) => ({
      x: 10 + i * 0.4,
      entry: {
        inferredStep: 1,
        snap: {
          time: 1_700_000_000_000 + i * 60_000,
          levels: [{ price: 100, qty: i + 1, side: "bid" as const }],
        },
      },
    }));
    const cols = buildHeatmapColumns(dense, 0.4, 800);
    expect(cols.length).toBeGreaterThan(0);
    expect(cols.length).toBeLessThan(dense.length);
    expect(cols.every(c => c.colW >= 2)).toBe(true);
    expect(Math.max(...cols.flatMap(c => c.levels.map(l => l.qty)))).toBe(20);
  });

  it("P0 #4: Footprint visibleBaseStep uses visible bars only, clear() resets priceStep=0 without premature no_trades, and narrow 860px restoreNormalBarSpacing works", () => {
    const barSteps = new Map<number, number>([
      [1000, 50], // stale old bar outside viewport
      [2000, 0.5],
      [3000, 1.0],
    ]);
    expect(resolveVisibleFootprintBaseStep([2000, 3000], barSteps, 50)).toBe(1.0);
    expect(resolveVisibleFootprintBaseStep([], barSteps, 0.25)).toBe(0.25);

    const states: (string | null)[] = [];
    const fp = new FootprintPrimitive(chartColorsWith(undefined), reason => { states.push(reason); });
    fp.configure({ enabled: true });
    fp.setLoading(true);
    const sampleBar: FootprintBarData = {
      time: 2000, open: 100, high: 102, low: 99, close: 101,
      volume: 10, buyVolume: 6, sellVolume: 4, delta: 2, poc: 101,
      sideKind: "exchange", buyImbalanceRuns: [], sellImbalanceRuns: [],
      levels: [{ price: 101, buyVolume: 6, sellVolume: 4, totalVolume: 10, delta: 2, buyImbalance: false, sellImbalance: false }],
    };
    fp.setData([sampleBar], 2.5);
    expect(fp.currentPriceStep()).toBe(2.5);
    fp.clear();
    expect(fp.currentPriceStep()).toBe(0);
    // Because loading=true, clear() must NOT emit "no_trades" prematurely!
    expect(states).not.toContain("no_trades");

    // 860px half-screen: footprint spacing is ~32-36px while normal spacing was 6px.
    expect(shouldRestoreNormalBarSpacing(32, 6, true)).toBe(true);
    expect(shouldRestoreNormalBarSpacing(28, 6, false)).toBe(true);
    expect(shouldRestoreNormalBarSpacing(8, 6, false)).toBe(false);
  });

  it("P1 #7: Switching BTCUSDT -> AAPL clears stale DOM bids/asks BEFORE publishing DOM", async () => {
    const chartId = "chart-dom-switch";
    const btc = fakeInstrument({ instrumentId: "vi1_okx_btc", displaySymbol: "BTCUSDT" });
    const aapl = fakeInstrument({
      identityVersion: 2,
      instrumentId: "vi2_aapl",
      venueId: "US",
      symbol: "AAPL",
      displaySymbol: "AAPL",
      assetClass: "equity",
      calendarId: "XNYS",
    });
    const docBtc = fakeDoc({ id: chartId, instrument: btc });
    initChartStore(chartId, docBtc);
    store.setState(state => ({
      capabilities: {
        ...state.capabilities,
        [btc.instrumentId]: { trades: true, orderBook: true, liveOrderBook: true, loaded: true },
        // AAPL capabilities not loaded yet (simulates mid-switch)
      },
    }));

    let pushBookItem!: (item: unknown) => void;
    const ctx = {
      actions: { call: vi.fn(() => Promise.resolve({ capabilities: [] })) },
      streams: {
        subscribe: vi.fn((_name: string, _params: unknown, cb: (item: unknown) => void) => {
          pushBookItem = cb;
          return Promise.resolve({ close: vi.fn() });
        }),
      },
    } as unknown as ModuleContext;

    const ctrl = new OrderFlowController(ctx, chartId, fakeView(), docBtc, true);
    await new Promise(resolve => setTimeout(resolve, 15));
    pushBookItem({
      type: "replace",
      page: { columns: { time: [1_700_000_000_000], bids: [[[65000, 1.5]]], asks: [[[65001, 2.0]]] } },
    });
    expect(store.getState().charts[chartId].domBook?.bids).toEqual([[65000, 1.5]]);

    // Now switch to AAPL: DOM MUST clear BTCUSDT's 65000 order book immediately!
    const docAapl = fakeDoc({ id: chartId, instrument: aapl });
    ctrl.sync(docAapl, true);
    expect(store.getState().charts[chartId].domBook?.bids).toEqual([]);
    expect(store.getState().charts[chartId].domBook?.asks).toEqual([]);
    expect(store.getState().charts[chartId].domBook?.status).toBe("connecting");
    ctrl.dispose();
  });

  it("P1 #9: Multi-pane lock routes to first unlocked pane, and focusMatchesChart guards instrumentId", () => {
    const layoutOneLocked: Layout = {
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false },
      favorites: DEFAULT_FAVORITES,
      lockedCharts: { c1: true },
    };
    expect(resolveTargetChartId(layoutOneLocked)).toBe("c2");

    const layoutAllLocked: Layout = { ...layoutOneLocked, lockedCharts: { c1: true, c2: true } };
    expect(resolveTargetChartId(layoutAllLocked)).toBeNull();

    const docOld = fakeDoc({ instrument: fakeInstrument({ instrumentId: "vi1_btc" }) });
    const docNew = fakeDoc({ instrument: fakeInstrument({ instrumentId: "vi2_aapl" }) });
    // Old symbol must NOT consume a date focus targeting AAPL
    expect(focusMatchesChart({ at: 1_700_000_000_000, instrumentId: "vi2_aapl" }, docOld, docOld.series.seriesId)).toBe(false);
    // New symbol whose bars haven't replaced yet must NOT consume focus either
    expect(focusMatchesChart({ at: 1_700_000_000_000, instrumentId: "vi2_aapl" }, docNew, docOld.series.seriesId)).toBe(false);
    // Once new symbol's bars arrive, focus matches cleanly
    expect(focusMatchesChart({ at: 1_700_000_000_000, instrumentId: "vi2_aapl" }, docNew, docNew.series.seriesId)).toBe(true);
  });

  it("P1 #10 & P1 #11: HK disables Volume Footprint; Perpetual/Futures enable Last/Mark/Index priceBasis", () => {
    expect(isFootprintSupportedForInstrument({ venueId: "HK", calendarId: "XHKG" })).toBe(false);
    expect(isFootprintSupportedForInstrument({ venueId: "US", calendarId: "XNYS" })).toBe(true);
    expect(isFootprintSupportedForInstrument({ venueId: "okx", calendarId: "24_7" })).toBe(true);

    expect(supportsPriceBasis({ marketType: "swap" })).toBe(true);
    expect(supportsPriceBasis({ marketType: "future" })).toBe(true);
    expect(supportsPriceBasis({ marketType: "spot" })).toBe(false);
  });

  it("P1 #12: Event badge clustering merges dense D badges on zoom-out, equity Y-axis never goes negative, and fmtYoY uses i18n", () => {
    const badge = (id: string, barTime: number): StandingBadge => ({
      key: `D:${barTime}`,
      barTime,
      mark: "D",
      events: [{ id, kind: "action", mark: "D", title: `Div ${id}`, time: new Date(barTime).toISOString(), importance: 1, provider: "market" } as StandingBadge["events"][number]],
    });
    const clustered = clusterVisibleBadges([
      { badge: badge("d1", 1000), x: 100 },
      { badge: badge("d2", 2000), x: 106 },
      { badge: badge("d3", 3000), x: 112 },
      { badge: badge("d4", 4000), x: 200 },
    ], 16);
    expect(clustered).toHaveLength(2);
    expect(clustered[0].events.map(e => e.id)).toEqual(["d1", "d2", "d3"]);
    expect(clustered[0].barCount).toBe(3);
    expect(clustered[1].events.map(e => e.id)).toEqual(["d4"]);
    expect(clustered[1].barCount).toBe(1);

    // AAPL 1M All: min=0.10, max=260 -> bottom margin clamped so displayed bottom price >= 0 (never -20.00)
    const clamped = clampNonNegativeScaleMargins(0.10, 260, 0.1, 0.08, true);
    const bottomPrice = 0.10 - (260 - 0.10) * clamped.bottom / (1 - clamped.top - clamped.bottom);
    expect(bottomPrice).toBeGreaterThanOrEqual(-1e-9);
    // Normal AAPL 1Y range (170..260): keeps full 0.08 bottom margin untouched
    expect(clampNonNegativeScaleMargins(170, 260, 0.1, 0.08, true).bottom).toBeCloseTo(0.08, 6);

    expect(fmtYoY(12.34)).toBe("+12.3% YoY");
    expect(fmtYoY(-4.5)).toBe("-4.5% YoY");
  });

  it("P1 #13: AlertDialog preserves multi-conditions, clears expiry cleanly, and uses generic timeframe check", () => {
    expect(replacePrimaryCondition(["c1", "c2", "c3"], "c1_edited")).toEqual(["c1_edited", "c2", "c3"]);
    expect(parseExpiryInput("")).toBeNull();
    expect(parseExpiryInput("   ")).toBeNull();
    expect(parseExpiryInput("2026-06-01T12:00")).toBeTypeOf("number");
    expect(supportsFootprintAlertTimeframe("1m")).toBe(true);
    expect(supportsFootprintAlertTimeframe("4h")).toBe(true);
    expect(supportsFootprintAlertTimeframe("1d")).toBe(true);
    expect(supportsFootprintAlertTimeframe("2d")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1w")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1M")).toBe(false);
  });

  it("P2 #14: Quant 6M keeps daily layer timeframe, and research overlay falls back to latest valid point instead of '—'", () => {
    const aapl = fakeInstrument({ instrumentId: "vi2_aapl", adjustmentEligible: true });
    const docWithDailyLayer = fakeDoc({
      instrument: aapl,
      series: {
        identityVersion: 1,
        seriesId: "s-aapl-1d",
        instrumentId: aapl.instrumentId,
        capability: "ohlcv",
        timeframe: "1d",
        priceBasis: "last",
        sessionScope: "regular",
        adjustment: "split",
        adjustmentAnchor: null,
        importId: null,
      },
      layers: [{
        id: "quant-strat",
        label: "SMA Cross",
        instrumentId: aapl.instrumentId,
        timeframe: "1d",
        adjustment: "split",
        window: { from: "2025-01-01T00:00:00Z", to: "2026-01-01T00:00:00Z" },
        panes: [],
        visible: true,
        version: "v1",
        symbol: "AAPL",
        digest: "a".repeat(64),
      }],
    });
    expect(resolveRangeTimeframe(docWithDailyLayer, "2h")).toBe("1d");
    expect(resolveRangeTimeframe({ ...docWithDailyLayer, layers: [] }, "2h")).toBe("2h");

    const entries = [
      { time: 1000, value: 10.5 },
      { time: 2000, value: 12.25 },
    ];
    // Newer bar at 3000 (past last daily research point) falls back to 12.25 instead of undefined ("—")
    expect(lookupResearchValue(entries, 3000, true)).toBe(12.25);
    expect(lookupResearchValue(entries, 1500, false)).toBe(10.5);
    expect(lookupResearchValue(entries, undefined, true)).toBe(12.25);
  });

  it("P2 #15: Watchlist percent, precious_metal label, Watchlist display name, 600519.SH title, and indicator replace alignment", () => {
    expect(percent("")).toBe("—");
    expect(percent("   ")).toBe("—");
    expect(percent("NaN")).toBe("—");
    expect(percent("not-a-number")).toBe("—");
    expect(percent("2.5")).toBe("+2.50%");
    expect(percent("-0.4")).toBe("-0.40%");

    const gold = fakeInstrument({ identityVersion: 1, assetClass: "precious_metal", marketType: "spot" });
    expect(kindOf(gold)).toBe("Precious metal");
    expect(watchlistDisplayName("Watchlist")).toBe("Watchlist");
    expect(watchlistAlertLabel("Watchlist")).toBe("Default watchlist");
    expect(watchlistAlertLabel("Tech")).toBe("Watchlist: Tech");

    expect(formatInstrumentTitle({ displaySymbol: "600519.SH", name: "贵州茅台" })).toBe("贵州茅台 (600519.SH)");
    expect(formatInstrumentTitle({ displaySymbol: "600519.SH", name: "" })).toBe("600519.SH");
    expect(formatInstrumentTitle({ displaySymbol: "600519.SH", name: "\uFFFD\uFFFD" })).toBe("600519.SH");

    // Feed indicator replace with N closed bars aligns cleanly onto N+1 bars (with forming bar)
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      time: [1000, 2000],
      closeTime: [2000, 3000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [100, 200],
      hasMoreBefore: false,
      limitReached: false,
      boxSize: null,
    });
    feed.takeUpdate({
      type: "update",
      bar: { time: 3000, closeTime: 4000, open: 12, high: 14, low: 11, close: 13, volume: 75 },
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "volume",
      op: "replace",
      meta: [{ id: "volume", kind: "plot", title: "Vol", style: "columns" }],
      behindChart: false,
      noScale: true,
      time: [1000, 2000],
      values: { volume: [100, 200] },
      colors: { volume: ["#26a69a", "#26a69a"] },
    });
    expect(feed.indicators.get("volume")?.values.volume).toEqual([100, 200, null]);
  });

  it("R1 #17: DomController obSeq prevents ABA subscription leak across rapid BTC -> ETH -> BTC switches", async () => {
    const chartId = "chart-dom-aba";
    const btc = fakeInstrument({ instrumentId: "vi1_okx_btc", displaySymbol: "BTCUSDT" });
    const eth = fakeInstrument({ instrumentId: "vi1_okx_eth", displaySymbol: "ETHUSDT" });
    const docBtc = fakeDoc({ id: chartId, instrument: btc });
    const docEth = fakeDoc({ id: chartId, instrument: eth });
    initChartStore(chartId, docBtc);

    const caps = { trades: true, orderBook: true, liveOrderBook: true, loaded: true };
    const closedSubs: number[] = [];
    const openSubs: { id: number; close: ReturnType<typeof vi.fn> }[] = [];
    const ctx = {
      actions: { call: vi.fn(() => Promise.resolve({})) },
      streams: {
        subscribe: vi.fn(() => {
          const id = openSubs.length + 1;
          const close = vi.fn(() => { closedSubs.push(id); });
          const sub = { id, close };
          openSubs.push(sub);
          return Promise.resolve(sub);
        }),
      },
    } as unknown as ModuleContext;

    const dom = new DomController(ctx, chartId, vi.fn(), vi.fn());
    // Trigger rapid ABA switch BEFORE async orderBookSeries() SHA-256 microtasks resolve:
    dom.sync(docBtc, true, false, caps); // obSeq=2 (BTC #1)
    dom.sync(docEth, true, false, caps); // obSeq=4 (ETH #1)
    dom.sync(docBtc, true, false, caps); // obSeq=6 (BTC #2)

    await new Promise(resolve => setTimeout(resolve, 30));
    // Only the final BTC #2 call may subscribe — BTC #1 and ETH #1 MUST NOT leak subscriptions!
    expect(openSubs).toHaveLength(1);
    expect(closedSubs).toEqual([]);

    dom.dispose();
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(closedSubs).toEqual([1]);
  });

  it("R1 #18: ChartBinding fetchOlder reachedStart/limitReached invokes showFocus to toast and center on earliest bar", async () => {
    for (const scenario of [
      { reachedStart: true, limitReached: false, expectedSubstring: "No earlier history available" },
      { reachedStart: false, limitReached: true, expectedSubstring: "Loaded window limit reached" },
    ]) {
      const chartId = `chart-focus-${scenario.reachedStart ? "start" : "limit"}`;
      const doc = fakeDoc({ id: chartId });
      initChartStore(chartId, doc);
      const entry = store.getState().charts[chartId];
      entry.feed.hasMoreBefore = true;
      entry.feed.limitReached = false;
      const earliestBar = entry.feed.bars.time[0];
      const olderTarget = earliestBar - 86_400_000 * 10;
      store.setState(state => ({
        charts: {
          ...state.charts,
          [chartId]: {
            ...state.charts[chartId],
            focus: { at: olderTarget, instrumentId: doc.instrument.instrumentId, seriesId: doc.series.seriesId },
          },
        },
      }));

      const toasts: { title?: string; message?: string }[] = [];
      const centerOn = vi.fn();
      const ctx = {
        actions: {
          call: vi.fn((action: string, payload: unknown) => {
            if (action === "platform.notifications.toast") toasts.push(payload as { title?: string; message?: string });
            return Promise.resolve({});
          }),
        },
        routes: {
          fetch: vi.fn(() => Promise.resolve({
            ok: true,
            status: 200,
            json: () => Promise.resolve({ loaded: 0, reachedStart: scenario.reachedStart, limitReached: scenario.limitReached }),
          })),
        },
      } as unknown as ModuleContext;

      const binding = Object.create(ChartBinding.prototype) as {
        ctx: ModuleContext;
        chartId: string;
        document: ChartDocument;
        barsSeries: string;
        view: { centerOn: ReturnType<typeof vi.fn>; showTimes: ReturnType<typeof vi.fn> };
        disposed: boolean;
        backfilling: boolean;
        showFocus(): void;
      };
      binding.ctx = ctx;
      binding.chartId = chartId;
      binding.document = doc;
      binding.barsSeries = doc.series.seriesId;
      binding.view = { centerOn, showTimes: vi.fn() };
      binding.disposed = false;
      binding.backfilling = false;

      // Trigger showFocus -> calls fetchOlder({ to: olderTarget }) -> backend returns 0 bars + reachedStart/limitReached
      binding.showFocus();
      await new Promise(resolve => setTimeout(resolve, 25));

      expect(centerOn).toHaveBeenCalledWith(earliestBar);
      expect(toasts).toHaveLength(1);
      expect(toasts[0].message).toContain(scenario.expectedSubstring);
      expect(store.getState().charts[chartId].focus).toBeNull();
    }
  });
});
