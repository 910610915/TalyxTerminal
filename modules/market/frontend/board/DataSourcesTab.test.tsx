import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { SettingSpec } from "../panel/data";
import type { LiveSourceRow } from "./dataPanelShared";
import {
  buildSourceConfigurePayload,
  buildSourceGivesRows,
  canApplyMt5Timezone,
  DEFAULT_COLLAPSED_CATEGORIES,
  formatSourceGivesSummary,
  groupSourcesByCategory,
  isSecretFieldConfigured,
  mt5TerminalOptionLabel,
  parseMt5TimezoneRule,
  shouldShowUsagePriority,
  SOURCE_CATEGORY_ORDER,
  sourceCategoryLabel,
  sourceCategoryOf,
  sourceSettingsResetKey,
  visibleSourceSettings,
} from "./DataSourcesTab";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const boardFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/market/frontend/board`;

function makeLiveSourceRow(overrides: {
  sourceId: string;
  name: string;
  credentials?: string;
  paid?: boolean;
  localGateway?: boolean;
  state?: LiveSourceRow["state"];
  schema?: SettingSpec[];
  values?: Record<string, string | number | boolean | null>;
  keyConfigured?: boolean | null;
  configuredSecrets?: string[];
}): LiveSourceRow {
  return {
    source: {
      sourceId: overrides.sourceId,
      name: overrides.name,
      kinds: ["bars"],
      assetClasses: ["equity"],
      credentials: overrides.credentials ?? "none",
      paid: overrides.paid ?? false,
      localGateway: overrides.localGateway ?? false,
    },
    enabled: true,
    state: overrides.state ?? "not_configured",
    problem: null,
    coverage: [],
    settings: {
      schema: overrides.schema ?? [],
      values: overrides.values ?? {},
      keyConfigured: overrides.keyConfigured ?? null,
      configuredSecrets: overrides.configuredSecrets ?? [],
    },
    network: { mode: "global", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false },
    data: { hasData: false, files: 0, bytes: 0, rows: 0, instruments: 0 },
    usage: [],
  };
}

describe("DataSourcesTab A3 configuration form contract", () => {
  it("exposes non-secret settings even when credentials is none (SEC, IB, Futu OpenD) and hides fields controlled by a terminal status detail panel", () => {
    const secSchema: SettingSpec[] = [
      { name: "contactEmail", label: "Contact e-mail", type: "string", secret: false, required: true },
    ];
    expect(visibleSourceSettings(secSchema, false).map(s => s.name)).toEqual(["contactEmail"]);

    const ibSchema: SettingSpec[] = [
      { name: "port", label: "Gateway or TWS port", type: "integer", secret: false, required: true, default: 4001 },
      { name: "clientId", label: "Client id", type: "integer", secret: false, required: false, default: 17 },
    ];
    expect(visibleSourceSettings(ibSchema, false).map(s => s.name)).toEqual(["port", "clientId"]);

    const terminalSchema: SettingSpec[] = [
      { name: "terminalPath", label: "Terminal path", type: "string", secret: false, required: false },
      { name: "timezoneRule", label: "Timezone rule", type: "string", secret: false, required: false, default: "auto" },
      { name: "autoLaunchOnStartup", label: "Launch MetaTrader 5 when TALYX starts", type: "boolean", secret: false, required: false, default: false },
      { name: "requestsPerMinute", label: "Requests per minute", type: "integer", secret: false, required: false, default: 60 },
    ];
    expect(visibleSourceSettings(terminalSchema, true).map(s => s.name)).toEqual(["requestsPerMinute"]);
    expect(visibleSourceSettings(terminalSchema, false).map(s => s.name)).toEqual([
      "terminalPath", "timezoneRule", "autoLaunchOnStartup", "requestsPerMinute",
    ]);
  });

  it("tracks per-field configuredSecrets accurately for multi-secret sources (Futu OpenAPI / Alpaca)", () => {
    expect(isSecretFieldConfigured("appKey", ["appKey"], false, 2)).toBe(true);
    expect(isSecretFieldConfigured("privateKey", ["appKey"], false, 2)).toBe(false);
    // Fallback when configuredSecrets is absent: only single-secret sources can infer from coarse keyConfigured
    expect(isSecretFieldConfigured("apiKey", undefined, true, 1)).toBe(true);
    expect(isSecretFieldConfigured("appKey", undefined, true, 2)).toBe(false);
  });

  it("IRON RULE: never submits untouched empty secrets and preserves existing secrets when editing non-secret fields", () => {
    const schema: SettingSpec[] = [
      { name: "requestsPerMinute", label: "Requests per minute", type: "integer", secret: false, required: false, default: 60 },
      { name: "appKey", label: "App Key", type: "string", secret: true, required: true },
      { name: "privateKey", label: "Private Key (PEM)", type: "string", secret: true, multiline: true, required: true },
    ];

    // 1. Editing only RPM -> payload has ONLY requestsPerMinute, never appKey or privateKey.
    const rpmOnly = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "120", appKey: "", privateKey: "   " },
    );
    expect(rpmOnly.error).toBeNull();
    expect(rpmOnly.values).toEqual({ requestsPerMinute: 120 });
    expect("appKey" in rpmOnly.values).toBe(false);
    expect("privateKey" in rpmOnly.values).toBe(false);

    // 2. Replacing only privateKey -> appKey omitted so stored appKey stays intact.
    const pemSample = `${"-----BEGIN "}PRIVATE KEY-----\nabc\n${"-----END "}PRIVATE KEY-----`;
    const replacePem = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "60", appKey: "", privateKey: pemSample },
    );
    expect(replacePem.error).toBeNull();
    expect(replacePem.values).toEqual({
      privateKey: pemSample,
    });
    expect("appKey" in replacePem.values).toBe(false);

    // 3. Invalid integer rejected cleanly.
    const badInt = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "not-a-number" },
    );
    expect(badInt.error).not.toBeNull();

    // 4. Non-positive requestsPerMinute returns explicit positive-integer validation error.
    const zeroRpm = buildSourceConfigurePayload(
      schema,
      { requestsPerMinute: 60 },
      { requestsPerMinute: "0" },
    );
    expect(zeroRpm.error).toBe("Requests per minute must be a positive integer");
  });

  it("preserves explicit 0 on optional integer fields when base value is null", () => {
    const schema: SettingSpec[] = [
      { name: "clientId", label: "Client id", type: "integer", secret: false, required: false },
    ];
    const built = buildSourceConfigurePayload(schema, { clientId: null }, { clientId: "0" });
    expect(built.error).toBeNull();
    expect(built.values).toEqual({ clientId: 0 });
  });

  it("commits required non-secret defaults on initial Save for unconfigured gateways (IB / Futu OpenD)", () => {
    const ibSchema: SettingSpec[] = [
      { name: "port", label: "Gateway or TWS port", type: "integer", secret: false, required: true, default: 4001 },
      { name: "clientId", label: "Client id", type: "integer", secret: false, required: false, default: 17 },
    ];
    const built = buildSourceConfigurePayload(
      ibSchema,
      { port: 4001, clientId: 17 },
      {},
      { includeRequiredDefaults: true },
    );
    expect(built.error).toBeNull();
    expect(built.values).toEqual({ port: 4001 });
  });

  it("keeps sourceSettingsResetKey stable across 4s background polls with fresh object references so user drafts are never wiped", () => {
    const poll1 = makeLiveSourceRow({
      sourceId: "futu_openapi",
      name: "Futu OpenAPI",
      credentials: "required",
      values: { requestsPerMinute: 60 },
      configuredSecrets: ["appKey"],
    });
    const poll2 = makeLiveSourceRow({
      sourceId: "futu_openapi",
      name: "Futu OpenAPI",
      credentials: "required",
      values: { requestsPerMinute: 60 },
      configuredSecrets: ["appKey"],
    });
    expect(poll1.settings.values).not.toBe(poll2.settings.values);
    expect(poll1.settings.configuredSecrets).not.toBe(poll2.settings.configuredSecrets);
    expect(sourceSettingsResetKey(poll1)).toBe(sourceSettingsResetKey(poll2));

    // Actual state change (e.g. second secret saved or switching source) MUST change resetKey.
    const afterSave = makeLiveSourceRow({
      sourceId: "futu_openapi",
      name: "Futu OpenAPI",
      credentials: "required",
      values: { requestsPerMinute: 60 },
      configuredSecrets: ["appKey", "privateKey"],
    });
    const otherSource = makeLiveSourceRow({
      sourceId: "sec",
      name: "SEC EDGAR company facts",
      credentials: "none",
      values: { contactEmail: null },
      configuredSecrets: [],
    });
    expect(sourceSettingsResetKey(afterSave)).not.toBe(sourceSettingsResetKey(poll1));
    expect(sourceSettingsResetKey(otherSource)).not.toBe(sourceSettingsResetKey(poll1));
  });
});

describe("DataSourcesTab MT5 right pane & Gives formatting", () => {
  it("omits redundant source name prefix, joins timeframes with comma-space, and renders em-dash for reference kinds", () => {
    const mt5Rows = buildSourceGivesRows({
      source: { sourceId: "mt5", name: "MetaTrader 5" },
      coverage: [
        { scope: { markets: ["mt5:*"] }, kind: "listings", live: "none" },
        {
          scope: { markets: ["mt5:*"] },
          kind: "bars",
          periods: [
            { timeframe: "1m" },
            { timeframe: "5m" },
            { timeframe: "1h" },
            { timeframe: "1d" },
          ],
          live: "realtime",
        },
        {
          scope: { markets: ["mt5:*"] },
          kind: "quotes",
          periods: [{ timeframe: "1m" }],
          live: "realtime",
        },
      ],
    });
    expect(mt5Rows).toEqual([
      { left: "Symbol directory", right: "—" },
      { left: "Bars · 1m, 5m, 1h, 1d", right: "Realtime" },
      { left: "Quotes · 1m", right: "Realtime" },
    ]);

    const hkexRows = buildSourceGivesRows({
      source: { sourceId: "hkex", name: "HKEX list of securities" },
      coverage: [
        { scope: { markets: ["HK"] }, kind: "listings", live: "none" },
      ],
    });
    expect(hkexRows).toEqual([
      { left: "HK · Symbol directory", right: "—" },
    ]);

    const allMarketRows = buildSourceGivesRows({
      source: { sourceId: "custom", name: "Custom feed" },
      coverage: [
        { scope: {}, kind: "bars", periods: [{ timeframe: "1d" }], live: "none" },
      ],
    });
    expect(allMarketRows).toEqual([
      { left: "All markets · Bars · 1d", right: "Historical only" },
    ]);

    expect(formatSourceGivesSummary({ coverage: [] })).toBe("—");
    expect(formatSourceGivesSummary({
      coverage: [{ scope: { markets: ["US", "HK", "CN", "TW", "FX"] }, kind: "bars", live: "none" }],
    })).toBe("US, HK, A-shares +2");
  });

  it("parses MT5 timezone rules and disables Apply when clock is unchanged unless selection is required", () => {
    expect(parseMt5TimezoneRule("")).toEqual({ rule: "ny17", offset: 3 });
    expect(parseMt5TimezoneRule("eu")).toEqual({ rule: "eu", offset: 3 });
    expect(parseMt5TimezoneRule("fixed:0")).toEqual({ rule: "fixed", offset: 0 });
    expect(parseMt5TimezoneRule("fixed:-5")).toEqual({ rule: "fixed", offset: -5 });

    // Unset effectiveRule -> applying default ny17 is allowed
    expect(canApplyMt5Timezone("ny17", 3, "", false)).toBe(true);
    // Already set to ny17 -> unchanged should be disabled
    expect(canApplyMt5Timezone("ny17", 3, "ny17", false)).toBe(false);
    // Changed to eu -> enabled
    expect(canApplyMt5Timezone("eu", 3, "ny17", false)).toBe(true);
    // Fixed offset unchanged vs changed
    expect(canApplyMt5Timezone("fixed", 2, "fixed:2", false)).toBe(false);
    expect(canApplyMt5Timezone("fixed", 3, "fixed:2", false)).toBe(true);
    // When backend explicitly requires timezone confirmation -> enabled even if matching
    expect(canApplyMt5Timezone("ny17", 3, "ny17", true)).toBe(true);
  });

  it("formats MT5 terminal dropdown options cleanly and disambiguates duplicate names", () => {
    const single = [{ path: "C:\\Program Files\\MetaTrader 5\\terminal64.exe", folder: "MetaTrader 5" }];
    expect(mt5TerminalOptionLabel(single[0]!, single)).toBe("MetaTrader 5");

    const distinct = [
      { path: "C:\\MT5\\A\\terminal64.exe", server: "BrokerA-Live", account: "1001" },
      { path: "C:\\MT5\\B\\terminal64.exe", server: "BrokerB-Demo", account: "2002" },
    ];
    expect(mt5TerminalOptionLabel(distinct[0]!, distinct)).toBe("BrokerA-Live (1001)");
    expect(mt5TerminalOptionLabel(distinct[1]!, distinct)).toBe("BrokerB-Demo (2002)");

    const duplicates = [
      { path: "C:\\MT5\\A\\terminal64.exe", folder: "MetaTrader 5" },
      { path: "D:\\MT5\\B\\terminal64.exe", folder: "MetaTrader 5" },
    ];
    expect(mt5TerminalOptionLabel(duplicates[0]!, duplicates)).toBe("MetaTrader 5 — C:\\MT5\\A\\terminal64.exe");
    expect(mt5TerminalOptionLabel(duplicates[1]!, duplicates)).toBe("MetaTrader 5 — D:\\MT5\\B\\terminal64.exe");
  });

  it("groups sources into 5 collapsible categories and only exposes Usage priority when overlapping or usage-billed (Q3 / M-07)", () => {
    expect(SOURCE_CATEGORY_ORDER).toEqual(["equities", "fx_local", "paid", "crypto", "reference"]);
    expect(DEFAULT_COLLAPSED_CATEGORIES.has("crypto")).toBe(true);
    expect(DEFAULT_COLLAPSED_CATEGORIES.has("reference")).toBe(true);
    expect(DEFAULT_COLLAPSED_CATEGORIES.has("equities")).toBe(false);
    expect(sourceCategoryLabel("reference")).toBe("Directories & Fundamentals");

    // Category fallback inference when explicit `category` is absent
    expect(sourceCategoryOf({ category: null, paid: false, usageBilled: false, localGateway: false, coverage: [{ scope: { venues: ["binance"] }, kind: "bars", live: "realtime" }] })).toBe("crypto");
    expect(sourceCategoryOf({ category: null, paid: false, usageBilled: false, localGateway: false, coverage: [{ scope: { markets: ["US"] }, kind: "financials", live: "none" }] })).toBe("reference");

    const rows: LiveSourceRow[] = [
      { ...makeLiveSourceRow({ sourceId: "yfinance", name: "Yahoo Finance" }), category: "equities", hasCompetingOverlap: true, enabled: true },
      { ...makeLiveSourceRow({ sourceId: "mt5", name: "MetaTrader 5", localGateway: true }), category: "fx_local", hasCompetingOverlap: false, enabled: true },
      { ...makeLiveSourceRow({ sourceId: "databento", name: "Databento", paid: true }), category: "paid", hasCompetingOverlap: true, usageBilled: true, enabled: true },
      { ...makeLiveSourceRow({ sourceId: "binance", name: "Binance" }), category: "crypto", hasCompetingOverlap: false, enabled: true },
      { ...makeLiveSourceRow({ sourceId: "okx", name: "OKX" }), category: "crypto", hasCompetingOverlap: false, enabled: false },
      { ...makeLiveSourceRow({ sourceId: "sec", name: "SEC EDGAR" }), category: "reference", hasCompetingOverlap: false, enabled: true },
    ];

    const groups = groupSourcesByCategory(rows);
    expect(groups.map(g => [g.id, g.rows.length, g.note])).toEqual([
      ["equities", 1, "1 / 1"],
      ["fx_local", 1, "1 / 1"],
      ["paid", 1, "1 / 1"],
      ["crypto", 2, "1 / 2"],
      ["reference", 1, "1 / 1"],
    ]);

    // Standalone free sources (MT5, Binance, SEC) must NOT show the Usage priority selector
    expect(shouldShowUsagePriority({ enabled: true, hasCompetingOverlap: false, usageBilled: false })).toBe(false);
    // Disabled sources must NOT show it even if overlapping
    expect(shouldShowUsagePriority({ enabled: false, hasCompetingOverlap: true, usageBilled: true })).toBe(false);
    // Overlapping or usage-billed enabled sources MUST show it
    expect(shouldShowUsagePriority({ enabled: true, hasCompetingOverlap: true, usageBilled: false })).toBe(true);
    expect(shouldShowUsagePriority({ enabled: true, hasCompetingOverlap: false, usageBilled: true })).toBe(true);
  });
});

describe("DataSourcesTab real Chromium DOM rendering, category collapse, and actions", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const sourcesFixture = `<style>html, body, #root { margin: 0; padding: 0; width: 100%; height: 100%; }</style><div id="root"></div><script type="module">
    import React, { useRef } from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import "${boardFs}/dataPanel.css";
    import { boardStyles } from "${boardFs}/styles.ts";
    import { DataSourcesTab } from "${boardFs}/DataSourcesTab.tsx";

    window.__calls = [];
    window.__failNextConfigure = false;
    window.__failNextWriteSource = null;

    const ctx = {
      routes: {
        async fetch(route, init) {
          const body = init?.body ? JSON.parse(init.body) : {};
          window.__calls.push({ route, body });
          if (body.op === "configure" && window.__failNextConfigure) {
            window.__failNextConfigure = false;
            return { ok: false, status: 500, text: async () => JSON.stringify({ code: "handler_error", message: "Backend save failed" }) };
          }
          return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };
        },
      },
      actions: {
        async call(action, input) {
          window.__calls.push({ action, input });
          if (action === "market.write_source") {
            const failMsg = window.__failNextWriteSource;
            window.__failNextWriteSource = null;
            window.__lastTaskFail = failMsg;
            return { taskId: "task-1" };
          }
          if (action === "platform.tasks.get") {
            if (window.__lastTaskFail) {
              const message = window.__lastTaskFail;
              window.__lastTaskFail = null;
              return { state: "failed", error: { code: "invalid_input", message } };
            }
            return { state: "completed", result: { tests: [], changed: true } };
          }
          return { ok: true };
        },
      },
    };

    const sources = [
      {
        source: { sourceId: "alpaca", name: "Alpaca" },
        category: "equities",
        enabled: true,
        role: "preferred",
        hasCompetingOverlap: true,
        usageBilled: false,
        paid: false,
        credentials: "required",
        keyConfigured: true,
        localGateway: false,
        held: 42,
        state: "working",
        problem: null,
        lastTest: { tests: [{ unreachable: null, failed: [] }] },
        coverage: [{ scope: { markets: ["US"] }, kind: "bars", periods: [{ timeframe: "1d" }], live: "realtime" }],
        settings: {
          schema: [
            { name: "apiKey", label: "API Key", type: "string", secret: true, required: true },
            { name: "requestsPerMinute", label: "Requests per minute", type: "integer", secret: false, required: false, default: 60 },
          ],
          values: { requestsPerMinute: 60 },
          configuredSecrets: ["apiKey"],
        },
        network: { mode: "global", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false },
      },
      {
        source: { sourceId: "mt5", name: "MetaTrader 5" },
        category: "fx_local",
        enabled: true,
        hasCompetingOverlap: false,
        usageBilled: false,
        paid: false,
        credentials: "none",
        keyConfigured: false,
        localGateway: true,
        held: 0,
        state: "not_running",
        problem: null,
        lastTest: null,
        coverage: [{ scope: { markets: ["mt5:*"] }, kind: "bars", periods: [{ timeframe: "1m" }], live: "realtime" }],
        settings: {
          schema: [
            { name: "autoLaunchOnStartup", label: "Launch MetaTrader 5 when TALYX starts", type: "boolean", secret: false, required: false, default: false },
          ],
          values: { autoLaunchOnStartup: false },
          configuredSecrets: [],
        },
        mt5: {
          running: false,
          terminals: [{ path: "C:\\\\MT5\\\\terminal64.exe", server: "BrokerA-Live", account: "1001" }],
          effectiveTimezoneRule: "ny17",
          timezoneLabel: "UTC+2/+3 (NY close)",
        },
      },
      {
        source: { sourceId: "binance", name: "Binance" },
        category: "crypto",
        enabled: true,
        hasCompetingOverlap: false,
        usageBilled: false,
        paid: false,
        credentials: "none",
        keyConfigured: false,
        localGateway: false,
        held: 5,
        state: "unreachable",
        problem: { code: "network", message: "Geo blocked" },
        lastTest: null,
        coverage: [{ scope: { venues: ["binance"] }, kind: "bars", periods: [{ timeframe: "1h" }], live: "realtime" }],
        settings: { schema: [], values: {}, configuredSecrets: [] },
        network: { mode: "global", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false },
      },
      {
        source: { sourceId: "sec", name: "SEC EDGAR" },
        category: "reference",
        enabled: true,
        hasCompetingOverlap: false,
        usageBilled: false,
        paid: false,
        credentials: "none",
        keyConfigured: false,
        localGateway: false,
        held: 0,
        state: "working",
        problem: null,
        lastTest: null,
        coverage: [{ scope: { markets: ["US"] }, kind: "financials", live: "none" }],
        settings: {
          schema: [{ name: "contactEmail", label: "Contact e-mail", type: "string", secret: false, required: true }],
          values: { contactEmail: "me@example.com" },
          configuredSecrets: [],
        },
        network: { mode: "global", protocol: "http", host: "127.0.0.1", port: 7890, username: "", passwordConfigured: false },
      },
    ];

    function App() {
      const escRef = useRef(null);
      const urlParams = new URLSearchParams(window.location.search);
      const bridgeMode = urlParams.get("bridge");
      const narrow = urlParams.get("narrow") === "1";
      const activeSources = bridgeMode === "service_uninstalled"
        ? sources.map(s => s.source.sourceId === "mt5" ? {
            ...s,
            mt5: {
              ...s.mt5,
              running: true,
              selectedPath: "/Applications/MetaTrader 5.app",
              terminals: [{ path: "/Applications/MetaTrader 5.app", label: "MetaTrader 5", running: true }],
              bridge: {
                mode: "service",
                installed: false,
                running: false,
                protocolVersion: null,
                expectedProtocolVersion: 1,
                needsUpdate: false,
                servicePath: "/Users/demo/MQL5/Services/TALYXBridge.ex5",
              },
            },
          } : s)
        : sources;
      return React.createElement(TxRoot, null,
        React.createElement(ModuleContextProvider.Provider, { value: ctx },
          React.createElement("div", { className: "mkb", style: { width: "100%", height: "100%" } },
            React.createElement("style", null, boardStyles),
            React.createElement(DataSourcesTab, {
              sources: activeSources,
              loaded: true,
              loadError: null,
              narrow,
              active: true,
              onRefresh: () => window.__calls.push({ op: "refresh" }),
              onEscapeRef: escRef,
            }),
          ),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-market-sources-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "market-sources-fixtures",
        configureServer(dev) {
          dev.middlewares.use("/__mkt_sources__", async (req, res) => {
            res.setHeader("Content-Type", "text/html");
            res.end(await dev.transformIndexHtml(req.originalUrl!, sourcesFixture));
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

  it("renders collapsed/auto-expanded categories and wires detail actions (Test, priority, settings iron-rule, network route, MT5 launch, delete)", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__mkt_sources__`);
    await page.getByRole("heading", { name: "Alpaca" }).waitFor({ timeout: 15_000 });

    // Broken enabled Binance auto-expands Crypto Exchanges, while healthy reference (SEC EDGAR) starts collapsed
    expect(await page.locator("td.k", { hasText: "Binance" }).isVisible()).toBe(true);
    expect(await page.locator("td.k", { hasText: "SEC EDGAR" }).count()).toBe(0);

    // Clicking "Directories & Fundamentals" category header expands SEC EDGAR
    await page.getByText("Directories & Fundamentals").click();
    expect(await page.locator("td.k", { hasText: "SEC EDGAR" }).isVisible()).toBe(true);

    // Alpaca (overlapping & enabled) exposes Usage priority; clicking Supplement only calls set_role
    await page.getByRole("button", { name: "Supplement only" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { operation?: { op?: string; role?: string } } }[] }).__calls
        .some(c => c.action === "market.write_source" && c.input?.operation?.op === "set_role" && c.input?.operation?.role === "supplement"),
    );

    // Test button triggers write_source(op="test")
    await page.getByRole("button", { name: "Test" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { operation?: { op?: string } } }[] }).__calls
        .some(c => c.action === "market.write_source" && c.input?.operation?.op === "test"),
    );

    // Invalid RPM (0) shows inline validation message and disables Save
    await page.getByLabel("Requests per minute").fill("0");
    expect(await page.getByText("Requests per minute must be a positive integer").isVisible()).toBe(true);
    expect(await page.getByRole("button", { name: "Save", exact: true }).isDisabled()).toBe(true);

    // Failed configure preserves user's unsaved draft instead of clearing it
    await page.evaluate(() => {
      (window as unknown as { __failNextConfigure: boolean }).__failNextConfigure = true;
    });
    await page.getByLabel("Requests per minute").fill("75");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await page.getByText("Backend save failed").waitFor({ timeout: 5_000 });
    expect(await page.getByLabel("Requests per minute").inputValue()).toBe("75");

    // Editing RPM and clicking Save calls panel configure WITHOUT empty apiKey secret
    await page.getByLabel("Requests per minute").fill("90");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { route?: string; body?: { op?: string; settings?: { requestsPerMinute?: number } } }[] }).__calls
        .some(c => c.route === "panel" && c.body?.op === "configure" && c.body?.settings?.requestsPerMinute === 90),
    );
    const cfgCall = await page.evaluate(() =>
      (window as unknown as { __calls: { route?: string; body?: { op?: string; settings?: { requestsPerMinute?: number } } }[] }).__calls
        .find(c => c.route === "panel" && c.body?.op === "configure" && c.body?.settings?.requestsPerMinute === 90),
    );
    expect(cfgCall?.body?.settings).toEqual({ requestsPerMinute: 90 });

    // Switching Network route to Direct calls panel configure_network
    await page.getByRole("button", { name: "Direct" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { route?: string; body?: { op?: string; mode?: string } }[] }).__calls
        .some(c => c.route === "panel" && c.body?.op === "configure_network" && c.body?.mode === "direct"),
    );

    // Delete local data opens confirmation dialog and submits delete_source_data
    await page.getByRole("button", { name: "Delete this source's local data" }).click();
    await page.getByRole("button", { name: "Delete", exact: true }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { route?: string; body?: { op?: string; source?: string } }[] }).__calls
        .some(c => c.route === "panel" && c.body?.op === "delete_source_data" && c.body?.source === "alpaca"),
    );

    // Selecting MT5 hides Usage priority, shows Start MetaTrader 5, and calls market.launch_source
    await page.locator("td.k", { hasText: "MetaTrader 5" }).click();
    await page.getByRole("heading", { name: "MetaTrader 5" }).waitFor({ timeout: 5_000 });
    expect(await page.getByText("Usage priority").count()).toBe(0);
    expect(await page.getByText("Connection plugin").count()).toBe(0);
    await page.getByRole("button", { name: "Start MetaTrader 5" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { source?: string } }[] }).__calls
        .some(c => c.action === "market.launch_source" && c.input?.source === "mt5"),
    );

    await page.close();
  }, 30_000);

  it("renders MT5 Connection plugin onboarding card in service mode and calls market.install_mt5_bridge", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__mkt_sources__?bridge=service_uninstalled`);
    await page.getByRole("heading", { name: "Alpaca" }).waitFor({ timeout: 15_000 });

    await page.locator("td.k", { hasText: "MetaTrader 5" }).click();
    await page.getByRole("heading", { name: "Connection plugin" }).waitFor({ timeout: 5_000 });
    expect(await page.getByText("Not installed").isVisible()).toBe(true);
    expect(await page.getByText("In MetaTrader 5 Navigator › Services, right-click TALYXBridge and click Start (auto-starts thereafter).").isVisible()).toBe(true);

    await page.getByRole("button", { name: "Install connection plugin" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { terminalPath?: string } }[] }).__calls
        .some(c => c.action === "market.install_mt5_bridge" && c.input?.terminalPath === "/Applications/MetaTrader 5.app"),
    );

    await page.getByRole("button", { name: "Re-check" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { operation?: { op?: string; sources?: string[] } } }[] }).__calls
        .some(c => c.action === "market.write_source" && c.input?.operation?.op === "test" && c.input?.operation?.sources?.[0] === "mt5"),
    );

    await page.close();
  }, 30_000);

  it("shows MT5 invalid terminalPath errors inside the detail pane without losing draft, and fills full width at 900x700 narrow in-place mode", async () => {
    // 1. Wide viewport: invalid path shows error once inside .mkb-dp-side and preserves user input
    const widePage = await context.newPage();
    await widePage.setViewportSize({ width: 1280, height: 720 });
    await widePage.goto(`${origin}/__mkt_sources__`);
    await widePage.locator("td.k", { hasText: "MetaTrader 5" }).click();
    await widePage.getByRole("heading", { name: "MetaTrader 5" }).waitFor({ timeout: 5_000 });

    await widePage.getByRole("button", { name: "Specify path…" }).click();
    const wideInput = widePage.getByLabel("Terminal path");
    await wideInput.fill("C:\\Bad\\MetaTrader 5");
    await widePage.evaluate(() => {
      (window as unknown as { __failNextWriteSource: string | null }).__failNextWriteSource =
        "MetaTrader 5 was not found at C:\\Bad\\MetaTrader 5";
    });
    await widePage.getByRole("button", { name: "Save", exact: true }).click();

    const wideErr = widePage.locator(".mkb-dp-side .mkb-fail", { hasText: "MetaTrader 5 was not found at C:\\Bad\\MetaTrader 5" });
    await wideErr.waitFor({ timeout: 5_000 });
    expect(await wideErr.isVisible()).toBe(true);
    expect(await widePage.locator(".mkb-fail").count()).toBe(1);
    expect(await wideInput.isVisible()).toBe(true);
    expect(await wideInput.inputValue()).toBe("C:\\Bad\\MetaTrader 5");

    // Valid save clears the error and closes the manual path editor
    await wideInput.fill("C:\\Good\\MetaTrader 5");
    await widePage.getByRole("button", { name: "Save", exact: true }).click();
    await widePage.getByRole("button", { name: "Specify path…" }).waitFor({ timeout: 5_000 });
    expect(await widePage.locator(".mkb-fail").count()).toBe(0);
    await widePage.close();

    // 2. Narrow 900x700 viewport: in-place detail pane spans full width (zero 460px left void) and surfaces errors visibly
    const narrowPage = await context.newPage();
    await narrowPage.setViewportSize({ width: 900, height: 700 });
    await narrowPage.goto(`${origin}/__mkt_sources__?narrow=1`);
    await narrowPage.locator("td.k", { hasText: "MetaTrader 5" }).click();
    await narrowPage.getByRole("heading", { name: "MetaTrader 5" }).waitFor({ timeout: 5_000 });

    const sideMetrics = await narrowPage.evaluate(() => {
      const aside = document.querySelector<HTMLElement>('.mkb-dp-side[data-inplace="true"]');
      if (!aside) return null;
      const rect = aside.getBoundingClientRect();
      const cs = window.getComputedStyle(aside);
      return {
        left: rect.left,
        width: rect.width,
        position: cs.position,
        maxWidth: cs.maxWidth,
        boxShadow: cs.boxShadow,
      };
    });
    expect(sideMetrics).not.toBeNull();
    expect(sideMetrics!.position).toBe("static");
    expect(sideMetrics!.maxWidth).toBe("none");
    expect(sideMetrics!.boxShadow).toBe("none");
    expect(sideMetrics!.left).toBeLessThanOrEqual(1);
    expect(sideMetrics!.width).toBeGreaterThanOrEqual(880);

    await narrowPage.getByRole("button", { name: "Specify path…" }).click();
    const narrowInput = narrowPage.getByLabel("Terminal path");
    await narrowInput.fill("C:\\Missing\\MetaTrader 5");
    await narrowPage.evaluate(() => {
      (window as unknown as { __failNextWriteSource: string | null }).__failNextWriteSource =
        "MetaTrader 5 was not found at C:\\Missing\\MetaTrader 5";
    });
    await narrowPage.getByRole("button", { name: "Save", exact: true }).click();

    const narrowErr = narrowPage.locator(".mkb-dp-side .mkb-fail", { hasText: "MetaTrader 5 was not found at C:\\Missing\\MetaTrader 5" });
    await narrowErr.waitFor({ timeout: 5_000 });
    expect(await narrowErr.isVisible()).toBe(true);
    expect(await narrowPage.locator(".mkb-fail").count()).toBe(1);
    expect(await narrowInput.isVisible()).toBe(true);
    expect(await narrowInput.inputValue()).toBe("C:\\Missing\\MetaTrader 5");
    await narrowPage.close();
  }, 30_000);
});
