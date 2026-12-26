/* Pure domain types, scope/condition helpers, and User Rule 1 state/payload builders for the Market Screener. */
import type { ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { formatDisplayCode } from "./cells";
import { priceDp } from "./format";
import type { ScreenMode } from "./nav";
import type { Sort } from "./QuoteTable";
import type { BoardInstrument, MarketCode } from "./types";

export type SavedScreenSummary = Extract<ContractTypes["read_screen"]["output"], { view: "list" }>["screens"][number];
export type ScreenOutput = Extract<ContractTypes["screen"]["output"], { rows: unknown[] }>;
export type MissingHistory = NonNullable<ScreenOutput["missingHistory"]>;

export interface CondRow {
  field: string;
  op: string;
  rhs?: unknown;
  lo?: unknown;
  hi?: unknown;
  label?: string;
  [k: string]: unknown;
}

export interface PresetDef {
  id: string;
  name: string;
  market: string;
  section: string;
  mode: ScreenMode;
  scope: Record<string, unknown>;
  timeframe: string;
  conditions?: CondRow[];
  formula?: string;
  script?: string;
  groupBy?: string;
  sortBy?: string;
  sortDir?: "asc" | "desc";
}

export interface ScreenRowObj {
  symbol: string;
  instrumentId: string;
  name: string;
  venueId: string;
  last: number | null;
  pct: number | null;
  volume: number | null;
  turnover: number | null;
  boards?: number | null;
  yboards?: number | null;
  sealed_amount?: number | null;
  breaks?: number | null;
  industry?: string | null;
  financing_net_buy?: number | null;
  funding_8h?: number | null;
  oi?: number | null;
  market_cap?: number | null;
  fdv?: number | null;
  buyVolume?: number | null;
  sellVolume?: number | null;
  delta?: number | null;
  ccy?: string | null;
  currency?: string | null;
  [k: string]: unknown;
}

export type MarketKind = "cn" | "us" | "hk" | "tw" | "crypto_spot" | "crypto_perp";
export type ScopeGroup = "equity" | "crypto_all" | "spot" | "perp" | "watchlist" | "custom";
export type CondGroupKey =
  | "price_volume"
  | "valuation"
  | "profitability"
  | "growth"
  | "financials"
  | "market_specific"
  | "technical";

export interface ScopeOption {
  value: string;
  label: string;
  group: ScopeGroup;
  scope: Record<string, unknown>;
}

export type MetricFormatKind = "compact" | "ratio" | "percent" | "multiple" | "price";

export interface CondFieldOption {
  value: string;
  label: () => string;
  defaultRhs: string;
  group: CondGroupKey;
  markets: MarketKind[];
  format?: MetricFormatKind;
}

export const CRYPTO_SOURCE_IDS = new Set([
  "binance", "bitfinex", "bitget", "bybit", "coinbase", "cryptocom",
  "deribit", "gate", "htx", "hyperliquid", "kraken", "kucoin", "mexc", "okx",
]);

export const COND_GROUPS: { key: CondGroupKey; label: () => string }[] = [
  { key: "price_volume", label: () => t("Price & volume") },
  { key: "valuation", label: () => t("Valuation") },
  { key: "profitability", label: () => t("Profitability & solvency") },
  { key: "growth", label: () => t("Growth") },
  { key: "financials", label: () => t("Income, cash flow & balance sheet") },
  { key: "market_specific", label: () => t("Market-specific") },
  { key: "technical", label: () => t("Technical indicators") },
];

const ALL_EQUITIES: MarketKind[] = ["cn", "us", "hk", "tw"];
const ALL_MARKETS: MarketKind[] = ["cn", "us", "hk", "tw", "crypto_spot", "crypto_perp"];
const ALL_CRYPTO: MarketKind[] = ["crypto_spot", "crypto_perp"];

export const COND_FIELDS: CondFieldOption[] = [
  // Price & volume
  { value: "last", label: () => t("Last"), defaultRhs: "10", group: "price_volume", markets: ALL_MARKETS },
  { value: "pct", label: () => t("Chg %"), defaultRhs: "3", group: "price_volume", markets: ALL_MARKETS },
  { value: "turnover", label: () => t("Turnover"), defaultRhs: "100000000", group: "price_volume", markets: ALL_MARKETS },
  { value: "volume", label: () => t("Volume"), defaultRhs: "1000000", group: "price_volume", markets: ALL_MARKETS },
  { value: "turn_pct", label: () => t("Turn %"), defaultRhs: "5", group: "price_volume", markets: ALL_EQUITIES },
  { value: "vol_ratio", label: () => t("Vol ratio"), defaultRhs: "2", group: "price_volume", markets: ALL_MARKETS },
  // Valuation (#30-#37 + crypto FDV)
  { value: "market_cap", label: () => t("Mkt cap"), defaultRhs: "1000000000", group: "valuation", markets: ALL_MARKETS, format: "compact" },
  { value: "pe_ttm", label: () => t("P/E (TTM)"), defaultRhs: "25", group: "valuation", markets: ALL_EQUITIES, format: "multiple" },
  { value: "pb_mrq", label: () => t("P/B (MRQ)"), defaultRhs: "3", group: "valuation", markets: ALL_EQUITIES, format: "multiple" },
  { value: "ps_ttm", label: () => t("P/S (TTM)"), defaultRhs: "5", group: "valuation", markets: ALL_EQUITIES, format: "multiple" },
  { value: "pcf_ttm", label: () => t("P/CF (TTM)"), defaultRhs: "15", group: "valuation", markets: ALL_EQUITIES, format: "multiple" },
  { value: "ev_ebitda", label: () => t("EV/EBITDA"), defaultRhs: "12", group: "valuation", markets: ALL_EQUITIES, format: "multiple" },
  { value: "fcf_yield", label: () => t("FCF yield"), defaultRhs: "0.05", group: "valuation", markets: ALL_EQUITIES, format: "ratio" },
  { value: "dividend_yield", label: () => t("Dividend yield"), defaultRhs: "0.03", group: "valuation", markets: ALL_EQUITIES, format: "ratio" },
  { value: "dy", label: () => t("Div yield (%)"), defaultRhs: "5", group: "valuation", markets: ["tw"], format: "percent" },
  { value: "fdv", label: () => t("FDV"), defaultRhs: "1000000000", group: "valuation", markets: ALL_CRYPTO, format: "compact" },
  // Profitability & solvency (#21-#29, decimals)
  { value: "roe_ttm", label: () => t("ROE (TTM)"), defaultRhs: "0.15", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "roa_ttm", label: () => t("ROA (TTM)"), defaultRhs: "0.08", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "gross_margin_ttm", label: () => t("Gross margin (TTM)"), defaultRhs: "0.30", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "net_margin_ttm", label: () => t("Net margin (TTM)"), defaultRhs: "0.10", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "operating_margin_ttm", label: () => t("Operating margin (TTM)"), defaultRhs: "0.15", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "rd_to_revenue_ttm", label: () => t("R&D / revenue (TTM)"), defaultRhs: "0.05", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "debt_to_assets", label: () => t("Debt / assets"), defaultRhs: "0.60", group: "profitability", markets: ALL_EQUITIES, format: "ratio" },
  { value: "debt_to_equity", label: () => t("Debt / equity"), defaultRhs: "1.0", group: "profitability", markets: ALL_EQUITIES, format: "multiple" },
  { value: "current_ratio", label: () => t("Current ratio"), defaultRhs: "1.5", group: "profitability", markets: ALL_EQUITIES, format: "multiple" },
  // Growth (#13-#15, decimals)
  { value: "revenue_yoy", label: () => t("Revenue YoY"), defaultRhs: "0.15", group: "growth", markets: ALL_EQUITIES, format: "ratio" },
  { value: "net_income_yoy", label: () => t("Net income YoY"), defaultRhs: "0.15", group: "growth", markets: ALL_EQUITIES, format: "ratio" },
  { value: "eps_yoy", label: () => t("EPS YoY"), defaultRhs: "0.15", group: "growth", markets: ALL_EQUITIES, format: "ratio" },
  // Income, cash flow & balance sheet (#1-#12, #16-#20)
  { value: "revenue_ttm", label: () => t("Revenue (TTM)"), defaultRhs: "1000000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "revenue_q", label: () => t("Revenue (Q)"), defaultRhs: "250000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "gross_profit_ttm", label: () => t("Gross profit (TTM)"), defaultRhs: "300000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "operating_income_ttm", label: () => t("Operating income (TTM)"), defaultRhs: "150000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "ebitda_ttm", label: () => t("EBITDA (TTM)"), defaultRhs: "200000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "net_income_ttm", label: () => t("Net income (TTM)"), defaultRhs: "100000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "net_income_q", label: () => t("Net income (Q)"), defaultRhs: "25000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "eps_ttm", label: () => t("EPS (TTM)"), defaultRhs: "1", group: "financials", markets: ALL_EQUITIES, format: "price" },
  { value: "ocf_ttm", label: () => t("Operating cash flow (TTM)"), defaultRhs: "100000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "fcf_ttm", label: () => t("Free cash flow (TTM)"), defaultRhs: "50000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "rd_expense_ttm", label: () => t("R&D expense (TTM)"), defaultRhs: "50000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "dividends_paid_ttm", label: () => t("Dividends paid (TTM)"), defaultRhs: "10000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "total_assets_mrq", label: () => t("Total assets (MRQ)"), defaultRhs: "1000000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "total_liabilities_mrq", label: () => t("Total liabilities (MRQ)"), defaultRhs: "500000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "book_value_mrq", label: () => t("Book value (MRQ)"), defaultRhs: "500000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "cash_mrq", label: () => t("Cash (MRQ)"), defaultRhs: "100000000", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  { value: "net_debt_mrq", label: () => t("Net debt (MRQ)"), defaultRhs: "0", group: "financials", markets: ALL_EQUITIES, format: "compact" },
  // Market-specific
  { value: "financing_net_buy", label: () => t("Net financing bought"), defaultRhs: "50000000", group: "market_specific", markets: ["cn"] },
  { value: "funding_8h", label: () => t("Funding (8h)"), defaultRhs: "0.01", group: "market_specific", markets: ["crypto_perp"] },
  { value: "oi", label: () => t("Open interest"), defaultRhs: "50000000", group: "market_specific", markets: ["crypto_perp"] },
  // Technical indicators
  { value: "rsi(close, 14)", label: () => t("RSI (14)"), defaultRhs: "70", group: "technical", markets: ALL_MARKETS },
  { value: "close", label: () => t("Close vs SMA 20"), defaultRhs: "sma(close, 20)", group: "technical", markets: ALL_MARKETS },
];

export const COND_FIELDS_BY_KEY: ReadonlyMap<string, CondFieldOption> = new Map(
  COND_FIELDS.map(f => [f.value, f]),
);

export const COND_OPS: { value: string; label: string }[] = [
  { value: ">", label: ">" },
  { value: ">=", label: ">=" },
  { value: "<", label: "<" },
  { value: "<=", label: "<=" },
  { value: "==", label: "==" },
  { value: "between", label: ".." },
];

const CN_ONLY_IDENTIFIERS = [
  "is_limit_up", "is_broken_limit", "is_limit_down", "was_limit_up", "boards", "yboards",
  "financing_net_buy", "financing_buy", "financing_balance", "financing_net_5d", "st",
];
const EQUITY_ONLY_IDENTIFIERS = [
  "turn_pct", "turnPct", "pe", "pb", "dy", "div_yield", "assetClass", "asset_class",
  "pe_ttm", "pb_mrq", "ps_ttm", "pcf_ttm", "ev_ebitda", "fcf_yield", "dividend_yield",
  "revenue_ttm", "revenue_q", "gross_profit_ttm", "operating_income_ttm", "ebitda_ttm",
  "net_income_ttm", "net_income_q", "eps_ttm", "ocf_ttm", "fcf_ttm", "rd_expense_ttm",
  "dividends_paid_ttm", "revenue_yoy", "net_income_yoy", "eps_yoy",
  "total_assets_mrq", "total_liabilities_mrq", "book_value_mrq", "cash_mrq", "net_debt_mrq",
  "roe_ttm", "roa_ttm", "gross_margin_ttm", "net_margin_ttm", "operating_margin_ttm",
  "rd_to_revenue_ttm", "debt_to_assets", "debt_to_equity", "current_ratio",
];
const PERP_ONLY_IDENTIFIERS = ["funding_8h", "funding", "funding_annual", "oi", "open_interest"];
const CRYPTO_ONLY_IDENTIFIERS = ["fdv", "circulating_supply", "total_supply"];

export const DEFAULT_SCRIPT = `SCREEN = {"lookback_days": 60, "fields": ["open", "high", "low", "close", "volume"], "adjusted": True}

def screen(m):
    out = []
    for s in m.instruments:
        c = s.close
        if len(c) >= 20 and c[-1] > c[-20:].mean():
            out.append(s)
    return out
`;

export function marketKindOf(scopeKey: string, scopeObj: Record<string, unknown>): MarketKind {
  const s = scopeKey.toLowerCase();
  if (s === "cn") return "cn";
  if (s === "us") return "us";
  if (s === "hk") return "hk";
  if (s === "tw") return "tw";
  if (s.includes(":swap") || s.includes(":perp") || scopeObj.marketType === "swap" || scopeObj.marketType === "perpetual") {
    return "crypto_perp";
  }
  if (s === "crypto" || s.startsWith("crypto:") || String(scopeObj.market || "").toLowerCase() === "crypto") {
    return "crypto_spot";
  }
  return "cn";
}

export function scopeKeyOf(scope: Record<string, unknown>): string {
  const kind = String(scope.kind || "").toLowerCase();
  if (kind === "watchlist" || scope.watchlistId) {
    const wlId = String(scope.watchlistId || "").trim();
    return wlId ? `watchlist:${wlId}` : "watchlist";
  }
  if (kind === "instruments" || (Array.isArray(scope.symbols) && scope.symbols.length > 0 && !scope.market && !scope.venue)) {
    return "custom:instruments";
  }
  const mkt = String(scope.market || "CN");
  const ven = scope.venue ? String(scope.venue) : "";
  const rawMt = scope.marketType ? String(scope.marketType).toLowerCase() : "";
  const mt = rawMt === "perpetual" || rawMt === "perp" ? "swap" : rawMt;
  if (mkt.toLowerCase() === "crypto") {
    if (ven) return `crypto:${ven}:${mt || "spot"}`;
    if (mt === "swap") return "crypto:swap";
    if (mt === "spot") return "crypto:spot";
    return "crypto";
  }
  return mkt;
}

export function isFormulaCompatibleWithMarket(expr: string, kind: MarketKind): boolean {
  const hasWord = (words: string[]) => words.some(w => new RegExp(`\\b${w}\\b`).test(expr));
  if (kind !== "cn" && hasWord(CN_ONLY_IDENTIFIERS)) return false;
  if (!ALL_EQUITIES.includes(kind) && hasWord(EQUITY_ONLY_IDENTIFIERS)) return false;
  if (kind !== "crypto_perp" && hasWord(PERP_ONLY_IDENTIFIERS)) return false;
  if (!ALL_CRYPTO.includes(kind) && hasWord(CRYPTO_ONLY_IDENTIFIERS)) return false;
  return true;
}

export function isSortKeyValidForMarket(key: string, kind: MarketKind): boolean {
  if (CN_ONLY_IDENTIFIERS.includes(key)) return kind === "cn";
  if (EQUITY_ONLY_IDENTIFIERS.includes(key)) return ALL_EQUITIES.includes(kind);
  if (PERP_ONLY_IDENTIFIERS.includes(key)) return kind === "crypto_perp";
  if (CRYPTO_ONLY_IDENTIFIERS.includes(key)) return ALL_CRYPTO.includes(kind);
  return true;
}

/** Resolve the effective sort state when applying a screen or preset definition to a target market scope. */
export function resolveSortForDefinition(
  def: { scope: Record<string, unknown>; sortBy?: string | null; sortDir?: "asc" | "desc" | null },
  currentSort: Sort | null,
): Sort | null {
  if (def.sortBy) {
    return { key: def.sortBy, dir: def.sortDir === "asc" ? 1 : -1 };
  }
  const nextKind = marketKindOf(scopeKeyOf(def.scope), def.scope);
  if (currentSort?.key && !isSortKeyValidForMarket(currentSort.key, nextKind)) {
    return { key: "pct", dir: -1 };
  }
  return currentSort;
}

export function parseCondScalar(raw: unknown): unknown {
  if (typeof raw !== "string") return raw;
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (trimmed === "True" || trimmed === "true") return true;
  if (trimmed === "False" || trimmed === "false") return false;
  const n = Number(trimmed);
  if (!Number.isNaN(n) && trimmed !== "-" && trimmed !== "." && trimmed !== "-.") return n;
  return trimmed;
}

export function isIncompleteInput(val: unknown): boolean {
  if (val === undefined || val === null) return true;
  if (typeof val === "string") {
    const s = val.trim();
    return s === "" || s === "-" || s === "." || s === "-.";
  }
  return false;
}

export function serializeConditions(rows: CondRow[]): CondRow[] {
  const out: CondRow[] = [];
  for (const row of rows) {
    if (row.op === "expr") {
      if (row.field.trim()) out.push({ field: row.field.trim(), op: "expr" });
      continue;
    }
    if (row.op === "between") {
      if (isIncompleteInput(row.lo) || isIncompleteInput(row.hi)) continue;
      out.push({ field: row.field, op: "between", lo: parseCondScalar(row.lo), hi: parseCondScalar(row.hi) });
      continue;
    }
    if (isIncompleteInput(row.rhs)) continue;
    out.push({ field: row.field, op: row.op, rhs: parseCondScalar(row.rhs) });
  }
  return out;
}

export function baseScopes(): ScopeOption[] {
  return [
    { value: "CN", label: t("A-shares"), group: "equity", scope: { kind: "market", market: "CN" } },
    { value: "US", label: t("US"), group: "equity", scope: { kind: "market", market: "US" } },
    { value: "HK", label: t("HK"), group: "equity", scope: { kind: "market", market: "HK" } },
    { value: "TW", label: t("Taiwan"), group: "equity", scope: { kind: "market", market: "TW" } },
    { value: "crypto", label: t("All crypto"), group: "crypto_all", scope: { kind: "market", market: "crypto" } },
    { value: "crypto:spot", label: t("All crypto · Spot"), group: "crypto_all", scope: { kind: "market", market: "crypto", marketType: "spot" } },
    { value: "crypto:swap", label: t("All crypto · Perpetual"), group: "crypto_all", scope: { kind: "market", market: "crypto", marketType: "swap" } },
  ];
}

export function canonicalScreenSymbol(r: ScreenRowObj): string {
  const v = r.venueId || "CN";
  const sym = r.symbol || "";
  if (!sym) return "";
  if (v !== "CN" && v !== "US" && v !== "HK" && v !== "TW" && !sym.includes(":")) {
    return `${v}:${sym}`;
  }
  return sym;
}

export function toBoardInst(r: ScreenRowObj): BoardInstrument {
  const v = r.venueId || "CN";
  const market: MarketCode = v === "CN" ? "CN" : v === "HK" ? "HK" : v === "US" ? "US" : v === "TW" ? "TW" : v === "FX" ? "FX" : "CR";
  const persistedId = r.instrumentId && !r.instrumentId.startsWith("live-") ? r.instrumentId : null;
  const canonSym = canonicalScreenSymbol(r);
  const code = market === "HK"
    ? formatDisplayCode(r.symbol, "HK")
    : market === "TW"
      ? formatDisplayCode(r.symbol, "TW")
      : r.symbol;
  const fallbackCcy = market === "CN" ? "CNY" : market === "HK" ? "HKD" : market === "TW" ? "TWD" : "USD";
  const explicitCcy = (typeof r.ccy === "string" && r.ccy.trim())
    ? r.ccy.trim()
    : (typeof r.currency === "string" && r.currency.trim())
      ? r.currency.trim()
      : null;
  return {
    instrumentId: persistedId,
    symbol: canonSym,
    code,
    name: r.name || code,
    market,
    venue: v,
    ccy: explicitCcy || fallbackCcy,
    dp: priceDp(r.last, 2),
    sym: market === "US" || market === "CR",
    crypto: market === "CR",
    last: r.last,
    pct: r.pct,
    volume: r.volume,
    turnover: r.turnover,
    industry: r.industry ?? undefined,
    funding8h: r.funding_8h ?? undefined,
    oi: r.oi ?? undefined,
  };
}

/* ── User Rule 1 pure decision & payload helpers ────────────────────────────── */

export const isSavedScreenId = (id: string): boolean => id.startsWith("sc-");
export const isPresetScreenId = (id: string): boolean => id.startsWith("preset:");

/** Decide whether clicking Save updates in place (user screen) or prompts to create a new user screen (preset / custom / Save As). */
export function planScreenSaveAction(activeId: string, saveAs: boolean): "update_in_place" | "prompt_new_name" {
  if (saveAs) return "prompt_new_name";
  return isSavedScreenId(activeId) ? "update_in_place" : "prompt_new_name";
}

/** Pre-fill name when saving a read-only official preset or performing Save As. */
export function suggestCopyScreenName(currentTitle: string, isPresetOrSaveAs: boolean): string {
  const base = currentTitle.trim() || t("Untitled screen");
  if (!isPresetOrSaveAs) return base;
  return t("{name} (Copy)", { name: base });
}

type WriteScreenScope = Extract<ContractTypes["write_screen"]["input"]["operation"], { op: "save" }>["scope"];

/** Build the exact `write_screen` operation: includes screenId + revision for in-place update, omits both for new copy / Save As / Preset save. */
export function buildWriteScreenOperation(params: {
  activeId: string;
  revision: number | null;
  name: string;
  mode: ScreenMode;
  scope: Record<string, unknown>;
  conditions: CondRow[];
  formula: string;
  script: string;
  createNew: boolean;
}): ContractTypes["write_screen"]["input"]["operation"] {
  const cleanName = params.name.trim() || t("Untitled screen");
  const updateInPlace = !params.createNew && isSavedScreenId(params.activeId);
  const idFields = updateInPlace
    ? { screenId: params.activeId, ...(params.revision != null ? { revision: params.revision } : {}) }
    : {};
  const scope = params.scope as WriteScreenScope;

  if (params.mode === "script") {
    return {
      op: "save_script",
      ...idFields,
      name: cleanName,
      scope,
      timeframe: "1d",
      script: params.script,
    };
  }
  return {
    op: "save",
    ...idFields,
    name: cleanName,
    mode: params.mode,
    scope,
    timeframe: "1d",
    conditions: params.mode === "conditions" ? serializeConditions(params.conditions) : undefined,
    formula: params.mode === "formula" ? params.formula : undefined,
  };
}

/** Guard against catalog refreshes overwriting unsaved user edits in the editor. */
export function shouldApplyCatalogDefinition(params: {
  activeId: string;
  appliedId: string | null;
  dirty: boolean;
}): boolean {
  if (params.dirty) return false;
  return params.appliedId !== params.activeId;
}

/** Build the backend `screen` query payload including active header sort parameters. */
export function buildScreenRequestPayload(params: {
  mode: ScreenMode;
  scope: Record<string, unknown>;
  conditions: CondRow[];
  formula: string;
  script: string;
  groupBy: string | null;
  sort: Sort | null;
  fill: "none" | "check";
  limit?: number;
}): ContractTypes["screen"]["input"] {
  const payload: Record<string, unknown> = {
    mode: params.mode,
    scope: params.scope,
    timeframe: "1d",
    fill: params.fill,
    limit: params.limit ?? 200,
  };
  if (params.mode === "conditions") payload.conditions = serializeConditions(params.conditions);
  else if (params.mode === "formula") payload.formula = params.formula;
  else payload.script = params.script;
  if (params.groupBy) payload.groupBy = params.groupBy;
  if (params.sort?.key) {
    payload.sortBy = params.sort.key;
    payload.sortDir = params.sort.dir === 1 ? "asc" : "desc";
  }
  return payload as ContractTypes["screen"]["input"];
}

/** Determine empty-state copy without flashing "No matching instruments" during the 220ms debounce window. */
export function resolveScreenerEmptyKind(params: {
  running: boolean;
  pendingRun: boolean;
  hasRun: boolean;
  mode: ScreenMode;
  problem: string | null;
}): "scanning" | "idle_script" | "error" | "no_matches" {
  if (params.running || params.pendingRun) return "scanning";
  if (params.problem) return "error";
  if (!params.hasRun) {
    return params.mode === "script" ? "idle_script" : "scanning";
  }
  return "no_matches";
}

/** Abort-aware delay used by missing-history polling so unmount or screen switch stops immediately. */
export function abortableSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

export function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const rec = err as { name?: unknown; code?: unknown };
  return rec.name === "AbortError" || rec.code === "cancelled";
}
