import { describe, expect, it } from "vitest";
import { txIconNames, type ModuleDefinition } from "@talyx/sdk";

import { platformRuntime } from "../kernel/runtime";
import { workspacesUsing } from "./communityData";
import { declaredModuleIcon } from "./ModuleIcon";

const manifests = import.meta.glob<{ manifestVersion: number; id?: string; panels?: Record<string, { icon?: string }> }>(
  "../../../modules/*/talyx.module.json",
  { eager: true, import: "default" },
);

const definition = (id: string, panelIcon: string | null): ModuleDefinition => ({
  id, name: id, version: "1.0.0", description: id, source: "installed", enabled: true, state: "ready", problem: null, pid: 1234, digest: id, assetBase: "",
  manifest: { manifestVersion: 5, id, name: id, version: "1.0.0", entries: {}, panels: { main: { title: id, ...(panelIcon ? { icon: panelIcon } : {}) } } },
  contract: { contractVersion: "1", module: id, actions: {}, streams: {}, events: {}, extensionPoints: {}, settings: {}, $defs: {} },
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
});
