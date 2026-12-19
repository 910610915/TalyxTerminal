import { describe, expect, it, vi } from "vitest";
import { BandFill, NA_COLOR, PineDrawings, drawnColor, pineColor, scriptColor, type PineDrawingSet } from "./pinePrimitives";

const RED = "#FF0000FF", GREEN = "#00FF00FF";

it("draws a row in the user's colour, the script's when they chose none, and nothing where the script's is na", () => {
  // MACD's histogram: a colour per bar.
  const rows = [RED, GREEN, NA_COLOR, null];
  const scripts = rows.map(row => scriptColor(row, RED));
  expect(scripts).toEqual([RED, GREEN, NA_COLOR, RED]); // null: the meta's colour (before the colour varied)
  expect(scripts.map(script => drawnColor("#123456", script))).toEqual(["#123456", "#123456", null, "#123456"]);
  // Reset to defaults clears the user's colour: the script's, per bar, come back.
  expect(scripts.map(script => drawnColor(undefined, script))).toEqual([pineColor(RED), pineColor(GREEN), null, pineColor(RED)]);
  expect(drawnColor(null, undefined)).toBeUndefined(); // the script names none: the output's own colour
});

it("reads a part of a row with several colours, falling back to the meta's for a part the row leaves out", () => {
  expect(scriptColor([NA_COLOR, GREEN], RED, 0)).toBe(NA_COLOR);
  expect(scriptColor([null, GREEN], RED, 0)).toBe(RED);
  expect(scriptColor([1, 0, GREEN, RED], undefined, 2)).toBe(GREEN); // a gradient fill's top colour
  expect(scriptColor(undefined, NA_COLOR)).toBe(NA_COLOR); // plot(x, color=na): every bar
  expect(pineColor(NA_COLOR)).toBeNull();
});

it("applies barIndexOffset to bar_index drawings and filters trimmed out-of-window drawings", () => {
  let offset = 5;
  const set: PineDrawingSet = {
    lines: [
      { id: 1, x1: 1, y1: 50, x2: 3, y2: 55, xloc: "bar_index", extend: "none", color: RED, style: "solid", width: 1 },
      { id: 2, x1: 10, y1: 100, x2: 15, y2: 110, xloc: "bar_index", extend: "none", color: GREEN, style: "solid", width: 1 },
    ],
    labels: [
      { id: 1, x: 2, y: 40, text: "old", xloc: "bar_index", yloc: "price", color: RED, style: "label_up", textcolor: null, size: "normal", textalign: "center" },
      { id: 2, x: 12, y: null, text: "hi", xloc: "bar_index", yloc: "abovebar", color: GREEN, style: "label_down", textcolor: null, size: "normal", textalign: "center" },
    ],
    boxes: [],
    polylines: [],
    linefills: [],
    tables: [],
  };
  const drawings = new PineDrawings(set, () => ({ toLogical: (t: number) => t } as never), "sans-serif", false, () => "#fff", () => offset);
  // Out-of-window line (id=1, y=50..55) and label (id=1, y=40) are excluded from priceRange.
  expect(drawings.priceRange()).toEqual({ min: 100, max: 110 });

  const moves: [number, number][] = [];
  const lineTos: [number, number][] = [];
  const dataByIndex = vi.fn((index: number) => (index === 7 ? { high: 120, low: 90 } : null));
  drawings.attached({
    chart: {
      timeScale: () => ({ logicalToCoordinate: () => 0, options: () => ({ barSpacing: 10 }) }),
    },
    series: {
      coordinateToPrice: (y: number) => (y === 0 ? 200 : 0),
      priceScale: () => ({ options: () => ({ mode: 0 }) }),
      priceToCoordinate: (p: number) => 200 - p,
      dataByIndex,
    },
    requestUpdate: () => undefined,
  } as never);

  const ctx2d = {
    save: vi.fn(), restore: vi.fn(), beginPath: vi.fn(), closePath: vi.fn(), stroke: vi.fn(), fill: vi.fn(),
    setLineDash: vi.fn(), roundRect: vi.fn(), fillText: vi.fn(),
    measureText: () => ({ width: 20 }),
    moveTo: (x: number, y: number) => moves.push([x, y]),
    lineTo: (x: number, y: number) => lineTos.push([x, y]),
    textBaseline: "", strokeStyle: "", fillStyle: "", lineWidth: 1, font: "", textAlign: "",
  };
  const view = drawings.paneViews()[0].renderer()!;
  view.draw({
    useMediaCoordinateSpace: (cb: (arg: { context: typeof ctx2d; mediaSize: { width: number; height: number } }) => void) =>
      cb({ context: ctx2d, mediaSize: { width: 400, height: 200 } }),
  } as never);
  // Only in-window line id=2 (x1=10-5=5 -> 50px, x2=15-5=10 -> 100px) was drawn, not trimmed line id=1.
  expect(moves[0]).toEqual([50, 100]);
  expect(lineTos[0]).toEqual([100, 90]);
  // In-window abovebar label id=2 (x=12-5=7) queried bar index 7; trimmed label id=1 (x=2-5=-3) was skipped.
  expect(dataByIndex).toHaveBeenCalledTimes(1);
  expect(dataByIndex).toHaveBeenCalledWith(7);
  offset = 0;
  expect(drawings.priceRange()).toEqual({ min: 40, max: 110 });
});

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

describe("BandFill", () => {
  it("breaks on na when fillgaps=false, draws right edge segment, and preserves a/b crossing order", () => {
    const band = new BandFill();
    const bars = [
      { x: 100, originalData: { time: 0, a: 10, b: 20, fill: "rgba(0,255,0,0.2)", logical: 0 } },
      { x: 110, originalData: { time: 60, a: 25, b: 15, fill: "rgba(0,255,0,0.2)", logical: 1 } },
      { x: 120, originalData: { time: 120 } },
      { x: 130, originalData: { time: 180, a: 30, b: 20, fill: "rgba(255,0,0,0.2)", logical: 3 } },
      { x: 9999, originalData: { time: 240, a: 35, b: 25, fill: "rgba(255,0,0,0.2)", logical: 4 } },
    ];
    band.update({ bars, barSpacing: 10, visibleRange: { from: 0, to: 4 } } as never, { ...band.defaultOptions(), fillgaps: false });
    const { ctx, ops } = fakeCanvasCtx();
    band.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);

    expect(ops.filter(o => o.op === "fill")).toHaveLength(2);
    const firstQuad = ops.slice(ops.findIndex(o => o.op === "beginPath") + 1, ops.findIndex(o => o.op === "closePath"));
    expect(firstQuad.map(o => o.args)).toEqual([[100, 90], [110, 75], [110, 85], [100, 80]]);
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

  it("batches contiguous same-color segments into one polygon and respects conflationFactor", () => {
    const band = new BandFill();
    const bars = Array.from({ length: 12 }, (_, i) => ({
      x: i * 5,
      originalData: { time: i * 60, a: 20 + i, b: 10 + i, fill: "rgba(0,255,0,0.2)", logical: i * 4 },
    }));
    band.update({ bars, barSpacing: 1, conflationFactor: 4, visibleRange: { from: 0, to: 12 } } as never, { ...band.defaultOptions(), fillgaps: false });
    const { ctx, ops } = fakeCanvasCtx();
    band.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);
    expect(ops.filter(o => o.op === "fill")).toHaveLength(1);
  });
});

describe("PineDrawings label, line extension, and table rendering", () => {
  it("renders label.new(x, na, yloc=abovebar/belowbar), vertical/both/right line extensions, and table borders/merge/multiline", () => {
    const set: PineDrawingSet = {
      lines: [
        { id: 1, x1: 5, y1: 100, x2: 5, y2: 120, xloc: "bar_index", extend: "both", color: "#FF0000FF", style: "solid", width: 1 },
        { id: 2, x1: 50, y1: 100, x2: 52, y2: 104, xloc: "bar_index", extend: "both", color: "#00FF00FF", style: "solid", width: 1 },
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
    const { ctx, ops } = fakeCanvasCtx();
    for (const view of drawings.paneViews()) view.renderer()!.draw(fakeBitmapTarget(ctx, 400, 200) as never);

    const moveTos = ops.filter(o => o.op === "moveTo").map(o => o.args);
    const lineTos = ops.filter(o => o.op === "lineTo").map(o => o.args);
    expect(moveTos[0]).toEqual([50, 0]);
    expect(lineTos[0]).toEqual([50, 200]);
    expect(moveTos[1][0]).toBe(0);
    expect(lineTos[1][0]).toBe(400);
    expect(moveTos[2][0]).toBe(100);
    expect(lineTos[2][0]).toBe(500);
    const texts = ops.filter(o => o.op === "fillText").map(o => o.args[0]);
    expect(texts).toContain("Peak");
    expect(texts).toContain("A");
    expect(texts).toContain("B");
    expect(ops.filter(o => o.op === "strokeRect").length).toBeGreaterThanOrEqual(4);
  });
});
