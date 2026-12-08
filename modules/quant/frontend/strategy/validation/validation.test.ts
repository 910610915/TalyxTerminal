import { describe, expect, it } from "vitest";
import { costRequests } from "./api";
import { buttonFor } from "./ChecksColumn";
import { metricText, span, valueText } from "./format";
import { periodText, warnings } from "./HeldOutConfirm";
import { EVERY, parseList, planRanges, runWord } from "./ranges";
import { confirmText, isSlow } from "./SweepConfirm";
import { cellAt, edgeNote, heatGrid } from "./SweepView";
import type { CheckRow, SweepCase, SweepDetail, Walk } from "./types";
import { calendarYears } from "./useValidation";
import { pickedText, tradedSharpe, valuesText, walkNumbers } from "./WalkView";

const axes = [
  { name: "lookback", label: "Lookback", values: [24, 48, 96] },
  { name: "stop_atr", label: "Stop", values: [1.5, 2, 3] },
];
const caseOf = (index: number, lookback: number, stop: number, sharpe: number | null, state: SweepCase["state"] = "completed", edge: SweepCase["edge"] = []): SweepCase => ({
  index, params: { lookback, stop_atr: stop }, state, runId: "r" + index,
  message: state === "failed" ? "ValueError: boom\nline 2" : null,
  metrics: sharpe == null ? null : { sharpe, totalReturn: sharpe / 4, maxDrawdown: -0.2, trades: 20 + index },
  neighbours: 0.5, neighbourCount: 8, edge,
});
function detail(over: Partial<SweepDetail> = {}): SweepDetail {
  const cases = [
    caseOf(0, 24, 2, 0.4),
    caseOf(1, 48, 2, 1.2),
    caseOf(2, 96, 2, 1.5, "completed", [{ name: "lookback", label: "Lookback", value: 96, end: "largest", low: 24, high: 96 }]),
  ];
  return {
    runId: "s1", objectId: "o", state: "completed", number: 4, metric: "sharpe", axes, cases,
    selected: null, viewed: 1, bestIndex: 2, done: 3, total: 3, failed: 0,
    concurrency: { atOnce: 5, limit: "cpu" }, machine: { memory: 1, budget: 1, cores: 8 },
    estimate: null, metrics: ["sharpe"], figures: {}, ...over,
  };
}

describe("Sweep and grid helpers", () => {
  it("computes edgeNote, heatGrid, and cellAt", () => {
    expect(edgeNote(detail())).toBe("Lookback 96 is the largest value tried (24–96); the best may lie beyond");
    expect(edgeNote(detail({ bestIndex: 1 }))).toBeNull();

    const three = [...axes, { name: "trail", label: "Trail", values: [1.5, 3] }];
    const cases = [
      { ...caseOf(0, 24, 2, 0.4), params: { lookback: 24, stop_atr: 2, trail: 1.5 } },
      { ...caseOf(1, 48, 2, 1.2), params: { lookback: 48, stop_atr: 2, trail: 1.5 } },
      { ...caseOf(2, 48, 3, null, "failed"), params: { lookback: 48, stop_atr: 3, trail: 1.5 } },
      { ...caseOf(3, 48, 2, 9), params: { lookback: 48, stop_atr: 2, trail: 3 } },
    ];
    const grid = heatGrid(detail({ axes: three, cases, bestIndex: 1, viewed: 0, selected: null }), "lookback", "stop_atr", "sharpe");
    expect(grid.x).toEqual(["24", "48", "96"]);
    expect(grid.y).toEqual(["1.5", "2", "3"]);
    expect(grid.cells[1][1]).toMatchObject({ value: 1.2 });
    expect(grid.cells[2][1]).toMatchObject({ state: "failed" });
    expect(grid.cells[0][0]).toBeNull();
    expect(grid.selected).toEqual([1, 0]);
    expect(grid.best).toEqual([1, 1]);
    expect(grid.held).toEqual({ trail: 1.5 });
    expect(grid.index[1][1]).toBe(1);

    const fig = { data: [], layout: { meta: { x: "lookback", y: "stop_atr", heldValues: {} } } } as never;
    const found = cellAt(detail({ figures: { heat: fig }, cases: [caseOf(0, 24, 2, 1), caseOf(1, 48, 3, 1)] }), { x: "48", y: "3" });
    expect(found?.index).toBe(1);
  });

  it("formats metrics, axis values, and time spans", () => {
    expect(metricText("sharpe", 1.4)).toBe("1.40");
    expect(metricText("totalReturn", 0.245)).toBe("+25%");
    expect(metricText("totalReturn", -0.1)).toBe("−10%");
    expect(metricText("maxDrawdown", -0.2)).toBe("−20%");
    expect(metricText("trades", 31)).toBe("31");

    expect(valueText(48)).toBe("48");
    expect(valueText(2.5)).toBe("2.5");
    expect(valueText("nextOpen")).toBe("Next open");
    expect(valueText({ since: "2024-01-01", until: "2024-12-31" })).toBe("2024");

    expect(span(40)).toBe("40 s");
    expect(span(600)).toBe("10 min");
    expect(span(4800)).toBe("1 h 20 min");
  });
});

describe("Walk-forward, held-out, checks, and estimates helpers", () => {
  const walk: Walk = {
    pickOn: 6, trade: 2, pickBy: "sharpe", efficiency: 0.5, changed: 4,
    stitched: [[1_700_000_000_000, 1], [1_710_000_000_000, 0.98]],
    windows: [
      { n: 1, pickedOn: [1_700_000_000_000, 1_705_000_000_000], traded: [1_705_000_000_000, 1_710_000_000_000], index: 1, values: { lookback: 48, stop_atr: 2 }, sharpePicked: 1.5, sharpeTraded: 0.7, returnTraded: 0.02, trades: 5, runId: "w1" },
      { n: 2, pickedOn: [1_705_000_000_000, 1_710_000_000_000], traded: [1_710_000_000_000, 1_715_000_000_000], index: 1, values: { lookback: 48, stop_atr: 2 }, sharpePicked: null, sharpeTraded: -0.2, returnTraded: -0.01, trades: 0, runId: "w2", kept: 1 },
    ],
  };

  it("computes walk-forward window labels and stitched numbers", () => {
    expect(pickedText(walk.windows[1])).toBe("none traded");
    expect(valuesText(walk.windows[1], axes)).toBe("#1's values");
    expect(pickedText(walk.windows[0])).toBe("1.50");
    expect(valuesText(walk.windows[0], axes)).toBe("48 · 2");

    const n = walkNumbers(walk);
    expect(n.total).toBeCloseTo(-0.02, 9);
    expect(n.sharpeOut).toBeCloseTo(0.25, 9);
    expect(n.sharpeIn).toBeCloseTo(1.5, 9);

    const idle = { ...walk, windows: [walk.windows[0], { ...walk.windows[1], sharpeTraded: null, trades: 0 }] };
    expect(tradedSharpe(idle.windows[1])).toBe(0);
    expect(walkNumbers(idle).sharpeOut).toBeCloseTo(0.35, 9);
    expect(tradedSharpe({ ...walk.windows[1], sharpeTraded: null, trades: null })).toBeNull();
    expect(walkNumbers({ ...walk, stitched: [], windows: [] }).maxDrawdown).toBeNull();
  });

  it("computes held-out warnings, check button labels, sweep confirmation, and cost requests", () => {
    const base = { runId: "r", number: 11, from: "2026-05-01", to: "2026-10-31", days: 120, short: false, used: null };
    expect(warnings(base)).toEqual([]);
    expect(periodText(base)).toBe("May 1, 2026 – Oct 31, 2026");
    expect(warnings({ ...base, used: { runId: "x", number: 13, same: true } })).toEqual(["#13 already ran on the held-out period with these values"]);
    expect(warnings({ ...base, used: { runId: "x", number: 13, same: false } })[0]).toBe("#13 already ran on the held-out period");
    expect(warnings({ ...base, days: 41, short: true })).toEqual([]);

    const row = (over: Partial<CheckRow>): CheckRow => ({
      id: "walk", name: "Walk-forward", value: "Not run", need: "≥ 0.50", state: "notrun", title: "definition", go: { kind: "walk" }, ...over,
    });
    expect(buttonFor(row({ go: { kind: "validate" } }))?.label).toBe("Validate");
    expect(buttonFor(row({ go: { kind: "walk" } }))?.label).toBe("Walk-forward");
    expect(buttonFor(row({ go: { kind: "sweep" } }))?.label).toBe("Sweep");
    expect(buttonFor(row({ go: { kind: "costs" } }))?.label).toBe("Rerun at 2× costs");
    expect(buttonFor(row({ state: "pass", go: { kind: "open", runId: "x" } }))).toBeNull();

    expect(isSlow({ seconds: 601, perCase: 1, atOnce: 3, limit: "cpu", combinations: 30 })).toBe(true);
    expect(isSlow({ seconds: 600, perCase: 1, atOnce: 3, limit: "cpu", combinations: 30 })).toBe(false);
    expect(confirmText({ seconds: 4800, perCase: 1, atOnce: 3, limit: "cpu", combinations: 30 })).toBe("3 at a time on this machine, about 1 h 20 min.");
    expect(costRequests("run-1", 10_000)).toEqual([
      { axes: [{ name: "@costMultiple", values: [0, 1, 2] }], of: "run-1" },
      { axes: [{ name: "@capital", values: [10_000, 100_000, 1_000_000] }], of: "run-1" },
    ]);
  });
});

describe("ranges typed into validation settings", () => {
  const lookback = { name: "lookback", label: "Lookback", type: "int", min: 12, max: 240 } as never;
  const stop = { name: "stop", label: "Stop", type: "float", min: 0.5, max: 6 } as never;

  it("validates lists, multiplies combinations without cap, sweeps bool/choice, and splits calendar years", () => {
    expect(parseList("24, 48, 96", lookback)).toEqual({ values: [24, 48, 96] });
    expect(parseList("24, 24, 48", lookback)).toEqual({ values: [24, 48] });
    expect(parseList("24, 300", lookback)).toEqual({ error: "Lookback 300 is outside 12–240" });
    expect(parseList("24, 2.5", lookback)).toEqual({ error: "Lookback 2.5 is not a whole number" });
    expect(parseList("24, x", lookback)).toEqual({ error: "Lookback x is not a number" });
    expect(parseList("1.5, 2.5", stop)).toEqual({ values: [1.5, 2.5] });

    const parameters = [lookback, stop];
    const plan = planRanges(parameters, { lookback: "24, 48, 96", stop: "1.5, 2, 3" });
    expect(plan.total).toBe(9);
    expect(runWord(plan)).toBe("Sweep 9");
    expect(runWord(planRanges(parameters, {}))).toBe("Run backtest");
    const many = planRanges(parameters, {
      lookback: Array.from({ length: 24 }, (_, i) => 12 + i).join(", "),
      stop: Array.from({ length: 10 }, (_, i) => 1 + i / 2).join(", "),
    });
    expect(many.total).toBe(240);
    expect(many.errors).toEqual({});
    expect(runWord(many)).toBe("Sweep 240");
    expect(planRanges(parameters, { lookback: "24, 300" }).errors.lookback).toBe("Lookback 300 is outside 12–240");

    const shorts = { name: "shorts", type: "bool" as const, default: true, label: "Shorts", line: 3, min: null, max: null };
    const weighting = { name: "weighting", type: "choice" as const, default: "equal", label: "Weighting", line: 4, min: null, max: null, options: [{ value: "equal", label: "Equal" }, { value: "rank", label: "By rank" }] };
    const swept = planRanges([lookback, shorts, weighting] as never, { lookback: "24, 48", shorts: EVERY, weighting: EVERY });
    expect(swept.axes).toEqual([{ name: "lookback", values: [24, 48] }, { name: "shorts", values: [false, true] }, { name: "weighting", values: ["equal", "rank"] }]);
    expect(runWord(swept)).toBe("Sweep 8");

    expect(calendarYears("2024-11-07", "2026-11-03")).toEqual([
      { since: "2024-11-07", until: "2024-12-31" },
      { since: "2025-01-01", until: "2025-12-31" },
      { since: "2026-01-01", until: "2026-11-03" },
    ]);
  });
});
