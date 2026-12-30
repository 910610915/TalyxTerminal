/* Shared Quant run lifecycle API helpers used across Strategy, Signal, and Allocation adapters.
   Covers identical transport & state plumbing: run listing, uncompacted part/table reads,
   task start/wait/cancel, lookahead analysis, annotate, delete, snapshot publish, and ref switch. */
import type { ModuleContext } from "@talyx/sdk";
import { createClient as createQuantClient, type AnalyzeRun } from "../../public/ts/types";

export type StartRunInput = Parameters<ReturnType<typeof createQuantClient>["start_run"]>[0];
import { t } from "../i18n";
import { at, route } from "../types";
import { allPages } from "./pages";
import { cancelQuantTask, waitQuantTask, type TaskProgress } from "./tasks";

export const ACTIVE_RUN_STATES = ["queued", "preparing", "running", "cancel_requested"] as const;

export function isRunActive(run: { state: string } | null | undefined): boolean {
  return Boolean(run && (ACTIVE_RUN_STATES as readonly string[]).includes(run.state));
}

export function isRunCompleted(run: { state: string } | null | undefined): boolean {
  return Boolean(run && run.state === "completed");
}

export function isLookaheadLeak(badge: { status?: string } | null | undefined): boolean {
  return badge?.status === "leak_detected" || badge?.status === "mismatch";
}

export function formatLookaheadBadge(badge: { status?: string } | null | undefined): string {
  if (!badge?.status) return "";
  if (badge.status === "clean") return t("Code lookahead: clean");
  if (isLookaheadLeak(badge)) return t("Code lookahead: mismatch detected");
  if (badge.status === "inconclusive") return t("Code lookahead: inconclusive");
  return t("Code lookahead: {status}", { status: badge.status });
}

export function toFiniteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export interface RunCalcEpochFields {
  calcEpoch?: number | null;
  legacyCalc?: boolean;
}

export function normalizeCalcEpoch(raw: Record<string, unknown>): RunCalcEpochFields {
  return {
    calcEpoch: typeof raw.calcEpoch === "number" ? raw.calcEpoch : null,
    legacyCalc: raw.legacyCalc === true,
  };
}

export function extractRunMessage(raw: Record<string, unknown>): string | null {
  if (typeof raw.message === "string" && raw.message) return raw.message;
  const errObj = raw.error as Record<string, unknown> | null | undefined;
  if (errObj && typeof errObj === "object" && typeof errObj.message === "string") return errObj.message;
  return null;
}

export interface TablePage<T> {
  rows: T[];
  total: number;
  offset: number;
  nextOffset: number | null;
  nextCursor?: string | null;
}

export interface RawTableResponse {
  columns?: { name: string }[];
  rows?: unknown[][];
  total?: number;
  nextCursor?: string | null;
}

/** Map a backend positional TablePage ({ columns: [{name}], rows: unknown[][] }) into typed objects. */
export function mapTablePage<T>(page: RawTableResponse): TablePage<T> {
  const cols = (page.columns ?? []).map(c => c.name);
  const rows = (page.rows ?? []).map(arr => {
    const rec: Record<string, unknown> = {};
    for (let i = 0; i < cols.length; i += 1) rec[cols[i]] = arr[i];
    return rec as T;
  });
  const nextOffset = page.nextCursor ? Number(page.nextCursor) : null;
  return {
    rows,
    total: typeof page.total === "number" ? page.total : rows.length,
    offset: 0,
    nextOffset: Number.isFinite(nextOffset) ? nextOffset : null,
    nextCursor: page.nextCursor ?? null,
  };
}

export interface PublishedSnapshotResult {
  itemId: string;
  versionId: string;
  name: string;
  version: number;
  rowCount: number;
}

export function createRunLifecycleApi(ctx: ModuleContext) {
  const quant = createQuantClient(ctx);

  function readRunPart<T>(
    runId: string,
    params: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<T> {
    return route<T>(ctx, "GET", at`/runs/${runId}`, params, signal ? { signal } : undefined);
  }

  async function readRunTableRaw<T>(
    runId: string,
    table: string,
    opts: {
      cell?: number | null;
      date?: string;
      start?: string;
      end?: string;
      filter?: Record<string, unknown>;
      cursor?: string | null;
      limit?: number;
    } = {},
  ): Promise<TablePage<T>> {
    const res = await route<RawTableResponse>(ctx, "POST", at`/runs/${runId}/table`, {
      table,
      format: "rows",
      ...(opts.cell != null ? { cell: opts.cell } : {}),
      ...(opts.date ? { date: opts.date } : {}),
      ...(opts.start ? { start: opts.start } : {}),
      ...(opts.end ? { end: opts.end } : {}),
      ...(opts.filter && Object.keys(opts.filter).length ? { filter: opts.filter } : {}),
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
      limit: opts.limit ?? 200,
    });
    return mapTablePage<T>(res);
  }

  return {
    quant,

    listRunsRaw: (objectId: string): Promise<Record<string, unknown>[]> =>
      allPages(cursor => quant.list_runs({ objectId, limit: 100, cursor, scope: "all" })) as Promise<Record<string, unknown>[]>,

    readRunPart,
    readRunTableRaw,

    startRunTask: async (
      input: StartRunInput,
      onProgress?: (progress: TaskProgress) => void,
    ) => {
      const ref = await quant.start_run(input);
      return {
        taskId: ref.taskId,
        done: waitQuantTask<Record<string, unknown>>(ctx, ref, { onProgress }),
      };
    },

    analyzeRunTask: async (
      input: AnalyzeRun,
      onProgress?: (progress: TaskProgress) => void,
    ) => {
      const ref = await quant.analyze_run(input);
      return waitQuantTask<Record<string, unknown>>(ctx, ref, { onProgress });
    },

    analyzeLookahead: async (runId: string, onProgress?: (progress: TaskProgress) => void) => {
      const ref = await quant.analyze_run({ runId, kind: "lookahead" });
      return waitQuantTask<Record<string, unknown>>(ctx, ref, { onProgress });
    },

    cancelRun: (runId: string) => quant.manage_run({ op: "cancel", runId }),
    cancelTask: (taskId: string) => cancelQuantTask(ctx, taskId),
    annotateRun: (runId: string, input: { starred?: boolean; note?: string }) =>
      quant.manage_run({ op: "annotate", runId, ...input }),
    deleteRun: (runId: string) => quant.manage_run({ op: "delete", runId }),

    publishRunSnapshot: async (
      runId: string,
      name?: string,
      note?: string,
      cell?: number | null,
      onProgress?: (progress: TaskProgress) => void,
    ): Promise<PublishedSnapshotResult> => {
      const ref = await quant.publish_snapshot({
        source: "from_run",
        runId,
        ...(cell != null ? { cell } : {}),
        ...(name?.trim() ? { name: name.trim() } : {}),
        ...(note?.trim() ? { note: note.trim() } : {}),
      });
      return waitQuantTask<PublishedSnapshotResult>(ctx, ref, { onProgress });
    },

    switchLibraryRef: (fromVersionId: string, toVersionId: string, objectId: string) =>
      quant.manage_library({ op: "switch_refs", fromVersionId, toVersionId, objectIds: [objectId] }),
  };
}

export type RunLifecycleApi = ReturnType<typeof createRunLifecycleApi>;
