/* Strategy Work canvas: run context header, failure block, validation pane, key numbers,
   embedded sliced/layered price chart, and detail tabs (Walk-forward / Trades / Rebalances / Contributors / Log). */
import { useState, type ReactNode } from "react";
import { TxButton, TxIcon, TxSegmented, TxSkeleton } from "@talyx/sdk";
import { t } from "../i18n";
import { DraftDiffBadge, type DiffEntry } from "../shared/Workbench";
import { FirstRun, type FirstLine } from "../shared/FirstRun";
import { RunPrice } from "../shared/RunPrice";
import { elapsed, when } from "../shared/format";
import { isActive, usable, type StrategyApi, type StrategyRun, type StrategyRunRow, type StrategyWork, type Trade, type VerifyOnTicksResult } from "./api";
import type { PositionMode } from "./capabilities";
import { FailedBlock, FailureLocals } from "./FailedBlock";
import { Holdings } from "./Holdings";
import { LogList } from "./LogList";
import { MultiChart } from "./MultiChart";
import { dataToText, type Stretch } from "./Results";
import { TradesTable } from "./TradesTable";
import { VerifyTicksComparison } from "./validation/SweepView";
import { KeyNumbersRow } from "./Work";
import { timeframeLabel } from "./runSettings";

export interface WorkRunContext {
  runs: unknown;
  selected: StrategyRunRow | null;
  run: StrategyRun | null;
  compareRow: StrategyRunRow | null;
  compareRunId?: string;
  activeWork: StrategyWork | null;
  activeWorkCell: number | null;
  activeStage: string;
  inspecting: boolean;
  wfHasFullReport: boolean;
  chosenParams: string | null;
  singleParamsSummary: string | null;
  staleForValidation: boolean;
  diffItems: DiffEntry[];
  isRunning: boolean;
  blocked: string | null;
  firstLines: FirstLine[];
}

export interface WorkChartProps {
  open: boolean;
  drillSymbol: string | null;
  firstSymbolLabel: string;
  runTimeframe: string;
  runEventMode?: string;
  pickedTrade: Trade | null;
  drawdownSpan: Stretch | null;
  onClearDrill(): void;
  onPickSymbol(instrumentId: string): void;
  onPickTrade(trade: Trade, forceSingle?: boolean): void;
  onClearDrawdown(): void;
}

export interface WorkCanvasProps {
  api: StrategyApi;
  runContext: WorkRunContext;
  chart: WorkChartProps;
  tabs: {
    items: { id: string; label: string }[];
    active: string;
    onChange(tab: string): void;
  };
  slots: {
    comparePicker: ReactNode;
    validationPane: ReactNode;
  };
  verify?: {
    canVerify: boolean;
    disabledReason?: string | null;
    verifying: boolean;
    result: VerifyOnTicksResult | null;
    onVerify(): void;
  };
  actions: {
    onRetrySingle(): void;
    onGoLine(file: string | null | undefined, line: number): void;
    onNotebookFromRun(run: StrategyRun): void;
    onExitInspect(): void;
    onGoResultsSection(section: string): void;
  };
}

function WorkChartSection({
  selectedId,
  activeWork,
  activeWorkCell,
  inspecting,
  compareRunId,
  chart,
}: {
  selectedId: string;
  activeWork: StrategyWork;
  activeWorkCell: number | null;
  inspecting: boolean;
  compareRunId?: string;
  chart: WorkChartProps;
}) {
  const [equityOpen, setEquityOpen] = useState(true);
  const single = activeWork.kind === "single";
  const barCount = activeWork.barCount ?? activeWork.intradayMetrics?.barCount ?? null;

  if (!chart.open) {
    if (!activeWork.figures?.equity) return null;
    return (
      <section className="qw-equity">
        <TxButton size="sm" variant="quiet" aria-expanded={equityOpen} onClick={() => setEquityOpen(v => !v)}>
          <TxIcon name={equityOpen ? "chevron-down" : "chevron"} />{t("Equity and drawdown")}
        </TxButton>
        {equityOpen && <MultiChart figure={activeWork.figures.equity} />}
      </section>
    );
  }
  return (
    <div className="qx-chart-section">
      {single || chart.drillSymbol !== null ? (
        <div className="qx-mainchart">
          <RunPrice
            key={`${selectedId}:${activeWorkCell ?? "single"}:${chart.drillSymbol ?? "single"}`}
            runId={selectedId}
            cell={activeWorkCell}
            initialSymbol={chart.drillSymbol ?? activeWork.instrument?.id}
            compareTo={inspecting ? undefined : compareRunId}
            trade={chart.pickedTrade}
            portfolio={!single}
            barCount={barCount}
            timeframe={chart.runTimeframe}
            head={{
              className: "qx-bh",
              title: (
                <>
                  <h3>{chart.drillSymbol ? chart.drillSymbol : chart.firstSymbolLabel}</h3>
                  <span className="fx-t3 qx-s11">{timeframeLabel(chart.runTimeframe, chart.runEventMode)}</span>
                </>
              ),
              tools: !single ? (
                <TxButton size="sm" variant="quiet" onClick={chart.onClearDrill}>{t("Portfolio equity")}</TxButton>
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
              <TxButton size="sm" variant="quiet" onClick={() => chart.onPickSymbol(activeWork.instruments![0].instrumentId)}>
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
  );
}

function WorkDetailsTabs({
  api,
  selected,
  activeWork,
  activeWorkCell,
  positionMode,
  wfHasFullReport,
  validationPane,
  tabs,
  chart,
}: {
  api: StrategyApi;
  selected: StrategyRunRow;
  activeWork: StrategyWork;
  activeWorkCell: number | null;
  positionMode: PositionMode;
  wfHasFullReport: boolean;
  validationPane: ReactNode;
  tabs: WorkCanvasProps["tabs"];
  chart: WorkChartProps;
}) {
  const [logKinds, setLogKinds] = useState<string[]>([]);
  const single = activeWork.kind === "single";

  return (
    <div className="qx-work-details">
      <div className="qx-detail-bar">
        <TxSegmented
          label={t("Details")}
          size="sm"
          value={tabs.active}
          options={tabs.items.map(item => ({ value: item.id, label: item.label }))}
          onChange={tabs.onChange}
        />
      </div>
      <div className="qx-detail-body">
        {tabs.active === "walk" && wfHasFullReport && validationPane}
        {tabs.active === "trades" && (
          <TradesTable
            key={`${selected.id}:${activeWorkCell ?? "single"}:${selected.state}:${positionMode}`}
            api={api}
            runId={selected.id}
            cell={activeWorkCell}
            currency={activeWork.currency}
            multi={!single}
            positionMode={positionMode}
            projection={activeWork.reportProjection}
            picked={chart.pickedTrade?.id ?? null}
            onPick={chart.onPickTrade}
            during={chart.drawdownSpan}
            onClearDuring={chart.onClearDrawdown}
          />
        )}
        {tabs.active === "rebalances" && (
          <Holdings.Rebalances
            api={api}
            runId={selected.id}
            cell={activeWorkCell}
            during={chart.drawdownSpan}
            onClearDuring={chart.onClearDrawdown}
          />
        )}
        {tabs.active === "contributions" && activeWork.multi && (
          <Holdings.Contributions
            rows={activeWork.multi.byInstrument}
            currency={activeWork.currency}
            onPickSymbol={chart.onPickSymbol}
          />
        )}
        {tabs.active === "log" && (
          <LogList
            api={api}
            runId={selected.id}
            cell={activeWorkCell}
            trade={chart.pickedTrade?.id ?? null}
            kinds={logKinds}
            onKinds={setLogKinds}
            onTrade={id => {
              void api.trades(selected.id, { id, cell: activeWorkCell }).then(page => {
                if (page.rows[0]) chart.onPickTrade(page.rows[0]);
              }, () => {});
            }}
          />
        )}
      </div>
    </div>
  );
}

function WorkHeader({
  selected,
  run,
  inspecting,
  chosenParams,
  singleParamsSummary,
  staleForValidation,
  diffItems,
  comparePicker,
  verify,
  onExitInspect,
}: {
  selected: StrategyRunRow;
  run: StrategyRun | null;
  inspecting: boolean;
  chosenParams: string | null;
  singleParamsSummary: string | null;
  staleForValidation: boolean;
  diffItems: DiffEntry[];
  comparePicker: ReactNode;
  verify?: WorkCanvasProps["verify"];
  onExitInspect(): void;
}) {
  return (
    <div className="qx-work-head">
      {inspecting && (
        <TxButton size="sm" variant="quiet" onClick={onExitInspect}>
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
      {verify && !inspecting && (
        <TxButton
          size="sm"
          variant="quiet"
          disabled={!verify.canVerify || verify.verifying}
          title={verify.disabledReason ?? t("Re-run this bar backtest on real ticks")}
          onClick={verify.onVerify}
        >
          {verify.verifying ? t("Verifying on ticks…") : t("Verify on real ticks")}
        </TxButton>
      )}
      <span className="tx-spacer" />
    </div>
  );
}

export function WorkCanvas({ api, runContext, chart, tabs, slots, verify, actions }: WorkCanvasProps) {
  const {
    runs, selected, run, compareRow, compareRunId, activeWork, activeWorkCell, activeStage,
    inspecting, wfHasFullReport, chosenParams, singleParamsSummary, staleForValidation,
    diffItems, isRunning, blocked, firstLines,
  } = runContext;
  const positionMode = (run?.settings.run?.positionMode ?? "net") as PositionMode;

  return (
    <div className="qx-work-scroll">
      {selected === null ? (
        runs === null ? <div className="fx-pad"><TxSkeleton width="40%" /></div> : <FirstRun title={t("Backtest inputs")} lines={firstLines} />
      ) : (
        <>
          <WorkHeader
            selected={selected}
            run={run}
            inspecting={inspecting}
            chosenParams={chosenParams}
            singleParamsSummary={singleParamsSummary}
            staleForValidation={staleForValidation}
            diffItems={diffItems}
            comparePicker={slots.comparePicker}
            verify={verify}
            onExitInspect={actions.onExitInspect}
          />

          {run?.failure ? (
            <>
              <FailedBlock run={run} onLine={actions.onGoLine} onRetry={run.kind === "single" && !isRunning && !blocked ? actions.onRetrySingle : undefined} />
              {run.failure.locals.length > 0 && (
                <FailureLocals run={run} onNotebook={() => actions.onNotebookFromRun(run)} />
              )}
            </>
          ) : (selected.kind === "sweep" || (selected.kind === "walk_forward" && !wfHasFullReport)) && !inspecting ? (
            slots.validationPane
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
                compared={compareRow && !inspecting ? { label: `#${compareRow.number}`, stats: compareRow.stats } : null}
                go={actions.onGoResultsSection}
              />
              {verify?.result && !inspecting && (
                <div className="qx-single-verify">
                  <VerifyTicksComparison result={verify.result} />
                </div>
              )}
              <WorkChartSection
                selectedId={selected.id}
                activeWork={activeWork}
                activeWorkCell={activeWorkCell}
                inspecting={inspecting}
                compareRunId={compareRunId}
                chart={chart}
              />
              <WorkDetailsTabs
                api={api}
                selected={selected}
                activeWork={activeWork}
                activeWorkCell={activeWorkCell}
                positionMode={positionMode}
                wfHasFullReport={wfHasFullReport}
                validationPane={slots.validationPane}
                tabs={tabs}
                chart={chart}
              />
            </>
          ) : (
            <div className="fx-pad"><TxSkeleton width="40%" /></div>
          )}
        </>
      )}
    </div>
  );
}
