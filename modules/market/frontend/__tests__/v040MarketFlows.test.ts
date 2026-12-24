import { describe, expect, it, vi } from "vitest";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import {
  allocateBatchCostCeilings,
  estimateConfirmBatches,
  extractCostExceededDetails,
  formatUsd,
  loadResumeEstimate,
  normalizeConfirmBatches,
  parseMaxCostUsd,
  resumeDownloadJob,
  runConfirmBatches,
  suggestedMaxCostInput,
  type BatchExecutionState,
} from "../FetchConfirmView";
import { checkedCoveringTf } from "../board/DataGetTab";
import { buildReplaceSourceRequest, buildReplaceSourceRequests } from "../board/DataLibraryTab";
import {
  canSwitchDatasetSource,
  controlDownloadJob,
  datasetEligibleSources,
  datasetKindLabel,
  effectiveSourceRole,
  eligibleSourcesForTarget,
  isHeavyTickQuotesCapability,
  parseDepthConflicts,
  recommendedShortDaysForCapability,
  sourceRoleLabel,
  type DownloadCapability,
  type LiveSourceRow,
} from "../board/dataPanelShared";
import { kindLabel } from "../panel/data";

function makeSource(overrides: {
  sourceId: string;
  name: string;
  enabled?: boolean;
  role?: "preferred" | "supplement" | "disabled";
  defaultRole?: "preferred" | "supplement";
  usageBilled?: boolean;
  coverage?: LiveSourceRow["coverage"];
}): LiveSourceRow {
  return {
    source: { sourceId: overrides.sourceId, name: overrides.name },
    state: "working",
    problem: null,
    keyConfigured: true,
    paid: Boolean(overrides.usageBilled),
    usageBilled: overrides.usageBilled,
    enabled: overrides.enabled ?? (overrides.role !== "disabled"),
    role: overrides.role,
    defaultRole: overrides.defaultRole,
    credentials: "none",
    localGateway: false,
    coverage: overrides.coverage ?? [],
    settings: { schema: [], values: {} },
    lastTest: null,
  };
}

describe("FetchConfirmView pure contract helpers", () => {
  it("formats USD estimates and suggests accurate maxCostUsd input including sub-cent amounts", () => {
    expect(formatUsd(1.5)).toBe("$1.50");
    expect(formatUsd(0.0025)).toBe("$0.0025");
    expect(suggestedMaxCostInput(2.35)).toBe("2.35");
    expect(suggestedMaxCostInput(0.0042)).toBe("0.0042");
    expect(suggestedMaxCostInput(null)).toBe("");
  });

  it("validates maxCostUsd ceiling input cleanly", () => {
    expect(parseMaxCostUsd("")).toEqual({ value: null, error: null });
    expect(parseMaxCostUsd("3.25")).toEqual({ value: 3.25, error: null });
    expect(parseMaxCostUsd("0")).toEqual({ value: 0, error: null });
    expect(parseMaxCostUsd("-1").error).not.toBeNull();
    expect(parseMaxCostUsd("abc").error).not.toBeNull();
  });

  it("extracts cost_exceeded live estimate details from both ContractError and plain error objects", () => {
    const plain = {
      code: "cost_exceeded",
      message: "Cost exceeded",
      details: { estimatedCostUsd: 4.8, maxCostUsd: 2.0, allowedMaxCostUsd: 2.2 },
    };
    expect(extractCostExceededDetails(plain)).toEqual({
      isCostExceeded: true,
      estimatedCostUsd: 4.8,
      allowedMaxCostUsd: 2.2,
    });
    const contractErr = new ContractError({
      code: "cost_exceeded",
      message: "Cost exceeded",
      details: { estimatedCostUsd: 6.15, allowedMaxCostUsd: 5.5 },
    });
    expect(extractCostExceededDetails(contractErr)).toEqual({
      isCostExceeded: true,
      estimatedCostUsd: 6.15,
      allowedMaxCostUsd: 5.5,
    });
    expect(extractCostExceededDetails({ code: "unavailable" }).isCostExceeded).toBe(false);
  });

  it("never conflates disk freeBytes with free-portion bytes in estimateConfirmBatches", async () => {
    const call = vi.fn(async (_action: string, input: Record<string, unknown>) => {
      if (input.billing === "paid") {
        return {
          estimatedBytes: 12_000_000,
          estimatedDownloadBytes: 18_000_000,
          freeBytes: 250_000_000_000, // 250 GB free disk space — NOT free download portion!
          estimatedCostUsd: 1.25,
          estimatedSeconds: 12,
          paidSources: ["databento"],
          items: 1,
          failures: [],
        };
      }
      return {
        estimatedBytes: 4_000_000,
        freeBytes: 250_000_000_000,
        estimatedSeconds: 3,
        items: 1,
        failures: [],
      };
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;

    // Paid-only batch: freeBytes must be 0 and hasFreeSplit must be false (not 250 GB!)
    const paidOnly = await estimateConfirmBatches(
      ctx,
      [{ symbols: ["US:AAPL"], data: [{ kind: "bars", timeframe: "1s" }] }],
      [],
      { paidSources: ["Databento"] },
    );
    expect(paidOnly.freeBytes).toBe(0);
    expect(paidOnly.hasFreeSplit).toBe(false);
    expect(paidOnly.estimatedBytes).toBe(12_000_000);
    expect(paidOnly.estimatedDownloadBytes).toBe(18_000_000);
    expect(paidOnly.estimatedCostUsd).toBe(1.25);
    expect(paidOnly.batchCosts).toEqual([1.25]);

    // Mixed paid + free split: freeBytes reflects ONLY freeRequests' estimatedBytes
    const mixed = await estimateConfirmBatches(
      ctx,
      [{ symbols: ["US:AAPL"], data: [{ kind: "bars", timeframe: "1s" }] }],
      [{ symbols: ["US:AAPL"], data: [{ kind: "bars", timeframe: "1d" }] }],
      {},
    );
    expect(mixed.hasFreeSplit).toBe(true);
    expect(mixed.freeBytes).toBe(4_000_000);
    expect(mixed.estimatedSeconds).toBe(15);
  });

  it("skips already-completed batches when retrying runConfirmBatches after cost_exceeded", async () => {
    const calls: Record<string, unknown>[] = [];
    let failSecondPaidOnce = true;
    const ctx = {
      actions: {
        call: vi.fn(async (action: string, input: Record<string, unknown>) => {
          if (action === "market.fetch") {
            calls.push(input);
            if (input.billing === "paid" && (input.symbols as string[])[0] === "US:MSFT" && failSecondPaidOnce) {
              failSecondPaidOnce = false;
              throw new ContractError({
                code: "cost_exceeded",
                message: "Cost exceeded",
                details: { estimatedCostUsd: 3.5, allowedMaxCostUsd: 2.2 },
              });
            }
            return { taskId: `t_${calls.length}` };
          }
          if (action === "platform.tasks.get") {
            return { state: "completed", result: { jobId: `j_${calls.length}`, rows: 100, bytes: 3200 } };
          }
          return {};
        }),
      },
    } as unknown as ModuleContext;

    const freeReqs = [{ symbols: ["US:SPY"], data: [{ kind: "bars", timeframe: "1d" }] }];
    const paidReqs = [
      { symbols: ["US:AAPL"], data: [{ kind: "bars", timeframe: "1s" }] },
      { symbols: ["US:MSFT"], data: [{ kind: "bars", timeframe: "1s" }] },
    ];
    const state: BatchExecutionState = { freeDone: 0, paidDone: 0, jobIds: [], rows: 0, bytes: 0 };
    const ac = new AbortController();

    await expect(
      runConfirmBatches(ctx, freeReqs, paidReqs, 2.0, ac.signal, state, () => undefined),
    ).rejects.toMatchObject({ code: "cost_exceeded" });
    expect(state.freeDone).toBe(1);
    expect(state.paidDone).toBe(1);

    // Retry with raised ceiling: must run ONLY the remaining 2nd paid batch, and deduct spent budget from batch 1!
    const done = await runConfirmBatches(ctx, freeReqs, paidReqs, 4.0, ac.signal, state, () => undefined);
    expect(done.jobIds).toHaveLength(3);
    expect(calls).toHaveLength(4); // 1 free + 1st paid + failed 2nd paid + retried 2nd paid
    expect(calls[1]!.maxCostUsd).toBe(1.0); // 2.0 split evenly across 2 unestimated batches
    expect((calls[3]!.symbols as string[])).toEqual(["US:MSFT"]);
    expect(calls[3]!.maxCostUsd).toBe(3.0); // 4.0 total - 1.0 spent on 1st paid batch = 3.0 remaining
    expect(Number(calls[1]!.maxCostUsd) + Number(calls[3]!.maxCostUsd)).toBeLessThanOrEqual(4.0);
  });

  it("splits total maxCostUsd proportionally across paid batches and never amplifies to N x maxCostUsd", async () => {
    // Pure budget allocation cases
    expect(allocateBatchCostCeilings(10, [1, 3])).toEqual([2.5, 7.5]);
    expect(allocateBatchCostCeilings(5, [1, null, null])).toEqual([1, 2, 2]);
    expect(allocateBatchCostCeilings(6, [null, null, null])).toEqual([2, 2, 2]);
    expect(allocateBatchCostCeilings(10, [2, 2], 4)).toEqual([3, 3]);
    expect(allocateBatchCostCeilings(null, [1, 3])).toEqual([null, null]);

    const seenCeilings: number[] = [];
    const ctx = {
      actions: {
        call: vi.fn(async (action: string, input: Record<string, unknown>) => {
          if (action === "market.fetch") {
            seenCeilings.push(Number(input.maxCostUsd));
            return { taskId: `t_${seenCeilings.length}` };
          }
          if (action === "platform.tasks.get") {
            return { state: "completed", result: { jobId: `j_${seenCeilings.length}`, rows: 50, bytes: 1000 } };
          }
          return {};
        }),
      },
    } as unknown as ModuleContext;

    const paidReqs = [
      { symbols: ["US:AAPL"], data: [{ kind: "bars", timeframe: "1s" }] },
      { symbols: ["US:MSFT"], data: [{ kind: "bars", timeframe: "1s" }] },
      { symbols: ["US:NVDA"], data: [{ kind: "bars", timeframe: "1s" }] },
    ];
    const state: BatchExecutionState = { freeDone: 0, paidDone: 0, spentBudgetUsd: 0, jobIds: [], rows: 0, bytes: 0 };
    await runConfirmBatches(
      ctx,
      [],
      paidReqs,
      10.0,
      new AbortController().signal,
      state,
      () => undefined,
      [1.0, 2.0, 1.0],
    );
    expect(seenCeilings).toEqual([2.5, 5, 2.5]);
    expect(seenCeilings.reduce((a, b) => a + b, 0)).toBeLessThanOrEqual(10.0);
  });

  it("inspects interrupted paid jobs via downloads(op='inspect_resume') without 100-item list truncation and resumes via resume_paid", async () => {
    const ops: Record<string, unknown>[] = [];
    const ctx = {
      actions: {
        call: vi.fn(async (action: string, input: Record<string, unknown>) => {
          expect(action).toBe("market.downloads");
          const op = input.operation as Record<string, unknown>;
          ops.push(op);
          if (op.op === "inspect_resume") {
            return {
              jobId: "job-old-250",
              state: "interrupted",
              billing: "paid",
              done: 12,
              total: 30,
              remainingSeries: 18,
              remainingBytes: 24_000_000,
              remainingDownloadBytes: 36_000_000,
              freeBytes: 500_000_000_000,
              estimatedSeconds: 45,
              estimatedCostUsd: 3.45,
              paidSources: ["Databento"],
              interruption: "network_drop",
              maxCostUsd: 5.0,
            };
          }
          if (op.op === "resume_paid") {
            return { state: "running" };
          }
          throw new Error(`Unexpected downloads op: ${String(op.op)}`);
        }),
      },
    } as unknown as ModuleContext;

    const loaded = await loadResumeEstimate(ctx, "job-old-250", {});
    expect(ops[0]).toEqual({ op: "inspect_resume", jobId: "job-old-250" });
    expect(loaded.summary).toEqual({
      done: 12,
      total: 30,
      bytes: 24_000_000,
      remainingSeries: 18,
      interruption: "network_drop",
    });
    expect(loaded.estimate.estimatedCostUsd).toBe(3.45);
    expect(loaded.estimate.estimatedBytes).toBe(24_000_000);
    expect(loaded.estimate.estimatedDownloadBytes).toBe(36_000_000);
    expect(loaded.estimate.freeBytes).toBe(0);
    expect(loaded.estimate.estimatedSeconds).toBe(45);
    expect(loaded.estimate.paidSources).toEqual(["Databento"]);
    expect(loaded.maxCostInput).toBe("3.45");

    const resumed = await resumeDownloadJob(ctx, "job-old-250", 4.0, () => undefined);
    expect(ops[1]).toEqual({ op: "resume_paid", jobId: "job-old-250", maxCostUsd: 4.0 });
    expect(resumed).toEqual({ jobIds: ["job-old-250"] });
  });

  it("routes interrupted paid jobs to market.fetch_confirm and resumes free jobs via downloads(op='resume')", async () => {
    const openConfirm = vi.fn();
    const call = vi.fn(async () => ({ state: "running" }));
    const ctx = { actions: { call } } as unknown as ModuleContext;

    const paidRan = await controlDownloadJob(
      ctx,
      "resume",
      "job-paid-1",
      { request: { targets: [], targetCount: 1, kinds: [], billing: "paid" } },
      "paid",
      openConfirm,
    );
    expect(paidRan).toBe(false);
    expect(openConfirm).toHaveBeenCalledWith({ jobId: "job-paid-1" });
    expect(call).not.toHaveBeenCalled();

    const freeRan = await controlDownloadJob(
      ctx,
      "resume",
      "job-free-1",
      { request: { targets: [], targetCount: 1, kinds: [], billing: "free" } },
      "free",
      openConfirm,
    );
    expect(freeRan).toBe(true);
    expect(call).toHaveBeenCalledWith("market.downloads", { operation: { op: "resume", jobId: "job-free-1" } }, undefined);
  });

  it("routes paid retry_failed through market.fetch_confirm (both proactive and 402 fallback) while running free retry_failed directly", async () => {
    const openConfirm = vi.fn();
    const fetchRoute = vi.fn(async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ state: "running" }),
    }));
    const ctx = {
      actions: { call: vi.fn() },
      routes: { fetch: fetchRoute },
    } as unknown as ModuleContext;

    const paidRetried = await controlDownloadJob(
      ctx,
      "retry_failed",
      "job-paid-fail",
      { request: { targets: [], targetCount: 1, kinds: [], billing: "paid" } },
      "paid",
      openConfirm,
    );
    expect(paidRetried).toBe(false);
    expect(openConfirm).toHaveBeenCalledWith({ jobId: "job-paid-fail" });
    expect(fetchRoute).not.toHaveBeenCalled();

    // Missing billing hint + backend 402 fallback still opens market.fetch_confirm cleanly
    const openConfirm402 = vi.fn();
    const ctx402 = {
      actions: { call: vi.fn() },
      routes: {
        fetch: vi.fn(async () => ({
          ok: false,
          status: 402,
          text: async () => JSON.stringify({ code: "payment_required", message: "Review cost" }),
        })),
      },
    } as unknown as ModuleContext;
    const fallbackRetried = await controlDownloadJob(
      ctx402,
      "retry_failed",
      "job-paid-402",
      undefined,
      undefined,
      openConfirm402,
    );
    expect(fallbackRetried).toBe(false);
    expect(openConfirm402).toHaveBeenCalledWith({ jobId: "job-paid-402" });

    // Free retry_failed runs directly through market.panel route
    const freeRetried = await controlDownloadJob(
      ctx,
      "retry_failed",
      "job-free-fail",
      { request: { targets: [], targetCount: 1, kinds: [], billing: "free" } },
      "free",
      openConfirm,
    );
    expect(freeRetried).toBe(true);
    expect(fetchRoute).toHaveBeenCalledTimes(1);
    const [routeName, init] = fetchRoute.mock.calls[0] as unknown as [string, RequestInit];
    expect(routeName).toBe("panel");
    expect(JSON.parse(String(init.body))).toMatchObject({ op: "retry_failed", jobId: "job-free-fail" });
  });

  it("normalizes single request (from remedy.props) and multi-batch requests (from DataGetTab)", () => {
    const single = normalizeConfirmBatches({ request: { symbols: ["AAPL"], billing: "paid" } });
    expect(single.paidRequests).toHaveLength(1);
    expect(single.freeRequests).toHaveLength(0);

    const mixed = normalizeConfirmBatches({
      requests: [{ symbols: ["AAPL"], data: [{ kind: "bars", timeframe: "1s" }] }],
      freeRequests: [{ symbols: ["AAPL"], data: [{ kind: "bars", timeframe: "1d" }] }],
    });
    expect(mixed.paidRequests).toHaveLength(1);
    expect(mixed.freeRequests).toHaveLength(1);
  });
});

describe("Market Data Sources 3-role & Library source switching", () => {
  it("resolves effective 3-role values and labels", () => {
    const pref = makeSource({ sourceId: "dukascopy", name: "Dukascopy", role: "preferred" });
    const supp = makeSource({ sourceId: "databento", name: "Databento", role: "supplement", usageBilled: true });
    const off = makeSource({ sourceId: "yfinance", name: "Yahoo", role: "disabled", enabled: false });

    expect(effectiveSourceRole(pref)).toBe("preferred");
    expect(effectiveSourceRole(supp)).toBe("supplement");
    expect(effectiveSourceRole(off)).toBe("disabled");
    expect(sourceRoleLabel("preferred")).toBe("Preferred");
    expect(sourceRoleLabel("supplement")).toBe("Supplement");
    expect(sourceRoleLabel("disabled")).toBe("Disabled");
  });

  it("consumes backend dataset.eligibleSources directly and resolves target overrides via declared coverage", () => {
    const eligible = datasetEligibleSources({
      kind: "ohlcv",
      importId: null,
      eligibleSources: [
        { sourceId: "yfinance", name: "Yahoo Finance", role: "preferred", paid: false, usageBilled: false },
        { sourceId: "alpaca", name: "Alpaca", role: "supplement", paid: false, usageBilled: false },
        { sourceId: "databento", name: "Databento", role: "disabled", paid: true, usageBilled: true },
      ],
    });
    expect(eligible.map(s => s.sourceId)).toEqual(["yfinance", "alpaca"]);
    expect(datasetEligibleSources({ kind: "derived_value", importId: null, eligibleSources: eligible })).toEqual([]);
    expect(datasetEligibleSources({ kind: "import:x", importId: "x", eligibleSources: eligible })).toEqual([]);

    const sources = [
      makeSource({
        sourceId: "yfinance",
        name: "Yahoo Finance",
        role: "preferred",
        coverage: [{ scope: { markets: ["US"] }, kind: "bars", periods: [{ timeframe: "1d", depth: "2000-01-01" }], live: "delayed" }],
      }),
      makeSource({
        sourceId: "alpaca",
        name: "Alpaca",
        role: "supplement",
        coverage: [{ scope: { markets: ["US"] }, kind: "bars", periods: [{ timeframe: "1d", depth: "2016-01-01" }], live: "realtime" }],
      }),
      makeSource({
        sourceId: "databento",
        name: "Databento",
        role: "disabled",
        enabled: false,
        usageBilled: true,
        coverage: [{ scope: { markets: ["US"] }, kind: "bars", periods: [{ timeframe: "1d", depth: "2018-05-01" }], live: "none" }],
      }),
    ];
    const forTarget = eligibleSourcesForTarget(sources, ["US"], [{ kind: "bars", timeframe: "1d" }]);
    expect(forTarget.map(s => s.source.sourceId)).toEqual(["yfinance", "alpaca"]);
  });

  it("builds replaceSource=true fetch request for Library datasets and skips imports", () => {
    const req = buildReplaceSourceRequest(
      {
        dataset: {
          id: "US:ohlcv:1d",
          dataset: "US",
          kind: "ohlcv",
          timeframe: "1d",
          importId: null,
          instruments: 100,
          rows: 50000,
          bytes: 1_000_000,
          fillableGaps: 0,
          first: "2020-01-01",
          last: "2025-01-01",
          sources: ["yfinance"],
          statuses: {},
          held: [],
          density: [],
        },
        priceBasis: "last",
        first: "2020-01-01",
      },
      "alpaca",
      "2020-01-01",
    );
    expect(req).toEqual({
      market: "US",
      data: [{ kind: "bars", timeframe: "1d" }],
      source: "alpaca",
      replaceSource: true,
      start: "2020-01-01",
    });

    // When stored dataset symbols are supplied, target ONLY those stored symbols (not whole US market!)
    const scoped = buildReplaceSourceRequest(
      {
        dataset: {
          id: "US:ohlcv:1d",
          dataset: "US",
          kind: "ohlcv",
          timeframe: "1d",
          importId: null,
          instruments: 2,
          rows: 500,
          bytes: 20_000,
          fillableGaps: 0,
          first: "2020-01-01",
          last: "2025-01-01",
          sources: ["yfinance"],
          statuses: {},
          held: [],
          density: [],
        },
        priceBasis: "last",
        first: "2020-01-01",
      },
      "databento",
      "2020-01-01",
      ["vi2_aapl", "vi2_msft", "vi2_aapl"],
    );
    expect(scoped).toEqual({
      symbols: ["vi2_aapl", "vi2_msft"],
      data: [{ kind: "bars", timeframe: "1d" }],
      source: "databento",
      replaceSource: true,
      start: "2020-01-01",
    });

    const imported = buildReplaceSourceRequest(
      {
        dataset: {
          id: "imp-1",
          dataset: "US",
          kind: "import:imp-1",
          timeframe: "1d",
          importId: "imp-1",
          instruments: 1,
          rows: 10,
          bytes: 100,
          fillableGaps: 0,
          first: "2024-01-01",
          last: "2024-01-10",
          sources: [],
          statuses: {},
          held: [],
          density: [],
        },
        priceBasis: "last",
        first: "2024-01-01",
      },
      "alpaca",
      "2024-01-01",
    );
    expect(imported).toBeNull();
  });
});

describe("Market Data Get Tab sub-minute bars, tick-quote 3M prefill, and depth conflicts", () => {
  it("formats sub-minute bar labels cleanly", () => {
    expect(datasetKindLabel("bars", "1s")).toBe("1-second bars");
    expect(datasetKindLabel("ohlcv", "15s")).toBe("15-second bars");
    expect(kindLabel("ohlcv", "1s")).toBe("1 second");
    expect(kindLabel("ohlcv", "30s")).toBe("30 seconds");
  });

  it("keeps sub-minute and >=1m bar coverage strictly separated in checkedCoveringTf", () => {
    const items = [
      { id: "bars:1s", fetchKind: { kind: "bars", timeframe: "1s" } },
      { id: "bars:5s", fetchKind: { kind: "bars", timeframe: "5s" } },
      { id: "bars:1m", fetchKind: { kind: "bars", timeframe: "1m" } },
      { id: "bars:5m", fetchKind: { kind: "bars", timeframe: "5m" } },
    ];
    expect(checkedCoveringTf(items[1]!, items, { "bars:1s": true, "bars:5s": true })).toBe("1s");
    // 1s must NOT mark 1m as covered (sub-minute vs minute boundary)
    expect(checkedCoveringTf(items[2]!, items, { "bars:1s": true, "bars:1m": true })).toBeNull();
    expect(checkedCoveringTf(items[3]!, items, { "bars:1m": true, "bars:5m": true })).toBe("1m");
  });

  it("identifies heavy tick quote capabilities by bandwidth declaration rather than hardcoded source names", () => {
    const heavyQuotes: DownloadCapability = {
      id: "quotes",
      fetchKind: { kind: "quotes" },
      label: "Quotes",
      sourceId: "any_tick_provider",
      sourceName: "Any Provider",
      depthLabel: "2003+",
      downloadBytesPerDay: 15_000_000,
    };
    const dailyBars: DownloadCapability = {
      id: "bars:1d",
      fetchKind: { kind: "bars", timeframe: "1d" },
      label: "Daily",
      sourceId: "any_tick_provider",
      sourceName: "Any Provider",
      depthLabel: "2003+",
    };
    expect(isHeavyTickQuotesCapability(heavyQuotes)).toBe(true);
    expect(isHeavyTickQuotesCapability(dailyBars)).toBe(false);
  });

  it("parses depth conflicts with both interactive resolution options", () => {
    const raw = [
      {
        code: "source_depth_conflict",
        instrumentId: "inst-aapl",
        symbol: "AAPL",
        kind: "bars",
        timeframe: "1d",
        requestedStart: "1262304000000000000",
        preferredSource: { sourceId: "alpaca", name: "Alpaca", earliest: "1451606400000000000", paid: false, usageBilled: false },
        deeperSource: { sourceId: "yfinance", name: "Yahoo Finance", earliest: "946684800000000000", paid: false, usageBilled: false },
        options: [
          { id: "keep_preferred_trim_start", sourceId: "alpaca", start: "1451606400000000000", label: "Keep Alpaca" },
          { id: "use_deeper_free", sourceId: "yfinance", start: "1262304000000000000", label: "Use Yahoo Finance" },
        ],
      },
    ];
    const parsed = parseDepthConflicts(raw);
    expect(parsed).toHaveLength(1);
    expect(parsed[0]!.options.map(o => o.id)).toEqual(["keep_preferred_trim_start", "use_deeper_free"]);
  });

  it("recommends safe short windows for 1s/sub-minute/trades/order_book/heavy-quotes (M-08)", () => {
    const cap = (kind: string, timeframe?: string, downloadBytesPerDay?: number): DownloadCapability => ({
      id: timeframe ? `${kind}:${timeframe}` : kind,
      fetchKind: timeframe ? { kind, timeframe } : { kind },
      label: kind,
      sourceId: "src",
      sourceName: "Src",
      depthLabel: "2020+",
      downloadBytesPerDay,
    });
    expect(recommendedShortDaysForCapability(cap("bars", "1s"))).toBe(7);
    expect(recommendedShortDaysForCapability(cap("bars", "5s"))).toBe(30);
    expect(recommendedShortDaysForCapability(cap("bars", "30s"))).toBe(30);
    expect(recommendedShortDaysForCapability(cap("trades"))).toBe(7);
    expect(recommendedShortDaysForCapability(cap("order_book"))).toBe(7);
    expect(recommendedShortDaysForCapability(cap("quotes", undefined, 10_000_000))).toBe(90);
    expect(recommendedShortDaysForCapability(cap("bars", "1d"))).toBeNull();
  });

  it("gates Switch source & re-fetch behind >= 2 eligible sources and chunks >10,000 symbols safely (M-10)", () => {
    expect(canSwitchDatasetSource({
      kind: "ohlcv",
      importId: null,
      sources: ["dukascopy"],
      eligibleSources: [{ sourceId: "dukascopy", name: "Dukascopy", usageBilled: false }],
    })).toBe(false);
    expect(canSwitchDatasetSource({
      kind: "ohlcv",
      importId: null,
      sources: ["yfinance"],
      eligibleSources: [
        { sourceId: "yfinance", name: "Yahoo Finance", usageBilled: false },
        { sourceId: "alpaca", name: "Alpaca", usageBilled: false },
      ],
    })).toBe(true);
    expect(canSwitchDatasetSource({
      kind: "ohlcv",
      importId: null,
      sources: ["yfinance"],
      eligibleSources: [{ sourceId: "alpaca", name: "Alpaca", usageBilled: false }],
    })).toBe(true);

    const manySymbols = Array.from({ length: 12_500 }, (_, i) => `US:SYM${i}`);
    const batches = buildReplaceSourceRequests(
      {
        dataset: {
          id: "US|ohlcv|1d",
          dataset: "US",
          kind: "ohlcv",
          timeframe: "1d",
          importId: null,
          instruments: 12_500,
          rows: 12_500,
          bytes: 1_000_000,
          fillableGaps: 0,
          first: "2024-01-01",
          last: "2024-12-31",
          sources: ["yfinance"],
          statuses: { current: 12_500 },
          held: [["yfinance", 12_500, 1_000_000]],
          density: [],
        },
        priceBasis: "last",
        first: "2024-01-01",
      },
      "alpaca",
      "2024-01-01",
      manySymbols,
    );
    expect(batches).toHaveLength(2);
    expect(batches[0]!.symbols).toHaveLength(10_000);
    expect(batches[1]!.symbols).toHaveLength(2_500);
    expect(batches[0]!.replaceSource).toBe(true);
    expect(batches[1]!.source).toBe("alpaca");
  });
});
