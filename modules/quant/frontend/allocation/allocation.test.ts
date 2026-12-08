import { describe, expect, it, vi } from "vitest";
import { outsideChanges, proxiedAt, reviewOnly, trialWanted } from "./AllocationPage";
import { compareChange, compareFigure } from "./PublishSheet";
import { benchmarkSyntaxError, groupDisplay, listValues, rebalanceAtText, shownDay, withLink } from "./Settings";
import { trialStatus } from "./ThisPeriod";
import { allocationChecks, changePlain, changeWriter, keyNumbers } from "./Work";
import { differsFrom } from "./differs";
import { visible } from "./settingsRules";
import type { AllocationRun, Capability, Metrics } from "./api";

const metrics: Metrics = {
  total: 0.2, cagr: 0.0581, vol: 0.0783, sharpe: 0.76, maxDrawdown: -0.228,
  turnover: 0.38, costDrag: 0.0003, vs6040: 0.015, vsEqualWeight: -0.0459,
};
const run = (patch: Partial<AllocationRun> = {}): AllocationRun => ({
  id: "r1", number: 8, runKind: "backtest", state: "completed", stage: "done", createdAt: 0, endedAt: 1, seconds: 3,
  metrics, changes: [], starred: false, note: "", progress: null, failure: null, message: null, of: null,
  objectId: "o", data: null, stopped: null, notes: [], queue: null, ...patch,
});
const caps = (patch: Partial<Capability> = {}): Capability => ({
  short: true, costAware: true, robustReturns: false, robustCovariance: true, regularization: true, riskCaps: ["cvar"],
  count: true, turnover: true, tracking: true, returns: false, measure: true, tree: false, budget: false, ...patch,
});
const decl = (name: string, showIf: Record<string, unknown> | null = null) =>
  ({ name, type: "text", default: "", min: null, max: null, label: name, line: 1, showIf } as never);

describe("Allocation pure logic", () => {
  it("builds key numbers with signed returns, pending states, and custom/equal benchmarks", () => {
    const items = keyNumbers(metrics, null, () => undefined);
    expect(items.map(item => [item.label, String(item.value)])).toEqual([
      ["CAGR", "+5.81%"],
      ["Volatility", "7.83%"],
      ["Sharpe", "0.76"],
      ["Max drawdown", "−22.8%"],
      ["vs 60/40", "+1.50 pt"],
      ["vs equal weight", "−4.59 pt"],
      ["Turnover", "38%"],
    ]);

    expect(keyNumbers(undefined, null, () => undefined, "not run").every(item => item.pending === "not run")).toBe(true);
    expect(keyNumbers(undefined, null, () => undefined).every(item => item.pending === "")).toBe(true);

    const custom = keyNumbers(undefined, null, () => undefined, undefined, { mode: "symbols", label: "QQQ 100%" });
    expect(custom.some(k => k.label === "vs QQQ 100%")).toBe(true);
    expect(custom.some(k => k.label === "vs 60/40")).toBe(false);

    const equal = keyNumbers(undefined, null, () => undefined, undefined, { mode: "equal", label: "Equal weight" });
    expect(equal.some(k => k.label === "vs 60/40")).toBe(false);
    expect(equal.some(k => k.label === "vs Equal weight")).toBe(false);
    expect(equal.length).toBe(custom.length - 1);
  });

  it("maps allocation checks, visibility rules, diffs, and change descriptions", () => {
    const items = allocationChecks([
      { id: "binding", name: "Limits that bind", value: "80%", need: "50% or less", state: "fail" },
      { id: "solver", name: "Solver failed or fell back", value: "0", need: "0", state: "pass" },
    ], vi.fn());
    expect(items.map(item => item.state)).toEqual(["watch", "ok"]);

    expect(visible(decl("cardinality"), {}, caps())).toBe(true);
    expect(visible(decl("cardinality"), {}, caps({ count: false }))).toBe(false);
    expect(visible(decl("short_cap"), {}, caps({ short: false }))).toBe(false);
    expect(visible(decl("robust_covariance"), { risk_measure: "cvar" }, caps())).toBe(false);
    expect(visible(decl("expected_returns", { objective: "max_ratio" }), { objective: "min_risk" }, caps({ returns: true }))).toBe(false);

    expect([...differsFrom({ lookback: 126, covariance: "oas", cost_multiple: 1 }, { lookback: 252, covariance: "oas" })]).toEqual(["lookback"]);
    expect([...differsFrom({ pool: [{ ticker: "SPY", group: "Stocks" }], lookback: 126 }, { pool: [{ group: "Stocks", ticker: "SPY" }], lookback: 126 })]).toEqual([]);
    expect([...differsFrom({ pool: [{ ticker: "SPY", group: "Bonds" }], lookback: 252 }, { pool: [{ group: "Stocks", ticker: "SPY" }], lookback: 126 })].sort()).toEqual(["lookback", "pool"]);

    expect(changePlain(run({ changes: [{ name: "lookback", from: 252, to: 126 }] }))).toBe("lookback 252d → 126d");
    expect(changePlain(
      run({ changes: [{ name: "cost_multiple", from: null, to: 1 }, { name: "frequency", from: "weekly", to: "monthly" }] }),
      changeWriter([{ name: "frequency", options: [{ value: "weekly", label: "Weekly" }, { value: "monthly", label: "Monthly" }] } as never]),
    )).toBe("rebalance weekly → monthly");
    expect(changePlain(run({ number: 1 }))).toBe("First run");

    const write = changeWriter([{ name: "pool", label: "Assets" }, { name: "shocks", label: "Shocks" }] as never);
    const listText = changePlain(run({
      changes: [
        { name: "pool", from: [{ ticker: "One name on a signal #16" }], to: [] },
        { name: "shocks", from: [{}, {}, {}], to: [{}, {}, {}, {}] },
      ],
    }), write);
    expect(listText).toBe("assets 1 → none, shocks 3 → 4");
  });

  it("formats publish comparison figures, sweep lists, trial statuses, linked pool rows, and proxy ranges", () => {
    const row = (extra: Record<string, unknown>) => ({ measure: "x", previous: null, current: null, change: null, unit: "pct", ...extra }) as never;
    expect(compareFigure(row({ unit: "pct", signed: false, digits: 2 }), 0.0654)).toBe("6.54%");
    expect(compareFigure(row({ unit: "pct", signed: false, digits: 0 }), 0.3943)).toBe("39%");
    expect(compareFigure(row({ unit: "ratio", digits: 2 }), 0.76)).toBe("0.76");
    expect(compareFigure(row({ unit: "pct", signed: true, digits: 2 }), 0.0299)).toMatch(/^\+/);
    expect(compareFigure(row({ unit: "pt", digits: 2 }), 0.0143)).toMatch(/^\+1\.43 pt$/);
    expect(compareChange(row({ unit: "pct", signed: false, digits: 2, change: 0.001 }))).toMatch(/^\+0\.10 pt$/);
    expect(compareChange(row({ unit: "ratio", digits: 2, change: -0.05 }))).toBe("−0.05");

    expect(listValues("126, 252, 504")).toEqual([126, 252, 504]);
    expect(listValues("126, x, ")).toEqual([126]);

    expect(trialStatus({ busy: true, engineWarm: false }, false)).toBe("Starting the research process…");
    expect(trialStatus({ busy: true, engineWarm: true }, false)).toBe("Solving…");
    expect(trialStatus({ busy: true, engineWarm: false }, true)).toBe("Solving…");
    expect(trialStatus({ busy: false, seconds: 0.184 }, true)).toBe("0.18 s");
    expect(trialStatus({ busy: false }, false)).toBe("");

    const rowsNow = [{ ticker: "SPY", group: "Stocks", currency: "USD", from: "", proxy: "", kind: "", runId: "" }];
    const added = withLink(rowsNow, { name: "Breakout BTC run #14", kind: "run", runId: "run-14", from: "2018-01-02", to: "2024-10-31" } as never);
    expect(added).toHaveLength(2);
    expect(added[1]).toMatchObject({ ticker: "Breakout BTC run #14", group: "Strategies", kind: "run", runId: "run-14", currency: "" });
    expect(withLink(added, { name: "Breakout BTC run #14", kind: "run", runId: "run-14", from: "2018-01-02" } as never)).toHaveLength(2);
    expect(withLink(rowsNow, { name: "Minimum variance v2", kind: "library", runId: "v-2" } as never)[1]).toMatchObject({ kind: "library", runId: "v-2" });

    const notes = ["IEF before Jul 2002 from VFITX", "6 missing closes (DBC 3): returns run across the gap"];
    expect([...proxiedAt(notes, "2001-12-31")]).toEqual(["IEF"]);
    expect([...proxiedAt(notes, "2002-07-01")]).toEqual([]);
    expect([...proxiedAt(notes, "2020-01-31")]).toEqual([]);

    expect(shownDay("2024-11-06")).toBe("Nov 6, 2024");
    expect(shownDay("2026-11-07")).toBe("Nov 7, 2026");
    expect(shownDay("")).toBe("");
    expect(shownDay(undefined)).toBe("");
  });

  it("evaluates trialWanted, reviewOnly, outsideChanges, rebalanceAtText, groupDisplay, and benchmarkSyntaxError", () => {
    const quiet = { pool: 3, hasRun: true, edits: 0, pinned: false, failed: false };
    expect(trialWanted({ ...quiet, reviewPending: false })).toBe(false);
    expect(trialWanted({ ...quiet, reviewPending: true })).toBe(true);
    expect(reviewOnly({ ...quiet, reviewPending: true })).toBe(true);
    expect(reviewOnly({ ...quiet, edits: 1, reviewPending: true })).toBe(false);
    expect(reviewOnly({ ...quiet, pinned: true, reviewPending: true })).toBe(false);
    expect(trialWanted({ ...quiet, pool: 0, reviewPending: true })).toBe(false);
    for (const one of [{ hasRun: false }, { edits: 2 }, { pinned: true }, { failed: true }]) {
      expect(trialWanted({ ...quiet, ...one, reviewPending: false })).toBe(true);
    }

    const settings = { data: { since: "2016-11-01", until: "2024-10-31", heldOutFrom: "2024-01-01" }, pool: [{ ticker: "SPY" }, { ticker: "IEF" }] };
    expect(outsideChanges(settings, [{ ticker: "SPY" }, { ticker: "IEF" }], { since: "2016-11-01", heldOutFrom: "2024-01-01", untilLatest: true })).toEqual([]);
    expect(outsideChanges(settings, [{ ticker: "SPY" }, { ticker: "IEF" }, { ticker: "BTC" }], { since: "2018-01-01", heldOutFrom: "2024-01-01", untilLatest: true })).toEqual(["assets", "dates"]);

    const latestSettings = { pool: [{ ticker: "SPY" }, { ticker: "IEF" }], data: { since: "2020-01-01", until: "2026-12-04", heldOutFrom: null } };
    expect(outsideChanges(latestSettings, [{ ticker: "SPY" }, { ticker: "IEF" }], { since: "2020-01-01", until: "latest", heldOutFrom: null })).toEqual([]);
    expect(outsideChanges(latestSettings, [{ ticker: "SPY" }, { ticker: "IEF" }], { since: "2020-01-01", until: "2026-11-01", heldOutFrom: null })).toEqual(["dates"]);

    expect(rebalanceAtText("weekly")).toContain("Week-end close");
    expect(rebalanceAtText("monthly")).toContain("Month-end close");
    expect(rebalanceAtText("quarterly")).toContain("Quarter-end close");
    expect(groupDisplay("Funds")).toBe("Funds");
    expect(groupDisplay("Uninvested cash")).toBe("Uninvested cash");

    expect(benchmarkSyntaxError("SPY 60%, IEF 40%")).toBeNull();
    expect(benchmarkSyntaxError("QQQ")).toBeNull();
    expect(benchmarkSyntaxError("")).not.toBeNull();
    expect(benchmarkSyntaxError("QQQ 50%, ")).not.toBeNull();
    expect(benchmarkSyntaxError("SPY 60%, IEF 30%")).toContain("90%");
    expect(benchmarkSyntaxError("SPY 60, IEF 40")).toContain("%");
  });
});
