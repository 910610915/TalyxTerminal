import { afterEach, describe, expect, it, vi } from "vitest";
import type { WorkspaceState } from "./workspaceChanges";
import { savedWhen } from "./workspaceSummary";

const { mockPlatform } = vi.hoisted(() => ({
  mockPlatform: {
    "workspace.load": vi.fn(),
    "workspace.save": vi.fn(),
    "workspace.rename": vi.fn(),
  },
}));

vi.mock("../kernel/runtime", () => ({
  platformRuntime: () => ({ platform: mockPlatform }),
}));

import { composeWorkspace, renameSavedWorkspace, restoreWorkspace } from "./workspacePersistence";

afterEach(() => {
  mockPlatform["workspace.load"].mockReset();
  mockPlatform["workspace.save"].mockReset();
  mockPlatform["workspace.rename"].mockReset();
});

const envelope = (state: unknown) => ({ linkageVersion: 1, panelType: "gone.main", stateVersion: 1, state });
const workspace = (): WorkspaceState => ({
  workspaceId: "ctx", snapshotId: null, snapshotRevision: null, name: "Desk", activePanelId: "b", dockLayout: null, changes: 0, savedChanges: 0,
  panels: [
    { id: "a", kind: "module:gone", title: "Uninstalled", state: envelope({ kept: true }) },
    { id: "b", kind: "module:chart", title: "Chart", state: envelope({ symbol: "US:AAPL" }) },
  ],
});

describe("a saved workspace keeps every panel", () => {
  it("writes a mounted panel's current state, and an unmounted one's (its module not installed) as it was", () => {
    const saved = composeWorkspace(workspace(), null, id => id === "b" ? envelope({ symbol: "US:MSFT" }) : undefined);
    const restored = restoreWorkspace(JSON.parse(JSON.stringify(saved)));
    expect(restored.panels.map(panel => [panel.id, panel.kind, panel.title, panel.state])).toEqual([
      ["a", "module:gone", "Uninstalled", envelope({ kept: true })],
      ["b", "module:chart", "Chart", envelope({ symbol: "US:MSFT" })],
    ]);
    expect(restored.activePanelId).toBe("b");
  });

  it("renameSavedWorkspace delegates directly to platform.workspace.rename without transferring layout JSON", async () => {
    mockPlatform["workspace.rename"].mockResolvedValueOnce({
      snapshotId: "snap-1", workspaceId: "ws-1", name: "New Name", savedAt: "2026-01-02T00:00:00Z", revision: "rev-2",
    });

    const receipt = await renameSavedWorkspace({ snapshotId: "snap-1", expectedRevision: "rev-1", name: "  New Name  " });
    expect(receipt).toMatchObject({ snapshotId: "snap-1", workspaceId: "ws-1", name: "New Name", revision: "rev-2" });
    expect(mockPlatform["workspace.rename"]).toHaveBeenCalledWith({
      name: "New Name",
      snapshotId: "snap-1",
      expectedRevision: "rev-1",
    });
    expect(mockPlatform["workspace.load"]).not.toHaveBeenCalled();
    expect(mockPlatform["workspace.save"]).not.toHaveBeenCalled();

    mockPlatform["workspace.rename"].mockRejectedValueOnce(new Error("A saved workspace is already called Taken"));
    await expect(renameSavedWorkspace({ snapshotId: "snap-1", expectedRevision: "rev-2", name: "Taken" }))
      .rejects.toThrow("A saved workspace is already called Taken");
  });

  it("formats recent savedAt as 'just now'", () => {
    expect(savedWhen(new Date().toISOString()).label).toBe("just now");
  });
});
