/* Multi-chart layout sync dispatch: crosshair, date range (pan/zoom), clicked time (point jump), and jump-to-latest. */
export interface LayoutSyncOptions { symbol: boolean; interval: boolean; crosshair: boolean; time: boolean; dateRange: boolean }
interface CrosshairSync { time: number; price: number | null; priceKey: string }
interface VisibleTimeRange { fromTime: number; toTime: number; centerTime: number }

export interface SyncableBinding {
  view: { syncDateRange(from: number, to: number): void } | null;
  syncCrosshair(sync: CrosshairSync | null): void;
  syncTimeTo(time: number): void;
  anchorToLatest(): void;
}

export function createLayoutSyncDispatcher(
  bindings: ReadonlyMap<string, SyncableBinding>,
  getSync: () => LayoutSyncOptions,
) {
  let syncing = false;
  const runGuarded = (fn: () => void) => {
    if (syncing) return;
    syncing = true;
    try {
      fn();
    } finally {
      syncing = false;
    }
  };
  return {
    crosshair(sourceChartId: string, sync: CrosshairSync | null): void {
      if (!getSync().crosshair) return;
      runGuarded(() => {
        for (const [id, binding] of bindings) {
          if (id !== sourceChartId) binding.syncCrosshair(sync);
        }
      });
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
  };
}
