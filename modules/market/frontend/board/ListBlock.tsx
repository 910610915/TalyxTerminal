/* Customizable list block for market overview pages (built-in lists + presets, user screens & watchlists). */
import { useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ModuleContextProvider, TxButton, TxIcon, TxMenu, TxSegmented, TxTable, TxTd, TxTh } from "@talyx/sdk";
import type { ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { panelCall } from "../panel/data";
import { InstCell } from "./cells";
import { dir, num, pct } from "./format";
import type { AvailableListItem, BoardInstrument } from "./types";

export interface SlotCell { content: ReactNode; numeric?: boolean; cls?: string }
export interface SlotRow { key: string; name: string; code?: string; instrumentId?: string | null; pct?: number | null; industry?: string; cells: SlotCell[] }
export interface SlotTab { label?: string; count?: number; head: [string, boolean?][]; rows: SlotRow[]; more?: () => void }
export interface SlotList { id?: string; section: string; label: string; tabs: SlotTab[]; more?: () => void }

const defaultRow = (r: BoardInstrument): SlotRow => ({
  key: r.instrumentId || r.code || r.name,
  name: r.name,
  code: r.code,
  instrumentId: r.instrumentId,
  pct: r.pct,
  industry: r.industry,
  cells: [
    { content: <InstCell r={r} /> },
    { content: r.last == null ? "—" : num(r.last, r.dp ?? 2), numeric: true },
    { content: pct(r.pct), numeric: true, cls: dir(r.pct) },
  ],
});

export function ListBlock({ lists, availableLists, rowBuilder, dynamicHead, onOpenDynamic, picked, onPick, before, dim, menuOpen, initial = 0, scroll, cls = "mkb-pool", onListChange, loading = false }: {
  lists: SlotList[];
  availableLists?: AvailableListItem[];
  rowBuilder?: (r: BoardInstrument) => SlotRow;
  dynamicHead?: [string, boolean?][];
  onOpenDynamic?: (item: AvailableListItem) => void;
  picked: string | null;
  onPick: (row: SlotRow) => void;
  before?: ReactNode;
  dim?: boolean;
  menuOpen?: boolean;
  initial?: number;
  scroll?: boolean;
  cls?: string;
  onListChange?: (listId: string) => void;
  loading?: boolean;
}) {
  const ctx = useContext(ModuleContextProvider);
  const [list, setList] = useState(Math.min(initial, Math.max(0, lists.length - 1)));
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [tab, setTab] = useState(0);
  const [dynamicRows, setDynamicRows] = useState<Record<string, BoardInstrument[]>>({});
  const [dynamicLoading, setDynamicLoading] = useState(false);
  const [watchlistRev, setWatchlistRev] = useState(0);
  const [liveWatchlists, setLiveWatchlists] = useState<AvailableListItem[] | null>(null);
  const name = useRef<HTMLButtonElement>(null);
  const reqId = useRef(0);

  // Subscribe to the global market.watchlists stream so creates/renames/edits/deletes sync live across all workspaces.
  useEffect(() => {
    if (!ctx) return;
    let disposed = false;
    type WatchlistsStreamItem = ContractTypes["stream:watchlists"]["item"];
    const opened = ctx.streams.subscribe("market.watchlists", {}, item => {
      if (disposed) return;
      const ev = item as unknown as WatchlistsStreamItem;
      if (ev.type === "snapshot") {
        setLiveWatchlists(ev.watchlists.map(w => ({ id: w.id, name: w.name, section: "My watchlists" })));
      } else if (ev.type === "watchlist") {
        const nextItem: AvailableListItem = { id: ev.value.id, name: ev.value.name, section: "My watchlists" };
        setLiveWatchlists(prev => {
          const base = prev ?? [];
          return base.some(w => w.id === nextItem.id)
            ? base.map(w => (w.id === nextItem.id ? nextItem : w))
            : [...base, nextItem];
        });
      } else if (ev.type === "watchlist_removed") {
        setLiveWatchlists(prev => (prev ?? []).filter(w => w.id !== ev.id));
      }
      setWatchlistRev(v => v + 1);
    }).then(sub => sub, () => null);
    return () => { disposed = true; void opened.then(sub => sub?.close()); };
  }, [ctx]);

  const effectiveAvailableLists = useMemo(() => {
    const base = availableLists ?? [];
    if (liveWatchlists === null) return base;
    const nonWatchlists = base.filter(item => !item.id.startsWith("wl-"));
    return [...nonWatchlists, ...liveWatchlists];
  }, [availableLists, liveWatchlists]);

  const availableListsSig = useMemo(
    () => effectiveAvailableLists.map(a => `${a.id}:${a.name}:${a.section}`).join("|"),
    [effectiveAvailableLists],
  );

  // Prune cached rows for deleted custom lists whenever effectiveAvailableLists updates.
  useEffect(() => {
    const valid = new Set(effectiveAvailableLists.map(a => a.id));
    setDynamicRows(prev => {
      let changed = false;
      const next: Record<string, BoardInstrument[]> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (valid.has(k)) next[k] = v;
        else changed = true;
      }
      return changed ? next : prev;
    });
  }, [availableListsSig, effectiveAvailableLists]);

  const mergedLists: SlotList[] = useMemo(() => {
    if (!effectiveAvailableLists.length) return lists;
    const existingLabels = new Set(lists.map(l => l.label.toLowerCase()));
    const existingIds = new Set(lists.map(l => l.id).filter(Boolean));
    const head: [string, boolean?][] = dynamicHead ?? [[t("Name")], [t("Last"), true], [t("Chg %"), true]];
    const buildRow = rowBuilder ?? defaultRow;
    const extras: SlotList[] = [];
    for (const av of effectiveAvailableLists) {
      if (existingIds.has(av.id) || existingLabels.has(av.name.toLowerCase())) continue;
      const sectionLabel = av.section === "My screens" ? t("My screens") : av.section === "My watchlists" ? t("My watchlists") : t("Lists");
      const displayLabel = av.name === "Watchlist" ? t("Watchlist") : av.name;
      const rows = (dynamicRows[av.id] ?? []).map(buildRow);
      extras.push({
        id: av.id,
        section: sectionLabel,
        label: displayLabel,
        more: onOpenDynamic ? () => onOpenDynamic(av) : undefined,
        tabs: [{ head, rows }],
      });
    }
    return [...lists, ...extras];
  }, [lists, effectiveAvailableLists, dynamicRows, rowBuilder, dynamicHead, onOpenDynamic]);

  useEffect(() => {
    if (menuOpen) name.current?.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, cancelable: true, button: 0, pointerType: "mouse" }));
  }, [menuOpen]);

  // Keep selected list aligned by ID when custom lists are added/removed/renamed; fall back to 0 if removed.
  const resolvedIndex = useMemo(() => {
    if (selectedId) {
      const idx = mergedLists.findIndex(item => item.id === selectedId);
      if (idx >= 0) return idx;
      return 0;
    }
    return list < mergedLists.length ? list : 0;
  }, [mergedLists, selectedId, list]);

  useEffect(() => {
    if (selectedId && !mergedLists.some(item => item.id === selectedId)) {
      setSelectedId(null);
      setList(0);
      setTab(0);
    } else if (list >= mergedLists.length) {
      setList(0);
      setTab(0);
    }
  }, [mergedLists, selectedId, list]);

  const current = mergedLists[resolvedIndex] ?? mergedLists[0];
  const currentDynamicId = current && resolvedIndex >= lists.length ? current.id : undefined;

  useEffect(() => {
    if (!ctx || !currentDynamicId) { setDynamicLoading(false); return; }
    const seq = ++reqId.current;
    setDynamicLoading(true);
    void panelCall<{ listId: string; rows: BoardInstrument[] }>(ctx, "board_list_rows", { listId: currentDynamicId, limit: 8 }).then(res => {
      if (reqId.current === seq) {
        setDynamicRows(prev => ({ ...prev, [currentDynamicId]: res.rows ?? [] }));
        setDynamicLoading(false);
      }
    }).catch(() => {
      if (reqId.current === seq) setDynamicLoading(false);
    });
  }, [ctx, currentDynamicId, availableListsSig, watchlistRev]);

  if (!mergedLists.length || !current) return null;
  const shown = current.tabs[tab] ?? current.tabs[0];
  const multiRow = current.tabs.length > 3;
  const isBusy = Boolean(currentDynamicId ? dynamicLoading : loading);
  const items = mergedLists.map((item, i) => ({
    id: item.id || String(i),
    label: item.label,
    group: i === 0 || mergedLists[i - 1].section !== item.section ? item.section : undefined,
    checked: i === resolvedIndex,
    onSelect: () => {
      setList(i);
      setSelectedId(item.id ?? null);
      setTab(0);
      if (item.id) onListChange?.(item.id);
    },
  }));
  const seg = current.tabs.length > 1
    ? <TxSegmented size="sm" value={String(tab)} onChange={value => setTab(Number(value))}
      options={current.tabs.map((item, i) => ({ value: String(i), label: item.count == null ? item.label! : `${item.label} ${item.count}` }))} />
    : shown.count != null ? <span className="mkb-slot-n mkb-num">{shown.count}</span> : null;

  const activeMore = shown.more ?? current.more;
  return <>
    <div className="mkb-h mkb-slot-h" data-wrap={multiRow ? "" : undefined}>
      <TxMenu label={t("Lists")} items={items} trigger={<TxButton ref={name} variant="quiet" size="sm" className="mkb-slot-name">
        <span>{current.label}</span><TxIcon name="chevron-down" /></TxButton>} />
      {!multiRow && seg}
      {activeMore && <div className="mkb-end"><TxButton variant="quiet" size="sm" className="mkb-all" onClick={activeMore}><span>{t("All")}</span></TxButton></div>}
      {multiRow && seg && <div className="mkb-slot-tabs">{seg}</div>}
    </div>
    {before}
    <div className={scroll ? "mkb-sectors" : "mkb-slot-body"} data-dim={dim ? "" : undefined}>
      <TxTable className={`mkb-side ${cls}`} stickyHead={scroll}>
        <thead><tr>{shown.head.map(([label, numeric], i) => <TxTh key={i} numeric={numeric}>{label}</TxTh>)}</tr></thead>
        <tbody>{shown.rows.length === 0 && isBusy
          ? <tr><TxTd colSpan={shown.head.length} className="mkb-asof">{t("Loading…")}</TxTd></tr>
          : shown.rows.map(row => <tr key={row.key} data-selected={picked === row.key || picked === row.name || (row.code && picked === row.code) ? "true" : undefined} onClick={() => onPick(row)}>
            {row.cells.map((cell, i) => <TxTd key={i} numeric={cell.numeric} className={cell.cls}>{cell.content}</TxTd>)}
          </tr>)}</tbody>
      </TxTable>
    </div>
  </>;
}
