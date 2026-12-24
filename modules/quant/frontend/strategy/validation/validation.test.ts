import React from "react";
import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { metricText, span, valueText } from "./format";
import { EVERY, parseList, planRanges, runWord } from "./ranges";
import { SweepView, edgeNote, heatGrid } from "./SweepView";
import type { SweepCase, SweepDetail, Walk } from "./types";
import { pickedText, tradedSharpe, valuesText, walkNumbers, walkUnitShort } from "./WalkView";
import { normalizeWalkDoc, validationApi } from "./api";
import { buildSweepRequestBody } from "./useValidation";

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
  it("keeps an unselected scan distinct from the best cell and accepts index zero", () => {
    const empty = heatGrid(detail({selected: null, viewed: null}), "lookback", "stop_atr", "sharpe");
    expect(empty.selected).toBeUndefined();
    expect(empty.best).toEqual([1, 2]);
    expect(heatGrid(detail({selected: 0, viewed: null}), "lookback", "stop_atr", "sharpe").selected).toEqual([1, 0]);
  });

  it("computes edgeNote and heatGrid", () => {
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
  });

  it("keeps React hook order identical across empty, all-failed, and populated sweep states", () => {
    const internals = (React as unknown as {
      __SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED: { ReactCurrentDispatcher: { current: unknown } };
    }).__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED;

    const states: unknown[] = [];
    const memos: { value: unknown; deps?: unknown[] }[] = [];
    const renderWithHooks = (sweep: SweepDetail): string[] => {
      const order: string[] = [];
      let sIdx = 0;
      let mIdx = 0;
      const dispatcher = {
        useState<T>(init: T | (() => T)) {
          order.push("useState");
          const idx = sIdx++;
          if (!(idx in states)) states[idx] = typeof init === "function" ? (init as () => T)() : init;
          return [states[idx] as T, (next: T) => { states[idx] = next; }] as const;
        },
        useMemo<T>(factory: () => T, deps?: unknown[]) {
          order.push("useMemo");
          const idx = mIdx++;
          const prev = memos[idx];
          const changed = !prev || !deps || !prev.deps || deps.length !== prev.deps.length
            || deps.some((d, i) => !Object.is(d, prev.deps![i]));
          if (changed) memos[idx] = { value: factory(), deps };
          return memos[idx].value as T;
        },
      };
      const prev = internals.ReactCurrentDispatcher.current;
      internals.ReactCurrentDispatcher.current = dispatcher;
      try {
        SweepView({ detail: sweep, onCell: () => undefined, onGenerate: () => undefined });
      } finally {
        internals.ReactCurrentDispatcher.current = prev;
      }
      return order;
    };

    const emptyOrder = renderWithHooks(detail({ axes: [], cases: [], total: 0, done: 0, failed: 0 }));
    const failedOrder = renderWithHooks(detail({
      cases: [caseOf(0, 24, 2, null, "failed")],
      total: 1, done: 1, failed: 1, bestIndex: null,
    }));
    const fullOrder = renderWithHooks(detail());
    const backToEmptyOrder = renderWithHooks(detail({ axes: [], cases: [], total: 0, done: 0, failed: 0 }));

    expect(emptyOrder).toEqual(["useState", "useMemo", "useMemo", "useMemo"]);
    expect(failedOrder).toEqual(emptyOrder);
    expect(fullOrder).toEqual(emptyOrder);
    expect(backToEmptyOrder).toEqual(emptyOrder);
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

describe("Walk-forward helpers", () => {
  const walk: Walk = {
    windowType: "rolling",
    pickOn: 6, trade: 2, pickBy: "sharpe", efficiency: 0.5, changed: 4,
    stitchedStats: {sharpe: 0.25, totalReturn: -0.02},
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
    expect(tradedSharpe(idle.windows[1])).toBeNull();
    expect(tradedSharpe({...idle.windows[1], sharpeTraded: 0})).toBe(0);
    expect(walkNumbers({...idle, stitchedStats: {sharpe: null}}).sharpeOut).toBeNull();
    expect(walkNumbers({...idle, stitchedStats: {sharpe: 0}}).sharpeOut).toBe(0);
    expect(tradedSharpe({ ...walk.windows[1], sharpeTraded: null, trades: null })).toBeNull();
    expect(walkNumbers({ ...walk, stitched: [], windows: [] }).maxDrawdown).toBeNull();
  });

  it("normalizes continuous-carry walk-forward day/week/month units and legacy v0.3.81 walk docs", async () => {
    const continuous = normalizeWalkDoc("wf_new", "completed", {
      windowType: "rolling",
      unit: "week",
      trainLength: 8,
      testLength: 2,
      handoff: "continuous_carry",
      reportBuilt: true,
      pickBy: "sharpe",
      axes: [{ name: "fast", label: "Fast", values: [5, 10] }],
      stitched: [[1_700_000_000_000, 10000], [1_701_000_000_000, 10200]],
      stitchedDates: ["2024-01-01", "2024-01-15"],
      windows: [{ window: 1, trainFrom: "2023-11-01", trainTo: "2023-12-31", testFrom: "2024-01-01", testTo: "2024-01-15", pickedParams: { fast: 10 }, sharpePicked: 1.4, sharpeTraded: 1.1, oosReturn: 0.02, trades: 3 }],
    });
    expect(continuous.walk?.unit).toBe("week");
    expect(continuous.walk?.trainLength).toBe(8);
    expect(continuous.walk?.testLength).toBe(2);
    expect(continuous.walk?.handoff).toBe("continuous_carry");
    expect(continuous.walk?.reportBuilt).toBe(true);
    expect((continuous.figures.walk as { data: { meta: { role: string } }[] }).data[0].meta.role).toBe("main");
    expect(walkUnitShort("hour")).toBe("h");
    expect(walkUnitShort("day")).toBe("d");
    expect(walkUnitShort("week")).toBe("wk");
    expect(walkUnitShort("month")).toBe("mo");

    // Legacy v0.3.81 doc without unit / trainLength / reportBuilt
    const legacy = normalizeWalkDoc("wf_old", "completed", {
      windowType: "anchored",
      trainMonths: 12,
      testMonths: 3,
      pickBy: "sharpe",
      axes: [],
      stitched: [],
      windows: [],
    });
    expect(legacy.walk?.unit).toBe("month");
    expect(legacy.walk?.pickOn).toBe(12);
    expect(legacy.walk?.trade).toBe(3);
    expect(legacy.walk?.handoff).toBeUndefined();

    // #17: validateWalkForward forwards unit / trainLength / testLength / warmupDuration to quant.validate_object
    const callSpy = vi.fn(async () => ({ mode: "walk_forward", valid: true }));
    const wfCtx = { actions: { call: callSpy } } as unknown as ModuleContext;
    await validationApi(wfCtx).validateWalkForward(
      "obj_wf",
      [{ name: "fast", values: [5, 10] }],
      { windowType: "rolling", unit: "hour", trainLength: 24, testLength: 6, warmupDuration: "12h" },
    );
    expect(callSpy).toHaveBeenCalledWith(
      "quant.validate_object",
      {
        mode: "walk_forward",
        objectId: "obj_wf",
        axes: [{ name: "fast", values: [5, 10] }],
        window: { windowType: "rolling", unit: "hour", trainLength: 24, testLength: 6, warmupDuration: "12h" },
      },
      undefined,
    );
  });
});

describe("ranges typed into validation settings", () => {
  const lookback = { name: "lookback", label: "Lookback", type: "int", min: 12, max: 240 } as never;
  const stop = { name: "stop", label: "Stop", type: "float", min: 0.5, max: 6 } as never;

  it("validates lists, multiplies combinations, and sweeps bool/choice", () => {
    expect(parseList("24, 48, 96", lookback)).toEqual({ values: [24, 48, 96] });
    expect(parseList("24、48，96", lookback)).toEqual({ values: [24, 48, 96] });
    expect(parseList("24, ,96", lookback)).toHaveProperty("error");
    expect(parseList("24，24", lookback)).toHaveProperty("error");
    expect(parseList("24, 24, 48", lookback)).toHaveProperty("error");
    expect(parseList("24, 300", lookback)).toEqual({ error: "Lookback 300 is outside 12–240" });
    expect(parseList("24, 2.5", lookback)).toEqual({ error: "Lookback 2.5 is not a whole number" });
    expect(parseList("24, x", lookback)).toEqual({ error: "Lookback x is not a number" });
    expect(parseList("1.5, 2.5", stop)).toEqual({ values: [1.5, 2.5] });

    const parameters = [lookback, stop];
    const plan = planRanges(parameters, { lookback: "24, 48, 96", stop: "1.5, 2, 3" });
    expect(plan.total).toBe(9);
    expect(runWord(plan)).toBe("Sweep 9");
    expect(runWord(planRanges(parameters, {}))).toBe("Run backtest");

    const shorts = { name: "shorts", type: "bool" as const, default: true, label: "Shorts", line: 3, min: null, max: null };
    const weighting = { name: "weighting", type: "choice" as const, default: "equal", label: "Weighting", line: 4, min: null, max: null, options: [{ value: "equal", label: "Equal" }, { value: "rank", label: "By rank" }] };
    const swept = planRanges([lookback, shorts, weighting] as never, { lookback: "24, 48", shorts: EVERY, weighting: EVERY });
    expect(swept.axes).toEqual([{ name: "lookback", values: [24, 48] }, { name: "shorts", values: [false, true] }, { name: "weighting", values: ["equal", "rank"] }]);
    expect(runWord(swept)).toBe("Sweep 8");
  });

  it("omits stale ofRunId when beforeLaunch modifies settings such as tick sweep 500ms throttle (A-M2)", () => {
    const sampleAxes = [{ name: "fast", values: [5, 10] }];
    expect(buildSweepRequestBody(sampleAxes, "run-prev-1")).toEqual({
      axes: sampleAxes,
      of: "run-prev-1",
    });
    expect(buildSweepRequestBody(sampleAxes, "run-prev-1", { omitOfRunId: true })).toEqual({
      axes: sampleAxes,
    });
    expect(buildSweepRequestBody(sampleAxes, undefined)).toEqual({
      axes: sampleAxes,
    });
  });
});
