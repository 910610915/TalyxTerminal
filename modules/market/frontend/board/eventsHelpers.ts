/* Pure formatting, filtering, provider labeling (via i18n t()), and HTML-safe sanitization helpers for Market Events. */
import { intlLocale } from "@talyx/sdk";
import { t } from "../i18n";
import type { EventsMarketFilter } from "./nav";
import { sanitizePlainText } from "./textSanitize";
import type { BoardEventRow } from "./types";

export type EventKind = "D" | "C" | "E";
export type RangeMode = "7d" | "yesterday" | "today" | "tomorrow";
export type RegionFilter = "all" | "CN" | "US" | "EU" | "JP" | "OTHER";
export type ImportanceMode = "important" | "all";

export interface ProviderSwitch {
  id: string;
  name: string;
  lang: string;
  category: string;
  enabled: boolean;
}

export interface EventsWatchlistOption {
  id: string;
  name: string;
  count: number;
}

export interface EventsPayload {
  now: string;
  syncingCalendar?: boolean;
  syncingStream?: boolean;
  calendar: BoardEventRow[];
  stream: BoardEventRow[];
  providers: ProviderSwitch[];
  watchlists?: EventsWatchlistOption[];
  errors?: Record<string, string>;
}

export interface ReaderState {
  event: BoardEventRow;
  title: string;
  body: string;
  contentType: string;
  url: string | null;
  loading: boolean;
}

export interface DayGroup {
  key: string;
  label: string;
  isToday: boolean;
  rows: BoardEventRow[];
}

const CRYPTO_STREAM_PROVIDERS = new Set([
  "chaincatcher",
  "foresight",
  "coindesk",
  "cointelegraph",
  "theblock",
  "decrypt",
  "binance_announcements",
  "okx_announcements",
  "bybit_announcements",
]);

const GENERAL_FLASH_PROVIDERS = new Set(["wscn", "eastmoney_live", "sina_live"]);
const CN_FLASH_RE = /A\s*股|沪指|上证|深证|深成指|创业板|科创板|北交所|沪深|央行|证监会|发改委|统计局|财政部|人民币|北向资金|融资余额|涨停|跌停|\b\d{6}\.(?:SH|SZ|BJ)\b/i;
const HK_FLASH_RE = /港股|恒指|恒生|港交所|港元|南向资金|\b\d{4,5}\.HK\b/i;
const US_FLASH_RE = /美股|纳指|纳斯达克|标普|道指|道琼斯|美联储|美债|华尔街|非农|\bFOMC\b|\bFed\b|\bSEC\b|\bNasdaq\b|\bS&P\s*500\b|\bDow\b/i;
const CR_FLASH_RE = /比特币|以太坊|加密|稳定币|区块链|\bBTC\b|\bETH\b|\bSOL\b|\bSolana\b|\bBitcoin\b|\bEthereum\b|\bCrypto\b/i;

export function formatFilingType(raw: string | undefined | null): string {
  const s = sanitizePlainText(raw);
  if (!s) return t("Filing");
  const low = s.toLowerCase();
  const slugMap: Record<string, string> = {
    "announcements-trading-updates": t("Trading updates"),
    "announcements-new-listings": t("New listings"),
    "announcements-delistings": t("Delistings"),
    "announcements-latest-announcements": t("Latest announcements"),
    "announcements-product-updates": t("Product updates"),
    "announcements-maintenance": t("Maintenance"),
    "announcements-api": t("API updates"),
    "announcements-jumpstart": t("Jumpstart"),
    "announcements-earn": t("Earn"),
    "announcements-wallet": t("Wallet"),
    "announcements-web3": t("Web3"),
    "announcements-others": t("Others"),
    "announcements-deposit-withdrawal-suspension-resumption": t("Deposit & withdrawal"),
    "announcement": t("Announcement"),
    "filing": t("Filing"),
  };
  if (slugMap[low]) return slugMap[low];
  if (low.startsWith("announcements-")) {
    const cleaned = s.slice("announcements-".length).replace(/[-_]+/g, " ").trim();
    return cleaned ? cleaned[0].toUpperCase() + cleaned.slice(1) : t("Announcement");
  }
  return s;
}

/** Provider labels localized solely via t(...) — no hardcoded bilingual/Chinese tuples in source. */
export function formatProviderName(provider: string, providerName?: string | null): string {
  const pid = (provider || "").trim();
  switch (pid) {
    case "wscn":
    case "wscn_calendar":
      return t("WallstreetCN");
    case "eastmoney_live":
      return t("Eastmoney Flash");
    case "eastmoney_filings":
      return t("Eastmoney Filings");
    case "eastmoney":
      return t("Eastmoney");
    case "sina_live":
      return t("Sina Finance");
    case "chaincatcher":
      return t("ChainCatcher");
    case "foresight":
      return t("Foresight News");
    case "cnbc":
      return t("CNBC");
    case "fed":
      return t("Federal Reserve");
    case "coindesk":
      return t("CoinDesk");
    case "cointelegraph":
      return t("Cointelegraph");
    case "theblock":
      return t("The Block");
    case "decrypt":
      return t("Decrypt");
    case "sec_edgar":
      return t("SEC");
    case "hkexnews":
      return t("HKEXnews");
    case "forexfactory":
      return t("ForexFactory");
    case "nasdaq_earnings":
      return t("Nasdaq Earnings");
    case "binance_announcements":
      return t("Binance Announcements");
    case "okx_announcements":
      return t("OKX Announcements");
    case "bybit_announcements":
      return t("Bybit Announcements");
    case "yahoo_news":
      return t("Yahoo Finance");
    default:
      if (providerName && providerName.trim()) return sanitizePlainText(providerName);
      return pid;
  }
}

const REGION_NORMALIZE: Record<string, string> = {
  TE: "EU",
  JN: "JP",
  GE: "DE",
  GB: "UK",
  SZ: "CH",
  SK: "KR",
  NE: "NL",
  SP: "ES",
  USD: "US",
  EUR: "EU",
  GBP: "UK",
  JPY: "JP",
  AUD: "AU",
  CAD: "CA",
  CHF: "CH",
  NZD: "NZ",
  CNY: "CN",
  CNH: "CN",
  HKD: "HK",
  TWD: "TW",
};

const COUNTRY_NAME_TO_REGION: Record<string, string> = {
  "china": "CN",
  "中国": "CN",
  "eurozone": "EU",
  "euro area": "EU",
  "欧元区": "EU",
  "japan": "JP",
  "日本": "JP",
  "united states": "US",
  "usa": "US",
  "美国": "US",
  "switzerland": "CH",
  "瑞士": "CH",
  "taiwan": "TW",
  "台湾": "TW",
  "中国台湾": "TW",
};

/** Normalize event region code cleanly. Note: CH is Switzerland and is never remapped to CN. */
export function formatRegion(ev: Pick<BoardEventRow, "country" | "currency" | "provider" | "kind" | "meta">): string {
  const cname = String((ev.meta as { countryName?: string } | undefined)?.countryName || "").trim();
  if (cname) {
    const mappedName = COUNTRY_NAME_TO_REGION[cname] ?? COUNTRY_NAME_TO_REGION[cname.toLowerCase()];
    if (mappedName) return mappedName;
  }
  const raw = (ev.country || ev.currency || "").trim().toUpperCase();
  if (!raw) {
    if (ev.provider === "nasdaq_earnings" || ev.kind === "earnings") return "US";
    return "";
  }
  return REGION_NORMALIZE[raw] ?? raw;
}

export function matchesRegionFilter(ev: BoardEventRow, filter: RegionFilter): boolean {
  if (filter === "all") return true;
  const reg = formatRegion(ev);
  if (filter === "OTHER") {
    return reg !== "CN" && reg !== "US" && reg !== "EU" && reg !== "JP";
  }
  return reg === filter;
}

export function matchesStreamMarket(ev: BoardEventRow, filter: EventsMarketFilter): boolean {
  if (filter === "all") return true;
  const prov = (ev.provider || "").trim().toLowerCase();
  const sym = (ev.symbol || "").trim().toUpperCase();
  const country = (ev.country || "").trim().toUpperCase();
  const meta = (ev.meta ?? {}) as { stockList?: unknown[] };
  const text = `${sanitizePlainText(ev.title)} ${sanitizePlainText(ev.summary)}`;

  const isCrypto = Boolean(ev.coin) || country === "CRYPTO" || CRYPTO_STREAM_PROVIDERS.has(prov);
  if (filter === "CR") {
    if (isCrypto) return true;
    if (GENERAL_FLASH_PROVIDERS.has(prov)) return CR_FLASH_RE.test(text);
    return false;
  }
  if (filter === "HK") {
    if (prov === "hkexnews" || country === "HK" || sym.endsWith(".HK")) return true;
    if (GENERAL_FLASH_PROVIDERS.has(prov)) return HK_FLASH_RE.test(text);
    return false;
  }
  if (filter === "CN") {
    if (
      prov === "eastmoney_filings"
      || country === "CN"
      || sym.endsWith(".SH")
      || sym.endsWith(".SZ")
      || sym.endsWith(".BJ")
    ) {
      return true;
    }
    if (prov === "eastmoney_live" && Array.isArray(meta.stockList) && meta.stockList.length > 0) {
      return true;
    }
    if (GENERAL_FLASH_PROVIDERS.has(prov)) return CN_FLASH_RE.test(text);
    return false;
  }
  if (filter === "US") {
    if (prov === "sec_edgar" || prov === "cnbc" || prov === "fed" || prov === "yahoo_news" || country === "US") {
      return true;
    }
    if (
      sym
      && !isCrypto
      && !sym.endsWith(".SH")
      && !sym.endsWith(".SZ")
      && !sym.endsWith(".BJ")
      && !sym.endsWith(".HK")
      && !sym.endsWith(".TW")
      && !sym.endsWith(".TWO")
    ) {
      return true;
    }
    if (GENERAL_FLASH_PROVIDERS.has(prov)) return US_FLASH_RE.test(text);
    return false;
  }
  return true;
}

export function eventCodeKind(ev: BoardEventRow): EventKind {
  if (ev.kind === "central_bank") return "C";
  if (ev.kind === "earnings") return "E";
  return "D";
}

export function eventMs(ev: BoardEventRow): number {
  const parsed = Date.parse(ev.time);
  if (Number.isFinite(parsed)) return parsed;
  if (typeof ev.timeNs === "number" && Number.isFinite(ev.timeNs)) {
    return Math.floor(ev.timeNs / 1_000_000);
  }
  return 0;
}

export function localDayKey(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

export function localDayKeyFromDate(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

export function formatDayLabel(dk: string, yesterdayKey: string, todayKey: string, tomorrowKey: string): string {
  const mmdd = dk.slice(5);
  if (dk === todayKey) return `${t("Today")} · ${mmdd}`;
  if (dk === yesterdayKey) return `${t("Yesterday")} · ${mmdd}`;
  if (dk === tomorrowKey) return `${t("Tomorrow")} · ${mmdd}`;
  const parts = dk.split("-").map(Number);
  if (parts.length === 3 && parts[0] && parts[1] && parts[2]) {
    const dt = new Date(parts[0], parts[1] - 1, parts[2]);
    if (!Number.isNaN(dt.getTime())) {
      const wk = dt.toLocaleDateString(intlLocale(), { weekday: "short" });
      return `${wk} · ${mmdd}`;
    }
  }
  return mmdd;
}

export function localHHMM(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(11, 16);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export function localFullTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16).replace("T", " ");
  return `${localDayKey(iso)} ${localHHMM(iso)}`;
}

export function cleanFigure(val: string | null | undefined): string {
  if (val == null) return "";
  const s = sanitizePlainText(val);
  const low = s.toLowerCase();
  if (!s || low === "null" || low === "none" || low === "n/a" || s === "--" || s === "-" || s === "—") return "";
  return s;
}

/** Render a non-empty placeholder "—" for missing Actual/Forecast/Previous calendar cells so columns never visually shift. */
export function formatCalendarFigure(val: string | null | undefined): { text: string; empty: boolean } {
  const cleaned = cleanFigure(val);
  return cleaned ? { text: cleaned, empty: false } : { text: "—", empty: true };
}

/** Format US earnings EPS summary cleanly distinguishing reported actuals from consensus estimates. */
export function formatEarningsEps(actual: string | null | undefined, forecast: string | null | undefined): {
  text: string;
  isEstimate: boolean;
} {
  const act = cleanFigure(actual);
  if (act) return { text: act, isEstimate: false };
  const est = cleanFigure(forecast);
  if (est) return { text: t("Est. {v}", { v: est }), isEstimate: true };
  return { text: "—", isEstimate: false };
}

export function parseMarketCapUsd(raw: unknown): number | null {
  if (typeof raw === "number" && Number.isFinite(raw)) return raw;
  if (typeof raw !== "string") return null;
  const cleaned = raw.replace(/[$,\s]/g, "").toUpperCase();
  const m = /^(\d+(?:\.\d+)?)([KMBT])?$/.exec(cleaned);
  if (!m) return null;
  const base = Number(m[1]);
  if (!Number.isFinite(base)) return null;
  const mult = m[2] === "T" ? 1e12 : m[2] === "B" ? 1e9 : m[2] === "M" ? 1e6 : m[2] === "K" ? 1e3 : 1;
  return base * mult;
}

export function isMajorCalendarRow(ev: BoardEventRow, onlyWatchlists: boolean): boolean {
  const meta = (ev.meta ?? {}) as { nonMacro?: boolean; marketCap?: unknown };
  if (ev.kind === "earnings") {
    if (onlyWatchlists) return true;
    if (ev.importance >= 3) return true;
    const cap = parseMarketCapUsd(meta.marketCap);
    if (cap !== null) return cap >= 10_000_000_000;
    return false;
  }
  if (meta.nonMacro) return false;
  return (ev.importance || 1) >= 2;
}

/** Pure immutable provider enabled-state patch used for optimistic toggle and rollback on failure. */
export function patchProviderEnabled(
  providers: ReadonlyArray<ProviderSwitch>,
  providerId: string,
  enabled: boolean,
): ProviderSwitch[] {
  return providers.map(p => (p.id === providerId ? { ...p, enabled } : p));
}
