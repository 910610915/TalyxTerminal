/* Frontend unit tests for Chart external derived_value integration (UI labels,
   External Data dialog commit payloads, Alert conditions & placeholders, and Legend degradation). */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import type { DerivedCatalogItem } from "../../market/public/ts/types";
import { ChartFeed } from "./feed";
import { derivedOperandLabel, derivedStyleLabel, indicatorDisplayName } from "./indicatorText";
import { IndicatorRow } from "./chart/Legend";
import { addDerivedIndicator, derivedMetaText } from "./panel/IndicatorsDialog";
import { buildAlertPlaceholderGroups } from "./panel/alertPlaceholders";
import { indicatorSources } from "./panel/conditions";
import { store, type ChartEntry } from "./store";
import { PRICE_PANE, type ChartDocument, type Indicator } from "./wire";

function makeDerivedIndicator(overrides: Partial<Indicator> = {}): Indicator {
  return {
    id: "ind-derived-1",
    definition: { source: "derived", id: "assetfeed:sentiment" },
    params: { style: "line", label: "Sentiment", binding: "asset", timeframe: "1d", unit: "score" },
    paneId: "pane-derived-1",
    visible: true,
    styles: {},
    ...overrides,
  };
}

function makeChartEntry(indicator: Indicator, error?: { code: string; message: string }): ChartEntry {
  const feed = new ChartFeed();
  feed.bars = {
    time: [1_700_000_000_000],
    closeTime: [1_700_000_060_000],
    open: [100],
    high: [101],
    low: [99],
    close: [100.5],
    volume: [10],
  };
  feed.loaded = true;
  if (!error) {
    feed.indicators.set(indicator.id, {
      meta: [{ id: "value", kind: "plot", title: "Sentiment", style: "line" }],
      values: { value: [72.5] },
      colors: {},
      drawings: null,
      barIndexOffset: 0,
      behindChart: false,
      noScale: false,
      received: true,
    });
  }
  const doc: ChartDocument = {
    id: "c1",
    instrument: {
      identityVersion: 1,
      instrumentId: "vi1_btc",
      venueId: "okx",
      venueName: "OKX",
      symbol: "BTC/USDT",
      displaySymbol: "BTC/USDT",
      marketType: "spot",
      assetClass: "crypto",
      calendarId: "24_7",
      adjustmentEligible: false,
    },
    series: {
      seriesId: "s1",
      capability: "ohlcv",
      timeframe: "1d",
      priceBasis: "last",
      adjustment: "raw",
    },
    chartType: "candles",
    projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
    panes: [
      { id: PRICE_PANE, height: 3, collapsed: false },
      { id: indicator.paneId, height: 1, collapsed: false },
    ],
    indicators: [indicator],
    drawings: {},
    comparisons: [],
    display: {},
    layers: [],
  };
  return {
    chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g1", canUndo: false, canRedo: false },
    status: { state: "live", problem: null, since: 0 },
    indicatorErrors: error ? { [indicator.id]: error } : {},
    replay: null,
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
  };
}

describe("Chart external derived_value frontend", () => {
  beforeEach(() => {
    store.setState({ charts: {}, catalog: [] });
  });

  it("formats display names, operand labels, and style labels cleanly", () => {
    const ind = makeDerivedIndicator();
    expect(indicatorDisplayName(ind)).toBe("Sentiment");
    expect(indicatorDisplayName(makeDerivedIndicator({ name: "My Custom Sentiment" }))).toBe("My Custom Sentiment");
    expect(indicatorDisplayName(makeDerivedIndicator({ params: {} }))).toBe("assetfeed:sentiment");
    expect(derivedOperandLabel({ source: "derived", id: "assetfeed:sentiment" }, { label: "Sentiment" })).toBe("Sentiment");
    expect(derivedOperandLabel({ source: "derived", id: "assetfeed:sentiment" }, {})).toBe("assetfeed:sentiment");
    expect(derivedStyleLabel("line")).toBe("Line");
    expect(derivedStyleLabel("histogram")).toBe("Histogram");
    expect(derivedStyleLabel("area")).toBe("Area");
  });

  it("commits derived indicator into a dedicated subpane with non-null scalar params only", async () => {
    const ind = makeDerivedIndicator();
    const entry = makeChartEntry(ind);
    store.setState({ charts: { c1: entry } });
    const fetchSpy = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ ...entry.chart, revision: 2 }),
    });
    const ctx = {
      routes: { fetch: fetchSpy },
      workspaceId: "w1",
    } as unknown as ModuleContext;

    const item: DerivedCatalogItem = {
      id: "assetfeed:fear_greed",
      provider: "assetfeed",
      sourceId: "assetfeed",
      sourceName: "AssetFeed",
      key: "fear_greed",
      label: "Fear & Greed",
      unit: null,
      description: "Global index",
      binding: "global",
      defaultStyle: "area",
      periods: ["1d"],
      defaultTimeframe: "1d",
      live: "none",
    };

    expect(derivedMetaText(item)).toBe("Global · AssetFeed");
    expect(derivedMetaText({ ...item, binding: "asset", assetCode: "BTC" })).toBe("BTC · AssetFeed");
    expect(derivedMetaText({ ...item, binding: "instrument" })).toBe("AssetFeed");

    const ok = await addDerivedIndicator(ctx, "c1", item);
    expect(ok).toBe(true);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const body = JSON.parse((fetchSpy.mock.calls[0][1] as RequestInit).body as string) as { commands: { type: string; value: Indicator }[] };
    const added = body.commands[0].value;
    expect(added.definition).toEqual({ source: "derived", id: "assetfeed:fear_greed" });
    expect(added.paneId).not.toBe(PRICE_PANE);
    expect(added.params).toEqual({
      style: "area",
      label: "Fear & Greed",
      binding: "global",
      timeframe: "1d",
    });
    expect("unit" in added.params).toBe(false);
  });

  it("exposes derived indicators in alert condition sources and placeholders even before meta loads", () => {
    const ind = makeDerivedIndicator();
    const entry = makeChartEntry(ind, { code: "symbol_not_covered", message: "No data for this symbol" });
    const sources = indicatorSources(entry, [], true);
    const item = sources.get(`ind:${ind.id}:value`);
    expect(item).toBeDefined();
    expect(item!.label).toBe("Sentiment");
    expect(item!.operand).toEqual({
      kind: "indicator",
      definition: { source: "derived", id: "assetfeed:sentiment" },
      params: ind.params,
      output: "value",
    });

    const groups = buildAlertPlaceholderGroups(
      [{ left: item!.operand, op: "crossing_up", right: { kind: "value", value: 60 } }],
      entry,
      [],
    );
    const plots = groups.find(g => g.id === "plots");
    expect(plots?.items).toEqual([
      { token: '{{plot("Sentiment")}}', secondaryToken: "{{plot_0}}", label: "Sentiment" },
    ]);
  });

  it("renders Legend cleanly for derived indicators: hides source button and distinguishes degradation states", () => {
    const ctx = { workspaceId: "w1", platform: { settings: { open: vi.fn() } } } as unknown as ModuleContext;
    const renderRow = (entry: ChartEntry, ind: Indicator) =>
      renderToStaticMarkup(createElement(IndicatorRow, {
        ctx,
        panelId: "p1",
        chartId: "c1",
        entry,
        indicator: ind,
        arguments: true,
        values: true,
        isCfd: false,
        definition: undefined,
        onSettings: () => undefined,
      }));

    // 1. Healthy derived indicator: shows label and value, hides Source code button
    const indHealthy = makeDerivedIndicator();
    const htmlHealthy = renderRow(makeChartEntry(indHealthy), indHealthy);
    expect(htmlHealthy).toContain("Sentiment");
    expect(htmlHealthy).toContain("72.50");
    expect(htmlHealthy).not.toContain('aria-label="Source code"');

    // 2. Uncovered symbol: quiet muted note, NOT red chart-legend-error
    const indUncovered = makeDerivedIndicator();
    const htmlUncovered = renderRow(
      makeChartEntry(indUncovered, { code: "symbol_not_covered", message: "No data for this symbol" }),
      indUncovered,
    );
    expect(htmlUncovered).toContain("No data for this symbol");
    expect(htmlUncovered).not.toContain("chart-legend-error");

    // 3. Disabled provider vs uninstalled provider: actions render to the right of the error so hover never shifts the error/refresh button
    const indDisabled = makeDerivedIndicator();
    const htmlDisabled = renderRow(
      makeChartEntry(indDisabled, { code: "source_disabled", message: "Provider module disabled" }),
      indDisabled,
    );
    expect(htmlDisabled).toContain("Provider module disabled");
    expect(htmlDisabled).toContain('aria-label="Recalculate"');
    expect(htmlDisabled.indexOf("chart-legend-error-wrap")).toBeLessThan(htmlDisabled.indexOf("chart-legend-actions"));

    const indUninstalled = makeDerivedIndicator();
    const htmlUninstalled = renderRow(
      makeChartEntry(indUninstalled, { code: "source_uninstalled", message: "Provider module not installed" }),
      indUninstalled,
    );
    expect(htmlUninstalled).toContain("Provider module not installed");
    expect(htmlUninstalled).not.toContain('aria-label="Recalculate"');
    expect(htmlUninstalled.indexOf("chart-legend-error-wrap")).toBeLessThan(htmlUninstalled.indexOf("chart-legend-actions"));
  });
});
