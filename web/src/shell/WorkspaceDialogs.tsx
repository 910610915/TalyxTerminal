import { t } from "./i18n";
import { useEffect, useState } from "react";
import { TxAlert, TxButton, TxDialog, TxField, TxInput, TxSection } from "@talyx/sdk";
import type { WorkspaceActivities } from "./workspaceActivityData";
import "./WorkspaceShell.css";

/** What closing (or exiting) stops, per workspace: each item as the module running it reported it. */
export function WorkspaceActivitySummary({ mode, workspaces, moduleName }: {
  mode: "close" | "exit"; workspaces: WorkspaceActivities[]; moduleName: (id: string) => string;
}) {
  return <div className="talyx-activity-summary">
    <p className="talyx-activity-intro">{mode === "close" ? t("Closing stops the work below.") : t("Exiting stops the work below.")}</p>
    {workspaces.filter(item => item.activities.length > 0).map(({ workspace, activities }) =>
      <TxSection key={workspace.workspaceId} className="talyx-activity-group" title={workspace.name ?? t("Untitled workspace")}>
        {activities.map(activity => <div key={activity.id} className="talyx-activity-row">
          <span className="talyx-activity-title">{activity.title}</span>
          <span className="talyx-activity-detail">{moduleName(activity.module)}</span>
        </div>)}
      </TxSection>)}
  </div>;
}

export function WorkspaceCloseDialog({
  mode, workspaces, busy, error, moduleName, onCancel, onConfirm, unsaved = false, unsavedWorkspaces = [], onSave, onSaveExit, deletions,
}: {
  mode: "close" | "exit";
  workspaces: WorkspaceActivities[];
  busy: boolean;
  error: string | null;
  moduleName: (id: string) => string;
  onCancel: () => void;
  onConfirm: () => void;
  unsaved?: boolean;
  unsavedWorkspaces?: WorkspaceActivities["workspace"][];
  deletions: string[];
  onSave?: (name?: string) => void;
  onSaveExit?: (names: Record<string, string>) => void;
}) {
  const target = mode === "close" ? workspaces[0]?.workspace : null;
  const needsName = Boolean(mode === "close" && unsaved && target && target.snapshotId === null);
  const initialName = target?.name && target.name !== t("Untitled") ? target.name : "";
  const [name, setName] = useState(initialName);
  useEffect(() => { setName(initialName); }, [target?.workspaceId, initialName]);

  const unnamedUnsaved = mode === "exit" ? unsavedWorkspaces.filter(ws => ws.snapshotId === null) : [];
  const unnamedKey = unnamedUnsaved.map(ws => `${ws.workspaceId}:${ws.name ?? ""}`).join("|");
  const [exitNames, setExitNames] = useState<Record<string, string>>({});
  useEffect(() => {
    if (mode !== "exit") return;
    setExitNames(Object.fromEntries(unnamedUnsaved.map(ws => [
      ws.workspaceId,
      ws.name && ws.name !== t("Untitled") ? ws.name : "",
    ])));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, unnamedKey]);

  const exitHasUnsaved = mode === "exit" && unsaved && unsavedWorkspaces.length > 0;
  const saveDisabled = busy || (needsName && !name.trim());
  const exitSaveDisabled = busy || unnamedUnsaved.some(ws => !(exitNames[ws.workspaceId] ?? "").trim());
  const trimmedExitNames = () => Object.fromEntries(
    unnamedUnsaved.map(ws => [ws.workspaceId, (exitNames[ws.workspaceId] ?? "").trim()]),
  );

  return <TxDialog open size="standard" title={mode === "close" ? t("Close workspace?") : t("Exit TALYX?")}
    onOpenChange={open => { if (!open && !busy) onCancel(); }}
    footer={<><TxButton data-autofocus={needsName || unnamedUnsaved.length > 0 ? undefined : ""} disabled={busy} onClick={onCancel}>{t("Cancel")}</TxButton>
      {((mode === "close" && unsaved) || exitHasUnsaved) && <TxButton disabled={busy} onClick={onConfirm}>{t("Don't save")}</TxButton>}
      <TxButton variant="primary"
        disabled={mode === "close" && unsaved ? saveDisabled : exitHasUnsaved ? exitSaveDisabled : busy}
        onClick={
          mode === "close" && unsaved
            ? () => onSave?.(needsName ? name.trim() : undefined)
            : exitHasUnsaved
              ? () => onSaveExit?.(trimmedExitNames())
              : onConfirm
        }>
        {mode === "close"
          ? unsaved ? t("Save and close") : t("Close workspace")
          : exitHasUnsaved ? t("Save and exit") : t("Exit")}
      </TxButton></>}>
    {error && <TxAlert title={mode === "close" ? t("Workspace could not close") : t("TALYX could not exit")}>{error}</TxAlert>}
    {mode === "close" && unsaved && <p className="talyx-activity-intro">{t("{name} has unsaved changes. Save before closing?", { name: target?.name ?? t("Untitled workspace") })}</p>}
    {needsName && <TxField label={t("Workspace name")}>
      <TxInput autoFocus value={name} disabled={busy} placeholder={t("Workspace name")} onChange={event => setName(event.target.value)}
        onKeyDown={event => { if (event.key === "Enter" && !saveDisabled) onSave?.(name.trim()); }} />
    </TxField>}
    {exitHasUnsaved && <>
      <p className="talyx-activity-intro">
        {unsavedWorkspaces.length === 1
          ? t("{name} has unsaved changes. Save before exiting?", { name: unsavedWorkspaces[0].name ?? t("Untitled workspace") })
          : t("{count} workspaces have unsaved changes. Save before exiting?", { count: unsavedWorkspaces.length })}
      </p>
      {unsavedWorkspaces.length > 1 && <ul>
        {unsavedWorkspaces.map(ws => <li key={ws.workspaceId}>{ws.name ?? t("Untitled workspace")}</li>)}
      </ul>}
      {unnamedUnsaved.map((ws, index) => <TxField key={ws.workspaceId}
        label={unnamedUnsaved.length === 1 ? t("Workspace name") : t("Name for {name}", { name: ws.name ?? t("Untitled workspace") })}>
        <TxInput autoFocus={index === 0} value={exitNames[ws.workspaceId] ?? ""} disabled={busy} placeholder={t("Workspace name")}
          onChange={event => setExitNames(current => ({ ...current, [ws.workspaceId]: event.target.value }))}
          onKeyDown={event => { if (event.key === "Enter" && !exitSaveDisabled) onSaveExit?.(trimmedExitNames()); }} />
      </TxField>)}
    </>}
    {workspaces.some(item => item.activities.length > 0) && <WorkspaceActivitySummary mode={mode} workspaces={workspaces} moduleName={moduleName} />}
    {deletions.length > 0 && <><p>{t("Closing without saving deletes these items.")}</p>
      <ul>{deletions.map((label, index) => <li key={index}>{label}</li>)}</ul></>}
  </TxDialog>;
}
