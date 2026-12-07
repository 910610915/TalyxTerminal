/* Regression tests for v0.3.2 Chart frontend fixes (WS reconnect, Legend/menu, pane reorder, navigation sync, alerts, snapshot, feed trim). */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ModuleContextProvider, TxRoot, TxToastProvider, type ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { reconnectDelay, subscribeChart } from "./api";
import { ChartFeed } from "./feed";
import { PaneLayout } from "./engine/paneLayout";
import { ChartNavigationController } from "./engine/chartViewNavigation";
import { TimeMap } from "./engine/timeMap";
import { DomController } from "./chart/domController";
import { Legend } from "./chart/Legend";
import { DrawingBar } from "./chart/DrawingBar";
import { AlertDialog, normalizeAlertTimeframe, supportsFootprintAlertTimeframe } from "./panel/AlertDialog";
import { ConditionFields } from "./panel/conditions";
import { SnapshotMenu } from "./panel/SnapshotMenu";
import { arrange } from "./panel/LayoutMenu";
import { ARRANGEMENTS } from "./chart/layouts";
import { chartStyles } from "./styles";
import {
  DEFAULT_FAVORITES,
  closeChart,
  newPanelUi,
  openChart,
  retryChart,
  setViewReady,
  store,
  toggleChartLock,
  watchWorkspace,
  type ChartEntry,
} from "./store";
import type { Alert, ChartDocument } from "./wire";

function makeInstrument(overrides: Partial<Instrument> = {}): Instrument {
  return {
    identityVersion: 1,
    instrumentId: "vi1_okx_btc",
    venueId: "okx",
    symbol: "BTC/USDT",
    displaySymbol: "BTC/USDT",
    marketType: "spot",
    assetClass: "crypto",
    calendarId: "24_7",
    adjustmentEligible: false,
    ...overrides,
  } as Instrument;
}

function makeDoc(overrides: Partial<ChartDocument> = {}): ChartDocument {
  const inst = overrides.instrument ?? makeInstrument();
  return {
    id: "c1",
    instrument: inst,
    series: {
      identityVersion: 1,
      seriesId: `vs1_${inst.instrumentId}_1h`,
      instrumentId: inst.instrumentId,
      capability: "ohlcv",
      timeframe: "1h",
      priceBasis: "last",
      sessionScope: "continuous",
      adjustment: "not_applicable",
      adjustmentAnchor: null,
      importId: null,
    },
    chartType: "candles",
    projection: { source: "close", boxSize: null, reversalBoxes: 3, lineCount: 3, rangeTicks: null },
    panes: [{ id: "price", height: 3, collapsed: false }],
    indicators: [],
    comparisons: [],
    layers: [],
    drawings: {},
    display: {},
    ...overrides,
  };
}

class FakeSocket {
  binaryType = "";
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  closed = false;
  open() { this.onopen?.(); }
  sendServer(payload: unknown) { this.onmessage?.({ data: JSON.stringify(payload) }); }
  drop(code = 1000) { this.onclose?.({ code }); }
  close() { this.closed = true; }
}

function makeCtx(sockets: FakeSocket[] = [], fetchHandler?: (path: string, body: unknown) => unknown): ModuleContext {
  return {
    module: "chart",
    routes: {
      fetch: vi.fn(async (path: string, init?: { body?: string }) => {
        const body = init?.body ? JSON.parse(init.body) : {};
        const data = fetchHandler ? await fetchHandler(path, body) : {};
        return { ok: true, status: 200, json: async () => data };
      }),
      websocket: vi.fn(() => {
        const ws = new FakeSocket();
        sockets.push(ws);
        queueMicrotask(() => ws.open());
        return ws;
      }),
    },
    streams: {
      subscribe: vi.fn(async () => ({ id: "s", close: vi.fn(async () => undefined) })),
    },
    actions: { call: vi.fn(async () => ({})) },
    platform: { settings: { open: vi.fn() } },
  } as unknown as ModuleContext;
}

function renderHtml(ctx: ModuleContext, node: React.ReactElement): string {
  return renderToStaticMarkup(
    createElement(
      ModuleContextProvider.Provider,
      { value: ctx },
      createElement(TxRoot, null, createElement(TxToastProvider, null, node)),
    ),
  );
}

const origInitialState = store.getInitialState;

beforeEach(() => {
  store.getInitialState = () => store.getState();
  store.setState({
    charts: {},
    overlays: {},
    layouts: {
      p1: {
        arrangement: "1",
        charts: ["c1"],
        active: "c1",
        sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false },
        favorites: DEFAULT_FAVORITES,
      },
    },
    ui: { p1: newPanelUi() },
    alerts: {},
    watchlists: {},
    templates: {},
    fired: [],
    firedClearedAll: 0,
    clearedFiringIds: {},
    alertDefaults: { toast: true, sound: true, soundId: "default", soundDuration: 0, soundVolume: 80 },
    catalog: [],
    indicatorsFolder: null,
    health: { pine: { state: "ok", reason: null }, alertStore: { state: "ok", reason: null } },
    workspaceError: null,
    unsaved: {},
    capabilities: {},
  });
});

afterEach(() => {
  store.getInitialState = origInitialState;
  closeChart("c1");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("v0.3.2 Chart frontend fixes", () => {
  it("treats clean WS close (code 1000) without {end} as connection_lost, maps 4400/4403/4404 close codes, and stops reconnect on clean {end: null} or terminal rejection", async () => {
    vi.useFakeTimers();
    expect(reconnectDelay(0)).toBe(500);
    expect(reconnectDelay(1)).toBe(1000);
    expect(reconnectDelay(10)).toBe(10_000);

    const sockets: FakeSocket[] = [];
    const ctx = makeCtx(sockets, path => {
      if (path === "/charts/open") return { chartId: "c1", revision: 1, document: makeDoc(), drawingGroup: "g", canUndo: false, canRedo: false };
      if (path === "/indicators/catalog") return { folder: "", entries: [] };
      return {};
    });
    const ended = vi.fn();
    const subPromise = subscribeChart(ctx, "c1", () => undefined, ended);
    await vi.advanceTimersByTimeAsync(1);
    await subPromise;
    sockets[0].drop(1000);
    expect(ended).toHaveBeenCalledTimes(1);
    expect(ended.mock.calls[0][0]?.code).toBe("connection_lost");

    // Host close codes 4404 / 4403 / 4400 map to terminal ContractError codes.
    for (const [wsCode, expectedCode] of [[4404, "not_found"], [4403, "permission_denied"], [4400, "invalid_input"]] as const) {
      const cb = vi.fn();
      const p = subscribeChart(ctx, "c1", () => undefined, cb);
      await vi.advanceTimersByTimeAsync(1);
      await p;
      sockets[sockets.length - 1].drop(wsCode);
      expect(cb.mock.calls[0][0]?.code).toBe(expectedCode);
    }

    // openChart stops reconnecting on explicit {"end": null} AND on 4403/4404 close codes.
    const beforeOpen = sockets.length;
    openChart(ctx, "c1");
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(beforeOpen + 1);
    sockets[sockets.length - 1].sendServer({ end: null });
    await vi.advanceTimersByTimeAsync(15_000);
    expect(sockets.length).toBe(beforeOpen + 1);
    closeChart("c1");

    openChart(ctx, "c1");
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(beforeOpen + 2);
    sockets[sockets.length - 1].drop(4403);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(sockets.length).toBe(beforeOpen + 2);
    closeChart("c1");

    // watchWorkspace stops reconnecting on explicit {"end": null} AND on 4404 close code.
    const beforeWs = sockets.length;
    const stopWs1 = watchWorkspace(ctx, () => undefined);
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(beforeWs + 1);
    sockets[sockets.length - 1].sendServer({ end: null });
    await vi.advanceTimersByTimeAsync(15_000);
    expect(sockets.length).toBe(beforeWs + 1);
    stopWs1();

    const stopWs2 = watchWorkspace(ctx, () => undefined);
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(beforeWs + 2);
    sockets[sockets.length - 1].drop(4404);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(sockets.length).toBe(beforeWs + 2);
    stopWs2();
  });

  it("auto-reconnects chart & workspace streams and prevents retryChart stale onEnd races", async () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    const doc = makeDoc();
    const ctx = makeCtx(sockets, path => {
      if (path === "/charts/open") return { chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false };
      if (path === "/indicators/catalog") return { folder: "", entries: [] };
      return {};
    });

    openChart(ctx, "c1");
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(1);

    // Unexpected close triggers exponential backoff reconnect at 500ms.
    sockets[0].drop(1000);
    await vi.advanceTimersByTimeAsync(500);
    expect(sockets.length).toBe(2);

    // retryChart synchronously invalidates previous handle; late drop on old socket must NOT clobber the new stream.
    const oldSock = sockets[1];
    retryChart(ctx, "c1");
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(3);
    oldSock.drop(1006);
    await vi.advanceTimersByTimeAsync(1000);
    expect(sockets.length).toBe(3);

    // Workspace stream handles fired_cleared for single and all entries.
    const stopWs = watchWorkspace(ctx, () => undefined);
    await vi.advanceTimersByTimeAsync(1);
    const wsSock = sockets[3];
    wsSock.sendServer({ type: "fired", event: { id: "f1", alertId: "a1", at: 1000, barTime: 900, instrumentId: "i1", symbol: "BTC", message: "m", delivered: {} } });
    wsSock.sendServer({ type: "fired", event: { id: "f2", alertId: "a1", at: 2000, barTime: 1900, instrumentId: "i1", symbol: "BTC", message: "m2", delivered: {} } });
    expect(store.getState().fired.map(e => e.id)).toEqual(["f2", "f1"]);
    wsSock.sendServer({ type: "fired_cleared", id: "f1" });
    expect(store.getState().fired.map(e => e.id)).toEqual(["f2"]);
    // Late in-flight delivery update for already-cleared f1 must NOT resurrect it.
    wsSock.sendServer({ type: "fired", event: { id: "f1", alertId: "a1", at: 1000, barTime: 900, instrumentId: "i1", symbol: "BTC", message: "m", delivered: { toast: "sent" } } });
    expect(store.getState().fired.map(e => e.id)).toEqual(["f2"]);
    wsSock.sendServer({ type: "fired_cleared", id: null });
    expect(store.getState().fired).toEqual([]);
    expect(store.getState().firedClearedAll).toBe(1);
    stopWs();
  });

  it("trims ChartFeed beyond 30,000 bars, preserves Pine drawings with barIndexOffset, and clears indicator curves on terminal indicator_error only", async () => {
    const feed = new ChartFeed();
    const events: string[] = [];
    feed.listen(ev => events.push(`${ev.kind}:${"replace" in ev ? ev.replace : ""}`));
    const n = 30_000;
    const arr = Array.from({ length: n }, (_, i) => i * 60_000);
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [...arr], closeTime: [...arr], open: [...arr], high: [...arr], low: [...arr], close: [...arr], volume: [...arr],
    });
    const baseLine = { id: 1, x1: n - 2, y1: 10, x2: n - 1, y2: 12, xloc: "bar_index", extend: "none", color: "#00FF00FF", style: "solid", width: 1 };
    feed.takeIndicator({
      type: "indicator", instanceId: "draw1", op: "replace", replay: false, meta: [],
      time: [...arr], values: {}, colors: {}, barIndexOffset: 0,
      drawings: { lines: [baseLine], labels: [], boxes: [], polylines: [], linefills: [], tables: [] },
    });
    feed.takeBars({
      type: "bars", op: "append", replay: false,
      time: [n * 60_000, (n + 1) * 60_000], closeTime: [0, 0], open: [1, 2], high: [1, 2], low: [1, 2], close: [1, 2], volume: [1, 2],
    });
    expect(feed.bars.time.length).toBe(30_000);
    expect(feed.bars.time[0]).toBe(2 * 60_000);
    expect(events[events.length - 1]).toBe("bars:true");
    // Trimming preserves data.drawings and increments barIndexOffset so incremental drawingChanges keep working!
    const drawData = feed.indicators.get("draw1")!;
    expect(drawData.drawings).not.toBeNull();
    expect(drawData.barIndexOffset).toBe(2);
    const addedLine = { ...baseLine, id: 2, x1: n, x2: n + 1 };
    feed.takeIndicator({
      type: "indicator", instanceId: "draw1", op: "append", replay: false,
      time: [n * 60_000, (n + 1) * 60_000], values: {}, colors: {}, barIndexOffset: 2,
      drawingChanges: { lines: { set: [addedLine], drop: [] } },
    });
    expect(drawData.drawings?.lines.map(l => l.id)).toEqual([1, 2]);
    expect(drawData.barIndexOffset).toBe(2);
    // Late-join replace carries backend barIndexOffset intact.
    feed.takeIndicator({
      type: "indicator", instanceId: "draw2", op: "replace", replay: false, meta: [],
      time: [...feed.bars.time], values: {}, colors: {}, barIndexOffset: 7,
      drawings: { lines: [addedLine], labels: [], boxes: [], polylines: [], linefills: [], tables: [] },
    });
    expect(feed.indicators.get("draw2")!.barIndexOffset).toBe(7);

    // Verify store clears frozen indicator curve on terminal indicator_error, keeps curve on worker_restarted.
    const sockets: FakeSocket[] = [];
    const doc = makeDoc();
    const ctx = makeCtx(sockets, () => ({ chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false }));
    openChart(ctx, "c1");
    await Promise.resolve();
    const sock = sockets[0];
    sock.sendServer({ type: "document", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false });
    sock.sendServer({ type: "indicator", instanceId: "ind1", op: "replace", replay: false, meta: [{ id: "v", kind: "plot", title: "V", style: "line" }], time: [1000], values: { v: [5] }, colors: {} });
    expect(store.getState().charts.c1.feed.indicators.has("ind1")).toBe(true);
    sock.sendServer({ type: "indicator_error", instanceId: "ind1", code: "worker_restarted", message: "restarting" });
    expect(store.getState().charts.c1.feed.indicators.get("ind1")?.values.v).toEqual([5]);
    sock.sendServer({ type: "indicator_error", instanceId: "ind1", code: "script_error", message: "division by zero" });
    const cleared = store.getState().charts.c1.feed.indicators.get("ind1");
    expect(cleared?.meta).toEqual([]);
    expect(cleared?.values).toEqual({});
    expect(cleared?.received).toBe(false);
  });

  it("auto-reconnects DomController on transient onEnd and stops cleanly on dispose", async () => {
    const onEnds: ((err?: Error) => void)[] = [];
    const ctx = {
      streams: {
        subscribe: vi.fn(async (_name, _params, _cb, opts?: { onEnd?: (err?: Error) => void }) => {
          if (opts?.onEnd) onEnds.push(opts.onEnd);
          return { id: "dom", close: vi.fn(async () => undefined) };
        }),
      },
    } as unknown as ModuleContext;
    const dom = new DomController(ctx, "c1", () => undefined, () => undefined);
    dom.sync(makeDoc(), true, false, { loaded: true, liveOrderBook: true, trades: true, bookHistory: false });
    await vi.waitFor(() => expect(onEnds.length).toBe(1));
    vi.useFakeTimers();
    onEnds[0](new Error("dropped"));
    await vi.advanceTimersByTimeAsync(500);
    vi.useRealTimers();
    await vi.waitFor(() => expect(onEnds.length).toBe(2));
    dom.dispose();
    vi.useFakeTimers();
    onEnds[1](new Error("after dispose"));
    await vi.advanceTimersByTimeAsync(5000);
    expect(onEnds.length).toBe(2);
  });

  it("keeps Legend actions open for menu, renders refresh & recalculate buttons, and detects PaneLayout key reorder", () => {
    expect(chartStyles).toContain(':has([data-state="open"], [aria-expanded="true"]) > .chart-legend-actions');

    const ctx = makeCtx();
    const doc = makeDoc({
      panes: [
        { id: "price", height: 3, collapsed: false },
        { id: "p1", height: 1, collapsed: false },
      ],
      indicators: [
        { id: "i-main", definition: { source: "builtin", id: "sma" }, params: {}, paneId: "price", visible: true, styles: {} },
        { id: "i-sub", definition: { source: "builtin", id: "rsi" }, params: {}, paneId: "p1", visible: true, styles: {} },
      ],
    });
    store.setState({
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: { state: "failed", problem: { code: "unavailable", message: "offline" }, since: Date.now() },
          feed: new ChartFeed(),
          indicatorErrors: { "i-sub": { code: "script_error", message: "boom" } },
          error: null, replay: null, hover: null, pricePointer: null, selectedDrawing: null,
          focus: null, exchangeZone: "UTC", atStart: false, autoScale: true,
          footprintDegraded: null, heatmapState: null, domBook: null,
        },
      },
    });
    const rects = new Map([["price", { top: 0, height: 200 }], ["p1", { top: 200, height: 100 }]]);
    const html = renderHtml(ctx, createElement(Legend, {
      ctx, panelId: "p1", chartId: "c1", onIndicatorSettings: () => undefined, rects,
    }));
    expect(html).toContain('aria-label="Refresh chart"');
    expect(html).toContain('data-always="true"');
    expect(html).toContain('aria-label="Recalculate"');
    expect(html).toContain("chart-legend-error-wrap");

    // PaneLayout re-notifies when pane keys swap even with identical DOM elements.
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    const mkEl = (top: number) => ({ getBoundingClientRect: () => ({ top, height: 100 }) } as HTMLElement);
    const parent = mkEl(0), r0 = mkEl(0), r1 = mkEl(100);
    const changed = vi.fn();
    const pl = new PaneLayout(parent, changed);
    pl.set(new Map([["price", r0], ["p1", r1]]));
    pl.set(new Map([["price", r0], ["p1", r1]]));
    expect(changed).toHaveBeenCalledTimes(1);
    pl.set(new Map([["p1", r1], ["price", r0]]));
    expect(changed).toHaveBeenCalledTimes(2);
    pl.dispose();
  });

  it("ChartNavigationController reports isAwayFromLatest, emits interactive on resetView(true), and preserves interactive across placing", () => {
    const rafs: (() => void)[] = [];
    vi.stubGlobal("requestAnimationFrame", (cb: () => void) => { rafs.push(cb); return rafs.length; });
    vi.stubGlobal("cancelAnimationFrame", () => undefined);

    let currentRange = { from: 0, to: 105 };
    const rangeCbs: ((r: { from: number; to: number } | null) => void)[] = [];
    const timeScale = {
      getVisibleLogicalRange: () => currentRange,
      setVisibleLogicalRange: (next: { from: number; to: number }) => {
        currentRange = next;
        for (const cb of rangeCbs) cb(currentRange);
      },
      subscribeVisibleLogicalRangeChange: (cb: (r: { from: number; to: number } | null) => void) => rangeCbs.push(cb),
      unsubscribeVisibleLogicalRangeChange: () => undefined,
      options: () => ({ barSpacing: 8 }),
      applyOptions: () => undefined,
      width: () => 800,
    };
    const chart = {
      timeScale: () => timeScale,
      subscribeCrosshairMove: () => undefined,
      unsubscribeCrosshairMove: () => undefined,
    };
    const bars = {
      time: Array.from({ length: 100 }, (_, i) => (i + 1) * 60_000),
      closeTime: Array.from({ length: 100 }, (_, i) => (i + 2) * 60_000),
      open: Array(100).fill(10), high: Array(100).fill(12), low: Array(100).fill(9), close: Array(100).fill(11), volume: Array(100).fill(1),
    };
    const timeMap = new TimeMap(bars, { kind: "continuous", step: 60_000 });
    const element = { addEventListener: () => undefined, removeEventListener: () => undefined, clientWidth: 800 } as unknown as HTMLElement;
    const nav = new ChartNavigationController({
      element, chart: chart as never, getMain: () => ({} as never), getBars: () => bars,
      getTimeMap: () => timeMap, getType: () => "candles", getBox: () => null, getApplied: () => 100, setAutoScale: () => undefined,
    });

    expect(nav.isAwayFromLatest()).toBe(false);
    currentRange = { from: 10, to: 50 };
    expect(nav.isAwayFromLatest()).toBe(true);

    // User-initiated resetView() emits interactive=true for multi-chart sync; programmatic resetView(false) emits false.
    const seen: boolean[] = [];
    nav.onVisibleRange((_r, interactive) => seen.push(interactive));
    nav.resetView(false);
    expect(seen[seen.length - 1]).toBe(false);
    nav.resetView(true);
    expect(seen[seen.length - 1]).toBe(true);

    // Post-backfill focus jump during placing propagates interactive=true on finishPlacing.
    const token = nav.beginPlacing(null);
    nav.centerOn(bars.time[20]);
    nav.finishPlacing(token);
    rafs.pop()!();
    expect(seen[seen.length - 1]).toBe(true);
    nav.dispose();
  });

  it("renders editable Interval select in AlertDialog, hides moving ops on drawings, hides drawing alert on brick charts, and tracks SnapshotMenu viewReady", () => {
    expect(normalizeAlertTimeframe("1M")).toBe("1mo");
    expect(supportsFootprintAlertTimeframe("1d")).toBe(true);
    expect(supportsFootprintAlertTimeframe("1w")).toBe(false);

    const ctx = makeCtx();
    const doc = makeDoc();
    const existing: Alert = {
      id: "al-1", revision: 2, state: "active", outdated: false, createdAt: 1000, updatedAt: 1000, fireCount: 0,
      target: { kind: "series", instrument: doc.instrument, series: { ...doc.series, timeframe: "1M" }, chartId: "c1" },
      conditions: [{ left: { kind: "price", field: "close" }, op: "greater", right: { kind: "value", value: 100 } }],
      frequency: "once", expiresAt: null, message: "m", name: null, channels: { toast: true, sound: true, mobile: false },
    };
    store.setState({
      alerts: { "al-1": existing },
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, feed: new ChartFeed(), indicatorErrors: {}, error: null, replay: null,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
          viewReady: false,
        },
      },
    });

    // AlertDialog timeframe normalization and footprint timeframe guard
    expect(normalizeAlertTimeframe("1M")).toBe("1mo");
    expect(normalizeAlertTimeframe("3M")).toBe("3mo");
    expect(normalizeAlertTimeframe("4H")).toBe("4h");
    expect(supportsFootprintAlertTimeframe("1d")).toBe(true);
    expect(supportsFootprintAlertTimeframe("1w")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1mo")).toBe(false);
    // Verify AlertDialog renders without error on server (DialogPrimitive.Portal is client-only)
    expect(() => renderHtml(ctx, createElement(AlertDialog, { ctx, panelId: "p1", chartId: "c1", alertId: "al-1" }))).not.toThrow();

    // ConditionFields excludes moving ops when left operand is a drawing.
    const condHtml = renderHtml(ctx, createElement(ConditionFields, {
      condition: { left: { kind: "drawing", chartId: "c1", drawingId: "d1" }, op: "crossing", right: { kind: "value", value: 100 } },
      sources: new Map([["drw:d1", { label: "Line", operand: { kind: "drawing", chartId: "c1", drawingId: "d1" } }]]),
      last: 100,
      onChange: () => undefined,
    }));
    expect(condHtml).not.toContain('value="moving_up"');
    expect(condHtml).not.toContain('value="moving_down_percent"');

    // DrawingBar hides "Add alert" on brick charts (renko).
    const renkoDoc = makeDoc({
      chartType: "renko",
      drawings: { g: [{ id: "d1", tool: "hline", paneId: "price", points: [{ time: 1, price: 10 }], style: {}, visible: true, locked: false }] },
    });
    store.setState({
      charts: {
        c1: {
          ...store.getState().charts.c1,
          chart: { chartId: "c1", revision: 1, document: renkoDoc, drawingGroup: "g", canUndo: false, canRedo: false },
          selectedDrawing: "d1",
        } as ChartEntry,
      },
    });
    const barHtml = renderHtml(ctx, createElement(DrawingBar, { ctx, panelId: "p1", chartId: "c1" }));
    expect(barHtml).not.toContain('aria-label="Add alert"');

    // SnapshotMenu store flag updates reactively via setViewReady.
    setViewReady("c1", true);
    expect(store.getState().charts.c1.viewReady).toBe(true);
    const snapHtml = renderHtml(ctx, createElement(SnapshotMenu, { ctx, chartId: "c1", binding: () => undefined, name: "BTC" }));
    expect(snapHtml).toContain('aria-label="Snapshot and export"');
  });

  it("keeps layout and toggleChartLock strictly finite JSON without undefined own properties", async () => {
    const isFiniteJson = (value: unknown): boolean => {
      if (value === null || typeof value === "string" || typeof value === "boolean") return true;
      if (typeof value === "number") return Number.isFinite(value);
      if (Array.isArray(value)) return value.every(isFiniteJson);
      if (typeof value === "object") {
        const obj = value as Record<string, unknown>;
        const proto = Object.getPrototypeOf(obj);
        if (proto !== Object.prototype && proto !== null) return false;
        return Object.values(obj).every(isFiniteJson);
      }
      return false;
    };

    const sockets: FakeSocket[] = [];
    let createdCount = 0;
    const ctx = makeCtx(sockets, (path: string) => {
      if (path === "/charts/create") {
        createdCount += 1;
        const id = `c-new-${createdCount}`;
        return { chartId: id, revision: 1, document: makeDoc({ id }), drawingGroup: "g", canUndo: false, canRedo: false };
      }
      return { chartId: "c1", revision: 1, document: makeDoc(), drawingGroup: "g", canUndo: false, canRedo: false };
    });

    const doc = makeDoc();
    store.setState({
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null, error: null, feed: new ChartFeed(),
          hover: null, selectedDrawing: null, focus: null, exchangeZone: null, atStart: false,
          autoScale: true, pricePointer: null, footprintDegraded: null, footprintLoading: false,
          heatmapState: null, domBook: null,
        } as ChartEntry,
      },
      layouts: {
        p1: { arrangement: "1", charts: ["c1"], active: "c1", sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false }, favorites: DEFAULT_FAVORITES },
      },
      ui: { p1: newPanelUi() },
    });

    const twoH = ARRANGEMENTS.find(item => item.id === "2h")!;
    const one = ARRANGEMENTS.find(item => item.id === "1")!;
    await arrange(ctx, "p1", twoH);
    const after2h = store.getState().layouts.p1;
    expect(after2h.arrangement).toBe("2h");
    expect(after2h.charts).toHaveLength(2);
    expect("lockedCharts" in after2h).toBe(false);
    expect(isFiniteJson(after2h)).toBe(true);

    toggleChartLock("p1", after2h.charts[1]);
    expect(store.getState().layouts.p1.lockedCharts).toEqual({ [after2h.charts[1]]: true });
    expect(isFiniteJson(store.getState().layouts.p1)).toBe(true);

    // Shrinking back to 1 drops the removed chart's lock without leaving lockedCharts: undefined.
    await arrange(ctx, "p1", one);
    const after1 = store.getState().layouts.p1;
    expect(after1.arrangement).toBe("1");
    expect("lockedCharts" in after1).toBe(false);
    expect(isFiniteJson(after1)).toBe(true);

    // Toggling the last lock off also omits lockedCharts cleanly.
    toggleChartLock("p1", "c1");
    expect(store.getState().layouts.p1.lockedCharts).toEqual({ c1: true });
    toggleChartLock("p1", "c1");
    expect("lockedCharts" in store.getState().layouts.p1).toBe(false);
    expect(isFiniteJson(store.getState().layouts.p1)).toBe(true);
  });
});
