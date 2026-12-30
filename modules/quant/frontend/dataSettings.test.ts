import { describe, expect, it, vi } from "vitest";
import * as Data from "./DataSettings";
import { stripLiquidationsForTickMode } from "./strategy/useStrategySettings";
import { inferMarketRuleKey } from "./strategy/capabilities";
import { RESEARCH_KINDS, lastFullDay, monthsBack, periodText, rangeLabel, untilDay } from "./objects";

const INDEX_INSTRUMENT = { instrumentId: "vi2:index", symbol: "^GSPC", displaySymbol: "S&P 500", venueId: "US" };
const INDEX = [{ index: INDEX_INSTRUMENT, source: { sourceId: "slickcharts", name: "Slickcharts" }, start: null, end: null, pointInTime: true, survivorshipBias: false, note: null }] as never;

describe("Data settings pure helpers", () => {
  it("shows the actual start and fixed end or latest cutoff instead of implying a rolling window", () => {
    expect(Data.dateCaption({since:"2024-12-12",until:"latest"})).toBe("2024-12-12 – latest");
    expect(Data.dateCaption({since:"2024-12-12",until:"2025-03-20"})).toBe("2024-12-12 – 2025-03-20");
  });
  it("defaults new signal/research data to latest close and resolves untilDay / periodText / rangeLabel", () => {
    expect(RESEARCH_KINDS).toContain("signal");
    expect(Data.defaultResearchData(INDEX)).toEqual({ index: { instrument: INDEX_INSTRUMENT }, timeframe: "1d", since: "2016-01-01", until: "latest" });
    expect(untilDay({ until: "latest" })).toBe(lastFullDay());
    expect(untilDay({ until: "2026-01-31" })).toBe("2026-01-31");
    expect(untilDay({})).toBeUndefined();
    expect(periodText("2016-01-01", "latest")).toBe("Jan 2016 – latest");
    expect(periodText("2016-01-01", "2026-10-30")).toBe("Jan 2016 – Oct 2026");
    expect(rangeLabel(monthsBack(24), "latest")).toBe("2Y");
    expect(rangeLabel("2016-01-01", "latest")).toBe("2016-01-01 – latest");
  });

  it("filters instruments by workbench capability (Strategy vs Signal/Allocation/Notebook)", () => {
    const strategyCaps = {
      markets: ["CN", "US", "HK", "TW", "CRYPTO_SPOT", "CRYPTO_PERP", "FX", "MT5_CFD"],
    } as never;
    // Strategy admits markets declared by backend StrategyCapabilities (no hardcoded market fallback)
    expect(Data.isQuantSelectableInstrument({ venueId: "FX", symbol: "XAUUSD", marketType: "spot", assetClass: "precious_metal", identityVersion: 2 }, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument({ venueId: "FX", symbol: "EURUSD", marketType: "spot", assetClass: "fx", identityVersion: 2 }, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument({ venueId: "US", symbol: "AAPL", marketType: "spot", assetClass: "equity", identityVersion: 2 }, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument({ venueId: "MT5:ICMarkets", symbol: "EURUSD", marketType: "cfd", assetClass: "fx", identityVersion: 2 }, "strategy", strategyCaps)).toBe(true);
    const swap = {venueId: "OKX", symbol: "BTC-USDT-SWAP", marketType: "swap", assetClass: "crypto", identityVersion: 2,
      contractOrientation: "linear", quote: "USDT", settle: "USDT", contractSize: "1"} as const;
    expect(Data.isQuantSelectableInstrument(swap, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument({...swap, contractOrientation: "inverse"}, "strategy", strategyCaps)).toBe(false);
    expect(Data.isQuantSelectableInstrument({...swap, marketType: "future"}, "strategy", strategyCaps)).toBe(false);
    expect(Data.isQuantSelectableInstrument({...swap, marketType: "option"}, "strategy", strategyCaps)).toBe(false);

    // Strategy admits TW equities/ETFs (TWSE/TPEx/.TW/.TWO), blocks TW/US indices, Yahoo =F/=X, and unregistered markets
    const twListed = { venueId: "XTAI", symbol: "2330.TW", marketType: "spot", assetClass: "equity", identityVersion: 2 } as const;
    const twOtc = { venueId: "ROCO", symbol: "6488.TWO", marketType: "spot", assetClass: "equity", identityVersion: 2 } as const;
    const twBySuffix = { venueId: "", symbol: "6488.TWO", marketType: "spot", assetClass: "equity", identityVersion: 2 } as const;
    const twIdx = { venueId: "TW", symbol: "^TWII", marketType: "spot", assetClass: "index", identityVersion: 2 } as const;
    const jp = { venueId: "XTKS", symbol: "7203.T", marketType: "spot", assetClass: "equity", identityVersion: 2 } as const;
    const spx = { venueId: "US", symbol: "^GSPC", marketType: "spot", assetClass: "index", identityVersion: 2 } as const;
    const yahooFx = { venueId: "FX", symbol: "EURUSD=X", marketType: "spot", assetClass: "fx", identityVersion: 2 } as const;
    const yahooFut = { venueId: "US", symbol: "ES=F", marketType: "future", assetClass: "commodity", identityVersion: 2 } as const;
    expect(Data.isQuantSelectableInstrument(twListed, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument(twOtc, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument(twBySuffix, "strategy", strategyCaps)).toBe(true);
    expect(Data.isQuantSelectableInstrument(twListed, "strategy", { markets: ["US"] } as never)).toBe(false);
    expect(Data.isQuantSelectableInstrument(twIdx, "strategy", strategyCaps)).toBe(false);
    expect(Data.isQuantSelectableInstrument(jp, "strategy", strategyCaps)).toBe(false);
    expect(Data.isQuantSelectableInstrument(jp, "strategy", { markets: ["XTKS"] } as never)).toBe(true);
    expect(Data.isQuantSelectableInstrument(spx, "strategy", strategyCaps)).toBe(false);
    expect(Data.isQuantSelectableInstrument(yahooFx, "strategy", strategyCaps)).toBe(false);
    expect(Data.isQuantSelectableInstrument(yahooFut, "strategy", strategyCaps)).toBe(false);

    // Backend admissionRules.strategy blocks non-Dukascopy FX pairs using single source of truth
    const capsWithRules = {
      markets: ["US", "FX", "MT5_CFD"],
      admissionRules: {
        strategy: {
          markets: ["US", "FX", "MT5_CFD"],
          dukascopyFxCodes: ["EURUSD", "XAUUSD"],
        },
      },
    } as never;
    expect(Data.isQuantSelectableInstrument({ venueId: "FX", symbol: "EURUSD", marketType: "spot", assetClass: "fx", identityVersion: 2 }, "strategy", capsWithRules)).toBe(true);
    expect(Data.isQuantSelectableInstrument({ venueId: "FX", symbol: "USDTRY", marketType: "spot", assetClass: "fx", identityVersion: 2 }, "strategy", capsWithRules)).toBe(false);

    // Signal / Allocation / Notebook allow TW, indices, FX, and Yahoo series, while still blocking options
    for (const kind of ["signal", "allocation", "notebook"] as const) {
      expect(Data.isQuantSelectableInstrument(twListed, kind)).toBe(true);
      expect(Data.isQuantSelectableInstrument(twIdx, kind)).toBe(true);
      expect(Data.isQuantSelectableInstrument(spx, kind)).toBe(true);
      expect(Data.isQuantSelectableInstrument(yahooFx, kind)).toBe(true);
      expect(Data.isQuantSelectableInstrument(yahooFut, kind)).toBe(true);
      expect(Data.isQuantSelectableInstrument({...swap, marketType: "option"}, kind)).toBe(false);
    }

    // Direct inferMarketRuleKey / inferEquityKey checks for TWSE (.TW), TPEx (.TWO), and TW indices
    expect(inferMarketRuleKey({ venueId: "TW", symbol: "2330.TW", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBe("TW");
    expect(inferMarketRuleKey({ venueId: "TW", symbol: "6488.TWO", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBe("TW");
    expect(inferMarketRuleKey({ venueId: "", symbol: "2330.TW", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBe("TW");
    expect(inferMarketRuleKey({ venueId: "", symbol: "6488.TWO", marketType: "spot", assetClass: "fund", identityVersion: 2 })).toBe("TW");
    expect(inferMarketRuleKey({ venueId: "TW", symbol: "^TWII", marketType: "spot", assetClass: "index", identityVersion: 2 })).toBeNull();
    expect(inferMarketRuleKey({ venueId: "TW", symbol: "^TPEX", marketType: "spot", assetClass: "index", identityVersion: 2 })).toBeNull();
    // Venue-prefixed index symbols (e.g. TW:^TWII, US:^GSPC) strip venue prefix before '^' index check (parity with Python capabilities.py)
    expect(inferMarketRuleKey({ venueId: "TW", symbol: "TW:^TWII", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBeNull();
    expect(inferMarketRuleKey({ venueId: "US", symbol: "US:^GSPC", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBeNull();
    expect(inferMarketRuleKey({ venueId: "HK", displaySymbol: "HK:^HSI", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBeNull();
  });

  it("strips stale list/index/universe and source/extras keys when withSymbol adds a symbol", () => {
    const aapl = { instrumentId: "vi2_aapl", symbol: "AAPL", displaySymbol: "AAPL", venueId: "US", assetClass: "equity", marketType: "spot" } as never;
    const next = Data.withSymbol({
      list: "list_1",
      listId: "list_1",
      index: { instrument: INDEX_INSTRUMENT },
      universe: "code",
      source: "okx",
      depthConflictResolution: "use_deeper_free_source",
      autoFillTicks: true,
      extras: ["open_interest"],
    } as never, aapl) as Record<string, unknown>;
    expect(next.symbols).toHaveLength(1);
    expect(next.list).toBeUndefined();
    expect(next.listId).toBeUndefined();
    expect(next.index).toBeUndefined();
    expect(next.universe).toBeUndefined();
    expect(next.source).toBeNull();
    expect(next.depthConflictResolution).toBeNull();
    expect(next.autoFillTicks).toBeNull();
    expect(next.extras).toBeNull();
  });

  it("filters verified timeframes and extra series from Market coverage (including isolated sub-minute 1s..30s)", () => {
    const row = (extra: object) => ({
      capability: "ohlcv", source: { sourceId: "okx", name: "OKX" }, local: null,
      available: { periods: ["1m", "1d"], earliest: null, live: true }, status: "not_stored", ...extra,
    });
    expect(Data.verifiedTimeframes([row({})] as never)).toEqual(["1m", "2m", "5m", "10m", "15m", "20m", "30m", "1h", "4h", "6h", "8h", "12h", "1d"]);
    expect(Data.verifiedTimeframes([row({ available: { periods: ["1h"] } })] as never)).toEqual(["1h", "4h", "6h", "8h", "12h"]);
    expect(Data.verifiedTimeframes([row({ available: { periods: ["1d"] } })] as never)).toEqual(["1d"]);
    expect(Data.verifiedTimeframes([row({ available: { periods: [] } })] as never)).toEqual([]);
    expect(Data.verifiedTimeframes([row({ capability: "funding_rate" })] as never)).toEqual([]);
    expect("fillChoices" in Data).toBe(false);

    // Sub-minute 1s aggregates to 5s/10s/15s/30s ONLY (strictly isolated from >= 1m)
    expect(Data.verifiedTimeframes([row({ available: { periods: ["1s"] } })] as never, true)).toEqual(["1s", "5s", "10s", "15s", "30s"]);
    // 1m NEVER synthesizes sub-minute 1s..30s
    expect(Data.verifiedTimeframes([row({ available: { periods: ["1m"] } })] as never, true)).toEqual(["1m", "2m", "5m", "10m", "15m", "20m", "30m", "1h", "4h", "6h", "8h", "12h"]);
    // Derived series parsing/formatting & interval names
    expect(Data.parseDerivedSeriesInput("fred:DGS10, coinmetrics:MVRV; bad")).toEqual([
      { provider: "fred", key: "DGS10" },
      { provider: "coinmetrics", key: "MVRV" },
    ]);
    expect(Data.formatDerivedSeriesInput([{ provider: "fred", key: "DGS10" }])).toBe("fred:DGS10");
    expect(Data.intervalName("1s")).toBe("1s");
    expect(Data.intervalName("quotes")).toBe("Quote ticks");
    expect(Data.intervalName("trades")).toBe("Trade ticks");

    const rows = [row({}), row({ capability: "funding_rate" }), row({ capability: "mark_price", source: null })] as never;
    expect(Data.extraSeriesOf(rows)).toEqual(["Funding rate"]);
    expect(Data.extraSeriesOf([row({ capability: "open_interest", source: null, local: {} })] as never)).toEqual(["Open interest"]);

    // Live-snapshot-only quotes (no periods/earliest/local) must NOT enable historical quote ticks
    expect(Data.verifiedEventModes([
      row({ capability: "quotes", source: { sourceId: "yfinance" }, local: null, available: { periods: [], earliest: null, live: "delayed" } }),
    ] as never)).toEqual({ quotes: false, trades: false });
    expect(Data.verifiedEventModes([
      row({ capability: "quotes", source: { sourceId: "dukascopy" }, local: null, available: { periods: [], earliest: "2003-05-05", live: "realtime" } }),
      row({ capability: "trades", source: { sourceId: "binance" }, local: null, available: { periods: [], earliest: "2020-01-01", live: "realtime" } }),
    ] as never)).toEqual({ quotes: true, trades: true });
  });

  it("preserves Market's exchange earliestDate in historyBoundary", () => {
    expect(Data.historyBoundary("other_error", {})).toBeNull();
    const boundary = Data.historyBoundary("history_unavailable", {
      earliestAt: Date.parse("2024-01-02T05:00:00Z"),
      earliestDate: "2024-01-02",
      reason: "History begins here.",
    });
    expect(boundary).toEqual({
      earliestAt: Date.parse("2024-01-02T05:00:00Z"),
      earliestDate: "2024-01-02",
      reason: "History begins here.",
    });
  });

  it("serializes rapid saves in turn and continues after a failed save", async () => {
    let stored: string[] = [];
    const answers: Array<() => void> = [];
    const save = Data.savesInTurn<string[]>(next => new Promise<void>(done => answers.push(() => { stored = next; done(); })), vi.fn());
    let latest: string[] = [];
    for (const symbol of ["SPY", "QQQ", "TLT", "GLD"]) { latest = [...latest, symbol]; save(latest); }
    for (let step = 0; step < 4; step += 1) {
      await new Promise(done => setTimeout(done, 0));
      expect(answers).toHaveLength(step + 1);
      answers[step]();
    }
    await new Promise(done => setTimeout(done, 0));
    expect(stored).toEqual(["SPY", "QQQ", "TLT", "GLD"]);

    const failed = vi.fn();
    const seen: number[] = [];
    const recovering = Data.savesInTurn<number>(next => next === 1 ? Promise.reject(new Error("no")) : (seen.push(next), Promise.resolve()), failed);
    recovering(1);
    recovering(2);
    await new Promise(done => setTimeout(done, 0));
    expect(failed).toHaveBeenCalledTimes(1);
    expect(seen).toEqual([2]);
  });

  it("alignRunUpdatesForCapabilities resets disabled intrabar modes and avoids spurious tickKind writes in ohlc mode", () => {
    const spyCaps = {
      eventModes: [{ id: "bars", enabled: true, reason: null }, { id: "quotes", enabled: false, reason: "No" }, { id: "trades", enabled: false, reason: "No" }],
      intrabarModes: [{ id: "ohlc", enabled: true, reason: null }, { id: "magnifier", enabled: true, reason: null }, { id: "tick", enabled: false, reason: "No ticks" }],
      marketEventModes: { quotes: false, trades: false },
    } as never;
    // Switching from FX (intrabar="tick") to US:SPY (tick disabled, magnifier enabled) MUST reset intrabar to "ohlc"
    expect(Data.alignRunUpdatesForCapabilities("bars", spyCaps, "tick")).toMatchObject({ intrabar: "ohlc" });
    // Switching while already in ohlc mode emits nothing
    expect(Data.alignRunUpdatesForCapabilities("bars", spyCaps, "ohlc")).toBeUndefined();

    const perpCaps = {
      eventModes: [{ id: "bars", enabled: true, reason: null }, { id: "quotes", enabled: false, reason: "No" }, { id: "trades", enabled: true, reason: null }],
      intrabarModes: [{ id: "ohlc", enabled: true, reason: null }, { id: "magnifier", enabled: true, reason: null }, { id: "tick", enabled: true, reason: null }],
      marketEventModes: { quotes: false, trades: true },
    } as never;
    // In ohlc mode, switching to perp must NOT write tickKind
    expect(Data.alignRunUpdatesForCapabilities("bars", perpCaps, "ohlc")).toBeUndefined();
    // In intrabar="tick" mode, switching from quotes-only FX to trades-only perp aligns tickKind="trades"
    expect(Data.alignRunUpdatesForCapabilities("bars", perpCaps, "tick")).toEqual({ tickKind: "trades" });
  });

  it("stripLiquidationsForTickMode strips liquidations on tick and intrabar=tick modes only", () => {
    const baseData = {
      symbols: ["binance:BTC/USDT:USDT"],
      timeframe: "1h",
      since: "2024-01-01",
      until: "latest",
      extras: ["open_interest", "liquidations"],
      freezeId: "frz_1",
    } as unknown as Parameters<typeof stripLiquidationsForTickMode>[0];

    expect(stripLiquidationsForTickMode(baseData, { eventMode: "bars", intrabar: "ohlc" })).toBeNull();
    expect(stripLiquidationsForTickMode(baseData, { eventMode: "bars", intrabar: "magnifier" })).toBeNull();
    expect(stripLiquidationsForTickMode(baseData, { eventMode: "trades" })).toMatchObject({
      extras: ["open_interest"],
      freezeId: null,
    });
    expect(stripLiquidationsForTickMode(baseData, { eventMode: "quotes" })).toMatchObject({
      extras: ["open_interest"],
      freezeId: null,
    });
    expect(stripLiquidationsForTickMode(baseData, { eventMode: "bars", intrabar: "tick" })).toMatchObject({
      extras: ["open_interest"],
      freezeId: null,
    });

    const onlyLiq = { ...baseData, extras: ["liquidations"] } as unknown as Parameters<typeof stripLiquidationsForTickMode>[0];
    expect(stripLiquidationsForTickMode(onlyLiq, { eventMode: "bars", intrabar: "tick" })).toMatchObject({
      extras: null,
      freezeId: null,
    });
  });
});
