import { afterEach, describe, expect, it, vi } from "vitest";
import type { ErrorValue, ModuleContext, Subscription } from "@talyx/sdk";
import { ManagedStream } from "./managedStream";
import { parseCoverageCapabilities } from "./chart/capabilities";
import { isFootprintSupportedForInstrument } from "./chart/footprintController";
import { isSubMinuteTimeframe, timeframeDivides, timeframeMs } from "./chart/timeframes";
import { ChartFeed } from "./feed";
import { executeChartRemedy, store } from "./store";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("ManagedStream", () => {
  it("retries with exponential backoff on transient drops and resets attempts after receiving data", async () => {
    vi.useFakeTimers();
    let endCb: ((err?: ErrorValue) => void) | null = null;
    let itemCb: ((item: string) => void) | null = null;
    const delays: number[] = [];
    const openFlags: boolean[] = [];
    const received: string[] = [];

    const connect = vi.fn((onItem: (item: string) => void, onEnd: (err?: ErrorValue) => void) => {
      itemCb = onItem;
      endCb = onEnd;
      return Promise.resolve<Subscription>({ id: "s", close: vi.fn(async () => undefined) });
    });

    const stream = new ManagedStream<string>({
      connect,
      onItem: item => received.push(item),
      onOpen: reconnecting => openFlags.push(reconnecting),
      delayFn: attempt => {
        const d = (attempt + 1) * 100;
        delays.push(d);
        return d;
      },
    });

    stream.start();
    expect(connect).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(0);
    expect(openFlags).toEqual([false]);

    // Drop transiently -> attempt 0 (100ms)
    endCb?.({ code: "connection_lost", message: "dropped" } as ErrorValue);
    expect(stream.disconnected).toBe(true);
    expect(delays).toEqual([100]);

    await vi.advanceTimersByTimeAsync(100);
    expect(connect).toHaveBeenCalledTimes(2);
    expect(openFlags).toEqual([false, true]);
    expect(stream.disconnected).toBe(false);

    // Receiving an item resets attempt counter back to 0
    itemCb?.("hello");
    expect(received).toEqual(["hello"]);
    endCb?.({ code: "connection_lost", message: "dropped again" } as ErrorValue);
    expect(delays).toEqual([100, 100]);

    stream.close();
  });

  it("stops reconnecting on terminal error codes and clean server end", async () => {
    vi.useFakeTimers();
    let endCb: ((err?: ErrorValue) => void) | null = null;
    const errors: Array<{ terminal: boolean }> = [];

    const connect = vi.fn((_onItem: (item: string) => void, onEnd: (err?: ErrorValue) => void) => {
      endCb = onEnd;
      return Promise.resolve<Subscription>({ id: "s", close: vi.fn(async () => undefined) });
    });

    const stream = new ManagedStream<string>({
      connect,
      onItem: () => undefined,
      onError: (_err, terminal) => errors.push({ terminal }),
    });

    stream.start();
    await Promise.resolve();
    endCb?.({ code: "not_found", message: "gone" } as ErrorValue);
    expect(errors).toEqual([{ terminal: true }]);
    vi.advanceTimersByTime(60_000);
    expect(connect).toHaveBeenCalledTimes(1);
    stream.close();

    // Clean end (undefined error) does not reconnect when reconnectOnCleanEnd is false
    const cleanConnect = vi.fn((_onItem: (item: string) => void, onEnd: (err?: ErrorValue) => void) => {
      endCb = onEnd;
      return Promise.resolve<Subscription>({ id: "s2", close: vi.fn(async () => undefined) });
    });
    const cleanStream = new ManagedStream<string>({ connect: cleanConnect, onItem: () => undefined });
    cleanStream.start();
    await Promise.resolve();
    endCb?.(undefined);
    vi.advanceTimersByTime(60_000);
    expect(cleanConnect).toHaveBeenCalledTimes(1);
    cleanStream.close();
  });

  it("recovers immediately on visibilitychange and guards close races on in-flight subscriptions", async () => {
    vi.useFakeTimers();
    let visHandler: (() => void) | null = null;
    const origDoc = globalThis.document;
    const fakeDoc = {
      visibilityState: "hidden",
      addEventListener: vi.fn((ev: string, fn: () => void) => { if (ev === "visibilitychange") visHandler = fn; }),
      removeEventListener: vi.fn(),
    };
    Object.defineProperty(globalThis, "document", { value: fakeDoc, configurable: true });

    try {
      let endCb: ((err?: ErrorValue) => void) | null = null;
      let resolveSecond!: (sub: Subscription) => void;
      const lateSubClose = vi.fn(async () => undefined);
      let callCount = 0;

      const connect = vi.fn((_onItem: (item: string) => void, onEnd: (err?: ErrorValue) => void) => {
        callCount += 1;
        endCb = onEnd;
        if (callCount === 1) {
          return Promise.resolve<Subscription>({ id: "s1", close: vi.fn(async () => undefined) });
        }
        return new Promise<Subscription>(resolve => { resolveSecond = resolve; });
      });

      const stream = new ManagedStream<string>({
        connect,
        onItem: () => undefined,
        delayFn: () => 30_000,
      });

      stream.start();
      await vi.advanceTimersByTimeAsync(0);
      endCb?.({ code: "connection_lost", message: "sleep" } as ErrorValue);
      expect(stream.disconnected).toBe(true);

      // Page wakes up -> immediate reconnect instead of waiting 30s
      fakeDoc.visibilityState = "visible";
      visHandler?.();
      expect(connect).toHaveBeenCalledTimes(2);

      // Close while 2nd subscription is still in-flight -> late resolution must immediately close
      stream.close();
      expect(fakeDoc.removeEventListener).toHaveBeenCalled();
      resolveSecond({ id: "s2", close: lateSubClose });
      await vi.advanceTimersByTimeAsync(0);
      expect(lateSubClose).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(globalThis, "document", { value: origDoc, configurable: true });
    }
  });
});

describe("W1-C timeframes, structured capabilities, and unified executeChartRemedy", () => {
  it("delegates timeframeMs/isSubMinuteTimeframe/timeframeDivides to @talyx/vocab including 1M vs 1m", () => {
    expect(timeframeMs("1M")).toBe(30 * 86_400_000);
    expect(timeframeMs("1mo")).toBe(30 * 86_400_000);
    expect(timeframeMs("1m")).toBe(60_000);
    expect(timeframeMs("5s")).toBe(5_000);
    expect(isSubMinuteTimeframe("15s")).toBe(true);
    expect(isSubMinuteTimeframe("1m")).toBe(false);
    expect(isSubMinuteTimeframe("1M")).toBe(false);
    expect(timeframeDivides("1s", "5s")).toBe(true);
    expect(timeframeDivides("1s", "1m")).toBe(false);
    expect(timeframeDivides("1m", "5m")).toBe(true);
  });

  it("prioritizes top-level Market capabilities[instrumentId] and supports trades-based sub-minute fallback", () => {
    const structured = parseCoverageCapabilities({
      columns: [],
      rows: [],
      capabilities: {
        vi2_hk_0700: {
          supportsSubMinute: false,
          supportsQuotesHistory: false,
          supportsTradesHistory: false,
          supportsFootprint: false,
          barTimeframes: ["1d"],
          subMinuteTimeframes: [],
        },
        vi1_btc: {
          supportsSubMinute: true,
          supportsQuotesHistory: false,
          supportsTradesHistory: true,
          supportsFootprint: true,
          barTimeframes: ["1m", "5m", "1d"],
          subMinuteTimeframes: ["1s", "5s"],
        },
      },
    } as never, "vi2_hk_0700");

    expect(structured.loaded).toBe(true);
    expect(structured.supportsFootprint).toBe(false);
    expect(structured.subMinute).toBe(false);
    expect(isFootprintSupportedForInstrument({ venueId: "HK", calendarId: "XHKG" }, structured)).toBe(false);

    const structuredBtc = parseCoverageCapabilities({
      columns: [],
      rows: [],
      capabilities: {
        vi1_btc: {
          supportsSubMinute: true,
          supportsQuotesHistory: false,
          supportsTradesHistory: true,
          supportsFootprint: true,
          barTimeframes: ["1m", "5m", "1d"],
          subMinuteTimeframes: ["1s", "5s"],
        },
      },
    } as never, "vi1_btc");
    expect(structuredBtc.supportsFootprint).toBe(true);
    expect(structuredBtc.subMinute).toBe(true);
    expect(structuredBtc.trades).toBe(true);
    expect(structuredBtc.subMinuteTimeframes).toEqual(["1s", "5s"]);

    // Row fallback: historical trades row enables both trades, subMinute, and supportsFootprint
    const tradesFallback = parseCoverageCapabilities({
      columns: [
        { name: "data" },
        { name: "source" },
        { name: "local" },
        { name: "available" },
      ],
      rows: [
        ["trades", { id: "databento" }, null, { earliest: "2024-01-01", live: "none" }],
      ],
    } as never);
    expect(tradesFallback.trades).toBe(true);
    expect(tradesFallback.subMinute).toBe(true);
    expect(tradesFallback.supportsFootprint).toBe(true);
  });

  it("unifies remedy execution across view overlays and direct actions with busy guard", async () => {
    const chartId = "chart-remedy-test";
    const panelId = "panel-remedy-test";
    const retryOp = vi.fn();
    store.setState(state => ({
      overlays: { ...state.overlays, [panelId]: null },
      charts: {
        ...state.charts,
        [chartId]: {
          chart: null,
          status: null,
          indicatorErrors: {},
          replay: null,
          error: "Needs payment",
          retryOperation: retryOp,
          feed: new ChartFeed(),
          selectedDrawing: null,
          focus: null,
          exchangeZone: null,
          atStart: false,
          autoScale: true,
          footprintDegraded: null,
          heatmapState: null,
          domBook: null,
        },
      },
    }));

    const call = vi.fn(async () => ({}));
    const ctx = {
      actions: { call },
      routes: { websocket: vi.fn(() => ({ close: vi.fn() })) },
    } as unknown as ModuleContext;

    const beforeOverlay = vi.fn();
    const okView = await executeChartRemedy(ctx, panelId, chartId, {
      label: "Confirm",
      action: "market.estimate_fetch",
      view: "market.fetch_confirm",
      props: { sourceId: "databento" },
    }, { fromStreamProblem: false, onBeforeOverlay: beforeOverlay });

    expect(okView).toBe(true);
    expect(beforeOverlay).toHaveBeenCalledTimes(1);
    const overlay = store.getState().overlays[panelId];
    expect(overlay?.kind).toBe("remedy");
    if (overlay?.kind === "remedy") {
      overlay.onCompleted?.();
    }
    expect(retryOp).toHaveBeenCalledTimes(1);

    // Direct action remedy runs once and guards concurrent re-entry
    let resolveAction!: () => void;
    const slowCall = vi.fn(() => new Promise<void>(resolve => { resolveAction = resolve; }));
    const slowCtx = { actions: { call: slowCall } } as unknown as ModuleContext;
    const busyStates: boolean[] = [];
    const settled: boolean[] = [];

    const p1 = executeChartRemedy(slowCtx, panelId, chartId, {
      label: "Enable source",
      action: "market.write_source",
      input: { op: "enable" },
    }, {
      fromStreamProblem: false,
      onBusyChange: b => busyStates.push(b),
      onActionSettled: s => settled.push(s),
    });
    const p2 = executeChartRemedy(slowCtx, panelId, chartId, {
      label: "Enable source",
      action: "market.write_source",
      input: { op: "enable" },
    });

    expect(await p2).toBe(false);
    expect(slowCall).toHaveBeenCalledTimes(1);
    resolveAction();
    expect(await p1).toBe(true);
    expect(busyStates).toEqual([true, false]);
    expect(settled).toEqual([true]);
    expect(retryOp).toHaveBeenCalledTimes(2);
  });
});
