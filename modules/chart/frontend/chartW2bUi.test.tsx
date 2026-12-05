/* UI & zh-CN localization regression tests for Wave 2B Chart fixes (recovery card, priceBasis UI, Legend, i18n). */
import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { installLanguage, TxRoot, TxToastProvider, type ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { ChartCell } from "./chart/ChartCell";
import { Legend } from "./chart/Legend";
import { fmtYoY } from "./chart/EventMarks";
import { TopBar } from "./panel/TopBar";
import { kindOf } from "./rail/WatchlistPanel";
import { watchlistAlertLabel, watchlistDisplayName } from "./rail/watchlists";
import { ChartFeed } from "./feed";
import { DEFAULT_FAVORITES, newPanelUi, store } from "./store";
import type { ChartDocument } from "./wire";

const zhChart = JSON.parse(readFileSync(new URL("../locales/zh-CN.json", import.meta.url), "utf8"));

function makeInstrument(overrides: Partial<Instrument> = {}): Instrument {
  return {
    identityVersion: 1,
    instrumentId: "vi1_okx_btc_swap",
    venueId: "okx",
    symbol: "BTC/USDT:USDT",
    displaySymbol: "BTCUSDT.P",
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
    id: "chart-ui-1",
    instrument: inst,
    series: {
      identityVersion: 1,
      seriesId: `ser-${inst.instrumentId}-1h`,
      instrumentId: inst.instrumentId,
      capability: "ohlcv",
      timeframe: "1h",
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

function seedPanelAndChart(panelId: string, chartId: string, doc: ChartDocument, feed = new ChartFeed(), extra: Partial<ReturnType<typeof store.getState>["charts"][string]> = {}) {
  store.setState(state => ({
    layouts: {
      ...state.layouts,
      [panelId]: {
        arrangement: "1",
        charts: [chartId],
        active: chartId,
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false },
        favorites: DEFAULT_FAVORITES,
      },
    },
    ui: { ...state.ui, [panelId]: newPanelUi() },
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
        ...extra,
      },
    },
  }));
}

describe("Wave 2B Chart UI & i18n rendering", () => {
  const origInitialState = store.getInitialState;
  beforeEach(() => {
    store.getInitialState = () => store.getState();
  });
  afterEach(() => {
    store.getInitialState = origInitialState;
  });

  const fakeCtx = {
    actions: { call: vi.fn(() => Promise.resolve({})) },
    streams: { subscribe: vi.fn(() => Promise.resolve({ close: vi.fn() })) },
    platform: { settings: { open: vi.fn(() => Promise.resolve()) } },
  } as unknown as ModuleContext;

  it("P1 #8: ChartCell renders centered recovery card with Retry / Search symbol / Open network settings on offline failure", () => {
    const panelId = "p-offline";
    const chartId = "c-offline";
    const doc = makeDoc({ id: chartId, instrument: makeInstrument({ marketType: "spot", displaySymbol: "NVDA" }) });
    seedPanelAndChart(panelId, chartId, doc, new ChartFeed(), {
      status: { state: "failed", problem: { code: "network_unreachable", message: "Proxy refused connection" }, since: Date.now() },
    });

    const html = renderToStaticMarkup(createElement(ChartCell, {
      ctx: fakeCtx,
      panelId,
      chartId,
      active: true,
      onActivate: () => {},
      events: {
        openDrawing: () => {},
        drawingMenu: () => {},
        chartMenu: () => {},
        scaleMenu: () => {},
        toolDone: () => {},
        crosshair: () => {},
      },
      bindings: new Map(),
      onIndicatorSettings: () => {},
    }));
    expect(html).toContain("chart-recovery");
    expect(html).toContain("Proxy refused connection");
    expect(html).toContain("Retry");
    expect(html).toContain("Search symbol");
    expect(html).toContain("Open network settings");

    // Also renders recovery card when status is recovering with network_unreachable problem and 0 bars
    const recId = "c-recovering";
    seedPanelAndChart(panelId, recId, makeDoc({ id: recId }), new ChartFeed(), {
      status: { state: "recovering", problem: { code: "network_unreachable", message: "Can't reach US. Check your network or proxy." }, since: Date.now() },
    });
    const recHtml = renderToStaticMarkup(createElement(ChartCell, {
      ctx: fakeCtx,
      panelId,
      chartId: recId,
      active: true,
      onActivate: () => {},
      events: { onFocus: () => {}, onIndicatorSettings: () => {}, onDrawingSettings: () => {} },
      bindings: new Map(),
      onIndicatorSettings: () => {},
    }));
    expect(recHtml).toContain("chart-recovery");
    expect(recHtml).toContain("Can&#x27;t reach US. Check your network or proxy.");
    expect(recHtml).not.toContain("Loading chart…");

    // Legend suppresses stale network_unreachable banner once bars have loaded even while recovering
    const loadedFeed = new ChartFeed();
    loadedFeed.takeBars({
      type: "bars", op: "replace", time: [1000], closeTime: [2000],
      open: [100], high: [102], low: [99], close: [101], volume: [50],
      hasMoreBefore: false, limitReached: false, boxSize: null,
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    const loadedId = "c-loaded-rec";
    seedPanelAndChart(panelId, loadedId, makeDoc({ id: loadedId }), loadedFeed, {
      status: { state: "recovering", problem: { code: "network_unreachable", message: "Can't reach US. Check your network or proxy." }, since: Date.now() },
    });
    const loadedLegendHtml = renderToStaticMarkup(createElement(Legend, {
      ctx: fakeCtx, panelId, chartId: loadedId, onIndicatorSettings: () => {},
      rects: new Map([["price", { top: 0, height: 400 }]]),
    }));
    expect(loadedLegendHtml).not.toContain("Can&#x27;t reach US");
  });

  it("P1 #11: TopBar renders Last / Mark / Index priceBasis switcher for swap/future and omits it for spot", () => {
    const panelId = "p-basis";
    const swapId = "c-swap";
    const spotId = "c-spot";
    seedPanelAndChart(panelId, swapId, makeDoc({ id: swapId, instrument: makeInstrument({ marketType: "swap" }) }));
    const swapHtml = renderToStaticMarkup(createElement(TxRoot, null, createElement(TxToastProvider, null, createElement(TopBar, { ctx: fakeCtx, panelId, chartId: swapId, binding: () => undefined }))));
    expect(swapHtml).toContain("chart-basis-group");
    expect(swapHtml).toContain("Last");
    expect(swapHtml).toContain("Mark");
    expect(swapHtml).toContain("Index");

    seedPanelAndChart(panelId, spotId, makeDoc({ id: spotId, instrument: makeInstrument({ marketType: "spot" }) }));
    const spotHtml = renderToStaticMarkup(createElement(TxRoot, null, createElement(TxToastProvider, null, createElement(TopBar, { ctx: fakeCtx, panelId, chartId: spotId, binding: () => undefined }))));
    expect(spotHtml).not.toContain("chart-basis-group");
  });

  it("P0 #3, P1 #8, P1 #11, P2 #15: Legend shows Mark badge, heatmap loading note, clears stale network banner when live, and never flashes Vol ∅ on forming bar", () => {
    const panelId = "p-legend";
    const chartId = "c-legend";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      time: [1000, 2000],
      closeTime: [2000, 3000],
      open: [100, 101],
      high: [102, 103],
      low: [99, 100],
      close: [101, 102],
      volume: [120, 345],
      hasMoreBefore: false,
      limitReached: false,
      boxSize: null,
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    // Simulate volume indicator replace covering only bar 0 (bar 1 forming not yet emitted -> raw value is null)
    feed.takeIndicator({
      type: "indicator",
      instanceId: "vol-1",
      op: "replace",
      meta: [{ id: "volume", kind: "plot", title: "Vol", style: "columns", format: "volume" }],
      behindChart: false,
      noScale: true,
      time: [1000],
      values: { volume: [120] },
      colors: { volume: ["#26a69a"] },
    });

    const doc = makeDoc({
      id: chartId,
      series: {
        identityVersion: 1,
        seriesId: "s-mark",
        instrumentId: "vi1_okx_btc_swap",
        capability: "ohlcv",
        timeframe: "1h",
        priceBasis: "mark",
        sessionScope: "continuous",
        adjustment: "not_applicable",
        adjustmentAnchor: null,
        importId: null,
      },
      indicators: [
        { id: "vol-1", definition: { source: "builtin", id: "volume" }, params: {}, paneId: "price", visible: true, styles: {} },
        { id: "hm-1", definition: { source: "builtin", id: "liquidity_heatmap" }, params: {}, paneId: "price", visible: true, styles: {} },
      ],
    });

    seedPanelAndChart(panelId, chartId, doc, feed, {
      status: { state: "live", problem: { code: "network_unreachable", message: "Can't reach OKX" }, since: Date.now() },
      heatmapState: "loading",
    });

    const html = renderToStaticMarkup(createElement(Legend, {
      ctx: fakeCtx,
      panelId,
      chartId,
      onIndicatorSettings: () => {},
      rects: new Map([["price", { top: 0, height: 400 }]]),
    }));
    expect(html).toContain("chart-basis-tag");
    expect(html).toContain("Mark");
    expect(html).toContain("Loading order-book depth…");
    // Stale network_unreachable banner is suppressed once status is live
    expect(html).not.toContain("Can&#x27;t reach OKX");
    // Volume falls back to feed.bars.volume[1] = 345 instead of flashing ∅
    expect(html).toContain("345");
    expect(html).not.toContain("∅");
  });

  it("P2 #15: zh-CN translations cover precious_metal, default Watchlist (no mixed 自选：Watchlist), and % YoY", () => {
    try {
      installLanguage("zh-CN", { chart: zhChart });
      const gold = makeInstrument({ identityVersion: 1, assetClass: "precious_metal", marketType: "spot" });
      expect(kindOf(gold)).toBe("贵金属");
      expect(watchlistDisplayName("Watchlist")).toBe("自选");
      expect(watchlistAlertLabel("Watchlist")).toBe("默认自选");
      expect(watchlistAlertLabel("科技")).toBe("自选：科技");
      expect(fmtYoY(2.5)).toBe("同比 +2.5%");
    } finally {
      installLanguage("en", {});
    }
  });
});
