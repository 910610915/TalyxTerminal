import { t } from "./i18n";
import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from "react";
import { platformRuntime } from "../kernel/runtime";
import { WorkspaceCloseDialog } from "./WorkspaceDialogs";
import type { WorkspaceActivities } from "./workspaceActivityData";
import type {} from "../../../host/desktop/preload";

/* Closing a workspace (0083) or exiting the desktop app: when something would stop or any workspace has unsaved
   changes, a dialog lists what would be affected before it proceeds; confirmed, it saves/flushes and stops cleanly. */

type Confirmation = { workspaces: WorkspaceActivities[] } & (
  | { mode: "close"; unsaved: boolean; deletions: string[] }
  | { mode: "exit"; desktopRequestId: string; unsavedIds: string[] }
);
export interface WorkspaceCloseHandle { close(id: string): Promise<void> }

const moduleName = (id: string) => platformRuntime().kernel.definitions.get(id)?.name ?? id;

export type WorkspaceCloseAction = (
  id: string,
  action: "status" | "save" | "save-derived" | "flush",
  name?: string,
  options?: { claimIfUnowned?: boolean },
) => Promise<boolean>;

export async function checkExitUnsaved(
  workspaces: readonly WorkspaceActivities[],
  onWorkspaceAction: WorkspaceCloseAction,
): Promise<string[]> {
  const checks = await Promise.all(
    workspaces.map(async ({ workspace }) => {
      const dirty = await onWorkspaceAction(workspace.workspaceId, "status", undefined, { claimIfUnowned: false }).catch(() => false);
      return dirty ? workspace.workspaceId : null;
    }),
  );
  return checks.filter((id: string | null): id is string => id !== null);
}

export async function finalizeDesktopExit(
  workspaces: readonly WorkspaceActivities[],
  unsavedIds: readonly string[],
  requestId: string,
  options: {
    save: boolean;
    names?: Record<string, string>;
    onWorkspaceAction: WorkspaceCloseAction;
    confirmExit: (requestId: string) => Promise<void>;
  },
): Promise<void> {
  if (options.save) {
    for (const id of unsavedIds) {
      await options.onWorkspaceAction(id, "save", options.names?.[id], { claimIfUnowned: true });
    }
  }
  // Flush any debounced live state in open frames before tearing down the desktop process.
  await Promise.all(
    workspaces.map(({ workspace }) =>
      options.onWorkspaceAction(workspace.workspaceId, "flush", undefined, { claimIfUnowned: false }).catch(() => false),
    ),
  );
  await options.confirmExit(requestId);
}

export const WorkspaceCloseFlow = forwardRef<WorkspaceCloseHandle, {
  /** Takes the workspace's frame down: it must not go on calling for a workspace that is closing. */
  onClosing: (id: string) => Promise<void>;
  onClosed: () => Promise<void>;
  onError: (error: unknown) => void;
  onWorkspaceAction: WorkspaceCloseAction;
}>(function WorkspaceCloseFlow({ onClosing, onClosed, onError, onWorkspaceAction }, ref) {
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const activeExitId = useRef<string | null>(null);
  const pendingResolve = useRef<{ request: Confirmation; resolve: () => void } | null>(null);

  const settlePending = useCallback((request?: Confirmation) => {
    const entry = pendingResolve.current;
    if (!entry) return;
    if (request && entry.request !== request) return;
    pendingResolve.current = null;
    entry.resolve();
  }, []);

  useEffect(() => () => settlePending(), [settlePending]);

  const confirm = useCallback(async (request: Confirmation, save = false, names?: string | Record<string, string>) => {
    setBusy(true);
    setError(null);
    try {
      if (request.mode === "close") {
        const workspaceId = request.workspaces[0].workspace.workspaceId;
        if (save) {
          await onWorkspaceAction(workspaceId, "save", typeof names === "string" ? names : undefined);
        } else if (!request.unsaved && request.workspaces[0].workspace.snapshotId !== null) {
          await onWorkspaceAction(workspaceId, "save-derived").catch(() => false);
        }
        await onClosing(workspaceId);
        await platformRuntime().platform["workspace.close"]({ workspaceId });
        await onClosed();
      } else {
        await finalizeDesktopExit(request.workspaces, request.unsavedIds, request.desktopRequestId, {
          save,
          names: typeof names === "object" && names ? names : undefined,
          onWorkspaceAction,
          confirmExit: id => window.talyxDesktop!.confirmExit(id),
        });
        activeExitId.current = null;
      }
      setConfirmation(current => current === request ? null : current);
      settlePending(request);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
      throw reason;
    } finally { setBusy(false); }
  }, [onClosing, onClosed, onWorkspaceAction, settlePending]);

  const present = useCallback(async (request: Confirmation) => {
    const hasUnsaved = request.mode === "close"
      ? (request.unsaved || request.deletions.length > 0)
      : request.unsavedIds.length > 0;
    const hasActivities = request.workspaces.some(item => item.activities.length > 0);
    if (!hasUnsaved && !hasActivities) {
      await confirm(request);
      return;
    }
    settlePending();
    await new Promise<void>(resolve => {
      pendingResolve.current = { request, resolve };
      setConfirmation(request);
      setError(null);
    });
  }, [confirm, settlePending]);

  useImperativeHandle(ref, () => ({ close: async id => {
    const platform = platformRuntime().platform;
    const workspace = (await platform["workspace.list_open"]({})).find(record => record.workspaceId === id);
    if (!workspace) throw new Error(t("This workspace is closed already."));
    const { activities } = await platform["activity.list"]({ workspaceId: id });
    const unsaved = await onWorkspaceAction(id, "status");
    const deletions = workspace.snapshotId === null ? await platform["workspace.delete_preview"]({ workspaceId: id }) : [];
    await present({ mode: "close", workspaces: [{ workspace, activities }], unsaved: unsaved || deletions.length > 0, deletions });
  } }), [present, onWorkspaceAction]);

  useEffect(() => {
    let release: (() => void) | undefined;
    const ready = () => {
      release?.();
      release = window.talyxDesktop?.onExitRequested(request => {
        if (activeExitId.current === request.requestId) return;
        activeExitId.current = request.requestId;
        void (async () => {
          const unsavedIds = await checkExitUnsaved(request.preview.workspaces, onWorkspaceAction);
          await present({
            mode: "exit",
            workspaces: request.preview.workspaces,
            desktopRequestId: request.requestId,
            unsavedIds,
          });
        })().catch(reason => {
          activeExitId.current = null;
          onError(reason);
        });
      });
    };
    window.addEventListener("talyx-desktop-ready", ready);
    ready();
    return () => { window.removeEventListener("talyx-desktop-ready", ready); release?.(); };
  }, [present, onError, onWorkspaceAction]);

  const cancel = async (request: Confirmation) => {
    if (request.mode === "exit") {
      await window.talyxDesktop!.cancelExit(request.desktopRequestId);
      activeExitId.current = null;
    }
    setConfirmation(current => current === request ? null : current);
    settlePending(request);
  };

  const unsavedWorkspaces = confirmation?.mode === "exit"
    ? confirmation.workspaces
      .filter(item => confirmation.unsavedIds.includes(item.workspace.workspaceId))
      .map(item => item.workspace)
    : [];

  return confirmation && <WorkspaceCloseDialog
    mode={confirmation.mode}
    workspaces={confirmation.workspaces}
    busy={busy}
    error={error}
    unsaved={confirmation.mode === "close" ? confirmation.unsaved : unsavedWorkspaces.length > 0}
    unsavedWorkspaces={unsavedWorkspaces}
    moduleName={moduleName}
    deletions={confirmation.mode === "close" ? confirmation.deletions : []}
    onSave={name => { void confirm(confirmation, true, name).catch(() => undefined); }}
    onSaveExit={names => { void confirm(confirmation, true, names).catch(() => undefined); }}
    onConfirm={() => { void confirm(confirmation).catch(() => undefined); }}
    onCancel={() => { void cancel(confirmation).catch(reason => setError(String(reason))); }}
  />;
});
