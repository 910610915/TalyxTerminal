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
  shouldAutoExpandSignalRuns,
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

describe("Signal Research 4-mode logic & projections", () => {
  it("exposes all 4 modes with canonical labels", () => {
    expect(SIGNAL_MODES).toEqual(["formula", "multi_factor", "tabular_ml", "code"]);
    expect(SIGNAL_MODES.map(signalModeLabel)).toEqual(["Formula", "Multi-factor", "Tabular ML", "Code"]);
  });

  it("enforces Runs dock auto-expand rule (collapsed at <=1 run, expanded at >=2)", () => {
    expect(shouldAutoExpandSignalRuns(0, null)).toBe(false);
    expect(shouldAutoExpandSignalRuns(1, null)).toBe(false);
    expect(shouldAutoExpandSignalRuns(2, null)).toBe(true);
    expect(shouldAutoExpandSignalRuns(5, null)).toBe(true);
    // Respects explicit user collapse/expand toggle
    expect(shouldAutoExpandSignalRuns(4, false)).toBe(false);
    expect(shouldAutoExpandSignalRuns(1, true)).toBe(true);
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
});
