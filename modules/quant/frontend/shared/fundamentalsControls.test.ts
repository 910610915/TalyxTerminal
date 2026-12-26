import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { DataSettings } from "../objects";
import { clearStaleUniverseFields } from "../data/dataHelpers";
import {
  buildFundamentalsDataNotes,
  formatSourceDisplayName,
  isEquityUniverse,
} from "./FundamentalsControls";
import { parsePrecheckIntercept } from "./PrecheckDialogs";
import { dataChanged, dataDiffEntries } from "./Workbench";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const quantFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/quant/frontend`;

describe("D1 Fundamentals frontend helpers & visual restraint guards", () => {
  it("shows Filing dates controls only for universes that can contain equities", () => {
    expect(isEquityUniverse({ symbols: ["BINANCE:BTC/USDT"] }, ["CN"])).toBe(true);
    expect(isEquityUniverse({ symbols: ["US:AAPL"] }, ["CRYPTO_SPOT"])).toBe(false);
    expect(isEquityUniverse({ symbols: ["US:AAPL"] }, ["FX", "MT5_CFD"])).toBe(false);

    expect(isEquityUniverse({ symbols: ["US:AAPL"] })).toBe(true);
    expect(isEquityUniverse({ symbols: ["CN:600519.SH"] })).toBe(true);
    expect(isEquityUniverse({ symbols: ["BINANCE:BTC/USDT", "OKX:ETH/USDT"] })).toBe(false);
    expect(isEquityUniverse({ symbols: ["FX:EURUSD", "EURUSD=X"] })).toBe(false);
    expect(isEquityUniverse({ symbols: ["MT5:XAUUSD", "CL=F", "^GSPC"] })).toBe(false);
    expect(isEquityUniverse({ symbols: ["BINANCE:BTC/USDT", "US:AAPL"] })).toBe(true);

    expect(isEquityUniverse({
      symbols: [{ instrument: { instrumentId: "US:MSFT", symbol: "MSFT", displaySymbol: "MSFT", venueId: "US", assetClass: "equity", marketType: "spot" } }],
    })).toBe(true);
    expect(isEquityUniverse({
      symbols: [{ instrumentId: "CN:000001.SZ", symbol: "000001.SZ", displaySymbol: "000001.SZ", venueId: "CN", assetClass: "equity", marketType: "spot" } as never],
    })).toBe(true);
    expect(isEquityUniverse({
      symbols: [{ instrument: { instrumentId: "BINANCE:BTC/USDT", symbol: "BTC/USDT", displaySymbol: "BTC/USDT", venueId: "BINANCE", assetClass: "crypto", marketType: "spot" } }],
    })).toBe(false);
    expect(isEquityUniverse({
      symbols: [{ instrument: { instrumentId: "FX:EURUSD", symbol: "EURUSD", displaySymbol: "EURUSD", venueId: "FX", assetClass: "fx", marketType: "spot" } }],
    })).toBe(false);
  });

  it("tracks filingDateMode and rawFinancials changes in dataChanged and dataDiffEntries", () => {
    const base: DataSettings = {
      symbols: ["CN:600519.SH"],
      timeframe: "1d",
      since: "2024-01-01",
      until: "2024-12-31",
    };
    expect(dataChanged({ ...base, filingDateMode: "strict", rawFinancials: [] }, base)).toBe(false);
    expect(dataDiffEntries({ ...base, filingDateMode: "strict", rawFinancials: [] }, base)).toEqual([]);

    const withStat: DataSettings = { ...base, filingDateMode: "statutory_lag" };
    expect(dataChanged(withStat, base)).toBe(true);
    expect(dataDiffEntries(withStat, base)).toContainEqual({
      label: "Filing dates",
      before: "Actual filing date only",
      after: "Statutory deadline when unavailable",
    });

    const withRaw: DataSettings = {
      ...base,
      rawFinancials: [{ alias: "def_rev", metric: "raw:sec:us-gaap:DeferredRevenue" }],
    };
    expect(dataChanged(withRaw, base)).toBe(true);
    expect(dataDiffEntries(withRaw, base)).toContainEqual({
      label: "Raw financial fields",
      before: "None",
      after: "1 items",
    });
  });

  it("passes through Market source names, falls back gracefully to sourceId, and clears equity fundamentals fields on non-equity switch", () => {
    expect(formatSourceDisplayName("Eastmoney F10")).toBe("Eastmoney F10");
    expect(formatSourceDisplayName("BaoStock")).toBe("BaoStock");
    expect(formatSourceDisplayName("Tushare Pro")).toBe("Tushare Pro");
    expect(formatSourceDisplayName("SEC EDGAR")).toBe("SEC EDGAR");
    expect(formatSourceDisplayName("eastmoney")).toBe("eastmoney");
    expect(formatSourceDisplayName("statutory_lag")).toBe("Statutory deadline");

    const prevEq: DataSettings = {
      symbols: ["CN:600519.SH"],
      filingDateMode: "statutory_lag",
      rawFinancials: [{ alias: "def_rev", metric: "raw:sec:DeferredRevenue" }],
      extras: ["financials", "funding"],
    };
    const nextCrypto: DataSettings = {
      ...prevEq,
      symbols: ["BINANCE:BTC/USDT"],
    };
    const cleaned = clearStaleUniverseFields(prevEq, nextCrypto);
    expect(cleaned.filingDateMode).toBeNull();
    expect(cleaned.rawFinancials).toBeNull();
    expect(cleaned.extras).toBeNull();

    const parsedFill = parsePrecheckIntercept({
      code: "fill_too_large",
      message: "Financial fill too large",
      details: {
        code: "financials_fill_too_large",
        estimatedSeconds: 185,
        limitSeconds: 60,
        symbolCount: 120,
      },
    });
    expect(parsedFill).toEqual({
      kind: "financials_fill_too_large",
      message: "Financial fill too large",
      estimatedSeconds: 185,
      limitSeconds: 60,
      symbolCount: 120,
    });
  });

  it("synthesizes live-localized FundamentalsDataNotes from structured fields and falls back only on legacy runs", () => {
    // 1) Strict mode synthesizes from structured fields (ignoring stale persisted footnotes)
    expect(buildFundamentalsDataNotes({
      filingDateMode: "strict",
      statutoryLagUsed: false,
      footnotes: ["Stale persisted footnote from another language"],
    })).toEqual([
      "Filing date mode: actual filing date only (strict PIT).",
    ]);

    // 2) Statutory lag mode with sources (deduped + formatted) + dropped rows + ADR guard (capped at 10) + stale + missing FX
    const adrSyms = Array.from({ length: 12 }, (_, i) => `ADR${i + 1}`);
    const fullNotes = buildFundamentalsDataNotes({
      filingDateMode: "statutory_lag",
      statutoryLagUsed: true,
      statutoryLagSources: ["Eastmoney F10", "Eastmoney F10", "statutory_lag"],
      droppedMissingKnownAtCount: 7,
      adrGuardedSymbols: adrSyms,
      staleDecayedCount: 14,
      missingReportingFx: ["EUR", "JPY"],
      footnotes: ["Ignored persisted text"],
    });
    expect(fullNotes).toEqual([
      "Filing date mode: statutory deadline when unavailable (Eastmoney F10, Statutory deadline); restated figures may be reflected and delisted stocks are excluded.",
      "Dropped 7 financial rows lacking a valid publication timestamp.",
      `Valuation multiples (#30-#36) blanked to NaN for SEC 20-F ADR symbols (${adrSyms.slice(0, 10).join(", ")}) due to unavailable ordinary-to-ADS share ratios in free filings.`,
      "Expired stale financial readings decayed to NaN (14 observations beyond 195/230d quarterly or 400/510d annual limits).",
      "Missing FX series for reporting currencies (EUR, JPY); cross-currency valuation multiples for affected symbols evaluated to NaN.",
    ]);

    // 3) Statutory lag with empty sources falls back to "Statutory deadline"
    expect(buildFundamentalsDataNotes({
      filingDateMode: "statutory_lag",
      statutoryLagUsed: true,
      statutoryLagSources: [],
    })).toEqual([
      "Filing date mode: statutory deadline when unavailable (Statutory deadline); restated figures may be reflected and delisted stocks are excluded.",
    ]);

    // 4) Legacy run lacking structured fields falls back cleanly to meta.footnotes
    expect(buildFundamentalsDataNotes({
      footnotes: ["Legacy note 1", "Legacy note 2"],
    })).toEqual(["Legacy note 1", "Legacy note 2"]);

    // 5) Null/undefined/empty yields []
    expect(buildFundamentalsDataNotes(null)).toEqual([]);
    expect(buildFundamentalsDataNotes(undefined)).toEqual([]);
    expect(buildFundamentalsDataNotes({})).toEqual([]);
  });
});

describe("D1 Fundamentals real Chromium DOM tests", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const controlsFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { FundamentalsControls, FundamentalsDataNotes, StatutoryLagNoticeLine } from "${quantFs}/shared/FundamentalsControls.tsx";
    import { PrecheckDialogs, parsePrecheckIntercept } from "${quantFs}/shared/PrecheckDialogs.tsx";
    import { SignalFormulaBar } from "${quantFs}/signal/SignalFormulaBar.tsx";

    window.__patches = [];
    window.__autoFillConfirmed = 0;
    window.__mountedViews = [];
    window.__formulaVal = "";

    function Harness() {
      const [data, setData] = useState({
        symbols: ["CN:600519.SH"],
        timeframe: "1d",
        since: "2024-01-01",
        freezeId: "frz_pinned",
        filingDateMode: "strict",
        rawFinancials: [{ alias: "init_f", metric: "raw:sec:InitMetric" }],
      });
      const [ctxMode, setCtxMode] = useState("signal");
      const [intercept, setIntercept] = useState(null);
      const [formula, setFormula] = useState("");
      window.__setCtxMode = setCtxMode;
      window.__triggerFillTooLarge = () => {
        setIntercept(parsePrecheckIntercept({
          code: "fill_too_large",
          message: "Too large",
          details: { code: "financials_fill_too_large", estimatedSeconds: 180, limitSeconds: 60, symbolCount: 45 },
        }));
      };
      const fakeCtx = {
        views: { mount(id) { window.__mountedViews.push(id); } },
      };
      return React.createElement(TxRoot, null,
        React.createElement("div", { "data-testid": "controls-wrap" },
          React.createElement(FundamentalsControls, {
            data,
            context: ctxMode,
            onDataChange(patch) {
              window.__patches.push(patch);
              setData(prev => ({ ...prev, ...patch }));
            },
          }),
          React.createElement("div", { "data-testid": "notice-mapped" },
            React.createElement(StatutoryLagNoticeLine, { notice: { filingDateMode: "statutory_lag", statutoryLagSources: ["Eastmoney F10", "BaoStock"] } }),
          ),
          React.createElement("div", { "data-testid": "notice-fallback" },
            React.createElement(StatutoryLagNoticeLine, { notice: { filingDateMode: "statutory_lag", statutoryLagSources: [] } }),
          ),
          React.createElement("div", { "data-testid": "data-notes-structured" },
            React.createElement(FundamentalsDataNotes, {
              meta: {
                filingDateMode: "statutory_lag",
                statutoryLagUsed: true,
                statutoryLagSources: ["Eastmoney F10"],
                droppedMissingKnownAtCount: 3,
                staleDecayedCount: 9,
                footnotes: ["Stale persisted English text"],
              },
            }),
          ),
          React.createElement("div", { "data-testid": "data-notes-legacy" },
            React.createElement(FundamentalsDataNotes, {
              meta: { footnotes: ["Legacy persisted note"] },
            }),
          ),
        ),
        React.createElement(SignalFormulaBar, {
          value: formula,
          error: null,
          warnings: [],
          validating: false,
          operators: [{ name: "CSRank", group: "Across names", signature: "CSRank(x)", help: "Cross-sectional rank" }],
          fields: ["$close", "$pe_ttm"],
          fieldSpecs: [
            { name: "$close", group: "market", label: "Close", cadence: "Bar", help: "Closing price" },
            { name: "$pe_ttm", group: "fundamentals", label: "P/E (TTM)", cadence: "Daily", help: "Price to earnings" },
          ],
          libraryKeys: [],
          onChange(next) { setFormula(next); window.__formulaVal = next; },
          onRun() {},
          onWriteAsCode() {},
          writingCode: false,
        }),
        React.createElement(PrecheckDialogs, {
          ctx: fakeCtx,
          intercept,
          onClose() { setIntercept(null); },
          onPaymentCompleted() {},
          onPaymentFailed() {},
          onResolveDepthConflict() {},
          onConfirmAutoFillFinancials() {
            window.__autoFillConfirmed += 1;
            setIntercept(null);
          },
        }),
      );
    }

    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  beforeAll(async () => {
    mkdirSync(join(repoRoot, "output", "tmp"), { recursive: true });
    cacheDir = mkdtempSync(join(repoRoot, "output", "tmp", "vite-quant-d1-dom-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "quant-d1-dom-fixtures",
        configureServer(dev) {
          dev.middlewares.use("/__d1_controls__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, controlsFixture));
          });
        },
      }],
      server: { host: "127.0.0.1", port: 0, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("Expected TCP server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch();
    context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  }, 60_000);

  afterAll(async () => {
    await context?.close().catch(() => {});
    await browser?.close().catch(() => {});
    await server?.close().catch(() => {});
    if (cacheDir) {
      try {
        rmSync(cacheDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
      } catch {
        // Ignore transient Windows directory handle release races on temp cache cleanup
      }
    }
  }, 30_000);

  it("adds/deletes last rawFinancials with null (P0-6), switches Strategy syntax, renders clean notice, handles fill_too_large, and groups formula fields", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__d1_controls__`);
    await page.getByRole("button", { name: /Raw financial fields/ }).waitFor({ timeout: 15_000 });

    // 1. StatutoryLagNoticeLine maps source IDs & fallback with ZERO raw enum
    const mappedText = await page.getByTestId("notice-mapped").textContent();
    expect(mappedText).toContain("Eastmoney F10, BaoStock");
    expect(mappedText).not.toContain("eastmoney");
    expect(mappedText).not.toContain("statutory_lag");

    const fallbackText = await page.getByTestId("notice-fallback").textContent();
    expect(fallbackText).toContain("Statutory deadline");
    expect(fallbackText).not.toContain("statutory_lag");

    // 1b. FundamentalsDataNotes renders live synthesized lines (ignoring persisted footnotes) & legacy fallback
    const notesStructured = await page.getByTestId("data-notes-structured").textContent();
    expect(notesStructured).toContain("Eastmoney F10");
    expect(notesStructured).toContain("Dropped 3 financial rows");
    expect(notesStructured).toContain("9 observations");
    expect(notesStructured).not.toContain("Stale persisted English text");
    const notesLegacy = await page.getByTestId("data-notes-legacy").textContent();
    expect(notesLegacy).toContain("Legacy persisted note");

    // 2. Expand Raw financial fields: Signal mode shows $raw_fin.init_f
    await page.getByRole("button", { name: /Raw financial fields/ }).click();
    await page.getByText("$raw_fin.init_f").waitFor({ timeout: 5_000 });

    // 3. Switch to Strategy context: displays ctx.fundamentals.raw(symbol, "init_f")
    await page.evaluate(() => (window as unknown as { __setCtxMode(m: string): void }).__setCtxMode("strategy"));
    await page.getByText('ctx.fundamentals.raw(symbol, "init_f")').waitFor({ timeout: 5_000 });

    // 4. Delete the LAST rawFinancials entry -> emits { rawFinancials: null, freezeId: null } (NOT undefined!)
    await page.getByRole("button", { name: "Remove init_f" }).click();
    const patchesAfterDelete = await page.evaluate(() => (window as unknown as { __patches: Record<string, unknown>[] }).__patches);
    expect(patchesAfterDelete.at(-1)).toEqual({ rawFinancials: null, freezeId: null });

    // 5. Add a new rawFinancials entry
    await page.getByLabel("Field alias").fill("def_rev");
    await page.getByLabel("Raw metric name").fill("raw:sec:DeferredRevenue");
    await page.getByRole("button", { name: "Add field" }).click();
    await page.getByText('ctx.fundamentals.raw(symbol, "def_rev")').waitFor({ timeout: 5_000 });

    // 6. Trigger financials_fill_too_large -> lightweight dialog (zero market.fetch_confirm mount), Download & run confirms
    await page.evaluate(() => (window as unknown as { __triggerFillTooLarge(): void }).__triggerFillTooLarge());
    await page.getByText("Download financial data in background").waitFor({ timeout: 5_000 });
    expect(await page.getByText(/45 symbols/).isVisible()).toBe(true);
    await page.getByRole("button", { name: "Download & run" }).click();
    const state = await page.evaluate(() => ({
      confirmed: (window as unknown as { __autoFillConfirmed: number }).__autoFillConfirmed,
      mounted: (window as unknown as { __mountedViews: string[] }).__mountedViews,
    }));
    expect(state.confirmed).toBe(1);
    expect(state.mounted).toEqual([]);

    // 7. SignalFormulaBar Fields popover renders Market & derivatives + Fundamentals (PIT) groups
    await page.getByRole("button", { name: "Fields", exact: true }).click();
    await page.getByText("Market & derivatives").waitFor({ timeout: 5_000 });
    expect(await page.getByText("Fundamentals (PIT)").isVisible()).toBe(true);
    await page.getByRole("button", { name: /\$pe_ttm/ }).click();
    const formulaVal = await page.evaluate(() => (window as unknown as { __formulaVal: string }).__formulaVal);
    expect(formulaVal).toBe("$pe_ttm");

    await page.close();
  }, 45_000);
});
