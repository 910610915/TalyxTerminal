/* Strategy Results canvas: failure/empty/validation states and the 14-section Strategy ResultsView. */
import { useEffect, useState, type ReactNode } from "react";
import { TxButton, TxFailure, TxIcon, TxSkeleton } from "@talyx/sdk";
import { t } from "../i18n";
import { TxRunPicker } from "../ui";
import { NoResultsYet, type FirstLine } from "../shared/FirstRun";
import { when } from "../shared/format";
import type { Parameter } from "../objects";
import {
  usable,
  type ByYearResult,
  type CostSensitivityResult,
  type MonteCarloResult,
  type ResultsViewData,
  type StrategyApi,
  type StrategyRun,
  type StrategyRunRow,
} from "./api";
import { FailedBlock } from "./FailedBlock";
import { ResultsView, type Stretch } from "./Results";

export interface ResultsCanvasProps {
  api: StrategyApi;
  runContext: {
    runs: unknown;
    list: StrategyRunRow[];
    selected: StrategyRunRow | null;
    run: StrategyRun | null;
    activeCell: number | null;
    chosenParams: string | null;
    canReadResults: boolean;
    currentResults: ResultsViewData | null;
    currentResultsError: string | null;
    section: string | undefined;
    parameters: Parameter[];
    firstLines: FirstLine[];
    isRunning?: boolean;
  };
  analyses: {
    byYear: ByYearResult | null;
    byYearBusy: boolean;
    onRunByYear(): void;
    costSensitivity: CostSensitivityResult | null;
    costSensitivityBusy: boolean;
    onRunCostSensitivity(): void;
    monteCarlo: MonteCarloResult | null;
    monteCarloBusy: boolean;
    onRunMonteCarlo(): void;
  };
  slots: {
    comparePicker: ReactNode;
    validationPane: ReactNode;
  };
  actions: {
    onSection(id: string): void;
    onSwitchToWork(): void;
    onSelectRun(id: string): void;
    onGoLine(file: string | null | undefined, line: number): void;
    onStar(run: StrategyRun): void;
    onNotebook(run: StrategyRun): void;
    onOrder(order: Record<string, any>): void;
    onTrade(id: number): void;
    onDrawdown(span: Stretch): void;
    onUse(run: StrategyRun): void;
    onRerun?(): void;
  };
}

function ResultsRunPicker({
  run,
  list,
  selectedId,
  chosenParams,
  onSelectRun,
  onChoosing,
}: {
  run: StrategyRun;
  list: StrategyRunRow[];
  selectedId?: string;
  chosenParams: string | null;
  onSelectRun(id: string): void;
  onChoosing(id: string): void;
}) {
  return (
    <>
      <TxRunPicker
        run={`#${run.number}`}
        items={list.map(item => ({
          id: item.id,
          label: `#${item.number}`,
          detail: item.createdAt ? when(item.createdAt) : "",
          checked: item.id === selectedId,
          onSelect: () => onSelectRun(item.id),
        }))}
      />
      {run.kind === "sweep" && (
        <TxButton size="sm" variant="quiet" onClick={() => onChoosing(run.id)} title={chosenParams || t("Combinations")}>
          <span className="qw-cell-name">{chosenParams || t("Combinations")}</span><TxIcon name="chevron-down" />
        </TxButton>
      )}
      {run.kind === "walk_forward" && (
        <TxButton size="sm" variant="quiet" onClick={() => onChoosing(run.id)}>{t("Windows")}</TxButton>
      )}
    </>
  );
}

export function ResultsCanvas({ api, runContext, analyses, slots, actions }: ResultsCanvasProps) {
  const {
    runs, list, selected, run, activeCell, chosenParams, canReadResults,
    currentResults, currentResultsError, section, parameters, firstLines,
  } = runContext;
  const [choosing, setChoosing] = useState<string | null>(null);

  useEffect(() => {
    setChoosing(null);
  }, [selected?.id, activeCell]);

  return (
    <div className="qx-results-wrap">
      {run?.failure ? (
        <FailedBlock run={run} onLine={actions.onGoLine} />
      ) : currentResultsError ? (
        <TxFailure title={t("Could not read this run’s results")} message={currentResultsError} />
      ) : !selected && runs !== null ? (
        <NoResultsYet lines={firstLines} toWork={actions.onSwitchToWork} />
      ) : selected && slots.validationPane && (!canReadResults || choosing === selected.id) ? (
        <div className="qx-work-scroll">
          <div className="qx-work-head">
            {canReadResults && choosing === selected.id && (
              <TxButton size="sm" variant="quiet" onClick={() => setChoosing(null)}>
                <TxIcon name="arrow-left" />{t("Results")}
              </TxButton>
            )}
            <b>#{selected.number}</b>{when(selected.createdAt)}
          </div>
          {slots.validationPane}
        </div>
      ) : selected && !canReadResults ? (
        <p className="fx-empty" role="status">{t("This run has no Results yet.")}</p>
      ) : run ? (
        <ResultsView
          api={api}
          run={run}
          cell={activeCell}
          cellLabel={chosenParams}
          view={currentResults}
          section={section}
          onSection={actions.onSection}
          parameters={parameters}
          multi={currentResults?.work?.kind === "multi"}
          compare={usable(selected) ? slots.comparePicker : undefined}
          picker={
            <ResultsRunPicker
              run={run}
              list={list}
              selectedId={selected?.id}
              chosenParams={chosenParams}
              onSelectRun={actions.onSelectRun}
              onChoosing={setChoosing}
            />
          }
          onStar={() => actions.onStar(run)}
          onNotebook={() => actions.onNotebook(run)}
          onOrder={actions.onOrder}
          onTrade={actions.onTrade}
          onDrawdown={actions.onDrawdown}
          onUse={() => actions.onUse(run)}
          onRerun={run.kind === "single" && run.editableObjectId !== null ? actions.onRerun : undefined}
          rerunning={runContext.isRunning}
          byYear={analyses.byYear}
          byYearBusy={analyses.byYearBusy}
          onRunByYear={analyses.onRunByYear}
          costSensitivity={analyses.costSensitivity}
          costSensitivityBusy={analyses.costSensitivityBusy}
          onRunCostSensitivity={analyses.onRunCostSensitivity}
          monteCarlo={analyses.monteCarlo}
          monteCarloBusy={analyses.monteCarloBusy}
          onRunMonteCarlo={analyses.onRunMonteCarlo}
        />
      ) : (
        <div className="fx-pad"><TxSkeleton width="40%" /></div>
      )}
    </div>
  );
}
