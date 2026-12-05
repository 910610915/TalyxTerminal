/* Cached per-instrument data capability lookup via market.read_coverage (trades, order_book, live order_book).
   Replaces all hardcoded venue checks so Footprint, Liquidity Heatmap, and DOM Ladder follow real source coverage. */
import { useEffect } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { store, useStore, type InstrumentCapabilities } from "../store";

type CoverageTable = MarketTypes["read_coverage"]["output"];

export const UNKNOWN_CAPABILITIES: InstrumentCapabilities = {
  trades: false,
  orderBook: false,
  liveOrderBook: false,
  loaded: false,
};

const inflight = new Map<string, Promise<InstrumentCapabilities>>();

function hasAnySourceOrData(
  source: unknown,
  local: unknown,
  available: unknown,
): { supported: boolean; live: boolean } {
  const avail = available && typeof available === "object" ? (available as Record<string, unknown>) : null;
  const liveStr = avail && typeof avail.live === "string" ? avail.live : null;
  const live = Boolean(liveStr && liveStr !== "none");
  const hasPeriods = Boolean(avail && Array.isArray(avail.periods) && avail.periods.length > 0);
  const hasEarliest = Boolean(avail && avail.earliest != null);
  const supported = Boolean(local != null || source != null || live || hasPeriods || hasEarliest);
  // If available.live is explicitly "none", the capability is historical-only (no live stream).
  const liveCapable = live || (liveStr === null && source != null);
  return { supported, live: liveCapable };
}

/** Parse Market's read_coverage table rows for one instrument into order-flow capabilities. */
export function parseCoverageCapabilities(table: CoverageTable | null | undefined): InstrumentCapabilities {
  if (!table || !Array.isArray(table.columns) || !Array.isArray(table.rows)) {
    return { trades: false, orderBook: false, liveOrderBook: false, loaded: true };
  }
  const idx = new Map(table.columns.map((col, i) => [col.name, i]));
  const dataCol = idx.get("data");
  const capCol = idx.get("capability");
  const sourceCol = idx.get("source");
  const localCol = idx.get("local");
  const availCol = idx.get("available");

  let trades = false;
  let orderBook = false;
  let liveOrderBook = false;

  for (const row of table.rows) {
    if (!Array.isArray(row)) continue;
    const rawKind = (dataCol !== undefined ? row[dataCol] : undefined) ?? (capCol !== undefined ? row[capCol] : undefined);
    const kind = typeof rawKind === "string" ? rawKind : "";
    if (kind !== "trades" && kind !== "order_book") continue;
    const source = sourceCol !== undefined ? row[sourceCol] : undefined;
    const local = localCol !== undefined ? row[localCol] : undefined;
    const avail = availCol !== undefined ? row[availCol] : undefined;
    const { supported, live } = hasAnySourceOrData(source, local, avail);
    if (!supported) continue;
    if (kind === "trades") {
      trades = true;
    } else if (kind === "order_book") {
      orderBook = true;
      if (live) liveOrderBook = true;
    }
  }

  return { trades, orderBook, liveOrderBook, loaded: true };
}

/** Fetch and cache real capabilities for an instrument from market.read_coverage (deduplicated). */
export function ensureInstrumentCapabilities(
  ctx: ModuleContext,
  instrumentId: string | undefined,
): Promise<InstrumentCapabilities> {
  if (!instrumentId) return Promise.resolve(UNKNOWN_CAPABILITIES);
  const cached = store.getState().capabilities[instrumentId];
  if (cached?.loaded) return Promise.resolve(cached);
  const existing = inflight.get(instrumentId);
  if (existing) return existing;

  const task = marketClient(ctx)
    .read_coverage({ symbols: [instrumentId], limit: 200 })
    .then(table => {
      const caps = parseCoverageCapabilities(table);
      store.setState(state => ({
        capabilities: { ...state.capabilities, [instrumentId]: caps },
      }));
      return caps;
    })
    .catch(() => UNKNOWN_CAPABILITIES)
    .finally(() => {
      inflight.delete(instrumentId);
    });

  inflight.set(instrumentId, task);
  return task;
}

/** Subscribe to cached data capabilities for an instrument, fetching once via market.read_coverage. */
export function useInstrumentCapabilities(
  ctx: ModuleContext,
  instrumentId: string | undefined,
): InstrumentCapabilities {
  const caps = useStore(state => (instrumentId ? state.capabilities[instrumentId] : undefined));
  useEffect(() => {
    if (instrumentId && !store.getState().capabilities[instrumentId]?.loaded) {
      void ensureInstrumentCapabilities(ctx, instrumentId);
    }
  }, [ctx, instrumentId]);
  return caps ?? UNKNOWN_CAPABILITIES;
}

/** Clear in-memory capability cache (for unit tests). */
export function resetCapabilitiesCache(): void {
  inflight.clear();
  store.setState({ capabilities: {} });
}
