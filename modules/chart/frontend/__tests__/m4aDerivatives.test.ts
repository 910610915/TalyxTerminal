/* Unit + real Chromium React DOM tests for Chart Native Derivatives & Liquidation Heatmap:
   capability gating, widen() empty-axis fix, mirrored/stacked axis formatting, dual-channel
   HeatmapPrimitive & dual-instance coexistence, RealizedLiquidationsPrimitive, ChartFeed generic
   status/heatmapGrid protocol, and real mounted <Legend /> & <IndicatorSettings /> DOM verification. */
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import {
  BUILTIN_INDICATOR_REQUIREMENTS,
  isBuiltinIndicatorSupported,
  parseCoverageCapabilities,
} from "../chart/capabilities";
import { isIndicatorInputApplicable, visibleLegendPlots } from "../chart/Legend";
import { ChartFeed } from "../feed";
import type { ChartView } from "../engine/ChartView";
import {
  HeatmapPrimitive,
  bipolarHeatColor,
  buildHeatmapColumns,
  heatColor,
} from "../engine/heatmapPrimitive";
import { IndicatorView, widen, type IndicatorData } from "../engine/indicatorView";
import { dynamicVolumeFormat, formatPrice, formatValue, percentFormat } from "../engine/precision";
import {
  RealizedLiquidationsPrimitive,
  computeRealizedProfileBars,
  defaultRealizedLiqColors,
} from "../engine/realizedLiquidationsPrimitive";
import { displayIndicator, indicatorLabel, indicatorSearchText } from "../indicatorText";
import zhCn from "../../locales/zh-CN.json";
import { indicatorSources } from "../panel/conditions";
import type { ChartEntry } from "../store";
import type { CatalogEntry, RealizedLiquidationRow } from "../wire";

function coverageTable(rows: unknown[][]) {
  return {
    columns: [
      { name: "data", unit: null },
      { name: "timeframe", unit: null },
      { name: "priceBasis", unit: null },
      { name: "source", unit: null },
      { name: "local", unit: null },
      { name: "available", unit: null },
    ],
    rows,
    total: rows.length,
    nextCursor: null,
    meta: [],
  } as Parameters<typeof parseCoverageCapabilities>[0];
}

describe("Chart capability gating for all 5 derivatives indicators", () => {
  it("gates open_interest, funding_rate, liquidation_flow, realized_liquidations, and liquidation_heatmap strictly on capabilities", () => {
    expect(BUILTIN_INDICATOR_REQUIREMENTS.liquidation_flow).toEqual({ capabilities: ["liquidations"] });
    expect(BUILTIN_INDICATOR_REQUIREMENTS.realized_liquidations).toEqual({ capabilities: ["liquidations"] });
    expect(BUILTIN_INDICATOR_REQUIREMENTS.liquidation_heatmap).toEqual({ capabilities: ["open_interest"] });

    const perp = parseCoverageCapabilities(
      coverageTable([
        ["bars", "1m", "last", "binance", null, { earliest: "2020-01-01", live: "realtime" }],
        ["liquidations", "", "last", null, null, { live: "realtime" }],
        ["open_interest", "5m", "last", "binance", null, { earliest: "2020-01-01", live: "poll" }],
        ["funding_rate", "", "last", "binance", null, { earliest: "2020-01-01", live: "realtime" }],
      ]),
      "binance:BTC/USDT:USDT",
    );
    expect(isBuiltinIndicatorSupported("open_interest", perp)).toBe(true);
    expect(isBuiltinIndicatorSupported("funding_rate", perp)).toBe(true);
    expect(isBuiltinIndicatorSupported("liquidation_flow", perp)).toBe(true);
    expect(isBuiltinIndicatorSupported("realized_liquidations", perp)).toBe(true);
    expect(isBuiltinIndicatorSupported("liquidation_heatmap", perp)).toBe(true);

    const stock = parseCoverageCapabilities(
      coverageTable([
        ["bars", "1d", "last", "yahoo", null, { earliest: "2020-01-01", live: "delayed" }],
        ["liquidations", "", "last", null, null, { live: "none" }],
      ]),
      "us:AAPL",
    );
    expect(isBuiltinIndicatorSupported("open_interest", stock)).toBe(false);
    expect(isBuiltinIndicatorSupported("funding_rate", stock)).toBe(false);
    expect(isBuiltinIndicatorSupported("liquidation_flow", stock)).toBe(false);
    expect(isBuiltinIndicatorSupported("realized_liquidations", stock)).toBe(false);
    expect(isBuiltinIndicatorSupported("liquidation_heatmap", stock)).toBe(false);

    const spot = parseCoverageCapabilities(
      coverageTable([
        ["bars", "1m", "last", "binance", null, { earliest: "2020-01-01", live: "realtime" }],
        ["order_book", "1m", "last", "binance", null, { live: "realtime" }],
      ]),
      "binance:BTC/USDT",
    );
    expect(isBuiltinIndicatorSupported("liquidation_heatmap", spot)).toBe(false);
    expect(isBuiltinIndicatorSupported("liquidation_flow", spot)).toBe(false);
    expect(isBuiltinIndicatorSupported("realized_liquidations", spot)).toBe(false);
  });
});

describe("Empty subpane autoscale (CH-C4) & mirrored/stacked axis formatting (CH-H1)", () => {
  it("widen(null, {min:0, max:0}) returns null so empty subpanes never force degenerate 0/0/0 ticks", () => {
    expect(widen(null, { min: 0, max: 0 })).toBeNull();
    expect(widen({ priceRange: { minValue: 0, maxValue: 0 } }, { min: 0, max: 0 })).toEqual({
      priceRange: { minValue: 0, maxValue: 1 },
    });
    expect(widen({ priceRange: { minValue: -100, maxValue: 250 } }, { min: 0, max: 0 })).toEqual({
      priceRange: { minValue: -100, maxValue: 250 },
    });
    expect(widen({ priceRange: { minValue: 10, maxValue: 20 } }, { min: 0, max: 0 })).toEqual({
      priceRange: { minValue: 0, maxValue: 20 },
    });
  });

  it("dynamicVolumeFormat with abs=true formats negative mirrored liquidation bars as positive USD magnitudes", () => {
    const fmt = dynamicVolumeFormat(() => ({ min: -500_000, max: 500_000 }), 1, { abs: true });
    expect(fmt.formatter(-250_000)).toBe("250.00K");
    expect(fmt.formatter(250_000)).toBe("250.00K");
    expect(formatPrice(-0.00001, 4)).toBe("0.0000");
  });
});

describe("RealizedLiquidationsPrimitive layout geometry", () => {
  const priceToY = (price: number) => 400 - (price - 50_000) * 2;
  const rows: RealizedLiquidationRow[] = [
    { priceLow: 50_000, priceHigh: 50_010, priceMid: 50_005, longUsd: 60_000, shortUsd: 40_000 },
    { priceLow: 50_050, priceHigh: 50_060, priceMid: 50_055, longUsd: 0, shortUsd: 50_000 },
  ];

  it("docks left and right cleanly without overlapping long/short segments", () => {
    const leftRects = computeRealizedProfileBars(rows, {
      mediaWidth: 800, mediaHeight: 500, dock: "left", widthRatio: 0.2, priceToY,
    });
    expect(leftRects).toHaveLength(3);
    expect(leftRects[0].side).toBe("long");
    expect(leftRects[0].x).toBe(0);
    expect(leftRects[0].width).toBeCloseTo(96, 5);
    expect(leftRects[1].side).toBe("short");
    expect(leftRects[1].x).toBeCloseTo(96, 5);
    expect(leftRects[1].width).toBeCloseTo(64, 5);

    const rightRects = computeRealizedProfileBars(rows, {
      mediaWidth: 800, mediaHeight: 500, dock: "right", widthRatio: 0.2, priceToY,
    });
    expect(rightRects).toHaveLength(3);
    expect(rightRects[0].x).toBeCloseTo(800 - 160, 5);
    expect(rightRects[1].x + rightRects[1].width).toBeCloseTo(800, 5);
  });
});

describe("HeatmapPrimitive dual-channel bipolar/intensity rendering & backward compat", () => {
  const colors = {
    background: "#0B0E11",
    text: "#EAECEF",
    grid: "#1E2329",
    border: "#2B3139",
    crosshair: "#848E9C",
    up: "#26A69A",
    down: "#EF5350",
    borderUp: "#26A69A",
    borderDown: "#EF5350",
    wickUp: "#26A69A",
    wickDown: "#EF5350",
    clear: "rgba(0,0,0,0)",
    series: ["#2962FF"],
  };

  it("normalizes dual-channel longQty/shortQty independently and computes bipolar vs intensity colors", () => {
    const prim = new HeatmapPrimitive(colors);
    prim.setDualChannelGrid({
      colorMode: "bipolar",
      priceStep: 100,
      columns: [
        {
          time: 1_700_000_000_000,
          levels: [
            { price: 49_000, longQty: 1_000_000, shortQty: 0 },
            { price: 51_000, longQty: 0, shortQty: 250_000 },
          ],
        },
      ],
    });
    expect(prim.snapshotCount()).toBe(1);
    expect(prim.currentColorMode()).toBe("bipolar");
    const p95 = prim.channelP95();
    expect(p95.long).toBeGreaterThan(p95.short);

    // Bipolar ramp: long cluster is warm red/orange (R > B), short cluster is cyan/teal (B > R)
    // and restrained translucent alpha (<= 0.44 dark / <= 0.36 light) so candlesticks & legend remain crisp.
    const alphaOf = (rgba: string) => Number(/rgba\(\d+,\d+,\d+,([\d.]+)\)/.exec(rgba)?.[1] ?? NaN);
    const longCol = bipolarHeatColor(0.8, 0.0, true);
    const shortCol = bipolarHeatColor(0.0, 0.8, true);
    expect(longCol).toMatch(/^rgba\(2[2-5]\d,/);
    expect(shortCol).toMatch(/^rgba\([2-6]\d,2\d\d,2\d\d,/);
    expect(bipolarHeatColor(0.01, 0.01, true)).toBe("transparent");
    expect(alphaOf(bipolarHeatColor(1.0, 0.0, true))).toBeLessThanOrEqual(0.45);
    expect(alphaOf(bipolarHeatColor(0.0, 1.0, true))).toBeLessThanOrEqual(0.45);
    expect(alphaOf(bipolarHeatColor(1.0, 0.0, false))).toBeLessThanOrEqual(0.36);
    expect(alphaOf(bipolarHeatColor(0.3, 0.0, true))).toBeLessThan(0.16);
    expect(heatColor(0.8, true)).toMatch(/^rgba\(/);
    expect(alphaOf(heatColor(1.0, true))).toBeLessThanOrEqual(0.46);
    expect(alphaOf(heatColor(1.0, false))).toBeLessThanOrEqual(0.36);

    // Zoomed-out bucketing preserves dual-channel longQty & shortQty peaks
    const bucketed = buildHeatmapColumns(
      [
        { entry: { snap: { time: 1, levels: [{ price: 49_000, longQty: 100, shortQty: 0 }] }, inferredStep: 100 }, x: 10 },
        { entry: { snap: { time: 2, levels: [{ price: 49_000, longQty: 250, shortQty: 40 }] }, inferredStep: 100 }, x: 10.5 },
      ],
      1,
      800,
    );
    expect(bucketed).toHaveLength(1);
    expect(bucketed[0].levels[0]).toMatchObject({ price: 49_000, longQty: 250, shortQty: 40 });
  });
});

describe("ChartFeed generic indicator status & heatmapGrid protocol", () => {
  it("stores and clears statusText, statusDetail, remedy, profileRows, and heatmapGrid", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_700_000_000_000],
      closeTime: [1_700_000_300_000],
      open: [50_000],
      high: [50_100],
      low: [49_900],
      close: [50_050],
      volume: [10],
      priceFormat: { precision: 2, minMove: 0.5 },
    });
    const events: unknown[] = [];
    feed.listen(ev => events.push(ev));

    const remedy = {
      label: "Configure data sources",
      action: "platform.panels.open_target",
      input: { module: "market", panelType: "main", objectId: "source" },
    };
    feed.takeIndicator({
      type: "indicator",
      instanceId: "lh-1",
      op: "replace",
      replay: false,
      meta: [],
      time: [],
      values: {},
      colors: {},
      behindChart: true,
      noScale: false,
      statusText: "Partial coverage",
      statusDetail: "Detailed hover note",
      remedy,
      heatmapGrid: {
        colorMode: "bipolar",
        priceStep: 100,
        columns: [{ time: 1_700_000_000_000, levels: [{ price: 49_000, longQty: 5000, shortQty: 0 }] }],
      },
    });

    const data = feed.indicators.get("lh-1");
    expect(data?.statusText).toBe("Partial coverage");
    expect(data?.statusDetail).toBe("Detailed hover note");
    expect(data?.remedy).toEqual(remedy);
    expect(data?.heatmapGrid?.columns).toHaveLength(1);
    expect(events[0]).toMatchObject({ kind: "indicator", id: "lh-1", heatmap: true });

    feed.clearIndicator("lh-1");
    expect(feed.indicators.get("lh-1")?.statusText).toBeNull();
    expect(feed.indicators.get("lh-1")?.statusDetail).toBeNull();
    expect(feed.indicators.get("lh-1")?.remedy).toBeNull();
    expect(feed.indicators.get("lh-1")?.heatmapGrid).toBeNull();
  });

  it("handles indicator op='splice' cleanly overwriting T_last without duplicate entries", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_700_000_000_000, 1_700_000_300_000],
      closeTime: [1_700_000_300_000, 1_700_000_600_000],
      open: [50_000, 50_100],
      high: [50_200, 50_300],
      low: [49_900, 50_000],
      close: [50_100, 50_200],
      volume: [10, 12],
      priceFormat: { precision: 2, minMove: 0.5 },
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "oi-splice",
      op: "replace",
      replay: false,
      meta: [{ id: "Open Interest (close)", kind: "plot", title: "Open Interest", style: "line" }],
      time: [1_700_000_000_000, 1_700_000_300_000],
      values: { "Open Interest (close)": [100, 110] },
      colors: { "Open Interest (close)": ["#26A69AFF", "#26A69AFF"] },
      behindChart: false,
      noScale: false,
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "oi-splice",
      op: "splice",
      start: 1,
      replay: false,
      time: [1_700_000_300_000],
      values: { "Open Interest (close)": [135] },
      colors: { "Open Interest (close)": ["#26A69AFF"] },
    });
    expect(feed.indicators.get("oi-splice")?.values["Open Interest (close)"]).toEqual([100, 135]);
  });

  it("indicatorSources() exposes all 4 OHLC outputs for candle-mode open_interest and hides visual-only indicators", () => {
    const feed = new ChartFeed();
    feed.takeIndicator({
      type: "indicator",
      instanceId: "oi-candle",
      op: "replace",
      replay: false,
      meta: [{ id: "Open Interest", kind: "candle", title: "Open Interest", color: "#26A69AFF", dynamic: true, format: "volume" }],
      time: [1_700_000_000_000],
      values: {
        "Open Interest (open)": [100],
        "Open Interest (high)": [120],
        "Open Interest (low)": [90],
        "Open Interest (close)": [115],
      },
      colors: {},
      behindChart: false,
      noScale: false,
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "oi-line",
      op: "replace",
      replay: false,
      meta: [{ id: "Open Interest (close)", kind: "plot", title: "Open Interest", style: "line" }],
      time: [1_700_000_000_000],
      values: { "Open Interest (close)": [115] },
      colors: {},
      behindChart: false,
      noScale: false,
    });
    feed.takeIndicator({
      type: "indicator",
      instanceId: "lh-vis",
      op: "replace",
      replay: false,
      meta: [],
      time: [],
      values: {},
      colors: {},
      behindChart: true,
      noScale: false,
    });
    const catalog: CatalogEntry[] = [
      {
        source: "builtin", id: "open_interest", title: "Open Interest", shortTitle: "OI",
        description: "", category: "Derivatives", overlay: false, visibleRange: false,
        alertConditions: [], inputs: [], digest: "native:open_interest:1", error: null, line: null,
      },
      {
        source: "builtin", id: "liquidation_heatmap", title: "Liquidation Heatmap", shortTitle: "Liq Heat",
        description: "", category: "Derivatives", overlay: true, visibleRange: false,
        alertConditions: [], inputs: [], digest: "native:liquidation_heatmap:1", error: null, line: null,
      },
      {
        source: "builtin", id: "realized_liquidations", title: "Realized Liquidations", shortTitle: "Liq Profile",
        description: "", category: "Derivatives", overlay: true, visibleRange: true,
        alertConditions: [], inputs: [], digest: "native:realized_liquidations:1", error: null, line: null,
      },
    ];
    const entry = {
      feed,
      chart: {
        chartId: "c1",
        revision: 1,
        drawingGroup: "g1",
        canUndo: false,
        canRedo: false,
        document: {
          indicators: [
            { id: "oi-candle", definition: { source: "builtin", id: "open_interest" }, paneId: "p1", params: { scope: "venue", unit: "auto" }, visible: true, styles: {} },
            { id: "oi-line", definition: { source: "builtin", id: "open_interest" }, paneId: "p2", params: { scope: "aggregated", unit: "auto" }, visible: true, styles: {} },
            { id: "lh-vis", definition: { source: "builtin", id: "liquidation_heatmap" }, paneId: "price", params: {}, visible: true, styles: {} },
            { id: "rl-vis", definition: { source: "builtin", id: "realized_liquidations" }, paneId: "price", params: {}, visible: true, styles: {} },
          ],
        },
      },
    } as unknown as ChartEntry;

    const sources = indicatorSources(entry, catalog, true);
    const candleOutputs = [...sources.entries()]
      .filter(([k]) => k.startsWith("ind:oi-candle:"))
      .map(([, v]) => (v.operand.kind === "indicator" ? v.operand.output : ""));
    expect(candleOutputs).toEqual([
      "Open Interest (close)",
      "Open Interest (open)",
      "Open Interest (high)",
      "Open Interest (low)",
    ]);
    const lineOutputs = [...sources.entries()]
      .filter(([k]) => k.startsWith("ind:oi-line:"))
      .map(([, v]) => (v.operand.kind === "indicator" ? v.operand.output : ""));
    expect(lineOutputs).toEqual(["Open Interest (close)"]);
    expect([...sources.keys()].some(k => k.includes("lh-vis") || k.includes("rl-vis"))).toBe(false);
  });

  it("localizes liquidation_heatmap and open_interest catalog entries cleanly", () => {
    const lhEntry: CatalogEntry = {
      source: "builtin",
      id: "liquidation_heatmap",
      title: "Liquidation Heatmap",
      shortTitle: "Liq Heat",
      description: "desc",
      category: "Derivatives",
      overlay: true,
      visibleRange: false,
      alertConditions: [],
      inputs: [
        { id: "scope", title: "Scope", type: "enum", default: "venue", options: ["venue", "aggregated"] },
        { id: "lookback", title: "Lookback", type: "enum", default: "7d", options: ["24h", "3d", "7d", "30d", "90d"] },
        { id: "color_mode", title: "Color mode", type: "enum", default: "bipolar", options: ["bipolar", "intensity"] },
        { id: "mmr", title: "Maintenance margin", type: "float", default: 0.005 },
      ],
      digest: "native:liquidation_heatmap:abc",
      error: null,
      line: null,
    };
    const displayed = displayIndicator(lhEntry);
    expect(displayed.title).toBe("Liquidation Heatmap");
    expect(indicatorLabel("builtin", "bipolar")).toBe("Bipolar");
    expect(indicatorLabel("builtin", "auto")).toBe("Auto");

    expect(formatValue(4.31, "percent", 2)).toBe("4.31%");
    expect(formatValue(0.0039, "percent", 4)).toBe("0.0039%");
    expect(percentFormat(2).formatter(4.31)).toBe("4.31%");
    expect(percentFormat(4).formatter(0.0039)).toBe("0.0039%");

    // visibleLegendPlots includes candle & line plots while excluding display="none"
    const visible = visibleLegendPlots(
      [
        { id: "Open Interest", kind: "candle", title: "Open Interest" },
        { id: "Hidden", kind: "plot", display: "none" },
      ],
      {},
    );
    expect(visible.map(m => m.id)).toEqual(["Open Interest"]);

    // realized_liquidations hides unused lookbackBars in visible mode and shows it in lookback_bars mode
    const rlInputs = [
      { id: "rangeMode", title: "Range", type: "enum" as const, default: "lookback_bars", options: ["lookback_bars", "visible"] },
      { id: "lookbackBars", title: "Lookback bars", type: "int" as const, default: 200 },
      { id: "rowCount", title: "Rows", type: "int" as const, default: 60 },
    ];
    expect(isIndicatorInputApplicable("lookbackBars", { rangeMode: "visible", lookbackBars: 200 }, rlInputs)).toBe(false);
    expect(isIndicatorInputApplicable("rowCount", { rangeMode: "visible", lookbackBars: 200 }, rlInputs)).toBe(true);
    expect(isIndicatorInputApplicable("lookbackBars", { rangeMode: "lookback_bars", lookbackBars: 200 }, rlInputs)).toBe(true);

    // Unified Chinese term 未平仓合约量 + searchable aliases
    const loc = zhCn as Record<string, string>;
    expect(loc["Open Interest"]).toBe("未平仓合约量");
    expect(loc["OI"]).toBe("未平仓合约量");
    expect(loc["open interest"]).toBe("未平仓合约量");
    const oiSearch = indicatorSearchText({
      source: "builtin", id: "open_interest", title: "未平仓合约量", shortTitle: "未平仓合约量",
      description: "", category: "衍生品", overlay: false, visibleRange: false,
      alertConditions: [], inputs: [], digest: "native:open_interest:1", error: null, line: null,
    });
    expect(oiSearch).toContain("未平仓合约量");
    expect(oiSearch).toContain("未平合约量");
    expect(oiSearch).toContain("持仓量");
    expect(oiSearch.toLowerCase()).toContain("oi");
  });
});

describe("IndicatorView mirrored/stacked labels & dual-instance Heatmap coexistence", () => {
  function makeStubView(barCount = 3) {
    const seriesList: { options: Record<string, unknown>; data: unknown[]; labeled: boolean }[] = [];
    const mainPrimitives: unknown[] = [];
    const makeSeries = (rec: { options: Record<string, unknown>; data: unknown[]; labeled: boolean }, isMain = false) => ({
      options: () => rec.options,
      applyOptions: (o: Record<string, unknown>) => { Object.assign(rec.options, o); },
      setData: (d: unknown[]) => { rec.data = d; },
      update: vi.fn(),
      setSeriesOrder: vi.fn(),
      seriesOrder: () => 0,
      createPriceLine: vi.fn(() => ({ applyOptions: vi.fn() })),
      removePriceLine: vi.fn(),
      attachPrimitive: (p: unknown) => {
        if (isMain) mainPrimitives.push(p);
      },
      detachPrimitive: (p: unknown) => {
        if (isMain) {
          const idx = mainPrimitives.indexOf(p);
          if (idx >= 0) mainPrimitives.splice(idx, 1);
        }
      },
      priceScale: () => ({ applyOptions: vi.fn() }),
    });
    const mainRec = { options: { priceFormat: { type: "price", precision: 2, minMove: 0.01 } }, data: [] as unknown[], labeled: false };
    const mainSeries = makeSeries(mainRec, true);
    const view = {
      main: mainSeries,
      pricePane: 0,
      firstRow: 0,
      font: "sans-serif",
      colors: { background: "#0B0E11", text: "#fff" },
      timeMap: { toLogical: (ms: number) => ms / 60_000 },
      barCount: () => barCount,
      timeAtLogical: (logical: number) => logical * 60_000,
      onWindow: () => () => undefined,
      measure: vi.fn(),
      removeSeries: vi.fn(),
      setBarColors: vi.fn(),
      repaintBars: vi.fn(),
      visibleBars: () => ({ from: 0, to: barCount - 1, following: true, rightMargin: 0 }),
      labels: {
        terminalIndex: () => ({ terminalIndex: barCount - 1, visibleFrom: 0 }),
        attach: (series: unknown) => {
          const idx = seriesList.findIndex(s => s.options === (series as { options(): unknown }).options());
          if (idx >= 0) seriesList[idx].labeled = true;
        },
      },
      scaleUnit: () => ({ value: 1, unitFor: () => 1, join: () => () => undefined }),
      chart: {
        addSeries: (_kind: unknown, options: Record<string, unknown>) => {
          const rec = { options: { ...options }, data: [] as unknown[], labeled: false };
          seriesList.push(rec);
          return makeSeries(rec);
        },
        priceScale: () => ({ applyOptions: vi.fn() }),
        timeScale: () => ({ timeToCoordinate: () => 50, logicalToCoordinate: () => 50 }),
      },
    } as unknown as ChartView;
    return { view, seriesList, mainPrimitives, mainSeries };
  }

  it("omits right-axis label on behind-stacked short_liq and formats mirrored long_liq positively", () => {
    const { view, seriesList } = makeStubView(2);
    const stackedData: IndicatorData = {
      meta: [
        { id: "short_liq", kind: "plot", style: "columns", stackWith: "long_liq", format: "volume", color: "#26A69AFF" },
        { id: "long_liq", kind: "plot", style: "columns", format: "volume", color: "#EF5350FF" },
      ],
      values: { short_liq: [100, 0], long_liq: [300, 200] },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
    };
    const ivStacked = new IndicatorView(view, stackedData, {
      pane: 1, visible: true, styles: {}, palette: [], labels: true,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });
    expect(seriesList[0].data).toEqual([{ time: 0, value: 400 }, { time: 60_000, value: 200 }]);
    expect(seriesList[0].labeled).toBe(false); // stacked short_liq NEVER labels sum as short_liq!
    expect(seriesList[1].labeled).toBe(true);  // long_liq keeps its true label
    ivStacked.dispose();

    const mirrored = makeStubView(2);
    const mirroredData: IndicatorData = {
      meta: [
        { id: "long_liq", kind: "plot", style: "columns", invert: true, format: "volume", color: "#EF5350FF" },
      ],
      values: { long_liq: [250_000, 100_000] },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
    };
    const ivMirrored = new IndicatorView(mirrored.view, mirroredData, {
      pane: 1, visible: true, styles: {}, palette: [], labels: true,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });
    expect(mirrored.seriesList[0].data).toEqual([{ time: 0, value: -250_000 }, { time: 60_000, value: -100_000 }]);
    const fmt = mirrored.seriesList[0].options.priceFormat as { formatter(v: number): string };
    expect(fmt.formatter(-250_000)).toBe("250.00K");
    ivMirrored.dispose();

    // Percent-formatted indicator (funding_rate) formats Y-axis & price labels with '%'
    const pct = makeStubView(2);
    const pctData: IndicatorData = {
      meta: [
        { id: "Funding rate", kind: "plot", style: "columns", format: "percent", precision: 2, color: "#26A69AFF" },
      ],
      values: { "Funding rate": [4.31, -1.25] },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
    };
    const ivPct = new IndicatorView(pct.view, pctData, {
      pane: 1, visible: true, styles: {}, palette: [], labels: true,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });
    const pctFmt = pct.seriesList[0].options.priceFormat as { formatter(v: number): string };
    expect(pctFmt.formatter(4.31)).toBe("4.31%");
    expect(pctFmt.formatter(-1.25)).toBe("-1.25%");
    ivPct.dispose();
  });

  it("mounts liquidityHeatmap and liquidationHeatmap as two independent HeatmapPrimitive instances simultaneously", () => {
    const { view, mainPrimitives, mainSeries } = makeStubView(2);
    // 1. Order-book liquidity heatmap primitive (owned by HeatmapController)
    const liquidityPrim = new HeatmapPrimitive({ background: "#0B0E11" } as never);
    liquidityPrim.configure({ enabled: true, colorMode: "single" });
    liquidityPrim.setSnapshots([{ time: 0, levels: [{ price: 50_000, qty: 100, side: "bid" }] }]);
    mainSeries.attachPrimitive(liquidityPrim);

    // 2. Estimated liquidation heatmap primitive (owned by IndicatorView)
    const lhData: IndicatorData = {
      meta: [],
      values: {},
      colors: {},
      drawings: null,
      behindChart: true,
      noScale: false,
      heatmapGrid: {
        colorMode: "bipolar",
        priceStep: 100,
        columns: [{ time: 0, levels: [{ price: 49_000, longQty: 50_000, shortQty: 0 }] }],
      },
    };
    const iv = new IndicatorView(view, lhData, {
      pane: 0, visible: true, styles: {}, palette: [], labels: false,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });

    // Both independent HeatmapPrimitive instances coexist on mainSeries with ZERO collision!
    const attachedHeatmaps = mainPrimitives.filter(p => p instanceof HeatmapPrimitive) as HeatmapPrimitive[];
    expect(attachedHeatmaps).toHaveLength(2);
    expect(attachedHeatmaps[0]).toBe(liquidityPrim);
    expect(attachedHeatmaps[0].currentColorMode()).toBe("single");
    expect(attachedHeatmaps[1]).not.toBe(liquidityPrim);
    expect(attachedHeatmaps[1].currentColorMode()).toBe("bipolar");
    expect(attachedHeatmaps[0].snapshotCount()).toBe(1);
    expect(attachedHeatmaps[1].snapshotCount()).toBe(1);

    // Disposing liquidation_heatmap leaves liquidity_heatmap completely untouched!
    iv.dispose();
    expect(mainPrimitives).toEqual([liquidityPrim]);
    expect(liquidityPrim.snapshotCount()).toBe(1);
  });

  it("resolves RealizedLiquidationsPrimitive theme tokens and profileColors overrides", () => {
    let upColor = "#00AA55";
    let downColor = "#DD2233";
    vi.stubGlobal("document", { documentElement: {} });
    vi.stubGlobal("getComputedStyle", () => ({
      getPropertyValue: (name: string) => (name === "--tx-up" ? upColor : name === "--tx-down" ? downColor : ""),
    }));
    try {
      expect(defaultRealizedLiqColors()).toEqual({
        longColor: "rgba(221, 34, 51, 0.7)",
        shortColor: "rgba(0, 170, 85, 0.7)",
      });
      const { view, mainPrimitives } = makeStubView(2);
      const data: IndicatorData = {
        meta: [],
        values: {},
        colors: {},
        drawings: null,
        behindChart: true,
        noScale: false,
        profileRows: [{ priceLow: 100, priceHigh: 101, priceMid: 100.5, longUsd: 500, shortUsd: 300 }],
        profileDock: "left",
        profileColors: { long: "#FF0000FF", short: "#0000FFFF" },
      };
      const iv = new IndicatorView(view, data, {
        pane: 0, visible: true, styles: {}, palette: [], labels: false,
        format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
      });
      const prim = mainPrimitives.find(p => p instanceof RealizedLiquidationsPrimitive) as RealizedLiquidationsPrimitive;
      expect(prim.resolvedColors()).toEqual({
        longColor: "rgba(255, 0, 0, 1)",
        shortColor: "rgba(0, 0, 255, 1)",
      });
      iv.dispose();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

// ── Real Chromium React DOM mount tests for <Legend /> & <IndicatorSettings /> ──

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const chartFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/chart/frontend`;

describe("Real Chromium React DOM: Legend & IndicatorSettings boundary and UI compliance", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const harnessHtml = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import { chartStyles } from "${chartFs}/styles.ts";
    import { ChartFeed } from "${chartFs}/feed.ts";
    import { store } from "${chartFs}/store.ts";
    import { Legend } from "${chartFs}/chart/Legend.tsx";
    import { IndicatorSettings } from "${chartFs}/panel/IndicatorSettings.tsx";

    const styleEl = document.createElement("style");
    styleEl.textContent = "html,body,#root{margin:0;padding:0;width:900px;height:600px;position:relative;}" + chartStyles;
    document.head.appendChild(styleEl);

    const actionCalls = [];
    const commitCalls = [];
    window.__actionCalls = actionCalls;
    window.__commitCalls = commitCalls;

    const ctx = {
      actions: {
        call: async (action, input) => { actionCalls.push({ action, input }); return {}; },
      },
      routes: {
        fetch: async (path, init) => {
          const body = init?.body ? JSON.parse(init.body) : null;
          if (path === "/charts/commit") {
            commitCalls.push(body);
            const cur = store.getState().charts["c1"].chart;
            const nextDoc = JSON.parse(JSON.stringify(cur.document));
            for (const cmd of body.commands ?? []) {
              if (cmd.type === "indicator.update") {
                const target = nextDoc.indicators.find(i => i.id === cmd.id);
                if (target) {
                  if (cmd.patch.params) target.params = cmd.patch.params;
                  if (cmd.patch.styles) target.styles = cmd.patch.styles;
                }
              }
            }
            const nextChart = { ...cur, revision: cur.revision + 1, document: nextDoc };
            store.setState(s => ({ charts: { ...s.charts, c1: { ...s.charts.c1, chart: nextChart } } }));
            return { ok: true, json: async () => ({ ...nextChart, syncedCharts: [] }) };
          }
          return { ok: true, json: async () => ({}) };
        },
      },
      platform: { settings: { open: async () => undefined } },
    };

    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [1_700_000_000_000, 1_700_000_300_000],
      closeTime: [1_700_000_300_000, 1_700_000_600_000],
      open: [50000, 50100], high: [50200, 50300], low: [49900, 50000], close: [50100, 50250], volume: [100, 120],
      priceFormat: { precision: 2, minMove: 0.5 },
    });

    // Open interest in candle mode + hidden display=none plot (to verify Style tab filters display=none and Legend shows close value)
    feed.takeIndicator({
      type: "indicator", instanceId: "oi-1", op: "replace", replay: false,
      meta: [
        { id: "Open Interest", kind: "candle", title: "Open Interest", color: "#26A69AFF", dynamic: true, format: "volume" },
        { id: "Open Interest (close)", kind: "plot", title: "Open Interest", display: "none", color: "#26A69AFF", format: "volume" },
      ],
      time: [1_700_000_000_000, 1_700_000_300_000],
      values: {
        "Open Interest (open)": [1000, 1200],
        "Open Interest (high)": [1300, 1500],
        "Open Interest (low)": [950, 1150],
        "Open Interest (close)": [1200, 1450],
      },
      colors: { "Open Interest": [["#26A69AFF", "#26A69AFF", "#26A69AFF"], ["#26A69AFF", "#26A69AFF", "#26A69AFF"]] },
      behindChart: false, noScale: false,
    });

    // Liquidation flow with generic statusText + statusDetail + generic ProblemRemedy
    feed.takeIndicator({
      type: "indicator", instanceId: "lf-1", op: "replace", replay: false,
      meta: [
        { id: "short_liq", kind: "plot", title: "Short liquidations", style: "columns", color: "#26A69AFF", format: "volume" },
        { id: "long_liq", kind: "plot", title: "Long liquidations", style: "columns", color: "#EF5350FF", format: "volume", invert: true },
      ],
      time: [1_700_000_000_000, 1_700_000_300_000],
      values: { short_liq: [10000, 20000], long_liq: [5000, 15000] },
      colors: {},
      behindChart: false, noScale: false,
      statusText: "Live only · no historical data",
      statusDetail: "Detailed hover explanation",
      remedy: {
        label: "Configure data sources",
        action: "platform.panels.open_target",
        input: { module: "market", panelType: "main", objectId: "source" },
      },
    });

    // Funding rate with format="percent" (verifies Legend renders 4.31%)
    feed.takeIndicator({
      type: "indicator", instanceId: "fr-1", op: "replace", replay: false,
      meta: [
        { id: "Funding rate", kind: "plot", title: "Funding rate", style: "columns", color: "#26A69AFF", format: "percent", precision: 2 },
      ],
      time: [1_700_000_000_000, 1_700_000_300_000],
      values: { "Funding rate": [3.5, 4.31] },
      colors: {},
      behindChart: false, noScale: false,
    });

    // Realized liquidations in visible mode (verifies Legend omits unused lookbackBars=200)
    feed.takeIndicator({
      type: "indicator", instanceId: "rl-1", op: "replace", replay: false,
      meta: [], time: [], values: {}, colors: {},
      behindChart: true, noScale: false,
      profileRows: [{ priceLow: 50000, priceHigh: 50010, priceMid: 50005, longUsd: 1000, shortUsd: 500 }],
      profileDock: "left",
    });

    const catalog = [
      {
        source: "builtin", id: "open_interest", title: "Open Interest", shortTitle: "OI",
        description: "", category: "Derivatives", overlay: false, visibleRange: false,
        alertConditions: [], digest: "native:open_interest:1", error: null, line: null,
        inputs: [
          { id: "scope", title: "Scope", type: "enum", default: "venue", options: ["venue", "aggregated"] },
          { id: "unit", title: "Unit", type: "enum", default: "auto", options: ["auto", "coin", "usd"] },
        ],
      },
      {
        source: "builtin", id: "liquidation_flow", title: "Liquidation Flow", shortTitle: "Liq Flow",
        description: "", category: "Derivatives", overlay: false, visibleRange: false,
        alertConditions: [], digest: "native:liquidation_flow:1", error: null, line: null,
        inputs: [
          { id: "scope", title: "Scope", type: "enum", default: "venue", options: ["venue", "aggregated"] },
          { id: "layout", title: "Bar layout", type: "enum", default: "mirrored", options: ["mirrored", "stacked"] },
        ],
      },
      {
        source: "builtin", id: "funding_rate", title: "Funding Rate", shortTitle: "Funding",
        description: "", category: "Derivatives", overlay: false, visibleRange: false,
        alertConditions: [], digest: "native:funding_rate:1", error: null, line: null,
        inputs: [
          { id: "scope", title: "Scope", type: "enum", default: "venue", options: ["venue", "aggregated"] },
          { id: "display", title: "Display", type: "enum", default: "8h", options: ["interval", "8h", "annual"] },
        ],
      },
      {
        source: "builtin", id: "realized_liquidations", title: "Realized Liquidations", shortTitle: "Liq Profile",
        description: "", category: "Derivatives", overlay: true, visibleRange: true,
        alertConditions: [], digest: "native:realized_liquidations:1", error: null, line: null,
        inputs: [
          { id: "rangeMode", title: "Range", type: "enum", default: "lookback_bars", options: ["lookback_bars", "visible"] },
          { id: "lookbackBars", title: "Lookback bars", type: "int", default: 200 },
          { id: "rowCount", title: "Rows", type: "int", default: 60 },
          { id: "dock", title: "Dock", type: "enum", default: "left", options: ["left", "right"] },
        ],
      },
    ];

    const doc = {
      id: "c1",
      instrument: {
        identityVersion: 2, instrumentId: "binance:BTC/USDT:USDT", venueId: "binance", venueName: "Binance",
        symbol: "BTC/USDT:USDT", displaySymbol: "BTC/USDT:USDT", marketType: "swap", assetClass: "crypto",
        calendarId: "24_7", adjustmentEligible: false,
      },
      series: {
        identityVersion: 1, seriesId: "s1", instrumentId: "binance:BTC/USDT:USDT", capability: "ohlcv",
        timeframe: "5m", priceBasis: "last", sessionScope: "continuous", adjustment: "not_applicable",
        adjustmentAnchor: null, importId: null,
      },
      chartType: "candles", projection: {},
      panes: [
        { id: "price", height: 3, collapsed: false },
        { id: "pane-oi", height: 1, collapsed: false },
        { id: "pane-lf", height: 1, collapsed: false },
        { id: "pane-fr", height: 1, collapsed: false },
      ],
      indicators: [
        { id: "oi-1", definition: { source: "builtin", id: "open_interest" }, paneId: "pane-oi", params: { scope: "venue", unit: "auto" }, visible: true, styles: {} },
        { id: "lf-1", definition: { source: "builtin", id: "liquidation_flow" }, paneId: "pane-lf", params: { scope: "venue", layout: "mirrored" }, visible: true, styles: {} },
        { id: "fr-1", definition: { source: "builtin", id: "funding_rate" }, paneId: "pane-fr", params: { scope: "aggregated", display: "annual" }, visible: true, styles: {} },
        { id: "rl-1", definition: { source: "builtin", id: "realized_liquidations" }, paneId: "price", params: { rangeMode: "visible", lookbackBars: 200, rowCount: 60, dock: "left" }, visible: true, styles: {} },
      ],
      comparisons: [], drawings: {}, display: {}, layers: [],
    };

    store.setState({
      catalog,
      catalogStatus: "ready",
      catalogError: null,
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc },
          status: { state: "live", problem: null, since: Date.now() },
          indicatorErrors: {}, replay: null, error: null, feed, selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        },
      },
    });

    const rects = new Map([
      ["price", { top: 0, height: 220 }],
      ["pane-oi", { top: 225, height: 110 }],
      ["pane-lf", { top: 340, height: 110 }],
      ["pane-fr", { top: 455, height: 110 }],
    ]);

    function Harness() {
      const [settingsId, setSettingsId] = React.useState(null);
      window.__openSettings = setSettingsId;
      return React.createElement(
        TxRoot, null,
        React.createElement(TxTooltipProvider, null,
          React.createElement(TxToastProvider, null,
            React.createElement(Legend, { ctx, panelId: "p1", chartId: "c1", onIndicatorSettings: setSettingsId, rects }),
            settingsId ? React.createElement(IndicatorSettings, { ctx, panelId: "p1", chartId: "c1", indicatorId: settingsId }) : null,
          ),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "talyx-chart-m4-vite-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      optimizeDeps: { entries: [] },
      cacheDir,
      server: { port: 0, host: "127.0.0.1", fs: { allow: [repoRoot] } },
      logLevel: "silent",
      plugins: [
        {
          name: "m4-derivatives-fixture",
          configureServer(srv) {
            srv.middlewares.use("/__m4_fixture.html", (_req, res, next) => {
              void srv.transformIndexHtml("/__m4_fixture.html", `<!doctype html><html><body>${harnessHtml}</body></html>`).then(
                html => {
                  res.statusCode = 200;
                  res.setHeader("Content-Type", "text/html; charset=utf-8");
                  res.end(html);
                },
                next,
              );
            });
          },
        },
      ],
    });
    await server.listen();
    const addr = server.httpServer?.address();
    if (!addr || typeof addr === "string") throw new Error("Failed to bind Vite test server");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext({ viewport: { width: 1024, height: 700 } });
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    if (cacheDir) {
      try {
        rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
      } catch {
        // Ignore temporary Windows handle lock during cleanup
      }
    }
  }, 60_000);

  it("renders inline statusText + generic remedy with ZERO (i) icon, ZERO bordered notice banner, OI close value, single Style row, and clean resetParams", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(`pageerror: ${err.message}`));
    page.on("console", msg => {
      if (msg.type() === "error") errors.push(`console.error: ${msg.text()}`);
    });

    await page.goto(`${origin}/__m4_fixture.html`, { waitUntil: "commit", timeout: 60_000 });
    try {
      await page.waitForSelector(".chart-legend-indicator", { timeout: 60_000 });
    } catch (err) {
      throw new Error(`Fixture failed to mount: ${errors.join(" | ")} (${String(err)})`);
    }

    // 1. ZERO (i) provenance icon and ZERO bordered .chart-indicator-notice banner anywhere in DOM!
    expect(await page.locator(".chart-ind-info-btn").count()).toBe(0);
    expect(await page.locator(".chart-indicator-notice").count()).toBe(0);

    // 2. Open Interest candle renders its close value ("1.45K") in Legend and uses unified title + arguments!
    const oiRow = page.locator(".chart-legend-indicator").filter({ hasText: "OI" }).first();
    const oiText = await oiRow.innerText();
    expect(oiText).toContain("1.45K");
    expect(oiText).not.toContain("· Binance");

    // 2b. Funding rate with format="percent" displays '%' in Legend ("4.31%")
    const frRow = page.locator(".chart-legend-indicator").filter({ hasText: "Funding" }).first();
    const frText = await frRow.innerText();
    expect(frText).toContain("4.31%");

    // 2c. Realized Liquidations in visible mode omits unused lookbackBars ("200") in Legend!
    const rlRow = page.locator(".chart-legend-indicator").filter({ hasText: "Liq Profile" }).first();
    const rlText = await rlRow.innerText();
    expect(rlText).toContain("Visible range");
    expect(rlText).toContain("60");
    expect(rlText).not.toContain("200");

    // 3. Liquidation Flow renders inline muted statusText with title=statusDetail + quiet borderless remedy button!
    const lfRow = page.locator(".chart-legend-indicator").filter({ hasText: "Liq Flow" }).first();
    const statusNote = lfRow.locator(".chart-muted.chart-of-note").filter({ hasText: "Live only · no historical data" });
    expect(await statusNote.count()).toBe(1);
    expect(await statusNote.getAttribute("title")).toBe("Detailed hover explanation");

    const remedyBtn = lfRow.locator("button", { hasText: "Configure data sources" });
    expect(await remedyBtn.count()).toBe(1);
    await remedyBtn.click();
    await page.waitForTimeout(50);
    const actionCalls = await page.evaluate(() => (window as unknown as { __actionCalls: unknown[] }).__actionCalls);
    expect(actionCalls).toContainEqual({
      action: "platform.panels.open_target",
      input: { module: "market", panelType: "main", objectId: "source" },
    });

    // 4. Open IndicatorSettings for open_interest:
    await page.evaluate(() => (window as unknown as { __openSettings(id: string): void }).__openSettings("oi-1"));
    await page.getByRole("tab", { name: "Style" }).waitFor({ timeout: 5_000 });
    //    (a) Style tab filters out display="none" -> strictly 1 row (no duplicate Open Interest row!)
    await page.getByRole("tab", { name: "Style" }).click();
    await page.waitForSelector(".chart-style-row");
    expect(await page.locator(".chart-style-row").count()).toBe(1);

    //    (b) Inputs tab: changing scope -> aggregated leaves unit="auto" (declarative, zero special-casing!),
    //        and Reset settings clears draftParamsRef so subsequent edits don't resurrect pre-reset values!
    await page.getByRole("tab", { name: "Inputs" }).click();
    const scopeSelect = page.getByRole("combobox", { name: "Scope" });
    const unitSelect = page.getByRole("combobox", { name: "Unit" });
    await scopeSelect.selectOption("aggregated");
    await page.waitForTimeout(50);
    expect(await unitSelect.inputValue()).toBe("auto");

    // Change unit to "coin", then trigger Defaults -> Reset settings, then change scope back -> unit must stay "auto" (not resurrect "coin"!)
    await unitSelect.selectOption("coin");
    await page.waitForTimeout(50);
    await page.getByRole("button", { name: "Defaults" }).click();
    await page.getByRole("menuitem", { name: "Reset settings" }).click();
    await page.waitForTimeout(50);
    expect(await scopeSelect.inputValue()).toBe("venue");
    expect(await unitSelect.inputValue()).toBe("auto");
    await scopeSelect.selectOption("aggregated");
    await page.waitForTimeout(50);
    expect(await unitSelect.inputValue()).toBe("auto");

    expect(errors).toEqual([]);
    await page.close();
  }, 90_000);
});
