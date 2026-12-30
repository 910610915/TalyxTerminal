/* Notebook header bar, status/conflict/error banners, and kernel restart/stop confirmation dialog. */
import { t } from "../i18n";
import type { ReactNode } from "react";
import { formatShortcut, TxButton, TxDialog, TxIcon, TxIconButton, TxMenu, type TxMenuItem } from "@talyx/sdk";
import type { Doc } from "../notebook";

export function NotebookHeader({
  title,
  doc,
  saving,
  menu,
  onSave,
  onClearAll,
  onOpenCommonCode,
  onOpenInDeveloper,
}: {
  title: ReactNode;
  doc: Doc;
  saving: "idle" | "saving" | "conflict" | "failed";
  menu: TxMenuItem[];
  onSave(): void;
  onClearAll(): void;
  onOpenCommonCode(): void;
  onOpenInDeveloper(): void;
}) {
  return (
    <div className="tx-panelhead qx-bar qv-notebook-toolbar">
      {title}
      <span className="qx-muted">{t("Notebook")}</span>
      <span className="tx-spacer" />
      {saving === "conflict" && <span className="qx-nb-saved qx-muted">{t("Not saved")}</span>}
      <TxMenu
        label={t("Notebook actions")}
        align="end"
        items={[
          ...(doc.dirty && saving !== "conflict"
            ? [{ id: "save", label: t("Save"), icon: "check" as const, shortcut: formatShortcut("Ctrl+S"), disabled: saving === "saving", onSelect: onSave }]
            : []),
          { id: "clear", label: t("Clear all outputs"), icon: "close", onSelect: onClearAll },
          {
            id: "common",
            label: t("Open common code"),
            icon: "folder",
            detail: t("Modules every workspace's code can import"),
            separated: true,
            onSelect: onOpenCommonCode,
          },
          { id: "developer", label: t("Open file in Developer"), icon: "external", onSelect: onOpenInDeveloper },
          ...menu,
        ]}
        trigger={<TxIconButton label={t("Notebook actions")} icon="more" />}
      />
    </div>
  );
}

export function NotebookNotices({
  doc,
  packagesChanged,
  canRun,
  busy,
  saving,
  error,
  onRestart,
  onReload,
  onExportDraft,
  onDismissError,
}: {
  doc: Doc;
  packagesChanged: boolean;
  canRun: boolean;
  busy: boolean;
  saving: "idle" | "saving" | "conflict" | "failed";
  error: string | null;
  onRestart(): void;
  onReload(): void;
  onExportDraft(): void;
  onDismissError(): void;
}) {
  return (
    <>
      {doc.kernel.state === "dead" && doc.kernel.message !== null && (
        <div className="qx-page-error" role="alert">
          <span>{doc.kernel.message}</span>
          <TxButton size="sm" onClick={onRestart}>
            {t("Restart kernel")}
          </TxButton>
        </div>
      )}

      {packagesChanged && canRun && (
        <div className="qx-nb-strip">
          <TxIcon name="box" />
          <span>{t("Packages changed. Restart the kernel to use them.")}</span>
          <TxButton size="sm" disabled={busy} onClick={onRestart}>
            {t("Restart")}
          </TxButton>
        </div>
      )}

      {saving === "conflict" && (
        <div className="qx-nb-strip" data-tone="warn" role="alert">
          <span>{t("This notebook changed outside this panel since it was opened.")}</span>
          <TxButton size="sm" onClick={onReload}>
            {t("Load the other version")}
          </TxButton>
          <TxButton size="sm" variant="quiet" onClick={onExportDraft}>
            {t("Export this draft")}
          </TxButton>
        </div>
      )}

      {error !== null && (
        <div className="qx-page-error" role="alert">
          <span>{error}</span>
          <TxButton size="sm" variant="quiet" onClick={onDismissError}>
            {t("Dismiss")}
          </TxButton>
        </div>
      )}
    </>
  );
}

export function KernelConfirmDialog({
  op,
  onClose,
  onConfirm,
}: {
  op: "restart" | "stop" | null;
  onClose(): void;
  onConfirm(op: "restart" | "stop"): void;
}) {
  if (!op) return null;
  return (
    <TxDialog
      open
      title={op === "restart" ? t("Restart the kernel?") : t("Stop the kernel?")}
      onOpenChange={open => { if (!open) onClose(); }}
      footer={
        <>
          <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" onClick={() => onConfirm(op)}>
            {op === "restart" ? t("Restart") : t("Stop")}
          </TxButton>
        </>
      }
    >
      <p>{t("Running cells will stop and all kernel variables will be lost.")}</p>
    </TxDialog>
  );
}
