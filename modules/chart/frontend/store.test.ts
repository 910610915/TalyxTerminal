import { expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartFeed } from "./feed";
import { reportHealth } from "./health";
import { defaultParams } from "./panel/IndicatorsDialog";
import { chartEntry, closeChart, commit, openChart, settleCharts, store, switchSymbol, type ChartEntry } from "./store";
import type { ChartState, Command, IndicatorInput } from "./wire";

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
