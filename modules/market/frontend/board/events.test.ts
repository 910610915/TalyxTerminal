import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { EventsCalendar } from "./EventsCalendar";
import { EventsReaderPane } from "./EventsReader";
import {
  formatCalendarFigure,
  formatEarningsEps,
  formatProviderName,
  formatRegion,
  patchProviderEnabled,
} from "./eventsHelpers";
import { safeExternalUrl, sanitizePlainText } from "./textSanitize";
import type { BoardEventRow } from "./types";

describe("Events fixes: CH region, i18n provider names, future earnings alignment, HTML sanitization, provider rollback", () => {
  it("never mis-maps Switzerland CH to China CN", () => {
    expect(formatRegion({ country: "CH", currency: "CHF", provider: "wscn_calendar", kind: "macro" })).toBe("CH");
    expect(formatRegion({ country: "CHF", provider: "forexfactory", kind: "macro" })).toBe("CH");
    expect(formatRegion({ country: "CH", provider: "wscn_calendar", kind: "macro", meta: { countryName: "瑞士" } })).toBe("CH");
    expect(formatRegion({ country: "CN", provider: "wscn_calendar", kind: "macro", meta: { countryName: "中国" } })).toBe("CN");
  });

  it("localizes provider names via t() with zero hardcoded Chinese provider map in source", () => {
    expect(formatProviderName("wscn")).toBe("WallstreetCN");
    expect(formatProviderName("eastmoney_live")).toBe("Eastmoney Flash");
    expect(formatProviderName("nasdaq_earnings")).toBe("Nasdaq Earnings");
    expect(formatProviderName("hkexnews")).toBe("HKEXnews");

    const src = readFileSync(resolve(__dirname, "eventsHelpers.ts"), "utf-8");
    expect(src).not.toContain("华尔街见闻");
    expect(src).not.toContain("东财快讯");
    expect(src).not.toContain("纳斯达克财报");
  });

  it("renders em-dash placeholder for missing calendar figures and fixed colgroup for Nasdaq future rows", () => {
    expect(formatCalendarFigure(null)).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("")).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("--")).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("N/A")).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("$1.52")).toEqual({ text: "$1.52", empty: false });

    const futureEarnings: BoardEventRow = {
      id: "nasdaq-future-1",
      kind: "earnings",
      time: "2026-12-08T21:00:00Z",
      title: "NVDA Q3 Earnings",
      symbol: "NVDA",
      instrumentId: "inst-nvda",
      country: "US",
      importance: 3,
      provider: "nasdaq_earnings",
      actual: null,
      forecast: "$0.82",
      previous: null,
      meta: { companyName: "NVIDIA Corp" },
    };

    const html = renderToStaticMarkup(
      createElement(EventsCalendar, {
        calScrollRef: { current: null },
        rangeMode: "7d",
        only: "all",
        region: "all",
        impMode: "all",
        calQuery: "",
        loading: false,
        syncingCalendar: false,
        calErrMsg: null,
        calItemsCount: 1,
        baseCalCount: 1,
        calFiltered: false,
        mine: false,
        calGroups: [{ key: "2026-12-08", label: "Tomorrow · 12-08", isToday: false, rows: [futureEarnings] }],
        nowDate: new Date("2026-12-07T10:00:00Z"),
        nowMs: Date.parse("2026-12-07T10:00:00Z"),
        openInst: null,
        onRangeChange: () => undefined,
        onOnlyChange: () => undefined,
        onRegionChange: () => undefined,
        onImpChange: () => undefined,
        onQueryChange: () => undefined,
        onRetry: () => undefined,
        onResetFilters: () => undefined,
        onResetMineAndFilters: () => undefined,
        onOpenSymbol: () => undefined,
        onCloseInst: () => undefined,
      }),
    );

    expect(html).toContain("<colgroup>");
    expect(html).toContain("mkb-ev2-cg-val");
    // Actual (empty -> —), Forecast ($0.82), Previous (empty -> —)
    expect(html).toContain(">—<");
    expect(html).toContain(">$0.82<");
  });

  it("distinguishes actual EPS from forecast EPS on US overview earnings summary", () => {
    expect(formatEarningsEps("$2.10", "$1.95")).toEqual({ text: "$2.10", isEstimate: false });
    expect(formatEarningsEps(null, "$1.95")).toEqual({ text: "Est. $1.95", isEstimate: true });
    expect(formatEarningsEps("", "--")).toEqual({ text: "—", isEstimate: false });
  });

  it("strips raw HTML tags and decodes HTML entities cleanly", () => {
    expect(sanitizePlainText("<p>Fed holds rates &amp; signals &quot;patience&quot; &#39;26</p>")).toBe(
      "Fed holds rates & signals \"patience\" '26",
    );
    expect(sanitizePlainText("&lt;div&gt;Breaking&nbsp;<b>News</b>&lt;/div&gt;")).toBe("Breaking News");
    expect(sanitizePlainText("<script>alert(1)</script><p>Line 1</p><p>Line 2</p>", true)).toBe("Line 1\nLine 2");
  });

  it("supports immutable optimistic toggle and rollback for event providers", () => {
    const initial = [
      { id: "wscn", name: "WSCN", lang: "zh", category: "news", enabled: true },
      { id: "cnbc", name: "CNBC", lang: "en", category: "news", enabled: false },
    ];
    const toggled = patchProviderEnabled(initial, "cnbc", true);
    expect(toggled[1]!.enabled).toBe(true);
    expect(initial[1]!.enabled).toBe(false);

    const rolledBack = patchProviderEnabled(toggled, "cnbc", false);
    expect(rolledBack[1]!.enabled).toBe(false);
  });

  it("validates external href URLs strictly to http/https and omits dangerous schemes in EventsReaderPane", () => {
    expect(safeExternalUrl("https://www.sec.gov/Archives/edgar/a.htm")).toBe("https://www.sec.gov/Archives/edgar/a.htm");
    expect(safeExternalUrl("http://example.com/news?x=1")).toBe("http://example.com/news?x=1");
    expect(safeExternalUrl("javascript:alert(1)")).toBeNull();
    expect(safeExternalUrl("JAVASCRIPT:alert(1)")).toBeNull();
    expect(safeExternalUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
    expect(safeExternalUrl("file:///C:/Windows/win.ini")).toBeNull();
    expect(safeExternalUrl("not a url")).toBeNull();
    expect(safeExternalUrl(null)).toBeNull();

    const ev: BoardEventRow = {
      id: "ev-xss",
      kind: "news",
      time: "2026-12-08T10:00:00Z",
      title: "Headline",
      importance: 2,
      provider: "cnbc",
      url: "javascript:alert(1)",
    };
    const htmlUnsafe = renderToStaticMarkup(
      createElement(EventsReaderPane, {
        streamKind: "all",
        streamMarket: "all",
        streamQuery: "",
        mine: false,
        providers: [],
        loading: false,
        syncingStream: false,
        streamErrMsg: null,
        streamItemsCount: 0,
        baseStreamCount: 0,
        streamFiltered: false,
        streamGroups: [],
        reader: { event: ev, title: "Headline", body: "Safe text", url: "javascript:alert(1)", loading: false },
        onStreamKindChange: () => undefined,
        onStreamMarketChange: () => undefined,
        onStreamQueryChange: () => undefined,
        onMineChange: () => undefined,
        onToggleProvider: () => undefined,
        onRefresh: () => undefined,
        onResetFilters: () => undefined,
        onResetMineAndFilters: () => undefined,
        onOpenBody: () => undefined,
        onOpenSymbol: () => undefined,
        onCloseReader: () => undefined,
      }),
    );
    expect(htmlUnsafe).not.toContain("javascript:");
    expect(htmlUnsafe).not.toContain("mkb-ev2-ext-link");

    const htmlSafe = renderToStaticMarkup(
      createElement(EventsReaderPane, {
        streamKind: "all",
        streamMarket: "all",
        streamQuery: "",
        mine: false,
        providers: [],
        loading: false,
        syncingStream: false,
        streamErrMsg: null,
        streamItemsCount: 0,
        baseStreamCount: 0,
        streamFiltered: false,
        streamGroups: [],
        reader: { event: ev, title: "Headline", body: "Safe text", url: "https://example.com/a", loading: false },
        onStreamKindChange: () => undefined,
        onStreamMarketChange: () => undefined,
        onStreamQueryChange: () => undefined,
        onMineChange: () => undefined,
        onToggleProvider: () => undefined,
        onRefresh: () => undefined,
        onResetFilters: () => undefined,
        onResetMineAndFilters: () => undefined,
        onOpenBody: () => undefined,
        onOpenSymbol: () => undefined,
        onCloseReader: () => undefined,
      }),
    );
    expect(htmlSafe).toContain('href="https://example.com/a"');
  });
});
