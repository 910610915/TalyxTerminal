import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import {
  aggregateDefaultChartTarget,
  aggregateVenueChartTarget,
  collisionReasonLabel,
  formatDecimalFunding,
  formatFundingSpread,
  fundingDir,
  orderCryptoScopes,
  panoramaColumnVisibility,
  panoramaVisibleColumnCount,
  sortAggregateRows,
} from "./cryptoAggregateModel";
import { boardStart } from "./Board";
import { datasetKindLabel, groupsOfCapabilities, type LiveSourceRow, type RecordingRow } from "./dataPanelShared";
import { groupSourcesByCategory, sourceCategoryOf, sourceDetailNote } from "./dataSourcesModel";
import { buildPerpExtraStats } from "./Detail";
import {
  EXCHANGE_LIQUIDATION_PRESETS,
  findExchangeRecording,
  isExchangePresetEnabled,
  recordingStatusInfo,
} from "./LiveRecordingTab";
import { parseMarketTarget, routeToBoardPlace } from "../panel/targets";
import {
  allowedCondFieldsForMarkets,
  COND_FIELDS_BY_KEY,
  pruneScreenStateForMarkets,
  toBoardInst,
} from "./screenerModel";
import { formatMetricCell } from "./ScreenerResults";
import type { BoardInstrument, CryptoAggregateRow } from "./types";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const boardFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/market/frontend/board`;

describe("M4A pure logic: Crypto aggregate, Detail honest stats, Live recording, Data sources, Screener", () => {
  it("orders perp:all at the top of Perpetual scopes, sorts aggregate rows, and hides secondary columns on narrow panes", () => {
    const ordered = orderCryptoScopes([
      { id: "perp:binance", label: "Binance · Perpetual", venue: "binance", marketType: "swap" },
      { id: "spot:okx", label: "OKX · Spot", venue: "okx", marketType: "spot" },
      { id: "perp:all", label: "All Exchanges · Perpetual", venue: "all", marketType: "swap" },
      { id: "spot:binance", label: "Binance · Spot", venue: "binance", marketType: "spot" },
    ]);
    expect(ordered.map(s => s.id)).toEqual(["spot:okx", "spot:binance", "perp:all", "perp:binance"]);

    const rows: CryptoAggregateRow[] = [
      {
        coin: "ETH",
        refPrice: 3100,
        change24hPct: -1.2,
        oiUsd: 2_000_000_000,
        oiToTurnover: 0.4,
        funding8h: -0.0001,
        fundingAnnual: -0.1095,
        fundingSpread8h: 0.0002,
        liqTotal24hUsd: null,
        defaultInstrumentId: "vi1_eth_bn",
        venues: [{ venueId: "binance", instrumentId: "vi1_eth_bn", oiUsd: 2_000_000_000 }],
      },
      {
        coin: "BTC",
        refPrice: 90000,
        change24hPct: 2.5,
        oiUsd: 6_000_000_000,
        oiToTurnover: 0.9,
        funding8h: 0.00015,
        fundingAnnual: 0.16425,
        fundingSpread8h: 0.0005,
        liqTotal24hUsd: 36_000_000,
        liqLong24hUsd: 22_000_000,
        liqShort24hUsd: 14_000_000,
        defaultInstrumentId: "vi1_btc_bn",
        venues: [
          { venueId: "binance", instrumentId: "vi1_btc_bn", oiUsd: 4_000_000_000, oiShare: 0.6667 },
          { venueId: "okx", instrumentId: "vi1_btc_okx", oiUsd: 2_000_000_000, oiShare: 0.3333 },
        ],
      },
    ];

    expect(sortAggregateRows(rows, "oiUsd", -1).map(r => r.coin)).toEqual(["BTC", "ETH"]);
    expect(sortAggregateRows(rows, "coin", 1).map(r => r.coin)).toEqual(["BTC", "ETH"]);
    expect(sortAggregateRows(rows, "liqTotal24hUsd", -1).map(r => r.coin)).toEqual(["BTC", "ETH"]);
    expect(formatDecimalFunding(0.0001, "8h")).toBe("+0.0100%");
    expect(formatDecimalFunding(0.1095, "ann")).toBe("+10.95%");
    expect(formatDecimalFunding(-0.0000001, "8h")).toBe("0.0000%");
    expect(fundingDir(-0.0000001, "8h")).toBe("");
    expect(fundingDir(-0.0001, "8h")).toBe("mkb-down");
    expect(formatFundingSpread(0.0003)).toBe("0.0300%");
    expect(formatFundingSpread(0.0003, "8h")).toBe("0.0300%");
    expect(formatFundingSpread(0.0003, "ann")).toBe("32.85%");
    expect(formatFundingSpread(0.00004, "ann")).toBe("4.38%");

    // Progressive column visibility + blank column suppression
    expect(panoramaColumnVisibility(960)).toEqual({
      fundingSpread: true,
      oiToTurnover: true,
      oiChange24h: true,
      liq24h: true,
    });
    expect(panoramaVisibleColumnCount(panoramaColumnVisibility(960))).toBe(8);
    expect(panoramaColumnVisibility(480)).toEqual({
      fundingSpread: false,
      oiToTurnover: false,
      oiChange24h: false,
      liq24h: false,
    });
    expect(panoramaVisibleColumnCount(panoramaColumnVisibility(480))).toBe(4);

    // When all rows have null oiChange24hPct and liqTotal24hUsd, hide both blank columns automatically
    const blankOptionalRows: CryptoAggregateRow[] = [
      { ...rows[0]!, oiChange24hPct: null, liqTotal24hUsd: null },
      { ...rows[1]!, oiChange24hPct: null, liqTotal24hUsd: null },
    ];
    const visBlank = panoramaColumnVisibility(960, blankOptionalRows);
    expect(visBlank).toEqual({
      fundingSpread: true,
      oiToTurnover: true,
      oiChange24h: false,
      liq24h: false,
    });
    expect(panoramaVisibleColumnCount(visBlank)).toBe(6);

    // As soon as any row populates real data, the column reappears
    const visPopulated = panoramaColumnVisibility(960, [
      { ...rows[0]!, oiChange24hPct: 1.5, liqTotal24hUsd: null },
      rows[1]!,
    ]);
    expect(visPopulated.oiChange24h).toBe(true);
    expect(visPopulated.liq24h).toBe(true);

    const defTarget = aggregateDefaultChartTarget(rows[1]!);
    expect(defTarget?.instrumentId).toBe("vi1_btc_bn");
    const okxTarget = aggregateVenueChartTarget(rows[1]!, rows[1]!.venues![1]!);
    expect(okxTarget?.instrumentId).toBe("vi1_btc_okx");
    expect(okxTarget?.venue).toBe("okx");

    // When instrumentId is null, use v.symbol (e.g. Hyperliquid USDC perp) instead of fabricating USDT:USDT
    const hlTarget = aggregateVenueChartTarget(rows[1]!, {
      venueId: "hyperliquid",
      venueName: "Hyperliquid",
      instrumentId: null,
      symbol: "BTC/USDC:USDC",
    });
    expect(hlTarget?.instrumentId).toBeNull();
    expect(hlTarget?.symbol).toBe("hyperliquid:BTC/USDC:USDC");
    expect(hlTarget?.name).toBe("BTC/USDC:USDC");

    // When both instrumentId and symbol are missing, return null instead of fabricating a broken contract
    const emptyTarget = aggregateVenueChartTarget(rows[1]!, {
      venueId: "hyperliquid",
      instrumentId: null,
      symbol: null,
    });
    expect(emptyTarget).toBeNull();

    // Backend collision enum codes map to localized labels (never leaking raw internal enums)
    expect(collisionReasonLabel("ticker_collision")).toBe("Price mismatch across exchanges");
    expect(collisionReasonLabel("ticker_collision_no_reference")).toBe("Price mismatch with no reference price");

    // Board persisted state restores "perp:all" scope and "oi" treemap sizing
    expect(boardStart({ scope: "perp:all", mapSize: "oi" })).toMatchObject({
      scope: "perp:all",
      mapSize: "oi",
    });
  });

  it("Detail buildPerpExtraStats shows honest 24h vs partial liquidations, omits unsupported ratios, and includes global OI share", () => {
    const fullItem: BoardInstrument = {
      name: "BTC/USDT:USDT",
      code: "binance:BTC/USDT:USDT",
      market: "CR",
      venue: "binance",
      kind: "perp",
      crypto: true,
      dp: 2,
      last: 90000,
      pct: 2.1,
      basisPct: 0.045,
      ratios: {
        longShortAccountRatio: 1.72,
        topTraderPositionRatio: 1.44,
        // Bybit-style omission: takerVolumeRatio & topTraderAccountRatio absent -> MUST be omitted!
      },
      liq24hUsd: 18_500_000,
      liqLong24hUsd: 11_000_000,
      liqShort24hUsd: 7_500_000,
      globalOiShare: {
        coin: "BTC",
        venueOiUsd: 4_000_000_000,
        globalOiUsd: 10_000_000_000,
        share: 0.4,
        sharePct: 40.0,
        venueCount: 5,
      },
    };
    const statsFull = buildPerpExtraStats(fullItem);
    expect(statsFull.map(s => s.key)).toEqual(["basis", "ls_acct", "tt_pos", "liq24h", "global_oi_share"]);
    expect(statsFull.find(s => s.key === "liq24h")?.label).toBe("24h liquidations");
    expect(statsFull.find(s => s.key === "global_oi_share")?.value).toBe("40.0%");

    // Partial recorded liquidations MUST NEVER label as "24h liquidations"
    const partialItem: BoardInstrument = {
      name: "SOL/USDT:USDT",
      code: "bybit:SOL/USDT:USDT",
      market: "CR",
      venue: "bybit",
      kind: "perp",
      crypto: true,
      dp: 2,
      last: 180,
      pct: -1.1,
      ratios: { longShortAccountRatio: 1.25 },
      liq24hUsd: null,
      liqPartialHours: 4.5,
      liqPartialUsd: 2_300_000,
      liqPartialLongUsd: 1_500_000,
      liqPartialShortUsd: 800_000,
    };
    const statsPartial = buildPerpExtraStats(partialItem);
    expect(statsPartial.map(s => s.key)).toEqual(["ls_acct", "liq_partial"]);
    expect(statsPartial.find(s => s.key === "liq_partial")?.label).toBe("Recorded 4.5h liq.");

    // Zero liquidation coverage -> omit completely (no '--' padding!)
    const noLiqItem: BoardInstrument = {
      name: "DOGE/USDT:USDT",
      code: "bybit:DOGE/USDT:USDT",
      market: "CR",
      venue: "bybit",
      kind: "perp",
      crypto: true,
      dp: 4,
      last: 0.25,
      pct: 0.4,
      ratios: {},
    };
    expect(buildPerpExtraStats(noLiqItem)).toEqual([]);
  });

  it("LiveRecordingTab classifies quiet connected liquidation streams as Listening (never false stall) and checks enabled source status", () => {
    expect(EXCHANGE_LIQUIDATION_PRESETS.map(p => `${p.venueId}:${p.marketType}`)).toEqual([
      "binance:swap_linear",
      "binance:swap_inverse",
      "okx:swap",
      "gate:swap_linear",
      "gate:swap_inverse",
    ]);

    const mockSources = [
      { source: { sourceId: "binance", name: "Binance" }, enabled: true, state: "working" },
      { source: { sourceId: "okx", name: "OKX" }, enabled: true, state: "untested" },
      { source: { sourceId: "gate", name: "Gate" }, enabled: false, state: "off" },
    ];
    expect(isExchangePresetEnabled(EXCHANGE_LIQUIDATION_PRESETS[0]!, mockSources)).toBe(true);
    expect(isExchangePresetEnabled(EXCHANGE_LIQUIDATION_PRESETS[2]!, mockSources)).toBe(true);
    expect(isExchangePresetEnabled(EXCHANGE_LIQUIDATION_PRESETS[3]!, mockSources)).toBe(false);
    expect(isExchangePresetEnabled(EXCHANGE_LIQUIDATION_PRESETS[4]!, mockSources)).toBe(false);

    // Recordings target routing opens Data > Get data > Live recording
    const recRoute = parseMarketTarget("recordings");
    expect(recRoute).toEqual({ tab: "recordings" });
    expect(routeToBoardPlace(recRoute!)).toEqual({ area: "data", data: "get", getTab: "live" });

    const quietConnected: RecordingRow = {
      id: "venue__binance__swap_linear__liquidations",
      scope: "exchange",
      symbol: "binance:swap_linear",
      venue: "binance",
      venueId: "binance",
      marketType: "swap_linear",
      orientation: "linear",
      kind: "liquidations",
      active: true,
      connected: true,
      stalled: true, // Even if a caller mistakenly set stalled, liquidation status uses WS connected!
      rows: 0,
      symbolsCount: 0,
      bytes: 0,
    };
    expect(recordingStatusInfo(quietConnected)).toEqual({
      text: "Listening (awaiting liquidations)",
      tone: "normal",
    });

    const activeWithRows: RecordingRow = { ...quietConnected, rows: 14, symbolsCount: 6 };
    expect(recordingStatusInfo(activeWithRows).text).toBe("Recording");
    expect(findExchangeRecording([activeWithRows], EXCHANGE_LIQUIDATION_PRESETS[0]!)?.id).toBe(quietConnected.id);
    // Binance UM (swap_linear) MUST NOT match Binance CM (swap_inverse) preset!
    expect(findExchangeRecording([activeWithRows], EXCHANGE_LIQUIDATION_PRESETS[1]!)).toBeNull();

    const disconnected: RecordingRow = { ...quietConnected, connected: false };
    expect(recordingStatusInfo(disconnected).text).toBe("Connecting");
  });

  it("dataSourcesModel places Coinalyze in crypto and CoinGlass in paid, with clean notes and liquidations dataset labels", () => {
    expect(datasetKindLabel("liquidations", null)).toBe("Liquidations");
    const groups = groupsOfCapabilities({
      downloadKinds: [{
        id: "liquidations",
        fetchKind: { kind: "liquidations" } as unknown as LiveSourceRow["coverage"][number] & never,
        label: "Liquidations",
        sourceId: "coinalyze",
        sourceName: "Coinalyze",
        depthLabel: "2020+",
      }],
      recordKinds: [],
    });
    expect(groups.map(g => g.id)).toEqual(["derivatives"]);

    const coinalyzeRow = {
      source: { sourceId: "coinalyze", name: "Coinalyze" },
      category: "crypto" as const,
      paid: false,
      usageBilled: false,
      localGateway: false,
      enabled: true,
      state: "not_configured" as const,
      problem: null,
      credentials: "required" as const,
      keyConfigured: false,
      plan: "Free API key (40 req/min)",
      coverage: [{ scope: { venues: ["binance", "okx"] }, kind: "liquidations", live: "none" }],
      settings: { schema: [], values: {}, configuredSecrets: [] },
    } as unknown as LiveSourceRow;
    const coinglassRow = {
      source: { sourceId: "coinglass", name: "CoinGlass" },
      category: "paid" as const,
      paid: true,
      usageBilled: false,
      localGateway: false,
      enabled: true,
      state: "not_configured" as const,
      problem: null,
      credentials: "required" as const,
      keyConfigured: false,
      plan: "Paid API v4 (30 req/min; Hobbyist supports >= 4h)",
      coverage: [{ scope: { venues: ["binance", "okx"] }, kind: "liquidations", live: "none" }],
      settings: { schema: [], values: {}, configuredSecrets: [] },
    } as unknown as LiveSourceRow;

    // Explicit category + fallback category both place Coinalyze in crypto and CoinGlass in paid
    expect(sourceCategoryOf(coinalyzeRow)).toBe("crypto");
    expect(sourceCategoryOf({ ...coinalyzeRow, category: null })).toBe("crypto");
    expect(sourceCategoryOf(coinglassRow)).toBe("paid");
    const grouped = groupSourcesByCategory([coinalyzeRow, coinglassRow]);
    expect(grouped.map(g => [g.id, g.rows.map(r => r.source.sourceId)])).toEqual([
      ["paid", ["coinglass"]],
      ["crypto", ["coinalyze"]],
    ]);
    // Reads backend note/plan directly with ZERO hardcoded source notes or internal QA wording
    expect(sourceDetailNote(coinalyzeRow)).toBe("Free API key (40 req/min)");
    expect(sourceDetailNote(coinglassRow)).toBe("Paid API v4 (30 req/min; Hobbyist supports >= 4h)");
    expect(sourceDetailNote(coinglassRow)).not.toContain("Contract-verified");
    expect(sourceDetailNote({ ...coinglassRow, note: "Custom backend note" })).toBe("Custom backend note");
    expect(sourceDetailNote({ ...coinglassRow, plan: null, note: null })).toBeNull();
  });

  it("screenerModel exposes 4 ratio fields + 3 honest 24h liquidation fields for crypto_perp and formats/prunes cleanly", () => {
    const perpFieldKeys = new Set(allowedCondFieldsForMarkets(["crypto_perp"]).map(f => f.value));
    const expectedNewFields = [
      "long_short_account_ratio",
      "top_trader_account_ratio",
      "top_trader_position_ratio",
      "taker_volume",
      "liq_long_24h_usd",
      "liq_short_24h_usd",
      "liq_total_24h_usd",
    ];
    for (const k of expectedNewFields) {
      expect(perpFieldKeys.has(k)).toBe(true);
    }

    const spotFieldKeys = new Set(allowedCondFieldsForMarkets(["crypto_spot"]).map(f => f.value));
    for (const k of expectedNewFields) {
      expect(spotFieldKeys.has(k)).toBe(false);
    }

    expect(formatMetricCell(1.85, COND_FIELDS_BY_KEY.get("long_short_account_ratio")?.format)).toBe("1.85");
    expect(formatMetricCell(12_500_000, COND_FIELDS_BY_KEY.get("liq_total_24h_usd")?.format)).toBe("$12.5M");

    const pruned = pruneScreenStateForMarkets({
      conditions: [
        { field: "long_short_account_ratio", op: ">=", rhs: 1.5 },
        { field: "liq_total_24h_usd", op: ">", rhs: 1_000_000 },
      ],
      formula: "long_short_account_ratio >= 1.5 and liq_total_24h_usd > 1000000",
      sort: { key: "long_short_account_ratio", dir: -1 },
      kinds: ["us"],
    });
    expect(pruned.conditions).toEqual([{ field: "pct", op: ">", rhs: 0 }]);
    expect(pruned.formula).toBe("pct > 0");
    expect(pruned.sort).toEqual({ key: "pct", dir: -1 });

    const inst = toBoardInst({
      symbol: "BTC/USDT:USDT",
      instrumentId: "vi1_btc_bn",
      name: "BTC/USDT:USDT",
      venueId: "binance",
      last: 90000,
      pct: 1.5,
      volume: 1000,
      turnover: 90_000_000,
      long_short_account_ratio: 1.8,
      liq_total_24h_usd: 5_000_000,
    });
    expect(inst.kind).toBe("perp");
    expect(inst.longShortAccountRatio).toBe(1.8);
    expect(inst.liq24hUsd).toBe(5_000_000);
  });
});

describe("M4A real Chromium DOM: CryptoPage (perp:all panorama/map/detail/Enter) & LiveRecordingTab", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const cryptoFixture = `<style>html,body,#root{margin:0;width:100%;height:100%;display:flex;flex-direction:column;}</style><div id="root"></div><script type="module">
    import React, { useEffect, useRef } from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { CryptoPage } from "${boardFs}/CryptoPage.tsx";
    import { boardStyles } from "${boardFs}/styles.ts";

    window.__openedTargets = [];
    window.__boardCalls = [];
    const params = new URLSearchParams(window.location.search);
    const blankOptional = params.get("blank") === "1";

    const perpAllPayload = {
      activeScope: "perp:all",
      scopes: [
        { id: "perp:all", label: "All Exchanges · Perpetual", venue: "all", marketType: "swap" },
        { id: "spot:binance", label: "Binance · Spot", venue: "binance", marketType: "spot" },
        { id: "perp:binance", label: "Binance · Perpetual", venue: "binance", marketType: "swap" },
      ],
      benchmarks: [{ symbol: "binance:BTC/USDT", code: "binance:BTC/USDT", name: "BTC", market: "CR", dp: 2, last: 90000, pct: 2.4, crypto: true }],
      breadth: { total: 2, up: 1, flat: 0, down: 1, buckets: [], edges: [], turnover: 9500000000 },
      mapGroups: [{ name: "Layer 1", cap: 9500000000, pct: 2.0, stocks: [{ name: "BTC", code: "BTC", cap: 7500000000, pct: 2.4 }] }],
      oiMapGroups: [{ name: "Layer 1", cap: 6000000000, pct: 2.4, stocks: [{ name: "BTC", code: "BTC", cap: 6000000000, pct: 2.4 }] }],
      capMapGroups: [{ name: "Layer 1", cap: 1800000000000, pct: 2.4, stocks: [{ name: "BTC", code: "BTC", cap: 1800000000000, pct: 2.4 }] }],
      globalStats: { totalMarketCapUsd: 3200000000000, btcDominance: 56.2, marketCapChange24h: 1.8, totalVolume24hUsd: 120000000000 },
      movers: { gainers: [], losers: [], active: [] },
      aggregateRows: [
        {
          coin: "BTC",
          refPrice: 90000,
          change24hPct: 2.4,
          oiUsd: 13740000000,
          oiCoin: 152666.67,
          oiChange24hPct: blankOptional ? null : 3.1,
          turnover24hUsd: 17175000000,
          marketCapUsd: 1800000000000,
          oiToTurnover: 0.8,
          oiToMarketCap: 0.0076,
          funding8h: 0.000125,
          fundingAnnual: 0.136875,
          fundingSpread8h: 0.00004,
          liqLong24hUsd: blankOptional ? null : 22000000,
          liqShort24hUsd: blankOptional ? null : 14000000,
          liqTotal24hUsd: blankOptional ? null : 36000000,
          liqCoveredVenues: blankOptional ? [] : ["binance"],
          defaultInstrumentId: "vi1_btc_binance",
          venues: [
            { venueId: "binance", venueName: "Binance", instrumentId: "vi1_btc_binance", symbol: "BTC/USDT:USDT", oiUsd: 8000000000, oiShare: 0.5822, funding8h: 0.000125, basisPct: 0.04, lsRatio: 1.85, liq24hUsd: blankOptional ? null : 36000000 },
            { venueId: "okx", venueName: "OKX", instrumentId: "vi1_btc_okx", symbol: "BTC/USDT:USDT", oiUsd: 3740000000, oiShare: 0.2722, funding8h: -0.00045, basisPct: -0.032, lsRatio: 1.42, liq24hUsd: null },
            { venueId: "hyperliquid", venueName: "Hyperliquid", instrumentId: null, symbol: "BTC/USDC:USDC", oiUsd: 2000000000, oiShare: 0.1456, funding8h: 0.000125, basisPct: 0.015, lsRatio: null, liq24hUsd: null },
          ],
        },
        {
          coin: "ETH",
          refPrice: 3100,
          change24hPct: -1.1,
          oiUsd: 2000000000,
          oiCoin: 645161,
          oiChange24hPct: blankOptional ? null : -0.8,
          turnover24hUsd: 2000000000,
          oiToTurnover: 1.0,
          funding8h: -0.00005,
          fundingAnnual: -0.05475,
          fundingSpread8h: 0.00009,
          liqTotal24hUsd: null,
          defaultInstrumentId: "vi1_eth_binance",
          venues: [
            { venueId: "binance", venueName: "Binance", instrumentId: "vi1_eth_binance", symbol: "ETH/USDT:USDT", oiUsd: 2000000000, oiShare: 1.0, funding8h: -0.00005, basisPct: -0.02, lsRatio: 0.72, liq24hUsd: null },
          ],
        },
      ],
      aggregateLists: {
        topOi: [{ coin: "BTC", refPrice: 90000, change24hPct: 2.4, oiUsd: 13740000000, defaultInstrumentId: "vi1_btc_binance" }],
        fundingArb: [{ coin: "ETH", refPrice: 3100, change24hPct: -1.1, oiUsd: 2000000000, fundingSpread8h: 0.00009 }],
        crowdedLeverage: [{ coin: "ETH", refPrice: 3100, oiUsd: 2000000000, oiToTurnover: 1.0 }],
        topLiquidations: blankOptional ? [] : [{ coin: "BTC", refPrice: 90000, change24hPct: 2.4, oiUsd: 13740000000, liqTotal24hUsd: 36000000 }],
      },
      collisions: [
        { coin: "BTC", venueId: "mexc", unitPrice: 120000, refPrice: 90000, reason: "ticker_collision" },
      ],
      oiCoverage: { binance: "top_n", okx: "full" },
      news: [],
      categories: [],
    };

    const ctx = {
      routes: {
        async fetch(route, init) {
          const body = init?.body ? JSON.parse(init.body) : {};
          window.__boardCalls.push(body);
          return {
            ok: true,
            status: 200,
            json: async () => perpAllPayload,
            text: async () => JSON.stringify(perpAllPayload),
          };
        },
      },
      streams: {
        async subscribe() {
          return { close() {} };
        },
      },
      actions: {
        async call() {
          return {};
        },
      },
      platform: {
        panels: {
          async openTarget(target) {
            window.__openedTargets.push(target);
          },
        },
      },
    };

    function App() {
      const keys = useRef(() => false);
      useEffect(() => {
        const onKey = (e) => { keys.current?.(e); };
        window.addEventListener("keydown", onKey);
        return () => window.removeEventListener("keydown", onKey);
      }, []);
      return React.createElement(TxRoot, null,
        React.createElement("style", null, boardStyles),
        React.createElement("div", { className: "mkb", style: { height: "100%" } },
          React.createElement(ModuleContextProvider.Provider, { value: ctx },
            React.createElement(CryptoPage, {
              keys,
              go: () => {},
              start: { scope: "perp:all" },
            }),
          ),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const liveRecFixture = `<div id="root" style="width:1200px;height:700px;display:flex;flex-direction:column;"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { LiveRecordingTab } from "${boardFs}/LiveRecordingTab.tsx";
    import "${boardFs}/dataPanel.css";

    window.__recCalls = [];
    const ctx = {
      routes: {
        async fetch(route, init) {
          const body = init?.body ? JSON.parse(init.body) : {};
          window.__recCalls.push({ route, body });
          return { ok: true, status: 200, text: async () => JSON.stringify({ started: [], stopped: true, recordings: [] }) };
        },
      },
      actions: {
        async call() { return { results: [] }; },
      },
    };

    const recordings = [
      {
        id: "venue__binance__swap_linear__liquidations",
        scope: "exchange",
        symbol: "binance:swap_linear",
        venue: "binance",
        venueId: "binance",
        marketType: "swap_linear",
        orientation: "linear",
        kind: "liquidations",
        active: true,
        connected: true,
        rows: 0,
        symbolsCount: 0,
        bytes: 0,
        gaps: 0,
      },
    ];

    const sources = [
      { source: { sourceId: "binance", name: "Binance" }, enabled: true, state: "working", paid: false, credentials: "none", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: null, problem: null, keyConfigured: null },
      { source: { sourceId: "okx", name: "OKX" }, enabled: true, state: "working", paid: false, credentials: "none", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: null, problem: null, keyConfigured: null },
      { source: { sourceId: "gate", name: "Gate" }, enabled: false, state: "off", paid: false, credentials: "none", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: null, problem: null, keyConfigured: null },
    ];

    const listsPayload = {
      watchlists: [
        {
          id: "wl-perps",
          name: "Perp Watchlist",
          count: 1,
          market: "crypto",
          venue: "bybit",
          marketType: "swap",
          symbols: ["vi1_btc_bybit"],
          items: [{ instrumentId: "vi1_btc_bybit", symbol: "BTC/USDT:USDT", venue: "bybit", marketType: "swap" }],
        },
        {
          id: "wl-spot",
          name: "Spot Watchlist",
          count: 1,
          market: "crypto",
          venue: "binance",
          marketType: "spot",
          symbols: ["vi1_btc_spot"],
          items: [{ instrumentId: "vi1_btc_spot", symbol: "BTC/USDT", venue: "binance", marketType: "spot" }],
        },
      ],
      screens: [],
      indices: [],
      markets: [],
      capabilities: {
        "crypto:bybit:swap": {
          downloadKinds: [],
          recordKinds: [
            { id: "trades", label: "Trades", sourceId: "bybit", sourceName: "Bybit", note: "" },
            { id: "liquidations", label: "Liquidations", sourceId: "bybit", sourceName: "Bybit", note: "" },
          ],
        },
        "crypto:binance:spot": {
          downloadKinds: [],
          recordKinds: [
            { id: "trades", label: "Trades", sourceId: "binance", sourceName: "Binance", note: "" },
          ],
        },
      },
    };

    function App() {
      return React.createElement(TxRoot, null,
        React.createElement(ModuleContextProvider.Provider, { value: ctx },
          React.createElement(LiveRecordingTab, {
            lists: listsPayload,
            recordings,
            sources,
            disk: { drive: "C:", free: 100000000000 },
            onRefresh: () => window.__recCalls.push({ op: "refresh" }),
          }),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const screenerWarnFixture = `<div id="root" style="width:1100px;height:600px;display:flex;flex-direction:column;"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { ScreenerResults } from "${boardFs}/ScreenerResults.tsx";
    import { boardStyles } from "${boardFs}/styles.ts";
    import "${boardFs}/dataPanel.css";

    const result = {
      columns: [
        { name: "symbol", unit: null },
        { name: "instrumentId", unit: null },
        { name: "name", unit: null },
        { name: "venueId", unit: null },
        { name: "last", unit: null },
        { name: "pct", unit: "%" },
        { name: "turnover", unit: "USD" },
      ],
      rows: [["BTC/USDT:USDT", "vi1_btc", "BTC/USDT:USDT", "binance", 90000, 2.4, 500000000]],
      total: 1,
      nextCursor: null,
      scanned: 240,
      elapsedMs: 120,
      warnings: [
        "On-demand ratio lookup was capped at the top 80 of 240 matching contracts by turnover; narrow filters to screen all contracts.",
      ],
    };

    const rows = [{
      symbol: "BTC/USDT:USDT",
      instrumentId: "vi1_btc",
      name: "BTC/USDT:USDT",
      venueId: "binance",
      last: 90000,
      pct: 2.4,
      volume: 5500,
      turnover: 500000000,
    }];

    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement("style", null, boardStyles),
        React.createElement("div", { className: "mkb", style: { height: "100%" } },
          React.createElement(ScreenerResults, {
            result,
            rows,
            groupBy: null,
            sort: { key: "pct", dir: -1 },
            openRow: null,
            mode: "conditions",
            running: false,
            pendingRun: false,
            hasRun: true,
            problem: null,
            onPickRow: () => {},
            onSortKey: () => {},
            onRetry: () => {},
            onSaveAsWatchlist: () => {},
            onExportParquet: () => {},
          }),
        ),
      ),
    );
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-market-m4a-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "market-m4a-fixtures",
        configureServer(dev) {
          dev.middlewares.use("/__mkt_crypto_m4a__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, cryptoFixture));
          });
          dev.middlewares.use("/__mkt_liverec_m4a__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, liveRecFixture));
          });
          dev.middlewares.use("/__mkt_screener_warn__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, screenerWarnFixture));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 0, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("Expected TCP server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext();
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    try {
      rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      // Ignore temporary Windows handle lock during cleanup
    }
  }, 60_000);

  it("CryptoPage perp:all hides blank ΔOI/24h Liq columns when all null, shows them when populated, keeps 8h/Annualized unclipped, renders 4-col 384px AggregateCoinDetail without clipping, and resolves v.symbol targets", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1640, height: 760 });

    // 1. Blank optional columns mode (?blank=1): ΔOI 24h% and 24h Liquidations MUST be hidden even on wide pane
    await page.goto(`${origin}/__mkt_crypto_m4a__?blank=1`);
    await page.locator("table.mkb-cr-pano tbody tr").first().waitFor({ timeout: 15_000 });
    const blankHeaders = await page.locator("table.mkb-cr-pano thead th").allTextContents();
    expect(blankHeaders.some(h => h.includes("ΔOI 24h%"))).toBe(false);
    expect(blankHeaders.some(h => h.includes("24h Liquidations"))).toBe(false);

    // 2. Populated mode: ΔOI 24h% and 24h Liquidations appear cleanly; OI/Vol has single value (no stacked %); 8h/Annualized never clip
    await page.goto(`${origin}/__mkt_crypto_m4a__`);
    await page.locator("table.mkb-cr-pano tbody tr").first().waitFor({ timeout: 15_000 });
    expect(await page.locator("table.mkb-cr-pano tbody tr").count()).toBe(2);
    const fullHeaders = await page.locator("table.mkb-cr-pano thead th").allTextContents();
    expect(fullHeaders.some(h => h.includes("ΔOI 24h%"))).toBe(true);
    expect(fullHeaders.some(h => h.includes("24h Liquidations"))).toBe(true);

    // OI / Vol cell must not stack an unlabeled MCap percentage underneath
    const btcOiVolCell = page.locator("table.mkb-cr-pano tbody tr").first().locator("td").nth(4);
    expect((await btcOiVolCell.textContent())?.trim()).toBe("0.80");

    // 8h | Annualized segmented buttons must not truncate even at tighter 1280px desktop width
    await page.setViewportSize({ width: 1280, height: 760 });
    await page.waitForTimeout(100);
    const segClip = await page.evaluate(() => {
      const btns = [...document.querySelectorAll(".mkb-cr-head .tx-seg button")];
      return btns.map(b => ({ text: b.textContent, clipped: b.scrollWidth > b.clientWidth + 1 }));
    });
    expect(segClip.length).toBeGreaterThanOrEqual(2);
    expect(segClip.every(x => !x.clipped)).toBe(true);

    // Click BTC row -> opens left in-place 4-column Exchange breakdown drawer
    await page.locator("table.mkb-cr-pano tbody tr", { hasText: "BTC" }).click();
    await page.getByText("Exchange breakdown").waitFor({ timeout: 5_000 });
    expect(await page.locator("table.mkb-cr-venue-tbl thead th").count()).toBe(4);
    expect(await page.locator("table.mkb-cr-venue-tbl tbody tr").count()).toBe(3);
    // Header uses USD (never hardcoded USDT) and surfaces collisions subtly
    expect(await page.locator(".mkb-f-px .t").textContent()).toBe("USD");
    expect(await page.getByText("1 excluded").first().isVisible()).toBe(true);
    expect(await page.locator("table.mkb-cr-venue-tbl").textContent()).toContain("Hyperliquid");

    // Funding spread scales cleanly from 8h (0.0040%) to Annualized (4.38% = 0.00004 * 1095 * 100) in Detail & Panorama
    await page.setViewportSize({ width: 1640, height: 760 });
    await page.waitForTimeout(100);
    expect(await page.locator("aside.mkb-focus .mkb-f-stats").textContent()).toContain("0.0040%");
    expect(await page.locator("table.mkb-cr-pano tbody tr").first().textContent()).toContain("0.0040%");
    await page.locator("aside.mkb-focus").getByRole("button", { name: "Annualized", exact: true }).click();
    await page.waitForFunction(() => document.querySelector("aside.mkb-focus .mkb-f-stats")?.textContent?.includes("4.38%"));
    expect(await page.locator("aside.mkb-focus .mkb-f-stats").textContent()).toContain("Funding spread (ann.)");
    expect(await page.locator("table.mkb-cr-pano tbody tr").first().textContent()).toContain("4.38%");
    await page.locator("aside.mkb-focus").getByRole("button", { name: "8h", exact: true }).click();
    await page.waitForFunction(() => document.querySelector("aside.mkb-focus .mkb-f-stats")?.textContent?.includes("0.0040%"));

    // Verify ZERO horizontal clipping in every header & cell even when left detail column is constrained to 384px
    const venueClips = await page.evaluate(() => {
      const aside = document.querySelector<HTMLElement>("aside.mkb-focus");
      if (aside) aside.style.width = "384px";
      const cells = [...document.querySelectorAll("table.mkb-cr-venue-tbl th, table.mkb-cr-venue-tbl td")];
      return cells
        .filter(el => el.scrollWidth > el.clientWidth + 1)
        .map(el => ({ text: el.textContent, sw: el.scrollWidth, cw: el.clientWidth }));
    });
    expect(venueClips).toEqual([]);

    // Press Enter -> opens defaultInstrumentId (highest-OI enabled exchange: vi1_btc_binance)
    await page.keyboard.press("Enter");
    await page.waitForFunction(() =>
      (window as unknown as { __openedTargets: { objectId?: string }[] }).__openedTargets
        .some(t => t.objectId?.includes("vi1_btc_binance")),
    );

    // Click OKX row inside Exchange breakdown -> opens vi1_btc_okx
    await page.locator("table.mkb-cr-venue-tbl tbody tr", { hasText: "OKX" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __openedTargets: { objectId?: string }[] }).__openedTargets
        .some(t => t.objectId?.includes("vi1_btc_okx")),
    );

    // Click Hyperliquid row (instrumentId: null, symbol: BTC/USDC:USDC) -> opens hyperliquid:BTC/USDC:USDC
    await page.locator("table.mkb-cr-venue-tbl tbody tr", { hasText: "Hyperliquid" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __openedTargets: { objectId?: string }[] }).__openedTargets
        .some(t => t.objectId?.includes("hyperliquid:BTC/USDC:USDC")),
    );

    // Press Escape -> closes Exchange breakdown drawer cleanly
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.body.innerText.includes("Exchange breakdown"));

    // Toggle Panorama -> Map renders treemap with OI | Turnover | Mkt cap options
    await page.getByRole("button", { name: "Map", exact: true }).click();
    await page.getByRole("button", { name: "OI", exact: true }).waitFor({ timeout: 5_000 });
    expect(await page.locator("table.mkb-cr-pano").count()).toBe(0);

    await page.close();
  }, 30_000);

  it("LiveRecordingTab disables exchange-wide cards when source is disabled, shows Gate BTC-M, shows Listening when quiet, and wires 1-click start/stop", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1200, height: 700 });
    await page.goto(`${origin}/__mkt_liverec_m4a__`);

    await page.getByText("Exchange-wide liquidation recording").waitFor({ timeout: 15_000 });
    // Active quiet Binance USDT-M shows Listening (awaiting liquidations), never No data
    expect(await page.getByText("Listening (awaiting liquidations)").first().isVisible()).toBe(true);
    expect(await page.getByText("No data").count()).toBe(0);

    // Disabled Gate source -> both Gate USDT Perpetual and Gate BTC-M switches are disabled with "Source disabled"
    const gateUsdtSwitch = page.getByRole("switch", { name: "Gate · USDT Perpetual" });
    const gateBtcSwitch = page.getByRole("switch", { name: "Gate · BTC-M" });
    expect(await gateUsdtSwitch.isDisabled()).toBe(true);
    expect(await gateBtcSwitch.isDisabled()).toBe(true);
    expect(await page.getByText("Source disabled").count()).toBe(2);

    // Click Binance · COIN-M switch -> fires start_recording with marketType="swap_inverse", orientation="inverse"
    await page.getByRole("switch", { name: "Binance · COIN-M" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __recCalls: { body?: { op?: string; scope?: string; venueId?: string; marketType?: string; orientation?: string } }[] }).__recCalls
        .some(c => c.body?.op === "start_recording" && c.body?.venueId === "binance" && c.body?.marketType === "swap_inverse" && c.body?.orientation === "inverse"),
    );

    // Click Binance · USDT-M switch (currently active) -> fires stop_recording with canonical swap_linear id
    await page.getByRole("switch", { name: "Binance · USDT-M" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __recCalls: { body?: { op?: string; id?: string } }[] }).__recCalls
        .some(c => c.body?.op === "stop_recording" && c.body?.id === "venue__binance__swap_linear__liquidations"),
    );

    // Import Spot Watchlist -> Liquidations checkbox MUST be disabled!
    await page.locator("select.mkb-dp-rec-wl").selectOption("wl-spot");
    await page.waitForFunction(() => {
      const opt = [...document.querySelectorAll(".mkb-dp-rec-stream-opt")].find(el => el.textContent?.includes("Liquidations"));
      return opt?.getAttribute("data-disabled") === "true";
    });
    // Remove spot chip, then import Perp Watchlist -> Liquidations enabled & included in start_recording batch!
    await page.getByRole("button", { name: "Remove" }).click();
    await page.locator("select.mkb-dp-rec-wl").selectOption("wl-perps");
    await page.waitForFunction(() => {
      const opt = [...document.querySelectorAll(".mkb-dp-rec-stream-opt")].find(el => el.textContent?.includes("Liquidations"));
      return opt?.getAttribute("data-disabled") !== "true";
    });
    await page.locator(".mkb-dp-rec-stream-opt", { hasText: "Liquidations" }).click();
    await page.getByRole("button", { name: "Start recording" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __recCalls: { body?: { op?: string; scope?: string; kinds?: string[]; symbols?: string[] } }[] }).__recCalls
        .some(c => c.body?.op === "start_recording" && c.body?.scope === "instrument" && c.body?.kinds?.includes("liquidations") && c.body?.symbols?.includes("vi1_btc_bybit")),
    );

    await page.close();
  }, 30_000);

  it("ScreenerResults renders ScreenResult.warnings as subtle borderless inline muted text", async () => {
    const page = await context.newPage();
    await page.setViewportSize({ width: 1100, height: 600 });
    await page.goto(`${origin}/__mkt_screener_warn__`);

    const warnEl = page.locator(".mkb-sc-warnings");
    await warnEl.waitFor({ timeout: 15_000 });
    expect(await warnEl.textContent()).toContain("capped at the top 80 of 240");
    const borderWidth = await warnEl.evaluate(el => getComputedStyle(el).borderTopWidth);
    expect(borderWidth).toBe("0px");

    await page.close();
  }, 30_000);
});
