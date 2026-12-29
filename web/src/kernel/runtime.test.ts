import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { PlatformRuntime } from "./runtime";
import { failure, type ModuleDefinition } from "@talyx/sdk";

/* Every module's frontend loads the same way, whoever made it: from the address its definition gives. */

beforeEach(() => { vi.stubGlobal("document", { createElement: () => ({}) }); });
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

const definition = (id: string, patch: Partial<ModuleDefinition> = {}, frontend: string | undefined = "frontend/module.tsx"): ModuleDefinition => ({
  id, name: id, version: "1.0.0", description: id, source: "installed", enabled: true, state: "ready", problem: null, pid: 1234,
  digest: `${id}-1`, assetBase: `data:text/javascript,`,
  manifest: { manifestVersion: 5, id, name: id, version: "1.0.0", entries: frontend ? { frontend } : {} },
  contract: { contractVersion: "1", module: id, actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
  ...patch,
});
/** A module whose frontend entry is this source: its address is the definition's assetBase plus its entry. */
const withSource = (id: string, source: string, patch: Partial<ModuleDefinition> = {}) =>
  definition(id, patch, encodeURIComponent(`${source}\n//`));

function runtimeWith(list: () => ModuleDefinition[]) {
  const runtime = new PlatformRuntime();
  const call = vi.spyOn(runtime.bridge, "call").mockImplementation(async () => list() as never);
  let changed: () => unknown = () => undefined;
  vi.spyOn(runtime.bridge, "subscribe").mockImplementation(async (_name, _params, callback) => { changed = callback as () => unknown; return { id: "s", close: async () => undefined }; });
  return { runtime, call, changed: () => changed() };
}

it("loads each running module's frontend from its definition's address and digest, with nothing known by name", async () => {
  const source = "export function activate(ctx) { globalThis.__activated = (globalThis.__activated ?? []).concat(ctx.moduleId); }";
  const list = [withSource("one", source), withSource("two", source), definition("headless", {}, undefined),
    withSource("off", source, { enabled: false }), withSource("down", source, { state: "failed", problem: "No module named x" })];
  const { runtime, call } = runtimeWith(() => list);
  await runtime.refresh();
  expect(call.mock.calls.map(([name]) => name)).toEqual(["platform.modules.definitions", "platform.modules.list"]);
  expect((globalThis as { __activated?: string[] }).__activated).toEqual(["one", "two"]);
  expect([...runtime.kernel.modules.keys()]).toEqual(["one", "two"]);
  expect(runtime.kernel.definitions.get("down")?.problem).toBe("No module named x");
});

it("a frontend without activate(ctx) is a fault of that module only", async () => {
  const { runtime } = runtimeWith(() => [withSource("bad", "export const x = 1;"), withSource("good", "export function activate() {}")]);
  await runtime.refresh();
  expect(runtime.faults.get("bad")).toMatch(/activate/);
  expect(runtime.kernel.modules.get("good")?.ready).toBe(true);
});

it("a module whose digest changed starts again; a disabled one stops", async () => {
  let list = [withSource("one", "export function activate() {}")];
  const { runtime, changed } = runtimeWith(() => list);
  await runtime.refresh();
  const first = runtime.kernel.modules.get("one");
  list = [{ ...list[0], digest: "one-2" }];
  await changed();
  expect(runtime.kernel.modules.get("one")).not.toBe(first);
  list = [{ ...list[0], enabled: false }];
  await changed();
  expect(runtime.kernel.modules.has("one")).toBe(false);
});

it("a refresh retired by a lost connection is quiet; other failures are reported", async () => {
  const { runtime, call, changed } = runtimeWith(() => []);
  const fault = vi.spyOn(runtime, "reportFault");
  await runtime.refresh();
  call.mockRejectedValueOnce(failure("connection_lost"));
  await changed(); expect(fault).not.toHaveBeenCalled();
  call.mockRejectedValueOnce(failure("invalid_output", "Invalid definitions"));
  await changed(); expect(fault).toHaveBeenCalledWith("platform", expect.objectContaining({ code: "invalid_output" }));
});

it("only a capture the user can fix is reported unavailable; any other capture failure is reported as it is", async () => {
  const runtime = new PlatformRuntime();
  vi.spyOn(runtime.kernel.panels, "get").mockReturnValue({ ref: { panelId: "p1" } } as never);
  const capture = vi.fn();
  vi.stubGlobal("window", { top: { talyxDesktop: { capturePanel: capture } } });
  const errorLog = vi.spyOn(console, "error").mockImplementation(() => undefined);
  const offScreen = Object.assign(new Error("Open the panel in the workspace window to capture it"), { name: "PanelNotCapturable" });
  capture.mockRejectedValueOnce(offScreen);
  await expect(runtime.bridge.windowActions.capture_panel({ panelId: "p1" }, { workspaceId: "W" } as never)).rejects.toMatchObject({ code: "unavailable" });
  // Cross-realm errors thrown from `window.top.talyxDesktop` fail `instanceof Error` in a workspace iframe.
  const crossRealmOffScreen = { name: "PanelNotCapturable", message: "The panel is hidden behind another tab" };
  expect(crossRealmOffScreen instanceof Error).toBe(false);
  capture.mockRejectedValueOnce(crossRealmOffScreen);
  await expect(runtime.bridge.windowActions.capture_panel({ panelId: "p1" }, { workspaceId: "W" } as never)).rejects.toMatchObject({
    code: "unavailable",
    message: "The panel is hidden behind another tab",
  });
  // Electron contextBridge clones rejected Errors with `name: "Error"`; the structured prefix is stripped cleanly.
  const contextBridgeCloned = new Error("PanelNotCapturable: The window changed size during capture");
  expect(contextBridgeCloned.name).toBe("Error");
  capture.mockRejectedValueOnce(contextBridgeCloned);
  await expect(runtime.bridge.windowActions.capture_panel({ panelId: "p1" }, { workspaceId: "W" } as never)).rejects.toMatchObject({
    code: "unavailable",
    message: "The window changed size during capture",
  });
  capture.mockRejectedValueOnce(new TypeError("desktop bridge internal fault"));
  await expect(runtime.bridge.windowActions.capture_panel({ panelId: "p1" }, { workspaceId: "W" } as never)).rejects.toBeInstanceOf(TypeError);
  expect(errorLog).toHaveBeenCalledOnce();
});
it("acknowledges a module stop only after the workspace's input guard completes", async () => {
  const runtime = new PlatformRuntime();
  const guard = vi.spyOn(runtime.kernel, "prepareStop").mockRejectedValueOnce(failure("conflict", "Still editing"));
  const request = { id: "editor", reason: "reload" };
  const caller = { origin: "module" as const, module: "platform" };
  await expect(runtime.bridge.windowActions.prepare_module_stop(request, caller)).rejects.toMatchObject({ code: "conflict" });
  guard.mockResolvedValueOnce(undefined);
  await expect(runtime.bridge.windowActions.prepare_module_stop(request, caller)).resolves.toEqual({});
  expect(guard).toHaveBeenCalledWith("editor", "reload");
});

it("wires capture_panel activate, arrange_panel, close_panel force, save_workspace, rename_workspace, and list_panels layout metadata", async () => {
  const runtime = new PlatformRuntime();
  const order: string[] = [];
  const capture = vi.fn(async () => {
    order.push("capture");
    return { path: "C:/tmp/p1.png", bytes: 12, sha256: "abc" };
  });
  vi.stubGlobal("window", { top: { talyxDesktop: { capturePanel: capture } } });

  const ref = { sessionId: "s1", panelId: "p1", mountId: "m1" };
  runtime.kernel.panels.set("p1", {
    type: "chart.main",
    ref,
    scope: { disposed: false },
    ctx: { initialState: null },
    instance: { dispose: () => undefined },
    prepareDispose: () => undefined,
    focusedAt: 1,
    active: { get: () => true },
    visible: { get: () => true },
  } as never);
  const closeSpy = vi.fn(async () => undefined);
  const arrangeSpy = vi.fn();
  const saveSpy = vi.fn(async (name?: string) => ({
    snapshotId: "snap-1", workspaceId: "W", name: name ?? "Desk", savedAt: "2026-01-01T00:00:00Z", revision: "rev-1",
  }));
  const renameSpy = vi.fn(async (name: string) => ({ workspaceId: "W", name }));
  runtime.kernel.shell = {
    open: vi.fn(),
    activate: () => { order.push("activate"); },
    close: closeSpy,
    settings: vi.fn(),
    panelLayout: () => ({ groupId: "g-1", rect: { x: 0, y: 0, w: 0.5, h: 1 }, maximized: false }),
    arrange: arrangeSpy,
    saveWorkspace: saveSpy,
    renameWorkspace: renameSpy,
  };

  const listed = runtime.bridge.windowActions.list_panels({}, { origin: "ai", module: null }) as { panels: Array<Record<string, unknown>> };
  expect(listed.panels).toEqual([expect.objectContaining({
    panelId: "p1",
    type: "chart.main",
    title: "chart.main",
    groupId: "g-1",
    rect: { x: 0, y: 0, w: 0.5, h: 1 },
    maximized: false,
  })]);

  await runtime.bridge.windowActions.capture_panel({ panelId: "p1", activate: true }, { workspaceId: "W" } as never);
  expect(order).toEqual(["activate", "capture"]);

  const arranged = runtime.bridge.windowActions.arrange_panel({ panelId: "p1", op: "resize", ratio: 0.6 }, { origin: "ai", module: null });
  expect(arrangeSpy).toHaveBeenCalledWith({ panelId: "p1", op: "resize", ratio: 0.6 });
  expect(arranged).toMatchObject({ panelId: "p1", groupId: "g-1", maximized: false });

  await runtime.bridge.windowActions.close_panel({ panelId: "p1", force: true }, { origin: "ai", module: null });
  expect(closeSpy).toHaveBeenCalledWith(ref, { force: true });

  await expect(runtime.bridge.windowActions.save_workspace({ name: "Alpha" }, { origin: "ai", module: null }))
    .resolves.toMatchObject({ snapshotId: "snap-1", name: "Alpha" });
  expect(saveSpy).toHaveBeenCalledWith("Alpha");

  await expect(runtime.bridge.windowActions.rename_workspace({ name: "Beta" }, { origin: "ai", module: null }))
    .resolves.toEqual({ workspaceId: "W", name: "Beta" });
  expect(renameSpy).toHaveBeenCalledWith("Beta");
});

it("retry reloads stopped, failed, and missing modules, enables disabled ones, and only refreshes frontend when backend is ready or starting", async () => {
  const source = "export function activate() {}";
  let list: ModuleDefinition[] = [
    withSource("stoppedMod", source, { enabled: true, state: "stopped", problem: "Exited" }),
    withSource("failedMod", source, { enabled: true, state: "failed", problem: "Crash" }),
    withSource("disabledMod", source, { enabled: false, state: "stopped" }),
    withSource("startingMod", source, { enabled: true, state: "starting" }),
    withSource("readyMod", source, { enabled: true, state: "ready" }),
  ];
  const runtime = new PlatformRuntime();
  const actions: Array<{ name: string; input: unknown }> = [];
  vi.spyOn(runtime.bridge, "call").mockImplementation(async (name, input) => {
    actions.push({ name, input });
    if (name === "platform.modules.reload") {
      const id = (input as { id: string }).id;
      list = list.some(item => item.id === id)
        ? list.map(item => (item.id === id ? { ...item, state: "ready", problem: null } : item))
        : [...list, withSource(id, source, { enabled: true, state: "ready" })];
      return {} as never;
    }
    if (name === "platform.modules.enable") {
      const id = (input as { id: string }).id;
      list = list.map(item => (item.id === id ? { ...item, enabled: true, state: "ready", problem: null } : item));
      return {} as never;
    }
    return list as never;
  });
  vi.spyOn(runtime.bridge, "subscribe").mockImplementation(async () => ({ id: "s", close: async () => undefined }));

  await runtime.refresh();
  expect(runtime.kernel.modules.has("stoppedMod")).toBe(false);
  expect(runtime.kernel.modules.has("failedMod")).toBe(false);
  expect(runtime.kernel.modules.has("disabledMod")).toBe(false);
  expect(runtime.kernel.modules.has("startingMod")).toBe(true);
  expect(runtime.kernel.modules.has("readyMod")).toBe(true);

  actions.length = 0;
  await runtime.retry("stoppedMod");
  expect(actions.filter(a => a.name.startsWith("platform.modules.") && a.name !== "platform.modules.definitions" && a.name !== "platform.modules.list"))
    .toEqual([{ name: "platform.modules.reload", input: { id: "stoppedMod" } }]);
  expect(runtime.kernel.modules.get("stoppedMod")?.ready).toBe(true);

  actions.length = 0;
  await runtime.retry("failedMod");
  expect(actions.filter(a => a.name.startsWith("platform.modules.") && a.name !== "platform.modules.definitions" && a.name !== "platform.modules.list"))
    .toEqual([{ name: "platform.modules.reload", input: { id: "failedMod" } }]);
  expect(runtime.kernel.modules.get("failedMod")?.ready).toBe(true);

  actions.length = 0;
  await runtime.retry("disabledMod");
  expect(actions.filter(a => a.name.startsWith("platform.modules.") && a.name !== "platform.modules.definitions" && a.name !== "platform.modules.list"))
    .toEqual([{ name: "platform.modules.enable", input: { id: "disabledMod" } }]);
  expect(runtime.kernel.modules.get("disabledMod")?.ready).toBe(true);

  actions.length = 0;
  await runtime.retry("missingMod");
  expect(actions.filter(a => a.name.startsWith("platform.modules.") && a.name !== "platform.modules.definitions" && a.name !== "platform.modules.list"))
    .toEqual([{ name: "platform.modules.reload", input: { id: "missingMod" } }]);
  expect(runtime.kernel.modules.get("missingMod")?.ready).toBe(true);

  const prevStarting = runtime.kernel.modules.get("startingMod");
  actions.length = 0;
  await runtime.retry("startingMod");
  expect(actions.filter(a => a.name.startsWith("platform.modules.") && a.name !== "platform.modules.definitions" && a.name !== "platform.modules.list"))
    .toEqual([]);
  expect(runtime.kernel.modules.get("startingMod")).not.toBe(prevStarting);
  expect(runtime.kernel.modules.get("startingMod")?.ready).toBe(true);

  const prevReady = runtime.kernel.modules.get("readyMod");
  actions.length = 0;
  await runtime.retry("readyMod");
  expect(actions.filter(a => a.name.startsWith("platform.modules.") && a.name !== "platform.modules.definitions" && a.name !== "platform.modules.list"))
    .toEqual([]);
  expect(runtime.kernel.modules.get("readyMod")).not.toBe(prevReady);
  expect(runtime.kernel.modules.get("readyMod")?.ready).toBe(true);
});
