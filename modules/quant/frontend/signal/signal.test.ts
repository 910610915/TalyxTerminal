import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import {
  buildIcDecayFigure,
  eventFigure,
  portfolioBasis,
  buildIcFigure,
  buildQuantileFigure,
  buildTurnoverFigure,
  defaultSignalTab,
  isLookaheadLeak,
  lookaheadPlainText,
  normalizeSignalRunRow,
  normalizeSignalRunSummary,
  SIGNAL_MODES,
  signalApi,
  signalDiffEntries,
  signalModeLabel,
  signalResultTabs,
  type SignalIcTab,
  type SignalResultsBundle,
  type SignalReturnsTab,
  type SignalSections,
} from "./api";
import { signalKeyNumbers } from "./SignalWork";
import { TABULAR_ML_HYPERPARAMS } from "./SignalSetup";
import { flattenSignalSettings } from "./SignalResults";

describe("Signal Research 4-mode logic & projections", () => {
  it("exposes all 4 modes with canonical labels", () => {
    expect(SIGNAL_MODES).toEqual(["formula", "multi_factor", "tabular_ml", "code"]);
    expect(SIGNAL_MODES.map(signalModeLabel)).toEqual(["Formula", "Multi-factor", "Tabular ML", "Code"]);
  });

  it("parses backend timeframe CapabilityOption entries from readOptions", async () => {
    const call = vi.fn(async () => ({
      mode: "formula",
      effective: { run: {}, params: {} },
      modes: SIGNAL_MODES,
      operators: ["CSRank"],
      operatorSpecs: [],
      fields: ["$close"],
      alpha158Count: 157,
      returnClocks: ["close_to_close"],
      algorithms: ["ridge"],
      minNames: 3,
      parameters: [],
      codeErrors: [],
      timeframes: [
        { id: "1h", enabled: false, disabled: true, reason: "Index members use daily bars." },
        { id: "1d", enabled: true, disabled: false, reason: null },
      ],
    }));
    const opts = await signalApi({ actions: { call } } as unknown as ModuleContext).readOptions("sig_1");
    expect(opts.timeframes).toEqual([
      { id: "1h", enabled: false, disabled: true, reason: "Index members use daily bars." },
      { id: "1d", enabled: true, disabled: false, reason: null },
    ]);
  });

  it("returns 6 common tabs by default and 7th conditional windows tab for multi-factor / ML runs", () => {
    const baseTabs = signalResultTabs({
      returns: {} as SignalReturnsTab,
      ic: {} as SignalIcTab,
    });
    expect(baseTabs.map(tab => tab.value)).toEqual([
      "returns",
      "ic",
      "turnover",
      "industrySize",
      "styles",
      "overlay",
    ]);

    const mlSections: SignalSections = {
      windows: {
        windows: [
          {
            window: 1,
            trainStart: "2020-01-02",
            trainEnd: "2020-06-30",
            valStart: "2020-07-08",
            valEnd: "2020-08-18",
            testStart: "2020-08-26",
            testEnd: "2020-10-08",
            trainSamples: 2400,
            rankIc: 0.042,
            baselineRankIc: 0.021,
          },
        ],
      },
    };
    expect(signalResultTabs(mlSections).map(tab => tab.value)).toEqual([
      "returns",
      "ic",
      "turnover",
      "industrySize",
      "styles",
      "overlay",
      "windows",
    ]);

    const mfSections: SignalSections = {
      windows: {
        factorWeights: {
          names: ["Mom20", "Rev5"],
          latest: { Mom20: 0.6, Rev5: 0.4 },
          mean: { Mom20: 0.55, Rev5: 0.45 },
          lagBars: 6,
        },
      },
    };
    expect(signalResultTabs(mfSections)).toHaveLength(7);
  });

  it("formats neutral unified KPI strip with compare deltas and plain-text lookahead status", () => {
    const items = signalKeyNumbers(
      { rankIc: 0.0312, icir: 1.45, longShortNet: 0.124, turnover: 1.85 },
      { rankIc: 0.0212, icir: 1.15, longShortNet: 0.094, turnover: 2.05 },
      3,
    );
    expect(items.map(i => [i.label, String(i.value)])).toEqual([
      ["Rank IC", "+0.0312"],
      ["ICIR", "1.45"],
      ["Long-short net", "+12.40%"],
      ["Turnover", "185%"],
    ]);
    expect(items[0].tone).toBe("up");
    expect(items[0].delta).toBeDefined();

    expect(lookaheadPlainText(null)).toBe("");
    expect(lookaheadPlainText({ status: "clean" })).toBe("Code lookahead: clean");
    expect(lookaheadPlainText({ status: "mismatch" })).toBe("Code lookahead: mismatch detected");
  });

  it("normalizes backend run rows and builds solid-surface Plot figures", () => {
    const row = normalizeSignalRunRow({
      runId: "run_1",
      number: 2,
      runKind: "single",
      state: "completed",
      createdAt: 1700000000000,
      numbers: { rankIc: 0.04, icir: 1.8, longShortNet: 0.15, turnover: 1.2 },
      settings: { mode: "formula", formula: "CSRank($close / Ref($close, 20) - 1)" },
      starred: true,
      note: "Momentum baseline",
    });
    expect(row.id).toBe("run_1");
    expect(row.mode).toBe("formula");
    expect(row.metrics?.rankIc).toBe(0.04);
    expect(row.starred).toBe(true);

    const retFig = buildQuantileFigure({
      dates: ["2024-01-02", "2024-01-03"],
      groups: { G1: [1.0, 0.99], G5: [1.0, 1.02] },
      longShortGross: [1.0, 1.03],
      longShortNet: [1.0, 1.025],
      annual: [],
      longShortGrossAnnualized: 0.18,
      longShortNetAnnualized: 0.14,
      sharpe: 1.5,
      maxDrawdown: -0.06,
    });
    expect(retFig?.data.length).toBe(4);
    const basis = {dates: ["2024-01-02"], groups: {G1: [null]}, longShortNet: [null], longShortGross: [null],
      annual: [], longShortNetAnnualized: null, longShortGrossAnnualized: null, sharpe: null, maxDrawdown: null};
    expect(buildQuantileFigure(basis)).toBeNull();
    expect(portfolioBasis(basis)).toContain("100%");
    expect(portfolioBasis({...basis, longShortExposure: 1})).toContain("50%");
    const events = eventFigure({
      eventPath: [{offset: -5, G1: null}, {offset: 0, G1: 0}, {offset: 20, G1: 0.03}],
      forward: [{group: "G1", mean: 0.005, observations: 2}], spread: null, pairedSpreads: 0,
    });
    expect(events.data[0]).toMatchObject({x: [-5, 0, 20], y: [null, 0, 0.03], meta: {role: "group", index: 0}});


    const icTab: SignalIcTab = {
      dates: ["2024-01-02", "2024-01-03"],
      dailyIc: [0.02, 0.05],
      cumulativeIc: [0.02, 0.07],
      monthly: [],
      decay: [{ holding: 1, rankIc: 0.04, validIcDays: 20 }, { holding: 5, rankIc: 0.03, validIcDays: 20 }],
      minNames: 3,
      rankIc: 0.035,
      icir: 1.2,
      neweyWestT: 2.1,
      icPositiveRate: 0.65,
      predictedDays: 20,
      labelledDays: 20,
      validIcDays: 19,
      constantPredictionDays: 1,
      constantDayNotice: "1 day(s) had constant predictions",
    };
    expect(buildIcFigure(icTab, "cumulative")?.data.length).toBe(1);
    expect(buildIcDecayFigure(icTab)?.data.length).toBe(1);
    expect(buildTurnoverFigure({
      dates: ["2024-01-02", "2024-01-03"],
      dailyTurnover: [0.12, 0.14],
      meanDailyTurnover: 0.13,
      annualizedTurnover: 32.7,
      breakEvenBps: 18,
      costBps: 5,
      borrowPct: 0,
    })?.data.length).toBe(1);
  });

  it("handles backend leak_detected status and flat read_library list/version payloads", async () => {
    expect(isLookaheadLeak({ status: "leak_detected" })).toBe(true);
    expect(isLookaheadLeak({ status: "mismatch" })).toBe(true);
    expect(isLookaheadLeak({ status: "clean" })).toBe(false);
    expect(lookaheadPlainText({ status: "leak_detected" })).toBe("Code lookahead: mismatch detected");

    const call = vi.fn(async (action: string, args: Record<string, unknown>) => {
      if (action === "quant.read_library" && !args.itemId) {
        return {
          items: [
            {
              itemId: "si_mom",
              name: "Momentum 20d",
              latestVersion: 3,
              latestVersionId: "sv_mom_3",
              rowCount: 1200,
              updatedAt: 1700000000000,
            },
          ],
        };
      }
      if (action === "quant.read_library" && args.itemId === "si_mom") {
        return {
          versions: [
            { versionId: "sv_mom_3", version: 3, createdAt: 1700000000000, rowCount: 1200 },
            { versionId: "sv_mom_2", version: 2, createdAt: 1690000000000, rowCount: 1000 },
          ],
        };
      }
      return {};
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;
    const api = signalApi(ctx);
    const items = await api.listSignalLibrary();
    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({
      itemId: "si_mom",
      latestVersionId: "sv_mom_3",
      latestVersion: 3,
    });
    expect(items[0].versions[0]).toEqual({
      versionId: "sv_mom_3",
      version: 3,
      publishedAt: 1700000000000,
      rowCount: 1200,
    });

    const vers = await api.readLibraryItemVersions("si_mom");
    expect(vers[0]).toEqual({
      versionId: "sv_mom_3",
      version: 3,
      publishedAt: 1700000000000,
      rowCount: 1200,
    });
  });

  it("defaults Results chapter to IC when returns are absent and computes persisted signal diffs without draft.dirty", () => {
    const icOnlyBundle = {
      runId: "r_ic",
      sections: {
        ic: { dates: ["2024-01-02"], dailyIc: [0.05], cumulativeIc: [0.05], monthly: [], decay: [], minNames: 3, rankIc: 0.05, icir: 1.0, neweyWestT: null, icPositiveRate: 1, predictedDays: 1, labelledDays: 1, validIcDays: 1, constantPredictionDays: 0, constantDayNotice: null },
      },
      metrics: { rankIc: 0.05, icir: 1.0, longShortNet: null, turnover: null },
      warnings: [],
      lookaheadBadge: null,
      work: null,
    } as SignalResultsBundle;
    expect(defaultSignalTab(icOnlyBundle)).toBe("ic");

    const finished = normalizeSignalRunSummary({
      runId: "r_sig",
      objectId: "o_sig",
      number: 1,
      state: "completed",
      settings: {
        mode: "code",
        data: { list: "l1", timeframe: "1d", start: "2023-01-01", end: "latest" },
        params: { window: 20 },
        run: { holding: 5, groups: 5, minNames: 3 },
        libraryInputs: { f1: "ver_1" },
      },
    });
    expect(finished.settings.data?.since).toBe("2023-01-01");
    expect(finished.settings.data?.until).toBe("latest");

    const noDiff = signalDiffEntries({
      mode: "code",
      data: { list: "l1", timeframe: "1d", since: "2023-01-01", until: "latest", adjustment: "split_dividend" },
      formula: "",
      params: { window: 20 },
      run: { holding: 5, groups: 5 },
      libraryInputs: { f1: "ver_1" },
      projectDigest: "aaa",
      codeDirty: false,
    }, finished, { projectDigest: "aaa", bindings: [["ver_1", "input:f1"]] });
    expect(noDiff).toEqual([]);

    const persistedDiff = signalDiffEntries({
      mode: "code",
      data: { list: "l1", timeframe: "1d", since: "2023-01-01", until: "latest" },
      formula: "",
      params: { window: 40 },
      run: { holding: 10, groups: 5 },
      libraryInputs: { f1: "ver_2" },
      projectDigest: "bbb",
      codeDirty: false,
    }, finished, { projectDigest: "aaa", bindings: [["ver_1", "input:f1"]] });
    expect(persistedDiff.map(d => d.label)).toEqual(["Rolling window", "Holding", "f1", "Code"]);
  });

  it("wires formula capability warnings, Tabular ML hyperparams, and translated settings snapshot", async () => {
    const call = vi.fn(async () => ({
      valid: true,
      errors: [],
      warnings: [{ code: "missing_field", severity: "warning", fields: ["$vwap"], symbols: ["US:AAPL"], count: 1, message: "$vwap unavailable on 1 symbol" }],
      operators: ["CSRank"],
      fields: ["$vwap"],
    }));
    const res = await signalApi({ actions: { call } } as unknown as ModuleContext).validateFormula("CSRank($vwap)", "obj_1");
    expect(res.valid).toBe(true);
    expect(res.warnings).toHaveLength(1);
    expect(res.warnings[0].message).toContain("$vwap");
    expect(call.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "quant.validate_object",
      { mode: "formula", formula: "CSRank($vwap)", objectId: "obj_1" },
    ]);

    // Clearing the last rawFinancials entry explicitly sends rawFinancials: [] (prevents stale saved alias race)
    await signalApi({ actions: { call } } as unknown as ModuleContext).validateFormula("CSRank($raw_fin.gone)", "obj_1", []);
    expect(call.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "quant.validate_object",
      { mode: "formula", formula: "CSRank($raw_fin.gone)", objectId: "obj_1", rawFinancials: [] },
    ]);
    await signalApi({ actions: { call } } as unknown as ModuleContext).validateFormula("CSRank($raw_fin.gone)", "obj_1", null);
    expect(call.mock.calls.at(-1)?.slice(0, 2)).toEqual([
      "quant.validate_object",
      { mode: "formula", formula: "CSRank($raw_fin.gone)", objectId: "obj_1", rawFinancials: [] },
    ]);

    expect(TABULAR_ML_HYPERPARAMS.lightgbm.map(h => h.key)).toContain("n_estimators");
    expect(TABULAR_ML_HYPERPARAMS.xgboost.map(h => h.key)).toContain("max_depth");
    expect(TABULAR_ML_HYPERPARAMS.catboost.map(h => h.key)).toContain("iterations");
    expect(TABULAR_ML_HYPERPARAMS.ridge.map(h => h.key)).toEqual(["alpha"]);
    expect(TABULAR_ML_HYPERPARAMS.lasso.map(h => h.key)).toEqual(["alpha"]);
    expect(TABULAR_ML_HYPERPARAMS.linear).toEqual([]);

    const rows = flattenSignalSettings({
      returnClock: "next_open_to_next_open",
      extremes: "mad3",
      holding: 5,
      delay: 1,
      costBps: 5,
      borrowPct: 0.3,
      filters: { halted: true, newListingDays: 60 },
      hyperparams: { learning_rate: 0.05 },
    });
    expect(rows).toEqual([
      ["Return clock", "Next open → Next open"],
      ["Extremes", "MAD × 3"],
      ["Holding", "5 bars"],
      ["Delay", "1 bars"],
      ["Trade cost", "5 bps"],
      ["Short borrow", "0.3%"],
      ["Exclude halted bars", "On"],
      ["Min listing age", "60d"],
      ["Learning rate", "0.05"],
    ]);

    // Checkpoint 2 regression: zero raw internal keys (data.adjustment, data.start, minNames, formula) in settings snapshot
    const fullSnap = flattenSignalSettings({
      mode: "formula",
      data: {
        adjustment: "split_dividend",
        since: "2024-01-01",
        start: "2024-01-01",
        until: "latest",
        end: "latest",
        timeframe: "1d",
        symbols: ["US:SPY", "US:QQQ"],
        candidates: { index: { instrument: { instrumentId: "idx_sp500", symbol: "^GSPC", displaySymbol: "S&P 500" } } },
        freezeId: "frz_123",
      },
      minNames: 3,
      params: { weighting: "rolling_ic", algorithm: "ridge", featureSet: "alpha158" },
    });
    const keys = fullSnap.map(([k]) => k);
    expect(keys).not.toContain("data.adjustment");
    expect(keys).not.toContain("data.start");
    expect(keys).not.toContain("data.since");
    expect(keys).not.toContain("data.end");
    expect(keys).not.toContain("data.until");
    expect(keys).not.toContain("data.symbols");
    expect(keys).not.toContain("data.timeframe");
    expect(keys).not.toContain("data.candidates.index.instrument.instrumentId");
    expect(keys).not.toContain("minNames");
    expect(keys).not.toContain("data.freezeId");
    expect(fullSnap).toContainEqual(["Mode", "Formula"]);
    expect(fullSnap).toContainEqual(["Prices", "Split & dividend"]);
    expect(fullSnap).toContainEqual(["From", "2024-01-01"]);
    expect(fullSnap).toContainEqual(["To", "Latest close"]);
    expect(fullSnap).toContainEqual(["Interval", "Daily"]);
    expect(fullSnap).toContainEqual(["Symbols", "SPY, QQQ"]);
    expect(fullSnap).toContainEqual(["Candidates", "S&P 500"]);
    expect(fullSnap).toContainEqual(["Min names", "3"]);
    expect(fullSnap).toContainEqual(["Weighting", "Rolling IC"]);
  });

  it("supports long-only portfolio mode KPIs, charts, cost breakdown fields, and v0.4.1 settings labels", () => {
    // 1. signalKeyNumbers switches to Top group net + excess when effectivePortfolioMode === 'long_only'
    const loItems = signalKeyNumbers(
      {
        rankIc: 0.041,
        icir: 1.6,
        longShortNet: 0.12,
        topGroupNet: 0.185,
        excessReturn: 0.072,
        turnover: 1.4,
        effectivePortfolioMode: "long_only",
        shortRestrictedMarket: true,
      },
      {
        rankIc: 0.031,
        icir: 1.2,
        longShortNet: 0.10,
        topGroupNet: 0.145,
        excessReturn: 0.052,
        turnover: 1.5,
        effectivePortfolioMode: "long_only",
      },
      2,
    );
    expect(loItems[2].label).toBe("Top group net");
    expect(String(loItems[2].value)).toBe("+18.50%");
    expect(loItems[2].unit).toContain("+7.20%");

    // 2. portfolioBasis & buildQuantileFigure render Top group net, Equal-weight benchmark, and Excess return in long_only mode
    const loTab: SignalReturnsTab = {
      dates: ["2024-01-02", "2024-01-03"],
      groups: { G1: [0.0, -0.01], G5: [0.0, 0.02] },
      longShortGross: [0.0, 0.03],
      longShortNet: [0.0, 0.025],
      topGroupNet: [0.0, 0.02],
      equalWeightCurve: [0.0, 0.005],
      excessCurve: [0.0, 0.015],
      annual: [],
      longShortGrossAnnualized: 0.18,
      longShortNetAnnualized: 0.14,
      topGroupNetAnnualized: 0.21,
      excessReturnAnnualized: 0.08,
      informationRatio: 1.35,
      effectivePortfolioMode: "long_only",
      shortRestrictedMarket: true,
      sharpe: 1.5,
      maxDrawdown: -0.06,
    };
    expect(portfolioBasis(loTab)).toContain("Long only");
    const loFig = buildQuantileFigure(loTab);
    const traceNames = (loFig?.data ?? []).map(t => String(t.name));
    expect(traceNames).toContain("Top group net");
    expect(traceNames).toContain("Equal-weight benchmark");
    expect(traceNames).toContain("Excess return");
    expect(traceNames).not.toContain("Long-short net");

    // 3. normalizeSignalRunRow preserves v0.4.1 metrics
    const row = normalizeSignalRunRow({
      runId: "r_lo",
      number: 5,
      state: "completed",
      numbers: {
        rankIc: 0.03,
        icir: 1.1,
        longShortNet: 0.1,
        topGroupNet: 0.15,
        excessReturn: 0.06,
        informationRatio: 1.25,
        fundingCost: -0.012,
        stampDutyCost: 0.004,
        effectivePortfolioMode: "long_only",
        shortRestrictedMarket: true,
      },
    });
    expect(row.metrics?.effectivePortfolioMode).toBe("long_only");
    expect(row.metrics?.shortRestrictedMarket).toBe(true);
    expect(row.metrics?.topGroupNet).toBe(0.15);
    expect(row.metrics?.excessReturn).toBe(0.06);
    expect(row.metrics?.informationRatio).toBe(1.25);
    expect(row.metrics?.fundingCost).toBe(-0.012);
    expect(row.metrics?.stampDutyCost).toBe(0.004);

    // 4. flattenSignalSettings translates all new v0.4.1 settings cleanly
    const rows = flattenSignalSettings({
      data: { derivedSeries: [{ provider: "glassnode", key: "mvrv" }] },
      run: {
        portfolioMode: "long_only",
        includeFunding: true,
        includeStampDuty: false,
        enforcePriceLimits: true,
        filters: { excludeSt: true },
      },
    });
    expect(rows).toContainEqual(["Derived series", "1 items"]);
    expect(rows).toContainEqual(["Portfolio mode", "Long only"]);
    expect(rows).toContainEqual(["Funding rate settlement", "On"]);
    expect(rows).toContainEqual(["Exchange stamp duty", "Off"]);
    expect(rows).toContainEqual(["Price limit locks", "On"]);
    expect(rows).toContainEqual(["Exclude ST / *ST stocks", "On"]);

    // 5. signalDiffEntries produces 0 false diffs on pre-v0.4.1 runs lacking new run/filter defaults and diffs derivedSeries
    const legacyRun = normalizeSignalRunSummary({
      runId: "r_legacy",
      objectId: "o_sig",
      number: 1,
      state: "completed",
      settings: {
        mode: "formula",
        formula: "CSRank($close)",
        data: { list: "l1", timeframe: "1d", start: "2023-01-01", end: "latest" },
        params: {},
        run: { holding: 5, groups: 5, filters: { halted: true, newListingDays: 60, illiquidPercentile: 0.1 } },
        libraryInputs: {},
      },
    });
    const baseDraft = {
      mode: "formula" as const,
      data: { list: "l1", timeframe: "1d" as const, since: "2023-01-01", until: "latest", adjustment: "split_dividend" as const },
      formula: "CSRank($close)",
      params: {},
      run: {
        holding: 5,
        groups: 5,
        portfolioMode: "auto",
        includeFunding: true,
        includeStampDuty: true,
        enforcePriceLimits: true,
        filters: { halted: true, excludeSt: true, newListingDays: 60, illiquidPercentile: 0.1 },
      },
      libraryInputs: {},
    };
    expect(signalDiffEntries(baseDraft, legacyRun)).toEqual([]);

    const editedDiffs = signalDiffEntries({
      ...baseDraft,
      data: { ...baseDraft.data, derivedSeries: [{ provider: "glassnode", key: "mvrv", scope: "global" }] },
      run: { ...baseDraft.run, portfolioMode: "long_only", includeFunding: false },
    }, legacyRun);
    expect(editedDiffs).toContainEqual({ label: "Derived series", before: "None", after: "glassnode.mvrv" });
    expect(editedDiffs).toContainEqual({ label: "Portfolio mode", before: "Auto", after: "Long only" });
    expect(editedDiffs).toContainEqual({ label: "Funding rate settlement", before: "On", after: "Off" });
  });
});
