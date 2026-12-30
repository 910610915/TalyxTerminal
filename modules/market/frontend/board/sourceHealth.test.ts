import { describe, expect, it } from "vitest";
import {
  applyPriceBasisToKinds,
  availablePriceBases,
  buildChartObjectId,
  buildRecordingSearchQueries,
  capabilitiesForSymbol,
  collectPaidSources,
  computeLibraryYearAxis,
  formatDuration,
  groupsOfCapabilities,
  isValidDateRange,
  marketOfVenue,
  mergeCapabilities,
  normalizeMarketType,
  splitBatchKindsByBilling,
  supportsPriceBasisFromCaps,
  type DownloadCapability,
  type GetListsPayload,
} from "./dataPanelShared";
import {
  hasBrokenEnabledSource,
  isEnabledSourceBroken,
  isSelectedMt5Terminal,
  isSourceBroken,
  normalizeTerminalPath,
  resolveSelectedSourceId,
  sourceErrorHint,
} from "./sourceHealth";

describe("sourceHealth single source of truth", () => {
  it("detects broken sources across state, problem, and lastTest uniformly", () => {
    expect(isSourceBroken({ state: "working", problem: null, lastTest: null })).toBe(false);
    expect(isSourceBroken({ state: "failing", problem: null, lastTest: null })).toBe(true);
    expect(isSourceBroken({ state: "unsubscribed", problem: null, lastTest: null })).toBe(true);
    expect(isSourceBroken({ state: "unreachable", problem: null, lastTest: null })).toBe(true);
    expect(isSourceBroken({ state: "key_rejected", problem: null, lastTest: null })).toBe(true);
    expect(isSourceBroken({ state: "working", problem: { code: "x", message: "403 blocked" }, lastTest: null })).toBe(true);
    expect(isSourceBroken({
      state: "working",
      problem: null,
      lastTest: { tests: [{ unreachable: "network_unreachable", failed: [] }] },
    })).toBe(true);
    expect(isSourceBroken({
      state: "working",
      problem: null,
      lastTest: { tests: [{ unreachable: null, failed: [{ check: "bars", detail: "timeout" }] }] },
    })).toBe(true);
  });

  it("ignores disabled broken sources in hasBrokenEnabledSource", () => {
    const disabledBroken = { enabled: false, state: "unreachable", problem: { message: "down" }, lastTest: null };
    const enabledHealthy = { enabled: true, state: "working", problem: null, lastTest: null };
    const enabledBroken = { enabled: true, state: "key_rejected", problem: null, lastTest: null };

    expect(isEnabledSourceBroken(disabledBroken)).toBe(false);
    expect(hasBrokenEnabledSource([disabledBroken, enabledHealthy])).toBe(false);
    expect(hasBrokenEnabledSource([disabledBroken, enabledBroken])).toBe(true);
    expect(sourceErrorHint(enabledBroken)).toBe("Key rejected");
  });

  it("preserves selected sourceId across list re-sorting after Test", () => {
    const before = [
      { source: { sourceId: "binance", name: "Binance" } },
      { source: { sourceId: "alpaca", name: "Alpaca" } },
      { source: { sourceId: "mt5", name: "MetaTrader 5" } },
    ];
    const reorderedAfterTest = [
      { source: { sourceId: "alpaca", name: "Alpaca" } },
      { source: { sourceId: "mt5", name: "MetaTrader 5" } },
      { source: { sourceId: "binance", name: "Binance" } },
    ];

    const initial = resolveSelectedSourceId(before, null, null, true);
    expect(initial).toBe("binance");
    // Even though Alpaca moved to index 0, selection stays pinned on binance.
    const after = resolveSelectedSourceId(reorderedAfterTest, initial, null, true);
    expect(after).toBe("binance");
  });

  it("matches default and portable MT5 terminal paths case- and slash-insensitively", () => {
    expect(normalizeTerminalPath("D:/Portable/MT5//terminal64.exe\\")).toBe("d:\\portable\\mt5\\terminal64.exe");
    expect(
      isSelectedMt5Terminal(
        "D:\\Tools\\MT5-Portable\\terminal64.exe",
        "d:/tools/mt5-portable/terminal64.exe",
        null,
      ),
    ).toBe(true);
    expect(
      isSelectedMt5Terminal(
        "C:\\Program Files\\MetaTrader 5\\terminal64.exe",
        null,
        "c:\\program files\\metatrader 5\\terminal64.exe",
      ),
    ).toBe(true);
    expect(
      isSelectedMt5Terminal(
        "C:\\Program Files\\MetaTrader 5\\terminal64.exe",
        "D:\\Tools\\MT5-Portable\\terminal64.exe",
        null,
      ),
    ).toBe(false);
  });
});

describe("dataPanelShared helpers", () => {
  it("builds slash-normalized search queries for Live Recording (e.g. BTC/USDT)", () => {
    expect(buildRecordingSearchQueries("BTC/USDT")).toEqual(["BTC/USDT", "BTCUSDT"]);
    expect(buildRecordingSearchQueries("  BTC / USDT  ")).toEqual(["BTC/USDT", "BTCUSDT"]);
    expect(buildRecordingSearchQueries("ETH/USDT:USDT")).toEqual(["ETH/USDT:USDT", "ETHUSDT:USDT", "ETH/USDT"]);
    expect(buildRecordingSearchQueries("   ")).toEqual([]);
  });

  it("resolves recording capabilities with case-insensitive venue keys", () => {
    const lists: GetListsPayload = {
      watchlists: [],
      screens: [],
      indices: [],
      markets: [],
      capabilities: {
        "crypto:binance:swap": {
          downloadKinds: [],
          recordKinds: [{ id: "trades", label: "Trades", sourceId: "binance", sourceName: "Binance", note: "" }],
        },
      },
    };
    const caps = capabilitiesForSymbol(lists, {
      instrumentId: "inst-1",
      symbol: "BTC/USDT:USDT",
      label: "BTC/USDT:USDT",
      market: "crypto",
      venue: "BINANCE",
      marketType: "SWAP",
    });
    expect(caps.recordKinds).toHaveLength(1);
    expect(caps.recordKinds[0]!.id).toBe("trades");
  });

  it("drives priceBasis from capabilities instead of guessing by name, groups 4 sections, validates dates, and computes dynamic year axis", () => {
    const perpCaps: DownloadCapability[] = [
      {
        id: "bars:1h",
        fetchKind: { kind: "bars", timeframe: "1h" },
        group: "bars",
        label: "1 hour",
        sourceId: "binance",
        sourceName: "Binance",
        depthLabel: "since 2020",
        priceBases: ["last", "mark", "index", "premium"],
      },
      {
        id: "funding_rate",
        fetchKind: { kind: "funding_rate" },
        group: "derivatives",
        label: "Funding",
        sourceId: "binance",
        sourceName: "Binance",
        depthLabel: "since 2020",
      },
    ];
    const stockCaps: DownloadCapability[] = [
      {
        id: "bars:1d",
        fetchKind: { kind: "bars", timeframe: "1d" },
        group: "bars",
        label: "Daily",
        sourceId: "yfinance",
        sourceName: "Yahoo Finance",
        depthLabel: "since 1980",
        priceBases: ["last"],
      },
    ];
    expect(supportsPriceBasisFromCaps({ downloadKinds: perpCaps, recordKinds: [], priceBases: ["last", "mark", "index", "premium"] })).toBe(true);
    expect(availablePriceBases({ downloadKinds: perpCaps, recordKinds: [], priceBases: ["last", "mark", "index", "premium"] })).toEqual(["last", "mark", "index", "premium"]);
    expect(supportsPriceBasisFromCaps({ downloadKinds: stockCaps, recordKinds: [], priceBases: ["last"] })).toBe(false);
    expect(availablePriceBases({ downloadKinds: stockCaps, recordKinds: [], priceBases: ["last"] })).toEqual(["last"]);

    const grouped = groupsOfCapabilities({ downloadKinds: perpCaps, recordKinds: [], priceBases: ["last", "mark", "index", "premium"] });
    expect(grouped.map(g => g.id)).toEqual(["bars", "derivatives"]);

    expect(isValidDateRange("2025-01-01", "2025-12-31")).toBe(true);
    expect(isValidDateRange("2025-06-01", "2025-06-01")).toBe(true);
    expect(isValidDateRange("2026-01-01", "2025-12-31")).toBe(false);

    const axis = computeLibraryYearAxis([{ first: "2020-01-02", last: "2025-12-31" }], 2026);
    expect(axis.startYear).toBe(2020);
    expect(axis.endYear).toBe(2027);
    expect(axis.ticks.length).toBeGreaterThan(0);
    expect(marketOfVenue("TW")).toBe("tw");
    expect(marketOfVenue("mt5:ICMarkets")).toBe("mt5");

    const marked = applyPriceBasisToKinds([{ kind: "bars", timeframe: "1h" }, { kind: "funding_rate" }], "mark", true);
    expect(marked).toEqual([{ kind: "bars", timeframe: "1h", priceBasis: "mark" }, { kind: "funding_rate" }]);
    expect(buildChartObjectId("inst-btc")).toBe("instrument:inst-btc");
    expect(buildChartObjectId("inst-btc", "last")).toBe("instrument:inst-btc;basis=last");
    expect(buildChartObjectId("inst-btc", "mark")).toBe("instrument:inst-btc;basis=mark");
    expect(buildChartObjectId("inst-btc", "index")).toBe("instrument:inst-btc;basis=index");
    expect(buildChartObjectId("inst-btc", { timeframe: "1m" })).toBe("instrument:inst-btc/1m");
    expect(buildChartObjectId("inst-btc", { timeframe: "5m", priceBasis: "mark" })).toBe("instrument:inst-btc/5m;basis=mark");
    expect(buildChartObjectId("inst-xau", { timeframe: "1m", importId: "xau-abc123" })).toBe("instrument:inst-xau/1m;import=xau-abc123");
    expect(buildChartObjectId("inst-xau", { timeframe: "1h", date: "2024-01-15", priceBasis: "last", importId: "xau-abc123" })).toBe(
      "instrument:inst-xau/1h@2024-01-15;basis=last;import=xau-abc123",
    );
    expect(buildChartObjectId("inst-btc", { timeframe: "1h", priceBasis: "premium" })).toBe("instrument:inst-btc/1h");
    expect(formatDuration(0)).toBe("< 1 min");
    expect(normalizeMarketType("PERPETUAL")).toBe("swap");
    expect(normalizeMarketType("FUTURES")).toBe("future");
    expect(normalizeMarketType("option")).toBe("option");

    const merged = mergeCapabilities([
      {
        downloadKinds: [{
          id: "trades",
          fetchKind: { kind: "trades" },
          group: "orderflow",
          label: "Trades",
          sourceId: "binance",
          sourceName: "Binance",
          depthLabel: "since 2020",
          paid: false,
          usageBilled: false,
        }],
        recordKinds: [],
      },
      {
        downloadKinds: [
          {
            id: "bars:1d",
            fetchKind: { kind: "bars", timeframe: "1d" },
            group: "bars",
            label: "Daily",
            sourceId: "yfinance",
            sourceName: "Yahoo Finance",
            depthLabel: "since 1980",
            paid: false,
            usageBilled: false,
          },
          {
            id: "trades",
            fetchKind: { kind: "trades" },
            group: "orderflow",
            label: "Trades",
            sourceId: "databento",
            sourceName: "Databento",
            depthLabel: "since 2018",
            paid: true,
            usageBilled: true,
          },
        ],
        recordKinds: [],
      },
    ]);
    const tradesMerged = merged.downloadKinds.find(k => k.id === "trades")!;
    expect(tradesMerged.usageBilled).toBe(true);
    expect(tradesMerged.paid).toBe(true);
    expect(collectPaidSources(merged.downloadKinds)).toEqual(["Databento"]);

    const split = splitBatchKindsByBilling(
      [{ symbols: ["vi2_AAPL"], data: [{ kind: "bars", timeframe: "1d" }, { kind: "trades" }] }],
      merged.downloadKinds,
    );
    expect(split).toHaveLength(2);
    expect(split[0]!.data).toEqual([{ kind: "bars", timeframe: "1d" }]);
    expect(split[1]!.data).toEqual([{ kind: "trades" }]);
  });
});
