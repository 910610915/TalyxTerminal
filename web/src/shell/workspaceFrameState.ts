import { t } from "./i18n";
import { useCallback, useEffect, useRef, useState, type MutableRefObject } from "react";
import type { SerializedDockview } from "dockview-react";
import type { JsonValue } from "@talyx/sdk-ui";
import { platformRuntime } from "../kernel/runtime";
import { clearStash, followSaved, peekStash, rolledBackKey, unsaved, type SavedChange, type WorkspaceState } from "./workspaceChanges";
import { hydrateDockLayout, keptDockLayout, loadSaved, restoreWorkspace } from "./workspacePersistence";
import { workspaceFrameId, workspaceWindowChannel, workspaceWindowCommand } from "./workspaceWindows";

/* One workspace frame's state: opening it, keeping the Host's copy of it current (so a reload or another window
   opens it the same), and the panels' live state for Save. */

export const reloading = { forHost: false };

/** A frame does not reload itself when the Host restarts (its connection may come back before the home window's):
    the home window asks every frame to keep its unsaved work in the tab, then reloads the whole page. */
export function leaveHostRestartToHome(bridge: { onHostRestart: () => void }): void {
  bridge.onHostRestart = () => window.parent.postMessage({ channel: workspaceWindowChannel, restart: true }, location.origin);
}

if (workspaceFrameId()) leaveHostRestartToHome(platformRuntime().bridge);

export const detail = (reason: unknown) => reason instanceof Error ? reason.message : String((reason as { message?: string })?.message ?? reason);

/** The workspace as the Host last had it (or as this tab kept it before a Host restart), else its saved state. */
async function openingState(workspaceId: string): Promise<{ state: WorkspaceState; fromStash: boolean }> {
  const keptState = typeof indexedDB !== "undefined" ? await peekStash(workspaceId).catch(() => null) : null;
  if (keptState) return { state: { ...keptState, dockLayout: hydrateDockLayout(keptState.dockLayout, keptState.panels) }, fromStash: true };
  const opened = await platformRuntime().platform["workspace.list_open"]({});
  const record = opened.find(item => item.workspaceId === workspaceId);
  if (!record) throw new Error(t("This workspace is closed."));
  const kept = record.presentation as WorkspaceState | null | undefined;
  if (kept) return { state: { ...kept, workspaceId, dockLayout: hydrateDockLayout(kept.dockLayout, kept.panels) }, fromStash: false };
  const blank: WorkspaceState = { workspaceId, snapshotId: null, snapshotRevision: null, name: record.name ?? t("Untitled"), panels: [], activePanelId: null,
    dockLayout: null, changes: 0, savedChanges: 0 };
  if (!record.snapshotId) return { state: blank, fromStash: false };
  const saved = await loadSaved(record.snapshotId);
  return { state: { ...blank, ...restoreWorkspace(saved.workspace), snapshotId: saved.snapshotId, snapshotRevision: saved.revision, lastSavedAt: saved.savedAt, name: saved.name }, fromStash: false };
}

const moduleInstances = (workspace: WorkspaceState) => {
  const counts: Record<string, number> = {};
  for (const panel of workspace.panels) { const owner = panel.kind.slice("module:".length); counts[owner] = (counts[owner] ?? 0) + 1; }
  return counts;
};

export function useWorkspaceFrameState(
  workspaceId: string,
  say: (title: string, failed?: boolean) => void,
  layoutReader?: MutableRefObject<(() => SerializedDockview) | null>,
  dirtyRef?: MutableRefObject<boolean>,
) {
  const kernel = platformRuntime().kernel;
  const [workspace, setWorkspace] = useState<WorkspaceState | null>(null);
  const [runtimeReady, setRuntimeReady] = useState(false);
  const ref = useRef<WorkspaceState | null>(null);
  const pendingStashClear = useRef(false);
  const rolledBackSaves = useRef(new Set<string>());
  const commit = useCallback((next: (current: WorkspaceState) => WorkspaceState) => {
    const current = ref.current;
    if (!current) return;
    const value = next(current);
    if (value === current) return;
    ref.current = value; setWorkspace(value);
  }, []);
  /** Each mounted panel's current state, read when saving. */
  const readers = useRef(new Map<string, () => JsonValue>());
  const live = useCallback((current: WorkspaceState): WorkspaceState => ({
    ...current,
    dockLayout: layoutReader?.current?.() ?? current.dockLayout,
    panels: current.panels.map(panel => ({ ...panel, state: readers.current.get(panel.id)?.() ?? panel.state })),
  }), [layoutReader]);

  // Open: what the Host or this tab kept, else the saved state.
  useEffect(() => {
    let disposed = false;
    setRuntimeReady(false);
    kernel.displayed.set(false);
    void openingState(workspaceId).then(async ({ state: next, fromStash }) => {
      if (disposed) return;
      pendingStashClear.current = fromStash;
      ref.current = next; setWorkspace(next);
      // Calls from this window name its workspace themselves (the bridge adds it), so modules may call at once.
      kernel.workspace.bind({ workspaceId, snapshotId: next.snapshotId });
      await platformRuntime().ready();
      if (!disposed) setRuntimeReady(true);
    }).catch(reason => {
      const message = detail(reason);
      say(t("Workspace not opened: {reason}", { reason: message }), true);
      if (!disposed) void workspaceWindowCommand({ kind: "failed", id: workspaceId, reason: message }).catch(() => undefined);
    });
    return () => { disposed = true; };
  }, [workspaceId, kernel, say]);

  // Follow writes from every window so the next save uses the current revision.
  useEffect(() => {
    const subscription = platformRuntime().bridge.subscribe("platform.workspace.changes", {}, value => {
      const item = value as unknown as SavedChange & { workspaceId: string };
      if (item.workspaceId !== workspaceId || item.kind !== "saved") return;
      if (item.snapshotId !== null && item.revision !== null) {
        const key = rolledBackKey(item.snapshotId, item.revision);
        if (rolledBackSaves.current.has(key)) {
          rolledBackSaves.current.delete(key);
          return;
        }
      }
      commit(current => followSaved(current, item, rolledBackSaves.current));
    });
    const stopReconnect = platformRuntime().bridge.onReconnect?.(() => {
      hostSync.current.shown = "";
      const current = ref.current;
      if (!current) return;
      const counts = moduleInstances(current);
      const isUnsaved = dirtyRef?.current ?? unsaved(current);
      void platformRuntime().platform["workspace.shown"]({ workspaceId, moduleInstances: counts, unsaved: isUnsaved })
        .then(() => { hostSync.current.shown = JSON.stringify({ counts, unsaved: isUnsaved }); })
        .catch(() => undefined);
    });
    return () => {
      stopReconnect?.();
      void subscription.then(value => value.close());
    };
  }, [workspaceId, commit]);

  // Its saved state changes on its first save, and when that is deleted.
  const snapshotId = workspace?.snapshotId ?? null;
  useEffect(() => {
    if (kernel.workspace.identity.get() && kernel.workspace.identity.get()!.snapshotId !== snapshotId) kernel.workspace.bind({ workspaceId, snapshotId });
  }, [kernel, workspaceId, snapshotId]);

  // The Host keeps each open workspace as it is now, and which window shows it with how many panels of each module.
  // One update in flight, and only the newest waits: a panel that changes many times a second must not queue a call
  // per change.
  const hostSync = useRef<{ busy: boolean; next: (() => Promise<unknown>) | null; shown: string }>({ busy: false, next: null, shown: "" });
  const pushPresentation = useCallback(async (snapshot: WorkspaceState) => {
    const platform = platformRuntime().platform;
    const presentation = JSON.parse(JSON.stringify({ ...snapshot, dockLayout: keptDockLayout(snapshot.dockLayout, snapshot.panels) }));
    const counts = moduleInstances(snapshot);
    const isUnsaved = dirtyRef?.current ?? unsaved(snapshot);
    const shown = JSON.stringify({ counts, unsaved: isUnsaved });
    await platform["workspace.open"]({ workspaceId, name: snapshot.name, presentation, show: false });
    if (pendingStashClear.current) {
      pendingStashClear.current = false;
      void clearStash(workspaceId).catch(() => undefined);
    }
    if (shown !== hostSync.current.shown) {
      await platform["workspace.shown"]({ workspaceId, moduleInstances: counts, unsaved: isUnsaved });
      hostSync.current.shown = shown;
    }
    await workspaceWindowCommand({ kind: "changed" });
  }, [dirtyRef, workspaceId]);

  const dirtyTail = useRef(Promise.resolve());
  const syncDirty = useCallback(async (isUnsaved: boolean) => {
    const run = async () => {
      const current = ref.current;
      if (!current || !hostSync.current.shown) return;
      const counts = moduleInstances(current);
      const effectiveUnsaved = dirtyRef?.current ?? isUnsaved;
      const shown = JSON.stringify({ counts, unsaved: effectiveUnsaved });
      if (shown === hostSync.current.shown) return;
      await platformRuntime().platform["workspace.shown"]({ workspaceId, moduleInstances: counts, unsaved: effectiveUnsaved });
      hostSync.current.shown = shown;
    };
    dirtyTail.current = dirtyTail.current.catch(() => undefined).then(run);
    await dirtyTail.current;
  }, [dirtyRef, workspaceId]);

  useEffect(() => {
    if (!workspace) return;
    const sync = hostSync.current;
    sync.next = () => pushPresentation(workspace);
    if (sync.busy) return;
    sync.busy = true;
    void (async () => {
      let failed: unknown = null;
      while (sync.next) {
        const send = sync.next;
        sync.next = null;
        try { await send(); failed = null; } catch (reason) { failed = reason; }
      }
      sync.busy = false;
      if (failed !== null && !reloading.forHost) say(t("Workspace update failed: {reason}", { reason: detail(failed) }), true);
    })();
  }, [workspaceId, say, workspace, pushPresentation]);

  const flush = useCallback(async () => {
    if (!ref.current) return;
    hostSync.current.next = null;
    await pushPresentation(live(ref.current));
  }, [live, pushPresentation]);

  // Leaving with unsaved changes, or with a module that wants to keep its input, asks first.
  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent) => {
      if (reloading.forHost || !ref.current) return;
      if (!unsaved(ref.current) && kernel.prepareLeave("window_close").every(decision => decision.decision === "allow")) return;
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, [kernel]);

  return { workspace, runtimeReady, ref, commit, readers, live, flush, syncDirty, rolledBackSaves };
}
