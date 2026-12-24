import { afterEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { fetchOlderHistory, getHistoryNotice, setHistoryNotice, type HistoryHost } from "./bindingHistory";
import { ChartFeed } from "../feed";
import { clearDataLoading, setDataLoading, store, upsertAlert, type ChartEntry } from "../store";
import type { Alert, ChartDocument, ChartState } from "../wire";

function seedChart(seriesId = "s1") {
  const feed = new ChartFeed();
  feed.takeBars({
    type: "bars", op: "replace",
    time: [1_000, 2_000], closeTime: [2_000, 3_000],
    open: [10, 11], high: [12, 13], low: [9, 10], close: [11, 12], volume: [100, 200],
    hasMoreBefore: true, limitReached: false, windowRows: 2,
  });
  const doc = {
    id: "c1",
    instrument: { instrumentId: "binance:BTCUSDT", displaySymbol: "BTCUSDT", venueId: "binance", calendarId: "24_7" },
    series: { seriesId, instrumentId: "binance:BTCUSDT", timeframe: "1h" },
    chartType: "candles",
    projection: {},
    panes: [{ id: "price", height: 3, collapsed: false }],
    indicators: [],
    drawings: {},
    comparisons: [],
    display: {},
    layers: [],
  } as unknown as ChartDocument;
  const chart: ChartState = {
    chartId: "c1", revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: doc,
  };
  store.setState({
    charts: {
      c1: {
        chart, feed, status: null, indicatorErrors: {}, replay: null, error: null,
        hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
        atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null, dataLoading: null,
      } as ChartEntry,
    },
  });
  return { feed, doc };
}

afterEach(() => {
  store.setState({ charts: {}, alerts: {} });
});

describe("dataLoading lifecycle and alert revision upsert", () => {
  it("clears 'history' dataLoading even if the host unmounted/disposed mid-request, without wiping a newer series", async () => {
    const { doc } = seedChart("s1");
    let resolveFetch!: (value: unknown) => void;
    const ctx = {
      routes: {
        fetch: vi.fn(() => new Promise(resolve => {
          resolveFetch = (body: unknown) => resolve({ ok: true, status: 200, json: async () => body });
        })),
      },
    } as unknown as ModuleContext;

    const host: HistoryHost & { disposed: boolean } = {
      ctx,
      chartId: "c1",
      document: doc,
      barsSeries: "s1",
      view: null,
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder: vi.fn(),
    };

    fetchOlderHistory(host, { bars: 500 });
    expect(store.getState().charts.c1.dataLoading).toBe("history");

    // Simulate ChartCell unmount/remount while request is still in flight.
    host.disposed = true;
    resolveFetch({ loaded: false, reachedStart: false, limitReached: false });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(store.getState().charts.c1.dataLoading).toBeNull();

    // If a newer series replaced the chart before an older backfill finishes, do NOT wipe the new series' state.
    const { doc: doc2 } = seedChart("s2");
    const host2: HistoryHost & { disposed: boolean } = {
      ...host,
      document: doc2,
      barsSeries: "s2",
      disposed: false,
      backfilling: false,
    };
    fetchOlderHistory(host2, { bars: 500 });
    expect(store.getState().charts.c1.dataLoading).toBe("history");
    // Switch chart in store to s3 with its own active "history" load.
    seedChart("s3");
    setDataLoading("c1", "history");
    resolveFetch({ loaded: false, reachedStart: false, limitReached: false });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(store.getState().charts.c1.dataLoading).toBe("history");
    clearDataLoading("c1", "history");
    expect(store.getState().charts.c1.dataLoading).toBeNull();
  });

  it("upserts updated alert revisions immediately without regressing newer revisions", () => {
    const a1 = { id: "a1", revision: 2 } as unknown as Alert;
    const a2 = { id: "a1", revision: 3 } as unknown as Alert;
    const stale = { id: "a1", revision: 1 } as unknown as Alert;
    upsertAlert(a1);
    expect(store.getState().alerts.a1.revision).toBe(2);
    upsertAlert(a2);
    expect(store.getState().alerts.a1.revision).toBe(3);
    upsertAlert(stale);
    expect(store.getState().alerts.a1.revision).toBe(3);
  });

  it("records restrained historyNotice and invokes onNotice when Bybit/exchange ceiling stops left-scroll cleanly", async () => {
    const { doc } = seedChart("s_bybit");
    const onNotice = vi.fn();
    const clearLeftEdgeReveal = vi.fn();
    const ctx = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          status: 200,
          json: async () => ({
            loaded: 0,
            reachedStart: false,
            limitReached: false,
            hasMoreAfter: false,
            historyNotice: "Bybit only provides the latest ~1,000 trades for today's 1s chart.",
          }),
        })),
      },
    } as unknown as ModuleContext;
    const host: HistoryHost & { disposed: boolean } = {
      ctx,
      chartId: "c1",
      document: doc,
      barsSeries: "s_bybit",
      view: { centerOn: vi.fn(), showTimes: vi.fn(), clearLeftEdgeReveal },
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder: vi.fn(),
      onNotice,
    };

    setHistoryNotice("c1", null);
    fetchOlderHistory(host, { bars: 5000, direction: "backward" });
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(clearLeftEdgeReveal).toHaveBeenCalledTimes(1);
    expect(onNotice).toHaveBeenCalledTimes(1);
    expect(getHistoryNotice("c1")).toContain("Bybit");
    expect(store.getState().charts.c1.feed.hasMoreBefore).toBe(true);

    // Repeating the same left-edge nudge with identical notice does NOT spam duplicate toast alerts.
    fetchOlderHistory(host, { bars: 5000, direction: "backward" });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(onNotice).toHaveBeenCalledTimes(1);
    setHistoryNotice("c1", null);
  });

  it("clears pending left-edge reveal flag when a backfill request rejects", async () => {
    const { doc } = seedChart("s_err");
    const clearLeftEdgeReveal = vi.fn();
    const ctx = {
      routes: {
        fetch: vi.fn(async () => Promise.reject(new Error("network down"))),
      },
    } as unknown as ModuleContext;
    const host: HistoryHost & { disposed: boolean } = {
      ctx,
      chartId: "c1",
      document: doc,
      barsSeries: "s_err",
      view: { centerOn: vi.fn(), showTimes: vi.fn(), clearLeftEdgeReveal },
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder: vi.fn(),
    };

    expect(fetchOlderHistory(host, { bars: 5000, direction: "backward" })).toBe(true);
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(clearLeftEdgeReveal).toHaveBeenCalledTimes(1);
    expect(host.backfilling).toBe(false);
  });
});
