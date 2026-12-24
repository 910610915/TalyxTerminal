import React from "react";
import { describe, expect, it, vi } from "vitest";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import { runStageText, type DataSettings } from "../objects";
import { parsePrecheckIntercept, PrecheckDialogs, withTruncatedEnd, type TickCoverageGapIntercept } from "../shared/PrecheckDialogs";
import { strategyApi } from "./api";
import { planFinancialsFillResolution, planTickGapResolution } from "./useStrategyPrecheck";
import { VerifyTicksComparison } from "./validation/SweepView";

function collectText(node: React.ReactNode): string {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(collectText).join(" ");
  if (React.isValidElement<{ children?: React.ReactNode }>(node)) {
    return collectText(node.props.children);
  }
  return "";
}

function collectElements(node: React.ReactNode, out: React.ReactElement<Record<string, unknown>>[] = []): React.ReactElement<Record<string, unknown>>[] {
  if (node == null || typeof node === "boolean" || typeof node === "string" || typeof node === "number") return out;
  if (Array.isArray(node)) {
    for (const item of node) collectElements(item, out);
    return out;
  }
  if (React.isValidElement<Record<string, unknown>>(node)) {
    out.push(node);
    collectElements(node.props.children as React.ReactNode, out);
  }
  return out;
}

describe("v0.4.0 Block B: stage labels, cacheOnly overrides, and crypto archive truncation precheck", () => {
  it("maps every fine-grained data preparation stage to a human label", () => {
    const expected: Record<string, string> = {
      fetching_bars: "Fetching prices",
      fetching_factors: "Fetching adjustment factors",
      fetching_magnifier: "Fetching intrabar prices",
      fetching_ticks: "Fetching real ticks",
      fetching_limits: "Fetching trading rules",
      fetching_corporate_actions: "Fetching corporate actions",
      fetching_classification: "Fetching industry classifications",
      fetching_shares: "Fetching share counts",
      fetching_st: "Fetching ST flags",
      fetching_aux: "Fetching auxiliary data",
    };
    for (const [stage, label] of Object.entries(expected)) {
      expect(runStageText(stage)).toBe(label);
    }
  });

  it("parses suggestedEnd & slowTailWarning on tick_coverage_gap and invokes truncate_to_archive on click", () => {
    const warning = "Recent 1-2 days do not have published daily trade archives yet; fetching via exchange REST pagination may take 10+ minutes. Truncate the end date to 2026-04-08 to verify quickly using archived data.";
    const err = new ContractError({
      code: "no_data",
      message: "Real trades coverage is incomplete.",
      details: {
        code: "tick_coverage_gap",
        eventMode: "trades",
        suggestedStart: null,
        suggestedEnd: "2026-04-08",
        slowTailWarning: warning,
        gaps: [{
          instrumentId: "vi2_btc_perp",
          symbol: "binance:BTC/USDT:USDT",
          reason: "missing_local_ticks",
          coveredStart: null,
          coveredEnd: null,
        }],
        exits: [
          { id: "fill_missing_ticks", label: "Fetch missing real tick data from Market" },
          { id: "truncate_to_archive", label: "Truncate to 2026-04-08 (archived)", suggestedEnd: "2026-04-08" },
        ],
      },
    });

    const parsed = parsePrecheckIntercept(err);
    expect(parsed).toMatchObject({
      kind: "tick_coverage_gap",
      eventMode: "trades",
      suggestedEnd: "2026-04-08",
      slowTailWarning: warning,
    });

    const onResolveTickGap = vi.fn();
    const dialogNode = PrecheckDialogs({
      ctx: {} as ModuleContext,
      intercept: parsed,
      verifyMode: true,
      onClose: vi.fn(),
      onPaymentCompleted: vi.fn(),
      onPaymentFailed: vi.fn(),
      onResolveDepthConflict: vi.fn(),
      onResolveTickGap,
    }) as React.ReactElement<Record<string, unknown>> & {
      type: (p: Record<string, unknown>) => React.ReactElement<{ footer?: React.ReactNode; children?: React.ReactNode }>;
    };
    const txDialogEl = dialogNode.type(dialogNode.props);
    const bodyText = collectText(txDialogEl.props.children);
    expect(bodyText).toContain("10+ minutes");
    expect(bodyText).toContain("2026-04-08");

    const footerButtons = collectElements(txDialogEl.props.footer).filter(
      el => typeof el.props.onClick === "function",
    );
    const truncateBtn = footerButtons.find(el => collectText(el.props.children).includes("Truncate to 2026-04-08 (archived)"));
    const fetchBtn = footerButtons.find(el => collectText(el.props.children).includes("Fetch missing real ticks"));
    expect(truncateBtn).toBeDefined();
    expect(fetchBtn).toBeDefined();
    expect(truncateBtn!.props.variant).toBe("primary");
    expect(fetchBtn!.props.variant).toBeUndefined();

    (truncateBtn!.props.onClick as () => void)();
    expect(onResolveTickGap).toHaveBeenCalledWith("truncate_to_archive", parsed);
  });

  it("plans truncate_to_archive resolution for both verify_on_ticks and regular runs", () => {
    const intercept: TickCoverageGapIntercept = {
      kind: "tick_coverage_gap",
      message: "Incomplete trades",
      eventMode: "trades",
      suggestedStart: null,
      suggestedEnd: "2026-04-08",
      slowTailWarning: "May take 10+ minutes.",
      gaps: [],
    };
    const baseData: DataSettings = { since: "2026-04-01", until: "latest", timeframe: "1h" };

    const verifyPlan = planTickGapResolution("truncate_to_archive", intercept, "verify_on_ticks", baseData, null);
    expect(verifyPlan.saveData).toBeUndefined();
    expect(verifyPlan.retry).toEqual({ autoFillTicks: true, end: "2026-04-08" });

    const runPlan = planTickGapResolution("truncate_to_archive", intercept, "run", baseData, null);
    expect(runPlan.saveData).toMatchObject({ since: "2026-04-01", until: "2026-04-08", freezeId: null });
    expect(runPlan.retry).toEqual({ autoFillTicks: true, omitOfRunId: true, end: "2026-04-08" });

    expect(withTruncatedEnd({ since: "2026-04-01", until: "latest", end: "2026-04-10", freezeId: "frz_1" } as DataSettings, "2026-04-08"))
      .toMatchObject({ since: "2026-04-01", until: "2026-04-08", end: null, freezeId: null });
  });

  it("forwards end, autoFillTicks, and cacheOnly through strategyApi methods and surfaces verifiedRange", async () => {
    const callSpy = vi.fn(async (action: string, input: Record<string, unknown>) => {
      if (action === "quant.analyze_run" || action === "quant.start_run") {
        return { taskId: `task-${callSpy.mock.calls.length}` };
      }
      if (action === "platform.tasks.get") {
        return { taskId: String(input.taskId), state: "completed", result: { runId: "r-1", kind: "verify_on_ticks", data: {} } };
      }
      return {};
    });
    const fakeCtx = {
      actions: { call: callSpy },
    } as unknown as ModuleContext;

    const api = strategyApi(fakeCtx);
    await api.analyze({
      runId: "r-1",
      kind: "verify_on_ticks",
      tickKind: "trades",
      autoFillTicks: true,
      end: "2026-04-08",
    });
    expect(callSpy.mock.calls[0]?.[0]).toBe("quant.analyze_run");
    expect(callSpy.mock.calls[0]?.[1]).toEqual({
      runId: "r-1",
      kind: "verify_on_ticks",
      tickKind: "trades",
      autoFillTicks: true,
      end: "2026-04-08",
    });

    await (await api.startSingle("obj-1", undefined, { cacheOnly: true })).done;
    const singleCall = callSpy.mock.calls.find(([act, inp]) => act === "quant.start_run" && inp.mode === "single");
    expect(singleCall?.[1]).toMatchObject({ mode: "single", objectId: "obj-1", cacheOnly: true });

    await (await api.startSweep("obj-1", [{ name: "fast", values: [5, 10] }], undefined, undefined, undefined, { cacheOnly: true })).done;
    const sweepCall = callSpy.mock.calls.find(([act, inp]) => act === "quant.start_run" && inp.mode === "sweep");
    expect(sweepCall?.[1]).toMatchObject({ mode: "sweep", objectId: "obj-1", cacheOnly: true });

    await (await api.startWalkForward(
      "obj-1",
      [{ name: "fast", values: [5, 10] }],
      { windowType: "rolling", unit: "month", trainLength: 6, testLength: 2, pickBy: "sharpe" },
      undefined,
      { cacheOnly: true },
    )).done;
    const wfCall = callSpy.mock.calls.find(([act, inp]) => act === "quant.start_run" && inp.mode === "walk_forward");
    expect(wfCall?.[1]).toMatchObject({ mode: "walk_forward", objectId: "obj-1", cacheOnly: true });

    const verifyTree = VerifyTicksComparison({
      result: {
        tickKind: "trades",
        ticksProcessed: 2400,
        verifiedRange: { start: "2026-04-01", end: "2026-04-08" },
        baselineMetrics: { totalReturn: 0.05 },
        verifiedMetrics: { totalReturn: 0.04 },
        deltas: { totalReturn: -0.01 },
      },
    });
    expect(collectText(verifyTree)).toContain("2026-04-01 – 2026-04-08");
  });

  it("plans financials_fill_too_large auto-fill resolution and forwards autoFillFinancials through strategyApi", async () => {
    expect(planFinancialsFillResolution("run")).toEqual({
      retry: { autoFillFinancials: true, omitOfRunId: true },
    });
    expect(planFinancialsFillResolution("verify_on_ticks")).toEqual({
      retry: { autoFillFinancials: true },
    });

    const callSpy = vi.fn(async (action: string, input: Record<string, unknown>) => {
      if (action === "quant.start_run") return { taskId: `task-${callSpy.mock.calls.length}` };
      if (action === "platform.tasks.get") return { taskId: String(input.taskId), state: "completed", result: { runId: "r-fin" } };
      return {};
    });
    const api = strategyApi({ actions: { call: callSpy } } as unknown as ModuleContext);
    await (await api.startSingle("obj-fin", undefined, { autoFillFinancials: true })).done;
    expect(callSpy.mock.calls.find(([a]) => a === "quant.start_run")?.[1]).toMatchObject({
      mode: "single",
      objectId: "obj-fin",
      autoFillFinancials: true,
    });
  });
});
