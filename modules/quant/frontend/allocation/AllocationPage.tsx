import { usePanelBack } from "@talyx/sdk";
import { DraftError } from "../shared/DraftError";
import { useProjection, useCompared } from "../shared/projection";
import { usePanes } from "../shared/panes";
import { DraftFields, draftFailureMessage, useDraft } from "../shared/draft";
import { useHistory } from "../shared/history";
import { t } from "../i18n";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ContractError, TxButton, TxFailure, TxIcon, TxSkeleton, useTxToast,
  type ModuleContext, type TxMenuItem,
} from "@talyx/sdk";
import { TxRunButton, TxRunProgress } from "../ui";
import {
  WorkbenchHead, dataChanged, dataDiffEntries, ModePicker, refDiffEntries, RunContext, reviewName,
  useRunCompletion, useRunIdentity, useRunRestore, type DiffEntry,
} from "../shared/Workbench";
import { DataSettingsChip, dateCaption, type DataPanel } from "../DataSettings";
import { CodeArea } from "../shared/CodeArea";
import { FirstRun, NoResultsYet, type FirstLine } from "../shared/FirstRun";
import { restoreNotice } from "../shared/restored";
import { elapsed } from "../shared/format";
import {
  openCommonCode, pathUri, runStageText, universeText,
  type Api, type ObjectDetail,
} from "../objects";
import { createClient as developerClient } from "../../../developer/public/ts/types";
import type { Axis } from "../../public/ts/types";
import type { ShellState } from "../QuantShell";
import {
  allocationApi, groupDisplay,
  DEFAULT_CAPABILITIES,
  extractAllocationMode,
  isActive,
  isAllocationLookaheadLeak,
  usable,
  type AllocationMode,
  type AllocationOptions,
  type AllocationRunRow,
  type AllocationTabId,
  type CostRow,
  type PoolRow,
  type StrategyLibraryCandidate,
  type WorkspaceStrategyCandidate,
} from "./api";
import { differsFrom } from "./differs";
import { buildAllocationParamsPatch, isFieldVisible, isMaxTurnoverDisabled } from "./settingsRules";
import {
  AllocationSettings,
  allocationFieldErrors,
  benchmarkSyntaxError,
  buildPoolRows,
  COVARIANCE_LABELS,
  FREQUENCY_LABELS,
  listValues,
  normalizeGroupCosts,
  OBJECTIVE_LABELS,
  PoolSheet,
  RISK_MEASURE_LABELS,
} from "./Settings";
import { AllocationRunsDock, AllocationWork } from "./Work";
import { AllocationResults } from "./Results";
import { allocationCellLabel, axisLabel, buildSweepAxisOptions, SweepDialog, SweepGrid } from "./SweepGrid";
import { PublishSheet } from "./PublishSheet";
import "./allocation.css";

const ALLOCATION_DIFF_LABELS: Record<string, string> = {
  pool: t("Pool"),
  costs: t("Costs"),
  currency: t("Currency"),
  objective: t("Objective"),
  lookback: t("Lookback"),
  frequency: t("Frequency"),
  covariance: t("Covariance"),
  ew_half_life: t("EW half-life"),
  min_weight: t("Min weight"),
  max_weight: t("Max weight"),
  group_limits: t("Group limits"),
  budget: t("Risk budget"),
  max_turnover: t("Turnover cap"),
  max_tracking: t("Tracking error"),
  min_return: t("Minimum return"),
  risk_cap: t("Risk cap"),
  risk_cap_measure: t("Risk cap measure"),
  risk_measure: t("Risk measure"),
  risk_aversion: t("Risk aversion"),
  benchmark: t("Benchmark"),
  capital: t("Capital"),
  long_cap: t("Long cap"),
  short_cap: t("Short cap"),
  net: t("Net exposure"),
  align: t("Calendar align"),
  expected_returns: t("Expected returns"),
  confidence: t("Confidence"),
  l1: "L1",
  l2: "L2",
  distance: t("Distance"),
  linkage: t("Linkage"),
  risk_free: t("Risk-free"),
  risk_free_pct: t("Risk-free rate"),
  cost_aware: t("Count trading costs in objective"),
};

function formatAllocValue(key: string, value: unknown): string {
  if (value == null || value === "") return "—";
  if (typeof value === "boolean") return value ? t("On") : t("Off");
  const str = String(value);
  if (key === "objective" && Object.hasOwn(OBJECTIVE_LABELS, str)) return OBJECTIVE_LABELS[str];
  if ((key === "risk_measure" || key === "risk_cap_measure") && Object.hasOwn(RISK_MEASURE_LABELS, str)) {
    return RISK_MEASURE_LABELS[str];
  }
  if (key === "covariance" && Object.hasOwn(COVARIANCE_LABELS, str)) return COVARIANCE_LABELS[str];
  if (key === "frequency" && Object.hasOwn(FREQUENCY_LABELS, str)) return FREQUENCY_LABELS[str];
  if (key === "risk_free") return str === "zero" ? t("Zero") : (str === "irx" || str === "tbill") ? t("T-bill (^IRX)") : t("Fixed");
  if (key === "align") {
    return str === "auto" ? t("Auto (weekly for cross-timezone)")
      : (str === "common" || str === "daily") ? t("Daily")
      : str === "weekly" ? t("Weekly (W-FRI)")
      : str === "monthly" ? t("Monthly") : str;
  }
  if (key === "expected_returns") {
    return str === "historical" ? t("Historical") : str === "shrunk" ? t("Shrunk") : str === "equilibrium" ? t("Equilibrium") : str;
  }
  if (key === "distance") {
    return str === "pearson" ? t("Pearson")
      : str === "kendall" ? t("Kendall")
      : str === "spearman" ? t("Spearman")
      : str === "covariance" ? t("Covariance")
      : str === "mutual_information" ? t("Mutual information") : str;
  }
  if (key === "linkage") {
    return str === "ward" ? t("Ward")
      : str === "single" ? t("Single")
      : str === "complete" ? t("Complete")
      : str === "average" ? t("Average") : str;
  }
  return str;
}

export function AllocationPage({
  ctx,
  api,
  detail,
  onDetail,
  state,
  update,
  title,
  menu,
  onOpenObject,
}: {
  ctx: ModuleContext;
  api: Api;
  detail: ObjectDetail;
  onDetail(detail: ObjectDetail): void;
  state: ShellState;
  update(patch: Partial<ShellState>): void;
  title: ReactNode;
  menu: TxMenuItem[];
  onOpenObject?(id: string): void;
}) {
  const aapi = useMemo(() => allocationApi(ctx), [ctx]);
  const toast = useTxToast();
  const [error, setError] = useState<string | null>(null);
  const fail = useCallback((reason: unknown) => setError(draftFailureMessage(reason)), []);
  const saved = useCallback((next: ObjectDetail) => {
    setError(null);
    onDetail(next);
  }, [onDetail]);
  const draft = useDraft(detail, api, saved, fail);

  const mode: AllocationMode = extractAllocationMode(detail);
  const data = detail.settings.data;
  const pageView: "work" | "results" = state.view === "results" ? "results" : "work";
  const activeTab: AllocationTabId = (state.tab as AllocationTabId | undefined) ?? "summary";

  // ── Pane layout ──
  const [runsOpen, setRunsOpen] = useState(false);
  usePanelBack(ctx, () => {
    if (!runsOpen) return false;
    setRunsOpen(false);
    return true;
  }, "section");
  const {deskRef, centerRef, dragging, setupWidth, codeRatio, runsHeight,
    dragSetup, dragCode, dragRuns, overlay, setupOpen, codeOpen, showSetup, showCode} = usePanes(state, update, mode);
  const [tree, setTree] = useState(false);

  // ── Options & 14-method capability matrix ──
  const [options, setOptions] = useState<AllocationOptions | null>(null);
  const optionsSeq = useRef(0);
  const loadOptions = useCallback(() => {
    const seq = ++optionsSeq.current;
    void aapi.readOptions(detail.id).then(
      res => { if (seq === optionsSeq.current) setOptions(res); },
      reason => { if (seq === optionsSeq.current) fail(reason); },
    );
  }, [aapi, detail.id, fail]);
  useEffect(() => { loadOptions(); }, [loadOptions, detail.version, mode]);
  const capabilities = options?.capabilities ?? DEFAULT_CAPABILITIES;

  // ── Local draft params + debounced persistence ──
  const [values, setValues] = useState<Record<string, unknown>>({ ...(detail.settings.params ?? {}) });
  const savedParamsRef = useRef<Record<string, unknown>>(detail.settings.params ?? {});
  useEffect(() => {
    if (draft.dirty) return;
    savedParamsRef.current = detail.settings.params;
    setValues({...detail.settings.params});
  }, [detail, draft]);

  const pool: PoolRow[] = useMemo(() => buildPoolRows(data, values.pool), [data, values.pool]);
  const costs: CostRow[] = useMemo(() => normalizeGroupCosts(pool, values.costs), [pool, values.costs]);
  const groupNames = useMemo(() => Array.from(new Set(pool.map(r => r.group || "Other"))), [pool]);
  const hasPool = pool.length > 0 || Boolean(data.list || data.listId || data.index || data.universe === "code");

  const commitParams = useCallback((next: Record<string, unknown>, immediate = false) => {
    const active = mode === "standard"
      ? Object.fromEntries(
          Object.entries(next).filter(([k]) =>
            !k.startsWith("__")
            && isFieldVisible(k, next, capabilities)
            && !(k === "max_turnover" && isMaxTurnoverDisabled(next, capabilities))),
        )
      : next;
    setValues(active);
    const benchStr = String(next.benchmark ?? "").trim();
    const patch = mode === "code" ? next : buildAllocationParamsPatch(next, savedParamsRef.current, capabilities);
    const benchError = benchStr ? benchmarkSyntaxError(benchStr) : null;
    const fieldError = mode === "standard" ? allocationFieldErrors(active, capabilities, groupNames).first : null;
    const budget = active.budget as {share: number | string}[] | undefined;
    const total = budget?.reduce((sum, row) => {
      const s = String(row.share ?? "").trim();
      return s === "" ? Number.NaN : sum + Number(s);
    }, 0);
    const budgetError = active.objective === "risk_budget" && budget?.length
      ? (total == null || !Number.isFinite(total)
        ? t("Enter a non-negative percentage for each group (must sum to 100%)")
        : Math.abs(total - 100) > 1e-6
          ? t("Risk budget shares sum to {sum}%, must be 100%", { sum: Number(total.toFixed(2)) })
          : null)
      : null;
    draft.change({params: patch}, benchError ?? fieldError ?? budgetError);
    if (immediate) void draft.flush().catch(fail);
  }, [draft, mode, capabilities, fail, groupNames]);

  const editValue = (name: string, value: unknown) => {
    commitParams({ ...values, [name]: value });
  };

  const handleSwitchMode = async (nextMode: AllocationMode) => {
    if (nextMode === mode) return;
    setError(null);
    try {
      await draft.transform(base => api.settings(base, {mode: nextMode}));
    } catch (reason) {
      fail(reason);
    }
  };

  // ── Developer project registration for Code mode ──
  const [devProjectId, setDevProjectId] = useState<string | null>(detail.developer?.projectId ?? null);
  const [codeLine, setCodeLine] = useState<{ line: number; request: string } | undefined>(undefined);
  const [codeDirty, setCodeDirty] = useState(false);
  useEffect(() => setCodeDirty(false), [detail.id]);
  useEffect(() => {
    setDevProjectId(detail.developer?.projectId ?? null);
    if (mode !== "code" || detail.developer?.projectId || !detail.directory) return;
    let live = true;
    void developerClient(ctx)["projects.open"]({ directory: detail.directory, name: detail.name })
      .then(opened => { if (live) setDevProjectId(opened.projectId); }, reason => { if (live) fail(reason); });
    return () => { live = false; };
  }, [ctx, mode, detail.id, detail.directory, detail.name, detail.developer?.projectId]);

  // ── PoolSheet, Strategy Snapshots & Workspace Strategies ──
  const [poolOpen, setPoolOpen] = useState(false);
  const [snapshots, setSnapshots] = useState<StrategyLibraryCandidate[] | null>(null);
  const [workspaceStrategies, setWorkspaceStrategies] = useState<WorkspaceStrategyCandidate[] | null>(null);
  const snapshotRequest = useRef(0);
  const wsRequest = useRef(0);
  const loadSnapshots = useCallback(() => {
    const request = ++snapshotRequest.current;
    void aapi.listStrategySnapshots().then(
      rows => { if (snapshotRequest.current === request) setSnapshots(rows); },
      reason => { if (snapshotRequest.current === request) fail(reason); },
    );
  }, [aapi, fail]);
  const loadWorkspaceStrategies = useCallback(() => {
    const request = ++wsRequest.current;
    void aapi.listWorkspaceStrategies().then(
      rows => { if (wsRequest.current === request) setWorkspaceStrategies(rows); },
      reason => { if (wsRequest.current === request) fail(reason); },
    );
  }, [aapi, fail]);

  // ── Runs list, active run, selected run & sweep data ──
  const [activeTask, setActiveTask] = useState<{ taskId: string; stage: string; pct: number | null; startedAt: number } | null>(null);
  const {runs, list, selected, compareRow, loadRuns} = useHistory(
    ctx, detail.id, state, aapi.runs, row => usable(row) && row.runKind === "single", fail);
  const activeRow = list.find(isActive) ?? null;

  const summary = useProjection(selected ? selected.id + ":" + selected.state : "",
    () => aapi.runSummary(selected!.id), value => isActive(value));
  const runSummary = summary.value;
  const finished = runSummary?.state === "completed" ? runSummary : null;
  const [pickedDate, setPickedDate] = useState<string | null>(null);
  useEffect(() => {setPickedDate(null);}, [selected?.id]);
  const sweep = useProjection(finished?.runKind === "sweep" ? finished.id : "", signal => aapi.sweepData(finished!.id, signal));
  const sweepData = sweep.value;
  const selectedCell = selected?.runKind === "sweep" && selected.id === state.runId ? state.runCell ?? null : null;
  const cellRow = sweepData?.cells.find(row => row.cell === selectedCell);
  const cellTitle = cellRow && sweepData ? allocationCellLabel(sweepData, cellRow) : undefined;
  const [gridRun, setGridRun] = useState<string | null>(null);
  const showCell = pageView === "results" && finished && gridRun !== finished.id && cellRow?.state === "completed";
  const cellResults = useProjection(showCell ? JSON.stringify([finished.id, cellRow.cell]) : "",
    signal => aapi.results(finished!.id, undefined, signal, cellRow!.cell));
  const {bundle, compareBundle, error: readError} = useCompared(finished?.runKind === "sweep" ? undefined : finished?.id,
    compareRow?.id, aapi.results);
  const bundleErr = summary.error ?? sweep.error ?? readError ?? cellResults.error;

  const frozen = bundle?.sections.settings?.settings;
  const reportPool = (frozen?.pool as PoolRow[] | undefined) ?? [];
  const reportCosts = (frozen?.costs as CostRow[] | undefined) ?? [];

  const runIdentity = useRunIdentity(ctx, finished?.id, finished?.projectDigest);
  const compareSourceSettings = useMemo(() => {
    if (bundle && bundle.runId === selected?.id) return bundle.inputSettings;
    if (cellResults.value && finished && finished.id === selected?.id) return cellResults.value.inputSettings;
    if (finished && finished.id === selected?.id) return finished.settings;
    return null;
  }, [bundle, cellResults.value, finished, selected?.id]);

  const changed = useMemo(() => {
    if (!compareSourceSettings) return new Set<string>();
    const base = compareSourceSettings.params ?? {};
    const originalPool = buildPoolRows(compareSourceSettings.data ?? {}, base.pool);
    return differsFrom(
      { ...values, pool, costs },
      { ...base, pool: originalPool, costs: normalizeGroupCosts(originalPool, base.costs) },
      mode === "standard" ? capabilities : undefined,
    );
  }, [values, pool, costs, compareSourceSettings, mode, capabilities]);

  const diffItems = useMemo<DiffEntry[]>(() => {
    if (!finished || finished.id !== selected?.id) return [];
    const out: DiffEntry[] = [];
    const runMode: AllocationMode = compareSourceSettings?.mode ?? finished.settings.mode ?? "standard";
    if (mode !== runMode) {
      out.push({
        label: t("Mode"),
        before: runMode === "code" ? t("Code") : t("Standard"),
        after: mode === "code" ? t("Code") : t("Standard"),
      });
    }
    const baseParams = compareSourceSettings?.params ?? {};
    for (const key of changed) {
      const label = Object.hasOwn(ALLOCATION_DIFF_LABELS, key) ? ALLOCATION_DIFF_LABELS[key] : axisLabel(key);
      if (key === "pool" || key === "costs" || key === "group_limits" || key === "budget") {
        out.push({ label, detail: t("Setting changed") });
      } else {
        out.push({ label, before: formatAllocValue(key, baseParams[key]), after: formatAllocValue(key, values[key]) });
      }
    }
    out.push(...dataDiffEntries(data, compareSourceSettings?.data ?? finished.settings.data));
    out.push(...refDiffEntries(detail.refs, detail.libraryInputs, runIdentity?.bindings));
    if (mode === "code") {
      const runDigest = runIdentity?.projectDigest ?? finished.projectDigest;
      if (codeDirty || (detail.projectDigest && runDigest && detail.projectDigest !== runDigest)) {
        out.push({ label: t("Code"), detail: t("Project files changed") });
      }
    }
    return out;
  }, [finished, selected?.id, compareSourceSettings, mode, changed, values, data, detail.refs, detail.libraryInputs, detail.projectDigest, runIdentity, codeDirty]);
  const extraChangedCount = Math.max(0, diffItems.length - changed.size);

  // ── Inline comma-lists & 2D Sweep ──
  const [lists, setLists] = useState<Record<string, string>>({});
  const [sweepOpen, setSweepOpen] = useState(false);
  useEffect(() => setLists({}), [detail.id]);
  const setList = (name: string, text: string | undefined) =>
    setLists(curr => {
      const next = { ...curr };
      if (text === undefined) delete next[name];
      else next[name] = text;
      return next;
    });
  const inlineAxes = Object.entries(lists)
    .map(([name, text]) => ({ name, values: listValues(text) }))
    .filter(a => a.values.length >= 2);
  const inlineCount = inlineAxes.reduce((acc, a) => acc * a.values.length, 1);

  // ── Start single / 2D sweep ──
  const notifyOrOpen = useRunCompletion(pageView, state.runId, update, toast);
  const [dataOpen, setDataOpen] = useState<false | DataPanel>(false);
  const [now, setNow] = useState(Date.now());
  const isRunning = activeRow !== null || activeTask !== null;
  useEffect(() => {
    if (!isRunning) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [isRunning]);

  const startSingleRun = async () => {
    if (isRunning) return;
    if (!hasPool) { setPoolOpen(true); return; }
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      await draft.flush();
      const { taskId, done } = await aapi.startSingle(detail.id, p => {
        setActiveTask(prev => ({ taskId: p.taskId ?? prev?.taskId ?? "", stage: runStageText(p.stage), pct: p.pct ?? null, startedAt }));
      });
      setActiveTask({ taskId, stage: t("Running allocation"), pct: null, startedAt });
      void loadRuns();
      const result = await done;
      const runId = String((result as { runId?: string; id?: string })?.runId ?? (result as { id?: string })?.id ?? "");
      const runNumber = typeof (result as { number?: unknown })?.number === "number" ? (result as { number: number }).number : undefined;
      await loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      fail(reason);
      await loadRuns();
    } finally {
      setActiveTask(null);
    }
  };

  const startSweepRun = async (axes: { name: string; values: (string | number)[] }[]) => {
    if (isRunning) return;
    if (!hasPool) { setPoolOpen(true); return; }
    if (!axes.length || axes.length > 2) { setError(t("A sweep accepts 1 or 2 parameter axes")); return; }
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      await draft.flush();
      const { taskId, done } = await aapi.startSweep(detail.id, axes as [Axis, ...Axis[]], p => {
        setActiveTask(prev => ({
          taskId: p.taskId ?? prev?.taskId ?? "",
          stage: p.stage === "sweep" && p.done != null && p.total != null
            ? t("Sweep {done}/{total}", { done: p.done, total: p.total }) : runStageText(p.stage),
          pct: p.pct ?? null,
          startedAt,
        }));
      });
      setActiveTask({ taskId, stage: t("Running sweep"), pct: null, startedAt });
      setLists({});
      void loadRuns();
      const result = await done;
      const runId = String((result as { runId?: string; id?: string })?.runId ?? (result as { id?: string })?.id ?? "");
      const runNumber = typeof (result as { number?: unknown })?.number === "number" ? (result as { number: number }).number : undefined;
      await loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      fail(reason);
      await loadRuns();
    } finally {
      setActiveTask(null);
    }
  };

  const handlePrimaryRun = () => {
    if (inlineAxes.length > 0) void startSweepRun(inlineAxes);
    else void startSingleRun();
  };

  const stopActive = () => {
    if (activeRow) void aapi.cancelRun(activeRow.id).then(() => loadRuns(), fail);
    else if (activeTask) void aapi.cancelTask(activeTask.taskId).then(() => setActiveTask(null), fail);
  };

  // ── Lookahead, Apply, Publish ──
  const [checkingLookaheadId, setCheckingLookaheadId] = useState<string | null>(null);
  const handleCheckLookahead = async (target: AllocationRunRow) => {
    setCheckingLookaheadId(target.id);
    try {
      const res = await aapi.analyzeLookahead(target.id);
      const status = String((res.data as { status?: string } | undefined)?.status ?? "completed");
      toast({
        title: t("Code lookahead check: {status}", { status: isAllocationLookaheadLeak({ status }) ? t("leak detected") : status }),
        tone: isAllocationLookaheadLeak({ status }) ? "failed" : "info",
      });
      await loadRuns();
      if (selected?.id === target.id) summary.load();
    } catch (reason) {
      fail(reason);
    } finally {
      setCheckingLookaheadId(null);
    }
  };

  const {confirmRestore, restoreDialog} = useRunRestore();
  const [restored, setRestored] = useState<string | null>(null);
  const handleApplyRun = (target: AllocationRunRow, cell?: number | null) => {
    const targetRow = cell != null ? sweepData?.cells.find(item => item.cell === cell) : undefined;
    const combo = targetRow && sweepData ? allocationCellLabel(sweepData, targetRow) : (cell != null ? cellTitle : undefined);
    confirmRestore(reviewName(detail.name, target.number, combo), async () => {
      try {
        const res = await draft.apply(target.id, cell);
        update({view: "work"});
        const note = restoreNotice(res as { commonCodeDiff?: string[] });
        setRestored(note || (combo
          ? t("Applied {combination} settings", { combination: combo })
          : cell != null
            ? t("Applied combination #{cell} settings", { cell })
            : t("Applied run settings")));
      } catch (reason) {
        fail(reason);
      }
    });
  };

  const [publishOpen, setPublishOpen] = useState(false);
  const [publishBusy, setPublishBusy] = useState(false);
  const [publishError, setPublishError] = useState<string | null>(null);
  const [conflictStrategies, setConflictStrategies] = useState<{ objectId?: string; name: string }[]>([]);
  useEffect(() => {
    setPublishOpen(false);
    setPublishError(null);
    setConflictStrategies([]);
  }, [selected?.id, selectedCell]);
  const unpublishedInRun = useMemo(() => {
    const seen = new Set<string>();
    const out: { objectId?: string; name: string }[] = [];
    for (const row of reportPool) {
      if (row.strategyObjectId && !row.versionId && !seen.has(row.strategyObjectId)) {
        seen.add(row.strategyObjectId);
        out.push({ objectId: row.strategyObjectId, name: row.name || row.ticker || row.strategyObjectId });
      }
    }
    for (const item of conflictStrategies) {
      const key = item.objectId ?? item.name;
      if (!seen.has(key)) {
        seen.add(key);
        out.push(item);
      }
    }
    return out;
  }, [reportPool, conflictStrategies]);
  const publishable = usable(selected) && (selected?.runKind === "single" ||
    sweepData?.cells.some(cell => cell.cell === selectedCell && cell.state === "completed"));
  const handlePublish = async (name: string, note: string) => {
    if (!selected || !publishable) return;
    setPublishBusy(true);
    setPublishError(null);
    try {
      const res = await aapi.publishSnapshot(selected.id, name, note || undefined, selected.runKind === "sweep" ? selectedCell : null);
      setPublishOpen(false);
      setConflictStrategies([]);
      toast({ title: t("Published {name} v{version}", { name: res.name, version: res.version }), tone: "info" });
      await loadRuns();
    } catch (reason) {
      if (reason instanceof ContractError && reason.code === "conflict") {
        const details = reason.value.details as { unpublishedStrategies?: ({ objectId?: string; name?: string } | string)[] } | undefined;
        if (Array.isArray(details?.unpublishedStrategies) && details.unpublishedStrategies.length > 0) {
          setConflictStrategies(
            details.unpublishedStrategies.map(item =>
              typeof item === "string"
                ? { name: item }
                : { objectId: item.objectId, name: item.name || item.objectId || t("Strategy") },
            ),
          );
        }
      }
      setPublishError(draftFailureMessage(reason));
    } finally {
      setPublishBusy(false);
    }
  };

  const rootUri = detail.directory
    ? pathUri(detail.directory)
    : detail.entryUri ? detail.entryUri.slice(0, detail.entryUri.lastIndexOf("/")) : "";

  const sweepAxisNames = mode === "code"
    ? ["lookback", "frequency", "align", ...(options?.parameters ?? []).filter(p => ["int", "float", "choice"].includes(p.type)).map(p => p.name)]
    : buildSweepAxisOptions(groupNames, values);

  const poolLabel = pool.length ? pool.slice(0, 3).map(row =>
    (row.name || row.ticker) + (row.version != null ? " v" + row.version : "")).join(", ")
    + (pool.length > 3 ? " · " + t("{count} items", {count: pool.length}) : "") : universeText(data, null) ?? t("Add assets or strategies");
  const firstLines: FirstLine[] = [
    {label: t("Pool"), value: poolLabel, missing: !hasPool, onClick: () => setPoolOpen(true)},
    {label: t("Period"), value: dateCaption(data) || t("Set data"), missing: !(data.since && data.until), onClick: () => setDataOpen("date")},
    {label: t("Objective"), value: mode === "code" ? t("Custom code") : OBJECTIVE_LABELS[String(values.objective ?? "min_risk")]},
  ];
  if (costs.length) firstLines.push({label: t("Costs"), value: costs.map(row => groupDisplay(row.group) + " " + row.bps + " " + t("bps")).join(" · "), onClick: () => setPoolOpen(true)});
  if (values.min_weight != null || values.max_weight != null) firstLines.push({
    label: t("Min / max weight"), value: [values.min_weight ?? "—", values.max_weight ?? "—"].join(" – "),
  });

  const runBlocked = !hasPool ? t("Add assets or strategy snapshots to the pool first") : null;
  const menuItems: TxMenuItem[] = [
    ...(selected && usable(selected) && selected.runKind === "single"
      ? [{ id: "apply", label: t("Apply run settings"), icon: "refresh" as const, onSelect: () => void handleApplyRun(selected) }]
      : []),
    { id: "common", label: t("Open common code"), icon: "folder", onSelect: () => void openCommonCode(ctx, api).catch(fail) },
    ...menu,
  ];

  return (
    <div
      className="qx-page fx-page al-page"
      onKeyDownCapture={event => {
        if (pageView === "work" && event.currentTarget.contains(event.target as Node) && event.key === "Enter" && (event.ctrlKey || event.metaKey) && !isRunning && hasPool) {
          event.preventDefault();
          if (event.target instanceof HTMLInputElement) event.target.blur();
          event.stopPropagation();
          handlePrimaryRun();
        }
      }}
    >
      <DraftFields draft={draft} reveal={() => showSetup(true)}>
      <WorkbenchHead title={title} view={pageView} onView={view => {setGridRun(null); update({view});}}
        actions={t("Allocation actions")} menu={menuItems}
        runs={{open: runsOpen, toggle: () => setRunsOpen(!runsOpen)}}
        setup={{open: setupOpen, toggle: () => showSetup(!setupOpen)}}
        code={mode === "code" ? {open: codeOpen, toggle: () => showCode(!codeOpen)} : undefined}
        mode={<ModePicker
            label={t("Allocation mode")}
            value={mode}
            options={[{ value: "standard", label: t("Standard") }, { value: "code", label: t("Code") }]}
            onChange={next => void handleSwitchMode(next as AllocationMode)}
          />}
        progress={isRunning && <TxRunProgress
              run={activeRow ? `#${activeRow.number}` : t("Run")}
              stage={activeTask?.stage ?? t("Running")}
              value={activeTask?.pct ?? null}
              elapsed={elapsed((now - (activeRow?.createdAt ?? activeTask?.startedAt ?? now)) / 1000)}
              onStop={stopActive}
            />}
        run={<TxRunButton
              label={inlineAxes.length > 0 ? t("Sweep {count}", { count: inlineCount }) : t("Run backtest")}
              kinds={[
                { id: "single", label: t("Run backtest"), disabled: !hasPool, reason: runBlocked ?? undefined, current: inlineAxes.length === 0 },
                { id: "sweep", label: t("Run 2D sweep…"), disabled: !hasPool, reason: runBlocked ?? undefined, current: inlineAxes.length > 0 },
              ]}
              onRun={handlePrimaryRun}
              onKind={id => {
                if (!hasPool) { setPoolOpen(true); return; }
                if (id === "sweep") setSweepOpen(true);
                else void startSingleRun();
              }}
              disabled={!hasPool}
              title={runBlocked ?? t("Run backtest (Ctrl+Enter)")}
            />}
        publish={publishable ? () => setPublishOpen(true) : undefined}
      >
        <TxButton variant="quiet" size="sm" onClick={() => setPoolOpen(true)} title={poolLabel}>
          <TxIcon name="layers" />{t("Pool")}{pool.length ? " " + pool.length : ""}
        </TxButton>
        <DataSettingsChip objectId={detail.id} draft={draft}
            ctx={ctx}
            api={api}
            kind="allocation"
            data={data}
            defaults={null}
            defaultsError={null}
            boundary={null}
            open={dataOpen}
            onOpenChange={setDataOpen}
            onSave={async next => saved(await draft.save({data: next}))}
          />
      </WorkbenchHead>

      {restored && (
        <div className="qx-note2 qx-restored-bar" role="status">
          <span>{restored}</span>
          <span className="tx-spacer" />
          <TxButton size="sm" variant="quiet" onClick={() => setRestored(null)}>{t("Dismiss")}</TxButton>
        </div>
      )}
      {error && <DraftError draft={draft} message={error} reset={() => setError(null)} fail={fail}/>}

      {/* Main layout: Left Setup | Center (Work/Results/Sweep + Runs dock) | Right CodeArea (in Code mode) */}
      <div className="qx-desk" ref={deskRef} data-overlay={overlay ? "" : undefined}>
        <aside hidden={!setupOpen} className="qx-setup-pane" aria-label={t("Allocation setup")} style={{ width: dragging?.setup ?? setupWidth }}>
              <AllocationSettings
                mode={mode}
                values={values}
                pool={pool}
                poolSummary={universeText(data, null)}
                capabilities={capabilities}
                changed={changed}
                extraChangedCount={extraChangedCount}
                runLabel={runSummary ? `#${runSummary.number}` : null}
                codeParameters={options?.parameters ?? detail.parameters}
                codeErrors={options?.codeErrors ?? detail.errors}
                lists={lists}
                onList={setList}
                onValue={editValue}
                onRevert={() => {
                  const baseSettings = compareSourceSettings ?? runSummary?.settings;
                  if (!baseSettings) return;
                  const nextParams = baseSettings.params ? { ...baseSettings.params } : undefined;
                  const nextData = baseSettings.data && dataChanged(data, baseSettings.data) ? baseSettings.data : undefined;
                  if (nextParams) setValues(nextParams);
                  if (nextParams || nextData) {
                    void draft.save({
                      ...(nextParams ? { params: nextParams } : {}),
                      ...(nextData ? { data: nextData } : {}),
                    }).then(saved, fail);
                  }
                }}
                onEditPool={() => setPoolOpen(true)}
                onOpenCommonCode={() => void openCommonCode(ctx, api).catch(fail)}
                onCodeErrorLine={(_file, line) => {showCode(true); setCodeLine({ line, request: String(Date.now()) });}}
              />
            </aside>
          {setupOpen && <div className="fx-vsplit" role="separator" aria-label={t("Resize setup")} onPointerDown={dragSetup} />}

        <div className="qx-center" ref={centerRef}>
          {selected && <RunContext run={selected} runs={list} data={runSummary?.settings.data} until={runSummary?.resolvedUntil}
            changed={pageView === "work" && !!finished && diffItems.length > 0}
            diffs={pageView === "work" && finished ? diffItems : []}
            comparison={compareRow} onSelect={runId => update({runId})} onCompare={compareRunId => update({compareRunId})}
            comparable={row => usable(row) && row.runKind === "single"} extra={cellTitle} />}
          <div className="qx-canvas">
            {selected?.state === "failed" ? (
              <div className="al-pad">
                <TxFailure
                  title={t("Allocation run #{number} failed", { number: selected.number })}
                  message={selected.message ?? runSummary?.message ?? t("Optimization failed")}
                />
              </div>
            ) : bundleErr ? (
              <div className="al-pad">
                <TxFailure title={t("Could not read allocation results")} message={bundleErr} />
              </div>
            ) : showCell ? (
              <>
                <div className="al-inline-notice"><TxButton size="sm" variant="quiet" onClick={() => setGridRun(finished.id)}>
                  <TxIcon name="arrow-left" />{t("Combinations")}
                </TxButton></div>
                {cellResults.value ? <AllocationResults
                  key={finished.id + ":" + cellRow.cell} aapi={aapi} bundle={cellResults.value} cell={cellRow.cell}
                  readOnly compareBundle={null} activeTab={activeTab} onTab={tab => update({tab})}
                  pool={(cellResults.value.sections.settings?.settings?.pool as PoolRow[] | undefined) ?? []}
                /> : <TxSkeleton width="60%" />}
              </>
            ) : selected?.runKind === "sweep" && sweepData ? (
              <div className="al-work-scroll">
                <SweepGrid
                  sweep={sweepData}
                  selectedCell={selectedCell}
                  onSelectCell={cell => {
                    update({runId: selected.id, runCell: cell});
                    if (sweepData.cells.find(row => row.cell === cell)?.state === "completed") void aapi.selectSweepCell(selected.id, cell).catch(fail);
                  }}
                  onReport={cell => {setGridRun(null); update({runId: selected.id, runCell: cell, view: "results"});}}
                  onApplyCell={cell => void handleApplyRun(selected, cell)}
                />
              </div>
            ) : pageView === "results" ? (
              selected && usable(selected) && selected.runKind === "single" ? (
                bundle && bundle.runId === selected.id ? (
                  <AllocationResults
                    aapi={aapi}
                    bundle={bundle}
                    compareBundle={compareBundle}
                    compareNumber={compareRow?.number}
                    key={bundle.runId}
                    pool={reportPool}
                    activeTab={activeTab}
                    onTab={next => update({ tab: next })}
                    onPickPeriod={date => { setPickedDate(date); update({ view: "work" }); }}
                  />
                ) : (
                  <div className="al-pad"><TxSkeleton width="60%" /></div>
                )
              ) : (
                <NoResultsYet lines={firstLines} toWork={() => update({ view: "work" })} />
              )
            ) : selected === null && runs !== null ? (
              <FirstRun title={t("Assets and constraints")} lines={firstLines} />
            ) : (
              <AllocationWork
                run={runSummary}
                bundle={bundle && bundle.runId === selected?.id ? bundle : null}
                compareBundle={compareBundle}
                compareNumber={compareRow?.number}
                pool={reportPool}
                costs={reportCosts}
                capital={frozen?.capital == null ? null : Number(frozen.capital)}
                currency={String(frozen?.currency ?? "")}
                pickedDate={pickedDate}
                onPickDate={setPickedDate}
                onOpenTab={tab => update({ view: "results", tab })}
              />
            )}
          </div>

          {runsOpen && (
            <>
              <div className="fx-hgut" role="separator" aria-label={t("Resize runs")} onPointerDown={dragRuns} />
              <div className="qx-runs-dock-wrap" style={{ height: dragging?.runs ?? runsHeight }}>
                <AllocationRunsDock
                  runs={list}
                  selectedId={selected?.id ?? null}
                  compareId={compareRow?.id ?? null}
                  isCodeMode={runSummary?.settings.mode === "code"}
                  checkingLookaheadId={checkingLookaheadId}
                  onSelect={runId => update({ runId })}
                  onCompare={compareRunId => update({ compareRunId })}
                  onStar={row => void aapi.annotate(row.id, { starred: !row.starred }).then(() => loadRuns(), fail)}
                  onNote={(row, note) => void aapi.annotate(row.id, { note }).then(() => loadRuns(), fail)}
                  onApply={row => void handleApplyRun(row)}
                  onDelete={row => void aapi.deleteRun(row.id).then(() => {
                    if (state.runId === row.id) update({ runId: undefined });
                    if (state.compareRunId === row.id) update({ compareRunId: undefined });
                    return loadRuns();
                  }, fail)}
                  onCheckLookahead={row => void handleCheckLookahead(row)}
                  onClose={() => setRunsOpen(false)}
                />
              </div>
            </>
          )}
        </div>

        {/* Free-function Code mode automatically opens embedded developer.project_editor */}
        {mode === "code" && (
          <>
            {codeOpen && <div className="fx-vsplit" role="separator" aria-label={t("Resize code")} onPointerDown={dragCode} />}
            <div hidden={!codeOpen} className="fx-code qx-code-pane" style={{ flexBasis: `${Math.round((dragging?.code ?? codeRatio) * 100)}%` }}>
              <CodeArea
                ctx={ctx}
                projectId={devProjectId}
                rootUri={rootUri}
                treeTitle={detail.name}
                entryUri={detail.entryUri}
                line={codeLine?.line}
                request={codeLine?.request}
                tree={tree}
                onTree={setTree}
                onHide={() => showCode(false)}
                onOpenDeveloper={() => void ctx.platform.panels.openTarget({ module: "developer", panelType: "main", objectId: `file:${detail.entryUri}` }).catch(fail)}
                onChanged={change => {
                  setCodeDirty(change.dirty);
                  if (!change.dirty) {
                    loadOptions();
                    void api.read(detail.id).then(saved, fail);
                  }
                }}
              />
            </div>
          </>
        )}
      </div>

      {/* PoolSheet dialog */}
      <PoolSheet
        ctx={ctx}
        open={poolOpen}
        pool={pool}
        costs={costs}
        snapshots={snapshots}
        workspaceStrategies={workspaceStrategies}
        onClose={() => setPoolOpen(false)}
        onLoadSnapshots={loadSnapshots}
        onLoadWorkspaceStrategies={loadWorkspaceStrategies}
        data={data} values={values} api={api} draft={draft} objectId={detail.id}
        onApply={(nextData, nextPool, nextCosts, extra, universeCode) => draft.save({
          data: nextData, params: {...values, ...extra, pool: nextPool, costs: nextCosts},
          ...(universeCode !== undefined ? {universeCode} : {}),
        }).then(saved)}
      />

      {/* 2D Sweep dialog (zero @costMultiple) */}
      <SweepDialog
        key={sweepAxisNames.join("|")}
        open={sweepOpen}
        names={sweepAxisNames}
        onCancel={() => setSweepOpen(false)}
        onStart={axes => {
          setSweepOpen(false);
          void startSweepRun(axes);
        }}
      />

      {/* Publish immutable allocation snapshot dialog */}
      <PublishSheet
        open={publishOpen}
        defaultName={detail.name}
        source={[selected && "#" + selected.number, cellTitle, finished?.settings.data?.since, finished?.resolvedUntil].filter(Boolean).join(" · ")}
        busy={publishBusy}
        unpublishedStrategies={unpublishedInRun}
        error={publishError}
        onOpenStrategy={onOpenObject}
        onClose={() => { setPublishOpen(false); setPublishError(null); }}
        onPublish={(name, note) => void handlePublish(name, note)}
      />
      {restoreDialog}
    </DraftFields>
    </div>
  );
}
