import { describe, expect, it } from "vitest";
import {
  formatCalendarFigure,
  formatEarningsEps,
  formatProviderName,
  formatRegion,
  matchesStreamMarket,
  patchProviderEnabled,
} from "./eventsHelpers";
import { safeExternalUrl, sanitizePlainText } from "./textSanitize";

describe("Events helpers: region, provider names, figures, HTML sanitization, provider rollback, URL validation", () => {
  it("never mis-maps Switzerland CH to China CN", () => {
    expect(formatRegion({ country: "CH", currency: "CHF", provider: "wscn_calendar", kind: "macro" })).toBe("CH");
    expect(formatRegion({ country: "CHF", provider: "forexfactory", kind: "macro" })).toBe("CH");
    expect(formatRegion({ country: "CH", provider: "wscn_calendar", kind: "macro", meta: { countryName: "瑞士" } })).toBe("CH");
    expect(formatRegion({ country: "CN", provider: "wscn_calendar", kind: "macro", meta: { countryName: "中国" } })).toBe("CN");
  });

  it("localizes provider names via t()", () => {
    expect(formatProviderName("wscn")).toBe("WallstreetCN");
    expect(formatProviderName("eastmoney_live")).toBe("Eastmoney Flash");
    expect(formatProviderName("nasdaq_earnings")).toBe("Nasdaq Earnings");
    expect(formatProviderName("hkexnews")).toBe("HKEXnews");
  });

  it("renders em-dash placeholder for missing calendar figures", () => {
    expect(formatCalendarFigure(null)).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("")).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("--")).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("N/A")).toEqual({ text: "—", empty: true });
    expect(formatCalendarFigure("$1.52")).toEqual({ text: "$1.52", empty: false });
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

  it("validates external href URLs strictly to http/https", () => {
    expect(safeExternalUrl("https://www.sec.gov/Archives/edgar/a.htm")).toBe("https://www.sec.gov/Archives/edgar/a.htm");
    expect(safeExternalUrl("http://example.com/news?x=1")).toBe("http://example.com/news?x=1");
    expect(safeExternalUrl("javascript:alert(1)")).toBeNull();
    expect(safeExternalUrl("JAVASCRIPT:alert(1)")).toBeNull();
    expect(safeExternalUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
    expect(safeExternalUrl("file:///C:/Windows/win.ini")).toBeNull();
    expect(safeExternalUrl("not a url")).toBeNull();
    expect(safeExternalUrl(null)).toBeNull();
  });

  it("normalizes TW / TWD / Taiwan region names and keeps .TW/.TWO out of US stream filter", () => {
    expect(formatRegion({ country: "TWD", provider: "forexfactory", kind: "macro" })).toBe("TW");
    expect(formatRegion({ country: "TW", currency: "TWD", provider: "wscn_calendar", kind: "macro" })).toBe("TW");
    expect(formatRegion({ country: "", provider: "wscn_calendar", kind: "macro", meta: { countryName: "台湾" } })).toBe("TW");
    expect(formatRegion({ country: "", provider: "wscn_calendar", kind: "macro", meta: { countryName: "中国台湾" } })).toBe("TW");
    expect(formatRegion({ country: "", provider: "forexfactory", kind: "macro", meta: { countryName: "Taiwan" } })).toBe("TW");

    expect(
      matchesStreamMarket(
        { id: "e1", kind: "news", provider: "custom", title: "TSMC", summary: "", symbol: "2330.TW", importance: 2, time: "2026-12-24T01:00:00Z" },
        "US",
      ),
    ).toBe(false);
    expect(
      matchesStreamMarket(
        { id: "e2", kind: "news", provider: "custom", title: "GlobalWafers", summary: "", symbol: "6488.TWO", importance: 2, time: "2026-12-24T01:00:00Z" },
        "US",
      ),
    ).toBe(false);
  });
});
