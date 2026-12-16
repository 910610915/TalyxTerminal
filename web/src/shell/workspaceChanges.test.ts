import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { chromium } from "playwright";
import { describe, expect, it, vi } from "vitest";
import { WorkspaceContextRuntime } from "../runtime/workspaceContext";
import { change, followSaved, hasDerivedChanges, rolledBackKey, savedAt, saveWorkspace, undoFailedOpen, unsaved, type WorkspaceState } from "./workspaceChanges";

const panel = (id: string) => ({ id, kind: "module:chart", title: id, state: { linkageVersion: 1, panelType: "chart.chart", stateVersion: 1, state: null } });
const opened = (): WorkspaceState => ({
  workspaceId: "ctx-1", snapshotId: "ws-1", snapshotRevision: "r1", name: "Desk",
  panels: [panel("a")], activePanelId: "a", dockLayout: null,
  changes: 0, savedChanges: 0,
});

describe("unsaved is one rising count of the user's changes", () => {
  it("a user's change leaves the workspace unsaved; a derived one is kept, tracked by hasDerivedChanges, and cleared on save", () => {
    const initial = opened();
    expect(hasDerivedChanges(initial)).toBe(false);
    const looked = change(initial, { activePanelId: "a", panels: [{ ...panel("a"), state: "scrolled" }] }, { derived: true });
    expect(unsaved(looked)).toBe(false);
    expect(hasDerivedChanges(looked)).toBe(true);
    expect(looked.panels[0].state).toBe("scrolled");
    const saved = savedAt(looked, looked.changes, { snapshotId: "ws-1", revision: "r2" }, looked.derivedChanges);
    expect(unsaved(saved)).toBe(false);
    expect(hasDerivedChanges(saved)).toBe(false);
    // External rename/save via followSaved must not mark derived changes dirty.
    const followed = followSaved(saved, { kind: "saved", snapshotId: "ws-1", name: "Renamed", revision: "r3" });
    expect(hasDerivedChanges(followed)).toBe(false);
    expect(unsaved(change(looked, { name: "Desk 2" }))).toBe(true);
  });

  it("a save settles only the changes it captured; one made while it ran stays unsaved", () => {
    const edited = change(opened(), { panels: [panel("a"), panel("b")] });
    const captured = edited.changes;
    const during = change(edited, { name: "Renamed while saving" });
    const settled = savedAt(during, captured, { snapshotId: "ws-1", revision: "r2" });
    expect(settled.snapshotRevision).toBe("r2");
    expect(unsaved(settled)).toBe(true);
    expect(unsaved(savedAt(edited, captured, { snapshotId: "ws-1", revision: "r2" }))).toBe(false);
  });

  it("a panel that failed to open takes back only its own change", () => {
    const before = opened();
    const withPanel = change(before, { panels: [panel("a"), panel("x")], activePanelId: "x" });
    const undone = undoFailedOpen(withPanel, before, "x");
    expect(undone.panels.map(item => item.id)).toEqual(["a"]);
    expect(undone.activePanelId).toBe("a");
    expect(unsaved(undone)).toBe(false);
    const renamedMeanwhile = change(withPanel, { name: "Other" });
    expect(unsaved(undoFailedOpen(renamedMeanwhile, before, "x"))).toBe(true);
  });
});

describe("the window keeps the saved state the platform wrote", () => {
  const holder = (initial: WorkspaceState) => {
    let state = initial;
    return { commit: (update: (latest: WorkspaceState) => WorkspaceState) => { state = update(state); }, get: () => state };
  };

  it("a module failing after the platform wrote leaves the workspace unsaved, and Save again goes over what was written", async () => {
    const window = holder(change(opened(), { name: "Desk 2" }));
    const writes: Array<{ snapshotId: string | null; revision: string | null }> = [];
    const write = (n: number) => async () => {
      writes.push({ snapshotId: window.get().snapshotId, revision: window.get().snapshotRevision });
      return { snapshotId: "ws-1", revision: `r${n}` };
    };
    await expect(saveWorkspace(window.commit, window.get().changes, write(2), async () => { throw new Error("conflict"); })).rejects.toThrow("conflict");
    expect(window.get().snapshotRevision).toBe("r2");
    expect(unsaved(window.get())).toBe(true);
    await saveWorkspace(window.commit, window.get().changes, write(3), async () => {});
    expect(writes).toEqual([{ snapshotId: "ws-1", revision: "r1" }, { snapshotId: "ws-1", revision: "r2" }]);
    expect(unsaved(window.get())).toBe(false);
  });

  it("follows a rename from another window without counting it as a change", () => {
    const renamed = followSaved(opened(), { kind: "saved", snapshotId: "ws-1", name: "Renamed", revision: "r9" });
    expect([renamed.name, renamed.snapshotRevision, unsaved(renamed)]).toEqual(["Renamed", "r9", false]);
    expect(followSaved(renamed, { kind: "saved", snapshotId: "ws-1", name: "Renamed", revision: "r9" })).toBe(renamed);
  });

  it("rolls back snapshot metadata on module onSaved failure while keeping workspace unsaved", async () => {
    let state = change({ ...opened(), lastSavedAt: "2026-01-01T00:00:00Z" }, { name: "Desk Draft" });
    const commit = (update: (latest: WorkspaceState) => WorkspaceState) => { state = update(state); };
    const rollback = vi.fn(async () => ({ snapshotId: "ws-1", revision: "r1", savedAt: "2026-01-01T00:00:00Z" }));

    await expect(saveWorkspace(
      commit,
      state.changes,
      async () => ({ snapshotId: "ws-1", revision: "r2", savedAt: "2026-01-02T00:00:00Z" }),
      async () => { throw new Error("module persistence failed"); },
      rollback,
    )).rejects.toThrow("module persistence failed");

    expect(rollback).toHaveBeenCalledWith({ snapshotId: "ws-1", revision: "r2", savedAt: "2026-01-02T00:00:00Z" });
    expect(state.snapshotRevision).toBe("r1");
    expect(state.lastSavedAt).toBe("2026-01-01T00:00:00Z");
    expect(unsaved(state)).toBe(true);
    expect(followSaved(state, { kind: "saved", snapshotId: "ws-1", name: "Desk", revision: "r1" }).name).toBe("Desk Draft");

    let fresh: WorkspaceState = { ...opened(), snapshotId: null, snapshotRevision: null, lastSavedAt: null, changes: 1, savedChanges: 0 };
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

    state = followSaved(state, { kind: "saved", snapshotId: "snap-del", name: "Scratch", revision: "rev-1", savedAt: "2026-01-01T00:00:00Z" }, rolledBack);
    expect(state.snapshotId).toBeNull();
    expect(state.snapshotRevision).toBeNull();

    state = followSaved(state, { kind: "saved", snapshotId: null, name: "Scratch", revision: null, savedAt: null }, rolledBack);
    expect(state.snapshotId).toBeNull();
    expect(state.snapshotRevision).toBeNull();
  });

  it("handles panel.state === null without throwing TypeError and runs all modules even when one fails", async () => {
    const ctx = new WorkspaceContextRuntime();
    const savedBy: string[] = [];
    ctx.onSaved("alpha", async payload => {
      savedBy.push(`alpha:${JSON.stringify(payload.panels)}`);
    });
    ctx.onSaved("beta", async () => {
      throw new Error("disk full");
    });
    ctx.onSaved("gamma", async () => {
      savedBy.push("gamma:ok");
    });

    let state: WorkspaceState = {
      workspaceId: "ws-1",
      snapshotId: "snap-1",
      snapshotRevision: "r1",
      name: "Research",
      panels: [{ id: "p1", kind: "module:alpha", title: "Alpha", state: null }],
      activePanelId: "p1",
      dockLayout: null,
      changes: 1,
      savedChanges: 0,
    };
    const commit = (update: (latest: WorkspaceState) => WorkspaceState) => { state = update(state); };

    await expect(
      saveWorkspace(
        commit,
        state.changes,
        async () => ({ snapshotId: "snap-1", revision: "r2" }),
        receipt =>
          ctx.saved(
            {
              workspaceId: state.workspaceId,
              snapshotId: receipt.snapshotId,
              panels: [
                { kind: "module:alpha", state: null },
                { kind: "module:beta", state: { state: { dirty: true } } },
              ],
            },
            owner => owner.toUpperCase(),
          ),
      ),
    ).rejects.toThrow("BETA: disk full");

    expect(savedBy).toEqual(["alpha:[null]", "gamma:ok"]);
    expect(state.snapshotRevision).toBe("r2");
    expect(unsaved(state)).toBe(true);
  });
});


it("recovers unsaved workspaces once and commits all their drafts together in browser storage", async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    const origin = "http://127.0.0.1:5249";
    const bundle = await build({
      entryPoints: [fileURLToPath(new URL("./workspaceChanges.ts", import.meta.url))],
      alias: { "@talyx/sdk": fileURLToPath(new URL("../../../sdk/ui/src/i18n.ts", import.meta.url)) },
      nodePaths: [fileURLToPath(new URL("../../node_modules", import.meta.url))],
      bundle: true, write: false, format: "iife", globalName: "recovery",
    });
    await page.route(origin + "/", route => route.fulfill({ contentType: "text/html", body: "<title>Recovery</title>" }));
    await page.goto(origin);
    await page.addScriptTag({ content: bundle.outputFiles[0].text });
    const states = [change(opened(), { name: "Uncommitted" }), { ...opened(), workspaceId: "other" }];
    const result = await page.evaluate(async states => {
      const { stashUnsaved, takeStash } = (window as Window & { recovery: typeof import("./workspaceChanges") }).recovery;
      await stashUnsaved(states);
      let refused = false;
      try {
        await stashUnsaved([{ ...states[0], name: "Partial write" },
          { ...states[1], changes: 1, panels: [{ id: "p", kind: "module:test", title: "Bad", state: () => undefined }] }]);
      } catch { refused = true; }
      return { refused, other: await takeStash("other"), first: await takeStash("ctx-1"), again: await takeStash("ctx-1") };
    }, states);
    expect(result).toEqual({ refused: true, other: null, first: states[0], again: null });
  } finally { await browser.close(); }
}, 30000);
