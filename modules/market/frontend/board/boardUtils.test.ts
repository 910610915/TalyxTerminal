import type { ModuleContext } from "@talyx/sdk";
import { describe, expect, it, vi } from "vitest";
import { panelCall } from "../panel/data";
import { datasetKindLabel, marketLabel, marketOfVenue } from "./dataPanelShared";
import { formatDisplayCode, resolveInstLabels } from "./cells";
import {
  clampDailyLastPx,
  computeIntradayAvgRel,
  dailyAxisIndices,
  intradaySparkPointsOf,
  intradayXFractions,
  spreadBucketFill,
} from "./charts";
import { sessionOf } from "./day";
import { openInstrumentInChart } from "./Detail";
import { compact } from "./format";
import { startVisibilityPoll } from "./polling";
import { ordered, type Column } from "./QuoteTable";
import { formatSignedCompact, formatTwSnapshotLabel, resolveTwPollConfig } from "./TwPage";
import type { BoardInstrument } from "./types";

describe("Board utilities, charts, polling, formatting & panelCall regressions", () => {
  it("formats negative compact numbers using Math.abs magnitude", () => {
    expect(compact(-1_200_000)).toBe("-1.20M");
    expect(compact(-15_000_000)).toBe("-15.0M");
    expect(compact(-150_000_000)).toBe("-150M");
    expect(compact(-2_500_000_000)).toBe("-2.50B");
    expect(compact(150_000_000)).toBe("150M");
  });

  it("handles non-JSON HTML responses (502/504) in panelCall without SyntaxError", async () => {
    const ctx502 = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: false,
          status: 502,
          text: async () => "<html><body>502 Bad Gateway</body></html>",
        })),
      },
    } as unknown as ModuleContext;

    await expect(panelCall(ctx502, "library")).rejects.toMatchObject({
      code: "handler_error",
      message: "Market answered 502",
    });

    const ctx200Html = {
      routes: {
        fetch: vi.fn(async () => ({
          ok: true,
          status: 200,
          text: async () => "<html>unexpected</html>",
        })),
      },
    } as unknown as ModuleContext;

    await expect(panelCall(ctx200Html, "library")).rejects.toMatchObject({
      code: "handler_error",
      message: "Market returned a non-JSON response (HTTP 200)",
    });
  });

  it("computes real cumulative VWAP for Intraday average line when volume is present", () => {
    // prev = 100; bar 0: close=100, vol=100; bar 1: close=110, vol=900
    // Simple average of rel = (0 + 10) / 2 = 5.0%
    // True VWAP = (100*100 + 110*900) / 1000 = 109 => +9.0%
    const avg = computeIntradayAvgRel(
      [{ c: 100, v: 100 }, { c: 110, v: 900 }],
      100,
    );
    expect(avg[0]).toBeCloseTo(0, 6);
    expect(avg[1]).toBeCloseTo(9, 6);

    // Without volume, gracefully falls back to simple mean (5%)
    const noVol = computeIntradayAvgRel([{ c: 100, v: 0 }, { c: 110, v: 0 }], 100);
    expect(noVol[1]).toBeCloseTo(5, 6);
  });

  it("fixes Spread bar colors when mid === -1 (no flat bucket)", () => {
    const buckets = [{ n: 20 }, { n: 30 }, { n: 40 }, { n: 10 }];
    expect(spreadBucketFill(buckets[0]!, 0, 4, -1)).toBe("var(--tx-down)");
    expect(spreadBucketFill(buckets[1]!, 1, 4, -1)).toBe("var(--tx-down)");
    expect(spreadBucketFill(buckets[2]!, 2, 4, -1)).toBe("var(--tx-up)");
    expect(spreadBucketFill(buckets[3]!, 3, 4, -1)).toBe("var(--tx-up)");

    // With explicit flat bucket at index 1
    const withFlat = [{ n: 10 }, { n: 5, flat: true }, { n: 20 }];
    expect(spreadBucketFill(withFlat[0]!, 0, 3, 1)).toBe("var(--tx-down)");
    expect(spreadBucketFill(withFlat[1]!, 1, 3, 1)).toBe("var(--tx-text-3)");
    expect(spreadBucketFill(withFlat[2]!, 2, 3, 1)).toBe("var(--tx-up)");
  });

  it("clamps daily lastPx and deduplicates X-axis indices for n <= 3", () => {
    expect(dailyAxisIndices(2)).toEqual([0, 1]);
    expect(dailyAxisIndices(3)).toEqual([0, 1, 2]);
    expect(clampDailyLastPx(999, 105, 90, 110)).toEqual({ labelPx: 999, plotPx: 110 });
    expect(clampDailyLastPx(Number.NaN, 105, 90, 110)).toEqual({ labelPx: 105, plotPx: 105 });
  });

  it("returns only real intradaySpark points (never fabricates 5-point OHLC V-line)", () => {
    expect(intradaySparkPointsOf({ intradaySpark: [10.1, 10.2, 10.15] })).toEqual([10.1, 10.2, 10.15]);
    expect(intradaySparkPointsOf({ intradaySpark: [] })).toEqual([]);
    expect(intradaySparkPointsOf({})).toEqual([]);
  });

  it("maps intraday timestamps to real trading-session x-axis fractions and clips multi-day points", () => {
    const cnSession = sessionOf({ market: "CN" });
    // CN: 2026-04-15 09:30, 10:30, 11:30, 13:00, 15:00 Asia/Shanghai (+08:00)
    const cnPts = [
      { t: "2026-04-14T14:55:00+08:00", c: 9.8 }, // prior day -> must be clipped out
      { t: "2026-04-15T09:30:00+08:00", c: 10.0 },
      { t: "2026-04-15T10:30:00+08:00", c: 10.1 },
      { t: "2026-04-15T11:30:00+08:00", c: 10.2 },
      { t: "2026-04-15T13:00:00+08:00", c: 10.2 },
      { t: "2026-04-15T15:00:00+08:00", c: 10.5 },
    ];
    const cnMapped = intradayXFractions(cnPts, "CN", cnSession);
    expect(cnMapped.points).toHaveLength(5);
    expect(cnMapped.fracs[0]).toBeCloseTo(0, 4);
    expect(cnMapped.fracs[1]).toBeCloseTo(0.25, 4); // 10:30 = 60/240
    expect(cnMapped.fracs[2]).toBeCloseTo(0.5, 4);  // 11:30 = 120/240
    expect(cnMapped.fracs[3]).toBeCloseTo(0.5, 4);  // 13:00 = 120/240
    expect(cnMapped.fracs[4]).toBeCloseTo(1.0, 4);  // 15:00 = 240/240

    const hkSession = sessionOf({ market: "HK" });
    const hkPts = [
      { t: "2026-04-15T09:30:00+08:00", c: 380 },
      { t: "2026-04-15T12:00:00+08:00", c: 382 },
      { t: "2026-04-15T16:00:00+08:00", c: 385 },
    ];
    const hkMapped = intradayXFractions(hkPts, "HK", hkSession);
    expect(hkMapped.fracs[0]).toBeCloseTo(0, 4);
    expect(hkMapped.fracs[1]).toBeCloseTo(150 / 330, 4);
    expect(hkMapped.fracs[2]).toBeCloseTo(1.0, 4);

    // Rolling 24h FX/Crypto
    const fxSession = sessionOf({ market: "FX" });
    const fxPts = [
      { t: "2026-04-14T12:00:00Z", c: 1.08 },
      { t: "2026-04-15T00:00:00Z", c: 1.085 },
      { t: "2026-04-15T12:00:00Z", c: 1.09 },
    ];
    const fxMapped = intradayXFractions(fxPts, "FX", fxSession);
    expect(fxMapped.points).toHaveLength(3);
    expect(fxMapped.fracs[0]).toBeCloseTo(0, 4);
    expect(fxMapped.fracs[1]).toBeCloseTo(0.5, 4);
    expect(fxMapped.fracs[2]).toBeCloseTo(1.0, 4);
  });

  it("strips leading '^' on Global index codes (no 'DAX ^') and keeps full 5-digit HK codes", () => {
    expect(formatDisplayCode("YAHOO:^GDAXI", "EU")).toBe("GDAXI");
    expect(formatDisplayCode("^GSPC", "US")).toBe("GSPC");
    expect(formatDisplayCode("00700.HK", "HK")).toBe("00700.HK");
    expect(formatDisplayCode("700.HK", "HK")).toBe("00700.HK");

    const dax = resolveInstLabels({ name: "DAX", code: "^GDAXI", market: "EU", sym: false, crypto: false });
    expect(dax.primary).toBe("DAX");
    expect(dax.secondary).toBe("GDAXI");
  });

  it("pauses polling when panel or document is hidden and triggers catch-up on resume", () => {
    vi.useFakeTimers();
    try {
      let docVisible = true;
      let docListener: (() => void) | null = null;
      let panelVis = true;
      let panelListener: ((v: boolean) => void) | null = null;
      const ticks = vi.fn();

      const stop = startVisibilityPoll(ticks, 1000, {
        isDocumentVisible: () => docVisible,
        watchDocument: cb => { docListener = cb; return () => { docListener = null; }; },
        panelVisible: {
          get: () => panelVis,
          watch: cb => { panelListener = cb; return () => { panelListener = null; }; },
        },
        setInterval: (cb, ms) => setInterval(cb, ms),
        clearInterval: id => clearInterval(id),
      });

      vi.advanceTimersByTime(2500);
      expect(ticks).toHaveBeenCalledTimes(2);

      // Hide panel -> polling pauses completely
      panelVis = false;
      panelListener?.(false);
      vi.advanceTimersByTime(5000);
      expect(ticks).toHaveBeenCalledTimes(2);

      // Restore panel after >= intervalMs hidden -> immediate catch-up tick + interval resumes
      panelVis = true;
      panelListener?.(true);
      expect(ticks).toHaveBeenCalledTimes(3);
      vi.advanceTimersByTime(1000);
      expect(ticks).toHaveBeenCalledTimes(4);

      // Brief hide (< intervalMs) and restore -> no immediate redundant tick
      panelVis = false;
      panelListener?.(false);
      vi.advanceTimersByTime(200);
      panelVis = true;
      panelListener?.(true);
      expect(ticks).toHaveBeenCalledTimes(4);

      // Hide document -> polling pauses
      docVisible = false;
      docListener?.();
      vi.advanceTimersByTime(3000);
      expect(ticks).toHaveBeenCalledTimes(4);

      stop();
    } finally {
      vi.useRealTimers();
    }
  });

  it("forwards priceBasis suffix to Chart when opening perpetual/futures instruments", () => {
    const openTarget = vi.fn(async () => ({ sessionId: "s", panelId: "p", mountId: "m" }));
    const ctx = { platform: { panels: { openTarget } } } as unknown as ModuleContext;
    const perp: BoardInstrument = {
      instrumentId: "inst-btc-perp",
      symbol: "binance:BTC/USDT:USDT",
      code: "BTC/USDT:USDT",
      name: "BTCUSDT",
      market: "CR",
      kind: "perp",
      dp: 2,
      last: 95000,
      pct: 1.2,
    };

    openInstrumentInChart(ctx, perp, "mark");
    expect(openTarget).toHaveBeenLastCalledWith({
      module: "chart",
      panelType: "main",
      objectId: "instrument:inst-btc-perp;basis=mark",
    });

    openInstrumentInChart(ctx, perp, "index");
    expect(openTarget).toHaveBeenLastCalledWith({
      module: "chart",
      panelType: "main",
      objectId: "instrument:inst-btc-perp;basis=index",
    });

    openInstrumentInChart(ctx, perp, "last");
    expect(openTarget).toHaveBeenLastCalledWith({
      module: "chart",
      panelType: "main",
      objectId: "instrument:inst-btc-perp;basis=last",
    });

    const equity: BoardInstrument = {
      instrumentId: "inst-aapl",
      symbol: "AAPL",
      code: "AAPL",
      name: "Apple",
      market: "US",
      kind: "equity",
      dp: 2,
      last: 220,
      pct: 0.5,
    };
    openInstrumentInChart(ctx, equity, undefined);
    expect(openTarget).toHaveBeenLastCalledWith({
      module: "chart",
      panelType: "main",
      objectId: "instrument:inst-aapl",
    });
    openInstrumentInChart(ctx, equity, "last");
    expect(openTarget).toHaveBeenLastCalledWith({
      module: "chart",
      panelType: "main",
      objectId: "instrument:inst-aapl",
    });
  });

  it("sorts both string and numeric columns cleanly in QuoteTable.ordered", () => {
    const cols: Column<{ name: string; pct: number | null }>[] = [
      { key: "name", label: "Name", w: 120, cell: r => r.name, sort: r => r.name },
      { key: "pct", label: "Chg %", w: 80, cell: r => r.pct, sort: r => r.pct },
    ];
    const rows = [
      { name: "Beta", pct: null },
      { name: "Alpha", pct: 2.5 },
      { name: "Gamma", pct: -1.0 },
    ];
    expect(ordered(rows, cols, { key: "name", dir: 1 }).map(r => r.name)).toEqual(["Alpha", "Beta", "Gamma"]);
    expect(ordered(rows, cols, { key: "pct", dir: -1 }).map(r => r.name)).toEqual(["Alpha", "Gamma", "Beta"]);
  });

  it("maps Taiwan venue codes to localized label and market key", () => {
    expect(marketLabel("TW")).toBe("Taiwan");
    expect(marketOfVenue("TW")).toBe("tw");
  });

  it("preserves .TW and .TWO suffixes in formatDisplayCode and formats TwPage snapshot labels & institutional flow", () => {
    expect(formatDisplayCode("2330.TW", "TW")).toBe("2330.TW");
    expect(formatDisplayCode("6488.TWO", "TW")).toBe("6488.TWO");
    expect(formatDisplayCode("2330.tw")).toBe("2330.TW");
    expect(formatDisplayCode("6488.two")).toBe("6488.TWO");
    expect(formatDisplayCode("^TWII", "TW")).toBe("TWII");
    expect(formatDisplayCode("^TPEX", "TW")).toBe("TPEX");

    expect(formatTwSnapshotLabel("live_full", "2026-12-24", ["TWSE", "TPEx"])).toBe("Live · TWSE+TPEx");
    expect(formatTwSnapshotLabel("live_core", "2026-12-24", [])).toBe("TWSE+TPEx · Core 120 · live");
    expect(formatTwSnapshotLabel("eod_partial", "2026-12-24", ["TWSE"])).toBe("TWSE settled · TPEx settling");
    expect(formatTwSnapshotLabel("eod_partial", "2026-12-24", ["TPEx"])).toBe("TPEx settled · TWSE settling");
    expect(formatTwSnapshotLabel("eod_full", "2026-12-24", ["TWSE", "TPEx"])).toBe("TWSE+TPEx · 2026-12-24");

    expect(formatSignedCompact(12_300_000_000)).toBe("+12.3B");
    expect(formatSignedCompact(-4_500_000_000)).toBe("−4.50B");
    expect(formatSignedCompact(0)).toBe("0");
    expect(formatSignedCompact(null)).toBe("—");

    // Post-close settlement polling stays active at 30s until both full EOD and combined institutional flow settle for tradeDate
    expect(resolveTwPollConfig(null)).toEqual({ enabled: true, intervalMs: 15000 });
    expect(resolveTwPollConfig({ marketOpen: true, snapshotMode: "live_core", tradeDate: "2026-12-24", institutionalFlow: null })).toEqual({ enabled: true, intervalMs: 15000 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: "live_core", tradeDate: "2026-12-24", institutionalFlow: { asOfDate: "2026-12-24", scope: "combined", foreign: 1, trust: 0, dealer: 0, total: 1 } })).toEqual({ enabled: true, intervalMs: 30000 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: "eod_partial", tradeDate: "2026-12-24", institutionalFlow: { asOfDate: "2026-12-24", scope: "combined", foreign: 1, trust: 0, dealer: 0, total: 1 } })).toEqual({ enabled: true, intervalMs: 30000 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: "eod_full", tradeDate: "2026-12-24", institutionalFlow: null })).toEqual({ enabled: true, intervalMs: 30000 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: "eod_full", tradeDate: "2026-12-24", institutionalFlow: { asOfDate: "2026-12-24", scope: "twse_only", foreign: 1, trust: 0, dealer: 0, total: 1 } })).toEqual({ enabled: true, intervalMs: 30000 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: "eod_full", tradeDate: "2026-12-24", institutionalFlow: { asOfDate: "2026-12-23", scope: "combined", foreign: 1, trust: 0, dealer: 0, total: 1 } })).toEqual({ enabled: true, intervalMs: 30000 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: "eod_full", tradeDate: "2026-12-24", institutionalFlow: { asOfDate: "2026-12-24", scope: "combined", foreign: 1, trust: 0, dealer: 0, total: 1 } })).toEqual({ enabled: false, intervalMs: 30000 });
    // Cold empty snapshot while background refresh finishes polls fast at 2.5s; stops if snapshot errored
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: null, tradeDate: null, institutionalFlow: { asOfDate: "2026-12-24", scope: "combined", foreign: 1, trust: 0, dealer: 0, total: 1 }, breadth: { total: 0, up: 0, flat: 0, down: 0, buckets: [], edges: [] }, mapGroups: [], errors: {} })).toEqual({ enabled: true, intervalMs: 2500 });
    expect(resolveTwPollConfig({ marketOpen: false, snapshotMode: null, tradeDate: null, institutionalFlow: { asOfDate: "2026-12-24", scope: "combined", foreign: 1, trust: 0, dealer: 0, total: 1 }, breadth: { total: 0, up: 0, flat: 0, down: 0, buckets: [], edges: [] }, mapGroups: [], errors: { tw_snapshot: "timeout" } })).toEqual({ enabled: false, intervalMs: 30000 });
  });

  it("formats global and asset-level derived_value library labels", () => {
    expect(marketLabel("global")).toBe("Global");
    expect(marketLabel("asset:crypto")).toBe("Crypto assets");
    expect(datasetKindLabel("derived_value", "1d", "last", { provider: "onchain_ext", key: "mvrv_z", metricLabel: "MVRV Z-Score" })).toBe("MVRV Z-Score · 1d");
    expect(datasetKindLabel("derived_value", null, "last", { provider: "onchain_ext", key: "macro_liq" })).toBe("onchain_ext:macro_liq");
  });
});
