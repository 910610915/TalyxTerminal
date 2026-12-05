import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { failure, installLanguage, type ModuleContext } from "@talyx/sdk";
import { ChartStart } from "./ChartStart";
import { signed, trim } from "../rail/WatchlistPanel";

describe("a Chart panel whose chart could not open", () => {
  it("renders a centered recovery state with Retry, Symbol search, Network settings, and the error reason", () => {
    const markup = renderToStaticMarkup(createElement(ChartStart, {
      ctx: {} as ModuleContext,
      problem: "Could not resolve okx:BTC/USDT",
      onPick: async () => {},
      onRetry: async () => {},
    }));
    expect(markup).toContain("chart-topbar");
    expect(markup).toContain("chart-start-card");
    expect(markup).toContain("Chart couldn&#x27;t open");
    expect(markup).toContain("Retry");
    expect(markup).toContain("Symbol search");
    expect(markup).toContain("Network settings");
    expect(markup).toContain("Could not resolve okx:BTC/USDT");
  });
  it("is what a panel shows when its first chart fails, passing onRetry and opening a picked symbol", () => {
    const module = readFileSync(new URL("../module.tsx", import.meta.url), "utf8");
    expect(module).toMatch(/initialLayout\(ctx\)\.then\(show, error => \{[\s\S]*<ChartStart[\s\S]*onRetry=\{[\s\S]*createChart\(ctx, \{ instrumentId: instrument\.instrumentId \}\)[\s\S]*show\(/);
  });
});

describe("Watchlist numeric formatting strips float tails while keeping tiny crypto precision", () => {
  it("normalizes IEEE-754 float tails cleanly", () => {
    expect(trim("513.8389999999999")).toBe("513.839");
    expect(trim("1.1023000000000001")).toBe("1.1023");
    expect(trim("0.06129000")).toBe("0.06129");
    expect(signed("513.8389999999999")).toBe("+513.839");
    expect(signed("0.000000")).toBe("0");
  });
  it("preserves small-price crypto in plain decimal form", () => {
    expect(trim("0.0000001234")).toBe("0.0000001234");
    expect(signed("-0.0000000000568")).toBe("-0.0000000000568");
  });
});

describe("SDK connection_lost failure message localization", () => {
  it("uses the platform dictionary for connection_lost", () => {
    const zh = JSON.parse(readFileSync(new URL("../../../../host/locales/zh-CN.json", import.meta.url), "utf8"));
    try {
      installLanguage("zh-CN", { platform: zh });
      expect(failure("connection_lost").message).toBe("与 TALYX 的连接已断开，重连后再试。");
    } finally {
      installLanguage("en", {});
    }
    expect(failure("connection_lost").message).toBe("The connection to TALYX was lost. Try again once it reconnects.");
  });
});
