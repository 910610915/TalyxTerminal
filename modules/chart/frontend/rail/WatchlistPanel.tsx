import { t } from "../i18n";
/* The watchlist panel (TradingView): the list picker, add symbol and add section on top, sortable columns,
   collapsible sections with inline add/rename/delete (never dropping symbols) and native HTML5 drag-and-drop
   reordering & cross-section moves, plus a details card for the picked row below. */
import { useEffect, useMemo, useRef, useState, type DragEvent } from "react";
import { TxButton, TxDialog, TxEmpty, TxIcon, TxIconButton, TxInput, TxMenu, TxTag, type ModuleContext, type TxMenuItem } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { compactZeros } from "../engine/precision";
import { message, openOverlay, setLayout, switchSymbol, useStore } from "../store";
import {
  consumePendingWatchlistSection, createWatchlist, deleteWatchlist, editWatchlist, isChartWatchlistEligible,
  removeFromWatchlist, setPendingWatchlistSection, subscribeWatchlistFeedback, useQuotes, watchlistDisplayName,
  type QuoteRow,
} from "./watchlists";
import {
  addWatchlistSection, deleteWatchlistSection, formatDeleteWatchlistConfirm, moveInstrumentByDrop,
  nextWatchlistSort, renameWatchlistSection, resolveDefaultAddSectionId, shouldShowEmptyWatchlist,
  sortSectionMembers, type DropPlacement, type WatchlistDropTarget, type WatchlistSort, type WatchlistSortKey,
} from "./watchlistHelpers";
import { formatInstrumentTitle } from "../chart/Legend";

type Column = "last" | "change" | "changePercent";
interface DropHint {
  sectionId: string;
  instrumentId: string | null;
  placement: DropPlacement;
}

function getColumns(): { id: Column; label: string }[] {
  return [
    { id: "last", label: t("Last") },
    { id: "change", label: t("Chg") },
    { id: "changePercent", label: t("Chg%") },
  ];
}

const sameDropHint = (a: DropHint | null, b: DropHint | null) =>
  a === b || (Boolean(a && b) && a!.sectionId === b!.sectionId && a!.instrumentId === b!.instrumentId && a!.placement === b!.placement);

export function assetLabel(assetClass: string | undefined): string {
  switch (assetClass) {
    case "crypto": return t.c("asset", "Crypto");
    case "equity": return t.c("asset", "Equity");
    case "tokenized_equity": return t.c("asset", "Tokenized equity");
    case "fund": return t.c("asset", "Fund");
    case "index": return t.c("asset", "Index");
    case "fixed_income": return t.c("asset", "Fixed income");
    case "warrant": return t.c("asset", "Warrant");
    case "fx": return t.c("asset", "FX");
    case "precious_metal": return t.c("asset", "Precious metal");
    case "commodity": return t.c("asset", "Commodity");
    case "rate": return t.c("asset", "Rate");
    case "unknown": return t.c("asset", "Unknown");
    default: return assetClass ? assetClass.replace(/_/g, " ") : "";
  }
}

function productLabel(marketType: string | undefined): string {
  switch (marketType) {
    case "spot": return t("Spot");
    case "swap": return t("Perpetual");
    case "future": return t("Futures");
    case "option": return t("Option");
    case "margin": return t("Margin");
    case "cfd": return t("CFD");
    default: return assetLabel(marketType);
  }
}

/** The kind of instrument as a localized label: listings by their asset class, crypto products by market type (with translated precious_metal fallback). */
export const kindOf = (instrument: Instrument): string => {
  const kind = instrument.identityVersion === 2 || instrument.assetClass === "precious_metal"
    ? assetLabel(instrument.assetClass)
    : productLabel(instrument.marketType);
  return kind ? kind[0].toUpperCase() + kind.slice(1) : "";
};
const direction = (row: QuoteRow | undefined) => { const change = Number(row?.quote?.change ?? 0); return change > 0 ? "up" : change < 0 ? "down" : undefined; };
/** Market's decimal strings without trailing zeros or IEEE-754 float tails (0.06129000 → 0.06129,
    513.8389999999999 → 513.839), preserving tiny prices like -0.0000000000568 in plain decimal form. */
export const trim = (value: string | null | undefined): string | null => {
  if (value === null || value === undefined) return null;
  const text = value.trim();
  if (!text) return null;
  const num = Number(text);
  if (!Number.isFinite(num)) return text.includes(".") ? text.replace(/\.?0+$/, "") : text;
  if (num === 0) return "0";
  const sig = num.toPrecision(12);
  const expMatch = /^([+-]?)(\d+)(?:\.(\d+))?[eE]([+-]?\d+)$/.exec(sig);
  if (!expMatch) return sig.includes(".") ? sig.replace(/\.?0+$/, "") : sig;
  const [, sign, intPart, fracPart = "", expStr] = expMatch;
  const digits = (intPart + fracPart).replace(/0+$/, "") || "0";
  const pointPos = intPart.length + Number(expStr);
  if (pointPos <= 0) return `${sign}0.${"0".repeat(-pointPos)}${digits}`;
  if (pointPos >= digits.length) return `${sign}${digits}${"0".repeat(pointPos - digits.length)}`;
  return `${sign}${digits.slice(0, pointPos)}.${digits.slice(pointPos)}`;
};
/** Market's percent as TradingView shows it: two decimals; empty or non-finite values always show "—". */
export const percent = (value: string | null | undefined): string => {
  if (value === null || value === undefined) return "—";
  const text = value.trim();
  if (!text) return "—";
  const num = Number(text);
  if (!Number.isFinite(num)) return "—";
  return `${num > 0 ? "+" : ""}${num.toFixed(2)}%`;
};
/** A change as Market gives it, signed (Market forms it from the prices' decimals, so it carries the price's precision
    however small: BABYDOGE's -0.0000000000568 is not rounded away). */
export const signed = (value: string | null | undefined) => {
  const exact = trim(value);
  return exact === null ? "—" : Number(exact) === 0 ? "0" : `${Number(exact) > 0 ? "+" : ""}${exact}`;
};
const cellsOf = (row: QuoteRow | undefined): Record<Column, string> => {
  const quote = row?.quote;
  return { last: trim(quote?.last ?? quote?.price) ?? "—", change: signed(quote?.change), changePercent: percent(quote?.changePercent) };
};

export function WatchlistPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const watchlists = useStore(state => state.watchlists);
  const alerts = useStore(state => state.alerts);
  const persistedWatchlistId = useStore(state => state.layouts[panelId]?.watchlistId ?? null);
  const current = useStore(state => state.charts[state.layouts[panelId]?.active ?? ""]?.chart?.document.instrument);
  const target = ctx.initialState;
  const [chosen, setChosenState] = useState<string | null>(() => {
    if (target && typeof target === "object" && !Array.isArray(target) && typeof target.objectId === "string" &&
      target.objectId.startsWith("watchlist:")) {
      return target.objectId.slice("watchlist:".length);
    }
    return persistedWatchlistId;
  });
  const setChosen = (id: string | null) => {
    setChosenState(id);
    setLayout(panelId, currentLayout => (currentLayout.watchlistId === id ? currentLayout : { ...currentLayout, watchlistId: id }));
  };
  useEffect(() => {
    if (persistedWatchlistId && chosen === null) setChosenState(persistedWatchlistId);
  }, [persistedWatchlistId, chosen]);
  const [picked, setPicked] = useState<string | null>(null);
  const [columns, setColumns] = useState<Column[]>(["last", "change", "changePercent"]);
  const [sort, setSort] = useState<WatchlistSort | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [naming, setNaming] = useState<{ mode: "create" | "rename"; name: string } | null>(null);
  const [addingSection, setAddingSection] = useState<string | null>(null);
  const [renamingSection, setRenamingSection] = useState<{ id: string; draft: string } | null>(null);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const dragIdRef = useRef<string | null>(null);
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [dropHint, setDropHint] = useState<DropHint | null>(null);

  const lists = Object.values(watchlists).filter(isChartWatchlistEligible).sort((a, b) => a.name.localeCompare(b.name));
  const list = lists.find(item => item.id === chosen) ?? lists[0];
  const members = list ? list.sections.flatMap(section => section.members.map(member => member.instrument)) : [];
  const { quotes, error: quoteError } = useQuotes(ctx, members);
  const fail = (failed: unknown) => setError(message(failed));

  const activeListId = list?.id ?? null;
  useEffect(() => {
    setAddingSection(null);
    setRenamingSection(null);
    setConfirmDeleteOpen(false);
    setDeleteError(null);
    setError(null);
    setSort(null);
    dragIdRef.current = null;
    setDraggingId(null);
    setDropHint(null);
  }, [activeListId]);

  useEffect(() => () => { consumePendingWatchlistSection(panelId); }, [panelId]);

  useEffect(() => subscribeWatchlistFeedback(feedback => {
    if (!activeListId || feedback.watchlistId !== activeListId) return;
    setError(feedback.message);
    if (feedback.expandedSectionId) {
      const sectionId = feedback.expandedSectionId;
      setCollapsed(value => (value[sectionId] ? { ...value, [sectionId]: false } : value));
    }
  }), [activeListId]);

  const sortedSections = useMemo(() => {
    if (!list) return [];
    return list.sections.map(section => ({
      section,
      members: sortSectionMembers(section.members, quotes, sort),
    }));
  }, [list, quotes, sort]);

  const saveName = () => {
    const name = naming!.name.trim();
    if (!name) return;
    setError(null);
    if (naming!.mode === "create") createWatchlist(ctx, name).then(id => { if (id) setChosen(id); setNaming(null); }, fail);
    else editWatchlist(ctx, list!.id, () => ({ name })).then(() => setNaming(null), fail);
  };
  if (naming) return <div className="chart-rail-panel">
    <div className="chart-rail-head">
      <TxInput aria-label={t("List name")} placeholder={t("List name")} autoFocus value={naming.name} onChange={event => setNaming({ ...naming, name: event.target.value })}
        onKeyDown={event => { if (event.key === "Enter") saveName(); if (event.key === "Escape") { setNaming(null); setError(null); } }} />
      <TxButton size="sm" variant="primary" disabled={!naming.name.trim()} onClick={saveName}>{naming.mode === "create" ? t("Create") : t("Rename")}</TxButton>
      <TxButton size="sm" onClick={() => { setNaming(null); setError(null); }}>{t("Cancel")}</TxButton>
    </div>
    {error && <p className="chart-alert-error chart-rail-note" role="alert">{error}</p>}
  </div>;

  if (!list) return <div className="chart-rail-panel">
    <TxEmpty title={t("No watchlist")} />
    <div className="chart-rail-center"><TxButton size="sm" variant="primary" onClick={() => { setError(null); setNaming({ mode: "create", name: t("Watchlist") }); }}>{t("Create watchlist")}</TxButton></div>
  </div>;

  const allColumns = getColumns();
  const shown = allColumns.filter(column => columns.includes(column.id));
  const pickedInstrument = members.find(item => item.instrumentId === picked) ?? members.find(item => item.instrumentId === current?.instrumentId);

  const openAddSymbol = (sectionId?: string | null) => {
    const targetSectionId = sectionId !== undefined
      ? sectionId
      : resolveDefaultAddSectionId(list.sections, pickedInstrument?.instrumentId ?? null);
    setPendingWatchlistSection(panelId, list.id, targetSectionId);
    setError(null);
    openOverlay(panelId, { kind: "symbol", mode: "watchlist", query: "", watchlistId: list.id });
  };

  const openAddSection = () => {
    setRenamingSection(null);
    setError(null);
    setAddingSection("");
  };

  const handleAddSection = async () => {
    if (addingSection === null) return;
    const draft = addingSection;
    let createdId: string | null = null;
    let duplicateName: string | null = null;
    setError(null);
    try {
      await editWatchlist(ctx, list.id, latest => {
        const result = addWatchlistSection(latest.sections, draft);
        if (!result.ok) {
          if (result.reason === "duplicate") duplicateName = draft.trim();
          return null;
        }
        createdId = result.createdId;
        return { sections: result.sections };
      });
      if (duplicateName !== null) {
        setError(t("Section \"{name}\" already exists", { name: duplicateName }));
        return;
      }
      if (createdId !== null) {
        const targetId = createdId;
        setAddingSection(null);
        setCollapsed(value => (value[targetId] ? { ...value, [targetId]: false } : value));
      }
    } catch (failed) {
      fail(failed);
    }
  };

  const handleRenameSection = async () => {
    if (!renamingSection) return;
    const { id: sectionId, draft } = renamingSection;
    const outcome: { status: "renamed" | "unchanged" | "duplicate" | "empty" | "not_found" } = { status: "unchanged" };
    setError(null);
    try {
      await editWatchlist(ctx, list.id, latest => {
        const result = renameWatchlistSection(latest.sections, sectionId, draft);
        if (!result.ok) {
          outcome.status = result.reason;
          return null;
        }
        if (!result.changed) {
          outcome.status = "unchanged";
          return null;
        }
        outcome.status = "renamed";
        return { sections: result.sections };
      });
      if (outcome.status === "duplicate") {
        setError(t("Section \"{name}\" already exists", { name: draft.trim() }));
        return;
      }
      if (outcome.status === "empty") return;
      setRenamingSection(null);
    } catch (failed) {
      fail(failed);
    }
  };

  const handleDeleteSection = async (sectionId: string) => {
    setError(null);
    if (renamingSection?.id === sectionId) setRenamingSection(null);
    let changed = false;
    try {
      await editWatchlist(ctx, list.id, latest => {
        const result = deleteWatchlistSection(latest.sections, sectionId);
        if (!result.changed) return null;
        changed = true;
        return { sections: result.sections };
      });
      if (changed) {
        setCollapsed(value => {
          if (!value[sectionId]) return value;
          const next = { ...value };
          delete next[sectionId];
          return next;
        });
      }
    } catch (failed) {
      fail(failed);
    }
  };

  const handleConfirmDelete = async () => {
    setDeleting(true);
    setDeleteError(null);
    try {
      await deleteWatchlist(ctx, list.id);
      setConfirmDeleteOpen(false);
      setChosen(null);
    } catch (failed) {
      setDeleteError(message(failed));
    } finally {
      setDeleting(false);
    }
  };

  const clearDrag = () => {
    dragIdRef.current = null;
    setDraggingId(null);
    setDropHint(null);
  };

  const updateDropHint = (next: DropHint | null) => {
    setDropHint(prev => (sameDropHint(prev, next) ? prev : next));
  };

  const handleDrop = async (drop: WatchlistDropTarget) => {
    const hadSort = sort !== null;
    const visibleOrderBySectionId = sort
      ? Object.fromEntries(sortedSections.map(entry => [entry.section.id, entry.members.map(member => member.instrument.instrumentId)]))
      : undefined;
    if (collapsed[drop.targetSectionId]) {
      setCollapsed(value => ({ ...value, [drop.targetSectionId]: false }));
    }
    setError(null);
    try {
      await editWatchlist(ctx, list.id, latest => {
        const result = moveInstrumentByDrop(latest.sections, drop, visibleOrderBySectionId);
        return result.changed ? { sections: result.sections } : null;
      });
      if (hadSort) setSort(null);
    } catch (failed) {
      fail(failed);
    }
  };

  const menu: TxMenuItem[] = [
    ...lists.map(item => ({ id: item.id, label: watchlistDisplayName(item.name), checked: item.id === list.id, onSelect: () => setChosen(item.id) })),
    { id: "create", label: t("Create new list…"), icon: "plus", separated: true, onSelect: () => { setError(null); setNaming({ mode: "create", name: "" }); } },
    { id: "rename", label: t("Rename…"), icon: "edit", onSelect: () => { setError(null); setNaming({ mode: "rename", name: list.name }); } },
    { id: "add-section", label: t("Add section…"), icon: "layers", onSelect: openAddSection },
    { id: "delete", label: t("Delete list"), icon: "trash", separated: true, tone: "danger", onSelect: () => { setDeleteError(null); setConfirmDeleteOpen(true); } },
  ];
  const columnMenu: TxMenuItem[] = allColumns.map(column => ({
    id: column.id,
    label: column.label,
    checked: columns.includes(column.id),
    onSelect: () => {
      const removing = columns.includes(column.id);
      if (removing && sort?.key === column.id) setSort(null);
      setColumns(removing
        ? columns.filter(item => item !== column.id)
        : allColumns.map(item => item.id).filter(id => id === column.id || columns.includes(id)));
    },
  }));

  const showEmpty = shouldShowEmptyWatchlist(list.sections);
  const sortDirectionOf = (key: WatchlistSortKey) => (sort?.key === key ? (sort.dir > 0 ? "asc" : "desc") : undefined);

  return <div className="chart-rail-panel">
    <div className="chart-rail-head">
      <TxMenu label={t("Watchlists")} items={menu} trigger={<TxButton variant="quiet" size="sm" className="chart-rail-title">{watchlistDisplayName(list.name)}<TxIcon name="chevron-down" /></TxButton>} />
      <span className="chart-tb-spacer" />
      <TxIconButton size="sm" icon="plus" label={t("Add symbol")} onClick={() => openAddSymbol()} />
      <TxIconButton size="sm" icon="layers" label={t("Add section")} onClick={openAddSection} />
      <TxMenu label={t("Columns")} align="end" items={columnMenu} trigger={<TxIconButton size="sm" icon="columns" label={t("Columns")} />} />
    </div>
    {addingSection !== null && (
      <div className="chart-watch-inline-bar">
        <TxInput
          autoFocus
          aria-label={t("Section name")}
          placeholder={t("Section name")}
          value={addingSection}
          onChange={event => setAddingSection(event.target.value)}
          onKeyDown={event => {
            if (event.key === "Enter") { event.preventDefault(); void handleAddSection(); }
            if (event.key === "Escape") { event.preventDefault(); setAddingSection(null); setError(null); }
          }}
        />
        <TxIconButton size="sm" icon="check" label={t("Add")} disabled={!addingSection.trim()} onClick={() => void handleAddSection()} />
        <TxIconButton size="sm" icon="close" label={t("Cancel")} onClick={() => { setAddingSection(null); setError(null); }} />
      </div>
    )}
    {(error || quoteError) && <p className="chart-alert-error chart-rail-note" role="alert">{error ?? quoteError}</p>}
    {/* One grid for the header and every row (rows are subgrids). The symbol column is at least as wide as a common
        ticker (10ch: AVAXUSDT and the row's padding), so a rare long one (BABYDOGEUSDT) is cut until the rail is widened
        and the numbers get the width; Chg% (short) is never cut; Last and Chg are as wide as their longest value while
        there is room (tiny prices are compact, 0.0₅38766), and on a narrow rail only the longest are cut. */}
    <div
      className="chart-rail-list chart-watch-list"
      role="list"
      style={{ gridTemplateColumns: ["minmax(10ch, 1fr)", ...shown.map(column => column.id === "changePercent" ? "max-content" : "minmax(0, max-content)")].join(" ") }}
      onDragLeave={event => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) updateDropHint(null);
      }}
    >
      <div className="chart-watch-row chart-watch-columns" role="presentation">
        <TxButton
          variant="quiet"
          size="sm"
          className="chart-watch-col-btn"
          data-sort={sortDirectionOf("symbol")}
          aria-pressed={sort?.key === "symbol"}
          onClick={() => setSort(currentSort => nextWatchlistSort(currentSort, "symbol"))}
        >
          <span>{t("Symbol")}</span>
          {sort?.key === "symbol" && <TxIcon name={sort.dir > 0 ? "arrow-up" : "arrow-down"} className="chart-watch-sort-icon" />}
        </TxButton>
        {shown.map(column => (
          <TxButton
            key={column.id}
            variant="quiet"
            size="sm"
            className="chart-watch-col-btn"
            data-numeric=""
            data-sort={sortDirectionOf(column.id)}
            aria-pressed={sort?.key === column.id}
            onClick={() => setSort(currentSort => nextWatchlistSort(currentSort, column.id))}
          >
            <span>{column.label}</span>
            {sort?.key === column.id && <TxIcon name={sort.dir > 0 ? "arrow-up" : "arrow-down"} className="chart-watch-sort-icon" />}
          </TxButton>
        ))}
      </div>
      {showEmpty && <div className="chart-watch-empty">
        <TxEmpty title={t("Empty list")} />
        <TxButton size="sm" variant="primary" onClick={() => openAddSymbol()}>
          <TxIcon name="plus" />{t("Add symbol")}
        </TxButton>
      </div>}
      {!showEmpty && sortedSections.map(({ section, members: sectionMembers }) => {
        const hasName = section.name.trim().length > 0;
        if (!hasName && sectionMembers.length === 0) return null;
        const isRenaming = renamingSection?.id === section.id;
        const isCollapsed = Boolean(collapsed[section.id]);
        const sectionDropInto = dropHint?.sectionId === section.id && dropHint.placement === "into" ? "into" : undefined;

        const onSectionDragOver = (event: DragEvent<HTMLElement>) => {
          if (!dragIdRef.current) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = "move";
          updateDropHint({ sectionId: section.id, instrumentId: null, placement: "into" });
        };

        const onSectionDrop = (event: DragEvent<HTMLElement>) => {
          event.preventDefault();
          event.stopPropagation();
          const source = dragIdRef.current || event.dataTransfer.getData("text/plain");
          clearDrag();
          if (source) {
            void handleDrop({ sourceInstrumentId: source, targetSectionId: section.id, targetInstrumentId: null, placement: "into" });
          }
        };

        return <div key={section.id} role="group" aria-label={section.name || list.name}>
          {hasName && (
            <div
              className="chart-watch-section-row"
              data-drop={sectionDropInto}
              onDragOver={onSectionDragOver}
              onDrop={onSectionDrop}
            >
              {isRenaming ? (
                <div className="chart-watch-section-edit" onClick={event => event.stopPropagation()}>
                  <TxInput
                    autoFocus
                    aria-label={t("Section name")}
                    placeholder={t("Section name")}
                    value={renamingSection.draft}
                    onChange={event => setRenamingSection({ ...renamingSection, draft: event.target.value })}
                    onKeyDown={event => {
                      if (event.key === "Enter") { event.preventDefault(); void handleRenameSection(); }
                      if (event.key === "Escape") { event.preventDefault(); setRenamingSection(null); setError(null); }
                    }}
                  />
                  <TxIconButton size="sm" icon="check" label={t("Save")} disabled={!renamingSection.draft.trim()} onClick={() => void handleRenameSection()} />
                  <TxIconButton size="sm" icon="close" label={t("Cancel")} onClick={() => { setRenamingSection(null); setError(null); }} />
                </div>
              ) : (
                <>
                  <TxButton
                    variant="row"
                    size="sm"
                    className="chart-watch-section"
                    aria-expanded={!isCollapsed}
                    onClick={() => setCollapsed(value => ({ ...value, [section.id]: !value[section.id] }))}
                  >
                    <TxIcon name={isCollapsed ? "chevron" : "chevron-down"} />
                    <span className="chart-watch-section-name" title={section.name}>{section.name}</span>
                    <span className="chart-watch-section-count">{sectionMembers.length}</span>
                  </TxButton>
                  <div className="chart-watch-section-actions" onClick={event => event.stopPropagation()}>
                    <TxIconButton size="sm" icon="plus" label={t("Add to section")} onClick={() => openAddSymbol(section.id)} />
                    <TxIconButton size="sm" icon="edit" label={t("Rename section")} onClick={() => {
                      setAddingSection(null);
                      setError(null);
                      setRenamingSection({ id: section.id, draft: section.name });
                    }} />
                    <TxIconButton size="sm" icon="trash" label={t("Delete section")} onClick={() => void handleDeleteSection(section.id)} />
                  </div>
                </>
              )}
            </div>
          )}
          {!isCollapsed && sectionMembers.map(({ instrument }) => {
            const rowDrop = dropHint?.sectionId === section.id && dropHint.instrumentId === instrument.instrumentId
              ? dropHint.placement
              : undefined;
            return <Row
              key={instrument.instrumentId}
              sectionId={section.id}
              instrument={instrument}
              row={quotes[instrument.instrumentId]}
              columns={columns}
              current={instrument.instrumentId === current?.instrumentId}
              dragging={draggingId === instrument.instrumentId}
              dropPlacement={rowDrop === "before" || rowDrop === "after" ? rowDrop : undefined}
              dragIdRef={dragIdRef}
              onDragStateChange={setDraggingId}
              onDropHint={updateDropHint}
              onClearDrag={clearDrag}
              onDrop={drop => void handleDrop(drop)}
              onPick={() => { setPicked(instrument.instrumentId); switchSymbol(ctx, panelId, instrument.instrumentId); }}
              onRemove={() => void removeFromWatchlist(ctx, list.id, instrument.instrumentId).catch(fail)}
            />;
          })}
          {!isCollapsed && hasName && sectionMembers.length === 0 && (
            <div
              className="chart-watch-section-empty"
              data-drop={sectionDropInto}
              onDragOver={onSectionDragOver}
              onDrop={onSectionDrop}
            >
              {t("Nothing here")}
            </div>
          )}
        </div>;
      })}
    </div>
    {pickedInstrument && <Details instrument={pickedInstrument} row={quotes[pickedInstrument.instrumentId]} />}
    {confirmDeleteOpen && (
      <TxDialog
        open
        onOpenChange={open => { if (!open && !deleting) setConfirmDeleteOpen(false); }}
        title={t("Delete list")}
        size="compact"
        footer={<>
          <span className="chart-alert-error chart-alert-footer-error" role={deleteError ? "alert" : undefined}>{deleteError}</span>
          <TxButton size="sm" variant="quiet" disabled={deleting} onClick={() => setConfirmDeleteOpen(false)}>{t("Cancel")}</TxButton>
          <TxButton size="sm" variant="primary" loading={deleting} disabled={deleting} onClick={() => void handleConfirmDelete()}>{t("Delete")}</TxButton>
        </>}
      >
        <p className="chart-watch-confirm">{formatDeleteWatchlistConfirm(
          watchlistDisplayName(list.name),
          members.length,
          Object.values(alerts).filter(a => a.target.kind === "watchlist" && a.target.watchlistId === list.id).length,
        )}</p>
      </TxDialog>
    )}
  </div>;
}

/** A row: tiny prices in compact notation (0.0₅38766) so they fit the rail; the details card shows them in full. */
function Row({
  sectionId, instrument, row, columns, current, dragging, dropPlacement,
  dragIdRef, onDragStateChange, onDropHint, onClearDrag, onDrop, onPick, onRemove,
}: {
  sectionId: string;
  instrument: Instrument;
  row: QuoteRow | undefined;
  columns: Column[];
  current: boolean;
  dragging: boolean;
  dropPlacement: "before" | "after" | undefined;
  dragIdRef: { current: string | null };
  onDragStateChange(id: string | null): void;
  onDropHint(hint: DropHint | null): void;
  onClearDrag(): void;
  onDrop(drop: WatchlistDropTarget): void;
  onPick(): void;
  onRemove(): void;
}) {
  const cells = cellsOf(row);
  const rowPlacement = (event: DragEvent<HTMLDivElement>): "before" | "after" => {
    const rect = event.currentTarget.getBoundingClientRect();
    return event.clientY - rect.top < rect.height / 2 ? "before" : "after";
  };

  return <div
    className="chart-watch-item"
    role="listitem"
    draggable
    data-current={current || undefined}
    data-draggable=""
    data-dragging={dragging || undefined}
    data-drop={dropPlacement}
    onDragStart={event => {
      if ((event.target as HTMLElement | null)?.closest?.(".tx-icon-btn, input, select, textarea")) {
        event.preventDefault();
        return;
      }
      dragIdRef.current = instrument.instrumentId;
      onDragStateChange(instrument.instrumentId);
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", instrument.instrumentId);
    }}
    onDragOver={event => {
      const source = dragIdRef.current;
      if (!source) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      if (source === instrument.instrumentId) {
        onDropHint(null);
        return;
      }
      onDropHint({ sectionId, instrumentId: instrument.instrumentId, placement: rowPlacement(event) });
    }}
    onDrop={event => {
      event.preventDefault();
      event.stopPropagation();
      const source = dragIdRef.current || event.dataTransfer.getData("text/plain");
      const placement = rowPlacement(event);
      onClearDrag();
      if (source && source !== instrument.instrumentId) {
        onDrop({ sourceInstrumentId: source, targetSectionId: sectionId, targetInstrumentId: instrument.instrumentId, placement });
      }
    }}
    onDragEnd={onClearDrag}
  >
    <TxButton variant="row" size="sm" className="chart-watch-row" onClick={onPick} title={row?.problem?.message}>
      <span className="chart-watch-symbol" title={instrument.displaySymbol}>{instrument.displaySymbol}</span>
      {getColumns().filter(column => columns.includes(column.id)).map(column => <span key={column.id} className="chart-watch-value" data-direction={column.id === "last" ? undefined : direction(row)}>{compactZeros(cells[column.id])}</span>)}
    </TxButton>
    <TxIconButton size="sm" icon="close" draggable={false} label={t("Remove {displaySymbol}", { displaySymbol: instrument.displaySymbol })} onClick={onRemove} />
  </div>;
}

/** TradingView's card under the list: the picked symbol's name, price and change, exchange and type. */
function Details({ instrument, row }: { instrument: Instrument; row: QuoteRow | undefined }) {
  const quote = row?.quote;
  const subTitle = formatInstrumentTitle(instrument) !== instrument.displaySymbol
    ? (instrument.name ?? "").trim()
    : (instrument.base ?? instrument.symbol);
  return <section className="chart-watch-details" aria-label={t("{displaySymbol} details", { displaySymbol: instrument.displaySymbol })}>
    <div className="chart-watch-details-head"><strong>{instrument.displaySymbol}</strong><span className="chart-muted">{subTitle}</span></div>
    <div className="chart-watch-details-price">
      <span className="chart-watch-big">{trim(quote?.last ?? quote?.price) ?? "—"}</span>
      <span className="chart-watch-value" data-direction={direction(row)}>{cellsOf(row).change} ({percent(quote?.changePercent)})</span>
    </div>
    <div className="chart-watch-details-meta">
      <span>{instrument.venueName ?? instrument.venueId}</span>
      <TxTag tone="muted">{kindOf(instrument)}</TxTag>
      {quote?.delayed && <TxTag tone="muted">{t("Delayed")}</TxTag>}
      {row?.problem && <span className="chart-alert-error">{row.problem.message}</span>}
    </div>
  </section>;
}
