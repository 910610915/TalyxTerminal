import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Json, Manifest, ModuleDefinition, PanelRef } from "@talyx/sdk";
import { FrontendKernel, type PanelShell } from "../kernel/registry";

import { change, type WorkspaceState } from "./workspaceChanges";

let answerFrameRequest: typeof import("./workspaceFramePanels").answerFrameRequest;
let extractOpenTarget: typeof import("./workspaceFramePanels").extractOpenTarget;
let navigateNotificationPanel: typeof import("./workspaceFramePanels").navigateNotificationPanel;

const element = (): HTMLElement => ({ append: vi.fn(), remove: vi.fn(), setAttribute: vi.fn(), className: "" }) as unknown as HTMLElement;

beforeAll(async () => {
  vi.stubGlobal("location", new URL("http://127.0.0.1/?workspaceFrame=1&workspaceId=w1"));
  try {
    const mod = await import("./workspaceFramePanels");
    answerFrameRequest = mod.answerFrameRequest;
    extractOpenTarget = mod.extractOpenTarget;
    navigateNotificationPanel = mod.navigateNotificationPanel;
  } finally {
    vi.unstubAllGlobals();
  }
});

beforeEach(() => { vi.stubGlobal("document", { createElement: element, body: element() }); });
afterEach(() => { vi.unstubAllGlobals(); });

const definition = (id: string, manifest: Partial<Manifest> = {}): ModuleDefinition => ({
  id, name: id.toUpperCase(), version: "1.0.0", description: id, source: "official", enabled: true, state: "ready", problem: null, pid: 1234,
  digest: `${id}-1`, assetBase: `/api/modules/${id}/files/`,
  manifest: { manifestVersion: 5, id, name: id.toUpperCase(), version: "1.0.0", entries: { frontend: "frontend/module.tsx" }, ...manifest },
  contract: { contractVersion: "1", module: id, actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
});

describe("notification panel navigation reuse", () => {
  it("extracts openTarget only for plain { objectId } states with a module.panel type", () => {
    expect(extractOpenTarget({ panel: "chart.main", state: { objectId: "chart:c2" } }))
      .toEqual({ module: "chart", panelType: "main", objectId: "chart:c2" });
    expect(extractOpenTarget({ panel: "chart.main", state: { objectId: "instrument:btc/1m" } }))
      .toEqual({ module: "chart", panelType: "main", objectId: "instrument:btc/1m" });
    expect(extractOpenTarget({ panel: "agent.chat", state: { conversationId: "conv-1" } })).toBeNull();
    expect(extractOpenTarget({ panel: "agent.bot", state: { mode: "bot", botLineId: "b1" } })).toBeNull();
    expect(extractOpenTarget({ panel: "chart.main", state: { objectId: "chart:c2", extra: true } })).toBeNull();
    expect(extractOpenTarget({ panel: "chart.main", state: { objectId: "   " } })).toBeNull();
    expect(extractOpenTarget({ panel: "chart", state: { objectId: "chart:c2" } })).toBeNull();
    expect(extractOpenTarget({ panel: "a.b.c", state: { objectId: "chart:c2" } })).toBeNull();
  });

  it("routes { objectId } notifications through openTarget to reuse panels and falls back to openPanel for non-objectId states", async () => {
    const reusedRef: PanelRef = { sessionId: "s", panelId: "p-chart", mountId: "m1" };
    const openedRef: PanelRef = { sessionId: "s", panelId: "p-agent", mountId: "m2" };
    const openTarget = vi.fn(async () => reusedRef);
    const openPanel = vi.fn(async () => openedRef);
    const activate = vi.fn();
    const kernel = {
      openTarget,
      openPanel,
      shell: { open: vi.fn(), activate, close: vi.fn(), settings: vi.fn() },
    };

    await navigateNotificationPanel(kernel, { workspaceId: "w1", panel: "chart.main", state: { objectId: "chart:c2" } }, "w1");
    expect(openTarget).toHaveBeenCalledWith({ module: "chart", panelType: "main", objectId: "chart:c2" });
    expect(openPanel).not.toHaveBeenCalled();
    expect(activate).toHaveBeenCalledWith(reusedRef);

    openTarget.mockClear();
    activate.mockClear();
    await navigateNotificationPanel(kernel, { workspaceId: "w1", panel: "agent.chat", state: { conversationId: "conv-9" } }, "w1");
    expect(openTarget).not.toHaveBeenCalled();
    expect(openPanel).toHaveBeenCalledWith("platform", { type: "agent.chat", state: { conversationId: "conv-9" } });
    expect(activate).toHaveBeenCalledWith(openedRef);

    await expect(
      navigateNotificationPanel(kernel, { workspaceId: "other", panel: "chart.main", state: { objectId: "chart:c2" } }, "w1"),
    ).rejects.toThrow("another workspace");
  });

  it("calls acceptTarget on an existing panel matched via openTargets so multi-pane panels focus the target pane without duplicating", async () => {
    const kernel = new FrontendKernel();
    const chartDef = definition("chart", { panels: { main: { title: "Chart", launcher: true } } });
    kernel.setDefinitions([chartDef]);

    const accepted: string[] = [];
    let activePane = "c1";
    await kernel.activate(chartDef, ctx => {
      ctx.panels.provide("main", () => ({
        acceptTarget: (objectId: string) => {
          accepted.push(objectId);
          const match = /^chart:(.+)$/.exec(objectId);
          if (!match || !["c1", "c2"].includes(match[1])) return false;
          activePane = match[1];
          return true;
        },
        dispose() {},
      }));
    });

    const opened: [string, Json][] = [];
    const shell: PanelShell = {
      open: async (type, state) => {
        opened.push([type, state]);
        return kernel.mountPanel(type, `p${opened.length}`, element(), state, () => undefined, () => undefined, {
          onTitleChange() {},
          onStateChange() {},
        }).ref;
      },
      activate: vi.fn(),
      close: vi.fn(async () => undefined),
      settings: vi.fn(),
    };
    kernel.shell = shell;

    const panelRef = await kernel.openPanel("platform", { type: "chart.main" });
    kernel.panels.get(panelRef.panelId)!.ctx.view.report({
      summary: "BTC · 1m",
      refs: {},
      openTargets: [
        { kind: "chart", key: "chart:c1", label: "BTC" },
        { kind: "chart", key: "chart:c2", label: "ETH" },
      ],
    });

    await navigateNotificationPanel(kernel, { workspaceId: "w1", panel: "chart.main", state: { objectId: "chart:c2" } }, "w1");
    expect(opened).toHaveLength(1);
    expect(accepted).toEqual(["chart:c2"]);
    expect(activePane).toBe("c2");
    expect(shell.activate).toHaveBeenCalledWith(panelRef);
  });

  it("falls through to another candidate panel when a stale openTargets match declines acceptTarget", async () => {
    const kernel = new FrontendKernel();
    const chartDef = definition("chart", { panels: { main: { title: "Chart", launcher: true } } });
    kernel.setDefinitions([chartDef]);

    const calls: string[] = [];
    await kernel.activate(chartDef, ctx => {
      ctx.panels.provide("main", (_root, panelCtx) => {
        const panelId = panelCtx.panelRef!.panelId;
        return {
          acceptTarget: (objectId: string) => {
            calls.push(`${panelId}:${objectId}`);
            return panelId === "p2";
          },
          dispose() {},
        };
      });
    });

    const opened: [string, Json][] = [];
    const shell: PanelShell = {
      open: async (type, state) => {
        opened.push([type, state]);
        return kernel.mountPanel(type, `p${opened.length}`, element(), state, () => undefined, () => undefined, {
          onTitleChange() {},
          onStateChange() {},
        }).ref;
      },
      activate: vi.fn(),
      close: vi.fn(async () => undefined),
      settings: vi.fn(),
    };
    kernel.shell = shell;

    const p1 = await kernel.openPanel("platform", { type: "chart.main" });
    const p2 = await kernel.openPanel("platform", { type: "chart.main" });
    // p1 still has a stale view report listing chart:c2, though its live acceptTarget returns false
    kernel.panels.get(p1.panelId)!.ctx.view.report({
      summary: "Stale",
      refs: {},
      openTargets: [{ kind: "chart", key: "chart:c2", label: "ETH" }],
    });

    const ref = await kernel.openTarget({ module: "chart", panelType: "main", objectId: "chart:c2" });
    expect(opened).toHaveLength(2);
    expect(calls).toEqual(["p1:chart:c2", "p2:chart:c2"]);
    expect(ref).toEqual(p2);
    expect(shell.activate).toHaveBeenCalledWith(p2);
  });

  it("dispatches talyx:settings-close when navigating from a notification", async () => {
    const dispatched: string[] = [];
    const originalWindow = (globalThis as { window?: unknown }).window;
    (globalThis as { window?: unknown }).window = {
      dispatchEvent: (event: Event) => {
        dispatched.push(event.type);
        return true;
      },
    };
    try {
      const shell = { activate: vi.fn() } as unknown as PanelShell;
      const kernel = {
        openTarget: vi.fn(async () => ({ panelId: "p1", mountId: "m1" })),
        openPanel: vi.fn(),
        shell,
      };
      await navigateNotificationPanel(kernel, { workspaceId: "w1", panel: "chart.main", state: { objectId: "chart:c1" } }, "w1");
      expect(dispatched).toEqual(["talyx:settings-close"]);
      expect(shell.activate).toHaveBeenCalledWith({ panelId: "p1", mountId: "m1" });
    } finally {
      if (originalWindow === undefined) delete (globalThis as { window?: unknown }).window;
      else (globalThis as { window?: unknown }).window = originalWindow;
    }
  });

  it("silently saves derived-only changes on close for saved workspaces without prompting, and skips when clean or unsaved", async () => {
    const base: WorkspaceState = {
      workspaceId: "w1",
      snapshotId: "snap-1",
      snapshotRevision: "r1",
      name: "Research",
      panels: [{ id: "p1", kind: "module:quant", title: "Quant" }],
      activePanelId: "p1",
      dockLayout: null,
      changes: 0,
      savedChanges: 0,
    };
    const save = vi.fn(async () => undefined);
    const makeDeps = (state: WorkspaceState, decisions: { decision: "allow" | "confirm" | "block" }[] = []) => ({
      workspaceId: "w1",
      current: () => state,
      prepareLeave: () => decisions,
      navigate: vi.fn(async () => undefined),
      save,
    });

    // Clean saved workspace -> no-op.
    await expect(answerFrameRequest({ workspaceAction: "save-derived" }, makeDeps(base))).resolves.toBe(false);
    expect(save).not.toHaveBeenCalled();

    // Derived-only change (browsing position) on saved workspace -> status=false (no prompt), save-derived saves silently.
    const derivedOnly = change(base, { activePanelId: "p1", panels: [{ id: "p1", kind: "module:quant", title: "Quant", state: { tab: "runs" } }] }, { derived: true });
    await expect(answerFrameRequest({ workspaceAction: "status" }, makeDeps(derivedOnly))).resolves.toBe(false);
    await expect(answerFrameRequest({ workspaceAction: "save-derived" }, makeDeps(derivedOnly))).resolves.toBe(true);
    expect(save).toHaveBeenCalledTimes(1);
    expect(save).toHaveBeenCalledWith(undefined, { silent: true });

    // Unsaved new workspace (snapshotId === null) -> never silently creates a snapshot.
    save.mockClear();
    const unsavedNew = change({ ...base, snapshotId: null, snapshotRevision: null }, { activePanelId: "p1" }, { derived: true });
    await expect(answerFrameRequest({ workspaceAction: "save-derived" }, makeDeps(unsavedNew))).resolves.toBe(false);
    expect(save).not.toHaveBeenCalled();

    // Workspace with real user edits or module confirm -> save-derived declines (respects explicit user decision).
    const userEdited = change(derivedOnly, { name: "Edited" });
    await expect(answerFrameRequest({ workspaceAction: "save-derived" }, makeDeps(userEdited))).resolves.toBe(false);
    await expect(answerFrameRequest({ workspaceAction: "save-derived" }, makeDeps(derivedOnly, [{ decision: "confirm" }]))).resolves.toBe(false);
    expect(save).not.toHaveBeenCalled();
  });

  it("handles generic openTarget and showToast frame requests inside the target workspace frame", async () => {
    const openTarget = vi.fn(async () => undefined);
    const showToast = vi.fn();
    const deps = {
      workspaceId: "w1",
      current: () => null,
      prepareLeave: () => [],
      navigate: vi.fn(async () => undefined),
      openTarget,
      showToast,
      save: vi.fn(async () => undefined),
    };

    const target = { module: "quant", panelType: "workspace", objectId: "object:str_42" };
    const notice = {
      message: "Install extra packages (xgboost) before running it.",
      actionLabel: "Open Packages",
      actionTarget: { module: "quant", panelType: "workspace", objectId: "packages" },
    };
    await expect(answerFrameRequest({ openTarget: target, showToast: notice }, deps)).resolves.toBe(false);
    expect(openTarget).toHaveBeenCalledWith(target);
    expect(showToast).toHaveBeenCalledWith(notice);

    openTarget.mockClear();
    showToast.mockClear();
    const errToast = { message: "Import failed: disk full", tone: "failed" as const };
    await expect(answerFrameRequest({ showToast: errToast }, deps)).resolves.toBe(false);
    expect(openTarget).not.toHaveBeenCalled();
    expect(showToast).toHaveBeenCalledWith(errToast);
  });
});
