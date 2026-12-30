import { useProjection, useCompared } from "../shared/projection";
import { draftFailureMessage } from "../shared/draft";
import { useHistory } from "../shared/history";
import { t } from "../i18n";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ContractError, formatShortcut, TxButton, TxFailure, TxIcon, TxSkeleton,
  type ModuleContext, type TxMenuItem,
} from "@talyx/sdk";
import { TxRunButton, TxRunProgress } from "../ui";
import {
  WorkbenchHead, dataChanged, dataDiffEntries, ModePicker, refDiffEntries, RunContext, reviewName,
  useRunIdentity, type DiffEntry,
} from "../shared/Workbench";
import { WorkbenchDesk } from "../shared/WorkbenchDesk";
import { useWorkbenchRunActions, useWorkbenchRuntime } from "../shared/useWorkbenchRuntime";
import { RunsDock, type RunsDockColumn } from "../shared/RunsDock";
import { DataSettingsChip, dateCaption } from "../DataSettings";
import { PrecheckDialogs, type RunPrecheckOverrides } from "../shared/PrecheckDialogs";
import { useRunPrecheck } from "../shared/useRunPrecheck";
import { CodeArea } from "../shared/CodeArea";
import { FirstRun, NoResultsYet, type FirstLine } from "../shared/FirstRun";
import { restoreNotice } from "../shared/restored";
import { elapsed, nf, pc, pct, toneClass } from "../shared/format";
import {
  openCommonCode, runStageText, universeText,
  type Api, type ObjectDetail,
} from "../objects";
import type { Axis } from "../../public/ts/types";
import type { ShellState } from "../QuantShell";
import {
  allocationApi, groupDisplay,
  DEFAULT_CAPABILITIES,
  DEFAULTS,
  extractAllocationMode,
  isActive,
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
  computeAllocationPoolEligibility,
  COVARIANCE_LABELS,
  FREQUENCY_LABELS,
  listValues,
  normalizeGroupCosts,
  OBJECTIVE_LABELS,
  PoolSheet,
  RISK_MEASURE_LABELS,
} from "./Settings";
import { AllocationWork } from "./Work";
import { AllocationResults } from "./Results";
import { allocationCellLabel, axisLabel, buildSweepAxisOptions, SweepDialog, SweepGrid } from "./SweepGrid";
import { PublishSheet } from "./PublishSheet";
import "./allocation.css";

const ALLOCATION_RUN_COLUMNS: RunsDockColumn<AllocationRunRow>[] = [
  {
    key: "cagr",
    header: "CAGR",
    cellClassName: row => toneClass(row.runKind === "sweep" ? row.metrics?.bestCagr : row.metrics?.cagr),
    render: row => {
      const value = row.runKind === "sweep" ? row.metrics?.bestCagr : row.metrics?.cagr;
      return value != null ? pc(value, 2) : "—";
    },
  },
  {
    key: "vol",
    header: t("Volatility"),
    render: row => (row.metrics?.vol != null ? pct(row.metrics.vol, 2) : "—"),
  },
  {
    key: "sharpe",
    header: t("Sharpe"),
    render: row => {
      const value = row.runKind === "sweep" ? row.metrics?.bestSharpe : row.metrics?.sharpe;
      return value != null ? nf(value, 2) : "—";
    },
  },
  {
    key: "maxDrawdown",
    header: t("Max DD"),
    render: row => (row.metrics?.maxDrawdown != null ? pc(row.metrics.maxDrawdown, 1) : "—"),
  },
  {
    key: "turnover",
    header: t("Turnover"),
    render: row => (row.metrics?.turnover != null ? pct(row.metrics.turnover, 0) : "—"),
  },
];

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
  borrow_pct: t("Short borrow rate (%/yr)"),
  margin_interest_pct: t("Margin interest (%/yr)"),
  include_funding: t("Include perpetual funding"),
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

function effectiveAllocParamValue(key: string, value: unknown, params: Record<string, unknown>): unknown {
  if (value !== undefined) return value;
  if (key === "borrow_pct") {
    return Number(params.short_cap ?? 0) > 0 ? DEFAULTS.borrow_pct : 0;
  }
  if (key === "margin_interest_pct") {
    const longCap = params.long_cap === "" || params.long_cap == null ? Number(DEFAULTS.long_cap) : Number(params.long_cap);
    const netVal = params.net === "" || params.net == null ? Number(DEFAULTS.net) : Number(params.net);
    return (Number.isFinite(longCap) && longCap > 100) || (Number.isFinite(netVal) && netVal > 100)
      ? DEFAULTS.margin_interest_pct
      : 0;
  }
  return (DEFAULTS as Record<string, unknown>)[key];
}

function formatAllocValue(key: string, value: unknown): string {
  if (value == null || value === "") return "—";
  if (typeof value === "boolean") return value ? t("On") : t("Off");
  const str = String(value);
  if (key === "borrow_pct" || key === "margin_interest_pct") return `${str}${t("%/yr")}`;
  if (key === "objective" && Object.hasOwn(OBJECTIVE_LABELS, str)) return OBJECTIVE_LABELS[str];
  if ((key === "risk_measure" || key === "risk_cap_measure") && Object.hasOwn(RISK_MEASURE_LABELS, str)) {
    return RISK_MEASURE_LABELS[str];
  }
  if (key === "covariance" && Object.hasOwn(COVARIANCE_LABELS, str)) return COVARIANCE_LABELS[str];
  if (key === "frequency" && Object.hasOwn(FREQUENCY_LABELS, str)) return FREQUENCY_LABELS[str];
  if (key === "risk_free") return str === "zero" ? t("Zero") : (str === "irx" || str === "tbill") ? t("USD 13-week T-bill (^IRX)") : t("Fixed");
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
  const mode: AllocationMode = extractAllocationMode(detail);
  const data = detail.settings.data;
  const activeTab: AllocationTabId = (state.tab as AllocationTabId | undefined) ?? "summary";

  const rt = useWorkbenchRuntime({
    ctx,
    api,
    detail,
    onDetail,
    state,
    update,
    mode,
    shouldOpenCodeProject: () => mode === "code",
  });
  const {
    toast, error, setError, clearError, fail, saved, draft, pageView,
    runsOpen, setRunsOpen, toggleRuns, panes, dataOpen, setDataOpen,
    devProjectId, codeTree, setCodeTree, codeDirty, setCodeDirty,
    codeLine, goLine, rootUri, activeTask, setActiveTask, notifyOrOpen,
    confirmRestore, restoreDialog, restored, setRestored,
  } = rt;

  // ── Options & 14-method capability matrix ──
  const [optionsState, setOptionsState] = useState<{ objectId: string; version: number; value: AllocationOptions } | null>(null);
  const options = optionsState?.objectId === detail.id ? optionsState.value : null;
  const freshOptions = optionsState?.objectId === detail.id && optionsState.version === detail.version ? optionsState.value : null;
  const optionsSeq = useRef(0);
  const loadOptions = useCallback(() => {
    const seq = ++optionsSeq.current;
    const reqObjectId = detail.id;
    const reqVersion = detail.version;
    void aapi.readOptions(reqObjectId).then(
      res => { if (seq === optionsSeq.current) setOptionsState({ objectId: reqObjectId, version: reqVersion, value: res }); },
      reason => { if (seq === optionsSeq.current) fail(reason); },
    );
  }, [aapi, detail.id, detail.version, fail]);
  useEffect(() => { loadOptions(); }, [loadOptions, mode]);
  const capabilities = options?.capabilities ?? DEFAULT_CAPABILITIES;

  // ── Local draft params + debounced persistence ──
  const [values, setValues] = useState<Record<string, unknown>>({ ...(detail.settings.params ?? {}) });
  const savedParamsRef = useRef<Record<string, unknown>>(detail.settings.params ?? {});
  useEffect(() => {
    if (draft.dirty) return;
    savedParamsRef.current = detail.settings.params;
    setValues({ ...detail.settings.params });
  }, [detail, draft]);

  const pool: PoolRow[] = useMemo(() => buildPoolRows(data, values.pool), [data, values.pool]);
  const costs: CostRow[] = useMemo(() => normalizeGroupCosts(pool, values.costs), [pool, values.costs]);
  const groupNames = useMemo(() => Array.from(new Set(pool.map(r => r.group || "Other"))), [pool]);
  const hasDynamicUniverse = Boolean(data.list || data.listId || data.index || data.universe === "code");
  const hasPool = pool.length > 0 || hasDynamicUniverse;
  const { poolEligibility } = useMemo(
    () => computeAllocationPoolEligibility(pool, {
      hasDynamicUniverse,
      universeResolved: Boolean(freshOptions?.universeResolved),
      resolvedHasPerp: freshOptions?.hasPerpetuals,
      resolvedHasBorrowEligible: freshOptions?.hasBorrowEligible,
    }),
    [pool, hasDynamicUniverse, freshOptions?.universeResolved, freshOptions?.hasPerpetuals, freshOptions?.hasBorrowEligible],
  );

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
    const fieldError = mode === "standard" ? allocationFieldErrors(active, capabilities, groupNames, poolEligibility).first : null;
    const budget = active.budget as { share: number | string }[] | undefined;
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
    draft.change({ params: patch }, benchError ?? fieldError ?? budgetError);
    if (immediate) void draft.flush().catch(fail);
  }, [draft, mode, capabilities, fail, groupNames, poolEligibility]);

  const editValue = (name: string, value: unknown) => {
    commitParams({ ...values, [name]: value });
  };

  const handleSwitchMode = async (nextMode: AllocationMode) => {
    if (nextMode === mode) return;
    setError(null);
    try {
      await draft.transform(base => api.settings(base, { mode: nextMode }));
    } catch (reason) {
      fail(reason);
    }
  };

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
  const { runs, list, selected, compareRow, loadRuns } = useHistory(
    ctx, detail.id, state, aapi.runs, row => usable(row) && row.runKind === "single", fail,
  );
  const activeRow = list.find(isActive) ?? null;

  const summary = useProjection(selected ? selected.id + ":" + selected.state : "",
    () => aapi.runSummary(selected!.id), value => isActive(value));
  const runSummary = summary.value;
  const finished = runSummary?.state === "completed" ? runSummary : null;
  const [pickedDate, setPickedDate] = useState<string | null>(null);
  useEffect(() => { setPickedDate(null); }, [selected?.id]);
  const sweep = useProjection(finished?.runKind === "sweep" ? finished.id : "", signal => aapi.sweepData(finished!.id, signal));
  const sweepData = sweep.value;
  const selectedCell = selected?.runKind === "sweep" && selected.id === state.runId ? state.runCell ?? null : null;
  const cellRow = sweepData?.cells.find(row => row.cell === selectedCell);
  const cellTitle = cellRow && sweepData ? allocationCellLabel(sweepData, cellRow) : undefined;
  const [gridRun, setGridRun] = useState<string | null>(null);
  const showCell = pageView === "results" && finished && gridRun !== finished.id && cellRow?.state === "completed";
  const cellResults = useProjection(showCell ? JSON.stringify([finished.id, cellRow.cell]) : "",
    signal => aapi.results(finished!.id, undefined, signal, cellRow!.cell));
  const { bundle, compareBundle, error: readError } = useCompared(finished?.runKind === "sweep" ? undefined : finished?.id,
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
      mode === "standard" ? poolEligibility : undefined,
    );
  }, [values, pool, costs, compareSourceSettings, mode, capabilities, poolEligibility]);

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
        out.push({
          label,
          before: formatAllocValue(key, effectiveAllocParamValue(key, baseParams[key], baseParams)),
          after: formatAllocValue(key, effectiveAllocParamValue(key, values[key], values)),
        });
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

  const {
    isRunning, now, stopActive, handleStar, handleNote, handleDelete,
    checkingLookaheadId, handleCheckLookahead,
  } = useWorkbenchRunActions({
    runClient: aapi,
    activeRow,
    activeTask,
    setActiveTask,
    state,
    update,
    loadRuns,
    fail,
    toast,
    onAfterLookahead: row => { if (selected?.id === row.id) summary.load(); },
  });

  const precheck = useRunPrecheck({
    data,
    saveData: async nextData => saved(await draft.save({ data: nextData })),
    clearError,
    setError,
    fail,
  });

  const startSingleRun = async (overrides?: RunPrecheckOverrides) => {
    if (isRunning) return;
    if (!hasPool) { setPoolOpen(true); return; }
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      await draft.flush();
      const { taskId, done } = await aapi.startSingle(detail.id, p => {
        setActiveTask(prev => ({ taskId: p.taskId ?? prev?.taskId ?? "", stage: runStageText(p.stage), pct: p.pct ?? null, startedAt }));
      }, overrides);
      setActiveTask({ taskId, stage: t("Running allocation"), pct: null, startedAt });
      void loadRuns();
      const result = await done;
      const runId = String((result as { runId?: string; id?: string })?.runId ?? (result as { id?: string })?.id ?? "");
      const runNumber = typeof (result as { number?: unknown })?.number === "number" ? (result as { number: number }).number : undefined;
      await loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      setActiveTask(null);
      if (precheck.interceptError(reason, retry => void startSingleRun(retry))) {
        await loadRuns();
        return;
      }
      fail(reason);
      await loadRuns();
    } finally {
      setActiveTask(null);
    }
  };

  const startSweepRun = async (axes: { name: string; values: (string | number)[] }[], overrides?: RunPrecheckOverrides) => {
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
      }, overrides);
      setActiveTask({ taskId, stage: t("Running sweep"), pct: null, startedAt });
      setLists({});
      void loadRuns();
      const result = await done;
      const runId = String((result as { runId?: string; id?: string })?.runId ?? (result as { id?: string })?.id ?? "");
      const runNumber = typeof (result as { number?: unknown })?.number === "number" ? (result as { number: number }).number : undefined;
      await loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      setActiveTask(null);
      if (precheck.interceptError(reason, retry => void startSweepRun(axes, retry))) {
        await loadRuns();
        return;
      }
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

  // ── Apply, Publish ──
  const handleApplyRun = (target: AllocationRunRow, cell?: number | null) => {
    const targetRow = cell != null ? sweepData?.cells.find(item => item.cell === cell) : undefined;
    const combo = targetRow && sweepData ? allocationCellLabel(sweepData, targetRow) : (cell != null ? cellTitle : undefined);
    confirmRestore(reviewName(detail.name, target.number, combo), async () => {
      try {
        const res = await draft.apply(target.id, cell);
        update({ view: "work" });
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

  const sweepAxisNames = mode === "code"
    ? ["lookback", "frequency", "align", ...(options?.parameters ?? []).filter(p => ["int", "float", "choice"].includes(p.type)).map(p => p.name)]
    : buildSweepAxisOptions(groupNames, values, poolEligibility);

  const poolLabel = pool.length ? pool.slice(0, 3).map(row =>
    (row.name || row.ticker) + (row.version != null ? " v" + row.version : "")).join(", ")
    + (pool.length > 3 ? " · " + t("{count} items", { count: pool.length }) : "") : universeText(data, null) ?? t("Add assets or strategies");
  const firstLines: FirstLine[] = [
    { label: t("Pool"), value: poolLabel, missing: !hasPool, onClick: () => setPoolOpen(true) },
    { label: t("Period"), value: dateCaption(data) || t("Set data"), missing: !(data.since && data.until), onClick: () => setDataOpen("date") },
    { label: t("Objective"), value: mode === "code" ? t("Custom code") : OBJECTIVE_LABELS[String(values.objective ?? "min_risk")] },
  ];
  if (costs.length) firstLines.push({ label: t("Costs"), value: costs.map(row => groupDisplay(row.group) + " " + row.bps + " " + t("bps")).join(" · "), onClick: () => setPoolOpen(true) });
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
    <WorkbenchDesk
      className="al-page"
      draft={draft}
      pageView={pageView}
      canCtrlEnter={!isRunning && hasPool}
      onCtrlEnter={handlePrimaryRun}
      head={
        <WorkbenchHead
          title={title}
          view={pageView}
          onView={view => { setGridRun(null); update({ view }); }}
          actions={t("Allocation actions")}
          menu={menuItems}
          runs={{ open: runsOpen, toggle: toggleRuns }}
          setup={{ open: panes.setupOpen, toggle: () => panes.showSetup(!panes.setupOpen) }}
          code={mode === "code" ? { open: panes.codeOpen, toggle: () => panes.showCode(!panes.codeOpen) } : undefined}
          mode={
            <ModePicker
              label={t("Allocation mode")}
              value={mode}
              options={[{ value: "standard", label: t("Standard") }, { value: "code", label: t("Code") }]}
              onChange={next => void handleSwitchMode(next as AllocationMode)}
            />
          }
          progress={isRunning && <TxRunProgress
            run={activeRow ? `#${activeRow.number}` : t("Run")}
            stage={activeTask?.stage ?? t("Running")}
            value={activeTask?.pct ?? null}
            elapsed={elapsed((now - (activeRow?.createdAt ?? activeTask?.startedAt ?? now)) / 1000)}
            onStop={stopActive}
          />}
          run={
            <TxRunButton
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
              title={runBlocked ?? t("Run backtest ({shortcut})", { shortcut: formatShortcut("Ctrl+Enter") })}
            />
          }
          publish={publishable ? () => setPublishOpen(true) : undefined}
        >
          <TxButton variant="quiet" size="sm" onClick={() => setPoolOpen(true)} title={poolLabel}>
            <TxIcon name="layers" />{t("Pool")}{pool.length ? " " + pool.length : ""}
          </TxButton>
          <DataSettingsChip
            objectId={detail.id}
            draft={draft}
            ctx={ctx}
            api={api}
            kind="allocation"
            data={data}
            defaults={null}
            defaultsError={null}
            boundary={null}
            open={dataOpen}
            onOpenChange={setDataOpen}
            onSave={async next => saved(await draft.save({ data: next }))}
          />
        </WorkbenchHead>
      }
      restored={restored}
      onDismissRestored={() => setRestored(null)}
      error={error}
      onClearError={clearError}
      fail={fail}
      panes={panes}
      setupLabel={t("Allocation setup")}
      setup={
        <AllocationSettings
          mode={mode}
          values={values}
          pool={pool}
          poolSummary={universeText(data, null)}
          hasDynamicUniverse={hasDynamicUniverse}
          universeResolved={Boolean(freshOptions?.universeResolved)}
          resolvedHasPerp={freshOptions?.hasPerpetuals}
          resolvedHasBorrowEligible={freshOptions?.hasBorrowEligible}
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
          onCodeErrorLine={goLine}
        />
      }
      topSlot={
        selected ? (
          <RunContext
            run={selected}
            runs={list}
            data={runSummary?.settings.data}
            until={runSummary?.resolvedUntil}
            changed={pageView === "work" && !!finished && diffItems.length > 0}
            diffs={pageView === "work" && finished ? diffItems : []}
            comparison={compareRow}
            onSelect={runId => update({ runId })}
            onCompare={compareRunId => update({ compareRunId })}
            comparable={row => usable(row) && row.runKind === "single"}
            extra={cellTitle}
          />
        ) : undefined
      }
      canvas={
        selected?.state === "failed" ? (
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
            <div className="al-inline-notice">
              <TxButton size="sm" variant="quiet" onClick={() => setGridRun(finished.id)}>
                <TxIcon name="arrow-left" />{t("Combinations")}
              </TxButton>
            </div>
            {cellResults.value ? (
              <AllocationResults
                key={finished.id + ":" + cellRow.cell}
                aapi={aapi}
                bundle={cellResults.value}
                cell={cellRow.cell}
                readOnly
                legacyCalc={Boolean(finished.legacyCalc ?? selected?.legacyCalc)}
                compareBundle={null}
                activeTab={activeTab}
                onTab={tab => update({ tab })}
                pool={(cellResults.value.sections.settings?.settings?.pool as PoolRow[] | undefined) ?? []}
              />
            ) : <TxSkeleton width="60%" />}
          </>
        ) : selected?.runKind === "sweep" && sweepData ? (
          <div className="al-work-scroll">
            <SweepGrid
              sweep={sweepData}
              selectedCell={selectedCell}
              onSelectCell={cell => {
                update({ runId: selected.id, runCell: cell });
                if (sweepData.cells.find(row => row.cell === cell)?.state === "completed") void aapi.selectSweepCell(selected.id, cell).catch(fail);
              }}
              onReport={cell => { setGridRun(null); update({ runId: selected.id, runCell: cell, view: "results" }); }}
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
                legacyCalc={Boolean(finished?.legacyCalc ?? selected.legacyCalc)}
                onRerun={finished != null && finished.editableObjectId !== null ? () => void startSingleRun() : undefined}
                rerunning={isRunning}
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
        )
      }
      runsOpen={runsOpen}
      onResetRunsHeight={() => update({ bottom: undefined })}
      runsDock={
        <RunsDock<AllocationRunRow>
          runs={list}
          selectedId={selected?.id ?? null}
          compareId={compareRow?.id ?? null}
          checkingLookaheadId={checkingLookaheadId}
          kindText={row => (row.runKind === "sweep" ? t("2D Sweep") : t("Single run"))}
          columns={ALLOCATION_RUN_COLUMNS}
          emptyText={t("No runs yet. Press Run backtest to record the first run.")}
          isActive={isActive}
          canCompare={(row, isSelected) => usable(row) && row.runKind === "single" && !isSelected}
          canApply={row => usable(row) && row.runKind === "single"}
          canCheckLookahead={row => usable(row) && runSummary?.id === row.id && runSummary.settings.mode === "code" && row.runKind === "single"}
          notePlaceholder={row => (row.runKind === "sweep" && row.metrics?.cells
            ? t("{done}/{total} cells", { done: row.metrics.completed ?? 0, total: row.metrics.cells })
            : "")}
          onSelect={runId => update({ runId })}
          onCompare={compareRunId => update({ compareRunId })}
          onStar={handleStar}
          onNote={handleNote}
          onApply={row => void handleApplyRun(row)}
          onDelete={handleDelete}
          onCheckLookahead={row => void handleCheckLookahead(row)}
          onClose={() => setRunsOpen(false)}
        />
      }
      showCodePane={mode === "code"}
      codePane={
        <CodeArea
          ctx={ctx}
          projectId={devProjectId}
          rootUri={rootUri}
          treeTitle={detail.name}
          entryUri={detail.entryUri}
          line={codeLine?.line}
          request={codeLine?.request}
          tree={codeTree}
          onTree={setCodeTree}
          onHide={() => panes.showCode(false)}
          onOpenDeveloper={() => void ctx.platform.panels.openTarget({ module: "developer", panelType: "main", objectId: `file:${detail.entryUri}` }).catch(fail)}
          onChanged={change => {
            setCodeDirty(change.dirty);
            if (!change.dirty) {
              loadOptions();
              void api.read(detail.id).then(saved, fail);
            }
          }}
        />
      }
      dialogs={
        <>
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
            data={data}
            values={values}
            api={api}
            draft={draft}
            objectId={detail.id}
            onApply={(nextData, nextPool, nextCosts, extra, universeCode) => draft.save({
              data: nextData,
              params: { ...values, ...extra, pool: nextPool, costs: nextCosts },
              ...(universeCode !== undefined ? { universeCode } : {}),
            }).then(saved)}
          />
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
          <PrecheckDialogs
            ctx={ctx}
            intercept={precheck.intercept}
            busy={precheck.busy}
            onClose={precheck.close}
            onPaymentCompleted={precheck.onPaymentCompleted}
            onPaymentFailed={precheck.onPaymentFailed}
            onResolveDepthConflict={(choice, item) => void precheck.onResolveDepthConflict(choice, item)}
          />
        </>
      }
    />
  );
}
