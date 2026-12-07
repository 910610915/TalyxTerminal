import { useCallback, useEffect, useRef, useState } from "react";
import { platformRuntime } from "../kernel/runtime";
import { unsaved, type WorkspaceState } from "./workspaceChanges";

export const AUTO_SAVE_DEBOUNCE_MS = 2500;

export interface AutoSaveEligibility {
  enabled: boolean;
  workspace: Pick<WorkspaceState, "snapshotId" | "changes" | "savedChanges"> | null;
  saving: boolean;
  blocked: boolean;
  failedAtChanges: number | null;
}

/** Auto-save runs only for named, already-saved workspaces with real user edits. */
export function shouldScheduleAutoSave({ enabled, workspace, saving, blocked, failedAtChanges }: AutoSaveEligibility): boolean {
  if (!enabled || !workspace || workspace.snapshotId === null || saving || blocked) return false;
  if (!unsaved(workspace as WorkspaceState)) return false;
  return failedAtChanges !== workspace.changes;
}

/** Debounced scheduler separated from React so tests can exercise every timing and failure path directly. */
export function createAutoSaveController(options: {
  debounceMs?: number;
  runSave: () => Promise<void>;
  onError: (reason: unknown) => void;
}) {
  const debounceMs = options.debounceMs ?? AUTO_SAVE_DEBOUNCE_MS;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let failedAtChanges: number | null = null;
  let disposed = false;

  const cancel = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  return {
    resetFailure() {
      failedAtChanges = null;
    },
    sync(state: Omit<AutoSaveEligibility, "failedAtChanges">) {
      cancel();
      if (disposed) return;
      if (state.workspace && failedAtChanges !== null && failedAtChanges !== state.workspace.changes) {
        failedAtChanges = null;
      }
      if (!shouldScheduleAutoSave({ ...state, failedAtChanges })) return;
      const targetChanges = state.workspace!.changes;
      timer = setTimeout(() => {
        timer = null;
        if (disposed) return;
        void options.runSave().then(
          () => { failedAtChanges = null; },
          reason => {
            failedAtChanges = targetChanges;
            options.onError(reason);
          },
        );
      }, debounceMs);
    },
    dispose() {
      disposed = true;
      cancel();
    },
  };
}

/** Subscribes to the platform's global `autoSaveWorkspaces` setting and auto-saves named workspaces after a brief pause. */
export function useWorkspaceAutoSave({
  workspace,
  saving,
  blocked,
  onSaveSilent,
  onSaveError,
  onSettingError,
}: {
  workspace: WorkspaceState | null;
  saving: boolean;
  blocked: boolean;
  onSaveSilent: () => Promise<void>;
  onSaveError: (reason: unknown) => void;
  onSettingError: (reason: unknown) => void;
}) {
  const [autoSave, setAutoSave] = useState(false);
  const callbacks = useRef({ onSaveSilent, onSaveError });
  callbacks.current = { onSaveSilent, onSaveError };
  const controllerRef = useRef<ReturnType<typeof createAutoSaveController> | null>(null);
  const ensureController = useCallback(() => {
    if (!controllerRef.current) {
      controllerRef.current = createAutoSaveController({
        runSave: () => callbacks.current.onSaveSilent(),
        onError: reason => callbacks.current.onSaveError(reason),
      });
    }
    return controllerRef.current;
  }, []);

  useEffect(() => {
    let alive = true;
    const runtime = platformRuntime();
    const read = async () => {
      try {
        const result = await runtime.platform["settings.read"]({
          module: "platform",
          workspaceId: "global",
          keys: ["autoSaveWorkspaces"],
        });
        if (alive) setAutoSave(result.values.autoSaveWorkspaces?.value === true);
      } catch {
        // Ignore transient read errors while connecting; reconnect re-reads.
      }
    };
    void read();
    const subscription = runtime.bridge.subscribe("platform.settings.changes", {}, item => {
      const changed = item as { module: string; workspaceId: string; keys: string[] };
      if (changed.module === "platform" && changed.workspaceId === "global" && changed.keys.includes("autoSaveWorkspaces")) {
        void read();
      }
    });
    const stopReconnect = runtime.bridge.onReconnect?.(() => { void read(); });
    return () => {
      alive = false;
      stopReconnect?.();
      void subscription.then(sub => sub.close(), () => undefined);
    };
  }, []);

  useEffect(() => {
    const controller = ensureController();
    return () => {
      controller.dispose();
      if (controllerRef.current === controller) controllerRef.current = null;
    };
  }, [ensureController]);

  useEffect(() => {
    ensureController().sync({ enabled: autoSave, workspace, saving, blocked });
  }, [ensureController, autoSave, workspace, saving, blocked]);

  const toggleAutoSave = useCallback(() => {
    const next = !autoSave;
    setAutoSave(next);
    if (next) controllerRef.current?.resetFailure();
    void platformRuntime().platform["settings.write"]({
      module: "platform",
      workspaceId: "global",
      values: { autoSaveWorkspaces: next },
    }).catch(reason => {
      setAutoSave(!next);
      onSettingError(reason);
    });
  }, [autoSave, onSettingError]);

  const resetAutoSaveFailure = useCallback(() => {
    controllerRef.current?.resetFailure();
  }, []);

  return { autoSave, toggleAutoSave, resetAutoSaveFailure };
}
