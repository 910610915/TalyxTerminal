import { describe, expect, it } from "vitest";
import { ChartFeed } from "../feed";
import type { ChartEntry } from "../store";
import type { CatalogEntry, ChartDocument, Condition } from "../wire";
import { buildAlertPlaceholderGroups, insertPlaceholderAtCursor } from "./alertPlaceholders";

function makeEntry(): ChartEntry {
  const feed = new ChartFeed();
  feed.indicators.set("ind-macd", {
    meta: [
      { id: "macd", kind: "plot", title: "MACD", style: "line" },
      { id: "signal", kind: "plot", title: "Signal", style: "line" },
      { id: "hist", kind: "plot", title: "Histogram", style: "histogram" },
    ],
    values: { macd: [1], signal: [0.5], hist: [0.5] },
    colors: {},
    drawings: null,
    barIndexOffset: 0,
    behindChart: false,
    noScale: false,
    received: true,
  });
  const doc = {
    id: "c1",
    indicators: [
      { id: "ind-macd", definition: { source: "builtin", id: "macd" }, params: { fast: 12 }, paneId: "p2", visible: true, styles: {} },
    ],
  } as unknown as ChartDocument;
  return {
    chart: { chartId: "c1", revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: doc },
    feed,
  } as ChartEntry;
}

describe("AlertDialog placeholder groups and cursor insertion", () => {
  it("omits Plots group for price-only alerts and populates dynamic Plots for indicator conditions", () => {
    const entry = makeEntry();
    const catalog: CatalogEntry[] = [
      { source: "builtin", id: "macd", title: "MACD", shortTitle: "MACD", category: "Oscillators", description: "", overlay: false, inputs: [] },
    ];

    const priceOnly: Condition[] = [
      { left: { kind: "price", field: "close" }, op: "crossing", right: { kind: "value", value: 100 } },
    ];
    const groupsPrice = buildAlertPlaceholderGroups(priceOnly, entry, catalog);
    expect(groupsPrice.map(g => g.id)).toEqual(["general", "bar", "currency"]);
    expect(groupsPrice[0].items.map(i => i.token)).toEqual([
      "{{ticker}}", "{{exchange}}", "{{interval}}", "{{time}}", "{{timenow}}",
    ]);
    expect(groupsPrice[1].items.map(i => i.token)).toEqual([
      "{{open}}", "{{high}}", "{{low}}", "{{close}}", "{{volume}}",
    ]);
    expect(groupsPrice[2].items.map(i => i.token)).toEqual([
      "{{syminfo.currency}}", "{{syminfo.basecurrency}}",
    ]);

    const withIndicator: Condition[] = [
      {
        left: { kind: "indicator", definition: { source: "builtin", id: "macd" }, params: { fast: 12 }, output: "macd" },
        op: "crossing_up",
        right: { kind: "indicator", definition: { source: "builtin", id: "macd" }, params: { fast: 12 }, output: "signal" },
      },
    ];
    const groupsInd = buildAlertPlaceholderGroups(withIndicator, entry, catalog);
    expect(groupsInd.map(g => g.id)).toEqual(["general", "bar", "currency", "plots"]);
    expect(groupsInd[3].items).toEqual([
      { token: '{{plot("MACD")}}', secondaryToken: "{{plot_0}}", label: "MACD" },
      { token: '{{plot("Signal")}}', secondaryToken: "{{plot_1}}", label: "Signal" },
      { token: '{{plot("Histogram")}}', secondaryToken: "{{plot_2}}", label: "Histogram" },
    ]);
  });

  it("inserts tokens cleanly at cursor, replaces selected ranges, and appends when selection is null", () => {
    expect(insertPlaceholderAtCursor("Hello world", "{{close}}", { start: 6, end: 6 })).toEqual({
      value: "Hello {{close}}world",
      cursor: 15,
    });
    expect(insertPlaceholderAtCursor("Price is X now", "{{close}}", { start: 9, end: 10 })).toEqual({
      value: "Price is {{close}} now",
      cursor: 18,
    });
    expect(insertPlaceholderAtCursor("Alert ", "{{ticker}}", null)).toEqual({
      value: "Alert {{ticker}}",
      cursor: 16,
    });
  });

  it("omits secondaryToken {{plot_N}} for unmounted non-derived indicators instead of fabricating wrong index", () => {
    const entry = makeEntry();
    const catalog: CatalogEntry[] = [
      { source: "builtin", id: "stoch", title: "Stochastic", shortTitle: "Stoch", category: "Oscillators", description: "", overlay: false, digest: "d-st", inputs: [], alertConditions: [], visibleRange: false },
    ];
    // Stochastic is NOT mounted on the chart; alert condition only references output `d` (which is actually plot_1 at runtime, NOT plot_0!).
    const unmountedStoch: Condition[] = [
      {
        left: { kind: "indicator", definition: { source: "builtin", id: "stoch" }, params: {}, output: "d" },
        op: "greater",
        right: { kind: "value", value: 80 },
      },
    ];
    const groups = buildAlertPlaceholderGroups(unmountedStoch, entry, catalog);
    const plots = groups.find(g => g.id === "plots");
    expect(plots?.items).toEqual([
      { token: '{{plot("d")}}', label: "d" },
    ]);

    // Derived indicators always have exactly 1 plot ("value"), so {{plot_0}} stays valid even when unmounted.
    const unmountedDerived: Condition[] = [
      {
        left: { kind: "indicator", definition: { source: "derived", id: "prov:sent" }, params: { label: "Sentiment" }, output: "value" },
        op: "greater",
        right: { kind: "value", value: 50 },
      },
    ];
    const derivedGroups = buildAlertPlaceholderGroups(unmountedDerived, entry, catalog);
    expect(derivedGroups.find(g => g.id === "plots")?.items).toEqual([
      { token: '{{plot("Sentiment")}}', secondaryToken: "{{plot_0}}", label: "Sentiment" },
    ]);
  });

  it("never emits {{plot(\"\")}} for empty or whitespace-only plot titles and ids, falling back to {{plot_N}} with Plot N+1 label", () => {
    const feed = new ChartFeed();
    feed.indicators.set("ind-untitled", {
      meta: [
        { id: "", kind: "plot", title: "", style: "line" },
        { id: "   ", kind: "plot", title: "   ", style: "line" },
        { id: "upper", kind: "plot", title: "   ", style: "line" },
        { id: "mid", kind: "plot", title: "Middle", style: "line" },
      ],
      values: { "": [1], "   ": [2], upper: [3], mid: [4] },
      colors: {},
      drawings: null,
      barIndexOffset: 0,
      behindChart: false,
      noScale: false,
      received: true,
    });
    const doc = {
      id: "c1",
      indicators: [
        { id: "ind-untitled", definition: { source: "user", id: "custom.py" }, params: {}, paneId: "price", visible: true, styles: {} },
      ],
    } as unknown as ChartDocument;
    const entry = {
      chart: { chartId: "c1", revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: doc },
      feed,
    } as ChartEntry;
    const conditions: Condition[] = [
      {
        left: { kind: "indicator", definition: { source: "user", id: "custom.py" }, params: {}, output: "mid" },
        op: "greater",
        right: { kind: "value", value: 0 },
      },
    ];
    const groups = buildAlertPlaceholderGroups(conditions, entry, null);
    const plots = groups.find(g => g.id === "plots");
    expect(plots?.items).toEqual([
      { token: "{{plot_0}}", label: "Plot 1" },
      { token: "{{plot_1}}", label: "Plot 2" },
      { token: '{{plot("upper")}}', secondaryToken: "{{plot_2}}", label: "upper" },
      { token: '{{plot("Middle")}}', secondaryToken: "{{plot_3}}", label: "Middle" },
    ]);
    for (const item of plots!.items) {
      expect(item.token).not.toContain('plot("")');
      expect(item.label.trim().length).toBeGreaterThan(0);
    }
  });
});
