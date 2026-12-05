import { describe, expect, it } from "vitest";
import {
  applyPriceBasisToKinds,
  buildChartObjectId,
  buildRecordingSearchQueries,
  capabilitiesForSymbol,
  formatDuration,
  supportsPriceBasis,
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

  it("supports priceBasis selection for perpetual/futures downloads and chart targets", () => {
    expect(
      supportsPriceBasis(
        "symbols",
        [{ instrumentId: "i1", symbol: "BTC/USDT:USDT", label: "BTC", market: "crypto", venue: "binance", marketType: "swap" }],
        null,
      ),
    ).toBe(true);
    expect(
      supportsPriceBasis(
        "symbols",
        [{ instrumentId: "i2", symbol: "AAPL", label: "AAPL", market: "us", venue: "US" }],
        null,
      ),
    ).toBe(false);

    const marked = applyPriceBasisToKinds([{ kind: "bars", timeframe: "1h" }, { kind: "funding_rate" }], "mark", true);
    expect(marked).toEqual([{ kind: "bars", timeframe: "1h", priceBasis: "mark" }, { kind: "funding_rate" }]);
    expect(buildChartObjectId("inst-btc")).toBe("instrument:inst-btc");
    expect(buildChartObjectId("inst-btc", "last")).toBe("instrument:inst-btc;basis=last");
    expect(buildChartObjectId("inst-btc", "mark")).toBe("instrument:inst-btc;basis=mark");
    expect(buildChartObjectId("inst-btc", "index")).toBe("instrument:inst-btc;basis=index");
    expect(formatDuration(0)).toBe("< 1 min");
  });
});
