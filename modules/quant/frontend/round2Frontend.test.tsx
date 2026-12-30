import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import { columnsFor } from "./home/ObjectsPage";
import { clearStaleUniverseFields, withSymbol } from "./DataSettings";
import { flattenSignalSettings } from "./signal/SignalResults";
import { flattenAllocationSettings } from "./allocation/Results";
import { signalApi } from "./signal/api";
import { allocationApi } from "./allocation/api";
import { parsePrecheckIntercept, withShrunkStart } from "./shared/PrecheckDialogs";
import { strategyApi } from "./strategy/api";
import { capabilitiesRunSummary, fetchStrategyCapabilities } from "./strategy/capabilities";
import { formatInstrumentFees, formatInstrumentSpread } from "./strategy/Results";
import { mergeEffective, pruneRunForView } from "./strategy/runSettings";
import type { ObjectRow } from "./objects";

const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const quantFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/quant/frontend`;

describe("Round 2 Quant frontend logic & API contracts", () => {
  it("uses totalReturn (not CAGR) as Strategy list first column and clears/displays freezeId cleanly", () => {
    const stratCols = columnsFor("strategy");
    expect(stratCols[0].label).toBe("Total return");
    const shortRunRow = {
      id: "s1",
      kind: "strategy",
      name: "7-day scalper",
      folder: null,
      preset: null,
      workspaceId: "ws",
      version: 1,
      createdAt: 1,
      updatedAt: 1,
      inThisWorkspace: true,
      changedAt: 1,
      runsCount: 1,
      representative: { run: "r1", number: 1, how: "latest_successful", version: "v1" },
      keyNumbers: { totalReturn: -0.369, cagr: -1.0, sharpe: -1.5, maxDrawdown: -0.38, trades: 8 },
      checks: null,
      library: null,
      lastRun: null,
      workspace: "ws",
    } as ObjectRow;
    expect(stratCols[0].value(shortRunRow)).toBe(-0.369);

    // Editing symbols clears hidden freezeId
    const nextData = withSymbol(
      { freezeId: "frz_old", since: "2024-01-01", until: "2025-01-01" },
      { instrumentId: "US:AAPL", symbol: "AAPL", displaySymbol: "AAPL", venueId: "US", assetClass: "equity", marketType: "spot" } as never,
    );
    expect(nextData.freezeId).toBeNull();

    // Signal & Allocation settings snapshots expose pinned freezeId instead of hiding it
    expect(flattenSignalSettings({ data: { freezeId: "frz_sig_1", since: "2024-01-01" } }))
      .toContainEqual(["Pinned snapshot", "frz_sig_1"]);
    expect(flattenAllocationSettings({ data: { freezeId: "frz_alloc_1", since: "2024-01-01" } }))
      .toContainEqual(["Pinned snapshot", "frz_alloc_1"]);

    // Shrinking start clears freezeId too
    expect(withShrunkStart({ since: "2020-01-01", freezeId: "frz_old" }, "2022-01-01"))
      .toMatchObject({ since: "2022-01-01", freezeId: null });
  });

  it("preserves liquidation/maintenance settings under leverage > 1 or shorting='allowed' on CN/CRYPTO_SPOT", async () => {
    const cnView = {
      applicable: { exchange: ["leverage"], benchmark: ["hold"], shorting: true },
    };
    expect(pruneRunForView(
      { exchange: { leverage: 2, liquidation: true, maintenancePct: 25, stopTrigger: "mark" } },
      cnView,
    )).toEqual({ exchange: { leverage: 2, liquidation: true, maintenancePct: 25 } });

    expect(pruneRunForView(
      { shorting: "allowed", exchange: { leverage: 1, liquidation: false, maintenancePct: 30 } },
      cnView,
    )).toEqual({ shorting: "allowed", exchange: { leverage: 1, liquidation: false, maintenancePct: 30 } });

    // mergeEffective mirrors backend DES-01 (auto-liquidation on leverage > 1) and DES-02 (0ms latency in bars:ohlc)
    const cnDefaults = {
      capital: 100000, currency: "CNY", maxPosition: 1, fill: "nextOpen", shorting: "off",
      eventMode: "bars", intrabar: "ohlc", latencyMs: 0,
      benchmark: { kind: "hold" }, riskFree: { basis: "zero" },
      exchange: { leverage: 1, liquidation: false, maintenancePct: 25, shortMaintenancePct: 30, stopTrigger: "last" },
      costs: { commissionBps: 3, halfSpreadBps: 0, slippageBps: 0, impact: 0 },
    } as never;
    const effLev = mergeEffective(cnDefaults, { exchange: { leverage: 2 }, latencyMs: 50 });
    expect(effLev.exchange.liquidation).toBe(true);
    expect(effLev.latencyMs).toBe(0);
    const effExplicitOff = mergeEffective(cnDefaults, { exchange: { leverage: 2, liquidation: false } });
    expect(effExplicitOff.exchange.liquidation).toBe(false);
    const effMag = mergeEffective(cnDefaults, { intrabar: "magnifier", latencyMs: 50 });
    expect(effMag.latencyMs).toBe(50);

    // clearStaleUniverseFields preserves non-perp data.extras (shares/st/industry/derived_value) while pruning perp-only extras
    const cleanedExtras = clearStaleUniverseFields(
      { symbols: ["BINANCE:BTC/USDT:USDT"], extras: ["shares", "st", "industry", "derived_value", "funding", "open_interest"], freezeId: "frz_1" } as never,
      { symbols: [{ instrument: { instrumentId: "cn:000001.SZ", marketType: "spot" } }] } as never,
    ) as Record<string, unknown>;
    expect(cleanedExtras.freezeId).toBeNull();
    expect(cleanedExtras.extras).toEqual(["shares", "st", "industry", "derived_value"]);

    // formatInstrumentFees & formatInstrumentSpread render stock bps/min, MT5 per-lot, crypto maker/taker, and explicit 0-spread overrides accurately
    expect(formatInstrumentFees({ market: "CN", currency: "CNY", makerFee: 0, takerFee: 0, commission: { bps: 3, minimum: 5, perShare: 0, perLot: 0 } }))
      .toBe("3 bps · 5 min");
    expect(formatInstrumentFees({ market: "MT5_CFD", currency: "USD", makerFee: 0, takerFee: 0, commission: { bps: 0, minimum: 0, perShare: 0, perLot: 7 } }))
      .toBe("7 USD/lot");
    expect(formatInstrumentFees({ market: "CRYPTO_PERP", currency: "USDT", makerFee: 0.00015, takerFee: 0.00045, commission: { bps: 0 } }))
      .toBe("0.015% / 0.045%");
    expect(formatInstrumentSpread({ cfdSpreadPoints: 0, halfSpreadAbs: 0, halfSpreadBps: 0 }, "synthetic_fixed")).toBe("—");
    expect(formatInstrumentSpread({ cfdSpreadPoints: 15, halfSpreadAbs: 0.000075, halfSpreadBps: 0 }, "synthetic_fixed")).toBe("15 pt");
    expect(formatInstrumentSpread({ cfdSpreadPoints: 0, halfSpreadAbs: 0.25, halfSpreadBps: 2 }, "synthetic_fixed")).toBe("0.25 + 2 bps");
    expect(formatInstrumentSpread({ cfdSpreadPoints: 15, halfSpreadAbs: 0.000075, halfSpreadBps: 0 }, "real_bid_ask")).toBe("Real Bid/Ask");

    // capabilitiesRunSummary + fetchStrategyCapabilities always send explicit bars/ohlc when draft reverts from quotes/tick
    const capBodies: Record<string, unknown>[] = [];
    const capCtx = {
      routes: {
        fetch: vi.fn(async (_url: string, init?: RequestInit) => {
          capBodies.push(JSON.parse(String(init?.body ?? "{}")));
          return {
            ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }),
            json: async () => ({ schemaVersion: 1, markets: ["FX"], timeframes: [] }),
          };
        }),
      },
    } as unknown as ModuleContext;
    const defaultRunSummary = capabilitiesRunSummary({});
    expect(defaultRunSummary).toEqual({ eventMode: "bars", intrabar: "ohlc" });
    await fetchStrategyCapabilities(capCtx, { objectId: "obj_1", symbols: ["FX:EURUSD"], run: defaultRunSummary });
    expect(capBodies[0]).toMatchObject({ objectId: "obj_1", run: { eventMode: "bars", intrabar: "ohlc" } });
  });

  it("threads precheck overrides through Signal & Allocation start_run and forwards server-side list filters & fills/ledger/entryTag in strategyApi", async () => {
    const startCalls: unknown[] = [];
    const actionsCtx = {
      actions: {
        call: vi.fn(async (action: string, input: unknown) => {
          if (action === "quant.start_run") {
            startCalls.push(input);
            return { taskId: "t1" };
          }
          if (action === "platform.tasks.get") {
            return { state: "completed", result: { runId: "r1", number: 1 } };
          }
          return {};
        }),
      },
    } as unknown as ModuleContext;

    const sigRun = await signalApi(actionsCtx).startRun("sig_1", undefined, {
      source: "yahoo",
      depthConflictResolution: "use_deeper_free_source",
    });
    await sigRun.done;
    const alSingle = await allocationApi(actionsCtx).startSingle("al_1", undefined, {
      source: "yahoo",
      depthConflictResolution: "use_deeper_free_source",
    });
    await alSingle.done;
    const alSweep = await allocationApi(actionsCtx).startSweep("al_1", [{ name: "lookback", values: [60, 120] }], undefined, {
      depthConflictResolution: "shrink_start_keep_preferred",
    });
    await alSweep.done;

    expect(startCalls).toEqual([
      { mode: "single", objectId: "sig_1", source: "yahoo", depthConflictResolution: "use_deeper_free_source" },
      { mode: "single", objectId: "al_1", source: "yahoo", depthConflictResolution: "use_deeper_free_source" },
      { mode: "sweep", objectId: "al_1", axes: [{ name: "lookback", values: [60, 120] }], depthConflictResolution: "shrink_start_keep_preferred" },
    ]);

    const depthErr = new ContractError({
      code: "conflict",
      message: "Depth conflict",
      details: {
        code: "source_depth_conflict",
        conflicts: [{
          symbol: "US:SPY",
          preferredSource: { sourceId: "sharadar", name: "Sharadar", earliest: "2020-01-02" },
          deeperSource: { sourceId: "yahoo", name: "Yahoo", earliest: "1993-01-29" },
        }],
      },
    });
    expect(parsePrecheckIntercept(depthErr)).toMatchObject({
      kind: "source_depth_conflict",
      suggestedStart: "2020-01-02",
      deeperSourceId: "yahoo",
    });

    const tableBodies: Record<string, unknown>[] = [];
    const stratCtx = {
      routes: {
        fetch: vi.fn(async (_url: string, init?: RequestInit) => {
          const body = JSON.parse(String(init?.body ?? "{}"));
          tableBodies.push(body);
          if (body.table === "log") {
            return {
              ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }),
              json: async () => ({ columns: [{ name: "t" }, { name: "kind" }, { name: "text" }], rows: [[1704153600000, "Error", "Margin reject"]], total: 1 }),
            };
          }
          if (body.table === "fills") {
            return {
              ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }),
              json: async () => ({ columns: [{ name: "fillId" }, { name: "orderId" }, { name: "instrument" }, { name: "time" }, { name: "side" }, { name: "price" }, { name: "quantity" }, { name: "fee" }, { name: "spread" }, { name: "impact" }, { name: "tag" }], rows: [["f1", "o1", "US:SPY", 1704153600000, "buy", 470.5, 10, 1.2, 0.4, 0, "breakout"]], total: 1 }),
            };
          }
          if (body.table === "ledger") {
            return {
              ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }),
              json: async () => ({ columns: [{ name: "time" }, { name: "instrument" }, { name: "kind" }, { name: "amount" }, { name: "currency" }, { name: "rate" }, { name: "detail" }], rows: [[1704153600000, "BTC-USDT-SWAP", "funding", -12.5, "USDT", 0.0001, "8h funding"]], total: 1 }),
            };
          }
          return {
            ok: true, status: 200, headers: new Headers({ "content-type": "application/json" }),
            json: async () => ({ columns: [{ name: "id" }, { name: "instrument" }, { name: "side" }, { name: "entry" }, { name: "entryPrice" }, { name: "exitBy" }, { name: "qty" }, { name: "entryTag" }], rows: [[1, "SPY", "Long", 1704153600000, 470, "target", 10, "breakout"]], total: 1 }),
          };
        }),
      },
    } as unknown as ModuleContext;

    const sapi = strategyApi(stratCtx);
    const logRes = await sapi.log("r1", { kind: ["Error", "Order"] });
    expect(tableBodies[0]).toMatchObject({ table: "log", filter: { kind: ["Error", "Order"] } });
    expect(logRes.rows[0].kind).toBe("Error");

    const fillsRes = await sapi.fills("r1");
    expect(tableBodies[1]).toMatchObject({ table: "fills" });
    expect(fillsRes.rows[0]).toMatchObject({ fillId: "f1", instrument: "US:SPY", price: 470.5, fee: 1.2, tag: "breakout" });

    const ledgerRes = await sapi.ledger("r1");
    expect(tableBodies[2]).toMatchObject({ table: "ledger" });
    expect(ledgerRes.rows[0]).toMatchObject({ kind: "funding", amount: -12.5, currency: "USDT" });

    const tradesRes = await sapi.trades("r1");
    expect(tradesRes.rows[0].entryTag).toBe("breakout");
  });
});

describe("Round 2 Quant frontend real Chromium DOM behavior", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const objectsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { ObjectsPage } from "${quantFs}/home/ObjectsPage.tsx";
    const rows = [{
      id: "s1", kind: "strategy", name: "Short window test", folder: null, preset: null,
      workspaceId: "ws", version: 1, createdAt: 1700000000000, updatedAt: 1700000000000,
      inThisWorkspace: true, changedAt: 1700000000000, runsCount: 1,
      representative: { run: "r1", number: 1, how: "latest_successful", version: "v1" },
      keyNumbers: { totalReturn: -0.369, cagr: -1.0, sharpe: -2.1, maxDrawdown: -0.38, trades: 5 },
      checks: null, library: null, lastRun: null, workspace: "ws",
    }];
    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement(ObjectsPage, {
          rows, all: false, onAll() {}, onBack() {}, onLibrary() {}, onOpen() {},
        }),
      ),
    );
  </script>`;

  const settingsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { SettingsColumn } from "${quantFs}/strategy/Settings.tsx";

    function mount(mode) {
      const baseRun = {
        capital: 100000, currency: "USD", maxPosition: 2, fill: "nextOpen", shorting: "off",
        eventMode: mode === "real_quotes" ? "quotes" : "bars",
        intrabar: "ohlc", latencyMs: 0, limitThroughTicks: 0,
        benchmark: { kind: "hold" }, riskFree: { basis: "zero" },
        exchange: { leverage: mode === "cn_lev" ? 2 : 1, liquidation: false, maintenancePct: 25, stopTrigger: "last" },
        costs: { feePct: 0.04, halfSpreadBps: 2, halfSpreadAbs: null, slippageBps: 0, impact: 0, volumeCapPct: null },
      };
      const caps = {
        schemaVersion: 1, markets: ["FX"], marketRules: {},
        timeframes: [{ id: "1d", enabled: true, reason: null }],
        eventModes: [{ id: "bars", enabled: true, reason: null }, { id: "quotes", enabled: true, reason: null }],
        intrabarModes: [{ id: "ohlc", enabled: true, reason: null }, { id: "tick", enabled: true, reason: null }],
        positionModes: [{ id: "net", enabled: true, reason: null }],
        allowedPositionModes: ["net"], orderTypes: ["market"],
        applicableCosts: ["halfSpreadBps", "halfSpreadAbs"],
        applicableExchange: ["leverage"],
        derivatives: { barOrderFlow: false, openInterest: false, longShortRatios: false, takerVolume: false, derivedValue: false, fields: [] },
        latencyControl: {
          enabled: false,
          reason: "Order latency does not apply in pure OHLC bar mode",
          enabledInModes: ["bars:magnifier", "bars:tick", "quotes", "trades"],
          disabledInModes: ["bars:ohlc"],
          ohlcDisabledReason: "Order latency does not apply in pure OHLC bar mode",
        },
        spreadControl: mode === "real_quotes"
          ? {
              spreadMode: "real_bid_ask",
              fixedSpreadEditable: false,
              fixedSpreadReason: "Real Bid/Ask quotes supply live spreads",
              halfSpreadAbsEnabled: false,
              halfSpreadAbsReason: "Real Bid/Ask quotes supply live spreads",
              isHeterogeneousFxPool: false,
            }
          : mode === "het_fx"
            ? {
                spreadMode: "synthetic_fixed",
                fixedSpreadEditable: true,
                fixedSpreadReason: null,
                halfSpreadAbsEnabled: false,
                halfSpreadAbsReason: "Heterogeneous FX currencies cannot share one price-unit spread",
                isHeterogeneousFxPool: true,
              }
            : {
                spreadMode: "synthetic_fixed",
                fixedSpreadEditable: true,
                fixedSpreadReason: null,
                halfSpreadAbsEnabled: true,
                halfSpreadAbsReason: null,
                isHeterogeneousFxPool: false,
              },
        defaults: { eventMode: "bars", intrabar: "ohlc", positionMode: "net", latencyMs: 0, throttleMs: 0, recommendedTickSweepThrottleMs: 500 },
        walkForwardUnits: ["month"],
      };
      const view = {
        objectId: "o1", kind: "fx", defaults: baseRun, stored: mode === "cn_lev" ? { exchange: { leverage: 2 } } : {},
        effective: baseRun,
        applicable: { exchange: ["leverage"], shorting: true, benchmark: ["hold"], costs: ["halfSpreadBps", "halfSpreadAbs"] },
        strategyCapabilities: caps,
      };
      root.render(
        React.createElement(TxRoot, null,
          React.createElement(SettingsColumn, {
            view, capabilities: caps, timeframe: "1d", parameters: [], errors: [], params: {},
            library: null, refs: [], base: null, changed: new Set(),
            onParam() {}, onRun() {}, onRevert() {}, onLine() {}, onSwitchRef() {}, onOpenLibraryVersion() {},
          }),
        ),
      );
    }
    const root = createRoot(document.getElementById("root"));
    window.__mountSettings = mount;
    mount("cn_lev");
  </script>`;

  const dataSettingsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { DataSettingsChip } from "${quantFs}/DataSettings.tsx";

    window.__savedPayloads = [];
    window.__catalogCalls = [];
    const ctx = {
      actions: {
        call: async (action, args) => {
          if (action === "market.read_derived_catalog") {
            window.__catalogCalls.push(args);
            return {
              total: 2,
              items: [
                {
                  id: "fred:DGS10", provider: "fred", sourceId: "fred", sourceName: "FRED",
                  key: "DGS10", label: "US 10Y Treasury Yield", unit: "%", description: "10-year constant maturity",
                  binding: "global", defaultStyle: "line", periods: ["1d"], live: "none",
                },
                {
                  id: "cm:MVRV", provider: "coinmetrics", sourceId: "cm", sourceName: "CoinMetrics",
                  key: "MVRV", label: "MVRV Ratio", unit: "ratio", description: "Market value to realized value",
                  binding: "asset", defaultStyle: "line", periods: ["1d"], live: "none",
                },
              ],
            };
          }
          if (action === "market.read_coverage") return { columns: [], rows: [] };
          if (action === "market.read_research") return { items: [] };
          return { items: [] };
        },
      },
      events: { subscribe: async () => () => {} },
    };
    const api = { lists: async () => ({ items: [] }) };
    const caps = {
      schemaVersion: 1, markets: ["US"], marketRules: {},
      timeframes: [{ id: "1d", enabled: true, reason: null }],
      eventModes: [{ id: "bars", enabled: true, reason: null }],
      intrabarModes: [{ id: "ohlc", enabled: true, reason: null }],
      positionModes: [{ id: "net", enabled: true, reason: null }],
      allowedPositionModes: ["net"], orderTypes: ["market"],
      applicableCosts: [], applicableExchange: [],
      derivatives: { barOrderFlow: false, openInterest: false, longShortRatios: false, takerVolume: false, derivedValue: true, fields: [] },
      defaults: { eventMode: "bars", intrabar: "ohlc", positionMode: "net", latencyMs: 0, throttleMs: 0, recommendedTickSweepThrottleMs: 500 },
      walkForwardUnits: ["month"],
    };

    function App() {
      const [open, setOpen] = React.useState(false);
      const [data, setData] = React.useState({
        symbols: [{ instrument: { instrumentId: "US:SPY", symbol: "SPY", displaySymbol: "SPY", venueId: "US", assetClass: "equity", marketType: "spot" } }],
        timeframe: "1d",
        since: "2024-01-01",
        until: "2025-01-01",
        freezeId: "frz_pinned_1",
      });
      return React.createElement(TxRoot, null,
        React.createElement(DataSettingsChip, {
          objectId: "o1",
          draft: { flush: async () => ({}), save: async () => ({}), transform: async () => ({}) },
          ctx, api, kind: "strategy", data, defaults: null, defaultsError: null, boundary: null,
          strategyCapabilities: caps, open, onOpenChange: setOpen,
          onSave: async next => {
            window.__savedPayloads.push(next);
            setData(next);
          },
        }),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const precheckFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { ContractError, TxRoot } from "@talyx/sdk";
    import { PrecheckDialogs, useRunPrecheck } from "${quantFs}/shared/PrecheckDialogs.tsx";

    window.__precheckLog = [];
    const ctx = {
      views: {
        mount: (id, el, props, on) => {
          window.__precheckLog.push({ event: "mount", id, paidSources: props.paidSources });
          const btn = document.createElement("button");
          btn.textContent = "Confirm paid fetch";
          btn.onclick = () => on.completed();
          el.appendChild(btn);
          return { dispose: () => { el.innerHTML = ""; } };
        },
      },
    };

    function App() {
      const [data, setData] = React.useState({ since: "2018-01-01", until: "2025-01-01", freezeId: "frz_1" });
      const precheck = useRunPrecheck({
        data,
        saveData: async next => {
          window.__precheckLog.push({ event: "saveData", next });
          setData(next);
        },
        clearError: () => {},
        setError: msg => window.__precheckLog.push({ event: "error", msg }),
        fail: err => window.__precheckLog.push({ event: "fail", err: String(err) }),
      });

      const trigger402 = () => {
        const err = new ContractError({
          code: "payment_required",
          message: "Paid fetch needed",
          details: {
            code: "payment_required",
            remedy: {
              view: "market.fetch_confirm",
              props: { paidSources: ["Databento"], request: { symbols: ["US:AAPL"] } },
            },
          },
        });
        precheck.interceptError(err, overrides => window.__precheckLog.push({ event: "retry402", overrides }));
      };

      const triggerDepth = () => {
        const err = new ContractError({
          code: "conflict",
          message: "Sharadar starts later than Yahoo",
          details: {
            code: "source_depth_conflict",
            conflicts: [{
              symbol: "US:SPY",
              preferredSource: { sourceId: "sharadar", name: "Sharadar", earliest: "2020-01-02" },
              deeperSource: { sourceId: "yahoo", name: "Yahoo", earliest: "1993-01-29" },
            }],
          },
        });
        precheck.interceptError(err, overrides => window.__precheckLog.push({ event: "retryDepth", overrides }));
      };

      return React.createElement(TxRoot, null,
        React.createElement("div", null,
          React.createElement("button", { type: "button", onClick: trigger402 }, "Trigger 402"),
          React.createElement("button", { type: "button", onClick: triggerDepth }, "Trigger Depth"),
          React.createElement(PrecheckDialogs, {
            ctx,
            intercept: precheck.intercept,
            busy: precheck.busy,
            onClose: precheck.close,
            onPaymentCompleted: precheck.onPaymentCompleted,
            onPaymentFailed: precheck.onPaymentFailed,
            onResolveDepthConflict: (choice, item) => void precheck.onResolveDepthConflict(choice, item),
          }),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const diagnosticsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { Summary, OrdersSection, TradesSection, AccountSection, SettingsSection } from "${quantFs}/strategy/Results.tsx";
    import { WorkCanvas } from "${quantFs}/strategy/WorkCanvas.tsx";
    import { LogList } from "${quantFs}/strategy/LogList.tsx";

    window.__diagEvents = [];
    const mockApi = {
      orders: async () => ({
        rows: [{ id: "o1", time: 1704153600000, symbol: "US:SPY", side: "Buy", type: "Market", qty: 10, filled: 0, price: 470, status: "Rejected", reason: "Insufficient margin", tag: "breakout" }],
        total: 1, offset: 0, nextOffset: null,
      }),
      fills: async (_runId, opts) => {
        window.__diagEvents.push({ api: "fills", opts });
        return {
          rows: [{ fillId: "f1", orderId: "o2", instrument: "US:SPY", time: 1704153600000, side: "buy", price: 471.25, quantity: 5, fee: 0.5, spread: 0.1, impact: 0, tag: "breakout" }],
          total: 1, offset: 0, nextOffset: null,
        };
      },
      ledger: async (_runId, opts) => {
        window.__diagEvents.push({ api: "ledger", opts });
        return {
          rows: [{ time: 1704153600000, instrument: "BTC-USDT-SWAP", kind: "funding", amount: -14.25, currency: "USDT", rate: 0.0001, detail: "8h funding" }],
          total: 1, offset: 0, nextOffset: null,
        };
      },
      trades: async () => ({ rows: [], total: 0, offset: 0, nextOffset: null }),
      log: async (_runId, opts) => {
        window.__diagEvents.push({ api: "log", opts });
        return {
          rows: [
            { t: 1704153600000, instrument: "SPY", kind: "Error", text: "Insufficient margin" },
            { t: 1704153660000, instrument: "SPY", kind: "Order", text: "Order submitted" },
          ],
          total: 2, offset: 0, nextOffset: null,
        };
      },
    };
    const mockRun = {
      id: "r1", objectId: "o1", number: 3, kind: "single", state: "completed",
      createdAt: 1704153600000, endedAt: 1704153610000, seconds: 10,
      settings: { data: { since: "2024-01-01", until: "2024-06-01", timeframe: "1h" }, run: { eventMode: "bars", intrabar: "tick" }, params: {} },
      stats: { totalReturn: 0.12, cagr: 0.25, maxDrawdown: -0.05, sharpe: 1.5, overBenchmark: null, costsAYear: 0.01, trades: 6, rejected: 3 },
      failure: null, starred: false, note: "", lookaheadBadge: null, publishedVersions: [], dataTo: "2024-06-01", message: null,
    };
    const mockWork = {
      kind: "single", currency: "USD", capital: 100000, annualization: 252, benchmarkLabel: "SPY hold",
      instrumentCount: 1, instrument: { id: "US:SPY", symbol: "SPY" },
      stats: mockRun.stats,
      costs: { fees: 10, spread: 5, impact: 0, funding: 0, borrow: 0, total: 15, gross: 100, net: 85, incomplete: [] },
      warnings: [],
      equity: [], drawdown: [], benchmark: [],
    };
    const verifyResult = {
      tickKind: "quotes",
      ticksProcessed: 12500,
      baselineMetrics: { totalReturn: 0.12, cagr: 0.25, sharpe: 1.5, maxDrawdown: -0.05, winRate: 0.67, trades: 6 },
      verifiedMetrics: { totalReturn: 0.11, cagr: 0.23, sharpe: 1.4, maxDrawdown: -0.06, winRate: 0.67, trades: 6 },
      deltas: { totalReturn: -0.01, sharpe: -0.1 },
    };

    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement("div", null,
          React.createElement(Summary, {
            data: { tiles: { rejected: 3 }, returnStatistics: [], againstBenchmark: {} },
            run: mockRun,
            work: mockWork,
            onJumpSection: sec => window.__diagEvents.push({ jump: sec }),
          }),
          React.createElement(OrdersSection, {
            api: mockApi, runId: "r1", counts: { Filled: 5, Rejected: 3 }, multi: true,
            rejectedByReason: [{ reason: "Insufficient margin", count: 3 }],
          }),
          React.createElement(TradesSection, {
            data: {
              split: { all: { trades: 6 } },
              byExit: [{ exit: "target", trades: 6, pnl: 420, winRate: 0.67, averageBars: 4.5 }],
              byEntryTag: [{ tag: "breakout", trades: 6, pnl: 420, winRate: 0.67, averageBars: 4.5, averageMae: -0.01, averageMfe: 0.03 }],
              figures: {},
            },
          }),
          React.createElement(AccountSection, {
            data: { minMarginLevelPct: 142.5, marginEvents: [], figures: {} },
            api: mockApi, runId: "r1",
          }),
          React.createElement(SettingsSection, {
            data: {
              capital: 100000, currency: "USD", eventMode: "bars", intrabar: "tick", tickKind: "quotes",
              positionMode: "ticket", hedgedMarginMode: "both_legs", latencyMs: 50, ticksProcessed: 18400,
              spreadMode: "real_bid_ask",
              instruments: [{
                symbol: "EURUSD", market: "FX", currency: "USD", makerFee: 0, takerFee: 0.0001,
                leverage: 50, maintenanceMarginRate: 0.5, liquidationEnabled: true,
                contractMultiplier: 100000, minQty: 0.01, qtyStep: 0.01, priceTick: 0.00001,
              }],
              specFootnotes: [{ symbol: "EURUSD", field: "halfSpreadBps", fallback: 0, reason: "Using real Bid/Ask quote ticks" }],
            },
            run: mockRun,
          }),
          React.createElement(WorkCanvas, {
            api: mockApi,
            runContext: {
              runs: [mockRun], selected: mockRun, run: mockRun, compareRow: null,
              activeWork: mockWork, activeWorkCell: null, activeStage: "", inspecting: false,
              wfHasFullReport: false, chosenParams: null, singleParamsSummary: null,
              staleForValidation: false, diffItems: [], isRunning: false, blocked: null, firstLines: [],
            },
            chart: {
              open: false, drillSymbol: null, firstSymbolLabel: "SPY", runTimeframe: "1h", runEventMode: "bars",
              pickedTrade: null, drawdownSpan: null, onClearDrill() {}, onPickSymbol() {}, onPickTrade() {}, onClearDrawdown() {},
            },
            tabs: { items: [{ id: "trades", label: "Trades" }], active: "trades", onChange() {} },
            slots: { comparePicker: null, validationPane: null },
            verify: {
              canVerify: true, disabledReason: null, verifying: false, result: verifyResult,
              onVerify: () => window.__diagEvents.push({ verify: "single" }),
            },
            actions: { onRetrySingle() {}, onGoLine() {}, onNotebookFromRun() {}, onExitInspect() {}, onGoResultsSection() {} },
          }),
          React.createElement(LogList, {
            api: mockApi, runId: "r1", trade: null, kinds: ["Error", "Order"],
            onKinds() {}, onTrade() {},
          }),
        ),
      ),
    );
  </script>`;

  beforeAll(async () => {
    mkdirSync(join(repoRoot, "output", "tmp"), { recursive: true });
    cacheDir = mkdtempSync(join(repoRoot, "output", "tmp", "vite-quant-r2-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "quant-r2-fixtures",
        configureServer(dev) {
          const routes: Record<string, string> = {
            "/__r2_objects__": objectsFixture,
            "/__r2_settings__": settingsFixture,
            "/__r2_data__": dataSettingsFixture,
            "/__r2_precheck__": precheckFixture,
            "/__r2_diag__": diagnosticsFixture,
          };
          for (const [path, html] of Object.entries(routes)) {
            dev.middlewares.use(path, async (req, res) => {
              res.setHeader("Content-Type", "text/html");
              res.end(await dev.transformIndexHtml(req.originalUrl!, html));
            });
          }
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

  it("renders Strategy list first metric as Total return (−36.9%, NOT −100.0% CAGR)", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__r2_objects__`);
    await page.getByText("Short window test").waitFor({ timeout: 15_000 });
    expect(await page.getByRole("columnheader", { name: "Total return" }).isVisible()).toBe(true);
    expect(await page.getByText("−36.9%").isVisible()).toBe(true);
    expect(await page.getByText("−100.0%").count()).toBe(0);
    await page.close();
  }, 30_000);

  it("enforces DES-01 auto-shown liquidation, DES-02 disabled OHLC latency, and DES-03 real Bid/Ask & heterogeneous FX spread controls", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__r2_settings__`);
    await page.getByText("Advanced").waitFor({ timeout: 15_000 });
    await page.getByText("Advanced").click();

    // DES-01: leverage = 2 on CN auto-displays liquidation toggle checked
    const liqBox = page.getByRole("checkbox", { name: "Liquidate below maintenance" });
    await liqBox.waitFor({ timeout: 5_000 });
    expect(await liqBox.isChecked()).toBe(true);

    // DES-02: Order latency disabled in bars:ohlc with reason tooltip
    const latencyInput = page.getByLabel("Order latency");
    expect(await latencyInput.isDisabled()).toBe(true);
    expect(await latencyInput.getAttribute("title")).toContain("pure OHLC bar mode");

    // DES-03 (real_bid_ask): displays plain text Real Bid/Ask and disables halfSpreadBps & halfSpreadAbs
    await page.evaluate(() => (window as unknown as { __mountSettings(m: string): void }).__mountSettings("real_quotes"));
    await page.getByText("Real Bid/Ask").waitFor({ timeout: 5_000 });
    expect(await page.getByLabel("Half spread", { exact: true }).isDisabled()).toBe(true);
    expect(await page.getByLabel("Half spread, price", { exact: true }).isDisabled()).toBe(true);

    // DES-03 (heterogeneous FX): halfSpreadBps enabled, scalar halfSpreadAbs disabled with tooltip
    await page.evaluate(() => (window as unknown as { __mountSettings(m: string): void }).__mountSettings("het_fx"));
    expect(await page.getByText("Real Bid/Ask").count()).toBe(0);
    expect(await page.getByLabel("Half spread", { exact: true }).isDisabled()).toBe(false);
    const absInput = page.getByLabel("Half spread, price", { exact: true });
    expect(await absInput.isDisabled()).toBe(true);
    expect(await absInput.getAttribute("title")).toContain("Heterogeneous FX");
    await page.close();
  }, 30_000);

  it("shows pinned snapshot unpin control, clears freezeId on click/edit, and renders searchable read_derived_catalog picker", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__r2_data__`);
    await page.getByText("Pinned snapshot").waitFor({ timeout: 15_000 });

    // Click "Use fresh data" -> clears freezeId to null
    await page.getByRole("button", { name: "Use fresh data" }).click();
    await page.waitForFunction(() => (window as unknown as { __savedPayloads: unknown[] }).__savedPayloads.length === 1);
    const firstSave = await page.evaluate(() => (window as unknown as { __savedPayloads: Record<string, unknown>[] }).__savedPayloads[0]);
    expect(firstSave.freezeId).toBeNull();
    expect(await page.getByText("Pinned snapshot").count()).toBe(0);

    // Open Interval popover -> DerivedSeriesPicker loads market.read_derived_catalog and selects fred:DGS10
    await page.getByRole("button", { name: "Daily" }).click();
    await page.getByText("US 10Y Treasury Yield").waitFor({ timeout: 5_000 });
    expect(await page.getByText("fred:DGS10").isVisible()).toBe(true);
    expect(await page.getByText("Global · %").isVisible()).toBe(true);

    // Filter with search input and click row
    await page.getByLabel("Search derived series").fill("MVRV");
    expect(await page.getByText("US 10Y Treasury Yield").count()).toBe(0);
    await page.getByText("MVRV Ratio").click();
    await page.waitForFunction(() => (window as unknown as { __savedPayloads: unknown[] }).__savedPayloads.length === 2);
    const secondSave = await page.evaluate(() => (window as unknown as { __savedPayloads: Record<string, unknown>[] }).__savedPayloads[1]);
    expect(secondSave.derivedSeries).toEqual([{ provider: "coinmetrics", key: "MVRV", scope: "instrument" }]);
    expect(secondSave.freezeId).toBeNull();
    await page.close();
  }, 30_000);

  it("handles 402 payment_required and source_depth_conflict recovery via shared PrecheckDialogs", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__r2_precheck__`);
    await page.getByRole("button", { name: "Trigger 402" }).waitFor({ timeout: 15_000 });

    // 402 payment_required -> market.fetch_confirm -> completed triggers retry
    await page.getByRole("button", { name: "Trigger 402" }).click();
    await page.getByRole("button", { name: "Confirm paid fetch" }).waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Confirm paid fetch" }).click();

    // source_depth_conflict -> Use Yahoo for full range
    await page.getByRole("button", { name: "Trigger Depth" }).click();
    await page.getByText("Source history depth conflict").waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Use Yahoo for full range" }).click();

    // source_depth_conflict -> Keep Sharadar from 2020-01-02 (saves data + clears freezeId + retries)
    await page.getByRole("button", { name: "Trigger Depth" }).click();
    await page.getByRole("button", { name: "Keep Sharadar from 2020-01-02" }).click();

    await page.waitForFunction(() => (window as unknown as { __precheckLog: unknown[] }).__precheckLog.length >= 5);
    const log = await page.evaluate(() => (window as unknown as { __precheckLog: Record<string, unknown>[] }).__precheckLog);
    expect(log).toContainEqual({ event: "mount", id: "market.fetch_confirm", paidSources: ["Databento"] });
    expect(log).toContainEqual({ event: "retry402", overrides: undefined });
    expect(log).toContainEqual({
      event: "retryDepth",
      overrides: { depthConflictResolution: "use_deeper_free_source", source: "yahoo" },
    });
    expect(log).toContainEqual({
      event: "saveData",
      next: { since: "2020-01-02", until: "2025-01-01", freezeId: null },
    });
    expect(log).toContainEqual({
      event: "retryDepth",
      overrides: { depthConflictResolution: "shrink_start_keep_preferred" },
    });
    await page.close();
  }, 30_000);

  it("renders DES-08 diagnostics (rejections, Symbol, Fills, byEntryTag, minMarginLevelPct, Ledger, execution/specFootnotes, single-run verify_on_ticks) and DES-09 multi-kind LogList", async () => {
    const page = await context.newPage();
    const pageErrors: string[] = [];
    page.on("pageerror", err => pageErrors.push(err.message));
    await page.goto(`${origin}/__r2_diag__`);
    try {
      await page.getByText("3 orders rejected").waitFor({ timeout: 20_000 });
    } catch (err) {
      throw new Error(`${String(err)}\npageErrors=${JSON.stringify(pageErrors)}`);
    }

    // Summary rejected warning + jump to orders
    await page.getByRole("button", { name: "View orders" }).click();

    // OrdersSection: rejectedByReason + Symbol column + Fills sub-tab
    expect(await page.getByText("Rejected by reason").isVisible()).toBe(true);
    expect(await page.getByRole("table", { name: "Orders" }).getByRole("columnheader", { name: "Symbol" }).isVisible()).toBe(true);
    await page.getByRole("button", { name: "Fills" }).click();
    await page.getByRole("table", { name: "Fills" }).getByText("471.25").waitFor({ timeout: 5_000 });

    // TradesSection: By entry tag
    expect(await page.getByText("By entry tag").isVisible()).toBe(true);
    expect(await page.getByText("breakout").first().isVisible()).toBe(true);

    // AccountSection: minMarginLevelPct + Ledger tab
    expect(await page.getByText("Min margin level").isVisible()).toBe(true);
    expect(await page.getByText("142.5%").isVisible()).toBe(true);
    await page.getByRole("button", { name: "Ledger" }).click();
    await page.getByRole("table", { name: "Ledger" }).getByText("8h funding").waitFor({ timeout: 5_000 });

    // SettingsSection: execution fidelity + instrument specs + specFootnotes
    expect(await page.getByText("Ticks processed").isVisible()).toBe(true);
    expect(await page.getByText("18,400").isVisible()).toBe(true);
    expect(await page.getByText("Both legs").isVisible()).toBe(true);
    expect(await page.getByText("Real Bid/Ask").first().isVisible()).toBe(true);
    expect(await page.getByText("Instrument specifications").isVisible()).toBe(true);
    expect(await page.getByText("tick 0.00001").isVisible()).toBe(true);
    expect(await page.getByText("Specification notes").isVisible()).toBe(true);
    expect(await page.getByText("Using real Bid/Ask quote ticks").isVisible()).toBe(true);

    // Single-run verify_on_ticks button & VerifyTicksComparison
    expect(await page.getByText("Real tick verification").isVisible()).toBe(true);
    expect(await page.getByText("12,500 ticks").isVisible()).toBe(true);
    await page.getByRole("button", { name: "Verify on real ticks" }).click();

    // DES-09 LogList sends multi-kind list directly to api.log
    await page.getByRole("log").getByText("Order submitted").waitFor({ timeout: 5_000 });
    const events = await page.evaluate(() => (window as unknown as { __diagEvents: Record<string, unknown>[] }).__diagEvents);
    expect(events).toContainEqual({ jump: "orders" });
    expect(events).toContainEqual({ verify: "single" });
    expect(events.some(e => e.api === "fills")).toBe(true);
    expect(events.some(e => e.api === "ledger")).toBe(true);
    expect(events.some(e => e.api === "log" && Array.isArray((e.opts as { kind?: unknown })?.kind) && JSON.stringify((e.opts as { kind?: unknown }).kind) === JSON.stringify(["Error", "Order"]))).toBe(true);
    await page.close();
  }, 30_000);
});
