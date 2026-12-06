/* Unit tests for IndicatorView markerOutput (sorting, negative-offset dedup, show_last, force_overlay)
   and ChartView barcolor (historicalUpdate flag, footprint canvas mode, hollow_candles). */
import { describe, expect, it, vi } from "vitest";
import type { SeriesMarker } from "lightweight-charts";

const markerCalls: { target: unknown; history: SeriesMarker<number>[][] }[] = [];

vi.mock("lightweight-charts", async importOriginal => {
  const actual = await importOriginal<typeof import("lightweight-charts")>();
  return {
    ...actual,
    createSeriesMarkers: vi.fn((target: unknown, initial: SeriesMarker<number>[]) => {
      const record = { target, history: [initial] };
      markerCalls.push(record);
      return {
        setMarkers: (markers: SeriesMarker<number>[]) => { record.history.push(markers); },
        detach: vi.fn(),
      };
    }),
  };
});

import { ChartView } from "./ChartView";
import { IndicatorView, type IndicatorData, type PineMeta } from "./indicatorView";

describe("IndicatorView markerOutput", () => {
  it("sorts markers by time, deduplicates negative-offset live ticks, and respects show_last & force_overlay", () => {
    markerCalls.length = 0;
    const makeSeries = (name: string) => ({
      name,
      options: () => ({ priceFormat: { type: "price", precision: 2, minMove: 0.01 } }),
      applyOptions: vi.fn(),
      setData: vi.fn(),
      update: vi.fn(),
      setSeriesOrder: vi.fn(),
      seriesOrder: () => 0,
      createPriceLine: vi.fn(() => ({ applyOptions: vi.fn() })),
      removePriceLine: vi.fn(),
      attachPrimitive: vi.fn(),
      detachPrimitive: vi.fn(),
      priceScale: () => ({ applyOptions: vi.fn() }),
    });
    const main = makeSeries("main");
    const subSeries = makeSeries("sub");
    const scheduled: (() => void)[] = [];
    const view = {
      main,
      pricePane: 0,
      firstRow: 0,
      font: "sans-serif",
      colors: { text: "#fff" },
      timeMap: {},
      barCount: () => 6,
      timeAtLogical: (logical: number) => logical * 60_000,
      onWindow: () => () => undefined,
      schedule: (fn: () => void) => scheduled.push(fn),
      measure: vi.fn(),
      removeSeries: vi.fn(),
      setBarColors: vi.fn(),
      repaintBars: vi.fn(),
      labels: { attach: vi.fn() },
      scaleUnit: () => ({ value: 1, unitFor: () => 1, join: () => () => undefined }),
      chart: {
        addSeries: () => subSeries,
        addCustomSeries: () => subSeries,
        priceScale: () => ({ applyOptions: vi.fn() }),
      },
    } as unknown as ChartView;

    const meta: PineMeta[] = [
      // Out-of-order multi-offset markers in subpane + negative offset.
      { kind: "shape", id: "s_fwd", style: "circle", color: "#00FF00FF", offset: 1 },
      { kind: "shape", id: "s_back", style: "square", color: "#FF0000FF", offset: -2 },
      // force_overlay marker with show_last=2 -> attached to main, only last 2 bars (indices 4, 5).
      { kind: "shape", id: "s_overlay", style: "triangleup", color: "#0000FFFF", force_overlay: true, show_last: 2 },
    ];
    const data: IndicatorData = {
      meta,
      values: {
        s_fwd: [0, 1, 0, 1, 0, 0],
        s_back: [1, 0, 1, 0, 0, 1], // index 0 clipped (0-2 < 0); index 2 -> time 0; index 5 -> time 180000
        s_overlay: [1, 1, 1, 1, 1, 1], // show_last=2 -> only indices 4, 5 -> times 240000, 300000
      },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
    };

    const iv = new IndicatorView(view, data, {
      pane: 1, visible: true, styles: {}, palette: ["#fff"], labels: false,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });

    // Two marker plugins: local subpane + force_overlay main pane.
    expect(markerCalls).toHaveLength(2);
    const localCall = markerCalls.find(c => c.target === subSeries)!;
    const overlayCall = markerCalls.find(c => c.target === main)!;

    // Local markers sorted ascending by time and negative logical clipped.
    const localInitial = localCall.history[localCall.history.length - 1];
    expect(localInitial.map(m => m.time)).toEqual([0, 120_000, 180_000, 240_000]);

    // Simulate repeated live ticks on index 5 (negative offset -2 -> time 180_000): must NOT duplicate-stack!
    iv.changed(5);
    scheduled.splice(0).forEach(fn => fn());
    iv.changed(5);
    scheduled.splice(0).forEach(fn => fn());
    const localAfterTicks = localCall.history[localCall.history.length - 1];
    expect(localAfterTicks.map(m => m.time)).toEqual([0, 120_000, 180_000, 240_000]);

    // force_overlay marker attached to main series and limited by show_last=2.
    const overlayMarkers = overlayCall.history[overlayCall.history.length - 1];
    expect(overlayMarkers.map(m => m.time)).toEqual([240_000, 300_000]);
  });
});

describe("ChartView barcolor rules", () => {
  it("passes historicalUpdate=true for historical bars in repaintBars, protects hollow_candles and footprint canvas mode", () => {
    const updates: [unknown, boolean | undefined][] = [];
    const proto = ChartView.prototype as unknown as {
      point(index: number): Record<string, unknown>;
      repaintBars(start: number): void;
    };
    const ctx = {
      type: "hollow_candles",
      footprintCanvasActive: false,
      firstRow: 0,
      applied: 3,
      bars: {
        time: [1000, 2000, 3000],
        closeTime: [1999, 2999, 3999],
        open: [10, 20, 15],
        high: [15, 22, 18],
        low: [9, 14, 14],
        close: [14, 15, 17], // bar 0 rising, bar 1 falling, bar 2 rising
        volume: [1, 1, 1],
      },
      options: {
        colors: { clear: "rgba(0,0,0,0)", up: "#0f0", down: "#f00", series: ["#fff"] },
        box: null,
      },
      barColorSources: new Map([[{}, () => "#FFAA00"]]),
      barColorAt: () => "#FFAA00",
      main: { update: (pt: unknown, hist?: boolean) => updates.push([pt, hist]) },
      point: proto.point,
    };

    // hollow_candles: rising bar keeps transparent body (clear), falling bar gets solid color.
    const rising = proto.point.call(ctx, 0);
    const falling = proto.point.call(ctx, 1);
    expect(rising.color).toBe("rgba(0,0,0,0)");
    expect(rising.borderColor).toBe("#FFAA00");
    expect(rising.wickColor).toBe("#FFAA00");
    expect(falling.color).toBe("#FFAA00");

    // repaintBars passes historicalUpdate=true for index < last, false for last bar.
    proto.repaintBars.call(ctx, 0);
    expect(updates.map(([, hist]) => hist)).toEqual([true, true, false]);

    // footprint canvas mode: barcolor does NOT override hidden candles.
    ctx.type = "footprint";
    ctx.footprintCanvasActive = true;
    const fpPoint = proto.point.call(ctx, 0);
    expect(fpPoint.color).toBeUndefined();
  });
});
