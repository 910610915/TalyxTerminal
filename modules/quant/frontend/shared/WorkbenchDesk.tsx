/* Shared 3-pane Quant workbench desk layout shell used by Strategy, Signal, and Allocation pages.
   Unifies Ctrl+Enter run shortcut, DraftFields/DraftError, restored notice bar,
   left Setup pane + vertical splitter, Center (optional top bar + canvas + collapsible RunsDock),
   optional right CodeArea pane, and modal dialogs. */
import type { ReactNode } from "react";
import { TxButton } from "@talyx/sdk";
import { t } from "../i18n";
import { DraftFields, type Draft } from "./draft";
import { DraftError } from "./DraftError";
import type { usePanes } from "./panes";

export interface WorkbenchDeskProps {
  className?: string;
  draft: Draft;
  pageView: "work" | "results";
  canCtrlEnter?: boolean;
  onCtrlEnter?(): void;
  head: ReactNode;
  banner?: ReactNode;
  restored?: string | null;
  onDismissRestored?(): void;
  error: string | null;
  onClearError(): void;
  fail(reason: unknown): void;
  panes: ReturnType<typeof usePanes>;
  setupLabel: string;
  setup: ReactNode;
  topSlot?: ReactNode;
  canvas: ReactNode;
  runsOpen: boolean;
  runsDock: ReactNode;
  onResetRunsHeight?(): void;
  showCodePane: boolean;
  codePane?: ReactNode;
  dialogs?: ReactNode;
}

export function WorkbenchDesk({
  className,
  draft,
  pageView,
  canCtrlEnter = true,
  onCtrlEnter,
  head,
  banner,
  restored,
  onDismissRestored,
  error,
  onClearError,
  fail,
  panes,
  setupLabel,
  setup,
  topSlot,
  canvas,
  runsOpen,
  runsDock,
  onResetRunsHeight,
  showCodePane,
  codePane,
  dialogs,
}: WorkbenchDeskProps) {
  return (
    <div
      className={className ? `qx-page fx-page ${className}` : "qx-page fx-page"}
      onKeyDownCapture={event => {
        if (
          onCtrlEnter
          && canCtrlEnter
          && pageView === "work"
          && event.currentTarget.contains(event.target as Node)
          && event.key === "Enter"
          && (event.ctrlKey || event.metaKey)
        ) {
          event.preventDefault();
          if (event.target instanceof HTMLInputElement) event.target.blur();
          event.stopPropagation();
          onCtrlEnter();
        }
      }}
    >
      <DraftFields draft={draft} reveal={() => panes.showSetup(true)}>
        {head}
        {banner}
        {restored && (
          <div className="qx-note2 qx-restored-bar" role="status">
            <span>{restored}</span>
            <span className="tx-spacer" />
            <TxButton size="sm" variant="quiet" onClick={onDismissRestored}>{t("Dismiss")}</TxButton>
          </div>
        )}
        {error && <DraftError draft={draft} message={error} reset={onClearError} fail={fail} />}

        <div className="qx-desk" ref={panes.deskRef} data-overlay={panes.overlay ? "" : undefined}>
          <aside
            hidden={!panes.setupOpen}
            className="qx-setup-pane"
            aria-label={setupLabel}
            style={panes.overlay ? undefined : { width: panes.dragging?.setup ?? panes.setupWidth }}
          >
            {setup}
          </aside>
          {panes.setupOpen && (
            <div className="fx-vsplit" role="separator" aria-label={t("Resize setup")} onPointerDown={panes.dragSetup} />
          )}

          <div className="qx-center" ref={panes.centerRef}>
            {topSlot}
            <div className="qx-canvas">{canvas}</div>

            {runsOpen && (
              <>
                <div
                  className="fx-hgut"
                  role="separator"
                  aria-label={t("Resize runs")}
                  onPointerDown={panes.dragRuns}
                  onDoubleClick={onResetRunsHeight}
                />
                <div className="qx-runs-dock-wrap" style={{ flex: `0 0 ${panes.dragging?.runs ?? panes.runsHeight}px` }}>
                  {runsDock}
                </div>
              </>
            )}
          </div>

          {showCodePane && codePane && (
            <>
              {panes.codeOpen && (
                <div className="fx-vsplit" role="separator" aria-label={t("Resize code")} onPointerDown={panes.dragCode} />
              )}
              <section
                hidden={!panes.codeOpen}
                className="fx-code qx-code-pane"
                aria-label={t("Code")}
                style={{ flexBasis: `${Math.round((panes.dragging?.code ?? panes.codeRatio) * 100)}%` }}
              >
                {codePane}
              </section>
            </>
          )}
        </div>

        {dialogs}
      </DraftFields>
    </div>
  );
}
