import { useEffect, useMemo, useState, type ReactNode } from "react";
import { formatShortcut, TxButton, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import { DataSettingsChip, dateCaption } from "../DataSettings";
import { t } from "../i18n";
import {
  dataReady, openCommonCode, plain, runStageText, symbolEntryDisplay, universeText,
  type Api, type ObjectDetail,
} from "../objects";
import type { ShellState } from "../QuantShell";
import { CodeArea, fileUri, type CodeMark } from "../shared/CodeArea";
import type { FirstLine } from "../shared/FirstRun";
import { elapsed, nf, pc, toneClass, when } from "../shared/format";
import { restoreNotice } from "../shared/restored";
import { PrecheckDialogs, TickSweepConfirmDialog } from "../shared/PrecheckDialogs";
import { RunsDock, type RunsDockColumn } from "../shared/RunsDock";
import { useWorkbenchRunActions, useWorkbenchRuntime } from "../shared/useWorkbenchRuntime";
import { reviewName, WorkbenchHead } from "../shared/Workbench";
import { WorkbenchDesk } from "../shared/WorkbenchDesk";
import { TxCompare, TxRunButton, TxRunProgress } from "../ui";
import {
  isActive, strategyApi, usable,
  type ByYearResult, type CostSensitivityResult, type StrategyApi, type StrategyRunRow, type Trade,
} from "./api";
import { PublishDialog } from "./PublishDialog";
import { type Stretch } from "./Results";
import { ResultsCanvas } from "./ResultsCanvas";
import { barMs, executionModePatch, mergeRun, normalizeExecutionRun, preferredTickKind, pruneRunForView, stored_of, timeframeLabel } from "./runSettings";
import { BENCHMARKS, SettingsColumn } from "./Settings";
import { useStrategyPrecheck, type RetryLaunchOptions } from "./useStrategyPrecheck";
import { useStrategyRunData } from "./useStrategyRunData";
import { useStrategySettings } from "./useStrategySettings";
import { validationApi } from "./validation/api";
import { ValidationPane } from "./validation/Pane";
import type { SweepCase } from "./validation/types";
import { useValidation } from "./validation/useValidation";
import { runNoteSummary } from "./Work";
import { WorkCanvas } from "./WorkCanvas";
import "./validation/validation.css";
import "./strategy.css";

export { barMs, executionModePatch, mergeRun, normalizeExecutionRun, plain, preferredTickKind, pruneRunForView, stored_of, timeframeLabel };

const STRATEGY_KIND_TEXT: Record<StrategyRunRow["kind"], string> = {
  single: t("Single run"),
  sweep: t("Sweep"),
  walk_forward: t("Walk-forward"),
  notebook_backtest: t("Notebook"),
};

const STRATEGY_RUN_COLUMNS: RunsDockColumn<StrategyRunRow>[] = [
  {
    key: "totalReturn",
    header: t.c("performance", "Return"),
    cellClassName: row => toneClass(row.stats?.totalReturn),
    render: row => (row.stats?.totalReturn != null ? pc(row.stats.totalReturn, 1) : "—"),
  },
  {
    key: "cagr",
    header: "CAGR",
    cellClassName: row => toneClass(row.stats?.cagr),
    render: row => (row.stats?.cagr != null ? pc(row.stats.cagr, 1) : "—"),
  },
  {
    key: "sharpe",
    header: t("Sharpe"),
    render: row => (row.stats?.sharpe != null ? nf(row.stats.sharpe, 2) : "—"),
  },
  {
    key: "maxDrawdown",
    header: t("Max DD"),
    render: row => (row.stats?.maxDrawdown != null ? pc(row.stats.maxDrawdown, 1) : "—"),
  },
  {
    key: "trades",
    header: t("Trades"),
    render: row => (row.stats ? String(row.stats.trades) : "—"),
  },
];

export interface StrategyPageProps {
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
}

export function StrategyPage(props: StrategyPageProps) {
  const { ctx, api, detail, onDetail, state, update, title, menu, onLibrary, onOpenObject } = props;
  const sapi: StrategyApi = useMemo(() => strategyApi(ctx), [ctx]);
  const cellApi = useMemo(() => validationApi(ctx), [ctx]);
  const rt = useWorkbenchRuntime({
    ctx,
    api,
    detail,
    onDetail,
    state,
    update,
    shouldOpenCodeProject: open => open,
  });
  const {
    toast, error, setError, clearError, fail, saved, draft, pageView,
    runsOpen, setRunsOpen, toggleRuns, panes, dataOpen, setDataOpen,
    devProjectId, codeTree, setCodeTree, codeDirty, setCodeDirty,
    codeLine, goLine, rootUri, activeTask, setActiveTask, notifyOrOpen,
    confirmRestore, restoreDialog, restored, setRestored,
  } = rt;

  const data = detail.settings.data;
  const [chartOpen, setChartOpen] = useState(false);

  // ── Domain hooks: Run data -> Settings -> Precheck interceptors ──
  const runData = useStrategyRunData({ ctx, sapi, cellApi, detail, state, pageView, fail, clearError, toast });
  const settings = useStrategySettings({ ctx, api, detail, draft, run: runData.run, codeDirty, saved, fail });
  const precheck = useStrategyPrecheck({
    data,
    storedRun: settings.storedRun,
    settingsView: settings.settingsView,
    strategyCapabilities: settings.strategyCapabilities,
    currentEventMode: settings.currentEventMode,
    saveDataAndRun: settings.saveDataAndRun,
    clearError,
    setError,
    fail,
  });

  const runActions = useWorkbenchRunActions({
    runClient: sapi,
    activeRow: runData.activeRow,
    activeTask,
    setActiveTask,
    state,
    update,
    loadRuns: runData.loadRuns,
    fail,
    toast,
    analyzeLookahead: target => sapi.analyze({
      runId: target.id,
      kind: "lookahead",
      cell: target.id === runData.selected?.id ? runData.activeCell : null,
    }),
    onAfterLookahead: row => runData.reloadAfterLookahead(row.id),
  });
  const { isRunning, now, stopActive, handleStar, handleNote, handleDelete, checkingLookaheadId, handleCheckLookahead } = runActions;

  const startSingle = async (overrides?: RetryLaunchOptions) => {
    if (isRunning) return;
    if (!dataReady(data)) { setDataOpen("symbols"); return; }
    setError(null);
    const launchedFromRunId = state.runId;
    const startedAt = Date.now();
    try {
      await draft.flush();
      const { taskId, done } = await sapi.startSingle(
        detail.id,
        p => {
          setActiveTask(prev => ({ taskId: p.taskId ?? prev?.taskId ?? "", stage: runStageText(p.stage), pct: p.pct ?? null, startedAt }));
        },
        overrides
          ? {
              autoFillTicks: overrides.autoFillTicks,
              autoFillFinancials: overrides.autoFillFinancials,
              source: overrides.source,
              depthConflictResolution: overrides.depthConflictResolution,
            }
          : undefined,
      );
      setActiveTask({ taskId, stage: t("Starting"), pct: null, startedAt });
      void runData.loadRuns();
      const result = await done;
      const runId = String((result as { runId?: string; id?: string })?.runId ?? (result as { id?: string })?.id ?? "");
      const runNumber = typeof (result as { number?: unknown })?.number === "number" ? (result as { number: number }).number : undefined;
      await runData.loadRuns();
      if (runId) notifyOrOpen(runId, runNumber, launchedFromRunId);
    } catch (reason) {
      if (precheck.interceptError(reason, nextOpts => void startSingle(nextOpts), "run")) return;
      fail(reason);
      await runData.loadRuns();
    } finally {
      setActiveTask(null);
    }
  };

  const validation = useValidation({
    ctx,
    objectId: detail.id,
    parameters: detail.parameters,
    ranges: settings.ranges,
    getRanges: () => settings.rangesRef.current,
    selected: runData.run,
    usable: usable(runData.selected),
    stale: settings.staleForValidation,
    busy: isRunning,
    walkSettings: settings.walkSettings,
    update: patch => update({ runId: String(patch.runId) }),
    reload: runData.loadRuns,
    revealParameters: () => panes.showSetup(true),
    startSingle: () => void startSingle().catch(fail),
    flush: draft.flush,
    fail,
    onClearError: clearError,
    onStarted: label => toast({ title: t("Started {label}", { label }), tone: "info" }),
    onTask: setActiveTask,
    onDone: (runId, runNumber, launchedFromRunId) => notifyOrOpen(runId, runNumber, launchedFromRunId),
    beforeLaunch: precheck.beforeValidationLaunch,
    onErrorIntercept: (reason, retry) => precheck.interceptError(reason, opts => retry(opts), "run"),
  });

  // ── Apply run settings / restore notice ──
  const applyRun = async (runId: string, cell?: number | null) => {
    const res = await draft.apply(runId, cell);
    settings.setRanges({});
    const note = restoreNotice(res as { commonCodeDiff?: string[] });
    setRestored(note || t("Applied settings and code from run"));
  };
  const askApply = (row: { id: string; number: number }) =>
    confirmRestore(reviewName(detail.name, row.number, runData.chosenParams), () => {
      void applyRun(row.id, runData.activeCell).then(() => update({ view: "work" }), fail);
    });

  // ── Trade / symbol drill-down ──
  const single = runData.activeWork?.kind === "single";
  const [drillSymbol, setDrillSymbol] = useState<string | null>(null);
  const [pickedTrade, setPickedTrade] = useState<Trade | null>(null);
  const [drawdownSpan, setDrawdownSpan] = useState<Stretch | null>(null);
  useEffect(() => {
    setDrillSymbol(null);
    setPickedTrade(null);
    setDrawdownSpan(null);
  }, [runData.selected?.id, runData.activeWorkCell]);

  const pickTrade = (next: Trade, forceSingle?: boolean) => {
    setPickedTrade({ ...next });
    if (!(forceSingle ?? single)) setDrillSymbol(next.instrumentId ?? next.nativeInstrument ?? next.instrument);
    setChartOpen(true);
  };
  const pickSymbol = (instrumentId: string) => { setDrillSymbol(instrumentId); setChartOpen(true); };

  const marks: CodeMark[] = runData.run?.failure && runData.run.failure.line && runData.run.failure.file && rootUri
    ? [{ uri: fileUri(rootUri, runData.run.failure.file), line: runData.run.failure.line, message: runData.run.failure.error.split("\n")[0], title: t("Run #") + runData.run.number }]
    : [];

  const baseWorkTabs = single
    ? [{ id: "trades", label: t("Trades") }, { id: "log", label: t("Log") }]
    : [{ id: "trades", label: t("Trades") }, { id: "rebalances", label: t("Rebalances") }, { id: "contributions", label: t("Contributors") }, { id: "log", label: t("Log") }];
  const workTabs = runData.wfHasFullReport ? [{ id: "walk", label: t("Walk-forward") }, ...baseWorkTabs] : baseWorkTabs;
  const activeWorkTab = workTabs.some(item => item.id === state.tab) ? state.tab! : (runData.wfHasFullReport ? "walk" : "trades");

  const blocked = !codeDirty && detail.errors.length > 0 ? t("Fix the code error shown next to the settings first") : null;
  const menuItems: TxMenuItem[] = [
    ...(runData.selected && runData.canReadResults ? [
      { id: "notebook", label: t("Create notebook from run"), icon: "book" as const, onSelect: () => void sapi.createNotebookFromRun(runData.selected!.id, runData.activeCell, reviewName(detail.name, runData.selected!.number, runData.chosenParams)).then(created => onOpenObject(created.objectId), fail) },
      { id: "apply", label: t("Apply run settings"), icon: "refresh" as const, onSelect: () => askApply(runData.selected!) },
    ] : []),
    { id: "common", label: t("Open common code"), icon: "folder", onSelect: () => void openCommonCode(ctx, api).catch(fail) },
    ...menu,
  ];

  const liveKind = timeframeLabel(data.timeframe, settings.currentEventMode);
  const firstLines: FirstLine[] = [
    { label: t("Symbols"), value: universeText(data, null) ?? t("Set data"), missing: universeText(data, null) === null, onClick: () => setDataOpen("symbols") },
    { label: t("Interval"), value: liveKind || t("Set data"), missing: !liveKind, onClick: () => setDataOpen("interval") },
    { label: t("Range"), value: dateCaption(data) || t("Set data"), missing: !(data.since && data.until), onClick: () => setDataOpen("date") },
    { label: t("Code"), value: blocked ?? detail.entry, missing: blocked !== null, onClick: () => panes.showCode(true) },
  ];
  if (settings.settingsView) {
    const { effective: { capital, currency, fill, benchmark, costs: runCosts }, commission } = settings.settingsView;
    firstLines.push({ label: t("Capital"), value: capital.toLocaleString() + " " + currency });
    if (settings.currentEventMode === "bars") firstLines.push({ label: t("Fill at"), value: fill === "nextOpen" ? t("Next bar open") : t("Next bar close") });
    firstLines.push({ label: t("Benchmark"), value: benchmark.kind === "symbol" ? benchmark.symbol : BENCHMARKS[benchmark.kind].label() });
    if (runCosts.commissionBps != null || commission) firstLines.push({
      label: t("Commission"), value: runCosts.commissionBps != null ? runCosts.commissionBps + " " + t("bps")
        : t("${rate}/share · ${min} min", { rate: commission!.perShare, min: commission!.minimum }),
    });
    if (runCosts.feePct != null) firstLines.push({ label: t("Fees"), value: runCosts.feePct + "%" });
    if (runCosts.halfSpreadBps != null) firstLines.push({ label: t("Half spread"), value: runCosts.halfSpreadBps + " " + t("bps") });
  }

  const comparePicker = <TxCompare
    run={runData.compareRow ? `#${runData.compareRow.number}` : null}
    items={[
      { id: "none", label: t("No comparison"), checked: !runData.compareRow, onSelect: () => update({ compareRunId: undefined }) },
      ...runData.list.filter(item => usable(item) && item.id !== runData.selected?.id).map(item => ({
        id: item.id, label: `#${item.number}`, detail: item.createdAt ? when(item.createdAt) : "",
        checked: item.id === runData.compareRow?.id,
        onSelect: () => update({ compareRunId: item.id === runData.compareRow?.id ? undefined : item.id }),
      })),
    ]}
  />;

  const applyParameters = async (row: SweepCase, runAfter: boolean) => {
    const base = await draft.flush();
    const refreshed = await draft.save({ params: { ...base.settings.params, ...row.params } });
    settings.setRanges({});
    settings.setParams({ ...refreshed.settings.params });
    saved(refreshed);
    if (runAfter) await startSingle();
    else toast({ title: t("Applied cell parameters to Setup"), tone: "info" });
  };

  const verifyCaps = runData.verifyCapabilities ?? settings.strategyCapabilities;
  const tickIntrabarCap = verifyCaps?.intrabarModes.find(m => m.id === "tick");
  const isBarSingle = Boolean(
    runData.selected
    && (runData.selected.kind === "single" || runData.selected.kind === "notebook_backtest")
    && runData.selected.state === "completed"
    && (runData.run?.settings.run?.eventMode ?? "bars") === "bars",
  );
  const isBarSweep = runData.selected?.kind === "sweep" && (runData.run?.settings.run?.eventMode ?? "bars") === "bars";
  const isBarWalk = runData.selected?.kind === "walk_forward" && runData.selected.state === "completed" && (runData.run?.settings.run?.eventMode ?? "bars") === "bars";
  const validationPane = runData.selected && (runData.selected.kind === "sweep" || runData.selected.kind === "walk_forward") ? (
    <ValidationPane
      ctx={ctx}
      runId={runData.selected.id}
      state={runData.selected.state}
      kind={runData.selected.kind}
      key={runData.selected.id}
      selectedCell={runData.activeCell}
      preview={runData.preview}
      pending={!!runData.selected && runData.activeCell != null && (!runData.cellReport.value || runData.cellReport.busy)}
      expanding={runData.expanding?.runId === runData.selected.id ? runData.expanding.cell : null}
      verifying={runData.verifying?.runId === runData.selected.id ? runData.verifying.cell : null}
      verifyingWalk={Boolean(runData.verifying?.runId === runData.selected.id && runData.verifying.cell === null)}
      tickVerification={runData.tickVerifyRead.value}
      canVerifyTicks={tickIntrabarCap?.enabled !== false}
      verifyTicksDisabledReason={tickIntrabarCap?.reason}
      onGenerate={cell => void runData.generateCell(runData.selected!.id, cell)}
      onVerifyTicks={(isBarSweep || isBarWalk) ? cell => void runData.verifyCellOnTicks(runData.selected!.id, cell, {
        historicalRun: runData.run,
        historicalCapabilities: verifyCaps,
        interceptError: precheck.interceptError,
      }) : undefined}
      onSelect={row => {
        update({ runId: runData.selected!.id, runCell: row.state === "completed" ? row.index : undefined });
        if (row.state === "completed") void cellApi.select(runData.selected!.id, row.index).catch(fail);
      }}
      onApply={pageView === "work" ? row => void applyParameters(row, false).catch(fail) : undefined}
      onRunValues={pageView === "work" && !isRunning && !blocked ? row => void applyParameters(row, true).catch(fail) : undefined}
      onOpenCellResults={cell => update({ runId: runData.selected!.id, runCell: cell, view: "results" })}
      onInspectCell={cell => { runData.setInspectingCell({ runId: runData.selected!.id, cell }); update({ runId: runData.selected!.id, runCell: cell, view: "work" }); }}
      onWiden={pageView === "work" ? (axis, end) => {
        const values = axis.values.map(Number).filter(Number.isFinite).sort((a, b) => a - b);
        if (!values.length) return;
        const step = values.length > 1
          ? (end === "largest" ? values[values.length - 1] - values[values.length - 2] : values[1] - values[0])
          : Math.abs(values[0]) / 2 || 1;
        const next = end === "largest" ? [...values, values.at(-1)! + step] : [values[0] - step, ...values];
        settings.setRange(axis.name, next.map(v => String(Math.round(v * 1e6) / 1e6)).join(", "));
        panes.showSetup(true);
      } : undefined}
    />
  ) : null;

  const activeStage = activeTask?.stage ?? runStageText(runData.activeRow?.stage);
  const activeStarted = runData.activeRow?.createdAt ?? activeTask?.startedAt ?? now;
  const runTimeframe = (runData.selected ? runData.run?.settings.data.timeframe : data.timeframe) ?? "1d";
  const runEventMode = (runData.selected ? runData.run?.settings.run?.eventMode : settings.currentEventMode) ?? "bars";
  const bar = barMs(runTimeframe);
  const displayedSymbols = runData.selected ? runData.run?.settings.data.symbols : data.symbols;
  const firstSymbolLabel = runData.activeWork?.instrument?.symbol ?? (displayedSymbols?.length ? symbolEntryDisplay(displayedSymbols[0]) : t("Strategy"));

  return (
    <WorkbenchDesk
      draft={draft}
      pageView={pageView}
      canCtrlEnter={blocked === null && !isRunning}
      onCtrlEnter={() => validation.run(() => void startSingle().catch(fail))}
      head={
        <WorkbenchHead
          title={title}
          view={pageView}
          onView={view => update({ view })}
          actions={t("Strategy actions")}
          menu={menuItems}
          runs={{ open: runsOpen, toggle: toggleRuns }}
          setup={{ open: panes.setupOpen, toggle: () => panes.showSetup(!panes.setupOpen) }}
          code={{ open: panes.codeOpen, toggle: () => panes.showCode(!panes.codeOpen) }}
          chart={{ open: chartOpen, toggle: () => setChartOpen(v => !v) }}
          progress={isRunning && <TxRunProgress
            run={runData.activeRow ? `#${runData.activeRow.number}` : t("Run")}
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
            title={blocked ?? t("Run backtest ({shortcut})", { shortcut: formatShortcut("Ctrl+Enter") })}
          />}
          publish={runData.canPublish ? runData.openPublishDialog : undefined}
        >
          <DataSettingsChip
            objectId={detail.id}
            draft={draft}
            ctx={ctx}
            api={api}
            kind="strategy"
            data={data}
            defaults={settings.defaults.value}
            defaultsError={settings.defaults.error}
            boundary={settings.defaults.boundary}
            strategyCapabilities={settings.strategyCapabilities}
            eventMode={settings.currentEventMode}
            intrabar={settings.currentIntrabar}
            onEventMode={async mode => { await settings.saveDataAndRun(null, executionModePatch({ eventMode: mode }, settings.strategyCapabilities)); }}
            open={dataOpen}
            onOpenChange={setDataOpen}
            onSave={async (next, runUpdates) => { await settings.saveDataAndRun(next, runUpdates); }}
          />
        </WorkbenchHead>
      }
      banner={runData.cellReport.error ? <p role="alert" className="sv-why">{runData.cellReport.error}</p> : undefined}
      restored={restored}
      onDismissRestored={() => setRestored(null)}
      error={error}
      onClearError={clearError}
      fail={fail}
      panes={panes}
      setupLabel={t("Setup")}
      setup={
        <SettingsColumn
          view={settings.settingsView}
          capabilities={settings.strategyCapabilities}
          data={data}
          timeframe={data.timeframe}
          parameters={detail.parameters}
          errors={detail.errors}
          params={settings.params}
          library={settings.library}
          refs={detail.refs ?? []}
          base={runData.run}
          changed={settings.changed}
          extraChangedCount={settings.extraChangedCount}
          onParam={settings.editParam}
          onRun={settings.editRun}
          onDataChange={patch => {
            const clearsFreeze = "filingDateMode" in patch || "rawFinancials" in patch;
            void settings.saveDataAndRun({ ...data, ...patch, ...(clearsFreeze ? { freezeId: null } : {}) }, null).catch(fail);
          }}
          onRevert={settings.revertSettings}
          onLine={(file, line) => goLine(file, line)}
          onSwitchRef={(fromVersionId, toVersionId) =>
            void draft.flush().then(() => sapi.switchRef(fromVersionId, toVersionId, detail.id)).then(async () => {
              onDetail(await api.read(detail.id));
              toast({ title: t("Switched snapshot reference"), tone: "info" });
            }, fail)
          }
          onOpenLibraryVersion={onLibrary}
          ranges={settings.ranges}
          rangeErrors={validation.plan.errors}
          combinations={validation.plan.total}
          onRange={settings.setRange}
          walk={settings.walkSettings}
          onWalk={patch => settings.setWalkSettings(current => ({ ...current, ...patch }))}
        />
      }
      canvas={
        <>{runData.keepReport && <div style={{ display: pageView === "results" ? "contents" : "none" }}>
          <ResultsCanvas
            api={sapi}
            runContext={{
              runs: runData.runs,
              list: runData.list,
              selected: runData.selected,
              run: runData.run,
              activeCell: runData.activeCell,
              chosenParams: runData.chosenParams,
              canReadResults: runData.canReadResults,
              currentResults: runData.currentResults,
              currentResultsError: runData.currentResultsError,
              section: state.section,
              parameters: detail.parameters,
              firstLines,
              isRunning,
            }}
            analyses={{
              byYear: runData.year.value,
              byYearBusy: runData.year.busy,
              onRunByYear: () => void runData.year.load(async () => (await sapi.analyze({ runId: runData.selected!.id, kind: "by_year", cell: runData.activeCell })).data as ByYearResult),
              costSensitivity: runData.costs.value,
              costSensitivityBusy: runData.costs.busy,
              onRunCostSensitivity: () => void runData.costs.load(async () => (await sapi.analyze({ runId: runData.selected!.id, kind: "strategy_cost_sensitivity", cell: runData.activeCell })).data as CostSensitivityResult),
              monteCarlo: runData.monte.value,
              monteCarloBusy: runData.monte.busy,
              onRunMonteCarlo: () => void runData.monte.load(() => sapi.monteCarlo(runData.selected!.id, 500, 42, runData.activeCell)),
            }}
            slots={{ comparePicker, validationPane }}
            actions={{
              onSection: id => update({ section: id }),
              onSwitchToWork: () => update({ view: "work" }),
              onSelectRun: id => update({ runId: id }),
              onGoLine: goLine,
              onStar: handleStar,
              onNotebook: target => void sapi.createNotebookFromRun(target.id, runData.activeCell, reviewName(detail.name, target.number, runData.chosenParams)).then(created => onOpenObject(created.objectId), fail),
              onOrder: order => {
                if (!runData.run) return;
                const isSingle = runData.currentResults?.work?.kind === "single";
                void sapi.trades(runData.run.id, { since: Number(order.time ?? 0) - bar, until: Number(order.time ?? 0) + bar, cell: runData.activeCell }).then(page => {
                  if (runData.currentReport.current !== runData.reportKey) return;
                  runData.setDrillReport(runData.reportKey);
                  const found = page.rows.find(item => item.instrument === order.instrument) ?? page.rows[0] ?? null;
                  if (runData.run!.kind === "sweep" && runData.activeCell != null) runData.setInspectingCell({ runId: runData.run!.id, cell: runData.activeCell });
                  if (found) pickTrade(found, isSingle);
                  update({ view: "work", tab: "log", section: "orders" });
                }, fail);
              },
              onTrade: id => {
                if (!runData.run) return;
                const isSingle = runData.currentResults?.work?.kind === "single";
                void sapi.trades(runData.run.id, { id, cell: runData.activeCell }).then(page => {
                  if (runData.currentReport.current !== runData.reportKey) return;
                  runData.setDrillReport(runData.reportKey);
                  if (runData.run!.kind === "sweep" && runData.activeCell != null) runData.setInspectingCell({ runId: runData.run!.id, cell: runData.activeCell });
                  if (page.rows[0]) pickTrade(page.rows[0], isSingle);
                  update({ view: "work", tab: "trades" });
                }, fail);
              },
              onDrawdown: span => {
                if (runData.run?.kind === "sweep" && runData.activeCell != null) runData.setInspectingCell({ runId: runData.run.id, cell: runData.activeCell });
                runData.setDrillReport(runData.reportKey);
                setDrawdownSpan(span);
                update({ view: "work", tab: (runData.currentResults?.work?.kind ?? runData.activeWork?.kind) === "multi" ? "rebalances" : "trades" });
              },
              onUse: askApply,
              onRerun: () => void startSingle().catch(fail),
            }}
          />
        </div>}
        {pageView === "work" && (
          <WorkCanvas
            api={sapi}
            runContext={{
              runs: runData.runs,
              selected: runData.selected,
              run: runData.run,
              compareRow: runData.compareRow,
              compareRunId: state.compareRunId,
              activeWork: runData.activeWork,
              activeWorkCell: runData.activeWorkCell,
              activeStage,
              inspecting: runData.inspecting,
              wfHasFullReport: runData.wfHasFullReport,
              chosenParams: runData.chosenParams,
              singleParamsSummary: runData.singleParamsSummary,
              staleForValidation: settings.staleForValidation,
              diffItems: settings.diffItems,
              isRunning,
              blocked,
              firstLines,
            }}
            chart={{
              open: chartOpen,
              drillSymbol,
              firstSymbolLabel,
              runTimeframe,
              runEventMode,
              pickedTrade,
              drawdownSpan,
              onClearDrill: () => setDrillSymbol(null),
              onPickSymbol: pickSymbol,
              onPickTrade: pickTrade,
              onClearDrawdown: () => setDrawdownSpan(null),
            }}
            tabs={{
              items: workTabs,
              active: activeWorkTab,
              onChange: tab => update({ tab }),
            }}
            slots={{ comparePicker, validationPane }}
            verify={isBarSingle ? {
              canVerify: tickIntrabarCap?.enabled !== false,
              disabledReason: tickIntrabarCap?.reason,
              verifying: Boolean(runData.verifying && runData.verifying.runId === runData.selected?.id && runData.verifying.cell === null),
              result: runData.tickVerifyRead.value && runData.tickVerifyRead.value.cell == null ? runData.tickVerifyRead.value : null,
              onVerify: () => void runData.verifyCellOnTicks(runData.selected!.id, null, {
                historicalRun: runData.run,
                historicalCapabilities: verifyCaps,
                interceptError: precheck.interceptError,
              }),
            } : undefined}
            actions={{
              onRetrySingle: () => void startSingle().catch(fail),
              onGoLine: goLine,
              onNotebookFromRun: target => void sapi.createNotebookFromRun(target.id, runData.activeCell, reviewName(detail.name, target.number, runData.chosenParams)).then(created => onOpenObject(created.objectId), fail),
              onExitInspect: () => runData.setInspectingCell(null),
              onGoResultsSection: section => update({ view: "results", section }),
            }}
          />
        )}</>
      }
      runsOpen={runsOpen}
      onResetRunsHeight={() => update({ bottom: undefined })}
      runsDock={
        <RunsDock<StrategyRunRow>
          runs={runData.list}
          selectedId={runData.selected?.id ?? null}
          compareId={runData.compareRow?.id ?? null}
          checkingLookaheadId={checkingLookaheadId}
          kindText={row => STRATEGY_KIND_TEXT[row.kind]}
          columns={STRATEGY_RUN_COLUMNS}
          emptyText={t("No runs yet. Press Run backtest to record the first run.")}
          isActive={isActive}
          canCompare={(row, isSelected) => usable(row) && !isSelected}
          canApply={row => usable(row) || runData.activeCell !== null}
          canCheckLookahead={row => usable(row) || runData.activeCell !== null}
          notePlaceholder={runNoteSummary}
          onSelect={runId => update({ runId })}
          onCompare={compareRunId => update({ compareRunId })}
          onStar={handleStar}
          onNote={handleNote}
          onApply={askApply}
          onDelete={handleDelete}
          onCheckLookahead={row => void handleCheckLookahead(row)}
          onClose={() => setRunsOpen(false)}
        />
      }
      showCodePane={panes.codeOpen || state.side === "both" || state.side === "code"}
      codePane={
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
          onHide={() => panes.showCode(false)}
          onOpenDeveloper={() => {
            if (detail.entryUri) {
              void ctx.platform.panels.openTarget({ module: "developer", panelType: "main", objectId: `file:${detail.entryUri}` }).catch(fail);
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
              <span>{t("{shortcut} runs", { shortcut: formatShortcut("Ctrl+Enter") })}</span>
            </>
          }
        />
      }
      dialogs={
        <>
          <PublishDialog
            open={runData.publishOpen}
            onOpenChange={runData.setPublishOpen}
            busy={runData.publishBusy}
            selected={runData.selected}
            run={runData.run}
            chosenParams={runData.chosenParams}
            name={runData.publishName}
            note={runData.publishNote}
            onNameChange={runData.setPublishName}
            onNoteChange={runData.setPublishNote}
            onSubmit={() => void runData.submitPublish()}
          />
          <PrecheckDialogs
            ctx={ctx}
            intercept={precheck.precheckState?.intercept ?? null}
            busy={precheck.precheckBusy}
            verifyMode={precheck.precheckState?.source === "verify_on_ticks"}
            allowBarFallback={!settings.strategyCapabilities?.codeCapabilities || settings.strategyCapabilities.codeCapabilities.supportedEventModes.includes("bars")}
            onClose={() => precheck.setPrecheckState(null)}
            onPaymentCompleted={precheck.handlePaymentCompleted}
            onPaymentFailed={precheck.handlePaymentFailed}
            onResolveDepthConflict={(choice, intercept) => void precheck.handleResolveDepthConflict(choice, intercept)}
            onResolveTickGap={(exitId, intercept) => void precheck.handleResolveTickGap(exitId, intercept)}
            onConfirmAutoFillFinancials={precheck.handleConfirmAutoFillFinancials}
          />
          <TickSweepConfirmDialog
            estimate={precheck.tickConfirm?.estimate ?? null}
            runKindLabel={precheck.tickConfirm?.runKindLabel ?? ""}
            onCancel={() => precheck.setTickConfirm(null)}
            onRunAsIs={() => {
              const go = precheck.tickConfirm?.proceed;
              precheck.setTickConfirm(null);
              go?.();
            }}
            onApplyThrottleAndRun={precheck.handleApplyThrottleAndRun}
          />
          {restoreDialog}
        </>
      }
    />
  );
}
