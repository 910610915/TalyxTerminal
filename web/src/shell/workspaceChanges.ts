import { t } from "./i18n";
import type { SerializedDockview } from "dockview-react";

/** One panel in an open workspace. Its state is the module's own JSON, opaque here. */
export interface ShellPanel {
  id: string;
  /** `module:<id>` of the module that draws it. */
  kind: string;
  title: string;
  state?: unknown;
  /** Existing panel whose tab strip receives this panel on first insertion. */
  tabBeside?: string;
}

/** An open workspace as its frame holds it. */
export interface WorkspaceState {
  workspaceId: string;
  /** The saved record it was opened from or last saved to. */
  snapshotId: string | null;
  snapshotRevision: string | null;
  lastSavedAt?: string | null;
  name: string;
  panels: ShellPanel[];
  activePanelId: string | null;
  dockLayout: SerializedDockview | null;
  /** Counts the user's changes. Derived ones (where the user is looking) are kept for Save but not counted. */
  changes: number;
  /** `changes` as of the last save. */
  savedChanges: number;
  /** Counts derived changes (browsing position) since the last save. */
  derivedChanges?: number;
  /** `derivedChanges` as of the last save. */
  savedDerivedChanges?: number;
}

export const unsaved = (workspace: WorkspaceState): boolean => workspace.changes !== workspace.savedChanges;

export const hasDerivedChanges = (workspace: WorkspaceState): boolean =>
  (workspace.derivedChanges ?? 0) !== (workspace.savedDerivedChanges ?? 0);

export function change(workspace: WorkspaceState, patch: Partial<WorkspaceState>, how?: { derived: boolean }): WorkspaceState {
  if (how?.derived) {
    return { ...workspace, ...patch, derivedChanges: (workspace.derivedChanges ?? 0) + 1 };
  }
  return { ...workspace, ...patch, changes: workspace.changes + 1 };
}

/** After a save that captured the workspace at `captured` changes: later changes stay unsaved. */
export function savedAt(
  workspace: WorkspaceState,
  captured: number,
  receipt: { snapshotId: string; revision: string; savedAt?: string; name?: string },
  capturedDerived?: number,
): WorkspaceState {
  return {
    ...workspace,
    snapshotId: receipt.snapshotId,
    snapshotRevision: receipt.revision,
    ...(receipt.name !== undefined && workspace.changes === captured ? { name: receipt.name } : {}),
    ...(receipt.savedAt !== undefined ? { lastSavedAt: receipt.savedAt } : {}),
    savedChanges: captured,
    savedDerivedChanges: capturedDerived ?? (workspace.derivedChanges ?? 0),
  };
}

type Receipt = { snapshotId: string; revision: string; savedAt?: string; name?: string };
type RestoredSnapshot = { snapshotId: string | null; revision: string | null; savedAt?: string | null; name?: string | null };
type Commit = (update: (latest: WorkspaceState) => WorkspaceState) => void;

/** Key identifying a rolled-back save receipt so late async `saved` events for it are ignored. */
export function rolledBackKey(snapshotId: string, revision: string): string {
  return `${snapshotId}:${revision}`;
}

/** Save: the platform writes the saved state, then each module persists what the save captured. When `rollback` is
    provided and any module save fails, the platform restores the prior snapshot (or removes an unfinished first-save
    snapshot) so disk layout and module state stay aligned while the workspace remains unsaved for retry. */
export async function saveWorkspace<R extends Receipt>(
  commit: Commit,
  captured: number,
  write: () => Promise<R>,
  modulesSaved: (receipt: R) => Promise<void>,
  rollback?: (receipt: R) => Promise<RestoredSnapshot>,
  rolledBack?: Set<string>,
  capturedDerived?: number,
): Promise<R> {
  const receipt = await write();
  rolledBack?.delete(rolledBackKey(receipt.snapshotId, receipt.revision));
  commit(latest => ({ ...latest, snapshotId: receipt.snapshotId, snapshotRevision: receipt.revision }));
  try {
    await modulesSaved(receipt);
  } catch (error) {
    if (rollback) {
      const restored = await rollback(receipt).catch(() => null);
      if (restored !== null) {
        rolledBack?.add(rolledBackKey(receipt.snapshotId, receipt.revision));
        commit(latest => ({
          ...latest,
          snapshotId: restored.snapshotId,
          snapshotRevision: restored.revision,
          lastSavedAt: restored.savedAt ?? null,
          ...(restored.name != null ? { name: restored.name } : {}),
        }));
      }
    }
    throw error;
  }
  commit(latest => savedAt(latest, captured, receipt, capturedDerived));
  return receipt;
}

/** A saved state written, renamed, or rolled back from any window. */
export type SavedChange = {
  kind: "saved";
  snapshotId: string | null;
  name?: string | null;
  revision: string | null;
  savedAt?: string | null;
};

export function followSaved(
  workspace: WorkspaceState,
  saved: SavedChange,
  rolledBack?: ReadonlySet<string>,
): WorkspaceState {
  if (saved.snapshotId !== null && saved.revision !== null && rolledBack?.has(rolledBackKey(saved.snapshotId, saved.revision))) {
    return workspace;
  }
  if (workspace.snapshotId === saved.snapshotId && workspace.snapshotRevision === saved.revision) return workspace;
  return {
    ...workspace,
    snapshotId: saved.snapshotId,
    snapshotRevision: saved.revision,
    ...(saved.name != null ? { name: saved.name } : {}),
    ...(saved.savedAt !== undefined ? { lastSavedAt: saved.savedAt } : {}),
  };
}

/** A panel that never mounted leaves; when nothing else changed meanwhile, so does the change that added it. */
export function undoFailedOpen(current: WorkspaceState, before: WorkspaceState, panelId: string): WorkspaceState {
  const panels = current.panels.filter(panel => panel.id !== panelId);
  const onlyThis = current.changes === before.changes + 1;
  return {
    ...current, panels,
    activePanelId: current.activePanelId === panelId ? before.activePanelId ?? panels[0]?.id ?? null : current.activePanelId,
    ...(onlyThis ? { changes: before.changes, dockLayout: before.dockLayout } : {}),
  };
}

/** The home window commits its frames' recovery states together. A failed or unanswered frame leaves the previous
 * recovery data intact. Each workspace is held by one window and takes its record once after reloading. */
async function recoveryTransaction<T>(operation: (store: IDBObjectStore) => () => T): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open("talyx-workspace-recovery", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("workspaces");
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const tx = db.transaction("workspaces", "readwrite");
      tx.onabort = () => reject(tx.error ?? new Error(t("Workspace recovery was interrupted.")));
      try {
        const result = operation(tx.objectStore("workspaces"));
        tx.oncomplete = () => resolve(result());
      } catch (error) {
        tx.abort();
        reject(error);
      }
    });
  } finally { db.close(); }
}

export function stashUnsaved(states: WorkspaceState[]): Promise<void> {
  return recoveryTransaction(store => {
    for (const state of states) {
      if (unsaved(state)) store.put(state, state.workspaceId);
      else store.delete(state.workspaceId);
    }
    return () => undefined;
  });
}

export function peekStash(workspaceId: string): Promise<WorkspaceState | null> {
  return recoveryTransaction(store => {
    const read = store.get(workspaceId);
    return () => read.result ?? null;
  });
}

export function clearStash(workspaceId: string): Promise<void> {
  return recoveryTransaction(store => {
    store.delete(workspaceId);
    return () => undefined;
  });
}

export function takeStash(workspaceId: string): Promise<WorkspaceState | null> {
  return recoveryTransaction(store => {
    const read = store.get(workspaceId);
    store.delete(workspaceId);
    return () => read.result ?? null;
  });
}
