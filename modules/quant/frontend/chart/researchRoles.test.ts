import { expect, it } from "vitest";
import { buildWeightEvolutionFigure } from "../allocation/api";
import { paintFigure } from "./paint";

it("keeps distinct bands for a fund and a strategy version with the same display name", () => {
  const figure = buildWeightEvolutionFigure({"2025-10-01": {SPY: .4871, v2: .5129}},
    [{ticker: "SPY", group: "Funds"}, {ticker: "SPY", versionId: "v2", group: "Strategies"}], "group")!;
  const data = paintFigure(figure, name => name).data as {name: string; y: number[]; line: {color: string}}[];
  expect(data.map(row => row.name)).toEqual(["Funds", "Strategies"]);
  expect(data[1].y[0]).toBeCloseTo(51.29);
  expect(data[0].line.color).not.toEqual(data[1].line.color);
});

it("keeps comparison colours and dashes when trace order changes", () => {
  const paint = (names: string[]) => (paintFigure({data: names.map(name => ({name, meta: {role: "compare", key: name},
    type: "scatter", x: [1, 2], y: [2, 4]}))}, name => name).data as {name: string; line: {color: string; dash: string}}[]);
  const original = paint(["A", "B"]);
  expect(original[0].line).toEqual(paint(["B", "A"])[1].line);
  expect(original[0].line.dash).toBe("dash");
  expect(original[0].line.color).not.toBe(original[1].line.color);
});
