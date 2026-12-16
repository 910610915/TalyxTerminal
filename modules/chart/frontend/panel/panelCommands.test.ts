import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartFeed } from "../feed";
import type { ChartBinding } from "../chart/binding";
import {
  DEFAULT_FAVORITES,
  chartEntry,
  dispatchPanelCommand,
  newPanelUi,
  registerPanelCommander,
  registerPanelEmptyHandler,
  removeChartFromPanels,
  store,
  type ChartEntry,
  type Layout,
} from "../store";
import type { ChartState } from "../wire";
import { executeChartNavigation, executePanelCommand } from "./panelCommands";

function mkChart(chartId: string, revision = 1): ChartState {
  return {
    chartId,
    revision,
    drawingGroup: "g",
    canUndo: false,
    canRedo: false,
    document: {
      id: chartId,
      instrument: { instrumentId: "okx:BTC/USDT", venueId: "okx", symbol: "BTC/USDT", displaySymbol: "BTC/USDT", identityVersion: 1 },
      series: { seriesId: "s1", timeframe: "1h", priceBasis: "last", adjustment: "not_applicable" },
      chartType: "candles",
      projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [],
      drawings: {},
      comparisons: [],
      display: {},
      layers: [],
    },
  } as unknown as ChartState;
}

function mkEntry(chartId: string, times: number[] = [1000, 2000, 3000]): ChartEntry {
  const feed = new ChartFeed();
  feed.bars = {
    time: [...times],
    closeTime: times.map(t => t + 1000),
    open: times.map(() => 100),
    high: times.map(() => 105),
    low: times.map(() => 95),
    close: times.map(() => 102),
    volume: times.map(() => 10),
  };
  feed.loaded = true;
  feed.hasMoreBefore = true;
  feed.limitReached = false;
  return {
    chart: mkChart(chartId),
    status: null,
    indicatorErrors: {},
    replay: null,
    error: null,
    feed,
    hover: null,
    pricePointer: null,
    selectedDrawing: null,
    focus: null,
    exchangeZone: "UTC",
    atStart: false,
    autoScale: true,
    footprintDegraded: null,
    heatmapState: null,
    domBook: null,
  };
}

function mkLayout(charts: string[], arrangement = "1"): Layout {
  return {
    arrangement,
    charts,
    active: charts[0],
    sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
    favorites: DEFAULT_FAVORITES,
  };
}

function mkCtx(onCreate?: () => string): ModuleContext {
  let seq = 1;
  return {
    routes: {
      fetch: async (path: string, init: { body: string }) => {
        const body = JSON.parse(init.body);
        if (path === "/charts/create") {
          const id = onCreate ? onCreate() : `chart-new-${seq++}`;
          return { ok: true, json: async () => mkChart(id) };
        }
        if (path === "/charts/open") {
          return { ok: true, json: async () => mkChart(body.chartId) };
        }
        return { ok: true, json: async () => ({}) };
      },
      websocket: () => ({
        binaryType: "arraybuffer",
        close: () => undefined,
        onopen: null,
        onmessage: null,
        onerror: null,
        onclose: null,
      }),
    },
  } as unknown as ModuleContext;
}

describe("executePanelCommand", () => {
  beforeEach(() => {
    store.setState({
      charts: { c1: mkEntry("c1"), c2: mkEntry("c2"), c3: mkEntry("c3") },
      layouts: { p1: mkLayout(["c1"], "1") },
      ui: { p1: newPanelUi() },
      overlays: {},
    });
  });

  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {}, overlays: {} });
  });

  it("arranges layout, sets sync/locks/dom/rightPanel and returns final panel state", async () => {
    const ctx = mkCtx(() => "c-copy");
    const result = await executePanelCommand(ctx, "p1", {
      arrangement: "2h",
      sync: { symbol: true, interval: true, drawings: true },
      lockedCharts: { c1: true },
      dom: true,
      rightPanel: "alerts",
    });

    expect(result).toEqual({
      panelId: "p1",
      arrangement: "2h",
      charts: ["c1", "c-copy"],
      activeChartId: "c1",
      sync: { symbol: true, interval: true, crosshair: true, time: false, dateRange: false, drawings: true },
      lockedCharts: { c1: true },
      dom: true,
      rightPanel: "alerts",
    });

    const cleared = await executePanelCommand(ctx, "p1", {
      charts: ["c2", "c3"],
      activeChartId: "c3",
      lockedCharts: { c2: true },
      rightPanel: null,
    });
    expect(cleared).toMatchObject({
      arrangement: "2h",
      charts: ["c2", "c3"],
      activeChartId: "c3",
      lockedCharts: { c2: true },
      rightPanel: null,
    });
    expect(store.getState().charts.c1).toBeUndefined();
  });

  it("rejects mismatched chart count, duplicates, and unknown arrangements", async () => {
    const ctx = mkCtx();
    await expect(executePanelCommand(ctx, "p1", { arrangement: "nope" })).rejects.toThrow(/Unknown layout arrangement/);
    await expect(executePanelCommand(ctx, "p1", { arrangement: "2h", charts: ["c1"] })).rejects.toThrow(/expects 2 charts/);
    await expect(executePanelCommand(ctx, "p1", { charts: ["c1", "c1"] })).rejects.toThrow(/duplicate/);
    await expect(executePanelCommand(ctx, "missing", { dom: true })).rejects.toThrow(/No Chart panel/);
  });
});

describe("executeChartNavigation", () => {
  beforeEach(() => {
    store.setState({
      charts: { c1: mkEntry("c1", [1000, 2000, 3000, 4000]) },
      layouts: { p1: mkLayout(["c1"], "1") },
      ui: { p1: newPanelUi() },
    });
  });

  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {} });
  });

  it("dispatches goto_time, goto_range, jump_latest, reset_view and set_auto_scale", async () => {
    const resetView = vi.fn();
    const setScale = vi.fn();
    const jumpToLatest = vi.fn();
    const binding = {
      view: {
        resetView,
        setScale,
        visibleRange: () => ({ from: 1, to: 3 }),
      },
    } as unknown as ChartBinding;

    const gotoRes = await executeChartNavigation("c1", binding, jumpToLatest, {
      type: "navigate", requestId: "r1", op: "goto_time", at: 500,
    });
    expect(chartEntry("c1").focus).toEqual({ at: 500 });
    expect(gotoRes).toMatchObject({ chartId: "c1", op: "goto_time", backfilling: true, from: 2000, to: 4000 });

    await executeChartNavigation("c1", binding, jumpToLatest, {
      type: "navigate", requestId: "r2", op: "goto_range", from: 1500, to: 3500,
    });
    expect(chartEntry("c1").focus).toEqual({ from: 1500, to: 3500 });

    await executeChartNavigation("c1", binding, jumpToLatest, {
      type: "navigate", requestId: "r3", op: "jump_latest",
    });
    expect(jumpToLatest).toHaveBeenCalledTimes(1);

    await executeChartNavigation("c1", binding, jumpToLatest, {
      type: "navigate", requestId: "r4", op: "set_auto_scale", autoScale: false,
    });
    expect(setScale).toHaveBeenCalledWith({ auto: false });
    expect(chartEntry("c1").autoScale).toBe(false);

    await executeChartNavigation("c1", binding, jumpToLatest, {
      type: "navigate", requestId: "r5", op: "reset_view",
    });
    expect(resetView).toHaveBeenCalledTimes(1);
    expect(chartEntry("c1").autoScale).toBe(true);
  });

  it("fails with ui_required when view is not mounted", async () => {
    await expect(
      executeChartNavigation("c1", undefined, () => undefined, {
        type: "navigate", requestId: "r6", op: "reset_view",
      }),
    ).rejects.toThrow(/view is not ready/);
  });
});

describe("removeChartFromPanels", () => {
  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {} });
  });

  it("shrinks multi-chart layouts and triggers empty-panel close when last chart is deleted", () => {
    const onEmpty = vi.fn();
    const stop = registerPanelEmptyHandler("p1", onEmpty);
    try {
      store.setState({
        charts: { c1: mkEntry("c1"), c2: mkEntry("c2") },
        layouts: { p1: mkLayout(["c1", "c2"], "2h") },
        ui: { p1: newPanelUi() },
      });
      removeChartFromPanels("c1");
      expect(store.getState().layouts.p1.arrangement).toBe("1");
      expect(store.getState().layouts.p1.charts).toEqual(["c2"]);
      expect(store.getState().layouts.p1.active).toBe("c2");
      expect(onEmpty).not.toHaveBeenCalled();

      removeChartFromPanels("c2");
      expect(store.getState().layouts.p1.charts).toEqual([]);
      expect(onEmpty).toHaveBeenCalledTimes(1);
    } finally {
      stop();
    }
  });
});

describe("dispatchPanelCommand deduplication and active selection", () => {
  it("deduplicates duplicate requestIds across streams and prefers the active panel when panelId is omitted", async () => {
    const acks: unknown[] = [];
    const ctx = {
      routes: {
        fetch: async (_path: string, init: { body: string }) => {
          acks.push(JSON.parse(init.body));
          return { ok: true, json: async () => ({}) };
        },
      },
    } as unknown as ModuleContext;
    const called: string[] = [];
    const stop1 = registerPanelCommander("p1", async () => { called.push("p1"); return { panelId: "p1" }; }, () => false);
    const stop2 = registerPanelCommander("p2", async () => { called.push("p2"); return { panelId: "p2" }; }, () => true);
    try {
      dispatchPanelCommand(ctx, "req-dedup-1", { dom: true });
      dispatchPanelCommand(ctx, "req-dedup-1", { dom: true });
      await new Promise(resolve => setTimeout(resolve, 10));
      expect(called).toEqual(["p2"]);
      expect(acks).toEqual(expect.arrayContaining([
        expect.objectContaining({ requestId: "req-dedup-1", ok: true, result: { panelId: "p2" } }),
        expect.objectContaining({ requestId: "req-dedup-1", ok: false, ignored: true }),
      ]));
    } finally {
      stop1();
      stop2();
    }
  });
});
