import { translator, type Platform } from "@talyx/sdk";
import { t } from "./i18n";

export type MigrationExportInspectOutput = Platform.MigrationExportInspectOutput;
export type MigrationExtraInfo = Platform.MigrationExtraInfo;
export type MigrationInspectImportOutput = Platform.MigrationInspectImportOutput;
export type MigrationImportReadinessOutput = Platform.MigrationImportReadinessOutput;
export type MigrationReport = Platform.MigrationReport;

export function formatMigrationBytes(bytes: number): string {
  const safe = Number.isFinite(bytes) && bytes > 0 ? bytes : 0;
  if (safe < 1024) return `${Math.round(safe)} B`;
  const kb = safe / 1024;
  if (kb < 1024) return `${kb >= 100 ? Math.round(kb) : kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb >= 100 ? Math.round(mb) : mb.toFixed(1)} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2)} GB`;
}

export function selectedExtraKey(owner: string, id: string): string {
  return `${owner}:${id}`;
}

export function buildSelectedExtrasMap(
  selected: ReadonlySet<string>,
  extras: readonly MigrationExtraInfo[],
): Record<string, string[]> {
  const map: Record<string, string[]> = {};
  for (const extra of extras) {
    if (!selected.has(selectedExtraKey(extra.owner, extra.id))) continue;
    const list = map[extra.owner] ?? [];
    list.push(extra.id);
    map[extra.owner] = list;
  }
  return map;
}

export function totalEstimatedExportBytes(
  baseBytes: number,
  extras: readonly MigrationExtraInfo[],
  selected: ReadonlySet<string>,
): number {
  let total = Math.max(0, baseBytes);
  for (const extra of extras) {
    if (selected.has(selectedExtraKey(extra.owner, extra.id))) {
      total += Math.max(0, extra.estimatedBytes);
    }
  }
  return total;
}

export function applyImportReadiness(
  preview: MigrationInspectImportOutput,
  readiness: MigrationImportReadinessOutput,
): MigrationInspectImportOutput {
  return {
    ...preview,
    openWorkspaces: readiness.openWorkspaces,
    activeMcpSessionCount: readiness.activeMcpSessionCount,
    activeMcpWriteCalls: readiness.activeMcpWriteCalls,
  };
}

export function canConfirmImport(
  preview: MigrationInspectImportOutput,
  openWorkspaceCount: number,
  acceptThirdPartyWarning: boolean,
): { ready: boolean; blockingReason: string | null } {
  if (!preview.sufficientSpace) {
    return { ready: false, blockingReason: t("Not enough free disk space for automatic backup and import.") };
  }
  if (!preview.compatible) {
    return { ready: false, blockingReason: t("This archive is not compatible with this version of TALYX.") };
  }
  if (openWorkspaceCount > 0) {
    return { ready: false, blockingReason: t("Close all open workspaces before starting the import.") };
  }
  if (preview.activeMcpWriteCalls > 0) {
    return { ready: false, blockingReason: t("Wait for active external AI write operations to finish first.") };
  }
  if (preview.containsThirdPartySource && !acceptThirdPartyWarning) {
    return { ready: false, blockingReason: t("Confirm the third-party module code warning before importing.") };
  }
  return { ready: true, blockingReason: null };
}

export function taskProgressPercent(progress: unknown): { percent: number | null; detail: string } {
  if (!progress || typeof progress !== "object") {
    return { percent: null, detail: "" };
  }
  const obj = progress as { done?: unknown; total?: unknown; detail?: unknown };
  const detail = typeof obj.detail === "string" ? obj.detail : "";
  const done = typeof obj.done === "number" && Number.isFinite(obj.done) ? obj.done : null;
  const total = typeof obj.total === "number" && Number.isFinite(obj.total) && obj.total > 0 ? obj.total : null;
  if (done !== null && total !== null) {
    return { percent: Math.max(0, Math.min(100, (done / total) * 100)), detail };
  }
  return { percent: null, detail };
}

export function reportHasChecklistItems(report: MigrationReport): boolean {
  return (
    report.status === "rolled_back"
    || report.missingSecrets.length > 0
    || report.reinstallModules.length > 0
    || report.unboundPaths.length > 0
    || report.pausedItems.length > 0
    || report.skippedModules.length > 0
    || report.warnings.length > 0
    || Boolean(report.backupPath)
  );
}

export function migrationErrorText(reason: unknown): string {
  if (reason instanceof Error && reason.message) return reason.message;
  if (reason && typeof reason === "object" && "message" in reason && typeof (reason as { message?: unknown }).message === "string") {
    return (reason as { message: string }).message;
  }
  return String(reason);
}

export function parentFolderPath(filePath: string): string | null {
  const clean = filePath.trim().replace(/[\\/]+$/, "");
  const idx = Math.max(clean.lastIndexOf("/"), clean.lastIndexOf("\\"));
  if (idx <= 0) return null;
  return clean.slice(0, idx);
}

/** Resolve a human-readable translated owner name from kernel definitions instead of rendering raw internal IDs. */
export function resolveOwnerDisplayName(
  owner: string,
  definitions?: ReadonlyMap<string, { name: string }>,
  translate: (namespace: string) => (text: string) => string = translator,
): string {
  if (owner === "platform") return "TALYX";
  const rawName = definitions?.get(owner)?.name ?? owner;
  return translate(owner)(rawName);
}

export { copyTextToClipboard } from "./clipboard";
