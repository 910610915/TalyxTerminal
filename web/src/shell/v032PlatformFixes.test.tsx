import React, { type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createAutoSaveController, shouldScheduleAutoSave, useWorkspaceAutoSave } from "./workspaceAutoSave";
import { change, followSaved, rolledBackKey, saveWorkspace, unsaved, type WorkspaceState } from "./workspaceChanges";
import { savedWhen } from "./workspaceSummary";
import { UpdateNoticeView } from "./UpdateNotice";
import { WorkspaceWindowController } from "./workspaceWindowController";
import { workspaceWindowChannel } from "./workspaceWindows";
import { checkExitUnsaved, finalizeDesktopExit } from "./WorkspaceCloseFlow";
import { WorkspaceCloseDialog } from "./WorkspaceDialogs";
import { WorkspaceLauncher, WorkspaceMenu } from "./ShellMenus";
import { TxContextMenu, TxTooltipProvider } from "@talyx/sdk";
import { TxOverlayProvider } from "../../../sdk/ui/src/ui/overlay";

const { portals, mockPlatform, mockBridge, makeSsrPortal } = vi.hoisted(() => {
  const portals: Array<{ children: ReactNode; container: unknown }> = [];
  return {
    portals,
    mockPlatform: {
      "workspace.load": vi.fn(),
      "workspace.save": vi.fn(),
      "workspace.list_open": vi.fn(async () => []),
      "settings.read": vi.fn(async () => ({ values: { autoSaveWorkspaces: { value: true } } })),
      "settings.write": vi.fn(async () => ({})),
    },
    mockBridge: {
      onHostRestart: () => undefined,
      subscribe: vi.fn(async () => ({ id: "sub-1", close: vi.fn(async () => undefined) })),
      onReconnect: vi.fn(() => () => undefined),
    },
    makeSsrPortal: (createElement: typeof React.createElement) =>
      ({ children, container }: { children?: ReactNode; container?: Element | null }) => {
        const target = container ?? (globalThis.document?.body as unknown as Element);
        portals.push({ children, container: target });
        return createElement("div", { "data-mock-radix-portal": "true" }, children);
      },
  };
});

vi.mock("react-dom", async original => {
  const actual = await original<typeof import("react-dom")>();
  const react = await import("react");
  return {
    ...actual,
    createPortal: (children: ReactNode, container: Element) => {
      portals.push({ children, container });
      return react.createElement("div", { "data-mock-portal": "true" }, children);
    },
  };
});

// Radix Portal defers mounting until useLayoutEffect, which does not run under renderToStaticMarkup;
// forward Portal children directly so the real Radix Content/Label/CheckboxItem/Dialog render in Node.
vi.mock("@radix-ui/react-dropdown-menu", async original => {
  const actual = await original<typeof import("@radix-ui/react-dropdown-menu")>();
  const react = await import("react");
  return { ...actual, Portal: makeSsrPortal(react.createElement) };
});

vi.mock("@radix-ui/react-dialog", async original => {
  const actual = await original<typeof import("@radix-ui/react-dialog")>();
  const react = await import("react");
  return { ...actual, Portal: makeSsrPortal(react.createElement) };
});

vi.mock("@radix-ui/react-popover", async original => {
  const actual = await original<typeof import("@radix-ui/react-popover")>();
  const react = await import("react");
  return { ...actual, Portal: makeSsrPortal(react.createElement) };
});

vi.mock("../kernel/runtime", () => ({
  platformRuntime: () => ({
    platform: mockPlatform,
    kernel: { definitions: new Map(), displayed: { set: vi.fn() } },
    bridge: mockBridge,
    ready: vi.fn(async () => undefined),
  }),
}));

// Import after runtime mock so renameSavedWorkspace picks up the mocked platform client.
import { renameSavedWorkspace } from "./workspacePersistence";

afterEach(() => {
  portals.length = 0;
  mockPlatform["workspace.load"].mockReset();
  mockPlatform["workspace.save"].mockReset();
  mockPlatform["workspace.list_open"].mockReset().mockResolvedValue([]);
  mockPlatform["settings.read"].mockReset().mockResolvedValue({ values: { autoSaveWorkspaces: { value: true } } });
  mockPlatform["settings.write"].mockReset().mockResolvedValue({});
  mockBridge.subscribe.mockReset().mockResolvedValue({ id: "sub-1", close: vi.fn(async () => undefined) });
  mockBridge.onReconnect.mockReset().mockReturnValue(() => undefined);
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("B. TxContextMenu portals anchor out of transformed dockview overlay and renders group/checked", () => {
  it("portals .tx-context-menu-anchor into document overlay container (or body for shadow roots) with pointer coords and renders group labels & checkboxes", () => {
    const fakeDoc = { body: { tag: "BODY" }, activeElement: null };
    vi.stubGlobal("document", fakeDoc);

    // 1. Official module overlay root (lives directly under document.body, outside .dv-render-overlay)
    const docOverlay = {
      tag: "DOC-OVERLAY",
      ownerDocument: fakeDoc,
      getRootNode: () => fakeDoc,
    } as unknown as HTMLElement;

    const html = renderToStaticMarkup(
      React.createElement(
        TxOverlayProvider,
        { container: docOverlay },
        React.createElement(TxContextMenu, {
          open: true,
          onOpenChange: () => undefined,
          point: { x: 320, y: 240 },
          label: "Desk workspace",
          items: [
            { id: "save", label: "Save", group: "Last saved just now", onSelect: () => undefined },
            { id: "auto", label: "Auto-save", checked: true, onSelect: () => undefined },
          ],
        }),
      ),
    );

    const anchorPortal = portals.find(entry => {
      const child = (entry.children as React.ReactElement<{ children?: React.ReactElement<{ className?: string }> }> | null)?.props?.children;
      return child?.props?.className === "tx-context-menu-anchor";
    });
    expect(anchorPortal).toBeDefined();
    expect(anchorPortal!.container).toBe(docOverlay);
    expect(html).toContain('class="tx-context-menu-anchor"');
    expect(html).toContain("--tx-context-x:320px");
    expect(html).toContain("--tx-context-y:240px");
    expect(html).toContain("tx-menu-label");
    expect(html).toContain("Last saved just now");
    expect(html).toContain("menuitemcheckbox");
    expect(html).toContain('aria-checked="true"');

    // 2. Third-party shadow-root overlay container (inside transformed .dv-render-overlay): anchor escapes to document.body
    portals.length = 0;
    const shadowRoot = { tag: "SHADOW-ROOT" };
    const shadowOverlay = {
      tag: "SHADOW-OVERLAY",
      ownerDocument: fakeDoc,
      getRootNode: () => shadowRoot,
    } as unknown as HTMLElement;

    const shadowHtml = renderToStaticMarkup(
      React.createElement(
        TxOverlayProvider,
        { container: shadowOverlay },
        React.createElement(TxContextMenu, {
          open: true,
          onOpenChange: () => undefined,
          point: { x: 100, y: 80 },
          label: "Shadow menu",
          items: [{ id: "a", label: "Action", onSelect: () => undefined }],
        }),
      ),
    );
    const shadowAnchorPortal = portals.find(entry => {
      const child = (entry.children as React.ReactElement<{ children?: React.ReactElement<{ className?: string }> }> | null)?.props?.children;
      return child?.props?.className === "tx-context-menu-anchor";
    });
    expect(shadowAnchorPortal).toBeDefined();
    expect(shadowAnchorPortal!.container).toBe(fakeDoc.body);
    expect(shadowHtml).toContain("--tx-context-x:100px");
    expect(shadowHtml).toContain("--tx-context-y:80px");
  });
});

describe("C. Auto-save controller, WorkspaceMenu/Launcher enhancements, and unified saved Rename", () => {
  it("auto-saves only named saved workspaces after 2.5s debounce and avoids infinite retry loops on failure", async () => {
    vi.useFakeTimers();
    const runSave = vi.fn(async () => undefined);
    const onError = vi.fn();
    const controller = createAutoSaveController({ runSave, onError });

    // Never saves when disabled or when workspace has not been saved yet (snapshotId === null).
    expect(shouldScheduleAutoSave({
      enabled: false, workspace: { snapshotId: "s1", changes: 2, savedChanges: 0 }, saving: false, blocked: false, failedAtChanges: null,
    })).toBe(false);
    expect(shouldScheduleAutoSave({
      enabled: true, workspace: { snapshotId: null, changes: 2, savedChanges: 0 }, saving: false, blocked: false, failedAtChanges: null,
    })).toBe(false);
    expect(shouldScheduleAutoSave({
      enabled: true, workspace: { snapshotId: "s1", changes: 2, savedChanges: 2 }, saving: false, blocked: false, failedAtChanges: null,
    })).toBe(false);

    controller.sync({ enabled: true, workspace: { snapshotId: null, changes: 1, savedChanges: 0 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(5000);
    expect(runSave).not.toHaveBeenCalled();

    // Debounces repeated user edits on a saved workspace.
    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 1, savedChanges: 0 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(1500);
    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 2, savedChanges: 0 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(2000);
    expect(runSave).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(500);
    expect(runSave).toHaveBeenCalledOnce();

    // Failure pauses retries at the same changes counter until a newer edit or manual resetFailure().
    runSave.mockRejectedValueOnce(new Error("disk full"));
    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 3, savedChanges: 2 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(2500);
    expect(onError).toHaveBeenCalledOnce();

    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 3, savedChanges: 2 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(5000);
    expect(runSave).toHaveBeenCalledTimes(2);

    controller.sync({ enabled: true, workspace: { snapshotId: "s1", changes: 4, savedChanges: 2 }, saving: false, blocked: false });
    await vi.advanceTimersByTimeAsync(2500);
    expect(runSave).toHaveBeenCalledTimes(3);

    controller.dispose();
  });

  it("formats recent savedAt as 'just now' and renders Auto-save, Last saved, and Duplicate in WorkspaceMenu & WorkspaceLauncher", () => {
    vi.stubGlobal("document", { body: {}, activeElement: null });
    expect(savedWhen(new Date().toISOString()).label).toBe("just now");

    const menuHtml = renderToStaticMarkup(
      React.createElement(WorkspaceMenu, {
        name: "Desk",
        point: { x: 10, y: 20 },
        onOpenChange: () => undefined,
        actions: {
          saveBusy: false,
          autoSave: true,
          onToggleAutoSave: () => undefined,
          savedAt: new Date().toISOString(),
          canDuplicate: true,
          duplicateBusy: false,
          onDuplicate: () => undefined,
          aiWork: 0,
          onStopAiWork: () => undefined,
          onAddModule: () => undefined,
          onSave: () => undefined,
          onRename: () => undefined,
          onFolder: () => undefined,
          onCopyAiAddress: () => undefined,
          onOpenNewWindow: () => undefined,
          onClose: () => undefined,
        },
      }),
    );
    expect(menuHtml).toContain("Last saved just now");
    expect(menuHtml).toContain("Auto-save");
    expect(menuHtml).toContain("Duplicate");

    const launcherHtml = renderToStaticMarkup(
      React.createElement(WorkspaceLauncher, {
        saved: [{ id: "snap-1", name: "Alpha", savedAt: new Date().toISOString(), open: false }],
        phase: "ready",
        error: null,
        onRetry: () => undefined,
        onNew: () => undefined,
        onOpen: () => undefined,
        onDuplicate: () => undefined,
        onRename: () => undefined,
        onDelete: () => undefined,
        external: { open: true, onOpenChange: () => undefined },
      }),
    );
    expect(launcherHtml).toContain("Duplicate Alpha");
  });

  it("renameSavedWorkspace immediately validates revision and persists the new name to disk", async () => {
    const savedLayout = {
      version: 6,
      layout: { grid: { root: { type: "branch", data: [] }, width: 1000, height: 1000, orientation: "HORIZONTAL" }, panels: {} },
      panels: [],
      activePanelId: "",
    };
    mockPlatform["workspace.load"].mockResolvedValueOnce({
      snapshotId: "snap-1", workspaceId: "ws-1", name: "Old", savedAt: "2026-01-01T00:00:00Z", revision: "rev-1", workspace: savedLayout,
    });
    mockPlatform["workspace.save"].mockResolvedValueOnce({
      snapshotId: "snap-1", workspaceId: "ws-1", savedAt: "2026-01-02T00:00:00Z", revision: "rev-2",
    });

    const receipt = await renameSavedWorkspace({ snapshotId: "snap-1", expectedRevision: "rev-1", name: "  New Name  " });
    expect(receipt.revision).toBe("rev-2");
    expect(mockPlatform["workspace.save"]).toHaveBeenCalledWith(expect.objectContaining({
      name: "New Name",
      snapshotId: "snap-1",
      expectedRevision: "rev-1",
    }));

    // Duplicate name error from Host propagates cleanly.
    mockPlatform["workspace.load"].mockResolvedValueOnce({
      snapshotId: "snap-1", workspaceId: "ws-1", name: "New Name", savedAt: "2026-01-02T00:00:00Z", revision: "rev-2", workspace: savedLayout,
    });
    mockPlatform["workspace.save"].mockRejectedValueOnce(new Error("A saved workspace is already called Taken"));
    await expect(renameSavedWorkspace({ snapshotId: "snap-1", expectedRevision: "rev-2", name: "Taken" }))
      .rejects.toThrow("A saved workspace is already called Taken");
  });
});

describe("D. Two-phase rollback, exit unsaved prompt, and iframe load-failure close safety", () => {
  const baseState = (): WorkspaceState => ({
    workspaceId: "ws-1", snapshotId: "snap-1", snapshotRevision: "r1", lastSavedAt: "2026-01-01T00:00:00Z",
    name: "Desk", panels: [], activePanelId: null, dockLayout: null, changes: 1, savedChanges: 0,
  });

  it("saveWorkspace rolls back snapshot metadata on module onSaved failure while keeping workspace unsaved", async () => {
    let state = change(baseState(), { name: "Desk Draft" });
    const commit = (update: (latest: WorkspaceState) => WorkspaceState) => { state = update(state); };
    const rollback = vi.fn(async () => ({ snapshotId: "snap-1", revision: "r1", savedAt: "2026-01-01T00:00:00Z" }));

    await expect(saveWorkspace(
      commit,
      state.changes,
      async () => ({ snapshotId: "snap-1", revision: "r2", savedAt: "2026-01-02T00:00:00Z" }),
      async () => { throw new Error("module persistence failed"); },
      rollback,
    )).rejects.toThrow("module persistence failed");

    expect(rollback).toHaveBeenCalledWith({ snapshotId: "snap-1", revision: "r2", savedAt: "2026-01-02T00:00:00Z" });
    expect(state.snapshotRevision).toBe("r1");
    expect(state.lastSavedAt).toBe("2026-01-01T00:00:00Z");
    expect(unsaved(state)).toBe(true);
    // Incoming rollback saved event with restored revision r1 must not clobber the user's unsaved in-memory draft name.
    expect(followSaved(state, { kind: "saved", snapshotId: "snap-1", name: "Desk", revision: "r1" }).name).toBe("Desk Draft");

    // First-save rollback resets snapshotId back to null.
    let fresh: WorkspaceState = { ...baseState(), snapshotId: null, snapshotRevision: null, lastSavedAt: null };
    await expect(saveWorkspace(
      update => { fresh = update(fresh); },
      fresh.changes,
      async () => ({ snapshotId: "snap-new", revision: "r1", savedAt: "2026-01-02T00:00:00Z" }),
      async () => { throw new Error("first save failed"); },
      async () => ({ snapshotId: null, revision: null, savedAt: null }),
    )).rejects.toThrow("first save failed");
    expect(fresh.snapshotId).toBeNull();
    expect(fresh.snapshotRevision).toBeNull();
    expect(unsaved(fresh)).toBe(true);
  });

  it("WorkspaceCloseDialog in exit mode surfaces Save and exit / Don't save when unsaved workspaces exist, and finalizeDesktopExit saves & flushes before confirmExit", async () => {
    vi.stubGlobal("document", { body: {}, activeElement: null });
    const workspaces = [
      { workspace: { workspaceId: "w1", name: "Desk", snapshotId: "snap-1" }, activities: [] },
      { workspace: { workspaceId: "w2", name: "Untitled", snapshotId: null }, activities: [] },
    ];
    const html = renderToStaticMarkup(
      React.createElement(WorkspaceCloseDialog, {
        mode: "exit",
        workspaces,
        unsaved: true,
        unsavedWorkspaces: workspaces.map(item => item.workspace),
        busy: false,
        error: null,
        moduleName: id => id,
        deletions: [],
        onCancel: () => undefined,
        onConfirm: () => undefined,
        onSaveExit: () => undefined,
      }),
    );
    expect(html).toContain("Save and exit");
    expect(html).toContain("Don&#x27;t save");
    expect(html).toContain("2 workspaces have unsaved changes. Save before exiting?");
    expect(html).toContain("Workspace name");

    const order: string[] = [];
    const unsavedIds = await checkExitUnsaved(workspaces, async (id, action, _name, opts) => {
      order.push(`${action}:${id}:${opts?.claimIfUnowned}`);
      return id === "w2";
    });
    expect(unsavedIds).toEqual(["w2"]);

    order.length = 0;
    await finalizeDesktopExit(workspaces, unsavedIds, "req-1", {
      save: true,
      names: { w2: "Saved W2" },
      onWorkspaceAction: async (id, action, name) => {
        order.push(name ? `${action}:${id}:${name}` : `${action}:${id}`);
        return false;
      },
      confirmExit: async reqId => {
        order.push(`confirm:${reqId}`);
      },
    });
    expect(order).toEqual(["save:w2:Saved W2", "flush:w1", "flush:w2", "confirm:req-1"]);
  });

  it("WorkspaceWindowController never deadlocks closing an iframe that failed to load or timed out", async () => {
    vi.useFakeTimers();
    const win = new EventTarget();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });
    const locks = {
      request: vi.fn((_name: string, _opts: unknown, cb: (lock: object) => Promise<void>) => {
        void cb({});
        return Promise.resolve();
      }),
      query: vi.fn(async () => ({ held: [] })),
    };
    vi.stubGlobal("navigator", { locks });

    const controller = new WorkspaceWindowController(
      { show: vi.fn(), close: vi.fn(), fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );

    // 1. Explicit load failure unblocks status immediately as false (allowing close), while save rejects with the failure reason.
    const statusPromise = controller.request("broken-ws", { workspaceAction: "status" });
    await vi.waitFor(() => expect(locks.request).toHaveBeenCalled());
    controller.frameFailed("broken-ws", "Snapshot corrupt");
    await expect(statusPromise).resolves.toBe(false);
    await expect(controller.request("broken-ws", { workspaceAction: "save" })).rejects.toThrow("Snapshot corrupt");

    // 2. Silent hang (never sends ready) resolves status as false after readyMs timeout instead of hanging forever.
    const hungStatus = controller.request("hung-ws", { workspaceAction: "status" });
    await vi.advanceTimersByTimeAsync(250);
    await expect(hungStatus).resolves.toBe(false);
    const hungSave = controller.request("hung-ws", { workspaceAction: "save" });
    const handled = expect(hungSave).rejects.toThrow("Workspace did not finish loading in time.");
    await vi.advanceTimersByTimeAsync(250);
    await handled;

    // 3. Unowned workspace with claimIfUnowned: false checks presentation unsaved state without claiming or mounting an iframe.
    const locksBefore = locks.request.mock.calls.length;
    (controller as unknown as { view: { opened: Array<Record<string, unknown>> } }).view.opened = [{
      workspaceId: "unmounted-dirty",
      name: "Draft",
      snapshotId: "snap-9",
      presentation: { changes: 3, savedChanges: 1 },
    }];
    await expect(controller.request("unmounted-dirty", { workspaceAction: "status" }, { claimIfUnowned: false })).resolves.toBe(true);
    await expect(controller.request("unmounted-dirty", { flush: true }, { claimIfUnowned: false })).resolves.toBe(false);
    expect(locks.request).toHaveBeenCalledTimes(locksBefore);
  });
});

describe("E. Review Block A regressions: StrictMode auto-save, rollback race, controller notifications/status, UpdateNotice", () => {
  it("useWorkspaceAutoSave stays active after React StrictMode mount -> unmount -> remount", async () => {
    vi.useFakeTimers();
    const internals = (React as unknown as {
      __SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED: {
        ReactCurrentDispatcher: { current: unknown };
      };
    }).__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED;

    const onSaveSilent = vi.fn(async () => undefined);
    const onSaveError = vi.fn();
    const onSettingError = vi.fn();
    const workspace: WorkspaceState = {
      workspaceId: "ws-strict",
      snapshotId: "snap-1",
      snapshotRevision: "r1",
      name: "Desk",
      panels: [],
      activePanelId: null,
      dockLayout: null,
      changes: 2,
      savedChanges: 1,
    };

    const states: unknown[] = [];
    const refs: Array<{ current: unknown }> = [];
    const callbacks: Array<{ fn: unknown; deps: unknown[] | undefined }> = [];
    const effects: Array<{ create: () => void | (() => void); deps: unknown[] | undefined; cleanup?: void | (() => void) }> = [];

    let rendering = false;
    let stateIdx = 0;
    let refIdx = 0;
    let cbIdx = 0;
    let effectIdx = 0;

    const depsChanged = (prev: unknown[] | undefined, next: unknown[] | undefined) =>
      !prev || !next || prev.length !== next.length || prev.some((v, i) => !Object.is(v, next[i]));

    const runRender = () => {
      stateIdx = 0;
      refIdx = 0;
      cbIdx = 0;
      effectIdx = 0;
      const pendingEffects: Array<{ idx: number; create: () => void | (() => void); deps: unknown[] | undefined; run: boolean }> = [];
      const prevDispatcher = internals.ReactCurrentDispatcher.current;
      internals.ReactCurrentDispatcher.current = {
        useState: (initial: unknown) => {
          const i = stateIdx++;
          if (i >= states.length) states.push(typeof initial === "function" ? (initial as () => unknown)() : initial);
          const setState = (next: unknown) => {
            const value = typeof next === "function" ? (next as (prev: unknown) => unknown)(states[i]) : next;
            if (!Object.is(states[i], value)) {
              states[i] = value;
              if (!rendering) runRender();
            }
          };
          return [states[i], setState];
        },
        useRef: (initial: unknown) => {
          const i = refIdx++;
          if (i >= refs.length) refs.push({ current: initial });
          return refs[i];
        },
        useCallback: (fn: unknown, deps?: unknown[]) => {
          const i = cbIdx++;
          if (i >= callbacks.length || depsChanged(callbacks[i].deps, deps)) {
            callbacks[i] = { fn, deps };
          }
          return callbacks[i].fn;
        },
        useEffect: (create: () => void | (() => void), deps?: unknown[]) => {
          const i = effectIdx++;
          const run = i >= effects.length || depsChanged(effects[i].deps, deps);
          pendingEffects.push({ idx: i, create, deps, run });
        },
      };
      rendering = true;
      try {
        useWorkspaceAutoSave({
          workspace,
          saving: false,
          blocked: false,
          onSaveSilent,
          onSaveError,
          onSettingError,
        });
      } finally {
        rendering = false;
        internals.ReactCurrentDispatcher.current = prevDispatcher;
      }
      for (const eff of pendingEffects) {
        if (!eff.run) continue;
        effects[eff.idx]?.cleanup?.();
        const cleanup = eff.create();
        effects[eff.idx] = { create: eff.create, deps: eff.deps, cleanup };
      }
    };

    // 1. Initial mount
    runRender();
    // 2. React 18 StrictMode simulated unmount + remount WITHOUT re-rendering the component body
    for (const eff of effects) eff.cleanup?.();
    for (const eff of effects) eff.cleanup = eff.create();

    // Flush settings.read promise -> triggers setAutoSave(true) -> re-renders & schedules 2500ms timer
    await Promise.resolve();
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(2500);
    expect(onSaveSilent).toHaveBeenCalledOnce();

    // Real unmount cancels everything cleanly
    for (const eff of effects) eff.cleanup?.();
  });

  it("ignores late async saved event for a rolled-back first save so retry never sends deleted snapshotId", async () => {
    let state: WorkspaceState = {
      workspaceId: "ws-new",
      snapshotId: null,
      snapshotRevision: null,
      lastSavedAt: null,
      name: "Scratch",
      panels: [],
      activePanelId: null,
      dockLayout: null,
      changes: 1,
      savedChanges: 0,
    };
    const rolledBack = new Set<string>();
    const commit = (update: (latest: WorkspaceState) => WorkspaceState) => { state = update(state); };

    await expect(saveWorkspace(
      commit,
      state.changes,
      async () => ({ snapshotId: "snap-del", revision: "rev-1", savedAt: "2026-01-01T00:00:00Z" }),
      async () => { throw new Error("module save failed"); },
      async () => ({ snapshotId: null, revision: null, savedAt: null }),
      rolledBack,
    )).rejects.toThrow("module save failed");

    expect(state.snapshotId).toBeNull();
    expect(state.snapshotRevision).toBeNull();
    expect(rolledBack.has(rolledBackKey("snap-del", "rev-1"))).toBe(true);

    // Late async "saved" event for the rolled-back first save MUST NOT restore the deleted snapshotId/revision.
    state = followSaved(state, { kind: "saved", snapshotId: "snap-del", name: "Scratch", revision: "rev-1", savedAt: "2026-01-01T00:00:00Z" }, rolledBack);
    expect(state.snapshotId).toBeNull();
    expect(state.snapshotRevision).toBeNull();

    // Explicit rollback sync event (snapshotId: null, revision: null) keeps state clean.
    state = followSaved(state, { kind: "saved", snapshotId: null, name: "Scratch", revision: null, savedAt: null }, rolledBack);
    expect(state.snapshotId).toBeNull();
    expect(state.snapshotRevision).toBeNull();
  });

  it("WorkspaceWindowController preserves dirty fallback on reveal/broadcast timeout and runs ready/failed/dirty without tail deadlock", async () => {
    vi.useFakeTimers();
    const win = new EventTarget() as EventTarget & { postMessage: ReturnType<typeof vi.fn> };
    win.postMessage = vi.fn();
    vi.stubGlobal("window", win);
    vi.stubGlobal("location", { origin: "http://127.0.0.1", href: "http://127.0.0.1/" });
    vi.stubGlobal("history", { replaceState: vi.fn() });
    const locks = {
      request: vi.fn((_name: string, _opts: unknown, cb: (lock: object) => Promise<void>) => {
        void cb({});
        return Promise.resolve();
      }),
      query: vi.fn(async () => ({ held: [{ name: "talyx-workspace:remote-dirty" }] })),
    };
    vi.stubGlobal("navigator", { locks });

    mockPlatform["workspace.list_open"].mockResolvedValue([
      { workspaceId: "ws-race", name: "Race", snapshotId: null, presentation: null },
      { workspaceId: "ws-dirty-timeout", name: "Dirty", snapshotId: null, presentation: null },
      { workspaceId: "remote-dirty", name: "Remote", snapshotId: null, presentation: null },
    ]);
    let controller!: WorkspaceWindowController;
    const closeSpy = vi.fn(async (id: string) => {
      // Simulate WorkspaceCloseFlow calling status on the loading iframe while close is running inside this.tail.
      await controller.request(id, { workspaceAction: "status" });
    });
    controller = new WorkspaceWindowController(
      { show: vi.fn(), close: closeSpy, fail: vi.fn() },
      { readyMs: 200, replyMs: 200, saveMs: 200, remoteMs: 200 },
    );
    const stop = controller.start();

    try {
      const dispatchMessage = (source: unknown, data: unknown) => {
        win.dispatchEvent(Object.assign(new Event("message"), { origin: "http://127.0.0.1", source, data }));
      };
      const fakeFrameWin = { postMessage: vi.fn() } as unknown as Window;
      controller.frame("ws-race", { contentWindow: fakeFrameWin } as unknown as HTMLIFrameElement);
      await controller.request("ws-race", { workspaceAction: "status" }, { claimIfUnowned: false });

      // Mark ws-dirty-timeout as dirty via synchronous dirty notification, then test reveal timeout fallback.
      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-dirty",
        command: { kind: "dirty", id: "ws-dirty-timeout", dirty: true },
      });

      // 1. reveal() waitForReady timeout returns true when dirtyIds tracks unsaved changes.
      const waitTimeoutStatus = controller.request("ws-dirty-timeout", { workspaceAction: "status" });
      await vi.advanceTimersByTimeAsync(250);
      await expect(waitTimeoutStatus).resolves.toBe(true);

      // 2. reveal() missing contentWindow returns true when dirtyIds tracks unsaved changes.
      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-ready-no-cw",
        command: { kind: "ready", id: "ws-dirty-timeout" },
      });
      await expect(controller.request("ws-dirty-timeout", { workspaceAction: "status" })).resolves.toBe(true);

      // 3. reveal() reply timeout returns true when dirtyIds tracks unsaved changes.
      controller.frame("ws-dirty-timeout", { contentWindow: { postMessage: vi.fn() } } as unknown as HTMLIFrameElement);
      const replyTimeoutStatus = controller.request("ws-dirty-timeout", { workspaceAction: "status" });
      await vi.advanceTimersByTimeAsync(250);
      await expect(replyTimeoutStatus).resolves.toBe(true);

      // 4. broadcastRequest() timeout returns true when dirtyIds tracks unsaved changes on another window.
      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-remote-dirty",
        command: { kind: "dirty", id: "remote-dirty", dirty: true },
      });
      const broadcastTimeoutStatus = controller.request("remote-dirty", { workspaceAction: "status" }, { claimIfUnowned: false });
      await vi.advanceTimersByTimeAsync(250);
      await expect(broadcastTimeoutStatus).resolves.toBe(true);

      // 5. Close running on this.tail awaiting waitForReady("ws-race") unblocks IMMEDIATELY when "ready" arrives
      //    (proving "ready" is NOT queued behind "close" on this.tail).
      dispatchMessage(win, {
        channel: workspaceWindowChannel,
        requestId: "req-close",
        command: { kind: "close", id: "ws-race" },
      });
      await vi.waitFor(() => expect(closeSpy).toHaveBeenCalledWith("ws-race"));

      // Now send "ready" + answer the status postMessage immediately (well before 200ms timeout!).
      (fakeFrameWin.postMessage as ReturnType<typeof vi.fn>).mockImplementation((msg: { requestId?: string; workspaceAction?: string }) => {
        if (msg.workspaceAction === "status" && msg.requestId) {
          dispatchMessage(fakeFrameWin, {
            channel: workspaceWindowChannel,
            requestId: msg.requestId,
            unsaved: false,
          });
        }
      });
      dispatchMessage(fakeFrameWin, {
        channel: workspaceWindowChannel,
        requestId: "req-ready-race",
        command: { kind: "ready", id: "ws-race" },
      });
      // Wait for close reply WITHOUT advancing timers past readyMs!
      await vi.waitFor(() => {
        expect(win.postMessage).toHaveBeenCalledWith(
          expect.objectContaining({ channel: workspaceWindowChannel, requestId: "req-close" }),
          "http://127.0.0.1",
        );
      });
    } finally {
      stop();
    }
  });

  it("UpdateNoticeView surfaces failed update state in the top bar when state.problem is set", () => {
    vi.stubGlobal("document", { body: {}, activeElement: null });
    vi.stubGlobal("window", { top: {} });
    const renderNotice = (state: Parameters<typeof UpdateNoticeView>[0]["state"]) => renderToStaticMarkup(
      React.createElement(TxTooltipProvider, null, React.createElement(UpdateNoticeView, { state })),
    );
    const withLatestAndProblem = renderNotice({
      current: "0.3.1",
      latest: { version: "0.3.2", url: "https://example.com", notes: "Fix", publishedAt: null, installer: true, size: 10_000_000 },
      checkedAt: 1700000000000,
      problem: "The update to 0.3.2 did not install (its installer ended with code 2); this is still 0.3.1.",
      download: null,
      notes: null,
    });
    expect(withLatestAndProblem).toContain('data-problem="true"');
    expect(withLatestAndProblem).toContain("Update failed");

    const startupInstallFailureOnly = renderNotice({
      current: "0.3.1",
      latest: null,
      checkedAt: null,
      problem: "The update to 0.3.2 did not install (its installer ended with code -1: Access is denied); this is still 0.3.1.",
      download: null,
      notes: null,
    });
    expect(startupInstallFailureOnly).toContain('data-problem="true"');
    expect(startupInstallFailureOnly).toContain("Update failed");

    const offlineCheckOnly = renderNotice({
      current: "0.3.1",
      latest: null,
      checkedAt: 1700000000000,
      problem: "Can't reach GitHub. Check your network or proxy.",
      download: null,
      notes: null,
    });
    expect(offlineCheckOnly).toBe("");
  });
});
