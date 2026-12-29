import { useProjection, useCompared } from "../shared/projection";
import { useHistory } from "../shared/history";
import { t } from "../i18n";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  formatShortcut, TxButton, TxDialog, TxFailure, TxIcon, TxInput, TxSkeleton,
  type ModuleContext, type TxMenuItem,
} from "@talyx/sdk";
import { TxRunProgress } from "../ui";
import { WorkbenchHead, ModePicker, RunContext, reviewName, useRunIdentity } from "../shared/Workbench";
import { WorkbenchDesk } from "../shared/WorkbenchDesk";
import { useWorkbenchRunActions, useWorkbenchRuntime } from "../shared/useWorkbenchRuntime";
import { RunsDock, type RunsDockColumn } from "../shared/RunsDock";
import { DataSettingsChip, dateCaption } from "../DataSettings";
import { PrecheckDialogs, type RunPrecheckOverrides } from "../shared/PrecheckDialogs";
import { useRunPrecheck } from "../shared/useRunPrecheck";
import { CodeArea } from "../shared/CodeArea";
import { FirstRun, NoResultsYet, type FirstLine } from "../shared/FirstRun";
import { restoreNotice } from "../shared/restored";
import { elapsed, nf, pc, pct, sgn, toneClass } from "../shared/format";
import {
  dataReady, openCommonCode, runStageText, universeText, useEvent,
  type Api, type ObjectDetail,
} from "../objects";
import {
  fetchOptionalPackages,
  indexOptionalPackages,
  isOptionalPackageId,
  parseOptionalPackageMissing,
  type OptionalPackageId,
  type OptionalPackagesMap,
} from "../optionalPackages";
import type { ShellState } from "../QuantShell";
import {
  defaultSignalTab,
  extractSignalMode,
  extractSignalRefs,
  isSignalActive,
  isSignalUsable,
  signalApi,
  signalDiffEntries,
  signalModeLabel,
  SIGNAL_MODES,
  type FormulaError,
  type FormulaWarning,
  type SignalInputsPreflight,
  type SignalLibraryCandidate,
  type SignalMode,
  type SignalOptions,
  type SignalRunRow,
  type SignalTabId,
} from "./api";
import { SignalFormulaBar } from "./SignalFormulaBar";
import { SignalSetup, ALGO_LABELS, FEATURE_SETS, signalUniverseFlags } from "./SignalSetup";
import { OptionalPackageInstallDialog, type OptionalPackagePromptTarget } from "./OptionalPackageInstallDialog";
import { SplitPreview } from "./SplitPreview";
import { SignalWork } from "./SignalWork";
import { SignalResults } from "./SignalResults";
import "./signal.css";

const SIGNAL_RUN_COLUMNS: RunsDockColumn<SignalRunRow>[] = [
  {
    key: "rankIc",
    header: t("Rank IC"),
    cellClassName: row => toneClass(row.metrics?.rankIc),
    render: row => (row.metrics?.rankIc != null ? sgn(row.metrics.rankIc, 4) : "—"),
  },
  {
    key: "icir",
    header: "ICIR",
    render: row => (row.metrics?.icir != null ? nf(row.metrics.icir, 2) : "—"),
  },
  {
    key: "longShortNet",
    header: t("Long-short net"),
    cellClassName: row => toneClass(row.metrics?.longShortNet),
    render: row => (row.metrics?.longShortNet != null ? pc(row.metrics.longShortNet, 2) : "—"),
  },
  {
    key: "turnover",
    header: t("Turnover"),
    render: row => (row.metrics?.turnover != null ? pct(row.metrics.turnover, 0) : "—"),
  },
];

export function applySignalDataPatch<T extends { freezeId?: string | null }>(data: T, patch: Partial<T>): T {
  const clearsFreeze =
    "filingDateMode" in patch
    || "rawFinancials" in patch
    || "derivedSeries" in patch
    || "extras" in patch;
  return { ...data, ...patch, ...(clearsFreeze ? { freezeId: null } : {}) };
}

export function SignalPage({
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
  const sapi = useMemo(() => signalApi(ctx), [ctx]);
  const mode: SignalMode = extractSignalMode(detail);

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

  // ── Options (47 operators, fields, algorithms, code parameters, backend timeframe capabilities) ──
  const [optionsState, setOptionsState] = useState<{ objectId: string; version: number; value: SignalOptions } | null>(null);
  const options = optionsState?.objectId === detail.id ? optionsState.value : null;
  const freshOptions = optionsState?.objectId === detail.id && optionsState.version === detail.version ? optionsState.value : null;
  const optionsSeq = useRef(0);
  const loadOptions = useCallback(() => {
    const seq = ++optionsSeq.current;
    const reqObjectId = detail.id;
    const reqVersion = detail.version;
    void sapi.readOptions(reqObjectId).then(
      res => { if (seq === optionsSeq.current) setOptionsState({ objectId: reqObjectId, version: reqVersion, value: res }); },
      reason => { if (seq === optionsSeq.current) fail(reason); },
    );
  }, [sapi, detail.id, detail.version, fail]);
  useEffect(() => { loadOptions(); }, [loadOptions, mode]);

  // ── Optional ML packages status (XGBoost / CatBoost) ──
  const [optionalPackages, setOptionalPackages] = useState<OptionalPackagesMap | null>(null);
  const [installDialog, setInstallDialog] = useState<{
    target: OptionalPackagePromptTarget;
    resumeOverrides?: RunPrecheckOverrides;
  } | null>(null);
  const optPkgSeq = useRef(0);
  const loadOptionalPackages = useCallback(() => {
    const seq = ++optPkgSeq.current;
    void fetchOptionalPackages(ctx).then(
      res => {
        if (seq === optPkgSeq.current) setOptionalPackages(indexOptionalPackages(res));
      },
      reason => {
        console.warn("Reading optional ML packages status failed:", reason);
      },
    );
  }, [ctx]);
  useEffect(() => {
    if (mode === "tabular_ml") loadOptionalPackages();
  }, [mode, loadOptionalPackages]);
  useEvent(ctx, "quant.optional_packages_changed", () => {
    if (mode === "tabular_ml") loadOptionalPackages();
  });

  const openOptionalInstall = useCallback(
    (pkgId: OptionalPackageId, resume?: { overrides?: RunPrecheckOverrides }) => {
      const info = optionalPackages?.[pkgId];
      const alreadyInstalling = info?.status === "installing";
      setInstallDialog({
        target: {
          id: pkgId,
          displayName: info?.displayName ?? ALGO_LABELS[pkgId] ?? pkgId,
          version: info?.version,
          estimatedDownloadMb: info?.estimatedDownloadMb ?? (pkgId === "catboost" ? 95.6 : 46.7),
          autoResume: Boolean(resume),
          alreadyInstalling,
          existingTaskId: alreadyInstalling ? (info?.taskId ?? null) : null,
          initialProgress: alreadyInstalling && info?.progress
            ? {
                stage: info.progress.stage ?? undefined,
                progress: info.progress.progress ?? undefined,
                pct: info.progress.progress ?? null,
                message: info.progress.message ?? undefined,
              }
            : null,
        },
        resumeOverrides: resume?.overrides,
      });
    },
    [optionalPackages],
  );

  // ── Local draft state for formula, params, run, libraryInputs ──
  const [formula, setFormula] = useState<string>(detail.settings.formula ?? "");
  const [formulaErr, setFormulaErr] = useState<FormulaError | null>(null);
  const [formulaWarnings, setFormulaWarnings] = useState<FormulaWarning[]>([]);
  const [validatingFormula, setValidatingFormula] = useState(false);
  const [writingCode, setWritingCode] = useState(false);

  const [editedData, setEditedData] = useState(detail.settings.data);
  const data = editedData;
  const [editedParams, setParams] = useState<Record<string, unknown>>({ ...(detail.settings.params ?? {}) });
  const [editedRun, setRunCfg] = useState<Record<string, unknown>>({ ...(detail.settings.run ?? {}) });
  const effective = options?.mode === mode ? options.effective : null;
  const params = { ...effective?.params, ...editedParams };
  const runCfg = { ...effective?.run, ...editedRun };
  const [libraryInputs, setLibraryInputs] = useState<Record<string, string | null>>({ ...(detail.libraryInputs ?? {}) });

  useEffect(() => {
    if (draft.dirty) return;
    setEditedData(detail.settings.data);
    setFormula(detail.settings.formula ?? "");
    setParams({ ...detail.settings.params });
    setRunCfg({ ...detail.settings.run });
    setLibraryInputs({ ...detail.libraryInputs });
  }, [detail, draft]);
  const scheduleSave = draft.change;
  const [offerCopy, setOfferCopy] = useState(false);

  // Instant debounced formula validation in formula mode (including capability pre-check warnings)
  const dataKey = JSON.stringify(data);
  useEffect(() => {
    if (mode !== "formula") { setFormulaErr(null); setFormulaWarnings([]); setValidatingFormula(false); return; }
    let live = true;
    setValidatingFormula(true);
    const timer = setTimeout(() => {
      void sapi.validateFormula(formula, detail.id, data.rawFinancials ?? []).then(
        res => {
          if (!live) return;
          setFormulaErr(res.valid ? null : (res.errors[0] ?? { kind: "syntax", at: 0, length: 0, message: t("Invalid formula") }));
          setFormulaWarnings(res.warnings ?? []);
          setValidatingFormula(false);
        },
        reason => {
          if (!live) return;
          setFormulaErr({ kind: "syntax", at: 0, length: 0, message: reason instanceof Error ? reason.message : String(reason) });
          setFormulaWarnings([]);
          setValidatingFormula(false);
        },
      );
    }, 220);
    return () => { live = false; clearTimeout(timer); };
  }, [mode, formula, detail.id, dataKey, sapi]);

  const handleFormulaChange = (next: string) => {
    setFormula(next);
    scheduleSave({ formula: next });
  };

  const savedDataKey = JSON.stringify(detail.settings.data);
  const resolvedMarkets = !draft.dirty || dataKey === savedDataKey ? freshOptions?.markets : undefined;
  const activeUniverseFlags = useMemo(() => signalUniverseFlags(data, resolvedMarkets), [data, resolvedMarkets]);
  const optionsForSetup = useMemo(
    () => (options?.mode === mode ? { ...options, markets: resolvedMarkets } : null),
    [options, mode, resolvedMarkets],
  );

  const handleSaveDataSettings = async (next: typeof data) => {
    const curNeutralize = String(runCfg.neutralize ?? "none");
    const nextFlags = signalUniverseFlags(next);
    if (curNeutralize !== "none" && nextFlags.resolved && !nextFlags.hasEquity) {
      saved(await draft.save({ data: next, run: { ...runCfg, neutralize: "none" } }));
      return;
    }
    const updated = await draft.save({ data: next });
    saved(updated);
    if (curNeutralize !== "none" && !nextFlags.resolved) {
      const opts = await sapi.readOptions(updated.id);
      if (!signalUniverseFlags(next, opts.markets).hasEquity) {
        saved(await draft.save({ run: { ...runCfg, neutralize: "none" } }));
      }
    }
  };

  const handleDataPatch = (patch: Partial<typeof data>) => {
    const next = applySignalDataPatch(data, patch);
    setEditedData(next);
    scheduleSave({ data: next });
  };

  const handleParamsChange = (patch: Record<string, unknown>) => {
    const next = { ...params, ...patch };
    setParams(next);
    scheduleSave({ params: next });
  };

  const handleRunCfgChange = (patch: Record<string, unknown>) => {
    const next = { ...runCfg, ...patch };
    setRunCfg(next);
    scheduleSave({ run: next });
  };

  const handleLibraryInputsChange = (next: Record<string, string | null>) => {
    setLibraryInputs(next);
    scheduleSave({ libraryInputs: next });
  };

  const handleSwitchMode = async (nextMode: SignalMode) => {
    if (nextMode === mode) return;
    setError(null);
    try {
      await draft.transform(base => api.settings(base, { mode: nextMode }));
    } catch (reason) {
      fail(reason);
    }
  };

  const handleWriteAsCode = async () => {
    setWritingCode(true);
    setError(null);
    try {
      await draft.transform(base => api.settings(base, { writeAsCode: true }));
      toast({ title: t("Converted formula to Python code"), tone: "info" });
    } catch (reason) {
      if (reason instanceof Error && "code" in reason && reason.code === "conflict") setOfferCopy(true);
      fail(reason);
    } finally {
      setWritingCode(false);
    }
  };

  // ── Library candidates & Preflight (validate_object mode="signal_inputs") ──
  const [libraryCandidates, setLibraryCandidates] = useState<SignalLibraryCandidate[] | null>(null);
  const [checked, setChecked] = useState<{ key: string; result: SignalInputsPreflight } | null>(null);
  const inputKey = (obj: ObjectDetail) => obj.id + ":" + obj.version + ":" + obj.settings.mode;
  const preflight = checked?.key === inputKey(detail) && !draft.dirty ? checked.result : null;
  const [preflightBusy, setPreflightBusy] = useState(false);
  const checkSeq = useRef(0);

  const loadLibrary = useCallback(() => {
    void sapi.listSignalLibrary().then(setLibraryCandidates, fail);
  }, [sapi, fail]);

  const handlePreflight = async () => {
    setPreflightBusy(true);
    setError(null);
    try {
      const base = await draft.flush();
      const seq = ++checkSeq.current;
      const res = await sapi.validateInputs(base.id);
      if (seq === checkSeq.current) setChecked({ key: inputKey(base), result: res });
    } catch (reason) {
      fail(reason);
    } finally {
      setPreflightBusy(false);
    }
  };

  // ── Runs list & active run ──
  const { runs, list, selected, compareRow, loadRuns } = useHistory(
    ctx, detail.id, state, sapi.runs, isSignalUsable, fail,
  );
  const activeRow = list.find(isSignalActive) ?? null;

  // ── Selected & compared run results (uncompacted GET /runs/{id}?part=results) ──
  const summary = useProjection(selected ? selected.id + ":" + selected.state : "",
    () => sapi.runSummary(selected!.id), value => isSignalActive(value));
  const runSummary = summary.value;
  const finished = runSummary?.state === "completed" ? runSummary : null;
  const runIdentity = useRunIdentity(ctx, finished?.id, finished?.projectDigest);
  const signalDiffs = useMemo(
    () => signalDiffEntries(
      {
        mode,
        data,
        formula,
        params,
        run: runCfg,
        libraryInputs,
        refs: extractSignalRefs(detail),
        projectDigest: detail.projectDigest,
        codeDirty,
      },
      finished,
      runIdentity,
    ),
    [mode, data, formula, params, runCfg, libraryInputs, detail, codeDirty, finished, runIdentity],
  );
  const { bundle, compareBundle, error: readError } = useCompared(finished?.id, compareRow?.id, sapi.results);
  const activeTab: SignalTabId = (state.tab as SignalTabId | undefined) ?? defaultSignalTab(bundle);
  const bundleError = summary.error ?? readError;

  const {
    isRunning, now, stopActive, handleStar, handleNote, handleDelete,
    checkingLookaheadId, handleCheckLookahead,
  } = useWorkbenchRunActions({
    runClient: sapi,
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

  const startSignalRun = async (overrides?: RunPrecheckOverrides, justInstalledPkg?: OptionalPackageId) => {
    if (isRunning) return;
    if (!dataReady(data)) { setDataOpen("symbols"); return; }
    if (mode === "formula" && (formulaErr !== null || !formula.trim())) {
      setError(formulaErr?.message ?? t("Enter a valid formula first"));
      return;
    }
    if (mode === "tabular_ml") {
      const algo = String(params.algorithm ?? "");
      if (isOptionalPackageId(algo) && algo !== justInstalledPkg) {
        const optPkg = optionalPackages?.[algo];
        if (optPkg?.status === "not_installed" || optPkg?.status === "installing") {
          clearError();
          openOptionalInstall(algo, { overrides });
          return;
        }
      }
    }
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      const base = await draft.flush();
      if (mode === "formula" && validatingFormula) {
        const validated = await sapi.validateFormula(
          base.settings.formula ?? "",
          detail.id,
          base.settings.data.rawFinancials ?? [],
        );
        if (!validated.valid) { setFormulaErr(validated.errors[0]); return; }
      }
      const { taskId, done } = await sapi.startRun(detail.id, p => {
        setActiveTask(prev => ({
          taskId: p.taskId ?? prev?.taskId ?? "",
          stage: runStageText(p.stage),
          pct: p.pct ?? null,
          startedAt,
        }));
      }, overrides);
      setActiveTask({ taskId, stage: t("Running signal"), pct: null, startedAt });
      void loadRuns();
      const result = await done;
      const runId = String((result as { runId?: string; id?: string })?.runId ?? (result as { id?: string })?.id ?? "");
      const runNumber = typeof (result as { number?: unknown })?.number === "number" ? (result as { number: number }).number : undefined;
      await loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      setActiveTask(null);
      const missingOpt = parseOptionalPackageMissing(reason);
      if (missingOpt) {
        clearError();
        const known = optionalPackages?.[missingOpt.package];
        const alreadyInstalling = known?.status === "installing";
        setInstallDialog({
          target: {
            id: missingOpt.package,
            displayName: missingOpt.displayName,
            version: known?.version,
            estimatedDownloadMb: missingOpt.estimatedDownloadMb,
            autoResume: true,
            alreadyInstalling,
            existingTaskId: alreadyInstalling ? (known?.taskId ?? null) : null,
            initialProgress: alreadyInstalling && known?.progress
              ? {
                  stage: known.progress.stage ?? undefined,
                  progress: known.progress.progress ?? undefined,
                  pct: known.progress.progress ?? null,
                  message: known.progress.message ?? undefined,
                }
              : null,
          },
          resumeOverrides: overrides,
        });
        await loadRuns();
        return;
      }
      if (precheck.interceptError(reason, retry => void startSignalRunRef.current(retry))) {
        await loadRuns();
        return;
      }
      fail(reason);
      await loadRuns();
    } finally {
      setActiveTask(null);
    }
  };
  const startSignalRunRef = useRef(startSignalRun);
  startSignalRunRef.current = startSignalRun;

  // ── Apply run & Publish snapshot ──
  const handleApplyRun = (target: SignalRunRow) => confirmRestore(reviewName(detail.name, target.number), async () => {
    try {
      const res = await draft.apply(target.id);
      update({ view: "work" });
      const note = restoreNotice(res as { commonCodeDiff?: string[] });
      setRestored(note || t("Applied settings from #{number}", { number: target.number }));
    } catch (reason) {
      fail(reason);
    }
  });

  const [publishOpen, setPublishOpen] = useState(false);
  const [publishName, setPublishName] = useState("");
  const [publishNote, setPublishNote] = useState("");
  const [publishBusy, setPublishBusy] = useState(false);
  useEffect(() => setPublishOpen(false), [selected?.id]);

  const openPublish = () => {
    setPublishName(detail.name);
    setPublishNote("");
    setPublishOpen(true);
  };
  const submitPublish = async () => {
    if (!selected || !isSignalUsable(selected)) return;
    setPublishBusy(true);
    try {
      const res = await sapi.publishSnapshot(selected.id, publishName.trim() || detail.name, publishNote.trim() || undefined);
      setPublishOpen(false);
      toast({ title: t("Published {name} v{version}", { name: res.name, version: res.version }), tone: "info" });
      await loadRuns();
    } catch (reason) {
      fail(reason);
    } finally {
      setPublishBusy(false);
    }
  };

  const firstLines: FirstLine[] = [{ label: t("Mode"), value: signalModeLabel(mode) }];
  if (mode === "tabular_ml") {
    firstLines.push(
      { label: t("Algorithm"), value: ALGO_LABELS[String(params.algorithm)], onClick: () => panes.showSetup(true) },
      { label: t("Feature set"), value: FEATURE_SETS.find(item => item.value === params.featureSet)?.label, onClick: () => panes.showSetup(true) },
    );
  }
  firstLines.push(
    { label: t("Universe"), value: universeText(data, null) ?? t("Choose symbols"), missing: !universeText(data, null), onClick: () => setDataOpen("symbols") },
  );
  if (dataReady(data)) firstLines.push(
    { label: t("Interval"), value: data.timeframe === "1d" ? t("Daily") : data.timeframe, onClick: () => setDataOpen("interval") },
    { label: t("Range"), value: dateCaption(data), onClick: () => setDataOpen("date") },
  );

  const menuItems: TxMenuItem[] = [
    ...(selected && isSignalUsable(selected)
      ? [{ id: "apply", label: t("Apply run settings"), icon: "refresh" as const, onSelect: () => void handleApplyRun(selected) }]
      : []),
    { id: "common", label: t("Open common code"), icon: "folder", onSelect: () => void openCommonCode(ctx, api).catch(fail) },
    ...menu,
  ];

  const runBlocked = !dataReady(data)
    ? t("Set data first")
    : mode === "formula" && formulaErr !== null
      ? formulaErr.message
      : null;

  return (
    <WorkbenchDesk
      className="sg-page"
      draft={draft}
      pageView={pageView}
      canCtrlEnter={!isRunning}
      onCtrlEnter={() => void startSignalRun()}
      head={
        <WorkbenchHead
          title={title}
          view={pageView}
          onView={view => update({ view })}
          actions={t("Signal actions")}
          menu={menuItems}
          runs={{ open: runsOpen, toggle: toggleRuns }}
          setup={{ open: panes.setupOpen, toggle: () => panes.showSetup(!panes.setupOpen) }}
          code={mode === "code" ? { open: panes.codeOpen, toggle: () => panes.showCode(!panes.codeOpen) } : undefined}
          mode={
            <ModePicker
              label={t("Signal mode")}
              value={mode}
              options={SIGNAL_MODES.map(m => ({ value: m, label: signalModeLabel(m) }))}
              onChange={next => void handleSwitchMode(next as SignalMode)}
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
            <TxButton variant="primary" disabled={runBlocked !== null} title={runBlocked ?? t("Run signal ({shortcut})", { shortcut: formatShortcut("Ctrl+Enter") })} onClick={() => void startSignalRun()}>
              <TxIcon name="play" />{t("Run signal")}
            </TxButton>
          }
          publish={selected && isSignalUsable(selected) ? openPublish : undefined}
        >
          <DataSettingsChip
            objectId={detail.id}
            draft={draft}
            ctx={ctx}
            api={api}
            kind="signal"
            data={data}
            defaults={null}
            defaultsError={null}
            boundary={null}
            timeframeOptions={freshOptions?.timeframes ?? null}
            resolvedMarkets={resolvedMarkets}
            open={dataOpen}
            onOpenChange={setDataOpen}
            onSave={handleSaveDataSettings}
          />
        </WorkbenchHead>
      }
      restored={restored}
      onDismissRestored={() => setRestored(null)}
      error={error}
      onClearError={clearError}
      fail={fail}
      panes={panes}
      setupLabel={t("Signal setup")}
      setup={
        <SignalSetup
          ctx={ctx}
          mode={mode}
          data={data}
          options={optionsForSetup}
          params={params}
          runCfg={runCfg}
          libraryInputs={libraryInputs}
          refs={extractSignalRefs(detail)}
          codeParameters={options?.parameters ?? detail.parameters}
          codeErrors={options?.codeErrors ?? detail.errors}
          selectedRun={selected}
          libraryCandidates={libraryCandidates}
          preflight={preflight}
          preflightBusy={preflightBusy}
          checkingLookahead={checkingLookaheadId !== null}
          optionalPackages={optionalPackages}
          onInstallOptionalPackage={pkgId => openOptionalInstall(pkgId)}
          onDataChange={handleDataPatch}
          onParamsChange={handleParamsChange}
          onRunChange={handleRunCfgChange}
          onLibraryInputsChange={handleLibraryInputsChange}
          onLoadLibrary={loadLibrary}
          onLoadItemVersions={sapi.readLibraryItemVersions}
          onSwitchRef={(fromVid, toVid) =>
            void draft.flush().then(() => sapi.switchRef(fromVid, toVid, detail.id)).then(async () => {
              onDetail(await api.read(detail.id));
              toast({ title: t("Switched snapshot reference"), tone: "info" });
            }, fail)
          }
          onOpenLibraryVersion={onLibrary}
          onPreflight={() => void handlePreflight()}
          onOpenCommonCode={() => void openCommonCode(ctx, api).catch(fail)}
          onCheckLookahead={() => { if (selected) void handleCheckLookahead(selected); }}
          onCodeErrorLine={goLine}
          onError={fail}
        />
      }
      topSlot={
        <>
          {pageView === "work" && mode === "formula" && (
            <SignalFormulaBar
              value={formula}
              error={formulaErr}
              warnings={formulaWarnings}
              validating={validatingFormula}
              operators={options?.operatorSpecs ?? []}
              fields={options?.fields ?? []}
              fieldSpecs={freshOptions?.fieldSpecs ?? options?.fieldSpecs}
              universeFlags={activeUniverseFlags}
              derivedSeries={data.derivedSeries}
              libraryKeys={Object.entries(libraryInputs).filter(([, v]) => Boolean(v)).map(([k]) => k)}
              onChange={handleFormulaChange}
              onRun={() => void startSignalRun()}
              onWriteAsCode={() => void handleWriteAsCode()}
              writingCode={writingCode}
            />
          )}
          {selected && (
            <RunContext
              run={selected}
              runs={list}
              data={runSummary?.settings.data}
              until={runSummary?.resolvedUntil}
              changed={pageView === "work" && !!finished && signalDiffs.length > 0}
              diffs={pageView === "work" && finished ? signalDiffs : []}
              comparison={compareRow}
              onSelect={runId => update({ runId })}
              onCompare={compareRunId => update({ compareRunId })}
              comparable={row => isSignalUsable(row)}
              extra={selected.mode && signalModeLabel(selected.mode)}
            />
          )}
        </>
      }
      canvas={
        selected?.state === "failed" ? (
          <div className="sg-pad">
            <TxFailure
              title={t("Signal run #{number} failed", { number: selected.number })}
              message={selected.message ?? runSummary?.message ?? t("Execution failed")}
            />
          </div>
        ) : bundleError ? (
          <div className="sg-pad">
            <TxFailure title={t("Could not read signal results")} message={bundleError} />
          </div>
        ) : pageView === "results" ? (
          selected && isSignalUsable(selected) ? (
            bundle && bundle.runId === selected.id ? (
              <SignalResults
                key={bundle.runId}
                sapi={sapi}
                bundle={bundle}
                compareBundle={compareBundle}
                compareRunId={compareRow?.id}
                compareNumber={compareRow?.number}
                activeTab={activeTab}
                onTab={next => update({ tab: next })}
                legacyCalc={Boolean(finished?.legacyCalc ?? selected.legacyCalc)}
                onRerun={(finished?.runKind ?? selected.runKind) === "single" && finished != null && finished.editableObjectId !== null ? () => void startSignalRun() : undefined}
                rerunning={isRunning}
              />
            ) : (
              <div className="sg-pad"><TxSkeleton width="60%" /></div>
            )
          ) : (
            <NoResultsYet lines={firstLines} toWork={() => update({ view: "work" })} />
          )
        ) : selected === null && runs !== null ? (
          mode === "multi_factor" && preflight?.correlationMatrix ? (
            <SignalWork
              mode={mode}
              run={null}
              bundle={null}
              compareBundle={null}
              liveCorrelation={preflight.correlationMatrix}
              onOpenTab={tab => update({ view: "results", tab })}
            />
          ) : (
            <FirstRun title={t("Signal inputs")} lines={firstLines}>
              {mode === "tabular_ml" && <SplitPreview params={params} run={runCfg} preflight={preflight} onEdit={!panes.setupOpen ? () => panes.showSetup(true) : undefined} />}
            </FirstRun>
          )
        ) : (
          <SignalWork
            mode={selected?.mode ?? mode}
            run={runSummary}
            bundle={bundle && bundle.runId === selected?.id ? bundle : null}
            compareBundle={compareBundle}
            compareNumber={compareRow?.number}
            liveCorrelation={null}
            onOpenTab={tab => update({ view: "results", tab })}
          />
        )
      }
      runsOpen={runsOpen}
      onResetRunsHeight={() => update({ bottom: undefined })}
      runsDock={
        <RunsDock<SignalRunRow>
          runs={list}
          selectedId={selected?.id ?? null}
          compareId={compareRow?.id ?? null}
          checkingLookaheadId={checkingLookaheadId}
          kindHeader={t("Mode")}
          kindText={row => (row.mode ? signalModeLabel(row.mode) : "—")}
          columns={SIGNAL_RUN_COLUMNS}
          emptyText={t("No runs yet. Press Run signal to record the first run.")}
          isActive={isSignalActive}
          canCompare={(row, isSelected) => isSignalUsable(row) && !isSelected}
          canApply={isSignalUsable}
          canCheckLookahead={row => isSignalUsable(row) && row.mode === "code"}
          notePlaceholder={row => row.formula ?? ""}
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
          <TxDialog
            open={offerCopy}
            onOpenChange={setOfferCopy}
            title={t("Keep the existing code?")}
            footer={
              <>
                <TxButton onClick={() => setOfferCopy(false)}>{t("Cancel")}</TxButton>
                <TxButton
                  variant="primary"
                  onClick={() => void draft.flush().then(() => api.convertCopy(detail.id)).then(copy => onOpenObject(copy.objectId), fail)}
                >
                  {t("Create a copy")}
                </TxButton>
              </>
            }
          >
            {t("Convert the saved formula in a new project and keep the existing Python files.")}
          </TxDialog>
          <TxDialog
            open={publishOpen}
            onOpenChange={setPublishOpen}
            title={t("Publish signal snapshot")}
            footer={
              <>
                <TxButton onClick={() => setPublishOpen(false)}>{t("Cancel")}</TxButton>
                <TxButton variant="primary" disabled={publishBusy} onClick={() => void submitPublish()}>
                  {publishBusy ? t("Publishing…") : t("Publish")}
                </TxButton>
              </>
            }
          >
            <div className="qx-publish-form">
              <strong>{[selected && "#" + selected.number, finished?.settings.data?.since, finished?.resolvedUntil].filter(Boolean).join(" · ")}</strong>
              <p className="fx-t2">
                {t("Saves this run’s cross-sectional signal values as an immutable snapshot version in Library for downstream multi-factor models and strategies.")}
              </p>
              <TxInput
                aria-label={t("Snapshot name")}
                placeholder={detail.name}
                value={publishName}
                onChange={event => setPublishName(event.target.value)}
              />
              <TxInput
                aria-label={t("Note (optional)")}
                placeholder={t("Note (optional)")}
                value={publishNote}
                onChange={event => setPublishNote(event.target.value)}
              />
            </div>
          </TxDialog>
          {restoreDialog}
          <PrecheckDialogs
            ctx={ctx}
            intercept={precheck.intercept}
            busy={precheck.busy}
            onClose={precheck.close}
            onPaymentCompleted={precheck.onPaymentCompleted}
            onPaymentFailed={precheck.onPaymentFailed}
            onResolveDepthConflict={(choice, item) => void precheck.onResolveDepthConflict(choice, item)}
            onConfirmAutoFillFinancials={precheck.onConfirmAutoFillFinancials}
          />
          <OptionalPackageInstallDialog
            ctx={ctx}
            target={installDialog?.target ?? null}
            onClose={() => setInstallDialog(null)}
            onInstalled={item => {
              const pending = installDialog;
              setInstallDialog(null);
              setOptionalPackages(prev => ({ ...(prev ?? {}), [item.id]: item }));
              loadOptionalPackages();
              if (pending?.target.autoResume) {
                void startSignalRunRef.current(pending.resumeOverrides, item.id);
              } else {
                toast({ title: t("Installed {name}", { name: item.displayName }), tone: "info" });
              }
            }}
          />
        </>
      }
    />
  );
}
