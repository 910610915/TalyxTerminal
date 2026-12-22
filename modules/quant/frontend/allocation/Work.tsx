/* Slimmed Allocation Work view + docked Runs table:
   - Neutral KPI strip (CAGR, Volatility, Sharpe, Max DD, vs Benchmark / Equal Weight, Turnover, Cost drag)
   - Plain-text notices: symbols.used/dropped, zero-variance/stale warnings, cross-timezone W-FRI weekly covariance,
     union annualization, long-holiday deferral date, lookahead badge (Code mode)
   - Solid-surface portfolio equity + drawdown chart & weight evolution chart (clicking a date inspects that period)
   - ThisPeriod weights & rebalance table (NO ReviewBox, NO Pin/Trial, NO Checks, NO HeldView!). */
import { t } from "../i18n";
import { useMemo, useState } from "react";
import { TxButton, TxCheckbox, TxIconButton, TxInput, TxKeyNumbers, TxSegmented, txDelta, type TxKeyNumber } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { Plot, type PlotPoint } from "../chart/Plot";
import { nf, pc, pct, pp, sgn, toneClass, when } from "../shared/format";
import { ThisPeriod } from "./ThisPeriod";
import {
  allocationNotices,
  assetLabel,
  cashRateLabel,
  covariancePeriod,
  buildPortfolioEquityFigure,
  buildWeightEvolutionFigure, flatWeightLabel,
  isActive,
  isAllocationLookaheadLeak,
  lookaheadBadgeText,
  usable,
  type AllocationMetrics,
  type AllocationResultsBundle,
  type AllocationRunRow,
  type AllocationRunSummary,
  type CostRow,
  type PoolRow,
  type ThisPeriodRow,
} from "./api";

export function allocationKeyNumbers(
  metrics: AllocationMetrics | null | undefined,
  compared: AllocationMetrics | null | undefined,
  compareNumber?: number,
  onOpenTab?: (tab: string) => void,
): TxKeyNumber[] {
  const d = (text: string) => (compared && compareNumber != null ? txDelta(text, `#${compareNumber}`) : undefined);
  const benchIsEqual = Boolean(metrics?.benchmarkIsEqual);
  const benchLabel = metrics?.benchmarkLabel ? t("vs {benchmark}", { benchmark: metrics.benchmarkLabel }) : t("vs Benchmark");

  const items: TxKeyNumber[] = [
    {
      label: "CAGR",
      value: metrics?.cagr != null ? pc(metrics.cagr, 2) : "—",
      tone: metrics?.cagr == null ? undefined : metrics.cagr >= 0 ? "up" : "down",
      delta: metrics?.cagr != null && compared?.cagr != null ? d(pp(metrics.cagr - compared.cagr, 2)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("summary") : undefined,
    },
    {
      label: t("Volatility"),
      value: metrics?.vol != null ? pct(metrics.vol, 2) : "—",
      delta: metrics?.vol != null && compared?.vol != null ? d(pp(metrics.vol - compared.vol, 2)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("risk") : undefined,
    },
    {
      label: t("Sharpe"),
      value: metrics?.sharpe != null ? nf(metrics.sharpe, 2) : "—",
      delta: metrics?.sharpe != null && compared?.sharpe != null ? d(sgn(metrics.sharpe - compared.sharpe, 2)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("summary") : undefined,
    },
    {
      label: t("Max drawdown"),
      value: metrics?.maxDrawdown != null ? pc(metrics.maxDrawdown, 1) : "—",
      delta: metrics?.maxDrawdown != null && compared?.maxDrawdown != null ? d(pp(metrics.maxDrawdown - compared.maxDrawdown, 1)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("summary") : undefined,
    },
  ];

  if (!benchIsEqual && metrics?.vsBenchmark != null) {
    items.push({
      label: benchLabel,
      value: metrics.vsBenchmark != null ? pp(metrics.vsBenchmark, 2) : "—",
      unit: t("a year"),
      tone: metrics.vsBenchmark == null ? undefined : metrics.vsBenchmark >= 0 ? "up" : "down",
      delta: metrics.vsBenchmark != null && compared?.vsBenchmark != null ? d(pp(metrics.vsBenchmark - compared.vsBenchmark, 2)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("attribution") : undefined,
    });
  }

  items.push(
    {
      label: t("vs equal weight"),
      value: metrics?.vsEqualWeight != null ? pp(metrics.vsEqualWeight, 2) : "—",
      unit: t("a year"),
      tone: metrics?.vsEqualWeight == null ? undefined : metrics.vsEqualWeight >= 0 ? "up" : "down",
      delta: metrics?.vsEqualWeight != null && compared?.vsEqualWeight != null ? d(pp(metrics.vsEqualWeight - compared.vsEqualWeight, 2)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("attribution") : undefined,
    },
    {
      label: t("Turnover"),
      value: metrics?.turnover != null ? pct(metrics.turnover, 0) : "—",
      unit: t("a year"),
      delta: metrics?.turnover != null && compared?.turnover != null ? d(pp(metrics.turnover - compared.turnover, 0)) : undefined,
      onClick: onOpenTab ? () => onOpenTab("weights") : undefined,
    },
  );

  return items;
}

export function AllocationWork({
  run,
  bundle,
  compareBundle,
  compareNumber,
  pool,
  costs,
  capital,
  currency,
  pickedDate,
  onPickDate,
  onOpenTab,
}: {
  run: AllocationRunSummary | null;
  bundle: AllocationResultsBundle | null;
  compareBundle: AllocationResultsBundle | null;
  compareNumber?: number;
  pool: PoolRow[];
  costs: CostRow[];
  capital: number | null;
  currency: string;
  pickedDate: string | null;
  onPickDate(date: string | null): void;
  onOpenTab(tab: string): void;
}) {
  const [stackChoice, setStackBy] = useState<"group" | "asset" | null>(null);
  const stackBy = stackChoice ?? (new Set(pool.map(item => item.group)).size > 1 ? "group" : "asset");

  const metrics = bundle?.metrics ?? run?.metrics ?? null;
  const compareMetrics = compareBundle?.metrics ?? null;
  const symbols = bundle?.work?.symbols ?? run?.symbols ?? null;
  const notices = allocationNotices(pool, symbols?.dropped ?? [], bundle?.work?.warnings ?? run?.warnings ?? []);
  const daily = bundle?.work?.daily ?? [];
  const weightsSec = bundle?.sections.weights;

  const equityFig = useMemo(
    () => buildPortfolioEquityFigure(daily, compareBundle?.work?.daily, compareNumber, metrics?.benchmarkLabel),
    [daily, compareBundle?.work?.daily, compareNumber, metrics?.benchmarkLabel],
  );
  const weightFig = useMemo(
    () => buildWeightEvolutionFigure(weightsSec?.weights, pool, stackBy),
    [weightsSec?.weights, pool, stackBy],
  );

  const latestPeriodDate = weightsSec?.periodDates.at(-1) ?? null;
  const effectiveDate = pickedDate
    ? weightsSec?.periodDates.filter(d => d <= pickedDate.slice(0, 10)).at(-1) ?? null
    : latestPeriodDate;
  const activePeriodMeta = weightsSec?.periods.find(p => p.date === effectiveDate) ?? null;
  const activeRows: ThisPeriodRow[] = useMemo(() => {
    if (!weightsSec || !effectiveDate) return [];
    const byAsset = new Map(pool.map(row => [row.versionId ?? row.strategyObjectId ?? row.ticker, row.group]));
    const latest = new Map(weightsSec.thisPeriod.map(row => [row.asset, row]));
    return Object.entries(weightsSec.weights[effectiveDate]).map(([asset, weight]) => ({
      asset, label: assetLabel(pool, asset), weight,
      group: byAsset.get(asset) ?? latest.get(asset)?.group ?? null,
      riskShare: weightsSec.riskShares[effectiveDate][asset],
      drifted: weightsSec.drifted?.[effectiveDate]?.[asset],
      bound: activePeriodMeta?.locked?.includes(asset) ? t("Locked") :
        effectiveDate === latestPeriodDate ? latest.get(asset)?.bound : null,
    }));
  }, [weightsSec, effectiveDate, pool, latestPeriodDate, activePeriodMeta]);
  const groups = Array.from(new Set(activeRows.map(row => row.group ?? "Other")));

  const covFreq = symbols?.covarianceFrequency ?? metrics?.covarianceFrequency;
  const covObs = symbols?.covarianceSampleObs ?? metrics?.covarianceSampleObs;
  const unionAnn = symbols?.unionAnnualization ?? metrics?.unionAnnualization;
  const effectiveLookahead = run?.lookaheadBadge ?? bundle?.lookaheadBadge;
  const lhText = lookaheadBadgeText(effectiveLookahead);

  return (
    <div className="al-work-scroll">
      {metrics && (
        <div className="al-kpi-strip">
          <TxKeyNumbers
            items={allocationKeyNumbers(metrics, compareMetrics, compareNumber, onOpenTab)}
          />

          {/* Plain-text neutral metadata & warning strip */}
          <div className="al-meta-line">
            {symbols && (
              <span>
                {t("Pool used")}: <b className="fx-num">{`${symbols.used}/${symbols.requested}`}</b>
              </span>
            )}
            {covFreq && (
              <span className="fx-t3">
                {t("Covariance: {freq} ({obs} obs)", { freq: covariancePeriod(covFreq), obs: covObs ?? "—" })}
              </span>
            )}
            {unionAnn && Math.abs(unionAnn - 252) > 1 && (
              <span className="fx-t3">
                {t("Union calendar annualization: {days} d/yr", { days: Math.round(unionAnn) })}
              </span>
            )}
            {metrics.cashWeight != null && Math.abs(metrics.cashWeight) > 1e-4 && (
              <span className="fx-t3">
                {t("Cash")}: <b className="fx-num">{pct(metrics.cashWeight, 1)}</b> ({cashRateLabel(metrics.cashRateBasis)})
              </span>
            )}
            {lhText && (
              <span className={isAllocationLookaheadLeak(effectiveLookahead) ? "fx-attn" : "fx-t3"}>
                {lhText}
              </span>
            )}
          </div>

          {notices.length > 0 && (
            <div className="al-notices" role="status">
              {notices.map((w, idx) => (
                <span key={idx} className={w.reason ? "fx-watch" : undefined}>{w.message}</span>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Solid-surface Portfolio Equity & Drawdown + Weight Evolution charts */}
      <div className="al-charts-grid">
        <section className="al-card">
          <TxRegionHead title={t("Portfolio equity & drawdown")} sub={t("Net of costs, union calendar")} />
          <div className="al-card-pad">
            {equityFig ? (
              <div className="fx-rch" data-size="l">
                <Plot figure={equityFig} ariaLabel={t("Portfolio equity and drawdown")}
                  onPoint={pt => { if (pt.x && pt.key !== "compare_eq") onPickDate(String(pt.x)); }} />
              </div>
            ) : (
              <p className="fx-why" role="status">{t("Portfolio equity curve will appear after running.")}</p>
            )}
          </div>
        </section>

        <section className="al-card">
          <TxRegionHead title={t("Weight evolution")} sub={t("Click a period to inspect weights below")}>
            <TxSegmented
              size="sm"
              label={t("Stack by")}
              value={stackBy}
              onChange={v => setStackBy(v as "group" | "asset")}
              options={[{ value: "group", label: t("Group") }, { value: "asset", label: t("Asset") }]}
            />
          </TxRegionHead>
          <div className="al-card-pad">
            {flatWeightLabel(weightFig)
              ? <p className="fx-why">{t("{name} held 100% throughout.", {name: flatWeightLabel(weightFig)!})}</p>
              : weightFig ? (
              <div className="fx-rch" data-size="l">
                <Plot
                  figure={weightFig}
                  ariaLabel={t("Portfolio weight evolution")}
                  onPoint={(pt: PlotPoint) => { if (pt.x) onPickDate(String(pt.x)); }}
                />
              </div>
            ) : (
              <p className="fx-why" role="status">{t("Weight history will appear after running.")}</p>
            )}
          </div>
        </section>
      </div>

      {/* ThisPeriod weights & rebalance table */}
      {activeRows.length > 0 && (
        <ThisPeriod
          rows={activeRows}
          groups={groups}
          periodDate={latestPeriodDate}
          pickedDate={pickedDate ? effectiveDate : null}
          periodMeta={activePeriodMeta}
          capital={capital}
          currency={currency}
          costs={costs}
          cashRateBasis={metrics?.cashRateBasis}
          onClearPicked={() => onPickDate(null)}
        />
      )}
    </div>
  );
}

/* Independent docked, collapsible & drag-resizable Runs bottom bar for Allocation (single runs + 2D sweeps). */
export function AllocationRunsDock({
  runs,
  selectedId,
  compareId,
  isCodeMode,
  checkingLookaheadId,
  onSelect,
  onCompare,
  onStar,
  onNote,
  onApply,
  onDelete,
  onCheckLookahead,
  onClose,
}: {
  runs: AllocationRunRow[];
  selectedId: string | null;
  compareId: string | null;
  isCodeMode: boolean;
  checkingLookaheadId: string | null;
  onSelect(runId: string): void;
  onCompare(runId: string | undefined): void;
  onStar(run: AllocationRunRow): void;
  onNote(run: AllocationRunRow, note: string): void;
  onApply(run: AllocationRunRow): void;
  onDelete(run: AllocationRunRow): void;
  onCheckLookahead(run: AllocationRunRow): void;
  onClose(): void;
}) {
  const [editingNote, setEditingNote] = useState<{ id: string; text: string } | null>(null);
  const selected = runs.find(r => r.id === selectedId) ?? null;

  return (
    <section className="qx-runsdock" aria-label={t("Runs")}>
      <header className="qx-runsdock-head">
        <h3>{t("Runs")}</h3>
        <span className="qx-cnt">{runs.length}</span>
        {compareId && (
          <span className="qx-runsdock-meta">
            {t("Comparing against #{number}", { number: runs.find(r => r.id === compareId)?.number ?? "" })}
            <TxButton size="sm" variant="quiet" onClick={() => onCompare(undefined)}>{t("Clear")}</TxButton>
          </span>
        )}
        <span className="tx-spacer" />
        {selected && usable(selected) && (
          <>
            {isCodeMode && selected.runKind === "single" && (
              <TxButton
                size="sm"
                variant="quiet"
                disabled={checkingLookaheadId === selected.id}
                onClick={() => onCheckLookahead(selected)}
              >
                {checkingLookaheadId === selected.id ? t("Checking lookahead…") : t("Check code lookahead")}
              </TxButton>
            )}
            {selected.runKind === "single" && (
              <TxButton size="sm" variant="quiet" onClick={() => onApply(selected)}>
                {t("Apply run")}
              </TxButton>
            )}
          </>
        )}
        <TxIconButton size="sm" icon="arrow-left" label={t("Hide runs")} onClick={onClose} />
      </header>

      <div className="qx-runsdock-body fx-rtable">
        {runs.length === 0 ? (
          <p className="fx-empty">{t("No runs yet. Press Run backtest to record the first run.")}</p>
        ) : (
          <table className="fx-g qx-runsdock-table" aria-label={t("Runs")}>
            <thead>
              <tr>
                <th className="l qx-col-tight">{t("Vs")}</th>
                <th className="l qx-col-tight">#</th>
                <th className="l qx-col-tight">{t("Kind")}</th>
                <th className="l">{t("Time")}</th>
                <th>CAGR</th>
                <th>{t("Volatility")}</th>
                <th>{t("Sharpe")}</th>
                <th>{t("Max DD")}</th>
                <th>{t("Turnover")}</th>
                <th className="l">{t("Note")}</th>
                <th className="l">{t("Status")}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {runs.map(row => {
                const isSelected = row.id === selectedId;
                const isCompared = row.id === compareId;
                const canCompare = usable(row) && row.runKind === "single" && !isSelected;
                const editing = editingNote?.id === row.id;
                const isSweep = row.runKind === "sweep";
                const lh = lookaheadBadgeText(row.lookaheadBadge);
                const statusWord = row.state === "completed" ? "" : row.state === "failed" ? t("Failed") : row.state === "cancelled" ? t("Stopped") : row.state === "interrupted" ? t("Interrupted") : t("Running");
                return (
                  <tr
                    key={row.id}
                    data-selected={isSelected ? "" : undefined}
                    onClick={() => onSelect(row.id)}
                  >
                    <td className="l qx-col-tight" onClick={e => e.stopPropagation()}>
                      <TxCheckbox
                        label=""
                        aria-label={t("Compare #{number}", { number: row.number })}
                        checked={isCompared}
                        disabled={!canCompare}
                        onCheckedChange={checked => onCompare(checked ? row.id : undefined)}
                      />
                    </td>
                    <td className="l qx-col-tight qx-run-id">
                      <TxButton
                        size="sm"
                        variant="quiet"
                        className="qx-star-btn"
                        aria-label={row.starred ? t("Unstar #{number}", { number: row.number }) : t("Star #{number}", { number: row.number })}
                        onClick={e => { e.stopPropagation(); onStar(row); }}
                      >
                        {row.starred ? "★" : "☆"}
                      </TxButton>
                      <span>#{row.number}</span>
                    </td>
                    <td className="l qx-col-tight fx-t2">{isSweep ? t("2D Sweep") : t("Single run")}</td>
                    <td className="l fx-t3">{row.createdAt ? when(row.createdAt) : "—"}</td>
                    <td className={toneClass(isSweep ? row.metrics?.bestCagr : row.metrics?.cagr)}>
                      {isSweep
                        ? (row.metrics?.bestCagr != null ? pc(row.metrics.bestCagr, 2) : "—")
                        : (row.metrics?.cagr != null ? pc(row.metrics.cagr, 2) : "—")}
                    </td>
                    <td>{row.metrics?.vol != null ? pct(row.metrics.vol, 2) : "—"}</td>
                    <td>
                      {isSweep
                        ? (row.metrics?.bestSharpe != null ? nf(row.metrics.bestSharpe, 2) : "—")
                        : (row.metrics?.sharpe != null ? nf(row.metrics.sharpe, 2) : "—")}
                    </td>
                    <td>{row.metrics?.maxDrawdown != null ? pc(row.metrics.maxDrawdown, 1) : "—"}</td>
                    <td>{row.metrics?.turnover != null ? pct(row.metrics.turnover, 0) : "—"}</td>
                    <td className="l qx-run-note-cell" onClick={e => e.stopPropagation()}>
                      {editing ? (
                        <TxInput
                          aria-label={t("Note for #{number}", { number: row.number })}
                          value={editingNote.text}
                          autoFocus
                          onChange={e => setEditingNote({ id: row.id, text: e.target.value })}
                          onBlur={() => {
                            const next = editingNote.text.trim();
                            setEditingNote(null);
                            if (next !== row.note) onNote(row, next);
                          }}
                          onKeyDown={e => {
                            if (e.key === "Enter") {
                              const next = editingNote.text.trim();
                              setEditingNote(null);
                              if (next !== row.note) onNote(row, next);
                            } else if (e.key === "Escape") {
                              setEditingNote(null);
                            }
                          }}
                        />
                      ) : (
                        <TxButton
                          size="sm"
                          variant="quiet"
                          className="qx-run-note-trigger"
                          onClick={() => setEditingNote({ id: row.id, text: row.note })}
                        >
                          {row.note || (isSweep && row.metrics?.cells ? t("{done}/{total} cells", { done: row.metrics.completed ?? 0, total: row.metrics.cells }) : t("Add note"))}
                        </TxButton>
                      )}
                    </td>
                    <td className="l">
                      {statusWord ? (
                        <span className={row.state === "failed" ? "fx-attn" : "fx-t3"} title={row.message ?? undefined}>{statusWord}</span>
                      ) : lh ? (
                        <span className={isAllocationLookaheadLeak(row.lookaheadBadge) ? "fx-attn" : "fx-t3"}>{lh}</span>
                      ) : null}
                    </td>
                    <td className="qx-run-actions" onClick={e => e.stopPropagation()}>
                      {!isActive(row) && (
                        <TxIconButton
                          size="sm"
                          icon="trash"
                          label={t("Delete #{number}", { number: row.number })}
                          onClick={() => onDelete(row)}
                        />
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}
