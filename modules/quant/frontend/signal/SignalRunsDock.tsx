/* Independent docked, collapsible, drag-resizable Runs bottom bar for Signal Research.
   Collapsed by default when <= 1 run, auto-expands at >= 2 runs.
   Plain-text status/mode/metrics hierarchy (normal completed state is silent). */
import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxCheckbox, TxIconButton, TxInput } from "@talyx/sdk";
import { nf, pc, pct, sgn, toneClass, when } from "../shared/format";
import {
  isLookaheadLeak,
  isSignalActive,
  isSignalUsable,
  lookaheadPlainText,
  signalModeLabel,
  type SignalRunRow,
} from "./api";

function runStatePlain(row: SignalRunRow): string {
  if (row.state === "completed") return "";
  if (row.state === "failed") return t("Failed");
  if (row.state === "cancelled") return t("Stopped");
  if (row.state === "interrupted") return t("Interrupted");
  return t("Running");
}

export function SignalRunsDock({
  runs,
  selectedId,
  compareId,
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
  runs: SignalRunRow[];
  selectedId: string | null;
  compareId: string | null;
  checkingLookaheadId: string | null;
  onSelect(runId: string): void;
  onCompare(runId: string | undefined): void;
  onStar(run: SignalRunRow): void;
  onNote(run: SignalRunRow, note: string): void;
  onApply(run: SignalRunRow): void;
  onDelete(run: SignalRunRow): void;
  onCheckLookahead(run: SignalRunRow): void;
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
        {selected && isSignalUsable(selected) && (
          <>
            {selected.mode === "code" && (
              <TxButton
                size="sm"
                variant="quiet"
                disabled={checkingLookaheadId === selected.id}
                onClick={() => onCheckLookahead(selected)}
              >
                {checkingLookaheadId === selected.id ? t("Checking lookahead…") : t("Check code lookahead")}
              </TxButton>
            )}
            <TxButton size="sm" variant="quiet" onClick={() => onApply(selected)}>
              {t("Apply run")}
            </TxButton>
          </>
        )}
        <TxIconButton size="sm" icon="arrow-left" label={t("Hide runs")} onClick={onClose} />
      </header>

      <div className="qx-runsdock-body fx-rtable">
        {runs.length === 0 ? (
          <p className="fx-empty">{t("No runs yet. Press Run signal to record the first run.")}</p>
        ) : (
          <table className="fx-g qx-runsdock-table" aria-label={t("Runs")}>
            <thead>
              <tr>
                <th className="l qx-col-tight">{t("Vs")}</th>
                <th className="l qx-col-tight">#</th>
                <th className="l qx-col-tight">{t("Mode")}</th>
                <th className="l">{t("Time")}</th>
                <th>{t("Rank IC")}</th>
                <th>ICIR</th>
                <th>{t("Long-short net")}</th>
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
                const canCompare = isSignalUsable(row) && !isSelected;
                const stateText = runStatePlain(row);
                const lh = lookaheadPlainText(row.lookaheadBadge);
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
                        onClick={e => { e.stopPropagation(); onStar(row); }}
                      >
                        {row.starred ? "★" : "☆"}
                      </TxButton>
                      <span>#{row.number}</span>
                    </td>
                    <td className="l qx-col-tight fx-t2">{row.mode ? signalModeLabel(row.mode) : "—"}</td>
                    <td className="l fx-t3">{row.createdAt ? when(row.createdAt) : "—"}</td>
                    <td className={toneClass(row.metrics?.rankIc)}>{row.metrics?.rankIc != null ? sgn(row.metrics.rankIc, 4) : "—"}</td>
                    <td>{row.metrics?.icir != null ? nf(row.metrics.icir, 2) : "—"}</td>
                    <td className={toneClass(row.metrics?.longShortNet)}>{row.metrics?.longShortNet != null ? pc(row.metrics.longShortNet, 2) : "—"}</td>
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
                          {row.note || row.formula || t("Add note")}
                        </TxButton>
                      )}
                    </td>
                    <td className="l">
                      {stateText ? (
                        <span className={row.state === "failed" ? "fx-attn" : "fx-t3"} title={row.message ?? undefined}>
                          {stateText}
                        </span>
                      ) : lh ? (
                        <span className={isLookaheadLeak(row.lookaheadBadge) ? "fx-attn" : "fx-t3"}>{lh}</span>
                      ) : null}
                    </td>
                    <td className="qx-run-actions" onClick={e => e.stopPropagation()}>
                      {!isSignalActive(row) && (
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
