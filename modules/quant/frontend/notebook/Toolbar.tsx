/** Notebook toolbar: Run all, Interrupt / Restart / Stop (single Py3.13 kernel), add cells, Extract to new object. */
import { t } from "../i18n";
import type { ReactNode } from "react";
import { TxButton, TxIcon } from "@talyx/sdk";
import "./notebook.css";

export interface ToolbarProps {
  status: ReactNode;
  canRun: boolean;
  busy: boolean;
  canRestart: boolean;
  canStop: boolean;
  selected: number;
  extracting?: boolean;
  onRunAll(): void;
  onInterrupt(): void;
  onRestart(): void;
  onStop(): void;
  onAdd(type: "code" | "markdown"): void;
  onStartExtract?(): void;
  onExtract(): void;
  onClear(): void;
}

export function Toolbar({
  status,
  canRun,
  busy,
  canRestart,
  canStop,
  selected,
  extracting = false,
  onRunAll,
  onInterrupt,
  onRestart,
  onStop,
  onAdd,
  onStartExtract,
  onExtract,
  onClear,
}: ToolbarProps) {
  return (
    <div className="qv-notebook-bar">
      <TxButton size="sm" disabled={!canRun} onClick={onRunAll}>
        <TxIcon name="play" />
        {t("Run all")}
      </TxButton>
      <span className="qv-notebook-sep" />
      <TxButton variant="quiet" size="sm" onClick={() => onAdd("code")}>
        <TxIcon name="plus" />
        {t("Code")}
      </TxButton>
      <TxButton variant="quiet" size="sm" onClick={() => onAdd("markdown")}>
        <TxIcon name="plus" />
        {t("Text")}
      </TxButton>
      <span className="qv-notebook-sep" />
      {selected > 0 || extracting ? (
        <>
          <span className="qv-notebook-selinfo">
            {selected === 0
              ? t("Select code cells")
              : selected === 1
                ? t("{selected} cell selected", { selected })
                : t("{selected} cells selected", { selected })}
          </span>
          <TxButton variant="primary" size="sm" onClick={onExtract}>
            {selected === 0 ? t("Extract all") : t("Extract to new object")}
          </TxButton>
          <TxButton variant="quiet" size="sm" onClick={onClear}>
            {selected === 0 ? t("Cancel") : t("Clear")}
          </TxButton>
        </>
      ) : (
        <TxButton variant="quiet" size="sm" onClick={onStartExtract ?? onExtract}>
          {t("Extract to new object")}
        </TxButton>
      )}
      <div className="qv-notebook-kernel-controls">
        {status}
        {busy && (
          <TxButton variant="quiet" size="sm" onClick={onInterrupt}>
            {t("Interrupt")}
          </TxButton>
        )}
        {canStop && (
          <TxButton variant="quiet" size="sm" onClick={onStop}>
            {t.c("action", "Stop")}
          </TxButton>
        )}
        {canRestart && (
          <TxButton variant="quiet" size="sm" onClick={onRestart}>
            {t("Restart")}
          </TxButton>
        )}
      </div>
    </div>
  );
}
