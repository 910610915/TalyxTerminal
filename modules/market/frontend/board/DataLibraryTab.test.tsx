import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { buildLibraryChartObjectId } from "./DataLibraryTab";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const boardFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/market/frontend/board`;

describe("DataLibraryTab chart open target helpers", () => {
  it("preserves timeframe, priceBasis, and importId for single-symbol, multi-symbol, and regular datasets", () => {
    const singleImport = {
      venue: "FX",
      priceBasis: "last",
      sampleInstrumentId: "vi2_xauusd",
      dataset: { kind: "import:mt5-xau-1234", timeframe: "1m", importId: "mt5-xau-1234" },
    };
    const regularBinance1m = {
      venue: "binance",
      priceBasis: "last",
      sampleInstrumentId: "vi1_btc",
      dataset: { kind: "ohlcv", timeframe: "1m", importId: null },
    };
    const regularBinanceMark1h = {
      venue: "binance",
      priceBasis: "mark",
      sampleInstrumentId: "vi1_btc",
      dataset: { kind: "ohlcv", timeframe: "1h", importId: null },
    };
    const regularBinanceLast1h = {
      venue: "binance",
      priceBasis: "last",
      sampleInstrumentId: "vi1_btc",
      dataset: { kind: "ohlcv", timeframe: "1h", importId: null },
    };
    const regularBinancePremium1h = {
      venue: "binance",
      priceBasis: "premium",
      sampleInstrumentId: "vi1_btc",
      dataset: { kind: "ohlcv", timeframe: "1h", importId: null },
    };
    const all = [singleImport, regularBinance1m, regularBinanceMark1h, regularBinanceLast1h, regularBinancePremium1h];

    expect(buildLibraryChartObjectId(singleImport, all)).toBe("instrument:vi2_xauusd/1m;import=mt5-xau-1234");
    expect(buildLibraryChartObjectId(singleImport, all, { instrumentId: "vi2_eurusd", timeframe: "5m" })).toBe(
      "instrument:vi2_eurusd/5m;import=mt5-xau-1234",
    );
    expect(buildLibraryChartObjectId(regularBinance1m, all)).toBe("instrument:vi1_btc/1m");
    expect(buildLibraryChartObjectId(regularBinanceMark1h, all)).toBe("instrument:vi1_btc/1h;basis=mark");
    expect(buildLibraryChartObjectId(regularBinanceLast1h, all)).toBe("instrument:vi1_btc/1h;basis=last");
    expect(buildLibraryChartObjectId(regularBinancePremium1h, all)).toBe("instrument:vi1_btc/1h");
    expect(buildLibraryChartObjectId({ venue: "FX", priceBasis: "last" }, all)).toBeNull();
  });
});

describe("DataLibraryTab DOM: single-symbol direct open and multi-symbol import picker", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin = "";
  let cacheDir = "";

  const fixtureHtml = `<!doctype html><html><head><meta charset="utf-8"></head><body><div id="root"></div><script type="module">
    import React, { useRef } from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { DataLibraryTab } from "${boardFs}/DataLibraryTab.tsx";

    window.__targets = [];
    window.__panelCalls = [];

    const library = {
      now: "1776000000000000000",
      imports: [
        { importId: "imp-one", name: "XAUUSD 1m", createdAt: "1776000000000000000", rows: 120 },
        { importId: "imp-mixed", name: "XAUUSD 15m + Ticks", createdAt: "1776000000000000000", rows: 420 },
        { importId: "imp-multi", name: "FX Basket", createdAt: "1776000000000000000", rows: 360 },
        { importId: "imp-big", name: "Big Basket", createdAt: "1776000000000000000", rows: 5000 },
      ],
      datasets: [
        {
          id: "import:imp-one",
          dataset: "FX",
          kind: "import:imp-one",
          capability: "ohlcv",
          timeframe: "1m",
          priceBasis: "last",
          sampleInstrumentId: "vi2_xau",
          sampleInstruments: [
            { instrumentId: "vi2_xau", symbol: "XAUUSD", displaySymbol: "XAUUSD", timeframe: "1m" },
          ],
          importId: "imp-one",
          instruments: 1,
          rows: 120,
          bytes: 8192,
          fillableGaps: 0,
          first: "2022-05-10T00:00:00Z",
          last: "2022-05-10T02:00:00Z",
          sources: ["import:imp-one"],
          statuses: { current: 1 },
          held: [],
          density: [1],
        },
        {
          id: "import:imp-mixed",
          dataset: "FX",
          kind: "import:imp-mixed",
          capability: "ohlcv",
          timeframe: "15m",
          priceBasis: "last",
          sampleInstrumentId: "vi2_xau",
          sampleInstruments: [
            { instrumentId: "vi2_xau", symbol: "XAUUSD", displaySymbol: "XAUUSD", timeframe: "15m" },
          ],
          importId: "imp-mixed",
          instruments: 3,
          rows: 420,
          bytes: 16384,
          fillableGaps: 0,
          first: "2022-05-10T00:00:00Z",
          last: "2022-05-10T06:00:00Z",
          sources: ["import:imp-mixed"],
          statuses: { current: 3 },
          held: [],
          density: [1],
        },
        {
          id: "import:imp-multi",
          dataset: "FX",
          kind: "import:imp-multi",
          capability: "ohlcv",
          timeframe: "5m",
          priceBasis: "last",
          sampleInstrumentId: "vi2_eur",
          sampleInstruments: [
            { instrumentId: "vi2_eur", symbol: "EURUSD", displaySymbol: "EURUSD", timeframe: "5m" },
            { instrumentId: "vi2_gbp", symbol: "GBPUSD", displaySymbol: "GBPUSD", timeframe: "5m" },
            { instrumentId: "vi2_xau", symbol: "XAUUSD", displaySymbol: "XAUUSD", timeframe: "5m" },
          ],
          importId: "imp-multi",
          instruments: 3,
          rows: 360,
          bytes: 24576,
          fillableGaps: 0,
          first: "2022-05-10T00:00:00Z",
          last: "2022-05-11T00:00:00Z",
          sources: ["import:imp-multi"],
          statuses: { current: 3 },
          held: [],
          density: [1],
        },
        {
          id: "import:imp-big",
          dataset: "US",
          kind: "import:imp-big",
          capability: "ohlcv",
          timeframe: "1d",
          priceBasis: "last",
          sampleInstrumentId: "vi2_aaa",
          sampleInstruments: [
            { instrumentId: "vi2_aaa", symbol: "AAA", displaySymbol: "AAA", timeframe: "1d" },
            { instrumentId: "vi2_bbb", symbol: "BBB", displaySymbol: "BBB", timeframe: "1d" },
          ],
          sampleInstrumentsTruncated: true,
          importId: "imp-big",
          instruments: 250,
          rows: 5000,
          bytes: 120000,
          fillableGaps: 0,
          first: "2022-01-03",
          last: "2023-12-29",
          sources: ["import:imp-big"],
          statuses: { current: 250 },
          held: [],
          density: [1],
        },
      ],
    };

    const ctx = {
      platform: {
        panels: {
          openTarget(arg) {
            window.__targets.push(arg);
            return Promise.resolve({});
          },
        },
      },
      routes: {
        async fetch(route, init) {
          const body = JSON.parse(init.body);
          window.__panelCalls.push({ route, body });
          if (route === "panel" && body.op === "library" && body.dataset === "import:imp-big") {
            const cols = [
              "instrumentId", "symbol", "venue", "kind", "timeframe", "priceBasis", "rows", "first", "last",
              "gaps", "bytes", "source", "status", "name", "delistedAt", "importId", "former", "provider",
              "key", "metricLabel", "capability", "sessionScope",
            ];
            const rows = body.query.toUpperCase().includes("NVDA")
              ? [["vi2_nvda", "NVDA", "US", "import:imp-big", "1d", "last", 500, "2022-01-03", "2023-12-29", 0, 4096, "import:imp-big", "current", "NVIDIA", null, "imp-big", null, null, null, null, "ohlcv", "regular"]]
              : [];
            return new Response(JSON.stringify({ series: { columns: cols, rows }, next: null }), {
              status: 200,
              headers: { "content-type": "application/json" },
            });
          }
          return new Response(JSON.stringify({}), { status: 200, headers: { "content-type": "application/json" } });
        },
      },
    };

    function App() {
      const escRef = useRef(null);
      return React.createElement(TxRoot, null,
        React.createElement(ModuleContextProvider.Provider, { value: ctx },
          React.createElement(DataLibraryTab, {
            library,
            loaded: true,
            loadError: null,
            jobs: [],
            recordings: [],
            sources: [],
            autoUpdate: true,
            narrow: false,
            active: true,
            onOpenGet: () => undefined,
            onRefresh: () => undefined,
            onExport: () => undefined,
            onUpdateAll: () => undefined,
            busyUpdate: false,
            onEscapeRef: escRef,
          }),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script></body></html>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-market-library-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "market-library-fixtures",
        configureServer(dev) {
          dev.middlewares.use("/__mkt_library__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, fixtureHtml));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 0, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("Expected TCP server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext();
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    try {
      rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      // Windows Vite/esbuild may briefly retain a handle inside the temp cache directory.
    }
  }, 60_000);

  it("opens single-symbol imports in 1 click, shows a symbol picker for multi-symbol imports, and searches truncated datasets", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__mkt_library__`);
    await page.getByRole("button", { name: "Open in Chart" }).waitFor({ timeout: 15_000 });

    // 1. First row is single-symbol import (imp-one, 1m): direct 1-click opens Chart with timeframe + importId
    await page.getByRole("button", { name: "Open in Chart" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __targets: { objectId?: string }[] }).__targets.length === 1,
    );
    const firstTarget = await page.evaluate(() => (window as unknown as { __targets: { objectId: string }[] }).__targets[0]);
    expect(firstTarget?.objectId).toBe("instrument:vi2_xau/1m;import=imp-one");

    // 1b. Mixed OHLCV + ticks import with only 1 OHLCV series (imp-mixed, instruments=3, sampleInstruments=1): direct 1-click open!
    await page.locator("td.k", { hasText: "Imported · 15-minute bars" }).click();
    await page.getByRole("button", { name: "Open in Chart" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __targets: { objectId?: string }[] }).__targets.length === 2,
    );
    const mixedTarget = await page.evaluate(() => (window as unknown as { __targets: { objectId: string }[] }).__targets[1]);
    expect(mixedTarget?.objectId).toBe("instrument:vi2_xau/15m;import=imp-mixed");

    // 2. Select multi-symbol import (imp-multi, 5m): clicking Open in Chart opens picker popover, picking XAUUSD opens it
    await page.locator("td.k", { hasText: "Imported · 5-minute bars" }).click();
    await page.getByRole("button", { name: "Open in Chart" }).click();
    await page.getByRole("button", { name: "XAUUSD" }).waitFor({ timeout: 5_000 });
    expect(await page.getByRole("button", { name: "EURUSD" }).isVisible()).toBe(true);
    expect(await page.getByRole("button", { name: "GBPUSD" }).isVisible()).toBe(true);
    await page.getByRole("button", { name: "XAUUSD" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __targets: { objectId?: string }[] }).__targets.length === 3,
    );
    const secondTarget = await page.evaluate(() => (window as unknown as { __targets: { objectId: string }[] }).__targets[2]);
    expect(secondTarget?.objectId).toBe("instrument:vi2_xau/5m;import=imp-multi");

    // 3. Select truncated multi-symbol import (imp-big, 250 symbols): search box queries panel:library and opens NVDA
    await page.locator("td.k", { hasText: "Imported · Daily bars" }).click();
    await page.getByRole("button", { name: "Open in Chart" }).click();
    const search = page.getByPlaceholder("Search symbols…");
    await search.waitFor({ timeout: 5_000 });
    await search.fill("NVDA");
    await page.getByRole("button", { name: "NVDA" }).waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "NVDA" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __targets: { objectId?: string }[] }).__targets.length === 4,
    );
    const thirdTarget = await page.evaluate(() => (window as unknown as { __targets: { objectId: string }[] }).__targets[3]);
    expect(thirdTarget?.objectId).toBe("instrument:vi2_nvda/1d;import=imp-big");

    await page.close();
  }, 30_000);
});
