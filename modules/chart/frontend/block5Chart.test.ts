import { describe, expect, it, vi } from "vitest";
import { ChartFeed } from "./feed";
import { CHART_TYPES, mainPoint } from "./engine/mainSeries";
import { HlcAreaSeries } from "./engine/hlcArea";
import { CHART_TYPE_NAMES } from "./panel/ChartTypeMenu";
import { isDrawingVisibleOnTimeframe } from "./chart/timeframes";
import { alignedMarkers } from "./engine/researchLayer";
import { MAX_WORKSPACE_CHARTS, removeComparison, store, workspaceChartCount, type Layout } from "./store";
import { initialLayout } from "./module";
import type { ChartColors } from "./engine/theme";
import type { ModuleContext } from "@talyx/sdk";

describe("Block 5 Chart frontend fixes", () => {
  it("C-P0-02: ChartFeed separates forming bar from closed appends so 1m ticks never throw out-of-order", () => {
    const feed = new ChartFeed();
    const events: { kind: string; replace?: boolean }[] = [];
    feed.listen(event => events.push({ kind: event.kind, replace: "replace" in event ? event.replace : undefined }));

    const t0 = 1_700_000_000_000;
    const t1 = t0 + 60_000;
    const t2 = t0 + 120_000;

    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [t0], closeTime: [t1], open: [100], high: [101], low: [99], close: [100.5], volume: [10],
      priceFormat: { precision: 2, minMove: 0.01 },
    });

    // Forming bar arrives for T+2m before delayed closed append for T+1m.
    feed.takeUpdate({
      type: "update", replay: false,
      bar: { time: t2, closeTime: t2 + 60_000, open: 102, high: 103, low: 101, close: 102.5, volume: 3 },
    });
    expect(feed.bars.time).toEqual([t0, t2]);

    // Delayed closed append for T+1m must insert cleanly before forming bar T+2m without throwing.
    feed.takeBars({
      type: "bars", op: "append", replay: false,
      time: [t1], closeTime: [t2], open: [100.5], high: [102], low: [100], close: [102], volume: [12],
    });
    expect(feed.bars.time).toEqual([t0, t1, t2]);
    expect(feed.bars.close).toEqual([100.5, 102, 102.5]);
    expect(events.at(-1)).toEqual({ kind: "bars", replace: true });

    // Stale forming update for already-closed T+1m is ignored.
    feed.takeUpdate({
      type: "update", replay: false,
      bar: { time: t1, closeTime: t2, open: 100.5, high: 102, low: 100, close: 999, volume: 12 },
    });
    expect(feed.bars.close[1]).toBe(102);
  });

  it("C-P1-14: ChartFeed clears stale ghost drawings on indicator replace without drawings", () => {
    const feed = new ChartFeed();
    feed.takeIndicator({
      type: "indicator", instanceId: "ind1", op: "replace", replay: false,
      meta: [], time: [1000], values: {}, colors: {},
      drawings: { lines: [], labels: [], boxes: [], tables: [], polylines: [], linefills: [] },
    });
    expect(feed.indicators.get("ind1")?.drawings).not.toBeNull();
    feed.takeIndicator({
      type: "indicator", instanceId: "ind1", op: "replace", replay: false,
      meta: [], time: [1000], values: {}, colors: {},
    });
    expect(feed.indicators.get("ind1")?.drawings).toBeNull();
  });

  it("C-P0-07 / Decision #3: HLC Area chart type is wired end-to-end", () => {
    expect(CHART_TYPES).toContain("hlc_area");
    expect(CHART_TYPE_NAMES.hlc_area).toBeTruthy();

    const colors = {
      up: "#00aa00", down: "#aa0000", borderUp: "#00aa00", borderDown: "#aa0000",
      wickUp: "#00aa00", wickDown: "#aa0000", background: "#000000", text: "#ffffff",
      textMuted: "#888888", vertGrid: "#111", horzGrid: "#111", separator: "#222",
      crosshair: "#333", crosshairLabel: "#444", watermark: "#555", accent: "#666",
      handleFill: "#fff", series: ["#123456"], fontSize: 12, font: "sans-serif",
    } as ChartColors;
    const point = mainPoint("hlc_area", {
      time: [1000], closeTime: [2000], open: [10], high: [15], low: [8], close: [12], volume: [1],
    }, 0, colors, null) as { time: number; high: number; low: number; close: number };
    expect(point.high).toBe(15);
    expect(point.low).toBe(8);
    expect(point.close).toBe(12);

    const series = new HlcAreaSeries();
    expect(series.priceValueBuilder(point)).toEqual([15, 8, 12]);
  });

  it("C-P1-17 / Decision #3: Drawing per-timeframe visibility filters timeframes accurately", () => {
    expect(isDrawingVisibleOnTimeframe(undefined, "1d")).toBe(true);
    expect(isDrawingVisibleOnTimeframe({}, "15m")).toBe(true);

    const vis = {
      minutes: { enabled: true, from: 5, to: 30 },
      days: { enabled: false, from: 1, to: 365 },
      months: { enabled: true, from: 1, to: 12 },
    };
    expect(isDrawingVisibleOnTimeframe(vis, "15m")).toBe(true);
    expect(isDrawingVisibleOnTimeframe(vis, "1m")).toBe(false);
    expect(isDrawingVisibleOnTimeframe(vis, "1h")).toBe(true); // hours not restricted
    expect(isDrawingVisibleOnTimeframe(vis, "1d")).toBe(false); // days disabled
    expect(isDrawingVisibleOnTimeframe(vis, "1y")).toBe(true); // 1y = 12 months
  });

  it("C-P1-16: alignedMarkers preserves intraday fills inside the final daily bar", () => {
    const day1 = Date.parse("2025-06-02T00:00:00Z");
    const day2 = Date.parse("2025-06-03T00:00:00Z");
    const day3 = Date.parse("2025-06-04T00:00:00Z");
    const times = [day1, day2, day3];
    const closeTimes = [day2, day3, day3 + 86_400_000];
    const markers = [
      { time: "2025-06-03T15:30:00Z", side: "buy" as const, price: 105, quantity: 2 },
      { time: "2025-06-04T09:30:00Z", side: "sell" as const, price: 110, quantity: 2 },
    ];
    // Window ends at day2's open; intraday fill during day2 must be included, day3 fill excluded.
    const aligned = alignedMarkers(times, markers, day1, day2, closeTimes);
    expect(aligned).toHaveLength(1);
    expect(aligned[0].open).toBe(day2);
    expect(aligned[0].marker.price).toBe(105);
  });

  it("C-P0-03 / Decision #6 & C-P1-04 / Decision #5: 8-chart workspace cap and compare-removal scale auto-reset", async () => {
    const makeLayout = (charts: string[]): Layout => ({
      arrangement: String(charts.length),
      charts,
      active: charts[0],
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false },
      favorites: { timeframes: [], chartTypes: [], indicators: [] },
    });
    store.setState({
      layouts: {
        p1: makeLayout(["c1", "c2", "c3", "c4"]),
        p2: makeLayout(["c5", "c6"]),
      },
    });
    expect(MAX_WORKSPACE_CHARTS).toBe(8);
    expect(workspaceChartCount()).toBe(6);
    expect(workspaceChartCount("p2")).toBe(4);

    // Mock chart entry with 1 comparison in percent mode.
    const committed: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (_path: string, init: { body: string }) => {
          const body = JSON.parse(init.body);
          committed.push(body.commands);
          return {
            ok: true,
            status: 200,
            json: async () => ({
              chartId: "c1",
              revision: body.baseRevision + 1,
              document: { ...store.getState().charts.c1.chart!.document, comparisons: [], display: { scale: { mode: "regular" } } },
              drawingGroup: "g1",
              canUndo: true,
              canRedo: false,
            }),
          };
        }),
      },
    } as unknown as ModuleContext;

    const feed = new ChartFeed();
    store.setState(state => ({
      charts: {
        ...state.charts,
        c1: {
          chart: {
            chartId: "c1",
            revision: 1,
            drawingGroup: "g1",
            canUndo: false,
            canRedo: false,
            document: {
              id: "c1",
              instrument: { instrumentId: "i1", displaySymbol: "BTCUSDT" } as never,
              series: { seriesId: "s1", timeframe: "1d" } as never,
              chartType: "candles",
              projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
              panes: [{ id: "price", height: 3, collapsed: false }],
              indicators: [],
              drawings: {},
              comparisons: [{ id: "cmp-1", instrument: {} as never, series: {} as never, scale: "same_percent", visible: true }],
              display: { scale: { mode: "percent" } },
              layers: [],
            },
          },
          status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true,
        },
      },
    }));

    await removeComparison(ctx, "c1", "cmp-1");
    expect(committed).toHaveLength(1);
    expect(committed[0]).toEqual([
      { type: "comparison.delete", id: "cmp-1" },
      { type: "display.update", patch: { scale: { mode: "regular" } } },
    ]);
  });

  it("C-P0-03 / Decision #6: initialLayout blocks chart:<id> openTarget when workspace already has 8 charts", async () => {
    const makeLayout = (charts: string[]): Layout => ({
      arrangement: String(charts.length),
      charts,
      active: charts[0],
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false },
      favorites: { timeframes: [], chartTypes: [], indicators: [] },
    });
    const feed = new ChartFeed();
    store.setState({
      layouts: {
        p1: makeLayout(["c1", "c2", "c3", "c4"]),
        p2: makeLayout(["c5", "c6", "c7", "c8"]),
      },
      charts: {
        c1: {
          chart: null, status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true,
        },
      },
    });
    const fakeCtx = (objectId: string) => ({
      initialState: { objectId },
      routes: {
        websocket: vi.fn(() => ({
          binaryType: "",
          addEventListener: vi.fn(),
          close: vi.fn(),
        })),
      },
    }) as unknown as ModuleContext;

    await expect(initialLayout(fakeCtx("chart:c9"))).rejects.toMatchObject({
      code: "invalid_input",
      message: expect.stringContaining("8 charts"),
    });

    // Opening an already-mounted chart target does not exceed the 8-chart cap.
    const existing = await initialLayout(fakeCtx("chart:c1"));
    expect(existing.charts).toEqual(["c1"]);
  });
});
