import { describe, expect, it } from "vitest";
import { parseTarget } from "./module";

describe("Chart target parser", () => {
  it("parses instrument targets with timeframe, price basis, date (either order), and importId", () => {
    expect(parseTarget("instrument:vi1_abc/1h;basis=mark@2026-03-09")).toEqual({
      instrumentId: "vi1_abc",
      timeframe: "1h",
      priceBasis: "mark",
      date: "2026-03-09",
    });
    expect(parseTarget("instrument:vi1_abc/15m@2026-05-01;basis=index;import=imp-1")).toEqual({
      instrumentId: "vi1_abc",
      timeframe: "15m",
      priceBasis: "index",
      importId: "imp-1",
      date: "2026-05-01",
    });
    expect(parseTarget("instrument:vi1_abc")).toEqual({
      instrumentId: "vi1_abc",
      timeframe: undefined,
      date: undefined,
    });
  });

  it("parses instrument symbols containing slashes with and without trailing timeframe or basis", () => {
    expect(parseTarget("instrument:binance:BTC/USDT")).toEqual({
      instrumentId: "binance:BTC/USDT",
      timeframe: undefined,
      date: undefined,
    });
    expect(parseTarget("instrument:binance:BTC/USDT:USDT;basis=mark")).toEqual({
      instrumentId: "binance:BTC/USDT:USDT",
      timeframe: undefined,
      date: undefined,
      priceBasis: "mark",
    });
    expect(parseTarget("instrument:binance:BTC/USDT/15m")).toEqual({
      instrumentId: "binance:BTC/USDT",
      timeframe: "15m",
      date: undefined,
    });
    expect(parseTarget("instrument:binance:BTC/USDT:USDT/1h@2026-10-30;basis=mark")).toEqual({
      instrumentId: "binance:BTC/USDT:USDT",
      timeframe: "1h",
      date: "2026-10-30",
      priceBasis: "mark",
    });
  });

  it("rejects non-instrument or invalid targets cleanly", () => {
    expect(parseTarget("watchlist:wl-123")).toBeNull();
    expect(parseTarget("screen:sc-456")).toBeNull();
    expect(parseTarget("instrument:vi1_abc;basis=bogus")).toBeNull();
    expect(parseTarget(null)).toBeNull();
  });
});
