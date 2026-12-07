/* Pure helpers for Watchlists: section CRUD, targeted add + duplicate checks, drag-and-drop reordering,
   single-item removal payload, delete confirmation copy, label dedupe, and perfFill race guards. */
import type {
  ContractTypes,
  Instrument,
  WatchlistRecord,
  WatchlistSection,
  WatchlistSectionInput,
} from "../../public/ts/types";
import { t } from "../i18n";
import { resolveInstLabels } from "./cells";
import type { RowDropTarget } from "./QuoteTable";
import type { BoardInstrument } from "./types";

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

/** Build the delete-watchlist confirmation prompt explicitly showing name and instrument count (User Rule 2). */
export function formatDeleteWatchlistConfirm(name: string, count: number): string {
  if (count === 1) {
    return t("Delete \"{name}\" (1 instrument)? This removes the watchlist and cannot be undone.", { name });
  }
  return t("Delete \"{name}\" ({count} instruments)? This removes the watchlist and cannot be undone.", { name, count });
}

/** Resolve watchlist row display labels, preventing duplicate "BTCUSDT BTCUSDT" when name matches code. */
export function resolveWatchlistRowLabels(r: Pick<BoardInstrument, "name" | "code" | "sym" | "crypto" | "noCode" | "market" | "venue">) {
  return resolveInstLabels(r);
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

/** Return true when at least one section has a non-empty user-visible name. */
export function hasNamedSections(sections: readonly WatchlistSection[]): boolean {
  return sections.some(s => s.name.trim().length > 0);
}

/** Show the empty-list placeholder only when there are zero members AND no named sections to display. */
export function shouldShowEmptyWatchlist(sections: readonly WatchlistSection[]): boolean {
  const totalMembers = sections.reduce((acc, s) => acc + s.members.length, 0);
  return totalMembers === 0 && !hasNamedSections(sections);
}

/** Allocate the lowest unused s1, s2, ... section id. */
export function nextSectionId(sections: readonly Pick<WatchlistSection, "id">[]): string {
  const taken = new Set(sections.map(s => s.id));
  for (let i = 1; i <= sections.length + 1; i += 1) {
    const candidate = `s${i}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `s${sections.length + 2}`;
}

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

function sectionNameConflicts(
  existingName: string,
  candidateName: string,
  displayName: (name: string) => string,
): boolean {
  const existingRaw = existingName.trim().toLowerCase();
  const existingShown = displayName(existingName).trim().toLowerCase();
  const candRaw = candidateName.trim().toLowerCase();
  const candShown = displayName(candidateName).trim().toLowerCase();
  if (existingRaw && (existingRaw === candRaw || existingRaw === candShown)) return true;
  if (existingShown && (existingShown === candRaw || existingShown === candShown)) return true;
  return false;
}

/** Drop a redundant leading empty unnamed section when other named sections exist. */
function pruneLeadingEmptyUnnamed(sections: WatchlistSection[]): WatchlistSection[] {
  if (
    sections.length > 1
    && sections[0].name.trim() === ""
    && sections[0].members.length === 0
    && sections.slice(1).some(s => s.name.trim().length > 0)
  ) {
    return sections.slice(1);
  }
  return sections;
}

/** Create a new named section. If the list only contains a single empty unnamed placeholder, name it directly. */
export function addWatchlistSection(
  sections: readonly WatchlistSection[],
  rawName: string,
  displayName: (name: string) => string = watchlistSectionDisplayName,
): { ok: true; sections: WatchlistSection[]; createdId: string } | { ok: false; reason: "empty" | "duplicate" } {
  const name = rawName.trim();
  if (!name) return { ok: false, reason: "empty" };
  if (sections.length === 1 && sections[0].name.trim() === "" && sections[0].members.length === 0) {
    const renamed: WatchlistSection = { ...sections[0], name, members: [] };
    return { ok: true, sections: [renamed], createdId: renamed.id };
  }
  if (sections.some(s => sectionNameConflicts(s.name, name, displayName))) {
    return { ok: false, reason: "duplicate" };
  }
  const created: WatchlistSection = { id: nextSectionId(sections), name, members: [] };
  return {
    ok: true,
    sections: [...sections.map(s => ({ ...s, members: [...s.members] })), created],
    createdId: created.id,
  };
}

/** Rename an existing section by id, rejecting empty or duplicate raw/display names. */
export function renameWatchlistSection(
  sections: readonly WatchlistSection[],
  sectionId: string,
  rawName: string,
  displayName: (name: string) => string = watchlistSectionDisplayName,
): { ok: true; sections: WatchlistSection[]; changed: boolean } | { ok: false; reason: "empty" | "duplicate" | "not_found" } {
  const idx = sections.findIndex(s => s.id === sectionId);
  if (idx < 0) return { ok: false, reason: "not_found" };
  const name = rawName.trim();
  if (!name) return { ok: false, reason: "empty" };
  if (sections[idx].name === name) {
    return { ok: true, sections: sections.map(s => ({ ...s, members: [...s.members] })), changed: false };
  }
  if (sections.some((s, i) => i !== idx && sectionNameConflicts(s.name, name, displayName))) {
    return { ok: false, reason: "duplicate" };
  }
  return {
    ok: true,
    sections: sections.map((s, i) => (i === idx ? { ...s, name, members: [...s.members] } : { ...s, members: [...s.members] })),
    changed: true,
  };
}

/** Delete a section without ever dropping user instruments (TradingView-safe):
    - Single section: clears its name back to an unsectioned list.
    - Multiple sections, empty target: removes the section.
    - Multiple sections, non-empty target at idx > 0: merges members onto the end of the previous section.
    - Multiple sections, non-empty target at idx === 0: clears its name so members stay at the top ungrouped.
    If another named section exists and sections[0] ends up as an empty unnamed section, prune that empty section. */
export function deleteWatchlistSection(
  sections: readonly WatchlistSection[],
  sectionId: string,
): { sections: WatchlistSection[]; changed: boolean } {
  const idx = sections.findIndex(s => s.id === sectionId);
  if (idx < 0) {
    return { sections: sections.map(s => ({ ...s, members: [...s.members] })), changed: false };
  }
  const target = sections[idx];
  if (sections.length === 1) {
    if (target.name === "") {
      return { sections: [{ ...target, members: [...target.members] }], changed: false };
    }
    return { sections: [{ ...target, name: "", members: [...target.members] }], changed: true };
  }
  if (target.members.length === 0) {
    return {
      sections: pruneLeadingEmptyUnnamed(
        sections.filter((_, i) => i !== idx).map(s => ({ ...s, members: [...s.members] })),
      ),
      changed: true,
    };
  }
  if (idx > 0) {
    const out: WatchlistSection[] = [];
    for (let i = 0; i < sections.length; i += 1) {
      if (i === idx - 1) {
        out.push({ ...sections[i], members: [...sections[i].members, ...target.members] });
      } else if (i !== idx) {
        out.push({ ...sections[i], members: [...sections[i].members] });
      }
    }
    return { sections: pruneLeadingEmptyUnnamed(out), changed: true };
  }
  if (target.name === "") {
    return { sections: sections.map(s => ({ ...s, members: [...s.members] })), changed: false };
  }
  return {
    sections: pruneLeadingEmptyUnnamed(
      sections.map((s, i) => (i === 0 ? { ...s, name: "", members: [...s.members] } : { ...s, members: [...s.members] })),
    ),
    changed: true,
  };
}

/** Pick the default section for top-bar "+ Add": the selected instrument's section, else the first section. */
export function resolveDefaultAddSectionId(
  sections: readonly WatchlistSection[],
  selectedInstrumentId: string | null,
): string | null {
  if (selectedInstrumentId) {
    const found = sections.find(s => s.members.some(m => m.instrument.instrumentId === selectedInstrumentId));
    if (found) return found.id;
  }
  return sections[0]?.id ?? null;
}

/** Find which section already holds an instrument, or null if absent. */
export function findExistingInstrumentSection(
  sections: readonly WatchlistSection[],
  instrumentId: string,
): WatchlistSection | null {
  return sections.find(s => s.members.some(m => m.instrument.instrumentId === instrumentId)) ?? null;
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
  const cloneOriginal = () => sections.map(s => ({ ...s, members: [...s.members] }));
  if (drop.placement !== "into" && drop.targetRowKey === drop.sourceKey) {
    return { sections: cloneOriginal(), changed: false };
  }
  const baseSections: WatchlistSection[] = sections.map(sec => {
    const order = visibleOrderBySectionId?.[sec.id];
    if (!order?.length) return { ...sec, members: [...sec.members] };
    const rank = new Map(order.map((id, idx) => [id, idx]));
    const sortedMembers = sec.members.slice().sort((a, b) => {
      const ra = rank.get(a.instrument.instrumentId) ?? Number.MAX_SAFE_INTEGER;
      const rb = rank.get(b.instrument.instrumentId) ?? Number.MAX_SAFE_INTEGER;
      return ra - rb;
    });
    return { ...sec, members: sortedMembers };
  });

  let srcSecIdx = -1;
  let srcMemIdx = -1;
  for (let i = 0; i < baseSections.length; i += 1) {
    const idx = baseSections[i].members.findIndex(m => m.instrument.instrumentId === drop.sourceKey);
    if (idx >= 0) {
      srcSecIdx = i;
      srcMemIdx = idx;
      break;
    }
  }
  const dstSecIdx = baseSections.findIndex(s => s.id === drop.targetGroupId);
  if (srcSecIdx < 0 || dstSecIdx < 0) {
    return { sections: cloneOriginal(), changed: false };
  }

  const [moved] = baseSections[srcSecIdx].members.splice(srcMemIdx, 1);
  const dstMembers = baseSections[dstSecIdx].members;
  if (drop.placement === "into" || drop.targetRowKey === null) {
    dstMembers.push(moved);
  } else {
    const dstMemIdx = dstMembers.findIndex(m => m.instrument.instrumentId === drop.targetRowKey);
    if (dstMemIdx < 0) {
      dstMembers.push(moved);
    } else {
      const insertAt = drop.placement === "before" ? dstMemIdx : dstMemIdx + 1;
      dstMembers.splice(insertAt, 0, moved);
    }
  }

  const finalSections = pruneLeadingEmptyUnnamed(baseSections);
  const changed = finalSections.length !== sections.length || finalSections.some((sec, i) => {
    const orig = sections[i];
    if (!orig || sec.id !== orig.id || sec.members.length !== orig.members.length) return true;
    return sec.members.some((m, j) => m.instrument.instrumentId !== orig.members[j].instrument.instrumentId);
  });
  return { sections: finalSections, changed };
}
