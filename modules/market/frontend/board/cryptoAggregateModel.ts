/* Pure model helpers for Markets › Crypto cross-exchange (`perp:all`) panorama table,
   progressive narrow-width column visibility, scope ordering, and chart navigation target resolution. */
import { t } from "../i18n";
import { compact, dir, fmtPrice, num, pct } from "./format";
import { VENUE_LABELS } from "./dataPanelShared";
import type { BoardInstrument, CryptoAggregateRow, CryptoAggregateVenueRow, CryptoScopeOption } from "./types";

export type CryptoAggregateSortKey =
  | "coin"
  | "refPrice"
  | "change24hPct"
  | "oiUsd"
  | "oiChange24hPct"
  | "oiToTurnover"
  | "funding"
  | "fundingSpread8h"
  | "liqTotal24hUsd";

export interface CryptoPanoramaColumnVisibility {
  oiChange24h: boolean;
  oiToTurnover: boolean;
  fundingSpread: boolean;
  liq24h: boolean;
}

/** Order scopes with Spot venues first and Perpetual venues second, pinning `perp:all` at the top of Perpetual. */
export function orderCryptoScopes(scopes: readonly CryptoScopeOption[]): CryptoScopeOption[] {
  const spot = scopes.filter(s => s.marketType !== "swap" && !s.id.startsWith("perp:"));
  const perpAll = scopes.filter(s => s.id === "perp:all");
  const perpSingle = scopes.filter(
    s => s.id !== "perp:all" && (s.marketType === "swap" || s.id.startsWith("perp:")),
  );
  return [...spot, ...perpAll, ...perpSingle];
}

/** Progressive column hiding + empty-column suppression for the `perp:all` panorama table. */
export function panoramaColumnVisibility(
  paneWidth: number,
  rows?: readonly CryptoAggregateRow[],
): CryptoPanoramaColumnVisibility {
  const w = Number.isFinite(paneWidth) && paneWidth > 0 ? paneWidth : 900;
  const hasAnyOiChange24h = rows === undefined
    ? true
    : rows.some(r => r.oiChange24hPct != null && Number.isFinite(r.oiChange24hPct));
  const hasAnyLiq24h = rows === undefined
    ? true
    : rows.some(r => r.liqTotal24hUsd != null && Number.isFinite(r.liqTotal24hUsd));
  return {
    fundingSpread: w >= 540,
    oiToTurnover: w >= 640,
    oiChange24h: w >= 740 && hasAnyOiChange24h,
    liq24h: w >= 820 && hasAnyLiq24h,
  };
}

/** Exact rendered column count of the `perp:all` panorama table (4 core + visible optional columns). */
export function panoramaVisibleColumnCount(vis: CryptoPanoramaColumnVisibility): number {
  return 4
    + (vis.oiChange24h ? 1 : 0)
    + (vis.oiToTurnover ? 1 : 0)
    + (vis.fundingSpread ? 1 : 0)
    + (vis.liq24h ? 1 : 0);
}

/** Sort `perp:all` aggregate rows cleanly, always placing missing (`null`/`undefined`) values at the end. */
export function sortAggregateRows(
  rows: readonly CryptoAggregateRow[],
  sortKey: CryptoAggregateSortKey,
  sortDir: 1 | -1,
  fundingUnit: "8h" | "ann" = "8h",
): CryptoAggregateRow[] {
  const valOf = (r: CryptoAggregateRow): number | string | null => {
    switch (sortKey) {
      case "coin": return r.coin;
      case "refPrice": return r.refPrice ?? null;
      case "change24hPct": return r.change24hPct ?? null;
      case "oiUsd": return r.oiUsd ?? null;
      case "oiChange24hPct": return r.oiChange24hPct ?? null;
      case "oiToTurnover": return r.oiToTurnover ?? null;
      case "funding": return (fundingUnit === "ann" ? r.fundingAnnual : r.funding8h) ?? null;
      case "fundingSpread8h": return r.fundingSpread8h ?? null;
      case "liqTotal24hUsd": return r.liqTotal24hUsd ?? null;
    }
  };
  return [...rows].sort((a, b) => {
    const va = valOf(a);
    const vb = valOf(b);
    if (va == null && vb == null) return a.coin.localeCompare(b.coin);
    if (va == null) return 1;
    if (vb == null) return -1;
    if (typeof va === "string" && typeof vb === "string") {
      return sortDir * va.localeCompare(vb);
    }
    const diff = Number(va) - Number(vb);
    if (diff !== 0) return sortDir * diff;
    return (b.oiUsd ?? 0) - (a.oiUsd ?? 0);
  });
}

/** Format decimal funding rate (`0.0001` -> `+0.0100%` for 8h, `0.1095` -> `+10.95%` for annualized), avoiding `-0.0000%`. */
export function formatDecimalFunding(rate: number | null | undefined, unit: "8h" | "ann" = "8h"): string {
  if (rate == null || !Number.isFinite(rate)) return "—";
  const pctVal = rate * 100;
  const dp = unit === "ann" ? 2 : 4;
  const eps = 0.5 * 10 ** -dp;
  if (Math.abs(pctVal) < eps) return `${(0).toFixed(dp)}%`;
  return `${pctVal > 0 ? "+" : "−"}${Math.abs(pctVal).toFixed(dp)}%`;
}

/** Direction class matching `formatDecimalFunding` so values rounding to `0.0000%` render neutral, never red. */
export function fundingDir(rate: number | null | undefined, unit: "8h" | "ann" = "8h"): string {
  if (rate == null || !Number.isFinite(rate)) return "";
  const pctVal = rate * 100;
  const dp = unit === "ann" ? 2 : 4;
  if (Math.abs(pctVal) < 0.5 * 10 ** -dp) return "";
  return dir(pctVal);
}

/** Format unsigned decimal funding spread (`0.0003` -> `0.0300%` for 8h, `0.0003 * 1095` -> `32.85%` for annualized). */
export function formatFundingSpread(spread8h: number | null | undefined, unit: "8h" | "ann" = "8h"): string {
  if (spread8h == null || !Number.isFinite(spread8h)) return "—";
  const scaled = unit === "ann" ? spread8h * 3 * 365 : spread8h;
  const dp = unit === "ann" ? 2 : 4;
  return `${(scaled * 100).toFixed(dp)}%`;
}

/** Format 24h liquidation summary (`$12.4M`, with Long/Short detail in tooltip). */
export function formatAggregateLiq(row: Pick<CryptoAggregateRow, "liqTotal24hUsd" | "liqLong24hUsd" | "liqShort24hUsd">): {
  text: string;
  title?: string;
} {
  if (row.liqTotal24hUsd == null || !Number.isFinite(row.liqTotal24hUsd)) {
    return { text: "—" };
  }
  const longStr = row.liqLong24hUsd != null ? `$${compact(row.liqLong24hUsd)}` : "—";
  const shortStr = row.liqShort24hUsd != null ? `$${compact(row.liqShort24hUsd)}` : "—";
  return {
    text: `$${compact(row.liqTotal24hUsd)}`,
    title: `${t("Long")}: ${longStr} · ${t("Short")}: ${shortStr}`,
  };
}

export function venueDisplayName(venueId: string): string {
  const low = venueId.trim().toLowerCase();
  return VENUE_LABELS[low] ?? venueId;
}

export function venueDisplayLabel(venueRow: Pick<CryptoAggregateVenueRow, "venueId" | "venueName">): string {
  const backendName = venueRow.venueName?.trim();
  return backendName || venueDisplayName(venueRow.venueId);
}

export function collisionReasonLabel(reason: string | null | undefined): string {
  const raw = (reason ?? "").trim();
  if (!raw || raw === "ticker_collision") {
    return t("Price mismatch across exchanges");
  }
  if (raw === "ticker_collision_no_reference") {
    return t("Price mismatch with no reference price");
  }
  return raw;
}

function qualifyVenueSymbol(
  venueId: string,
  rawSymbol: string | null | undefined,
): { full: string; display: string } | null {
  const trimmed = rawSymbol?.trim();
  if (!trimmed) return null;
  const prefix = `${venueId}:`;
  if (trimmed.toLowerCase().startsWith(prefix.toLowerCase())) {
    return { full: trimmed, display: trimmed.slice(prefix.length) };
  }
  return { full: `${venueId}:${trimmed}`, display: trimmed };
}

/** Build a `BoardInstrument` target for opening a `perp:all` coin's default (highest-OI) exchange perpetual in Chart. */
export function aggregateDefaultChartTarget(row: CryptoAggregateRow): BoardInstrument | null {
  const bestVenue = row.venues?.find(v => v.instrumentId && v.instrumentId === row.defaultInstrumentId)
    ?? row.venues?.[0]
    ?? null;
  const targetId = row.defaultInstrumentId || bestVenue?.instrumentId || null;
  const venueId = bestVenue?.venueId || "";
  const qualified = venueId ? qualifyVenueSymbol(venueId, bestVenue?.symbol) : null;
  if (!targetId && !qualified) return null;
  return {
    instrumentId: targetId,
    symbol: qualified?.full,
    code: qualified?.full ?? row.coin,
    name: qualified?.display ?? row.coin,
    market: "CR",
    venue: venueId || undefined,
    kind: "perp",
    marketType: "swap",
    crypto: true,
    ccy: "USD",
    dp: 2,
    last: row.refPrice ?? null,
    pct: row.change24hPct ?? null,
  };
}

/** Build a `BoardInstrument` target for opening a specific exchange's perpetual row from the coin breakdown drawer. */
export function aggregateVenueChartTarget(
  row: CryptoAggregateRow,
  venueRow: CryptoAggregateVenueRow,
): BoardInstrument | null {
  const venueId = venueRow.venueId;
  const targetId = venueRow.instrumentId ?? null;
  const qualified = qualifyVenueSymbol(venueId, venueRow.symbol);
  if (!targetId && !qualified) return null;
  return {
    instrumentId: targetId,
    symbol: qualified?.full,
    code: qualified?.full ?? row.coin,
    name: qualified?.display ?? row.coin,
    market: "CR",
    venue: venueId,
    kind: "perp",
    marketType: "swap",
    crypto: true,
    ccy: "USD",
    dp: 2,
    last: row.refPrice ?? null,
    pct: row.change24hPct ?? null,
  };
}

/** Sum total 24h liquidations across aggregate rows when at least one row has honest 24h liquidation coverage. */
export function sumAggregateLiq24h(rows: readonly CryptoAggregateRow[]): number | null {
  let total = 0;
  let count = 0;
  for (const r of rows) {
    if (r.liqTotal24hUsd != null && Number.isFinite(r.liqTotal24hUsd)) {
      total += r.liqTotal24hUsd;
      count += 1;
    }
  }
  return count > 0 ? total : null;
}

export function formatOiToTurnover(row: Pick<CryptoAggregateRow, "oiToTurnover" | "oiToMarketCap">): {
  text: string;
  mcapText: string | null;
  title?: string;
} {
  const ratio = row.oiToTurnover;
  const mcapRatio = row.oiToMarketCap;
  const text = ratio != null && Number.isFinite(ratio) ? num(ratio, 2) : "—";
  const mcapText = mcapRatio != null && Number.isFinite(mcapRatio) ? `${(mcapRatio * 100).toFixed(1)}%` : null;
  const title = mcapText ? `${t("OI / Vol")}: ${text} · ${t("OI / MCap")}: ${mcapText}` : undefined;
  return { text, mcapText, title };
}

export function formatRefPrice(px: number | null | undefined): string {
  return px == null || !Number.isFinite(px) ? "—" : fmtPrice(px, 2);
}

export function formatBasisPct(basis: number | null | undefined): { text: string; cls: string } {
  if (basis == null || !Number.isFinite(basis)) return { text: "—", cls: "" };
  return {
    text: `${basis > 0 ? "+" : basis < 0 ? "−" : ""}${Math.abs(basis).toFixed(4)}%`,
    cls: dir(basis),
  };
}

export function formatSharePct(share: number | null | undefined): string {
  if (share == null || !Number.isFinite(share)) return "";
  return `${(share * 100).toFixed(1)}%`;
}

export function formatChangePct(v: number | null | undefined): string {
  return pct(v);
}
