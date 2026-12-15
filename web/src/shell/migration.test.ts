import { afterEach, describe, expect, it, vi } from "vitest";
import {
  applyImportReadiness,
  buildSelectedExtrasMap,
  canConfirmImport,
  copyTextToClipboard,
  formatMigrationBytes,
  parentFolderPath,
  reportHasChecklistItems,
  resolveOwnerDisplayName,
  selectedExtraKey,
  taskProgressPercent,
  totalEstimatedExportBytes,
  type MigrationExtraInfo,
  type MigrationInspectImportOutput,
  type MigrationReport,
} from "./migrationHelpers";

describe("migrationHelpers", () => {
  it("formats byte sizes cleanly", () => {
    expect(formatMigrationBytes(0)).toBe("0 B");
    expect(formatMigrationBytes(512)).toBe("512 B");
    expect(formatMigrationBytes(1536)).toBe("1.5 KB");
    expect(formatMigrationBytes(5 * 1024 * 1024)).toBe("5.0 MB");
    expect(formatMigrationBytes(1.5 * 1024 * 1024 * 1024)).toBe("1.50 GB");
  });

  it("builds selected extras map and totals accurately", () => {
    const extras: MigrationExtraInfo[] = [
      { owner: "platform", ownerName: "TALYX", id: "workspace_files", title: "Workspace files", description: "", estimatedBytes: 2048, defaultSelected: false },
      { owner: "modA", ownerName: "Mod A", id: "history", title: "History", description: "", estimatedBytes: 4096, defaultSelected: false },
    ];
    const selected = new Set([selectedExtraKey("modA", "history")]);
    expect(buildSelectedExtrasMap(selected, extras)).toEqual({ modA: ["history"] });
    expect(totalEstimatedExportBytes(1000, extras, selected)).toBe(5096);
  });

  it("gates import confirmation on disk space, compatibility, open workspaces, MCP writes, and 3m consent", () => {
    const base: MigrationInspectImportOutput = {
      stagingToken: "tok",
      schemaVersion: 1,
      appVersion: "0.3.6",
      exportedAt: "2026-12-15T00:00:00Z",
      platformFormatVersion: 2,
      currentPlatformFormatVersion: 2,
      willUpgradePlatform: false,
      compatible: true,
      includedPlatformExtras: [],
      modules: [],
      skippedModules: [],
      containsThirdPartySource: false,
      thirdPartyModules: [],
      openWorkspaces: [],
      currentWorkspaceCount: 0,
      activeMcpSessionCount: 0,
      activeMcpWriteCalls: 0,
      estimatedBackupBytes: 1024,
      estimatedUnpackedBytes: 1024,
      freeDiskBytes: 10_000_000,
      sufficientSpace: true,
      warnings: [],
    };
    expect(canConfirmImport(base, 0, false).ready).toBe(true);
    expect(canConfirmImport(base, 1, false).ready).toBe(false);
    expect(canConfirmImport({ ...base, sufficientSpace: false }, 0, false).ready).toBe(false);
    expect(canConfirmImport({ ...base, activeMcpWriteCalls: 1 }, 0, false).ready).toBe(false);
    expect(canConfirmImport({ ...base, containsThirdPartySource: true }, 0, false).ready).toBe(false);
    expect(canConfirmImport({ ...base, containsThirdPartySource: true }, 0, true).ready).toBe(true);

    // Live readiness refresh unblocks activeMcpWriteCalls and openWorkspaces without re-unpacking.
    const blocked = { ...base, openWorkspaces: [{ workspaceId: "ws-1", name: "Main", unsaved: false }], activeMcpSessionCount: 2, activeMcpWriteCalls: 1 };
    expect(canConfirmImport(blocked, blocked.openWorkspaces.length, false).ready).toBe(false);
    const refreshed = applyImportReadiness(blocked, { openWorkspaces: [], activeMcpSessionCount: 1, activeMcpWriteCalls: 0 });
    expect(refreshed.stagingToken).toBe("tok");
    expect(refreshed.openWorkspaces).toEqual([]);
    expect(refreshed.activeMcpSessionCount).toBe(1);
    expect(refreshed.activeMcpWriteCalls).toBe(0);
    expect(canConfirmImport(refreshed, refreshed.openWorkspaces.length, false).ready).toBe(true);
  });

  it("computes progress percent and parent folder paths", () => {
    expect(taskProgressPercent({ done: 2, total: 5, detail: "Backing up" })).toEqual({ percent: 40, detail: "Backing up" });
    expect(taskProgressPercent(null)).toEqual({ percent: null, detail: "" });
    expect(parentFolderPath("C:\\Users\\Alice\\backup.zip")).toBe("C:\\Users\\Alice");
    expect(parentFolderPath("/tmp/archive.zip")).toBe("/tmp");
  });

  it("detects checklist items in MigrationReport", () => {
    const empty: MigrationReport = {
      id: "r1",
      status: "completed",
      acknowledged: false,
      completedAt: "2026-12-15T00:00:00Z",
      backupPath: null,
      error: null,
      missingSecrets: [],
      reinstallModules: [],
      unboundPaths: [],
      pausedItems: [],
      skippedModules: [],
      warnings: [],
    };
    expect(reportHasChecklistItems(empty)).toBe(false);
    expect(reportHasChecklistItems({ ...empty, backupPath: "C:\\b.zip" })).toBe(true);
    expect(reportHasChecklistItems({ ...empty, status: "rolled_back" })).toBe(true);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("resolves translated module display names instead of raw owner IDs", () => {
    const defs = new Map([["alpha", { name: "Alpha Suite" }]]);
    const fakeTranslate = (ns: string) => (text: string) => (ns === "alpha" && text === "Alpha Suite" ? "阿尔法套件" : text);
    expect(resolveOwnerDisplayName("platform", defs, fakeTranslate)).toBe("TALYX");
    expect(resolveOwnerDisplayName("alpha", defs, fakeTranslate)).toBe("阿尔法套件");
    expect(resolveOwnerDisplayName("unknown_mod", defs, fakeTranslate)).toBe("unknown_mod");
  });

  it("copies text via navigator.clipboard and falls back to execCommand when unavailable", async () => {
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    expect(await copyTextToClipboard("C:\\backup.zip")).toBe(true);
    expect(writeText).toHaveBeenCalledWith("C:\\backup.zip");

    // Fallback path when navigator.clipboard rejects
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn(async () => { throw new Error("denied"); }) } });
    const fakeEl = {
      value: "",
      style: {} as Record<string, string>,
      setAttribute: vi.fn(),
      select: vi.fn(),
      remove: vi.fn(),
    };
    const execCommand = vi.fn(() => true);
    vi.stubGlobal("document", {
      body: { appendChild: vi.fn() },
      createElement: vi.fn(() => fakeEl),
      execCommand,
    });
    expect(await copyTextToClipboard("fallback-path")).toBe(true);
    expect(fakeEl.value).toBe("fallback-path");
    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(fakeEl.remove).toHaveBeenCalledOnce();
  });
});
