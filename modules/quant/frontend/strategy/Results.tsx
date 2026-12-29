/* Strategy Results orchestrator: 14 report sections + on-demand neutral analyses (by_year, cost_sensitivity, monte_carlo). */
import { memo, useMemo, useRef, type ReactNode } from "react";
import { TxButton, TxIcon } from "@talyx/sdk";
import { t } from "../i18n";
import type { Parameter } from "../objects";
import { when } from "../shared/format";
import { LegacyCalcBar, Report } from "../shared/Report";
import { isLookaheadLeak } from "../shared/runApi";
import { TxRegionHead } from "../ui";
import type { ByYearResult, CostSensitivityResult, MonteCarloResult, ResultsViewData, StrategyApi, StrategyRun } from "./api";
import { lookaheadText } from "./Work";
import { CostsSection, InstrumentsSection, SectorsSection, StyleSection, instrumentCostColumns } from "./results/AttributionSections";
import { AccountSection, OrdersSection, TradesSection } from "./results/ExecutionSections";
import { SettingsSection, formatInstrumentFees, formatInstrumentSpread } from "./results/SettingsSection";
import { Fig, Why, dataToText, formatOrderPrice, type ComparedRun, type Stretch } from "./results/shared";
import { CrisisSection, EquitySection, LongShort, Periods, Rolling, Summary } from "./results/SummarySections";

export {
  AccountSection,
  CostsSection,
  CrisisSection,
  EquitySection,
  Fig,
  InstrumentsSection,
  LongShort,
  OrdersSection,
  Periods,
  Rolling,
  SectorsSection,
  SettingsSection,
  StyleSection,
  Summary,
  TradesSection,
  Why,
  dataToText,
  formatInstrumentFees,
  formatInstrumentSpread,
  formatOrderPrice,
  instrumentCostColumns,
  type ComparedRun,
  type Stretch,
};

export const SECTION_IDS = [
  "summary", "equity", "periods", "rolling", "longShort", "trades",
  "orders", "account", "sectors", "instruments", "style", "costs", "crisis", "settings",
];

export const SECTION_TITLES: Record<string, [string, string?]> = {
  summary: [t("Summary")],
  equity: [t("Equity and drawdowns")],
  periods: [t("Returns by period")],
  rolling: [t("Rolling")],
  longShort: [t("Exposure"), t("Legs and exposure")],
  trades: [t("Trades"), t("Positions")],
  orders: [t("Orders")],
  account: [t("Account")],
  sectors: [t("Sectors and stocks")],
  instruments: [t("Instruments")],
  style: [t("Benchmark regression exposure")],
  costs: [t("Costs and capacity")],
  crisis: [t("Crisis periods")],
  settings: [t("Settings")],
};

interface SectionActions {
  onJumpSection?(id: string): void;
  onOrder?(order: Record<string, any>): void;
  onTrade?(id: number): void;
  onUse?(): void;
  onDrawdown?(span: Stretch): void;
  onRunByYear?(): void;
  onRunCostSensitivity?(): void;
  onRunMonteCarlo?(): void;
}

const sectionTitle = (item: { id: string; title: string }, multi?: boolean) =>
  (multi ? SECTION_TITLES[item.id]?.[1] : undefined) ?? SECTION_TITLES[item.id]?.[0] ?? item.title;

export function ResultsView({
  api,
  run,
  cell,
  cellLabel,
  view,
  section,
  onSection,
  onStar,
  onNotebook,
  onOrder,
  onTrade,
  onDrawdown,
  onUse,
  onRerun,
  rerunning,
  byYear,
  byYearBusy,
  onRunByYear,
  costSensitivity,
  costSensitivityBusy,
  onRunCostSensitivity,
  monteCarlo,
  monteCarloBusy,
  onRunMonteCarlo,
  compare,
  multi,
  picker,
  onWork,
  parameters,
  pending,
}: {
  parameters?: Parameter[];
  pending?: boolean;
  api: StrategyApi;
  run: StrategyRun;
  cell?: number | null;
  cellLabel?: string | null;
  view: ResultsViewData | null;
  section: string | undefined;
  onSection(id: string): void;
  onStar?(): void;
  onNotebook?(): void;
  compare?: ReactNode;
  multi?: boolean;
  picker?: ReactNode;
  onWork?(): void;
  onOrder?(order: Record<string, any>): void;
  onTrade?(id: number): void;
  onDrawdown?(span: Stretch): void;
  onUse?(): void;
  onRerun?(): void;
  rerunning?: boolean;
  byYear?: ByYearResult | null;
  byYearBusy?: boolean;
  onRunByYear?(): void;
  costSensitivity?: CostSensitivityResult | null;
  costSensitivityBusy?: boolean;
  onRunCostSensitivity?(): void;
  monteCarlo?: MonteCarloResult | null;
  monteCarloBusy?: boolean;
  onRunMonteCarlo?(): void;
}) {
  const latest = useRef({ onSection, onOrder, onTrade, onDrawdown, onUse, onRunByYear, onRunCostSensitivity, onRunMonteCarlo });
  latest.current = { onSection, onOrder, onTrade, onDrawdown, onUse, onRunByYear, onRunCostSensitivity, onRunMonteCarlo };
  const actions = useMemo<SectionActions>(() => ({
    onJumpSection: id => latest.current.onSection(id),
    onOrder: onOrder && (order => latest.current.onOrder?.(order)),
    onTrade: onTrade && (id => latest.current.onTrade?.(id)),
    onUse: onUse && (() => latest.current.onUse?.()),
    onDrawdown: onDrawdown && (span => latest.current.onDrawdown?.(span)),
    onRunByYear: onRunByYear && (() => latest.current.onRunByYear?.()),
    onRunCostSensitivity: onRunCostSensitivity && (() => latest.current.onRunCostSensitivity?.()),
    onRunMonteCarlo: onRunMonteCarlo && (() => latest.current.onRunMonteCarlo?.()),
  }), [!!onOrder, !!onTrade, !!onUse, !!onDrawdown, !!onRunByYear, !!onRunCostSensitivity, !!onRunMonteCarlo]);

  if (view === null) return <div className="qx-results"><p className="fx-empty">{t("Reading the results…")}</p></div>;

  const titled = (item: { id: string; title: string }) => sectionTitle(item, multi);
  const effectiveLookahead = view.lookaheadBadge ?? run.lookaheadBadge;
  const lh = lookaheadText(effectiveLookahead);
  const resolvedCellLabel = cellLabel
    ?? run.cellLabel
    ?? (cell != null && Array.isArray((run.sweepSummary as { axes?: unknown[] } | null | undefined)?.axes)
      ? ((run.sweepSummary as { axes: { name: string }[] }).axes)
          .map(axis => {
            const param = (parameters ?? []).find(item => item.name === axis.name);
            const val = run.settings.params[axis.name];
            return val !== undefined ? `${param?.label || axis.name} ${String(val)}` : "";
          })
          .filter(Boolean)
          .join(" · ")
      : null);

  const projection = view.reportProjection ?? view.work?.reportProjection ?? null;
  const visibleToc = view.toc.filter(item => {
    if (item.id !== "sectors") return true;
    if (projection?.hasSectors === false) return false;
    return view.sections.sectors !== undefined;
  });
  const items = visibleToc.map(item => ({ value: item.id, label: titled(item) }));
  return (
    <Report
      key={JSON.stringify([run.id, cell])}
      section={section}
      onSection={onSection}
      items={items}
      busy={pending}
      header={
        <>
          <header className="qx-rhead">
            {onWork && <TxButton size="sm" variant="quiet" onClick={onWork}><TxIcon name="arrow-left" />{t("Work")}</TxButton>}
            {picker ?? <b>#{run.number}</b>}
            {cell != null && !picker && <span className="fx-t3">{resolvedCellLabel || t("Combination #{cell}", { cell })}</span>}
            <span className="fx-t3 qw-run-time">{run.createdAt ? when(run.createdAt) : ""}</span>
            {run.settings.data.since && (
              <span className="fx-t3 qx-per" title={run.settings.data.since + " – " + (run.dataTo ?? run.settings.data.until)}>
                {dataToText(run.settings.data.since)} – {dataToText(run.dataTo ?? run.settings.data.until)}
              </span>
            )}
            {lh && <span className={isLookaheadLeak(effectiveLookahead) ? "fx-attn" : "fx-t3"}>{lh}</span>}
            {compare}
            <span className="tx-spacer" />
            {onNotebook && <TxButton size="sm" variant="quiet" onClick={onNotebook}>{t("Notebook")}</TxButton>}
            {onStar && (
              <TxButton
                size="sm"
                variant="quiet"
                aria-pressed={run.starred}
                onClick={onStar}
                title={run.starred ? t("★ Kept") : t("☆ Keep")}
                aria-label={run.starred ? t("★ Kept") : t("☆ Keep")}
              >
                <TxIcon name="star" /><span className="qw-keep-label">{run.starred ? t("Kept") : t("Keep")}</span>
              </TxButton>
            )}
          </header>
          {run.legacyCalc && (
            <LegacyCalcBar
              onRerun={run.kind === "single" ? onRerun : undefined}
              rerunning={rerunning}
            />
          )}
        </>
      }
    >
      <div className="qx-results qx-rsecs">
        <Sections
          api={api}
          run={run}
          cell={cell}
          view={view}
          multi={multi}
          parameters={parameters}
          byYear={byYear}
          byYearBusy={byYearBusy}
          costSensitivity={costSensitivity}
          costSensitivityBusy={costSensitivityBusy}
          monteCarlo={monteCarlo}
          monteCarloBusy={monteCarloBusy}
          actions={actions}
        />
      </div>
    </Report>
  );
}

const Sections = memo(function Sections({
  api,
  run,
  cell,
  view,
  multi,
  parameters,
  byYear,
  byYearBusy,
  costSensitivity,
  costSensitivityBusy,
  monteCarlo,
  monteCarloBusy,
  actions,
}: {
  api: StrategyApi;
  run: StrategyRun;
  cell?: number | null;
  view: ResultsViewData;
  multi?: boolean;
  parameters?: Parameter[];
  byYear?: ByYearResult | null;
  byYearBusy?: boolean;
  costSensitivity?: CostSensitivityResult | null;
  costSensitivityBusy?: boolean;
  monteCarlo?: MonteCarloResult | null;
  monteCarloBusy?: boolean;
  actions: SectionActions;
}) {
  const { onJumpSection, onOrder, onTrade, onUse, onDrawdown, onRunByYear, onRunCostSensitivity, onRunMonteCarlo } = actions;
  const sections = view.sections;
  const missing = view.missing;
  const titled = (item: { id: string; title: string }) => sectionTitle(item, multi);

  const projection = view.reportProjection ?? view.work?.reportProjection ?? null;
  const body = (id: string): ReactNode => {
    const data = sections[id];
    if (data === undefined) return <Why text={missing[id] ?? t("This section was not built")} />;
    switch (id) {
      case "summary": return <Summary data={data} run={run} work={view.work} compared={view.compared} onJumpSection={onJumpSection} />;
      case "equity": return <EquitySection data={data} missing={missing} title={titled({ id, title: "" })} onDrawdown={onDrawdown} multi={multi} />;
      case "periods": return <Periods data={data} byYear={byYear} byYearBusy={byYearBusy} onRunByYear={onRunByYear} onPeriod={onDrawdown} multi={multi} />;
      case "rolling": return <Rolling data={data} bench={sections.summary?.benchmarkLabel ?? sections.periods?.benchmarkLabel} />;
      case "longShort": return <LongShort data={data} multi={multi} />;
      case "trades": return <TradesSection data={data} monteCarlo={monteCarlo} monteCarloBusy={monteCarloBusy} onRunMonteCarlo={onRunMonteCarlo} onTrade={onTrade} multi={multi} compared={view.compared} />;
      case "orders": return <OrdersSection api={api} runId={run.id} cell={cell} counts={data.counts ?? {}} rejectedByReason={data.rejectedByReason} multi={multi} onOrder={onOrder} />;
      case "account": return <AccountSection data={data} api={api} runId={run.id} cell={cell} />;
      case "sectors": return <SectorsSection data={data} />;
      case "instruments": return <InstrumentsSection data={data} projection={projection} />;
      case "style": return <StyleSection data={data} />;
      case "costs": return <CostsSection data={data} projection={projection} sensitivity={costSensitivity} sensitivityBusy={costSensitivityBusy} onRunSensitivity={onRunCostSensitivity} />;
      case "crisis": return <CrisisSection data={data} run={run} bench={sections.summary?.benchmarkLabel ?? sections.periods?.benchmarkLabel} />;
      case "settings": return <SettingsSection data={data} run={run} parameters={parameters} onUse={onUse} />;
      default: return null;
    }
  };

  const visibleToc = view.toc.filter(item => {
    if (item.id !== "sectors") return true;
    if (projection?.hasSectors === false) return false;
    return sections.sectors !== undefined;
  });

  return (
    <>
      {visibleToc.map(item => (
        <section key={item.id} data-report-section={item.id} className="qx-section" aria-label={titled(item)}>
          {item.id !== "summary" && item.id !== "equity" && item.id !== "trades" && (
            <TxRegionHead
              title={titled(item)}
              sub={
                item.id === "longShort" ? (multi ? undefined : t("share of equity, daily"))
                  : item.id === "rolling" && sections.rolling?.window ? t("{days}-day window", { days: sections.rolling.window })
                    : item.id === "settings" ? t("of #{number}", { number: run.number })
                      : undefined
              }
            />
          )}
          {body(item.id)}
        </section>
      ))}
      {Object.keys(view.figuresFailed).length > 0 && (
        <section className="qx-section">
          <h3>{t("Charts that could not be drawn")}</h3>
          {Object.entries(view.figuresFailed).map(([name, reason]) => (
            <Why key={name} text={`${name}: ${reason}`} />
          ))}
        </section>
      )}
    </>
  );
});
