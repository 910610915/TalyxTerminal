/* Shared docked, collapsible, drag-resizable Runs bottom bar for Strategy, Signal, and Allocation.
   - All 3 pages default to collapsed (open = false); user expands via the Runs header toggle.
   - Unified semantic attention color (`fx-attn`) for failed runs and lookahead leak/mismatch warnings. */
import { useState, type ReactNode } from "react";
import { TxButton, TxCheckbox, TxIconButton, TxInput } from "@talyx/sdk";
import { t } from "../i18n";
import { when } from "./format";
import { formatLookaheadBadge, isLookaheadLeak } from "./runApi";
import "./runsDock.css";

export interface RunsDockRow {
  id: string;
  number: number;
  state: string;
  createdAt: number;
  starred: boolean;
  note: string;
  lookaheadBadge?: { status?: string } | null;
  message?: string | null;
  failure?: { error?: string | null; line?: number | null } | null;
}

export interface RunsDockColumn<R extends RunsDockRow> {
  key: string;
  header: string;
  align?: "left" | "right";
  tight?: boolean;
  cellClassName?(row: R): string | undefined;
  render(row: R): ReactNode;
}

export interface RunStatusInfo {
  text: string;
  attention: boolean;
  title?: string;
}

export function isLookaheadAttention(badge: { status?: string } | null | undefined): boolean {
  return isLookaheadLeak(badge);
}

export function lookaheadStatusText(badge: { status?: string } | null | undefined): string {
  return formatLookaheadBadge(badge);
}

export function runStateText(
  row: Pick<RunsDockRow, "state"> & { failure?: { line?: number | null } | null },
): string {
  if (row.state === "completed") return "";
  if (row.state === "failed") {
    return row.failure?.line
      ? t("Failed at line {line}", { line: row.failure.line })
      : t("Failed");
  }
  if (row.state === "cancelled") return t("Stopped");
  if (row.state === "interrupted") return t("Interrupted");
  return t("Running");
}

export function defaultRunStatusInfo(row: RunsDockRow): RunStatusInfo | null {
  const stateText = runStateText(row);
  if (stateText) {
    return {
      text: stateText,
      attention: row.state === "failed",
      title: row.failure?.error ?? row.message ?? undefined,
    };
  }
  const lh = lookaheadStatusText(row.lookaheadBadge);
  if (lh) {
    return {
      text: lh,
      attention: isLookaheadAttention(row.lookaheadBadge),
    };
  }
  return null;
}

export interface RunsDockProps<R extends RunsDockRow> {
  runs: R[];
  selectedId: string | null;
  compareId: string | null;
  checkingLookaheadId: string | null;
  kindHeader?: string;
  kindText(row: R): string;
  columns: RunsDockColumn<R>[];
  emptyText: string;
  isActive(row: R): boolean;
  canCompare(row: R, isSelected: boolean): boolean;
  canApply(row: R): boolean;
  canCheckLookahead(row: R): boolean;
  notePlaceholder?(row: R): string;
  statusInfo?(row: R): RunStatusInfo | null;
  onSelect(runId: string): void;
  onCompare(runId: string | undefined): void;
  onStar(run: R): void;
  onNote(run: R, note: string): void;
  onApply(run: R): void;
  onDelete(run: R): void;
  onCheckLookahead(run: R): void;
  onClose(): void;
}

export function RunsDock<R extends RunsDockRow>({
  runs,
  selectedId,
  compareId,
  checkingLookaheadId,
  kindHeader,
  kindText,
  columns,
  emptyText,
  isActive,
  canCompare,
  canApply,
  canCheckLookahead,
  notePlaceholder,
  statusInfo,
  onSelect,
  onCompare,
  onStar,
  onNote,
  onApply,
  onDelete,
  onCheckLookahead,
  onClose,
}: RunsDockProps<R>) {
  const [editingNote, setEditingNote] = useState<{ id: string; text: string } | null>(null);
  const selected = runs.find(r => r.id === selectedId) ?? null;
  const showCheckLookahead = selected !== null && canCheckLookahead(selected);
  const showApply = selected !== null && canApply(selected);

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
        {selected && showCheckLookahead && (
          <TxButton
            size="sm"
            variant="quiet"
            disabled={checkingLookaheadId === selected.id}
            onClick={() => onCheckLookahead(selected)}
          >
            {checkingLookaheadId === selected.id ? t("Checking lookahead…") : t("Check code lookahead")}
          </TxButton>
        )}
        {selected && showApply && (
          <TxButton size="sm" variant="quiet" onClick={() => onApply(selected)}>
            {t("Apply run")}
          </TxButton>
        )}
        <TxIconButton size="sm" icon="arrow-left" label={t("Hide runs")} onClick={onClose} />
      </header>

      <div className="qx-runsdock-body fx-rtable">
        {runs.length === 0 ? (
          <p className="fx-empty">{emptyText}</p>
        ) : (
          <table className="fx-g qx-runsdock-table" aria-label={t("Runs")}>
            <thead>
              <tr>
                <th className="l qx-col-tight">{t("Vs")}</th>
                <th className="l qx-col-tight">#</th>
                <th className="l qx-col-tight">{kindHeader ?? t("Kind")}</th>
                <th className="l">{t("Time")}</th>
                {columns.map(col => (
                  <th
                    key={col.key}
                    className={[col.align === "left" ? "l" : "", col.tight ? "qx-col-tight" : ""].filter(Boolean).join(" ") || undefined}
                  >
                    {col.header}
                  </th>
                ))}
                <th className="l">{t("Note")}</th>
                <th className="l">{t("Status")}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {runs.map(row => {
                const isSelected = row.id === selectedId;
                const isCompared = row.id === compareId;
                const comparable = canCompare(row, isSelected);
                const status = statusInfo ? statusInfo(row) : defaultRunStatusInfo(row);
                const fallbackNote = notePlaceholder?.(row) || "";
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
                        disabled={!comparable}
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
                    <td className="l qx-col-tight fx-t2">{kindText(row)}</td>
                    <td className="l fx-t3">{row.createdAt ? when(row.createdAt) : "—"}</td>
                    {columns.map(col => {
                      const cls = [
                        col.align === "left" ? "l" : "",
                        col.tight ? "qx-col-tight" : "",
                        col.cellClassName?.(row) ?? "",
                      ].filter(Boolean).join(" ") || undefined;
                      return <td key={col.key} className={cls}>{col.render(row)}</td>;
                    })}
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
                          {row.note || fallbackNote || t("Add note")}
                        </TxButton>
                      )}
                    </td>
                    <td className="l">
                      {status ? (
                        <span className={status.attention ? "fx-attn" : "fx-t3"} title={status.title}>
                          {status.text}
                        </span>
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
