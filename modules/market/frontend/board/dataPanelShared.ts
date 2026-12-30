/* Shared types and pure formatting/capability helpers for Market's Data panel tabs. */
import { type ModuleContext } from "@talyx/sdk";
import { timeframeDivides, type Instrument } from "@talyx/vocab";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import {
  listOf, panelCall,
  type CoverageRow, type DatasetRow, type EligibleSourceRow, type FetchInput, type FetchKind, type JobRow,
  type SourceCategoryId, type SourceRole, type SourceRow, type StartupLaunchFailure,
} from "../panel/data";

export type { SourceCategoryId, StartupLaunchFailure };

export interface Mt5TerminalInfo {
  path: string;
  folder?: string;
  label?: string;
  running?: boolean;
  server?: string | null;
  account?: string | null;
}

export interface Mt5BridgeStatus {
  mode: "native" | "service";
  installed: boolean;
  running: boolean;
  protocolVersion?: number | null;
  expectedProtocolVersion: number;
  needsUpdate: boolean;
  servicePath?: string | null;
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
  bridge?: Mt5BridgeStatus;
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
  hasCompetingOverlap?: boolean;
  category?: SourceCategoryId | null;
  held?: number;
  plan?: string | null;
  note?: string | null;
  coverage: LiveCoverageRow[];
  problem: (NonNullable<SourceRow["problem"]> & {
    remedy?: { label: string; action: string; input?: Record<string, unknown> };
  }) | null;
  network?: SourceNetworkConfig | null;
  mt5?: Mt5CachedStatus;
};

export interface RecordingRow {
  id: string;
  scope?: "exchange" | "instrument";
  instrumentId?: string | null;
  symbol: string;
  venue: string;
  venueId?: string;
  marketType?: string | null;
  orientation?: "linear" | "inverse" | null;
  kind: "trades" | "order_book" | "liquidations";
  active: boolean;
  connected?: boolean;
  symbolsCount?: number;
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
  synthesizedFrom?: string | null;
  downloadBytesPerDay?: number | null;
  diskBytesPerDay?: number | null;
}

export interface DepthConflictOption {
  id: "keep_preferred_trim_start" | "use_deeper_free" | string;
  sourceId: string;
  start: string;
  label: string;
}

export interface DepthConflictSource {
  sourceId: string;
  name: string;
  earliest: string;
  paid: boolean;
  usageBilled: boolean;
}

export interface DepthConflict {
  code: string;
  instrumentId: string;
  symbol: string;
  kind: string;
  timeframe: string | null;
  requestedStart: string;
  preferredSource: DepthConflictSource;
  deeperSource: DepthConflictSource;
  options: DepthConflictOption[];
}

export interface RecordCapability {
  id: "trades" | "order_book" | "liquidations";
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
  items?: WatchlistMemberItem[];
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

function importedDatasetKindLabel(capability: string | null | undefined, timeframe: string | null): string {
  if (capability && capability !== "ohlcv") return `${t("Imported")} · ${datasetKindLabel(capability, timeframe)}`;
  if (timeframe) return `${t("Imported")} · ${datasetKindLabel("ohlcv", timeframe)}`;
  return t("Imported");
}

export function datasetKindLabel(
  kind: string,
  timeframe: string | null = null,
  priceBasis?: string,
  derivedMeta?: { provider?: string | null; key?: string | null; metricLabel?: string | null; capability?: string | null },
): string {
  let base: string;
  if (kind.startsWith("import:")) base = importedDatasetKindLabel(derivedMeta?.capability, timeframe);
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
    else if (timeframe === "30s") base = t("30-second bars");
    else if (timeframe === "15s") base = t("15-second bars");
    else if (timeframe === "5s") base = t("5-second bars");
    else if (timeframe === "1s") base = t("1-second bars");
    else base = timeframe ?? t("Bars");
  } else {
    switch (kind) {
      case "trades": base = t("Trades"); break;
      case "quotes": base = t("Quotes"); break;
      case "order_book": base = t("Order-book snapshots"); break;
      case "funding_rate": base = t("Funding"); break;
      case "open_interest": base = t("Open interest"); break;
      case "liquidations": base = t("Liquidations"); break;
      case "actions": base = t("Corporate actions"); break;
      case "factors": base = t("Adjustment factors"); break;
      case "financials": base = t.c("download", "Financials"); break;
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
      case "weights":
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
      || item.id === "liquidations"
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

export interface LibraryYearTick {
  year: number;
  pct: number;
  edge?: "start" | "end";
}

/** Compute dynamic year axis [startYear, endYear] and non-overlapping tick marks from local library entries. */
export function computeLibraryYearAxis(
  entries: ReadonlyArray<{ first?: string | null; last?: string | null; recording?: unknown }>,
  currentYear: number = new Date().getUTCFullYear(),
  availablePx = 188,
): { startYear: number; endYear: number; ticks: number[]; tickItems: LibraryYearTick[]; pctOf: (iso: string) => number } {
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
  const widthPx = Math.max(60, Number.isFinite(availablePx) && availablePx > 0 ? availablePx : 188);
  const labelPx = 30;
  const minGapPx = 14;
  const minStepPx = labelPx + minGapPx;
  const candidates = [1, 2, 3, 5, 10, 20, 50];
  let step = candidates[candidates.length - 1]!;
  for (const s of candidates) {
    if ((s / span) * widthPx >= minStepPx) {
      step = s;
      break;
    }
  }
  const firstTick = Math.ceil(startYear / step) * step;
  const tickItems: LibraryYearTick[] = [];
  let prevRightPx = -Infinity;
  for (let y = firstTick; y < endYear; y += step) {
    const pct = ((y - startYear) / span) * 100;
    const xPx = (pct / 100) * widthPx;
    const edge: "start" | "end" | undefined = xPx < labelPx * 0.55
      ? "start"
      : xPx > widthPx - labelPx * 0.55
        ? "end"
        : undefined;
    const leftPx = edge === "start" ? xPx : edge === "end" ? xPx - labelPx : xPx - labelPx / 2;
    const rightPx = leftPx + labelPx;
    if (leftPx < prevRightPx + minGapPx) continue;
    if (rightPx > widthPx + 1) continue;
    tickItems.push({ year: y, pct, edge });
    prevRightPx = rightPx;
  }
  if (tickItems.length === 0) {
    tickItems.push({ year: startYear, pct: 0, edge: "start" });
  }
  const ticks = tickItems.map(item => item.year);
  const pctOf = (iso: string) => {
    const y = Number(iso.slice(0, 4)) + (Number(iso.slice(5, 7) || 1) - 1) / 12;
    if (!Number.isFinite(y)) return 0;
    return Math.max(0, Math.min(100, ((y - startYear) / span) * 100));
  };
  return { startYear, endYear, ticks, tickItems, pctOf };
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

export interface ChartObjectIdOptions {
  timeframe?: string | null;
  priceBasis?: string | null;
  importId?: string | null;
  date?: string | null;
}

/** Build Chart open-target objectId: `instrument:<id>[/<timeframe>][@YYYY-MM-DD][;basis=last|mark|index][;import=<id>]`. */
export function buildChartObjectId(
  instrumentId: string,
  basisOrOptions?: string | ChartObjectIdOptions | null,
): string {
  const opts: ChartObjectIdOptions = typeof basisOrOptions === "string"
    ? { priceBasis: basisOrOptions }
    : (basisOrOptions ?? {});
  const tf = opts.timeframe?.trim();
  const dt = opts.date?.trim();
  const basis = opts.priceBasis?.trim();
  const imp = opts.importId?.trim();
  let out = `instrument:${instrumentId}`;
  if (tf) out += `/${tf}`;
  if (dt) out += `@${dt}`;
  if (basis && (basis === "last" || basis === "mark" || basis === "index")) out += `;basis=${basis}`;
  if (imp) out += `;import=${imp}`;
  return out;
}

export function effectiveSourceRole(source: Pick<LiveSourceRow, "role" | "enabled" | "defaultRole">): SourceRole {
  if (source.role === "preferred" || source.role === "supplement" || source.role === "disabled") {
    return source.role;
  }
  if (!source.enabled) return "disabled";
  return source.defaultRole ?? "preferred";
}

export function sourceRoleLabel(role: SourceRole): string {
  if (role === "preferred") return t("Preferred");
  if (role === "supplement") return t("Supplement");
  return t("Disabled");
}

export function coverageMatchesMarketOrVenue(cov: CoverageRow, target: string): boolean {
  const markets = cov.scope.markets ?? [];
  const venues = cov.scope.venues ?? [];
  if (markets.length === 0 && venues.length === 0) return true;
  const low = target.toLowerCase();
  for (const m of markets) {
    const ml = m.toLowerCase();
    if (ml === low) return true;
    if (ml === "mt5:*" && low.startsWith("mt5:")) return true;
    if (ml === "coin" && low.startsWith("crypto:")) return true;
  }
  for (const v of venues) {
    const vl = v.toLowerCase();
    if (vl === low) return true;
    if (low.startsWith(`crypto:${vl}`)) return true;
  }
  return false;
}

/** Backend-computed eligible replacement sources for a stored library dataset (single source of truth). */
export function datasetEligibleSources(
  dataset: Pick<DatasetRow, "eligibleSources" | "importId" | "kind"> | null | undefined,
): EligibleSourceRow[] {
  if (!dataset || dataset.importId || dataset.kind === "derived_value") return [];
  return (dataset.eligibleSources ?? []).filter(src => src.role !== "disabled");
}

/** Enabled sources whose declared coverage matches at least one chosen kind for the active target scope. */
export function eligibleSourcesForTarget(
  sources: ReadonlyArray<LiveSourceRow>,
  scopeHints: ReadonlyArray<string>,
  chosenKinds: ReadonlyArray<FetchKind>,
): LiveSourceRow[] {
  if (chosenKinds.length === 0) return [];
  const normalizedScopes = scopeHints.map(s => s.trim()).filter(Boolean);
  return sources.filter(s => {
    if (effectiveSourceRole(s) === "disabled") return false;
    return chosenKinds.some(fk => {
      const kind = typeof fk === "string" ? fk : fk.kind;
      const lookupKind = kind === "ohlcv" ? "bars" : kind;
      const tf = typeof fk === "string" ? null : (fk.timeframe ?? null);
      return s.coverage.some(cov => {
        if ((cov.kind === "ohlcv" ? "bars" : cov.kind) !== lookupKind) return false;
        if (tf && cov.periods && cov.periods.length > 0) {
          const ok = cov.periods.some(p => p.timeframe === tf || (lookupKind === "bars" && timeframeDivides(p.timeframe, tf)));
          if (!ok) return false;
        }
        if (normalizedScopes.length === 0) return true;
        return normalizedScopes.some(sc => coverageMatchesMarketOrVenue(cov, sc));
      });
    });
  });
}

/** Execute download job controls; interrupted/failed paid jobs always route through `market.fetch_confirm` (`resume_paid`), free jobs run directly. */
export async function controlDownloadJob(
  ctx: ModuleContext,
  op: "cancel" | "resume" | "retry_failed",
  jobId: string,
  job: Pick<JobRow, "request"> | undefined,
  billingHint: "free" | "paid" | undefined,
  onOpenFetchConfirm: (props: Record<string, unknown>) => void,
): Promise<boolean> {
  const isPaid = billingHint === "paid" || job?.request?.billing === "paid";
  if ((op === "resume" || op === "retry_failed") && isPaid) {
    onOpenFetchConfirm({ jobId });
    return false;
  }
  if (op === "resume" || op === "cancel") {
    try {
      await createClient(ctx).downloads({ operation: { op, jobId } });
      return true;
    } catch (err) {
      if (op === "resume" && err && typeof err === "object" && (err as { code?: unknown }).code === "payment_required") {
        onOpenFetchConfirm({ jobId });
        return false;
      }
      throw err;
    }
  }
  try {
    await panelCall(ctx, op, { jobId });
    return true;
  } catch (err) {
    if (op === "retry_failed" && err && typeof err === "object" && (err as { code?: unknown }).code === "payment_required") {
      onOpenFetchConfirm({ jobId });
      return false;
    }
    throw err;
  }
}

/** True when a capability represents high-bandwidth tick quote history that benefits from a 3-month initial window. */
export function isHeavyTickQuotesCapability(cap: DownloadCapability): boolean {
  const kind = typeof cap.fetchKind === "string" ? cap.fetchKind : cap.fetchKind.kind;
  if (kind !== "quotes") return false;
  if ((cap.downloadBytesPerDay ?? 0) >= 1_000_000) return true;
  return Boolean(cap.synthesizedFrom);
}

/** Recommended safe initial lookback window in days when selecting high-frequency or tick data kinds. */
export function recommendedShortDaysForCapability(cap: DownloadCapability): number | null {
  const kind = typeof cap.fetchKind === "string" ? cap.fetchKind : cap.fetchKind.kind;
  const tf = typeof cap.fetchKind === "string" ? null : (cap.fetchKind.timeframe ?? null);
  if (kind === "bars" && tf && /^\d+s$/.test(tf)) {
    return tf === "1s" ? 7 : 30;
  }
  if (kind === "trades" || kind === "order_book") {
    return 7;
  }
  if (isHeavyTickQuotesCapability(cap)) {
    return 90;
  }
  return null;
}

/** True only when at least 2 eligible sources exist, or another eligible source differs from the dataset's current source(s). */
export function canSwitchDatasetSource(
  dataset: Pick<DatasetRow, "kind" | "importId" | "eligibleSources" | "sources"> | null | undefined,
): boolean {
  if (!dataset) return false;
  const eligible = datasetEligibleSources(dataset);
  if (eligible.length >= 2) return true;
  if (eligible.length === 1) {
    const current = new Set(dataset.sources ?? []);
    return !current.has(eligible[0]!.sourceId);
  }
  return false;
}

/** Parse valid depth conflicts from estimate_fetch response. */
export function parseDepthConflicts(raw: unknown): DepthConflict[] {
  if (!Array.isArray(raw)) return [];
  const out: DepthConflict[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    if (rec.code !== "source_depth_conflict" || !Array.isArray(rec.options)) continue;
    const pref = rec.preferredSource as DepthConflictSource | undefined;
    const deeper = rec.deeperSource as DepthConflictSource | undefined;
    if (!pref?.sourceId || !deeper?.sourceId) continue;
    out.push(rec as unknown as DepthConflict);
  }
  return out;
}
