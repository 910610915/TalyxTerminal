/* v0.3.1 frontend unit tests covering Build Rules 10 (gray subpane / store status) and 11 (Chart drawing engine). */
import { describe, expect, it, vi } from "vitest";
import { LineStyle, type SeriesMarker } from "lightweight-charts";
import { ChartFeed } from "../feed";
import { store, type ChartEntry } from "../store";
import { matchOperandSource, type Sources } from "../panel/conditions";
import { BrokenLineSeries, areAdjacentBrokenPoints, safeBarX, type BrokenLinePoint } from "./brokenLine";
import { BandFill, NA_COLOR, PineDrawings, type BandPoint, type PineDrawingSet } from "./pinePrimitives";
import { HlcAreaSeries } from "./hlcArea";
import { IndicatorView, splitDrawingsByOverlay, type IndicatorData, type PineMeta } from "./indicatorView";
import { onScreen } from "./drawingLayer";
import { buildOverlayGeometry } from "../drawings/geometry";
import type { ChartView } from "./ChartView";

function fakeCanvasCtx() {
  const ops: { op: string; args: unknown[] }[] = [];
  const ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    lineJoin: "miter",
    lineCap: "butt",
    font: "",
    textAlign: "left",
    textBaseline: "alphabetic",
    save: () => ops.push({ op: "save", args: [] }),
    restore: () => ops.push({ op: "restore", args: [] }),
    beginPath: () => ops.push({ op: "beginPath", args: [] }),
    closePath: () => ops.push({ op: "closePath", args: [] }),
    moveTo: (x: number, y: number) => ops.push({ op: "moveTo", args: [x, y] }),
    lineTo: (x: number, y: number) => ops.push({ op: "lineTo", args: [x, y] }),
    arc: (x: number, y: number, r: number) => ops.push({ op: "arc", args: [x, y, r] }),
    fill: () => ops.push({ op: "fill", args: [ctx.fillStyle] }),
    stroke: () => ops.push({ op: "stroke", args: [ctx.strokeStyle] }),
    fillRect: (x: number, y: number, w: number, h: number) => ops.push({ op: "fillRect", args: [x, y, w, h, ctx.fillStyle] }),
    strokeRect: (x: number, y: number, w: number, h: number) => ops.push({ op: "strokeRect", args: [x, y, w, h, ctx.strokeStyle] }),
    roundRect: (x: number, y: number, w: number, h: number, r: number) => ops.push({ op: "roundRect", args: [x, y, w, h, r] }),
    setLineDash: (d: number[]) => ops.push({ op: "setLineDash", args: [d] }),
    fillText: (text: string, x: number, y: number) => ops.push({ op: "fillText", args: [text, x, y, ctx.font] }),
    measureText: (text: string) => ({ width: text.length * 7 }),
  };
  return { ctx: ctx as unknown as CanvasRenderingContext2D, ops };
}

function fakeBitmapTarget(ctx: CanvasRenderingContext2D, width = 400, height = 200) {
  return {
    useBitmapCoordinateSpace: (fn: (scope: { context: CanvasRenderingContext2D; horizontalPixelRatio: number; verticalPixelRatio: number; bitmapSize: { width: number; height: number } }) => void) =>
      fn({ context: ctx, horizontalPixelRatio: 1, verticalPixelRatio: 1, bitmapSize: { width, height } }),
    useMediaCoordinateSpace: (fn: (scope: { context: CanvasRenderingContext2D; mediaSize: { width: number; height: number } }) => void) =>
      fn({ context: ctx, mediaSize: { width, height } }),
  };
}

describe("BrokenLineSeries (linebr / areabr / steplinebr)", () => {
  it("breaks cleanly across na gaps without drawing bridging segments and safely computes boundary x", () => {
    const series = new BrokenLineSeries();
    const bars = [
      { x: 9999, originalData: { time: 0, value: 10, logical: 0 } }, // outside visibleRange (stale x!)
      { x: 100, originalData: { time: 60, value: 12, logical: 1 } },
      { x: 110, originalData: { time: 120 } }, // na gap
      { x: 120, originalData: { time: 180, value: 20, logical: 3 } },
      { x: 130, originalData: { time: 240, value: 22, logical: 4 } },
      { x: 9999, originalData: { time: 300, value: 25, logical: 5 } }, // outside right visibleRange (stale x!)
    ];
    series.update({ bars, barSpacing: 10, visibleRange: { from: 1, to: 5 } } as never, {
      ...series.defaultOptions(),
      mode: "linebr",
      color: "#00ff00",
      lineWidth: 2,
      lineStyle: LineStyle.Solid,
    });
    const { ctx, ops } = fakeCanvasCtx();
    series.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);

    const moves = ops.filter(o => o.op === "moveTo").map(o => o.args);
    const lines = ops.filter(o => o.op === "lineTo").map(o => o.args);
    // Segment 0->1 uses safe x=90 (NOT stale 9999!), NO segment 1->3 across na gap, segment 3->4, segment 4->5 uses safe x=140!
    expect(moves).toEqual([[90, 90], [120, 80], [130, 78]]);
    expect(lines).toEqual([[100, 88], [130, 78], [140, 75]]);
    expect(areAdjacentBrokenPoints(bars[1].originalData as BrokenLinePoint, bars[3].originalData as BrokenLinePoint)).toBe(false);
    expect(safeBarX(bars, 0, 1, 5, 10)).toBe(90);
    expect(safeBarX(bars, 5, 1, 5, 10)).toBe(140);
  });

  it("renders steplinebr horizontal-then-vertical steps and areabr fills", () => {
    for (const mode of ["steplinebr", "areabr"] as const) {
      const series = new BrokenLineSeries();
      const bars = [
        { x: 100, originalData: { time: 0, value: 10, logical: 0 } },
        { x: 110, originalData: { time: 60, value: 20, logical: 1 } },
      ];
      series.update({ bars, barSpacing: 10, visibleRange: { from: 0, to: 2 } } as never, {
        ...series.defaultOptions(),
        mode,
        color: "#2962ff",
      });
      const { ctx, ops } = fakeCanvasCtx();
      series.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);
      if (mode === "steplinebr") {
        expect(ops.filter(o => o.op === "lineTo").map(o => o.args)).toEqual([[110, 90], [110, 80]]);
      } else {
        expect(ops.some(o => o.op === "fill")).toBe(true);
      }
    }
  });
});

describe("BandFill", () => {
  it("breaks on na when fillgaps=false, draws right edge segment, and preserves a/b crossing order", () => {
    const band = new BandFill();
    const bars = [
      { x: 100, originalData: { time: 0, a: 10, b: 20, fill: "rgba(0,255,0,0.2)", logical: 0 } },
      { x: 110, originalData: { time: 60, a: 25, b: 15, fill: "rgba(0,255,0,0.2)", logical: 1 } }, // crossing!
      { x: 120, originalData: { time: 120 } }, // na gap
      { x: 130, originalData: { time: 180, a: 30, b: 20, fill: "rgba(255,0,0,0.2)", logical: 3 } },
      { x: 9999, originalData: { time: 240, a: 35, b: 25, fill: "rgba(255,0,0,0.2)", logical: 4 } }, // right-edge bar outside visibleRange
    ];
    band.update({ bars, barSpacing: 10, visibleRange: { from: 0, to: 4 } } as never, { ...band.defaultOptions(), fillgaps: false });
    const { ctx, ops } = fakeCanvasCtx();
    band.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);

    // Expect exactly 2 filled quads: (0->1) bowtie crossing and (3->4) right-edge segment (NO bridge across bar 2!).
    const fills = ops.filter(o => o.op === "fill");
    expect(fills).toHaveLength(2);
    // First quad preserves a->a, b->b crossing order: (100,90)->(110,75)->(110,85)->(100,80).
    const firstQuad = ops.slice(ops.findIndex(o => o.op === "beginPath") + 1, ops.findIndex(o => o.op === "closePath"));
    expect(firstQuad.map(o => o.args)).toEqual([[100, 90], [110, 75], [110, 85], [100, 80]]);
    // Second quad uses safe right-edge x=140 instead of stale 9999.
    const allX = ops.filter(o => o.op === "moveTo" || o.op === "lineTo").map(o => (o.args as number[])[0]);
    expect(allX).not.toContain(9999);
    expect(allX).toContain(140);
  });

  it("bridges across na gaps when fillgaps=true", () => {
    const band = new BandFill();
    const bars = [
      { x: 100, originalData: { time: 0, a: 10, b: 20, fill: "red", logical: 0 } },
      { x: 110, originalData: { time: 60 } },
      { x: 120, originalData: { time: 120, a: 15, b: 25, fill: "red", logical: 2 } },
    ];
    band.update({ bars, barSpacing: 10, visibleRange: { from: 0, to: 3 } } as never, { ...band.defaultOptions(), fillgaps: true });
    const { ctx, ops } = fakeCanvasCtx();
    band.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);
    expect(ops.filter(o => o.op === "fill")).toHaveLength(1);
  });
});

describe("IndicatorView drawing rules", () => {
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

    // Negative offset plot clipped: only bars with index + (-3) >= 0 (indices 3, 4 -> times 0, 60000) appear.
    const negSeries = createdSeries[2];
    expect((negSeries.data as { time: number }[]).map(p => p.time)).toEqual([0, 60_000]);

    // circles with linewidth <= 0 hides point markers.
    const dotsSeries = createdSeries[3];
    expect(dotsSeries.options.pointMarkersVisible).toBe(false);

    // Fill with empty-title plot ("") AND offset=2 produces shifted points at logical 2..6 (times 120000..360000).
    const fillData = customSeries[0].data as BandPoint[];
    const filled = fillData.filter(p => p.a !== undefined);
    expect(filled.map(p => p.time)).toEqual([120_000, 180_000, 240_000, 300_000, 360_000]);
    expect(filled[0]).toMatchObject({ a: 10, b: 9, logical: 2 });
  });

  it("skips constant hline-hline BandFill while indicator plots have no computed rows yet (prevents gray subpane flash)", () => {
    const { view, customSeries } = makeMockView(5);
    const data: IndicatorData = {
      meta: [
        { kind: "plot", id: "rsi", style: "line", color: "#7E57C2FF" },
        { kind: "hline", id: "h1", price: 70, color: "#787B86FF" },
        { kind: "hline", id: "h2", price: 30, color: "#787B86FF" },
        { kind: "fill", id: "band", hline1: "h1", hline2: "h2", color: "#7E57C222" },
      ],
      values: {}, // cleared on symbol switch, still calculating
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
    // No bogus value=0 data points pushed when there is no hline or drawing range.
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
    // Row 0: dynamic body is na, but wick & border are visible -> candle kept with transparent body!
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
});

describe("PineDrawings label, line extension, and table fixes", () => {
  function attachDrawings(set: PineDrawingSet) {
    const drawings = new PineDrawings(set, () => ({ toLogical: (t: number) => t } as never), "sans-serif", false, () => "#fff");
    drawings.attached({
      chart: { timeScale: () => ({ logicalToCoordinate: () => 0, options: () => ({ barSpacing: 10 }) }) },
      series: {
        coordinateToPrice: (y: number) => 200 - y,
        priceToCoordinate: (p: number) => 200 - p,
        priceScale: () => ({ options: () => ({ mode: 0 }) }),
        dataByIndex: (idx: number) => (idx === 5 ? { high: 150, low: 100 } : null),
      },
      requestUpdate: () => undefined,
    } as never);
    return drawings;
  }

  it("renders label.new(x, na, yloc=abovebar/belowbar), fixes vertical/both/right line extensions, and renders table borders/merge/multiline", () => {
    const set: PineDrawingSet = {
      lines: [
        // Vertical line with extend.both must stay vertical (x1 === x2 === 50), not turn horizontal!
        { id: 1, x1: 5, y1: 100, x2: 5, y2: 120, xloc: "bar_index", extend: "both", color: "#FF0000FF", style: "solid", width: 1 },
        // extend.both with both endpoints off right edge (x1=500, x2=520 > width=400) must still span [0, 400].
        { id: 2, x1: 50, y1: 100, x2: 52, y2: 104, xloc: "bar_index", extend: "both", color: "#00FF00FF", style: "solid", width: 1 },
        // extend.right with x2 > width must NOT draw backwards to width.
        { id: 3, x1: 10, y1: 100, x2: 50, y2: 100, xloc: "bar_index", extend: "right", color: "#0000FFFF", style: "solid", width: 1 },
      ],
      labels: [
        { id: 1, x: 5, y: null, text: "Peak", xloc: "bar_index", yloc: "abovebar", color: "#00FF00FF", style: "label_down", textcolor: "#000000FF", size: "normal", textalign: "center" },
      ],
      boxes: [],
      polylines: [],
      linefills: [],
      tables: [{
        id: 1, position: "top_right", columns: 2, rows: 2, bgcolor: "#111111FF",
        frame_color: "#FFFFFFFF", frame_width: 1, border_color: "#888888FF", border_width: 1,
        cells: [
          { col: 0, row: 0, text: "Very Long Merged Header", text_color: "#FFFFFFFF", bgcolor: null, text_halign: "center", text_valign: "top", text_size: "large", merge: [0, 0, 1, 0] },
          { col: 1, row: 0, text: "", text_color: null, bgcolor: null, text_halign: "center", merge: [0, 0, 1, 0] },
          { col: 0, row: 1, text: "A\nB", text_color: "#FFFFFFFF", bgcolor: null, text_halign: "left", text_valign: "bottom", text_size: "small" },
          { col: 1, row: 1, text: "C", text_color: "#FFFFFFFF", bgcolor: null, text_halign: "right", text_valign: "center", text_size: "normal" },
        ],
      }],
    };
    const drawings = attachDrawings(set);
    const { ctx, ops } = fakeCanvasCtx();
    for (const view of drawings.paneViews()) view.renderer()!.draw(fakeBitmapTarget(ctx, 400, 200) as never);

    // 1. Vertical line stayed vertical (x=50, y=0..200).
    const moveTos = ops.filter(o => o.op === "moveTo").map(o => o.args);
    const lineTos = ops.filter(o => o.op === "lineTo").map(o => o.args);
    expect(moveTos[0]).toEqual([50, 0]);
    expect(lineTos[0]).toEqual([50, 200]);
    // 2. extend.both off right edge spanned x=0..400 instead of vanishing.
    expect(moveTos[1][0]).toBe(0);
    expect(lineTos[1][0]).toBe(400);
    // 3. extend.right past right edge kept x2=500 (>= width), not reversed to 400.
    expect(moveTos[2][0]).toBe(100);
    expect(lineTos[2][0]).toBe(500);
    // 4. Label with y=null & yloc=abovebar was NOT dropped.
    const texts = ops.filter(o => o.op === "fillText").map(o => o.args[0]);
    expect(texts).toContain("Peak");
    // 5. Table rendered multiline cells ("A", "B") and inner cell borders (strokeRect count >= 4: 3 cells + 1 frame).
    expect(texts).toContain("A");
    expect(texts).toContain("B");
    expect(ops.filter(o => o.op === "strokeRect").length).toBeGreaterThanOrEqual(4);
  });
});

describe("DrawingLayer rect culling, log-scale Fib skip, and HlcArea boundary x", () => {
  it("keeps rectangles visible when zoomed inside them (bounding-box intersection)", () => {
    const figures = [{ type: "rect" as const, attrs: { x: -200, y: -100, width: 800, height: 600 } }];
    expect(onScreen(figures, [{ x: -200, y: -100 }, { x: 600, y: 500 }], 400, 300)).toBe(true);
    const outside = [{ type: "rect" as const, attrs: { x: -500, y: -500, width: 100, height: 100 } }];
    expect(onScreen(outside, [{ x: -500, y: -500 }, { x: -400, y: -400 }], 400, 300)).toBe(false);
  });

  it("skips log-scale Fib levels where priceToCoordinate returned null instead of clamping to y=0", () => {
    const figures = buildOverlayGeometry(
      "fib",
      [{ x: 10, y: 50 }, { x: 100, y: 150 }],
      { width: 400, height: 300 },
      {
        levels: [0, 0.5, 2.0],
        levelValues: [100, 50, -25],
        projectedLevels: [{ x: 0, y: 50 }, { x: 0, y: 100 }, null],
      },
    );
    const levelKeys = figures.filter(f => f.key?.startsWith("level:")).map(f => f.key);
    expect(levelKeys).toEqual(["level:0", "level:0.5"]);
  });

  it("HlcAreaSeries never reads stale bar.x outside visibleRange", () => {
    const series = new HlcAreaSeries();
    const bars = [
      { x: 99999, originalData: { time: 0, high: 20, low: 10, close: 15 } },
      { x: 100, originalData: { time: 60, high: 22, low: 12, close: 18 } },
      { x: 110, originalData: { time: 120, high: 24, low: 14, close: 19 } },
      { x: 99999, originalData: { time: 180, high: 26, low: 16, close: 21 } },
    ];
    series.update({ bars, barSpacing: 10, visibleRange: { from: 1, to: 3 } } as never, {
      ...series.defaultOptions(),
      highLineColor: "#0f0", lowLineColor: "#f00", closeLineColor: "#00f",
      areaTopColor: "rgba(0,255,0,0.2)", areaBottomColor: "rgba(255,0,0,0.2)", lineWidth: 2,
    });
    const { ctx, ops } = fakeCanvasCtx();
    series.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);
    const xs = ops.filter(o => o.op === "moveTo" || o.op === "lineTo").map(o => (o.args as number[])[0]);
    expect(xs).not.toContain(99999);
    expect(xs).toContain(90);
    expect(xs).toContain(120);
  });
});

describe("ChartFeed reset & conditions operand matching", () => {
  it("ChartFeed.reset clears stale indicator meta so BandFill does not flash gray", () => {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false, priceFormat: { precision: 2, minMove: 0.01 },
      time: [1000], closeTime: [2000], open: [1], high: [2], low: [0.5], close: [1.5], volume: [10],
    });
    feed.takeIndicator({
      type: "indicator", instanceId: "rsi", op: "replace", replay: false,
      meta: [{ id: "h1", kind: "hline", price: 70 }], time: [1000], values: { rsi: [50] }, colors: {},
    });
    feed.reset(2);
    expect(feed.indicators.get("rsi")!.meta).toEqual([]);
    expect(feed.indicators.get("rsi")!.values).toEqual({});
  });

  it("matchOperandSource matches indicator operands regardless of param key order", () => {
    const sources: Sources = new Map([
      ["ind:1:rsi", {
        label: "RSI",
        operand: { kind: "indicator", definition: { source: "builtin", id: "rsi" }, params: { a: 1, b: 2 }, output: "rsi" },
      }],
    ]);
    expect(matchOperandSource(
      { kind: "indicator", definition: { source: "builtin", id: "rsi" }, params: { b: 2, a: 1 }, output: "rsi" },
      sources,
    )).toBe("ind:1:rsi");
  });

  it("store keeps failed status intact when cached bars arrive over the chart stream", () => {
    const handlers: { onmessage?: (ev: { data: string }) => void; onopen?: () => void } = {};
    const fakeCtx = {
      routes: {
        fetch: vi.fn(() => new Promise(() => undefined)),
        websocket: vi.fn(() => {
          const sock = {
            binaryType: "arraybuffer",
            close: vi.fn(),
            set onmessage(fn: (ev: { data: string }) => void) { handlers.onmessage = fn; },
            set onopen(fn: () => void) { handlers.onopen = fn; fn(); },
            set onclose(_fn: unknown) {},
            set onerror(_fn: unknown) {},
          };
          return sock;
        }),
      },
    } as never;
    // Dynamically import openChart / closeChart to exercise real receive() pipeline.
    return import("../store").then(({ openChart, closeChart }) => {
      openChart(fakeCtx, "c-ws-fail");
      const send = (item: unknown) => handlers.onmessage?.({ data: JSON.stringify(item) });
      send({
        type: "document", revision: 1, drawingGroup: "g", canUndo: false, canRedo: false,
        document: { id: "c-ws-fail", instrument: { instrumentId: "okx:BTC/USDT", displaySymbol: "BTC/USDT" }, series: { seriesId: "s1", timeframe: "1h" }, chartType: "candles", projection: {}, panes: [], indicators: [], drawings: {}, comparisons: [], display: {}, layers: [] },
      });
      send({ type: "status", state: "failed", since: 1000, problem: { code: "network_unreachable", message: "Proxy down" } });
      send({ type: "bars", op: "replace", replay: false, priceFormat: { precision: 2, minMove: 0.01 }, time: [1000, 2000], closeTime: [1999, 2999], open: [1, 2], high: [2, 3], low: [1, 1], close: [2, 2], volume: [10, 20] });
      expect(store.getState().charts["c-ws-fail"].status?.state).toBe("failed");
      expect(store.getState().charts["c-ws-fail"].status?.problem?.message).toBe("Proxy down");
      closeChart("c-ws-fail");
    });
  });

  it("encodeAudioBufferToWav downmixes stereo 48kHz 60s clips to 22.05kHz mono well under 5 MB", async () => {
    const { encodeAudioBufferToWav } = await import("../panel/audioEncode");
    const sampleRate = 48_000;
    const length = sampleRate * 60;
    const left = new Float32Array(length).fill(0.5);
    const right = new Float32Array(length).fill(-0.5);
    const fakeBuffer = {
      sampleRate,
      length,
      numberOfChannels: 2,
      getChannelData: (ch: number) => (ch === 0 ? left : right),
    } as unknown as AudioBuffer;
    const wav = encodeAudioBufferToWav(fakeBuffer);
    expect(wav.byteLength).toBeLessThan(5 * 1024 * 1024);
    expect(wav.byteLength).toBeLessThan(3 * 1024 * 1024);
  });
});
