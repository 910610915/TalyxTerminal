import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartFeed, MAX_BARS } from "./feed";
import { createAnchoredVwapAccumulator, type AnchoredVwapPrefix } from "./drawings/statisticalOverlays";
import { buildOverlayRuntimeData } from "./drawings/geometry";
import { buildViewSyncPayload, fetchOlderHistory, showChartFocus } from "./chart/bindingHistory";
import { computeEventQueryWindow } from "./chart/bindingOverlays";
import { ChartOverlayManager, syncGeometryBarsCache } from "./engine/chartViewOverlays";
import { ChartBinding } from "./chart/binding";
import { store, type ChartEntry } from "./store";
import type { Bars } from "./engine/bars";
import type { ChartDocument } from "./wire";

function makeColumnar(count: number, startMs = 1_609_459_200_000, stepMs = 60_000): Bars {
  const time: number[] = new Array(count);
  const closeTime: number[] = new Array(count);
  const open: number[] = new Array(count);
  const high: number[] = new Array(count);
  const low: number[] = new Array(count);
  const close: number[] = new Array(count);
  const volume: (number | null)[] = new Array(count);
  for (let i = 0; i < count; i++) {
    const o = 100 + (i % 7);
    const c = o + 1;
    time[i] = startMs + i * stepMs;
    closeTime[i] = startMs + (i + 1) * stepMs;
    open[i] = o;
    high[i] = c + 1;
    low[i] = o - 1;
    close[i] = c;
    volume[i] = 10 + (i % 5);
  }
  return { time, closeTime, open, high, low, close, volume };
}

function makeBars(count: number, startMs = 1_609_459_200_000, stepMs = 60_000) {
  const out = [];
  for (let i = 0; i < count; i++) {
    const o = 100 + Math.sin(i * 0.1) * 5;
    const c = o + Math.cos(i * 0.13) * 2;
    const h = Math.max(o, c) + 1.5;
    const l = Math.min(o, c) - 1.5;
    out.push({
      time: startMs + i * stepMs,
      open: o,
      high: h,
      low: l,
      close: c,
      volume: 50 + (i % 11) * 7,
    });
  }
  return out;
}

describe("Chart v0.3.90 sliding window, long AVWAP, event cap, VRVP, and UI rules", () => {
  it("unifies frontend MAX_BARS to 50,000 and tracks hasMoreAfter", () => {
    expect(MAX_BARS).toBe(50_000);
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_000, 2_000],
      closeTime: [2_000, 3_000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
      limitReached: false,
    });
    expect(feed.hasMoreAfter).toBe(true);
    expect(feed.hasMoreBefore).toBe(true);
    feed.reset(2);
    expect(feed.hasMoreAfter).toBe(false);
  });

  it("Anchored VWAP with pre-window prefix matches full direct calculation within < 1e-9 and preserves missing-volume semantics", () => {
    const allBars = makeBars(1_000);
    const anchorIdx = 50;
    const winIdx = 600;
    const anchorPoint = [{ timestamp: allBars[anchorIdx].time, value: allBars[anchorIdx].close }];

    const fullAcc = createAnchoredVwapAccumulator(anchorPoint, allBars);
    const directValues = fullAcc.points.slice(winIdx - anchorIdx).map(p => p.value);

    // Compute prefix over [anchorIdx, winIdx).
    let cumPV = 0;
    let cumV = 0;
    for (let i = anchorIdx; i < winIdx; i++) {
      const b = allBars[i];
      cumPV += ((b.high + b.low + b.close) / 3) * b.volume;
      cumV += b.volume;
    }
    const prefix: AnchoredVwapPrefix = { cumPV, cumV, missingVolumeCount: 0, hasGap: false };
    const windowBars = allBars.slice(winIdx);
    const prefixedAcc = createAnchoredVwapAccumulator(anchorPoint, windowBars, prefix);

    expect(prefixedAcc.points).toHaveLength(windowBars.length);
    for (let i = 0; i < windowBars.length; i++) {
      expect(prefixedAcc.points[i].value).not.toBeNull();
      expect(Math.abs((prefixedAcc.points[i].value as number) - (directValues[i] as number))).toBeLessThan(1e-9);
    }

    // Missing volume in prefix sets all in-window values to null (exact parity with statisticalOverlays.ts).
    const missingPrefix: AnchoredVwapPrefix = { cumPV, cumV, missingVolumeCount: 1, hasGap: false };
    const runtime = buildOverlayRuntimeData("anchored_vwap", anchorPoint, windowBars, undefined, undefined, null, missingPrefix);
    expect(runtime.anchoredVwap?.every(p => p.value === null)).toBe(true);
  });

  it("caps event query window end at active window end when hasMoreAfter is true", () => {
    const start2021 = Date.UTC(2021, 3, 1);
    const end2021 = Date.UTC(2021, 3, 15);
    const now2026 = Date.UTC(2026, 6, 1);
    const bars = { time: [start2021, end2021], closeTime: [start2021 + 60_000, end2021 + 60_000] };

    const histWin = computeEventQueryWindow(bars, "1m", now2026, null, true);
    expect(histWin.end).toBe("2021-04-16");

    const liveWin = computeEventQueryWindow(bars, "1m", now2026, null, false);
    expect(liveWin.end).toBe("2026-07-08");
  });

  it("forces VRVP view sync payload to explicit {left, right} (following=false) when hasMoreAfter is true", () => {
    const times = [1_000, 2_000, 3_000, 4_000, 5_000];
    const shown = { from: 1, to: 4, following: true, rightMargin: 5 };

    expect(buildViewSyncPayload(shown, times, false)).toEqual({ bars: 4, rightMargin: 5 });
    expect(buildViewSyncPayload(shown, times, true)).toEqual({ left: 2_000, right: 5_000, rightMargin: 5 });
  });

  it("updates geometryBars() incrementally in O(1) on forming tick and O(delta) on append without reallocating the array", () => {
    const bars: Bars = {
      time: [1_000, 2_000, 3_000],
      closeTime: [2_000, 3_000, 4_000],
      open: [10, 11, 12],
      high: [12, 13, 14],
      low: [9, 10, 11],
      close: [11, 12, 13],
      volume: [100, 200, 300],
    };
    const fakeManager = Object.create(ChartOverlayManager.prototype) as {
      host: { getBars(): Bars };
      geometry: unknown;
      geometryBars(): { time: number; close: number; high: number; volume: number | null }[];
    };
    fakeManager.host = { getBars: () => bars };
    fakeManager.geometry = null;

    const first = fakeManager.geometryBars();
    expect(first).toHaveLength(3);
    expect(first[2].close).toBe(13);

    // Forming tick mutates tail in place with identical array reference!
    bars.close[2] = 13.75;
    bars.high[2] = 14.25;
    bars.volume[2] = 350;
    const afterTick = fakeManager.geometryBars();
    expect(afterTick).toBe(first);
    expect(afterTick[2].close).toBe(13.75);
    expect(afterTick[2].high).toBe(14.25);
    expect(afterTick[2].volume).toBe(350);

    // Append pushes only the new bar onto the existing array!
    bars.time.push(4_000);
    bars.closeTime.push(5_000);
    bars.open.push(13.75);
    bars.high.push(15);
    bars.low.push(13);
    bars.close.push(14.5);
    bars.volume.push(400);
    const afterAppend = fakeManager.geometryBars();
    expect(afterAppend).toBe(first);
    expect(afterAppend).toHaveLength(4);
    expect(afterAppend[3].close).toBe(14.5);
  });

  it("shows jump-to-latest when hasMoreAfter is true and calls /charts/jump-latest on anchorToLatest", async () => {
    const chartId = "c-hist-jump";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_000, 2_000],
      closeTime: [2_000, 3_000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
      limitReached: false,
    });
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: {
          chart: null, status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true,
        } as ChartEntry,
      },
    }));

    const awayValues: boolean[] = [];
    const fetchSpy = vi.fn(() => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ switched: true, rows: 10_000 }),
    }));
    const fakeBinding = Object.create(ChartBinding.prototype) as {
      chartId: string;
      ctx: ModuleContext;
      view: { isAwayFromLatest(): boolean; anchorToLatest(): void };
      awayFromLatest: boolean;
      keepCenterAt: number | null;
      anchorOnNextReplace: boolean;
      disposed: boolean;
      onAwayFromLatest?: (away: boolean) => void;
    };
    fakeBinding.chartId = chartId;
    fakeBinding.ctx = { routes: { fetch: fetchSpy } } as unknown as ModuleContext;
    fakeBinding.view = { isAwayFromLatest: () => false, anchorToLatest: vi.fn() };
    fakeBinding.awayFromLatest = false;
    fakeBinding.keepCenterAt = null;
    fakeBinding.anchorOnNextReplace = false;
    fakeBinding.disposed = false;
    fakeBinding.onAwayFromLatest = away => awayValues.push(away);

    (ChartBinding.prototype as unknown as { updateAwayFromLatest(): void }).updateAwayFromLatest.call(fakeBinding);
    expect(awayValues).toEqual([true]);

    ChartBinding.prototype.anchorToLatest.call(fakeBinding);
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(fetchSpy).toHaveBeenCalledWith("/charts/jump-latest", expect.objectContaining({ method: "POST" }));
  });

  it("allows forward Go-To-Date focus jump when hasMoreAfter is true", () => {
    const chartId = "c-fwd-focus";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_000, 2_000],
      closeTime: [2_000, 3_000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
      limitReached: false,
    });
    const doc = {
      id: chartId,
      instrument: { instrumentId: "okx:BTC/USDT" },
      series: { seriesId: "s-btc-1m" },
    } as unknown as ChartDocument;
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: {
          chart: { chartId, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null,
          focus: { at: 99_000, instrumentId: "okx:BTC/USDT", seriesId: "s-btc-1m" },
          exchangeZone: "UTC", atStart: false, autoScale: true,
        } as ChartEntry,
      },
    }));

    const fetchOlder = vi.fn();
    showChartFocus({
      ctx: {} as ModuleContext,
      chartId,
      document: doc,
      barsSeries: "s-btc-1m",
      view: { centerOn: vi.fn(), showTimes: vi.fn() },
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder,
    });
    expect(fetchOlder).toHaveBeenCalledWith({ to: 99_000 });
  });

  it("enforces MAX_BARS left-trim and interior-revision replace flag on splice", () => {
    const feed = new ChartFeed();
    const initial = makeColumnar(MAX_BARS);
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      ...initial,
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: false,
      hasMoreAfter: false,
      limitReached: false,
    });
    const events: Array<{ kind: string; replace?: boolean }> = [];
    feed.listen(ev => events.push(ev));

    // Splice adding 5 bars past MAX_BARS trims back to MAX_BARS and emits replace=true.
    const extra = makeColumnar(5, initial.time[MAX_BARS - 1]! + 60_000);
    feed.takeBars({
      type: "bars",
      op: "splice",
      replay: false,
      start: MAX_BARS,
      ...extra,
    });
    expect(feed.bars.time.length).toBe(MAX_BARS);
    expect(feed.hasMoreBefore).toBe(true);
    expect(events.at(-1)).toEqual({ kind: "bars", replace: true });

    // Interior splice revising older brick emits replace=true so geometryBars invalidates cleanly.
    events.length = 0;
    const revStart = MAX_BARS - 3;
    const revised = makeColumnar(3, feed.bars.time[revStart]!);
    feed.takeBars({
      type: "bars",
      op: "splice",
      replay: false,
      start: revStart,
      ...revised,
    });
    expect(feed.bars.time.length).toBe(MAX_BARS);
    expect(events.at(-1)).toEqual({ kind: "bars", replace: true });
  });

  it("updates awayFromLatest when backfill returns loaded=0 with hasMoreAfter=false", async () => {
    const chartId = "c-reattach-away";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [1_000, 2_000],
      closeTime: [2_000, 3_000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: true,
      limitReached: false,
    });
    const doc = {
      id: chartId,
      instrument: { instrumentId: "okx:BTC/USDT" },
      series: { seriesId: "s-btc-1m" },
    } as unknown as ChartDocument;
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: {
          chart: { chartId, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null,
          focus: null, exchangeZone: "UTC", atStart: false, autoScale: true,
        } as ChartEntry,
      },
    }));
    const ctx = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          json: async () => ({ loaded: 0, reachedStart: false, limitReached: false, hasMoreAfter: false, reattached: true }),
        })),
      },
    } as unknown as ModuleContext;
    const updateAwayFromLatest = vi.fn();
    const host = {
      ctx,
      chartId,
      document: doc,
      barsSeries: "s-btc-1m",
      view: { centerOn: vi.fn(), showTimes: vi.fn() },
      disposed: false,
      backfilling: false,
      showFocus: vi.fn(),
      fetchOlder: vi.fn(),
      updateAwayFromLatest,
    };
    fetchOlderHistory(host, { bars: 5000, direction: "forward" });
    await vi.waitFor(() => {
      expect(updateAwayFromLatest).toHaveBeenCalledTimes(1);
    });
    expect(feed.hasMoreAfter).toBe(false);
  });

  it("syncGeometryBarsCache tracks tail open changes and rebuilds cleanly after explicit invalidation", () => {
    const bars = makeColumnar(10);
    const first = syncGeometryBarsCache(bars, null);
    expect(first.bars).toHaveLength(10);

    // Tail open mutation updates in place instead of returning stale open.
    bars.open[9] = 999.5;
    const afterOpen = syncGeometryBarsCache(bars, first);
    expect(afterOpen.bars).toBe(first.bars);
    expect(afterOpen.bars[9]!.open).toBe(999.5);

    // Interior bar mutation with unchanged tail requires explicit invalidation (null) to rebuild.
    bars.close[3] = 777.25;
    const rebuilt = syncGeometryBarsCache(bars, null);
    expect(rebuilt.bars).not.toBe(first.bars);
    expect(rebuilt.bars[3]!.close).toBe(777.25);
  });

  it("resolveAvwapPrefix applies error cooldown (no infinite retry storm) and caps cache size at 128", async () => {
    const chartId = "c-avwap-backoff";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars",
      op: "replace",
      replay: false,
      time: [500_000, 560_000],
      closeTime: [560_000, 620_000],
      open: [10, 11],
      high: [12, 13],
      low: [9, 10],
      close: [11, 12],
      volume: [5, 6],
      priceFormat: { precision: 2, minMove: 0.01 },
      hasMoreBefore: true,
      hasMoreAfter: false,
      limitReached: false,
    });
    const doc = {
      id: chartId,
      chartType: "candles",
      instrument: { instrumentId: "okx:BTC/USDT" },
      series: { seriesId: "s-avwap-1m" },
    } as unknown as ChartDocument;
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: {
          chart: { chartId, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null,
          focus: null, exchangeZone: "UTC", atStart: false, autoScale: true,
        } as ChartEntry,
      },
    }));

    const fetchMock = vi.fn(async () => ({ ok: false, status: 500, json: async () => ({ message: "err" }) }));
    const fakeBinding = Object.assign(Object.create(ChartBinding.prototype), {
      chartId,
      ctx: { routes: { fetch: fetchMock } },
      document: doc,
      disposed: false,
      view: { redrawDrawingLayers: vi.fn() },
      avwapPrefixes: new Map(),
      avwapInflight: new Set(),
      avwapFailedUntil: new Map(),
      avwapSeriesId: "",
    });
    const drawing = { id: "d1", tool: "anchored_vwap", points: [{ time: 100_000, price: 10 }] };
    // First call fires request, rejects -> cooldown engaged.
    expect(fakeBinding.resolveAvwapPrefix(drawing)).toBeNull();
    await vi.waitFor(() => {
      expect(fakeBinding.avwapFailedUntil.size).toBe(1);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // Repeated redraws during cooldown MUST NOT trigger new requests.
    expect(fakeBinding.resolveAvwapPrefix(drawing)).toBeNull();
    expect(fakeBinding.resolveAvwapPrefix(drawing)).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
