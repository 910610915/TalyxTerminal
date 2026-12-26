/* Pre-run interactive intercept state: payment_required fetch_confirm, depth conflicts, tick gaps, and tick sweep workload confirmation. */
import { useCallback, useState } from "react";
import { t } from "../i18n";
import type { DataSettings, ObjectDetail } from "../objects";
import type { RunSettingsView } from "./api";
import {
  estimateTickSweepWorkload, magnifierOptionsFor,
  type EventMode, type StrategyCapabilities, type TickWorkloadEstimate,
} from "./capabilities";
import {
  withShrunkStart,
  withTruncatedEnd,
  type SourceDepthConflictIntercept, type TickCoverageGapIntercept, type TickGapExitId,
} from "../shared/PrecheckDialogs";
import { usePrecheckController } from "../shared/useRunPrecheck";
import { executionModePatch } from "./runSettings";

export interface RetryLaunchOptions {
  autoFillTicks?: boolean;
  autoFillFinancials?: boolean;
  omitOfRunId?: boolean;
  source?: string;
  depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
  start?: string;
  end?: string;
}

export function planFinancialsFillResolution(source: "run" | "verify_on_ticks"): PrecheckResolutionPlan {
  return {
    retry: source === "verify_on_ticks" ? { autoFillFinancials: true } : { autoFillFinancials: true, omitOfRunId: true },
  };
}

export interface PrecheckResolutionPlan {
  saveData?: DataSettings | null;
  saveRun?: Record<string, unknown> | null;
  retry?: RetryLaunchOptions | null;
}

/** Pure planner for source depth conflict resolution (avoids hidden permanent mutations and breaks verify_on_ticks loops). */
export function planDepthConflictResolution(
  choice: "shrink_start_keep_preferred" | "use_deeper_free_source",
  intercept: SourceDepthConflictIntercept,
  source: "run" | "verify_on_ticks",
  data: DataSettings,
): PrecheckResolutionPlan {
  if (source === "verify_on_ticks") {
    return {
      retry: {
        depthConflictResolution: choice,
        ...(choice === "use_deeper_free_source" && intercept.deeperSourceId ? { source: intercept.deeperSourceId } : {}),
        ...(choice === "shrink_start_keep_preferred" && intercept.suggestedStart ? { start: intercept.suggestedStart } : {}),
      },
    };
  }
  const saveData: DataSettings | null = choice === "shrink_start_keep_preferred" && intercept.suggestedStart
    ? withShrunkStart(data, intercept.suggestedStart)
    : null;
  return {
    saveData,
    retry: {
      omitOfRunId: true,
      depthConflictResolution: choice,
      ...(choice === "use_deeper_free_source" && intercept.deeperSourceId ? { source: intercept.deeperSourceId } : {}),
    },
  };
}

/** Pure planner for real-tick coverage gap resolution (one-time autoFillTicks override, Exit 3 auto-retries). */
export function planTickGapResolution(
  exitId: TickGapExitId,
  intercept: TickCoverageGapIntercept,
  source: "run" | "verify_on_ticks",
  data: DataSettings,
  strategyCapabilities: StrategyCapabilities | null,
): PrecheckResolutionPlan {
  if (exitId === "truncate_to_archive" && intercept.suggestedEnd) {
    if (source === "verify_on_ticks") {
      return { retry: { autoFillTicks: true, end: intercept.suggestedEnd } };
    }
    return {
      saveData: withTruncatedEnd(data, intercept.suggestedEnd),
      retry: { autoFillTicks: true, omitOfRunId: true, end: intercept.suggestedEnd },
    };
  }
  if (exitId === "fill_missing_ticks") {
    return {
      retry: source === "verify_on_ticks" ? { autoFillTicks: true } : { autoFillTicks: true, omitOfRunId: true },
    };
  }
  if (source === "verify_on_ticks") {
    return exitId === "shrink_start" && intercept.suggestedStart
      ? { retry: { start: intercept.suggestedStart } }
      : {};
  }
  if (exitId === "shrink_start" && intercept.suggestedStart) {
    return {
      saveData: withShrunkStart(data, intercept.suggestedStart),
      retry: { omitOfRunId: true },
    };
  }
  const finer = magnifierOptionsFor(data.timeframe ?? "1d", strategyCapabilities).filter(o => o.enabled);
  const nextPatch = executionModePatch(
    finer.length > 0
      ? { eventMode: "bars", intrabar: "magnifier", magnifierTimeframe: finer[0].id }
      : { eventMode: "bars", intrabar: "ohlc" },
    strategyCapabilities,
  );
  return {
    saveRun: nextPatch,
    retry: { omitOfRunId: true },
  };
}

export interface UseStrategyPrecheckArgs {
  data: DataSettings;
  storedRun: Record<string, any>;
  settingsView: RunSettingsView | null;
  strategyCapabilities: StrategyCapabilities | null;
  currentEventMode: EventMode;
  saveDataAndRun: (nextData: DataSettings | null, runUpdates?: Record<string, unknown> | null) => Promise<ObjectDetail>;
  clearError: () => void;
  setError: (msg: string | null) => void;
  fail: (reason: unknown) => void;
}

export function useStrategyPrecheck({
  data, storedRun, settingsView, strategyCapabilities, currentEventMode, saveDataAndRun, clearError, setError, fail,
}: UseStrategyPrecheckArgs) {
  const ctrl = usePrecheckController<RetryLaunchOptions, "run" | "verify_on_ticks">({
    clearError,
    setError,
    fail,
  });
  const [tickConfirm, setTickConfirm] = useState<{
    estimate: TickWorkloadEstimate;
    runKindLabel: string;
    proceed: (opts?: { omitOfRunId?: boolean }) => void;
  } | null>(null);

  const handleResolveDepthConflict = async (
    choice: "shrink_start_keep_preferred" | "use_deeper_free_source",
    intercept: SourceDepthConflictIntercept,
  ) => {
    await ctrl.runResolution(async current => {
      const plan = planDepthConflictResolution(choice, intercept, current?.source ?? "run", data);
      if (plan.saveData || plan.saveRun) {
        await saveDataAndRun(plan.saveData ?? null, plan.saveRun ?? null);
      }
      ctrl.close();
      if (plan.retry) current?.retry(plan.retry);
    });
  };

  const handleResolveTickGap = async (
    exitId: TickGapExitId,
    intercept: TickCoverageGapIntercept,
  ) => {
    await ctrl.runResolution(async current => {
      const plan = planTickGapResolution(exitId, intercept, current?.source ?? "run", data, strategyCapabilities);
      if (plan.saveData || plan.saveRun) {
        await saveDataAndRun(plan.saveData ?? null, plan.saveRun ?? null);
      }
      ctrl.close();
      if (plan.retry) current?.retry(plan.retry);
    });
  };

  const beforeValidationLaunch = useCallback((kind: "sweep" | "walk", activePlan: { total: number }, proceed: (opts?: { omitOfRunId?: boolean }) => void): boolean => {
    const estimate = estimateTickSweepWorkload({
      eventMode: currentEventMode,
      since: data.since,
      until: data.until,
      symbolCount: Math.max(1, data.symbols?.length ?? 1),
      combinations: activePlan.total,
      throttleMs: Number(storedRun.throttleMs ?? settingsView?.effective.throttleMs ?? 0),
      recommendedThrottleMs: strategyCapabilities?.defaults.recommendedTickSweepThrottleMs ?? 500,
    });
    if (!estimate.shouldConfirm) return false;
    setTickConfirm({
      estimate,
      runKindLabel: kind === "walk" ? t("walk-forward") : t("parameter sweep"),
      proceed,
    });
    return true;
  }, [currentEventMode, data.since, data.until, data.symbols?.length, storedRun.throttleMs, settingsView?.effective.throttleMs, strategyCapabilities?.defaults.recommendedTickSweepThrottleMs]);

  const handleApplyThrottleAndRun = useCallback((throttleMs: number) => {
    const go = tickConfirm?.proceed;
    setTickConfirm(null);
    void saveDataAndRun(null, { throttleMs }).then(() => go?.({ omitOfRunId: true }), fail);
  }, [tickConfirm, saveDataAndRun, fail]);

  const handleConfirmAutoFillFinancials = useCallback(() => {
    const current = ctrl.state;
    const plan = planFinancialsFillResolution(current?.source ?? "run");
    ctrl.close();
    if (plan.retry) current?.retry(plan.retry);
  }, [ctrl]);

  return {
    precheckState: ctrl.state,
    setPrecheckState: ctrl.setState,
    precheckBusy: ctrl.busy,
    tickConfirm,
    setTickConfirm,
    interceptError: ctrl.interceptError,
    handleResolveDepthConflict,
    handleResolveTickGap,
    handleConfirmAutoFillFinancials,
    handlePaymentCompleted: ctrl.onPaymentCompleted,
    handlePaymentFailed: ctrl.onPaymentFailed,
    beforeValidationLaunch,
    handleApplyThrottleAndRun,
  };
}
