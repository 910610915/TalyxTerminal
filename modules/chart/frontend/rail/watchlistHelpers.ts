/* Pure helpers for Chart's Watchlist panel: section CRUD without dropping symbols, empty-section visibility,
   targeted symbol addition with duplicate & 200-symbol cap checks, per-section column sorting (missing values last),
   native drag-and-drop reordering & cross-section moves, and delete-list confirmation copy. */
import type { Instrument } from "@talyx/vocab";
import {
  addWatchlistSection,
  deleteWatchlistSection,
  findExistingInstrumentSection,
  hasNamedSections,
  isEmptyUnnamedSection,
  moveInstrumentByDrop,
  nextSectionId,
  normalizeWatchlistSections,
  renameWatchlistSection,
  resolveDefaultAddSectionId,
  shouldShowEmptyWatchlist,
  type WatchlistDropPlacement,
  type WatchlistDropSpec,
} from "../../../market/public/ts/watchlist";
import { t } from "../i18n";
import type { Section, Watchlist } from "../wire";

export type WatchlistSortKey = "symbol" | "last" | "change" | "changePercent";
export interface WatchlistSort {
  key: WatchlistSortKey;
  /** 1 = ascending, -1 = descending. */
  dir: 1 | -1;
}

export type DropPlacement = WatchlistDropPlacement;
export type WatchlistDropTarget = WatchlistDropSpec;

export {
  addWatchlistSection,
  deleteWatchlistSection,
  findExistingInstrumentSection,
  hasNamedSections,
  moveInstrumentByDrop,
  nextSectionId,
  normalizeWatchlistSections,
  renameWatchlistSection,
  resolveDefaultAddSectionId,
  shouldShowEmptyWatchlist,
};

export interface QuoteLike {
  quote?: {
    last?: string | null;
    price?: string | null;
    change?: string | null;
    changePercent?: string | null;
  } | null;
  problem?: { message: string } | null;
}

export type AddWatchlistPlan =
  | { status: "add"; sections: Section[]; sectionId: string; sectionName: string }
  | { status: "duplicate"; existingSection: Section; message: string }
  | { status: "limit_reached"; limit: number; message: string };

/** Plan adding an instrument to a watchlist section, enforcing duplicate detection and the Chart rail member cap. */
export function planAddToWatchlist(
  list: Pick<Watchlist, "sections">,
  instrument: Instrument,
  targetSectionId: string | null | undefined,
  maxMembers: number,
): AddWatchlistPlan {
  const existingSection = findExistingInstrumentSection(list.sections, instrument.instrumentId);
  if (existingSection) {
    const symbol = instrument.displaySymbol || instrument.symbol;
    const sectionName = existingSection.name.trim();
    return {
      status: "duplicate",
      existingSection,
      message: sectionName
        ? t("{symbol} is already in {section}", { symbol, section: sectionName })
        : t("{symbol} is already in this watchlist", { symbol }),
    };
  }
  const total = list.sections.reduce((sum, section) => sum + section.members.length, 0);
  if (total >= maxMembers) {
    return {
      status: "limit_reached",
      limit: maxMembers,
      message: t("Chart watchlist shows up to {limit} symbols; manage larger lists in Market.", { limit: maxMembers }),
    };
  }
  if (!list.sections.length) {
    const created: Section = { id: nextSectionId([]), name: "", members: [{ instrument }] };
    return { status: "add", sections: [created], sectionId: created.id, sectionName: created.name };
  }
  const fallback = list.sections.find(section => !isEmptyUnnamedSection(section)) ?? list.sections[0];
  const target = (targetSectionId ? list.sections.find(section => section.id === targetSectionId) : null) ?? fallback;
  const nextSections = normalizeWatchlistSections(list.sections.map(section => (
    section.id === target.id
      ? { ...section, members: [...section.members, { instrument }] }
      : { ...section, members: [...section.members] }
  )));
  return { status: "add", sections: nextSections, sectionId: target.id, sectionName: target.name };
}

/** Cycle column sort: Symbol goes asc -> desc -> custom; numeric columns go desc -> asc -> custom. */
export function nextWatchlistSort(current: WatchlistSort | null, key: WatchlistSortKey): WatchlistSort | null {
  const firstDir: 1 | -1 = key === "symbol" ? 1 : -1;
  if (current?.key !== key) return { key, dir: firstDir };
  if (current.dir === firstDir) return { key, dir: (firstDir === 1 ? -1 : 1) as 1 | -1 };
  return null;
}

/** Parse a quote decimal string into a finite number, or null when missing / non-numeric. */
export function parseQuoteNumber(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  const text = value.trim();
  if (!text) return null;
  const parsed = Number(text);
  return Number.isFinite(parsed) ? parsed : null;
}

function numericSortValue(row: QuoteLike | undefined, key: Exclude<WatchlistSortKey, "symbol">): number | null {
  const quote = row?.quote;
  if (!quote) return null;
  if (key === "last") return parseQuoteNumber(quote.last ?? quote.price);
  if (key === "change") return parseQuoteNumber(quote.change);
  return parseQuoteNumber(quote.changePercent);
}

/** Sort one section's members according to `sort`, keeping missing/empty values at the bottom regardless of direction. */
export function sortSectionMembers<M extends { instrument: Instrument }>(
  members: readonly M[],
  quotes: Readonly<Record<string, QuoteLike | undefined>>,
  sort: WatchlistSort | null,
): M[] {
  if (!sort) return [...members];
  return members.slice().sort((a, b) => {
    if (sort.key === "symbol") {
      const sa = (a.instrument.displaySymbol || a.instrument.symbol || "").trim();
      const sb = (b.instrument.displaySymbol || b.instrument.symbol || "").trim();
      if (!sa && !sb) return 0;
      if (!sa) return 1;
      if (!sb) return -1;
      return sa.localeCompare(sb, undefined, { sensitivity: "base" }) * sort.dir;
    }
    const va = numericSortValue(quotes[a.instrument.instrumentId], sort.key);
    const vb = numericSortValue(quotes[b.instrument.instrumentId], sort.key);
    if (va === null && vb === null) return 0;
    if (va === null) return 1;
    if (vb === null) return -1;
    return (va - vb) * sort.dir;
  });
}

/** Build the delete-watchlist confirmation prompt explicitly showing name, instrument count, and linked alert count. */
export function formatDeleteWatchlistConfirm(name: string, count: number, alertCount = 0): string {
  const base = count === 1
    ? t("Delete \"{name}\" (1 instrument)? This removes the watchlist and cannot be undone.", { name })
    : t("Delete \"{name}\" ({count} instruments)? This removes the watchlist and cannot be undone.", { name, count });
  if (alertCount <= 0) return base;
  if (alertCount === 1) {
    return t("{base} 1 linked alert in this workspace will be paused.", { base });
  }
  return t("{base} {alerts} linked alerts in this workspace will be paused.", { base, alerts: alertCount });
}
