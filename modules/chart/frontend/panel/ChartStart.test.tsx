import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { ChartStart } from "./ChartStart";

describe("a Chart panel whose chart could not open", () => {
  it("keeps the top bar's symbol search and says why", () => {
    const markup = renderToStaticMarkup(createElement(ChartStart, { ctx: {} as ModuleContext, problem: "Could not resolve okx:BTC/USDT", onPick: async () => {} }));
    expect(markup).toContain("chart-topbar");
    expect(markup).toContain("Symbol search");
    expect(markup).toContain("Could not resolve okx:BTC/USDT");
  });
  it("is what a panel shows when its first chart fails, and a symbol picked there opens the chart", () => {
    const module = readFileSync(new URL("../module.tsx", import.meta.url), "utf8");
    expect(module).toMatch(/initialLayout\(ctx\)\.then\(show, error => \{[\s\S]*<ChartStart[\s\S]*createChart\(ctx, \{ instrumentId: instrument\.instrumentId \}\)[\s\S]*show\(/);
  });
});
