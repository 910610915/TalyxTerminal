import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { clearStaleUniverseFields } from "../data/dataHelpers";
import type { DataSettings } from "../objects";
import { dataChanged, dataDiffEntries } from "../shared/Workbench";
import { applySignalDataPatch } from "../signal/SignalPage";
import { stripLiquidationsForTickMode } from "../strategy/useStrategySettings";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const quantFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/quant/frontend`;

describe("Wave 2C Quant frontend cleanup & UX consistency", () => {
  it("clears pinned freezeId on Signal extras patch and surfaces data.extras diffs in Workbench", () => {
    const pinned: DataSettings = {
      symbols: [{ instrument: { instrumentId: "binance:BTC/USDT:USDT", symbol: "BTC/USDT:USDT", displaySymbol: "BTC/USDT:USDT", venueId: "binance", assetClass: "crypto", marketType: "swap" } as never }],
      timeframe: "1h",
      since: "2024-01-01",
      until: "latest",
      freezeId: "frz_pinned_123",
      extras: null,
    };

    // SignalPage.applySignalDataPatch MUST clear freezeId when extras changes
    const patched = applySignalDataPatch(pinned, { extras: ["liquidations"] });
    expect(patched.extras).toEqual(["liquidations"]);
    expect(patched.freezeId).toBeNull();

    // Non-freeze-clearing patch keeps freezeId intact
    const sameFreeze = applySignalDataPatch(pinned, { timeframe: "1h" });
    expect(sameFreeze.freezeId).toBe("frz_pinned_123");

    // Workbench dataChanged & dataDiffEntries detect data.extras changes
    expect(dataChanged(patched, pinned)).toBe(true);
    const diffs = dataDiffEntries(patched, pinned);
    expect(diffs).toEqual([
      { label: "Extra series", before: "None", after: "Liquidations" },
    ]);

    // Order-insensitive / deduplicated equality
    expect(dataChanged(
      { ...pinned, extras: ["open_interest", "liquidations"] },
      { ...pinned, extras: ["liquidations", "open_interest"] },
    )).toBe(false);
  });

  it("clears stale perp-only extras on non-perp universe='code' switch while preserving them for all-perp code universes", () => {
    const prev: DataSettings = {
      symbols: [{ instrument: { instrumentId: "binance:BTC/USDT:USDT", symbol: "BTC/USDT:USDT", displaySymbol: "BTC/USDT:USDT", venueId: "binance", assetClass: "crypto", marketType: "swap" } as never }],
      timeframe: "1h",
      since: "2024-01-01",
      until: "latest",
      extras: ["liquidations", "open_interest", "premium"],
    };

    const nonPerpCode: DataSettings = {
      universe: "code",
      timeframe: "1d",
      since: "2024-01-01",
      until: "latest",
      candidates: {
        symbols: [{ instrument: { instrumentId: "US:AAPL", symbol: "AAPL", displaySymbol: "AAPL", venueId: "US", assetClass: "equity", marketType: "spot" } as never }],
      },
      extras: ["liquidations", "open_interest", "premium"],
    };
    const cleanedNonPerp = clearStaleUniverseFields(prev, nonPerpCode);
    expect(cleanedNonPerp.extras).toBeNull();

    const perpCode: DataSettings = {
      universe: "code",
      timeframe: "1h",
      since: "2024-01-01",
      until: "latest",
      candidates: {
        symbols: [{ instrument: { instrumentId: "binance:ETH/USDT:USDT", symbol: "ETH/USDT:USDT", displaySymbol: "ETH/USDT:USDT", venueId: "binance", assetClass: "crypto", marketType: "swap" } as never }],
      },
      extras: ["liquidations", "open_interest"],
    };
    const keptPerp = clearStaleUniverseFields(prev, perpCode);
    expect(keptPerp.extras).toEqual(["liquidations", "open_interest"]);

    // Mixed perp + equity universe (without StrategyCapabilities) preserves liquidations & perp extras
    const mixedUniverse: DataSettings = {
      symbols: [
        { instrument: { instrumentId: "binance:BTC/USDT:USDT", symbol: "BTC/USDT:USDT", displaySymbol: "BTC/USDT:USDT", venueId: "binance", assetClass: "crypto", marketType: "swap" } as never },
        { instrument: { instrumentId: "US:AAPL", symbol: "AAPL", displaySymbol: "AAPL", venueId: "US", assetClass: "equity", marketType: "spot" } as never },
      ],
      timeframe: "1h",
      since: "2024-01-01",
      until: "latest",
      extras: ["liquidations", "open_interest"],
    };
    expect(clearStaleUniverseFields(prev, mixedUniverse).extras).toEqual(["liquidations", "open_interest"]);

    // String linear perpetuals (e.g. "binance:BTC/USDT:USDT") preserve liquidations
    const stringPerp: DataSettings = {
      symbols: ["binance:BTC/USDT:USDT", "US:AAPL"] as never,
      timeframe: "1h",
      since: "2024-01-01",
      until: "latest",
      extras: ["liquidations"],
    };
    expect(clearStaleUniverseFields(prev, stringPerp).extras).toEqual(["liquidations"]);

    // stripLiquidationsForTickMode strips liquidations for tick/intrabar-tick modes and preserves other extras
    const strippedTick = stripLiquidationsForTickMode(
      { ...prev, freezeId: "frz_1" },
      { eventMode: "bars", intrabar: "tick" },
    );
    expect(strippedTick?.extras).toEqual(["open_interest", "premium"]);
    expect(strippedTick?.freezeId).toBeNull();
    expect(stripLiquidationsForTickMode(prev, { eventMode: "bars", intrabar: "ohlc" })).toBeNull();
  });
});

describe("Wave 2C real Chromium DOM verification (SignalSetup, DataSettings IntervalPopoverBody, SignalFormulaBar)", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let baseUrl = "";
  let cacheDir = "";

  const html = `<!doctype html><meta charset="utf-8"><div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxButton, TxIcon, TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import "${quantFs}/quantShell.css";
    import "${quantFs}/shared/dataControls.css";
    import "${quantFs}/shared/workbench.css";
    import { SignalSetup } from "${quantFs}/signal/SignalSetup.tsx";
    import { IntervalPopoverBody } from "${quantFs}/data/DerivedSeriesPicker.tsx";
    import { SignalFormulaBar } from "${quantFs}/signal/SignalFormulaBar.tsx";
    import { WorkbenchHead } from "${quantFs}/shared/Workbench.tsx";
    import { TxRunButton } from "${quantFs}/ui/index.ts";

    window.__events = [];
    const fakeCtx = {
      platform: { panels: { openTarget: async () => undefined } },
      events: { subscribe: () => () => undefined },
      actions: {
        async call(action) {
          if (action === "market.read_derived_catalog") return { items: [] };
          return {};
        },
      },
    };

    const perpInst = {
      instrumentId: "binance:BTC/USDT:USDT",
      symbol: "BTC/USDT:USDT",
      displaySymbol: "BTC/USDT:USDT",
      venueId: "binance",
      assetClass: "crypto",
      marketType: "swap",
    };

    function Harness() {
      const [paneWidth, setPaneWidth] = useState(550);
      window.__setPaneWidth = setPaneWidth;
      const [data, setData] = useState({
        symbols: [{ instrument: perpInst }],
        timeframe: "1h",
        since: "2024-01-01",
        until: "latest",
        extras: [],
      });

      const signalOptions = {
        mode: "formula",
        markets: ["CRYPTO_PERP"],
        timeframes: [
          { id: "1h", enabled: true, reason: null },
          { id: "1d", enabled: true, reason: null },
        ],
        operators: [],
        fields: ["$close", "$liq_long"],
        fieldSpecs: [
          { name: "$close", group: "market", label: "Close", cadence: "Bar", help: "Close price" },
          { name: "$liq_long", group: "perpetual", label: "Long liquidations (USD)", cadence: "Bar", help: "Long liq" },
        ],
        defaults: {},
      };

      const strategyCaps = {
        markets: ["CRYPTO_PERP"],
        timeframes: [{ id: "1h", enabled: true, reason: null }],
        eventModes: [
          { id: "bars", enabled: true, reason: null },
          { id: "trades", enabled: true, reason: null },
        ],
        intrabarModes: [{ id: "ohlc", enabled: true, reason: null }],
        derivatives: { openInterest: true, liquidations: true, derivedValue: false },
      };

      const titleBtn = React.createElement(TxButton, { size: "sm", variant: "quiet", className: "qx-title" },
        React.createElement("span", { className: "qx-title-name" }, "双均线趋势交叉"),
        React.createElement(TxIcon, { name: "chevron-down" }),
      );

      return React.createElement(React.Fragment, null,
        React.createElement("div", { className: "qx", style: { width: paneWidth + "px", height: "140px" } },
          React.createElement("main", { className: "qx-main", "data-testid": "narrow-workbench-host" },
            React.createElement(WorkbenchHead, {
              title: titleBtn,
              view: "work",
              onView: () => {},
              menu: [],
              actions: "Strategy actions",
              runs: { open: false, toggle: () => {} },
              setup: { open: false, toggle: () => {} },
              progress: null,
              run: React.createElement(TxRunButton, { label: "运行回测", kinds: [], onRun: () => {}, onKind: () => {} }),
              children: React.createElement("span", null, "US:SPY · 日线"),
            }),
          ),
        ),
        React.createElement("div", { "data-testid": "strategy-tick-interval-host" },
          React.createElement(IntervalPopoverBody, {
            ctx: fakeCtx,
            data: { ...data, extras: [] },
            ids: [perpInst.instrumentId],
            isStrategy: true,
            hasPerpUniverse: true,
            strategyCapabilities: strategyCaps,
            eventMode: "trades",
            intrabar: "ohlc",
            busy: false,
            hasEventModeHandler: true,
            intervalOptions: [],
            verifiedLoaded: true,
            capabilityError: null,
            capabilities: null,
            venueSummary: null,
            fault: null,
            onClose: () => {},
            onCommit: async () => true,
            onCommitEventMode: async () => true,
          }),
        ),
        React.createElement("div", { "data-testid": "signal-setup-host" },
          React.createElement(SignalSetup, {
            ctx: fakeCtx,
            objectId: "sig_1",
            mode: "formula",
            options: signalOptions,
            data,
            params: {},
            runCfg: {
              returnClock: "close_to_close",
              holding: 5,
              delay: 1,
              groups: 5,
              costBps: 5,
              borrowPct: 0.3,
              portfolioMode: "auto",
              includeFunding: true,
              includeStampDuty: true,
              enforcePriceLimits: true,
              extremes: "mad3",
              scale: "zscore",
              neutralize: "none",
              filters: { halted: true, excludeSt: true, newListingDays: 60, illiquidPercentile: 0.2 },
            },
            refs: [],
            codeParameters: [],
            codeErrors: [],
            selectedRun: null,
            libraryInputs: {},
            libraryCandidates: [],
            preflight: null,
            preflightBusy: false,
            checkingLookahead: false,
            onDataChange: patch => { setData(d => ({ ...d, ...patch })); window.__events.push({ op: "data", patch }); },
            onParamsChange: () => {},
            onRunChange: patch => window.__events.push({ op: "run", patch }),
            onLibraryInputsChange: () => {},
            onLoadLibrary: () => {},
            onLoadItemVersions: async () => [],
            onSwitchRef: () => {},
            onOpenLibraryVersion: () => {},
            onPreflight: async () => ({ ok: true }),
            onOpenCommonCode: () => {},
            onCheckLookahead: () => {},
          }),
        ),
        React.createElement("div", { "data-testid": "signal-interval-host" },
          React.createElement(IntervalPopoverBody, {
            ctx: fakeCtx,
            data,
            ids: [perpInst.instrumentId],
            isStrategy: false,
            hasPerpUniverse: true,
            timeframeOptions: signalOptions.timeframes,
            eventMode: "bars",
            busy: false,
            hasEventModeHandler: false,
            intervalOptions: [],
            verifiedLoaded: true,
            capabilityError: null,
            capabilities: null,
            venueSummary: null,
            fault: null,
            onClose: () => {},
            onCommit: async next => {
              setData(next);
              window.__events.push({ op: "interval_commit", extras: next.extras });
              return true;
            },
            onCommitEventMode: async () => true,
          }),
        ),
        React.createElement("div", { "data-testid": "formula-bar-host" },
          React.createElement(SignalFormulaBar, {
            value: "$liq_long",
            error: null,
            validating: false,
            operators: [],
            fields: ["$close", "$liq_long"],
            fieldSpecs: signalOptions.fieldSpecs,
            universeFlags: { resolved: true, hasPerp: true, hasCn: false, hasEquity: false },
            libraryKeys: [],
            onChange: () => {},
            onRun: () => {},
            onWriteAsCode: () => {},
            writingCode: false,
          }),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement(TxTooltipProvider, null,
          React.createElement(TxToastProvider, null, React.createElement(Harness)),
        ),
      ),
    );
  </script>`;

  beforeAll(async () => {
    const tmpBase = join(repoRoot, "output", "tmp");
    mkdirSync(tmpBase, { recursive: true });
    cacheDir = mkdtempSync(join(tmpBase, "vite-quant-w2c-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [
        {
          name: "w2c-test-harness",
          configureServer(dev) {
            dev.middlewares.use("/__w2c_test__", async (req, res) => {
              res.statusCode = 200;
              res.setHeader("content-type", "text/html; charset=utf-8");
              res.end(await dev.transformIndexHtml(req.originalUrl ?? "/__w2c_test__", html));
            });
          },
        },
      ],
      server: { host: "127.0.0.1", port: 0, strictPort: false, hmr: false, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer?.address();
    if (!addr || typeof addr === "string") throw new Error("Vite test server failed to bind");
    baseUrl = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext({ viewport: { width: 1280, height: 860 } });
  }, 60_000);

  afterAll(async () => {
    await context?.close().catch(() => undefined);
    await browser?.close().catch(() => undefined);
    await server?.close().catch(() => undefined);
    if (cacheDir) {
      try {
        rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
      } catch {
        // Windows Vite/esbuild may briefly retain a handle inside temp cache.
      }
    }
  }, 60_000);

  it("removes Liquidations from Signal evaluation settings and exposes it cleanly in DataSettings Extra series", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(`pageerror: ${String(err)}`));
    page.on("console", msg => {
      if (msg.type() === "error") errors.push(`console.error: ${msg.text()}`);
    });
    await page.goto(`${baseUrl}/__w2c_test__`, { waitUntil: "networkidle" });

    // 1. SignalSetup evaluation settings: Funding rate settlement IS present, Liquidations is ABSENT!
    const setupHost = page.getByTestId("signal-setup-host");
    try {
      await setupHost.getByText("Funding rate settlement").waitFor({ state: "visible", timeout: 10_000 });
    } catch (err) {
      throw new Error(`Mount failed (${String(err)}). Page errors:\n${errors.join("\n")}`);
    }
    expect(await setupHost.getByText("Liquidations").count()).toBe(0);

    // 2. DataSettings IntervalPopoverBody for Signal: Extra series + Liquidations IS present and clickable!
    const intervalHost = page.getByTestId("signal-interval-host");
    await intervalHost.getByText("Extra series").waitFor({ state: "visible", timeout: 10_000 });
    const liqBtn = intervalHost.getByRole("button", { name: "Liquidations" });
    await liqBtn.click();
    const events = await page.evaluate(() => (window as unknown as { __events: { op: string; extras?: string[] }[] }).__events);
    expect(events).toContainEqual({ op: "interval_commit", extras: ["liquidations"] });

    // 3. SignalFormulaBar Fields popover renders localized cadence badge without console/page errors
    const formulaHost = page.getByTestId("formula-bar-host");
    await formulaHost.getByRole("button", { name: "Fields" }).click();
    await page.locator(".sg-picker-code", { hasText: "$liq_long" }).waitFor({ state: "visible", timeout: 10_000 });

    // 4. Strategy tick mode disables Liquidations with clear muted styling & not-allowed cursor (visibly distinct from enabled Open interest!)
    const stratTickHost = page.getByTestId("strategy-tick-interval-host");
    const tickLiqBtn = stratTickHost.getByRole("button", { name: "Liquidations" });
    const tickOiBtn = stratTickHost.getByRole("button", { name: "Open interest" });
    expect(await tickLiqBtn.isDisabled()).toBe(true);
    expect(await tickOiBtn.isDisabled()).toBe(false);
    const styling = await stratTickHost.evaluate(el => {
      const liqLabel = el.querySelector('.qd-opt-row[data-disabled="true"] .qd-opt-label[data-disabled="true"]');
      const liqRow = el.querySelector('.qd-opt-row[data-disabled="true"]');
      const oiLabel = el.querySelector('.qd-opt-row:not([data-disabled="true"]) .qd-opt-label');
      return {
        liqOpacity: liqLabel ? Number(getComputedStyle(liqLabel).opacity) : null,
        liqCursor: liqRow ? getComputedStyle(liqRow).cursor : null,
        oiOpacity: oiLabel ? Number(getComputedStyle(oiLabel).opacity) : null,
      };
    });
    expect(styling.liqOpacity).not.toBeNull();
    expect(styling.liqOpacity!).toBeLessThanOrEqual(0.5);
    expect(styling.oiOpacity).toBe(1);
    expect(styling.liqCursor).toBe("not-allowed");

    // 5. Narrow split-screen WorkbenchHead has ZERO overlap between title (.qw-name), tabs (.qw-tabs), and actions (.qw-actions) from 380px..720px!
    const wbHost = page.getByTestId("narrow-workbench-host");
    for (const width of [380, 450, 500, 540, 550, 560, 580, 600, 650, 720]) {
      await page.evaluate(w => (window as unknown as { __setPaneWidth(n: number): void }).__setPaneWidth(w), width);
      await page.waitForTimeout(30);
      const rects = await wbHost.evaluate(el => {
        const header = el.querySelector(".qw-header")!.getBoundingClientRect();
        const name = el.querySelector(".qw-name")!.getBoundingClientRect();
        const tabs = el.querySelector(".qw-tabs")!.getBoundingClientRect();
        const actions = el.querySelector(".qw-actions")!.getBoundingClientRect();
        return {
          header: { left: header.left, right: header.right, top: header.top, bottom: header.bottom },
          name: { left: name.left, right: name.right, top: name.top, bottom: name.bottom },
          tabs: { left: tabs.left, right: tabs.right, top: tabs.top, bottom: tabs.bottom },
          actions: { left: actions.left, right: actions.right, top: actions.top, bottom: actions.bottom },
        };
      });
      const overlaps = (a: { left: number; right: number; top: number; bottom: number }, b: { left: number; right: number; top: number; bottom: number }) =>
        a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      expect(overlaps(rects.name, rects.tabs), `width=${width}: title overlapped tabs: ${JSON.stringify(rects)}`).toBe(false);
      // At <= 410px .qw-actions uses display:contents so its rect is empty; otherwise verify zero overlap with tabs.
      if (rects.actions.right > rects.actions.left && rects.actions.bottom > rects.actions.top) {
        expect(overlaps(rects.tabs, rects.actions), `width=${width}: tabs overlapped actions: ${JSON.stringify(rects)}`).toBe(false);
        expect(overlaps(rects.name, rects.actions), `width=${width}: title overlapped actions: ${JSON.stringify(rects)}`).toBe(false);
      }
      expect(rects.tabs.right).toBeLessThanOrEqual(rects.header.right + 1);
    }

    expect(errors).toEqual([]);
    await page.close();
  }, 30_000);
});
