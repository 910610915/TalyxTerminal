import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { reconnectDelay, subscribeChart } from "./api";
import { ChartBinding, focusMatchesChart } from "./chart/binding";
import { ARRANGEMENTS } from "./chart/layouts";
import { ChartFeed } from "./feed";
import { reportHealth } from "./health";
import { acceptChartTarget, initialLayout, resolveTargetChartId } from "./module";
import { defaultParams } from "./panel/IndicatorsDialog";
import { resolveInputsAvailability } from "./panel/IndicatorSettings";
import { resolveNewAlertMobileDefault } from "./panel/AlertDialog";
import { failedDeliverySummary } from "./rail/AlertsPanel";
import { arrange } from "./panel/LayoutMenu";
import {
  DEFAULT_FAVORITES,
  MAX_WORKSPACE_CHARTS,
  chartEntry,
  closeChart,
  commit,
  newPanelUi,
  openChart,
  refreshCatalog,
  removeComparison,
  retryChart,
  setHover,
  setPricePointer,
  setViewReady,
  settleCharts,
  store,
  switchSymbol,
  syncPeersOf,
  toggleChartLock,
  undo,
  watchWorkspace,
  workspaceChartCount,
  type ChartEntry,
  type Layout,
} from "./store";
import type { ChartDocument, ChartState, Command, IndicatorInput } from "./wire";

it("folds a typed field's keystrokes that wait behind another change into its newest value", async () => {
  const document = { series: { seriesId: "series" } } as unknown as ChartState["document"];
  const chart = (revision: number) => ({ chartId: "chart", revision, document, drawingGroup: "group", canUndo: true, canRedo: false }) as ChartState;
  store.setState({ charts: { chart: { chart: chart(1), feed: new ChartFeed() } as ChartEntry } });
  const sent: { baseRevision: number; commands: Command[] }[] = [];
  const answers: (() => void)[] = [];
  const ctx = { routes: { fetch: (_path: string, init: { body: string }) => new Promise(resolve => {
    const body = JSON.parse(init.body);
    sent.push(body);
    answers.push(() => resolve({ ok: true, json: async () => chart(body.baseRevision + 1) }));
  }) } } as unknown as ModuleContext;
  const text = (value: string): Command[] => [{ type: "drawing.update", id: "d", patch: { text: value } }];
  const first = commit(ctx, "chart", [{ type: "drawing.update", id: "d", patch: { locked: true } }]);
  const typed = ["H", "He", "Hel", "Hell", "Hello"].map(value => commit(ctx, "chart", text(value), "d.text"));
  const other = commit(ctx, "chart", [{ type: "drawing.update", id: "e", patch: { locked: true } }]);
  await new Promise(resolve => setTimeout(resolve));
  expect(sent).toHaveLength(1);
  answers[0]();
  await new Promise(resolve => setTimeout(resolve));
  expect(sent).toHaveLength(2);
  expect(sent[1]).toMatchObject({ baseRevision: 2, commands: text("Hello") });
  answers[1]();
  await new Promise(resolve => setTimeout(resolve));
  answers[2]();
  expect(await Promise.all([first, ...typed, other])).toEqual(Array(7).fill(true));
  expect(sent.map(item => item.baseRevision)).toEqual([1, 2, 3]);
  expect(chartEntry("chart").chart!.revision).toBe(4);
});

it("reports an indicator restart only after 30 seconds and keeps the storage reason in the tooltip", () => {
  vi.useFakeTimers();
  const set = vi.fn();
  const unsubscribe = reportHealth({ status: { set } } as unknown as ModuleContext);
  try {
    store.setState({ health: { pine: { state: "restarting", reason: "worker exited" },
      alertStore: { state: "failing", reason: "disk full" } } });
    expect(set).toHaveBeenCalledWith("alert_store", {
      level: "error", text: "Alerts couldn't be saved", tooltip: "Retry\ndisk full",
    });
    vi.advanceTimersByTime(29_999);
    expect(set).not.toHaveBeenCalledWith("indicators", expect.objectContaining({ level: "error" }));
    vi.advanceTimersByTime(1);
    expect(set).toHaveBeenCalledWith("indicators", {
      level: "error", text: "Indicators can't run", tooltip: "Restart\nworker exited",
    });
    store.setState({ health: { pine: { state: "ok", reason: null }, alertStore: { state: "ok", reason: null } } });
    expect(set).toHaveBeenLastCalledWith("alert_store", { level: "ok", visible: false });
    expect(set).toHaveBeenCalledWith("indicators", { level: "ok", visible: false });
  } finally {
    unsubscribe();
    store.setState({ health: null });
    vi.useRealTimers();
  }
});

it("defaultParams keeps scalar defaults and omits null or non-finite values", () => {
  const inputs: IndicatorInput[] = [
    { id: "len", title: "Len", type: "int", default: 14 },
    { id: "mult", title: "Mult", type: "float", default: 2.5 },
    { id: "show", title: "Show", type: "bool", default: true },
    { id: "src", title: "Src", type: "source", default: "close" },
    { id: "opt_color", title: "Opt Color", type: "color", default: null },
    { id: "opt_nan", title: "Opt NaN", type: "float", default: Number.NaN },
    { id: "opt_inf", title: "Opt Inf", type: "float", default: Number.POSITIVE_INFINITY },
    { id: "opt_obj", title: "Opt Obj", type: "string", default: { bad: true } },
  ];
  expect(defaultParams(inputs)).toEqual({ len: 14, mult: 2.5, show: true, src: "close" });
});

it("switchSymbol coalesces rapid clicks and closeChart discards queued commits cleanly", async () => {
  const mkChart = (id: string, revision: number, instrumentId = "okx:BTC/USDT") => ({
    chartId: id, revision, drawingGroup: "group", canUndo: false, canRedo: false,
    document: { instrument: { instrumentId }, series: { seriesId: `${instrumentId}:1h`, timeframe: "1h" } },
  }) as unknown as ChartState;
  store.setState({
    charts: {
      c1: { chart: mkChart("c1", 1), feed: new ChartFeed() } as ChartEntry,
      c2: { chart: mkChart("c2", 1), feed: new ChartFeed() } as ChartEntry,
    },
    layouts: {
      p1: { layout: "two-col", active: "c1", charts: ["c1", "c2"], sync: { crosshair: true, time: false, symbol: true, timeframe: false } },
    },
  });
  const sent: Record<string, string[]> = { c1: [], c2: [] };
  const answers: Record<string, (() => void)[]> = { c1: [], c2: [] };
  const ctx = {
    routes: {
      fetch: (_path: string, init: { body: string }) => new Promise(resolve => {
        const body = JSON.parse(init.body);
        const target = body.commands[0].instrumentId as string;
        sent[body.chartId].push(target);
        answers[body.chartId].push(() => resolve({ ok: true, json: async () => mkChart(body.chartId, body.baseRevision + 1, target) }));
      }),
    },
  } as unknown as ModuleContext;

  switchSymbol(ctx, "p1", "okx:ETH/USDT");
  await new Promise(resolve => setTimeout(resolve));
  expect(sent.c1).toEqual(["okx:ETH/USDT"]);
  expect(sent.c2).toEqual(["okx:ETH/USDT"]);

  // Rapid switches while ETH is in flight fold into DOGE; closing c2 drops its queued switch cleanly.
  switchSymbol(ctx, "p1", "okx:SOL/USDT");
  switchSymbol(ctx, "p1", "okx:DOGE/USDT");
  closeChart("c2");
  answers.c1[0]();
  answers.c2[0]();
  await new Promise(resolve => setTimeout(resolve));
  expect(sent.c1).toEqual(["okx:ETH/USDT", "okx:DOGE/USDT"]);
  expect(sent.c2).toEqual(["okx:ETH/USDT"]);
  answers.c1[1]();
  await new Promise(resolve => setTimeout(resolve));
  expect(chartEntry("c1").chart!.document.instrument.instrumentId).toBe("okx:DOGE/USDT");
  store.setState({ charts: {}, layouts: {} });
});

it("settleCharts loops through newly queued commits and propagates fatal open/commit errors", async () => {
  const mkChart = (revision: number) => ({
    chartId: "c-settle", revision, drawingGroup: "g", canUndo: false, canRedo: false,
    document: { series: { seriesId: "s1" } },
  }) as unknown as ChartState;
  store.setState({ charts: { "c-settle": { chart: mkChart(1), feed: new ChartFeed() } as ChartEntry } });
  let resolveFirst!: (val: unknown) => void;
  let resolveSecond!: (val: unknown) => void;
  let callNum = 0;
  const ctx = {
    routes: {
      fetch: vi.fn(() => {
        callNum += 1;
        if (callNum === 1) return new Promise(resolve => { resolveFirst = resolve; });
        if (callNum === 2) return new Promise(resolve => { resolveSecond = resolve; });
        return Promise.resolve({ ok: false, status: 409, json: async () => ({ error: { code: "conflict", message: "stale revision" } }) });
      }),
      websocket: vi.fn(() => ({ binaryType: "", close: vi.fn(), onopen: null, onmessage: null, onerror: null, onclose: null })),
    },
  } as unknown as ModuleContext;

  // Start commit 1, start settleCharts, then queue commit 2 before commit 1 finishes -> settleCharts waits for BOTH!
  const c1 = commit(ctx, "c-settle", [{ type: "display.update", patch: { a: 1 } }]);
  const settled = settleCharts(["c-settle"]);
  let settleFinished = false;
  void settled.then(() => { settleFinished = true; });
  const c2 = commit(ctx, "c-settle", [{ type: "display.update", patch: { a: 2 } }]);
  await new Promise(resolve => setTimeout(resolve));
  resolveFirst({ ok: true, json: async () => mkChart(2) });
  await c1;
  await new Promise(resolve => setTimeout(resolve));
  expect(settleFinished).toBe(false); // must still wait for commit 2!
  resolveSecond({ ok: true, json: async () => mkChart(3) });
  await Promise.all([c2, settled]);
  expect(settleFinished).toBe(true);
  expect(chartEntry("c-settle").chart!.revision).toBe(3);

  // Failed commit (callNum === 3) causes settleCharts to reject instead of silently saving stale revision.
  await commit(ctx, "c-settle", [{ type: "display.update", patch: { a: 3 } }]);
  await expect(settleCharts(["c-settle"])).rejects.toThrow("stale revision");
  closeChart("c-settle");

  // Failed /charts/open also rejects settleCharts.
  const failingCtx = {
    routes: {
      fetch: vi.fn(async () => ({ ok: false, status: 503, json: async () => ({ error: { code: "unavailable", message: "open failed" } }) })),
      websocket: vi.fn(() => ({ binaryType: "", close: vi.fn(), onopen: null, onmessage: null, onerror: null, onclose: null })),
    },
  } as unknown as ModuleContext;
  openChart(failingCtx, "c-open-fail");
  await expect(settleCharts(["c-open-fail"])).rejects.toThrow("open failed");
  closeChart("c-open-fail");
});

describe("Chart store streaming, reconnect, layouts, and workspace caps", () => {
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
      streams: { subscribe: vi.fn(async () => ({ id: "s", close: vi.fn(async () => undefined) })) },
      actions: { call: vi.fn(async () => ({})) },
      platform: { settings: { open: vi.fn() } },
    } as unknown as ModuleContext;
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
          sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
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
      catalogStatus: "idle",
      catalogError: null,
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

  it("treats clean WS close (1000) without {end} as connection_lost, maps 4400/4403/4404, and stops reconnect on {end: null} or terminal codes", async () => {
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

    for (const [wsCode, expectedCode] of [[4404, "not_found"], [4403, "permission_denied"], [4400, "invalid_input"]] as const) {
      const cb = vi.fn();
      const p = subscribeChart(ctx, "c1", () => undefined, cb);
      await vi.advanceTimersByTimeAsync(1);
      await p;
      sockets[sockets.length - 1].drop(wsCode);
      expect(cb.mock.calls[0][0]?.code).toBe(expectedCode);
    }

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

  it("auto-reconnects chart & workspace streams, prevents retryChart stale onEnd races, and tracks fired_cleared & indicator_error", async () => {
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

    sockets[0].drop(1000);
    await vi.advanceTimersByTimeAsync(500);
    expect(sockets.length).toBe(2);

    const oldSock = sockets[1];
    retryChart(ctx, "c1");
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets.length).toBe(3);
    oldSock.drop(1006);
    await vi.advanceTimersByTimeAsync(1000);
    expect(sockets.length).toBe(3);

    const activeSock = sockets[2];
    activeSock.sendServer({ type: "document", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false });
    activeSock.sendServer({ type: "indicator", instanceId: "ind1", op: "replace", replay: false, meta: [{ id: "v", kind: "plot", title: "V", style: "line" }], time: [1000], values: { v: [5] }, colors: {} });
    expect(store.getState().charts.c1.feed.indicators.has("ind1")).toBe(true);
    activeSock.sendServer({ type: "indicator_error", instanceId: "ind1", code: "worker_restarted", message: "restarting" });
    expect(store.getState().charts.c1.feed.indicators.get("ind1")?.values.v).toEqual([5]);
    activeSock.sendServer({ type: "indicator_error", instanceId: "ind1", code: "script_error", message: "division by zero" });
    const cleared = store.getState().charts.c1.feed.indicators.get("ind1");
    expect(cleared?.meta).toEqual([]);
    expect(cleared?.values).toEqual({});
    expect(cleared?.received).toBe(false);

    setViewReady("c1", true);
    expect(store.getState().charts.c1.viewReady).toBe(true);

    const stopWs = watchWorkspace(ctx, () => undefined);
    await vi.advanceTimersByTimeAsync(1);
    const wsSock = sockets[3];
    wsSock.sendServer({ type: "fired", event: { id: "f1", alertId: "a1", at: 1000, barTime: 900, instrumentId: "i1", symbol: "BTC", message: "m", delivered: {} } });
    wsSock.sendServer({ type: "fired", event: { id: "f2", alertId: "a1", at: 2000, barTime: 1900, instrumentId: "i1", symbol: "BTC", message: "m2", delivered: {} } });
    expect(store.getState().fired.map(e => e.id)).toEqual(["f2", "f1"]);
    wsSock.sendServer({ type: "fired_cleared", id: "f1" });
    expect(store.getState().fired.map(e => e.id)).toEqual(["f2"]);
    wsSock.sendServer({ type: "fired", event: { id: "f1", alertId: "a1", at: 1000, barTime: 900, instrumentId: "i1", symbol: "BTC", message: "m", delivered: { toast: "sent" } } });
    expect(store.getState().fired.map(e => e.id)).toEqual(["f2"]);
    wsSock.sendServer({ type: "fired_cleared", id: null });
    expect(store.getState().fired).toEqual([]);
    expect(store.getState().firedClearedAll).toBe(1);
    stopWs();
  });

  it("keeps failed status intact when cached bars arrive over the chart stream", () => {
    const handlers: { onmessage?: (ev: { data: string }) => void } = {};
    const fakeCtx = {
      routes: {
        fetch: vi.fn(() => new Promise(() => undefined)),
        websocket: vi.fn(() => ({
          binaryType: "arraybuffer",
          close: vi.fn(),
          set onmessage(fn: (ev: { data: string }) => void) { handlers.onmessage = fn; },
          set onopen(fn: () => void) { fn(); },
          set onclose(_fn: unknown) {},
          set onerror(_fn: unknown) {},
        })),
      },
    } as never;
    openChart(fakeCtx, "c-ws-fail");
    const send = (item: unknown) => handlers.onmessage?.({ data: JSON.stringify(item) });
    send({ type: "document", revision: 1, drawingGroup: "g", canUndo: false, canRedo: false, document: makeDoc({ id: "c-ws-fail" }) });
    send({ type: "status", state: "failed", since: 1000, problem: { code: "network_unreachable", message: "Proxy down" } });
    send({ type: "bars", op: "replace", replay: false, priceFormat: { precision: 2, minMove: 0.01 }, time: [1000, 2000], closeTime: [1999, 2999], open: [1, 2], high: [2, 3], low: [1, 1], close: [2, 2], volume: [10, 20] });
    expect(store.getState().charts["c-ws-fail"].status?.state).toBe("failed");
    expect(store.getState().charts["c-ws-fail"].status?.problem?.message).toBe("Proxy down");
    closeChart("c-ws-fail");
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

    store.setState({
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, document: makeDoc(), drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null, error: null, feed: new ChartFeed(),
          hover: null, selectedDrawing: null, focus: null, exchangeZone: null, atStart: false,
          autoScale: true, pricePointer: null, footprintDegraded: null, footprintLoading: false,
          heatmapState: null, domBook: null,
        } as ChartEntry,
      },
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

    await arrange(ctx, "p1", one);
    const after1 = store.getState().layouts.p1;
    expect(after1.arrangement).toBe("1");
    expect("lockedCharts" in after1).toBe(false);
    expect(isFiniteJson(after1)).toBe(true);

    toggleChartLock("p1", "c1");
    expect(store.getState().layouts.p1.lockedCharts).toEqual({ c1: true });
    toggleChartLock("p1", "c1");
    expect("lockedCharts" in store.getState().layouts.p1).toBe(false);
    expect(isFiniteJson(store.getState().layouts.p1)).toBe(true);
  });

  it("enforces 8-chart workspace cap, blocks chart:<id> openTarget over cap, and resets scale when removing last comparison", async () => {
    const makeLayout = (charts: string[]): Layout => ({
      arrangement: String(charts.length),
      charts,
      active: charts[0],
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
      favorites: { timeframes: [], chartTypes: [], indicators: [] },
    });
    store.setState({
      layouts: { p1: makeLayout(["c1", "c2", "c3", "c4"]), p2: makeLayout(["c5", "c6"]) },
    });
    expect(MAX_WORKSPACE_CHARTS).toBe(8);
    expect(workspaceChartCount()).toBe(6);
    expect(workspaceChartCount("p2")).toBe(4);

    const committed: unknown[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (_path: string, init: { body: string }) => {
          const body = JSON.parse(init.body);
          committed.push(body.commands);
          return {
            ok: true,
            status: 200,
            json: async () => ({
              chartId: "c1",
              revision: body.baseRevision + 1,
              document: { ...store.getState().charts.c1.chart!.document, comparisons: [], display: { scale: { mode: "regular" } } },
              drawingGroup: "g1",
              canUndo: true,
              canRedo: false,
            }),
          };
        }),
      },
    } as unknown as ModuleContext;

    store.setState(state => ({
      charts: {
        ...state.charts,
        c1: {
          chart: {
            chartId: "c1", revision: 1, drawingGroup: "g1", canUndo: false, canRedo: false,
            document: makeDoc({
              comparisons: [{ id: "cmp-1", instrument: {} as never, series: {} as never, scale: "same_percent", visible: true }],
              display: { scale: { mode: "percent" } },
            }),
          },
          status: null, indicatorErrors: {}, replay: null, error: null, feed: new ChartFeed(),
          hover: null, pricePointer: null, selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true,
        } as ChartEntry,
      },
    }));

    await removeComparison(ctx, "c1", "cmp-1");
    expect(committed).toEqual([[
      { type: "comparison.delete", id: "cmp-1" },
      { type: "display.update", patch: { scale: { mode: "regular" } } },
    ]]);

    store.setState({
      layouts: { p1: makeLayout(["c1", "c2", "c3", "c4"]), p2: makeLayout(["c5", "c6", "c7", "c8"]) },
    });
    const fakeCtx = (objectId: string) => ({
      initialState: { objectId },
      routes: { websocket: vi.fn(() => ({ binaryType: "", addEventListener: vi.fn(), close: vi.fn() })) },
    }) as unknown as ModuleContext;
    await expect(initialLayout(fakeCtx("chart:c9"))).rejects.toMatchObject({
      code: "invalid_input",
      message: expect.stringContaining("8 charts"),
    });
    const existing = await initialLayout(fakeCtx("chart:c1"));
    expect(existing.charts).toEqual(["c1"]);
  });

  it("routes unlocked multi-pane targets, guards focusMatchesChart instrumentId, and handles ChartBinding fetchOlder limits", async () => {
    const layoutOneLocked: Layout = {
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
      favorites: DEFAULT_FAVORITES,
      lockedCharts: { c1: true },
    };
    expect(resolveTargetChartId(layoutOneLocked)).toBe("c2");
    expect(resolveTargetChartId({ ...layoutOneLocked, lockedCharts: { c1: true, c2: true } })).toBeNull();

    const docOld = makeDoc({ instrument: makeInstrument({ instrumentId: "vi1_btc" }) });
    const docNew = makeDoc({ instrument: makeInstrument({ instrumentId: "vi2_aapl" }) });
    expect(focusMatchesChart({ at: 1_700_000_000_000, instrumentId: "vi2_aapl" }, docOld, docOld.series.seriesId)).toBe(false);
    expect(focusMatchesChart({ at: 1_700_000_000_000, instrumentId: "vi2_aapl" }, docNew, docOld.series.seriesId)).toBe(false);
    expect(focusMatchesChart({ at: 1_700_000_000_000, instrumentId: "vi2_aapl" }, docNew, docNew.series.seriesId)).toBe(true);

    for (const scenario of [
      { reachedStart: true, limitReached: false, expectedSubstring: "No earlier history available" },
    ]) {
      const chartId = `chart-focus-${scenario.reachedStart ? "start" : "limit"}`;
      const doc = makeDoc({ id: chartId });
      const feed = new ChartFeed();
      feed.takeBars({
        type: "bars", op: "replace",
        time: [1_700_000_000_000, 1_700_000_060_000], closeTime: [1_700_000_060_000, 1_700_000_120_000],
        open: [100, 101], high: [102, 103], low: [99, 100], close: [101, 102], volume: [50, 60],
        hasMoreBefore: true, limitReached: false, boxSize: null,
      });
      const earliestBar = feed.bars.time[0];
      store.setState(state => ({
        charts: {
          ...state.charts,
          [chartId]: {
            chart: { chartId, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
            status: null, indicatorErrors: {}, replay: null, error: null, feed,
            hover: null, pricePointer: null, selectedDrawing: null,
            focus: { at: earliestBar - 86_400_000 * 10, instrumentId: doc.instrument.instrumentId, seriesId: doc.series.seriesId },
            exchangeZone: "UTC", atStart: false, autoScale: true,
          } as ChartEntry,
        },
      }));

      const notices: { title: string; detail: string }[] = [];
      const centerOn = vi.fn();
      const ctx = {
        actions: {
          call: vi.fn(() => Promise.resolve({})),
        },
        routes: {
          fetch: vi.fn(() => Promise.resolve({
            ok: true, status: 200,
            json: () => Promise.resolve({ loaded: 0, reachedStart: scenario.reachedStart, limitReached: scenario.limitReached }),
          })),
        },
      } as unknown as ModuleContext;

      const binding = Object.create(ChartBinding.prototype) as {
        ctx: ModuleContext; chartId: string; document: ChartDocument; barsSeries: string;
        view: { centerOn: ReturnType<typeof vi.fn>; showTimes: ReturnType<typeof vi.fn> };
        disposed: boolean; backfilling: boolean; showFocus(): void;
        onNotice?: (title: string, detail: string) => void;
      };
      binding.ctx = ctx;
      binding.chartId = chartId;
      binding.document = doc;
      binding.barsSeries = doc.series.seriesId;
      binding.view = { centerOn, showTimes: vi.fn() };
      binding.disposed = false;
      binding.backfilling = false;
      binding.onNotice = (title, detail) => notices.push({ title, detail });

      binding.showFocus();
      await new Promise(resolve => setTimeout(resolve, 25));

      expect(centerOn).toHaveBeenCalledWith(earliestBar);
      expect(notices).toHaveLength(1);
      expect(notices[0].title).toBe("Go to date");
      expect(notices[0].detail).toContain(scenario.expectedSubstring);
      expect(ctx.actions.call).not.toHaveBeenCalled();
      expect(store.getState().charts[chartId].focus).toBeNull();
    }
  });

  it("summarizes failed alert deliveries concisely and resolves new alert mobile default from live channels + setting", () => {
    expect(failedDeliverySummary(undefined)).toBeNull();
    expect(failedDeliverySummary({})).toBeNull();
    expect(failedDeliverySummary({ toast: "sent", sound: "sent", mobile: "sent" })).toBeNull();
    expect(failedDeliverySummary({ toast: "failed", sound: "sent" })).toBe("Popup failed");
    expect(failedDeliverySummary({ mobile: "failed", toast: "failed", sound: "failed" }))
      .toBe("Popup failed · Sound failed · Channel push failed");
    expect(failedDeliverySummary({ webhook: "failed" })).toBe("webhook failed");

    const enabledChannel = [{ id: "ch1", enabled: true, configured: true }];
    const inactiveChannels = [
      { id: "ch1", enabled: false, configured: true },
      { id: "ch2", enabled: true, configured: false },
    ];
    expect(resolveNewAlertMobileDefault({ values: { alertMobile: { value: true } } }, [])).toBe(false);
    expect(resolveNewAlertMobileDefault({ values: { alertMobile: { value: true } } }, inactiveChannels)).toBe(false);
    expect(resolveNewAlertMobileDefault({ values: { alertMobile: { value: true } } }, enabledChannel)).toBe(true);
    expect(resolveNewAlertMobileDefault({ values: { alertMobile: { value: false } } }, enabledChannel)).toBe(false);
  });

  it("focuses the exact chart pane for chart:<chartId> targets and skips redundant commits for already-shown instruments", () => {
    const fetch = vi.fn();
    const ctx = { routes: { fetch } } as unknown as ModuleContext;
    const doc1 = makeDoc({ id: "c1", instrument: makeInstrument({ instrumentId: "vi1_btc" }) });
    const doc2 = makeDoc({ id: "c2", instrument: makeInstrument({ instrumentId: "vi2_eth" }) });
    store.setState({
      layouts: {
        p1: {
          arrangement: "2h",
          charts: ["c1", "c2"],
          active: "c1",
          sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
          favorites: DEFAULT_FAVORITES,
          lockedCharts: { c1: true },
        },
      },
      charts: {
        c1: { chart: { chartId: "c1", revision: 1, document: doc1, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
        c2: { chart: { chartId: "c2", revision: 1, document: doc2, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
      },
    });

    // Multi-pane chart:<id> focuses exact pane without touching backend.
    expect(acceptChartTarget(ctx, "p1", "chart:c2")).toBe(true);
    expect(store.getState().layouts.p1.active).toBe("c2");
    expect(acceptChartTarget(ctx, "p1", "chart:c9")).toBe(false);
    expect(store.getState().layouts.p1.active).toBe("c2");

    // Re-focus locked c1, then target its already-shown instrument -> returns true without committing or clobbering c2.
    expect(acceptChartTarget(ctx, "p1", "chart:c1")).toBe(true);
    expect(store.getState().layouts.p1.active).toBe("c1");
    expect(acceptChartTarget(ctx, "p1", `instrument:vi1_btc/${doc1.series.timeframe}`)).toBe(true);
    expect(store.getState().layouts.p1.active).toBe("c1");
    expect(fetch).not.toHaveBeenCalled();

    // Targeting an instrument already shown on a non-active pane focuses that pane without issuing a backend commit.
    expect(acceptChartTarget(ctx, "p1", `instrument:vi2_eth/${doc2.series.timeframe}`)).toBe(true);
    expect(store.getState().layouts.p1.active).toBe("c2");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("keeps state.charts[chartId] reference stable when hover or pricePointer changes", () => {
    const doc = makeDoc({ id: "c1" });
    store.setState({
      charts: {
        c1: { chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
      },
      hoverByChart: {},
      pricePointerByChart: {},
    });
    const chartsBefore = store.getState().charts;
    const entryBefore = chartsBefore.c1;

    setHover("c1", 42);
    expect(store.getState().hoverByChart.c1).toBe(42);
    expect(store.getState().charts).toBe(chartsBefore);
    expect(store.getState().charts.c1).toBe(entryBefore);

    setPricePointer("c1", { y: 120, price: 99.5 });
    expect(store.getState().pricePointerByChart.c1).toEqual({ y: 120, price: 99.5 });
    expect(store.getState().charts).toBe(chartsBefore);
    expect(store.getState().charts.c1).toBe(entryBefore);

    closeChart("c1");
    expect("c1" in store.getState().hoverByChart).toBe(false);
    expect("c1" in store.getState().pricePointerByChart).toBe(false);

    // Late hover/pointer callbacks after closeChart must not resurrect closed chart entries.
    setHover("c1", 7);
    setPricePointer("c1", { y: 10, price: 1 });
    expect("c1" in store.getState().hoverByChart).toBe(false);
    expect("c1" in store.getState().pricePointerByChart).toBe(false);
  });

  it("forwards syncChartIds for drawing commits and undo/redo in multi-chart layouts and adopts syncedCharts immediately", async () => {
    const doc1 = makeDoc({ id: "c1" });
    const doc2 = makeDoc({ id: "c2" });
    const syncedDoc2 = makeDoc({
      id: "c2",
      drawings: {
        g: [{ id: "d1", tool: "hline", points: [{ time: 1000, price: 100 }], paneId: "price", style: {}, settings: {}, visibility: {}, locked: false, visible: true, sync: "layout" }],
      },
    });
    store.setState({
      layouts: {
        p1: {
          arrangement: "2h",
          charts: ["c1", "c2"],
          active: "c1",
          sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: true },
          favorites: DEFAULT_FAVORITES,
        },
      },
      charts: {
        c1: { chart: { chartId: "c1", revision: 1, document: doc1, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
        c2: { chart: { chartId: "c2", revision: 1, document: doc2, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
      },
    });
    expect(syncPeersOf("c1")).toEqual(["c2"]);

    const requests: { path: string; body: Record<string, unknown> }[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (path: string, init: { body: string }) => {
          const body = JSON.parse(init.body) as Record<string, unknown>;
          requests.push({ path, body });
          if (path === "/charts/commit" && (body.commands as Command[])[0].type === "display.update") {
            return { ok: true, json: async () => ({ chartId: "c1", revision: 2, document: doc1, drawingGroup: "g", canUndo: true, canRedo: false }) };
          }
          if (path === "/charts/commit") {
            return {
              ok: true,
              json: async () => ({
                chartId: "c1", revision: 3, document: doc1, drawingGroup: "g", canUndo: true, canRedo: false,
                syncedCharts: [{ chartId: "c2", revision: 2, document: syncedDoc2, drawingGroup: "g", canUndo: false, canRedo: false }],
              }),
            };
          }
          return {
            ok: true,
            json: async () => ({
              chartId: "c1", revision: 4, document: doc1, drawingGroup: "g", canUndo: true, canRedo: true,
              syncedCharts: [{ chartId: "c2", revision: 3, document: doc2, drawingGroup: "g", canUndo: false, canRedo: false }],
            }),
          };
        }),
      },
    } as unknown as ModuleContext;

    // Non-drawing commands do not attach syncChartIds.
    await commit(ctx, "c1", [{ type: "display.update", patch: { precision: 2 } }]);
    expect(requests[0].body.syncChartIds).toBeUndefined();

    // Drawing commands attach peer chart ids and immediately apply syncedCharts to c2.
    await commit(ctx, "c1", [{
      type: "drawing.add",
      value: { id: "d1", tool: "hline", points: [{ time: 1000, price: 100 }], paneId: "price", style: {}, settings: {}, visibility: {}, locked: false, visible: true, sync: "layout" },
    }]);
    expect(requests[1].body.syncChartIds).toEqual(["c2"]);
    expect(chartEntry("c2").chart!.revision).toBe(2);
    expect(chartEntry("c2").chart!.document.drawings.g).toHaveLength(1);

    // Undo also forwards syncChartIds and adopts syncedCharts immediately.
    await undo(ctx, "c1", false);
    expect(requests[2]).toEqual({ path: "/charts/undo", body: { chartId: "c1", syncChartIds: ["c2"] } });
    expect(chartEntry("c2").chart!.revision).toBe(3);
    expect(chartEntry("c2").chart!.document.drawings).toEqual({});
  });

  it("serializes concurrent drawing commits and undo across peer charts in the same layout", async () => {
    const doc1 = makeDoc({ id: "c1" });
    const doc2 = makeDoc({ id: "c2" });
    store.setState({
      layouts: {
        p1: {
          arrangement: "2h",
          charts: ["c1", "c2"],
          active: "c1",
          sync: { symbol: false, interval: false, crosshair: true, time: false, dateRange: false, drawings: true },
          favorites: DEFAULT_FAVORITES,
        },
      },
      charts: {
        c1: { chart: { chartId: "c1", revision: 1, document: doc1, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
        c2: { chart: { chartId: "c2", revision: 1, document: doc2, drawingGroup: "g", canUndo: false, canRedo: false }, feed: new ChartFeed() } as ChartEntry,
      },
    });

    const sent: { path: string; chartId: string; baseRevision?: number }[] = [];
    const gates: (() => void)[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn((path: string, init: { body: string }) => {
          const body = JSON.parse(init.body) as { chartId: string; baseRevision?: number };
          sent.push({ path, chartId: body.chartId, baseRevision: body.baseRevision });
          return new Promise(resolve => {
            gates.push(() => {
              const rev1 = chartEntry("c1").chart!.revision + 1;
              const rev2 = chartEntry("c2").chart!.revision + 1;
              const primary = body.chartId === "c1"
                ? { chartId: "c1", revision: rev1, document: doc1, drawingGroup: "g", canUndo: true, canRedo: false }
                : { chartId: "c2", revision: rev2, document: doc2, drawingGroup: "g", canUndo: true, canRedo: false };
              const peer = body.chartId === "c1"
                ? { chartId: "c2", revision: rev2, document: doc2, drawingGroup: "g", canUndo: false, canRedo: false }
                : { chartId: "c1", revision: rev1, document: doc1, drawingGroup: "g", canUndo: false, canRedo: false };
              resolve({ ok: true, json: async () => ({ ...primary, syncedCharts: [peer] }) });
            });
          });
        }),
      },
    } as unknown as ModuleContext;

    // Fire drawing commit on c1, then immediately drawing commit on c2, then undo on c1 without awaiting.
    const first = commit(ctx, "c1", [{
      type: "drawing.add",
      value: { id: "d1", tool: "hline", points: [{ time: 1000, price: 100 }], paneId: "price", style: {}, settings: {}, visibility: {}, locked: false, visible: true, sync: "layout" },
    }]);
    const second = commit(ctx, "c2", [{
      type: "drawing.update", id: "d1", patch: { locked: true },
    }]);
    const third = undo(ctx, "c1", false);
    const settled = settleCharts(["c1", "c2"]);
    let allSettled = false;
    void settled.then(() => { allSettled = true; });

    await new Promise(resolve => setTimeout(resolve));
    expect(sent).toEqual([{ path: "/charts/commit", chartId: "c1", baseRevision: 1 }]);
    expect(allSettled).toBe(false);

    gates[0]();
    await new Promise(resolve => setTimeout(resolve));
    // c2's commit must wait for c1 and see c2's synced revision (2), never stale revision 1.
    expect(sent).toEqual([
      { path: "/charts/commit", chartId: "c1", baseRevision: 1 },
      { path: "/charts/commit", chartId: "c2", baseRevision: 2 },
    ]);

    gates[1]();
    await new Promise(resolve => setTimeout(resolve));
    expect(sent).toHaveLength(3);
    expect(sent[2]).toEqual({ path: "/charts/undo", chartId: "c1", baseRevision: undefined });
    expect(allSettled).toBe(false);

    gates[2]();
    expect(await first).toBe(true);
    expect(await second).toBe(true);
    await third;
    await settled;
    expect(allSettled).toBe(true);
    expect(chartEntry("c1").chart!.revision).toBe(4);
    expect(chartEntry("c2").chart!.revision).toBe(4);
  });

  it("auto-retries failed /indicators/catalog without polluting workspaceError, coalesces forced refetches, and reports honest settings states", async () => {
    vi.useFakeTimers();
    const sockets: FakeSocket[] = [];
    let catalogCalls = 0;
    const sampleEntry = {
      source: "user" as const,
      id: "vegas.py",
      digest: "d1",
      visibleRange: false,
      readsSignals: false,
      codeSignalChannels: [],
      description: "",
      category: "Other",
      alertConditions: [],
      title: "Vegas",
      shortTitle: "Vegas",
      overlay: true,
      inputs: [{ id: "len", title: "Length", type: "int", default: 144 }],
      error: null,
      line: null,
    };

    const ctx = makeCtx(sockets, path => {
      if (path === "/indicators/catalog") {
        catalogCalls += 1;
        if (catalogCalls === 1) throw new Error("/indicators/catalog timed out");
        return { folder: "/ind", entries: [sampleEntry] };
      }
      return {};
    });

    store.setState({ catalog: null, catalogStatus: "idle", catalogError: null, workspaceError: null });
    const stop = watchWorkspace(ctx, () => undefined);
    await vi.advanceTimersByTimeAsync(1);

    // 1. Initial timeout sets catalogError/catalogStatus="error" and leaves workspaceError untouched.
    expect(catalogCalls).toBe(1);
    expect(store.getState().workspaceError).toBeNull();
    expect(store.getState().catalogStatus).toBe("error");
    expect(store.getState().catalogError).toContain("timed out");
    expect(store.getState().catalog).toBeNull();

    // Settings availability MUST refuse to show "no inputs" and MUST disable Reset while catalog failed/loading.
    const onErr = resolveInputsAvailability({
      isDerived: false, catalogLoaded: false, catalogStatus: "error",
      catalogError: "/indicators/catalog timed out", hasDefinition: false, entryError: null,
    });
    expect(onErr.kind).toBe("catalog_error");
    expect(onErr.canReset).toBe(false);

    const onLoad = resolveInputsAvailability({
      isDerived: false, catalogLoaded: false, catalogStatus: "loading",
      catalogError: null, hasDefinition: false, entryError: null,
    });
    expect(onLoad.kind).toBe("loading");
    expect(onLoad.canReset).toBe(false);

    const onScriptErr = resolveInputsAvailability({
      isDerived: false, catalogLoaded: true, catalogStatus: "ready",
      catalogError: null, hasDefinition: true, entryError: "SyntaxError: bad",
    });
    expect(onScriptErr.kind).toBe("entry_error");
    expect(onScriptErr.canReset).toBe(false);

    // 2. Exponential backoff auto-retries after 500ms, recovers catalog, and clears catalogError.
    await vi.advanceTimersByTimeAsync(500);
    expect(catalogCalls).toBe(2);
    expect(store.getState().catalogStatus).toBe("ready");
    expect(store.getState().catalogError).toBeNull();
    expect(store.getState().catalog?.length).toBe(1);

    const onReady = resolveInputsAvailability({
      isDerived: false, catalogLoaded: true, catalogStatus: "ready",
      catalogError: null, hasDefinition: true, entryError: null,
    });
    expect(onReady).toEqual({ kind: "ready", canReset: true });

    // Stale loaded catalog with an unlisted indicator still reports loading/error honestly instead of "missing".
    const onStaleLoading = resolveInputsAvailability({
      isDerived: false, catalogLoaded: true, catalogStatus: "loading",
      catalogError: null, hasDefinition: false, entryError: null,
    });
    expect(onStaleLoading).toEqual({ kind: "loading", canReset: false });

    const onStaleError = resolveInputsAvailability({
      isDerived: false, catalogLoaded: true, catalogStatus: "error",
      catalogError: "network down", hasDefinition: false, entryError: null,
    });
    expect(onStaleError).toEqual({ kind: "catalog_error", canReset: false, message: "network down" });

    // Manual Retry clears any pending watchWorkspace backoff timer so no duplicate fetch fires later.
    let manualCalls = 0;
    const retryCtx = makeCtx(sockets, path => {
      if (path === "/indicators/catalog") {
        manualCalls += 1;
        if (manualCalls === 1) throw new Error("transient fail");
        return { folder: "/ind", entries: [sampleEntry] };
      }
      return {};
    });
    stop();
    store.setState({ catalog: null, catalogStatus: "idle", catalogError: null, workspaceError: null });
    const stop2 = watchWorkspace(retryCtx, () => undefined);
    await vi.advanceTimersByTimeAsync(1);
    expect(manualCalls).toBe(1);
    await refreshCatalog(retryCtx, { force: true });
    expect(manualCalls).toBe(2);
    // Advance well past the scheduled 500ms retry delay -> timer was cancelled, so no 3rd call!
    await vi.advanceTimersByTimeAsync(5000);
    expect(manualCalls).toBe(2);
    stop2();

    // 3. Singleflight shares non-forced calls; force=true triggers one tail refetch after in-flight settles.
    let resolveFirst!: (val: unknown) => void;
    let fetchCount = 0;
    const gatedCtx = makeCtx(sockets, path => {
      if (path === "/indicators/catalog") {
        fetchCount += 1;
        if (fetchCount === 1) return new Promise(r => { resolveFirst = r; });
        return { folder: "/ind", entries: [{ ...sampleEntry, id: "fresh.py" }] };
      }
      return {};
    });
    const p1 = refreshCatalog(gatedCtx);
    const p2 = refreshCatalog(gatedCtx);
    const pForced = refreshCatalog(gatedCtx, { force: true });
    expect(fetchCount).toBe(1);
    resolveFirst({ folder: "/ind", entries: [sampleEntry] });
    await Promise.all([p1, p2, pForced]);
    expect(fetchCount).toBe(2);
    expect(store.getState().catalog?.[0]?.id).toBe("fresh.py");

    // 4. Tail refetch that rejects quickly propagates its error to the force=true waiter without launching a 3rd fetch.
    let resolveFirstErr!: (val: unknown) => void;
    let errFetchCount = 0;
    const failTailCtx = makeCtx(sockets, path => {
      if (path === "/indicators/catalog") {
        errFetchCount += 1;
        if (errFetchCount === 1) return new Promise(r => { resolveFirstErr = r; });
        throw new Error("tail failed");
      }
      return {};
    });
    const e1 = refreshCatalog(failTailCtx);
    const eForced = refreshCatalog(failTailCtx, { force: true });
    resolveFirstErr({ folder: "/ind", entries: [sampleEntry] });
    await e1;
    await expect(eForced).rejects.toThrow("tail failed");
    expect(errFetchCount).toBe(2);
  });
});
