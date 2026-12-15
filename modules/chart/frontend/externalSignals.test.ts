/* Frontend unit tests for Chart external signals (non-clearing degraded state,
   alert source exclusion, Legend channel name mapping, IndicatorsDialog External Data
   auto-hiding, and PineDrawings.hitLabel reverse z-order hover hit testing). */
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext, Platform } from "@talyx/sdk";
import type { DerivedCatalogItem } from "../../market/public/ts/types";
import { ChartFeed } from "./feed";
import { createPendingFeedBatch, flushFeedBatch, recordFeedEvent, type FeedFlushHost } from "./chart/bindingStream";
import { formatLabelTooltip, labelTooltipPlacement } from "./chart/ChartCell";
import { formatSignalChannelArg, needsSignalChannelSelection, visibleLegendPlots } from "./chart/Legend";
import { PineDrawings, type PineDrawingSet } from "./engine/pinePrimitives";
import { resolveIndicatorSection, visibleIndicatorSections } from "./panel/IndicatorsDialog";
import { indicatorSources } from "./panel/conditions";
import { findSignalChannel, missingSignalChannelLabel, signalChannelOptionLabel } from "./signalChannels";
import { closeChart, openChart, store, type ChartEntry } from "./store";
import { PRICE_PANE, type CatalogEntry, type ChartDocument, type ChartItem, type Indicator } from "./wire";

function makeChannel(overrides: Partial<Platform.SignalChannel> = {}): Platform.SignalChannel {
  return {
    channelId: "sig_abcd1234",
    name: "TradingView Alerts",
    kind: "webhook",
    enabled: true,
    state: "listening",
    configured: true,
    authMode: "header",
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    revision: 1,
    ...overrides,
  };
}

function makeDerivedItem(id = "prov:metric"): DerivedCatalogItem {
  const [provider, key] = id.split(":");
  return {
    id,
    provider,
    key,
    label: "Metric",
    sourceName: "Provider",
    binding: "global",
    periods: ["1d"],
    defaultTimeframe: "1d",
    defaultStyle: "line",
  };
}

describe("Chart external signals frontend", () => {
  beforeEach(() => {
    closeChart("c-sig");
    store.setState({
      charts: {},
      catalog: [],
      signalChannels: {},
      signalChannelsLoaded: false,
    });
  });

  it("excludes readsSignals indicators from alert indicatorSources", () => {
    const extInd: Indicator = {
      id: "ind-ext",
      definition: { source: "builtin", id: "external_signals" },
      params: { channel: "sig_abcd1234" },
      paneId: PRICE_PANE,
      visible: true,
      styles: {},
    };
    const smaInd: Indicator = {
      id: "ind-sma",
      definition: { source: "builtin", id: "sma" },
      params: { period: 20 },
      paneId: PRICE_PANE,
      visible: true,
      styles: {},
    };
    const feed = new ChartFeed();
    feed.indicators.set("ind-ext", {
      meta: [{ id: "Signals", kind: "plot", title: "Signals" }],
      values: { Signals: [1] },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
      received: true,
    });
    feed.indicators.set("ind-sma", {
      meta: [{ id: "sma", kind: "plot", title: "SMA" }],
      values: { sma: [100] },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
      received: true,
    });
    const doc = { indicators: [extInd, smaInd] } as unknown as ChartDocument;
    const entry = {
      chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g1", canUndo: false, canRedo: false },
      feed,
    } as ChartEntry;
    const catalog: CatalogEntry[] = [
      {
        source: "builtin", id: "external_signals", title: "External Signal Markers", shortTitle: "Signals",
        description: "", category: "Signals", overlay: true, digest: "d1", inputs: [], alertConditions: [],
        visibleRange: false, readsSignals: true,
      },
      {
        source: "builtin", id: "sma", title: "SMA", shortTitle: "SMA",
        description: "", category: "Moving Averages", overlay: true, digest: "d2", inputs: [], alertConditions: [],
        visibleRange: false, readsSignals: false,
      },
    ];
    const sources = indicatorSources(entry, catalog, true);
    expect([...sources.keys()]).toEqual(["ind:ind-sma:sma"]);
  });

  it("formats Legend signal_channel arguments by ID or case-insensitive display name and labels degraded options", () => {
    const channels = {
      sig_abcd1234: makeChannel({ channelId: "sig_abcd1234", name: "My Webhook" }),
      sig_err: makeChannel({ channelId: "sig_err", name: "Broken Feed", enabled: true, state: "error" }),
      sig_rec: makeChannel({ channelId: "sig_rec", name: "WS Feed", enabled: true, state: "reconnecting" }),
      sig_dis: makeChannel({ channelId: "sig_dis", name: "Paused Feed", enabled: false, state: "disabled" }),
    };
    expect(formatSignalChannelArg("sig_abcd1234", channels, true)).toBe("My Webhook");
    expect(formatSignalChannelArg("my webhook", channels, true)).toBe("My Webhook");
    expect(formatSignalChannelArg("sig_missing99", channels, true)).toBe("Deleted channel");
    expect(formatSignalChannelArg("sig_missing99", channels, false)).toBeNull();
    expect(formatSignalChannelArg("Unknown Channel", channels, true)).toBe("Unknown Channel");
    expect(formatSignalChannelArg("", channels, true)).toBeNull();

    // Shared resolution & dropdown option labels for IndicatorSettings
    expect(findSignalChannel("MY WEBHOOK", Object.values(channels))?.channelId).toBe("sig_abcd1234");
    expect(findSignalChannel("sig_abcd1234", Object.values(channels))?.channelId).toBe("sig_abcd1234");
    expect(signalChannelOptionLabel(channels.sig_abcd1234)).toBe("My Webhook");
    expect(signalChannelOptionLabel(channels.sig_dis)).toBe("Paused Feed (Disabled)");
    expect(signalChannelOptionLabel(channels.sig_err)).toBe("Broken Feed (Error)");
    expect(signalChannelOptionLabel(channels.sig_rec)).toBe("WS Feed (Reconnecting)");
    expect(missingSignalChannelLabel("sig_gone", true)).toBe("Deleted channel");
    expect(missingSignalChannelLabel("Missing Feed", true)).toBe("Missing Feed (Not found)");
    expect(missingSignalChannelLabel("sig_gone", false)).toBe("Loading…");
  });

  it("filters display.data_window plots from Legend and shows Select channel prompt only for unbound signal_channel indicators", () => {
    expect(
      visibleLegendPlots(
        [
          { id: "sig_cnt", kind: "plot", title: "Signals", display: "data_window" },
          { id: "hidden", kind: "plot", title: "Hidden", display: "none" },
          { id: "ma", kind: "plot", title: "MA", display: "all" },
          { id: "off", kind: "plot", title: "Off", display: "all" },
        ],
        { off: { visible: false } },
      ).map(m => m.id),
    ).toEqual(["ma"]);

    const genericDef = {
      inputs: [{ id: "channel", title: "Signal channel", type: "signal_channel", default: "" }],
      codeSignalChannels: [],
    };
    const dedicatedDef = {
      inputs: [{ id: "channel", title: "Signal channel", type: "signal_channel", default: "sig_ded1" }],
      codeSignalChannels: [],
    };
    const hardcodedDef = {
      inputs: [{ id: "channel", title: "Signal channel", type: "signal_channel", default: "" }],
      codeSignalChannels: ["sig_hardcoded"],
    };
    expect(needsSignalChannelSelection({ params: { channel: "" } }, genericDef)).toBe(true);
    expect(needsSignalChannelSelection({ params: {} }, genericDef)).toBe(true);
    expect(needsSignalChannelSelection({ params: { channel: "sig_1" } }, genericDef)).toBe(false);
    expect(needsSignalChannelSelection({ params: {} }, dedicatedDef)).toBe(false);
    expect(needsSignalChannelSelection({ params: { channel: "" } }, hardcodedDef)).toBe(false);
  });

  it("keeps historical indicator drawings on signal_channel_degraded and preserves status across normal indicator pushes until recovered or channel changed", async () => {
    let socket: {
      binaryType: string;
      onopen: (() => void) | null;
      onmessage: ((event: { data: string }) => void) | null;
      onerror: (() => void) | null;
      onclose: ((event?: { code?: number; reason?: string }) => void) | null;
      close: ReturnType<typeof vi.fn>;
    } | null = null;
    const pushItem = (item: ChartItem) => {
      socket?.onmessage?.({ data: JSON.stringify(item) });
    };
    const doc = (channel: string): ChartDocument => ({
      id: "c-sig",
      instrument: {
        identityVersion: 1, instrumentId: "i1", venueId: "okx", symbol: "BTC/USDT", displaySymbol: "BTC/USDT",
        marketType: "spot", assetClass: "crypto", calendarId: "24_7", adjustmentEligible: false,
      },
      series: { seriesId: "s1", capability: "ohlcv", timeframe: "1h", priceBasis: "last", adjustment: "raw" },
      chartType: "candles",
      projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
      panes: [{ id: PRICE_PANE, height: 3, collapsed: false }],
      indicators: [{
        id: "ext-1",
        definition: { source: "builtin", id: "external_signals" },
        params: { channel },
        paneId: PRICE_PANE,
        visible: true,
        styles: {},
      }],
      drawings: {},
      comparisons: [],
      display: {},
      layers: [],
    });
    const ctx = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          json: async () => ({
            chartId: "c-sig", revision: 1, document: doc("sig_1"), drawingGroup: "g", canUndo: false, canRedo: false,
          }),
        })),
        websocket: vi.fn(() => {
          socket = { binaryType: "", onopen: null, onmessage: null, onerror: null, onclose: null, close: vi.fn() };
          return socket;
        }),
      },
    } as unknown as ModuleContext;

    openChart(ctx, "c-sig");
    expect(socket).not.toBeNull();
    socket!.onopen?.();
    await Promise.resolve();

    pushItem({ type: "document", revision: 1, document: doc("sig_1"), drawingGroup: "g", canUndo: false, canRedo: false });
    pushItem({
      type: "bars", op: "replace", replay: false,
      time: [1000], closeTime: [2000], open: [10], high: [12], low: [9], close: [11], volume: [5],
    });
    pushItem({
      type: "indicator", instanceId: "ext-1", op: "replace", replay: false,
      meta: [], time: [1000], values: {}, colors: {},
      drawings: {
        lines: [], boxes: [], polylines: [], linefills: [], tables: [],
        labels: [{ id: 1, x: 0, y: 10, text: "BUY", xloc: "bar_index", yloc: "belowbar", color: "#089981FF", style: "label_up", textcolor: "#FFFFFFFF", size: "normal", textalign: "center", tooltip: "Buy signal" }],
      },
    });
    expect(store.getState().charts["c-sig"].feed.indicators.get("ext-1")?.drawings?.labels).toHaveLength(1);

    // Non-fatal degraded status must NOT clear rendered indicator data.
    pushItem({ type: "indicator_error", instanceId: "ext-1", code: "signal_channel_degraded", message: "Signal channel disabled" });
    expect(store.getState().charts["c-sig"].indicatorErrors["ext-1"]).toEqual({
      code: "signal_channel_degraded",
      message: "Signal channel disabled",
      line: undefined,
    });
    expect(store.getState().charts["c-sig"].feed.indicators.get("ext-1")?.drawings?.labels).toHaveLength(1);

    // Normal live indicator update must NOT clear signal_channel_degraded.
    pushItem({
      type: "indicator", instanceId: "ext-1", op: "update", replay: false,
      time: [1000], values: {}, colors: {},
    });
    expect(store.getState().charts["c-sig"].indicatorErrors["ext-1"]?.code).toBe("signal_channel_degraded");

    // Recovery clears degraded state.
    pushItem({ type: "indicator_error", instanceId: "ext-1", code: "signal_channel_ok", message: "" });
    expect(store.getState().charts["c-sig"].indicatorErrors["ext-1"]).toBeUndefined();

    // Changing the indicator's channel param in document also clears degraded state.
    pushItem({ type: "indicator_error", instanceId: "ext-1", code: "signal_channel_degraded", message: "Signal channel deleted" });
    expect(store.getState().charts["c-sig"].indicatorErrors["ext-1"]?.code).toBe("signal_channel_degraded");
    pushItem({ type: "document", revision: 2, document: doc("sig_2"), drawingGroup: "g", canUndo: false, canRedo: false });
    expect(store.getState().charts["c-sig"].indicatorErrors["ext-1"]).toBeUndefined();

    closeChart("c-sig");
  });

  it("keeps External Data active while reloading (null), hides when empty, shows when non-empty, and falls back to Built-in", () => {
    const categories = ["Moving Averages", "Oscillators"];
    // Before async fetch completes (null) -> hidden unless user is already viewing External Data
    expect(visibleIndicatorSections(categories, null)).not.toContain("External Data");
    expect(visibleIndicatorSections(categories, null, "External Data")).toContain("External Data");
    // Empty list -> hidden
    expect(visibleIndicatorSections(categories, [])).not.toContain("External Data");
    // Non-empty list -> shown
    const withExternal = visibleIndicatorSections(categories, [makeDerivedItem()]);
    expect(withExternal).toContain("External Data");
    // Active section stays on External Data while reloading (null), falls back to Built-in only when [] resolves
    expect(resolveIndicatorSection("External Data", null)).toBe("External Data");
    expect(resolveIndicatorSection("External Data", [])).toBe("Built-in");
    expect(resolveIndicatorSection("External Data", [makeDerivedItem()])).toBe("External Data");
    expect(resolveIndicatorSection("Oscillators", [])).toBe("Oscillators");
  });

  it("hit-tests Pine labels with tooltips in reverse z-order and ignores labels without tooltips", () => {
    const set: PineDrawingSet = {
      lines: [],
      boxes: [],
      polylines: [],
      linefills: [],
      tables: [],
      labels: [
        {
          id: 1, x: 5, y: 100, text: "Bottom", xloc: "bar_index", yloc: "price",
          color: "#089981FF", style: "label_center", textcolor: "#FFFFFFFF", size: "normal", textalign: "center",
          tooltip: "First tooltip",
        },
        {
          id: 2, x: 5, y: 100, text: "Top", xloc: "bar_index", yloc: "price",
          color: "#F23645FF", style: "label_center", textcolor: "#FFFFFFFF", size: "normal", textalign: "center",
          tooltip: "Second tooltip",
        },
        {
          id: 3, x: 10, y: 100, text: "NoTip", xloc: "bar_index", yloc: "price",
          color: "#2962FFFF", style: "label_center", textcolor: "#FFFFFFFF", size: "normal", textalign: "center",
        },
      ],
    };
    const drawings = new PineDrawings(set, () => ({ toLogical: (t: number) => t } as never), "sans-serif", false, () => "#fff", () => 0);
    drawings.attached({
      chart: { timeScale: () => ({ logicalToCoordinate: () => 0, options: () => ({ barSpacing: 10 }) }) },
      series: {
        coordinateToPrice: (y: number) => (y === 0 ? 200 : 0),
        priceScale: () => ({ options: () => ({ mode: 0 }) }),
        priceToCoordinate: (p: number) => 200 - p,
        dataByIndex: () => null,
      },
      requestUpdate: () => undefined,
    } as never);

    const ctx2d = {
      save: vi.fn(), restore: vi.fn(), beginPath: vi.fn(), closePath: vi.fn(), stroke: vi.fn(), fill: vi.fn(),
      setLineDash: vi.fn(), roundRect: vi.fn(), fillText: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(),
      measureText: (txt: string) => ({ width: txt.length * 7 }),
      textBaseline: "", strokeStyle: "", fillStyle: "", lineWidth: 1, font: "", textAlign: "",
    };
    const renderer = drawings.paneViews()[0].renderer()!;
    renderer.draw({
      useMediaCoordinateSpace: (cb: (arg: { context: typeof ctx2d; mediaSize: { width: number; height: number } }) => void) =>
        cb({ context: ctx2d, mediaSize: { width: 400, height: 200 } }),
    } as never);

    // At x=50, y=100 (bar 5, price 100 -> y=100): label 2 is drawn after label 1, so reverse z-order hits label 2 first.
    const hit = drawings.hitLabel(50, 100);
    expect(hit?.label.id).toBe(2);
    expect(hit?.tooltip).toBe("Second tooltip");

    // At x=100, y=100 (bar 10, label 3 has no tooltip): returns null.
    expect(drawings.hitLabel(100, 100)).toBeNull();
    // Away from all labels: returns null.
    expect(drawings.hitLabel(5, 5)).toBeNull();
  });

  it("places Pine label tooltips without horizontal right-edge drift or vertical clipping", () => {
    // Rightmost bar: anchor flush to right edge instead of shifting narrow tooltips left by cardW/2.
    const rightEdge = labelTooltipPlacement({ x: 760, top: 240, bottom: 260 }, { top: 0, height: 500 }, 800, 500);
    expect(rightEdge.right).toBe("8px");
    expect(rightEdge.left).toBeUndefined();
    expect(rightEdge.transform).toBe("translateY(-100%)");

    // Middle bar: centered horizontally on hit.x.
    const centered = labelTooltipPlacement({ x: 400, top: 240, bottom: 260 }, { top: 0, height: 500 }, 800, 500);
    expect(centered.left).toBe("400px");
    expect(centered.right).toBeUndefined();
    expect(centered.transform).toBe("translateX(-50%) translateY(-100%)");

    // Label near top (only 84px above, 364px below): flips below instead of clipping above.
    const nearTop = labelTooltipPlacement({ x: 400, top: 100, bottom: 120 }, { top: 0, height: 500 }, 800, 500);
    expect(nearTop.top).toBe("128px");
    expect(nearTop.transform).toBe("translateX(-50%)");
    expect(nearTop.maxHeight).toBe("280px");

    // Label inside a short bottom sub-pane: expands upward into cell space rather than clamping to sub-pane height.
    const subPane = labelTooltipPlacement({ x: 400, top: 40, bottom: 60 }, { top: 380, height: 120 }, 800, 500);
    expect(subPane.top).toBe("412px");
    expect(subPane.transform).toBe("translateX(-50%) translateY(-100%)");
    expect(subPane.maxHeight).toBe("280px");
  });

  it("truncates tall multi-signal and multi-line tooltips gracefully with remaining count and clears hover on feed updates", () => {
    const short = formatLabelTooltip("BUY · BTCUSDT\nPrice: 95000", 280);
    expect(short).toEqual({ text: "BUY · BTCUSDT\nPrice: 95000", hiddenNote: null });

    const blocks = Array.from({ length: 6 }, (_, i) => `BUY #${i + 1}\nPrice: ${95000 + i}\nNote: signal ${i + 1}\nTime: 2026-01-01`).join("\n---\n");
    const truncatedBlocks = formatLabelTooltip(blocks, 200);
    expect(truncatedBlocks.hiddenNote).toMatch(/^\+\d+ more$/);
    expect(truncatedBlocks.text).toContain("BUY #1");
    expect(truncatedBlocks.text).not.toContain("BUY #6");

    const manyLines = Array.from({ length: 25 }, (_, i) => `Line ${i + 1}`).join("\n");
    const truncatedLines = formatLabelTooltip(manyLines, 160);
    expect(truncatedLines.hiddenNote).toMatch(/^\+\d+ more lines$/);
    expect(truncatedLines.text.split("\n").length).toBeLessThan(25);

    // flushFeedBatch clears stale hover tooltip when indicators or bars update.
    store.setState({
      charts: {
        "c-hover": { feed: new ChartFeed() } as unknown as ChartEntry,
      },
    });
    const clearLabelHover = vi.fn();
    const host = {
      chartId: "c-hover",
      view: null,
      document: null,
      futureFor: "",
      calendarAnchoredAt: null,
      barsSeries: "",
      barsTimeframe: "",
      barsInstrument: "",
      barsBrick: false,
      backfilling: false,
      keepCenterAt: null,
      clearKeepCenter: vi.fn(),
      series: { getIndicator: vi.fn(), getComparison: vi.fn(), rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn() },
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      reloadCalendarAnchored: vi.fn(),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
      clearLabelHover,
    } as unknown as FeedFlushHost;
    // Live price ticks (bars, replace=false) and plot-only indicator updates (drawings=false, rebuild=false)
    // must NOT clear an active label hover tooltip.
    const tickBatch = createPendingFeedBatch();
    recordFeedEvent(tickBatch, { kind: "bars", replace: false, from: 10 });
    recordFeedEvent(tickBatch, { kind: "indicator", id: "ema-1", rebuild: false, drawings: false, from: 10 });
    flushFeedBatch(host, tickBatch, null);
    expect(clearLabelHover).not.toHaveBeenCalled();

    // Drawing updates, indicator rebuilds, and full bar replacements DO clear stale hover tooltips.
    const drawBatch = createPendingFeedBatch();
    recordFeedEvent(drawBatch, { kind: "indicator", id: "ext-1", rebuild: false, drawings: true, from: 0 });
    flushFeedBatch(host, drawBatch, null);
    expect(clearLabelHover).toHaveBeenCalledTimes(1);

    const rebuildBatch = createPendingFeedBatch();
    recordFeedEvent(rebuildBatch, { kind: "indicator", id: "ext-1", rebuild: true, drawings: false, from: 0 });
    flushFeedBatch(host, rebuildBatch, null);
    expect(clearLabelHover).toHaveBeenCalledTimes(2);

    const replaceBatch = createPendingFeedBatch();
    recordFeedEvent(replaceBatch, { kind: "bars", replace: true, from: 0 });
    flushFeedBatch(host, replaceBatch, null);
    expect(clearLabelHover).toHaveBeenCalledTimes(3);
  });
});
