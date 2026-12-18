/* Shared types and pure formatting/capability helpers for Market's Data panel tabs. */
import type { Instrument } from "@talyx/vocab";
import { t } from "../i18n";
import { listOf, type CoverageRow, type FetchInput, type FetchKind, type SourceRow } from "../panel/data";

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
  bytes?: number;
  gaps?: number;
  calendarId?: string;
  marketOpen?: boolean;
  stalled?: boolean;
  createdAt?: string;
  lastAt?: string | null;
  error?: string | null;
}

export type CapabilityGroupId = "bars" | "orderflow" | "derivatives" | "fundamentals";

export interface DownloadCapability {
  id: string;
  group?: CapabilityGroupId;
  fetchKind: FetchKind;
  label: string;
  sourceId: string;
  sourceName: string;
  depthLabel: string;
  maxDays?: number | null;
  earliestNs?: number | null;
  coveredBy?: string | null;
  paid?: boolean;
  usageBilled?: boolean;
  paidSources?: string[];
  priceBases?: string[];
  applicableCount?: number;
  totalCount?: number;
  scopeLabel?: string | null;
}

export interface RecordCapability {
  id: "trades" | "order_book";
  label: string;
  sourceId: string;
  sourceName: string;
  note: string;
  applicableCount?: number;
  totalCount?: number;
  scopeLabel?: string | null;
}

export interface CapabilityGroup {
  id: CapabilityGroupId;
  label: string;
  items: DownloadCapability[];
  priceBases?: string[];
  priceBasisCounts?: Record<string, number>;
  priceBasisLabels?: Record<string, string | null>;
}

export interface MarketCapabilities {
  downloadKinds: DownloadCapability[];
  groups?: CapabilityGroup[];
  recordKinds: RecordCapability[];
  priceBases?: string[];
  priceBasisCounts?: Record<string, number>;
  priceBasisLabels?: Record<string, string | null>;
  supportsDelisted?: boolean;
  totalCount?: number;
  mixed?: boolean;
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
    supportsDelisted?: boolean;
    capabilities?: MarketCapabilities;
  }[];
  screens: {
    id: string;
    name: string;
    market: string;
    targetMarket?: string | null;
    symbols?: string[] | null;
    venue?: string;
    marketType?: string;
    capabilities?: MarketCapabilities;
  }[];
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
  capabilities?: MarketCapabilities;
}

export type GetMode = "history" | "record";
export type TargetTab = "symbols" | "lists";
export type PriceBasisOption = "last" | "mark" | "index" | "premium";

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

const EMPTY_CAPS: MarketCapabilities = {
  downloadKinds: [],
  groups: [],
  recordKinds: [],
  priceBases: ["last"],
  supportsDelisted: false,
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
  if (low === "mt5" || low === "mt5:*") return t("MetaTrader 5");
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
    else if (timeframe === "4h") base = t("4-hour bars");
    else if (timeframe === "1h") base = t("1-hour bars");
    else if (timeframe === "30m") base = t("30-minute bars");
    else if (timeframe === "15m") base = t("15-minute bars");
    else if (timeframe === "5m") base = t("5-minute bars");
    else if (timeframe === "1m") base = t("1-minute bars");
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
      case "long_short_account_ratio": base = t("Long/short account ratio"); break;
      case "top_trader_account_ratio": base = t("Top trader account ratio"); break;
      case "top_trader_position_ratio": base = t("Top trader position ratio"); break;
      case "taker_volume": base = t("Taker buy/sell volume"); break;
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

/** True when both dates are empty or startDate <= endDate (ISO YYYY-MM-DD comparison). */
export function isValidDateRange(startDate: string, endDate: string): boolean {
  const lo = startDate.trim();
  const hi = endDate.trim();
  if (!lo || !hi) return true;
  return lo <= hi;
}

export function marketOfVenue(venueId: string): string {
  if (venueId === "CN") return "cn";
  if (venueId === "US") return "us";
  if (venueId === "HK") return "hk";
  if (venueId === "TW") return "tw";
  if (venueId === "FX") return "fx";
  if (venueId.toLowerCase().startsWith("mt5:")) return "mt5";
  return "crypto";
}

export function normalizeMarketType(rawMarketType: string | null | undefined): string | undefined {
  const rawMt = (rawMarketType || "").toLowerCase();
  if (rawMt === "swap" || rawMt === "perpetual" || rawMt === "perp") return "swap";
  if (rawMt === "future" || rawMt === "futures") return "future";
  if (rawMt === "option") return "option";
  if (rawMt === "spot") return "spot";
  return undefined;
}

export function instrumentToSymbol(inst: Instrument): InitialDownloadSymbol {
  const isCrypto = inst.identityVersion === 1;
  const mkt = marketOfVenue(inst.venueId);
  const mt = normalizeMarketType(inst.marketType);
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
    marketType: isCrypto ? mt : (mt === "future" ? mt : undefined),
  };
}

export function symbolVenueBadge(sym: InitialDownloadSymbol): string {
  if (sym.market === "crypto") {
    const base = marketLabel(sym.venue || "COIN");
    if (sym.marketType === "swap") return `${base} · ${t("Perpetual")}`;
    if (sym.marketType === "future" || sym.marketType === "futures") return `${base} · ${t("Futures")}`;
    if (sym.marketType === "option") return `${base} · ${t("Options")}`;
    if (sym.marketType === "spot") return `${base} · ${t("Spot")}`;
    return base;
  }
  return marketLabel(sym.venue || sym.market.toUpperCase());
}

/** Synthesize the 4 canonical UI groups from a MarketCapabilities object when backend ``groups`` is absent. */
export function groupsOfCapabilities(caps: MarketCapabilities): CapabilityGroup[] {
  if (caps.groups && caps.groups.length > 0) return caps.groups;
  const order: [CapabilityGroupId, string][] = [
    ["bars", t("Market bars")],
    ["orderflow", t("Order flow & high-frequency")],
    ["derivatives", t("Derivatives")],
    ["fundamentals", t("Fundamentals & research")],
  ];
  const inferGroup = (item: DownloadCapability): CapabilityGroupId => {
    if (item.group) return item.group;
    if (item.id.startsWith("bars:")) return "bars";
    if (item.id === "trades" || item.id === "quotes" || item.id === "order_book") return "orderflow";
    if (
      item.id === "funding_rate"
      || item.id === "open_interest"
      || item.id.includes("ratio")
      || item.id === "taker_volume"
      || item.id === "option_metrics"
    ) return "derivatives";
    return "fundamentals";
  };
  const out: CapabilityGroup[] = [];
  for (const [gid, label] of order) {
    const items = caps.downloadKinds.filter(item => inferGroup(item) === gid);
    if (items.length > 0) {
      out.push({
        id: gid,
        label,
        items,
        ...(gid === "bars" ? {
          priceBases: caps.priceBases ?? ["last"],
          priceBasisCounts: caps.priceBasisCounts,
          priceBasisLabels: caps.priceBasisLabels,
        } : {}),
      });
    }
  }
  return out;
}

export function capabilitiesFor(lists: GetListsPayload | null, picked: PickedList | null): MarketCapabilities {
  if (!picked) return EMPTY_CAPS;
  if (picked.capabilities) return picked.capabilities;
  const map = lists?.capabilities;
  if (!map) return EMPTY_CAPS;
  if (picked.venue) {
    if (picked.venue.toLowerCase().startsWith("mt5:")) {
      return map[picked.venue] ?? map.mt5 ?? EMPTY_CAPS;
    }
    const venueKey = picked.venue.toLowerCase();
    if (picked.marketType) {
      const mtNorm = picked.marketType.toLowerCase() === "futures" ? "future" : picked.marketType.toLowerCase();
      const exact = map[`crypto:${venueKey}:${mtNorm}`];
      if (exact) return exact;
    }
    const byVenue = map[`crypto:${venueKey}`];
    if (byVenue) return byVenue;
  }
  if (picked.id && map[picked.id]) return map[picked.id]!;
  return map[picked.market] ?? EMPTY_CAPS;
}

export function capabilitiesForSymbol(lists: GetListsPayload | null, sym: InitialDownloadSymbol): MarketCapabilities {
  const map = lists?.capabilities;
  if (!map) return EMPTY_CAPS;
  if (sym.venue && sym.venue.toLowerCase().startsWith("mt5:")) {
    return map[sym.venue] ?? map.mt5 ?? EMPTY_CAPS;
  }
  if (sym.market === "crypto" && sym.venue) {
    const venueKey = sym.venue.toLowerCase();
    if (sym.marketType) {
      const mtNorm = sym.marketType.toLowerCase() === "futures" ? "future" : sym.marketType.toLowerCase();
      const exact = map[`crypto:${venueKey}:${mtNorm}`];
      if (exact) return exact;
    }
    const byVenue = map[`crypto:${venueKey}`];
    if (byVenue) return byVenue;
  }
  return map[sym.market] ?? EMPTY_CAPS;
}

export function mergeCapabilities(capsList: MarketCapabilities[]): MarketCapabilities {
  const dl = new Map<string, DownloadCapability>();
  const rec = new Map<string, RecordCapability>();
  const bases = new Set<string>(["last"]);
  let anyDelisted = false;
  for (const caps of capsList) {
    if (caps.supportsDelisted) anyDelisted = true;
    for (const b of caps.priceBases ?? []) bases.add(b);
    for (const item of caps.downloadKinds) {
      const existing = dl.get(item.id);
      if (!existing) {
        dl.set(item.id, item);
      } else {
        const mergedPaidSources = [
          ...(existing.paidSources ?? ((existing.usageBilled || existing.paid) && existing.sourceName ? [existing.sourceName] : [])),
          ...(item.paidSources ?? ((item.usageBilled || item.paid) && item.sourceName ? [item.sourceName] : [])),
        ];
        dl.set(item.id, {
          ...existing,
          paid: Boolean(existing.paid || item.paid),
          usageBilled: Boolean(existing.usageBilled || item.usageBilled),
          ...(mergedPaidSources.length > 0 ? { paidSources: [...new Set(mergedPaidSources)] } : {}),
        });
      }
    }
    for (const item of caps.recordKinds) {
      if (!rec.has(item.id)) rec.set(item.id, item);
    }
  }
  const downloadKinds = [...dl.values()];
  const priceBases = [...bases];
  const baseCaps: MarketCapabilities = {
    downloadKinds,
    recordKinds: [...rec.values()],
    priceBases,
    supportsDelisted: anyDelisted,
  };
  return { ...baseCaps, groups: groupsOfCapabilities(baseCaps) };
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
  if (compactSlash.includes(":")) {
    const beforeColon = compactSlash.split(":")[0]!.trim();
    if (beforeColon && !out.includes(beforeColon)) out.push(beforeColon);
  }
  return out;
}

/** Return the price bases supported by the active capabilities (driven strictly by backend capabilities, never list-name regex). */
export function availablePriceBases(caps: MarketCapabilities | null | undefined): PriceBasisOption[] {
  const raw = caps?.priceBases ?? ["last"];
  const allowed: PriceBasisOption[] = [];
  for (const b of raw) {
    if (b === "last" || b === "mark" || b === "index" || b === "premium") {
      if (!allowed.includes(b)) allowed.push(b);
    }
  }
  return allowed.length > 0 ? allowed : ["last"];
}

/** True when active capabilities declare multiple price bases (e.g. perpetual/swap mark/index/premium). */
export function supportsPriceBasisFromCaps(caps: MarketCapabilities | null | undefined): boolean {
  return availablePriceBases(caps).length > 1;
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

/** Compute dynamic year axis [startYear, endYear] and tick marks from local library entries (no hardcoded 1990..2027). */
export function computeLibraryYearAxis(
  entries: ReadonlyArray<{ first?: string | null; last?: string | null; recording?: unknown }>,
  currentYear: number = new Date().getUTCFullYear(),
): { startYear: number; endYear: number; ticks: number[]; pctOf: (iso: string) => number } {
  let minY = currentYear;
  let maxY = currentYear;
  for (const e of entries) {
    if (e.recording) continue;
    const fY = e.first ? Number(e.first.slice(0, 4)) : NaN;
    const lY = e.last ? Number(e.last.slice(0, 4)) : NaN;
    if (Number.isFinite(fY) && fY >= 1900 && fY <= currentYear + 1) minY = Math.min(minY, fY);
    if (Number.isFinite(lY) && lY >= 1900 && lY <= currentYear + 1) maxY = Math.max(maxY, lY);
  }
  const endYear = Math.max(maxY + 1, currentYear + 1);
  const startYear = Math.min(minY, endYear - 2);
  const span = Math.max(1, endYear - startYear);
  const step = span > 25 ? 10 : span > 10 ? 5 : span > 5 ? 2 : 1;
  const firstTick = Math.ceil(startYear / step) * step;
  const ticks: number[] = [];
  for (let y = firstTick; y < endYear; y += step) {
    ticks.push(y);
  }
  if (ticks.length === 0) ticks.push(startYear);
  const pctOf = (iso: string) => {
    const y = Number(iso.slice(0, 4)) + (Number(iso.slice(5, 7) || 1) - 1) / 12;
    if (!Number.isFinite(y)) return 0;
    return Math.max(0, Math.min(100, ((y - startYear) / span) * 100));
  };
  return { startYear, endYear, ticks, pctOf };
}

/** Extract canonical capability ID matching backend ``DownloadCapability.id`` from a ``FetchKind``. */
export function fetchKindId(kind: FetchKind): string {
  if (typeof kind === "string") return kind;
  return kind.kind === "bars" ? `bars:${kind.timeframe || "1d"}` : kind.kind;
}

/** Partition each fetch batch into separate free vs usage-billed sub-batches so free kinds never run under billing="paid". */
export function splitBatchKindsByBilling(
  batches: ReadonlyArray<FetchInput>,
  downloadKinds: ReadonlyArray<DownloadCapability>,
): FetchInput[] {
  const usageById = new Map(downloadKinds.map(k => [k.id, Boolean(k.usageBilled)]));
  const out: FetchInput[] = [];
  for (const batch of batches) {
    const rawData = Array.isArray(batch.data) ? batch.data : [];
    const freeKinds = rawData.filter(k => !usageById.get(fetchKindId(k)));
    const paidKinds = rawData.filter(k => usageById.get(fetchKindId(k)));
    if (freeKinds.length > 0 && paidKinds.length > 0) {
      out.push({ ...batch, data: listOf<NonNullable<FetchInput["data"]>>(freeKinds, 1, 20) });
      out.push({ ...batch, data: listOf<NonNullable<FetchInput["data"]>>(paidKinds, 1, 20) });
    } else {
      out.push(batch);
    }
  }
  return out;
}

/** Collect deduplicated metered/paid source display names across selected download capabilities. */
export function collectPaidSources(downloadKinds: ReadonlyArray<DownloadCapability>): string[] {
  const names: string[] = [];
  for (const k of downloadKinds) {
    if (!k.usageBilled && !k.paid) continue;
    const list = k.paidSources && k.paidSources.length > 0 ? k.paidSources : [k.sourceName];
    for (const s of list) {
      if (s && !names.includes(s)) names.push(s);
    }
  }
  return names;
}

/** Build Chart open-target objectId including explicit `;basis=last|mark|index` suffix when provided. */
export function buildChartObjectId(instrumentId: string, priceBasis?: string | null): string {
  const basis = priceBasis?.trim();
  const suffix = basis ? `;basis=${basis}` : "";
  return `instrument:${instrumentId}${suffix}`;
}
