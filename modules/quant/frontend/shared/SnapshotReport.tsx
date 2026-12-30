import { reviewName } from "./Workbench";
import { useState } from "react";
import { TxButton, TxIcon, TxSkeleton, type ModuleContext } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import type { ShellState } from "../QuantShell";
import type { RunView } from "../objects";
import { t } from "../i18n";
import { defaultSignalTab, signalApi, type SignalTabId } from "../signal/api";
import { SignalResults } from "../signal/SignalResults";
import { allocationApi, type AllocationTabId, type PoolRow } from "../allocation/api";
import { AllocationResults } from "../allocation/Results";
import { strategyApi } from "../strategy/api";
import { ResultsView } from "../strategy/Results";
import { openRunInChart } from "./openInChart";
import { useProjection } from "./projection";

/** A library rerun need not have a local project. Only fetch material recorded for this run. */
export async function loadReport(ctx: ModuleContext, run: RunView, cell: number | null, signal: AbortSignal) {
  const missing = t("The saved report or its settings are unavailable for this run.");
  if (run.state !== "completed") {
    throw new Error(run.error?.message ?? run.summary.message ?? t("The run has no completed report."));
  }
  if (run.objectKind === "strategy") {
    const api = strategyApi(ctx);
    const summary = await api.runSummary(run.id, cell);
    if (cell == null ? !run.reportBuilt : summary.reportBuilt === false) throw new Error(missing);
    const view = await api.results(run.id, undefined, cell, signal);
    if (!view.sections.summary || !view.sections.settings || !view.toc.length) throw new Error(missing);
    return {kind: "strategy" as const, api, summary, view, cellLabel: summary.cellLabel ?? run.cellLabel ?? null};
  }
  if (run.objectKind === "signal") {
    if (!run.reportBuilt) throw new Error(missing);
    const api = signalApi(ctx);
    const bundle = await api.results(run.id, undefined, signal);
    if (!bundle.sections.returns && !bundle.sections.ic) throw new Error(missing);
    return {kind: "signal" as const, api, bundle};
  }
  if (run.objectKind === "allocation") {
    if (cell == null && !run.reportBuilt) throw new Error(missing);
    const api = allocationApi(ctx);
    const [summary, bundle] = await Promise.all([
      cell != null ? api.runSummary(run.id, signal, cell) : Promise.resolve(null),
      api.results(run.id, undefined, signal, cell ?? undefined),
    ]);
    const pool = bundle.sections.settings?.settings.pool;
    if (!bundle.sections.summary || !Array.isArray(pool)) throw new Error(missing);
    return {kind: "allocation" as const, api, bundle, pool: pool as PoolRow[], cellLabel: summary?.cellLabel ?? run.cellLabel ?? null};
  }
  throw new Error(missing);
}

export function SnapshotReport({ctx, run, title, state, update, onHome, onNotebook}: {
  ctx: ModuleContext;
  run: RunView;
  title: string;
  state: ShellState;
  update(patch: Partial<ShellState>): void;
  onHome(): void;
  onNotebook(id: string): void;
}) {
  const cell = state.runCell ?? null;
  const {value, error} = useProjection(JSON.stringify([run.id, cell]), signal => loadReport(ctx, run, cell, signal));
  const [creating, setCreating] = useState(false);
  const [openingChart, setOpeningChart] = useState(false);
  const [issue, setIssue] = useState<string | null>(null);
  const openChart = async () => {
    if (openingChart) return;
    setOpeningChart(true);
    setIssue(null);
    try {
      await openRunInChart(ctx, { runId: run.id, cell });
    } catch (reason) {
      setIssue(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setOpeningChart(false);
    }
  };
  const review = async () => {
    setCreating(true);
    setIssue(null);
    try {
      const combination = value && "cellLabel" in value ? value.cellLabel : run.cellLabel;
      const result = await createClient(ctx).create_object({
        kind: "notebook",
        name: reviewName(run.summary.name, run.number, combination),
        fromRun: {runId: run.id, ...(cell != null ? {cell} : {})},
      });
      onNotebook(result.objectId);
    } catch (reason) {
      setIssue(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setCreating(false);
    }
  };
  const page = run.objectKind === "signal" ? "sg-page" : run.objectKind === "allocation" ? "al-page" : "";
  return <div className={`qx-page fx-page ${page}`}>
    <header className="qx-bar">
      <TxButton size="sm" variant="quiet" onClick={onHome} title={t("Back")}><TxIcon name="arrow-left" />{t("Back")}</TxButton>
      <b className="qx-title-name" title={reviewName(run.summary.name, run.number, run.cellLabel)}>{title}</b>
      <span className="fx-t3" title={t("This run has no editable project in its workspace.")}>{t("Read only")}</span>
      <span className="tx-spacer" />
      {value?.kind === "strategy" && (
        <TxButton size="sm" variant="quiet" disabled={openingChart} onClick={() => void openChart()}>
          <TxIcon name="arrow-up-right" />{t("Open in Chart")}
        </TxButton>
      )}
      {value && <TxButton size="sm" variant="quiet" disabled={creating} onClick={() => void review()}>{t("Notebook")}</TxButton>}
    </header>
    {(issue || error) && <p className="qx-page-error" role="alert">{issue || error}</p>}
    {!value && !error && <TxSkeleton width="60%" />}
    {value?.kind === "strategy" && <ResultsView api={value.api} run={value.summary} cell={cell} cellLabel={value.cellLabel} view={value.view}
      multi={value.view.work?.kind === "multi"} section={state.section} onSection={section => update({section})} />}
    {value?.kind === "signal" && <SignalResults sapi={value.api} bundle={value.bundle} compareBundle={null} legacyCalc={run.legacyCalc}
      activeTab={(state.tab as SignalTabId | undefined) ?? defaultSignalTab(value.bundle)} onTab={tab => update({tab})} />}
    {value?.kind === "allocation" && <AllocationResults aapi={value.api} bundle={value.bundle} cell={cell ?? undefined} compareBundle={null}
      legacyCalc={run.legacyCalc} pool={value.pool} readOnly activeTab={(state.tab as AllocationTabId | undefined) ?? "summary"} onTab={tab => update({tab})} />}
  </div>;
}
