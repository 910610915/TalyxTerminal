import { afterEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartBinding } from "./binding";
import { BindingCalendarController, decideCalendarSync } from "./bindingCalendar";
import type { CrosshairAt } from "../engine/ChartView";
import type { EventBadgeHit } from "../engine/eventMarksPrimitive";
import { ChartFeed } from "../feed";
import { newPanelUi, store, type ChartEntry, type ChartState } from "../store";
import { drawingFocusTime, isDrawingEffectivelyHidden } from "../rail/ObjectsPanel";
import type { ChartDocument, Drawing } from "../wire";

const SAMPLE_BADGE: EventBadgeHit = {
  kind: "standing",
  key: "E:1000",
  barTime: 1000,
  mark: "E",
  events: [],
  x: 120,
  y: 280,
};

function makeCrosshairHarness(options: {
  tool?: ReturnType<typeof newPanelUi>["tool"];
  interacting?: boolean;
  alertOwnsCursor?: boolean;
  badge?: EventBadgeHit | null;
} = {}) {
  let crosshairHandler: ((at: CrosshairAt | null) => void) | null = null;
  let alertOwnsCursor = options.alertOwnsCursor ?? false;
  let interacting = options.interacting ?? false;
  let badge: EventBadgeHit | null = options.badge ?? null;
  const hoveredEvents: (EventBadgeHit | null)[] = [];
  const hoveredLabels: unknown[] = [];
  const element = { style: { cursor: "" } };
  const ui = { ...newPanelUi(), tool: options.tool ?? null };

  const arm = vi.fn((tool: typeof ui.tool) => {
    element.style.cursor = tool ? "crosshair" : "";
  });
  const setAlertEditing = vi.fn();

  const view = {
    pricePane: 0,
    priceAt: () => 100,
    paneIdAt: () => "price",
    alertLineOwnsCursor: () => alertOwnsCursor,
    setAlertEditing,
    onReadout: () => () => undefined,
    onCrosshair: (listener: (at: CrosshairAt | null) => void) => {
      crosshairHandler = listener;
      return () => undefined;
    },
    onVisibleRange: () => () => undefined,
    chart: { priceScale: () => ({ width: () => 0 }) },
  };

  const binding = {
    chartId: "c-cursor",
    element,
    ui,
    view,
    document: null,
    pointerInside: true,
    pointerPressed: false,
    syncedCrosshair: false,
    pointerCrosshairActive: false,
    controller: {
      arm,
      setOptions: vi.fn(),
      isInteracting: () => interacting,
    },
    eventMarks: {
      badgeAt: () => badge,
    },
    eventCallbacks: {
      onHover: (hit: EventBadgeHit | null) => hoveredEvents.push(hit),
      onClick: vi.fn(),
    },
    onLabelHover: (hit: unknown) => hoveredLabels.push(hit),
    series: {
      hitLabel: () => null,
    },
    events: {
      crosshair: vi.fn(),
    },
    orderFlow: null,
    drawingOptions: () => ({}),
    showDrawings: vi.fn(),
  };

  (ChartBinding.prototype as unknown as { wireViewEvents(v: unknown): void }).wireViewEvents.call(binding, view);

  return {
    binding,
    element,
    hoveredEvents,
    hoveredLabels,
    arm,
    emitCrosshair(at: CrosshairAt | null) {
      crosshairHandler?.(at);
    },
    setUi(patch: Partial<typeof ui>) {
      ChartBinding.prototype.setUi.call(binding, { ...binding.ui, ...patch });
    },
    setAlertOwnsCursor(owned: boolean) { alertOwnsCursor = owned; },
    setInteracting(active: boolean) { interacting = active; },
    setBadge(next: EventBadgeHit | null) { badge = next; },
  };
}

describe("ChartBinding crosshair cursor ownership", () => {
  it("preserves armed drawing tool crosshair cursor across crosshair moves over empty canvas and event badges", () => {
    const h = makeCrosshairHarness({ badge: SAMPLE_BADGE });
    // Idle hover on event badge sets pointer cursor and emits badge hover.
    h.emitCrosshair({ index: 0, time: 1000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("pointer");
    expect(h.hoveredEvents.at(-1)).toBe(SAMPLE_BADGE);

    // Arming a drawing tool switches cursor to crosshair and clears stale badge hover.
    h.setUi({ tool: "trendline" });
    expect(h.element.style.cursor).toBe("crosshair");
    expect(h.hoveredEvents.at(-1)).toBeNull();

    // Moving crosshair over empty plot or over an event badge MUST NOT wipe the crosshair cursor.
    h.emitCrosshair({ index: 1, time: 2000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("crosshair");
    expect(h.hoveredEvents.at(-1)).toBeNull();

    h.setBadge(null);
    h.emitCrosshair({ index: 2, time: 3000, x: 200, y: 150, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("crosshair");

    // Disarming restores normal badge pointer hover and empty default cursor.
    h.setUi({ tool: null });
    expect(h.element.style.cursor).toBe("");
    h.setBadge(SAMPLE_BADGE);
    h.emitCrosshair({ index: 3, time: 4000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("pointer");
    expect(h.hoveredEvents.at(-1)).toBe(SAMPLE_BADGE);
  });

  it("never steals cursor from active drawing drag or alert-line hover", () => {
    const h = makeCrosshairHarness({ badge: SAMPLE_BADGE });

    // Active drawing drag (tool === null, controller.isInteracting() === true) suppresses badge cursor/hover takeover.
    h.element.style.cursor = "grabbing";
    h.setInteracting(true);
    h.emitCrosshair({ index: 0, time: 1000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("grabbing");
    expect(h.hoveredEvents.at(-1)).toBeNull();

    // Alert line resize cursor stays intact when alert line owns the cursor.
    h.setInteracting(false);
    h.element.style.cursor = "ns-resize";
    h.setAlertOwnsCursor(true);
    h.emitCrosshair({ index: 1, time: 2000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("ns-resize");

    // Moving off badge when idle clears cursor back to "".
    h.setAlertOwnsCursor(false);
    h.setBadge(null);
    h.emitCrosshair({ index: 2, time: 3000, x: 240, y: 120, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("");
  });

  it("clears its own badge pointer cursor if a drawing drag starts directly from an event badge", () => {
    const h = makeCrosshairHarness({ badge: SAMPLE_BADGE });

    // Hovering an event badge gives binding ownership of the pointer cursor.
    h.emitCrosshair({ index: 0, time: 1000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("pointer");

    // Starting a drawing drag (tool === null, controller.isInteracting() === true) without overwriting element.style.cursor
    // must release the stale badge pointer cursor instead of leaking it across the chart.
    h.setInteracting(true);
    h.emitCrosshair({ index: 1, time: 2000, x: 160, y: 220, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("");
    expect(h.hoveredEvents.at(-1)).toBeNull();
  });
});

describe("BindingCalendarController & ObjectsPanel helpers", () => {
  afterEach(() => {
    store.setState({ charts: {}, layouts: {}, ui: {} });
  });

  it("re-anchors unconditionally on any backward move (0-day blindspot), skips redundant forward fetches, and avoids exhausted loops", async () => {
    const HOUR = 3_600_000;
    const tLive = Date.UTC(2026, 2, 20, 21, 0, 0);
    const tBack3h = tLive - 3 * HOUR;
    const doc = {
      id: "c-cal",
      instrument: { instrumentId: "mt5:EURUSD", calendarId: "FX" },
      series: { seriesId: "mt5:EURUSD:1h", timeframe: "1h", sessionScope: "regular" },
      drawings: { g1: [] },
    } as unknown as ChartDocument;

    const feed = new ChartFeed();
    feed.bars = {
      time: [tLive - HOUR, tLive],
      closeTime: [tLive, tLive + HOUR],
      open: [1.1, 1.1], high: [1.2, 1.2], low: [1.0, 1.0], close: [1.1, 1.1], volume: [10, 10],
    };
    store.setState({
      charts: {
        "c-cal": {
          chart: { chartId: "c-cal", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc } as ChartState,
          feed,
        } as unknown as ChartEntry,
      },
    });

    const requests: number[] = [];
    let returnEmpty = false;
    const ctx = {
      actions: {
        call: async (_action: string, req: { start: string }) => {
          const startMs = Math.round(Number(req.start) / 1e6);
          requests.push(startMs);
          if (returnEmpty) {
            return {
              timezone: "UTC",
              evidence: "verified",
              coveredFrom: "2026-01-01",
              coveredUntil: "2026-03-21",
              open: [],
              close: [],
              next: null,
              reason: null,
            };
          }
          const open = Array.from({ length: 650 }, (_, i) => `${startMs - 1 + (i + 1) * HOUR}000000`);
          const close = Array.from({ length: 650 }, (_, i) => `${startMs - 1 + (i + 2) * HOUR}000000`);
          return {
            timezone: "UTC",
            evidence: "verified",
            coveredFrom: "2026-01-01",
            coveredUntil: "2027-01-01",
            open,
            close,
            next: null,
            reason: null,
          };
        },
      },
    } as unknown as ModuleContext;

    const applied: number[] = [];
    const ctrl = new BindingCalendarController({
      ctx,
      chartId: "c-cal",
      isDisposed: () => false,
      currentDocument: () => doc,
      currentBarsSeries: () => doc.series.seriesId,
      onApplied: res => applied.push(res.last),
    });

    ctrl.loadForDocument(doc);
    await vi.waitFor(() => expect(applied).toEqual([tLive]));
    expect(ctrl.anchoredAt).toBe(tLive);

    // 3 hours backward (inside old 14-day blindspot) -> MUST re-anchor unconditionally!
    feed.bars.time = [tBack3h - HOUR, tBack3h];
    feed.bars.closeTime = [tBack3h, tBack3h + HOUR];
    ctrl.ensureCoverage(doc, tBack3h);
    await vi.waitFor(() => expect(applied).toEqual([tLive, tBack3h]));
    expect(ctrl.anchoredAt).toBe(tBack3h);
    expect(ctrl.future?.kind).toBe("calendar");
    if (ctrl.future?.kind === "calendar") {
      expect(ctrl.future.open[0]).toBe(tBack3h + HOUR);
    }

    // Forward progression with healthy headroom does NOT trigger extra fetches.
    const callsBeforeStep = requests.length;
    ctrl.ensureCoverage(doc, tBack3h + HOUR);
    await new Promise(r => setTimeout(r, 15));
    expect(requests.length).toBe(callsBeforeStep);

    // Exhausted calendar on a specific anchor does NOT infinite-loop on repeated ensureCoverage calls.
    returnEmpty = true;
    const tEdge = tBack3h - 2 * HOUR;
    feed.bars.time = [tEdge];
    feed.bars.closeTime = [tEdge + HOUR];
    ctrl.ensureCoverage(doc, tEdge);
    await vi.waitFor(() => expect(ctrl.anchoredAt).toBe(tEdge));
    const afterExhaust = requests.length;
    ctrl.ensureCoverage(doc, tEdge);
    await new Promise(r => setTimeout(r, 15));
    expect(requests.length).toBe(afterExhaust);

    expect(decideCalendarSync({
      future: { kind: "calendar", open: [tLive + HOUR], close: [tLive + 2 * HOUR], coveredUntil: tLive + 24 * HOUR },
      lastBarTime: tBack3h,
      anchoredAt: tLive,
      drawingMax: null,
    })).toBe("reanchor");
  });

  it("supersedes stale in-flight fetches on backward jumps, never starves an earlier anchored fetch during fast forward steps, and never retries infinitely on error", async () => {
    const HOUR = 3_600_000;
    const tLive = Date.UTC(2026, 2, 20, 21, 0, 0);
    const tBack10 = tLive - 10 * HOUR;
    const tBack9 = tLive - 9 * HOUR;
    const tBack20 = tLive - 20 * HOUR;
    const doc = {
      id: "c-cal-race",
      instrument: { instrumentId: "mt5:EURUSD", calendarId: "FX" },
      series: { seriesId: "mt5:EURUSD:1h", timeframe: "1h", sessionScope: "regular" },
      drawings: { g1: [] },
    } as unknown as ChartDocument;

    const feed = new ChartFeed();
    feed.bars = {
      time: [tLive - HOUR, tLive],
      closeTime: [tLive, tLive + HOUR],
      open: [1.1, 1.1], high: [1.2, 1.2], low: [1.0, 1.0], close: [1.1, 1.1], volume: [10, 10],
    };
    store.setState({
      charts: {
        "c-cal-race": {
          chart: { chartId: "c-cal-race", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false, document: doc } as ChartState,
          feed,
        } as unknown as ChartEntry,
      },
    });

    type DeferredCall = { startMs: number; resolve: () => void; reject: (err: Error) => void };
    const queue: DeferredCall[] = [];
    const makePage = (startMs: number) => ({
      timezone: "UTC",
      evidence: "verified",
      coveredFrom: "2026-01-01",
      coveredUntil: "2027-01-01",
      open: Array.from({ length: 650 }, (_, i) => `${startMs - 1 + (i + 1) * HOUR}000000`),
      close: Array.from({ length: 650 }, (_, i) => `${startMs - 1 + (i + 2) * HOUR}000000`),
      next: null,
      reason: null,
    });
    const ctx = {
      actions: {
        call: (_action: string, req: { start: string }) => {
          const startMs = Math.round(Number(req.start) / 1e6);
          return new Promise((resolve, reject) => {
            queue.push({ startMs, resolve: () => resolve(makePage(startMs)), reject });
          });
        },
      },
    } as unknown as ModuleContext;

    const applied: number[] = [];
    const ctrl = new BindingCalendarController({
      ctx,
      chartId: "c-cal-race",
      isDisposed: () => false,
      currentDocument: () => doc,
      currentBarsSeries: () => doc.series.seriesId,
      onApplied: res => applied.push(res.last),
    });

    // 1. Initial load resolves at tLive.
    ctrl.loadForDocument(doc);
    await vi.waitFor(() => expect(queue).toHaveLength(1));
    queue[0].resolve();
    await vi.waitFor(() => expect(applied).toEqual([tLive]));

    // 2. Jump backward to tBack10 (in-flight), then step forward to tBack9 BEFORE it finishes:
    //    tBack10 fetch must NOT be cancelled/starved by tBack9!
    feed.bars.time = [tBack10];
    feed.bars.closeTime = [tBack10 + HOUR];
    ctrl.ensureCoverage(doc, tBack10);
    await vi.waitFor(() => expect(queue).toHaveLength(2));
    feed.bars.time = [tBack10, tBack9];
    feed.bars.closeTime = [tBack9, tBack9 + HOUR];
    ctrl.ensureCoverage(doc, tBack9);
    expect(queue).toHaveLength(2);
    queue[1].resolve();
    await vi.waitFor(() => expect(applied).toEqual([tLive, tBack10]));
    await new Promise(r => setTimeout(r, 15));
    // Covered tBack9 with healthy headroom -> no extra RPC needed.
    expect(queue).toHaveLength(2);

    // 3. Jump backward to tBack10-1h, then BEFORE it resolves jump even earlier to tBack20:
    //    tBack20 MUST supersede the stale in-flight fetch immediately, and late stale resolution is ignored.
    const tMid = tBack10 - HOUR;
    feed.bars.time = [tMid];
    feed.bars.closeTime = [tMid + HOUR];
    ctrl.ensureCoverage(doc, tMid);
    await vi.waitFor(() => expect(queue).toHaveLength(3));
    feed.bars.time = [tBack20];
    feed.bars.closeTime = [tBack20 + HOUR];
    ctrl.ensureCoverage(doc, tBack20);
    await vi.waitFor(() => expect(queue).toHaveLength(4));
    queue[2].resolve(); // stale response
    queue[3].resolve(); // fresh tBack20 response
    await vi.waitFor(() => expect(ctrl.anchoredAt).toBe(tBack20));
    expect(applied).toEqual([tLive, tBack10, tBack20]);

    // 4. Failed RPC on backward jump must NOT trigger an infinite retry loop in `finally`.
    const tFail = tBack20 - 2 * HOUR;
    feed.bars.time = [tFail];
    feed.bars.closeTime = [tFail + HOUR];
    ctrl.ensureCoverage(doc, tFail);
    await vi.waitFor(() => expect(queue).toHaveLength(5));
    queue[4].reject(new Error("calendar offline"));
    await new Promise(r => setTimeout(r, 30));
    expect(queue).toHaveLength(5);
    expect(store.getState().charts["c-cal-race"].error).toContain("calendar offline");
  });

  it("computes drawing midpoint focus times (skipping hline) and respects visibility + replay anti-spoiler in ObjectsPanel", () => {
    expect(drawingFocusTime({ tool: "hline", points: [{ time: 1000, price: 50 }] })).toBeNull();
    expect(drawingFocusTime({ tool: "trendline", points: [{ time: 1000, price: 50 }, { time: 4001, price: 60 }] })).toBe(2501);
    expect(drawingFocusTime({ tool: "trendline", points: [] })).toBeNull();

    const feed = new ChartFeed();
    feed.bars = {
      time: [1000, 2000], closeTime: [2000, 3000],
      open: [1, 2], high: [2, 3], low: [1, 2], close: [2, 2], volume: [1, 1],
    };
    const entry = {
      chart: {
        chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false,
        document: { series: { timeframe: "1h" } },
      },
      replay: { active: true, at: 2000, end: false },
      replayAllowedDrawings: ["d-session"],
      feed,
    } as unknown as ChartEntry;
    const uiOn = { drawingsHidden: false, replayHideFutureDrawings: true };
    const uiOff = { drawingsHidden: false, replayHideFutureDrawings: false };

    const futureOld = { id: "d-old", visible: true, visibility: {}, points: [{ time: 5000, price: 10 }] } as Drawing;
    const futureSession = { id: "d-session", visible: true, visibility: {}, points: [{ time: 5000, price: 10 }] } as Drawing;
    const tfHidden = { id: "d-tf", visible: true, visibility: { hours: { enabled: false } }, points: [{ time: 1000, price: 10 }] } as Drawing;
    const explicitlyHidden = { id: "d-hide", visible: false, visibility: {}, points: [{ time: 1000, price: 10 }] } as Drawing;

    expect(isDrawingEffectivelyHidden(entry, uiOn, futureOld)).toBe(true);
    expect(isDrawingEffectivelyHidden(entry, uiOff, futureOld)).toBe(false);
    expect(isDrawingEffectivelyHidden(entry, uiOn, futureSession)).toBe(false);
    expect(isDrawingEffectivelyHidden(entry, uiOn, tfHidden)).toBe(true);
    expect(isDrawingEffectivelyHidden(entry, uiOn, explicitlyHidden)).toBe(true);
    expect(isDrawingEffectivelyHidden(entry, { drawingsHidden: true, replayHideFutureDrawings: false }, futureSession)).toBe(true);
  });

  it("propagates replayAllowedDrawings to synced replaying peers on commit and clears on replay exit", async () => {
    const { commit, receiveChartItem, withLayoutDefaults, DEFAULT_FAVORITES } = await import("../store");
    const mkDoc = (id: string, drawings: Drawing[] = []) => ({
      id,
      instrument: { instrumentId: "okx:BTC/USDT", calendarId: "24_7" },
      series: { seriesId: `s-${id}`, instrumentId: "okx:BTC/USDT", timeframe: "1h" },
      chartType: "candles",
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [],
      comparisons: [],
      layers: [],
      display: {},
      drawings: { g: drawings },
    }) as unknown as ChartDocument;
    const mkEntry = (id: string, replaying: boolean): ChartEntry => ({
      chart: { chartId: id, revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: mkDoc(id) },
      replay: replaying ? { active: true, at: 1000, end: false } : null,
      replayAllowedDrawings: [],
      feed: new ChartFeed(),
    }) as unknown as ChartEntry;

    store.setState({
      charts: {
        c1: mkEntry("c1", true),
        c2: mkEntry("c2", true),
        c3: mkEntry("c3", false),
      },
      layouts: {
        p1: withLayoutDefaults({
          arrangement: "3",
          charts: ["c1", "c2", "c3"],
          active: "c1",
          sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: true, replay: true },
          favorites: { ...DEFAULT_FAVORITES },
        }),
      },
    });

    const added: Drawing = {
      id: "d-sync-future", tool: "trendline", paneId: "price",
      points: [{ time: 5000, price: 100 }, { time: 6000, price: 110 }],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true, sync: "layout",
    };
    const ctx = {
      routes: {
        fetch: async () => ({
          ok: true,
          json: async () => ({
            chartId: "c1", revision: 2, drawingGroup: "g", canUndo: true, canRedo: false, document: mkDoc("c1", [added]),
            syncedCharts: [
              { chartId: "c2", revision: 2, drawingGroup: "g", canUndo: true, canRedo: false, document: mkDoc("c2", [added]) },
              { chartId: "c3", revision: 2, drawingGroup: "g", canUndo: true, canRedo: false, document: mkDoc("c3", [added]) },
            ],
          }),
        }),
      },
    } as unknown as ModuleContext;

    const ok = await commit(ctx, "c1", [{ type: "drawing.add", value: added }]);
    expect(ok).toBe(true);
    expect(store.getState().charts.c1.replayAllowedDrawings).toEqual(["d-sync-future"]);
    expect(store.getState().charts.c2.replayAllowedDrawings).toEqual(["d-sync-future"]);
    expect(store.getState().charts.c3.replayAllowedDrawings).toEqual([]);

    // Metadata-only updates (lock / sync / visible toggle) on a pre-existing hidden future drawing
    // must NOT leak it into replayAllowedDrawings on primary or synced peers; geometry updates (`points`) DO allow it.
    const oldFuture: Drawing = {
      id: "d-old-future", tool: "trendline", paneId: "price",
      points: [{ time: 7000, price: 120 }, { time: 8000, price: 130 }],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    store.setState(state => ({
      charts: {
        ...state.charts,
        c1: { ...state.charts.c1, chart: { ...state.charts.c1.chart!, revision: 3, document: mkDoc("c1", [added, oldFuture]) } },
        c2: { ...state.charts.c2, chart: { ...state.charts.c2.chart!, revision: 3, document: mkDoc("c2", [added]) } },
      },
    }));
    const ctxMeta = {
      routes: {
        fetch: async (_p: string, init: { body: string }) => {
          const parsed = JSON.parse(init.body);
          const nextOld = { ...oldFuture, ...parsed.commands[0].patch };
          const rev = store.getState().charts.c1.chart!.revision + 1;
          return {
            ok: true,
            json: async () => ({
              chartId: "c1", revision: rev, drawingGroup: "g", canUndo: true, canRedo: false,
              document: mkDoc("c1", [added, nextOld]),
              syncedCharts: [
                { chartId: "c2", revision: rev, drawingGroup: "g", canUndo: true, canRedo: false, document: mkDoc("c2", [added, nextOld]) },
              ],
            }),
          };
        },
      },
    } as unknown as ModuleContext;
    await commit(ctxMeta, "c1", [{ type: "drawing.update", id: "d-old-future", patch: { locked: true, sync: "layout" } }]);
    expect(store.getState().charts.c1.replayAllowedDrawings).toEqual(["d-sync-future"]);
    expect(store.getState().charts.c2.replayAllowedDrawings).toEqual(["d-sync-future"]);

    await commit(ctxMeta, "c1", [{
      type: "drawing.update",
      id: "d-old-future",
      patch: { points: [{ time: 7500, price: 122 }, { time: 8500, price: 132 }] },
    }]);
    expect(store.getState().charts.c1.replayAllowedDrawings).toEqual(["d-sync-future", "d-old-future"]);
    expect(store.getState().charts.c2.replayAllowedDrawings).toEqual(["d-sync-future", "d-old-future"]);

    // Stepping/re-selecting while replay remains active preserves allowlist; exiting clears it.
    receiveChartItem(ctx, "c1", { type: "replay", active: true, at: 500, end: false });
    expect(store.getState().charts.c1.replayAllowedDrawings).toEqual(["d-sync-future", "d-old-future"]);
    receiveChartItem(ctx, "c1", { type: "replay", active: false, at: null, end: false });
    expect(store.getState().charts.c1.replayAllowedDrawings).toEqual([]);
  });
});
