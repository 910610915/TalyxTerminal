/* Pure helpers for Watchlists: section CRUD, targeted add + duplicate checks, drag-and-drop reordering,
   single-item removal payload, delete confirmation copy, label dedupe, and perfFill race guards. */
import type {
  ContractTypes,
  Instrument,
  WatchlistRecord,
  WatchlistSection,
  WatchlistSectionInput,
} from "../../public/ts/types";
import {
  addWatchlistSection as addSharedWatchlistSection,
  deleteWatchlistSection,
  findExistingInstrumentSection,
  hasNamedSections,
  moveInstrumentByDrop as moveSharedInstrumentByDrop,
  nextSectionId,
  normalizeWatchlistSections,
  renameWatchlistSection as renameSharedWatchlistSection,
  resolveDefaultAddSectionId,
  shouldShowEmptyWatchlist,
} from "../../public/ts/watchlist";
import { t } from "../i18n";
import { resolveInstLabels } from "./cells";
import type { RowDropTarget } from "./QuoteTable";
import type { BoardInstrument, MarketCode } from "./types";

type WatchlistWriteOp = ContractTypes["write_watchlist"]["input"]["operation"];

/** Build the single-instrument immediate remove operation (User Rule 2: no confirmation dialog). */
export function buildRemoveWatchlistItemOp(
  watchlistId: string,
  revision: number,
  row: Pick<BoardInstrument, "instrumentId" | "symbol" | "code">,
): WatchlistWriteOp {
  const target = row.instrumentId || row.symbol || row.code;
  return {
    op: "update",
    watchlistId,
    revision,
    remove: [target],
  };
}

/** Build the delete-watchlist confirmation prompt explicitly showing name, instrument count, and global cross-workspace impact. */
export function formatDeleteWatchlistConfirm(name: string, count: number): string {
  if (count === 1) {
    return t("Delete \"{name}\" (1 instrument)? This watchlist is shared across all workspaces; deleting it will also affect linked alerts and cannot be undone.", { name });
  }
  return t("Delete \"{name}\" ({count} instruments)? This watchlist is shared across all workspaces; deleting it will also affect linked alerts and cannot be undone.", { name, count });
}

/** Resolve watchlist row display labels, preventing duplicate "BTCUSDT BTCUSDT" when name matches code. */
export function resolveWatchlistRowLabels(r: Pick<BoardInstrument, "name" | "code" | "sym" | "crypto" | "noCode" | "market" | "venue">) {
  return resolveInstLabels(r);
}

/** Resolve watchlist row currency, respecting crypto quote / instrument currency (e.g. USD/CNY Taiwan ETFs) before market fallback. */
export function resolveWatchlistCurrency(
  inst: Pick<Instrument, "quote" | "currency">,
  mkt: MarketCode,
  metricCcy?: string | null,
): string {
  const explicit = inst.quote?.trim() || inst.currency?.trim() || metricCcy?.trim();
  if (explicit) return explicit;
  return mkt === "CN" ? "CNY" : mkt === "HK" ? "HKD" : mkt === "TW" ? "TWD" : "USD";
}

/** Decide whether an incoming perfFill response still belongs to the active list and view. */
export function shouldApplyPerfFillResponse(params: {
  requestSeq: number;
  currentSeq: number;
  requestListId: string;
  activeListId: string | null;
  activeListCount: number;
  activeView: string;
}): boolean {
  if (params.requestSeq !== params.currentSeq) return false;
  if (!params.activeListId || params.activeListId !== params.requestListId) return false;
  if (params.activeListCount === 0) return false;
  if (params.activeView !== "Performance") return false;
  return true;
}

/** Compute responsive widths for Watchlists columns so Chg % and row quick-remove never clip at half-screen (<= 1149px). */
export function watchlistColumnWidths(tableWidth: number, narrow: boolean): {
  nameW: number;
  sparkW: number;
  sparkSvgW: number;
  lastW: number;
  pctW: number;
  removeW: number;
} {
  if (tableWidth < 560) {
    return { nameW: 156, sparkW: 64, sparkSvgW: 44, lastW: 80, pctW: 76, removeW: 32 };
  }
  if (narrow) {
    return { nameW: 188, sparkW: 84, sparkSvgW: 62, lastW: 86, pctW: 82, removeW: 32 };
  }
  return { nameW: 248, sparkW: 116, sparkSvgW: 92, lastW: 96, pctW: 92, removeW: 32 };
}

export {
  deleteWatchlistSection,
  findExistingInstrumentSection,
  hasNamedSections,
  nextSectionId,
  normalizeWatchlistSections,
  resolveDefaultAddSectionId,
  shouldShowEmptyWatchlist,
};

/** Convert WatchlistSection records into the write_watchlist op="update" sections payload. */
export function sectionsToInput(sections: readonly WatchlistSection[]): WatchlistSectionInput[] {
  return sections.map(sec => ({
    id: sec.id,
    name: sec.name,
    members: sec.members.map(m => ({ instrument: m.instrument })),
  }));
}

/** Build a watchlist rename update operation. */
export function buildRenameWatchlistOp(
  watchlistId: string,
  revision: number,
  name: string,
): WatchlistWriteOp {
  return {
    op: "update",
    watchlistId,
    revision,
    name: name.trim(),
  };
}

/** Build a sections replacement update operation (section CRUD, reorder, cross-section drag). */
export function buildUpdateSectionsOp(
  watchlistId: string,
  revision: number,
  sections: readonly WatchlistSection[],
): WatchlistWriteOp {
  return {
    op: "update",
    watchlistId,
    revision,
    sections: sectionsToInput(sections),
  };
}

/** Localize built-in default watchlist/section names for display without mutating stored raw names. */
export function localizeWatchlistName(name: string): string {
  if (name === "Watchlist") return t("Watchlist");
  if (name === "Crypto") return t("Crypto");
  if (name === "Stocks") return t("Stocks");
  return name;
}

/** Display label for a watchlist section header (unnamed sections display as localized "Watchlist"). */
export function watchlistSectionDisplayName(name: string): string {
  return name ? localizeWatchlistName(name) : t("Watchlist");
}

/** Create a new named section. If the list only contains a single empty unnamed placeholder, name it directly. */
export function addWatchlistSection(
  sections: readonly WatchlistSection[],
  rawName: string,
  displayName: (name: string) => string = watchlistSectionDisplayName,
): { ok: true; sections: WatchlistSection[]; createdId: string } | { ok: false; reason: "empty" | "duplicate" } {
  return addSharedWatchlistSection(sections, rawName, displayName);
}

/** Rename an existing section by id, rejecting empty or duplicate raw/display names. */
export function renameWatchlistSection(
  sections: readonly WatchlistSection[],
  sectionId: string,
  rawName: string,
  displayName: (name: string) => string = watchlistSectionDisplayName,
): { ok: true; sections: WatchlistSection[]; changed: boolean } | { ok: false; reason: "empty" | "duplicate" | "not_found" } {
  return renameSharedWatchlistSection(sections, sectionId, rawName, displayName);
}

/** Build the write_watchlist update operation to add an instrument/symbol to a target section, with duplicate detection. */
export function buildAddWatchlistItemOp(
  list: Pick<WatchlistRecord, "id" | "revision" | "sections">,
  target: { instrument?: Instrument; symbol?: string },
  targetSectionId: string | null,
): { ok: true; operation: WatchlistWriteOp } | { ok: false; reason: "duplicate"; existingSection: WatchlistSection } {
  if (target.instrument) {
    const existingSection = findExistingInstrumentSection(list.sections, target.instrument.instrumentId);
    if (existingSection) {
      return { ok: false, reason: "duplicate", existingSection };
    }
  }
  const targetSection = (targetSectionId ? list.sections.find(s => s.id === targetSectionId) : null) ?? list.sections[0] ?? null;
  if (target.instrument && targetSection) {
    const sameNameCount = list.sections.filter(s => s.name === targetSection.name).length;
    if (sameNameCount > 1) {
      const nextSections = list.sections.map(s => (
        s.id === targetSection.id
          ? { ...s, members: [...s.members, { instrument: target.instrument! }] }
          : { ...s, members: [...s.members] }
      ));
      return { ok: true, operation: buildUpdateSectionsOp(list.id, list.revision, nextSections) };
    }
  }
  const item = {
    ...(target.instrument ? { instrument: target.instrument } : { symbol: target.symbol }),
    ...(targetSection ? { section: targetSection.name } : {}),
  };
  return {
    ok: true,
    operation: {
      op: "update",
      watchlistId: list.id,
      revision: list.revision,
      add: [item],
    },
  };
}

/** Apply a row drag-and-drop move (same-section reorder or cross-section move, including into empty sections).
    When visibleOrderBySectionId is supplied (active column sort), first materializes the visible order so the
    dropped row lands exactly where placed after clearing column sort. */
export function moveInstrumentByDrop(
  sections: readonly WatchlistSection[],
  drop: RowDropTarget,
  visibleOrderBySectionId?: Readonly<Record<string, readonly string[]>>,
): { sections: WatchlistSection[]; changed: boolean } {
  return moveSharedInstrumentByDrop(
    sections,
    {
      sourceInstrumentId: drop.sourceKey,
      targetSectionId: drop.targetGroupId,
      targetInstrumentId: drop.targetRowKey,
      placement: drop.placement,
    },
    visibleOrderBySectionId,
  );
}
