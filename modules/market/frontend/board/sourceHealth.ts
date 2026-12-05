/* Single source of truth for Market data-source health checks, selection persistence, and MT5 terminal path matching. */
import { t } from "../i18n";
import type { SourceRow } from "../panel/data";

export interface SourceHealthRow {
  source?: { sourceId: string; name?: string };
  enabled?: boolean;
  state?: string;
  problem?: { code?: string; message?: string } | string | null;
  lastTest?: {
    tests?: Array<{
      unreachable?: string | boolean | null;
      failed?: Array<{ check?: string; detail?: string }>;
    }>;
  } | null;
}

const BROKEN_STATES = new Set(["failing", "unsubscribed", "unreachable", "key_rejected"]);

/** True when a source reports an unhealthy state, active problem, or failed/unreachable last test. */
export function isSourceBroken(row: SourceHealthRow): boolean {
  if (row.state && BROKEN_STATES.has(row.state)) return true;
  if (Boolean(row.problem)) return true;
  const firstTest = row.lastTest?.tests?.[0];
  if (!firstTest) return false;
  return Boolean(firstTest.unreachable) || (firstTest.failed?.length ?? 0) > 0;
}

/** True when an enabled source is broken and should surface attention badges or warnings. */
export function isEnabledSourceBroken(row: SourceHealthRow): boolean {
  return Boolean(row.enabled) && isSourceBroken(row);
}

/** True when at least one enabled source in the list is broken. */
export function hasBrokenEnabledSource(rows: ReadonlyArray<SourceHealthRow>): boolean {
  return rows.some(isEnabledSourceBroken);
}

/** Short diagnostic reason for a broken source, or null when healthy. */
export function sourceErrorHint(row: SourceHealthRow): string | null {
  if (typeof row.problem === "string" && row.problem) return row.problem;
  if (row.problem && typeof row.problem === "object" && row.problem.message) return row.problem.message;
  const first = row.lastTest?.tests?.[0];
  if (typeof first?.unreachable === "string" && first.unreachable) return first.unreachable;
  if (first?.unreachable === true) return t("Unreachable");
  const failedDetail = first?.failed?.[0]?.detail;
  if (failedDetail) return failedDetail;
  if ((first?.failed?.length ?? 0) > 0) return t("Failed");
  if (row.state === "key_rejected") return t("Key rejected");
  if (row.state === "unsubscribed") return t("Needs a paid plan");
  if (row.state === "unreachable") return t("Unreachable");
  if (row.state === "failing") return t("Failed");
  return null;
}

/** Unified status label and tone for a source row. */
export function sourceStatusBadge(row: SourceHealthRow): { label: string; tone: "ok" | "warn" | "bad" | "muted" } {
  if (!row.enabled) {
    if (row.state === "not_configured") return { label: t("Needs key"), tone: "muted" };
    return { label: t("Not tested"), tone: "muted" };
  }
  if (isSourceBroken(row)) {
    if (row.state === "key_rejected") return { label: t("Key rejected"), tone: "bad" };
    if (row.state === "unsubscribed") return { label: t("Needs a paid plan"), tone: "warn" };
    return { label: t("Failed"), tone: "bad" };
  }
  if (row.lastTest?.tests?.length) return { label: t("OK"), tone: "ok" };
  return { label: t("Not tested"), tone: "muted" };
}

/** Keep the currently selected source pinned by sourceId even when test/status updates reorder the source list. */
export function resolveSelectedSourceId(
  sources: ReadonlyArray<Pick<SourceRow, "source">>,
  currentSelectedId: string | null,
  preferredId?: string | null,
  autoSelectFirst = true,
): string | null {
  if (preferredId && sources.some(s => s.source.sourceId === preferredId)) return preferredId;
  if (currentSelectedId && sources.some(s => s.source.sourceId === currentSelectedId)) return currentSelectedId;
  if (!autoSelectFirst) return null;
  return sources[0]?.source.sourceId ?? null;
}

/** Normalize a Windows/POSIX executable path so default and portable MT5 terminal paths compare consistently. */
export function normalizeTerminalPath(path: string | null | undefined): string {
  if (!path) return "";
  return path.trim().replace(/[\\/]+/g, "\\").replace(/\\+$/, "").toLowerCase();
}

/** True when an MT5 terminal entry matches the backend's configured/active terminal path. */
export function isSelectedMt5Terminal(
  terminalPath: string | null | undefined,
  selectedPath: string | null | undefined,
  fallbackPath?: string | null | undefined,
): boolean {
  const normTerm = normalizeTerminalPath(terminalPath);
  if (!normTerm) return false;
  const target = normalizeTerminalPath(selectedPath) || normalizeTerminalPath(fallbackPath);
  return Boolean(target) && normTerm === target;
}
