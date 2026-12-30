/* Regression tests for Chart C1 (Derivatives category + capability gating) and C2 (Events assetClass gating). */
import { describe, expect, it } from "vitest";
import {
  isBuiltinIndicatorSupported,
  parseCoverageCapabilities,
  UNKNOWN_CAPABILITIES,
} from "../chart/capabilities";
import { bucketEventsToBars, isEquityEventsAssetClass, isMacroEventsEnabled, type ChartEventItem } from "../engine/eventMarksPrimitive";
import { displayIndicator } from "../indicatorText";
import { resolveIndicatorSection } from "../panel/IndicatorsDialog";
import type { CatalogEntry } from "../wire";

function coverageTable(rows: unknown[][]) {
  return {
    columns: [
      { name: "data", type: "string" },
      { name: "timeframe", type: "string" },
      { name: "priceBasis", type: "string" },
      { name: "source", type: "string" },
      { name: "local", type: "object" },
      { name: "available", type: "object" },
    ],
    rows,
  } as Parameters<typeof parseCoverageCapabilities>[0];
}

describe("Chart C1: capability-driven derivatives & order-book gating", () => {
  it("hides all derivatives & order-book indicators on US equities", () => {
    const caps = parseCoverageCapabilities(
      coverageTable([
        ["bars", "1d", "last", "yahoo", null, { earliest: "2020-01-01", live: "delayed" }],
      ]),
      "us:AAPL",
    );
    expect(caps.supportedCapabilities?.has("bars")).toBe(true);
    expect(caps.priceBases?.has("last")).toBe(true);
    expect(caps.priceBases?.has("mark")).toBe(false);

    expect(isBuiltinIndicatorSupported("rsi", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("funding_rate", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("open_interest", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("derivatives_basis", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("long_short_account_ratio", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("top_trader_ratio", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("taker_buy_sell_ratio", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("liquidity_heatmap", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("book_imbalance", caps)).toBe(false);
  });

  it("hides derivatives indicators on crypto spot while allowing order-book indicators when supported", () => {
    const caps = parseCoverageCapabilities(
      coverageTable([
        ["bars", "1m", "last", "binance", null, { earliest: "2020-01-01", live: "realtime" }],
        ["order_book", "1m", "last", "binance", null, { live: "realtime" }],
      ]),
      "binance:BTC/USDT",
    );
    expect(isBuiltinIndicatorSupported("liquidity_heatmap", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("book_imbalance", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("funding_rate", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("open_interest", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("derivatives_basis", caps)).toBe(false);
    expect(isBuiltinIndicatorSupported("long_short_account_ratio", caps)).toBe(false);
  });

  it("enables derivatives indicators strictly according to reported capabilities (works for third-party sources too)", () => {
    const caps = parseCoverageCapabilities(
      coverageTable([
        ["bars", "1m", "last", "custom_perp_venue", null, { priceBases: ["last", "mark", "index"], live: "realtime" }],
        ["funding_rate", "", "last", "custom_perp_venue", null, { earliest: "2023-01-01", live: "realtime" }],
        ["open_interest", "5m", "last", "custom_perp_venue", null, { earliest: "2023-01-01", live: "realtime" }],
        ["long_short_account_ratio", "5m", "last", "custom_perp_venue", null, { earliest: "2023-01-01", live: "none" }],
        ["top_trader_account_ratio", "5m", "last", "custom_perp_venue", null, { earliest: "2023-01-01", live: "none" }],
        ["top_trader_position_ratio", "5m", "last", "custom_perp_venue", null, { earliest: "2023-01-01", live: "none" }],
        ["taker_volume", "5m", "last", "custom_perp_venue", null, { earliest: "2023-01-01", live: "none" }],
      ]),
      "custom:BTC/USDT:USDT",
    );
    expect(isBuiltinIndicatorSupported("funding_rate", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("open_interest", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("derivatives_basis", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("long_short_account_ratio", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("top_trader_ratio", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("taker_buy_sell_ratio", caps)).toBe(true);
    expect(isBuiltinIndicatorSupported("book_imbalance", caps)).toBe(false);

    // Partial top-trader support must not unlock top_trader_ratio (requires both account & position ratio)
    const partial = parseCoverageCapabilities(
      coverageTable([
        ["top_trader_account_ratio", "5m", "last", "venue", null, { earliest: "2023-01-01", live: "none" }],
      ]),
    );
    expect(isBuiltinIndicatorSupported("top_trader_ratio", partial)).toBe(false);
    expect(isBuiltinIndicatorSupported("funding_rate", UNKNOWN_CAPABILITIES)).toBe(false);
  });

  it("localizes Derivatives category and new builtin metadata", () => {
    const entry: CatalogEntry = {
      source: "builtin",
      id: "book_imbalance",
      title: "Book imbalance",
      shortTitle: "Book Imb",
      description: "desc",
      category: "Order flow",
      overlay: false,
      visibleRange: false,
      alertConditions: [],
      inputs: [{ id: "levels", title: "Depth levels", type: "int", default: 10 }],
      digest: "d1",
      error: null,
      line: null,
    };
    const displayed = displayIndicator(entry);
    expect(displayed.title).toBeTruthy();
    expect(displayed.inputs[0].title).toBeTruthy();
    // Stale hidden category (e.g. Derivatives after switching to equity) resets to Built-in
    expect(resolveIndicatorSection("Derivatives", [], ["Oscillators", "Trend"])).toBe("Built-in");
    expect(resolveIndicatorSection("Derivatives", [], ["Derivatives", "Trend"])).toBe("Derivatives");
  });
});

describe("Chart C2: equity-only Events gating", () => {
  it("enables Dividends/Splits and Earnings only on equities, matching isMacroEventsEnabled", () => {
    expect(isEquityEventsAssetClass("equity")).toBe(true);
    expect(isEquityEventsAssetClass("crypto")).toBe(false);
    expect(isEquityEventsAssetClass("fx")).toBe(false);
    expect(isEquityEventsAssetClass("index")).toBe(false);
    expect(isEquityEventsAssetClass("commodity")).toBe(false);
    expect(isMacroEventsEnabled(undefined, "equity")).toBe(false);
    expect(isMacroEventsEnabled(undefined, "crypto")).toBe(true);
    expect(isMacroEventsEnabled(undefined, "fx")).toBe(true);

    // bucketEventsToBars also enforces equity-only corporate/earnings gating even if non-equity events are passed
    const t0 = Date.UTC(2026, 4, 1, 0, 0, 0);
    const t1 = t0 + 86_400_000;
    const barTimes = [t0, t1];
    const barCloses = [t1, t1 + 86_400_000];
    const events: ChartEventItem[] = [
      { id: "d1", kind: "action", mark: "D", time: new Date(t1 + 1000).toISOString(), instrumentId: "inst-1", importance: 1, title: "Div" } as unknown as ChartEventItem,
      { id: "e1", kind: "earnings", time: new Date(t1 + 1000).toISOString(), instrumentId: "inst-1", importance: 1, title: "EPS" } as unknown as ChartEventItem,
      { id: "m1", kind: "macro", time: new Date(t1 + 1000).toISOString(), importance: 3, title: "CPI", details: { country: "US" } } as unknown as ChartEventItem,
    ];
    const cryptoOut = bucketEventsToBars(events, barTimes, barCloses, undefined, {
      instrumentId: "inst-1", assetClass: "crypto", timeframe: "1d", nowMs: t1,
    });
    expect(cryptoOut.standing.map(b => b.mark)).toEqual(["M"]);
    const equityOut = bucketEventsToBars(events, barTimes, barCloses, undefined, {
      instrumentId: "inst-1", assetClass: "equity", timeframe: "1d", nowMs: t1,
    });
    expect(equityOut.standing.map(b => b.mark).sort()).toEqual(["D", "E"]);
  });
});
