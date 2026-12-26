/* Shared Quant workbench runtime hooks used across Strategy, Signal, and Allocation pages:
   - Draft / error / save plumbing (`useDraft` + `draftFailureMessage`)
   - Pane layout (`usePanes`), default-collapsed Runs dock (`runsOpen = false` on all 3 pages)
   - Embedded Developer CodeArea project registration + dirty/line state
   - Active run task clock, cancel, star, note, delete, and code lookahead check actions
   - Non-intrusive run completion (`useRunCompletion`) and settings/code restore dialog (`useRunRestore`). */
import { useCallback, useEffect, useRef, useState } from "react";
import { usePanelBack, useTxToast, type ModuleContext } from "@talyx/sdk";
import { createClient as developerClient } from "../../../developer/public/ts/types";
import type { DataPanel } from "../DataSettings";
import { t } from "../i18n";
import { pathUri, type Api, type ObjectDetail } from "../objects";
import type { ShellState } from "../QuantShell";
import { draftFailureMessage, useDraft } from "./draft";
import { usePanes } from "./panes";
import { isLookaheadLeak } from "./runApi";
import { useRunCompletion, useRunRestore } from "./Workbench";

export interface ActiveTaskState {
  taskId: string;
  stage: string;
  pct: number | null;
  startedAt: number;
}

/** 1-second wall-clock ticker active only while a run or task is executing. */
export function useRunClock(isRunning: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!isRunning) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [isRunning]);
  return now;
}

export interface UseWorkbenchRuntimeArgs {
  ctx: ModuleContext;
  api: Api;
  detail: ObjectDetail;
  onDetail(detail: ObjectDetail): void;
  state: ShellState;
  update(patch: Partial<ShellState>): void;
  mode?: string;
  /** Return true when the embedded developer project should be opened for CodeArea. */
  shouldOpenCodeProject?(codeOpen: boolean): boolean;
}

export function useWorkbenchRuntime({
  ctx,
  api,
  detail,
  onDetail,
  state,
  update,
  mode,
  shouldOpenCodeProject,
}: UseWorkbenchRuntimeArgs) {
  const toast = useTxToast();
  const [error, setError] = useState<string | null>(null);
  const clearError = useCallback(() => setError(null), []);
  const fail = useCallback((reason: unknown) => setError(draftFailureMessage(reason)), []);
  const saved = useCallback((next: ObjectDetail) => {
    setError(null);
    onDetail(next);
  }, [onDetail]);
  const draft = useDraft(detail, api, saved, fail);

  const pageView: "work" | "results" = state.view === "results" ? "results" : "work";

  // All 3 Quant workbench pages default to collapsed Runs dock (`open = false`).
  const [runsOpen, setRunsOpen] = useState(false);
  usePanelBack(ctx, () => {
    if (!runsOpen) return false;
    setRunsOpen(false);
    return true;
  }, "section");
  useEffect(() => {
    setRunsOpen(false);
  }, [detail.id]);
  const toggleRuns = useCallback(() => setRunsOpen(open => !open), []);

  const panes = usePanes(state, update, mode);
  const [dataOpen, setDataOpen] = useState<false | DataPanel>(false);

  // Embedded CodeArea project state
  const [codeTree, setCodeTree] = useState(false);
  const [codeDirty, setCodeDirty] = useState(false);
  const [codeLine, setCodeLine] = useState<{ line: number; request: string } | undefined>(undefined);
  useEffect(() => setCodeDirty(false), [detail.id]);

  const needProject = shouldOpenCodeProject ? shouldOpenCodeProject(panes.codeOpen) : panes.codeOpen;
  const [devProjectId, setDevProjectId] = useState<string | null>(detail.developer?.projectId ?? null);
  useEffect(() => {
    setDevProjectId(detail.developer?.projectId ?? null);
    if (!needProject || detail.developer?.projectId || !detail.directory) return;
    let live = true;
    void developerClient(ctx)["projects.open"]({ directory: detail.directory, name: detail.name })
      .then(opened => { if (live) setDevProjectId(opened.projectId); }, reason => { if (live) fail(reason); });
    return () => { live = false; };
  }, [ctx, needProject, detail.id, detail.directory, detail.name, detail.developer?.projectId, fail]);

  const rootUri = detail.directory
    ? pathUri(detail.directory)
    : detail.entryUri ? detail.entryUri.slice(0, detail.entryUri.lastIndexOf("/")) : "";

  const panesRef = useRef(panes);
  panesRef.current = panes;
  const goLine = useCallback((_file: string | null | undefined, line: number) => {
    panesRef.current.showCode(true);
    setCodeLine({ line, request: String(Date.now()) });
  }, []);

  const [activeTask, setActiveTask] = useState<ActiveTaskState | null>(null);
  const notifyOrOpen = useRunCompletion(pageView, state.runId, update, toast);
  const { confirmRestore, restoreDialog } = useRunRestore();
  const [restored, setRestored] = useState<string | null>(null);

  return {
    toast,
    error,
    setError,
    clearError,
    fail,
    saved,
    draft,
    pageView,
    runsOpen,
    setRunsOpen,
    toggleRuns,
    panes,
    dataOpen,
    setDataOpen,
    devProjectId,
    codeTree,
    setCodeTree,
    codeDirty,
    setCodeDirty,
    codeLine,
    setCodeLine,
    goLine,
    rootUri,
    activeTask,
    setActiveTask,
    notifyOrOpen,
    confirmRestore,
    restoreDialog,
    restored,
    setRestored,
  };
}

export interface RunActionsClient {
  cancelRun(runId: string): Promise<unknown>;
  cancelTask(taskId: string): Promise<unknown>;
  annotate(runId: string, input: { starred?: boolean; note?: string }): Promise<unknown>;
  deleteRun(runId: string): Promise<unknown>;
  analyzeLookahead?(runId: string): Promise<Record<string, unknown>>;
}

export function useWorkbenchRunActions<R extends { id: string; starred: boolean; number: number; stage?: string | null; createdAt: number }>({
  runClient,
  activeRow,
  activeTask,
  setActiveTask,
  state,
  update,
  loadRuns,
  fail,
  toast,
  analyzeLookahead,
  onAfterLookahead,
}: {
  runClient: RunActionsClient;
  activeRow: R | null;
  activeTask: ActiveTaskState | null;
  setActiveTask(task: ActiveTaskState | null): void;
  state: ShellState;
  update(patch: Partial<ShellState>): void;
  loadRuns(): Promise<unknown>;
  fail(reason: unknown): void;
  toast: ReturnType<typeof useTxToast>;
  analyzeLookahead?(target: R): Promise<Record<string, unknown>>;
  onAfterLookahead?(row: R): void;
}) {
  const isRunning = activeRow !== null || activeTask !== null;
  const now = useRunClock(isRunning);
  const [checkingLookaheadId, setCheckingLookaheadId] = useState<string | null>(null);

  const stopActive = useCallback(() => {
    if (activeRow) void runClient.cancelRun(activeRow.id).then(() => loadRuns(), fail);
    else if (activeTask) void runClient.cancelTask(activeTask.taskId).then(() => setActiveTask(null), fail);
  }, [activeRow, activeTask, runClient, loadRuns, fail, setActiveTask]);

  const handleStar = useCallback((row: R) => {
    void runClient.annotate(row.id, { starred: !row.starred }).then(() => loadRuns(), fail);
  }, [runClient, loadRuns, fail]);

  const handleNote = useCallback((row: R, note: string) => {
    void runClient.annotate(row.id, { note }).then(() => loadRuns(), fail);
  }, [runClient, loadRuns, fail]);

  const handleDelete = useCallback((row: R) => {
    void runClient.deleteRun(row.id).then(() => {
      const patch: Partial<ShellState> = {};
      if (state.runId === row.id) {
        patch.runId = undefined;
        patch.runCell = undefined;
      }
      if (state.compareRunId === row.id) patch.compareRunId = undefined;
      if (Object.keys(patch).length > 0) update(patch);
      return loadRuns();
    }, fail);
  }, [runClient, state.runId, state.compareRunId, update, loadRuns, fail]);

  const handleCheckLookahead = useCallback(async (target: R) => {
    const runCheck = analyzeLookahead
      ? () => analyzeLookahead(target)
      : runClient.analyzeLookahead
        ? () => runClient.analyzeLookahead!(target.id)
        : null;
    if (!runCheck) return;
    setCheckingLookaheadId(target.id);
    try {
      const res = await runCheck();
      const status = String((res.data as { status?: string } | undefined)?.status ?? "completed");
      const leak = isLookaheadLeak({ status });
      toast({
        title: t("Code lookahead check: {status}", { status: leak ? t("leak detected") : status }),
        tone: leak ? "failed" : "info",
      });
      await loadRuns();
      onAfterLookahead?.(target);
    } catch (reason) {
      fail(reason);
    } finally {
      setCheckingLookaheadId(null);
    }
  }, [analyzeLookahead, runClient, toast, loadRuns, onAfterLookahead, fail]);

  return {
    isRunning,
    now,
    stopActive,
    handleStar,
    handleNote,
    handleDelete,
    checkingLookaheadId,
    handleCheckLookahead,
  };
}
