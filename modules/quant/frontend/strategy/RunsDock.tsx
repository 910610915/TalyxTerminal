/* Independent docked resizable Runs bottom bar for Strategy Backtest.
   Lists single / sweep / walk-forward runs with plain-text kind & metrics, star/note,
   compare checkbox, Apply Run (settings/source restore), Delete, and on-demand Check code lookahead. */
import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxCheckbox, TxIconButton, TxInput } from "@talyx/sdk";
import { nf, pc, toneClass, when } from "../shared/format";
import { isActive, usable, type StrategyRunRow } from "./api";
import { lookaheadText } from "./Work";

const KIND_TEXT: Record<StrategyRunRow["kind"], string> = {
  single: t("Single run"),
  sweep: t("Sweep"),
  walk_forward: t("Walk-forward"),
  notebook_backtest: t("Notebook"),
};

function runStatePlain(row: StrategyRunRow): string {
  if (row.state === "completed") return "";
  if (row.state === "failed") return row.failure?.line ? t("Failed at line {line}", { line: row.failure.line }) : t("Failed");
  if (row.state === "cancelled") return t("Stopped");
  if (row.state === "interrupted") return t("Interrupted");
  return t("Running");
}

export function runNoteSummary(row: StrategyRunRow): string {
  if (row.kind === "sweep" && row.sweepSummary) {
    const total = row.sweepSummary.totalCombos ?? row.sweepSummary.total ?? 0;
    const failed = row.sweepSummary.failedCount ?? row.sweepSummary.failed ?? 0;
    const metricKey = row.sweepSummary.metric;
    const statValue = metricKey && row.stats
      ? (row.stats as unknown as Record<string, unknown>)[metricKey]
      : undefined;
    const bestValue = typeof row.sweepSummary.best?.value === "number"
      ? row.sweepSummary.best.value
      : typeof statValue === "number"
        ? statValue
        : row.stats?.sharpe ?? row.stats?.totalReturn ?? null;
    const formattedBest = typeof bestValue === "number"
      ? (metricKey === "totalReturn" || metricKey === "cagr" || metricKey === "maxDrawdown"
        ? pc(bestValue, 1)
        : nf(bestValue, 2))
      : null;
    const base = formattedBest !== null
      ? t("{count} combinations · best {value}", { count: total, value: formattedBest })
      : t("{count} combinations", { count: total });
    return failed > 0 ? t("{summary} ({failed} failed)", { summary: base, failed }) : base;
  }
  if (row.kind === "walk_forward") {
    const windows = row.sweepSummary?.windows ?? row.windows;
    if (windows) return t("{count} windows", { count: windows });
  }
  return "";
}

export function RunsDock({
  runs,
  selectedId,
  compareId,
  checkingLookaheadId,
  activeCell,
  onSelect,
  onCompare,
  onStar,
  onNote,
  onApply,
  onDelete,
  onCheckLookahead,
  onClose,
}: {
  runs: StrategyRunRow[];
  selectedId: string | null;
  compareId: string | null;
  checkingLookaheadId: string | null;
  activeCell: number | null;
  onSelect(runId: string): void;
  onCompare(runId: string | undefined): void;
  onStar(run: StrategyRunRow): void;
  onNote(run: StrategyRunRow, note: string): void;
  onApply(run: StrategyRunRow): void;
  onDelete(run: StrategyRunRow): void;
  onCheckLookahead(run: StrategyRunRow): void;
  onClose(): void;
}) {
  const [editingNote, setEditingNote] = useState<{id: string; text: string} | null>(null);
  const selected = runs.find(r => r.id === selectedId) ?? null;

  return <section className="qx-runsdock" aria-label={t("Runs")}>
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
      {selected && (usable(selected) || activeCell !== null) && (
        <>
          <TxButton
            size="sm"
            variant="quiet"
            disabled={checkingLookaheadId === selected.id}
            onClick={() => onCheckLookahead(selected)}
          >
            {checkingLookaheadId === selected.id ? t("Checking lookahead…") : t("Check code lookahead")}
          </TxButton>
          <TxButton size="sm" variant="quiet" onClick={() => onApply(selected)}>
            {t("Apply run")}
          </TxButton>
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
              <th>{t.c("performance", "Return")}</th>
              <th>CAGR</th>
              <th>{t("Sharpe")}</th>
              <th>{t("Max DD")}</th>
              <th>{t("Trades")}</th>
              <th className="l">{t("Note")}</th>
              <th className="l">{t("Status")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {runs.map(row => {
              const isSelected = row.id === selectedId;
              const isCompared = row.id === compareId;
              const canCompare = usable(row) && !isSelected;
              const lh = lookaheadText(row.lookaheadBadge);
              const stateText = runStatePlain(row);
              const detailText = runNoteSummary(row);
              const editing = editingNote?.id === row.id;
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
                      onClick={e => {e.stopPropagation(); onStar(row);}}
                    >
                      {row.starred ? "★" : "☆"}
                    </TxButton>
                    <span>#{row.number}</span>
                  </td>
                  <td className="l qx-col-tight fx-t2">{KIND_TEXT[row.kind]}</td>
                  <td className="l fx-t3">{row.createdAt ? when(row.createdAt) : "—"}</td>
                  <td className={toneClass(row.stats?.totalReturn)}>{row.stats?.totalReturn != null ? pc(row.stats.totalReturn, 1) : "—"}</td>
                  <td className={toneClass(row.stats?.cagr)}>{row.stats?.cagr != null ? pc(row.stats.cagr, 1) : "—"}</td>
                  <td>{row.stats?.sharpe != null ? nf(row.stats.sharpe, 2) : "—"}</td>
                  <td>{row.stats?.maxDrawdown != null ? pc(row.stats.maxDrawdown, 1) : "—"}</td>
                  <td>{row.stats ? String(row.stats.trades) : "—"}</td>
                  <td className="l qx-run-note-cell" onClick={e => e.stopPropagation()}>
                    {editing ? (
                      <TxInput
                        aria-label={t("Note for #{number}", { number: row.number })}
                        value={editingNote.text}
                        autoFocus
                        onChange={e => setEditingNote({id: row.id, text: e.target.value})}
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
                        onClick={() => setEditingNote({id: row.id, text: row.note})}
                      >
                        {row.note || detailText || t("Add note")}
                      </TxButton>
                    )}
                  </td>
                  <td className="l">
                    {stateText ? (
                      <span className={row.state === "failed" ? "qx-warn" : "fx-t3"} title={row.failure?.error ?? row.message ?? undefined}>
                        {stateText}
                      </span>
                    ) : lh ? (
                      <span className={row.lookaheadBadge?.status === "mismatch" ? "qx-warn" : "fx-t3"}>{lh}</span>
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
  </section>;
}
