import { expect, it, vi } from "vitest";
import { NA_COLOR, PineDrawings, drawnColor, pineColor, scriptColor, type PineDrawingSet } from "./pinePrimitives";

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
