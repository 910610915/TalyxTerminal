import { describe, expect, it } from "vitest";
import { txIconNames, type ModuleDefinition } from "@talyx/sdk";

import { platformRuntime } from "../kernel/runtime";
import { readModules, workspacesUsing, type ModuleEntry } from "./communityData";
import { filterAndSortInstalledModules, pinLockReason } from "./CommunityInstalled";
import { declaredModuleIcon } from "./ModuleIcon";
import { resolvePreview } from "./modulePreview";
import { computeEffectivePinned } from "./pinnedModules";
import { groupPaneTiles, visiblePaneTabs } from "./SynthesizedWorkspacePreview";

const manifests = import.meta.glob<{ manifestVersion: number; id?: string; preview?: string; previewLight?: string; panels?: Record<string, { icon?: string }> }>(
  "../../../modules/*/talyx.module.json",
  { eager: true, import: "default" },
);

const definition = (
  id: string,
  panelIcon: string | null,
  extra?: Partial<Pick<ModuleDefinition, "source" | "enabled" | "assetBase">> & {
    actions?: ModuleDefinition["contract"]["actions"];
    launcher?: boolean;
    preview?: string | null;
    previewLight?: string | null;
  },
): ModuleDefinition => ({
  id, name: id, version: "1.0.0", description: id, source: extra?.source ?? "installed", enabled: extra?.enabled ?? true,
  state: "ready", problem: null, pid: 1234, digest: id, assetBase: extra?.assetBase ?? `/api/modules/${id}/files/${id}/`,
  manifest: {
    manifestVersion: 5, id, name: id, version: "1.0.0", entries: {},
    preview: extra?.preview ?? null,
    previewLight: extra?.previewLight ?? null,
    panels: extra?.launcher === false ? {} : { main: { title: id, launcher: true, ...(panelIcon ? { icon: panelIcon } : {}) } },
  },
  contract: {
    contractVersion: "1", module: id,
    actions: extra?.actions ?? {},
    streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {},
  },
});

describe("module icons", () => {
  it("are the monochrome icon the module's panel declares", () => {
    platformRuntime().kernel.setDefinitions([definition("plain", "chart"), definition("undeclared", null)]);
    expect(declaredModuleIcon("plain")).toBe("chart");
    expect(declaredModuleIcon("module:undeclared")).toBe("blocks");
    platformRuntime().kernel.setDefinitions([]);
  });

  it("declared by each official module are in the component library", () => {
    const declared = Object.entries(manifests).flatMap(([path, manifest]) =>
      manifest.manifestVersion === 5
        ? Object.values(manifest.panels ?? {}).map(panel => [manifest.id ?? path, panel.icon] as const)
        : [],
    );
    expect(declared.length).toBeGreaterThan(0);
    for (const [id, icon] of declared) expect(txIconNames, `${id} declares ${icon}`).toContain(icon);
  });

  it("all official modules declare dual-theme preview images", () => {
    const officialManifests = Object.values(manifests).filter(m => m.manifestVersion === 5);
    expect(officialManifests.length).toBeGreaterThanOrEqual(5);
    for (const manifest of officialManifests) {
      expect(manifest.preview, `${manifest.id} preview`).toBe("frontend/preview.webp");
      expect(manifest.previewLight, `${manifest.id} previewLight`).toBe("frontend/preview-light.webp");
    }
  });
});

describe("Installed", () => {
  const tile = (module: string, x = 0, w = 1) => ({ module, x, y: 0, w, h: 1 });

  it("counts the saved workspaces whose layout has a panel of the module", () => {
    const saved = [
      { summary: { tiles: [tile("chart", 0, .5), tile("notes", .5, .5)] } },
      { summary: { tiles: [tile("notes"), tile("notes")] } },
      { summary: { tiles: [tile("chart")] } },
      { summary: null },
      {},
    ];
    expect(workspacesUsing(saved, "notes")).toBe(2);
    expect(workspacesUsing(saved, "chart")).toBe(2);
    expect(workspacesUsing(saved, "agent")).toBe(0);
  });

  it("filters callers=['user'] actions out of Installed AI capabilities", () => {
    platformRuntime().kernel.setDefinitions([
      definition("demo", "chart", {
        actions: {
          ai_visible: { description: "Visible to AI", effects: ["read"], task: false, input: {}, output: {} },
          both_visible: { description: "Visible to AI and user", effects: ["read"], task: false, callers: ["ai", "user"], input: {}, output: {} },
          user_only: { description: "User only action", effects: ["write"], task: false, callers: ["user"], input: {}, output: {} },
        },
      }),
    ]);
    const entries = readModules([{
      id: "demo", name: "Demo", version: "1.0.0", description: "Demo desc",
      source: "official", enabled: true, state: "ready", problem: null, pid: 1,
    }]);
    expect(entries).toHaveLength(1);
    expect(entries[0].actions.map(a => a.name)).toEqual(["demo.ai_visible", "demo.both_visible"]);
    expect(entries[0].hasLauncher).toBe(true);
    platformRuntime().kernel.setDefinitions([]);
  });

  it("computes default and sanitized pinned modules without hardcoded module IDs", () => {
    const candidates = [
      { id: "z_ext", name: "Z Ext", official: false },
      { id: "b_off", name: "Beta", official: true },
      { id: "a_off", name: "Alpha", official: true },
      { id: "a_ext", name: "A Ext", official: false },
    ];
    expect(computeEffectivePinned(null, candidates)).toEqual(["a_off", "b_off", "a_ext", "z_ext"]);
    expect(computeEffectivePinned([], candidates)).toEqual([]);
    expect(computeEffectivePinned(["z_ext", "stale_id", "z_ext", "a_off"], candidates)).toEqual(["z_ext", "a_off"]);
  });

  it("resolves dark/light preview URLs and flags dark-only covers", () => {
    expect(resolvePreview("/base/", "frontend/dark.webp", "frontend/light.webp", false)).toEqual({ src: "/base/frontend/dark.webp", darkOnly: false });
    expect(resolvePreview("/base/", "frontend/dark.webp", "frontend/light.webp", true)).toEqual({ src: "/base/frontend/light.webp", darkOnly: false });
    expect(resolvePreview("/base/", "frontend/dark.webp", null, true)).toEqual({ src: "/base/frontend/dark.webp", darkOnly: true });
    expect(resolvePreview("/base/", null, null, true)).toEqual({ src: null, darkOnly: false });
  });

  it("filters, sorts, and ignores active filters during editPinned mode with locked order", () => {
    const makeEntry = (id: string, patch: Partial<ModuleEntry> = {}): ModuleEntry => ({
      id, name: id, summary: "", version: "1.0.0", author: null, homepage: null, repository: null,
      minPlatformVersion: null, assetBase: "", preview: null, previewLight: null, official: true,
      readable: true, enabled: true, state: "running", reason: null, panels: [id], hasLauncher: true,
      actions: [], settings: null, requires: [], dependents: [], sourceInfo: null, ...patch,
    });
    const list = [
      makeEntry("alpha", { official: true, state: "running" }),
      makeEntry("beta", { official: false, state: "failed" }),
      makeEntry("gamma", { official: false, state: "disabled", enabled: false }),
      makeEntry("delta", { official: false, state: "running", sourceInfo: { moduleId: "delta", sourceType: "github", hasUpdate: true, latestVersion: "2.0.0" } as ModuleEntry["sourceInfo"] }),
    ];
    const pinnedSet = new Set(["alpha"]);

    // Default sort: failed -> update -> pinned -> running -> starting -> disabled
    expect(filterAndSortInstalledModules(list, {
      query: "", sourceFilter: "all", statusFilter: "all", sort: "default", pinnedSet, editPinned: false, editOrder: null,
    }).map(m => m.id)).toEqual(["beta", "delta", "alpha", "gamma"]);

    // Attention filter shows failed + hasUpdate only
    expect(filterAndSortInstalledModules(list, {
      query: "", sourceFilter: "all", statusFilter: "attention", sort: "name", pinnedSet, editPinned: false, editOrder: null,
    }).map(m => m.id)).toEqual(["beta", "delta"]);

    // Edit pinned mode ignores query/source/status filters and preserves locked order
    expect(filterAndSortInstalledModules(list, {
      query: "nonexistent", sourceFilter: "official", statusFilter: "disabled", sort: "name",
      pinnedSet, editPinned: true, editOrder: ["gamma", "alpha", "delta", "beta"],
    }).map(m => m.id)).toEqual(["gamma", "alpha", "delta", "beta"]);
  });

  it("enforces pin lock reasons for non-launcher, disabled, unreadable, and cap-10 modules", () => {
    expect(pinLockReason({ readable: false, hasLauncher: true, state: "running" }, false, 1)).toBeTruthy();
    expect(pinLockReason({ readable: true, hasLauncher: false, state: "running" }, false, 1)).toBeTruthy();
    expect(pinLockReason({ readable: true, hasLauncher: true, state: "disabled" }, false, 1)).toBeTruthy();
    expect(pinLockReason({ readable: true, hasLauncher: true, state: "running" }, false, 10)).toBeTruthy();
    // Already pinned item can always be unpinned even when count === 10
    expect(pinLockReason({ readable: true, hasLauncher: true, state: "running" }, true, 10)).toBeNull();
  });

  it("groups stacked workspace tiles and collapses overflowing miniature tabs into +N", () => {
    const panes = groupPaneTiles([
      { module: "market", x: 0, y: 0, w: 0.5, h: 1 },
      { module: "chart", x: 0, y: 0, w: 0.5, h: 1 },
      { module: "quant", x: 0.5, y: 0, w: 0.5, h: 1 },
    ]);
    expect(panes).toHaveLength(2);
    expect(panes[0].active).toBe("chart");
    expect(panes[0].stack).toEqual(["market", "chart"]);

    const narrow = visiblePaneTabs(["chart", "market", "quant", "developer", "agent"], 0.25, id => id);
    expect(narrow.shown[0]).toBe("chart");
    expect(narrow.shown.length + narrow.overflow).toBe(5);
    expect(narrow.overflow).toBeGreaterThan(0);
  });
});
