import { describe, expect, it, vi } from "vitest";
import type { RunSettings, RunSettingsView } from "./api";
import { CHECKS, run, work } from "./fixtures";
import { paramsLine, settingName } from "./names";
import { dataToText } from "./Results";
import { differing } from "./Settings";
import { mergeRun, noOwnResults, progressText, rowProgress, stored_of } from "./StrategyPage";
import { checkItems, costsText, keyNumbers, runRows } from "./Work";

const compared = {
  runId: "run-9", number: 9, label: "#9", stats: null,
  delta: { cagr: 0.021, maxDrawdown: -0.014, sharpe: 0.1, overBenchmark: 0.02, costsAYear: -0.005, trades: -12, totalReturn: null },
  whatDiffers: ["periods differ"],
};

describe("Strategy pure logic", () => {
  it("formats costs, builds key numbers with section jumps, and maps check items", () => {
    expect([costsText(0.1007), costsText(0.0004), costsText(0.00004), costsText(0)])
      .toEqual(["−10.1%", "−0.04%", "0.00%", "0.0%"]);

    const items = keyNumbers(work({ compared }), () => undefined);
    expect(items.map(item => item.label)).toEqual(["CAGR", "Max drawdown", "Sharpe", "Over BTC hold", "Costs, a year", "Trades"]);
    expect(items[0].title).toContain("Total +14.5%");
    expect(items[2].title).toBe("annualized over 365 days");
    expect(items[3].title).toBe("A year: CAGR minus BTC hold CAGR");
    expect(items[4].title).toContain("Fees 52% of gross");

    const go = vi.fn();
    const clickable = keyNumbers(work(), go);
    clickable[1].onClick?.();
    clickable[2].onClick?.();
    clickable[4].onClick?.();
    expect(go.mock.calls.map(call => call[0])).toEqual(["equity", "rolling", "costs"]);

    const checkGo = vi.fn();
    const checks = checkItems(CHECKS, checkGo);
    expect(checks.map(item => item.state)).toEqual(["notrun", "ok", "watch"]);
    expect(checks[0].onClick).toBeUndefined();
    checks[2].onClick?.();
    expect(checkGo).toHaveBeenCalledWith("trades");
  });

  it("marks selected/compared/checked runRows, merges settings, tracks progress, and resolves own results", () => {
    const rows = runRows([
      { id: "a", number: 2, kind: "backtest", state: "completed", createdAt: 1, endedAt: 2, changes: [{ what: "lookback", from: 24, to: 48 }], stats: work().stats, failure: null, starred: true, note: "", tags: ["notebook"], heldOut: false },
      { id: "b", number: 1, kind: "backtest", state: "failed", createdAt: 1, endedAt: 2, changes: [], stats: null, failure: { error: "boom", line: 7 }, starred: false, note: "", tags: [], heldOut: false },
    ], "a", "b", new Set(["b"]));
    expect(rows.map(r => [r.selected, r.compared, r.checked])).toEqual([[true, false, false], [false, true, true]]);

    expect(mergeRun({ exchange: { leverage: 2 }, capital: 5 }, { exchange: { stopTrigger: "mark" } }))
      .toEqual({ exchange: { leverage: 2, stopTrigger: "mark" }, capital: 5 });
    expect(mergeRun({ exchange: { leverage: 2 }, costs: { impact: 1 } }, { exchange: { leverage: null }, capital: null }))
      .toEqual({ costs: { impact: 1 } });

    expect(progressText(run({ state: "running", progress: { simulatedTo: Date.UTC(2024, 5, 1), value: 0.4, tradesSoFar: 17, stage: "backtest" } })))
      .toEqual({ stage: "Backtesting to Jun 1, 2024", count: "17 trades", value: 0.4 });

    const sweepRow = {
      id: "run-11", number: 11, kind: "sweep" as const, state: "running" as const, stage: "sweep", createdAt: 0, endedAt: null,
      changes: [], stats: null, failure: null, starred: false, note: "", tags: [], heldOut: false,
      sweep: { metric: "sharpe", done: 1, total: 3, completed: 1, failed: 0, best: null },
    };
    expect(rowProgress(sweepRow)).toEqual({ stage: "Running the combinations", count: "1 of 3", value: 1 / 3 });
    expect(rowProgress({ ...sweepRow, stage: "data" })).toEqual({ stage: "Fetching prices", value: null });
    expect(rowProgress(null).stage).toBe("Starting");

    expect(noOwnResults(run({ id: "run-8", kind: "walk", shownRunId: "run-8" }))).toBe(true);
    expect(noOwnResults(run({ id: "run-7", kind: "sweep", shownRunId: "run-7c" }))).toBe(false);
    expect(noOwnResults(run({ id: "run-6", kind: "backtest", shownRunId: "run-6" }))).toBe(false);
    expect(noOwnResults(null)).toBe(false);

    const fetch = { step: "prices" as const, done: 150, total: 617, leftOut: ["VRSK", "K", "WBD", "HBI"] };
    expect(progressText(run({ state: "preparing", stage: "data", progress: { stage: "data", fetch } as never })))
      .toEqual({ stage: "Fetching prices: 150 of 617", count: "4 left out: VRSK, K, WBD, …", value: 150 / 617 });
    expect(progressText(run({ state: "preparing", stage: "data", progress: { stage: "data", fetch: { ...fetch, step: "terms", leftOut: [] } } as never })).stage)
      .toBe("Reading trading terms: 150 of 617");
    expect(progressText(run({ state: "preparing", stage: "data", progress: null })).stage).toBe("Fetching prices");
    expect(progressText(run({ state: "preparing", stage: "environment", progress: { stage: "environment", fetch } as never })).stage)
      .toBe("Preparing the environment");
    expect(progressText(run({ state: "running", stage: "sweep", progress: null })).stage).toBe("Running the combinations");
  });

  it("formats data-to dates, human-readable setting names, differing settings, and stored_of CFD overrides", () => {
    expect(dataToText("2025-10-31")).toBe("Oct 31, 2025");
    expect(dataToText(Date.UTC(2025, 9, 31))).toBe("Oct 31, 2025");
    expect(dataToText(undefined)).toBe("");
    expect(dataToText("2026-11-07T12:29:00+00:00")).toBe("Nov 7, 2026");
    expect(dataToText({})).toBe("");

    const parameters = [
      { name: "stop_atr", label: "Stop (ATR)" },
      { name: "trail_atr", label: "Trailing stop (ATR)" },
      { name: "risk", label: "Risk per trade (%)" },
      { name: "shorts", label: "Trade the short side" },
    ];
    const keys = [
      "stop_atr", "param.trail_atr", "risk", "shorts", "costs.feePct", "costs.feeSource", "costs.makerPct",
      "run.costs.halfSpreadBps", "exchange.maintenancePct", "costs.volumeCapPct", "data.since", "benchmark.kind",
      "riskFree.basis", "maxPosition", "limitThroughTicks", "costs.someNewThing", "unlabelled_param",
    ];
    for (const key of keys) {
      expect(settingName(key, parameters), key).not.toMatch(/[._]|[a-z][A-Z]/);
    }
    expect(settingName("stop_atr", parameters)).toBe("Stop, ATR");
    expect(settingName("costs.feePct")).toBe("Taker fee, %");
    expect(paramsLine({ stop_atr: 2, risk: 1, shorts: true }, parameters))
      .toBe("stop 2, risk per trade 1, trade the short side on");

    const changed = differing(
      { capital: 20_000, exchange: { leverage: 5, stopTrigger: "last" } },
      { capital: 10_000, exchange: { leverage: 1, stopTrigger: "last" } },
    );
    expect([...changed].sort()).toEqual(["capital", "exchange.leverage"]);

    const defaults = {
      capital: 10000, currency: "USD", executionMode: "ticks", maxPosition: 1, fill: "nextOpen",
      shorting: "allowed", halted: "keep", benchmark: { kind: "hold" }, riskFree: { basis: "zero" },
      heldOutFrom: null, limitThroughTicks: 0,
      exchange: { leverage: 100, marginModel: "standard", liquidation: true, maintenancePct: 50, stopTrigger: "last", positionMode: "hedge" },
      costs: { commissionPerLot: 0, feeSource: "from Market", feePct: 0.04, makerPct: 0.02, halfSpreadBps: 0, impact: 0, volumeCapPct: null },
    } as unknown as RunSettings;
    const settingsView = { kind: "cfd", defaults, effective: defaults, applicable: { exchange: [], costs: [] } } as unknown as RunSettingsView;
    const cfdRun = {
      ...defaults, currency: "JPY", executionMode: "bars",
      costs: { ...defaults.costs, feeSource: "from Market", feePct: 0.05 },
    } as unknown as RunSettings;
    const stored = stored_of(cfdRun, settingsView);
    expect(stored.currency).toBe("JPY");
    expect(stored.executionMode).toBe("bars");
    expect(stored.costs?.feePct).toBeUndefined();
  });
});
