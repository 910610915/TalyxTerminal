/* Multi-chart layout sync dispatch: crosshair, date range (pan/zoom), clicked time (point jump), and jump-to-latest. */
import { batchHoverUpdates, chartEntry, effectiveCutoff, type SyncOptions } from "../store";
import type { CrosshairSync, VisibleTimeRange } from "./binding";

export interface SyncableBinding {
  view: { syncDateRange(from: number, to: number): void } | null;
  syncCrosshair(sync: CrosshairSync | null): void;
  syncTimeTo(time: number): void;
  anchorToLatest(): void;
}

/** Compute the synced `[fromTime, toTime]` for a target pane with optional replay `targetCutoff`.
    Preserves right whitespace proportionally when the source pane is merely showing whitespace past
    its own `sourceCutoff`, while preventing syncing into future real bars past `targetCutoff`. */
export function clampSyncedDateRange(
  range: Pick<VisibleTimeRange, "fromTime" | "toTime">,
  targetCutoff: number | null,
  sourceCutoff: number | null,
): { fromTime: number; toTime: number } {
  if (targetCutoff === null || range.toTime <= targetCutoff) {
    return { fromTime: range.fromTime, toTime: range.toTime };
  }
  const width = Math.max(1, range.toTime - range.fromTime);
  const sourceRightMargin = sourceCutoff !== null && range.fromTime < sourceCutoff
    ? Math.max(0, range.toTime - sourceCutoff)
    : 0;
  const maxTo = targetCutoff + sourceRightMargin;
  if (range.toTime <= maxTo) {
    return { fromTime: range.fromTime, toTime: range.toTime };
  }
  return {
    fromTime: Math.min(range.fromTime, maxTo - width),
    toTime: maxTo,
  };
}

export function createLayoutSyncDispatcher(
  bindings: ReadonlyMap<string, SyncableBinding>,
  getSync: () => SyncOptions,
) {
  let syncing = false;
  let crosshairRaf: number | null = null;
  let pendingCrosshair: { sourceChartId: string; sync: CrosshairSync | null } | null = null;
  const runGuarded = (fn: () => void) => {
    if (syncing) return;
    syncing = true;
    try {
      fn();
    } finally {
      syncing = false;
    }
  };
  const cancelPendingCrosshair = () => {
    if (crosshairRaf !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(crosshairRaf);
    }
    crosshairRaf = null;
    pendingCrosshair = null;
  };
  const flushCrosshair = () => {
    crosshairRaf = null;
    const next = pendingCrosshair;
    pendingCrosshair = null;
    if (!next || !getSync().crosshair) return;
    runGuarded(() => {
      batchHoverUpdates(() => {
        for (const [id, binding] of bindings) {
          if (id !== next.sourceChartId) binding.syncCrosshair(next.sync);
        }
      });
    });
  };
  return {
    crosshair(sourceChartId: string, sync: CrosshairSync | null): void {
      if (!getSync().crosshair) {
        cancelPendingCrosshair();
        return;
      }
      pendingCrosshair = { sourceChartId, sync };
      if (typeof requestAnimationFrame !== "function") {
        flushCrosshair();
        return;
      }
      if (crosshairRaf === null) {
        crosshairRaf = requestAnimationFrame(flushCrosshair);
      }
    },
    visibleRange(sourceChartId: string, range: VisibleTimeRange): void {
      if (!getSync().dateRange) return;
      runGuarded(() => {
        const sourceCutoff = effectiveCutoff(chartEntry(sourceChartId));
        for (const [id, binding] of bindings) {
          if (id === sourceChartId || !binding.view) continue;
          const cutoff = effectiveCutoff(chartEntry(id));
          const synced = clampSyncedDateRange(range, cutoff, sourceCutoff);
          binding.view.syncDateRange(synced.fromTime, synced.toTime);
        }
      });
    },
    timeClick(sourceChartId: string, time: number): void {
      if (!getSync().time) return;
      runGuarded(() => {
        for (const [id, binding] of bindings) {
          if (id !== sourceChartId) binding.syncTimeTo(time);
        }
      });
    },
    jumpToLatest(sourceChartId: string): void {
      const target = bindings.get(sourceChartId);
      if (!target?.view) return;
      const sync = getSync();
      runGuarded(() => {
        target.anchorToLatest();
        if (sync.time || sync.dateRange) {
          for (const [id, binding] of bindings) {
            if (id !== sourceChartId) binding.anchorToLatest();
          }
        }
      });
    },
    dispose(): void {
      cancelPendingCrosshair();
    },
  };
}
