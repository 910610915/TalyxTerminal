/* Unit tests for extracted pure Footprint layout/aggregation math, ChartView scale helpers, and ChartBinding helpers. */
import { describe, expect, it } from "vitest";
import {
  DEFAULT_FOOTPRINT_SETTINGS,
  MID_AUTO_CELL_PX,
  MIN_AUTO_CELL_PX,
  MIN_FOOTPRINT_SPACING,
  MIN_NUMBERED_CELL_H,
  aggregateFootprintBar,
  classifyVisibleFootprintBars,
  computeAutoFootprintStep,
  computeBidAskCellAlpha,
  computeDeltaCellAlpha,
  computeFootprintColumnLayout,
  computeLevelMetrics,
  computeRowGeometry,
  computeValueArea,
  decideFootprintRenderMode,
  fmtCompactQty,
  fmtFootprintCellQty,
  hasBarTradeData,
  isDarkHex,
  isPartialHistoricalFootprintBar,
  lowerBoundTimes,
  normalizeFootprintSettings,
  resolveBarStep,
  resolveFootprintCandleRange,
  resolveTargetCellPx,
  resolveVisibleFootprintBaseStep,
  type FootprintBarData,
  type FootprintLevelData,
} from "./footprintLayout";
import {
  FUTURE_AHEAD,
  clampNonNegativeScaleMargins,
  computeAnchoredRange,
  computeFutureWhitespaceTimes,
  computeWheelRange,
  footprintInitialSpacing,
  shouldRestoreNormalBarSpacing,
} from "./chartViewScale";
import {
  buildViewSyncPayload,
  focusMatchesChart,
  isNonNegativeAsset,
} from "../chart/bindingHistory";
import {
  createPendingFeedBatch,
  recordFeedEvent,
} from "../chart/bindingStream";
import {
  computeEventQueryWindow,
} from "../chart/bindingOverlays";
import { linesFromAlerts } from "./alertLines";
import type { Alert } from "../wire";

function makeLevel(price: number, buyVolume: number, sellVolume: number): FootprintLevelData {
  return {
    price,
    buyVolume,
    sellVolume,
    totalVolume: buyVolume + sellVolume,
    delta: buyVolume - sellVolume,
    buyImbalance: false,
    sellImbalance: false,
  };
}

function makeBar(overrides: Partial<FootprintBarData> = {}): FootprintBarData {
  const levels = overrides.levels ?? [
    makeLevel(100, 10, 5),
    makeLevel(101, 40, 20),
    makeLevel(102, 15, 10),
  ];
  const buyVolume = levels.reduce((acc, l) => acc + l.buyVolume, 0);
  const sellVolume = levels.reduce((acc, l) => acc + l.sellVolume, 0);
  return {
    time: 1_700_000_000_000,
    open: 100,
    high: 102,
    low: 100,
    close: 102,
    volume: buyVolume + sellVolume,
    buyVolume,
    sellVolume,
    delta: buyVolume - sellVolume,
    poc: 101,
    sideKind: "exchange",
    buyImbalanceRuns: [],
    sellImbalanceRuns: [],
    levels,
    ...overrides,
  };
}

describe("footprintLayout pure math", () => {
  it("normalizes settings defaults and preserves explicit boolean/numeric overrides", () => {
    expect(normalizeFootprintSettings()).toEqual(DEFAULT_FOOTPRINT_SETTINGS);
    expect(normalizeFootprintSettings({
      mode: "trades",
      cluster: "delta",
      step: 2.5,
      poc: false,
      stacked: false,
      imbalanceRatio: 4,
      minImbalanceRun: 2,
      showCandle: false,
    })).toEqual({
      mode: "trades",
      cluster: "delta",
      step: 2.5,
      poc: false,
      stacked: false,
      imbalanceRatio: 4,
      minImbalanceRun: 2,
      showCandle: false,
    });
  });

  it("computes symmetric column geometry and LOD text-fit flags across zoom tiers", () => {
    const detailed = computeFootprintColumnLayout(64, true);
    expect(detailed.candleW).toBe(3);
    expect(detailed.clusterOffset).toBe(0);
    expect(detailed.clusterW).toBeCloseTo(detailed.candleW + detailed.halfW * 2, 8);
    expect(detailed.showBidAskNumbers).toBe(true);
    expect(detailed.showDeltaNumbers).toBe(true);
    expect(detailed.showSummaryFooter).toBe(true);

    const deltaOnly = computeFootprintColumnLayout(42, true);
    expect(deltaOnly.showBidAskNumbers).toBe(false);
    expect(deltaOnly.showDeltaNumbers).toBe(true);
    expect(deltaOnly.showSummaryFooter).toBe(false);

    const compact = computeFootprintColumnLayout(20, true);
    expect(compact.candleW).toBe(2.5);
    expect(compact.showBidAskNumbers).toBe(false);
    expect(compact.showDeltaNumbers).toBe(false);

    const noCandle = computeFootprintColumnLayout(52, false);
    expect(noCandle.candleW).toBe(0);
    expect(noCandle.clusterW).toBeCloseTo(1 + noCandle.halfW * 2, 8);

    expect(resolveTargetCellPx("bidAsk", detailed)).toBe(MIN_AUTO_CELL_PX);
    expect(resolveTargetCellPx("bidAsk", compact)).toBe(MID_AUTO_CELL_PX);
    expect(resolveTargetCellPx("delta", deltaOnly)).toBe(MIN_AUTO_CELL_PX);
    expect(resolveTargetCellPx("profile", detailed)).toBe(MID_AUTO_CELL_PX);
    expect(resolveTargetCellPx("deltaProfile", detailed)).toBe(MID_AUTO_CELL_PX);
  });

  it("picks nice integer auto tick-steps and aligns per-bar steps cleanly", () => {
    expect(computeAutoFootprintStep(0.5, 0.01, 15)).toBe(0.5);
    expect(computeAutoFootprintStep(0.5, 0, 15)).toBe(0.5);
    // baseStep <= 0 falls back to 0.01 -> rawMult=1500 -> nice ladder rounds 1.5 up to 2 -> 20
    expect(computeAutoFootprintStep(0, 1, 15)).toBe(20);

    // Small multiplier ladder (2,3,4,5,6,8,10)
    expect(computeAutoFootprintStep(1, 0.15, 15)).toBe(3);
    expect(computeAutoFootprintStep(1, 0.45, 15)).toBe(8);

    // Large multiplier decade rounding (>= 10x) always covers targetCellPx
    const largeStep = computeAutoFootprintStep(0.25, 18, 15);
    expect(largeStep / 18).toBeGreaterThanOrEqual(15);
    expect(largeStep % 0.25).toBeCloseTo(0, 8);

    expect(resolveBarStep(5, 5)).toBe(5);
    expect(resolveBarStep(4, 5)).toBe(5);
    expect(resolveBarStep(7.2, 2.5)).toBe(7.5);
  });

  it("computes row geometry, level metrics, and heatmap/delta cell opacity curves", () => {
    const tall = computeRowGeometry(100, 120);
    expect(tall).toEqual({ top: 100, rawH: 20, cellH: 19, midY: 109.5, rowDetailed: true });

    const inverted = computeRowGeometry(120, 100);
    expect(inverted.top).toBe(100);
    expect(inverted.cellH).toBe(19);

    const mid = computeRowGeometry(50, 54);
    expect(mid.cellH).toBe(3.5);
    expect(mid.rowDetailed).toBe(false);

    const thin = computeRowGeometry(50, 51);
    expect(thin.cellH).toBe(1.5);
    expect(MIN_NUMBERED_CELL_H).toBe(13);

    expect(computeLevelMetrics([])).toEqual({ maxSide: 1e-12, maxTotal: 1e-12, maxAbsDelta: 1e-12 });
    const metrics = computeLevelMetrics([makeLevel(100, 30, 5), makeLevel(101, 10, 45)]);
    expect(metrics).toEqual({ maxSide: 45, maxTotal: 55, maxAbsDelta: 35 });

    // Zero volume dims cleanly inside vs outside VA
    expect(computeBidAskCellAlpha(0, 100, true, true, false)).toBe(0.06);
    expect(computeBidAskCellAlpha(0, 100, false, true, false)).toBe(0.025);
    // Detailed imbalance gets crisp contrast boost
    expect(computeBidAskCellAlpha(80, 100, true, true, true)).toBe(0.62);
    expect(computeBidAskCellAlpha(80, 100, false, true, true)).toBe(0.44);
    // Higher volume produces strictly higher alpha
    expect(computeBidAskCellAlpha(90, 100, true, false, false)).toBeGreaterThan(
      computeBidAskCellAlpha(10, 100, true, false, false),
    );
    expect(computeDeltaCellAlpha(90, 100, true, true)).toBeGreaterThan(
      computeDeltaCellAlpha(10, 100, false, true),
    );
  });

  it("formats compact & tabular quantities, hex luminance, and binary search lowerBound", () => {
    expect(fmtCompactQty(Number.NaN)).toBe("0");
    expect(fmtCompactQty(2_500_000_000)).toBe("2.5G");
    expect(fmtCompactQty(15_000)).toBe("15k");
    expect(fmtCompactQty(1_250)).toBe("1.3k");
    expect(fmtCompactQty(1e-7)).toBe("1.0e-7");

    expect(fmtFootprintCellQty(1_500_000_000)).toBe("1.5B");
    expect(fmtFootprintCellQty(2_000_000)).toBe("2M");
    expect(fmtFootprintCellQty(12_400)).toBe("12K");
    expect(fmtFootprintCellQty(1_500)).toBe("1.5K");
    expect(fmtFootprintCellQty(0.001, 0.5)).toBe("0"); // dust suppressed relative to refMax >= 0.2
    expect(fmtFootprintCellQty(0.002, 0.05)).toBe("0.002");
    expect(fmtFootprintCellQty(0.0002, 0.05)).toBe("0"); // dust suppressed relative to refMax >= 0.02
    expect(fmtFootprintCellQty(0.0002, 0.005)).toBe("0.00020");

    expect(isDarkHex("#111318")).toBe(true);
    expect(isDarkHex("#f7f8fa")).toBe(false);
    expect(isDarkHex("invalid")).toBe(true);

    const times = [100, 200, 200, 400];
    expect(lowerBoundTimes(times, 50)).toBe(0);
    expect(lowerBoundTimes(times, 200)).toBe(1);
    expect(lowerBoundTimes(times, 300)).toBe(3);
    expect(lowerBoundTimes(times, 500)).toBe(4);
  });

  it("aggregates fine levels with diagonal imbalances, non-contiguous run splitting, Value Area, and POC tie-break", () => {
    // Two equally max-volume buckets at 100 and 120, plus lower volume at 110 -> both equidistant from mid=110 -> lower price (100) wins tie-break
    const tieBar = makeBar({
      levels: [
        makeLevel(100, 50, 50),
        makeLevel(110, 10, 10),
        makeLevel(120, 50, 50),
      ],
    });
    const tieAgg = aggregateFootprintBar(tieBar, 10, 1, 3, 2);
    expect(tieAgg.poc).toBe(100);

    // Gap between idx=2 (price=10) and idx=4 (price=20) must break contiguous buy imbalance run
    const gappedBar = makeBar({
      levels: [
        makeLevel(0, 1, 2),
        makeLevel(5, 20, 2),   // idx=1: buy 20 >= 3*2 -> buyImb
        makeLevel(10, 20, 2),  // idx=2: buy 20 >= 3*2 -> buyImb (run of 2: 5..10)
        makeLevel(20, 30, 1),  // idx=4: below (idx=3) undefined -> NOT buyImb
        makeLevel(25, 30, 1),  // idx=5: buy 30 >= 3*1 -> buyImb (run of 1 < minRun=2)
      ],
    });
    const gappedAgg = aggregateFootprintBar(gappedBar, 5, 1, 3, 2);
    expect(gappedAgg.buyImbalanceRuns).toEqual([{ fromPrice: 5, toPrice: 10, count: 2 }]);
    expect(gappedAgg.sellImbalanceRuns).toEqual([]);

    // Value area edge cases: empty, zero-volume, and null POC fallback
    expect(computeValueArea([], null)).toEqual({ vah: null, val: null });
    expect(computeValueArea([makeLevel(10, 0, 0), makeLevel(11, 0, 0)], 11)).toEqual({ vah: 11, val: 11 });
    expect(computeValueArea([makeLevel(10, 5, 5), makeLevel(11, 40, 40), makeLevel(12, 5, 5)], null)).toEqual({ val: 11, vah: 11 });
  });

  it("classifies visible footprint vs skeleton bars and resolves degrade/canvas mode cleanly", () => {
    const t0 = 1_700_000_000_000;
    const t1 = t0 + 60_000;
    const t2 = t0 + 120_000;
    const fullBar = makeBar({ time: t0 });
    const partialHist = makeBar({
      time: t1,
      open: 100, high: 101, low: 100, close: 101,
      levels: [makeLevel(100, 2, 1)],
    });
    const partialLive = makeBar({
      time: t2,
      open: 100, high: 101, low: 100, close: 101,
      levels: [makeLevel(100, 2, 1)],
    });
    expect(hasBarTradeData(fullBar)).toBe(true);
    expect(hasBarTradeData(makeBar({ levels: [] }))).toBe(false);

    const bars = new Map<number, FootprintBarData>([
      [t0, fullBar],
      [t1, partialHist],
      [t2, partialLive],
    ]);
    const allOhlc = {
      time: [t0, t1, t2],
      open: [100, 100, 100],
      high: [102, 150, 150],
      low: [100, 90, 90],
      close: [102, 140, 140],
      volume: [100, 1000, 1000],
    };

    const res = classifyVisibleFootprintBars({
      allOhlc,
      bars,
      barTimes: [t0, t1, t2],
      fromTime: t0,
      toTime: t2,
      timeToX: t => (t - t0) / 1000,
    });
    expect(res.hasOhlcFeed).toBe(true);
    // t0 (full) and t2 (last forming bar) render as footprint; t1 (incomplete historical) degrades to skeleton candle
    expect(res.visibleTradeBars.map(v => v.bar.time)).toEqual([t0, t2]);
    expect(res.skeletonOhlcBars).toHaveLength(1);
    expect(res.skeletonOhlcBars[0].x).toBe(60);

    // Fallback path without OHLC series feed
    const noFeed = classifyVisibleFootprintBars({
      allOhlc: null,
      bars,
      barTimes: [t0, t1, t2],
      fromTime: t0,
      toTime: t2,
      timeToX: t => (t - t0) / 1000,
      ohlcAt: t => (t === t1 ? { open: 100, high: 150, low: 90, close: 140, volume: 1000 } : null),
    });
    expect(noFeed.hasOhlcFeed).toBe(false);
    expect(noFeed.visibleTradeBars.map(v => v.bar.time)).toEqual([t0, t2]);
    expect(noFeed.skeletonOhlcBars).toHaveLength(1);

    // Render mode / degradation state machine
    expect(decideFootprintRenderMode({
      spacing: MIN_FOOTPRINT_SPACING - 1, hasOhlcFeed: true, visibleTradeCount: 2, skeletonCount: 0, loading: false,
    })).toEqual({ degrade: "zoom", canvasActive: true, mode: "zoom_candles" });
    expect(decideFootprintRenderMode({
      spacing: 40, hasOhlcFeed: true, visibleTradeCount: 0, skeletonCount: 0, loading: false,
    })).toEqual({ degrade: "no_trades", canvasActive: true, mode: "empty" });
    expect(decideFootprintRenderMode({
      spacing: 40, hasOhlcFeed: true, visibleTradeCount: 0, skeletonCount: 2, loading: true,
    })).toEqual({ degrade: null, canvasActive: true, mode: "footprint" });
    expect(decideFootprintRenderMode({
      spacing: 40, hasOhlcFeed: true, visibleTradeCount: 0, skeletonCount: 2, loading: false,
    })).toEqual({ degrade: "no_trades", canvasActive: true, mode: "footprint" });
    expect(decideFootprintRenderMode({
      spacing: 40, hasOhlcFeed: true, visibleTradeCount: 2, skeletonCount: 1, loading: false,
    })).toEqual({ degrade: null, canvasActive: true, mode: "footprint" });

    // Auxiliary coverage helpers
    expect(isPartialHistoricalFootprintBar(partialHist, { open: 100, high: 150, low: 90, close: 140, volume: null }, false)).toBe(true);
    expect(resolveFootprintCandleRange({ open: 100, high: 102, low: 99, close: 101 }, null, 1).partialCoverage).toBe(false);
    expect(resolveVisibleFootprintBaseStep([t0], new Map([[t0, 0.25], [t1, 10]]), 5)).toBe(0.25);
  });
});

describe("chartViewScale pure helpers", () => {
  it("builds bounded future whitespace for tiny bar counts, scales up to FUTURE_AHEAD on full windows, and skips snapshot/brick projections", () => {
    const bars = [1000, 2000, 3000];
    const continuous = computeFutureWhitespaceTimes(bars, 1, { kind: "continuous", step: 1000 }, false, false);
    // Tiny bar counts (3 bars) cap future whitespace to 20 slots (not 500 = +8m20s on 1s).
    expect(continuous).toHaveLength(1 + 20);
    expect(continuous[0]).toEqual({ time: 1000 });
    expect(continuous[1]).toEqual({ time: 4000 });
    expect(continuous[continuous.length - 1]).toEqual({ time: 3000 + 20 * 1000 });

    const fullBars = Array.from({ length: 300 }, (_, i) => (i + 1) * 1000);
    const fullContinuous = computeFutureWhitespaceTimes(fullBars, 1, { kind: "continuous", step: 1000 }, false, false);
    expect(fullContinuous).toHaveLength(1 + FUTURE_AHEAD);
    expect(fullContinuous[fullContinuous.length - 1]).toEqual({ time: 300_000 + FUTURE_AHEAD * 1000 });

    const calendar = computeFutureWhitespaceTimes(
      bars,
      0,
      { kind: "calendar", open: [2000, 3000, 5000, 7000], close: [3000, 4000, 6000, 8000], coveredUntil: 10_000 },
      false,
      false,
    );
    expect(calendar).toEqual([{ time: 5000 }, { time: 7000 }]);

    expect(computeFutureWhitespaceTimes(bars, 1, { kind: "continuous", step: 1000 }, true, false)).toEqual([{ time: 1000 }]);
    expect(computeFutureWhitespaceTimes(bars, 1, { kind: "continuous", step: 1000 }, false, true)).toEqual([{ time: 1000 }]);
    expect(computeFutureWhitespaceTimes([], 0, { kind: "continuous", step: 1000 }, false, false)).toEqual([]);
  });

  it("guards non-negative margins, normal-spacing restoration, anchoring, and wheel zoom limits", () => {
    expect(clampNonNegativeScaleMargins(0, 100, 0.1, 0.08, true)).toEqual({ top: 0.1, bottom: 0 });
    expect(clampNonNegativeScaleMargins(-5, 100, 0.1, 0.08, true)).toEqual({ top: 0.1, bottom: 0.08 });
    expect(clampNonNegativeScaleMargins(1, 100, 0.1, 0.08, false)).toEqual({ top: 0.1, bottom: 0.08 });
    expect(shouldRestoreNormalBarSpacing(Number.NaN, 6, true)).toBe(false);
    expect(computeAnchoredRange(0, 800, 6)).toBeNull();
    expect(footprintInitialSpacing(Number.NaN)).toBe(36);

    const noop = computeWheelRange({
      range: { from: 10, to: 50 }, spacing: 20, width: 820, appliedBars: 100, deltaX: 0, deltaY: 0, deltaMode: 0,
    });
    expect(noop).toEqual({ from: 10, to: 50, spacing: 20 });
  });
});

describe("ChartBinding extracted pure helpers", () => {
  it("identifies non-negative asset classes, guards focus matching, and builds view-sync payloads", () => {
    expect(isNonNegativeAsset("equity")).toBe(true);
    expect(isNonNegativeAsset("crypto")).toBe(true);
    expect(isNonNegativeAsset("future")).toBe(false);
    expect(isNonNegativeAsset(null)).toBe(false);

    const doc = {
      instrument: { instrumentId: "inst-1" } as never,
      series: { seriesId: "ser-1" } as never,
    };
    expect(focusMatchesChart({ at: 1000, seriesId: "ser-1", instrumentId: "inst-1" }, doc, "ser-1")).toBe(true);
    expect(focusMatchesChart({ at: 1000, seriesId: "ser-2" }, doc, "ser-1")).toBe(false);
    expect(focusMatchesChart({ at: 1000 }, doc, "ser-old")).toBe(false);

    expect(buildViewSyncPayload({ from: 10, to: 19, following: true, rightMargin: 3 }, [0])).toEqual({ bars: 10, rightMargin: 3 });
    expect(buildViewSyncPayload({ from: 1, to: 2, following: false, rightMargin: 0 }, [100, 200, 300])).toEqual({ left: 200, right: 300 });
    expect(buildViewSyncPayload({ from: 1, to: 2, following: false, rightMargin: 0 }, [])).toBeNull();
    expect(buildViewSyncPayload({ from: 2, to: 1, following: false, rightMargin: 0 }, [100, 200, 300])).toBeNull();
    expect(buildViewSyncPayload({ from: 5, to: 4, following: true, rightMargin: 0 }, [0])).toBeNull();
  });

  it("coalesces feed stream events, computes event query windows, and extracts active alert prices", () => {
    const batch = createPendingFeedBatch();
    recordFeedEvent(batch, { kind: "bars", replace: false });
    recordFeedEvent(batch, { kind: "bars", replace: true });
    recordFeedEvent(batch, { kind: "format" });
    recordFeedEvent(batch, { kind: "indicator", id: "sma", rebuild: false, drawings: false, from: 50 });
    recordFeedEvent(batch, { kind: "indicator", id: "sma", rebuild: true, drawings: true, from: 20 });
    recordFeedEvent(batch, { kind: "comparison", id: "cmp", replace: false, from: 30 });
    recordFeedEvent(batch, { kind: "comparison", id: "cmp", replace: true, from: 10 });
    expect(batch.replace).toBe(true);
    expect(batch.bars).toBe(true);
    expect(batch.format).toBe(true);
    expect(batch.indicators.get("sma")).toEqual({ rebuild: true, drawings: true, profile: false, heatmap: false, from: 20 });
    recordFeedEvent(batch, { kind: "indicator", id: "sma", rebuild: false, drawings: false, profile: true, from: 30 });
    expect(batch.indicators.get("sma")).toEqual({ rebuild: true, drawings: true, profile: true, heatmap: false, from: 20 });
    recordFeedEvent(batch, { kind: "indicator", id: "sma", rebuild: false, drawings: false, heatmap: true, from: 35 });
    expect(batch.indicators.get("sma")).toEqual({ rebuild: true, drawings: true, profile: true, heatmap: true, from: 20 });
    expect(batch.comparisons.get("cmp")).toEqual({ replace: true, from: 10 });

    const nowMs = Date.parse("2026-12-01T12:00:00Z");
    const t0 = Date.parse("2026-10-01T00:00:00Z");
    const tLast = Date.parse("2026-12-01T00:00:00Z");
    const dailyWin = computeEventQueryWindow({ time: [t0, tLast], closeTime: [t0 + 86_400_000, tLast + 86_400_000] }, "1d", nowMs);
    expect(dailyWin).toEqual({
      daily: true,
      start: "2026-09-30",
      macroStart: "2026-11-30",
      end: "2027-01-01",
    });
    const intradayWin = computeEventQueryWindow({ time: [t0, tLast], closeTime: [t0 + 3_600_000, tLast + 3_600_000] }, "1h", nowMs);
    expect(intradayWin.daily).toBe(false);
    expect(intradayWin.macroStart).toBe(intradayWin.start);
    expect(intradayWin.end).toBe("2026-12-08");

    // Historical imported datasets must cap event queries at the dataset's own last bar instead of nowMs.
    const hist0 = Date.parse("2024-05-09T18:00:00Z");
    const histLast = Date.parse("2024-05-13T12:00:00Z");
    const importedWin = computeEventQueryWindow(
      { time: [hist0, histLast], closeTime: [hist0 + 900_000, histLast + 900_000] },
      "15m",
      nowMs,
      null,
      false,
      true,
    );
    expect(importedWin).toEqual({
      daily: false,
      start: "2024-05-08",
      macroStart: "2024-05-08",
      end: "2024-05-14",
    });

    const alerts: Record<string, Alert> = {
      a1: {
        id: "a1",
        state: "active",
        target: { kind: "series", instrument: { instrumentId: "inst-1" } },
        conditions: [
          { left: { kind: "price", field: "close" }, right: { kind: "value", value: 100 }, right2: { kind: "value", value: 110 } },
          { left: { kind: "price", field: "close" }, right: { kind: "value", value: 100 } },
        ],
      } as unknown as Alert,
      a2: {
        id: "a2",
        state: "paused",
        target: { kind: "series", instrument: { instrumentId: "inst-1" } },
        conditions: [{ left: { kind: "price", field: "close" }, right: { kind: "value", value: 999 } }],
      } as unknown as Alert,
      a3: {
        id: "a3",
        state: "active",
        target: { kind: "series", instrument: { instrumentId: "inst-2" } },
        conditions: [{ left: { kind: "price", field: "close" }, right: { kind: "value", value: 500 } }],
      } as unknown as Alert,
    };
    expect(linesFromAlerts(Object.values(alerts), "inst-1").map(line => line.price)).toEqual([100, 110]);
  });
});
