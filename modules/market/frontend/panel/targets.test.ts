import { describe, expect, it } from "vitest";
import { initialMarketRoute, parseMarketTarget } from "./targets";
import { tradingDay } from "@talyx/vocab";

describe("Market main panel targets and v0.2.282 initialState compatibility", () => {
  it("routes watchlist, screen, source, data, and job targets", () => {
    expect(parseMarketTarget("watchlist:wl-1")).toEqual({ tab: "watchlists", watchlistId: "wl-1" });
    expect(parseMarketTarget("watchlist:")).toEqual({ tab: "watchlists", watchlistId: null });
    expect(parseMarketTarget("screen:sc-42")).toEqual({ tab: "screener", screenId: "sc-42" });
    expect(parseMarketTarget("screen:")).toEqual({ tab: "screener", screenId: null });
    expect(parseMarketTarget("source:alpaca")).toEqual({ tab: "sources", sourceId: "alpaca" });
    expect(parseMarketTarget("data:AAPL")).toEqual({ tab: "library" });
    expect(parseMarketTarget("job:job_1")).toEqual({ tab: "library", jobId: "job_1" });
    expect(parseMarketTarget("unknown:foo")).toBeNull();
  });

  it("handles v0.2.282 legacy initialState shapes without throwing", () => {
    expect(initialMarketRoute(undefined)).toEqual({ tab: "library" });
    expect(initialMarketRoute(null)).toEqual({ tab: "library" });
    expect(initialMarketRoute({})).toEqual({ tab: "library" });
    expect(initialMarketRoute({ place: "us", show: "all", query: "AAPL" })).toEqual({ tab: "library" });
    expect(initialMarketRoute({ objectId: "watchlist:wl-9" })).toEqual({ tab: "watchlists", watchlistId: "wl-9" });
    expect(initialMarketRoute({ objectId: "screen:sc-9" })).toEqual({ tab: "screener", screenId: "sc-9" });
    expect(initialMarketRoute({ objectId: "source:yfinance" })).toEqual({ tab: "sources", sourceId: "yfinance" });
  });
});

describe("vocabulary TS tradingDay conversion", () => {
  it("maps America/New_York 17:00 cut on DST Sunday 18:00 to Monday and night session to next day", () => {
    // 2026-03-08 22:00 UTC = 2026-03-08 18:00 EDT -> Monday 2026-03-09
    expect(tradingDay(Date.UTC(2026, 2, 8, 22, 0, 0), "America/New_York", "17:00")).toBe("2026-03-09");
    // 2026-03-08 20:59 UTC = 2026-03-08 16:59 EDT -> Sunday 2026-03-08
    expect(tradingDay(Date.UTC(2026, 2, 8, 20, 59, 0), "America/New_York", "17:00")).toBe("2026-03-08");
    // 2026-05-05 13:00 UTC = 2026-05-05 21:00 Asia/Shanghai -> 2026-05-06
    expect(tradingDay(Date.UTC(2026, 4, 5, 13, 0, 0), "Asia/Shanghai", "21:00")).toBe("2026-05-06");
  });
});
