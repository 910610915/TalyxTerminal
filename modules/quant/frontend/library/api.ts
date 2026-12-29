/* Passive 3-table immutable snapshot library API facade.
   Uses generated public actions (`createClient`) + task polling (`waitQuantTask`) for all standard operations,
   and controlled desktop-session private routes (`/library/import/desktop-preview` & `/library/import/desktop-publish`)
   for local CSV/Parquet files selected outside the workspace directory. */
import type { ModuleContext } from "@talyx/sdk";
import {
  createClient,
  type ImportColumns,
  type ImportPreviewResult,
  type LibraryPage as LibraryValuesPage,
  type PublishSnapshotResult,
} from "../../public/ts/types";
import { waitQuantTask, type TaskProgress } from "../shared/tasks";
import { allPages } from "../shared/pages";
import { t } from "../i18n";
import { route } from "../types";

export type SnapshotKind = "signal" | "strategy_returns" | "allocation";
export type ImportKind = "signal" | "strategy_returns";

/** One row in the passive library directory (also consumed by QuantShell & ObjectNavigation). */
export interface LibraryRow {
  itemId: string;
  name: string;
  kind: SnapshotKind;
  createdAt: number;
  updatedAt: number;
  latestVersion: number | null;
  latestVersionId: string | null;
  versionCount: number;
  refCount: number;
  rowCount: number;
  currency: string | null;
  calendarId: string | null;
  netOfCost: boolean | null;
  /** Plain-text version summary for QuantShell view.report & ObjectNavigation. */
  stateLabel: string;
  /** Always false in the passive library (kept for ObjectNavigation shape compatibility). */
  attention: false;
}

export interface LibraryList {
  items: LibraryRow[];
  total: number;
  nextCursor: string | null;
}

export interface SnapshotItem {
  itemId: string;
  name: string;
  kind: SnapshotKind;
  createdAt: number;
  updatedAt: number;
}

export interface SnapshotVersion {
  versionId: string;
  version: number;
  sourceKind: string;
  baseVersionId: string | null;
  canRerun: boolean;
  rerunReason: string | null;
  start: string | null;
  end: string | null;
  runAvailable: boolean;
  runLabel: string | null;
  workspaceId: string | null;
  objectId: string | null;
  runId: string | null;
  freezeId: string | null;
  currency: string | null;
  calendarId: string | null;
  netOfCost: boolean | null;
  rowCount: number;
  createdAt: number;
  calcEpoch?: number | null;
  legacyCalc?: boolean;
  meta: Record<string, unknown>;
}

export interface SnapshotRef {
  versionId: string;
  version: number;
  ownerId: string;
  workspaceId: string;
  ownerKind: string;
  ownerName: string;
  bindingKind: string;
}

export interface SnapshotCompare {
  baseVersionId: string;
  otherVersionId: string;
  rowCountDelta: number;
  sameFreeze: boolean;
}

export interface ItemDetail {
  item: SnapshotItem;
  selectedVersion: SnapshotVersion | null;
  versions: SnapshotVersion[];
  refs: SnapshotRef[];
  compare: SnapshotCompare | null;
}

export interface SourceBundle {
  versionId: string;
  files: { file: string; text: string }[];
  chars: number;
  nextOffset: number | null;
}

export interface ReportBundle {
  versionId: string;
  report: Record<string, unknown> | null;
}

export interface ValuesQuery {
  start?: string;
  end?: string;
  asOf?: string;
  date?: string;
  order?: "top" | "bottom" | "missing";
  symbols?: string[];
  field?: string;
  cursor?: string;
  limit?: number;
}

export interface MatchedSymbolRow {
  date: string;
  input: string;
  instrumentId: string;
  displaySymbol?: string;
  calendarId?: string | null;
  market?: string | null;
}

export interface AmbiguousCandidate {
  venueId?: string;
  instrumentId: string;
  displaySymbol?: string | null;
  name?: string | null;
}

export interface AmbiguousSymbolRow {
  rowKey?: string;
  date: string;
  input: string;
  candidates: AmbiguousCandidate[];
}

export interface UnmatchedSymbolRow {
  rowKey?: string;
  date: string;
  input: string;
}

export interface AlignedNonTradingRow {
  inputDate?: string;
  alignedDate?: string;
  date?: string;
  [k: string]: unknown;
}

export interface ImportPreviewCounts {
  rows: number;
  start: string;
  end: string;
  calendarId: string;
  timingRule: "closeAt" | "openAt" | null;
  nonTradingAligned: number;
  matched: number;
  ambiguous: number;
  unmatched: number;
}

export interface ImportPreviewView {
  previewId: string;
  kind: ImportKind;
  counts: ImportPreviewCounts;
  matched: MatchedSymbolRow[];
  ambiguous: AmbiguousSymbolRow[];
  unmatched: UnmatchedSymbolRow[];
  alignedNonTrading: AlignedNonTradingRow[];
}

export interface ImportPreviewRequest {
  filePath: string;
  kind: ImportKind;
  columns: ImportColumns;
  marketHint?: string | null;
  timingRule?: "closeAt" | "openAt";
  nonTradingDay?: "previous_close" | "error";
  timezone?: string | null;
  currency?: string | null;
  calendarId?: string | null;
  netOfCost?: boolean | null;
  /** True when user chose a local file outside the active workspace (uses controlled desktop-session route). */
  outsideWorkspace?: boolean;
}

export interface ImportPublishRequest {
  previewId: string;
  name?: string | null;
  itemId?: string | null;
  resolutions?: Record<string, string>;
  skipUnmatched?: boolean;
  note?: string | null;
  outsideWorkspace?: boolean;
}

export type DownstreamTarget =
  | { kind: "signal"; mode: "multi_factor" }
  | { kind: "strategy" }
  | { kind: "allocation" }
  | { kind: "notebook" };

function normalizeRow(raw: Record<string, unknown>): LibraryRow {
  const latestVersion = typeof raw.latestVersion === "number" ? raw.latestVersion : null;
  const kindRaw = String(raw.kind ?? "signal");
  const kind: SnapshotKind =
    kindRaw === "strategy_returns" || kindRaw === "allocation" ? kindRaw : "signal";
  return {
    itemId: String(raw.itemId ?? ""),
    name: String(raw.name ?? ""),
    kind,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : 0,
    updatedAt: typeof raw.updatedAt === "number" ? raw.updatedAt : 0,
    latestVersion,
    latestVersionId: typeof raw.latestVersionId === "string" ? raw.latestVersionId : null,
    versionCount: typeof raw.versionCount === "number" ? raw.versionCount : 0,
    refCount: typeof raw.refCount === "number" ? raw.refCount : 0,
    rowCount: typeof raw.rowCount === "number" ? raw.rowCount : 0,
    currency: typeof raw.currency === "string" ? raw.currency : null,
    calendarId: typeof raw.calendarId === "string" ? raw.calendarId : null,
    netOfCost: typeof raw.netOfCost === "boolean" ? raw.netOfCost : null,
    stateLabel: latestVersion !== null ? `v${latestVersion}` : "",
    attention: false,
  };
}

function normalizeVersion(raw: Record<string, unknown>): SnapshotVersion {
  return {
    versionId: String(raw.versionId ?? ""),
    version: typeof raw.version === "number" ? raw.version : 1,
    sourceKind: String(raw.sourceKind),
    baseVersionId: typeof raw.baseVersionId === "string" ? raw.baseVersionId : null,
    canRerun: raw.canRerun === true,
    rerunReason: typeof raw.rerunReason === "string" ? raw.rerunReason : null,
    start: typeof raw.start === "string" ? raw.start : null,
    end: typeof raw.end === "string" ? raw.end : null,
    runAvailable: raw.runAvailable === true,
    runLabel: typeof raw.runLabel === "string" ? raw.runLabel : null,
    workspaceId: typeof raw.workspaceId === "string" ? raw.workspaceId : null,
    objectId: typeof raw.objectId === "string" ? raw.objectId : null,
    runId: typeof raw.runId === "string" ? raw.runId : null,
    freezeId: typeof raw.freezeId === "string" ? raw.freezeId : null,
    currency: typeof raw.currency === "string" ? raw.currency : null,
    calendarId: typeof raw.calendarId === "string" ? raw.calendarId : null,
    netOfCost: typeof raw.netOfCost === "boolean" ? raw.netOfCost : null,
    rowCount: typeof raw.rowCount === "number" ? raw.rowCount : 0,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : 0,
    calcEpoch: typeof raw.calcEpoch === "number" ? raw.calcEpoch : null,
    legacyCalc: raw.legacyCalc === true,
    meta: raw.meta && typeof raw.meta === "object" && !Array.isArray(raw.meta)
      ? (raw.meta as Record<string, unknown>)
      : {},
  };
}

function normalizeRef(raw: Record<string, unknown>): SnapshotRef {
  return {
    versionId: String(raw.versionId ?? ""),
    version: typeof raw.version === "number" ? raw.version : 1,
    ownerId: String(raw.ownerId ?? ""),
    workspaceId: String(raw.workspaceId ?? ""),
    ownerKind: String(raw.ownerKind ?? ""),
    ownerName: String(raw.ownerName ?? ""),
    bindingKind: String(raw.bindingKind ?? ""),
  };
}

function normalizePreview(raw: ImportPreviewResult): ImportPreviewView {
  const c = (raw.counts ?? {}) as Record<string, unknown>;
  return {
    previewId: raw.previewId,
    kind: raw.kind,
    counts: {
      rows: typeof c.rows === "number" ? c.rows : 0,
      start: typeof c.start === "string" ? c.start : "",
      end: typeof c.end === "string" ? c.end : "",
      calendarId: typeof c.calendarId === "string" ? c.calendarId : "",
      timingRule: c.timingRule === "closeAt" || c.timingRule === "openAt" ? c.timingRule : null,
      nonTradingAligned: typeof c.nonTradingAligned === "number" ? c.nonTradingAligned : 0,
      matched: typeof c.matched === "number" ? c.matched : 0,
      ambiguous: typeof c.ambiguous === "number" ? c.ambiguous : 0,
      unmatched: typeof c.unmatched === "number" ? c.unmatched : 0,
    },
    matched: Array.isArray(raw.matched) ? (raw.matched as unknown as MatchedSymbolRow[]) : [],
    ambiguous: Array.isArray(raw.ambiguous) ? (raw.ambiguous as unknown as AmbiguousSymbolRow[]) : [],
    unmatched: Array.isArray(raw.unmatched) ? (raw.unmatched as unknown as UnmatchedSymbolRow[]) : [],
    alignedNonTrading: Array.isArray(raw.alignedNonTrading) ? (raw.alignedNonTrading as AlignedNonTradingRow[]) : [],
  };
}

export interface DeleteImpact {
  refs: SnapshotRef[];
  blocked: boolean;
  confirmationToken?: string;
  historical: number;
}

export const libraryApi = (ctx: ModuleContext) => {
  const quant = createClient(ctx);

  return {
    list: async (args: { query?: string; kind?: SnapshotKind; cursor?: string; limit?: number } = {}): Promise<LibraryList> => {
      const read = async (cursor?: string) => {
        const res = await quant.read_library({ ...args, cursor, limit: args.limit ?? 100 });
        return {items: res.items!.map(normalizeRow), total: res.total!, nextCursor: res.nextCursor ?? null};
      };
      if (args.cursor || args.limit) return read(args.cursor);
      const items = await allPages(read);
      return {items, total: items.length, nextCursor: null};
    },

    item: async (
      itemId: string,
      args: { versionId?: string; compareTo?: string } = {},
    ): Promise<ItemDetail> => {
      const res = await quant.read_library({
        itemId, versionId: args.versionId,
        ...(args.compareTo ? { compareTo: args.compareTo } : {}),
        part: "summary",
      });
      const rawItem = (res.item ?? {}) as Record<string, unknown>;
      const kindRaw = String(rawItem.kind ?? "signal");
      const kind: SnapshotKind =
        kindRaw === "strategy_returns" || kindRaw === "allocation" ? kindRaw : "signal";
      const selected = normalizeVersion(res.selectedVersion!);
      const versions = await allPages(async cursor => {
        const page = cursor ? await quant.read_library({ itemId, versionId: selected.versionId, cursor }) : res;
        return { items: page.versions!.map(normalizeVersion), total: page.total!, nextCursor: page.nextCursor };
      });
      const refs = await allPages(async cursor => {
        const page = await quant.read_library({ itemId, part: "refs", cursor });
        return { items: page.items!.map(normalizeRef), total: page.total!, nextCursor: page.nextCursor };
      });
      const rawCmp = res.compare && typeof res.compare === "object"
        ? (res.compare as Record<string, unknown>)
        : null;
      const compare: SnapshotCompare | null = rawCmp
        ? {
            baseVersionId: String(rawCmp.baseVersionId ?? ""),
            otherVersionId: String(rawCmp.otherVersionId ?? ""),
            rowCountDelta: typeof rawCmp.rowCountDelta === "number" ? rawCmp.rowCountDelta : 0,
            sameFreeze: Boolean(rawCmp.sameFreeze),
          }
        : null;
      return {
        item: {
          itemId: String(rawItem.itemId ?? itemId),
          name: String(rawItem.name ?? ""),
          kind,
          createdAt: typeof rawItem.createdAt === "number" ? rawItem.createdAt : 0,
          updatedAt: typeof rawItem.updatedAt === "number" ? rawItem.updatedAt : 0,
        },
        selectedVersion: selected,
        versions,
        refs,
        compare,
      };
    },

    source: async (versionId: string): Promise<SourceBundle> => {
      const files = new Map<string, string>();
      let offset = 0;
      for (;;) {
        const page = await quant.read_library({ versionId, part: "source", cursor: String(offset) });
        for (const chunk of page.files as {file: string; text: string}[]) {
          files.set(chunk.file, (files.get(chunk.file) ?? "") + chunk.text);
        }
        if (page.nextOffset == null) {
          return {versionId, files: [...files].map(([file, text]) => ({file, text})), chars: Number(page.chars), nextOffset: null};
        }
        if (Number(page.nextOffset) <= offset) throw new Error(t("The list changed. Reload and try again."));
        offset = Number(page.nextOffset);
      }
    },

    report: async (versionId: string): Promise<ReportBundle> =>
      route(ctx, "GET", `/library/versions/${encodeURIComponent(versionId)}`, {part: "report"}),

    discard: (params: {filePath?: string; previewId?: string}) =>
      route(ctx, "POST", "/library/import/discard", params),

    upload: async (file: File): Promise<string> => {
      const response = await ctx.routes.fetch(`/library/import/desktop-file?filename=${encodeURIComponent(file.name)}`,
        {method: "POST", body: file});
      if (!response.ok) throw new Error(t("Cannot read the selected CSV or Parquet file."));
      return (await response.json()).filePath;
    },

    values: async (versionId: string, args: ValuesQuery = {}): Promise<LibraryValuesPage> => {
      const res = await quant.read_library_values({
        versionId,
        ...(args.start ? { start: args.start } : {}),
        ...(args.end ? { end: args.end } : {}),
        ...(args.asOf ? { asOf: args.asOf } : {}),
        ...(args.date ? { date: args.date } : {}),
        ...(args.order ? { order: args.order } : {}),
        ...(args.symbols && args.symbols.length > 0 ? { symbols: args.symbols } : {}),
        ...(args.field ? { field: args.field } : {}),
        ...(args.cursor ? { cursor: args.cursor } : {}),
        format: "rows",
        limit: args.limit ?? 50,
      });
      return res as LibraryValuesPage;
    },

    rerun: async (
      itemId: string,
      opts: { baseVersionId?: string; note?: string; onProgress?: (p: TaskProgress) => void; signal?: AbortSignal } = {},
    ): Promise<PublishSnapshotResult> => {
      const ref = await quant.publish_snapshot({
        source: "rerun",
        itemId,
        ...(opts.baseVersionId ? { baseVersionId: opts.baseVersionId } : {}),
        ...(opts.note ? { note: opts.note } : {}),
      });
      return waitQuantTask<PublishSnapshotResult>(ctx, ref, {
        onProgress: opts.onProgress,
        signal: opts.signal,
      });
    },

    previewImport: async (
      req: ImportPreviewRequest,
      opts: { onProgress?: (p: TaskProgress) => void; signal?: AbortSignal } = {},
    ): Promise<ImportPreviewView> => {
      const payload = {
        filePath: req.filePath,
        kind: req.kind,
        columns: req.columns,
        ...(req.marketHint ? { marketHint: req.marketHint } : {}),
        ...(req.timingRule ? { timingRule: req.timingRule } : {}),
        ...(req.nonTradingDay ? { nonTradingDay: req.nonTradingDay } : {}),
        ...(req.timezone ? { timezone: req.timezone } : {}),
        ...(req.currency ? { currency: req.currency } : {}),
        ...(req.calendarId ? { calendarId: req.calendarId } : {}),
        ...(req.netOfCost !== undefined && req.netOfCost !== null ? { netOfCost: req.netOfCost } : {}),
      };
      const read = async (cursor?: string, previewId?: string) => {
        const request = {...payload, cursor, previewId};
        if (req.outsideWorkspace) return route<ImportPreviewResult>(ctx, "POST", "/library/import/desktop-preview", request);
        const task = await quant.preview_snapshot_import(request);
        return waitQuantTask<ImportPreviewResult>(ctx, task, opts);
      };
      const first = await read();
      const result = normalizePreview(first);
      let cursor = first.nextCursor;
      while (cursor && result.ambiguous.length + result.unmatched.length < result.counts.ambiguous + result.counts.unmatched) {
        const next = await read(cursor, first.previewId);
        if (cursor === next.nextCursor || first.previewId !== next.previewId) throw new Error(t("Import options changed. Preview the file again."));
        const page = normalizePreview(next);
        result.ambiguous.push(...page.ambiguous);
        result.unmatched.push(...page.unmatched);
        cursor = next.nextCursor;
      }
      return result;
    },

    publishImport: async (
      req: ImportPublishRequest,
      opts: { onProgress?: (p: TaskProgress) => void; signal?: AbortSignal } = {},
    ): Promise<PublishSnapshotResult> => {
      const body = {
        previewId: req.previewId,
        ...(req.name ? { name: req.name } : {}),
        ...(req.itemId ? { itemId: req.itemId } : {}),
        ...(req.resolutions && Object.keys(req.resolutions).length > 0 ? { resolutions: req.resolutions } : {}),
        skipUnmatched: Boolean(req.skipUnmatched),
        ...(req.note ? { note: req.note } : {}),
      };
      if (req.outsideWorkspace) {
        return route<PublishSnapshotResult>(ctx, "POST", "/library/import/desktop-publish", body);
      }
      const ref = await quant.publish_snapshot({
        source: "from_import",
        ...body,
      });
      return waitQuantTask<PublishSnapshotResult>(ctx, ref, {
        onProgress: opts.onProgress,
        signal: opts.signal,
      });
    },

    switchRefs: async (
      fromVersionId: string,
      toVersionId: string,
      objectIds?: string[],
    ): Promise<{ switchedCount: number; objectIds: string[] }> => {
      const res = await quant.manage_library({
        op: "switch_refs",
        fromVersionId,
        toVersionId,
        ...(objectIds ? { objectIds } : {}),
      });
      return {
        switchedCount: typeof res.switchedCount === "number" ? res.switchedCount : 0,
        objectIds: Array.isArray(res.objectIds) ? res.objectIds.map(String) : [],
      };
    },

    impact: async (versionId: string): Promise<DeleteImpact> => {
      const first = await quant.read_library({versionId, part: "delete_impact"});
      const impact = first.impact!;
      const refs = await allPages(async cursor => {
        const page = cursor ? await quant.read_library({versionId, part: "delete_impact", cursor}) : first;
        if (page.impact!.digest !== impact.digest) throw new Error(t("The list changed. Reload and try again."));
        return {items: page.items!.map(normalizeRef), total: page.total!, nextCursor: page.nextCursor};
      });
      return {refs, blocked: Boolean(impact.blocked), historical: Number(impact.historical),
        confirmationToken: typeof impact.confirmationToken === "string" ? impact.confirmationToken : undefined};
    },

    deleteVersion: async (versionId: string, confirmationToken?: string): Promise<{ deleted: boolean; itemDeleted: boolean }> => {
      const res = await quant.manage_library({
        op: "delete_version",
        versionId, confirmationToken,
      });
      return {
        deleted: Boolean(res.deleted),
        itemDeleted: Boolean(res.itemDeleted),
      };
    },

    createFrom: async (
      versionId: string,
      target: DownstreamTarget,
      name?: string,
    ): Promise<{ objectId: string; name: string }> => {
      const created = await quant.create_object({
        kind: target.kind,
        ...("mode" in target && target.mode ? { mode: target.mode } : {}),
        fromVersion: versionId,
        ...(name ? { name } : {}),
      });
      return { objectId: created.objectId, name: created.name };
    },
  };
};

export type LibraryApi = ReturnType<typeof libraryApi>;
