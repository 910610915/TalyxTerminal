/* Cached per-instrument data capability lookup via market.read_coverage (trades, order_book, live order_book,
   sub-minute bars, and footprint support). Prioritizes structured top-level `capabilities[instrumentId]` summaries
   from Market with smooth fallback to row parsing. */
import { useEffect } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { t } from "../i18n";
import { store, useStore, type InstrumentCapabilities } from "../store";
import { isSubMinuteTimeframe, timeframeMs } from "./timeframes";

export interface MarketCapabilitySummary {
  supportsSubMinute?: boolean;
  supportsQuotesHistory?: boolean;
  supportsTradesHistory?: boolean;
  supportsFootprint?: boolean;
  barTimeframes?: string[];
  subMinuteTimeframes?: string[];
}

type CoverageTable = MarketTypes["read_coverage"]["output"] & {
  capabilities?: Record<string, MarketCapabilitySummary>;
};

const DAY_MS = 86_400_000;

export const UNKNOWN_CAPABILITIES: InstrumentCapabilities = {
  trades: false,
  orderBook: false,
  liveOrderBook: false,
  subMinute: false,
  subMinuteReason: null,
  supportsFootprint: undefined,
  barTimeframes: [],
  subMinuteTimeframes: [],
  loaded: false,
};

const inflight = new Map<string, Promise<InstrumentCapabilities>>();

function extractPeriodTimeframes(available: unknown): string[] {
  const avail = available && typeof available === "object" ? (available as Record<string, unknown>) : null;
  const periods = avail && Array.isArray(avail.periods) ? avail.periods : [];
  const tfs: string[] = [];
  for (const p of periods) {
    if (typeof p === "string" && p) {
      tfs.push(p);
    } else if (p && typeof p === "object") {
      const tf = (p as Record<string, unknown>).timeframe;
      if (typeof tf === "string" && tf) tfs.push(tf);
    }
  }
  return tfs;
}

function hasAnySourceOrData(
  source: unknown,
  local: unknown,
  available: unknown,
): { supported: boolean; live: boolean; periodTimeframes: string[]; hasSubMinutePeriod: boolean; hasHistory: boolean } {
  const avail = available && typeof available === "object" ? (available as Record<string, unknown>) : null;
  const liveStr = avail && typeof avail.live === "string" ? avail.live : null;
  const live = Boolean(liveStr && liveStr !== "none");
  const periodTimeframes = extractPeriodTimeframes(available);
  const hasPeriods = periodTimeframes.length > 0;
  const hasSubMinutePeriod = periodTimeframes.some(tf => isSubMinuteTimeframe(tf));
  const hasEarliest = Boolean(avail && avail.earliest != null);
  const hasHistory = Boolean(local != null || hasPeriods || hasEarliest);
  const supported = Boolean(hasHistory || source != null || live);
  // If available.live is explicitly "none", the capability is historical-only (no live stream).
  const liveCapable = live || (liveStr === null && source != null);
  return { supported, live: liveCapable, periodTimeframes, hasSubMinutePeriod, hasHistory };
}

function isIntradayFootprintBarTimeframe(tf: string): boolean {
  try {
    const ms = timeframeMs(tf);
    return Number.isFinite(ms) && ms >= 60_000 && ms < DAY_MS;
  } catch {
    return false;
  }
}

function resolveCapabilitySummary(
  table: CoverageTable | null | undefined,
  instrumentId?: string,
): MarketCapabilitySummary | null {
  const map = table?.capabilities;
  if (!map || typeof map !== "object" || Array.isArray(map)) return null;
  if (instrumentId && map[instrumentId] && typeof map[instrumentId] === "object") {
    return map[instrumentId];
  }
  const values = Object.values(map);
  if (values.length === 1 && values[0] && typeof values[0] === "object") {
    return values[0];
  }
  return null;
}

export function capabilityCacheKey(instrumentId: string, priceBasis?: string | null): string {
  return priceBasis && priceBasis !== "last" ? `${instrumentId}|${priceBasis}` : instrumentId;
}

interface ParsedRowCapabilities {
  trades: boolean;
  orderBook: boolean;
  liveOrderBook: boolean;
  subMinute: boolean;
  basisSubMinute: boolean;
  barTimeframes: string[];
  subMinuteTimeframes: string[];
}

function rowSupportsPriceBasis(basisCell: unknown, available: unknown, priceBasis: string): boolean {
  if (typeof basisCell === "string" && basisCell) return basisCell === priceBasis;
  const avail = available && typeof available === "object" ? (available as Record<string, unknown>) : null;
  if (avail && Array.isArray(avail.priceBases)) {
    return avail.priceBases.includes(priceBasis);
  }
  return false;
}

interface BarCoverageAccumulator {
  subMinute: boolean;
  basisSubMinute: boolean;
  barTfSet: Set<string>;
  subMinTfSet: Set<string>;
}

function recordBarCoverageRow(
  acc: BarCoverageAccumulator,
  tf: string,
  periodTimeframes: readonly string[],
  hasSubMinutePeriod: boolean,
  matchesBasis: boolean,
): void {
  if (tf) acc.barTfSet.add(tf);
  for (const ptf of periodTimeframes) acc.barTfSet.add(ptf);
  if (tf && isSubMinuteTimeframe(tf)) {
    acc.subMinute = true;
    acc.subMinTfSet.add(tf);
    if (matchesBasis) acc.basisSubMinute = true;
  }
  if (hasSubMinutePeriod) {
    acc.subMinute = true;
    for (const ptf of periodTimeframes) {
      if (isSubMinuteTimeframe(ptf)) acc.subMinTfSet.add(ptf);
    }
    if (matchesBasis) acc.basisSubMinute = true;
  }
}

function parseCoverageRows(table: CoverageTable, priceBasis?: string | null): ParsedRowCapabilities {
  const idx = new Map(table.columns.map((col, i) => [col.name, i]));
  const col = (row: unknown[], name: string, fallback?: string) => {
    const primary = idx.get(name);
    if (primary !== undefined && row[primary] !== undefined) return row[primary];
    const alt = fallback ? idx.get(fallback) : undefined;
    return alt !== undefined ? row[alt] : undefined;
  };
  const nonLastBasis = Boolean(priceBasis && priceBasis !== "last");

  let trades = false;
  let orderBook = false;
  let liveOrderBook = false;
  const barsAcc: BarCoverageAccumulator = {
    subMinute: false,
    basisSubMinute: false,
    barTfSet: new Set<string>(),
    subMinTfSet: new Set<string>(),
  };

  for (const row of table.rows) {
    if (!Array.isArray(row)) continue;
    const rawKind = col(row, "data", "capability");
    const kind = typeof rawKind === "string" ? rawKind : "";
    const rawTf = col(row, "timeframe");
    const tf = typeof rawTf === "string" ? rawTf : "";
    const basisCell = col(row, "priceBasis", "price_basis");
    const avail = col(row, "available");
    const { supported, live, periodTimeframes, hasSubMinutePeriod, hasHistory } = hasAnySourceOrData(
      col(row, "source"),
      col(row, "local"),
      avail,
    );
    if (!supported) continue;

    if (kind === "trades") {
      trades = true;
      if (hasHistory) barsAcc.subMinute = true;
    } else if (kind === "order_book") {
      orderBook = true;
      if (live) liveOrderBook = true;
    } else if (kind === "quotes") {
      if (hasHistory) barsAcc.subMinute = true;
    } else if (kind === "bars" || kind === "ohlcv") {
      const matchesBasis = nonLastBasis && rowSupportsPriceBasis(basisCell, avail, priceBasis!);
      recordBarCoverageRow(barsAcc, tf, periodTimeframes, hasSubMinutePeriod, matchesBasis);
    }
  }

  return {
    trades,
    orderBook,
    liveOrderBook,
    subMinute: barsAcc.subMinute,
    basisSubMinute: barsAcc.basisSubMinute,
    barTimeframes: [...barsAcc.barTfSet],
    subMinuteTimeframes: [...barsAcc.subMinTfSet],
  };
}

function mergeCapabilitySummary(
  rowCaps: ParsedRowCapabilities,
  summary: MarketCapabilitySummary | null,
  priceBasis?: string | null,
): InstrumentCapabilities {
  const trades = typeof summary?.supportsTradesHistory === "boolean"
    ? (summary.supportsTradesHistory || rowCaps.trades)
    : rowCaps.trades;
  const barTimeframes = Array.isArray(summary?.barTimeframes) ? summary.barTimeframes : rowCaps.barTimeframes;
  const subMinuteTimeframes = Array.isArray(summary?.subMinuteTimeframes)
    ? summary.subMinuteTimeframes
    : rowCaps.subMinuteTimeframes;
  const baseSubMinute = typeof summary?.supportsSubMinute === "boolean"
    ? summary.supportsSubMinute
    : summary
      ? Boolean(summary.supportsQuotesHistory || summary.supportsTradesHistory || subMinuteTimeframes.length > 0 || rowCaps.subMinute)
      : rowCaps.subMinute;
  const nonLastBasis = Boolean(priceBasis && priceBasis !== "last");
  const subMinute = nonLastBasis ? (baseSubMinute && rowCaps.basisSubMinute) : baseSubMinute;
  const subMinuteReason = subMinute
    ? null
    : nonLastBasis
      ? t("Sub-minute intervals are available for Last price only")
      : t("No second-level or tick data available");
  const supportsFootprint = typeof summary?.supportsFootprint === "boolean"
    ? summary.supportsFootprint
    : Boolean(trades || barTimeframes.some(isIntradayFootprintBarTimeframe));

  return {
    trades,
    orderBook: rowCaps.orderBook,
    liveOrderBook: rowCaps.liveOrderBook,
    subMinute,
    subMinuteReason,
    supportsFootprint,
    barTimeframes,
    subMinuteTimeframes: subMinute ? subMinuteTimeframes : [],
    loaded: true,
  };
}

/** Parse Market's read_coverage response for one instrument (and optional price basis) into chart capabilities. */
export function parseCoverageCapabilities(
  table: CoverageTable | null | undefined,
  instrumentId?: string,
  priceBasis?: string | null,
): InstrumentCapabilities {
  const summary = resolveCapabilitySummary(table, instrumentId);
  const hasRows = Boolean(table && Array.isArray(table.columns) && Array.isArray(table.rows));
  if (!hasRows && !summary) {
    return {
      trades: false,
      orderBook: false,
      liveOrderBook: false,
      subMinute: false,
      subMinuteReason: priceBasis && priceBasis !== "last"
        ? t("Sub-minute intervals are available for Last price only")
        : t("No second-level or tick data available"),
      supportsFootprint: false,
      barTimeframes: [],
      subMinuteTimeframes: [],
      loaded: true,
    };
  }
  const rowCaps: ParsedRowCapabilities = hasRows && table
    ? parseCoverageRows(table, priceBasis)
    : { trades: false, orderBook: false, liveOrderBook: false, subMinute: false, basisSubMinute: false, barTimeframes: [], subMinuteTimeframes: [] };
  return mergeCapabilitySummary(rowCaps, summary, priceBasis);
}

/** Fetch and cache real capabilities for an instrument + price basis from market.read_coverage (deduplicated). */
export function ensureInstrumentCapabilities(
  ctx: ModuleContext,
  instrumentId: string | undefined,
  priceBasis?: string | null,
): Promise<InstrumentCapabilities> {
  if (!instrumentId) return Promise.resolve(UNKNOWN_CAPABILITIES);
  const key = capabilityCacheKey(instrumentId, priceBasis);
  const cached = store.getState().capabilities[key];
  if (cached?.loaded) return Promise.resolve(cached);
  const existing = inflight.get(key);
  if (existing) return existing;

  const task = marketClient(ctx)
    .read_coverage({ symbols: [instrumentId], limit: 200 })
    .then(table => {
      const caps = parseCoverageCapabilities(table as CoverageTable, instrumentId, priceBasis);
      store.setState(state => ({
        capabilities: { ...state.capabilities, [key]: caps },
      }));
      return caps;
    })
    .catch(() => UNKNOWN_CAPABILITIES)
    .finally(() => {
      inflight.delete(key);
    });

  inflight.set(key, task);
  return task;
}

/** Subscribe to cached data capabilities for an instrument (and optional price basis), fetching once via market.read_coverage. */
export function useInstrumentCapabilities(
  ctx: ModuleContext,
  instrumentId: string | undefined,
  priceBasis?: string | null,
): InstrumentCapabilities {
  const key = instrumentId ? capabilityCacheKey(instrumentId, priceBasis) : undefined;
  const caps = useStore(state => (key ? state.capabilities[key] : undefined));
  useEffect(() => {
    if (instrumentId && key && !store.getState().capabilities[key]?.loaded) {
      void ensureInstrumentCapabilities(ctx, instrumentId, priceBasis);
    }
  }, [ctx, instrumentId, key, priceBasis]);
  return caps ?? UNKNOWN_CAPABILITIES;
}

/** Clear in-memory capability cache (for unit tests). */
export function resetCapabilitiesCache(): void {
  inflight.clear();
  store.setState({ capabilities: {} });
}
