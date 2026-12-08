import { describe, expect, it } from "vitest";
import type { ModelRun } from "./api";
import { COLUMNS, tiers } from "./Experiments";
import { algoLabel, headSpan, heldOutUses, latestOnly, pickSelected, prepWidth, runLabel, selHeight } from "./format";
import { alpha360Only, matchingBases, nextEarlyStop, visible } from "./Prep";
import { decimals } from "./results/ValuesTab";

const run = (over: Partial<ModelRun> = {}): ModelRun => ({
  id: "r1", objectId: "o", number: 12, kind: "train", batch: null, group: null, status: "completed", state: "completed", stage: "done",
  createdAt: 0, started: 0, finished: 1, time: 600, mode: "standard", algo: "lightgbm", label: "5D rank", inputs: [],
  params: { label: "CSRank(Ref($open, -6) / Ref($open, -1) - 1)" }, values: {}, run: { cost: 5, topN: 50 }, progress: null, queue: null,
  failure: null, stopped: null, windowsTotal: 23, windowsDone: 23, windows: [], perWindow: true,
  metrics: { ric: 0.0123, t: 2.1, lsNet: 0.04, turnover: 0.3, trainIc: 0.05, windows: 23, positive: 15 },
  baselines: null, checks: [], review: 0, passed: 7, combinedFrom: null, of: null, ofNumber: null,
  dataTo: Date.UTC(2026, 9, 30), dataFrom: null, dataNotes: [], memory: null, estimate: null, starred: false,
  note: "", published: null, heldOut: null, message: null, overrides: {}, pipeline: null, horizon: 5, heldOutFrom: null, ...over,
} as unknown as ModelRun);

describe("Model pure logic", () => {
  it("computes concurrency tiers fitting CPU and memory budget", () => {
    const GB = 1024 ** 3;
    const machine = { concurrency: 2, cpus: 8, memoryUsed: 3, memoryTotal: 25.6, budget: 12.8, running: 1, waiting: 0 };
    expect(tiers(machine, 5 * GB).map(item => item.count)).toEqual([1, 2]);
    expect(tiers(machine, 5 * GB)[1].label).toBe("2 at a time · about 10 GB of 12.8 GB");
    expect(tiers({ ...machine, budget: 1 }, 5 * GB).map(item => item.count)).toEqual([1]);
    expect(tiers({ ...machine, cpus: 2 }, 1 * GB).map(item => item.count)).toEqual([1, 2]);
  });

  it("picks selected run without auto-jumping to best batch group and preserves selection across completions", () => {
    const runs = [
      run({ id: "a", number: 14, metrics: { ric: 0.01 } as never }),
      run({ id: "b", number: 13, metrics: { ric: 0.05 } as never }),
      run({ id: "c", number: 12, status: "running", state: "running" }),
    ];
    expect(pickSelected(runs, null)?.number).toBe(14);

    const before = [run({ id: "a", number: 7, status: "running", state: "running" }), run({ id: "b", number: 6, status: "running", state: "running" }), run({ id: "c", number: 5 })];
    const after = [run({ id: "a", number: 7 }), run({ id: "b", number: 6 }), run({ id: "c", number: 5 })];
    expect(pickSelected(before, "c")?.id).toBe("c");
    expect(pickSelected(after, "c")?.id).toBe("c");
  });

  it("exposes table columns at 1440px, evaluates showIf visibility, and formats labels/spans/sizes", () => {
    const shown = COLUMNS.filter(column => !column.hideBelow || column.hideBelow <= 1100).map(column => column.label);
    for (const label of ["Test Rank IC", "t", "vs input", "L–S net", "Turnover", "Train − test", "> 0", "Checks", "Time", "Data to"]) {
      expect(shown, label).toContain(label);
    }

    const all = [
      { name: "algorithm", label: "Algorithm", type: "choice", default: "lightgbm" },
      { name: "lgb_leaves", label: "Leaves", type: "integer", default: 210, showIf: { algorithm: "lightgbm" } },
      { name: "xgb_depth", label: "Max depth", type: "integer", default: 6, showIf: { algorithm: "xgboost" } },
    ] as never[];
    expect(visible(all[1], { algorithm: "xgboost" }, all)).toBe(false);
    expect(visible(all[2], { algorithm: "xgboost" }, all)).toBe(true);
    expect(visible(all[1], { algorithm: "lightgbm" }, all)).toBe(true);

    expect(heldOutUses([])).toBe("none");
    expect(heldOutUses([{ number: 4, version: 2, objectName: "Momentum" }, { number: 9, version: null, objectName: "Value" }]))
      .toBe("#4 (v2) in Momentum, #9 in Value");

    expect(runLabel("train", 1, null)).toBe("Train");
    expect(runLabel("batch", 4, null)).toBe("Train a batch · 4 groups");
    expect(runLabel("batch", 1, null)).toBe("Train a batch");
    expect(runLabel("heldout", 1, 12)).toBe("Validate #12 on held-out");
    expect(runLabel("check", 1, null)).toBe("Check only");

    expect(headSpan({ timeframe: "1d", since: "2016-01-04", until: "latest", heldOutFrom: "2025-01-01" }))
      .toEqual({ often: "each day", years: "2016–2024", held: { text: "2025–", title: "Held out from Jan 1, 2025" } });
    expect(headSpan({ timeframe: "1d", since: "2024-11-07", until: "2026-11-06", heldOutFrom: "2026-06-01" }))
      .toEqual({ often: "each day", years: "2024–2026", held: { text: "Jun 2026", title: "Held out from Jun 1, 2026" } });
    expect(headSpan({ timeframe: "1d", since: "2020-01-01", until: "latest" }).years).toBe("2020–");

    const answers = latestOnly();
    const first = answers.next(), second = answers.next();
    expect(answers.current(first)).toBe(false);
    expect(answers.current(second)).toBe(true);

    expect(prepWidth(100, 1440)).toBe(280);
    expect(prepWidth(1300, 1440)).toBe(920);
    expect(prepWidth(500, 1440)).toBe(500);
    expect(selHeight(50, 700)).toBe(220);
    expect(selHeight(690, 700)).toBe(560);
  });

  it("handles Alpha360 lookback, early stop defaults, base-run matching, algoLabel, and value decimals", () => {
    expect(alpha360Only([{ source: "builtin", ref: "alpha360" }])).toBe(true);
    expect(alpha360Only([{ source: "builtin", ref: "alpha360" }, { source: "library", ref: "momentum" }])).toBe(false);
    expect(alpha360Only([])).toBe(false);

    const add = { earlyStopOn: [{ id: "ic" }, { id: "loss" }, { id: "ric" }] };
    const adarnn = { earlyStopOn: [{ id: "loss" }, { id: "ic" }] };
    const lstm = {};
    expect(nextEarlyStop(undefined, lstm, adarnn)).toBe("loss");
    expect(nextEarlyStop("ic", add, adarnn)).toBe("loss");
    expect(nextEarlyStop("loss", adarnn, add)).toBe("ic");
    expect(nextEarlyStop("ric", add, adarnn)).toBeUndefined();
    expect(nextEarlyStop(undefined, adarnn, lstm)).toBeUndefined();

    const inputs = [{ source: "builtin", ref: "alpha158" }];
    const runs = [
      { id: "a", number: 14, label: "run #14 · LSTM", algorithm: "lstm", inputs, lookback: 20, width: 64, layers: 2 },
      { id: "b", number: 15, label: "run #15 · GRU", algorithm: "gru", inputs, lookback: 30, width: 64, layers: 2 },
      { id: "c", number: 16, label: "run #16 · GRU", algorithm: "gru", inputs: [], lookback: 20, width: 64, layers: 2 },
    ];
    expect(matchingBases(runs, { inputs, nn_lookback: 20 }).map(r => r.id)).toEqual(["a"]);
    expect(matchingBases(runs, { inputs, nn_lookback: 30, nn_width: 64 }).map(r => r.id)).toEqual(["b"]);
    expect(matchingBases(undefined, {})).toEqual([]);

    expect(algoLabel("lightgbm")).toBe("LightGBM");
    expect(algoLabel("xgboost")).toBe("XGBoost");
    expect(algoLabel("lstm")).toBe("LSTM");

    expect(decimals([0.0012, 0.0031, 0.0007])).toBe(4);
    expect(decimals([0.012, 0.031])).toBe(3);
    expect(decimals([0.45, 0.65])).toBe(2);
  });
});
