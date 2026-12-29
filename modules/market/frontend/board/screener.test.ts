import { describe, expect, it } from "vitest";
import {
  COND_FIELDS,
  abortableSleep,
  baseScopes,
  buildScreenRequestPayload,
  buildWriteScreenOperation,
  canonicalScreenSymbol,
  isAbortError,
  marketKindOf,
  planScreenSaveAction,
  resolveScreenerEmptyKind,
  resolveSortForDefinition,
  scopeKeyOf,
  shouldApplyCatalogDefinition,
  suggestCopyScreenName,
  toBoardInst,
  type ScreenRowObj,
} from "./screenerModel";
import { buildScreenerGroups } from "./ScreenerResults";

describe("Screener User Rule 1: save, Save As, preset copy, catalog decoupling, debounce, abort & sort", () => {
  it("updates saved user screens in place with screenId and revision on Save", () => {
    expect(planScreenSaveAction("sc-abc", false)).toBe("update_in_place");

    const op = buildWriteScreenOperation({
      activeId: "sc-abc",
      revision: 7,
      name: "Momentum",
      mode: "formula",
      scope: { kind: "market", market: "CN" },
      conditions: [],
      formula: "pct > 5",
      script: "",
      createNew: false,
    });
    expect(op.op).toBe("save");
    if (op.op === "save") {
      expect(op.screenId).toBe("sc-abc");
      expect(op.revision).toBe(7);
      expect(op.formula).toBe("pct > 5");
    }

    const scriptOp = buildWriteScreenOperation({
      activeId: "sc-script-1",
      revision: 3,
      name: "My Script",
      mode: "script",
      scope: { kind: "market", market: "US" },
      conditions: [],
      formula: "",
      script: "def screen(m): return []",
      createNew: false,
    });
    expect(scriptOp.op).toBe("save_script");
    if (scriptOp.op === "save_script") {
      expect(scriptOp.screenId).toBe("sc-script-1");
      expect(scriptOp.revision).toBe(3);
    }
  });

  it("creates a new screen (without screenId/revision) on Save As or when saving an official read-only Preset", () => {
    expect(planScreenSaveAction("sc-abc", true)).toBe("prompt_new_name");
    expect(planScreenSaveAction("preset:cn_gainers", false)).toBe("prompt_new_name");
    expect(suggestCopyScreenName("A-shares gainers", true)).toBe("A-shares gainers (Copy)");

    const saveAsOp = buildWriteScreenOperation({
      activeId: "sc-abc",
      revision: 7,
      name: "Momentum Copy",
      mode: "conditions",
      scope: { kind: "market", market: "CN" },
      conditions: [{ field: "pct", op: ">", rhs: "3" }],
      formula: "",
      script: "",
      createNew: true,
    });
    expect(saveAsOp.op).toBe("save");
    if (saveAsOp.op === "save") {
      expect(saveAsOp.screenId).toBeUndefined();
      expect(saveAsOp.revision).toBeUndefined();
      expect(saveAsOp.name).toBe("Momentum Copy");
    }

    const presetSaveOp = buildWriteScreenOperation({
      activeId: "preset:cn_gainers",
      revision: null,
      name: "My CN Gainers",
      mode: "conditions",
      scope: { kind: "market", market: "CN" },
      conditions: [{ field: "pct", op: ">", rhs: 2 }],
      formula: "",
      script: "",
      createNew: true,
    });
    expect(presetSaveOp.op).toBe("save");
    if (presetSaveOp.op === "save") {
      expect(presetSaveOp.screenId).toBeUndefined();
      expect(presetSaveOp.revision).toBeUndefined();
    }
  });

  it("decouples background catalog refreshes from unsaved edits in the editor", () => {
    // Initial load: not applied yet, not dirty -> apply.
    expect(shouldApplyCatalogDefinition({ activeId: "preset:cn_gainers", appliedId: null, dirty: false })).toBe(true);
    // Catalog refreshed with same activeId already applied -> never overwrite.
    expect(shouldApplyCatalogDefinition({ activeId: "preset:cn_gainers", appliedId: "preset:cn_gainers", dirty: false })).toBe(false);
    // Unsaved user edits -> never overwrite even if activeId changed without explicit reset.
    expect(shouldApplyCatalogDefinition({ activeId: "sc-1", appliedId: "preset:cn_gainers", dirty: true })).toBe(false);
  });

  it("eliminates the 220ms debounce empty-state flash via hasRun + pendingRun", () => {
    expect(resolveScreenerEmptyKind({ running: false, pendingRun: true, hasRun: false, mode: "conditions", problem: null })).toBe("scanning");
    expect(resolveScreenerEmptyKind({ running: false, pendingRun: false, hasRun: false, mode: "formula", problem: null })).toBe("scanning");
    expect(resolveScreenerEmptyKind({ running: false, pendingRun: false, hasRun: false, mode: "script", problem: null })).toBe("idle_script");
    expect(resolveScreenerEmptyKind({ running: false, pendingRun: false, hasRun: true, mode: "conditions", problem: "Syntax error" })).toBe("error");
    expect(resolveScreenerEmptyKind({ running: false, pendingRun: false, hasRun: true, mode: "conditions", problem: null })).toBe("no_matches");
  });

  it("aborts startMissingFetch polling sleep immediately when signal aborts", async () => {
    const ac = new AbortController();
    const p = abortableSleep(5000, ac.signal);
    ac.abort();
    await expect(p).rejects.toSatisfy((err: unknown) => isAbortError(err));
  });

  it("includes sortBy and sortDir in backend screen requests when sorting by header", () => {
    const req = buildScreenRequestPayload({
      mode: "conditions",
      scope: { kind: "market", market: "HK" },
      conditions: [{ field: "pct", op: ">", rhs: 0 }],
      formula: "",
      script: "",
      groupBy: null,
      sort: { key: "turnover", dir: 1 },
      fill: "none",
    });
    expect(req.sortBy).toBe("turnover");
    expect(req.sortDir).toBe("asc");
    expect(req.fill).toBe("none");
  });

  it("preserves full 5-digit HK stock codes in Screener rows", () => {
    const inst = toBoardInst({
      symbol: "00700.HK",
      instrumentId: "inst-700",
      name: "Tencent Holdings",
      venueId: "HK",
      last: 380.2,
      pct: 1.5,
      volume: 1000000,
      turnover: 380200000,
    });
    expect(inst.code).toBe("00700.HK");
    expect(inst.market).toBe("HK");

    const padded = toBoardInst({
      symbol: "9988.HK",
      instrumentId: "inst-9988",
      name: "Alibaba Group",
      venueId: "HK",
      last: 88.5,
      pct: -0.4,
      volume: 500000,
      turnover: 44250000,
    });
    expect(padded.code).toBe("09988.HK");
  });

  it("resets incompatible current sort key when applying a saved screen definition without sortBy", () => {
    // Switching from CN margin sort to a US saved screen without sortBy resets to pct desc.
    expect(
      resolveSortForDefinition(
        { scope: { kind: "market", market: "US" } },
        { key: "financing_net_buy", dir: -1 },
      ),
    ).toEqual({ key: "pct", dir: -1 });

    // Switching from crypto perp funding_8h sort to crypto spot saved screen resets to pct desc.
    expect(
      resolveSortForDefinition(
        { scope: { kind: "market", market: "crypto", marketType: "spot" } },
        { key: "funding_8h", dir: -1 },
      ),
    ).toEqual({ key: "pct", dir: -1 });

    // Switching from equity pe sort to crypto spot resets to pct desc.
    expect(
      resolveSortForDefinition(
        { scope: { kind: "market", market: "crypto" } },
        { key: "pe", dir: 1 },
      ),
    ).toEqual({ key: "pct", dir: -1 });

    // Compatible sort key (e.g. turnover) is preserved when def.sortBy is omitted.
    expect(
      resolveSortForDefinition(
        { scope: { kind: "market", market: "US" } },
        { key: "turnover", dir: -1 },
      ),
    ).toEqual({ key: "turnover", dir: -1 });

    // Explicit def.sortBy always wins.
    expect(
      resolveSortForDefinition(
        { scope: { kind: "market", market: "crypto", marketType: "swap" }, sortBy: "oi", sortDir: "asc" },
        { key: "pct", dir: -1 },
      ),
    ).toEqual({ key: "oi", dir: 1 });
  });

  it("keeps watchlist and custom instruments scopes distinct instead of falling back to CN", () => {
    expect(scopeKeyOf({ kind: "watchlist", watchlistId: "wl_global_1" })).toBe("watchlist:wl_global_1");
    expect(scopeKeyOf({ kind: "instruments", symbols: ["AAPL", "BTC/USDT"] })).toBe("custom:instruments");
    expect(scopeKeyOf({ kind: "watchlist", watchlistId: "wl_global_1" })).not.toBe("CN");
  });

  it("exposes all 37 canonical financial metrics with decimal defaults and zero legacy aliases", () => {
    const byValue = new Map(COND_FIELDS.map((f) => [f.value, f]));
    const canonical37 = [
      "revenue_ttm", "revenue_q", "gross_profit_ttm", "operating_income_ttm", "ebitda_ttm",
      "net_income_ttm", "net_income_q", "eps_ttm", "ocf_ttm", "fcf_ttm", "rd_expense_ttm",
      "dividends_paid_ttm", "revenue_yoy", "net_income_yoy", "eps_yoy", "total_assets_mrq",
      "total_liabilities_mrq", "book_value_mrq", "cash_mrq", "net_debt_mrq", "roe_ttm",
      "roa_ttm", "gross_margin_ttm", "net_margin_ttm", "operating_margin_ttm",
      "rd_to_revenue_ttm", "debt_to_assets", "debt_to_equity", "current_ratio",
      "market_cap", "pe_ttm", "pb_mrq", "ps_ttm", "pcf_ttm", "ev_ebitda", "fcf_yield",
      "dividend_yield",
    ];
    for (const metric of canonical37) {
      expect(byValue.has(metric)).toBe(true);
    }
    expect(byValue.get("roe_ttm")?.defaultRhs).toBe("0.15");
    expect(byValue.get("gross_margin_ttm")?.defaultRhs).toBe("0.30");
    for (const legacy of ["roe", "rev_yoy", "net_yoy", "debt_ratio", "div_yield", "gross_margin", "net_margin"]) {
      expect(byValue.has(legacy)).toBe(false);
    }
  });

  it("supports TW market kind, baseScopes, TWD toBoardInst, .TW/.TWO display code, and percent dy field", () => {
    expect(marketKindOf("TW", { kind: "market", market: "TW" })).toBe("tw");
    expect(baseScopes().some((s) => s.value === "TW" && s.group === "equity")).toBe(true);

    const dyField = COND_FIELDS.find((f) => f.value === "dy");
    expect(dyField).toBeDefined();
    expect(dyField?.markets).toEqual(["tw"]);
    expect(dyField?.format).toBe("percent");

    const row = {
      symbol: "6488.TWO",
      instrumentId: "inst-6488",
      name: "環球晶",
      venueId: "TW",
      last: 516,
      pct: 3.2,
      volume: 1800000,
      turnover: 928800000,
    };
    expect(canonicalScreenSymbol(row)).toBe("6488.TWO");
    const inst = toBoardInst(row);
    expect(inst.market).toBe("TW");
    expect(inst.ccy).toBe("TWD");
    expect(inst.code).toBe("6488.TWO");
    expect(inst.symbol).toBe("6488.TWO");

    // Foreign-currency TW ETFs preserve explicit ccy / currency instead of hardcoding TWD
    const usdEtf = toBoardInst({ ...row, symbol: "00687C.TWO", ccy: "USD" });
    expect(usdEtf.ccy).toBe("USD");
    const cnyEtf = toBoardInst({ ...row, symbol: "00639K.TW", currency: "CNY" });
    expect(cnyEtf.ccy).toBe("CNY");
  });

  it("groups non-boards screener fields like industry by string value without NaN while keeping boards numeric", () => {
    const mkRow = (symbol: string, extra: Partial<ScreenRowObj> = {}): ScreenRowObj => ({
      symbol,
      instrumentId: `us:${symbol}`,
      name: symbol,
      venueId: "US",
      last: 100,
      pct: 1.5,
      volume: 1000,
      turnover: 100000,
      ...extra,
    });

    const industryRows = [
      mkRow("NVDA", { industry: "Semiconductors" }),
      mkRow("AMD", { industry: "Semiconductors" }),
      mkRow("MSFT", { industry: "Software" }),
      mkRow("UNKNOWN", { industry: null }),
      mkRow("BLANK", { industry: "   " }),
    ];
    const groups = buildScreenerGroups(industryRows, "industry");
    expect(groups).toBeDefined();
    expect(groups!.map(g => g.name)).toEqual(["Semiconductors", "Software", "Other"]);
    expect(groups![0].rows.map(r => r.symbol)).toEqual(["NVDA", "AMD"]);
    expect(groups![1].rows.map(r => r.symbol)).toEqual(["MSFT"]);
    expect(groups![2].rows.map(r => r.symbol)).toEqual(["UNKNOWN", "BLANK"]);
    for (const g of groups!) {
      expect(g.name).not.toContain("NaN");
      expect(g.name).not.toContain("boards in a row");
    }

    const boardRows = [
      mkRow("000001.SZ", { venueId: "CN", boards: 1 }),
      mkRow("000002.SZ", { venueId: "CN", boards: 3 }),
      mkRow("000003.SZ", { venueId: "CN", boards: 3 }),
    ];
    const boardGroups = buildScreenerGroups(boardRows, "boards");
    expect(boardGroups!.map(g => g.name)).toEqual(["3 boards in a row", "First board"]);
    expect(boardGroups![0].rows.map(r => r.symbol)).toEqual(["000002.SZ", "000003.SZ"]);
  });
});
