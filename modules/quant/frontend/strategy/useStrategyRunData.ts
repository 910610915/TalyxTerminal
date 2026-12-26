/* Strategy run history, active run summary, work/results projections, on-demand analyses, and snapshot publish state. */
import { useRef, useEffect, useMemo, useState } from "react";
import type { ModuleContext, TxToastOptions } from "@talyx/sdk";
import { t } from "../i18n";
import type { ObjectDetail, Parameter } from "../objects";
import type { ShellState } from "../QuantShell";
import { useHistory } from "../shared/history";
import { useProjection } from "../shared/projection";
import {
  isActive, usable,
  type ByYearResult, type CostSensitivityResult, type MonteCarloResult,
  type StrategyApi, type StrategyRun, type StrategyRunRow, type VerifyOnTicksResult,
} from "./api";
import { useStrategyCapabilities, type StrategyCapabilities } from "./capabilities";
import { preferredTickKind } from "./runSettings";
import { paramLabel } from "./Settings";
import type { RetryLaunchOptions } from "./useStrategyPrecheck";
import type { ValidationApi } from "./validation/api";

export interface UseStrategyRunDataArgs {
  ctx: ModuleContext;
  sapi: StrategyApi;
  cellApi: ValidationApi;
  detail: ObjectDetail;
  state: ShellState;
  pageView: "work" | "results";
  fail: (reason: unknown) => void;
  clearError: () => void;
  toast: (opts: TxToastOptions) => void;
}

function formatChosenParams(run: StrategyRun | null, activeCell: number | null, parameters: Parameter[]): string | null {
  const axes = run?.sweepSummary?.axes as { name: string }[] | undefined;
  if (activeCell == null || !axes || !run) return null;
  return axes.map(axis => {
    const parameter = parameters.find(item => item.name === axis.name);
    const value = run.settings.params[axis.name];
    return `${parameter ? paramLabel(parameter).label : axis.name} ${String(value)}`;
  }).join(" · ");
}

function formatSingleParamsSummary(run: StrategyRun | null, parameters: Parameter[]): string | null {
  if (!run || run.kind === "sweep" || !parameters.length) return null;
  const parts = parameters.slice(0, 3).map(item => {
    const val = run.settings.params[item.name] ?? item.default;
    if (val == null || typeof val === "object") return "";
    return `${paramLabel(item).label} ${typeof val === "boolean" ? (val ? t("On") : t("Off")) : String(val)}`;
  }).filter(Boolean);
  return parts.length ? parts.join(" · ") : null;
}

function useSweepCellActions({
  sapi, cellApi, selected, activeCell, fail, clearError, toast,
}: {
  sapi: StrategyApi;
  cellApi: ValidationApi;
  selected: StrategyRunRow | null;
  activeCell: number | null;
  fail: (reason: unknown) => void;
  clearError: () => void;
  toast: (opts: TxToastOptions) => void;
}) {
  const [expanding, setExpanding] = useState<{ runId: string; cell: number } | null>(null);
  const [verifying, setVerifying] = useState<{ runId: string; cell: number | null } | null>(null);
  const [inspectingCell, setInspectingCell] = useState<{ runId: string; cell: number } | null>(null);

  useEffect(() => {
    setInspectingCell(prev => (prev && prev.runId === selected?.id && prev.cell === activeCell ? prev : null));
  }, [selected?.id, activeCell]);

  const cellReport = useProjection(
    selected && activeCell != null ? JSON.stringify([selected.id, activeCell]) : "",
    () => sapi.work(selected!.id, activeCell),
  );
  const preview = cellReport.value?.reportBuilt ? cellReport.value.work : null;
  const canReadVerify = Boolean(
    selected && selected.state === "completed" && (
      (selected.kind === "sweep" && activeCell != null)
      || selected.kind === "walk_forward"
      || selected.kind === "single"
      || selected.kind === "notebook_backtest"
    ),
  );
  const verifyCellArg = selected?.kind === "sweep" ? activeCell : null;
  const tickVerifyRead = useProjection<VerifyOnTicksResult | null>(
    canReadVerify ? JSON.stringify([selected!.id, verifyCellArg, "verify_on_ticks"]) : "",
    () => sapi.readAnalysis<VerifyOnTicksResult>(selected!.id, "verify_on_ticks", verifyCellArg),
  );

  const generateCell = async (runId: string, cell: number) => {
    if (expanding) return;
    setExpanding({ runId, cell });
    try {
      await cellApi.expandCell(runId, cell);
      cellReport.load();
    } catch (reason) {
      fail(reason);
    } finally {
      setExpanding(null);
    }
  };

  const verifyCellOnTicks = async (
    runId: string,
    cell: number | null,
    opts: {
      historicalRun?: StrategyRun | null;
      historicalCapabilities?: StrategyCapabilities | null;
      interceptError: (reason: unknown, retry: (opts?: RetryLaunchOptions) => void, source?: "run" | "verify_on_ticks") => boolean;
      autoFillTicks?: boolean;
      autoFillFinancials?: boolean;
      source?: string;
      depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
      start?: string;
      end?: string;
    },
  ) => {
    if (verifying) return;
    const autoFillTicks = opts.autoFillTicks ?? false;
    const autoFillFinancials = opts.autoFillFinancials ?? false;
    setVerifying({ runId, cell });
    clearError();
    const histTk = opts.historicalRun?.settings.run?.tickKind;
    const tickKind: "quotes" | "trades" | undefined = histTk === "quotes" || histTk === "trades"
      ? histTk
      : opts.historicalCapabilities
        ? preferredTickKind(opts.historicalCapabilities)
        : undefined;
    try {
      await sapi.analyze({
        runId,
        kind: "verify_on_ticks",
        ...(cell != null ? { cell } : {}),
        ...(tickKind ? { tickKind } : {}),
        ...(autoFillTicks ? { autoFillTicks: true } : {}),
        ...(autoFillFinancials ? { autoFillFinancials: true } : {}),
        ...(opts.source ? { source: opts.source } : {}),
        ...(opts.depthConflictResolution ? { depthConflictResolution: opts.depthConflictResolution } : {}),
        ...(opts.start ? { start: opts.start } : {}),
        ...(opts.end ? { end: opts.end } : {}),
      });
      tickVerifyRead.load();
      toast({ title: t("Completed real tick verification"), tone: "info" });
    } catch (reason) {
      if (opts.interceptError(
        reason,
        next => void verifyCellOnTicks(runId, cell, {
          ...opts,
          autoFillTicks: next?.autoFillTicks ?? autoFillTicks,
          autoFillFinancials: next?.autoFillFinancials ?? autoFillFinancials,
          source: next?.source ?? opts.source,
          depthConflictResolution: next?.depthConflictResolution ?? opts.depthConflictResolution,
          start: next?.start ?? opts.start,
          end: next?.end ?? opts.end,
        }),
        "verify_on_ticks",
      )) {
        return;
      }
      fail(reason);
    } finally {
      setVerifying(null);
    }
  };

  return {
    expanding,
    verifying,
    inspectingCell,
    setInspectingCell,
    cellReport,
    preview,
    tickVerifyRead,
    generateCell,
    verifyCellOnTicks,
  };
}

function useRunResultsAndAnalyses({
  sapi, selected, compareRow, activeCell, pageView, canReadResults, reloadSummary, fail,
}: {
  sapi: StrategyApi;
  selected: StrategyRunRow | null;
  compareRow: StrategyRunRow | null;
  activeCell: number | null;
  pageView: "work" | "results";
  canReadResults: boolean;
  reloadSummary: () => void;
  fail: (reason: unknown) => void;
}) {
  const activeCompare = selected && usable(selected) ? compareRow : null;
  const reportKey = JSON.stringify([selected?.id, activeCell, activeCompare?.id]);
  const currentReport = useRef("");
  currentReport.current = pageView === "results" ? reportKey : "";
  const [drillReport, setDrillReport] = useState<string | null>(null);
  const keepReport = pageView === "results" || drillReport === reportKey;
  useEffect(() => { setDrillReport(null); }, [reportKey]);
  const active = keepReport && canReadResults && selected;
  const analysisKey = active ? JSON.stringify([selected.id, activeCell]) : "";
  const resultsKey = active ? JSON.stringify([selected.id, activeCell, activeCompare?.id]) : "";

  const { value: currentResults, error: currentResultsError, load: reloadResults } = useProjection(
    resultsKey,
    signal => sapi.results(selected!.id, activeCompare ? [activeCompare.id] : undefined, activeCell, signal),
  );
  const year = useProjection<ByYearResult | null>(analysisKey, () => sapi.readAnalysis<ByYearResult>(selected!.id, "by_year", activeCell));
  const costs = useProjection<CostSensitivityResult | null>(analysisKey, () => sapi.readAnalysis<CostSensitivityResult>(selected!.id, "strategy_cost_sensitivity", activeCell));
  const monte = useProjection<MonteCarloResult | null>(analysisKey);

  useEffect(() => {
    const problem = year.error ?? costs.error ?? monte.error;
    if (problem) fail(problem);
  }, [year.error, costs.error, monte.error, fail]);

  const reloadAfterLookahead = (runId: string) => {
    if (selected?.id === runId) {
      reloadSummary();
      if (resultsKey) void reloadResults();
    }
  };

  return { keepReport, currentReport, reportKey, setDrillReport, currentResults, currentResultsError, year, costs, monte, reloadAfterLookahead };
}

function usePublishSnapshot({
  sapi, detailName, selected, activeCell, canPublish, loadRuns, fail, toast,
}: {
  sapi: StrategyApi;
  detailName: string;
  selected: StrategyRunRow | null;
  activeCell: number | null;
  canPublish: boolean;
  loadRuns: () => Promise<void>;
  fail: (reason: unknown) => void;
  toast: (opts: TxToastOptions) => void;
}) {
  const [publishOpen, setPublishOpen] = useState(false);
  const [publishName, setPublishName] = useState("");
  const [publishNote, setPublishNote] = useState("");
  const [publishBusy, setPublishBusy] = useState(false);

  useEffect(() => setPublishOpen(false), [selected?.id, activeCell]);

  const openPublishDialog = () => {
    setPublishName(detailName);
    setPublishNote("");
    setPublishOpen(true);
  };

  const submitPublish = async () => {
    if (!selected || !canPublish) return;
    setPublishBusy(true);
    try {
      const res = await sapi.publishSnapshot(selected.id, publishName.trim() || detailName, publishNote.trim() || undefined, activeCell);
      setPublishOpen(false);
      toast({ title: t("Published {name} v{version}", { name: res.name, version: res.version }), tone: "info" });
      await loadRuns();
    } catch (reason) {
      fail(reason);
    } finally {
      setPublishBusy(false);
    }
  };

  return {
    publishOpen,
    setPublishOpen,
    publishName,
    setPublishName,
    publishNote,
    setPublishNote,
    publishBusy,
    openPublishDialog,
    submitPublish,
  };
}

function deriveRunReadFlags(
  selected: StrategyRunRow | null,
  work: unknown,
  preview: unknown,
) {
  const wfHasFullReport = Boolean(selected?.kind === "walk_forward" && selected.state === "completed" && work !== null);
  const canReadResults = selected !== null && selected.state === "completed" && (
    selected.kind === "single" || selected.kind === "notebook_backtest" || wfHasFullReport || preview !== null
  );
  const canPublish = canReadResults || (selected?.state === "completed" && selected.kind === "walk_forward");
  return { wfHasFullReport, canReadResults, canPublish };
}

function canLoadRunWork(runSummary: StrategyRun | null | undefined): boolean {
  return Boolean(
    runSummary?.state === "completed" && (
      runSummary.kind === "single"
      || runSummary.kind === "notebook_backtest"
      || (runSummary.kind === "walk_forward" && runSummary.reportBuilt !== false)
    ),
  );
}

export function useStrategyRunData({
  ctx, sapi, cellApi, detail, state, pageView, fail, clearError, toast,
}: UseStrategyRunDataArgs) {
  const { runs, list, selected, compareRow, loadRuns } = useHistory(ctx, detail.id, state, sapi.runs, usable, fail);
  const activeRow = list.find(isActive) ?? null;
  const activeCell = selected?.kind === "sweep" && selected.id === state.runId ? state.runCell ?? null : null;

  const summary = useProjection(
    selected ? JSON.stringify([selected.id, selected.state, activeCell]) : "",
    () => sapi.runSummary(selected!.id, activeCell),
    value => isActive(value),
  );
  const runSummary = summary.value;

  const cells = useSweepCellActions({ sapi, cellApi, selected, activeCell, fail, clearError, toast });
  const workRead = useProjection(canLoadRunWork(runSummary) ? runSummary!.id : "", () => sapi.work(runSummary!.id));
  const work = workRead.value?.reportBuilt ? workRead.value.work : null;

  useEffect(() => {
    if (summary.error || workRead.error) fail(summary.error ?? workRead.error);
  }, [summary.error, workRead.error, fail]);

  const run = runSummary && runSummary.id === selected?.id ? runSummary : null;
  const verifyCapsEnabled = Boolean(
    run && run.state === "completed" && (
      run.kind === "single"
      || run.kind === "notebook_backtest"
      || run.kind === "sweep"
      || run.kind === "walk_forward"
    ),
  );
  const verifyCapabilities = useStrategyCapabilities(ctx, run?.settings.data ?? {}, null, verifyCapsEnabled, { objectId: detail.id });
  const chosenParams = formatChosenParams(run, activeCell, detail.parameters);
  const singleParamsSummary = useMemo(() => formatSingleParamsSummary(run, detail.parameters), [run, detail.parameters]);
  const { wfHasFullReport, canReadResults, canPublish } = deriveRunReadFlags(selected, work, cells.preview);

  const analyses = useRunResultsAndAnalyses({
    sapi, selected, compareRow, activeCell, pageView, canReadResults, reloadSummary: summary.load, fail,
  });
  const publish = usePublishSnapshot({
    sapi, detailName: detail.name, selected, activeCell, canPublish, loadRuns, fail, toast,
  });

  const inspecting = Boolean(
    selected?.kind === "sweep" && activeCell != null && cells.inspectingCell?.runId === selected.id && cells.inspectingCell.cell === activeCell && cells.preview,
  );

  return {
    runs,
    list,
    selected,
    compareRow,
    loadRuns,
    activeRow,
    activeCell,
    run,
    verifyCapabilities,
    chosenParams,
    singleParamsSummary,
    ...cells,
    work,
    inspecting,
    activeWork: inspecting ? cells.preview : work,
    activeWorkCell: inspecting ? activeCell : null,
    wfHasFullReport,
    canReadResults,
    ...analyses,
    canPublish,
    ...publish,
  };
}
