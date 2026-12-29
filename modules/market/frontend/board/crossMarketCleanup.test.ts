/* Regression tests for Market M2 (Screener scope inference), M3 (Detail price basis), M4 (TW dividend yield), M5 (Watchlist equity gating). */
import { describe, expect, it } from "vitest";
import { kindOf, supportsMultiPriceBasis } from "./Detail";
import {
  allowedCondFieldsForMarkets,
  inferMarketKindsFromInstruments,
  isCryptoDerivativeSymbol,
  isFormulaCompatibleWithMarkets,
  marketKindOf,
  marketKindsOf,
  pruneScreenStateForMarkets,
} from "./screenerModel";
import { isWatchlistEquityRow } from "./Watchlists";
import type { BoardInstrument } from "./types";

describe("Market M2: Screener watchlist, custom, and All-crypto scope inference", () => {
  it("does not fall back to CN for unresolved watchlists or custom scopes", () => {
    expect(marketKindsOf("watchlist:wl-1", { kind: "watchlist", watchlistId: "wl-1" })).toEqual([]);
    expect(marketKindOf("watchlist:wl-1", { kind: "watchlist", watchlistId: "wl-1" })).toBeNull();
    const fallbackFields = allowedCondFieldsForMarkets([]);
    expect(fallbackFields.some(f => f.value === "financing_net_buy")).toBe(false);
    expect(fallbackFields.some(f => f.value === "funding_8h")).toBe(false);
    expect(fallbackFields.some(f => f.value === "last")).toBe(true);
  });

  it("infers homogeneous and mixed markets accurately from watchlist/custom instruments", () => {
    const usOnly = inferMarketKindsFromInstruments([
      { venueId: "US", symbol: "AAPL", assetClass: "equity" },
      { venueId: "US", symbol: "MSFT", assetClass: "equity" },
    ]);
    expect(usOnly).toEqual(["us"]);
    const usFields = allowedCondFieldsForMarkets(usOnly).map(f => f.value);
    expect(usFields).toContain("pe_ttm");
    expect(usFields).not.toContain("financing_net_buy");
    expect(usFields).not.toContain("funding_8h");

    const mixed = inferMarketKindsFromInstruments([
      { venueId: "US", symbol: "AAPL", assetClass: "equity" },
      { venueId: "binance", symbol: "BTC/USDT:USDT", assetClass: "crypto", marketType: "swap" },
    ]);
    expect(mixed.sort()).toEqual(["crypto_perp", "us"]);
    const mixedFields = allowedCondFieldsForMarkets(mixed).map(f => f.value);
    expect(mixedFields).toContain("pe_ttm");
    expect(mixedFields).toContain("funding_8h");
    expect(mixedFields).toContain("oi");
    expect(mixedFields).not.toContain("financing_net_buy");
    expect(isFormulaCompatibleWithMarkets("funding_8h > 0 and pe_ttm < 30", mixed)).toBe(true);
    expect(isFormulaCompatibleWithMarkets("financing_net_buy > 0", mixed)).toBe(false);
  });

  it("includes both spot and perpetual fields for All-crypto scope", () => {
    const kinds = marketKindsOf("crypto", { kind: "market", market: "crypto" });
    expect(kinds).toEqual(["crypto_spot", "crypto_perp"]);
    const fields = allowedCondFieldsForMarkets(kinds).map(f => f.value);
    expect(fields).toContain("funding_8h");
    expect(fields).toContain("oi");
    expect(fields).toContain("fdv");
    expect(fields).not.toContain("pe_ttm");
  });

  it("ignores Yahoo indices/futures even when assetClass is absent and recognizes Coin-M inverse perps", () => {
    expect(inferMarketKindsFromInstruments([
      { venueId: "US", symbol: "^GSPC" },
      { venueId: "US", symbol: "CL=F" },
      { venueId: "US", symbol: "EURUSD=X" },
    ])).toEqual([]);
    expect(inferMarketKindsFromInstruments([
      { venueId: "binance", symbol: "SOL/USD:SOL" },
      { venueId: "binance", symbol: "BTC/USDT:USDT-250627" },
    ])).toEqual(["crypto_perp"]);
    expect(inferMarketKindsFromInstruments([
      { venueId: "binance", symbol: "PERP/USDT", marketType: "spot" },
    ])).toEqual(["crypto_spot"]);
  });

  it("prunes incompatible conditions, formula, and sort when resolving an async watchlist scope", () => {
    const prunedCrypto = pruneScreenStateForMarkets({
      conditions: [
        { field: "financing_net_buy", op: ">", rhs: 50_000_000 },
        { field: "pct", op: ">", rhs: 2 },
      ],
      formula: "is_limit_up == True",
      sort: { key: "boards", dir: -1 },
      kinds: ["crypto_spot"],
    });
    expect(prunedCrypto.conditions).toEqual([{ field: "pct", op: ">", rhs: 2 }]);
    expect(prunedCrypto.formula).toBe("pct > 0");
    expect(prunedCrypto.sort).toEqual({ key: "pct", dir: -1 });

    // All-FX watchlist resolves to empty kinds -> strips CN/equity/crypto fields down to universal pct > 0
    const prunedFx = pruneScreenStateForMarkets({
      conditions: [{ field: "financing_net_buy", op: ">", rhs: 1 }],
      formula: "pe_ttm < 20",
      sort: { key: "pe_ttm", dir: 1 },
      kinds: [],
    });
    expect(prunedFx.conditions).toEqual([{ field: "pct", op: ">", rhs: 0 }]);
    expect(prunedFx.formula).toBe("pct > 0");
    expect(prunedFx.sort).toEqual({ key: "pct", dir: -1 });
  });
});

describe("Market M3: Detail multi-price-basis detection", () => {
  const base = (patch: Partial<BoardInstrument>): BoardInstrument => ({
    name: "Test",
    code: "TEST",
    market: "US",
    last: 100,
    pct: 0,
    dp: 2,
    ...patch,
  });

  it("rejects Yahoo commodity/index futures and spot tokens containing swap/perp", () => {
    expect(supportsMultiPriceBasis(base({ symbol: "CL=F", code: "CL=F", market: "FX", kind: "fx" }))).toBe(false);
    expect(supportsMultiPriceBasis(base({ symbol: "GC=F", code: "GC=F", market: "FX", kind: "fx" }))).toBe(false);
    expect(supportsMultiPriceBasis(base({ symbol: "2YY=F", code: "2YY=F", market: "US", kind: "index" }))).toBe(false);
    expect(supportsMultiPriceBasis(base({ symbol: "binance:SWAP/USDT", code: "SWAP/USDT", market: "CR", crypto: true, marketType: "spot" }))).toBe(false);
    expect(supportsMultiPriceBasis(base({ symbol: "binance:PERP/USDT", code: "PERP/USDT", name: "Perpetual Protocol", market: "CR", crypto: true }))).toBe(false);
    expect(kindOf(base({ symbol: "binance:PERP/USDT", code: "PERP/USDT", name: "Perpetual Protocol", market: "CR", crypto: true }))).toBe("spot");
  });

  it("accepts genuine crypto perpetual contracts and explicit backend supportsPriceBasis", () => {
    expect(supportsMultiPriceBasis(base({ symbol: "binance:BTC/USDT:USDT", code: "BTC/USDT:USDT", market: "CR", crypto: true, marketType: "swap" }))).toBe(true);
    expect(supportsMultiPriceBasis(base({ symbol: "binance:SOL/USD:SOL", code: "SOL/USD:SOL", market: "CR", crypto: true }))).toBe(true);
    expect(isCryptoDerivativeSymbol("binance:SOL/USD:SOL")).toBe(true);
    expect(isCryptoDerivativeSymbol("binance:SWAP/USDT")).toBe(false);
    expect(supportsMultiPriceBasis(base({ symbol: "okx:ETH-USDT-SWAP", code: "ETH-USDT-SWAP", market: "CR", crypto: true }))).toBe(true);
    expect(supportsMultiPriceBasis(base({ symbol: "custom:FUT", supportsPriceBasis: true }))).toBe(true);
    expect(supportsMultiPriceBasis(base({ symbol: "binance:BTC/USDT:USDT", supportsPriceBasis: false }))).toBe(false);
  });
});

describe("Market M4: Taiwan Screener deduplicated Dividend Yield", () => {
  it("exposes exactly one dividend yield field (dy) for TW and dividend_yield for CN/US/HK", () => {
    const twFields = allowedCondFieldsForMarkets(["tw"]).map(f => f.value);
    expect(twFields).toContain("dy");
    expect(twFields).not.toContain("dividend_yield");

    for (const mkt of ["cn", "us", "hk"] as const) {
      const fields = allowedCondFieldsForMarkets([mkt]).map(f => f.value);
      expect(fields).toContain("dividend_yield");
      expect(fields).not.toContain("dy");
    }
  });
});

describe("Market M5: Watchlists equity row classification", () => {
  it("identifies equities accurately and excludes crypto, FX, indices, and perpetuals", () => {
    expect(isWatchlistEquityRow({ market: "US", crypto: false, kind: "equity", assetClass: "equity" })).toBe(true);
    expect(isWatchlistEquityRow({ market: "CN", crypto: false, kind: "equity", assetClass: "equity" })).toBe(true);
    expect(isWatchlistEquityRow({ market: "CR", crypto: true, kind: "spot", assetClass: "crypto" })).toBe(false);
    expect(isWatchlistEquityRow({ market: "CR", crypto: true, kind: "perp", assetClass: "crypto", marketType: "swap" })).toBe(false);
    expect(isWatchlistEquityRow({ market: "FX", crypto: false, kind: "fx", assetClass: "fx" })).toBe(false);
    expect(isWatchlistEquityRow({ market: "US", crypto: false, kind: "index", assetClass: "index" })).toBe(false);
    expect(isWatchlistEquityRow({ market: "US", crypto: false, assetClass: "commodity", marketType: "future" })).toBe(false);
  });
});
