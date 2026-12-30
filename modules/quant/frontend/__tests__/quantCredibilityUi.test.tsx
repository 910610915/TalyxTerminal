import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { normalizeRunRow, normalizeRunSummary } from "../strategy/api";
import { normalizeSignalRunRow, normalizeSignalRunSummary } from "../signal/api";
import { normalizeAllocationRunRow, normalizeAllocationRunSummary } from "../allocation/api";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const quantFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/quant/frontend`;

describe("Quant credibility calcEpoch / legacyCalc / shortSample API normalizers", () => {
  it("normalizes legacyCalc, calcEpoch, editableObjectId, and signal shortSample fields consistently", () => {
    const stratRow = normalizeRunRow({ runId: "r1", number: 1, runKind: "single", state: "completed", calcEpoch: 1, legacyCalc: true });
    expect(stratRow.calcEpoch).toBe(1);
    expect(stratRow.legacyCalc).toBe(true);
    const stratSum = normalizeRunSummary({ runId: "r1", objectId: "o1", editableObjectId: "o1", number: 1, runKind: "single", state: "completed", calcEpoch: 2, legacyCalc: false });
    expect(stratSum.editableObjectId).toBe("o1");
    expect(stratSum.calcEpoch).toBe(2);
    expect(stratSum.legacyCalc).toBe(false);

    const sigRow = normalizeSignalRunRow({
      runId: "sr1", number: 2, runKind: "single", state: "completed", calcEpoch: 1, legacyCalc: true,
      numbers: { rankIc: 0.04, icir: 0.5, longShortNet: 0.12, turnover: 0.3, shortSample: true, returnDays: 35 },
    });
    expect(sigRow.legacyCalc).toBe(true);
    expect(sigRow.metrics?.shortSample).toBe(true);
    expect(sigRow.metrics?.returnDays).toBe(35);
    const sigSum = normalizeSignalRunSummary({ runId: "sr1", objectId: "so1", editableObjectId: null, number: 2, runKind: "single", state: "completed", legacyCalc: true });
    expect(sigSum.editableObjectId).toBeNull();
    expect(sigSum.legacyCalc).toBe(true);

    const allocRow = normalizeAllocationRunRow({ runId: "ar1", number: 3, runKind: "single", state: "completed", legacyCalc: true });
    expect(allocRow.legacyCalc).toBe(true);
    const allocSum = normalizeAllocationRunSummary({ runId: "ar1", objectId: "ao1", editableObjectId: "ao1", number: 3, runKind: "single", state: "completed", legacyCalc: true });
    expect(allocSum.editableObjectId).toBe("ao1");
    expect(allocSum.legacyCalc).toBe(true);
  });
});

describe("Quant credibility real Chromium DOM verification (legacyCalc bars, Re-run, shortSample, margin_interest_pct, Library Legacy)", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let baseUrl = "";
  let cacheDir = "";

  const html = `<!doctype html><meta charset="utf-8"><div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import "${quantFs}/quantShell.css";
    import "${quantFs}/shared/report.css";
    import "${quantFs}/allocation/allocation.css";
    import "${quantFs}/signal/signal.css";
    import "${quantFs}/library/library.css";
    import { DEFAULT_CAPABILITIES } from "${quantFs}/allocation/api.ts";
    import { isFieldVisible } from "${quantFs}/allocation/settingsRules.ts";
    import { AdvancedSection } from "${quantFs}/allocation/settings/AdvancedSection.tsx";
    import { AllocationResults } from "${quantFs}/allocation/Results.tsx";
    import { ResultsView } from "${quantFs}/strategy/Results.tsx";
    import { SignalResults } from "${quantFs}/signal/SignalResults.tsx";
    import { ItemVersions } from "${quantFs}/library/ItemVersions.tsx";
    import { ItemOverview } from "${quantFs}/library/ItemOverview.tsx";

    window.__reruns = [];

    function Harness() {
      const [allocValues, setAllocValues] = useState({
        objective: "min_risk",
        long_cap: 100,
        short_cap: 0,
        net: 100,
        margin_interest_pct: 6.0,
      });
      window.__setAllocValues = setAllocValues;

      const caps = DEFAULT_CAPABILITIES[allocValues.objective];
      const shows = field => isFieldVisible(field, allocValues, DEFAULT_CAPABILITIES, { hasBorrowEligible: true, hasPerp: false });

      const dummyStratRunSingle = {
        id: "strat_r1",
        objectId: "strat_o1",
        editableObjectId: "strat_o1",
        number: 1,
        kind: "single",
        state: "completed",
        createdAt: 1700000000000,
        endedAt: 1700000010000,
        seconds: 10,
        settings: { data: { since: "2024-01-01", until: "2024-12-31" }, run: {}, params: {} },
        stats: null,
        failure: null,
        starred: false,
        note: "",
        lookaheadBadge: null,
        publishedVersions: [],
        dataTo: "2024-12-31",
        message: null,
        legacyCalc: true,
        calcEpoch: 1,
      };
      const dummyStratRunSweep = { ...dummyStratRunSingle, id: "strat_r2", number: 2, kind: "sweep" };
      const dummyStratView = {
        runId: "strat_r1",
        toc: [{ id: "summary", title: "Summary" }],
        sections: { summary: { returnStatistics: [], tiles: {}, againstBenchmark: {} } },
        missing: {},
        figuresFailed: {},
        lookaheadBadge: null,
        reportProjection: null,
        work: null,
      };

      const dummySigBundle = {
        runId: "sig_r1",
        metrics: {
          rankIc: 0.05, icir: 0.8, longShortNet: 0.14, turnover: 0.25,
          shortSample: true, returnDays: 35,
        },
        warnings: [],
        lookaheadBadge: null,
        work: null,
        sections: {
          returns: {
            dates: ["2024-01-02", "2024-01-03"],
            groups: { Q1: [1.0, 0.99], Q5: [1.0, 1.02] },
            longShortGross: [1.0, 1.03],
            longShortNet: [1.0, 1.025],
            annual: [],
            longShortGrossAnnualized: 0.18,
            longShortNetAnnualized: 0.14,
            sharpe: 1.1,
            maxDrawdown: -0.04,
            shortSample: true,
            returnDays: 35,
          },
        },
      };

      const dummyAllocBundle = {
        runId: "alloc_r1",
        inputSettings: {},
        metrics: {
          cagr: 0.12, vol: 0.15, sharpe: 0.8, maxDrawdown: -0.1, turnover: 0.3,
          costDrag: 0.005, marginInterestTotal: 0.025, marginInterestAnnual: 0.012,
        },
        currentWeights: { SPY: 0.9, QQQ: 0.6 },
        scenarios: [],
        lookaheadBadge: null,
        work: { metrics: {}, currentWeights: { SPY: 0.9, QQQ: 0.6 }, warnings: [], symbols: null, daily: [] },
        sections: {
          summary: { metrics: { cagr: 0.12, vol: 0.15, sharpe: 0.8, maxDrawdown: -0.1, turnover: 0.3, marginInterestTotal: 0.025, marginInterestAnnual: 0.012 } },
          brinson: {
            outOfPool: false,
            netOfCost: true,
            includesDayZero: true,
            rows: [{ group: "Stocks", allocation: 0.03, selection: 0.02, interaction: 0.0, total: 0.05 }],
            total: {
              allocation: 0.03, selection: 0.02, interaction: 0.0,
              costDrag: -0.03, marginInterestDrag: -0.025,
              netReturn: 0.12, benchmarkReturn: 0.10, excess: 0.02, closureError: 0,
            },
          },
          settings: { settings: { long_cap: 150, net: 150, margin_interest_pct: 6.0 } },
        },
      };

      const libV1 = {
        versionId: "sv_1", version: 1, sourceKind: "run", baseVersionId: null,
        canRerun: true, rerunReason: null, start: "2024-01-01", end: "2024-12-31",
        runAvailable: false, runLabel: "Run #1", workspaceId: "ws1", objectId: "o1",
        runId: "r1", freezeId: "frz_1", currency: "USD", calendarId: "XNYS",
        netOfCost: true, rowCount: 250, createdAt: 1700000000000,
        calcEpoch: 1, legacyCalc: true, meta: {},
      };
      const libV2 = {
        ...libV1, versionId: "sv_2", version: 2, calcEpoch: 2, legacyCalc: false,
      };
      const libDetail = {
        item: { itemId: "si_1", name: "Momentum Signal", kind: "signal", createdAt: 1700000000000, updatedAt: 1700000000000 },
        selectedVersion: libV1,
        versions: [libV2, libV1],
        refs: [],
        compare: null,
      };
      const dummyLibApi = {
        item: async () => ({ ...libDetail, compare: { baseVersionId: "sv_1", otherVersionId: "sv_2", rowCountDelta: 0, sameFreeze: true } }),
      };

      return React.createElement(React.Fragment, null,
        React.createElement("div", { "data-testid": "alloc-adv-host" },
          React.createElement(AdvancedSection, {
            values: allocValues,
            caps,
            shows,
            hasPerp: false,
            turnoverDisabled: false,
            groups: ["Stocks"],
            groupLimits: [],
            budgetRows: [],
            fieldErrors: { budget: {}, group_limits: {}, first: null },
            changed: new Set(),
            summary: "",
            defaultOpen: true,
            onValue: (k, v) => setAllocValues(curr => ({ ...curr, [k]: v })),
          }),
        ),
        React.createElement("div", { "data-testid": "strat-single-host", style: { height: "260px", display: "flex" } },
          React.createElement(ResultsView, {
            api: {},
            run: dummyStratRunSingle,
            view: dummyStratView,
            section: "summary",
            onSection: () => {},
            onRerun: () => window.__reruns.push("strategy_single"),
          }),
        ),
        React.createElement("div", { "data-testid": "strat-sweep-host", style: { height: "260px", display: "flex" } },
          React.createElement(ResultsView, {
            api: {},
            run: dummyStratRunSweep,
            view: dummyStratView,
            section: "summary",
            onSection: () => {},
            onRerun: () => window.__reruns.push("strategy_sweep"),
          }),
        ),
        React.createElement("div", { "data-testid": "signal-results-host", style: { height: "260px", display: "flex" } },
          React.createElement(SignalResults, {
            sapi: {},
            bundle: dummySigBundle,
            compareBundle: null,
            activeTab: "returns",
            onTab: () => {},
            legacyCalc: true,
            onRerun: () => window.__reruns.push("signal_single"),
          }),
        ),
        React.createElement("div", { "data-testid": "alloc-results-host", style: { height: "320px", display: "flex" } },
          React.createElement(AllocationResults, {
            aapi: { costSensitivity: async () => [] },
            bundle: dummyAllocBundle,
            compareBundle: null,
            pool: [{ ticker: "SPY", group: "Stocks" }, { ticker: "QQQ", group: "Stocks" }],
            activeTab: "attribution",
            onTab: () => {},
            legacyCalc: true,
            onRerun: () => window.__reruns.push("allocation_single"),
          }),
        ),
        React.createElement("div", { "data-testid": "lib-versions-host" },
          React.createElement(ItemVersions, {
            api: dummyLibApi,
            detail: libDetail,
            current: libV1,
            workspaceId: "ws1",
            switchingId: null,
            onSelect: () => {},
            onSwitchOne: () => {},
            onSwitchAll: () => {},
            onDeleteVersion: () => {},
            onOpenObject: () => {},
            onOpenCode: () => {},
          }),
        ),
        React.createElement("div", { "data-testid": "lib-overview-host" },
          React.createElement(ItemOverview, {
            detail: libDetail,
            version: libV1,
            workspaceId: "ws1",
            switchingId: null,
            onSwitchOne: () => {},
            onSwitchAll: () => {},
            onOpenObject: () => {},
            onOpenRun: () => {},
            onOpenCode: () => {},
          }),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement(TxTooltipProvider, null,
          React.createElement(TxToastProvider, null,
            React.createElement(Harness),
          ),
        ),
      ),
    );
  </script>`;

  beforeAll(async () => {
    const tmpBase = join(repoRoot, "output", "tmp");
    mkdirSync(tmpBase, { recursive: true });
    cacheDir = mkdtempSync(join(tmpBase, "vite-quant-cred-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [
        {
          name: "cred-ui-test-harness",
          configResolved(cfg) {
            cfg.optimizeDeps.include = (cfg.optimizeDeps.include ?? []).filter(
              dep => dep !== "monaco-editor" && dep !== "plotly.js-dist-min",
            );
          },
          configureServer(dev) {
            dev.middlewares.use("/__cred_ui_test__", async (req, res) => {
              res.statusCode = 200;
              res.setHeader("content-type", "text/html; charset=utf-8");
              res.end(await dev.transformIndexHtml(req.originalUrl ?? "/__cred_ui_test__", html));
            });
          },
        },
      ],
      server: { host: "127.0.0.1", port: 0, strictPort: false, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer?.address();
    if (!addr || typeof addr === "string") throw new Error("Vite test server failed to bind");
    baseUrl = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext({ viewport: { width: 1280, height: 960 } });
  }, 120_000);

  afterAll(async () => {
    await context?.close().catch(() => undefined);
    await browser?.close().catch(() => undefined);
    if (server?.httpServer && "closeAllConnections" in server.httpServer) {
      (server.httpServer as { closeAllConnections?: () => void }).closeAllConnections?.();
    }
    await server?.close().catch(() => undefined);
    if (cacheDir) {
      try {
        rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
      } catch {
        // Windows Vite/esbuild may briefly retain a handle inside temp cache.
      }
    }
  }, 60_000);

  it("renders Margin interest symmetrically only under leverage, legacyCalc plain-text bars with Re-run, Signal shortSample, and Library Legacy notes", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(`pageerror: ${String(err)}`));
    page.on("console", msg => {
      if (msg.type() === "error") errors.push(`console.error: ${msg.text()}`);
    });
    await page.goto(`${baseUrl}/__cred_ui_test__`, { waitUntil: "networkidle" });

    // 1. AdvancedSection: Margin interest hidden by default (long_cap=100, net=100), visible when long_cap > 100 or net > 100 under min_risk, hidden under hrp
    const advHost = page.getByTestId("alloc-adv-host");
    await advHost.getByText("Advanced").waitFor({ state: "visible", timeout: 10_000 });
    expect(await advHost.getByText("Margin interest (%/yr)").count()).toBe(0);

    await page.evaluate(() => (window as unknown as { __setAllocValues(v: Record<string, unknown>): void }).__setAllocValues({
      objective: "min_risk", long_cap: 150, short_cap: 30, net: 120, borrow_pct: 0.3, margin_interest_pct: 6.0,
    }));
    await advHost.getByText("Margin interest (%/yr)").waitFor({ state: "visible", timeout: 5_000 });
    expect(await advHost.getByText("Short borrow rate (%/yr)").count()).toBe(1);

    await page.evaluate(() => (window as unknown as { __setAllocValues(v: Record<string, unknown>): void }).__setAllocValues({
      objective: "hrp", long_cap: 150, short_cap: 0, net: 150, margin_interest_pct: 6.0,
    }));
    await page.waitForTimeout(50);
    expect(await advHost.getByText("Margin interest (%/yr)").count()).toBe(0);

    // 2. Strategy ResultsView: legacyCalc=true + single shows single-line bar + Re-run; sweep hides Re-run
    const stratSingle = page.getByTestId("strat-single-host");
    await stratSingle.getByText("Earlier calculation version — methodology updated").waitFor({ state: "visible" });
    await stratSingle.getByRole("button", { name: "Re-run" }).click();

    const stratSweep = page.getByTestId("strat-sweep-host");
    await stratSweep.getByText("Earlier calculation version — methodology updated").waitFor({ state: "visible" });
    expect(await stratSweep.getByRole("button", { name: "Re-run" }).count()).toBe(0);

    // 3. Signal Results: legacyCalc bar + Re-run + shortSample plain-text inline note
    const sigHost = page.getByTestId("signal-results-host");
    await sigHost.getByText("Earlier calculation version — methodology updated").waitFor({ state: "visible" });
    await sigHost.getByText("Short sample (35 days < 60): annualized metrics are less stable.").waitFor({ state: "visible" });
    await sigHost.getByRole("button", { name: "Re-run" }).click();

    // 4. Allocation Results: legacyCalc bar + Re-run + Brinson margin interest drag
    const allocHost = page.getByTestId("alloc-results-host");
    await allocHost.getByText("Earlier calculation version — methodology updated").waitFor({ state: "visible" });
    await allocHost.getByText("Margin interest drag").waitFor({ state: "visible" });
    await allocHost.getByRole("button", { name: "Re-run" }).click();

    const reruns = await page.evaluate(() => (window as unknown as { __reruns: string[] }).__reruns);
    expect(reruns).toEqual(["strategy_single", "signal_single", "allocation_single"]);

    // 5. Library ItemVersions & ItemOverview: plain muted "Legacy" ONLY on v1 (legacyCalc=true), absent on v2 (legacyCalc=false), with tooltip
    const libVerHost = page.getByTestId("lib-versions-host");
    const legacyNodes = libVerHost.locator(".lb-legacy-note");
    expect(await legacyNodes.count()).toBe(1);
    expect(await legacyNodes.first().textContent()).toBe("Legacy");
    expect(await legacyNodes.first().getAttribute("title")).toBe("Produced by an earlier calculation engine; recompute to refresh.");

    const libOvHost = page.getByTestId("lib-overview-host");
    const ovLegacy = libOvHost.getByText("Legacy", { exact: true });
    expect(await ovLegacy.count()).toBe(1);
    expect(await ovLegacy.first().getAttribute("title")).toBe("Produced by an earlier calculation engine; recompute to refresh.");

    // 6. Verify ui.md zero-pill / zero-boxed-banner restraint on .qr-legacy-bar and .lb-legacy-note
    const barStyle = await stratSingle.locator(".qr-legacy-bar").evaluate(el => {
      const cs = getComputedStyle(el);
      return {
        borderTop: cs.borderTopWidth,
        borderLeft: cs.borderLeftWidth,
        borderRight: cs.borderRightWidth,
        borderRadius: cs.borderRadius,
      };
    });
    expect(barStyle).toEqual({ borderTop: "0px", borderLeft: "0px", borderRight: "0px", borderRadius: "0px" });

    const noteStyle = await legacyNodes.first().evaluate(el => {
      const cs = getComputedStyle(el);
      return {
        borderTop: cs.borderTopWidth,
        borderBottom: cs.borderBottomWidth,
        borderLeft: cs.borderLeftWidth,
        borderRight: cs.borderRightWidth,
        backgroundColor: cs.backgroundColor,
      };
    });
    expect(noteStyle.borderTop).toBe("0px");
    expect(noteStyle.borderBottom).toBe("0px");
    expect(noteStyle.borderLeft).toBe("0px");
    expect(noteStyle.borderRight).toBe("0px");

    expect(errors).toEqual([]);
    await page.close();
  }, 30_000);
});
