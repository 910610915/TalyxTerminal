import { usePanelBack } from "@talyx/sdk";
import { DraftError } from "../shared/DraftError";
import { useProjection, useCompared } from "../shared/projection";
import { usePanes } from "../shared/panes";
import { DraftFields, draftFailureMessage, useDraft } from "../shared/draft";
import { useHistory } from "../shared/history";
import { t } from "../i18n";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  TxButton, TxDialog, TxFailure, TxIcon, TxInput, TxSkeleton, useTxToast,
  type ModuleContext, type TxMenuItem,
} from "@talyx/sdk";
import { TxRunProgress } from "../ui";
import { WorkbenchHead, ModePicker, RunContext, reviewName, useRunCompletion, useRunIdentity, useRunRestore } from "../shared/Workbench";
import { DataSettingsChip, dateCaption, type DataPanel } from "../DataSettings";
import { CodeArea } from "../shared/CodeArea";
import { FirstRun, NoResultsYet, type FirstLine } from "../shared/FirstRun";
import { restoreNotice } from "../shared/restored";
import { elapsed } from "../shared/format";
import {
  dataReady, openCommonCode, pathUri, runStageText, universeText,
  type Api, type ObjectDetail,
} from "../objects";
import { createClient as developerClient } from "../../../developer/public/ts/types";
import type { ShellState } from "../QuantShell";
import {
  defaultSignalTab,
  extractSignalMode,
  extractSignalRefs,
  isLookaheadLeak,
  isSignalActive,
  isSignalUsable,
  shouldAutoExpandSignalRuns,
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
import { SignalSetup, ALGO_LABELS, FEATURE_SETS } from "./SignalSetup";
import { SplitPreview } from "./SplitPreview";
import { SignalWork } from "./SignalWork";
import { SignalResults } from "./SignalResults";
import { SignalRunsDock } from "./SignalRunsDock";
import "./signal.css";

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
  const toast = useTxToast();
  const [error, setError] = useState<string | null>(null);
  const fail = useCallback((reason: unknown) => setError(draftFailureMessage(reason)), []);
  const saved = useCallback((next: ObjectDetail) => {
    setError(null);
    onDetail(next);
  }, [onDetail]);
  const draft = useDraft(detail, api, saved, fail);

  const mode: SignalMode = extractSignalMode(detail);
  const data = detail.settings.data;
  const pageView: "work" | "results" = state.view === "results" ? "results" : "work";

  // ── Pane geometry (tailored for Signal: Code auto-opens in code mode, Runs auto-expands at >= 2 runs) ──
  const [runsOverride, setRunsOverride] = useState<boolean | null>(null);
  usePanelBack(ctx, () => {
    if (!runsOverride) return false;
    setRunsOverride(false);
    return true;
  }, "section");
  const {deskRef, centerRef, dragging, setupWidth, codeRatio, runsHeight,
    dragSetup, dragCode, dragRuns, overlay, setupOpen, codeOpen, showSetup, showCode} = usePanes(state, update, mode);
  const [tree, setTree] = useState(false);

  useEffect(() => {
    setRunsOverride(null);
  }, [detail.id]);

  // ── Options (47 operators, fields, algorithms, code parameters) ──
  const [options, setOptions] = useState<SignalOptions | null>(null);
  const optionsSeq = useRef(0);
  const loadOptions = useCallback(() => {
    const seq = ++optionsSeq.current;
    void sapi.readOptions(detail.id).then(
      res => { if (seq === optionsSeq.current) setOptions(res); },
      reason => { if (seq === optionsSeq.current) fail(reason); },
    );
  }, [sapi, detail.id, fail]);
  useEffect(() => { loadOptions(); }, [loadOptions, detail.version, mode]);

  // ── Local draft state for formula, params, run, libraryInputs ──
  const [formula, setFormula] = useState<string>(detail.settings.formula ?? "");
  const [formulaErr, setFormulaErr] = useState<FormulaError | null>(null);
  const [formulaWarnings, setFormulaWarnings] = useState<FormulaWarning[]>([]);
  const [validatingFormula, setValidatingFormula] = useState(false);
  const [writingCode, setWritingCode] = useState(false);

  const [editedParams, setParams] = useState<Record<string, unknown>>({ ...(detail.settings.params ?? {}) });
  const [editedRun, setRunCfg] = useState<Record<string, unknown>>({ ...(detail.settings.run ?? {}) });
  const effective = options?.mode === mode ? options.effective : null;
  const params = {...effective?.params, ...editedParams};
  const runCfg = {...effective?.run, ...editedRun};
  const [libraryInputs, setLibraryInputs] = useState<Record<string, string | null>>({ ...(detail.libraryInputs ?? {}) });

  useEffect(() => {
    if (draft.dirty) return;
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
      void sapi.validateFormula(formula, detail.id).then(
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
      await draft.transform(base => api.settings(base, {mode: nextMode}));
    } catch (reason) {
      fail(reason);
    }
  };

  const handleWriteAsCode = async () => {
    setWritingCode(true);
    setError(null);
    try {
      await draft.transform(base => api.settings(base, {writeAsCode: true}));
      toast({ title: t("Converted formula to Python code"), tone: "info" });
    } catch (reason) {
      if (reason instanceof Error && "code" in reason && reason.code === "conflict") setOfferCopy(true);
      fail(reason);
    } finally {
      setWritingCode(false);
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

  // ── Library candidates & Preflight (validate_object mode="signal_inputs") ──
  const [libraryCandidates, setLibraryCandidates] = useState<SignalLibraryCandidate[] | null>(null);
  const [checked, setChecked] = useState<{key: string; result: SignalInputsPreflight} | null>(null);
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
      if (seq === checkSeq.current) setChecked({key: inputKey(base), result: res});
    } catch (reason) {
      fail(reason);
    } finally {
      setPreflightBusy(false);
    }
  };

  // ── Runs list & active run ──
  const [activeTask, setActiveTask] = useState<{ taskId: string; stage: string; pct: number | null; startedAt: number } | null>(null);
  const {runs, list, selected, compareRow, loadRuns} = useHistory(
    ctx, detail.id, state, sapi.runs, isSignalUsable, fail);
  const activeRow = list.find(isSignalActive) ?? null;
  const runsOpen = shouldAutoExpandSignalRuns(list.length, runsOverride);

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
  const {bundle, compareBundle, error: readError} = useCompared(finished?.id, compareRow?.id, sapi.results);
  const activeTab: SignalTabId = (state.tab as SignalTabId | undefined) ?? defaultSignalTab(bundle);
  const bundleError = summary.error ?? readError;

  // ── Start / stop run ──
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

  const startSignalRun = async () => {
    if (isRunning || pageView !== "work") return;
    if (!dataReady(data)) { setDataOpen("symbols"); return; }
    if (mode === "formula" && (formulaErr !== null || !formula.trim())) {
      setError(formulaErr?.message ?? t("Enter a valid formula first"));
      return;
    }
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      const base = await draft.flush();
      if (mode === "formula" && validatingFormula) {
        const checked = await sapi.validateFormula(base.settings.formula ?? "", detail.id);
        if (!checked.valid) { setFormulaErr(checked.errors[0]); return; }
      }
      const { taskId, done } = await sapi.startRun(detail.id, p => {
        setActiveTask(prev => ({
          taskId: p.taskId ?? prev?.taskId ?? "",
          stage: runStageText(p.stage),
          pct: p.pct ?? null,
          startedAt,
        }));
      });
      setActiveTask({ taskId, stage: t("Running signal"), pct: null, startedAt });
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

  const stopActive = () => {
    if (activeRow) void sapi.cancelRun(activeRow.id).then(() => loadRuns(), fail);
    else if (activeTask) void sapi.cancelTask(activeTask.taskId).then(() => setActiveTask(null), fail);
  };

  // ── Lookahead check (Code mode) ──
  const [checkingLookaheadId, setCheckingLookaheadId] = useState<string | null>(null);
  const handleCheckLookahead = async (target: SignalRunRow) => {
    setCheckingLookaheadId(target.id);
    try {
      const res = await sapi.analyzeLookahead(target.id);
      const status = String((res.data as { status?: string } | undefined)?.status ?? "completed");
      toast({
        title: t("Code lookahead check: {status}", { status: isLookaheadLeak({ status }) ? t("leak detected") : status }),
        tone: isLookaheadLeak({ status }) ? "failed" : "info",
      });
      await loadRuns();
      if (selected?.id === target.id) summary.load();
    } catch (reason) {
      fail(reason);
    } finally {
      setCheckingLookaheadId(null);
    }
  };

  // ── Apply run & Publish snapshot ──
  const {confirmRestore, restoreDialog} = useRunRestore();
  const [restored, setRestored] = useState<string | null>(null);
  const handleApplyRun = (target: SignalRunRow) => confirmRestore(reviewName(detail.name, target.number), async () => {
    try {
      const res = await draft.apply(target.id);
      update({view:"work"});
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

  const rootUri = detail.directory
    ? pathUri(detail.directory)
    : detail.entryUri ? detail.entryUri.slice(0, detail.entryUri.lastIndexOf("/")) : "";

  const firstLines: FirstLine[] = [{ label: t("Mode"), value: signalModeLabel(mode) }];
  if (mode === "tabular_ml") {
    firstLines.push(
      {label: t("Algorithm"), value: ALGO_LABELS[String(params.algorithm)], onClick: () => showSetup(true)},
      {label: t("Feature set"), value: FEATURE_SETS.find(item => item.value === params.featureSet)?.label, onClick: () => showSetup(true)},
    );
  }
  firstLines.push(
    {label: t("Universe"), value: universeText(data, null) ?? t("Choose symbols"), missing: !universeText(data, null), onClick: () => setDataOpen("symbols")},
  );
  if (dataReady(data)) firstLines.push(
    {label: t("Interval"), value: data.timeframe === "1d" ? t("Daily") : data.timeframe, onClick: () => setDataOpen("interval")},
    {label: t("Range"), value: dateCaption(data), onClick: () => setDataOpen("date")},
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
    <div
      className="qx-page fx-page sg-page"
      onKeyDownCapture={event => {
        if (pageView === "work" && event.currentTarget.contains(event.target as Node) && event.key === "Enter" && (event.ctrlKey || event.metaKey) && !isRunning) {
          event.preventDefault();
          if (event.target instanceof HTMLInputElement) event.target.blur();
          event.stopPropagation();
          void startSignalRun();
        }
      }}
    >
      <DraftFields draft={draft} reveal={() => showSetup(true)}>
      <WorkbenchHead title={title} view={pageView} onView={view => update({view})}
        actions={t("Signal actions")} menu={menuItems}
        runs={{open: runsOpen, toggle: () => setRunsOverride(!runsOpen)}}
        setup={{open: setupOpen, toggle: () => showSetup(!setupOpen)}}
        code={mode === "code" ? {open: codeOpen, toggle: () => showCode(!codeOpen)} : undefined}
        mode={<ModePicker
            label={t("Signal mode")}
            value={mode}
            options={SIGNAL_MODES.map(m => ({ value: m, label: signalModeLabel(m) }))}
            onChange={next => void handleSwitchMode(next as SignalMode)}
          />}
        progress={isRunning && <TxRunProgress
              run={activeRow ? `#${activeRow.number}` : t("Run")}
              stage={activeTask?.stage ?? t("Running")}
              value={activeTask?.pct ?? null}
              elapsed={elapsed((now - (activeRow?.createdAt ?? activeTask?.startedAt ?? now)) / 1000)}
              onStop={stopActive}
            />}
        run={<TxButton variant="primary" disabled={runBlocked !== null} title={runBlocked ?? t("Run signal (Ctrl+Enter)")} onClick={() => void startSignalRun()}>
            <TxIcon name="play" />{t("Run signal")}
          </TxButton>}
        publish={selected && isSignalUsable(selected) ? openPublish : undefined}
      >
        <DataSettingsChip objectId={detail.id} draft={draft}
            ctx={ctx}
            api={api}
            kind="signal"
            data={data}
            defaults={null}
            defaultsError={null}
            boundary={null}
            open={dataOpen}
            onOpenChange={setDataOpen}
            onSave={async next => saved(await draft.save({ data: next }))}
          />
      </WorkbenchHead>

      {restored && (
        <div className="qx-note2 qx-restored-bar" role="status">
          <span>{restored}</span>
          <span className="tx-spacer" />
          <TxButton size="sm" variant="quiet" onClick={() => setRestored(null)}>{t("Dismiss")}</TxButton>
        </div>
      )}
      <TxDialog open={offerCopy} onOpenChange={setOfferCopy} title={t("Keep the existing code?")}
        footer={<><TxButton onClick={() => setOfferCopy(false)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" onClick={() => void draft.flush().then(() => api.convertCopy(detail.id))
            .then(copy => onOpenObject(copy.objectId), fail)}>{t("Create a copy")}</TxButton></>}>
        {t("Convert the saved formula in a new project and keep the existing Python files.")}
      </TxDialog>
      {error && <DraftError draft={draft} message={error} reset={() => setError(null)} fail={fail}/>}

      {/* Main workspace: Left Setup | Center (Formula bar in Formula mode + Work/Results + Runs dock) | Right CodeArea (ONLY in Code mode) */}
      <div className="qx-desk" ref={deskRef} data-overlay={overlay ? "" : undefined}>
        <aside hidden={!setupOpen} className="qx-setup-pane" aria-label={t("Signal setup")} style={{ width: dragging?.setup ?? setupWidth }}>
              <SignalSetup
                mode={mode}
                options={options?.mode === mode ? options : null}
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
                onCodeErrorLine={(_file, line) => {showCode(true); setCodeLine({ line, request: String(Date.now()) });}}
                onError={fail}
              />
            </aside>
          {setupOpen && <div className="fx-vsplit" role="separator" aria-label={t("Resize setup")} onPointerDown={dragSetup} />}

        <div className="qx-center" ref={centerRef}>
          {pageView === "work" && mode === "formula" && (
            <SignalFormulaBar
              value={formula}
              error={formulaErr}
              warnings={formulaWarnings}
              validating={validatingFormula}
              operators={options?.operatorSpecs ?? []}
              fields={options?.fields ?? []}
              libraryKeys={Object.entries(libraryInputs).filter(([, v]) => Boolean(v)).map(([k]) => k)}
              onChange={handleFormulaChange}
              onRun={() => void startSignalRun()}
              onWriteAsCode={() => void handleWriteAsCode()}
              writingCode={writingCode}
            />
          )}

          {selected && <RunContext run={selected} runs={list} data={runSummary?.settings.data} until={runSummary?.resolvedUntil}
            changed={pageView === "work" && !!finished && signalDiffs.length > 0}
            diffs={pageView === "work" && finished ? signalDiffs : []}
            comparison={compareRow} onSelect={runId => update({runId})} onCompare={compareRunId => update({compareRunId})}
            comparable={row => isSignalUsable(row)} extra={selected.mode && signalModeLabel(selected.mode)} />}
          <div className="qx-canvas">
            {selected?.state === "failed" ? (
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
                  <SignalResults key={bundle.runId}
                    sapi={sapi}
                    bundle={bundle}
                    compareBundle={compareBundle}
                    compareRunId={compareRow?.id}
                    compareNumber={compareRow?.number}
                    activeTab={activeTab}
                    onTab={next => update({ tab: next })}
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
                  {mode === "tabular_ml" && <SplitPreview params={params} run={runCfg} preflight={preflight} onEdit={!setupOpen ? () => showSetup(true) : undefined} />}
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
            )}
          </div>

          {runsOpen && (
            <>
              <div className="fx-hgut" role="separator" aria-label={t("Resize runs")} onPointerDown={dragRuns} />
              <div className="qx-runs-dock-wrap" style={{ height: dragging?.runs ?? runsHeight }}>
                <SignalRunsDock
                  runs={list}
                  selectedId={selected?.id ?? null}
                  compareId={compareRow?.id ?? null}
                  checkingLookaheadId={checkingLookaheadId}
                  onSelect={runId => update({ runId })}
                  onCompare={compareRunId => update({ compareRunId })}
                  onStar={row => void sapi.annotate(row.id, { starred: !row.starred }).then(() => loadRuns(), fail)}
                  onNote={(row, note) => void sapi.annotate(row.id, { note }).then(() => loadRuns(), fail)}
                  onApply={row => void handleApplyRun(row)}
                  onDelete={row => void sapi.deleteRun(row.id).then(() => {
                    if (state.runId === row.id) update({ runId: undefined });
                    if (state.compareRunId === row.id) update({ compareRunId: undefined });
                    return loadRuns();
                  }, fail)}
                  onCheckLookahead={row => void handleCheckLookahead(row)}
                  onClose={() => setRunsOverride(false)}
                />
              </div>
            </>
          )}
        </div>

        {/* Code mode automatically opens embedded developer.project_editor */}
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

      {/* Publish immutable signal snapshot dialog */}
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
    </DraftFields>
    </div>
  );
}
