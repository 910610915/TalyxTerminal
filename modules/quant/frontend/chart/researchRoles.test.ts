import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { buildWeightEvolutionFigure } from "../allocation/api";
import { LINE_COLOURS, ORDER_COLOURS, PLOT_COLORWAY, SERIES, paintFigure } from "./paint";

it("uses dedicated analytical chart palette tokens and zero hardcoded hex or bright pink", () => {
  expect(SERIES).toEqual([
    "--tx-plot-1",
    "--tx-plot-2",
    "--tx-plot-3",
    "--tx-plot-4",
    "--tx-plot-5",
    "--tx-plot-6",
  ]);
  expect(ORDER_COLOURS).toEqual([
    "--tx-plot-order-1",
    "--tx-plot-order-2",
    "--tx-plot-order-3",
    "--tx-plot-order-4",
  ]);
  expect(LINE_COLOURS[0]).toBe("--tx-plot-ref");
  expect(LINE_COLOURS).toContain("--tx-plot-neutral");
  expect(PLOT_COLORWAY).toEqual([
    "--tx-plot-1",
    "--tx-plot-2",
    "--tx-plot-3",
    "--tx-plot-4",
    "--tx-plot-5",
    "--tx-plot-6",
    "--tx-plot-ref",
    "--tx-plot-neutral",
  ]);

  const paintSrc = readFileSync(new URL("./paint.ts", import.meta.url), "utf-8");
  const plotSrc = readFileSync(new URL("./Plot.tsx", import.meta.url), "utf-8");
  expect(paintSrc).not.toMatch(/#[0-9a-fA-F]{6}\b/);
  expect(plotSrc).not.toMatch(/#[0-9a-fA-F]{6}\b/);
  expect(paintSrc).not.toContain("E072B8");
  expect(plotSrc).not.toContain("E072B8");
  expect(plotSrc).not.toContain("--tx-user-palette-");
  expect(paintSrc).not.toContain("--tx-user-palette-");
});

it("keeps distinct bands for a fund and a strategy version with clean institutional lines and translucent washes", () => {
  const figure = buildWeightEvolutionFigure({"2025-10-01": {SPY: .4871, v2: .5129}},
    [{ticker: "SPY", group: "Funds"}, {ticker: "SPY", versionId: "v2", group: "Strategies"}], "group")!;
  const mockTokens: Record<string, string> = {
    "--tx-text": "rgb(230, 232, 236)",
    "--tx-text-2": "rgb(180, 185, 194)",
    "--tx-text-3": "rgb(130, 136, 148)",
    "--tx-text-4": "rgb(90, 96, 108)",
    "--tx-card": "rgb(20, 22, 26)",
    "--tx-up": "rgb(46, 160, 110)",
    "--tx-down": "rgb(214, 86, 86)",
    "--tx-ember": "rgb(217, 119, 6)",
    "--tx-watch": "rgb(202, 138, 4)",
    "--tx-plot-1": "rgb(82, 139, 212)",
    "--tx-plot-2": "rgb(196, 132, 66)",
    "--tx-plot-3": "rgb(74, 166, 152)",
    "--tx-plot-4": "rgb(144, 118, 186)",
    "--tx-plot-5": "rgb(168, 154, 84)",
    "--tx-plot-6": "rgb(112, 146, 176)",
    "--tx-plot-ref": "rgb(138, 152, 170)",
    "--tx-plot-neutral": "rgb(122, 128, 138)",
    "--tx-plot-wash": "rgba(82, 139, 212, 0.12)",
    "--tx-plot-order-1": "rgb(82, 139, 212)",
    "--tx-plot-order-2": "rgb(110, 154, 174)",
    "--tx-plot-order-3": "rgb(168, 144, 102)",
    "--tx-plot-order-4": "rgb(196, 120, 74)",
  };
  const data = paintFigure(figure, name => mockTokens[name] ?? name).data as {
    name: string;
    y: number[];
    line: { color: string; width: number };
    fillcolor: string;
  }[];
  expect(data.map(row => row.name)).toEqual(["Funds", "Strategies"]);
  expect(data[1].y[0]).toBeCloseTo(51.29);
  expect(data[0].line.color).not.toEqual(data[1].line.color);
  expect(data[0].line.width).toBeGreaterThan(0);
  expect(data[0].fillcolor).toContain("0.24)");
  expect(data[0].fillcolor).not.toContain("0.82)");
});

it("keeps comparison colours and dashes when trace order changes", () => {
  const paint = (names: string[]) => (paintFigure({data: names.map(name => ({name, meta: {role: "compare", key: name},
    type: "scatter", x: [1, 2], y: [2, 4]}))}, name => name).data as {name: string; line: {color: string; dash: string}}[]);
  const original = paint(["A", "B"]);
  expect(original[0].line).toEqual(paint(["B", "A"])[1].line);
  expect(original[0].line.dash).toBe("dash");
  expect(original[0].line.color).not.toBe(original[1].line.color);
});
