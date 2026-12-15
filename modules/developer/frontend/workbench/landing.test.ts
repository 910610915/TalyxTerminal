import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { reloadLocalModule } from "./api";
import { shouldStartInEditor } from "./DeveloperWorkbench";

describe("Developer conditional default landing", () => {
  it("lands on home for a fresh blank panel with no saved state or openTarget", () => {
    expect(shouldStartInEditor(null, null)).toBe(false);
    expect(shouldStartInEditor({}, null)).toBe(false);
    expect(shouldStartInEditor({ activeProjectId: null, sources: [], activeSource: null }, undefined)).toBe(false);
  });

  it("lands directly in editor when restoring saved project, tabs, activeSource, or checkpoint", () => {
    expect(shouldStartInEditor({ activeProjectId: "proj-1" }, null)).toBe(true);
    expect(shouldStartInEditor({ sources: [{ kind: "file", uri: "file:///a.py" }] }, null)).toBe(true);
    expect(shouldStartInEditor({ activeSource: { kind: "file", uri: "file:///a.py" } }, null)).toBe(true);
    expect(shouldStartInEditor({ checkpoint: { checkpointId: "cp-1", digest: "abc" } }, null)).toBe(true);
  });

  it("lands directly in editor when opened via file: or folder: openTarget", () => {
    expect(shouldStartInEditor({}, "file:file:///D:/work/app.py")).toBe(true);
    expect(shouldStartInEditor({ view: "home" }, "file:file:///D:/work/app.py")).toBe(true);
    expect(shouldStartInEditor({ view: "home" }, "folder:D:/work/project")).toBe(true);
  });

  it("respects explicit persisted view when no file/folder openTarget overrides it", () => {
    expect(shouldStartInEditor({ view: "home", activeProjectId: "proj-1" }, null)).toBe(false);
    expect(shouldStartInEditor({ view: "editor" }, null)).toBe(true);
  });
});

describe("reloadLocalModule", () => {
  function fakeCtx(callImpl: (cap: string, input: unknown) => Promise<unknown>): ModuleContext {
    return { actions: { call: callImpl } } as unknown as ModuleContext;
  }

  it("regenerates contract and upgrades from source folder when project lives outside installed-modules/", async () => {
    const calls: Array<[string, unknown]> = [];
    const ctx = fakeCtx(vi.fn(async (cap: string, input: unknown) => {
      calls.push([cap, input]);
      if (cap === "platform.modules.upgrade") return { id: "my_mod", state: "ready", enabled: true, source: "installed" };
      return { moduleId: "my_mod" };
    }));
    const state = await reloadLocalModule(ctx, {
      moduleId: "my_mod",
      directory: "D:/dev/my_mod",
      installedInModulesDir: false,
      runtimeSource: "installed",
    });
    expect(state.state).toBe("ready");
    expect(calls).toEqual([
      ["platform.modules.generate_contract", { path: "D:/dev/my_mod" }],
      ["platform.modules.upgrade", { path: "D:/dev/my_mod", sourceKind: "local", allowDowngrade: true, expectedId: "my_mod" }],
    ]);
  });

  it("calls platform.modules.reload directly when project is inside installed-modules/ or official", async () => {
    const calls: Array<[string, unknown]> = [];
    const ctx = fakeCtx(vi.fn(async (cap: string, input: unknown) => {
      calls.push([cap, input]);
      return { id: "my_mod", state: "ready", enabled: true, source: "installed" };
    }));
    await reloadLocalModule(ctx, {
      moduleId: "my_mod",
      directory: "C:/Talyx/user/installed-modules/my_mod",
      installedInModulesDir: true,
      runtimeSource: "installed",
    });
    await reloadLocalModule(ctx, {
      moduleId: "market",
      directory: "C:/Talyx/modules/market",
      installedInModulesDir: false,
      runtimeSource: "official",
    });
    expect(calls).toEqual([
      ["platform.modules.reload", { id: "my_mod" }],
      ["platform.modules.reload", { id: "market" }],
    ]);
  });
});
