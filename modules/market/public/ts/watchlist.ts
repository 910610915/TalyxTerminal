/* Pure shared watchlist section and ordering operations owned by Market and exported via Market's public TS surface
   so both Market and Chart watchlists share identical section CRUD, normalization, and drag-and-drop semantics. */

export type WatchlistDropPlacement = "before" | "after" | "into";

export interface WatchlistDropSpec {
  sourceInstrumentId: string;
  targetSectionId: string;
  targetInstrumentId: string | null;
  placement: WatchlistDropPlacement;
}

export interface WatchlistMemberLike {
  instrument: { instrumentId: string };
}

export interface WatchlistSectionLike<M extends WatchlistMemberLike = WatchlistMemberLike> {
  id: string;
  name: string;
  members: M[];
}

const identityName = (name: string): string => name;

function cloneSection<S extends WatchlistSectionLike>(section: S): S {
  return { ...section, members: [...section.members] };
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

/** Return true when at least one section has a non-empty user-visible name. */
export function hasNamedSections<S extends WatchlistSectionLike>(sections: readonly S[]): boolean {
  return sections.some(section => section.name.trim().length > 0);
}

/** True when a section is an empty unnamed placeholder hidden alongside other named sections. */
export function isEmptyUnnamedSection<S extends WatchlistSectionLike>(section: S): boolean {
  return section.name.trim() === "" && section.members.length === 0;
}

/** Drop a redundant leading empty unnamed section when other named sections exist. */
export function normalizeWatchlistSections<S extends WatchlistSectionLike>(sections: readonly S[]): S[] {
  const cloned = sections.map(cloneSection);
  if (cloned.length > 1 && isEmptyUnnamedSection(cloned[0]) && hasNamedSections(cloned.slice(1))) {
    return cloned.slice(1);
  }
  return cloned;
}

/** Show the empty-list placeholder only when there are zero members AND no named sections to display. */
export function shouldShowEmptyWatchlist<S extends WatchlistSectionLike>(sections: readonly S[]): boolean {
  const totalMembers = sections.reduce((sum, section) => sum + section.members.length, 0);
  return totalMembers === 0 && !hasNamedSections(sections);
}

/** Allocate the lowest unused s1, s2, ... section id. */
export function nextSectionId(sections: readonly { id: string }[]): string {
  const taken = new Set(sections.map(section => section.id));
  for (let i = 1; i <= sections.length + 1; i += 1) {
    const candidate = `s${i}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `s${sections.length + 2}`;
}

/** Create a new named section. If the list only contains a single empty unnamed placeholder, name it directly
    so no ghost empty unnamed section is left behind. */
export function addWatchlistSection<S extends WatchlistSectionLike>(
  sections: readonly S[],
  rawName: string,
  displayName: (name: string) => string = identityName,
): { ok: true; sections: S[]; createdId: string } | { ok: false; reason: "empty" | "duplicate" } {
  const name = rawName.trim();
  if (!name) return { ok: false, reason: "empty" };
  if (sections.length === 1 && isEmptyUnnamedSection(sections[0])) {
    const renamed = { ...sections[0], name, members: [] } as S;
    return { ok: true, sections: [renamed], createdId: renamed.id };
  }
  if (sections.some(section => sectionNameConflicts(section.name, name, displayName))) {
    return { ok: false, reason: "duplicate" };
  }
  const created = { id: nextSectionId(sections), name, members: [] } as unknown as S;
  return {
    ok: true,
    sections: normalizeWatchlistSections([...sections, created]),
    createdId: created.id,
  };
}

/** Rename an existing section by id, rejecting empty or duplicate raw/display names. */
export function renameWatchlistSection<S extends WatchlistSectionLike>(
  sections: readonly S[],
  sectionId: string,
  rawName: string,
  displayName: (name: string) => string = identityName,
): { ok: true; sections: S[]; changed: boolean } | { ok: false; reason: "empty" | "duplicate" | "not_found" } {
  const idx = sections.findIndex(section => section.id === sectionId);
  if (idx < 0) return { ok: false, reason: "not_found" };
  const name = rawName.trim();
  if (!name) return { ok: false, reason: "empty" };
  if (sections[idx].name === name) {
    return { ok: true, sections: sections.map(cloneSection), changed: false };
  }
  if (sections.some((section, i) => i !== idx && sectionNameConflicts(section.name, name, displayName))) {
    return { ok: false, reason: "duplicate" };
  }
  return {
    ok: true,
    sections: sections.map((section, i) => (
      i === idx ? { ...section, name, members: [...section.members] } : cloneSection(section)
    )),
    changed: true,
  };
}

/** Delete a section without ever dropping user instruments:
    - Single section: clears its name back to an unsectioned list.
    - Multiple sections, empty target: removes the section.
    - Multiple sections, non-empty target at idx > 0: merges members onto the end of the previous section.
    - Multiple sections, non-empty target at idx === 0: clears its name so members stay at the top ungrouped. */
export function deleteWatchlistSection<S extends WatchlistSectionLike>(
  sections: readonly S[],
  sectionId: string,
): { sections: S[]; changed: boolean } {
  const idx = sections.findIndex(section => section.id === sectionId);
  if (idx < 0) {
    return { sections: sections.map(cloneSection), changed: false };
  }
  const target = sections[idx];
  if (sections.length === 1) {
    if (target.name === "") {
      return { sections: [cloneSection(target)], changed: false };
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
    const out: S[] = [];
    for (let i = 0; i < sections.length; i += 1) {
      if (i === idx - 1) {
        out.push({ ...sections[i], members: [...sections[i].members, ...target.members] });
      } else if (i !== idx) {
        out.push(cloneSection(sections[i]));
      }
    }
    return { sections: normalizeWatchlistSections(out), changed: true };
  }
  if (target.name === "") {
    return { sections: sections.map(cloneSection), changed: false };
  }
  return {
    sections: normalizeWatchlistSections(
      sections.map((section, i) => (
        i === 0 ? { ...section, name: "", members: [...section.members] } : cloneSection(section)
      )),
    ),
    changed: true,
  };
}

/** Pick the default section for top-bar "+ Add": the selected instrument's section, else the first visible section. */
export function resolveDefaultAddSectionId<S extends WatchlistSectionLike>(
  sections: readonly S[],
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
export function findExistingInstrumentSection<S extends WatchlistSectionLike>(
  sections: readonly S[],
  instrumentId: string,
): S | null {
  return sections.find(section => section.members.some(member => member.instrument.instrumentId === instrumentId)) ?? null;
}

/** Apply a row drag-and-drop move (same-section reorder or cross-section move, including into empty sections).
    When visibleOrderBySectionId is supplied (active column sort), first materializes the visible order so the
    dropped row lands exactly where placed after clearing column sort. */
export function moveInstrumentByDrop<S extends WatchlistSectionLike>(
  sections: readonly S[],
  drop: WatchlistDropSpec,
  visibleOrderBySectionId?: Readonly<Record<string, readonly string[]>>,
): { sections: S[]; changed: boolean } {
  const cloneOriginal = () => sections.map(cloneSection);
  if (drop.placement !== "into" && drop.targetInstrumentId === drop.sourceInstrumentId) {
    return { sections: cloneOriginal(), changed: false };
  }
  const baseSections: S[] = sections.map(section => {
    const order = visibleOrderBySectionId?.[section.id];
    if (!order?.length) return cloneSection(section);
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
