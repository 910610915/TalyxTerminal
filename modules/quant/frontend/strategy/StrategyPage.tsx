import { usePanelBack } from "@talyx/sdk";
import { DraftError } from "../shared/DraftError";
import { useProjection } from "../shared/projection";
import { usePanes } from "../shared/panes";
import { DraftFields, draftFailureMessage, useDraft } from "../shared/draft";
import { useHistory } from "../shared/history";
import { t } from "../i18n";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ContractError, TxButton, TxDialog, TxFailure, TxIcon, TxInput, TxSegmented, TxSkeleton, useTxToast,
  type ModuleContext, type TxMenuItem,
} from "@talyx/sdk";
import { TxCompare, TxRunButton, TxRunPicker, TxRunProgress } from "../ui";
import {
  DraftDiffBadge, WorkbenchHead, dataDiffEntries, refDiffEntries, reviewName, useRunCompletion, useRunIdentity, useRunRestore,
  type DiffEntry,
} from "../shared/Workbench";
import { DataSettingsChip, dateCaption, type DataPanel, historyBoundary, type HistoryBoundary } from "../DataSettings";
import { FirstRun, NoResultsYet, type FirstLine } from "../shared/FirstRun";
import { CodeArea, type CodeMark, fileUri } from "../shared/CodeArea";
import { RunPrice } from "../shared/RunPrice";
import { restoreNotice } from "../shared/restored";
import { elapsed, when } from "../shared/format";
import {
  dataReady, openCommonCode, pathUri, runStageText, plain, symbolEntryDisplay, universeText,
  type Api, type DataDefaults, type LibraryItemSummary, type ObjectDetail, type ParamValue,
} from "../objects";
import { createClient as developerClient } from "../../../developer/public/ts/types";
import type { ShellState } from "../QuantShell";
import {
  isActive, strategyApi, usable,
  type ByYearResult, type CostSensitivityResult, type MonteCarloResult, type RunSettings,
  type RunSettingsView, type StrategyApi, type StrategyRunRow, type Trade,
} from "./api";
import { FailedBlock, FailureLocals } from "./FailedBlock";
import { Holdings } from "./Holdings";
import { LogList } from "./LogList";
import { MultiChart } from "./MultiChart";
import { ResultsView, dataToText, type Stretch } from "./Results";
import { RunsDock } from "./RunsDock";
import { SettingsColumn, differing, BENCHMARKS, paramLabel } from "./Settings";
import { TradesTable } from "./TradesTable";
import { KeyNumbersRow } from "./Work";
import type { SweepCase } from "./validation/types";
import { validationApi } from "./validation/api";
import { ValidationPane } from "./validation/Pane";
import { useValidation, WALK_DEFAULT, type WalkSettings } from "./validation/useValidation";
import "./validation/validation.css";
import "./strategy.css";

const UNIT_MS: Record<string, number> = {m: 60_000, h: 3_600_000, d: 86_400_000, w: 7 * 86_400_000};
const barMs = (timeframe: string): number => {
  const found = /^(\d+)([mhdw])$/.exec(timeframe);
  return found ? Number(found[1]) * UNIT_MS[found[2]] : 86_400_000;
};

function timeframeLabel(tf: string | undefined): string {
  if (!tf) return "";
  const m = /^(\d+)([mhdw])$/i.exec(tf);
  if (!m) return tf;
  const [, count, unit] = m;
  const u = unit.toLowerCase();
  if (u === "m") return t("{count} m", { count });
  if (u === "h") return t("{count} h", { count });
  if (u === "d") return t("{count} d", { count });
  if (u === "w") return t("{count} w", { count });
  return `${count} ${unit}`;
}

export function mergeRun(stored: Record<string, any>, patch: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = {...stored};
  for (const [key, value] of Object.entries(patch)) {
    if (value === null) delete out[key];
    else if ((key === "exchange" || key === "costs") && typeof value === "object") {
      const merged = {...(out[key] ?? {}), ...value};
      for (const [name, item] of Object.entries(merged)) if (item === null) delete merged[name];
      if (Object.keys(merged).length) out[key] = merged; else delete out[key];
    } else out[key] = value;
  }
  return out;
}

/** The public API merges nested keys. Send removals explicitly when clearing an override. */
function runPatch(base: Record<string, any>, next: Record<string, any>): Record<string, any> {
  const patch = {...next};
  for (const [key, value] of Object.entries(base)) {
    if (!(key in next)) patch[key] = null;
    else if (value && typeof value === "object" && next[key]) patch[key] = runPatch(value, next[key]);
  }
  return patch;
}

function mergeEffective(effective: RunSettings, patch: Record<string, any>): RunSettings {
  const next: Record<string, any> = {...effective};
  for (const [key, value] of Object.entries(patch)) {
    next[key] = (key === "exchange" || key === "costs") && value ? {...(next[key] ?? {}), ...value} : value;
  }
  return next as RunSettings;
}

export function pruneRunForView(stored: Record<string, any>, view: Pick<RunSettingsView, "applicable"> | null): Record<string, any> {
  if (!view || !stored || typeof stored !== "object") return stored;
  const out: Record<string, any> = {...stored};
  if (out.shorting === "allowed" && !view.applicable.shorting) delete out.shorting;
  if (out.benchmark && typeof out.benchmark === "object" && out.benchmark.kind && !view.applicable.benchmark.includes(out.benchmark.kind)) {
    delete out.benchmark;
  }
  if (out.exchange && typeof out.exchange === "object") {
    const allowedEx = new Set(view.applicable.exchange);
    const ex = Object.fromEntries(Object.entries(out.exchange).filter(([key]) => allowedEx.has(key)));
    if (Object.keys(ex).length) out.exchange = ex; else delete out.exchange;
  }
  if (out.costs && typeof out.costs === "object" && Array.isArray(view.applicable.costs)) {
    const allowedCosts = new Set([...view.applicable.costs, "slippageBps", "impact", "volumeCapPct"]);
    const costs = Object.fromEntries(Object.entries(out.costs).filter(([key]) => allowedCosts.has(key)));
    if (Object.keys(costs).length) out.costs = costs; else delete out.costs;
  }
  return out;
}

export function stored_of(run: Partial<RunSettings>, view: RunSettingsView | null): Record<string, any> {
  if (view === null) return run as Record<string, any>;
  const out: Record<string, any> = {};
  for (const key of ["capital", "currency", "maxPosition", "fill", "shorting", "benchmark", "riskFree", "limitThroughTicks"] as const) {
    if (JSON.stringify((run as any)[key]) !== JSON.stringify((view.defaults as any)[key]) && (run as any)[key] !== undefined && (run as any)[key] !== null) {
      out[key] = (run as any)[key];
    }
  }
  for (const group of ["exchange", "costs"] as const) {
    const part = Object.fromEntries(
      Object.entries((run as any)[group] ?? {}).filter(([name, value]) => {
        if (name === "maxLeverage" || name === "feeSource" || value === null) return false;
        return JSON.stringify(value) !== JSON.stringify((view.defaults as any)[group]?.[name]);
      }),
    );
    if (Object.keys(part).length) out[group] = part;
  }
  return out;
}

const RUN_FIELD_LABELS: Record<string, string> = {
  capital: t("Capital"),
  currency: t("Currency"),
  maxPosition: t("Position limit"),
  fill: t("Fill at"),
  shorting: t("Shorting"),
  benchmark: t("Benchmark"),
  "benchmark.kind": t("Benchmark"),
  "benchmark.symbol": t("Benchmark symbol"),
  riskFree: t("Risk-free rate"),
  "riskFree.basis": t("Risk-free"),
  "riskFree.pct": t("Risk-free rate"),
  limitThroughTicks: t("Limit fill"),
  "exchange.leverage": t("Leverage"),
  "exchange.liquidation": t("Liquidation"),
  "exchange.maintenancePct": t("Maintenance"),
  "exchange.shortMaintenancePct": t("Short maintenance"),
  "exchange.stopTrigger": t("Stop trigger"),
  "costs.commissionBps": t("Commission"),
  "costs.commissionPerLot": t("Commission / lot"),
  "costs.feePct": t("Taker fee"),
  "costs.makerPct": t("Maker fee"),
  "costs.halfSpreadBps": t("Half spread"),
  "costs.halfSpreadAbs": t("Half spread"),
  "costs.slippageBps": t("Slippage"),
  "costs.impact": t("Price impact"),
  "costs.volumeCapPct": t("Volume cap"),
  "costs.funding": t("Funding"),
  "costs.swap": t("Overnight swap"),
  "costs.marginInterestPct": t("Margin interest"),
  "costs.borrowPct": t("Borrow rate"),
};

function readRunPath(source: Record<string, any> | undefined, path: string): unknown {
  if (!source) return undefined;
  const parts = path.split(".");
  let cur: any = source;
  for (const part of parts) {
    if (cur == null || typeof cur !== "object") return undefined;
    cur = cur[part];
  }
  return cur;
}

function formatRunFieldValue(path: string, value: unknown): string {
  if (value == null) return "—";
  if (typeof value === "boolean") return value ? t("On") : t("Off");
  if (path === "maxPosition" && typeof value === "number") return `${Math.round(value * 100)}%`;
  if (path === "fill") return value === "nextOpen" ? t("Next bar open") : t("Next bar close");
  if (path === "shorting") return value === "allowed" ? t("Allowed") : t("Off");
  if (path === "benchmark.kind" && typeof value === "string") {
    return Object.hasOwn(BENCHMARKS, value) ? BENCHMARKS[value as keyof typeof BENCHMARKS].label() : value;
  }
  if (path === "benchmark" && typeof value === "object") {
    const b = value as {kind?: string; symbol?: string};
    return b.kind === "symbol" ? (b.symbol ?? t("Symbol")) : (b.kind && Object.hasOwn(BENCHMARKS, b.kind) ? BENCHMARKS[b.kind as keyof typeof BENCHMARKS].label() : String(b.kind ?? "—"));
  }
  if (path === "riskFree.basis" && typeof value === "string") {
    return value === "zero" ? "0%" : value === "irx" ? t("T-bill") : t("Fixed");
  }
  if (path === "riskFree.pct" && typeof value === "number") return `${plain(value, 6)}%`;
  if (path === "riskFree" && typeof value === "object") {
    const r = value as {basis?: string; pct?: number};
    return r.basis === "fixed" ? `${r.pct ?? 0}%` : r.basis === "zero" ? "0%" : t("T-bill");
  }
  if (typeof value === "number") return plain(value, 6);
  if (typeof value === "object") return t("Setting changed");
  return String(value);
}

export function StrategyPage({
  ctx,
  api,
  detail,
  onDetail,
  state,
  update,
  title,
  menu,
  onLibrary,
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
  onLibrary(versionId: string): void;
  onOpenObject(id: string): void;
}) {
  const sapi: StrategyApi = useMemo(() => strategyApi(ctx), [ctx]);
  const toast = useTxToast();
  const [error, setError] = useState<string | null>(null);
  const fail = useCallback((reason: unknown) => setError(draftFailureMessage(reason)), []);
  const saved = useCallback((next: ObjectDetail) => {
    setError(null);
    onDetail(next);
  }, [onDetail]);
  const draft = useDraft(detail, api, saved, fail);

  const data = detail.settings.data;
  const pageView: "work" | "results" = state.view === "results" ? "results" : "work";

  // ── Plan A 3-pane state: Setup (left), Code (right), Chart (fold), Runs (docked bottom) ──
  const [chartOpen, setChartOpen] = useState(false);
  const [equityOpen, setEquityOpen] = useState(true);
  const [runsOpen, setRunsOpen] = useState(false);
  usePanelBack(ctx, () => {
    if (!runsOpen) return false;
    setRunsOpen(false);
    return true;
  }, "section");
  const [codeTree, setCodeTree] = useState(false);
  const {deskRef, centerRef, dragging, setupWidth, codeRatio, runsHeight,
    dragSetup, dragCode, dragRuns, overlay, setupOpen, codeOpen, showSetup, showCode} = usePanes(state, update);

  const switchView = (next: "work" | "results") => {
    update({view: next});
  };

  // ── Developer project registration for embedded CodeArea ──
  const [devProjectId, setDevProjectId] = useState<string | null>(detail.developer?.projectId ?? null);
  useEffect(() => {
    setDevProjectId(detail.developer?.projectId ?? null);
    if (!codeOpen || detail.developer?.projectId || !detail.directory) return;
    let live = true;
    void developerClient(ctx)["projects.open"]({directory: detail.directory, name: detail.name})
      .then(opened => {if (live) setDevProjectId(opened.projectId);}, reason => {if (live) fail(reason);});
    return () => {live = false;};
  }, [ctx, codeOpen, detail.id, detail.directory, detail.name, detail.developer?.projectId]);

  // ── Runs list & active run state ──
  const [activeTask, setActiveTask] = useState<{taskId: string; stage: string; pct: number | null; startedAt: number} | null>(null);
  const {runs, list, selected, compareRow, loadRuns} = useHistory(
    ctx, detail.id, state, sapi.runs, usable, fail);
  const activeRow = list.find(isActive) ?? null;

  const activeCell = selected?.kind === "sweep" && selected.id === state.runId ? state.runCell ?? null : null;
  const summary = useProjection(selected ? JSON.stringify([selected.id, selected.state, activeCell]) : "",
    () => sapi.runSummary(selected!.id, activeCell), value => isActive(value));
  const runSummary = summary.value;
  const cellApi = useMemo(() => validationApi(ctx), [ctx]);
  const [expanding, setExpanding] = useState<{runId: string; cell: number} | null>(null);
  const [choosing, setChoosing] = useState<string | null>(null);
  const [inspectingCell, setInspectingCell] = useState<{runId: string; cell: number} | null>(null);
  useEffect(() => {
    setInspectingCell(prev => (prev && prev.runId === selected?.id && prev.cell === activeCell ? prev : null));
  }, [selected?.id, activeCell]);
  const cellReport = useProjection(selected && activeCell != null ? JSON.stringify([selected.id, activeCell]) : "",
    () => sapi.work(selected!.id, activeCell));
  const preview = cellReport.value?.reportBuilt ? cellReport.value.work : null;
  const generateCell = async (runId: string, cell: number) => {
    if (expanding) return;
    setExpanding({runId, cell});
    try {
      await cellApi.expandCell(runId, cell);
      cellReport.load();
    } catch (reason) { fail(reason); }
    finally { setExpanding(null); }
  };

  const workRead = useProjection(
    runSummary?.state === "completed" && (
      runSummary.kind === "single"
      || runSummary.kind === "notebook_backtest"
      || (runSummary.kind === "walk_forward" && runSummary.reportBuilt !== false)
    ) ? runSummary.id : "",
    () => sapi.work(runSummary!.id),
  );
  const work = workRead.value?.reportBuilt ? workRead.value.work : null;
  useEffect(() => {
    if (summary.error || workRead.error) fail(summary.error ?? workRead.error);
  }, [summary.error, workRead.error, fail]);
  const run = runSummary && runSummary.id === selected?.id ? runSummary : null;
  const axes = run?.sweepSummary?.axes as {name: string}[] | undefined;
  const chosenParams = activeCell != null && axes && run
    ? axes.map(axis => {
      const parameter = detail.parameters.find(item => item.name === axis.name);
      const value = run.settings.params[axis.name];
      return (parameter ? paramLabel(parameter).label : axis.name) + " " + String(value);
    }).join(" · ") : null;

  // ── Data defaults & effective RunSettings ──
  const [defaults, setDefaults] = useState<{value: DataDefaults | null; error: string | null; boundary: HistoryBoundary | null}>({value: null, error: null, boundary: null});
  const dataKey = JSON.stringify(detail.settings.data);
  useEffect(() => {
    let live = true;
    if (!dataReady(data)) {setDefaults({value: null, error: null, boundary: null}); return;}
    setDefaults({value: null, error: null, boundary: null});
    void api.defaults(detail.id).then(
      value => {if (live) setDefaults({value, error: null, boundary: null});},
      reason => {
        if (live) {
          setDefaults({
            value: null,
            error: reason instanceof Error ? reason.message : String(reason),
            boundary: reason instanceof ContractError ? historyBoundary(reason.code, reason.value.details) : null,
          });
        }
      },
    );
    return () => {live = false;};
  }, [api, detail.id, dataKey]);

  const [storedRun, setStoredRun] = useState<Record<string, any>>(detail.settings.run ?? {});
  useEffect(() => { if (!draft.dirty) setStoredRun(detail.settings.run ?? {}); }, [detail, draft]);
  const settingsView = useMemo<RunSettingsView | null>(() => {
    const view = defaults.value?.strategy;
    if (!view) return null;
    const pruned = pruneRunForView(storedRun, view);
    return {...view, objectId: detail.id, stored: pruned, effective: mergeEffective(view.defaults, pruned)};
  }, [detail.id, defaults.value, storedRun]);

  const editRun = (patch: Record<string, unknown>) => {
    const next = pruneRunForView(mergeRun(storedRun, patch), defaults.value?.strategy ?? null);
    setStoredRun(next);
    draft.change({run: runPatch(detail.settings.run ?? {}, next)});
  };
  const [params, setParams] = useState<Record<string, ParamValue>>({...detail.settings.params});
  useEffect(() => { if (!draft.dirty) setParams({...detail.settings.params}); }, [detail, draft]);
  const editParam = (name: string, value: ParamValue) => {
    const next = {...params, [name]: value};
    setParams(next);
    draft.change({params: next});
  };

  const changed = useMemo(() => {
    if (!run || !settingsView || isActive(run)) return new Set<string>();
    const out = differing(settingsView.effective, run.settings.run ?? {});
    out.delete("exchange.maxLeverage");
    out.delete("costs.feeSource");
    for (const item of detail.parameters) {
      if (JSON.stringify(params[item.name] ?? item.default) !== JSON.stringify(run.settings.params[item.name] ?? item.default)) {
        out.add(`param:${item.name}`);
      }
    }
    return out;
  }, [settingsView, run, params, detail.parameters]);

  const revertSettings = () => {
    if (!run) return;
    const nextRun = stored_of(run.settings.run ?? {}, settingsView);
    setStoredRun(nextRun);
    setParams({...run.settings.params});
    void draft.save({run: runPatch(detail.settings.run ?? {}, nextRun), params: run.settings.params}).then(saved, fail);
  };

  const [library, setLibrary] = useState<LibraryItemSummary[] | null>(null);
  const needsLibrary = detail.parameters.some(item => item.type === "library");
  useEffect(() => {if (needsLibrary) void api.library().then(value => setLibrary(value.items), fail);}, [api, needsLibrary, fail]);

  // ── Sweep & Walk-Forward setup ──
  const [ranges, setRanges] = useState<Record<string, string>>({});
  const rangesRef = useRef<Record<string, string>>({});
  rangesRef.current = ranges;
  useEffect(() => {
    rangesRef.current = {};
    setRanges({});
  }, [detail.id]);
  const [walkSettings, setWalkSettings] = useState<WalkSettings>(WALK_DEFAULT);
  const setRange = (name: string, text: string | null) => {
    const next = {...rangesRef.current};
    if (text === null) delete next[name]; else next[name] = text;
    rangesRef.current = next;
    setRanges(next);
  };

  const [codeDirty, setCodeDirty] = useState(false);
  useEffect(() => setCodeDirty(false), [detail.id]);
  const runIdentity = useRunIdentity(ctx, run && !isActive(run) ? run.id : null, run?.projectDigest);
  const codeChanged = Boolean(
    run && !isActive(run) && (codeDirty || (detail.projectDigest && runIdentity?.projectDigest && detail.projectDigest !== runIdentity.projectDigest)),
  );
  const dataDiffs = useMemo(
    () => (run && !isActive(run) ? dataDiffEntries(data, run.settings.data) : []),
    [data, run],
  );
  const refDiffs = useMemo(
    () => (run && !isActive(run) ? refDiffEntries(detail.refs, detail.libraryInputs, runIdentity?.bindings) : []),
    [run, detail.refs, detail.libraryInputs, runIdentity?.bindings],
  );
  const settingDiffs = useMemo<DiffEntry[]>(() => {
    if (!run || !settingsView || isActive(run)) return [];
    const out: DiffEntry[] = [];
    for (const key of changed) {
      if (key.startsWith("param:")) {
        const name = key.slice("param:".length);
        const item = detail.parameters.find(p => p.name === name);
        const label = item ? paramLabel(item).label : name;
        const before = run.settings.params[name] ?? item?.default;
        const after = params[name] ?? item?.default;
        if ((before !== null && typeof before === "object") || (after !== null && typeof after === "object")) {
          out.push({label, detail: t("Setting changed")});
        } else {
          out.push({label, before: formatRunFieldValue(key, before), after: formatRunFieldValue(key, after)});
        }
      } else {
        const label = Object.hasOwn(RUN_FIELD_LABELS, key) ? RUN_FIELD_LABELS[key] : key;
        const before = readRunPath(run.settings.run as Record<string, any>, key) ?? readRunPath(settingsView.defaults as Record<string, any>, key);
        const after = readRunPath(settingsView.effective as Record<string, any>, key);
        out.push({label, before: formatRunFieldValue(key, before), after: formatRunFieldValue(key, after)});
      }
    }
    return out;
  }, [changed, detail.parameters, params, run, settingsView]);
  const diffItems = useMemo<DiffEntry[]>(() => [
    ...settingDiffs,
    ...dataDiffs,
    ...(codeChanged ? [{label: t("Code"), detail: t("Project files changed")}] : []),
    ...refDiffs,
  ], [settingDiffs, dataDiffs, codeChanged, refDiffs]);
  const staleForValidation = diffItems.length > 0;
  const extraChangedCount = dataDiffs.length + (codeChanged ? 1 : 0) + refDiffs.length;

  const notifyOrOpen = useRunCompletion(pageView, state.runId, update, toast);
  const isRunning = activeRow !== null || activeTask !== null;

  const validation = useValidation({
    ctx,
    objectId: detail.id,
    parameters: detail.parameters,
    ranges,
    getRanges: () => rangesRef.current,
    selected: run,
    usable: usable(selected),
    stale: staleForValidation,
    busy: isRunning,
    walkSettings,
    update: patch => update({runId: String(patch.runId)}),
    reload: loadRuns,
    revealParameters: () => showSetup(true),
    startSingle: () => void startSingle().catch(fail),
    flush: draft.flush,
    fail,
    onClearError: () => setError(null),
    onStarted: label => toast({title: t("Started {label}", { label }), tone: "info"}),
    onTask: setActiveTask,
    onDone: (runId, runNumber, launchedFromRunId) => notifyOrOpen(runId, runNumber, launchedFromRunId),
  });

  // ── Start single backtest (task=True) ──
  const [dataOpen, setDataOpen] = useState<false | DataPanel>(false);
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!isRunning) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [isRunning]);

  const startSingle = async () => {
    if (isRunning) return;
    if (!dataReady(data)) {setDataOpen("symbols"); return;}
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      await draft.flush();
      const {taskId, done} = await sapi.startSingle(detail.id, p => {
        setActiveTask(prev => ({taskId: p.taskId ?? prev?.taskId ?? "", stage: runStageText(p.stage), pct: p.pct ?? null, startedAt}));
      });
      setActiveTask({taskId, stage: t("Starting"), pct: null, startedAt});
      void loadRuns();
      const result = await done;
      const runId = String((result as {runId?: string; id?: string})?.runId ?? (result as {id?: string})?.id ?? "");
      const runNumber = typeof (result as {number?: unknown})?.number === "number" ? (result as {number: number}).number : undefined;
      await loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      fail(reason);
      await loadRuns();
    } finally {
      setActiveTask(null);
    }
  };

  const stopActive = () => {
    if (activeRow) void sapi.cancelRun(activeRow.id).then(() => loadRuns(), fail);
    else if (activeTask) void sapi.cancelTask(activeTask.taskId).then(() => setActiveTask(null), fail);
  };

  // ── Results + On-demand Analyses (by_year, strategy_cost_sensitivity, monte_carlo, lookahead) ──
  const [checkingLookaheadId, setCheckingLookaheadId] = useState<string | null>(null);
  const wfHasFullReport = Boolean(
    selected?.kind === "walk_forward" && selected.state === "completed" && work !== null,
  );
  const canReadResults = selected !== null && selected.state === "completed" && (
    selected.kind === "single"
    || selected.kind === "notebook_backtest"
    || wfHasFullReport
    || preview !== null
  );
  const activeCompare = selected && usable(selected) ? compareRow : null;
  // Keep only the report being inspected mounted during a drill-down. Its lazy
  // order pages, filters and scroll offsets belong to this run and cell alone.
  const reportKey = JSON.stringify([selected?.id, activeCell, activeCompare?.id]);
  const currentReport = useRef("");
  currentReport.current = pageView === "results" ? reportKey : "";
  const [drillReport, setDrillReport] = useState<string | null>(null);
  const keepReport = pageView === "results" || drillReport === reportKey;
  useEffect(() => { setDrillReport(null); }, [reportKey]);
  const analysisKey = keepReport && canReadResults && selected
    ? JSON.stringify([selected.id, activeCell]) : "";
  const resultsKey = keepReport && canReadResults && selected
    ? JSON.stringify([selected.id, activeCell, activeCompare?.id]) : "";
  const {value: currentResults, error: currentResultsError, load: reloadResults} = useProjection(resultsKey,
    signal => sapi.results(selected!.id, activeCompare ? [activeCompare.id] : undefined, activeCell, signal));
  const year = useProjection<ByYearResult | null>(analysisKey,
    () => sapi.readAnalysis<ByYearResult>(selected!.id, "by_year", activeCell));
  const costs = useProjection<CostSensitivityResult | null>(analysisKey,
    () => sapi.readAnalysis<CostSensitivityResult>(selected!.id, "strategy_cost_sensitivity", activeCell));
  const monte = useProjection<MonteCarloResult | null>(analysisKey);
  const byYear = year.value, byYearBusy = year.busy;
  const costSens = costs.value, costSensBusy = costs.busy;
  const monteCarlo = monte.value, monteCarloBusy = monte.busy;
  const handleRunByYear = () => year.load(async () => {
    const res = await sapi.analyze({runId: selected!.id, kind: "by_year", cell: activeCell});
    return res.data as ByYearResult;
  });
  const handleRunCostSens = () => costs.load(async () => {
    const res = await sapi.analyze({runId: selected!.id, kind: "strategy_cost_sensitivity", cell: activeCell});
    return res.data as CostSensitivityResult;
  });
  const handleRunMonteCarlo = () => monte.load(() => sapi.monteCarlo(selected!.id, 500, 42, activeCell));
  useEffect(() => {
    const problem = year.error ?? costs.error ?? monte.error;
    if (problem) fail(problem);
  }, [year.error, costs.error, monte.error, fail]);

  const handleCheckLookahead = async (target: StrategyRunRow) => {
    setCheckingLookaheadId(target.id);
    try {
      const res = await sapi.analyze({runId: target.id, kind: "lookahead", cell: target.id === selected?.id ? activeCell : null});
      const status = String((res.data as {status?: string} | undefined)?.status ?? "completed");
      toast({title: t("Code lookahead check: {status}", { status }), tone: status === "mismatch" ? "failed" : "info"});
      await loadRuns();
      if (selected?.id === target.id) {
        summary.load();
        if (resultsKey) void reloadResults();
      }
    } catch (reason) {
      fail(reason);
    } finally {
      setCheckingLookaheadId(null);
    }
  };

  // ── Publish immutable strategy_returns snapshot ──
  const canPublish = canReadResults || (selected?.state === "completed" && selected.kind === "walk_forward");
  const [publishOpen, setPublishOpen] = useState(false);
  const [publishName, setPublishName] = useState("");
  const [publishNote, setPublishNote] = useState("");
  const [publishBusy, setPublishBusy] = useState(false);
  useEffect(() => setPublishOpen(false), [selected?.id, activeCell]);
  const openPublishDialog = () => {
    setPublishName(detail.name);
    setPublishNote("");
    setPublishOpen(true);
  };
  const submitPublish = async () => {
    if (!selected || !canPublish) return;
    setPublishBusy(true);
    try {
      const res = await sapi.publishSnapshot(selected.id, publishName.trim() || detail.name, publishNote.trim() || undefined, activeCell);
      setPublishOpen(false);
      toast({title: t("Published {name} v{version}", { name: res.name, version: res.version }), tone: "info"});
      await loadRuns();
    } catch (reason) {
      fail(reason);
    } finally {
      setPublishBusy(false);
    }
  };

  // ── Apply run settings / restore notice with commonCodeDiff ──
  const [restored, setRestored] = useState<{id: string; note: string} | null>(null);
  const {confirmRestore, restoreDialog} = useRunRestore();
  const applyRun = async (runId: string, cell?: number | null) => {
    const res = await draft.apply(runId, cell);
    setRanges({});
    const note = restoreNotice(res as {commonCodeDiff?: string[]});
    setRestored({id: runId, note: note || t("Applied settings and code from run")});
  };

  const askApply = (row: {id: string; number: number}) =>
    confirmRestore(reviewName(detail.name, row.number, chosenParams), () => {
      void applyRun(row.id, activeCell).then(() => update({view: "work"}), fail);
    });

  // ── Single vs Multi chart & trade/symbol drill-down (supports both single runs and inspected sweep cells) ──
  const inspecting = Boolean(
    selected?.kind === "sweep" && activeCell != null && inspectingCell?.runId === selected.id && inspectingCell.cell === activeCell && preview,
  );
  const activeWork = inspecting ? preview : work;
  const activeWorkCell = inspecting ? activeCell : null;
  const single = activeWork?.kind === "single";
  const [drillSymbol, setDrillSymbol] = useState<string | null>(null);
  const [pickedTrade, setPickedTrade] = useState<Trade | null>(null);
  const [drawdownSpan, setDrawdownSpan] = useState<Stretch | null>(null);
  const [logKinds, setLogKinds] = useState<string[]>([]);
  useEffect(() => {setDrillSymbol(null); setPickedTrade(null); setDrawdownSpan(null);}, [selected?.id, activeWorkCell]);

  const pickTrade = (next: Trade, forceSingle?: boolean) => {
    setPickedTrade({...next});
    if (!(forceSingle ?? single)) setDrillSymbol(next.instrumentId ?? next.nativeInstrument ?? next.instrument);
    setChartOpen(true);
  };
  const pickSymbol = (instrumentId: string) => {
    setDrillSymbol(instrumentId);
    setChartOpen(true);
  };

  // ── Resize drags (Setup width, Code ratio, Runs dock height) ──
  const rootUri = detail.directory
    ? pathUri(detail.directory)
    : detail.entryUri ? detail.entryUri.slice(0, detail.entryUri.lastIndexOf("/")) : "";
  const [codeLine, setCodeLine] = useState<{line: number; request: string} | undefined>(undefined);
  const goLine = (_file: string | null | undefined, line: number) => {
    showCode(true);
    setCodeLine({line, request: `${Date.now()}`});
  };
  const marks: CodeMark[] = run?.failure && run.failure.line && run.failure.file && rootUri
    ? [{uri: fileUri(rootUri, run.failure.file), line: run.failure.line, message: run.failure.error.split("\n")[0], title: t("Run #") + run.number}]
    : [];

  // ── Work detail tabs ──
  const baseWorkTabs = single
    ? [{id: "trades", label: t("Trades")}, {id: "log", label: t("Log")}]
    : [{id: "trades", label: t("Trades")}, {id: "rebalances", label: t("Rebalances")}, {id: "contributions", label: t("Contributors")}, {id: "log", label: t("Log")}];
  const workTabs = wfHasFullReport
    ? [{id: "walk", label: t("Walk-forward")}, ...baseWorkTabs]
    : baseWorkTabs;
  const defaultWorkTab = wfHasFullReport ? "walk" : "trades";
  const activeWorkTab = workTabs.some(item => item.id === state.tab) ? state.tab! : defaultWorkTab;

  // ── Overflow menu & FirstRun lines ──
  const blocked = !codeDirty && detail.errors.length > 0 ? t("Fix the code error shown next to the settings first") : null;
  const menuItems: TxMenuItem[] = [
    ...(selected && canReadResults ? [
      {id: "notebook", label: t("Create notebook from run"), icon: "book" as const, onSelect: () => void sapi.createNotebookFromRun(selected.id, activeCell, reviewName(detail.name, selected.number, chosenParams)).then(created => onOpenObject(created.objectId), fail)},
      {id: "apply", label: t("Apply run settings"), icon: "refresh" as const, onSelect: () => askApply(selected)},
    ] : []),
    {id: "common", label: t("Open common code"), icon: "folder", onSelect: () => void openCommonCode(ctx, api).catch(fail)},
    ...menu,
  ];

  const liveKind = timeframeLabel(data.timeframe);
  const firstLines: FirstLine[] = [
    {label: t("Symbols"), value: universeText(data, null) ?? t("Set data"), missing: universeText(data, null) === null, onClick: () => setDataOpen("symbols")},
    {label: t("Interval"), value: liveKind || t("Set data"), missing: !liveKind, onClick: () => setDataOpen("interval")},
    {label: t("Range"), value: dateCaption(data) || t("Set data"), missing: !(data.since && data.until), onClick: () => setDataOpen("date")},
    {label: t("Code"), value: blocked ?? detail.entry, missing: blocked !== null, onClick: () => showCode(true)},
  ];

  if (settingsView) {
    const {effective: {capital, currency, fill, benchmark, costs}, commission} = settingsView;
    firstLines.push(
      {label: t("Capital"), value: capital.toLocaleString() + " " + currency},
      {label: t("Fill at"), value: fill === "nextOpen" ? t("Next bar open") : t("Next bar close")},
      {label: t("Benchmark"), value: benchmark.kind === "symbol" ? benchmark.symbol : BENCHMARKS[benchmark.kind].label()},
    );
    if (costs.commissionBps != null || commission) firstLines.push({
      label: t("Commission"), value: costs.commissionBps != null
        ? costs.commissionBps + " " + t("bps")
        : t("${rate}/share · ${min} min", {rate: commission!.perShare, min: commission!.minimum}),
    });
    if (costs.feePct != null) firstLines.push({label: t("Fees"), value: costs.feePct + "%"});
    if (costs.halfSpreadBps != null) firstLines.push({label: t("Half spread"), value: costs.halfSpreadBps + " " + t("bps")});
  }

  const comparePicker = <TxCompare
    run={compareRow ? `#${compareRow.number}` : null}
    items={[
      {id: "none", label: t("No comparison"), checked: !compareRow, onSelect: () => update({compareRunId: undefined})},
      ...list.filter(item => usable(item) && item.id !== selected?.id).map(item => ({
        id: item.id,
        label: `#${item.number}`,
        detail: item.createdAt ? when(item.createdAt) : "",
        checked: item.id === compareRow?.id,
        onSelect: () => update({compareRunId: item.id === compareRow?.id ? undefined : item.id}),
      })),
    ]}
  />;

  const applyParameters = async (row: SweepCase, runAfter: boolean) => {
    const base = await draft.flush();
    const refreshed = await draft.save({params: {...base.settings.params, ...row.params}});
    setRanges({});
    setParams({...refreshed.settings.params});
    saved(refreshed);
    if (runAfter) await startSingle();
    else toast({title: t("Applied cell parameters to Setup"), tone: "info"});
  };

  const validationPane = selected && (selected.kind === "sweep" || selected.kind === "walk_forward") ? (
    <ValidationPane
      ctx={ctx}
      runId={selected.id}
      state={selected.state}
      kind={selected.kind}
      key={selected.id}
      selectedCell={activeCell}
      preview={preview}
      pending={!!selected && activeCell != null && (!cellReport.value || cellReport.busy)}
      expanding={expanding?.runId === selected.id ? expanding.cell : null}
      onGenerate={cell => void generateCell(selected.id, cell)}
      onSelect={row => {
        update({runId: selected.id, runCell: row.state === "completed" ? row.index : undefined});
        if (row.state === "completed") void cellApi.select(selected.id, row.index).catch(fail);
      }}
      onApply={pageView === "work" ? row => void applyParameters(row, false).catch(fail) : undefined}
      onRunValues={pageView === "work" && !isRunning && !blocked ? row => void applyParameters(row, true).catch(fail) : undefined}
      onOpenCellResults={cell => {
        setChoosing(null);
        update({runId: selected.id, runCell: cell, view: "results"});
      }}
      onInspectCell={cell => {
        setChoosing(null);
        setInspectingCell({runId: selected.id, cell});
        update({runId: selected.id, runCell: cell, view: "work"});
      }}
      onWiden={pageView === "work" ? (axis, end) => {
        const values = axis.values.map(Number).filter(Number.isFinite).sort((a, b) => a - b);
        if (!values.length) return;
        const step = values.length > 1
          ? (end === "largest" ? values[values.length - 1] - values[values.length - 2] : values[1] - values[0])
          : Math.abs(values[0]) / 2 || 1;
        const next = end === "largest" ? [...values, values.at(-1)! + step] : [values[0] - step, ...values];
        setRange(axis.name, next.map(v => String(Math.round(v * 1e6) / 1e6)).join(", "));
        showSetup(true);
      } : undefined}
    />
  ) : null;

  const activeStage = activeTask?.stage ?? runStageText(activeRow?.stage);
  const activeStarted = activeRow?.createdAt ?? activeTask?.startedAt ?? now;
  const runTimeframe = (selected ? run?.settings.data.timeframe : data.timeframe) ?? "1d";
  const bar = barMs(runTimeframe);
  const displayedSymbols = selected ? run?.settings.data.symbols : data.symbols;
  const firstSymbolLabel = activeWork?.instrument?.symbol ?? (displayedSymbols?.length ? symbolEntryDisplay(displayedSymbols[0]) : t("Strategy"));
  const singleParamsSummary = useMemo(() => {
    if (!run || run.kind === "sweep" || !detail.parameters.length) return null;
    const parts = detail.parameters.slice(0, 3).map(item => {
      const val = run.settings.params[item.name] ?? item.default;
      if (val == null || typeof val === "object") return "";
      return `${paramLabel(item).label} ${typeof val === "boolean" ? (val ? t("On") : t("Off")) : String(val)}`;
    }).filter(Boolean);
    return parts.length ? parts.join(" · ") : null;
  }, [run, detail.parameters]);

  return <div
    className="qx-page fx-page"
    onKeyDownCapture={event => {
      if (pageView === "work" && event.currentTarget.contains(event.target as Node) && event.key === "Enter" && (event.ctrlKey || event.metaKey) && blocked === null && !isRunning) {
        event.preventDefault();
        if (event.target instanceof HTMLInputElement) event.target.blur();
        event.stopPropagation();
        validation.run(() => void startSingle().catch(fail));
      }
    }}
  >
    <DraftFields draft={draft} reveal={() => showSetup(true)}>
      <WorkbenchHead title={title} view={pageView} onView={view => { setChoosing(null); update({view}); }}
        actions={t("Strategy actions")} menu={menuItems}
        runs={{open: runsOpen, toggle: () => setRunsOpen(!runsOpen)}}
        setup={{open: setupOpen, toggle: () => showSetup(!setupOpen)}}
        code={{open: codeOpen, toggle: () => showCode(!codeOpen)}}
        chart={{open: chartOpen, toggle: () => setChartOpen(v => !v)}}
        progress={isRunning && <TxRunProgress
            run={activeRow ? `#${activeRow.number}` : t("Run")}
            stage={activeStage}
            value={activeTask?.pct ?? null}
            elapsed={elapsed((now - activeStarted) / 1000)}
            onStop={stopActive}
          />}
        run={<TxRunButton
            label={validation.label}
            kinds={validation.kinds}
            onRun={() => validation.run(() => void startSingle().catch(fail))}
            onKind={validation.onKind}
            disabled={blocked !== null}
            title={blocked ?? t("Run backtest (Ctrl+Enter)")}
          />}
        publish={canPublish ? openPublishDialog : undefined}
      >
        <DataSettingsChip objectId={detail.id} draft={draft}
          ctx={ctx}
          api={api}
          kind="strategy"
          data={data}
          defaults={defaults.value}
          defaultsError={defaults.error}
          boundary={defaults.boundary}
          open={dataOpen}
          onOpenChange={setDataOpen}
          onSave={async next => saved(await draft.save({data: next}))}
        />
      </WorkbenchHead>

    {cellReport.error && <p role="alert" className="sv-why">{cellReport.error}</p>}
    {restored?.note && (
      <div className="qx-note2 qx-restored-bar" role="status">
        <span>{restored.note}</span>
        <span className="tx-spacer" />
        <TxButton size="sm" variant="quiet" onClick={() => setRestored(null)}>{t("Dismiss")}</TxButton>
      </div>
    )}
    {error && <DraftError draft={draft} message={error} reset={() => setError(null)} fail={fail}/>}

    {/* Plan A 3-pane horizontal desk: Left Setup | Center Canvas (+ docked Runs bar) | Right Code */}
    <div className="qx-desk" ref={deskRef} data-overlay={overlay ? "" : undefined}>
      <aside hidden={!setupOpen} className="qx-setup-pane" aria-label={t("Setup")} style={{width: dragging?.setup ?? setupWidth}}>
            <SettingsColumn
              view={settingsView}
              parameters={detail.parameters}
              errors={detail.errors}
              params={params}
              library={library}
              refs={detail.refs ?? []}
              base={run}
              changed={changed}
              extraChangedCount={extraChangedCount}
              onParam={editParam}
              onRun={editRun}
              onRevert={revertSettings}
              onLine={(file, line) => goLine(file, line)}
              onSwitchRef={(fromVersionId, toVersionId) =>
                void draft.flush().then(() => sapi.switchRef(fromVersionId, toVersionId, detail.id)).then(async () => {
                  onDetail(await api.read(detail.id));
                  toast({title: t("Switched snapshot reference"), tone: "info"});
                }, fail)
              }
              onOpenLibraryVersion={onLibrary}
              ranges={ranges}
              rangeErrors={validation.plan.errors}
              combinations={validation.plan.total}
              onRange={setRange}
              walk={walkSettings}
              onWalk={patch => setWalkSettings(current => ({...current, ...patch}))}
            />
          </aside>
          {setupOpen && <div className="fx-vsplit" role="separator" aria-label={t("Resize setup")} onPointerDown={dragSetup} />}

      {/* Center canvas + independent docked resizable Runs bottom bar */}
      <div className="qx-center" ref={centerRef}>
        <div className="qx-canvas">
          {keepReport && (
            <div className="qx-results-wrap" style={pageView !== "results" ? {display: "none"} : undefined}>
              {run?.failure ? (
                <FailedBlock run={run} onLine={goLine} />
              ) : currentResultsError ? (
                <TxFailure title={t("Could not read this run’s results")} message={currentResultsError} />
              ) : !selected && runs !== null ? (
                <NoResultsYet lines={firstLines} toWork={() => switchView("work")} />
              ) : selected && validationPane && (!canReadResults || choosing === selected.id) ? (
                <div className="qx-work-scroll">
                  <div className="qx-work-head">
                    {canReadResults && choosing === selected.id && (
                      <TxButton size="sm" variant="quiet" onClick={() => setChoosing(null)}>
                        <TxIcon name="arrow-left" />{t("Results")}
                      </TxButton>
                    )}
                    <b>#{selected.number}</b>{when(selected.createdAt)}
                  </div>
                  {validationPane}
                </div>
              ) : selected && !canReadResults ? (
                <p className="fx-empty" role="status">{t("This run has no Results yet.")}</p>
              ) : run ? (
                <ResultsView
                  api={sapi}
                  run={run}
                  cell={activeCell}
                  cellLabel={chosenParams}
                  view={currentResults}
                  section={state.section}
                  onSection={id => update({section: id})}
                  parameters={detail.parameters}
                  multi={currentResults?.work?.kind === "multi"}
                  compare={usable(selected) ? comparePicker : undefined}
                  picker={
                    <>
                    <TxRunPicker
                      run={`#${run.number}`}
                      items={list.map(item => ({
                        id: item.id,
                        label: `#${item.number}`,
                        detail: item.createdAt ? when(item.createdAt) : "",
                        checked: item.id === selected?.id,
                        onSelect: () => update({runId: item.id}),
                      }))}
                    />
                    {run.kind === "sweep" && <TxButton size="sm" variant="quiet" onClick={() => setChoosing(run.id)} title={chosenParams || t("Combinations")}><span className="qw-cell-name">{chosenParams || t("Combinations")}</span><TxIcon name="chevron-down" /></TxButton>}
                    {run.kind === "walk_forward" && <TxButton size="sm" variant="quiet" onClick={() => setChoosing(run.id)}>{t("Windows")}</TxButton>}
                    </>
                  }
                  onStar={() => void sapi.annotate(run.id, {starred: !run.starred}).then(() => loadRuns(), fail)}
                  onNotebook={() => void sapi.createNotebookFromRun(run.id, activeCell, reviewName(detail.name, run.number, chosenParams)).then(created => onOpenObject(created.objectId), fail)}
                  onOrder={order => {
                    const isSingle = currentResults?.work?.kind === "single";
                    void sapi.trades(run.id, {since: Number(order.time ?? 0) - bar, until: Number(order.time ?? 0) + bar, cell: activeCell}).then(page => {
                      if (currentReport.current !== reportKey) return;
                      const found = page.rows.find(item => item.instrument === order.instrument) ?? page.rows[0] ?? null;
                      if (run.kind === "sweep" && activeCell != null) setInspectingCell({runId: run.id, cell: activeCell});
                      if (found) pickTrade(found, isSingle);
                      setDrillReport(reportKey);
                      update({view: "work", tab: "log", section: "orders"});
                    }, fail);
                  }}
                  onTrade={id => {
                    const isSingle = currentResults?.work?.kind === "single";
                    void sapi.trades(run.id, {id, cell: activeCell}).then(page => {
                      if (currentReport.current !== reportKey) return;
                      if (run.kind === "sweep" && activeCell != null) setInspectingCell({runId: run.id, cell: activeCell});
                      if (page.rows[0]) pickTrade(page.rows[0], isSingle);
                      setDrillReport(reportKey);
                      update({view: "work", tab: "trades"});
                    }, fail);
                  }}
                  onDrawdown={span => {
                    if (run.kind === "sweep" && activeCell != null) setInspectingCell({runId: run.id, cell: activeCell});
                    setDrillReport(reportKey);
                    setDrawdownSpan(span);
                    update({view: "work", tab: (currentResults?.work?.kind ?? activeWork?.kind) === "multi" ? "rebalances" : "trades"});
                  }}
                  onUse={() => askApply(run)}
                  byYear={byYear}
                  byYearBusy={byYearBusy}
                  onRunByYear={() => void handleRunByYear()}
                  costSensitivity={costSens}
                  costSensitivityBusy={costSensBusy}
                  onRunCostSensitivity={() => void handleRunCostSens()}
                  monteCarlo={monteCarlo}
                  monteCarloBusy={monteCarloBusy}
                  onRunMonteCarlo={() => void handleRunMonteCarlo()}
                />
              ) : (
                <div className="fx-pad"><TxSkeleton width="40%" /></div>
              )}
            </div>
          )}
          {pageView === "work" && (
            <div className="qx-work-scroll">
              {selected === null ? (
                runs === null ? <div className="fx-pad"><TxSkeleton width="40%" /></div> : <FirstRun title={t("Backtest inputs")} lines={firstLines} />
              ) : (
                <>
                  {/* Run context header */}
                  <div className="qx-work-head">
                    {inspecting && (
                      <TxButton size="sm" variant="quiet" onClick={() => setInspectingCell(null)}>
                        <TxIcon name="arrow-left" />{t("Combinations")}
                      </TxButton>
                    )}
                    <b>#{selected.number}</b>
                    {(chosenParams || singleParamsSummary) && <span>{chosenParams || singleParamsSummary}</span>}
                    {selected.createdAt > 0 && <span className="fx-t3">{when(selected.createdAt)}</span>}
                    {run?.settings.data.since && (
                      <span className="fx-t3 qx-per">
                        {dataToText(run.settings.data.since)} – {dataToText(run.dataTo ?? run.settings.data.until)}
                      </span>
                    )}
                    {run?.seconds ? <span className="fx-t3">{elapsed(run.seconds)}</span> : null}
                    {staleForValidation && <DraftDiffBadge runNumber={selected.number} diffs={diffItems} />}
                    {usable(selected) && comparePicker}
                    <span className="tx-spacer" />
                  </div>

                  {/* Failure / Running / Validation / Completed Work */}
                  {run?.failure ? (
                    <>
                      <FailedBlock run={run} onLine={goLine} onRetry={run.kind === "single" && !isRunning && !blocked ? () => void startSingle().catch(fail) : undefined} />
                      {run.failure.locals.length > 0 && (
                        <FailureLocals
                          run={run}
                          onNotebook={() => void sapi.createNotebookFromRun(run.id, activeCell, reviewName(detail.name, run.number, chosenParams)).then(created => onOpenObject(created.objectId), fail)}
                        />
                      )}
                    </>
                  ) : (selected.kind === "sweep" || (selected.kind === "walk_forward" && !wfHasFullReport)) && !inspecting ? (
                    validationPane
                  ) : isActive(selected) ? (
                    <div className="fx-empty" role="status">
                      <TxIcon name="refresh" />
                      <span>{activeStage}</span>
                    </div>
                  ) : activeWork ? (
                    <>
                      <KeyNumbersRow
                        work={activeWork}
                        lookahead={run?.lookaheadBadge ?? selected.lookaheadBadge}
                        compared={compareRow && !inspecting ? {label: `#${compareRow.number}`, stats: compareRow.stats} : null}
                        go={section => update({view: "results", section})}
                      />

                      {!chartOpen && activeWork.figures?.equity && (
                        <section className="qw-equity">
                          <TxButton size="sm" variant="quiet" aria-expanded={equityOpen} onClick={() => setEquityOpen(value => !value)}>
                            <TxIcon name={equityOpen ? "chevron-down" : "chevron"} />{t("Equity and drawdown")}
                          </TxButton>
                          {equityOpen && <MultiChart figure={activeWork.figures.equity} />}
                        </section>
                      )}

                      {chartOpen && (
                        <div className="qx-chart-section">
                          {single || drillSymbol !== null ? (
                            <div className="qx-mainchart">
                              <RunPrice
                                key={`${selected.id}:${activeWorkCell ?? "single"}:${drillSymbol ?? "single"}`}
                                runId={selected.id}
                                cell={activeWorkCell}
                                initialSymbol={drillSymbol ?? activeWork.instrument?.id}
                                compareTo={inspecting ? undefined : state.compareRunId}
                                trade={pickedTrade}
                                portfolio={!single}
                                head={{
                                  className: "qx-bh",
                                  title: (
                                    <>
                                      <h3>{drillSymbol ? drillSymbol : firstSymbolLabel}</h3>
                                      <span className="fx-t3 qx-s11">{timeframeLabel(runTimeframe)}</span>
                                    </>
                                  ),
                                  tools: !single ? (
                                    <TxButton size="sm" variant="quiet" onClick={() => setDrillSymbol(null)}>
                                      {t("Portfolio equity")}
                                    </TxButton>
                                  ) : undefined,
                                }}
                              />
                            </div>
                          ) : (
                            <div className="qx-blk">
                              <div className="qx-bh">
                                <h3>{t("Portfolio equity & drawdown")}</h3>
                                <span className="fx-t3 qx-s11">{t("{count} symbols", { count: activeWork.instrumentCount })}</span>
                                <span className="tx-spacer" />
                                {activeWork.instruments && activeWork.instruments.length > 0 && (
                                  <TxButton size="sm" variant="quiet" onClick={() => pickSymbol(activeWork.instruments![0].instrumentId)}>
                                    {t("Inspect symbol K-line")}
                                  </TxButton>
                                )}
                              </div>
                              <div className="qx-mainchart">
                                <MultiChart figure={activeWork.figures?.equity} />
                              </div>
                            </div>
                          )}
                        </div>
                      )}

                      {/* Detail tabs under chart */}
                      <div className="qx-work-details">
                        <div className="qx-detail-bar">
                          <TxSegmented
                            label={t("Details")}
                            size="sm"
                            value={activeWorkTab}
                            options={workTabs.map(item => ({value: item.id, label: item.label}))}
                            onChange={next => update({tab: next})}
                          />
                        </div>
                        <div className="qx-detail-body">
                          {activeWorkTab === "walk" && wfHasFullReport && validationPane}
                          {activeWorkTab === "trades" && (
                            <TradesTable
                              key={`${selected.id}:${activeWorkCell ?? "single"}:${selected.state}`}
                              api={sapi}
                              runId={selected.id}
                              cell={activeWorkCell}
                              currency={activeWork.currency}
                              multi={!single}
                              projection={activeWork.reportProjection}
                              picked={pickedTrade?.id ?? null}
                              onPick={pickTrade}
                              during={drawdownSpan}
                              onClearDuring={() => setDrawdownSpan(null)}
                            />
                          )}
                          {activeWorkTab === "rebalances" && (
                            <Holdings.Rebalances
                              api={sapi}
                              runId={selected.id}
                              cell={activeWorkCell}
                              during={drawdownSpan}
                              onClearDuring={() => setDrawdownSpan(null)}
                            />
                          )}
                          {activeWorkTab === "contributions" && activeWork.multi && (
                            <Holdings.Contributions
                              rows={activeWork.multi.byInstrument}
                              currency={activeWork.currency}
                              onPickSymbol={pickSymbol}
                            />
                          )}
                          {activeWorkTab === "log" && (
                            <LogList
                              api={sapi}
                              runId={selected.id}
                              cell={activeWorkCell}
                              trade={pickedTrade?.id ?? null}
                              kinds={logKinds}
                              onKinds={setLogKinds}
                              onTrade={id => {
                                void sapi.trades(selected.id, {id, cell: activeWorkCell}).then(page => {
                                  if (page.rows[0]) pickTrade(page.rows[0]);
                                }, () => {});
                              }}
                            />
                          )}
                        </div>
                      </div>
                    </>
                  ) : (
                    <div className="fx-pad"><TxSkeleton width="40%" /></div>
                  )}
                </>
              )}
            </div>
          )}
        </div>

        {/* Independent docked resizable Runs bottom bar */}
        {runsOpen && (
          <>
            <div
              className="fx-hgut"
              role="separator"
              aria-label={t("Resize runs bar")}
              onPointerDown={dragRuns}
              onDoubleClick={() => update({bottom: undefined})}
            />
            <div className="qx-runs-dock-wrap" style={{flex: `0 0 ${dragging?.runs ?? runsHeight}px`}}>
              <RunsDock
                runs={list}
                selectedId={selected?.id ?? null}
                compareId={compareRow?.id ?? null}
                checkingLookaheadId={checkingLookaheadId}
                activeCell={activeCell}
                onSelect={runId => update({runId})}
                onCompare={runId => update({compareRunId: runId})}
                onStar={row => void sapi.annotate(row.id, {starred: !row.starred}).then(() => loadRuns(), fail)}
                onNote={(row, note) => void sapi.annotate(row.id, {note}).then(() => loadRuns(), fail)}
                onApply={askApply}
                onDelete={row => {
                  void sapi.deleteRun(row.id).then(async () => {
                    if (state.runId === row.id) update({runId: undefined});
                    await loadRuns();
                  }, fail);
                }}
                onCheckLookahead={row => void handleCheckLookahead(row)}
                onClose={() => setRunsOpen(false)}
              />
            </div>
          </>
        )}
      </div>

      {/* Right Code pane (developer.project_editor) */}
      {(codeOpen || state.side === "both" || state.side === "code") && (
          <>
            {codeOpen && <div className="fx-vsplit" role="separator" aria-label={t("Resize code")} onPointerDown={dragCode} />}
            <section hidden={!codeOpen} className="fx-code qx-code-pane" aria-label={t("Code")} style={{flexBasis: `${Math.round((dragging?.code ?? codeRatio) * 100)}%`}}>
            <CodeArea
              ctx={ctx}
              projectId={devProjectId}
              rootUri={rootUri}
              treeTitle={detail.name}
              entryUri={detail.entryUri}
              marks={marks}
              line={codeLine?.line}
              request={codeLine?.request}
              tree={codeTree}
              onTree={setCodeTree}
              onHide={() => showCode(false)}
              onOpenDeveloper={() => {
                if (detail.entryUri) {
                  void ctx.platform.panels.openTarget({module: "developer", panelType: "main", objectId: `file:${detail.entryUri}`}).catch(fail);
                }
              }}
              onChanged={change => {
                setCodeDirty(change.dirty);
                if (!change.dirty) void api.read(detail.id).then(onDetail, fail);
              }}
              status={
                <>
                  <span>{detail.entry}</span>
                  <TxButton size="sm" variant="quiet" onClick={() => void openCommonCode(ctx, api).catch(fail)}>{t("Open common code")}</TxButton>
                  <span className="tx-spacer" />
                  <span>{t("Ctrl+Enter runs")}</span>
                </>
              }
            />
          </section>
        </>
      )}
    </div>

    {/* Publish immutable strategy_returns snapshot dialog */}
    <TxDialog
      open={publishOpen}
      onOpenChange={setPublishOpen}
      title={t("Publish strategy returns snapshot")}
      footer={
        <>
          <TxButton onClick={() => setPublishOpen(false)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" disabled={publishBusy} onClick={() => void submitPublish()}>
            {publishBusy ? t("Publishing…") : t("Publish snapshot")}
          </TxButton>
        </>
      }
    >
      <div className="qx-publish-form">
        <p className="qx-muted">{t("Creates an immutable strategy returns snapshot version in the global library from run #{number}.", { number: selected?.number ?? "" })}</p>
        <p>{[chosenParams, universeText(run?.settings.data ?? {}, null),
          run?.settings.data.since, run?.dataTo].filter(Boolean).join(" · ")}</p>
        <div className="qx-data-grid">
          <span className="qx-data-key">{t("Snapshot name")}</span>
          <TxInput aria-label={t("Snapshot name")} value={publishName} onChange={e => setPublishName(e.target.value)} />
          <span className="qx-data-key">{t("Note")}</span>
          <TxInput aria-label={t("Note")} placeholder={t("Optional release note")} value={publishNote} onChange={e => setPublishNote(e.target.value)} />
        </div>
      </div>
    </TxDialog>
    {restoreDialog}
    </DraftFields>
  </div>;
}

export { plain };
