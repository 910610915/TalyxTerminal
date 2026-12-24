/* Shared data-settings constants, capability helpers, and Market/Research hooks for Quant workbenches. */
import { useEffect, useMemo, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { timeframeDivides } from "@talyx/vocab";
import { createClient as marketClient } from "../../../market/public/ts/types";
import { t } from "../i18n";
import {
  TIMEFRAMES, monthsBack, symbolEntryId, symbolEntryInstrument,
  type Api, type CoverageItem, type DataSettings, type IndexMaterial, type IndexSelection,
  type Instrument, type Kind, type ResearchList, type ResearchListSummary, type Timeframe, useEvent,
} from "../objects";
import type { Draft } from "../shared/draft";
import {
  isInstrumentSelectable,
  type EventMode,
  type IntrabarMode,
  type StrategyCapabilities,
  type StrategyTimeframe,
} from "../strategy/capabilities";
import { isEquityUniverse } from "../shared/FundamentalsControls";
import { executionModePatch, preferredTickKind } from "../strategy/runSettings";

export type ResearchInstrument = Pick<Instrument, "venueId" | "marketType" | "assetClass" | "identityVersion">
  & Partial<Pick<Instrument, "symbol" | "displaySymbol" | "contractOrientation" | "quote" | "settle" | "contractSize" | "expiry">>;

export const ALL_TIMEFRAMES: readonly StrategyTimeframe[] = [
  "1s", "5s", "10s", "15s", "30s",
  "1m", "2m", "5m", "10m", "15m", "20m", "30m",
  "1h", "4h", "6h", "8h", "12h", "1d",
];

/** Capability-driven instrument filter backed by Strategy Capability Registry (zero hardcoded pair/venue lists). */
export function isQuantSelectableInstrument(
  item: ResearchInstrument,
  kind: Kind = "strategy",
  capabilities?: StrategyCapabilities | null,
): boolean {
  return isInstrumentSelectable(item, kind, capabilities);
}

export type Universe = "symbols" | "list" | "index" | "code";
export type DataPanel = "symbols" | "interval" | "date" | "adjustment";

export type EditorProps = {
  objectId: string;
  draft: Draft;
  ctx: ModuleContext;
  api: Api;
  kind: Kind;
  data: DataSettings;
  strategyCapabilities?: StrategyCapabilities | null;
};

export const RANGES = [["6M", 6], ["1Y", 12], ["2Y", 24], ["5Y", 60], ["10Y", 120]] as const;
/** Members shown before "Show all": a long list stays one short block in the popover. */
export const SHOWN = 24;
export const errorMessage = (reason: unknown) => (reason instanceof Error ? reason.message : String(reason));

/** Coverage is per instrument; Market aggregates the source's base periods (< 1m strictly isolated from >= 1m). */
export type CapabilityRow = CoverageItem;
const VALID_TF_RE = /^[1-9]\d*(?:[smhdwy]|mo|M)$/i;

export function verifiedTimeframes(rows: CapabilityRow[], includeSubMinute = false): string[] {
  const bases = rows.filter(row => row.capability === "ohlcv").flatMap(row => row.available.periods);
  const pool: readonly string[] = includeSubMinute ? ALL_TIMEFRAMES : TIMEFRAMES;
  return pool.filter(period => bases.some(base => {
    if (base === period) return true;
    if (!VALID_TF_RE.test(base) || !VALID_TF_RE.test(period)) return false;
    return timeframeDivides(base, period, false);
  }));
}

/** Verify whether Market coverage declares real historical quote/trade ticks for this instrument. */
export function verifiedEventModes(rows: CapabilityRow[]): { quotes: boolean; trades: boolean } {
  let quotes = false;
  let trades = false;
  for (const row of rows) {
    const hasPeriods = (row.available?.periods?.length ?? 0) > 0;
    const hasEarliest = row.available?.earliest != null;
    const hasHistory = row.local !== null || hasPeriods || hasEarliest;
    if (row.capability === "quotes" && hasHistory) {
      quotes = true;
    } else if (row.capability === "trades" && (hasHistory || row.source !== null)) {
      trades = true;
    }
  }
  return { quotes, trades };
}

const SERIES_NAMES: Record<string, string> = {
  funding_rate: t("Funding rate"),
  open_interest: t("Open interest"),
  long_short_account_ratio: t("Long/short accounts"),
  top_trader_account_ratio: t("Top trader accounts"),
  top_trader_position_ratio: t("Top trader positions"),
  taker_volume: t("Taker volume"),
};

/** The series beyond prices Market has for this instrument, in words. */
export function extraSeriesOf(rows: CapabilityRow[]): string[] {
  return [...new Set(rows.filter(row => row.capability !== "ohlcv" && SERIES_NAMES[row.capability] &&
    (row.source !== null || row.local !== null)).map(row => SERIES_NAMES[row.capability]))];
}

/** Coverage belongs to one instrument, including where its stored history came from. */
export function useCapabilities(ctx: ModuleContext, instrument: Instrument | undefined) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [value, setValue] = useState<{ key: string; rows: CapabilityRow[]; error: string | null } | null>(null);
  const key = instrument?.instrumentId ?? "";
  useEffect(() => {
    let live = true;
    if (instrument === undefined) return;
    void market.read_coverage({ symbols: [instrument.instrumentId], limit: 500 }).then(found => {
      const capability = found.columns.findIndex(c => c.name === "capability");
      const available = found.columns.findIndex(c => c.name === "available");
      const source = found.columns.findIndex(c => c.name === "source");
      const local = found.columns.findIndex(c => c.name === "local");
      const rows: CapabilityRow[] = found.rows.filter(row => row[available]).map(row => ({
        capability: String(row[capability]),
        available: row[available] as CapabilityRow["available"],
        source: row[source],
        local: row[local],
      }));
      if (live) setValue({ key, rows, error: null });
    }, reason => { if (live) setValue({ key, rows: [], error: errorMessage(reason) }); });
    return () => { live = false; };
  }, [market, key]);
  return value !== null && value.key === key ? value : { rows: null, error: null };
}

export const EXTRA_TOGGLES: { id: string; label: () => string; flag: "openInterest" | "longShortRatios" | "takerVolume" }[] = [
  { id: "open_interest", label: () => t("Open interest"), flag: "openInterest" },
  { id: "long_short_account_ratio", label: () => t("Long/short accounts"), flag: "longShortRatios" },
  { id: "top_trader_account_ratio", label: () => t("Top trader accounts"), flag: "longShortRatios" },
  { id: "top_trader_position_ratio", label: () => t("Top trader positions"), flag: "longShortRatios" },
  { id: "taker_volume", label: () => t("Taker volume"), flag: "takerVolume" },
];

export function alignRunUpdatesForCapabilities(
  curMode: EventMode,
  nextCaps: StrategyCapabilities,
  curIntrabar: IntrabarMode = "ohlc",
): Record<string, unknown> | undefined {
  const modeOpt = nextCaps.eventModes.find(m => m.id === curMode);
  if (modeOpt && !modeOpt.enabled) {
    const enabledModes = nextCaps.eventModes.filter(m => m.enabled).map(m => m.id as EventMode);
    const rec = nextCaps.codeCapabilities?.recommendedEventMode;
    const fallback = rec && enabledModes.includes(rec) ? rec : enabledModes.includes("bars") ? "bars" : enabledModes[0];
    return fallback && fallback !== curMode ? executionModePatch({ eventMode: fallback }, nextCaps) : undefined;
  }
  if (curMode !== "bars") return undefined;
  const tickCap = nextCaps.intrabarModes.find(m => m.id === "tick");
  const magCap = nextCaps.intrabarModes.find(m => m.id === "magnifier");
  if (curIntrabar === "tick" && tickCap && !tickCap.enabled) {
    return executionModePatch({ intrabar: "ohlc" }, nextCaps);
  }
  if (curIntrabar === "magnifier" && magCap && !magCap.enabled) {
    return executionModePatch({ intrabar: "ohlc" }, nextCaps);
  }
  if (curIntrabar === "tick" && tickCap?.enabled && nextCaps.marketEventModes) {
    const preferred = preferredTickKind(nextCaps);
    if (!nextCaps.marketEventModes.quotes && preferred === "trades") return { tickKind: "trades" };
    if (!nextCaps.marketEventModes.trades && preferred === "quotes") return { tickKind: "quotes" };
  }
  return undefined;
}

const STALE_UNIVERSE_KEYS = ["source", "depthConflictResolution", "autoFillTicks", "replaceSource", "freezeId"] as const;
const PERP_ONLY_EXTRAS = new Set([
  "funding",
  "funding_rate",
  "mark",
  "index",
  "open_interest",
  "long_short_account_ratio",
  "top_trader_account_ratio",
  "top_trader_position_ratio",
  "taker_volume",
]);

export function clearStaleUniverseFields(
  prev: DataSettings,
  next: DataSettings,
  nextCaps?: StrategyCapabilities | null,
): DataSettings {
  const prevRec = prev as Record<string, unknown>;
  const out: Record<string, unknown> = { ...(next as Record<string, unknown>) };
  for (const key of STALE_UNIVERSE_KEYS) {
    if (key in prevRec || key in out) {
      out[key] = null;
    }
  }
  const existingExtras = Array.isArray(out.extras) ? (out.extras as string[]) : Array.isArray(prevRec.extras) ? (prevRec.extras as string[]) : null;
  if (existingExtras) {
    if (nextCaps?.derivatives) {
      const allowedPerpExtras = new Set(
        EXTRA_TOGGLES.filter(item => Boolean(nextCaps.derivatives[item.flag])).map(item => item.id),
      );
      if (nextCaps.markets?.includes("CRYPTO_PERP")) {
        allowedPerpExtras.add("funding");
        allowedPerpExtras.add("funding_rate");
        allowedPerpExtras.add("mark");
        allowedPerpExtras.add("index");
      }
      const kept = existingExtras.filter(id => !PERP_ONLY_EXTRAS.has(id) || allowedPerpExtras.has(id));
      out.extras = kept.length > 0 ? kept : null;
    } else {
      const nextSyms = Array.isArray(next.symbols) ? next.symbols : [];
      const allPerp = nextSyms.length > 0 && nextSyms.every(s => {
        const inst = symbolEntryInstrument(s);
        return inst ? inst.marketType === "swap" : symbolEntryId(s).toUpperCase().includes("SWAP");
      });
      if (!allPerp) {
        const kept = existingExtras.filter(id => !PERP_ONLY_EXTRAS.has(id));
        out.extras = kept.length > 0 ? kept : null;
      }
    }
  }
  const existingDerived = Array.isArray(out.derivedSeries) ? out.derivedSeries : Array.isArray(prevRec.derivedSeries) ? prevRec.derivedSeries : null;
  if (existingDerived && nextCaps && !nextCaps.derivatives?.derivedValue) {
    out.derivedSeries = null;
  }
  if (!isEquityUniverse(next, nextCaps?.markets)) {
    if ("filingDateMode" in prevRec || "filingDateMode" in out) {
      out.filingDateMode = null;
    }
    if ("rawFinancials" in prevRec || "rawFinancials" in out) {
      out.rawFinancials = null;
    }
    if (Array.isArray(out.extras)) {
      const cleaned = (out.extras as string[]).filter(id => id !== "financials");
      out.extras = cleaned.length > 0 ? cleaned : null;
    }
  }
  return out as DataSettings;
}

/** Settings that make sense for a new symbol: hourly bars for crypto, daily otherwise, two years. */
export function withSymbol(data: DataSettings, instrument: Instrument): DataSettings {
  const rest = Object.fromEntries(
    Object.entries(data).filter(([key]) => !["list", "listId", "index", "universe", "candidates", ...STALE_UNIVERSE_KEYS].includes(key)),
  ) as DataSettings;
  const symbols = [...(data.symbols ?? []).filter(item => symbolEntryId(item) !== instrument.instrumentId), { instrument }];
  const next: DataSettings = {
    ...rest,
    symbols,
    timeframe: data.timeframe ?? (instrument.assetClass === "crypto" ? "1h" : "1d"),
    since: data.since ?? monthsBack(24),
    until: data.until ?? "latest",
  };
  return clearStaleUniverseFields(data, next);
}

/** Where research on an index starts unless set: long enough for multi-year factor/model training windows. */
const RESEARCH_SINCE = "2016-01-01";

export const selectionOf = (item: IndexMaterial): IndexSelection => ({ instrument: item.index });

/** What a new signal/research object starts with: S&P 500 members, daily, from Jan 2016 to latest; null when Market has no such index. */
export function defaultResearchData(items: IndexMaterial[]): DataSettings | null {
  const found = items.find(item => item.index.symbol === "^GSPC");
  return found === undefined ? null : { index: selectionOf(found), timeframe: "1d", since: RESEARCH_SINCE, until: "latest" };
}

/** The same settings choosing the symbols another way; whatever chose them before is dropped. */
export function chooseUniverse(data: DataSettings, universe: Universe, list?: string, index?: IndexSelection): DataSettings {
  const rest = Object.fromEntries(
    Object.entries(data).filter(([key]) => !["symbols", "list", "listId", "index", "universe", "candidates", ...STALE_UNIVERSE_KEYS].includes(key)),
  ) as DataSettings;
  const base = {
    ...rest,
    timeframe: data.timeframe ?? "1d",
    since: data.since ?? (universe === "index" ? RESEARCH_SINCE : monthsBack(24)),
    until: data.until ?? "latest",
  };
  const picked: DataSettings = universe === "symbols" ? { ...base, symbols: [] }
    : universe === "list" ? { ...base, list }
      : universe === "index" ? { ...base, index }
        : { ...base, universe: "code" };
  return clearStaleUniverseFields(data, picked);
}

/** Market's history boundary when a range starts too early: its reason names the earliest bar; the settings and the failed run show the same one. */
export interface HistoryBoundary { earliestAt: number; earliestDate?: string; reason: string }

export function historyBoundary(code: string, details: unknown): HistoryBoundary | null {
  if (code !== "history_unavailable") return null;
  const value = details as HistoryBoundary;
  return { earliestAt: value.earliestAt, earliestDate: value.earliestDate, reason: value.reason };
}

/** The first whole UTC day the history covers, the earliest a range can start on. */
export const firstFullDay = (at: number) => new Date(Math.ceil(at / 86_400_000) * 86_400_000).toISOString().slice(0, 10);

export const universeOf = (data: DataSettings): Universe =>
  (data.list || data.listId) ? "list" : data.index ? "index" : data.universe === "code" ? "code" : "symbols";

export const sameIndex = (item: IndexMaterial, selection: IndexSelection | undefined) =>
  selection !== undefined && item.index.instrumentId === selection.instrument.instrumentId;

/** Market's indices with a historical membership source. */
export function useIndexMaterials(ctx: ModuleContext) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [items, setItems] = useState<IndexMaterial[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = async () => {
    const out: IndexMaterial[] = [];
    let cursor: string | null = null;
    do {
      const found = await market.read_coverage({ data: "members", limit: 100, cursor });
      const records = found.rows.map(row => Object.fromEntries(found.columns.map((c, i) => [c.name, row[i]])));
      if (records.length) {
        const ids = records.map(row => String(row.instrumentId)) as [string, ...string[]];
        let next: string | null = null;
        let i = 0;
        do {
          const page = await market["instruments.get"]({ symbols: ids, limit: 100, cursor: next });
          for (const match of page.items) {
            const record = records[i++];
            if (match.instrument) {
              out.push({
                index: match.instrument,
                source: record.source as { name: string },
                start: record.start as string | null,
                end: record.end as string | null,
              });
            }
          }
          next = page.nextCursor;
        } while (next);
      }
      cursor = found.nextCursor;
    } while (cursor);
    setItems(out);
    setError(null);
  };
  useEffect(() => { void load().catch(reason => setError(errorMessage(reason))); }, [market]);
  return { items, error };
}

/** Research lists every workspace shares, kept current with the backend's change event. */
export function useResearchLists(ctx: ModuleContext, api: Api) {
  const [items, setItems] = useState<ResearchListSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => api.lists().then(value => { setItems(value.items); setError(null); }, reason => setError(errorMessage(reason)));
  useEffect(() => { void load(); }, [api]);
  useEvent(ctx, "quant.research_lists_changed", () => void load());
  return { items, error };
}

/** Each save starts once the one before has answered, so an older one cannot land after a newer one. */
export function savesInTurn<T>(onSave: (next: T) => Promise<unknown>, onError: (reason: unknown) => void): (next: T) => void {
  let last: Promise<unknown> = Promise.resolve();
  return next => { last = last.then(() => onSave(next)).catch(onError); };
}

export async function commonIntervals(ctx: ModuleContext, ids: string[], includeSubMinute = false): Promise<string[]> {
  const market = marketClient(ctx);
  // Prefer Market's structured `capabilities[instrumentId].barTimeframes` when returned, falling back to coverage rows.
  const groups = new Map<string, CapabilityRow[]>();
  const structured = new Map<string, string[]>();
  for (let i = 0; i < ids.length; i += 25) {
    const symbols = ids.slice(i, i + 25) as [string, ...string[]];
    let cursor: string | null = null;
    do {
      const page = await market.read_coverage({ symbols, data: "bars", cursor, limit: 500 });
      if (page.capabilities) {
        for (const [id, cap] of Object.entries(page.capabilities)) {
          if (cap && Array.isArray(cap.barTimeframes)) {
            structured.set(id, includeSubMinute
              ? [...new Set([...cap.barTimeframes, ...(cap.subMinuteTimeframes ?? [])])]
              : cap.barTimeframes);
          }
        }
      }
      const identity = page.columns.findIndex(c => c.name === "instrumentId");
      const available = page.columns.findIndex(c => c.name === "available");
      for (const row of page.rows) if (row[available]) {
        const id = String(row[identity]);
        const rows = groups.get(id) ?? [];
        rows.push({ capability: "ohlcv", available: row[available] as CoverageItem["available"], source: null, local: null });
        groups.set(id, rows);
      }
      cursor = page.nextCursor;
    } while (cursor);
  }
  const pool: readonly string[] = includeSubMinute ? ALL_TIMEFRAMES : TIMEFRAMES;
  if (structured.size === ids.length) {
    const lists = Array.from(structured.values());
    return pool.filter(tf => lists.every(values => values.includes(tf)));
  }
  if (groups.size !== ids.length) return [];
  const periods = Array.from(groups.values(), rows => verifiedTimeframes(rows, includeSubMinute));
  return pool.filter(tf => periods.every(values => values.includes(tf)));
}

export async function resolveNames(ctx: ModuleContext, names: string[]) {
  const market = marketClient(ctx);
  const resolved = new Map<string, Instrument>();
  for (let start = 0; start < names.length; start += 500) {
    const symbols = names.slice(start, start + 500) as [string, ...string[]];
    let cursor: string | null = null;
    let index = 0;
    do {
      const page = await market["instruments.get"]({ symbols, limit: 100, cursor });
      for (const match of page.items) {
        if (match.instrument) resolved.set(symbols[index], match.instrument);
        index++;
      }
      cursor = page.nextCursor;
    } while (cursor);
  }
  return resolved;
}

export function dateCaption(data: DataSettings) {
  return data.since && data.until ? data.since + " – " + (data.until === "latest" ? t("latest") : data.until) : t("Range");
}

export const intervalName = (value: Timeframe | StrategyTimeframe | string) =>
  value === "1d" ? t("Daily") : value === "quotes" ? t("Quote ticks") : value === "trades" ? t("Trade ticks") : value;

export function parseDerivedSeriesInput(raw: string): { provider: string; key: string }[] {
  return raw
    .split(/[\n,;]+/)
    .map(part => part.trim())
    .filter(Boolean)
    .map(part => {
      const idx = part.indexOf(":");
      return idx > 0 && idx < part.length - 1
        ? { provider: part.slice(0, idx).trim(), key: part.slice(idx + 1).trim() }
        : null;
    })
    .filter((item): item is { provider: string; key: string } => item !== null && Boolean(item.provider) && Boolean(item.key));
}

export function formatDerivedSeriesInput(items: { provider: string; key: string }[] | undefined): string {
  return (items ?? []).map(item => `${item.provider}:${item.key}`).join(", ");
}

/** The name a new list gets when none is typed: "List 1", or the next available number. */
export const nextListName = (names: string[]) => {
  const taken = new Set(names.map(name => name.trim().toLowerCase()));
  let at = 1;
  while (taken.has(t("List {number}", { number: at }).toLowerCase())) at += 1;
  return t("List {number}", { number: at });
};

/** Import an independent research list copy from a Market watchlist via write_research_list(fromWatchlist). */
export async function importMarketWatchlist(ctx: ModuleContext, api: Api, watchlistId: string, name: string): Promise<ResearchList> {
  if (typeof api.createListFromWatchlist === "function") {
    return api.createListFromWatchlist(watchlistId, name);
  }
  const market = marketClient(ctx);
  const members: { instrument: Instrument }[] = [];
  const seen = new Set<string>();
  let cursor: string | null = null;
  do {
    const page = await market.read_watchlist({ view: "one", watchlistId, includeQuotes: false, limit: 500, cursor });
    if (page.view === "one") {
      for (const row of page.members) {
        const inst = row.instrument as Instrument;
        if (!seen.has(inst.instrumentId)) {
          seen.add(inst.instrumentId);
          members.push({ instrument: inst });
        }
      }
      cursor = page.nextCursor ?? null;
    } else {
      cursor = null;
    }
  } while (cursor !== null);
  return api.createList(name, members);
}
