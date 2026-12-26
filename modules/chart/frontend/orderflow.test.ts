/* Frontend unit tests for Chart order flow, capability-driven visibility, DOM ladder,
   event marks, workspace lock/sync fixes, and watchlist reconnect. */
import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { post } from "./api";
import { DomController } from "./chart/domController";
import { isFootprintSupportedForInstrument } from "./chart/footprintController";
import { isChartWatchlistEligible, MAX_CHART_WATCHLIST_MEMBERS, watchlistMemberCount } from "./rail/watchlists";
import {
  ensureInstrumentCapabilities,
  parseCoverageCapabilities,
  resetCapabilitiesCache,
} from "./chart/capabilities";
import {
  extractOrderBookColumns,
  findUncoveredVisibleGap,
  footprintWindowBudget,
  inferFootprintPriceStep,
  isInEmptyRanges,
  mergeEmptyRanges,
  OrderFlowController,
} from "./chart/orderFlowController";
import {
  aggregateFootprintBar,
  computeAutoFootprintStep,
  computeFootprintColumnLayout,
  computeValueArea,
  fmtCompactQty,
  FootprintPrimitive,
  HeatmapPrimitive,
  isPartialHistoricalFootprintBar,
  MAX_HEATMAP_SNAPSHOTS,
  MIN_FOOTPRINT_SPACING,
  resolveFootprintCandleRange,
  type FootprintBarData,
} from "./engine/orderFlowPrimitives";
import { resolveVisibleFootprintBaseStep } from "./engine/footprintPrimitive";
import { buildHeatmapColumns } from "./engine/heatmapPrimitive";
import {
  computeAnchoredRange,
  computeWheelRange,
  FOOTPRINT_DEFAULT_SPACING,
  FOOTPRINT_MIN_INITIAL_SPACING,
  footprintInitialSpacing,
  type ChartView,
} from "./engine/ChartView";
import { chartColorsWith } from "./engine/theme";
import { TimeMap, logicalToX } from "./engine/timeMap";
import {
  bucketEventsToBars,
  clusterVisibleBadges,
  isMacroEventsEnabled,
  macroProviderMatchesLanguage,
  relevantEconomiesForInstrument,
  type ChartEventItem,
  type StandingBadge,
} from "./engine/eventMarksPrimitive";
import {
  eventProviderLabel,
  fmtYoY,
  formatEarningsTitle,
  formatEventDateTime,
  hasEventReport,
  nonEmptyEventField,
  shouldShowEventSummary,
} from "./chart/EventMarks";
import { buildLadderRows, computeDomLevelsForHeight } from "./rail/DomPanel";
import { formatConditionSourceLabel } from "./panel/conditions";
import { initialLayout, parseTarget } from "./module";
import { DEFAULT_FAVORITES, store, switchSymbol, toggleChartLock, watchWorkspace, type ChartEntry, type Layout } from "./store";
import { ChartFeed } from "./feed";
import type { ChartDocument, ChartState, Watchlist } from "./wire";

function fakeWatchlist(id: string, count: number): Watchlist {
  return {
    id,
    name: `WL-${count}`,
    revision: 1,
    sections: [{
      id: "s1",
      name: "",
      members: Array.from({ length: count }, (_, i) => ({
        instrument: {
          identityVersion: 1,
          instrumentId: `vi1_${id}_${i}`,
          venueId: "binance",
          symbol: `SYM${i}USDT`,
          displaySymbol: `SYM${i}/USDT`,
          marketType: "spot",
          assetClass: "crypto",
          calendarId: "24_7",
          adjustmentEligible: false,
        },
      })),
    }],
  };
}

describe("Chart order flow & v0.3.0 rework frontend", () => {
  it("times out hung /charts/save requests cleanly instead of deadlocking", async () => {
    let aborted = false;
    const ctx = {
      routes: {
        fetch: (_path: string, init?: RequestInit) => new Promise<Response>(() => {
          init?.signal?.addEventListener("abort", () => { aborted = true; });
        }),
      },
    } as unknown as ModuleContext;

    const start = Date.now();
    await expect(post(ctx, "/charts/save", { charts: [] }, { timeoutMs: 40 })).rejects.toMatchObject({
      code: "timeout",
    });
    expect(Date.now() - start).toBeLessThan(500);
    expect(aborted).toBe(true);
  });

  it("hides watchlists with > 200 members while keeping <= 200 eligible", () => {
    expect(MAX_CHART_WATCHLIST_MEMBERS).toBe(200);
    const wl200 = fakeWatchlist("a", 200);
    const wl201 = fakeWatchlist("b", 201);
    expect(watchlistMemberCount(wl200)).toBe(200);
    expect(watchlistMemberCount(wl201)).toBe(201);
    expect(isChartWatchlistEligible(wl200)).toBe(true);
    expect(isChartWatchlistEligible(wl201)).toBe(false);
  });

  it("derives Footprint, Heatmap, and DOM visibility from market.read_coverage with caching", async () => {
    resetCapabilitiesCache();
    const cryptoTable = {
      columns: [
        { name: "data", unit: null },
        { name: "source", unit: null },
        { name: "local", unit: null },
        { name: "available", unit: null },
      ],
      rows: [
        ["bars", { id: "binance" }, null, { periods: ["1m", "1d"], live: "live" }],
        ["trades", { id: "binance" }, null, { periods: ["1m"], live: "live" }],
        ["order_book", { id: "binance" }, null, { periods: ["1m"], live: "live" }],
      ],
      total: 3,
      nextCursor: null,
      meta: [],
    };
    expect(parseCoverageCapabilities(cryptoTable)).toMatchObject({
      trades: true,
      orderBook: true,
      liveOrderBook: true,
      loaded: true,
    });

    const hkTable = {
      columns: [
        { name: "data", unit: null },
        { name: "source", unit: null },
        { name: "local", unit: null },
        { name: "available", unit: null },
      ],
      rows: [["bars", { id: "eastmoney" }, null, { periods: ["1d"], live: "live" }]],
      total: 1,
      nextCursor: null,
      meta: [],
    };
    expect(parseCoverageCapabilities(hkTable)).toMatchObject({
      trades: false,
      orderBook: false,
      liveOrderBook: false,
      loaded: true,
    });

    // Historical-only Databento order_book (live: "none") allows Heatmap but disables live DOM
    const histObTable = {
      columns: [
        { name: "data", unit: null },
        { name: "source", unit: null },
        { name: "local", unit: null },
        { name: "available", unit: null },
      ],
      rows: [
        ["trades", { id: "databento" }, null, { periods: ["1m"], earliest: "2024-01-01", live: "none" }],
        ["order_book", { id: "databento" }, null, { periods: ["1m"], earliest: "2024-01-01", live: "none" }],
      ],
      total: 2,
      nextCursor: null,
      meta: [],
    };
    expect(parseCoverageCapabilities(histObTable)).toMatchObject({
      trades: true,
      orderBook: true,
      liveOrderBook: false,
      loaded: true,
    });

    // Deduplicates concurrent & repeated read_coverage calls per instrumentId
    const call = vi.fn(async () => cryptoTable);
    const ctx = { actions: { call } } as unknown as ModuleContext;
    const [a, b] = await Promise.all([
      ensureInstrumentCapabilities(ctx, "vi1_btc"),
      ensureInstrumentCapabilities(ctx, "vi1_btc"),
    ]);
    const c = await ensureInstrumentCapabilities(ctx, "vi1_btc");
    expect(call).toHaveBeenCalledTimes(1);
    expect(a.trades && b.orderBook && c.liveOrderBook).toBe(true);
    resetCapabilitiesCache();
  });

  it("Scheme A: buckets D/S/E + 3-star M on both daily and intraday while dropping filings/news and low-importance macro", () => {
    const t0 = Date.parse("2026-10-28T00:00:00Z");
    const t1 = Date.parse("2026-10-29T00:00:00Z");
    const t2 = Date.parse("2026-10-30T00:00:00Z");
    const barTimes = [t0, t1, t2];
    const barCloseTimes = [t0 + 86_400_000, t1 + 86_400_000, t2 + 86_400_000];
    const events: ChartEventItem[] = [
      { id: "e1", kind: "action", mark: "D", provider: "t", title: "Div", summary: "", time: "2026-10-28T09:30:00Z", importance: 2, instrumentId: "inst-a" },
      { id: "e2", kind: "action", mark: "S", provider: "t", title: "Split", summary: "", time: "2026-10-29T09:30:00Z", importance: 2, instrumentId: "inst-a" },
      { id: "e3", kind: "earnings", mark: "E", provider: "t", title: "Q3", summary: "", time: "2026-10-30T14:00:00Z", importance: 2, instrumentId: "inst-a" },
      { id: "e3_other", kind: "earnings", mark: "E", provider: "t", title: "Other", summary: "", time: "2026-10-28T14:00:00Z", importance: 3, instrumentId: "inst-b" },
      { id: "e3_unbound", kind: "earnings", mark: "E", provider: "t", title: "Unbound", summary: "", time: "2026-10-28T14:00:00Z", importance: 3, instrumentId: null },
      { id: "e4", kind: "filing", mark: "F", provider: "sec", title: "10-Q", summary: "", time: "2026-10-30T15:00:00Z", importance: 3, instrumentId: "inst-a" },
      { id: "e5", kind: "news", mark: "N", provider: "wire", title: "Beat", summary: "", time: "2026-10-30T16:00:00Z", importance: 3, instrumentId: "inst-a" },
      { id: "e6", kind: "macro", mark: "M", provider: "forexfactory", title: "US CPI", summary: "", time: "2026-10-30T12:30:00Z", importance: 3, details: { currency: "USD" } },
      { id: "e6_zh", kind: "macro", mark: "M", provider: "wscn_calendar", title: "美国CPI", summary: "", time: "2026-10-30T12:30:00Z", importance: 3, details: { country: "US" } },
      { id: "e6_au", kind: "macro", mark: "M", provider: "forexfactory", title: "RBA Rate", summary: "", time: "2026-10-30T12:30:00Z", importance: 3, details: { currency: "AUD" } },
      { id: "e7", kind: "macro", mark: "M", provider: "forexfactory", title: "Minor", summary: "", time: "2026-10-30T12:35:00Z", importance: 2, details: { currency: "USD" } },
    ];

    const usCtx = { instrumentId: "inst-a", venueId: "US", assetClass: "equity", calendarId: "XNYS", lang: "en" };
    // Equities default to D / S / E only (macro M is off by default unless explicitly enabled).
    const equityDefault = bucketEventsToBars(events, barTimes, barCloseTimes, undefined, usCtx);
    expect(equityDefault.standing.map(b => b.mark).sort()).toEqual(["D", "E", "S"]);
    expect(equityDefault.standing.find(b => b.mark === "E")?.events.map(e => e.id)).toEqual(["e3"]);

    // Explicitly enabling macro on equity shows US 3-star macro from English source (drops AUD, wscn_calendar, 2-star)
    const all = bucketEventsToBars(events, barTimes, barCloseTimes, { macro: true }, usCtx);
    expect(all.standing.map(b => b.mark).sort()).toEqual(["D", "E", "M", "S"]);
    expect(all.standing.find(b => b.mark === "M")?.events.map(e => e.id)).toEqual(["e6"]);

    // In zh-CN, only wscn_calendar US macro is kept (drops forexfactory)
    const zhRes = bucketEventsToBars(events, barTimes, barCloseTimes, { macro: true }, { ...usCtx, lang: "zh-CN" });
    expect(zhRes.standing.find(b => b.mark === "M")?.events.map(e => e.id)).toEqual(["e6_zh"]);

    expect([...relevantEconomiesForInstrument({ venueId: "CN", calendarId: "XSHG" })].sort()).toEqual(["CN", "US"]);
    expect([...relevantEconomiesForInstrument({ venueId: "HK", calendarId: "XHKG" })].sort()).toEqual(["CN", "HK", "US"]);
    expect([...relevantEconomiesForInstrument({ venueId: "TW", calendarId: "XTAI", currency: "TWD" })].sort()).toEqual(["TW", "US"]);
    expect([...relevantEconomiesForInstrument({ calendarId: "ROCO" })].sort()).toEqual(["TW", "US"]);
    expect([...relevantEconomiesForInstrument({ assetClass: "fx", base: "EUR", quote: "USD" })].sort()).toEqual(["EU", "US"]);
    const twMacroEvents: ChartEventItem[] = [
      { id: "tw_cpi", kind: "macro", mark: "M", provider: "wscn_calendar", title: "台湾 CPI", summary: "", time: "2026-10-30T12:00:00Z", importance: 3, details: { country: "台湾", currency: "TWD" } },
      { id: "tw_gdp", kind: "macro", mark: "M", provider: "wscn_calendar", title: "中国台湾 GDP", summary: "", time: "2026-10-30T12:00:00Z", importance: 3, details: { country: "中国台湾" } },
      { id: "jp_cpi", kind: "macro", mark: "M", provider: "wscn_calendar", title: "日本 CPI", summary: "", time: "2026-10-30T12:00:00Z", importance: 3, details: { country: "日本", currency: "JPY" } },
    ];
    const twBucketed = bucketEventsToBars(
      twMacroEvents,
      barTimes,
      barCloseTimes,
      { macro: true },
      { instrumentId: "inst-2330", venueId: "TW", calendarId: "XTAI", currency: "TWD", lang: "zh-CN", nowMs: Date.parse("2026-10-30T00:00:00Z") },
    );
    expect(twBucketed.standing.find(b => b.mark === "M")?.events.map(e => e.id).sort()).toEqual(["tw_cpi", "tw_gdp"]);
    expect(macroProviderMatchesLanguage("wscn_calendar", "zh-CN")).toBe(true);
    expect(macroProviderMatchesLanguage("WallstreetCN", "zh-CN")).toBe(true);
    expect(macroProviderMatchesLanguage("华尔街见闻", "zh-CN")).toBe(true);
    expect(macroProviderMatchesLanguage("forexfactory", "zh-CN")).toBe(false);
    expect(macroProviderMatchesLanguage("ForexFactory", "zh-CN")).toBe(false);
    expect(macroProviderMatchesLanguage("forexfactory", "en")).toBe(true);
    expect(macroProviderMatchesLanguage("wscn_calendar", "en")).toBe(false);
    expect(macroProviderMatchesLanguage("WallstreetCN", "en")).toBe(false);
    expect(macroProviderMatchesLanguage("华尔街见闻", "en")).toBe(false);

    // #11 #8: Eurozone member country codes (DE/FR) & EUR normalize to EU on EUR/USD charts
    const eurusdCtx = { instrumentId: "inst-fx", assetClass: "fx", base: "EUR", quote: "USD", lang: "en" };
    const euEvents: ChartEventItem[] = [
      { id: "de_cpi", kind: "macro", mark: "M", provider: "ForexFactory", title: "German CPI", summary: "", time: "2026-10-30T12:00:00Z", importance: 3, details: { country: "DE", currency: "EUR" } },
      { id: "fr_gdp", kind: "macro", mark: "M", provider: "ForexFactory", title: "France GDP", summary: "", time: "2026-10-30T12:00:00Z", importance: 3, details: { country: "FR" } },
      { id: "wscn_eu", kind: "macro", mark: "M", provider: "WallstreetCN", title: "欧元区CPI", summary: "", time: "2026-10-30T12:00:00Z", importance: 3, details: { country: "德国" } },
    ];
    const euEn = bucketEventsToBars(euEvents, barTimes, barCloseTimes, undefined, eurusdCtx);
    expect(euEn.standing.find(b => b.mark === "M")?.events.map(e => e.id).sort()).toEqual(["de_cpi", "fr_gdp"]);
    const euZh = bucketEventsToBars(euEvents, barTimes, barCloseTimes, undefined, { ...eurusdCtx, lang: "zh-CN" });
    expect(euZh.standing.find(b => b.mark === "M")?.events.map(e => e.id)).toEqual(["wscn_eu"]);

    // #11 #7: intraday pre-market / lunch-break events snap forward to next bar; 1D last bar retains post-market earnings
    const friCloseBar = Date.parse("2026-10-30T19:55:00Z"); // Fri 15:55-16:00 EDT
    const monOpenBar = Date.parse("2026-11-02T14:30:00Z");  // Mon 09:30-09:35 EST
    const intradayRes = bucketEventsToBars(
      [
        { id: "pre_cpi", kind: "macro", mark: "M", provider: "ForexFactory", title: "CPI", summary: "", time: "2026-11-02T13:30:00Z", importance: 3, details: { currency: "USD" } },
        { id: "pre_div", kind: "action", mark: "D", provider: "t", title: "Div", summary: "", time: "2026-11-02T05:00:00Z", importance: 2, instrumentId: "inst-a" },
      ],
      [friCloseBar, monOpenBar],
      [friCloseBar + 300_000, monOpenBar + 300_000],
      { macro: true },
      { ...usCtx, timeframe: "5m" },
    );
    expect(intradayRes.standing.map(b => b.mark).sort()).toEqual(["D", "M"]);
    expect(intradayRes.standing.every(b => b.barTime === monOpenBar)).toBe(true);

    const dayOpen = Date.parse("2026-10-30T13:30:00Z");  // 09:30 EDT
    const dayClose = Date.parse("2026-10-30T20:00:00Z"); // 16:00 EDT
    const postMarketRes = bucketEventsToBars(
      [{ id: "after_hrs_e", kind: "earnings", mark: "E", provider: "t", title: "AAPL Q4", summary: "", time: "2026-10-30T20:30:00Z", importance: 2, instrumentId: "inst-a" }],
      [dayOpen],
      [dayClose],
      undefined,
      usCtx,
    );
    expect(postMarketRes.standing.find(b => b.mark === "E")?.barTime).toBe(dayOpen);

    const noMacro = bucketEventsToBars(events, barTimes, barCloseTimes, { macro: false }, usCtx);
    expect(noMacro.standing.map(b => b.mark).sort()).toEqual(["D", "E", "S"]);

    const disabled = bucketEventsToBars(events, barTimes, barCloseTimes, { enabled: false }, usCtx);
    expect(disabled.standing).toEqual([]);
  });

  it("EventMarks card helpers eliminate literal null, duplicate title/summary, duplicate earnings period, and raw provider slugs", () => {
    expect(nonEmptyEventField(null)).toBeNull();
    expect(nonEmptyEventField(undefined)).toBeNull();
    expect(nonEmptyEventField("")).toBeNull();
    expect(nonEmptyEventField("  null  ")).toBeNull();
    expect(nonEmptyEventField("--")).toBeNull();
    expect(nonEmptyEventField("3.2%")).toBe("3.2%");

    expect(shouldShowEventSummary("US CPI YoY", "US CPI YoY")).toBe(false);
    expect(shouldShowEventSummary("US CPI YoY", "  us cpi yoy ")).toBe(false);
    expect(shouldShowEventSummary("US CPI YoY", "Headline inflation beat consensus.")).toBe(true);
    expect(shouldShowEventSummary("US CPI YoY", null)).toBe(false);

    expect(formatEarningsTitle("600519.SH Q3 Earnings Release", "Q3")).toBe("600519.SH Q3 Earnings Release");
    expect(formatEarningsTitle("AAPL (AAPL) 2026-09-30", "2026-09-30")).toBe("AAPL (AAPL) 2026-09-30");
    expect(formatEarningsTitle("AAPL Earnings", "Q3")).toBe("AAPL Earnings (Q3)");
    expect(formatEarningsTitle("AAPL Earnings", null)).toBe("AAPL Earnings");

    expect(eventProviderLabel("wscn_calendar")).not.toContain("_");
    expect(eventProviderLabel("forexfactory")).toBe("ForexFactory");
    expect(eventProviderLabel("sec_edgar")).toBe("SEC");
    expect(eventProviderLabel("sina_live")).not.toContain("_");
  });

  it("Footprint auto tick-step guarantees >= 14px readable cells, re-aggregates POC & imbalances, and caps memory", () => {
    // BTC 1D range: 20,000 span over 400px -> 50 $/px, baseStep = 5 -> needs >= 800 $/cell (16px)
    const step = computeAutoFootprintStep(5, 50, 16);
    expect(step / 50).toBeGreaterThanOrEqual(16);
    expect(step % 5).toBe(0);

    // Zoomed-in 1m: 0.05 $/px, baseStep = 5 -> keeps baseStep = 5
    expect(computeAutoFootprintStep(5, 0.05, 16)).toBe(5);

    // Aggregate fine levels into coarser auto step
    const fineBar: FootprintBarData = {
      time: 1_700_000_000_000,
      open: 100, high: 112, low: 100, close: 111,
      volume: 100, buyVolume: 75, sellVolume: 25, delta: 50,
      poc: 101, sideKind: "exchange", buyImbalanceRuns: [], sellImbalanceRuns: [],
      levels: [
        { price: 100, buyVolume: 2, sellVolume: 5, totalVolume: 7, delta: -3, buyImbalance: false, sellImbalance: false },
        { price: 101, buyVolume: 3, sellVolume: 5, totalVolume: 8, delta: -2, buyImbalance: false, sellImbalance: false },
        { price: 105, buyVolume: 20, sellVolume: 5, totalVolume: 25, delta: 15, buyImbalance: false, sellImbalance: false },
        { price: 106, buyVolume: 20, sellVolume: 5, totalVolume: 25, delta: 15, buyImbalance: false, sellImbalance: false },
        { price: 110, buyVolume: 30, sellVolume: 5, totalVolume: 35, delta: 25, buyImbalance: false, sellImbalance: false },
      ],
    };
    const agg = aggregateFootprintBar(fineBar, 5, 1, 3, 2);
    expect(agg.step).toBe(5);
    expect(agg.levels.map(l => l.price)).toEqual([100, 105, 110]);
    expect(agg.levels[1].buyVolume).toBe(40);
    expect(agg.levels[1].sellVolume).toBe(10);
    expect(agg.poc).toBe(105);
    expect(agg.levels[1].buyImbalance).toBe(true); // 40 >= 3 * 10
    expect(agg.levels[2].buyImbalance).toBe(true); // 30 >= 3 * 10
    expect(agg.buyImbalanceRuns).toEqual([{ fromPrice: 105, toPrice: 110, count: 2 }]);

    // Per-bar renderable tracking & capacity cap (never leaks liveBarTimes)
    const fp = new FootprintPrimitive(chartColorsWith(undefined), undefined, 5);
    const t0 = 1_700_000_000_000;
    for (let i = 0; i < 10; i++) {
      fp.upsertBar({ ...fineBar, time: t0 + i * 60_000 }, 5);
    }
    expect(fp.barCount()).toBe(5);
    expect(fp.liveBarCount()).toBe(5);
    expect(fp.renderableBarTimes().size).toBe(5);
    fp.clear();
    expect(fp.barCount()).toBe(0);
    expect(fp.renderableBarTimes().size).toBe(0);
  });

  it("Viewport anchoring caps right whitespace <= 15%, preserves footprint spacing, and finds uncovered intraday trade gaps", () => {
    const anchored = computeAnchoredRange(200, 1000, 6);
    expect(anchored).not.toBeNull();
    expect(anchored!.to).toBeGreaterThanOrEqual(199);
    expect(anchored!.rightMargin).toBeLessThanOrEqual(10);
    expect(anchored!.rightMargin / (anchored!.to - anchored!.from)).toBeLessThanOrEqual(0.15);

    const fpAnchored = computeAnchoredRange(200, 1000, FOOTPRINT_DEFAULT_SPACING);
    expect(fpAnchored).not.toBeNull();
    // Lightweight Charts computes barSpacing = width / (to - from + 1)
    expect(fpAnchored!.to - fpAnchored!.from + 1).toBeCloseTo(1000 / FOOTPRINT_DEFAULT_SPACING, 4);
    expect(fpAnchored!.rightMargin).toBeGreaterThanOrEqual(1);
    expect(fpAnchored!.rightMargin).toBeLessThanOrEqual(2);

    // #11 #9: when barCount < visibleBars (e.g. 1w/1M or newly listed stock), from clamps to 0 instead of pushing into future void
    const shortAnchored = computeAnchoredRange(30, 1000, 6);
    expect(shortAnchored).not.toBeNull();
    expect(shortAnchored!.from).toBe(0);
    expect(shortAnchored!.to).toBeLessThanOrEqual(39);
    expect(shortAnchored!.rightMargin / (shortAnchored!.to - shortAnchored!.from)).toBeLessThanOrEqual(0.15);

    // Intraday visible gap finder detects 19 uncovered bars when only latest live bar has trades
    const t0 = 1_700_000_000_000;
    const step = 60_000;
    const times = Array.from({ length: 20 }, (_, i) => t0 + i * step);
    const closes = times.map(t => t + step);
    const liveOnly = new Set([times[19]]);
    const gap = findUncoveredVisibleGap(times, closes, times[0], closes[19], t => liveOnly.has(t), step);
    expect(gap).not.toBeNull();
    expect(gap!.missingCount).toBe(19);
    expect(gap!.startMs).toBe(times[0]);
    expect(gap!.endMs).toBe(closes[18] - 1);
  });

  it("DOM formatting preserves fractional BTC quantities, scales levels to panel height, and Heatmap evicts liveTimes without leaking", () => {
    expect(fmtCompactQty(0)).toBe("0");
    expect(fmtCompactQty(0.0042)).toBe("0.0042");
    expect(fmtCompactQty(0.0004)).toBe("0.0004");
    expect(fmtCompactQty(0.00005)).toBe("0.00005");
    expect(fmtCompactQty(0.125)).toBe("0.125");
    expect(fmtCompactQty(12.5)).toBe("12.5");
    expect(fmtCompactQty(44_620_000)).toBe("44.6M");

    expect(computeDomLevelsForHeight(430)).toBe(10);
    expect(computeDomLevelsForHeight(910)).toBe(22);
    expect(computeDomLevelsForHeight(100)).toBe(8);

    const hm = new HeatmapPrimitive(chartColorsWith(undefined));
    const base = 1_700_000_000_000;
    for (let i = 0; i < MAX_HEATMAP_SNAPSHOTS + 25; i++) {
      hm.upsertSnapshot({ time: base + i * 60_000, levels: [{ price: 100, qty: 1 + (i % 10), side: "bid" }] });
    }
    expect(hm.snapshotCount()).toBe(MAX_HEATMAP_SNAPSHOTS);
    expect(hm.liveTimeCount()).toBe(MAX_HEATMAP_SNAPSHOTS);
  });

  it("Alert condition source labels deduplicate single-plot names (CVD, Delta, Volume) cleanly", () => {
    expect(formatConditionSourceLabel("CVD", "CVD", { singlePlot: true, sameId: true, customName: false })).toBe("CVD");
    expect(formatConditionSourceLabel("Delta", "Delta", { singlePlot: true, sameId: true, customName: false })).toBe("Delta");
    expect(formatConditionSourceLabel("Vol", "Volume", { singlePlot: true, sameId: true, customName: false, fullTitle: "Volume" })).toBe("Volume");
    expect(formatConditionSourceLabel("MACD", "Signal", { singlePlot: false, sameId: false, customName: false })).toBe("MACD: Signal");
  });

  it("OrderFlowController does NOT optimistically subscribe before read_coverage resolves and marks unsupported heatmap cleanly", async () => {
    resetCapabilitiesCache();
    let resolveCoverage!: (table: unknown) => void;
    const coveragePending = new Promise(resolve => { resolveCoverage = resolve; });
    const actionCalls: string[] = [];
    const streamCalls: string[] = [];
    const ctx = {
      actions: {
        call: vi.fn((name: string) => {
          actionCalls.push(name);
          if (name === "market.read_coverage") return coveragePending;
          return Promise.resolve({});
        }),
      },
      streams: {
        subscribe: vi.fn((name: string) => {
          streamCalls.push(name);
          return Promise.resolve({ close: vi.fn(async () => undefined) });
        }),
      },
    } as unknown as ModuleContext;

    const chartId = "c-race";
    store.setState({
      charts: {
        [chartId]: {
          chart: null,
          status: null,
          indicatorErrors: {},
          replay: null,
          error: null,
          feed: new ChartFeed(),
          hover: null,
          pricePointer: null,
          selectedDrawing: null,
          focus: null,
          exchangeZone: "UTC",
          atStart: false,
          autoScale: true,
          footprintDegraded: null,
          heatmapState: null,
          domBook: null,
        },
      },
    });

    const canvasModes: boolean[] = [];
    const fakeView = {
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn((active: boolean) => canvasModes.push(active)),
      ensureMinBarSpacing: vi.fn(),
      timeMap: { toLogical: () => null },
      chart: { timeScale: () => ({ getVisibleRange: () => null, timeToCoordinate: () => null }) },
    };
    const doc = {
      id: chartId,
      instrument: {
        identityVersion: 2,
        instrumentId: "vi2_aapl",
        venueId: "US",
        symbol: "AAPL",
        displaySymbol: "AAPL",
        marketType: "spot",
        assetClass: "equity",
        calendarId: "XNYS",
        adjustmentEligible: true,
      },
      series: { seriesId: "s-aapl", timeframe: "1m" },
      chartType: "footprint",
      projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [{
        id: "hm-1",
        definition: { source: "builtin", id: "liquidity_heatmap" },
        params: {},
        paneId: "price",
        visible: true,
        styles: {},
      }],
      drawings: {},
      comparisons: [],
      display: {},
      layers: [],
    };

    const ctrl = new OrderFlowController(ctx, chartId, fakeView as never, doc as never, true);
    // Before read_coverage resolves: ONLY read_coverage was called; ZERO optimistic footprint/orderbook calls!
    expect(actionCalls).toEqual(["market.read_coverage"]);
    expect(streamCalls).toEqual([]);
    expect(store.getState().charts[chartId].domBook?.status).toBe("connecting");

    // Resolve read_coverage with NO trades and NO order_book (like AAPL NASDAQ)
    resolveCoverage({
      columns: [
        { name: "data", unit: null },
        { name: "source", unit: null },
        { name: "local", unit: null },
        { name: "available", unit: null },
      ],
      rows: [["bars", { id: "yfinance" }, null, { periods: ["1d"], live: "delayed" }]],
      total: 1,
      nextCursor: null,
      meta: [],
    });
    await new Promise(resolve => setTimeout(resolve, 10));

    // Still ZERO footprint or order_book subscriptions, and heatmap shows "unsupported" instead of blank!
    expect(actionCalls).toEqual(["market.read_coverage"]);
    expect(streamCalls).toEqual([]);
    expect(store.getState().charts[chartId].heatmapState).toBe("unsupported");
    expect(store.getState().charts[chartId].domBook?.status).toBe("error");

    ctrl.dispose();
    resetCapabilitiesCache();
    store.setState({ charts: {} });
  });

  it("Footprint works for non-trades equities in mode=auto without subscribing to footprint_session, and switches mode live", async () => {
    resetCapabilitiesCache();
    const chartId = "c-fp-aapl";
    const step1h = 3_600_000;
    const t0 = Date.parse("2026-11-02T14:30:00Z");
    const times = [t0, t0 + step1h, t0 + 2 * step1h];
    const closes = times.map(t => t + step1h);
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: times, closeTime: closes,
      open: [220, 221, 222], high: [222, 223, 224], low: [219, 220, 221], close: [221, 222, 223], volume: [1000, 1200, 900],
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    store.setState({
      capabilities: { vi2_aapl: { trades: false, orderBook: false, liveOrderBook: false, loaded: true } },
      charts: {
        [chartId]: {
          chart: null, status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "America/New_York",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        },
      },
    });
    const modesRequested: (string | undefined)[] = [];
    const streamCalls: string[] = [];
    const ctx = {
      actions: {
        call: vi.fn(async (name: string, input: { mode?: string }) => {
          if (name === "market.read_footprint") {
            modesRequested.push(input.mode);
            if (input.mode === "trades") return { priceStep: 0.5, bars: [], nextCursor: null };
            return {
              priceStep: 0.5,
              bars: times.map(t => ({
                time: new Date(t).toISOString(),
                closeTime: new Date(t + step1h).toISOString(),
                open: 220, high: 222, low: 219, close: 221,
                volume: 1000, buyVolume: 600, sellVolume: 400, delta: 200, poc: 220.5, sideKind: "inferred",
                buyImbalanceRuns: [], sellImbalanceRuns: [],
                levels: [{ price: 220.5, buyVolume: 600, sellVolume: 400, totalVolume: 1000, delta: 200, buyImbalance: false, sellImbalance: false }],
              })),
              nextCursor: null,
            };
          }
          return {};
        }),
      },
      streams: {
        subscribe: vi.fn((name: string) => {
          streamCalls.push(name);
          return Promise.resolve({ close: vi.fn(async () => undefined) });
        }),
      },
    } as unknown as ModuleContext;
    const fakeView = {
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn(),
      ensureMinBarSpacing: vi.fn(),
      relaxFootprintSpacing: vi.fn(),
      viewportWidth: () => 900,
      timeMap: { toLogical: (ms: number) => times.indexOf(ms) >= 0 ? times.indexOf(ms) : null },
      chart: { timeScale: () => ({ getVisibleRange: () => ({ from: times[0], to: closes[2] }), timeToCoordinate: () => null }) },
    };
    const doc = {
      id: chartId,
      instrument: {
        identityVersion: 2, instrumentId: "vi2_aapl", venueId: "US", symbol: "AAPL", displaySymbol: "AAPL",
        marketType: "spot", assetClass: "equity", calendarId: "XNYS", adjustmentEligible: true,
      },
      series: { seriesId: "s-aapl-1h", timeframe: "1h" },
      chartType: "footprint",
      projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [], drawings: {}, comparisons: [], display: {}, layers: [],
    };

    const ctrl = new OrderFlowController(ctx, chartId, fakeView as never, doc as never, false);
    await new Promise(resolve => setTimeout(resolve, 25));

    expect(modesRequested).toEqual(["auto"]);
    expect(streamCalls).toEqual([]); // Never subscribes to footprint_session when caps.trades === false!
    expect(ctrl.footprint.barCount()).toBe(3);

    // Switching mode to "trades" immediately reloads with mode="trades"
    ctrl.sync({ ...doc, display: { footprint: { mode: "trades" } } } as never, false);
    await new Promise(resolve => setTimeout(resolve, 25));
    expect(modesRequested).toEqual(["auto", "trades"]);
    expect(ctrl.footprint.barCount()).toBe(0);

    ctrl.dispose();
    resetCapabilitiesCache();
    store.setState({ charts: {} });
  });

  it("P1-3 & P1-8: formats YoY percentage points without 100x blow-up and hides report button for synthetic earnings", () => {
    expect(fmtYoY(2.5)).toBe("+2.5% YoY");
    expect(fmtYoY(-1.8)).toBe("-1.8% YoY");
    expect(fmtYoY(0.4)).toBe("+0.4% YoY");
    expect(fmtYoY(15.2)).toBe("+15.2% YoY");
    expect(fmtYoY(null)).toBeNull();

    const synthetic: ChartEventItem = {
      id: "ev_synth", kind: "earnings", mark: "E", provider: "research",
      title: "AAPL Q3", summary: "", time: "2026-10-30T00:00:00Z", importance: 2, url: null,
    };
    const withFiling: ChartEventItem = {
      id: "ev_sec", kind: "earnings", mark: "E", provider: "sec",
      title: "AAPL 10-Q", summary: "", time: "2026-10-30T00:00:00Z", importance: 2, url: "https://sec.gov/filing",
    };
    expect(hasEventReport(synthetic)).toBe(false);
    expect(hasEventReport(withFiling)).toBe(true);
  });

  it("toggles active sub-chart lock, adopts lockedCharts on copy, and skips locked charts during symbol sync", async () => {
    const mkChart = (id: string, revision: number): ChartState => ({
      chartId: id,
      revision,
      drawingGroup: "g",
      canUndo: false,
      canRedo: false,
      document: {
        id,
        instrument: { instrumentId: "i1", displaySymbol: "BTC/USDT" } as never,
        series: { seriesId: "s1", timeframe: "1h" } as never,
        chartType: "candles",
        projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
        panes: [{ id: "price", height: 3, collapsed: false }],
        indicators: [],
        drawings: {},
        comparisons: [],
        display: {},
        layers: [],
      },
    });
    store.setState({
      charts: {
        c1: { chart: mkChart("c1", 1), feed: new ChartFeed() } as ChartEntry,
        c2: { chart: mkChart("c2", 1), feed: new ChartFeed() } as ChartEntry,
      },
      layouts: {
        p1: {
          arrangement: "2v",
          charts: ["c1", "c2"],
          active: "c1",
          sync: { symbol: true, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
          favorites: DEFAULT_FAVORITES,
        },
      },
    });

    toggleChartLock("p1", "c2");
    expect(store.getState().layouts.p1.lockedCharts?.c2).toBe(true);

    const committedTo: string[] = [];
    const ctx = {
      routes: {
        fetch: vi.fn(async (_path: string, init: { body: string }) => {
          const body = JSON.parse(init.body);
          committedTo.push(body.chartId);
          return { ok: true, json: async () => mkChart(body.chartId, body.baseRevision + 1) };
        }),
      },
    } as unknown as ModuleContext;
    switchSymbol(ctx, "p1", "okx:ETH/USDT");
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(committedTo).toEqual(["c1"]);

    // P2-5: initialLayout remaps lockedCharts keys when adopting copied-workspace chart IDs
    const adoptCtx = {
      initialState: {
        version: 1,
        layout: {
          arrangement: "2v",
          charts: ["orig-1", "orig-2"],
          active: "orig-1",
          sync: { symbol: true, interval: false, crosshair: true, time: false, dateRange: false, drawings: false },
          favorites: DEFAULT_FAVORITES,
          lockedCharts: { "orig-2": true },
        } as Layout,
        revisions: { "orig-1": 1, "orig-2": 1 },
      },
      routes: {
        fetch: vi.fn(async (path: string) => {
          if (path === "/charts/adopt") {
            return { ok: true, json: async () => ({ charts: { "orig-1": "copy-1", "orig-2": "copy-2" } }) };
          }
          return { ok: true, json: async () => mkChart("copy-1", 1) };
        }),
        websocket: vi.fn(() => ({ binaryType: "", addEventListener: vi.fn(), close: vi.fn() })),
      },
    } as unknown as ModuleContext;
    const adopted = await initialLayout(adoptCtx);
    expect(adopted.charts).toEqual(["copy-1", "copy-2"]);
    expect(adopted.lockedCharts).toEqual({ "copy-2": true });

    expect(parseTarget("instrument:vi2_abc/1h@2026-10-30;basis=mark")).toEqual({
      instrumentId: "vi2_abc",
      timeframe: "1h",
      date: "2026-10-30",
      priceBasis: "mark",
    });
    store.setState({ charts: {}, layouts: {} });
  });

  it("P1-6: infers non-1 footprint priceStep for low-price coins and merges live/history bars", () => {
    expect(inferFootprintPriceStep(0.15, 0.0001)).toBeLessThan(0.01);
    expect(inferFootprintPriceStep(1.085, 0.0001)).toBeLessThan(0.01);
    expect(inferFootprintPriceStep(90_000, 0.1)).toBeGreaterThanOrEqual(10);

    const mkBar = (time: number, volume: number): FootprintBarData => ({
      time,
      open: 0.15,
      high: 0.152,
      low: 0.149,
      close: 0.151,
      volume,
      buyVolume: volume * 0.6,
      sellVolume: volume * 0.4,
      delta: volume * 0.2,
      poc: 0.15,
      sideKind: "exchange",
      buyImbalanceRuns: [],
      sellImbalanceRuns: [],
      levels: [
        { price: 0.15, buyVolume: volume * 0.4, sellVolume: volume * 0.2, totalVolume: volume * 0.6, delta: volume * 0.2, buyImbalance: false, sellImbalance: false },
        { price: 0.1505, buyVolume: volume * 0.2, sellVolume: volume * 0.2, totalVolume: volume * 0.4, delta: 0, buyImbalance: false, sellImbalance: false },
      ],
    });
    expect(inferFootprintPriceStep(mkBar(1_700_000_000_000, 100))).toBeCloseTo(0.0005, 6);

    const fp = new FootprintPrimitive(chartColorsWith(undefined));
    const tHist = 1_700_000_000_000;
    const tLive = tHist + 60_000;
    fp.upsertBar(mkBar(tLive, 50), 0.0005);
    expect(fp.barCount()).toBe(1);
    expect(fp.currentPriceStep()).toBeCloseTo(0.0005, 6);
    fp.mergeData([], 0.0005);
    expect(fp.barCount()).toBe(1);
    fp.mergeData([mkBar(tHist, 120), mkBar(tLive, 10)], 0.0005);
    expect(fp.barCount()).toBe(2);
    expect(fp.getBar(tLive)?.volume).toBe(50);
  });

  it("P0-4: HeatmapPrimitive.mergeSnapshots preserves live depth across empty history loads and parses bids/asks replace columns", () => {
    const hm = new HeatmapPrimitive(chartColorsWith(undefined));
    const t1 = 1_700_000_060_000;
    const t2 = t1 + 60_000;
    hm.upsertSnapshot({ time: t2, levels: [{ price: 100, qty: 15, side: "bid" }] });
    expect(hm.snapshotCount()).toBe(1);

    // Drag/zoom triggers an empty historical read -> must NOT erase live snapshot!
    hm.mergeSnapshots([]);
    expect(hm.snapshotCount()).toBe(1);
    expect(hm.hasSnapshotInRange(t2, t2)).toBe(true);

    // Historical snapshot merges cleanly with live snapshot
    hm.mergeSnapshots([{ time: t1, levels: [{ price: 99, qty: 20, side: "bid" }] }]);
    expect(hm.snapshotCount()).toBe(2);

    // extractOrderBookColumns handles both `bids`/`asks` columns and `levels` column
    const fromBidsAsks = extractOrderBookColumns({
      time: [t1],
      bids: [[[100, 5], [99, 8]]],
      asks: [[[101, 4], [102, 6]]],
    });
    expect(fromBidsAsks.snapshots).toHaveLength(1);
    expect(fromBidsAsks.lastBook?.bids).toEqual([[100, 5], [99, 8]]);
    expect(fromBidsAsks.lastBook?.asks).toEqual([[101, 4], [102, 6]]);

    const fromLevels = extractOrderBookColumns({
      time: [t1],
      levels: [JSON.stringify({ bids: [[100, 3]], asks: [[101, 2]] })],
    });
    expect(fromLevels.snapshots).toHaveLength(1);
    expect(fromLevels.lastBook?.bids).toEqual([[100, 3]]);
    expect(fromLevels.lastBook?.asks).toEqual([[101, 2]]);
  });

  it("builds independent DOM ladder rows ordered around spread with cumulative totals", () => {
    const asks = buildLadderRows([[101, 4], [103, 6], [102, 5]], "ask");
    expect(asks.best).toBe(101);
    // Highest ask on top, best ask right above spread; cumulative sums outward from best ask
    expect(asks.rows.map(r => r.price)).toEqual([103, 102, 101]);
    expect(asks.rows.map(r => r.cum)).toEqual([15, 9, 4]);
    expect(asks.total).toBe(15);

    const bids = buildLadderRows([[98, 7], [100, 3], [99, 5]], "bid");
    expect(bids.best).toBe(100);
    // Best bid on top right below spread
    expect(bids.rows.map(r => r.price)).toEqual([100, 99, 98]);
    expect(bids.rows.map(r => r.cum)).toEqual([3, 8, 15]);
    expect(bids.total).toBe(15);
  });

  it("maps 1m heatmap snapshot timestamps smoothly across 5m bars via logicalToX", () => {
    const t0 = 1_700_000_000_000;
    const fiveMin = 5 * 60_000;
    const map = new TimeMap(
      { time: [t0, t0 + fiveMin, t0 + 2 * fiveMin], closeTime: [t0 + fiveMin, t0 + 2 * fiveMin, t0 + 3 * fiveMin] },
      { kind: "continuous", step: fiveMin },
    );
    const lwcScale = {
      logicalToCoordinate: (idx: number) => (Number.isInteger(idx) ? 100 + idx * 50 : 0),
      options: () => ({ barSpacing: 50 }),
    };
    const xs = [0, 1, 2, 3, 4].map(min => {
      const logical = map.toLogical(t0 + min * 60_000);
      expect(logical).not.toBeNull();
      return logicalToX(lwcScale as never, logical!);
    });
    expect(xs).toEqual([100, 110, 120, 130, 140]);
  });

  it("P2-7: watchWorkspace reconnects market.watchlists stream after initial failure", async () => {
    vi.useFakeTimers();
    try {
      let attempts = 0;
      const close = vi.fn(async () => undefined);
      const ctx = {
        routes: {
          fetch: vi.fn(async () => ({ ok: true, json: async () => ({ folder: "/tmp", entries: [] }) })),
          websocket: vi.fn(() => ({ binaryType: "", addEventListener: vi.fn(), close: vi.fn() })),
        },
        streams: {
          subscribe: vi.fn(async (name: string, _params: unknown, onItem: (item: unknown) => void) => {
            if (name !== "market.watchlists") return { close: vi.fn(async () => undefined) };
            attempts += 1;
            if (attempts === 1) throw new Error("Market unavailable");
            onItem({ type: "snapshot", watchlists: [fakeWatchlist("wl-ok", 2)] });
            return { close };
          }),
        },
      } as unknown as ModuleContext;

      const stop = watchWorkspace(ctx, () => undefined);
      await Promise.resolve();
      await Promise.resolve();
      expect(attempts).toBe(1);

      await vi.advanceTimersByTimeAsync(1100);
      expect(attempts).toBe(2);
      expect(store.getState().watchlists["wl-ok"]?.name).toBe("WL-2");
      stop();
    } finally {
      vi.useRealTimers();
    }
  });

  it("preserves full-day OHLC silhouette for partial unclosed 1D footprint bars and adapts narrow-pane initial spacing", () => {
    const partial = resolveFootprintCandleRange(
      { open: 53_100, high: 53_200, low: 52_950, close: 53_050 },
      { open: 59_000, high: 59_200, low: 52_800, close: 53_050 },
      50,
    );
    expect(partial.high).toBe(59_200);
    expect(partial.low).toBe(52_800);
    expect(partial.open).toBe(59_000);
    expect(partial.partialCoverage).toBe(true);

    const complete = resolveFootprintCandleRange(
      { open: 100, high: 110, low: 95, close: 108 },
      { open: 100, high: 110, low: 95, close: 108 },
      1,
    );
    expect(complete.partialCoverage).toBe(false);

    expect(footprintInitialSpacing(1400)).toBe(FOOTPRINT_DEFAULT_SPACING);
    expect(footprintInitialSpacing(1000)).toBe(45);
    expect(footprintInitialSpacing(800)).toBe(36);
    expect(footprintInitialSpacing(520)).toBe(FOOTPRINT_MIN_INITIAL_SPACING);
    expect(footprintInitialSpacing(320)).toBe(FOOTPRINT_MIN_INITIAL_SPACING);
  });

  it("Wheel zoom math is strictly monotonic with zero spring-back over 30 zoom-in and 30 zoom-out steps to both limits", () => {
    const widths = [420, 500, 900, 1400];
    const startSpacings = [6, 60, 100, 160, 220];
    const deltas = [-20, -60, -240];

    for (const width of widths) {
      const engineMax = width * 0.48;
      const maxCap = Math.min(engineMax, Math.max(240, width * 0.45));
      expect(maxCap).toBeLessThan(width * 0.5);

      for (const initialSpacing of startSpacings) {
        if (initialSpacing > maxCap) continue;
        for (const deltaY of deltas) {
          const initialSpan = Math.max(0, width / initialSpacing - 1);
          const rightAnchor = 500;
          let state = { from: rightAnchor - initialSpan, to: rightAnchor, spacing: initialSpacing };

          // 30 consecutive zoom-in wheel events (strong deltas hit and hold upper cap; gentle deltas stay strictly monotonic)
          for (let step = 0; step < 30; step++) {
            const prevSpan = state.to - state.from;
            const prevSpacing = state.spacing;
            const next = computeWheelRange({
              range: state,
              spacing: state.spacing,
              width,
              appliedBars: 500,
              deltaX: 0,
              deltaY,
              deltaMode: 0,
            });
            const nextSpan = next.to - next.from;
            const lwcSpacing = width / (nextSpan + 1);
            expect(lwcSpacing).toBeCloseTo(next.spacing, 8);
            expect(next.from).toBeGreaterThanOrEqual(0);
            expect(next.spacing).toBeLessThanOrEqual(maxCap + 1e-9);

            if (prevSpacing < maxCap - 1e-9) {
              expect(next.spacing).toBeGreaterThan(prevSpacing);
              expect(nextSpan).toBeLessThan(prevSpan);
            } else {
              // Strictly frozen at upper cap: zero spring-back or micro-jitter
              expect(next.from).toBe(state.from);
              expect(next.to).toBe(state.to);
              expect(next.spacing).toBe(state.spacing);
            }
            state = next;
          }
          if (initialSpacing * Math.exp(-deltaY * 0.0015 * 30) >= maxCap) {
            expect(state.spacing).toBeCloseTo(maxCap, 6);
          }

          // 30 consecutive zoom-out wheel events all the way down to and past full-history fit
          const fitSpacing = width / (500 + 10);
          for (let step = 0; step < 30; step++) {
            const prevSpan = state.to - state.from;
            const prevSpacing = state.spacing;
            const next = computeWheelRange({
              range: state,
              spacing: state.spacing,
              width,
              appliedBars: 500,
              deltaX: 0,
              deltaY: 260,
              deltaMode: 0,
            });
            const nextSpan = next.to - next.from;
            expect(next.from).toBeGreaterThanOrEqual(-1e-9);
            expect(next.spacing).toBeGreaterThanOrEqual(fitSpacing - 1e-9);
            if (prevSpacing > fitSpacing + 1e-9) {
              expect(next.spacing).toBeLessThan(prevSpacing);
              expect(nextSpan).toBeGreaterThan(prevSpan);
            } else if (state.from <= 1e-9) {
              // Strictly frozen at lower fit limit: zero rebound
              expect(next.from).toBe(state.from);
              expect(next.to).toBe(state.to);
              expect(next.spacing).toBe(state.spacing);
            }
            state = next;
          }
          expect(state.spacing).toBeCloseTo(fitSpacing, 6);
          expect(state.from).toBeCloseTo(0, 6);
        }
      }
    }

    // Zoom-out stops cleanly at full-history + right margin fit with from === 0 (no fixLeftEdge snap-back)
    const zoomedOut = computeWheelRange({
      range: { from: 0, to: 10 },
      spacing: 80,
      width: 900,
      appliedBars: 40,
      deltaX: 0,
      deltaY: 5000,
      deltaMode: 0,
    });
    expect(zoomedOut.from).toBeCloseTo(0, 8);
    expect(zoomedOut.to - zoomedOut.from + 1).toBeCloseTo(50, 8); // 40 bars + 10 RIGHT_MARGIN
    expect(zoomedOut.spacing).toBeCloseTo(900 / 50, 8);

    // Sideways wheel scroll preserves exact span & clamps from >= 0
    const scrolled = computeWheelRange({
      range: { from: 2, to: 22 },
      spacing: 40,
      width: 840,
      appliedBars: 200,
      deltaX: -400,
      deltaY: 0,
      deltaMode: 0,
    });
    expect(scrolled.from).toBe(0);
    expect(scrolled.to).toBe(20);
    expect(scrolled.spacing).toBe(40);
  });

  it("TradingView Footprint 3-tier zoom: centered spine, uniform heatmap blocks, bright POC, partial-bar protection, and zero-setData far-zoom", () => {
    expect(MIN_FOOTPRINT_SPACING).toBe(18);

    // Default TradingView mode (showCandle = true): compact candle spine centered strictly between Bid and Ask columns
    const defaultWithCandle = computeFootprintColumnLayout(60);
    expect(defaultWithCandle.candleW).toBeGreaterThanOrEqual(2.5);
    expect(defaultWithCandle.candleW).toBeLessThanOrEqual(3);
    expect(defaultWithCandle.clusterOffset).toBe(0);
    expect(defaultWithCandle.halfW).toBeGreaterThanOrEqual(22);
    expect(defaultWithCandle.showBidAskNumbers).toBe(true);
    expect(defaultWithCandle.showDeltaNumbers).toBe(true);
    expect(defaultWithCandle.showSummaryFooter).toBe(true);

    // Optional showCandle = false: spine collapses to 1px center divider
    const pureCluster = computeFootprintColumnLayout(60, false);
    expect(pureCluster.candleW).toBe(0);
    expect(pureCluster.halfW).toBeGreaterThan(defaultWithCandle.halfW);

    // Mid-range heatmap block tier (spacing = 24 >= 10, halfW < 22): hides numbers & footer, renders uniform heatmap blocks + POC
    const compact = computeFootprintColumnLayout(24, true);
    expect(compact.showBidAskNumbers).toBe(false);
    expect(compact.showDeltaNumbers).toBe(false);
    expect(compact.showSummaryFooter).toBe(false);

    // Partial historical coverage protection: closed historical bar with <35% price coverage and <30% volume falls back to standard candle
    const sampleBar: FootprintBarData = {
      time: 1_700_000_000_000,
      open: 100, high: 103, low: 100, close: 102,
      volume: 120, buyVolume: 80, sellVolume: 40, delta: 40,
      poc: 101, sideKind: "exchange",
      buyImbalanceRuns: [{ fromPrice: 100, toPrice: 102, count: 3 }],
      sellImbalanceRuns: [],
      levels: [
        { price: 100, buyVolume: 10, sellVolume: 5, totalVolume: 15, delta: 5, buyImbalance: true, sellImbalance: false },
        { price: 101, buyVolume: 50, sellVolume: 25, totalVolume: 75, delta: 25, buyImbalance: true, sellImbalance: false },
        { price: 102, buyVolume: 20, sellVolume: 10, totalVolume: 30, delta: 10, buyImbalance: true, sellImbalance: false },
      ],
    };
    const hugeOhlc = { open: 100, high: 130, low: 90, close: 125, volume: 1000 };
    expect(isPartialHistoricalFootprintBar(sampleBar, hugeOhlc, false)).toBe(true);
    expect(isPartialHistoricalFootprintBar(sampleBar, hugeOhlc, true)).toBe(false);
    expect(isPartialHistoricalFootprintBar(sampleBar, { open: 100, high: 103, low: 100, close: 102, volume: 125 }, false)).toBe(false);

    // 70% Value Area around POC=101 (75/120 = 62.5% < 70%, expands toward higher neighbor 102 with 30 -> 105/120 = 87.5%)
    const va = computeValueArea(sampleBar.levels, 101);
    expect(va).toEqual({ val: 101, vah: 102 });

    const runDraw = (spacing: number, showCandle?: boolean, withSeriesFeed = false) => {
      const fillRects: { x: number; y: number; w: number; h: number; fillStyle: string }[] = [];
      const strokeRects: { x: number; y: number; w: number; h: number }[] = [];
      const strokes: number[] = [];
      const texts: { text: string; x: number; y: number }[] = [];
      const states: { reason: string | null; active: boolean }[] = [];
      const fp = new FootprintPrimitive(
        chartColorsWith(undefined),
        (reason, active) => states.push({ reason, active }),
        10,
        () => ({ open: 100, high: 103, low: 100, close: 102, volume: 120 }),
        withSeriesFeed
          ? () => ({
              time: [sampleBar.time, sampleBar.time + 60_000],
              open: [100, 102],
              high: [103, 104],
              low: [100, 101],
              close: [102, 103],
              volume: [120, 80],
            })
          : undefined,
      );
      const fakeChart = {
        timeScale: () => ({
          getVisibleRange: () => ({ from: sampleBar.time - 60_000, to: sampleBar.time + 120_000 }),
          timeToCoordinate: (t: number) => (t === sampleBar.time ? 200 : 200 + spacing),
          options: () => ({ barSpacing: spacing }),
        }),
      };
      const fakeSeries = {
        priceToCoordinate: (p: number) => 320 - (p - 100) * 30,
        coordinateToPrice: (y: number) => 100 + (320 - y) / 30,
        getPane: () => ({ getHeight: () => 400 }),
      };
      fp.attached({ chart: fakeChart as never, series: fakeSeries as never, requestUpdate: () => undefined });
      fp.configure({ enabled: true, settings: showCandle === undefined ? { step: 1 } : { step: 1, showCandle } });
      fp.setData([sampleBar], 1);
      const ctx2d = {
        save: () => undefined,
        restore: () => undefined,
        beginPath: () => undefined,
        rect: () => undefined,
        clip: () => undefined,
        moveTo: () => undefined,
        lineTo: () => undefined,
        stroke: () => { strokes.push(1); },
        fillRect: (x: number, y: number, w: number, h: number) => fillRects.push({ x, y, w, h, fillStyle: ctx2d.fillStyle }),
        strokeRect: (x: number, y: number, w: number, h: number) => strokeRects.push({ x, y, w, h }),
        fillText: (text: string, x: number, y: number) => texts.push({ text, x, y }),
        fillStyle: "",
        strokeStyle: "",
        lineWidth: 1,
        font: "",
        textAlign: "left",
        textBaseline: "middle",
      };
      fp.paneViews()[0].renderer()!.draw({
        useMediaCoordinateSpace: (fn: (scope: { context: typeof ctx2d; mediaSize: { width: number; height: number } }) => void) =>
          fn({ context: ctx2d, mediaSize: { width: 800, height: 400 } }),
      } as never);
      return { fillRects, strokeRects, strokes, texts, states };
    };

    // Far-zoom (< 10) with seriesBars feed: paints standard candlesticks directly on Canvas (zero setData rebuilds)
    const farWithFeed = runDraw(8, undefined, true);
    expect(farWithFeed.fillRects).toHaveLength(2);
    expect(farWithFeed.texts).toHaveLength(0);

    // Mid-range heatmap block tier (24): uniform full halfW blocks + bright white POC row + zero numbers/strokeRects
    const midRangeDraw = runDraw(24, false);
    expect(midRangeDraw.texts).toHaveLength(0);
    expect(midRangeDraw.strokeRects).toHaveLength(0);
    const midLayout = computeFootprintColumnLayout(24, false);
    const cellRects = midRangeDraw.fillRects.filter(r => Math.abs(r.w - midLayout.halfW) < 1e-6);
    expect(cellRects).toHaveLength(6); // 3 levels * (left Bid + right Ask), all strictly equal halfW!
    // POC row rendered with high-contrast token textStrong block at 0.92 alpha
    expect(cellRects.some(r => r.fillStyle.includes("0.92"))).toBe(true);

    // Detailed default (68, showCandle omitted => true): centered spine + 6 Bid/Ask numbers + Delta & Vol footer + 1.5px POC box
    const tvDefaultDraw = runDraw(68);
    expect(tvDefaultDraw.texts.map(t => t.text)).toEqual(["5", "10", "25", "50", "10", "20", "+40", "120"]);
    expect(tvDefaultDraw.strokeRects).toHaveLength(1);
    // Footer centered strictly at x = 200 and snug beneath clusterBotY (320 - 1 + 8 = 327)
    const deltaFooter = tvDefaultDraw.texts[6];
    expect(deltaFooter.x).toBe(200);
    expect(deltaFooter.y).toBeCloseTo(327, 0);

    // Detailed with showCandle = false omits the centered OHLC candle body rect
    const noCandleDraw = runDraw(68, false);
    expect(noCandleDraw.texts.map(t => t.text)).toEqual(["5", "10", "25", "50", "10", "20", "+40", "120"]);
    expect(tvDefaultDraw.fillRects.length).toBe(noCandleDraw.fillRects.length + 1);
  });

  it("Footprint on-demand history covers 1m..1D progressive budgets, merges emptyRanges without missing neighbors, and pages nextCursor", async () => {
    expect(footprintWindowBudget(60_000)).toEqual({ maxSpanMs: 86_400_000, maxBars: 300 });
    expect(footprintWindowBudget(5 * 60_000)).toEqual({ maxSpanMs: 86_400_000, maxBars: 300 });
    expect(footprintWindowBudget(30 * 60_000)).toEqual({ maxSpanMs: 3 * 86_400_000, maxBars: 180 });
    expect(footprintWindowBudget(3_600_000)).toEqual({ maxSpanMs: 3 * 86_400_000, maxBars: 180 });
    expect(footprintWindowBudget(4 * 3_600_000)).toEqual({ maxSpanMs: 2 * 86_400_000, maxBars: 30 });
    expect(footprintWindowBudget(86_400_000)).toEqual({ maxSpanMs: 2 * 86_400_000, maxBars: 30 });
    expect(footprintWindowBudget(7 * 86_400_000)).toBeNull();

    // emptyRanges interval merge & skip without missing adjacent uncovered bars
    let empty = mergeEmptyRanges([], { startMs: 1000, endMs: 2000 });
    empty = mergeEmptyRanges(empty, { startMs: 2001, endMs: 3000 });
    empty = mergeEmptyRanges(empty, { startMs: 5000, endMs: 6000 });
    expect(empty).toEqual([{ startMs: 1000, endMs: 3000 }, { startMs: 5000, endMs: 6000 }]);
    expect(isInEmptyRanges(empty, 2500)).toBe(true);
    expect(isInEmptyRanges(empty, 4000)).toBe(false);

    const step1h = 3_600_000;
    const t0 = Date.parse("2026-11-01T00:00:00Z");
    const times = Array.from({ length: 10 }, (_, i) => t0 + i * step1h);
    const closes = times.map(t => t + step1h);
    const emptyMiddle = [{ startMs: times[5], endMs: closes[9] - 1 }];
    const gap = findUncoveredVisibleGap(times, closes, times[0], closes[9], () => false, step1h, undefined, undefined, emptyMiddle);
    expect(gap).not.toBeNull();
    expect(gap!.startMs).toBe(times[0]);
    expect(gap!.endMs).toBe(closes[4] - 1);
    expect(gap!.missingCount).toBe(5);

    // OrderFlowController paginates up to 4 pages on 1h footprint and skips re-querying confirmed-empty spans
    resetCapabilitiesCache();
    const chartId = "c-fp-page";
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: times, closeTime: closes,
      open: times.map(() => 100), high: times.map(() => 102), low: times.map(() => 99), close: times.map(() => 101), volume: times.map(() => 50),
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    store.setState({
      capabilities: { vi1_btc: { trades: true, orderBook: false, liveOrderBook: false, loaded: true } },
      charts: {
        [chartId]: {
          chart: null, status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "UTC",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        },
      },
    });
    const mkFpBar = (t: number) => ({
      time: new Date(t).toISOString(),
      closeTime: new Date(t + step1h).toISOString(),
      open: 100, high: 102, low: 99, close: 101,
      volume: 10, buyVolume: 6, sellVolume: 4, delta: 2, poc: 100, sideKind: "exchange",
      buyImbalanceRuns: [], sellImbalanceRuns: [],
      levels: [{ price: 100, buyVolume: 6, sellVolume: 4, totalVolume: 10, delta: 2, buyImbalance: false, sellImbalance: false }],
    });
    let visRange = { from: times[4], to: closes[9] };
    const readFpCalls: { cursor?: string | null; start?: string | null; end?: string | null }[] = [];
    const ctx = {
      actions: {
        call: vi.fn(async (name: string, input: { cursor?: string | null; start?: string | null; end?: string | null }) => {
          if (name === "market.read_footprint") {
            readFpCalls.push({ cursor: input.cursor ?? null, start: input.start, end: input.end });
            // Simulate no trade history before times[4]
            const endMs = input.end ? Date.parse(input.end) : Infinity;
            if (endMs < times[4]) {
              return { priceStep: 1, bars: [], nextCursor: null };
            }
            if (!input.cursor) {
              return { priceStep: 1, bars: [mkFpBar(times[8]), mkFpBar(times[9])], nextCursor: "before:8" };
            }
            if (input.cursor === "before:8") {
              return { priceStep: 1, bars: [mkFpBar(times[6]), mkFpBar(times[7])], nextCursor: "before:6" };
            }
            return { priceStep: 1, bars: [mkFpBar(times[4]), mkFpBar(times[5])], nextCursor: null };
          }
          return {};
        }),
      },
      streams: {
        subscribe: vi.fn(async () => ({ close: vi.fn(async () => undefined) })),
      },
    } as unknown as ModuleContext;
    const fakeView = {
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn(),
      ensureMinBarSpacing: vi.fn(),
      relaxFootprintSpacing: vi.fn(),
      viewportWidth: () => 900,
      timeMap: { toLogical: () => null },
      chart: { timeScale: () => ({ getVisibleRange: () => visRange, timeToCoordinate: () => null }) },
    };
    const doc = {
      id: chartId,
      instrument: {
        identityVersion: 1, instrumentId: "vi1_btc", venueId: "binance", symbol: "BTCUSDT", displaySymbol: "BTC/USDT",
        marketType: "spot", assetClass: "crypto", calendarId: "24_7", adjustmentEligible: false,
      },
      series: { seriesId: "s-btc-1h", timeframe: "1h" },
      chartType: "footprint",
      projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [], drawings: {}, comparisons: [], display: {}, layers: [],
    };

    const ctrl = new OrderFlowController(ctx, chartId, fakeView as never, doc as never, false);
    await new Promise(resolve => setTimeout(resolve, 25));

    // Followed all 3 pages (initial + 2 nextCursor calls) and merged all 6 bars into FootprintPrimitive
    expect(readFpCalls.map(c => c.cursor)).toEqual([null, "before:8", "before:6"]);
    expect(ctrl.footprint.barCount()).toBe(6);

    // Pan left into older range [times[0]..times[3]] where Market has no trades -> queries once, records emptyRanges, does NOT spam on second pan
    visRange = { from: times[0], to: closes[3] };
    ctrl.onVisibleRangeChanged();
    await new Promise(resolve => setTimeout(resolve, 200));
    expect(readFpCalls).toHaveLength(4);

    ctrl.onVisibleRangeChanged();
    await new Promise(resolve => setTimeout(resolve, 200));
    expect(readFpCalls).toHaveLength(4);

    ctrl.dispose();
    resetCapabilitiesCache();
    store.setState({ charts: {} });
  });

  it("Footprint works for non-trades equities in mode=auto without subscribing to footprint_session, and switches mode live", async () => {
    resetCapabilitiesCache();
    const chartId = "c-fp-aapl";
    const step1h = 3_600_000;
    const t0 = Date.parse("2026-11-02T14:30:00Z");
    const times = [t0, t0 + step1h, t0 + 2 * step1h];
    const closes = times.map(t => t + step1h);
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: times, closeTime: closes,
      open: [220, 221, 222], high: [222, 223, 224], low: [219, 220, 221], close: [221, 222, 223], volume: [1000, 1200, 900],
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    store.setState({
      capabilities: { vi2_aapl: { trades: false, orderBook: false, liveOrderBook: false, loaded: true } },
      charts: {
        [chartId]: {
          chart: null, status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null, exchangeZone: "America/New_York",
          atStart: false, autoScale: true, footprintDegraded: null, heatmapState: null, domBook: null,
        },
      },
    });
    const modesRequested: (string | undefined)[] = [];
    const streamCalls: string[] = [];
    const ctx = {
      actions: {
        call: vi.fn(async (name: string, input: { mode?: string }) => {
          if (name === "market.read_footprint") {
            modesRequested.push(input.mode);
            if (input.mode === "trades") return { priceStep: 0.5, bars: [], nextCursor: null };
            return {
              priceStep: 0.5,
              bars: times.map(t => ({
                time: new Date(t).toISOString(),
                closeTime: new Date(t + step1h).toISOString(),
                open: 220, high: 222, low: 219, close: 221,
                volume: 1000, buyVolume: 600, sellVolume: 400, delta: 200, poc: 220.5, sideKind: "inferred",
                buyImbalanceRuns: [], sellImbalanceRuns: [],
                levels: [{ price: 220.5, buyVolume: 600, sellVolume: 400, totalVolume: 1000, delta: 200, buyImbalance: false, sellImbalance: false }],
              })),
              nextCursor: null,
            };
          }
          return {};
        }),
      },
      streams: {
        subscribe: vi.fn((name: string) => {
          streamCalls.push(name);
          return Promise.resolve({ close: vi.fn(async () => undefined) });
        }),
      },
    } as unknown as ModuleContext;
    const fakeView = {
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn(),
      ensureMinBarSpacing: vi.fn(),
      relaxFootprintSpacing: vi.fn(),
      viewportWidth: () => 900,
      timeMap: { toLogical: (ms: number) => times.indexOf(ms) >= 0 ? times.indexOf(ms) : null },
      chart: { timeScale: () => ({ getVisibleRange: () => ({ from: times[0], to: closes[2] }), timeToCoordinate: () => null }) },
    };
    const doc = {
      id: chartId,
      instrument: {
        identityVersion: 2, instrumentId: "vi2_aapl", venueId: "US", symbol: "AAPL", displaySymbol: "AAPL",
        marketType: "spot", assetClass: "equity", calendarId: "XNYS", adjustmentEligible: true,
      },
      series: { seriesId: "s-aapl-1h", timeframe: "1h" },
      chartType: "footprint",
      projection: { source: "close", reversalBoxes: 3, lineCount: 3 },
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [], drawings: {}, comparisons: [], display: {}, layers: [],
    };

    const ctrl = new OrderFlowController(ctx, chartId, fakeView as never, doc as never, false);
    await new Promise(resolve => setTimeout(resolve, 25));

    expect(modesRequested).toEqual(["auto"]);
    expect(streamCalls).toEqual([]); // Never subscribes to footprint_session when caps.trades === false!
    expect(ctrl.footprint.barCount()).toBe(3);

    // Switching mode to "trades" immediately reloads with mode="trades"
    ctrl.sync({ ...doc, display: { footprint: { mode: "trades" } } } as never, false);
    await new Promise(resolve => setTimeout(resolve, 25));
    expect(modesRequested).toEqual(["auto", "trades"]);
    expect(ctrl.footprint.barCount()).toBe(0);

    ctrl.dispose();
    resetCapabilitiesCache();
    store.setState({ charts: {} });
  });

  it("Event marks follow TradingView rules (equity M off by default, daily M today+future only, intraday M history+future) and format card times in chart timezone", () => {
    expect(isMacroEventsEnabled(undefined, "equity")).toBe(false);
    expect(isMacroEventsEnabled({ macro: true }, "equity")).toBe(true);
    expect(isMacroEventsEnabled(undefined, "crypto")).toBe(true);
    expect(isMacroEventsEnabled(undefined, "fx")).toBe(true);
    expect(isMacroEventsEnabled(undefined, "precious_metal")).toBe(true);
    expect(isMacroEventsEnabled({ macro: false }, "crypto")).toBe(false);

    const dayMs = 86_400_000;
    const d1 = Date.parse("2026-12-02T00:00:00Z");
    const d2 = Date.parse("2026-12-03T00:00:00Z");
    const d3 = Date.parse("2026-12-04T00:00:00Z"); // today
    const dFuture = Date.parse("2026-12-09T00:00:00Z"); // upcoming FOMC
    const dailyTimes = [d1, d2, d3];
    const dailyCloses = [d1 + dayMs, d2 + dayMs, d3 + dayMs];
    const nowMs = Date.parse("2026-12-04T08:00:00Z");

    const macroEvents: ChartEventItem[] = [
      { id: "m_past", kind: "macro", mark: "M", provider: "ForexFactory", title: "Past ADP", summary: "", time: "2026-12-02T13:15:00Z", importance: 3, details: { currency: "USD" } },
      { id: "m_yest", kind: "macro", mark: "M", provider: "ForexFactory", title: "Yesterday Claims", summary: "", time: "2026-12-03T13:30:00Z", importance: 3, details: { currency: "USD" } },
      { id: "m_today", kind: "macro", mark: "M", provider: "ForexFactory", title: "US Non-Farm Payrolls", summary: "", time: "2026-12-04T13:30:00Z", importance: 3, details: { currency: "USD" } },
      { id: "m_future", kind: "central_bank", mark: "M", provider: "ForexFactory", title: "FOMC Rate Decision", summary: "", time: "2026-12-09T19:00:00Z", importance: 3, details: { currency: "USD" } },
      { id: "div_past", kind: "action", mark: "D", provider: "t", title: "Dividend", summary: "", time: "2026-12-02T09:30:00Z", importance: 2, instrumentId: "inst-eq" },
    ];

    // 1. Equity 1D default: no M marks at all, historical D still shown
    const eqDaily = bucketEventsToBars(macroEvents, dailyTimes, dailyCloses, undefined, {
      instrumentId: "inst-eq", venueId: "US", assetClass: "equity", calendarId: "XNYS", lang: "en",
      timeframe: "1d", future: { kind: "continuous", step: dayMs }, nowMs,
    });
    expect(eqDaily.standing.map(b => b.mark)).toEqual(["D"]);

    // 2. Non-equity (crypto) 1D default: ONLY today & future M (never floods historical daily bars)
    const btcDaily = bucketEventsToBars(macroEvents, dailyTimes, dailyCloses, undefined, {
      instrumentId: "inst-btc", venueId: "okx", assetClass: "crypto", calendarId: "24_7", lang: "en",
      timeframe: "1d", future: { kind: "continuous", step: dayMs }, nowMs,
    });
    const btcDailyM = btcDaily.standing.filter(b => b.mark === "M");
    expect(btcDailyM.map(b => b.events[0].id)).toEqual(["m_today", "m_future"]);
    expect(btcDailyM.map(b => b.barTime)).toEqual([d3, dFuture]);

    // 3. Non-equity intraday (1h) default: preserves BOTH historical & future M on exact release hour bars
    const hMs = 3_600_000;
    const hStart = Date.parse("2026-12-03T12:00:00Z");
    const intradayTimes = Array.from({ length: 24 }, (_, i) => hStart + i * hMs); // 12-03 12:00 .. 12-04 11:00
    const intradayCloses = intradayTimes.map(t => t + hMs);
    const btcIntraday = bucketEventsToBars(macroEvents, intradayTimes, intradayCloses, undefined, {
      instrumentId: "inst-btc", venueId: "okx", assetClass: "crypto", calendarId: "24_7", lang: "en",
      timeframe: "1h", future: { kind: "continuous", step: hMs }, nowMs,
    });
    const btcIntradayM = btcIntraday.standing.filter(b => b.mark === "M");
    expect(btcIntradayM.map(b => b.events[0].id)).toEqual(["m_yest", "m_today", "m_future"]);
    expect(btcIntradayM[0].barTime).toBe(Date.parse("2026-12-03T13:00:00Z"));
    expect(btcIntradayM[1].barTime).toBe(Date.parse("2026-12-04T13:00:00Z"));
    expect(btcIntradayM[2].barTime).toBe(Date.parse("2026-12-09T19:00:00Z"));

    // 4. Event card time formatting respects chart timezone (UTC, Asia/Shanghai UTC+8, America/New_York UTC-5, UTC+8 literal)
    expect(formatEventDateTime("2026-12-04T13:30:00Z", "UTC")).toBe("2026-12-04 13:30");
    expect(formatEventDateTime("2026-12-04T13:30:00Z", "Asia/Shanghai")).toBe("2026-12-04 21:30");
    expect(formatEventDateTime("2026-12-04T13:30:00Z", "UTC+8")).toBe("2026-12-04 21:30");
    expect(formatEventDateTime("2026-12-04T13:30:00Z", "America/New_York")).toBe("2026-12-04 08:30");
    expect(formatEventDateTime("2026-12-04", "Asia/Shanghai")).toBe("2026-12-04");
  });

  it("clusters dense visible event badges and formats YoY values", () => {
    const badge = (id: string, barTime: number): StandingBadge => ({
      key: `D:${barTime}`,
      barTime,
      mark: "D",
      events: [{ id, kind: "action", mark: "D", title: `Div ${id}`, time: new Date(barTime).toISOString(), importance: 1, provider: "market" } as StandingBadge["events"][number]],
    });
    const clustered = clusterVisibleBadges([
      { badge: badge("d1", 1000), x: 100 },
      { badge: badge("d2", 2000), x: 106 },
      { badge: badge("d3", 3000), x: 112 },
      { badge: badge("d4", 4000), x: 200 },
    ], 16);
    expect(clustered).toHaveLength(2);
    expect(clustered[0].events.map(e => e.id)).toEqual(["d1", "d2", "d3"]);
    expect(clustered[0].barCount).toBe(3);
    expect(clustered[1].events.map(e => e.id)).toEqual(["d4"]);
    expect(clustered[1].barCount).toBe(1);

    expect(fmtYoY(12.34)).toBe("+12.3% YoY");
    expect(fmtYoY(-4.5)).toBe("-4.5% YoY");
  });
});

describe("OrderFlowController, DomController, Heatmap, and Footprint regressions", () => {
  function fakeInstrument(overrides: Partial<Instrument> = {}): Instrument {
    return {
      identityVersion: 1,
      instrumentId: "vi1_okx_btc_usdt",
      venueId: "okx",
      symbol: "BTC/USDT",
      displaySymbol: "BTCUSDT",
      marketType: "spot",
      assetClass: "crypto",
      calendarId: "24_7",
      adjustmentEligible: false,
      ...overrides,
    } as Instrument;
  }

  function fakeDoc(overrides: Partial<ChartDocument> = {}): ChartDocument {
    const inst = overrides.instrument ?? fakeInstrument();
    return {
      id: "chart-of",
      instrument: inst,
      series: {
        identityVersion: 1,
        seriesId: `ser-${inst.instrumentId}-1m`,
        instrumentId: inst.instrumentId,
        capability: "ohlcv",
        timeframe: "1m",
        priceBasis: "last",
        sessionScope: "continuous",
        adjustment: "not_applicable",
        adjustmentAnchor: null,
        importId: null,
      },
      chartType: "candles",
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [],
      comparisons: [],
      layers: [],
      drawings: {},
      display: {},
      ...overrides,
    };
  }

  function fakeView() {
    return {
      chart: {
        timeScale: () => ({
          getVisibleRange: () => ({ from: 1_700_000_000_000, to: 1_700_003_600_000 }),
          getVisibleLogicalRange: () => ({ from: 0, to: 10 }),
          timeToCoordinate: () => 100,
          options: () => ({ barSpacing: 40 }),
        }),
      },
      timeMap: { toLogical: () => 0 },
      viewportWidth: () => 800,
      attachMainPrimitive: vi.fn(),
      detachMainPrimitive: vi.fn(),
      setFootprintCanvasMode: vi.fn(),
      ensureMinBarSpacing: vi.fn(),
    } as unknown as ChartView;
  }

  function initChartStore(chartId: string, doc: ChartDocument) {
    const feed = new ChartFeed();
    feed.takeBars({
      type: "bars", op: "replace",
      time: [1_700_000_000_000, 1_700_000_060_000], closeTime: [1_700_000_060_000, 1_700_000_120_000],
      open: [100, 101], high: [102, 103], low: [99, 100], close: [101, 102], volume: [50, 60],
      hasMoreBefore: false, limitReached: false, boxSize: null,
    });
    store.setState(state => ({
      charts: {
        ...state.charts,
        [chartId]: {
          chart: { chartId, revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false },
          status: null, indicatorErrors: {}, replay: null, error: null, feed,
          hover: null, pricePointer: null, selectedDrawing: null, focus: null,
          exchangeZone: "UTC", atStart: false, autoScale: true,
          footprintDegraded: null, footprintLoading: false, heatmapState: null, domBook: null,
        } as ChartEntry,
      },
    }));
  }

  it("auto-reconnects DomController on transient onEnd and stops cleanly on dispose", async () => {
    const onEnds: ((err?: Error) => void)[] = [];
    const ctx = {
      streams: {
        subscribe: vi.fn(async (_name, _params, _cb, opts?: { onEnd?: (err?: Error) => void }) => {
          if (opts?.onEnd) onEnds.push(opts.onEnd);
          return { id: "dom", close: vi.fn(async () => undefined) };
        }),
      },
    } as unknown as ModuleContext;
    const dom = new DomController(ctx, "c-dom-rec", () => undefined, () => undefined);
    dom.sync(fakeDoc({ id: "c-dom-rec" }), true, false, { loaded: true, liveOrderBook: true, trades: true, bookHistory: false });
    await vi.waitFor(() => expect(onEnds.length).toBe(1));
    vi.useFakeTimers();
    try {
      onEnds[0](new Error("dropped"));
      await vi.advanceTimersByTimeAsync(500);
      vi.useRealTimers();
      await vi.waitFor(() => expect(onEnds.length).toBe(2));
      dom.dispose();
      vi.useFakeTimers();
      onEnds[1](new Error("after dispose"));
      await vi.advanceTimersByTimeAsync(5000);
      expect(onEnds.length).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("DomController obSeq prevents ABA subscription leak across rapid BTC -> ETH -> BTC switches", async () => {
    const chartId = "chart-dom-aba";
    const btc = fakeInstrument({ instrumentId: "vi1_okx_btc", displaySymbol: "BTCUSDT" });
    const eth = fakeInstrument({ instrumentId: "vi1_okx_eth", displaySymbol: "ETHUSDT" });
    const docBtc = fakeDoc({ id: chartId, instrument: btc });
    const docEth = fakeDoc({ id: chartId, instrument: eth });
    initChartStore(chartId, docBtc);

    const caps = { trades: true, orderBook: true, liveOrderBook: true, loaded: true };
    const closedSubs: number[] = [];
    const openSubs: { id: number; close: ReturnType<typeof vi.fn> }[] = [];
    const ctx = {
      actions: { call: vi.fn(() => Promise.resolve({})) },
      streams: {
        subscribe: vi.fn(() => {
          const id = openSubs.length + 1;
          const close = vi.fn(() => { closedSubs.push(id); });
          const sub = { id, close };
          openSubs.push(sub);
          return Promise.resolve(sub);
        }),
      },
    } as unknown as ModuleContext;

    const dom = new DomController(ctx, chartId, vi.fn(), vi.fn());
    dom.sync(docBtc, true, false, caps);
    dom.sync(docEth, true, false, caps);
    dom.sync(docBtc, true, false, caps);
    await new Promise(resolve => setTimeout(resolve, 30));
    expect(openSubs).toHaveLength(1);
    expect(closedSubs).toEqual([]);
    dom.dispose();
    await new Promise(resolve => setTimeout(resolve, 10));
    expect(closedSubs).toEqual([1]);
  });

  it("Liquidity Heatmap exposes loading -> no_data, preserves snapshots across hide/show, and aggregates zoomed-out columns", async () => {
    const chartId = "chart-hm-state";
    const btc = fakeInstrument();
    const hmInd = {
      id: "hm1", definition: { source: "builtin" as const, id: "liquidity_heatmap" },
      params: { price_step: 0, intensity: 1 }, paneId: "price", visible: true, styles: {},
    };
    const docVisible = fakeDoc({ id: chartId, instrument: btc, indicators: [hmInd] });
    initChartStore(chartId, docVisible);
    store.setState(state => ({
      capabilities: { ...state.capabilities, [btc.instrumentId]: { trades: true, orderBook: true, liveOrderBook: true, loaded: true } },
    }));

    let resolveReadSeries!: (value: unknown) => void;
    const readSeriesPromise = new Promise(resolve => { resolveReadSeries = resolve; });
    const ctx = {
      actions: { call: vi.fn((action: string) => (action === "market.read_series" ? readSeriesPromise : Promise.resolve({}))) },
      streams: { subscribe: vi.fn(() => Promise.resolve({ close: vi.fn() })) },
    } as unknown as ModuleContext;

    const ctrl = new OrderFlowController(ctx, chartId, fakeView(), docVisible, false);
    expect(store.getState().charts[chartId].heatmapState).toBe("loading");

    resolveReadSeries({ columns: { time: [], levels: [] } });
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(store.getState().charts[chartId].heatmapState).toBe("no_data");

    ctrl.heatmap.upsertSnapshot({
      time: 1_700_000_000_000,
      levels: [{ price: 100, qty: 25, side: "bid" }, { price: 101, qty: 30, side: "ask" }],
    });
    expect(ctrl.heatmap.snapshotCount()).toBe(1);

    ctrl.sync({ ...docVisible, indicators: [{ ...hmInd, visible: false }] }, false);
    expect(ctrl.heatmap.snapshotCount()).toBe(1);
    expect(store.getState().charts[chartId].heatmapState).toBeNull();

    ctrl.sync(docVisible, false);
    expect(ctrl.heatmap.snapshotCount()).toBe(1);
    expect(store.getState().charts[chartId].heatmapState).toBe("ready");
    ctrl.dispose();

    const dense = Array.from({ length: 20 }, (_, i) => ({
      x: 10 + i * 0.4,
      entry: { inferredStep: 1, snap: { time: 1_700_000_000_000 + i * 60_000, levels: [{ price: 100, qty: i + 1, side: "bid" as const }] } },
    }));
    const cols = buildHeatmapColumns(dense, 0.4, 800);
    expect(cols.length).toBeGreaterThan(0);
    expect(cols.length).toBeLessThan(dense.length);
    expect(cols.every(c => c.colW >= 2)).toBe(true);
    expect(Math.max(...cols.flatMap(c => c.levels.map(l => l.qty)))).toBe(20);
  });

  it("Footprint visibleBaseStep, clear() while loading, HK venue guard, and BTC -> AAPL stale DOM clear", async () => {
    const barSteps = new Map<number, number>([[1000, 50], [2000, 0.5], [3000, 1.0]]);
    expect(resolveVisibleFootprintBaseStep([2000, 3000], barSteps, 50)).toBe(1.0);
    expect(resolveVisibleFootprintBaseStep([], barSteps, 0.25)).toBe(0.25);

    const states: (string | null)[] = [];
    const fp = new FootprintPrimitive(chartColorsWith(undefined), reason => { states.push(reason); });
    fp.configure({ enabled: true });
    fp.setLoading(true);
    const sampleBar: FootprintBarData = {
      time: 2000, open: 100, high: 102, low: 99, close: 101,
      volume: 10, buyVolume: 6, sellVolume: 4, delta: 2, poc: 101,
      sideKind: "exchange", buyImbalanceRuns: [], sellImbalanceRuns: [],
      levels: [{ price: 101, buyVolume: 6, sellVolume: 4, totalVolume: 10, delta: 2, buyImbalance: false, sellImbalance: false }],
    };
    fp.setData([sampleBar], 2.5);
    expect(fp.currentPriceStep()).toBe(2.5);
    fp.clear();
    expect(fp.currentPriceStep()).toBe(0);
    expect(states).not.toContain("no_trades");

    // Footprint instrument support follows Market capability summary (no hardcoded HK/XHKG venue gate)
    expect(isFootprintSupportedForInstrument({ venueId: "HK", calendarId: "XHKG" })).toBe(true);
    expect(isFootprintSupportedForInstrument({ venueId: "HK", calendarId: "XHKG" }, { loaded: true, trades: false, supportsFootprint: false })).toBe(false);
    expect(isFootprintSupportedForInstrument({ venueId: "HK", calendarId: "XHKG" }, { loaded: true, trades: true, supportsFootprint: true })).toBe(true);
    expect(isFootprintSupportedForInstrument({ venueId: "US", calendarId: "XNYS" }, { loaded: true, trades: false, supportsFootprint: true })).toBe(true);
    expect(isFootprintSupportedForInstrument({ venueId: "okx", calendarId: "24_7" }, { loaded: true, trades: true })).toBe(true);

    const chartId = "chart-dom-switch";
    const btc = fakeInstrument({ instrumentId: "vi1_okx_btc", displaySymbol: "BTCUSDT" });
    const aapl = fakeInstrument({
      identityVersion: 2, instrumentId: "vi2_aapl", venueId: "US", symbol: "AAPL", displaySymbol: "AAPL",
      assetClass: "equity", calendarId: "XNYS",
    });
    const docBtc = fakeDoc({ id: chartId, instrument: btc });
    initChartStore(chartId, docBtc);
    store.setState(state => ({
      capabilities: { ...state.capabilities, [btc.instrumentId]: { trades: true, orderBook: true, liveOrderBook: true, loaded: true } },
    }));

    let pushBookItem!: (item: unknown) => void;
    const ctx = {
      actions: { call: vi.fn(() => Promise.resolve({ capabilities: [] })) },
      streams: {
        subscribe: vi.fn((_name: string, _params: unknown, cb: (item: unknown) => void) => {
          pushBookItem = cb;
          return Promise.resolve({ close: vi.fn() });
        }),
      },
    } as unknown as ModuleContext;

    const ctrl = new OrderFlowController(ctx, chartId, fakeView(), docBtc, true);
    await new Promise(resolve => setTimeout(resolve, 15));
    pushBookItem({ type: "replace", page: { columns: { time: [1_700_000_000_000], bids: [[[65000, 1.5]]], asks: [[[65001, 2.0]]] } } });
    expect(store.getState().charts[chartId].domBook?.bids).toEqual([[65000, 1.5]]);

    ctrl.sync(fakeDoc({ id: chartId, instrument: aapl }), true);
    expect(store.getState().charts[chartId].domBook?.bids).toEqual([]);
    expect(store.getState().charts[chartId].domBook?.asks).toEqual([]);
    expect(store.getState().charts[chartId].domBook?.status).toBe("connecting");
    ctrl.dispose();
  });
});
