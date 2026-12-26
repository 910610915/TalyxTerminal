/* Strategy run modes & validation actions: Single, Parameter Sweep, Walk-Forward (Anchored/Rolling).
   Zero held-out branches, zero Checks. */
import { t } from "../../i18n";
import { useMemo, useRef } from "react";
import type { ModuleContext } from "@talyx/sdk";
import type { TxRunKind } from "../../ui";
import { runStageText, type Parameter } from "../../objects";
import type { TaskProgress } from "../../shared/tasks";
import { validationApi, type SweepRequest, type WalkRequest } from "./api";
import { planRanges, runWord, type RangePlan } from "./ranges";

import type { WalkUnit } from "./types";

export const WALK_DEFAULT = {
  windowType: "rolling" as "anchored" | "rolling",
  unit: "month" as WalkUnit,
  pickOn: 12,
  trade: 3,
  warmupBars: null as number | null,
  warmupDuration: "" as string,
  pickBy: "sharpe" as "sharpe" | "cagr" | "calmar",
};
export type WalkSettings = typeof WALK_DEFAULT;

export interface RunLike {
  id: string;
  number: number;
  settings: {data: {since?: string; until?: string}; run: {capital?: number}};
}

export interface ValidationTask {
  taskId: string;
  stage: string;
  pct: number | null;
  startedAt: number;
}

export interface LaunchProceedOptions {
  omitOfRunId?: boolean;
  autoFillTicks?: boolean;
  autoFillFinancials?: boolean;
  source?: string;
  depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
}

export function buildSweepRequestBody(
  axes: SweepRequest["axes"],
  ofRunId: string | undefined,
  opts?: LaunchProceedOptions,
): SweepRequest {
  const useOf = !opts?.omitOfRunId && ofRunId ? ofRunId : undefined;
  return {
    axes,
    ...(useOf ? { of: useOf } : {}),
    ...(opts?.autoFillTicks ? { autoFillTicks: true } : {}),
    ...(opts?.autoFillFinancials ? { autoFillFinancials: true } : {}),
    ...(opts?.source ? { source: opts.source } : {}),
    ...(opts?.depthConflictResolution ? { depthConflictResolution: opts.depthConflictResolution } : {}),
  };
}

export function useValidation({
  ctx,
  objectId,
  parameters,
  ranges,
  getRanges,
  selected,
  usable,
  stale = false,
  busy = false,
  walkSettings,
  update,
  reload,
  fail,
  onClearError,
  onStarted,
  onTask,
  onDone,
  startSingle,
  revealParameters,
  flush,
  beforeLaunch,
  onErrorIntercept,
}: {
  ctx: ModuleContext;
  objectId: string;
  parameters: Parameter[];
  ranges: Record<string, string>;
  getRanges?: () => Record<string, string>;
  selected: RunLike | null;
  usable: boolean;
  stale?: boolean;
  busy?: boolean;
  walkSettings?: WalkSettings;
  update(patch: Record<string, unknown>): void;
  reload(): Promise<void>;
  fail(reason: unknown): void;
  onClearError?(): void;
  flush: () => Promise<unknown>;
  onStarted?: (label: string) => void;
  onTask?: (task: ValidationTask | null) => void;
  onDone?: (runId: string, number?: number, launchedFromRunId?: string) => void;
  startSingle(): void;
  revealParameters(): void;
  beforeLaunch?(kind: "sweep" | "walk", plan: RangePlan, proceed: (opts?: LaunchProceedOptions) => void): boolean;
  onErrorIntercept?(reason: unknown, retry: (opts?: LaunchProceedOptions) => void): boolean;
}): {
  plan: RangePlan;
  label: string;
  kinds: TxRunKind[];
  run(startSingle: () => void): void;
  onKind(id: string): void;
} {
  const api = useMemo(() => validationApi(ctx), [ctx]);
  const plan = useMemo(() => planRanges(parameters, ranges), [parameters, ranges]);
  const latestPlan = () => (getRanges ? planRanges(parameters, getRanges()) : plan);
  const of = stale ? undefined : usable && selected ? selected.id : undefined;

  const opened = (result: unknown, launchedFromId?: string) => {
    const rec = result as {runId?: string; id?: string; number?: number} | null;
    const id = rec?.runId ?? rec?.id;
    const number = typeof rec?.number === "number" ? rec.number : undefined;
    if (id) {
      if (onDone) onDone(id, number, launchedFromId);
      else update({runId: id, view: "work"});
    }
  };

  const pending = useRef(false);
  const launch = async (
    task: (
      activePlan: RangePlan,
      accepted: (info: {taskId: string}) => void,
      onProgress: (progress: TaskProgress) => void,
      opts?: LaunchProceedOptions,
    ) => Promise<unknown>,
    label: string,
    activePlan: RangePlan,
    kind: "sweep" | "walk",
    skipConfirm = false,
    opts?: LaunchProceedOptions,
  ) => {
    if (pending.current || busy) return;
    if (!skipConfirm && beforeLaunch && activePlan.total >= 2 && !Object.keys(activePlan.errors).length) {
      const intercepted = beforeLaunch(kind, activePlan, proceedOpts => {
        void launch(task, label, activePlan, kind, true, proceedOpts);
      });
      if (intercepted) return;
    }
    pending.current = true;
    onClearError?.();
    const launchedFromId = selected?.id;
    const startedAt = Date.now();
    try {
      await flush();
      if (Object.keys(activePlan.errors).length) throw new Error(Object.values(activePlan.errors)[0]);
      if (activePlan.total < 2) {
        revealParameters();
        throw new Error(t("Enter at least two values in one parameter field, for example 24, 48, 96."));
      }
      let currentTaskId = "";
      const result = await task(
        activePlan,
        ({taskId}) => {
          currentTaskId = taskId;
          onTask?.({taskId, stage: label, pct: null, startedAt});
          onStarted?.(label);
          void reload();
        },
        p => {
          const stage = p.stage === "sweep" && p.done != null && p.total != null
            ? t("Sweep {done}/{total}", { done: p.done, total: p.total })
            : runStageText(p.stage);
          onTask?.({taskId: p.taskId ?? currentTaskId, stage, pct: p.pct ?? null, startedAt});
        },
        opts,
      );
      await reload();
      opened(result, launchedFromId);
    } catch (reason) {
      if (onErrorIntercept?.(reason, retryOpts => void launch(task, label, activePlan, kind, true, retryOpts ?? opts))) {
        return;
      }
      fail(reason);
      await reload();
    } finally {
      pending.current = false;
      onTask?.(null);
    }
  };

  const startSweep = (
    activePlan: RangePlan,
    accepted: (info: {taskId: string}) => void,
    onProgress: (progress: TaskProgress) => void,
    opts?: LaunchProceedOptions,
  ) => {
    const body: SweepRequest = buildSweepRequestBody(activePlan.axes, of, opts);
    return api.startSweep(objectId, body, accepted, onProgress);
  };

  const startWalk = (
    activePlan: RangePlan,
    accepted: (info: {taskId: string}) => void,
    onProgress: (progress: TaskProgress) => void,
    opts?: LaunchProceedOptions,
  ) => {
    const cfg = walkSettings ?? WALK_DEFAULT;
    const body: WalkRequest = {
      axes: activePlan.axes,
      windowType: cfg.windowType,
      unit: cfg.unit ?? "month", // i18n-ignore
      pickOn: cfg.pickOn,
      trade: cfg.trade,
      warmupBars: cfg.warmupBars,
      ...(cfg.warmupDuration?.trim() ? {warmupDuration: cfg.warmupDuration.trim()} : {}),
      pickBy: cfg.pickBy,
      ...(opts?.autoFillTicks ? { autoFillTicks: true } : {}),
      ...(opts?.autoFillFinancials ? { autoFillFinancials: true } : {}),
      ...(opts?.source ? { source: opts.source } : {}),
      ...(opts?.depthConflictResolution ? { depthConflictResolution: opts.depthConflictResolution } : {}),
    };
    return api.startWalk(objectId, body, accepted, onProgress);
  };

  const kinds: TxRunKind[] = [
    {id: "run", label: t("Run backtest"), current: !plan.total, disabled: plan.total > 1,
      reason: t("Enter a single value in each parameter field.")},
    {id: "sweep", label: plan.total > 1 ? runWord(plan) : t("Parameter sweep"), current: plan.total > 1},
    {id: "walk", label: t("Walk-forward")},
  ];

  return {
    plan,
    label: runWord(plan),
    kinds,
    run: single => {
      if (pending.current || busy) return;
      const activePlan = latestPlan();
      if (activePlan.total > 1 || Object.keys(activePlan.errors).length) void launch(startSweep, runWord(activePlan), activePlan, "sweep");
      else single();
    },
    onKind: id => {
      if (pending.current || busy) return;
      const activePlan = latestPlan();
      if (id === "walk") void launch(startWalk, t("Walk-forward"), activePlan, "walk");
      else if (id === "sweep") void launch(startSweep, runWord(activePlan), activePlan, "sweep");
      else if (id === "run" && !activePlan.total) startSingle();
    },
  };
}
