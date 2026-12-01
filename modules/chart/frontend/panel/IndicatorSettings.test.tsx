import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartFeed } from "../feed";
import { store, type ChartEntry } from "../store";
import type { ChartState } from "../wire";
import { IndicatorSettings, InputControl } from "./IndicatorSettings";

afterEach(() => {
  store.setState({ charts: {}, catalog: null, overlays: {} });
});

describe("IndicatorSettings", () => {
  it("renders without throwing when the indicator has no feed output yet and keeps store selectors referentially stable", () => {
    const chart = {
      chartId: "c1",
      revision: 1,
      drawingGroup: "g",
      canUndo: false,
      canRedo: false,
      document: {
        id: "c1",
        instrument: { instrumentId: "okx:BTC/USDT", displaySymbol: "BTCUSDT", venueId: "okx" },
        series: { seriesId: "s1", timeframe: "1h" },
        chartType: "candles",
        projection: {},
        panes: [{ id: "price", height: 3, collapsed: false }],
        indicators: [{ id: "ind-1", definition: { source: "user", id: "ytl.py" }, params: { period: 14 }, paneId: "price", visible: true, styles: {} }],
        drawings: {},
        comparisons: [],
        display: {},
        layers: [],
      },
    } as unknown as ChartState;
    store.setState({
      charts: { c1: { chart, feed: new ChartFeed(), status: null, indicatorErrors: {}, replay: null, error: null, hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC", atStart: false, autoScale: true } as ChartEntry },
      catalog: [{ source: "user", id: "ytl.py", title: "YTL Indicator", shortTitle: "YTL", description: "", category: "Other", overlay: true, digest: "d", inputs: [{ id: "period", title: "Period", type: "int", default: 14 }], alertConditions: [], visibleRange: false }],
    });
    expect(() => renderToStaticMarkup(createElement(IndicatorSettings, { ctx: {} as ModuleContext, panelId: "p1", chartId: "c1", indicatorId: "ind-1" }))).not.toThrow();
    const source = readFileSync(new URL("./IndicatorSettings.tsx", import.meta.url), "utf8");
    expect(source).not.toMatch(/useStore\([^\n]*\?\?\s*(\[\]|\{\})/);
  });

  it("clears open panel overlays on dispose so Retry does not reopen a failing dialog", () => {
    const module = readFileSync(new URL("../module.tsx", import.meta.url), "utf8");
    expect(module).toMatch(/delete overlays\[panelId\]/);
  });

  it("maps legacy VRVP placement='Right' to the default option and keeps raw option values", () => {
    const html = renderToStaticMarkup(createElement(InputControl, {
      source: "builtin",
      input: { id: "placement", title: "Placement", type: "string", default: "Chart right", options: ["Chart right", "Right of bars", "Left"] },
      value: "Right",
      zone: "UTC",
      onChange: () => {},
    }));
    expect(html).toContain('value="Chart right" selected=""');
    expect(html).toContain('value="Right of bars"');
    expect(html).toContain('value="Left"');
  });
});
