import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import {
  allocationApi,
  allocationNotices,
  cashRateLabel,
  covariancePeriod,
  groupDisplay,
  assetLabel,
  buildPortfolioEquityFigure,
  buildWeightEvolutionFigure,
  DEFAULT_CAPABILITIES,
  isAllocationLookaheadLeak,
  lookaheadBadgeText,
  normalizeAllocationRunRow,
} from "./api";
import { differsFrom } from "./differs";
import {
  ADVANCED_OBJECTIVES,
  advancedSummary,
  buildAllocationParamsPatch,
  DELETED_ALLOCATION_FIELDS,
  isFieldVisible,
  isMaxTurnoverDisabled,
  PRIMARY_OBJECTIVES,
  sanitizeAllocationParams,
} from "./settingsRules";
import {
  allocationFieldErrors,
  benchmarkSyntaxError,
  buildPoolRows,
  defaultGroupBps,
  FREQUENCY_LABELS,
  listValues,
  poolImpact,
  normalizeGroupCosts,
  shownDay,
  withStrategySnapshot,
  withWorkspaceStrategy,
} from "./Settings";
import { flattenAllocationSettings } from "./Results";
import { axisLabel, buildSweepAxisOptions, DEFAULT_SWEEP_AXIS_NAMES } from "./SweepGrid";
import { allocationKeyNumbers } from "./Work";
import { readAxis } from "./axis";

describe("Slimmed Allocation 14-method capabilities & PoolSheet logic", () => {
  it("shows consequences for removed groups while preserving independent limits", () => {
    const keep = {ticker:"SPY", group:"Funds"};
    const drop = {ticker:"QQQ", group:"Growth"};
    const limits = [{group:"Funds", min:"", max:"70"}, {group:"Growth", min:"", max:"40"}];
    const result = poolImpact([keep,drop], [keep], {group_limits:limits, budget:[{group:"Funds", share:50}, {group:"Growth", share:50}]});
    expect(result).toEqual({removed:["Growth"], limits:[limits[0]], changedBudget:true});
    expect(listValues("126、252，504")).toEqual([126,252,504]);
    expect(listValues("126, ,504")).toEqual([]);
    expect(listValues("126,-1")).toEqual([]);
    expect(listValues("126、252、252")).toEqual([]);
    expect(readAxis("frequency", "quarterly，monthly").values).toEqual(["quarterly", "monthly"]);
    expect(readAxis("max_weight", "10,bad").error).toBeTruthy();
  });
  it("keeps the dated reason once and preserves unrelated warnings and custom group names", () => {
    const pool = [{ ticker: "sv_1", versionId: "sv_1", name: "Trend", version: 1, group: "User" }];
    const dropped = [{ asset: "sv_1", reason: "zero_variance" }, { asset: "SPY", reason: "no_data" }];
    const warnings = [{ ...dropped[0], date: "2025-03-31", message: "sv_1 excluded" },
      { asset: "sv_1", message: "sv_1 gross" }];
    const notices = allocationNotices(pool, dropped, warnings);
    expect(notices.map(n => n.message)).toEqual([
      "Trend v1 excluded on 2025-03-31 (no variation in returns).", "Trend v1 gross", "Excluded SPY: no price data",
    ]);
    expect(groupDisplay("User")).toBe("User");
    expect(covariancePeriod("daily")).toBe("Daily returns");
    expect(covariancePeriod("monthly")).toBe("Monthly returns");
  });

  it("uses solver capabilities for constraints and preserves stable identities on edits", () => {
    for (const objective of Object.keys(DEFAULT_CAPABILITIES)) {
      expect(isFieldVisible("max_weight", { objective })).toBe(!["equal_weight", "inverse_volatility", "nco"].includes(objective));
      expect(isFieldVisible("group_limits", { objective })).toBe(DEFAULT_CAPABILITIES[objective].convex);
    }
    expect(buildSweepAxisOptions(["Funds"], { objective: "inverse_volatility" })).not.toContain("group_max:Funds");
    expect(sanitizeAllocationParams({ pool: [{ ticker: "AAA", instrumentId: "US:AAA" }] }).pool)
      .toMatchObject([{ instrumentId: "US:AAA" }]);
    const pool = [{ ticker: "SPY", group: "Funds" },
      { ticker: "sv_2", versionId: "sv_2", name: "Trend", version: 2, group: "Strategies" }];
    expect(assetLabel(pool, "sv_2")).toBe("Trend v2");
    const weights = { "2025-10-01": { SPY: .4871, sv_2: .5129 } };
    const group = buildWeightEvolutionFigure(weights, pool, "group");
    const asset = buildWeightEvolutionFigure(weights, pool, "asset");
    expect(group?.data.map(tr => tr.name)).toEqual(["Funds", "Strategies"]);
    expect(asset?.data.map(tr => tr.name)).toEqual(["SPY", "Trend v2"]);
    expect(asset?.data[1].y[0]).toBeCloseTo(51.29);
    const eq = buildPortfolioEquityFigure([
      { date: "2024-02-01", equity: .999, net: -.001, gross: 0, cost: .001, benchmark: .999 },
      { date: "2024-02-02", equity: .999, net: 0, gross: 0, cost: 0, benchmark: .999 },
    ]);
    expect(eq?.data[1].y[0]).toBeCloseTo(-.1);
    expect(eq?.data[2].meta.role).toBe("benchmark");
    expect(differsFrom({ pool: [pool[0], { ...pool[1], ticker: "Trend" }] }, { pool }).size).toBe(0);
  });

  it("enforces exact 14-method capability visibility & net=0% homogeneous max_turnover guard", () => {
    expect(PRIMARY_OBJECTIVES).toHaveLength(7);
    expect(ADVANCED_OBJECTIVES).toHaveLength(7);
    expect(Object.keys(DEFAULT_CAPABILITIES)).toHaveLength(14);

    // budget ONLY for risk_budget
    expect(isFieldVisible("budget", { objective: "risk_budget" })).toBe(true);
    expect(isFieldVisible("budget", { objective: "risk_parity" })).toBe(false);
    expect(isFieldVisible("budget", { objective: "min_risk" })).toBe(false);

    // risk_aversion ONLY for max_utility
    expect(isFieldVisible("risk_aversion", { objective: "max_utility" })).toBe(true);
    expect(isFieldVisible("risk_aversion", { objective: "min_risk" })).toBe(false);

    // ew_half_life ONLY for covariance === "ew"
    expect(isFieldVisible("ew_half_life", { covariance: "ew" })).toBe(true);
    expect(isFieldVisible("ew_half_life", { covariance: "ledoit_wolf" })).toBe(false);

    // min_return ONLY for min_risk
    expect(isFieldVisible("min_return", { objective: "min_risk" })).toBe(true);
    expect(isFieldVisible("min_return", { objective: "max_ratio" })).toBe(false);

    // confidence hidden for benchmark_tracking & non-convex methods
    expect(isFieldVisible("confidence", { objective: "min_risk" })).toBe(true);
    expect(isFieldVisible("confidence", { objective: "benchmark_tracking" })).toBe(false);
    expect(isFieldVisible("confidence", { objective: "hrp" })).toBe(false);

    // max_turnover hidden for all 6 non-convex methods
    for (const nonConvex of ["equal_weight", "inverse_volatility", "hrp", "herc", "nco", "schur"]) {
      expect(isFieldVisible("max_turnover", { objective: nonConvex })).toBe(false);
      expect(isMaxTurnoverDisabled({ objective: nonConvex, net: 100 })).toBe(true);
    }

    // max_turnover enabled for 8 convex methods, disabled at net=0% for 4 homogeneous methods
    for (const homo of ["max_ratio", "risk_parity", "risk_budget", "max_diversification"]) {
      expect(isFieldVisible("max_turnover", { objective: homo })).toBe(true);
      expect(isMaxTurnoverDisabled({ objective: homo, net: 100 })).toBe(false);
      expect(isMaxTurnoverDisabled({ objective: homo, net: 0 })).toBe(true);
    }
    for (const nonHomo of ["min_risk", "max_utility", "max_return", "benchmark_tracking"]) {
      expect(isFieldVisible("max_turnover", { objective: nonHomo })).toBe(true);
      expect(isMaxTurnoverDisabled({ objective: nonHomo, net: 0 })).toBe(false);
    }

    // cost_aware ONLY for the 4 eligible targets
    for (const eligible of ["max_ratio", "max_utility", "max_return", "max_diversification"]) {
      expect(isFieldVisible("cost_aware", { objective: eligible })).toBe(true);
    }
    expect(isFieldVisible("cost_aware", { objective: "min_risk" })).toBe(false);
    expect(isFieldVisible("cost_aware", { objective: "risk_parity" })).toBe(false);

    // distance / linkage ONLY for hierarchical methods
    for (const tree of ["hrp", "herc", "nco", "schur"]) {
      expect(isFieldVisible("distance", { objective: tree })).toBe(true);
      expect(isFieldVisible("linkage", { objective: tree })).toBe(true);
    }
    expect(isFieldVisible("distance", { objective: "min_risk" })).toBe(false);

    // All deleted legacy fields are unconditionally hidden
    for (const legacy of DELETED_ALLOCATION_FIELDS) {
      expect(isFieldVisible(legacy, { objective: "min_risk" })).toBe(false);
    }
  });

  it("sanitizes payloads cleanly (strips proxy, group_limits.count, deleted fields, and disabled max_turnover)", () => {
    const clean = sanitizeAllocationParams({
      objective: "max_ratio",
      net: 0,
      max_turnover: "20",
      cardinality: 5,
      cost_multiple: 2,
      linear: "SPY <= 0.5",
      group_limits: [{ group: "Stocks", min: "10", max: "60", count: "3" }],
      pool: [{ ticker: "SPY", group: "Stocks", proxy: "VFINX", currency: "USD" }],
    });
    expect(clean.cardinality).toBeUndefined();
    expect(clean.cost_multiple).toBeUndefined();
    expect(clean.linear).toBeUndefined();
    expect(clean.max_turnover).toBeUndefined();
    expect(clean.group_limits).toEqual([{ group: "Stocks", min: "10", max: "60" }]);
    expect(clean.pool).toEqual([{ ticker: "SPY", group: "Stocks", currency: "USD", from: "" }]);
  });

  it("manages mixed Market symbol + immutable strategy snapshot versionId pools with per-group fees", () => {
    const basePool = buildPoolRows(
      {
        symbols: [
          { instrument: { instrumentId: "US:SPY", symbol: "SPY", displaySymbol: "SPY", venueId: "US", assetClass: "fund", currency: "USD" } as never },
        ],
      },
      [],
    );
    expect(basePool).toHaveLength(1);
    expect(basePool[0]).toMatchObject({ ticker: "SPY", group: "Funds", currency: "USD" });

    const mixed = withStrategySnapshot(basePool, {
      itemId: "item_1",
      name: "Momentum BTC",
      versionId: "ver_2",
      version: 2,
      currency: "USD",
      calendarId: "24_7",
      netOfCost: true,
      publishedAt: 1700000000000,
    });
    expect(mixed).toHaveLength(2);
    expect(mixed[1]).toMatchObject({
      ticker: "Momentum BTC",
      group: "Strategies",
      kind: "strategy_returns",
      versionId: "ver_2",
      calendarId: "24_7",
      netOfCost: true,
    });
    // Deduplicates by versionId
    expect(withStrategySnapshot(mixed, {
      itemId: "item_1",
      name: "Momentum BTC",
      versionId: "ver_2",
      version: 2,
      currency: "USD",
      calendarId: "24_7",
      netOfCost: true,
      publishedAt: 1700000000000,
    })).toHaveLength(2);

    // Per-group fees: Strategies defaults to 0 bps, Funds defaults to 5 bps
    const costs = normalizeGroupCosts(mixed, []);
    expect(costs).toEqual([
      { group: "Funds", bps: 5 },
      { group: "Strategies", bps: 0 },
    ]);
    expect(defaultGroupBps("Strategies")).toBe(0);
    expect(defaultGroupBps("Crypto")).toBe(10);
  });

  it("excludes @costMultiple from 2D sweep axes and formats axis labels", () => {
    expect((DEFAULT_SWEEP_AXIS_NAMES as readonly string[])).not.toContain("@costMultiple");
    expect((DEFAULT_SWEEP_AXIS_NAMES as readonly string[])).not.toContain("cost_multiple");
    const opts = buildSweepAxisOptions(["Stocks", "Strategies"]);
    expect(opts).toContain("lookback");
    expect(opts).toContain("group_max:Stocks");
    expect(opts).toContain("group_max:Strategies");
    expect(opts).not.toContain("@costMultiple");
    expect(axisLabel("group_max:Stocks")).toBe("Stocks max");
  });

  it("computes key numbers, advanced summary, diffs, benchmark validation, and figures", () => {
    const kpis = allocationKeyNumbers(
      { cagr: 0.085, vol: 0.11, sharpe: 0.77, maxDrawdown: -0.145, turnover: 0.42, vsBenchmark: 0.012, vsEqualWeight: 0.008, benchmarkLabel: "SPY 60%, IEF 40%" },
      null,
    );
    expect(kpis.map(k => [k.label, String(k.value)])).toEqual([
      ["CAGR", "+8.50%"],
      ["Volatility", "11.00%"],
      ["Sharpe", "0.77"],
      ["Max drawdown", "\u221214.5%"],
      ["vs SPY 60%, IEF 40%", "+1.20 pt"],
      ["vs equal weight", "+0.80 pt"],
      ["Turnover", "42%"],
    ]);

    expect(advancedSummary({ objective: "max_utility", risk_aversion: 2.5, covariance: "ew", ew_half_life: 30 })).toContain("λ=2.5");
    expect(advancedSummary({ objective: "max_utility", risk_aversion: 2.5, covariance: "ew", ew_half_life: 30 })).toContain("hl=30d");

    expect([...differsFrom({ lookback: 126, covariance: "ledoit_wolf" }, { lookback: 252, covariance: "ledoit_wolf" })]).toEqual(["lookback"]);
    expect(benchmarkSyntaxError("")).toBeNull();
    expect(benchmarkSyntaxError("SPY 60%, IEF 40%")).toBeNull();
    expect(benchmarkSyntaxError("SPY 60%, IEF 30%")).toContain("90%");
    expect(listValues("126, 252, 504")).toEqual([126, 252, 504]);
    expect(shownDay("2024-11-06")).toBe("Nov 6, 2024");
    expect(groupDisplay("Strategies")).toBe("Strategies");
    expect(lookaheadBadgeText({ status: "clean" })).toBe("Code lookahead: clean");

    const row = normalizeAllocationRunRow({
      runId: "r_sweep",
      number: 3,
      runKind: "sweep",
      state: "completed",
      numbers: { cells: 9, completed: 9, bestSharpe: 1.25, bestCagr: 0.11 },
    });
    expect(row.runKind).toBe("sweep");
    expect(row.metrics?.bestSharpe).toBe(1.25);

    const eqFig = buildPortfolioEquityFigure([
      { date: "2024-01-02", net: 0.0, gross: 0.0, cost: 0.0005, equity: 0.9995 },
      { date: "2024-01-03", net: 0.01, gross: 0.01, cost: 0.0, equity: 1.0095 },
    ]);
    expect(eqFig?.data.length).toBe(2);

    const wFig = buildWeightEvolutionFigure(
      { "2024-01-02": { SPY: 0.6, IEF: 0.4 }, "2024-02-01": { SPY: 0.55, IEF: 0.45 } },
      [{ ticker: "SPY", group: "Stocks" }, { ticker: "IEF", group: "Bonds" }],
      "group",
    );
    expect(wFig?.data.length).toBe(2);
  });

  it("clears forbidden keys with explicit nulls on objective switch and normalizes backend seams", async () => {
    const prev = {
      objective: "min_risk",
      risk_measure: "cvar",
      confidence: 0.95,
      max_turnover: 25,
      min_return: 5,
      cost_aware: true,
    };
    const hrpPatch = buildAllocationParamsPatch({ ...prev, objective: "hrp" }, prev);
    expect(hrpPatch.objective).toBe("hrp");
    expect(hrpPatch.max_turnover).toBeNull();
    expect(hrpPatch.min_return).toBeNull();
    expect(hrpPatch.cost_aware).toBeNull();

    const btPatch = buildAllocationParamsPatch({ ...prev, objective: "benchmark_tracking" }, prev);
    expect(btPatch.confidence).toBeNull();

    expect(isAllocationLookaheadLeak({ status: "leak_detected" })).toBe(true);
    expect(lookaheadBadgeText({ status: "leak_detected" })).toBe("Code lookahead: mismatch detected");

    const ctx = {
      actions: {
        call: vi.fn(async () => ({
          items: [
            {
              itemId: "si_strat",
              name: "Trend Daily",
              latestVersion: 4,
              latestVersionId: "sv_strat_4",
              currency: "EUR",
              calendarId: "XETR",
              netOfCost: false,
              updatedAt: 1700000000000,
            },
          ],
        })),
      },
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          status: 200,
          headers: new Headers({ "content-type": "application/json" }),
          json: async () => ({
            cases: [
              { costMultiple: 0, cagr: 0.12, sharpe: 1.4, maxDrawdown: -0.08 },
              { costMultiple: 2, cagr: 0.09, sharpe: 1.1, maxDrawdown: -0.10 },
            ],
          }),
        })),
      },
    } as unknown as ModuleContext;
    const api = allocationApi(ctx);
    const snaps = await api.listStrategySnapshots();
    expect(snaps).toEqual([
      {
        itemId: "si_strat",
        name: "Trend Daily",
        versionId: "sv_strat_4",
        version: 4,
        currency: "EUR",
        calendarId: "XETR",
        netOfCost: false,
        publishedAt: 1700000000000,
      },
    ]);

    const cases = await api.costSensitivity("run_1", [0, 2]);
    expect(cases.map(c => ({ multiple: c.multiple, label: c.label }))).toEqual([
      { multiple: 0, label: "0×" },
      { multiple: 2, label: "2×" },
    ]);
  });

  it("differsFrom reports 0 changes right after run #1 completes with backend-derived keys and defaults (D11)", () => {
    const draft = {
      objective: "risk_parity",
      covariance: "ledoit_wolf",
      pool: [
        { ticker: "SPY", name: "SPDR S&P 500", instrumentId: "vi2_spy", group: "Funds", currency: "USD", from: "" },
        { ticker: "IEF", name: "iShares 7-10Y", instrumentId: "vi2_ief", group: "Bonds", currency: "USD", from: "" },
      ],
      costs: [
        { group: "Funds", bps: 5 },
        { group: "Bonds", bps: 5 },
      ],
    };
    const runParams = {
      objective: "risk_parity",
      covariance: "ledoit_wolf",
      risk_measure: "variance",
      frequency: "monthly",
      lookback: 252,
      currency: "USD",
      align: "auto",
      risk_free: "zero",
      risk_free_pct: 4,
      benchmark: "",
      benchmarkColumns: { SPY: 60, IEF: 40 },
      benchmarkLabel: "SPY 60%, IEF 40%",
      fxColumns: {},
      pool: [
        { ticker: "SPY", group: "Funds", from: "" },
        { ticker: "IEF", group: "Bonds", from: "" },
      ],
      costs: [
        { group: "Bonds", bps: 5 },
        { group: "Funds", bps: 5 },
      ],
    };
    expect(differsFrom(draft, runParams).size).toBe(0);
    // Real user edits are still detected
    expect(differsFrom({ ...draft, lookback: 126 }, runParams, DEFAULT_CAPABILITIES)).toEqual(new Set(["lookback"]));
    expect(differsFrom({ ...draft, costs: [{ group: "Funds", bps: 10 }, { group: "Bonds", bps: 5 }] }, runParams, DEFAULT_CAPABILITIES)).toEqual(new Set(["costs"]));
    // Stale hidden fields deleted by patch (e.g., ew_half_life under ledoit_wolf or risk_free_pct under zero) produce zero false diffs
    expect(differsFrom({ ...draft, ew_half_life: 60, risk_free: "zero", risk_free_pct: 4.5 }, runParams, DEFAULT_CAPABILITIES).size).toBe(0);
  });

  it("validates all 9 numeric Allocation fields and rejects non-numeric risk budget input", () => {
    const base = { objective: "min_risk" };
    expect(allocationFieldErrors(base, DEFAULT_CAPABILITIES, ["Stocks", "Bonds"]).first).toBeNull();

    // Non-numeric / short-prohibited min_weight & max_weight & inverted bounds
    expect(allocationFieldErrors({ objective: "risk_parity", min_weight: "-5" }, DEFAULT_CAPABILITIES, ["Stocks"]).min_weight).toContain("0%");
    expect(allocationFieldErrors({ ...base, min_weight: "abc" }, DEFAULT_CAPABILITIES, ["Stocks"]).min_weight).toBeTruthy();
    expect(allocationFieldErrors({ ...base, max_weight: "abc" }, DEFAULT_CAPABILITIES, ["Stocks"]).max_weight).toBeTruthy();
    expect(allocationFieldErrors({ ...base, min_weight: "60", max_weight: "40" }, DEFAULT_CAPABILITIES, ["Stocks"]).max_weight).toContain("60%");

    // min_return, max_turnover, max_tracking, risk_cap
    expect(allocationFieldErrors({ ...base, min_return: "abc" }, DEFAULT_CAPABILITIES, ["Stocks"]).min_return).toBeTruthy();
    expect(allocationFieldErrors({ ...base, max_turnover: "-1" }, DEFAULT_CAPABILITIES, ["Stocks"]).max_turnover).toBeTruthy();
    expect(allocationFieldErrors({ ...base, max_tracking: "0" }, DEFAULT_CAPABILITIES, ["Stocks"]).max_tracking).toBeTruthy();
    expect(allocationFieldErrors({ ...base, risk_cap_measure: "volatility", risk_cap: "0" }, DEFAULT_CAPABILITIES, ["Stocks"]).risk_cap).toBeTruthy();

    // group_limits & risk_budget non-numeric ("abc")
    expect(allocationFieldErrors({
      ...base,
      group_limits: [{ group: "Stocks", min: "70", max: "40" }],
    }, DEFAULT_CAPABILITIES, ["Stocks"]).group_limits.Stocks?.max).toContain("70%");

    const badBudget = allocationFieldErrors({
      objective: "risk_budget",
      budget: [{ group: "Stocks", share: "abc" }, { group: "Bonds", share: "50" }],
    }, DEFAULT_CAPABILITIES, ["Stocks", "Bonds"]);
    expect(badBudget.budget.Stocks).toBeTruthy();
    expect(badBudget.budgetTotal).toBeTruthy();
    expect(badBudget.first).toBeTruthy();
  });

  it("supports daily frequency, cash holding display, workspace strategies (strategyObjectId), and translated settings snapshot", async () => {
    expect(FREQUENCY_LABELS.daily).toBe("Daily");

    // Cash holding normalized and rendered in weight evolution when under-invested
    const runRow = normalizeAllocationRunRow({
      runId: "r_cash",
      number: 2,
      runKind: "single",
      state: "completed",
      numbers: { cagr: 0.06, vol: 0.08, sharpe: 0.75, maxDrawdown: -0.05, turnover: 0.2, cashWeight: 0.3, cashRateBasis: "irx" },
    });
    expect(runRow.metrics?.cashWeight).toBeCloseTo(0.3);
    expect(runRow.metrics?.cashRateBasis).toBe("irx");
    const cashFig = buildWeightEvolutionFigure(
      { "2025-01-02": { SPY: 0.7 } },
      [{ ticker: "SPY", group: "Funds" }],
      "group",
    );
    expect(cashFig?.data.map((tr: any) => tr.name)).toEqual(["Funds", "Uninvested cash"]);
    expect((cashFig?.data[1] as { y: number[] }).y[0]).toBeCloseTo(30);

    // Workspace strategy references preserved in buildPoolRows, withWorkspaceStrategy, sanitizeAllocationParams, differsFrom, assetLabel
    const wsRows = withWorkspaceStrategy([], {
      objectId: "strat_1",
      name: "Momentum Alpha",
      runId: "run_9",
      runNumber: 9,
      runState: "completed",
      currency: "USD",
    });
    expect(wsRows).toHaveLength(1);
    expect(wsRows[0]).toMatchObject({ kind: "workspace_strategy", strategyObjectId: "strat_1", group: "Strategies", resolvedRunId: "run_9" });
    expect(withWorkspaceStrategy(wsRows, { objectId: "strat_1", name: "Momentum Alpha", runId: "run_9", runNumber: 9, runState: "completed" })).toHaveLength(1);
    expect(buildPoolRows({}, wsRows)[0]).toMatchObject({ kind: "workspace_strategy", strategyObjectId: "strat_1" });
    expect(assetLabel(wsRows, "strat_1")).toBe("Momentum Alpha");
    expect(sanitizeAllocationParams({ pool: wsRows }).pool).toEqual([
      { ticker: "Momentum Alpha", name: "Momentum Alpha", group: "Strategies", currency: "USD", from: "", kind: "workspace_strategy", strategyObjectId: "strat_1", resolvedRunId: "run_9" },
    ]);
    expect(differsFrom({ pool: wsRows }, { pool: wsRows }).size).toBe(0);

    const ctx = {
      actions: {
        call: vi.fn(async () => ({
          items: [
            { objectId: "strat_1", name: "Momentum Alpha", representativeRun: { runId: "run_9", number: 9, state: "completed" } },
          ],
          nextCursor: null,
        })),
      },
    } as unknown as ModuleContext;
    const wsList = await allocationApi(ctx).listWorkspaceStrategies();
    expect(wsList).toEqual([
      { objectId: "strat_1", name: "Momentum Alpha", runId: "run_9", runNumber: 9, runState: "completed", currency: undefined },
    ]);

    // Settings snapshot translates all keys cleanly (zero raw snake_case or derived camelCase identifiers)
    const flat = flattenAllocationSettings({
      objective: "min_risk",
      frequency: "daily",
      covariance: "ledoit_wolf",
      risk_free: "tbill",
      annualization: 252,
      covAnnual: 52,
      covFreq: "weekly",
      crossTimezone: true,
      fxColumns: { "HK:0700": { column: "FX:HKD_USD", invert: false } },
      benchmarkColumns: ["SPY"],
    });
    const flatKeys = flat.map(([k]) => k);
    expect(flatKeys).not.toContain("annualization");
    expect(flatKeys).not.toContain("covAnnual");
    expect(flatKeys).not.toContain("fxColumns");
    expect(flatKeys).not.toContain("benchmarkColumns");
    expect(flat).toEqual([
      ["Objective", "Minimum risk"],
      ["Frequency", "Daily"],
      ["Covariance", "Ledoit-Wolf"],
      ["Risk-free", "T-bill (^IRX)"],
      ["Return annualization", "252"],
      ["Covariance annualization", "52"],
      ["Covariance frequency", "Weekly (W-FRI)"],
      ["Cross-timezone pool", "On"],
    ]);

    // Cash rate labels handle tbill, irx, fixed, and zero cleanly
    expect(cashRateLabel("tbill")).toBe("T-bill (^IRX)");
    expect(cashRateLabel("irx")).toBe("T-bill (^IRX)");
    expect(cashRateLabel("fixed")).toBe("Fixed rate");
    expect(cashRateLabel("zero")).toBe("0% cash rate");

    // #19: Target total allocation / net exposure (0-100%) is exposed & preserved for non-net methods (HRP, equal_weight, risk_parity)
    for (const nonNet of ["hrp", "herc", "nco", "schur", "equal_weight", "inverse_volatility", "risk_parity", "risk_budget", "benchmark_tracking"]) {
      expect(isFieldVisible("net", { objective: nonNet })).toBe(true);
    }
    expect(sanitizeAllocationParams({ objective: "hrp", net: 70 }).net).toBe(70);
    expect(buildAllocationParamsPatch({ objective: "hrp", net: 70 }, { objective: "min_risk", net: 70 }).net).toBe(70);
    expect(allocationFieldErrors({ objective: "hrp", net: 120 }, DEFAULT_CAPABILITIES, ["Stocks"]).net).toContain("0%");
    expect(allocationFieldErrors({ objective: "hrp", net: 70 }, DEFAULT_CAPABILITIES, ["Stocks"]).net).toBeUndefined();
    expect(advancedSummary({ objective: "hrp", net: 70 })).toContain("net 70%");
  });
});
