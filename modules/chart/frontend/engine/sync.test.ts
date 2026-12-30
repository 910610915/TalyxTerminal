import { afterEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartBinding, crosshairPriceKey, type BindingEvents, type CrosshairSync } from "../chart/binding";
import { fetchOlderHistory, type HistoryHost } from "../chart/bindingHistory";
import { createPendingFeedBatch, flushFeedBatch, type FeedFlushHost } from "../chart/bindingStream";
import { clampSyncedDateRange, createLayoutSyncDispatcher, type SyncableBinding } from "../chart/layoutSync";
import { ChartFeed } from "../feed";
import { store, type ChartEntry, type PanelUi, type SyncOptions } from "../store";
import type { ChartDocument, ChartState } from "../wire";
import { DrawingController } from "../drawings/controller";
import { ChartView } from "./ChartView";
import { TimeMap } from "./timeMap";
import { chartStyles } from "../styles";

function makeDocument(chartId: string, timeframe = "15m"): ChartDocument {
  return {
    id: chartId,
    instrument: { instrumentId: "binance:BTCUSDT", displaySymbol: "BTCUSDT", venueId: "binance", calendarId: "24_7" },
    series: { seriesId: `binance:BTCUSDT:${timeframe}`, instrumentId: "binance:BTCUSDT", timeframe },
    chartType: "candles",
    projection: {},
    panes: [{ id: "price", height: 3, collapsed: false }],
    indicators: [],
    drawings: {},
    comparisons: [],
    display: {},
    layers: [],
  } as unknown as ChartDocument;
}

function seedFeedChart(
  chartId: string,
  times: number[],
  opts: { hasMoreBefore?: boolean; limitReached?: boolean; partial?: boolean; timeframe?: string } = {},
) {
  const feed = new ChartFeed();
  if (times.length > 0) {
    feed.takeBars({
      type: "bars",
      op: "replace",
      time: times,
      closeTime: times.map(t => t + 60_000),
      open: times.map(() => 100),
      high: times.map(() => 105),
      low: times.map(() => 95),
      close: times.map(() => 102),
      volume: times.map(() => 10),
      hasMoreBefore: opts.hasMoreBefore ?? true,
      limitReached: opts.limitReached ?? false,
      partial: opts.partial ?? false,
      windowRows: times.length,
    });
  } else {
    feed.loaded = true;
    feed.hasMoreBefore = opts.hasMoreBefore ?? false;
    feed.limitReached = opts.limitReached ?? false;
  }
  const doc = makeDocument(chartId, opts.timeframe ?? "15m");
  const chart: ChartState = {
    chartId, revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: doc,
  };
  store.setState(state => ({
    charts: {
      ...state.charts,
      [chartId]: {
        chart, feed, status: null, indicatorErrors: {}, replay: null, error: null,
        hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
        atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null, dataLoading: null,
      } as ChartEntry,
    },
  }));
  return { feed, doc };
}

function makeUi(overrides: Partial<PanelUi> = {}): PanelUi {
  return {
    tool: null,
    magnet: "off",
    weakRange: 10,
    strongRange: 20,
    keepDrawing: false,
    drawingsLocked: false,
    drawingsHidden: false,
    rightPanel: null,
    bottomPanel: null,
    script: null,
    rightWidth: 280,
    replayPick: null,
    dom: false,
    ...overrides,
  } as PanelUi;
}

afterEach(() => {
  store.setState({ charts: {}, alerts: {} });
});

describe("Chart multi-chart sync & crosshair regression rules", () => {
  it("TimeMap continuous logical-to-time round-trips without integer quantization drift across 1m and 1h", () => {
    const start = Date.parse("2026-06-01T00:00:00Z");
    const m1 = 60_000;
    const h1 = 3_600_000;
    const bars1m = {
      time: Array.from({ length: 180 }, (_, i) => start + i * m1),
      closeTime: Array.from({ length: 180 }, (_, i) => start + (i + 1) * m1),
    };
    const bars1h = {
      time: Array.from({ length: 24 }, (_, i) => start + i * h1),
      closeTime: Array.from({ length: 24 }, (_, i) => start + (i + 1) * h1),
    };
    const map1m = new TimeMap(bars1m, { kind: "continuous", step: m1 });
    const map1h = new TimeMap(bars1h, { kind: "continuous", step: h1 });

    // A narrow 20-minute window on 1m maps continuously into a 0.333-bar slice on 1h without widening to 2 hours.
    const fromTime = map1m.toTime(70.25)!;
    const toTime = map1m.toTime(90.75)!;
    expect(toTime - fromTime).toBeCloseTo(20.5 * m1, 0);

    const h1From = map1h.toLogical(fromTime)!;
    const h1To = map1h.toLogical(toTime)!;
    expect(h1To - h1From).toBeCloseTo(20.5 / 60, 6);

    // Round-trip back from 1h preserves the exact window width.
    expect(map1h.toTime(h1From)).toBeCloseTo(fromTime, 0);
    expect(map1h.toTime(h1To)).toBeCloseTo(toTime, 0);
  });

  it("Chart styles do not swallow pointer events on pure-text OHLC legend children and keep PricePlus on the axis", () => {
    expect(chartStyles).not.toContain(".chart-legend-row > * { pointer-events: auto; }");
    expect(chartStyles).toContain(".chart-legend-row :is(button, a, .chart-legend-actions) { pointer-events: auto; }");
    expect(chartStyles).toContain(".chart-price-plus { position: absolute; top: 0; z-index: 3; will-change: transform; transform: translate3d(35%, -50%, 0);");
    expect(chartStyles).toContain('.chart-price-plus[data-side="left"] { transform: translate3d(-35%, -50%, 0); }');
    expect(chartStyles).not.toContain("backdrop-filter: blur(4px)");
  });

  it("crosshairPriceKey matches same instrument across timeframes and separates differing symbols, priceBasis, or adjustment", () => {
    const base = {
      instrument: { instrumentId: "vi2_xau" } as never,
      series: {
        identityVersion: 1 as const, seriesId: "s1", instrumentId: "vi2_xau", capability: "ohlcv" as const,
        timeframe: "1m", priceBasis: "last" as const, sessionScope: "continuous" as const,
        adjustment: "raw" as const, adjustmentAnchor: null, importId: null,
      },
    };
    const otherTf = { ...base, series: { ...base.series, seriesId: "s2", timeframe: "15m" } };
    const otherSymbol = { ...base, instrument: { instrumentId: "vi2_btc" } as never };
    const markBasis = { ...base, series: { ...base.series, priceBasis: "mark" as const } };
    const splitAdj = { ...base, series: { ...base.series, adjustment: "split" as const } };

    expect(crosshairPriceKey(base)).toBe(crosshairPriceKey(otherTf));
    expect(crosshairPriceKey(base)).not.toBe(crosshairPriceKey(otherSymbol));
    expect(crosshairPriceKey(base)).not.toBe(crosshairPriceKey(markBasis));
    expect(crosshairPriceKey(base)).not.toBe(crosshairPriceKey(splitAdj));
  });

  it("ChartBinding.syncCrosshair protects non-synced crosshairs from stale clears and clears siblings on teardown", () => {
    const calls: [number | null, unknown][] = [];
    const emitted: (CrosshairSync | null)[] = [];
    const doc = {
      instrument: { instrumentId: "vi2_xau" },
      series: {
        identityVersion: 1, seriesId: "s1", instrumentId: "vi2_xau", capability: "ohlcv",
        timeframe: "5m", priceBasis: "last", sessionScope: "continuous",
        adjustment: "raw", adjustmentAnchor: null, importId: null,
      },
    };
    const fake = {
      chartId: "c1",
      document: doc,
      view: {
        showCrosshairAt: (time: number | null, opts?: unknown) => calls.push([time, opts]),
        dispose: () => undefined,
      },
      syncedCrosshair: false,
      pointerCrosshairActive: false,
      awayFromLatest: false,
      events: { crosshair: (sync: CrosshairSync | null) => emitted.push(sync) },
      research: { clearRendered: () => undefined },
      eventMarks: { detach: () => undefined },
      series: { disposeAll: () => undefined },
      orderFlow: null,
      stopViewAlertLayout: null,
      controller: null,
    };

    // Clearing when not synced is a no-op (never wipes an active pointer crosshair on cross-pane transition).
    ChartBinding.prototype.syncCrosshair.call(fake, null);
    expect(calls).toEqual([]);

    // Syncing same priceKey forwards exact price; subsequent null clear resets it once.
    const key = crosshairPriceKey(doc as never);
    ChartBinding.prototype.syncCrosshair.call(fake, { time: 2000, price: 105.5, priceKey: key });
    expect(calls).toEqual([[2000, { price: 105.5, hideHorzWithoutPrice: true }]]);
    ChartBinding.prototype.syncCrosshair.call(fake, null);
    ChartBinding.prototype.syncCrosshair.call(fake, null);
    expect(calls).toEqual([
      [2000, { price: 105.5, hideHorzWithoutPrice: true }],
      [null, undefined],
    ]);

    // Tearing down a chart while it owns an active pointer crosshair emits crosshair(null) to clear siblings.
    fake.pointerCrosshairActive = true;
    (ChartBinding.prototype as unknown as { teardown(): void }).teardown.call(fake);
    expect(emitted).toEqual([null]);
    expect(fake.pointerCrosshairActive).toBe(false);
  });

  it("separates sync.time (click jump) from sync.dateRange (pan/zoom visibleRange) and syncs jumpToLatest on either", () => {
    const syncRangeA = vi.fn();
    const syncRangeB = vi.fn();
    const syncTimeA = vi.fn();
    const syncTimeB = vi.fn();
    const anchorA = vi.fn();
    const anchorB = vi.fn();
    const bindings = new Map<string, SyncableBinding>([
      ["h1", { view: { syncDateRange: syncRangeA }, syncCrosshair: vi.fn(), syncTimeTo: syncTimeA, anchorToLatest: anchorA }],
      ["m15", { view: { syncDateRange: syncRangeB }, syncCrosshair: vi.fn(), syncTimeTo: syncTimeB, anchorToLatest: anchorB }],
    ]);
    let sync: SyncOptions = { symbol: false, interval: false, crosshair: false, time: true, dateRange: false, drawings: false };
    const dispatch = createLayoutSyncDispatcher(bindings, () => sync);

    // Pan/zoom (visibleRange) with only sync.time enabled MUST NOT move sibling charts.
    dispatch.visibleRange("h1", { fromTime: 1000, toTime: 5000, centerTime: 3000 });
    expect(syncRangeB).not.toHaveBeenCalled();
    expect(syncTimeB).not.toHaveBeenCalled();

    // Clicking a time point syncs bidirectionally: 1h -> 15m and 15m -> 1h.
    dispatch.timeClick("h1", 2500);
    expect(syncTimeB).toHaveBeenCalledWith(2500);
    expect(syncTimeA).not.toHaveBeenCalled();

    dispatch.timeClick("m15", 4200);
    expect(syncTimeA).toHaveBeenCalledWith(4200);

    // jumpToLatest syncs siblings when sync.time is on.
    dispatch.jumpToLatest("h1");
    expect(anchorA).toHaveBeenCalledTimes(1);
    expect(anchorB).toHaveBeenCalledTimes(1);

    // Enabling dateRange (and disabling time): visibleRange syncs range, timeClick becomes a no-op, jumpToLatest still syncs.
    sync = { symbol: false, interval: false, crosshair: false, time: false, dateRange: true, drawings: false };
    dispatch.visibleRange("h1", { fromTime: 1000, toTime: 5000, centerTime: 3000 });
    expect(syncRangeB).toHaveBeenCalledWith(1000, 5000);
    dispatch.timeClick("h1", 9999);
    expect(syncTimeB).toHaveBeenCalledTimes(1);
    dispatch.jumpToLatest("m15");
    expect(anchorA).toHaveBeenCalledTimes(2);
    expect(anchorB).toHaveBeenCalledTimes(2);

    // With both time and dateRange off, jumpToLatest only affects the clicked chart.
    sync = { symbol: false, interval: false, crosshair: false, time: false, dateRange: false, drawings: false };
    dispatch.jumpToLatest("h1");
    expect(anchorA).toHaveBeenCalledTimes(3);
    expect(anchorB).toHaveBeenCalledTimes(2);
  });

  it("preserves right whitespace margin proportionally across synced replay panes while still blocking future real bars", () => {
    const t0 = 1_700_000_000_000;
    const min = 60_000;
    // Both panes are in replay at cutoff = t0 + 100m - 1 (last closed bar [t0 + 99m, t0 + 100m)).
    seedFeedChart("r5m", Array.from({ length: 100 }, (_, i) => t0 + i * min));
    seedFeedChart("r1h", Array.from({ length: 100 }, (_, i) => t0 + i * min));
    const cutoff = t0 + 100 * min - 1;
    store.setState(state => ({
      charts: {
        ...state.charts,
        r5m: { ...state.charts.r5m, replay: { active: true, at: t0 + 99 * min, end: false } },
        r1h: { ...state.charts.r1h, replay: { active: true, at: t0 + 99 * min, end: false } },
      },
    }));

    const syncRange1h = vi.fn();
    const bindings = new Map<string, SyncableBinding>([
      ["r5m", { view: { syncDateRange: vi.fn() }, syncCrosshair: vi.fn(), syncTimeTo: vi.fn(), anchorToLatest: vi.fn() }],
      ["r1h", { view: { syncDateRange: syncRange1h }, syncCrosshair: vi.fn(), syncTimeTo: vi.fn(), anchorToLatest: vi.fn() }],
    ]);
    const dispatch = createLayoutSyncDispatcher(bindings, () => ({
      symbol: false, interval: false, crosshair: false, time: false, dateRange: true, drawings: false, replay: true,
    }));

    // 1. Source pane shows bars [t0 + 10m .. cutoff] plus 10m of normal right whitespace (toTime = cutoff + 10m).
    // Synced replay pane MUST keep the full right whitespace and NOT yank left or clamp toTime to cutoff!
    dispatch.visibleRange("r5m", { fromTime: t0 + 10 * min, toTime: cutoff + 10 * min, centerTime: t0 + 60 * min });
    expect(syncRange1h).toHaveBeenLastCalledWith(t0 + 10 * min, cutoff + 10 * min);

    // 2. Slightly different replay cutoffs (e.g., 5m at 10:15 with 15m right whitespace, 1h closed at 10:00):
    // preserves the exact 15m proportional right whitespace past 1h's cutoff without revealing future bars 10:00..10:15!
    expect(clampSyncedDateRange(
      { fromTime: t0, toTime: t0 + 130 * min },
      t0 + 100 * min, // target cutoff
      t0 + 115 * min, // source cutoff -> 15m whitespace past sourceCutoff
    )).toEqual({ fromTime: t0 - 15 * min, toTime: t0 + 115 * min });

    // 3. Live source pane (sourceCutoff === null) scrolled past target replay cutoff still clamps strictly to cutoff!
    expect(clampSyncedDateRange(
      { fromTime: t0 + 50 * min, toTime: t0 + 150 * min },
      t0 + 100 * min,
      null,
    )).toEqual({ fromTime: t0, toTime: t0 + 100 * min });
  });

  it("coalesces burst crosshair sync calls to once per animation frame and cancels cleanly on dispose", () => {
    const syncCrossA = vi.fn();
    const syncCrossB = vi.fn();
    const bindings = new Map<string, SyncableBinding>([
      ["c1", { view: null, syncCrosshair: syncCrossA, syncTimeTo: vi.fn(), anchorToLatest: vi.fn() }],
      ["c2", { view: null, syncCrosshair: syncCrossB, syncTimeTo: vi.fn(), anchorToLatest: vi.fn() }],
    ]);
    const rafQueue = new Map<number, FrameRequestCallback>();
    let nextId = 1;
    const origRaf = globalThis.requestAnimationFrame;
    const origCancel = globalThis.cancelAnimationFrame;
    globalThis.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      const id = nextId++;
      rafQueue.set(id, cb);
      return id;
    }) as typeof requestAnimationFrame;
    globalThis.cancelAnimationFrame = ((id: number) => {
      rafQueue.delete(id);
    }) as typeof cancelAnimationFrame;
    try {
      const sync: SyncOptions = { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false };
      const dispatch = createLayoutSyncDispatcher(bindings, () => sync);
      dispatch.crosshair("c1", { time: 1000, price: 10, priceKey: "k" });
      dispatch.crosshair("c1", { time: 2000, price: 20, priceKey: "k" });
      dispatch.crosshair("c1", { time: 3000, price: 30, priceKey: "k" });
      expect(syncCrossB).not.toHaveBeenCalled();
      expect(rafQueue.size).toBe(1);
      const [[id, cb]] = [...rafQueue.entries()];
      rafQueue.delete(id);
      cb(16);
      expect(syncCrossB).toHaveBeenCalledTimes(1);
      expect(syncCrossB).toHaveBeenCalledWith({ time: 3000, price: 30, priceKey: "k" });
      expect(syncCrossA).not.toHaveBeenCalled();

      dispatch.crosshair("c1", { time: 4000, price: 40, priceKey: "k" });
      expect(rafQueue.size).toBe(1);
      dispatch.dispose();
      expect(rafQueue.size).toBe(0);
    } finally {
      globalThis.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = origCancel;
    }
  });

  it("ChartView.timeAtClient resolves plot and bottom time scale clicks while rejecting price scales, separators, and empty bars", () => {
    const makeFakeView = (barCount: number) => ({
      bars: { time: Array.from({ length: barCount }, (_, i) => 1_000_000 + i * 60_000) },
      element: { getBoundingClientRect: () => ({ left: 100, right: 700, top: 50, bottom: 450 }) },
      chart: {
        timeScale: () => ({ width: () => 500, height: () => 30 }),
        priceScale: (side: string) => ({ width: () => (side === "left" ? 40 : 60) }),
      },
      paneAt: (clientX: number, clientY: number) => {
        const x = clientX - 100 - 40;
        if (x < 0 || x > 500) return null;
        // Pane 0 occupies y=[50, 350], separator y=(350, 420), bottom time scale y=[420, 450].
        if (clientY >= 50 && clientY <= 350) return { pane: 0, paneId: "price", x, y: clientY - 50 };
        return null;
      },
      timeAtX: (x: number) => 1_000_000 + Math.round(x) * 1_000,
    });

    const loaded = makeFakeView(100);
    // Main K-line plot click: clientX=240 -> x=100.
    expect(ChartView.prototype.timeAtClient.call(loaded, 240, 200)).toBe(1_100_000);
    // Bottom time scale click: clientX=340 -> x=200, clientY=435 in [420, 450].
    expect(ChartView.prototype.timeAtClient.call(loaded, 340, 435)).toBe(1_200_000);
    // Left price scale (clientX=120 -> x=-20) and right price scale (clientX=660 -> x=520) are rejected.
    expect(ChartView.prototype.timeAtClient.call(loaded, 120, 200)).toBeNull();
    expect(ChartView.prototype.timeAtClient.call(loaded, 660, 200)).toBeNull();
    // Right-bottom corner (price scale under time scale) is rejected.
    expect(ChartView.prototype.timeAtClient.call(loaded, 660, 435)).toBeNull();
    // Pane separator gap (y=380) is rejected.
    expect(ChartView.prototype.timeAtClient.call(loaded, 240, 380)).toBeNull();
    // Empty bars chart is rejected.
    const empty = makeFakeView(0);
    expect(ChartView.prototype.timeAtClient.call(empty, 240, 200)).toBeNull();
  });

  it("ignores pan drags, drawing tools, replayPick, drawings, event badges, alert lines, price scale, and non-single clicks", () => {
    const timeClicks: number[] = [];
    const badgeClicks: unknown[] = [];
    let drawingHit: unknown = null;
    let badgeHit: unknown = null;
    let alertLineHit = false;
    let onPriceScale = false;
    let timeAtClientResult: number | null = 1_700_000_000_000;
    let controllerInteracting = false;
    let selectedDrawingId: string | null = null;

    const binding = {
      ui: makeUi(),
      events: { timeClick: (t: number) => timeClicks.push(t) } as Partial<BindingEvents>,
      eventCallbacks: { onHover: vi.fn(), onClick: (hit: unknown) => badgeClicks.push(hit) },
      eventMarks: { badgeAt: () => badgeHit },
      controller: {
        isInteracting: () => controllerInteracting,
        get selected() { return selectedDrawingId; },
      },
      clickGesture: null as { x: number; y: number; pointerId?: number; moved: boolean; blocked: boolean } | null,
      pointerPressed: false,
      dragCoasting: false,
      lastCoastRangeAt: 0,
      view: {
        onPriceScale: () => onPriceScale,
        paneAt: (clientX: number, clientY: number) => (clientY <= 300 ? { pane: 0, paneId: "price", x: clientX, y: clientY } : null),
        layer: () => ({ hit: () => drawingHit }),
        hasAlertLineAt: () => alertLineHit,
        timeAtClient: () => timeAtClientResult,
      },
      isBlockedTarget: null as unknown as (target: EventTarget | null) => boolean,
      isTimeClickBlocked: null as unknown as (event: MouseEvent) => boolean,
    };
    const proto = ChartBinding.prototype as unknown as {
      isBlockedTarget(target: EventTarget | null): boolean;
      isTimeClickBlocked(event: MouseEvent): boolean;
      onPointerDown(event: PointerEvent): void;
      onPointerMove(event: PointerEvent): void;
      onWindowPointerUp(event: PointerEvent): void;
      onCanvasClick(event: MouseEvent): void;
    };
    binding.isBlockedTarget = proto.isBlockedTarget.bind(binding);
    binding.isTimeClickBlocked = proto.isTimeClickBlocked.bind(binding);

    const simulateClick = (opts: {
      downX?: number; downY?: number; moveX?: number; moveY?: number; upX?: number; upY?: number;
      button?: number; detail?: number; shiftKey?: boolean; target?: EventTarget | null;
      betweenDownAndClick?: () => void;
    } = {}) => {
      const downX = opts.downX ?? 200;
      const downY = opts.downY ?? 150;
      const upX = opts.upX ?? downX;
      const upY = opts.upY ?? downY;
      const target = opts.target ?? null;
      proto.onPointerDown.call(binding, {
        button: opts.button ?? 0, clientX: downX, clientY: downY, pointerId: 1, isPrimary: true, target,
      } as unknown as PointerEvent);
      if (opts.moveX !== undefined || opts.moveY !== undefined) {
        proto.onPointerMove.call(binding, {
          clientX: opts.moveX ?? downX, clientY: opts.moveY ?? downY, pointerId: 1,
        } as unknown as PointerEvent);
      }
      opts.betweenDownAndClick?.();
      proto.onCanvasClick.call(binding, {
        button: opts.button ?? 0, detail: opts.detail ?? 1, clientX: upX, clientY: upY,
        altKey: false, ctrlKey: false, metaKey: false, shiftKey: opts.shiftKey ?? false,
        target, stopPropagation: vi.fn(), preventDefault: vi.fn(),
      } as unknown as MouseEvent);
    };

    // 1. Plain single left click on plot (within <= 4px jitter) triggers timeClick.
    simulateClick({ downX: 200, downY: 150, upX: 202, upY: 152 });
    expect(timeClicks).toEqual([1_700_000_000_000]);

    // 2. Single left click on bottom time scale (paneAt returns null, timeAtClient resolves) triggers timeClick.
    timeAtClientResult = 1_700_003_600_000;
    simulateClick({ downX: 220, downY: 340 });
    expect(timeClicks).toEqual([1_700_000_000_000, 1_700_003_600_000]);

    // 3. Pan drag (> 4px travel, including drag-out-and-back) never triggers.
    simulateClick({ downX: 200, downY: 150, upX: 210, upY: 150 });
    simulateClick({ downX: 200, downY: 150, moveX: 260, moveY: 150, upX: 200, upY: 150 });
    expect(timeClicks).toHaveLength(2);

    // 4. Right click, double click (detail=2), and modifier click never trigger.
    simulateClick({ button: 2 });
    simulateClick({ detail: 2 });
    simulateClick({ shiftKey: true });
    expect(timeClicks).toHaveLength(2);

    // 5. Armed drawing tool (even a 1-click tool that disarms before click fires) never triggers.
    binding.ui = makeUi({ tool: "hline" });
    simulateClick({ betweenDownAndClick: () => { binding.ui = makeUi({ tool: null }); } });
    expect(timeClicks).toHaveLength(2);

    // 6. Active replayPick mode never triggers.
    binding.ui = makeUi({ replayPick: "c1" });
    simulateClick();
    binding.ui = makeUi({ replayPick: null });
    expect(timeClicks).toHaveLength(2);

    // 7. Clicking an existing drawing/handle or active drawing interaction never triggers.
    drawingHit = { drawing: { id: "d1" }, hit: { kind: "handle", handle: { id: "a:0", kind: "anchor" } } };
    simulateClick();
    drawingHit = null;
    controllerInteracting = true;
    simulateClick();
    controllerInteracting = false;
    expect(timeClicks).toHaveLength(2);

    // 8. Clicking an event badge opens the badge callback and never triggers timeClick.
    badgeHit = { key: "earnings:1" };
    simulateClick();
    badgeHit = null;
    expect(badgeClicks.at(-1)).toEqual({ key: "earnings:1" });
    expect(timeClicks).toHaveLength(2);

    // 9. Clicking a draggable alert line never triggers.
    alertLineHit = true;
    simulateClick();
    alertLineHit = false;
    expect(timeClicks).toHaveLength(2);

    // 10. Clicking on the price scale or outside valid bars never triggers.
    onPriceScale = true;
    simulateClick();
    onPriceScale = false;
    timeAtClientResult = null;
    simulateClick();
    timeAtClientResult = 1_700_003_600_000;
    expect(timeClicks).toHaveLength(2);

    // 11. Clicking an interactive control (button/link/menu/dialog/toolbar) never triggers.
    simulateClick({ target: { closest: (sel: string) => (sel.includes("button") ? {} : null) } as unknown as EventTarget });
    expect(timeClicks).toHaveLength(2);

    // 12. Clicking blank plot space to deselect a selected drawing never triggers timeClick;
    // the subsequent click once deselected DOES trigger, and clicking the bottom time scale while selected still syncs.
    selectedDrawingId = "d1";
    simulateClick({
      downX: 200,
      downY: 150,
      betweenDownAndClick: () => { selectedDrawingId = null; },
    });
    expect(timeClicks).toHaveLength(2);
    simulateClick({ downX: 200, downY: 150 });
    expect(timeClicks).toHaveLength(3);

    selectedDrawingId = "d2";
    simulateClick({ downX: 220, downY: 340 });
    expect(timeClicks).toHaveLength(4);
    selectedDrawingId = null;

    // 13. Arresting an in-flight kinetic scroll glide with a click does not trigger timeClick,
    // whereas clicking once the glide stops (or after a slow non-coasting pan) works normally.
    proto.onPointerDown.call(binding, { button: 0, clientX: 200, clientY: 150, pointerId: 1, isPrimary: true, target: null } as unknown as PointerEvent);
    proto.onPointerMove.call(binding, { clientX: 260, clientY: 150, pointerId: 1 } as unknown as PointerEvent);
    proto.onWindowPointerUp.call(binding, { pointerId: 1 } as unknown as PointerEvent);
    expect(binding.dragCoasting).toBe(true);
    // Simulate a kinetic-scroll range tick after release.
    binding.lastCoastRangeAt = Date.now();
    simulateClick({ downX: 200, downY: 150 });
    expect(timeClicks).toHaveLength(4);
    // Next click after glide has been arrested triggers normally.
    simulateClick({ downX: 200, downY: 150 });
    expect(timeClicks).toHaveLength(5);
  });

  it("DrawingController.selected ignores deleted or hidden drawings that are no longer on any layer", () => {
    const drawings = new Set<string>(["d1"]);
    const layer = {
      focus: { selected: "d1" as string | null },
      drawing: (id: string) => (drawings.has(id) ? { id } : undefined),
    };
    const fakeController = {
      surface: { layers: () => [layer] },
    };
    const getter = Object.getOwnPropertyDescriptor(DrawingController.prototype, "selected")!.get!;
    expect(getter.call(fakeController)).toBe("d1");
    // Deleting or hiding the drawing via DrawingBar clears its presence on the layer.
    drawings.delete("d1");
    expect(getter.call(fakeController)).toBeNull();
  });

  it("syncTimeTo preserves pending target while waiting for calendar build and clamps out-of-horizon future timestamps to latest", () => {
    const syncCenterOn = vi.fn((time: number) => time <= 30_000);
    const fetchOlder = vi.fn();
    seedFeedChart("c5", [10_000, 20_000, 30_000], { hasMoreBefore: false, limitReached: false });

    // Waiting for calendar/view build with loaded bars still records keepCenterAt instead of dropping it.
    const pendingBinding = {
      chartId: "c5",
      disposed: false,
      keepCenterAt: null as number | null,
      view: null as { syncCenterOn(time: number): boolean } | null,
      fetchOlder,
    };
    ChartBinding.prototype.syncTimeTo.call(pendingBinding, 20_000);
    expect(pendingBinding.keepCenterAt).toBe(20_000);

    // Once built, a timestamp beyond calendar future horizon (syncCenterOn returns false) clamps to latest bar.
    pendingBinding.view = { syncCenterOn };
    ChartBinding.prototype.syncTimeTo.call(pendingBinding, 999_999);
    expect(syncCenterOn).toHaveBeenNthCalledWith(1, 999_999);
    expect(syncCenterOn).toHaveBeenNthCalledWith(2, 30_000);
    expect(pendingBinding.keepCenterAt).toBeNull();
  });

  it("flushFeedBatch preserves backfilling=true when documentChanged rebuilt the view and already started a backfill", () => {
    const { doc } = seedFeedChart("c6", [50_000, 60_000], { hasMoreBefore: true, limitReached: false });
    const oldView = { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() };
    const rebuiltView = { setFormat: vi.fn(), setBars: vi.fn(), centerOn: vi.fn(), resetView: vi.fn() };
    let currentView = oldView;
    const state = { backfilling: false, keepCenterAt: 10_000 as number | null };
    const host: FeedFlushHost = {
      chartId: "c6",
      get view() { return currentView as never; },
      document: doc,
      futureFor: doc.series.seriesId,
      barsSeries: doc.series.seriesId,
      barsTimeframe: "15m",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      get backfilling() { return state.backfilling; },
      set backfilling(v: boolean) { state.backfilling = v; },
      get keepCenterAt() { return state.keepCenterAt; },
      clearKeepCenter: () => { state.keepCenterAt = null; },
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(() => {
        // Simulate build() rebuilding the view and starting fetchOlder({ to: 10_000 }).
        currentView = rebuiltView;
        state.backfilling = true;
      }),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };
    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, { chartId: "c6", revision: 2, drawingGroup: "g", canUndo: false, canRedo: false, document: doc });
    expect(state.backfilling).toBe(true);
  });

  it("ChartBinding.syncTimeTo centers immediately in-window, backfills older history without echo, and clamps when exhausted", () => {
    const syncCenterOn = vi.fn(() => true);
    const centerOn = vi.fn(() => true);
    const setBars = vi.fn();
    const setScale = vi.fn();
    const fetchOlder = vi.fn();

    // Case 1: target inside loaded window -> direct syncCenterOn, clears any stale keepCenterAt.
    const { feed } = seedFeedChart("c2", [10_000, 20_000, 30_000], { hasMoreBefore: true, limitReached: false });
    const fakeBinding = {
      chartId: "c2",
      disposed: false,
      keepCenterAt: 5_000 as number | null,
      view: { syncCenterOn, centerOn, setFormat: vi.fn(), setBars, setScale, resetView: vi.fn() },
      fetchOlder,
    };
    ChartBinding.prototype.syncTimeTo.call(fakeBinding, 20_000);
    expect(syncCenterOn).toHaveBeenCalledWith(20_000);
    expect(fakeBinding.keepCenterAt).toBeNull();
    expect(fetchOlder).not.toHaveBeenCalled();

    // Case 2: target earlier than window with hasMoreBefore -> sets keepCenterAt and calls fetchOlder({ to }).
    syncCenterOn.mockClear();
    ChartBinding.prototype.syncTimeTo.call(fakeBinding, 4_000);
    expect(fakeBinding.keepCenterAt).toBe(4_000);
    expect(fetchOlder).toHaveBeenCalledWith({ to: 4_000 });
    expect(syncCenterOn).not.toHaveBeenCalled();

    // When backfilled bars replace the window, flushFeedBatch centers with interactive=false (no echo) and clears keepCenterAt.
    feed.takeBars({
      type: "bars", op: "replace",
      time: [2_000, 4_000, 10_000, 20_000, 30_000],
      closeTime: [3_000, 5_000, 11_000, 21_000, 31_000],
      open: [1, 1, 1, 1, 1], high: [2, 2, 2, 2, 2], low: [1, 1, 1, 1, 1], close: [2, 2, 2, 2, 2], volume: [1, 1, 1, 1, 1],
      hasMoreBefore: true, limitReached: false, windowRows: 5,
    });
    const host: FeedFlushHost = {
      chartId: "c2",
      view: fakeBinding.view as never,
      document: makeDocument("c2", "15m"),
      futureFor: "binance:BTCUSDT:15m",
      barsSeries: "binance:BTCUSDT:15m",
      barsTimeframe: "15m",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      backfilling: true,
      get keepCenterAt() { return fakeBinding.keepCenterAt; },
      setKeepCenter: v => { fakeBinding.keepCenterAt = v; },
      clearKeepCenter: () => { fakeBinding.keepCenterAt = null; },
      fetchOlder,
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };
    const batch = createPendingFeedBatch();
    batch.replace = true;
    flushFeedBatch(host, batch, null);
    expect(setBars).toHaveBeenCalledWith(feed.bars, feed.boxSize, { centerAt: 4_000, interactive: false });
    expect(setScale).toHaveBeenCalledWith({ auto: true });
    expect(centerOn).not.toHaveBeenCalled();
    expect(fakeBinding.keepCenterAt).toBeNull();

    // Case 3: history exhausted (!hasMoreBefore) -> clamps safely to earliest bar;
    // sliding window allows backfilling even when limitReached flag is set.
    fetchOlder.mockClear();
    syncCenterOn.mockClear();
    feed.hasMoreBefore = false;
    ChartBinding.prototype.syncTimeTo.call(fakeBinding, 500);
    expect(syncCenterOn).toHaveBeenCalledWith(2_000);
    expect(fetchOlder).not.toHaveBeenCalled();

    syncCenterOn.mockClear();
    feed.hasMoreBefore = true;
    feed.limitReached = true;
    ChartBinding.prototype.syncTimeTo.call(fakeBinding, 500);
    expect(fetchOlder).toHaveBeenCalledWith({ to: 500 });
    expect(syncCenterOn).not.toHaveBeenCalled();
  });

  it("handles rapid consecutive time clicks during an in-flight backfill without dropping the newer target or clobbering loading state", async () => {
    const { feed, doc } = seedFeedChart("c3", [50_000, 60_000], { hasMoreBefore: true, limitReached: false });
    const resolvers: ((body: unknown) => void)[] = [];
    const requests: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn((_path: string, init?: { body?: string }) => {
          requests.push(init?.body ? JSON.parse(init.body) : null);
          return new Promise(resolve => {
            resolvers.push(body => resolve({ ok: true, status: 200, json: async () => body }));
          });
        }),
      },
    } as unknown as ModuleContext;

    const centerOn = vi.fn(() => true);
    const syncCenterOn = vi.fn(() => true);
    const setBars = vi.fn();
    const setScale = vi.fn();
    const state = {
      chartId: "c3",
      disposed: false,
      backfilling: false,
      backfillToken: 0,
      keepCenterAt: null as number | null,
      view: { centerOn, syncCenterOn, setFormat: vi.fn(), setBars, setScale, resetView: vi.fn() },
      fetchOlder(range: { to: number } | { bars: number }) {
        fetchOlderHistory(historyHost, range);
      },
    };
    const historyHost: HistoryHost = {
      ctx,
      chartId: "c3",
      document: doc,
      barsSeries: doc.series.seriesId,
      view: state.view as never,
      get disposed() { return state.disposed; },
      get backfilling() { return state.backfilling; },
      set backfilling(v: boolean) { state.backfilling = v; },
      get backfillToken() { return state.backfillToken; },
      set backfillToken(v: number) { state.backfillToken = v; },
      showFocus: vi.fn(),
      settleKeepCenter: (completedRange, failed) =>
        (ChartBinding.prototype as unknown as { settleKeepCenter(r?: { to: number } | { bars: number }, f?: boolean): void })
          .settleKeepCenter.call(state, completedRange, failed),
      fetchOlder: range => state.fetchOlder(range),
    };

    // Click 1: target T1 = 30_000 -> starts backfill request #1.
    ChartBinding.prototype.syncTimeTo.call(state, 30_000);
    expect(requests).toEqual([{ chartId: "c3", to: 30_000 }]);
    expect(state.keepCenterAt).toBe(30_000);
    expect(state.backfilling).toBe(true);

    // Click 2 while request #1 is still in flight: earlier target T2 = 10_000 overrides keepCenterAt.
    ChartBinding.prototype.syncTimeTo.call(state, 10_000);
    expect(state.keepCenterAt).toBe(10_000);
    expect(requests).toHaveLength(1);

    // Request #1 delivers bars back to 25_000 (covers T1, still newer than T2=10_000).
    feed.takeBars({
      type: "bars", op: "replace",
      time: [25_000, 30_000, 50_000, 60_000],
      closeTime: [26_000, 31_000, 51_000, 61_000],
      open: [1, 1, 1, 1], high: [2, 2, 2, 2], low: [1, 1, 1, 1], close: [2, 2, 2, 2], volume: [1, 1, 1, 1],
      hasMoreBefore: true, limitReached: false, windowRows: 4,
    });
    const flushHost: FeedFlushHost = {
      chartId: "c3",
      view: state.view as never,
      document: doc,
      futureFor: doc.series.seriesId,
      barsSeries: doc.series.seriesId,
      barsTimeframe: "15m",
      barsInstrument: "binance:BTCUSDT",
      barsBrick: false,
      get backfilling() { return state.backfilling; },
      set backfilling(v: boolean) { state.backfilling = v; },
      get keepCenterAt() { return state.keepCenterAt; },
      setKeepCenter: v => { state.keepCenterAt = v; },
      clearKeepCenter: () => { state.keepCenterAt = null; },
      fetchOlder: range => state.fetchOlder(range),
      series: { rebuildAllIndicators: vi.fn(), resetAllComparisons: vi.fn(), getIndicator: vi.fn(), getComparison: vi.fn() } as never,
      documentChanged: vi.fn(),
      scaleStale: () => false,
      build: vi.fn(),
      format: () => ({ precision: 2, minMove: 0.01 }),
      syncIndicators: vi.fn(),
      syncComparisons: vi.fn(),
      syncResearch: vi.fn(),
      syncEventMarks: vi.fn(),
      showFocus: vi.fn(),
      resendView: vi.fn(),
      onBarsReplaced: vi.fn(),
    };
    const batch1 = createPendingFeedBatch();
    batch1.replace = true;
    flushFeedBatch(flushHost, batch1, null);

    // Flush immediately chained request #2 for T2 = 10_000 without prematurely centering on T1.
    expect(centerOn).not.toHaveBeenCalled();
    expect(requests).toEqual([{ chartId: "c3", to: 30_000 }, { chartId: "c3", to: 10_000 }]);
    expect(state.backfilling).toBe(true);

    // Request #1's HTTP response settles late; stale token must NOT wipe request #2's backfilling or dataLoading state.
    resolvers[0]({ loaded: true, reachedStart: false, limitReached: false });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(state.backfilling).toBe(true);
    expect(store.getState().charts.c3.dataLoading).toBe("history");

    // Request #2 delivers bars back to 5_000 -> centers on latest target T2 = 10_000 with interactive=false.
    feed.takeBars({
      type: "bars", op: "replace",
      time: [5_000, 10_000, 25_000, 50_000, 60_000],
      closeTime: [6_000, 11_000, 26_000, 51_000, 61_000],
      open: [1, 1, 1, 1, 1], high: [2, 2, 2, 2, 2], low: [1, 1, 1, 1, 1], close: [2, 2, 2, 2, 2], volume: [1, 1, 1, 1, 1],
      hasMoreBefore: true, limitReached: false, windowRows: 5,
    });
    const batch2 = createPendingFeedBatch();
    batch2.replace = true;
    flushFeedBatch(flushHost, batch2, null);
    expect(setBars).toHaveBeenLastCalledWith(feed.bars, feed.boxSize, { centerAt: 10_000, interactive: false });
    expect(setScale).toHaveBeenCalledWith({ auto: true });
    expect(centerOn).not.toHaveBeenCalled();
    expect(state.keepCenterAt).toBeNull();

    // Request #2's HTTP response settles -> clears dataLoading cleanly.
    resolvers[1]({ loaded: true, reachedStart: false, limitReached: false });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(state.backfilling).toBe(false);
    expect(store.getState().charts.c3.dataLoading).toBeNull();
  });

  it("chains a pending time-sync backfill when an in-flight scroll backfill returns loaded=false", async () => {
    const { doc } = seedFeedChart("c4", [50_000, 60_000], { hasMoreBefore: true, limitReached: false });
    const resolvers: ((body: unknown) => void)[] = [];
    const requests: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn((_path: string, init?: { body?: string }) => {
          requests.push(init?.body ? JSON.parse(init.body) : null);
          return new Promise(resolve => {
            resolvers.push(body => resolve({ ok: true, status: 200, json: async () => body }));
          });
        }),
      },
    } as unknown as ModuleContext;

    const centerOn = vi.fn(() => true);
    const setScale = vi.fn();
    const state = {
      chartId: "c4",
      disposed: false,
      backfilling: false,
      backfillToken: 0,
      keepCenterAt: null as number | null,
      view: { centerOn, syncCenterOn: vi.fn(() => true), setScale },
      fetchOlder(range: { to: number } | { bars: number }) {
        fetchOlderHistory(historyHost, range);
      },
    };
    const historyHost: HistoryHost = {
      ctx,
      chartId: "c4",
      document: doc,
      barsSeries: doc.series.seriesId,
      view: state.view as never,
      get disposed() { return state.disposed; },
      get backfilling() { return state.backfilling; },
      set backfilling(v: boolean) { state.backfilling = v; },
      get backfillToken() { return state.backfillToken; },
      set backfillToken(v: number) { state.backfillToken = v; },
      showFocus: vi.fn(),
      settleKeepCenter: (completedRange, failed) =>
        (ChartBinding.prototype as unknown as { settleKeepCenter(r?: { to: number } | { bars: number }, f?: boolean): void })
          .settleKeepCenter.call(state, completedRange, failed),
      fetchOlder: range => state.fetchOlder(range),
    };

    // An existing scroll backfill ({ bars: 5000 }) is already in flight when the user clicks an earlier time T=15_000.
    state.fetchOlder({ bars: 5000 });
    ChartBinding.prototype.syncTimeTo.call(state, 15_000);
    expect(state.keepCenterAt).toBe(15_000);
    expect(requests).toEqual([{ chartId: "c4", bars: 5000 }]);

    // Scroll backfill finishes with loaded=false while history is still available -> immediately chains { to: 15_000 }.
    resolvers[0]({ loaded: false, reachedStart: false, limitReached: false });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(requests).toEqual([{ chartId: "c4", bars: 5000 }, { chartId: "c4", to: 15_000 }]);
    expect(state.backfilling).toBe(true);
    expect(store.getState().charts.c4.dataLoading).toBe("history");

    // If that follow-up reaches start without loading more bars, settleKeepCenter clamps to earliest bar (50_000).
    resolvers[1]({ loaded: false, reachedStart: true, limitReached: false });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(centerOn).toHaveBeenCalledWith(50_000, false);
    expect(setScale).toHaveBeenCalledWith({ auto: true });
    expect(state.keepCenterAt).toBeNull();
    expect(state.backfilling).toBe(false);
    expect(store.getState().charts.c4.dataLoading).toBeNull();
  });
});
