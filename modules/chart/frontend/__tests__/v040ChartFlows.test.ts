import { describe, expect, it, vi } from "vitest";
import { ContractError } from "@talyx/sdk";
import { parseCoverageCapabilities } from "../chart/capabilities";
import { backfillChartHistory } from "../chart/bindingHistory";
import { footprintWindowBudget, isFootprintSupportedForTimeframe } from "../chart/footprintController";
import { computeViewportSliceBounds, hasExternalMarkers } from "../chart/bindingOverlays";
import { checkLayerSize } from "../engine/researchLayer";
import { isSubMinuteTimeframe, TIMEFRAME_GROUPS } from "../panel/TimeframeMenu";
import { clearChartError, extractRemedyFromError, isPaymentErrorRemedy, receiveChartItem, reportChartError, store } from "../store";
import { ChartFeed } from "../feed";
import type { StoredResearchLayer } from "../wire";

describe("Chart v0.4.0 sub-minute timeframes & footprint gate", () => {
  it("exposes Seconds group (1s, 5s, 10s, 15s, 30s) in TIMEFRAME_GROUPS", () => {
    const secondsGroup = TIMEFRAME_GROUPS.find(([, tfs]) => tfs.includes("1s"));
    expect(secondsGroup).toBeDefined();
    expect(secondsGroup![1]).toEqual(["1s", "5s", "10s", "15s", "30s"]);
    expect(isSubMinuteTimeframe("1s")).toBe(true);
    expect(isSubMinuteTimeframe("30s")).toBe(true);
    expect(isSubMinuteTimeframe("1m")).toBe(false);
    expect(isSubMinuteTimeframe("1d")).toBe(false);
  });

  it("derives sub-minute capability strictly from Market read_coverage declarations", () => {
    const withSeconds = parseCoverageCapabilities({
      columns: [
        { name: "data", type: "string" },
        { name: "timeframe", type: "string" },
        { name: "source", type: "string" },
        { name: "local", type: "object" },
        { name: "available", type: "object" },
      ],
      rows: [
        ["bars", "1s", "dukascopy", null, { live: "realtime", earliest: "2003-05-05" }],
      ],
      nextCursor: null,
    } as never);
    expect(withSeconds.loaded).toBe(true);
    expect(withSeconds.subMinute).toBe(true);
    expect(withSeconds.subMinuteReason).toBeNull();

    const withHistoricalQuotes = parseCoverageCapabilities({
      columns: [
        { name: "data", type: "string" },
        { name: "timeframe", type: "string" },
        { name: "source", type: "string" },
        { name: "local", type: "object" },
        { name: "available", type: "object" },
      ],
      rows: [
        ["quotes", null, "dukascopy", null, { periods: ["1m"], earliest: "2003-05-05", live: "realtime" }],
      ],
      nextCursor: null,
    } as never);
    expect(withHistoricalQuotes.subMinute).toBe(true);

    // Live-snapshot-only quotes (Yahoo / Tencent / CCXT tickers with no historical periods/earliest) must NOT enable sub-minute
    const snapshotQuotesOnly = parseCoverageCapabilities({
      columns: [
        { name: "data", type: "string" },
        { name: "timeframe", type: "string" },
        { name: "source", type: "string" },
        { name: "local", type: "object" },
        { name: "available", type: "object" },
      ],
      rows: [
        ["bars", "1d", "yfinance", null, { periods: ["1d"], live: "delayed" }],
        ["quotes", null, "yfinance", null, { periods: [], earliest: null, live: "delayed" }],
        ["quotes", null, "tencent", null, { periods: [], earliest: null, live: "realtime" }],
      ],
      nextCursor: null,
    } as never);
    expect(snapshotQuotesOnly.loaded).toBe(true);
    expect(snapshotQuotesOnly.subMinute).toBe(false);
    expect(snapshotQuotesOnly.subMinuteReason).toBeTruthy();

    const dailyOnly = parseCoverageCapabilities({
      columns: [
        { name: "data", type: "string" },
        { name: "timeframe", type: "string" },
        { name: "source", type: "string" },
        { name: "local", type: "object" },
        { name: "available", type: "object" },
      ],
      rows: [
        ["bars", "1d", "yfinance", null, { live: "delayed" }],
      ],
      nextCursor: null,
    } as never);
    expect(dailyOnly.loaded).toBe(true);
    expect(dailyOnly.subMinute).toBe(false);
    expect(dailyOnly.subMinuteReason).toBeTruthy();
  });

  it("disables Volume Footprint on < 1m timeframes and keeps 1m..1d enabled", () => {
    for (const tf of ["1s", "5s", "15s", "30s", "1w"]) {
      expect(isFootprintSupportedForTimeframe(tf)).toBe(false);
    }
    for (const tf of ["1m", "5m", "15m", "1h", "1d"]) {
      expect(isFootprintSupportedForTimeframe(tf)).toBe(true);
    }
    expect(footprintWindowBudget(1_000)).toBeNull();
    expect(footprintWindowBudget(30_000)).toBeNull();
    expect(footprintWindowBudget(60_000)).not.toBeNull();
  });
});

describe("Chart v0.4.0 silent 402 remedy handling", () => {
  it("extracts remedy.view and remedy.props from 402 errors and stores them quietly without auto-opening overlays", () => {
    const chartId = "chart-silent-402";
    const panelId = "panel-silent-402";
    store.setState(state => ({
      overlays: { ...state.overlays, [panelId]: null },
      charts: {
        ...state.charts,
        [chartId]: {
          chart: null,
          status: null,
          indicatorErrors: {},
          replay: null,
          error: null,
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

    const err402 = {
      code: "payment_required",
      message: "Usage-billed data requires confirmation",
      details: {
        remedy: {
          label: "Check cost and fetch",
          action: "market.estimate_fetch",
          view: "market.fetch_confirm",
          props: { request: { symbols: ["AAPL"], billing: "paid" }, sourceId: "databento" },
        },
      },
    };
    const remedy = extractRemedyFromError(err402);
    expect(remedy).not.toBeNull();
    expect(remedy!.view).toBe("market.fetch_confirm");
    expect(remedy!.props).toEqual({ request: { symbols: ["AAPL"], billing: "paid" }, sourceId: "databento" });

    reportChartError(chartId, err402.message, undefined, remedy);
    // Quiet button data is stored on the chart entry; NO modal overlay is auto-opened!
    expect(store.getState().charts[chartId]?.errorRemedy?.view).toBe("market.fetch_confirm");
    expect(store.getState().overlays[panelId]).toBeNull();

    // ContractError (.value.details.remedy) is also extracted identically
    const contract402 = new ContractError({
      code: "payment_required",
      message: "Paid data required",
      details: { remedy: err402.details.remedy },
    });
    expect(extractRemedyFromError(contract402)?.view).toBe("market.fetch_confirm");

    // Auto-backfill pauses while a 402 errorRemedy is active (prevents repeated 402 loop on left drag)
    const feed = store.getState().charts[chartId]!.feed;
    feed.loaded = true;
    feed.partial = false;
    feed.hasMoreBefore = true;
    expect(feed.current).toBe(true);
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: { ...state.charts[chartId]!, chart: { chartId } as never },
      },
    }));
    const fetchOlder = vi.fn();
    const host = {
      ctx: {} as never,
      chartId,
      document: null,
      barsSeries: "",
      view: null,
      disposed: false,
      backfilling: false,
      showFocus: () => undefined,
      fetchOlder,
    };
    backfillChartHistory(host);
    expect(fetchOlder).not.toHaveBeenCalled();

    clearChartError(chartId);
    backfillChartHistory(host);
    expect(fetchOlder).toHaveBeenCalledTimes(1);
  });

  it("preserves payment_required/cost_exceeded errorRemedy across live bars append and healthy status packets", () => {
    const chartId = "chart-sticky-402";
    const feed = new ChartFeed();
    feed.streamReached(1);
    const baseDoc = {
      id: chartId,
      instrument: { instrumentId: "inst-aapl", symbol: "AAPL", venueId: "US" },
      series: { seriesId: "s-aapl-1m", timeframe: "1m" },
      indicators: [],
    };
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: {
          chart: { chartId, revision: 1, document: baseDoc as never, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null,
          indicatorErrors: {},
          replay: null,
          error: null,
          errorCode: null,
          errorRemedy: null,
          feed,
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

    const ctx = {} as never;
    const payRemedy = {
      label: "Check cost and fetch",
      action: "market.fetch",
      input: { symbols: ["AAPL"], billing: "paid" },
      view: "market.fetch_confirm",
      props: { request: { symbols: ["AAPL"], billing: "paid" }, sourceId: "databento" },
    };
    reportChartError(chartId, "Payment confirmation required", undefined, payRemedy, "payment_required");
    expect(isPaymentErrorRemedy(store.getState().charts[chartId])).toBe(true);

    // Live bars append MUST NOT wipe out a pending payment errorRemedy!
    receiveChartItem(ctx, chartId, {
      type: "bars",
      op: "append",
      replay: false,
      time: [1_700_000_000_000],
      closeTime: [1_700_000_060_000],
      open: [100],
      high: [101],
      low: [99],
      close: [100.5],
      volume: [50],
    });
    expect(store.getState().charts[chartId]?.errorRemedy).toEqual(payRemedy);
    expect(store.getState().charts[chartId]?.error).toBe("Payment confirmation required");

    // Healthy status packets (live / delayed / history_only / market_closed) MUST NOT wipe it out either!
    for (const healthyState of ["live", "delayed", "history_only", "market_closed"] as const) {
      receiveChartItem(ctx, chartId, {
        type: "status",
        state: healthyState,
        problem: null,
        since: 1_700_000_060_000,
      });
      expect(store.getState().charts[chartId]?.errorRemedy).toEqual(payRemedy);
      expect(store.getState().charts[chartId]?.error).toBe("Payment confirmation required");
    }

    // Switching series via document DOES clear the payment remedy!
    receiveChartItem(ctx, chartId, {
      type: "document",
      revision: 2,
      document: { ...baseDoc, series: { seriesId: "s-aapl-1d", timeframe: "1d" } } as never,
      drawingGroup: "g",
      canUndo: false,
      canRedo: false,
    });
    expect(store.getState().charts[chartId]?.errorRemedy).toBeNull();
    expect(store.getState().charts[chartId]?.error).toBeNull();

    // Regular non-payment error still clears on healthy status / bars append as before!
    reportChartError(chartId, "Temporary error", undefined, null, "unavailable");
    receiveChartItem(ctx, chartId, {
      type: "status",
      state: "live",
      problem: null,
      since: 1_700_000_120_000,
    });
    expect(store.getState().charts[chartId]?.error).toBeNull();
  });
});

describe("Chart v0.4.0 large marker file Plan A frontend guards", () => {
  it("accepts 500k markerFile layers in checkLayerSize while keeping 20k inline guard", () => {
    const bigLayer: StoredResearchLayer = {
      id: "lay-500k",
      label: "Big backtest",
      instrumentId: "inst-fx",
      timeframe: "1s",
      adjustment: "raw",
      window: { from: "2024-01-01T00:00:00Z", to: "2024-01-10T00:00:00Z" },
      panes: [],
      series: [],
      markers: [],
      markerFile: { path: "/tmp/markers.parquet", sha256: "a".repeat(64), bytes: 12_345_678 },
      markerCount: 500_000,
      hasMarkerFile: true,
      digest: "b".repeat(64),
    };
    expect(() => checkLayerSize(bigLayer)).not.toThrow();
    expect(hasExternalMarkers(bigLayer)).toBe(true);

    const inlineTooLarge = {
      ...bigLayer,
      markerFile: null,
      hasMarkerFile: false,
      markers: Array.from({ length: 20_001 }, (_, i) => ({
        time: new Date(1_700_000_000_000 + i * 1000).toISOString(),
        side: "buy" as const,
        price: 100,
        quantity: 1,
      })),
    };
    expect(() => checkLayerSize(inlineTooLarge)).toThrow();
  });

  it("computes padded viewport slice bounds from visibleBars", () => {
    const times = [1_700_000_000_000, 1_700_000_060_000, 1_700_000_120_000, 1_700_000_180_000, 1_700_000_240_000];
    const bounds = computeViewportSliceBounds(
      {
        visibleBars: () => ({ from: 1, to: 3, following: false, rightMargin: 0 }),
        barTimes: () => times,
      },
      times,
    );
    expect(bounds).not.toBeNull();
    // [1_700_000_060_000, 1_700_000_180_000] span=120_000 -> pad=30_000
    expect(bounds!.start).toBe(1_700_000_030_000);
    expect(bounds!.end).toBe(1_700_000_210_000);
  });
});
