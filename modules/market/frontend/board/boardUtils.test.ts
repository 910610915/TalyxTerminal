import type { ModuleContext } from "@talyx/sdk";
import { describe, expect, it, vi } from "vitest";
import { panelCall } from "../panel/data";
import { datasetKindLabel, marketLabel, marketOfVenue } from "./dataPanelShared";
import { formatDisplayCode, resolveInstLabels } from "./cells";
import {
  clampDailyLastPx,
  computeIntradayAvgRel,
  dailyAxisIndices,
  sparkPointsOf,
  spreadBucketFill,
} from "./charts";
import { openInstrumentInChart } from "./Detail";
import { compact } from "./format";
import { startVisibilityPoll } from "./polling";
import { ordered, type Column } from "./QuoteTable";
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

  it("builds fallback sparkline points for metals (Gold/Silver) when dense spark array is empty", () => {
    expect(sparkPointsOf({ spark: [], prev: 2640, open: 2645, low: 2630, high: 2660, last: 2655 })).toEqual([
      2640, 2645, 2630, 2660, 2655,
    ]);
    expect(sparkPointsOf({ spark: [], prev: 31.2, last: 31.8 })).toEqual([31.2, 31.8]);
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

  it("formats global and asset-level derived_value library labels", () => {
    expect(marketLabel("global")).toBe("Global");
    expect(marketLabel("asset:crypto")).toBe("Crypto assets");
    expect(datasetKindLabel("derived_value", "1d", "last", { provider: "onchain_ext", key: "mvrv_z", metricLabel: "MVRV Z-Score" })).toBe("MVRV Z-Score · 1d");
    expect(datasetKindLabel("derived_value", null, "last", { provider: "onchain_ext", key: "macro_liq" })).toBe("onchain_ext:macro_liq");
  });
});
