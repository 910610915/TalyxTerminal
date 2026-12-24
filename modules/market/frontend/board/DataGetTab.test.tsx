import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { installLanguage } from "@talyx/sdk";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import zhCN from "../../locales/zh-CN.json";
import type { ContractTypes } from "../../public/ts/types";
import { failureKindLabel, type JobRow } from "../panel/data";
import {
  buildDatePresets,
  formatSourceOverrideOptionLabel,
  needsSecContactEmailHint,
} from "./DataGetEstimateSection";
import {
  buildKindRowMeta,
  checkedCoveringTf,
  DATA_GET_GROUP_ORDER,
  FUNDAMENTALS_GROUP_ID,
} from "./DataGetKindsSection";
import {
  checkedCoveringTf as reExportedCheckedCoveringTf,
  FUNDAMENTALS_GROUP_ID as reExportedFundamentalsId,
} from "./DataGetTab";
import {
  defaultPickedList,
  formatTargetSummaryLabel,
  groupListsForTargetPane,
} from "./DataGetTargetPane";
import {
  buildHistoryFetchRequest,
  conflictKeyOf,
  groupKindsBySource,
  mergeEstimateResults,
  partitionKindsByPitMode,
  resolveFundamentalsPitMode,
  selectInlineDownloadTasks,
} from "./useDataGetDownload";
import type {
  CapabilityGroup,
  DownloadCapability,
  GetListsPayload,
  LiveSourceRow,
} from "./dataPanelShared";

const repoRoot = fileURLToPath(new URL("../../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const boardFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/market/frontend/board`;

describe("DataGetTab extracted pure models & hooks contracts", () => {
  it("preserves DataGetTab re-exports and canonical 4-group order including fundamentals for D1", () => {
    expect(reExportedCheckedCoveringTf).toBe(checkedCoveringTf);
    expect(reExportedFundamentalsId).toBe("fundamentals");
    expect(FUNDAMENTALS_GROUP_ID).toBe("fundamentals");
    expect(DATA_GET_GROUP_ORDER).toEqual(["bars", "orderflow", "derivatives", "fundamentals"]);
  });

  it("groups target lists by category, filters empty entries, picks default priority, and formats summary labels", () => {
    const payload: GetListsPayload = {
      watchlists: [
        { id: "wl_empty", name: "Empty", count: 0, market: "us", symbols: [] },
        { id: "wl_1", name: "Core Tech", count: 2, market: "us", symbols: ["US:AAPL", "US:MSFT"] },
      ],
      screens: [
        { id: "sc_1", name: "Value Screen", market: "us" },
      ],
      indices: [
        { id: "idx_empty", name: "Empty Idx", symbol: "^EMPTY", count: 0, market: "us" },
        { id: "idx_sp500", name: "S&P 500", symbol: "^GSPC", count: 500, market: "us" },
      ],
      markets: [
        { id: "US", name: "US Stocks", market: "us", count: 6000, supportsDelisted: true },
        { id: "crypto:binance:spot", name: "Binance Spot", market: "crypto", count: 400, venue: "binance", marketType: "spot" },
        { id: "empty_mkt", name: "Empty", market: "cn", count: 0 },
      ],
    };

    const grouped = groupListsForTargetPane(payload);
    expect(grouped.wlItems.map(i => i.id)).toEqual(["wl_1"]);
    expect(grouped.screenItems.map(i => i.id)).toEqual(["sc_1"]);
    expect(grouped.idxItems.map(i => i.id)).toEqual(["idx_sp500"]);
    expect(grouped.equityItems.map(i => i.id)).toEqual(["US"]);
    expect(grouped.cryptoItems.map(i => i.id)).toEqual(["crypto:binance:spot"]);
    expect(defaultPickedList(grouped)?.key).toBe("index:idx_sp500");

    // Fallback priority: equity -> crypto -> watchlist -> screen -> null
    expect(defaultPickedList({ ...grouped, idxItems: [] })?.key).toBe("mkt:US");
    expect(defaultPickedList({ ...grouped, idxItems: [], equityItems: [] })?.key).toBe("mkt:crypto:binance:spot");
    expect(defaultPickedList({ ...grouped, idxItems: [], equityItems: [], cryptoItems: [] })?.key).toBe("wl:wl_1");
    expect(defaultPickedList({ ...grouped, idxItems: [], equityItems: [], cryptoItems: [], wlItems: [] })?.key).toBe("screen:sc_1");
    expect(defaultPickedList({ wlItems: [], screenItems: [], idxItems: [], equityItems: [], cryptoItems: [] })).toBeNull();

    // Summary formatting across symbols and lists modes
    expect(formatTargetSummaryLabel({
      targetTab: "symbols",
      pickedSymbols: [],
      pickedList: null,
      resolvingScreen: false,
      effectiveCount: 0,
    })).toBe("—");
    expect(formatTargetSummaryLabel({
      targetTab: "symbols",
      pickedSymbols: [{ instrumentId: "US:AAPL", symbol: "AAPL", label: "AAPL · Apple", market: "us" }],
      pickedList: null,
      resolvingScreen: false,
      effectiveCount: 1,
    })).toBe("AAPL · Apple");
    expect(formatTargetSummaryLabel({
      targetTab: "symbols",
      pickedSymbols: [
        { instrumentId: "US:AAPL", symbol: "AAPL", label: "AAPL · Apple", market: "us" },
        { instrumentId: "US:MSFT", symbol: "MSFT", label: "MSFT · Microsoft", market: "us" },
      ],
      pickedList: null,
      resolvingScreen: false,
      effectiveCount: 2,
    })).toBe("AAPL +1 symbols");
    expect(formatTargetSummaryLabel({
      targetTab: "lists",
      pickedSymbols: [],
      pickedList: grouped.screenItems[0]!,
      resolvingScreen: true,
      effectiveCount: null,
    })).toBe("Value Screen · Loading…");
    expect(formatTargetSummaryLabel({
      targetTab: "lists",
      pickedSymbols: [],
      pickedList: grouped.idxItems[0]!,
      resolvingScreen: false,
      effectiveCount: 500,
    })).toBe("S&P 500 · 500");
  });

  it("computes kind row metadata cleanly for bars and fundamentals without leaking bar covering notes", () => {
    const barsGroup: CapabilityGroup = {
      id: "bars",
      label: "Market bars",
      items: [
        {
          id: "bars:1m",
          group: "bars",
          fetchKind: { kind: "bars", timeframe: "1m" },
          label: "1-minute bars",
          sourceId: "alpaca",
          sourceName: "Alpaca",
          depthLabel: "2016+",
        },
        {
          id: "bars:5m",
          group: "bars",
          fetchKind: { kind: "bars", timeframe: "5m" },
          label: "5-minute bars",
          sourceId: "alpaca",
          sourceName: "Alpaca",
          depthLabel: "2016+",
          synthesizedFrom: "trades",
          scopeLabel: "US equities",
        },
      ],
    };
    const barMeta = buildKindRowMeta(barsGroup.items[1]!, barsGroup, { "bars:1m": true, "bars:5m": true });
    expect(barMeta.coveredBy).toBe("1m");
    expect(barMeta.synthNote).toBe("Synthesized from trades");
    expect(barMeta.scopeNote).toBe("Only applies to US equities");
    expect(barMeta.title).toContain("Covered by 1m");
    expect(barMeta.title).toContain("Alpaca");

    const fundamentalsCap: DownloadCapability = {
      id: "financials",
      group: "fundamentals",
      fetchKind: { kind: "financials" },
      label: "Financials",
      sourceId: "sec",
      sourceName: "SEC EDGAR",
      depthLabel: "2009+",
      scopeLabel: "US stocks",
    };
    const fundamentalsGroup: CapabilityGroup = {
      id: "fundamentals",
      label: "Fundamentals & research",
      items: [fundamentalsCap],
    };
    const fundMeta = buildKindRowMeta(fundamentalsCap, fundamentalsGroup, { financials: true });
    expect(fundMeta.coveredBy).toBeNull();
    expect(fundMeta.synthNote).toBeNull();
    expect(fundMeta.scopeNote).toBe("Only applies to US stocks");
    expect(fundMeta.title).toBe("Financials · Only applies to US stocks · SEC EDGAR · 2009+");
  });

  it("exposes all 6 date presets and routes/merges multi-source estimates and fetch requests accurately", () => {
    const presets = buildDatePresets();
    expect(presets.map(p => p.id)).toEqual(["7d", "30d", "90d", "1y", "5y", "max"]);
    expect(presets[5]!.value).toBe("");

    // Scoped conflict override only reroutes the conflicting kind; co-selected fundamentals keep global source
    const grouped = groupKindsBySource(
      [{ kind: "bars", timeframe: "1d" }, { kind: "financials" }],
      { [conflictKeyOf("bars", "1d")]: "yfinance" },
      "",
    );
    expect(grouped.get("yfinance")).toEqual([{ kind: "bars", timeframe: "1d" }]);
    expect(grouped.get("")).toEqual([{ kind: "financials" }]);

    // Multi-source estimate aggregation
    const estA = {
      items: 10,
      estimatedBytes: 1_000_000,
      estimatedDownloadBytes: 2_000_000,
      estimatedSeconds: 5,
      paidRequired: false,
      paidSources: [],
      estimatedCostUsd: null,
      failures: [],
      conflicts: [],
    } as unknown as ContractTypes["estimate_fetch"]["output"];
    const estB = {
      items: 4,
      estimatedBytes: 500_000,
      estimatedDownloadBytes: 500_000,
      estimatedSeconds: 12,
      paidRequired: true,
      paidSources: ["databento"],
      estimatedCostUsd: 0.75,
      failures: [{ kind: "quotes", problem: { code: "unsupported", message: "No quotes" } }],
      conflicts: [],
    } as unknown as ContractTypes["estimate_fetch"]["output"];
    const merged = mergeEstimateResults([estA, estB]);
    expect(merged.items).toBe(14);
    expect(merged.estimatedBytes).toBe(1_500_000);
    expect(merged.estimatedDownloadBytes).toBe(2_500_000);
    expect(merged.estimatedSeconds).toBe(17);
    expect(merged.paidRequired).toBe(true);
    expect(merged.paidSources).toEqual(["databento"]);
    expect(merged.estimatedCostUsd).toBeNull();
    expect(merged.failures).toHaveLength(1);

    // Fetch request builder omits end when matching todayStr and gates includeInactive by canIncludeDelisted
    const marketReq = buildHistoryFetchRequest({
      kinds: [{ kind: "bars", timeframe: "1d" }],
      startDate: "2021-01-01",
      endDate: "2026-12-23",
      todayStr: "2026-12-23",
      source: "yfinance",
      targetTab: "lists",
      pickedSymbols: [],
      pickedList: { key: "mkt:US", label: "US", count: 500, market: "us", kind: "market", id: "US", supportsDelisted: true },
      includeDelisted: true,
      canIncludeDelisted: true,
      resolvedScreenSymbols: null,
    });
    expect(marketReq).toEqual({
      data: [{ kind: "bars", timeframe: "1d" }],
      start: "2021-01-01",
      end: null,
      source: "yfinance",
      market: "US",
      includeInactive: true,
    });

    const screenReq = buildHistoryFetchRequest({
      kinds: [{ kind: "financials" }],
      startDate: "2020-01-01",
      endDate: "2025-12-31",
      todayStr: "2026-12-23",
      source: "",
      targetTab: "lists",
      pickedSymbols: [],
      pickedList: { key: "screen:s1", label: "Value", count: null, market: "us", kind: "screen", id: "s1" },
      includeDelisted: false,
      canIncludeDelisted: false,
      resolvedScreenSymbols: ["US:AAPL", "US:MSFT"],
    });
    expect(screenReq).toEqual({
      data: [{ kind: "financials" }],
      start: "2020-01-01",
      end: "2025-12-31",
      symbols: ["US:AAPL", "US:MSFT"],
    });

    // Inline download task selector surfaces newly completed jobs after submit and drops cancelled
    const jobs: JobRow[] = [
      {
        jobId: "j_old_done",
        state: "completed",
        request: { targets: ["US:AAPL"], targetCount: 1, kinds: [{ kind: "bars", timeframe: "1d" }] },
        progress: { done: 1, total: 1, rows: 100, bytes: 1024, failed: 0 },
      },
      {
        jobId: "j_new_done",
        state: "completed",
        request: { targets: ["US:MSFT"], targetCount: 1, kinds: [{ kind: "financials" }] },
        progress: { done: 1, total: 1, rows: 40, bytes: 2048, failed: 0 },
      },
      {
        jobId: "j_running",
        state: "running",
        request: { targets: ["US:NVDA"], targetCount: 1, kinds: [{ kind: "bars", timeframe: "1m" }] },
        progress: { done: 1, total: 2, rows: 500, bytes: 4096, failed: 0 },
      },
      {
        jobId: "j_cancelled",
        state: "cancelled",
        request: { targets: ["US:TSLA"], targetCount: 1, kinds: [{ kind: "bars", timeframe: "1d" }] },
        progress: { done: 0, total: 1, rows: 0, bytes: 0, failed: 0 },
      },
    ];
    const tasksBeforeSubmit = selectInlineDownloadTasks(jobs, false, new Set(["j_old_done"]));
    expect(tasksBeforeSubmit.map(t => t.id)).toEqual(["j_running"]);
    const tasksAfterSubmit = selectInlineDownloadTasks(jobs, true, new Set(["j_old_done"]));
    expect(tasksAfterSubmit.map(t => t.id)).toEqual(["j_new_done", "j_running"]);
  });

  it("distinguishes BaoStock vs Eastmoney source labels, derives pitMode, and detects missing SEC contactEmail", () => {
    const baostockRow = {
      source: { sourceId: "baostock", name: "Baostock" },
      enabled: true,
      role: "preferred",
      state: "working",
      problem: null,
      keyConfigured: null,
      paid: false,
      credentials: "none",
      localGateway: false,
      coverage: [{ scope: { markets: ["CN"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "partial" }],
      settings: { schema: [], values: {} },
      lastTest: null,
    } as unknown as LiveSourceRow;

    const eastmoneyRow = {
      source: { sourceId: "eastmoney", name: "Eastmoney" },
      enabled: true,
      role: "preferred",
      state: "working",
      problem: null,
      keyConfigured: null,
      paid: false,
      credentials: "none",
      localGateway: false,
      coverage: [{ scope: { markets: ["CN"] }, kind: "financials", live: "none", pointInTime: false, statutoryLag: true, completeness: "full" }],
      settings: { schema: [], values: {} },
      lastTest: null,
    } as unknown as LiveSourceRow;

    const tushareRow = {
      source: { sourceId: "tushare", name: "Tushare Pro" },
      enabled: true,
      role: "preferred",
      state: "working",
      problem: null,
      keyConfigured: true,
      paid: true,
      credentials: "required",
      localGateway: false,
      coverage: [{ scope: { markets: ["CN"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "full" }],
      settings: { schema: [], values: {} },
      lastTest: null,
    } as unknown as LiveSourceRow;

    const secMissingRow = {
      source: { sourceId: "sec", name: "SEC EDGAR company facts" },
      enabled: true,
      role: "preferred",
      state: "not_configured",
      problem: null,
      keyConfigured: null,
      paid: false,
      credentials: "none",
      localGateway: false,
      coverage: [{ scope: { markets: ["US"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "full" }],
      settings: { schema: [], values: { contactEmail: "" } },
      lastTest: null,
    } as unknown as LiveSourceRow;

    const secConfiguredRow = {
      ...secMissingRow,
      state: "working",
      settings: { schema: [], values: { contactEmail: "me@example.com" } },
    } as unknown as LiveSourceRow;

    expect(formatSourceOverrideOptionLabel(baostockRow, true)).toBe("Baostock (Real filing dates)");
    expect(formatSourceOverrideOptionLabel(eastmoneyRow, true)).toBe("Eastmoney (Full statements, statutory lag)");
    expect(formatSourceOverrideOptionLabel(tushareRow, true)).toBe("Tushare Pro (Full statements, real filing dates)");
    expect(formatSourceOverrideOptionLabel(eastmoneyRow, false)).toBe("Eastmoney (Preferred)");

    const sources = [baostockRow, eastmoneyRow, tushareRow, secMissingRow];
    expect(resolveFundamentalsPitMode(sources, "eastmoney", [{ kind: "financials" }])).toBe("statutory_lag");
    expect(resolveFundamentalsPitMode(sources, "baostock", [{ kind: "financials" }])).toBe("strict");
    expect(resolveFundamentalsPitMode(sources, "", [{ kind: "shares" }])).toBe("strict");
    expect(resolveFundamentalsPitMode(sources, "eastmoney", [{ kind: "bars", timeframe: "1d" }])).toBeUndefined();
    // Auto mode with only statutoryLag-only source enabled (BaoStock disabled, Tushare unconfigured) -> statutory_lag
    const eastmoneyOnlySources: LiveSourceRow[] = [
      { ...baostockRow, enabled: false, role: "disabled" },
      eastmoneyRow,
      { ...tushareRow, keyConfigured: false },
    ];
    expect(resolveFundamentalsPitMode(eastmoneyOnlySources, "", [{ kind: "financials" }], ["CN"])).toBe("statutory_lag");
    // Auto mode for HK non-PIT shares (Yahoo) -> undefined (never forces strict PIT on HK shares)
    const hkYahooRow: LiveSourceRow = {
      ...eastmoneyRow,
      source: { sourceId: "yfinance", name: "Yahoo Finance" },
      coverage: [{ scope: { markets: ["HK"] }, kind: "shares", live: "none", pointInTime: false, statutoryLag: false }],
    };
    expect(resolveFundamentalsPitMode([hkYahooRow], "", [{ kind: "shares" }], ["HK"])).toBeUndefined();

    // Mixed-market Auto pitMode routing (P1-5):
    const secWorkingRow: LiveSourceRow = {
      ...secConfiguredRow,
      coverage: [
        { scope: { markets: ["US"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "full" },
        { scope: { markets: ["US"] }, kind: "shares", live: "none", pointInTime: true, statutoryLag: false, completeness: "full" },
      ],
    };
    // 1) US + HK shares -> omit pitMode so backend picks SEC for US and Yahoo for HK
    expect(resolveFundamentalsPitMode([secWorkingRow, hkYahooRow], "", [{ kind: "shares" }], ["US", "HK"])).toBeUndefined();
    expect(partitionKindsByPitMode([secWorkingRow, hkYahooRow], "", [{ kind: "shares" }], ["US", "HK"])).toEqual([
      { kinds: [{ kind: "shares" }], pitMode: undefined },
    ]);
    // 2) HK financials + shares (no HK financials source, only non-PIT HK Yahoo shares) -> omit pitMode
    expect(
      resolveFundamentalsPitMode([secWorkingRow, hkYahooRow], "", [{ kind: "financials" }, { kind: "shares" }], ["HK"]),
    ).toBeUndefined();
    expect(
      partitionKindsByPitMode([secWorkingRow, hkYahooRow], "", [{ kind: "financials" }, { kind: "shares" }], ["HK"]),
    ).toEqual([
      { kinds: [{ kind: "financials" }, { kind: "shares" }], pitMode: undefined },
    ]);
    // 3) US + HK financials + shares -> split shares out without pitMode="strict" while US financials keeps "strict"
    expect(
      partitionKindsByPitMode([secWorkingRow, hkYahooRow], "", [{ kind: "financials" }, { kind: "shares" }], ["US", "HK"]),
    ).toEqual([
      { kinds: [{ kind: "financials" }], pitMode: "strict" },
      { kinds: [{ kind: "shares" }], pitMode: undefined },
    ]);
    // 4) US + CN financials when CN only has Eastmoney enabled -> statutory_lag (US still picks SEC, CN picks Eastmoney)
    const usPlusEastmoneyOnly: LiveSourceRow[] = [
      secWorkingRow,
      { ...baostockRow, enabled: false, role: "disabled" },
      eastmoneyRow,
      { ...tushareRow, keyConfigured: false },
    ];
    expect(
      resolveFundamentalsPitMode(usPlusEastmoneyOnly, "", [{ kind: "financials" }], ["US", "CN"]),
    ).toBe("statutory_lag");
    // When CN also has strict BaoStock enabled, US + CN financials stays strict
    expect(
      resolveFundamentalsPitMode([secWorkingRow, baostockRow, eastmoneyRow], "", [{ kind: "financials" }], ["US", "CN"]),
    ).toBe("strict");

    const emReq = buildHistoryFetchRequest({
      kinds: [{ kind: "financials" }],
      startDate: "2020-01-01",
      endDate: "2025-12-31",
      todayStr: "2026-12-23",
      source: "eastmoney",
      pitMode: "statutory_lag",
      targetTab: "lists",
      pickedSymbols: [],
      pickedList: { key: "mkt:CN", label: "A-shares", count: 5000, market: "cn", kind: "market", id: "CN" },
      includeDelisted: false,
      canIncludeDelisted: false,
      resolvedScreenSymbols: null,
    });
    expect(emReq).toEqual({
      data: [{ kind: "financials" }],
      start: "2020-01-01",
      end: "2025-12-31",
      source: "eastmoney",
      pitMode: "statutory_lag",
      market: "CN",
    });

    // SEC missing contactEmail hint activates strictly for US financials when SEC lacks email,
    // including mixed watchlists when financialsSourceId resolves to "sec"
    expect(needsSecContactEmailHint({ sources: [secMissingRow], scopeHints: ["US"], financialsSelected: true, sourceOverride: "" })).toBe(true);
    expect(needsSecContactEmailHint({ sources: [secMissingRow], scopeHints: ["MIXED"], financialsSelected: true, sourceOverride: "", financialsSourceId: "sec" })).toBe(true);
    expect(needsSecContactEmailHint({ sources: [secConfiguredRow], scopeHints: ["US"], financialsSelected: true, sourceOverride: "" })).toBe(false);
    expect(needsSecContactEmailHint({ sources: [secMissingRow], scopeHints: ["CN"], financialsSelected: true, sourceOverride: "" })).toBe(false);
    expect(needsSecContactEmailHint({ sources: [secMissingRow], scopeHints: ["US"], financialsSelected: false, sourceOverride: "" })).toBe(false);

    // Per-kind fundamentals override only updates the covered kind (never leaks Yahoo shares override onto financials)
    const finCap: DownloadCapability = {
      id: "financials", group: "fundamentals", fetchKind: { kind: "financials" },
      label: "Financials", sourceId: "sec", sourceName: "SEC EDGAR", depthLabel: "",
    };
    const shCap: DownloadCapability = {
      id: "shares", group: "fundamentals", fetchKind: { kind: "shares" },
      label: "Shares", sourceId: "yfinance", sourceName: "Yahoo Finance", depthLabel: "",
    };
    const fundGrp: CapabilityGroup = { id: "fundamentals", label: "Fundamentals & research", items: [finCap, shCap] };
    const perKind = { shares: { sourceName: "Yahoo Finance", filingDateNote: null } };
    expect(buildKindRowMeta(finCap, fundGrp, { financials: true, shares: true }, perKind).effectiveSourceName).toBe("SEC EDGAR");
    expect(buildKindRowMeta(shCap, fundGrp, { financials: true, shares: true }, perKind).effectiveSourceName).toBe("Yahoo Finance");
  });

  it("localizes raw failure item kinds cleanly via failureKindLabel", () => {
    expect(failureKindLabel("financials")).toBe("Financials");
    expect(failureKindLabel("shares")).toBe("Shares");
    expect(failureKindLabel("actions")).toBe("Corporate actions");
    expect(failureKindLabel("factors")).toBe("Adjustment factors");
    expect(failureKindLabel("dragon_tiger")).toBe("Dragon-Tiger list");
    expect(failureKindLabel("margin")).toBe("Margin trading");
    expect(failureKindLabel("earnings_dates")).toBe("Earnings dates");
    expect(failureKindLabel("members")).toBe("Index members");
    expect(failureKindLabel("identity")).toBe("Symbol lookup");
    expect(failureKindLabel("bars:1d")).toBe("Daily");
    expect(failureKindLabel("bars:5m")).toBe("5 minutes");
    expect(failureKindLabel("bars:1h:mark")).toBe("1 hour (Mark price)");
    expect(failureKindLabel("bars:1d:index")).toBe("Daily (Index price)");
    expect(failureKindLabel("ohlcv:1d")).toBe("Daily");
    expect(failureKindLabel("derived_value:coinglass:oi:1d")).toBe("Derived series");
    expect(failureKindLabel("custom_vendor_kind")).toBe("custom_vendor_kind");
    expect(failureKindLabel("")).toBe("");

    installLanguage("zh-CN", { market: zhCN as Record<string, string> });
    try {
      expect(failureKindLabel("identity")).toBe("标的解析");
      expect(failureKindLabel("bars:1h:mark")).toBe("1 小时 (标记价)");
      expect(failureKindLabel("factors")).toBe("复权因子");
    } finally {
      installLanguage("en", {});
    }
  });
});

describe("DataGetTab real Chromium DOM rendering & fundamentals extension slot", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const kindsFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot } from "@talyx/sdk";
    import { DataGetKindsSection } from "${boardFs}/DataGetKindsSection.tsx";

    function Harness() {
      const [selected, setSelected] = useState({ "bars:1m": true, "bars:5m": true, financials: true });
      const [basis, setBasis] = useState("last");
      const groups = [
        {
          id: "bars",
          label: "Market bars",
          items: [
            { id: "bars:1m", group: "bars", fetchKind: { kind: "bars", timeframe: "1m" }, label: "1-minute bars", sourceId: "binance", sourceName: "Binance", depthLabel: "2020+" },
            { id: "bars:5m", group: "bars", fetchKind: { kind: "bars", timeframe: "5m" }, label: "5-minute bars", sourceId: "binance", sourceName: "Binance", depthLabel: "2020+" },
          ],
        },
        {
          id: "orderflow",
          label: "Order flow & high-frequency",
          items: [
            { id: "trades", group: "orderflow", fetchKind: { kind: "trades" }, label: "Trades", sourceId: "binance", sourceName: "Binance", depthLabel: "2021+" },
          ],
        },
        {
          id: "derivatives",
          label: "Derivatives",
          items: [
            { id: "funding_rate", group: "derivatives", fetchKind: { kind: "funding_rate" }, label: "Funding", sourceId: "binance", sourceName: "Binance", depthLabel: "2020+" },
          ],
        },
        {
          id: "fundamentals",
          label: "Fundamentals & research",
          items: [
            { id: "financials", group: "fundamentals", fetchKind: { kind: "financials" }, label: "Financials", sourceId: "sec", sourceName: "SEC EDGAR", depthLabel: "2009+" },
            { id: "actions", group: "fundamentals", fetchKind: { kind: "actions" }, label: "Corporate actions", sourceId: "yfinance", sourceName: "Yahoo Finance", depthLabel: "1980+" },
          ],
        },
      ];
      return React.createElement(TxRoot, null,
        React.createElement("div", { "data-testid": "basis-val" }, basis),
        React.createElement(DataGetKindsSection, {
          capabilityGroups: groups,
          selectedKinds: selected,
          showPriceBasis: true,
          priceBasis: basis,
          priceBasisChoices: ["last", "mark", "index"],
          basisScopeLabel: "Perpetuals",
          emptyMessage: "No enabled source covers it",
          onPriceBasisChange: setBasis,
          onToggleKind: (id, next) => setSelected(prev => ({ ...prev, [id]: next })),
          groupExtensions: {
            fundamentals: {
              titleNote: () => React.createElement("span", { "data-testid": "fund-title-note" }, "PIT standardized"),
              headerExtra: ({ selectedKinds }) => React.createElement("span", { "data-testid": "fund-header-extra" }, selectedKinds.financials ? "D1-ACTIVE" : "D1-IDLE"),
              footer: ({ group }) => React.createElement("div", { "data-testid": "fund-footer" }, "D1 slot items: " + group.items.length),
            },
          },
        }),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  const tabFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { DataGetTab } from "${boardFs}/DataGetTab.tsx";

    window.__calls = [];
    window.__mountedViews = [];
    window.__paidMode = false;

    const listsPayload = {
      watchlists: [
        { id: "wl_us", name: "US Watch", count: 2, market: "us", symbols: ["US:AAPL", "US:MSFT"] },
      ],
      screens: [],
      indices: [],
      markets: [
        { id: "US", name: "US Stocks", market: "us", count: 500, supportsDelisted: true },
      ],
      capabilities: {
        us: {
          supportsDelisted: true,
          downloadKinds: [
            { id: "bars:1d", group: "bars", fetchKind: { kind: "bars", timeframe: "1d" }, label: "Daily bars", sourceId: "alpaca", sourceName: "Alpaca", depthLabel: "2016+" },
            { id: "financials", group: "fundamentals", fetchKind: { kind: "financials" }, label: "Financials", sourceId: "sec", sourceName: "SEC EDGAR", depthLabel: "2009+" },
          ],
          recordKinds: [],
          priceBases: ["last"],
        },
      },
    };

    const ctx = {
      platform: {
        settings: { open(tab) { window.__calls.push({ op: "open_settings", tab }); } },
        panels: { openTarget(arg) { window.__calls.push({ op: "open_target", arg }); return Promise.resolve({}); } },
      },
      views: {
        mount(id, el, props, handlers) {
          window.__mountedViews.push({ id, props });
          window.__lastViewHandlers = handlers;
          el.textContent = "CONFIRM_VIEW:" + id;
          return { update(p) { window.__mountedViews.push({ id, props: p }); }, dispose() { el.textContent = ""; } };
        },
      },
      routes: {
        async fetch(route, init) {
          const body = init?.body ? JSON.parse(init.body) : {};
          window.__calls.push({ route, body });
          if (body.op === "get_lists") return { ok: true, status: 200, text: async () => JSON.stringify(listsPayload) };
          if (body.op === "disk") return { ok: true, status: 200, text: async () => JSON.stringify({ drive: "C:", free: 50_000_000_000 }) };
          if (body.op === "capabilities") return { ok: true, status: 200, text: async () => JSON.stringify({ capabilities: listsPayload.capabilities.us }) };
          if (body.op === "split_fetch") {
            return {
              ok: true,
              status: 200,
              text: async () => JSON.stringify({
                batches: [{ symbols: body.symbols, data: body.data, billing: window.__paidMode ? "paid" : "free" }],
              }),
            };
          }
          return { ok: true, status: 200, text: async () => JSON.stringify({}) };
        },
      },
      actions: {
        async call(action, input) {
          window.__calls.push({ action, input });
          if (action === "market.instruments.search") {
            return {
              results: [{
                instrument: {
                  instrumentId: "US:AAPL",
                  symbol: "AAPL",
                  displaySymbol: "AAPL",
                  name: "Apple Inc.",
                  venueId: "US",
                  identityVersion: 2,
                  assetClass: "equity",
                  marketType: "spot",
                },
              }],
            };
          }
          if (action === "market.estimate_fetch") {
            return {
              items: 500,
              estimatedBytes: 12_000_000,
              estimatedDownloadBytes: 24_000_000,
              estimatedSeconds: 42,
              paidRequired: Boolean(window.__paidMode),
              paidSources: window.__paidMode ? ["databento"] : [],
              estimatedCostUsd: null,
              failures: [],
              conflicts: [{
                code: "source_depth_conflict",
                instrumentId: "US:AAPL",
                symbol: "AAPL",
                kind: "bars",
                timeframe: "1d",
                requestedStart: "1577836800000000000",
                preferredSource: { sourceId: "alpaca", name: "Alpaca", earliest: "1609459200000000000", paid: false, usageBilled: false },
                deeperSource: { sourceId: "yfinance", name: "Yahoo Finance", earliest: "946684800000000000", paid: false, usageBilled: false },
                options: [
                  { id: "keep_preferred_trim_start", sourceId: "alpaca", start: "1609459200000000000", label: "Keep Alpaca" },
                  { id: "use_deeper_free", sourceId: "yfinance", start: "1577836800000000000", label: "Use Yahoo Finance" },
                ],
              }],
            };
          }
          if (action === "market.fetch") return { jobId: "job_1" };
          if (action === "market.downloads") return { state: "cancelled" };
          if (action === "market.write_source") return { ok: true };
          return {};
        },
      },
    };

    const brokenBinance = {
      source: { sourceId: "binance", name: "Binance" },
      enabled: true,
      state: "unreachable",
      problem: { code: "network", message: "timeout" },
      credentials: "none",
      localGateway: false,
      coverage: [],
      settings: { schema: [], values: {} },
      lastTest: null,
    };

    function App() {
      const [jobs, setJobs] = useState([]);
      window.__setJobs = setJobs;
      return React.createElement(TxRoot, null,
        React.createElement(ModuleContextProvider.Provider, { value: ctx },
          React.createElement(DataGetTab, {
            recordings: [],
            sources: [brokenBinance],
            jobs,
            active: true,
            onViewLibrary: () => window.__calls.push({ op: "view_library" }),
            onRefresh: () => window.__calls.push({ op: "refresh" }),
            groupExtensions: {
              fundamentals: {
                footer: () => React.createElement("div", { "data-testid": "tab-d1-slot" }, "D1 Fundamentals Extension Ready"),
              },
            },
          }),
        ),
      );
    }
    createRoot(document.getElementById("root")).render(React.createElement(App));
  </script>`;

  const fundamentalsFixture = `<div id="root"></div><script type="module">
    import React from "react";
    import { createRoot } from "react-dom/client";
    import { ModuleContextProvider, TxRoot } from "@talyx/sdk";
    import { DataGetTab } from "${boardFs}/DataGetTab.tsx";

    window.__fcalls = [];
    const listsPayload = {
      watchlists: [],
      screens: [],
      indices: [],
      markets: [
        { id: "CN", name: "A-shares", market: "cn", count: 300, supportsDelisted: true },
        { id: "US", name: "US Stocks", market: "us", count: 500, supportsDelisted: true },
      ],
      capabilities: {
        cn: {
          supportsDelisted: true,
          downloadKinds: [
            { id: "financials", group: "fundamentals", fetchKind: { kind: "financials" }, label: "Financials", sourceId: "baostock", sourceName: "Baostock", depthLabel: "since 2007" },
            { id: "shares", group: "fundamentals", fetchKind: { kind: "shares" }, label: "Shares", sourceId: "baostock", sourceName: "Baostock", depthLabel: "since 2007" },
          ],
          recordKinds: [],
          priceBases: ["last"],
        },
        us: {
          supportsDelisted: true,
          downloadKinds: [
            { id: "financials", group: "fundamentals", fetchKind: { kind: "financials" }, label: "Financials", sourceId: "sec", sourceName: "SEC EDGAR company facts", depthLabel: "" },
          ],
          recordKinds: [],
          priceBases: ["last"],
        },
      },
    };

    const ctx = {
      platform: {
        settings: { open(tab) { window.__fcalls.push({ op: "open_settings", tab }); } },
        panels: { openTarget(arg) { window.__fcalls.push({ op: "open_target", arg }); return Promise.resolve({}); } },
      },
      views: { mount() { return { update() {}, dispose() {} }; } },
      routes: {
        async fetch(route, init) {
          const body = init?.body ? JSON.parse(init.body) : {};
          if (body.op === "get_lists") return { ok: true, status: 200, text: async () => JSON.stringify(listsPayload) };
          if (body.op === "disk") return { ok: true, status: 200, text: async () => JSON.stringify({ drive: "C:", free: 50_000_000_000 }) };
          if (body.op === "capabilities") {
            const key = String(body.market || "cn").toLowerCase();
            return { ok: true, status: 200, text: async () => JSON.stringify({ capabilities: listsPayload.capabilities[key] || listsPayload.capabilities.cn }) };
          }
          return { ok: true, status: 200, text: async () => JSON.stringify({}) };
        },
      },
      actions: {
        async call(action, input) {
          window.__fcalls.push({ action, input });
          if (action === "market.estimate_fetch") {
            return { items: 300, estimatedBytes: 5_000_000, estimatedDownloadBytes: 5_000_000, estimatedSeconds: 900, paidRequired: false, paidSources: [], estimatedCostUsd: null, failures: [], conflicts: [] };
          }
          if (action === "market.fetch") return { jobId: "job_fin_1" };
          return {};
        },
      },
    };

    const sources = [
      {
        source: { sourceId: "baostock", name: "Baostock" },
        enabled: true, role: "preferred", state: "working", problem: null, keyConfigured: null, paid: false,
        credentials: "none", localGateway: false,
        coverage: [{ scope: { markets: ["CN"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "partial" }],
        settings: { schema: [], values: {} }, lastTest: null,
      },
      {
        source: { sourceId: "eastmoney", name: "Eastmoney" },
        enabled: true, role: "preferred", state: "working", problem: null, keyConfigured: null, paid: false,
        credentials: "none", localGateway: false,
        coverage: [{ scope: { markets: ["CN"] }, kind: "financials", live: "none", pointInTime: false, statutoryLag: true, completeness: "full" }],
        settings: { schema: [], values: {} }, lastTest: null,
      },
      {
        source: { sourceId: "tushare", name: "Tushare Pro" },
        enabled: true, role: "preferred", state: "not_configured", problem: null, keyConfigured: false, paid: true,
        credentials: "required", localGateway: false,
        coverage: [{ scope: { markets: ["CN"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "full" }],
        settings: { schema: [], values: {} }, lastTest: null,
      },
      {
        source: { sourceId: "sec", name: "SEC EDGAR company facts" },
        enabled: true, role: "preferred", state: "not_configured", problem: null, keyConfigured: null, paid: false,
        credentials: "none", localGateway: false,
        coverage: [{ scope: { markets: ["US"] }, kind: "financials", live: "none", pointInTime: true, statutoryLag: false, completeness: "full" }],
        settings: { schema: [], values: { contactEmail: "" } }, lastTest: null,
      },
    ];

    createRoot(document.getElementById("root")).render(
      React.createElement(TxRoot, null,
        React.createElement(ModuleContextProvider.Provider, { value: ctx },
          React.createElement(DataGetTab, {
            recordings: [],
            sources,
            jobs: [],
            active: true,
            onViewLibrary: () => undefined,
            onRefresh: () => undefined,
          }),
        ),
      ),
    );
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-market-get-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "market-get-fixtures",
        configureServer(dev) {
          const routes: Record<string, string> = {
            "/__mkt_kinds__": kindsFixture,
            "/__mkt_tab__": tabFixture,
            "/__mkt_fund__": fundamentalsFixture,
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

  it("renders all 4 capability groups and preserves reactive fundamentals extension slots for D1", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__mkt_kinds__`);
    await page.locator('[data-group="fundamentals"]').waitFor({ timeout: 15_000 });

    // All 4 semantic groups present in canonical order
    const groupIds = await page.locator(".mkb-dp-group").evaluateAll(els => els.map(el => el.getAttribute("data-group")));
    expect(groupIds).toEqual(["bars", "orderflow", "derivatives", "fundamentals"]);

    // Fundamentals extension slots rendered inside fundamentals group and react to checkbox toggles
    const fundGroup = page.locator('[data-group="fundamentals"]');
    expect(await fundGroup.getByTestId("fund-title-note").textContent()).toBe("PIT standardized");
    expect(await fundGroup.getByTestId("fund-header-extra").textContent()).toBe("D1-ACTIVE");
    expect(await fundGroup.getByTestId("fund-footer").textContent()).toBe("D1 slot items: 2");

    await fundGroup.getByRole("checkbox", { name: "Financials" }).click();
    expect(await fundGroup.getByTestId("fund-header-extra").textContent()).toBe("D1-IDLE");

    // Bars covering note + price basis toggle work cleanly
    const barsGroup = page.locator('[data-group="bars"]');
    expect(await barsGroup.getByText("Covered by 1m").isVisible()).toBe(true);
    await barsGroup.getByRole("button", { name: "Mark price" }).click();
    expect(await page.getByTestId("basis-val").textContent()).toBe("mark");

    await page.close();
  }, 30_000);

  it("orchestrates target pane, fundamentals slot, live estimate, depth conflicts, free download, and paid confirm handoff", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__mkt_tab__`);

    // Target pane loads default US Stocks list + unreachable Binance banner + D1 fundamentals slot
    await page.getByRole("option", { name: /US Stocks/ }).waitFor({ timeout: 15_000 });
    expect(await page.getByText("Binance unreachable").isVisible()).toBe(true);
    expect(await page.getByTestId("tab-d1-slot").textContent()).toBe("D1 Fundamentals Extension Ready");

    // Live estimate settles with separate Download traffic and On-disk size + depth conflict card
    await page.getByText("Download traffic").waitFor({ timeout: 10_000 });
    expect(await page.getByText("On-disk size").isVisible()).toBe(true);
    expect(await page.getByText("Source history depth conflict").isVisible()).toBe(true);

    // Clicking "Use Yahoo Finance for full range" triggers scoped estimate with source="yfinance"
    await page.getByRole("button", { name: "Use Yahoo Finance for full range" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { source?: string } }[] }).__calls
        .some(c => c.action === "market.estimate_fetch" && c.input?.source === "yfinance"),
    );

    // Free download submits client.fetch with billing: "free" and reveals Download tasks section
    await page.getByRole("button", { name: /Download \(500\)/ }).click();
    await page.getByText("Download tasks").waitFor({ timeout: 10_000 });
    const fetchCalls = await page.evaluate(() =>
      (window as unknown as { __calls: { action?: string; input?: Record<string, unknown> }[] }).__calls
        .filter(c => c.action === "market.fetch"),
    );
    expect(fetchCalls).toHaveLength(1);
    expect(fetchCalls[0]!.input!.billing).toBe("free");

    // Inject a running job and click Cancel -> triggers market.downloads({ op: "cancel" })
    await page.evaluate(() => {
      (window as unknown as { __setJobs: (rows: unknown[]) => void }).__setJobs([{
        jobId: "job_1",
        state: "running",
        request: { targets: ["US"], targetCount: 500, kinds: [{ kind: "bars", timeframe: "1d" }], billing: "free" },
        progress: { done: 10, total: 500, rows: 1000, bytes: 8000, failed: 0 },
      }]);
    });
    await page.getByRole("button", { name: "Cancel" }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __calls: { action?: string; input?: { operation?: { op?: string } } }[] }).__calls
        .some(c => c.action === "market.downloads" && c.input?.operation?.op === "cancel"),
    );

    // Switch to Symbols tab, search AAPL, pick it, enable paid mode, and verify market.fetch_confirm mounts
    await page.getByRole("button", { name: "Symbols" }).click();
    await page.getByPlaceholder("Search symbols…").fill("AAPL");
    await page.getByRole("option", { name: /AAPL/ }).waitFor({ timeout: 10_000 });
    await page.getByRole("option", { name: /AAPL/ }).click();
    expect(await page.getByText("Selected (1)").isVisible()).toBe(true);

    await page.evaluate(() => {
      (window as unknown as { __paidMode: boolean }).__paidMode = true;
    });
    await page.getByRole("button", { name: /Download \(1\)/ }).click();
    await page.getByText("CONFIRM_VIEW:market.fetch_confirm").waitFor({ timeout: 10_000 });
    const mountedViews = await page.evaluate(() =>
      (window as unknown as { __mountedViews: { id: string }[] }).__mountedViews,
    );
    expect(mountedViews.some(v => v.id === "market.fetch_confirm")).toBe(true);

    await page.close();
  }, 30_000);

  it("wires fundamentals group source selection (BaoStock vs Eastmoney pitMode) and SEC missing-email settings hint", async () => {
    const page = await context.newPage();
    await page.goto(`${origin}/__mkt_fund__`);

    // CN A-shares loads with fundamentals group containing Financials + Shares and distinct source override options
    await page.locator('[data-group="fundamentals"]').waitFor({ timeout: 15_000 });
    const select = page.getByLabel("Source for this fetch");
    await select.waitFor({ timeout: 10_000 });
    const optionTexts = await select.locator("option").allTextContents();
    expect(optionTexts).toContain("Baostock (Real filing dates)");
    expect(optionTexts).toContain("Eastmoney (Full statements, statutory lag)");
    // Unconfigured paid Tushare (keyConfigured=false) MUST NOT appear in the fetch override dropdown!
    expect(optionTexts.some(txt => txt.includes("Tushare"))).toBe(false);

    // Select Eastmoney -> estimate_fetch receives source="eastmoney" + pitMode="statutory_lag" and row updates
    await select.selectOption("eastmoney");
    await page.waitForFunction(() =>
      (window as unknown as { __fcalls: { action?: string; input?: { source?: string; pitMode?: string } }[] }).__fcalls
        .some(c => c.action === "market.estimate_fetch" && c.input?.source === "eastmoney" && c.input?.pitMode === "statutory_lag"),
    );
    expect(await page.locator('[data-group="fundamentals"]').getByText("Statutory lag").first().isVisible()).toBe(true);

    // Clicking Download passes explicit source="eastmoney" and pitMode="statutory_lag" to market.fetch
    await page.getByRole("button", { name: /Download \(300\)/ }).click();
    await page.waitForFunction(() =>
      (window as unknown as { __fcalls: { action?: string; input?: { source?: string; pitMode?: string } }[] }).__fcalls
        .some(c => c.action === "market.fetch" && c.input?.source === "eastmoney" && c.input?.pitMode === "statutory_lag"),
    );

    // Switch target to US Stocks (SEC contactEmail missing) -> quiet inline SEC settings hint renders and opens source:sec
    await page.getByRole("option", { name: /US Stocks/ }).click();
    const secHint = page.getByTestId("sec-email-hint");
    await secHint.waitFor({ timeout: 10_000 });
    expect(await secHint.getByText("SEC EDGAR requires a contact e-mail before downloading US financials.").isVisible()).toBe(true);
    await secHint.getByRole("button", { name: "SEC settings" }).click();
    const openCalls = await page.evaluate(() =>
      (window as unknown as { __fcalls: { op?: string; arg?: { objectId?: string } }[] }).__fcalls
        .filter(c => c.op === "open_target"),
    );
    expect(openCalls.some(c => c.arg?.objectId === "source:sec")).toBe(true);

    await page.close();
  }, 30_000);
});
