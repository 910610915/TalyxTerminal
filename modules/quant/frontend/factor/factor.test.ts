import { describe, expect, it } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { compareLabel } from "./Bottom";
import { publishToast } from "./PublishSheet";
import { CHECKS_NEED, checksFold, heldOutUsedLine, keyNumbers, runUniverse } from "./Result";
import { unplaced, wantsTab } from "./Results";
import { DEFAULT_RUN, factorApi, type FactorNumbers, type FactorRun } from "./api";

const numbers = (over: Partial<FactorNumbers> = {}): FactorNumbers => ({
  rankIc: 0.0312, t: 3.4, longShortNet: 0.081, longShortGross: 0.1, turnover: 0.42, names: 480, members: null,
  mostLike: { name: "Reversal", version: "Style", rho: 0.31 },
  breakEven: 14.8, groupSize: 96, sharpe: 1.1, maxDrawdown: -0.2, days: 2400, groups: 5, holding: 5, ...over,
});
const run = (over: Partial<FactorRun> = {}, holding = 5, last = Date.UTC(2026, 10, 6)): FactorRun => ({
  id: "r3", objectId: "o", number: 3, kind: "run", state: "completed", stage: "done",
  createdAt: Date.UTC(2026, 10, 6, 9, 30), endedAt: Date.UTC(2026, 10, 6, 9, 31), seconds: 2.5,
  formula: "-($close / Ref($close, 5) - 1)", mode: "formula",
  settings: { data: { list: "watch", timeframe: "1d", since: "2024-01-01", until: "2026-11-05" }, run: { ...DEFAULT_RUN, holding }, params: {} },
  changes: [], numbers: numbers({ holding }), review: 0, failure: null, progress: { steps: [], startedAt: 0 },
  starred: false, note: "", of: null, ofNumber: null, sweep: null, version: null,
  data: { dataTo: last, requested: 12 }, codeDigest: null, message: null, updatedAt: 0,
  heldOut: null, futureData: false, results: { state: "none" } as never, resultsProgress: null, ...over,
});

describe("Factor pure logic", () => {
  it("computes checksFold, heldOutUsedLine, compareLabel, and publishToast", () => {
    expect(CHECKS_NEED).toBe(330);
    expect([0, 250, 329, 330, 420].map(checksFold)).toEqual([false, true, true, false, false]);

    expect(heldOutUsedLine(3)).toBe("This held-out period was already used 3 times for this formula.");
    expect(heldOutUsedLine(0)).toBeNull();
    expect(heldOutUsedLine(null)).toBeNull();

    expect(compareLabel(0)).toBeNull();
    expect(compareLabel(1)).toBe("Compare 2 in results");
    expect(compareLabel(3)).toBe("Compare 4 in results");

    expect(publishToast("Short-term reversal", 2, 23)).toBe("Published Short-term reversal v2 from #23");
  });

  it("handles dashes for few names and missing mostLike, and shows common-date deltas only", () => {
    const few = numbers({ days: 0, names: 2, rankIc: 0, t: 0 });
    expect(keyNumbers(few, null, run({ numbers: few }), () => undefined).slice(0, 2).map(item => item.value)).toEqual(["—", "—"]);

    const like = keyNumbers(numbers({ mostLike: null }), null, run(), () => undefined)[5];
    expect(like.value).toBe("—");
    expect(like.title).toBeUndefined();

    const now = run({}, 5), before = run({}, 5);
    const items = keyNumbers(now.numbers, before, now, () => undefined, { rankIc: 0.06372 });
    expect(items[0].delta).not.toBe(" ");
    expect(items[1].delta).toBe(" ");
  });

  it("resolves runUniverse from the run's own data settings and requested count", () => {
    const lists = [{ id: "watch", name: "Watch", count: 5 }] as never;
    const running = run({ state: "running", data: { requested: 12 } });
    expect(runUniverse(running, lists, [])).toBe("Watch (12)");
    const noCount = run({
      state: "running", data: null,
      settings: { ...run().settings, data: { list: "watch", timeframe: "1d", since: "2024-01-01", until: "2026-11-05", symbols: Array(7).fill({ instrument: {} }) as never } },
    });
    expect(runUniverse(noCount, lists, [])).toBe("Watch (7)");
    const other = run({ state: "running", id: "r4", number: 4, data: { requested: 30 } });
    expect(runUniverse(other, lists, [])).toBe("Watch (30)");
  });

  it("tracks unplaced missing sections, wantsTab eligibility, and repeated vs query parameters", async () => {
    expect(unplaced({ tab: "costs" as const, missing: { split: "placed", surprise: "Something new" } })).toEqual([["surprise", "Something new"]]);
    expect(unplaced({ tab: "event", missing: { event: "a", table: "b" } })).toEqual([]);

    expect(wantsTab("returns", "done", false)).toBe(true);
    expect(wantsTab("ic", "failed", false)).toBe(true);
    for (const status of ["waiting", "running", undefined]) expect(wantsTab("costs", status, false)).toBe(false);
    expect(wantsTab("settings", "done", false)).toBe(false);
    expect(wantsTab("returns", undefined, true)).toBe(true);

    const seen: string[] = [];
    const ctx = { routes: { fetch: async (path: string) => { seen.push(path); return { ok: true, json: async () => ({}) }; } } } as unknown as ModuleContext;
    await factorApi(ctx).results("run-1", { tab: "returns", vs: ["run-2", "run-3", "run-4"] });
    await factorApi(ctx).results("run-1", { tab: "ic", cell: 3 });
    await factorApi(ctx).results("run-1");
    expect(seen).toEqual([
      "/factor-runs/run-1/results?tab=returns&vs=run-2&vs=run-3&vs=run-4",
      "/factor-runs/run-1/results?tab=ic&cell=3",
      "/factor-runs/run-1/results",
    ]);
  });
});
