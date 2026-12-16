import { describe, expect, it, vi } from "vitest";
import * as Data from "./DataSettings";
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

  it("unblocks FX:XAUUSD and FX:XAGUSD precious metals", () => {
    expect(Data.isQuantSelectableInstrument({ venueId: "FX", marketType: "spot", assetClass: "precious_metal", identityVersion: 2 })).toBe(true);
    expect(Data.isQuantSelectableInstrument({ venueId: "US", marketType: "spot", assetClass: "equity", identityVersion: 2 })).toBe(true);
    const swap = {venueId: "OKX", marketType: "swap", assetClass: "crypto", identityVersion: 2,
      contractOrientation: "linear", quote: "USDT", settle: "USDT", contractSize: "1"} as const;
    expect(Data.isQuantSelectableInstrument(swap)).toBe(true);
    expect(Data.isQuantSelectableInstrument({...swap, contractOrientation: "inverse"})).toBe(false);
    expect(Data.isQuantSelectableInstrument({...swap, marketType: "future"})).toBe(false);
    expect(Data.isQuantSelectableInstrument({...swap, marketType: "cfd"})).toBe(false);
  });

  it("strips stale list/index/universe keys when withSymbol adds a symbol", () => {
    const aapl = { instrumentId: "vi2_aapl", symbol: "AAPL", displaySymbol: "AAPL", venueId: "US", assetClass: "equity" } as never;
    const next = Data.withSymbol({ list: "list_1", listId: "list_1", index: { instrument: INDEX_INSTRUMENT }, universe: "code" } as never, aapl);
    expect(next.symbols).toHaveLength(1);
    expect(next.list).toBeUndefined();
    expect(next.listId).toBeUndefined();
    expect(next.index).toBeUndefined();
    expect(next.universe).toBeUndefined();
  });

  it("filters verified timeframes and extra series from Market coverage (no fillChoices bar magnifier)", () => {
    const row = (extra: object) => ({
      capability: "ohlcv", source: { sourceId: "okx", name: "OKX" }, local: null,
      available: { periods: ["1m", "1d"], earliest: null, live: true }, status: "not_stored", ...extra,
    });
    expect(Data.verifiedTimeframes([row({})] as never)).toEqual(["1m", "5m", "15m", "30m", "1h", "4h", "1d"]);
    expect(Data.verifiedTimeframes([row({ available: { periods: ["1h"] } })] as never)).toEqual(["1h", "4h"]);
    expect(Data.verifiedTimeframes([row({ available: { periods: ["1d"] } })] as never)).toEqual(["1d"]);
    expect(Data.verifiedTimeframes([row({ available: { periods: [] } })] as never)).toEqual([]);
    expect(Data.verifiedTimeframes([row({ capability: "funding_rate" })] as never)).toEqual([]);
    expect("fillChoices" in Data).toBe(false);

    const rows = [row({}), row({ capability: "funding_rate" }), row({ capability: "mark_price", source: null })] as never;
    expect(Data.extraSeriesOf(rows)).toEqual(["Funding rate"]);
    expect(Data.extraSeriesOf([row({ capability: "open_interest", source: null, local: {} })] as never)).toEqual(["Open interest"]);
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
});
