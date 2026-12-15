/* Shared types and pure formatting/capability helpers for Market's Data panel tabs. */
import type { Instrument } from "@talyx/vocab";
import { t } from "../i18n";
import type { CoverageRow, FetchKind, SourceRow } from "../panel/data";

export interface Mt5TerminalInfo {
  path: string;
  folder?: string;
  label?: string;
  running?: boolean;
  server?: string | null;
  account?: string | null;
}

export interface Mt5CachedStatus {
  running?: boolean;
  path?: string | null;
  selectedPath?: string | null;
  terminals?: Mt5TerminalInfo[];
  server?: string | null;
  account?: string | null;
  maxbars?: number | null;
  earliest1mMonth?: string | null;
  timezoneRule?: string | null;
  effectiveTimezoneRule?: string | null;
  inferredTimezoneRule?: string | null;
  timezoneLabel?: string | null;
  timezoneInferred?: boolean;
  needsTimezoneSelection?: boolean;
}

export interface SourceNetworkConfig {
  mode: "global" | "direct" | "custom";
  protocol: "http" | "socks5";
  host: string;
  port: number;
  username: string;
  passwordConfigured: boolean;
}

export type LiveCoverageRow = CoverageRow & { priceBases?: string[] };

export type LiveSourceRow = SourceRow & {
  usageBilled?: boolean;
  held?: number;
  coverage: LiveCoverageRow[];
  problem: (NonNullable<SourceRow["problem"]> & {
    remedy?: { label: string; action: string; input?: Record<string, unknown> };
  }) | null;
  network?: SourceNetworkConfig | null;
  mt5?: Mt5CachedStatus;
};

export interface RecordingRow {
  id: string;
  instrumentId: string;
  symbol: string;
  venue: string;
  kind: "trades" | "order_book";
  active: boolean;
  rows: number;
  createdAt?: string;
  lastAt?: string | null;
  error?: string | null;
}

export interface DownloadCapability {
  id: string;
  fetchKind: FetchKind;
  label: string;
  sourceId: string;
  sourceName: string;
  depthLabel: string;
  maxDays?: number | null;
  paid?: boolean;
}

export interface RecordCapability {
  id: "trades" | "order_book";
  label: string;
  sourceId: string;
  sourceName: string;
  note: string;
}

export interface MarketCapabilities {
  downloadKinds: DownloadCapability[];
  recordKinds: RecordCapability[];
}

export interface MarketListEntry {
  id: string;
  name: string;
  market: string;
  count: number;
  supportsDelisted?: boolean;
  venue?: string;
  marketType?: string;
}

export interface InitialDownloadSymbol {
  instrumentId: string;
  symbol: string;
  label: string;
  market: string;
  venue?: string;
  marketType?: string;
}

export interface WatchlistMemberItem {
  instrumentId: string;
  symbol: string;
  venue: string;
  marketType?: string | null;
}

export interface GetListsPayload {
  watchlists: {
    id: string;
    name: string;
    count: number;
    market: string;
    symbols: string[];
    items?: WatchlistMemberItem[];
    venue?: string;
    marketType?: string;
  }[];
  screens: { id: string; name: string; market: string; targetMarket?: string | null; symbols?: string[] | null }[];
  indices: { id: string; name: string; symbol: string; count: number; market: string }[];
  equityMarkets?: MarketListEntry[];
  cryptoMarkets?: MarketListEntry[];
  markets: MarketListEntry[];
  capabilities?: Record<string, MarketCapabilities>;
  sourceMap?: Record<string, Record<string, string | null>>;
}

export interface PickedList {
  key: string;
  label: string;
  count: number | null;
  market: string;
  kind: "watchlist" | "screen" | "index" | "market" | "symbol";
  id: string;
  symbols?: string[];
  indexSymbol?: string;
  targetMarket?: string | null;
  supportsDelisted?: boolean;
  venue?: string;
  marketType?: string;
}

export type GetMode = "history" | "record";
export type TargetTab = "symbols" | "lists";
export type PriceBasisOption = "last" | "mark" | "index";

export const VENUE_LABELS: Record<string, string> = {
  binance: "Binance",
  bitfinex: "Bitfinex",
  bitget: "Bitget",
  bybit: "Bybit",
  coinbase: "Coinbase",
  cryptocom: "Crypto.com",
  deribit: "Deribit",
  gate: "Gate",
  htx: "HTX",
  hyperliquid: "Hyperliquid",
  kraken: "Kraken",
  kucoin: "KuCoin",
  mexc: "MEXC",
  okx: "OKX",
};

export function marketLabel(venue: string): string {
  if (!venue) return "—";
  if (venue === "CN") return t("A-shares");
  if (venue === "US") return t("US");
  if (venue === "HK") return t("HK");
  if (venue === "TW") return t("Taiwan");
  if (venue === "FX") return t("FX and metals");
  if (venue === "COIN" || venue.toLowerCase() === "coin") return t.c("market", "Crypto");
  if (venue === "global") return t("Global");
  if (venue === "asset:crypto") return t("Crypto assets");
  if (venue.startsWith("asset:")) return `${t("Assets")} · ${venue.slice(6)}`;
  const low = venue.toLowerCase();
  if (low in VENUE_LABELS) return VENUE_LABELS[low]!;
  if (low === "mt5:*") return t("MetaTrader 5");
  if (low.startsWith("mt5:")) return `MT5 · ${venue.slice(4)}`;
  return venue;
}

export function basisLabel(priceBasis?: string): string {
  if (priceBasis === "last") return t("Last");
  if (priceBasis === "mark") return t("Mark price");
  if (priceBasis === "index") return t("Index price");
  if (priceBasis === "premium") return t("Premium");
  return "";
}

export function datasetKindLabel(
  kind: string,
  timeframe: string | null = null,
  priceBasis?: string,
  derivedMeta?: { provider?: string | null; key?: string | null; metricLabel?: string | null },
): string {
  let base: string;
  if (kind.startsWith("import:")) base = t("Imported");
  else if (kind === "derived_value") {
    const label = derivedMeta?.metricLabel
      || (derivedMeta?.provider && derivedMeta?.key ? `${derivedMeta.provider}:${derivedMeta.key}` : derivedMeta?.key)
      || t("Derived series");
    base = timeframe ? `${label} · ${timeframe}` : label;
  } else if (kind === "ohlcv" || kind === "bars") {
    if (timeframe === "1d") base = t("Daily bars");
    else if (timeframe === "1m") base = t("1-minute bars");
    else if (timeframe === "5m") base = t("5-minute bars");
    else if (timeframe === "1h") base = t("1-hour bars");
    else base = timeframe ?? t("Bars");
  } else {
    switch (kind) {
      case "trades": base = t("Trades"); break;
      case "quotes": base = t("Quotes"); break;
      case "order_book": base = t("Order-book snapshots"); break;
      case "funding_rate": base = t("Funding"); break;
      case "open_interest": base = t("Open interest"); break;
      case "actions": base = t("Corporate actions"); break;
      case "factors": base = t("Adjustment factors"); break;
      case "financials": base = t("Financials"); break;
      case "dragon_tiger": base = t("Dragon-Tiger list"); break;
      case "margin": base = t("Margin trading"); break;
      case "listings": base = t("Symbol directory"); break;
      case "members": base = t("Index members"); break;
      case "classification": base = t("Industry classification"); break;
      case "shares": base = t("Share capital"); break;
      case "code_history": base = t("Ticker history"); break;
      case "st": base = t("ST status history"); break;
      case "market_cap": base = t("Market cap"); break;
      case "categories": base = t("Categories"); break;
      case "earnings_dates": base = t("Earnings dates"); break;
      case "option_chain": base = t("Option chain"); break;
      case "option_metrics": base = t("Option metrics"); break;
      case "index_weights": base = t("Index weights"); break;
      case "long_short_account_ratio": base = t("Long/short ratio"); break;
      case "top_trader_account_ratio": base = t("Top trader accounts"); break;
      case "top_trader_position_ratio": base = t("Top trader positions"); break;
      case "taker_volume": base = t("Taker volume"); break;
      default: base = kind.replaceAll("_", " "); break;
    }
  }
  const b = priceBasis && priceBasis !== "last" ? basisLabel(priceBasis) : "";
  return b ? `${base} · ${b}` : base;
}

export function liveModeLabel(live: string | undefined): string {
  if (!live || live === "none") return t("Historical only");
  if (live === "realtime") return t("Realtime");
  if (live === "delayed") return t("Delayed");
  return live;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null) return "—";
  if (seconds <= 0) return t("< 1 min");
  if (seconds < 60) return t("about {n} s", { n: Math.max(1, Math.round(seconds)) });
  const mins = Math.max(1, Math.round(seconds / 60));
  if (mins >= 120) {
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    return m > 0 ? t("about {h} h {m} min", { h, m }) : t("about {h} h", { h });
  }
  return t("about {n} min", { n: mins });
}

export function dateDaysAgo(days: number): string {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() - days);
  return d.toISOString().slice(0, 10);
}

export function dateYearsAgo(years: number): string {
  const d = new Date();
  d.setUTCFullYear(d.getUTCFullYear() - years);
  return d.toISOString().slice(0, 10);
}

export function marketOfVenue(venueId: string): string {
  if (venueId === "CN") return "cn";
  if (venueId === "US") return "us";
  if (venueId === "HK") return "hk";
  if (venueId === "TW") return "tw";
  if (venueId === "FX" || venueId.startsWith("mt5:")) return "fx";
  return "crypto";
}

export function instrumentToSymbol(inst: Instrument): InitialDownloadSymbol {
  const isCrypto = inst.identityVersion === 1;
  const mkt = marketOfVenue(inst.venueId);
  const rawMt = (inst.marketType || "").toLowerCase();
  const mt = rawMt === "swap" || rawMt === "perpetual"
    ? "swap"
    : rawMt === "future" || rawMt === "futures"
      ? "futures"
      : rawMt === "spot"
        ? "spot"
        : undefined;
  const sym = inst.displaySymbol || inst.symbol;
  const label = inst.identityVersion === 2
    ? `${inst.symbol}${inst.name ? ` · ${inst.name}` : ""}`
    : sym;
  return {
    instrumentId: inst.instrumentId,
    symbol: sym,
    label,
    market: mkt,
    venue: inst.venueId,
    marketType: isCrypto ? mt : (mt === "futures" ? mt : undefined),
  };
}

export function symbolVenueBadge(sym: InitialDownloadSymbol): string {
  if (sym.market === "crypto") {
    const base = marketLabel(sym.venue || "COIN");
    if (sym.marketType === "swap") return `${base} · ${t("Perpetual")}`;
    if (sym.marketType === "futures") return `${base} · ${t("Futures")}`;
    if (sym.marketType === "spot") return `${base} · ${t("Spot")}`;
    return base;
  }
  return marketLabel(sym.venue || sym.market.toUpperCase());
}

export function capabilitiesFor(lists: GetListsPayload | null, picked: PickedList | null): MarketCapabilities {
  const map = lists?.capabilities;
  if (!map || !picked) return { downloadKinds: [], recordKinds: [] };
  if (picked.venue) {
    const venueKey = picked.venue.toLowerCase();
    if (picked.marketType) {
      const exact = map[`crypto:${venueKey}:${picked.marketType.toLowerCase()}`];
      if (exact) return exact;
    }
    const byVenue = map[`crypto:${venueKey}`];
    if (byVenue) return byVenue;
  }
  return map[picked.market] ?? map.mixed ?? { downloadKinds: [], recordKinds: [] };
}

export function capabilitiesForSymbol(lists: GetListsPayload | null, sym: InitialDownloadSymbol): MarketCapabilities {
  const map = lists?.capabilities;
  if (!map) return { downloadKinds: [], recordKinds: [] };
  if (sym.market === "crypto" && sym.venue) {
    const venueKey = sym.venue.toLowerCase();
    if (sym.marketType) {
      const exact = map[`crypto:${venueKey}:${sym.marketType.toLowerCase()}`];
      if (exact) return exact;
    }
    const byVenue = map[`crypto:${venueKey}`];
    if (byVenue) return byVenue;
  }
  return map[sym.market] ?? map.mixed ?? { downloadKinds: [], recordKinds: [] };
}

export function mergeCapabilities(capsList: MarketCapabilities[]): MarketCapabilities {
  const dl = new Map<string, DownloadCapability>();
  const rec = new Map<string, RecordCapability>();
  for (const caps of capsList) {
    for (const item of caps.downloadKinds) {
      if (!dl.has(item.id)) dl.set(item.id, item);
    }
    for (const item of caps.recordKinds) {
      if (!rec.has(item.id)) rec.set(item.id, item);
    }
  }
  return { downloadKinds: [...dl.values()], recordKinds: [...rec.values()] };
}

/** Build ordered search query candidates so slash/hyphen pairs like "BTC/USDT" or "BTC / USDT" always match. */
export function buildRecordingSearchQueries(raw: string): string[] {
  const trimmed = raw.trim();
  if (!trimmed) return [];
  const compactSlash = trimmed.replace(/\s*([/-])\s*/g, "$1");
  const stripped = trimmed.replace(/[\s/_-]+/g, "");
  const out: string[] = [compactSlash];
  if (stripped && stripped.toLowerCase() !== compactSlash.toLowerCase()) {
    out.push(stripped);
  }
  // If user typed "BTC/USDT:USDT", also try base/quote before colon.
  if (compactSlash.includes(":")) {
    const beforeColon = compactSlash.split(":")[0]!.trim();
    if (beforeColon && !out.includes(beforeColon)) out.push(beforeColon);
  }
  return out;
}

/** True when a history download target includes perpetual/swap or futures contracts supporting mark/index price basis. */
export function supportsPriceBasis(
  targetTab: TargetTab,
  pickedSymbols: ReadonlyArray<InitialDownloadSymbol>,
  pickedList: PickedList | null,
): boolean {
  const isDerivType = (mt?: string | null) => {
    const low = (mt ?? "").toLowerCase();
    return low === "swap" || low === "perpetual" || low === "future" || low === "futures";
  };
  if (targetTab === "symbols") {
    return pickedSymbols.some(s => isDerivType(s.marketType) || /:usdt|:usd|-perp|perp$/i.test(s.symbol));
  }
  if (!pickedList) return false;
  return isDerivType(pickedList.marketType) || /perp|swap|futures/i.test(pickedList.label);
}

/** Attach selected priceBasis onto bar/OHLCV FetchKind entries when downloading derivatives history. */
export function applyPriceBasisToKinds(kinds: ReadonlyArray<FetchKind>, basis: PriceBasisOption, enabled: boolean): FetchKind[] {
  if (!enabled || basis === "last") return [...kinds];
  return kinds.map(k => {
    if (typeof k === "string") {
      return k === "bars" || k === "ohlcv" ? { kind: k, priceBasis: basis } : k;
    }
    if (k.kind === "bars" || k.kind === "ohlcv") {
      return { ...k, priceBasis: basis };
    }
    return k;
  });
}

/** Build Chart open-target objectId including explicit `;basis=last|mark|index` suffix when provided. */
export function buildChartObjectId(instrumentId: string, priceBasis?: string | null): string {
  const basis = priceBasis?.trim();
  const suffix = basis ? `;basis=${basis}` : "";
  return `instrument:${instrumentId}${suffix}`;
}
