/* Pure helpers for Chart's Watchlist panel: section CRUD without dropping symbols, empty-section visibility,
   targeted symbol addition with duplicate & 200-symbol cap checks, per-section column sorting (missing values last),
   native drag-and-drop reordering & cross-section moves, and delete-list confirmation copy. */
import type { Instrument } from "@talyx/vocab";
import { t } from "../i18n";
import type { Section, Watchlist } from "../wire";

export type WatchlistSortKey = "symbol" | "last" | "change" | "changePercent";
export interface WatchlistSort {
  key: WatchlistSortKey;
  /** 1 = ascending, -1 = descending. */
  dir: 1 | -1;
}

export type DropPlacement = "before" | "after" | "into";
export interface WatchlistDropTarget {
  sourceInstrumentId: string;
  targetSectionId: string;
  targetInstrumentId: string | null;
  placement: DropPlacement;
}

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

/** Return true when at least one section has a non-empty user-visible name. */
export function hasNamedSections(sections: readonly Section[]): boolean {
  return sections.some(section => section.name.trim().length > 0);
}

/** True when a section is an empty unnamed placeholder hidden alongside other named sections. */
function isEmptyUnnamedSection(section: Section): boolean {
  return section.name.trim() === "" && section.members.length === 0;
}

/** Drop an empty unnamed leading section when other named sections exist (aligned with Market watchlists). */
export function normalizeWatchlistSections(sections: readonly Section[]): Section[] {
  const cloned = sections.map(section => ({ ...section, members: [...section.members] }));
  if (cloned.length > 1 && isEmptyUnnamedSection(cloned[0]) && hasNamedSections(cloned.slice(1))) {
    return cloned.slice(1);
  }
  return cloned;
}

/** Show the empty-list placeholder only when there are zero members AND no named sections to display. */
export function shouldShowEmptyWatchlist(sections: readonly Section[]): boolean {
  const totalMembers = sections.reduce((sum, section) => sum + section.members.length, 0);
  return totalMembers === 0 && !hasNamedSections(sections);
}

/** Allocate the lowest unused s1, s2, ... section id. */
export function nextSectionId(sections: readonly Pick<Section, "id">[]): string {
  const taken = new Set(sections.map(section => section.id));
  for (let i = 1; i <= sections.length + 1; i += 1) {
    const candidate = `s${i}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `s${sections.length + 2}`;
}

/** Create a new named section. If the list only contains a single empty unnamed placeholder, name it directly
    so no ghost empty unnamed section is left behind. */
export function addWatchlistSection(
  sections: readonly Section[],
  rawName: string,
): { ok: true; sections: Section[]; createdId: string } | { ok: false; reason: "empty" | "duplicate" } {
  const name = rawName.trim();
  if (!name) return { ok: false, reason: "empty" };
  const key = name.toLowerCase();
  if (sections.some(section => section.name.trim().toLowerCase() === key)) {
    return { ok: false, reason: "duplicate" };
  }
  if (sections.length === 1 && sections[0].name.trim() === "" && sections[0].members.length === 0) {
    const renamed: Section = { ...sections[0], name, members: [] };
    return { ok: true, sections: [renamed], createdId: renamed.id };
  }
  const created: Section = { id: nextSectionId(sections), name, members: [] };
  return {
    ok: true,
    sections: normalizeWatchlistSections([...sections, created]),
    createdId: created.id,
  };
}

/** Rename an existing section by id, rejecting empty or case-insensitive duplicate names. */
export function renameWatchlistSection(
  sections: readonly Section[],
  sectionId: string,
  rawName: string,
): { ok: true; sections: Section[]; changed: boolean } | { ok: false; reason: "empty" | "duplicate" | "not_found" } {
  const idx = sections.findIndex(section => section.id === sectionId);
  if (idx < 0) return { ok: false, reason: "not_found" };
  const name = rawName.trim();
  if (!name) return { ok: false, reason: "empty" };
  if (sections[idx].name === name) {
    return { ok: true, sections: sections.map(section => ({ ...section, members: [...section.members] })), changed: false };
  }
  const key = name.toLowerCase();
  if (sections.some((section, i) => i !== idx && section.name.trim().toLowerCase() === key)) {
    return { ok: false, reason: "duplicate" };
  }
  return {
    ok: true,
    sections: sections.map((section, i) => (
      i === idx
        ? { ...section, name, members: [...section.members] }
        : { ...section, members: [...section.members] }
    )),
    changed: true,
  };
}

/** Delete a section without ever dropping user instruments (aligned with Market Watchlists):
    - Single section: clears its name back to an unsectioned list.
    - Multiple sections, empty target: removes the section.
    - Multiple sections, non-empty target at idx > 0: merges members onto the end of the previous section.
    - Multiple sections, non-empty target at idx === 0: clears its name so members stay at the top ungrouped. */
export function deleteWatchlistSection(
  sections: readonly Section[],
  sectionId: string,
): { sections: Section[]; changed: boolean } {
  const idx = sections.findIndex(section => section.id === sectionId);
  if (idx < 0) {
    return { sections: sections.map(section => ({ ...section, members: [...section.members] })), changed: false };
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
      sections: normalizeWatchlistSections(sections.filter((_, i) => i !== idx)),
      changed: true,
    };
  }
  if (idx > 0) {
    const out: Section[] = [];
    for (let i = 0; i < sections.length; i += 1) {
      if (i === idx - 1) {
        out.push({ ...sections[i], members: [...sections[i].members, ...target.members] });
      } else if (i !== idx) {
        out.push({ ...sections[i], members: [...sections[i].members] });
      }
    }
    return { sections: normalizeWatchlistSections(out), changed: true };
  }
  if (target.name === "") {
    return { sections: sections.map(section => ({ ...section, members: [...section.members] })), changed: false };
  }
  return {
    sections: sections.map((section, i) => (
      i === 0
        ? { ...section, name: "", members: [...section.members] }
        : { ...section, members: [...section.members] }
    )),
    changed: true,
  };
}

/** Pick the default section for top-bar "+": the selected/active instrument's section, else the first visible section. */
export function resolveDefaultAddSectionId(
  sections: readonly Section[],
  selectedInstrumentId: string | null,
): string | null {
  if (selectedInstrumentId) {
    const found = sections.find(section => section.members.some(member => member.instrument.instrumentId === selectedInstrumentId));
    if (found) return found.id;
  }
  const visible = sections.find(section => !isEmptyUnnamedSection(section));
  return visible?.id ?? sections[0]?.id ?? null;
}

/** Find which section already holds an instrument, or null if absent. */
export function findExistingInstrumentSection(
  sections: readonly Section[],
  instrumentId: string,
): Section | null {
  return sections.find(section => section.members.some(member => member.instrument.instrumentId === instrumentId)) ?? null;
}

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

/** Apply a row drag-and-drop move (same-section reorder or cross-section move, including into empty sections).
    When visibleOrderBySectionId is supplied (active column sort), first materializes the visible order so the
    dropped row lands exactly where placed after clearing column sort. */
export function moveInstrumentByDrop(
  sections: readonly Section[],
  drop: WatchlistDropTarget,
  visibleOrderBySectionId?: Readonly<Record<string, readonly string[]>>,
): { sections: Section[]; changed: boolean } {
  const cloneOriginal = () => sections.map(section => ({ ...section, members: [...section.members] }));
  if (drop.placement !== "into" && drop.targetInstrumentId === drop.sourceInstrumentId) {
    return { sections: cloneOriginal(), changed: false };
  }
  const baseSections: Section[] = sections.map(section => {
    const order = visibleOrderBySectionId?.[section.id];
    if (!order?.length) return { ...section, members: [...section.members] };
    const rank = new Map(order.map((id, idx) => [id, idx]));
    const sortedMembers = section.members.slice().sort((a, b) => {
      const ra = rank.get(a.instrument.instrumentId) ?? Number.MAX_SAFE_INTEGER;
      const rb = rank.get(b.instrument.instrumentId) ?? Number.MAX_SAFE_INTEGER;
      return ra - rb;
    });
    return { ...section, members: sortedMembers };
  });

  let srcSecIdx = -1;
  let srcMemIdx = -1;
  for (let i = 0; i < baseSections.length; i += 1) {
    const idx = baseSections[i].members.findIndex(member => member.instrument.instrumentId === drop.sourceInstrumentId);
    if (idx >= 0) {
      srcSecIdx = i;
      srcMemIdx = idx;
      break;
    }
  }
  const dstSecIdx = baseSections.findIndex(section => section.id === drop.targetSectionId);
  if (srcSecIdx < 0 || dstSecIdx < 0) {
    return { sections: cloneOriginal(), changed: false };
  }

  const [moved] = baseSections[srcSecIdx].members.splice(srcMemIdx, 1);
  const dstMembers = baseSections[dstSecIdx].members;
  if (drop.placement === "into" || drop.targetInstrumentId === null) {
    dstMembers.push(moved);
  } else {
    const dstMemIdx = dstMembers.findIndex(member => member.instrument.instrumentId === drop.targetInstrumentId);
    if (dstMemIdx < 0) {
      dstMembers.push(moved);
    } else {
      const insertAt = drop.placement === "before" ? dstMemIdx : dstMemIdx + 1;
      dstMembers.splice(insertAt, 0, moved);
    }
  }

  const normalized = normalizeWatchlistSections(baseSections);
  const changed = normalized.length !== sections.length || normalized.some((section, i) => {
    const orig = sections[i];
    if (!orig || section.id !== orig.id || section.members.length !== orig.members.length) return true;
    return section.members.some((member, j) => member.instrument.instrumentId !== orig.members[j].instrument.instrumentId);
  });
  return { sections: normalized, changed };
}

/** Build the delete-watchlist confirmation prompt explicitly showing name and instrument count. */
export function formatDeleteWatchlistConfirm(name: string, count: number): string {
  if (count === 1) {
    return t("Delete \"{name}\" (1 instrument)? This removes the watchlist and cannot be undone.", { name });
  }
  return t("Delete \"{name}\" ({count} instruments)? This removes the watchlist and cannot be undone.", { name, count });
}
