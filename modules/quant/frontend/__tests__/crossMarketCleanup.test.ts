/* Regression tests for Quant Q1-Q8 frontend helpers (Signal, Allocation, Strategy, Fundamentals). */
import { describe, expect, it } from "vitest";
import { EXTRA_TOGGLES, clearStaleUniverseFields } from "../data/dataHelpers";
import { filterFieldSpecsForUniverse } from "../signal/SignalFormulaBar";
import { costBreakdownSubtitle, flattenSignalSettings } from "../signal/SignalResults";
import { signalUniverseFlags } from "../signal/SignalSetup";
import { signalResultTabs, type FieldSpec } from "../signal/api";
import { flattenAllocationSettings } from "../allocation/Results";
import { computeAllocationPoolEligibility, poolHasBorrowEligible, poolHasPerpetual } from "../allocation/settings/allocationHelpers";
import { isFieldVisible } from "../allocation/settingsRules";
import { buildSweepAxisOptions } from "../allocation/SweepGrid";
import { differsFrom } from "../allocation/differs";
import { filingDateTooltip, isEquityUniverse, rawMetricPlaceholder } from "../shared/FundamentalsControls";

describe("Quant Q1 & Q5 & Q7: Signal results, borrow gating, and tabs", () => {
  it("Q1: costBreakdownSubtitle mentions funding income only when funding applies", () => {
    expect(costBreakdownSubtitle(true).toLowerCase()).toContain("funding");
    expect(costBreakdownSubtitle(false).toLowerCase()).not.toContain("funding");
  });

  it("Q4 & Q5: signalUniverseFlags resolves markets and hides borrow on long-only or pure perp", () => {
    const usList = signalUniverseFlags({ list: "rl-us", timeframe: "1d" } as never, ["US"]);
    expect(usList.resolved).toBe(true);
    expect(usList.hasPerp).toBe(false);
    expect(usList.hasCn).toBe(false);
    expect(usList.hasEquity).toBe(true);
    expect(usList.isPurePerp).toBe(false);

    const perpOnly = signalUniverseFlags({ symbols: ["binance:BTC/USDT:USDT"], timeframe: "1h" } as never);
    expect(perpOnly.hasPerp).toBe(true);
    expect(perpOnly.isPurePerp).toBe(true);
    expect(perpOnly.hasEquity).toBe(false);
    expect(perpOnly.isPureCryptoOrFx).toBe(true);

    // Index universes represent equity constituents (never misclassified as non-equity by assetClass="index" or "^")
    const sp500 = signalUniverseFlags({ index: { instrument: { symbol: "^GSPC", assetClass: "index", marketType: "spot" } } } as never);
    expect(sp500.resolved).toBe(true);
    expect(sp500.hasEquity).toBe(true);
    expect(sp500.isPureCryptoOrFx).toBe(false);
    expect(sp500.hasCn).toBe(false);

    const csi300 = signalUniverseFlags({ index: { instrument: { symbol: "000300.SH", assetClass: "index", venueId: "XSHG" } } } as never);
    expect(csi300.resolved).toBe(true);
    expect(csi300.hasEquity).toBe(true);
    expect(csi300.hasCn).toBe(true);

    // Single source of truth: isEquityUniverse & signalUniverseFlags agree on all crypto venues
    expect(isEquityUniverse({ symbols: ["BITFINEX:BTCUSD"] })).toBe(false);
    expect(signalUniverseFlags({ symbols: ["BITFINEX:BTCUSD"] }).hasEquity).toBe(false);
    expect(isEquityUniverse({ symbols: ["HYPERLIQUID:ETH/USDT:USDT"] })).toBe(false);
    expect(isEquityUniverse({ universe: "code", candidates: { listId: "rl-1" } } as never)).toBe(true);

    const perpRows = flattenSignalSettings(
      { data: { symbols: ["binance:BTC/USDT:USDT"], adjustment: "split_dividend" }, run: { borrowPct: 0.5, includeFunding: true } },
    );
    const perpKeys = perpRows.map(([k]) => k);
    expect(perpKeys).not.toContain("Short borrow");
    expect(perpKeys).not.toContain("Prices");

    const longOnlyRows = flattenSignalSettings(
      { data: { symbols: ["US:AAPL"] }, run: { portfolioMode: "long_only", borrowPct: 0.5 } },
    );
    expect(longOnlyRows.map(([k]) => k)).not.toContain("Short borrow");
  });

  it("Q2: filterFieldSpecsForUniverse removes inapplicable groups for US vs Crypto Perp vs FX", () => {
    const sample: FieldSpec[] = [
      { name: "$close", group: "market", label: "Close", help: "" },
      { name: "$industry", group: "market", label: "Industry", help: "" },
      { name: "$funding_rate", group: "perpetual", label: "Funding", help: "" },
      { name: "$is_st", group: "cn_equity", label: "ST", help: "" },
      { name: "$pe_ttm", group: "fundamentals", label: "PE", help: "" },
    ];
    const us = filterFieldSpecsForUniverse(sample, signalUniverseFlags(undefined, ["US"]));
    expect(us.map(s => s.name)).toEqual(["$close", "$industry", "$pe_ttm"]);

    const perp = filterFieldSpecsForUniverse(sample, signalUniverseFlags(undefined, ["CRYPTO_PERP"]));
    expect(perp.map(s => s.name)).toEqual(["$close", "$funding_rate"]);

    const fx = filterFieldSpecsForUniverse(sample, signalUniverseFlags(undefined, ["FX"]));
    expect(fx.map(s => s.name)).toEqual(["$close"]);
  });

  it("Q7: signalResultTabs omits Industry & size on non-equity runs", () => {
    const nonEqTabs = signalResultTabs({}, { hasEquity: false });
    expect(nonEqTabs.some(tab => tab.value === "industrySize")).toBe(false);

    const eqTabs = signalResultTabs({}, { hasEquity: true });
    expect(eqTabs.some(tab => tab.value === "industrySize")).toBe(true);
  });
});

describe("Quant Q3 & Q5: Allocation borrow eligibility & settings snapshot", () => {
  it("gates borrow_pct on pure perp pools and omits inapplicable snapshot fields", () => {
    const perpPool = [
      { ticker: "binance:BTC/USDT:USDT", group: "Crypto", marketType: "swap", assetClass: "crypto" },
    ];
    const eqPool = [
      { ticker: "US:SPY", group: "Stocks", assetClass: "equity" },
    ];
    expect(poolHasPerpetual(perpPool)).toBe(true);
    expect(poolHasBorrowEligible(perpPool)).toBe(false);
    expect(poolHasPerpetual(eqPool)).toBe(false);
    expect(poolHasBorrowEligible(eqPool)).toBe(true);

    expect(isFieldVisible("borrow_pct", { objective: "min_risk", short_cap: 30 }, undefined, { hasBorrowEligible: false })).toBe(false);
    expect(isFieldVisible("borrow_pct", { objective: "min_risk", short_cap: 30 }, undefined, { hasBorrowEligible: true })).toBe(true);
    expect(isFieldVisible("borrow_pct", { objective: "min_risk", short_cap: 0 }, undefined, { hasBorrowEligible: true })).toBe(false);

    const eqSnap = flattenAllocationSettings({
      pool: eqPool,
      short_cap: 0,
      borrow_pct: 0.3,
      include_funding: true,
    });
    expect(eqSnap.map(([k]) => k)).not.toContain("Include perpetual funding");
    expect(eqSnap.map(([k]) => k)).not.toContain("Short borrow rate (%/yr)");

    const perpSnap = flattenAllocationSettings({
      pool: perpPool,
      short_cap: 30,
      borrow_pct: 0.3,
      include_funding: true,
    });
    expect(perpSnap.map(([k]) => k)).toContain("Include perpetual funding");
    expect(perpSnap.map(([k]) => k)).not.toContain("Short borrow rate (%/yr)");

    // Mixed Research List + Strategy snapshot keeps resolved perp/borrow eligibility
    const stratOnlyPool = [{ ticker: "Strat A", versionId: "v1", group: "Strategies" }];
    const mixedPerpList = computeAllocationPoolEligibility(stratOnlyPool, {
      hasDynamicUniverse: true,
      universeResolved: true,
      resolvedHasPerp: true,
      resolvedHasBorrowEligible: false,
    });
    expect(mixedPerpList.showFundingToggle).toBe(true);
    expect(mixedPerpList.hasBorrowEligible).toBe(false);
    expect(buildSweepAxisOptions(["Strategies"], { objective: "min_risk", short_cap: 30 }, mixedPerpList.poolEligibility)).not.toContain("borrow_pct");

    const mixedUsList = computeAllocationPoolEligibility(stratOnlyPool, {
      hasDynamicUniverse: true,
      universeResolved: true,
      resolvedHasPerp: false,
      resolvedHasBorrowEligible: true,
    });
    expect(mixedUsList.showFundingToggle).toBe(false);
    expect(mixedUsList.hasBorrowEligible).toBe(true);
    expect(buildSweepAxisOptions(["Strategies"], { objective: "min_risk", short_cap: 30 }, mixedUsList.poolEligibility)).toContain("borrow_pct");

    // Strategy-only explicit pool has neither funding nor borrow eligibility
    const pureStrat = computeAllocationPoolEligibility(stratOnlyPool, { hasDynamicUniverse: false });
    expect(pureStrat.showFundingToggle).toBe(false);
    expect(pureStrat.hasBorrowEligible).toBe(false);
    expect(
      differsFrom(
        { objective: "min_risk", short_cap: 30, borrow_pct: 1.0, include_funding: false },
        { objective: "min_risk", short_cap: 30, borrow_pct: 0.3, include_funding: true },
        undefined,
        pureStrat.poolEligibility,
      ).size,
    ).toBeGreaterThan(0); // matrix omitted -> raw diff
    expect(
      differsFrom(
        { objective: "min_risk", short_cap: 30, borrow_pct: 1.0, include_funding: false },
        { objective: "min_risk", short_cap: 30, borrow_pct: 0.3, include_funding: true },
        { min_risk: { tier: "primary", measure: true, covariance: true, returns: false, minReturn: true, riskAversion: false, assetBounds: true, groupBounds: true, budget: false, short: true, net: true, maxTurnover: true, tracking: false, riskCaps: [], costAware: true, regularization: true, confidence: false, tree: false, maxTurnoverRequiresNonZeroNet: false } },
        pureStrat.poolEligibility,
      ).size,
    ).toBe(0);
  });
});

describe("Quant Q8: FundamentalsControls market-aware tooltip and placeholder", () => {
  it("adapts statutory deadline tooltip and raw metric placeholder by market", () => {
    expect(filingDateTooltip(["CN"])).toContain("Apr 30");
    expect(filingDateTooltip(["US"])).not.toContain("Apr 30");
    expect(rawMetricPlaceholder(["US"])).toContain("raw:sec");
    expect(rawMetricPlaceholder(["CN"])).toContain("raw:cn");
    expect(rawMetricPlaceholder(["US", "CN"])).not.toContain("raw:sec");
  });
});

describe("M4A Quant Liquidations: perpetual-only toggle, stale cleanup & 5 formula fields gating", () => {
  it("registers liquidations in EXTRA_TOGGLES gated on derivatives.liquidations and strips it on non-perp universes", () => {
    const liqToggle = EXTRA_TOGGLES.find(item => item.id === "liquidations");
    expect(liqToggle).toBeDefined();
    expect(liqToggle?.flag).toBe("liquidations");

    // Switching from crypto perp with liquidations extra to US equity strips liquidations
    const cleaned = clearStaleUniverseFields(
      { symbols: [{ instrument: { instrumentId: "perp1", marketType: "swap", assetClass: "crypto" } as never }], extras: ["liquidations", "open_interest"] },
      { symbols: [{ instrument: { instrumentId: "us1", marketType: "spot", assetClass: "equity" } as never }] },
    );
    expect(cleaned.extras).toBeNull();

    // Keeping a crypto perp universe preserves liquidations when derivatives.liquidations is enabled
    const kept = clearStaleUniverseFields(
      { symbols: [{ instrument: { instrumentId: "perp1", marketType: "swap", assetClass: "crypto" } as never }], extras: ["liquidations"] },
      { symbols: [{ instrument: { instrumentId: "perp2", marketType: "swap", assetClass: "crypto" } as never }] },
      {
        markets: ["CRYPTO_PERP"],
        derivatives: { barOrderFlow: true, openInterest: true, longShortRatios: true, takerVolume: true, liquidations: true, derivedValue: true, fields: [] },
      } as never,
    );
    expect(kept.extras).toEqual(["liquidations"]);

    // Mixed perp + equity universe without nextCaps preserves liquidations via signalUniverseFlags(next).hasPerp
    const mixedKept = clearStaleUniverseFields(
      { symbols: [{ instrument: { instrumentId: "perp1", marketType: "swap", assetClass: "crypto" } as never }], extras: ["liquidations"] },
      {
        symbols: [
          { instrument: { instrumentId: "perp1", symbol: "BTC/USDT:USDT", marketType: "swap", assetClass: "crypto", venueId: "binance" } as never },
          { instrument: { instrumentId: "us1", symbol: "AAPL", marketType: "spot", assetClass: "equity", venueId: "US" } as never },
        ],
      },
    );
    expect(mixedKept.extras).toEqual(["liquidations"]);

    // String linear perpetual symbols without nextCaps also preserve liquidations
    const strPerpKept = clearStaleUniverseFields(
      { symbols: ["binance:BTC/USDT:USDT"] as never, extras: ["liquidations", "open_interest"] },
      { symbols: ["binance:ETH/USDT:USDT"] as never },
    );
    expect(strPerpKept.extras).toEqual(["liquidations", "open_interest"]);
  });

  it("exposes all 5 liquidation formula fields on CRYPTO_PERP only and hides them on US/FX", () => {
    const specs: FieldSpec[] = [
      { name: "$close", group: "market", label: "Close", help: "" },
      { name: "$liq_long", group: "perpetual", label: "Long liquidations (USD)", help: "" },
      { name: "$liq_short", group: "perpetual", label: "Short liquidations (USD)", help: "" },
      { name: "$liq_total", group: "perpetual", label: "Total liquidations (USD)", help: "" },
      { name: "$liq_net", group: "perpetual", label: "Net liquidations (USD)", help: "" },
      { name: "$liq_count", group: "perpetual", label: "Liquidation count", help: "" },
    ];
    const perp = filterFieldSpecsForUniverse(specs, signalUniverseFlags(undefined, ["CRYPTO_PERP"]));
    expect(perp.map(s => s.name)).toEqual(["$close", "$liq_long", "$liq_short", "$liq_total", "$liq_net", "$liq_count"]);

    const us = filterFieldSpecsForUniverse(specs, signalUniverseFlags(undefined, ["US"]));
    expect(us.map(s => s.name)).toEqual(["$close"]);

    const fx = filterFieldSpecsForUniverse(specs, signalUniverseFlags(undefined, ["FX"]));
    expect(fx.map(s => s.name)).toEqual(["$close"]);
  });
});
