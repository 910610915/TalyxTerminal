/* Multi-chart layout sync dispatch: crosshair, date range (pan/zoom), clicked time (point jump), and jump-to-latest. */
import { batchHoverUpdates, type SyncOptions } from "../store";
import type { CrosshairSync, VisibleTimeRange } from "./binding";

export interface SyncableBinding {
  view: { syncDateRange(from: number, to: number): void } | null;
  syncCrosshair(sync: CrosshairSync | null): void;
  syncTimeTo(time: number): void;
  anchorToLatest(): void;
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
        for (const [id, binding] of bindings) {
          if (id !== sourceChartId && binding.view) binding.view.syncDateRange(range.fromTime, range.toTime);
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
