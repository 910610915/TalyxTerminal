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

import { MEASURED_SCALE, type ChartView } from "./ChartView";
import { IndicatorView, splitDrawingsByOverlay, type IndicatorData, type PineMeta } from "./indicatorView";
import { NA_COLOR, type BandPoint, type PineDrawingSet } from "./pinePrimitives";

function makeMockView(barCount = 10) {
  const createdSeries: { kind: unknown; options: Record<string, unknown>; pane: number; data: unknown[]; applied: Record<string, unknown>[] }[] = [];
  const customSeries: { view: unknown; options: Record<string, unknown>; pane: number; data: unknown[] }[] = [];
  const primitives: { target: unknown; primitive: unknown }[] = [];
  const attachedLabels: unknown[] = [];

  const makeSeriesObj = (record: { options: Record<string, unknown>; data: unknown[]; applied?: Record<string, unknown>[] }) => ({
    options: () => record.options,
    applyOptions: (o: Record<string, unknown>) => { Object.assign(record.options, o); record.applied?.push(o); },
    setData: (d: unknown[]) => { record.data = d; },
    update: vi.fn(),
    setSeriesOrder: vi.fn(),
    seriesOrder: () => 0,
    createPriceLine: vi.fn(() => ({ applyOptions: vi.fn() })),
    removePriceLine: vi.fn(),
    attachPrimitive: (p: unknown) => primitives.push({ target: record, primitive: p }),
    detachPrimitive: vi.fn(),
    priceScale: () => ({ applyOptions: vi.fn() }),
  });

  const mainRecord = { options: { priceFormat: { type: "price", precision: 2, minMove: 0.01 } }, data: [] as unknown[], applied: [] as Record<string, unknown>[] };
  const main = makeSeriesObj(mainRecord);

  const view = {
    main,
    pricePane: 0,
    firstRow: 0,
    font: "sans-serif",
    colors: { text: "#fff" },
    timeMap: {},
    barCount: () => barCount,
    timeAtLogical: (logical: number) => logical * 60_000,
    onWindow: () => () => undefined,
    measure: vi.fn(),
    removeSeries: vi.fn(),
    setBarColors: vi.fn(),
    repaintBars: vi.fn(),
    visibleBars: () => ({ from: 0, to: barCount - 1, following: true, rightMargin: 0 }),
    labels: { attach: (s: unknown) => attachedLabels.push(s) },
    scaleUnit: () => ({ value: 1, unitFor: () => 1, join: () => () => undefined }),
    chart: {
      addSeries: (kind: unknown, options: Record<string, unknown>, pane = 0) => {
        const rec = { kind, options: { ...options }, pane, data: [] as unknown[], applied: [] as Record<string, unknown>[] };
        createdSeries.push(rec);
        return makeSeriesObj(rec);
      },
      addCustomSeries: (custom: unknown, options: Record<string, unknown>, pane = 0) => {
        const rec = { view: custom, options: { ...options }, pane, data: [] as unknown[] };
        customSeries.push(rec);
        return makeSeriesObj(rec);
      },
      priceScale: () => ({ applyOptions: vi.fn() }),
    },
  } as unknown as ChartView;

  return { view, main, createdSeries, customSeries, primitives, attachedLabels };
}

it.each([true, false])("uses the series' assigned price scale in comparison mode (noScale=%s)", noScale => {
  const addSeries = vi.fn((_kind, options) => ({ options: () => options, setData: vi.fn() }));
  const measure = vi.fn();
  const view = {
    chart: { addSeries, priceScale: () => ({ applyOptions: vi.fn() }) },
    measure, pricePane: 0, firstRow: 0, barCount: () => 0, onWindow: vi.fn(),
    scaleUnit: () => ({ unitFor: () => 1, join: vi.fn() }),
  } as unknown as ChartView;
  new IndicatorView(view, {
    meta: [{ kind: "plot", id: "vol", style: "columns", color: "#777777" }],
    noScale, behindChart: false, values: { vol: [] }, colors: {}, drawings: null,
  }, {
    pane: 0, scale: MEASURED_SCALE, side: "right", visible: true, labels: false, styles: {}, palette: [],
    format: { precision: 2, minMove: 0.01 },
  });
  const scaleId = addSeries.mock.calls[0][1].priceScaleId;
  if (noScale) {
    expect(scaleId).toMatch(/^own-/);
    expect(measure).not.toHaveBeenCalled();
  } else {
    expect(scaleId).toBe(MEASURED_SCALE);
    expect(measure).toHaveBeenCalledOnce();
  }
});

describe("IndicatorView drawing rules", () => {
  it("clips negative offsets, supports empty-title fill, aligns Ichimoku offset fills, and hides zero-linewidth circles", () => {
    const { view, createdSeries, customSeries } = makeMockView(5);
    const meta: PineMeta[] = [
      { kind: "plot", id: "", title: "", style: "line", color: "#00FF00FF", offset: 2 },
      { kind: "plot", id: "spanB", title: "Span B", style: "line", color: "#FF0000FF", offset: 2 },
      { kind: "fill", id: "cloud", plot1: "", plot2: "spanB", color: "#00FF0044" },
      { kind: "plot", id: "neg", title: "Lag", style: "line", color: "#0000FFFF", offset: -3 },
      { kind: "plot", id: "dots", title: "Dots", style: "circles", linewidth: 0, color: "#FFFF00FF" },
    ];
    const data: IndicatorData = {
      meta,
      values: { "": [10, 11, 12, 13, 14], spanB: [9, 10, 11, 12, 13], neg: [1, 2, 3, 4, 5], dots: [1, 2, 3, 4, 5] },
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
    };
    new IndicatorView(view, data, {
      pane: 0, visible: true, styles: {}, palette: ["#fff"], labels: false,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });

    expect((createdSeries[2].data as { time: number }[]).map(p => p.time)).toEqual([0, 60_000]);
    expect(createdSeries[3].options.pointMarkersVisible).toBe(false);
    const fillData = customSeries[0].data as BandPoint[];
    const filled = fillData.filter(p => p.a !== undefined);
    expect(filled.map(p => p.time)).toEqual([120_000, 180_000, 240_000, 300_000, 360_000]);
    expect(filled[0]).toMatchObject({ a: 10, b: 9, logical: 2 });
  });

  it("skips constant hline-hline BandFill while indicator plots have no computed rows yet", () => {
    const { view, customSeries } = makeMockView(5);
    const data: IndicatorData = {
      meta: [
        { kind: "plot", id: "rsi", style: "line", color: "#7E57C2FF" },
        { kind: "hline", id: "h1", price: 70, color: "#787B86FF" },
        { kind: "hline", id: "h2", price: 30, color: "#787B86FF" },
        { kind: "fill", id: "band", hline1: "h1", hline2: "h2", color: "#7E57C222" },
      ],
      values: {},
      colors: {},
      drawings: null,
      behindChart: false,
      noScale: false,
    };
    new IndicatorView(view, data, {
      pane: 1, visible: true, styles: {}, palette: ["#fff"], labels: false,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });
    expect(customSeries[0].data).toEqual([]);
  });

  it("keeps plotless subpane host visible with lineVisible=false and no bogus zero anchor", () => {
    const { view, createdSeries } = makeMockView(3);
    const data: IndicatorData = {
      meta: [],
      values: {},
      colors: {},
      drawings: { lines: [], labels: [], boxes: [], polylines: [], linefills: [], tables: [] },
      behindChart: false,
      noScale: false,
    };
    new IndicatorView(view, data, {
      pane: 1, visible: true, styles: {}, palette: ["#fff"], labels: false,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });
    expect(createdSeries[0].options.visible).toBe(true);
    expect(createdSeries[0].options.lineVisible).toBe(false);
    expect(createdSeries[0].data).toEqual([]);
  });

  it("supports plotcandle format=volume, precision, static wickcolor=na, and dynamic body=na keeping wick/border", () => {
    const { view, createdSeries, attachedLabels } = makeMockView(2);
    const data: IndicatorData = {
      meta: [{
        kind: "candle", id: "oi", format: "volume", precision: 3, dynamic: true,
        color: "#00FF00FF", wickcolor: NA_COLOR, bordercolor: "#0000FFFF",
      }],
      values: {
        "oi (open)": [10, 20], "oi (high)": [15, 25], "oi (low)": [5, 15], "oi (close)": [12, 22],
      },
      colors: { oi: [[NA_COLOR, "#FF0000FF", "#0000FFFF"], ["#00FF00FF", null, null]] },
      drawings: null,
      behindChart: false,
      noScale: false,
    };
    new IndicatorView(view, data, {
      pane: 1, visible: true, styles: {}, palette: ["#fff"], labels: true,
      format: { precision: 2, minMove: 0.01 }, side: "right", scale: "right",
    });
    expect(attachedLabels).toHaveLength(1);
    const pts = createdSeries[0].data as { open?: number; color?: string; wickColor?: string; borderColor?: string }[];
    expect(pts[0].open).toBe(10);
    expect(pts[0].wickColor).toContain("255, 0, 0");
    expect(pts[0].borderColor).toContain("0, 0, 255");
  });

  it("splits force_overlay drawings onto price pane for subpane indicators", () => {
    const set: PineDrawingSet = {
      lines: [
        { id: 1, x1: 0, y1: 1, x2: 1, y2: 2, xloc: "bar_index", extend: "none", color: "#fff", style: "solid", width: 1, force_overlay: true },
        { id: 2, x1: 0, y1: 1, x2: 1, y2: 2, xloc: "bar_index", extend: "none", color: "#fff", style: "solid", width: 1, force_overlay: false },
      ],
      labels: [], boxes: [], polylines: [], linefills: [], tables: [],
    };
    const split = splitDrawingsByOverlay(set, true);
    expect(split.overlay?.lines.map(l => l.id)).toEqual([1]);
    expect(split.local?.lines.map(l => l.id)).toEqual([2]);
  });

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
      { kind: "shape", id: "s_fwd", style: "circle", color: "#00FF00FF", offset: 1 },
      { kind: "shape", id: "s_back", style: "square", color: "#FF0000FF", offset: -2 },
      { kind: "shape", id: "s_overlay", style: "triangleup", color: "#0000FFFF", force_overlay: true, show_last: 2 },
    ];
    const data: IndicatorData = {
      meta,
      values: {
        s_fwd: [0, 1, 0, 1, 0, 0],
        s_back: [1, 0, 1, 0, 0, 1],
        s_overlay: [1, 1, 1, 1, 1, 1],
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

    expect(markerCalls).toHaveLength(2);
    const localCall = markerCalls.find(c => c.target === subSeries)!;
    const overlayCall = markerCalls.find(c => c.target === main)!;

    expect(localCall.history.at(-1)!.map(m => m.time)).toEqual([0, 120_000, 180_000, 240_000]);

    iv.changed(5);
    scheduled.splice(0).forEach(fn => fn());
    iv.changed(5);
    scheduled.splice(0).forEach(fn => fn());
    expect(localCall.history.at(-1)!.map(m => m.time)).toEqual([0, 120_000, 180_000, 240_000]);
    expect(overlayCall.history.at(-1)!.map(m => m.time)).toEqual([240_000, 300_000]);
  });
});
