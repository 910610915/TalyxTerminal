/* Live Watchlists page: workspace-isolated watchlists, full section management (add/rename/delete without dropping
   symbols, empty sections visible), targeted per-section add with duplicate notice, native HTML5 row drag-and-drop
   reordering & cross-section moves (compatible with column sort), User Rule 2 (hover quick-remove without confirm,
   whole-list delete confirmation showing name & count, half-screen drawer below toolbar never covering + Add / Chg %,
   race-safe perfFill polling with empty-list reset, and deduplicated instrument labels). */
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxDialog, TxEmpty, TxIcon, TxIconButton, TxInput, TxMenu,
  TxProgress, TxSegmented, TxSelect, type Json, type TxMenuItem,
} from "@talyx/sdk";
import { createClient, type ContractTypes, type Instrument } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { InstCell } from "./cells";
import { Spark } from "./charts";
import { halted } from "./day";
import { Detail, openInstrumentInChart } from "./Detail";
import { compact, dir, fmtPrice, num, pct, priceDp } from "./format";
import type { Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { nextSort, ordered, QuoteTable, type Column, type Group, type RowDropTarget, type Sort } from "./QuoteTable";
import { isAbortError, isCryptoDerivativeSymbol } from "./screenerModel";
import type { BoardInstrument, MarketCode, PerformanceFillState } from "./types";
import {
  addWatchlistSection, buildAddWatchlistItemOp, buildRemoveWatchlistItemOp, buildRenameWatchlistOp,
  buildUpdateSectionsOp, deleteWatchlistSection, formatDeleteWatchlistConfirm, localizeWatchlistName,
  moveInstrumentByDrop, renameWatchlistSection, resolveDefaultAddSectionId, resolveWatchlistCurrency,
  shouldApplyPerfFillResponse, shouldShowEmptyWatchlist, watchlistColumnWidths, watchlistSectionDisplayName,
} from "./watchlistHelpers";

type WatchlistsStreamItem = ContractTypes["stream:watchlists"]["item"];
type WatchlistRecord = Extract<WatchlistsStreamItem, { type: "watchlist" }>["value"];
type View = "Overview" | "Performance" | "Fundamentals";
type BarMode =
  | { kind: "idle" }
  | { kind: "create-list"; draft: string }
  | { kind: "rename-list"; draft: string }
  | { kind: "add-section"; draft: string }
  | { kind: "add-symbol"; draft: string; sectionId: string | null };

const orDash = (v: number | null | undefined, dp: number) => (v == null || !Number.isFinite(v) ? "–" : num(v, dp));
const rowKey = (r: BoardInstrument) => r.instrumentId || r.code;
const localizeDefaultName = localizeWatchlistName;
const sectionDisplayName = watchlistSectionDisplayName;

function venueToMarket(venue: string): MarketCode {
  if (venue === "CN") return "CN";
  if (venue === "HK") return "HK";
  if (venue === "US") return "US";
  if (venue === "TW") return "TW";
  if (venue === "FX" || venue.startsWith("mt5:")) return "FX";
  return "CR";
}

const EQUITY_MARKETS = new Set<MarketCode>(["CN", "HK", "US", "TW"]);
const NON_EQUITY_ASSET_CLASSES = new Set(["crypto", "fx", "forex", "precious_metal", "commodity", "index", "rate", "fixed_income"]);
const EQUITY_ONLY_SORT_KEYS = new Set(["turnPct", "pe", "pb", "roe"]);

export function isWatchlistEquityRow(r: Pick<BoardInstrument, "market" | "crypto" | "kind" | "assetClass" | "marketType">): boolean {
  if (r.crypto || !EQUITY_MARKETS.has(r.market)) return false;
  if (r.kind && r.kind !== "equity") return false;
  const ac = String(r.assetClass ?? "").toLowerCase();
  if (ac && NON_EQUITY_ASSET_CLASSES.has(ac)) return false;
  const mt = String(r.marketType ?? "").toLowerCase();
  if (mt === "swap" || mt === "perpetual" || mt === "future" || mt === "option" || mt === "cfd") return false;
  return true;
}

function columns(view: View, lastW: number, pctW: number, showEquityCols: boolean): [Column<BoardInstrument>, number][] {
  const col = (
    k: string, label: string, w: number, min: number,
    cell: Column<BoardInstrument>["cell"], cls: Column<BoardInstrument>["cls"], sort?: keyof BoardInstrument,
  ): [Column<BoardInstrument>, number] => [
    { key: k, label, w, numeric: true, cell, cls, sort: sort ? (r => r[sort] as number | null | undefined) : undefined },
    min,
  ];
  const change = (label: string) => col("pct", label, pctW, 0,
    r => halted(r) ? t("Halted") : r.limit ? <span className="lim">{pct(r.pct)}</span> : pct(r.pct),
    r => halted(r) ? "state" : dir(r.pct), "pct");
  const last = col("last", t("Last"), lastW, 0, r => r.last == null ? "—" : fmtPrice(r.last, r.dp), "last", "last");
  const period = (k: keyof BoardInstrument, label: string, min: number) =>
    col(k, label, 80, min, r => pct(r[k] as number | null, 1), r => dir(r[k] as number | null), k);

  if (view === "Overview") return [
    last, change(t("Chg %")),
    col("turnover", t("Turnover"), 96, 620, r => compact(r.turnover), "q", "turnover"),
    ...(showEquityCols ? [col("turnPct", t("Turn %"), 76, 900, r => !isWatchlistEquityRow(r) ? "–" : orDash(r.turnPct, 2), "q", "turnPct")] : []),
    col("cap", t("Mkt cap"), 100, 900, r => compact(r.cap), "q", "cap"),
    col("ccy", t("Ccy"), 60, 900, r => r.ccy || "—", "q3"),
  ];
  if (view === "Performance") return [
    last, change(t("1D")), period("p5", t("5D"), 620), period("p1m", t("1M"), 620),
    period("p3m", t("3M"), 900), period("ytd", t("YTD"), 900), period("p1y", t("1Y"), 900),
    col("cap", t("Mkt cap"), 100, 900, r => compact(r.cap), "q", "cap"),
  ];
  return [
    last, change(t("Chg %")), col("cap", t("Mkt cap"), 100, 620, r => compact(r.cap), "q", "cap"),
    col("pe", t("P/E"), 76, 620, r => !isWatchlistEquityRow(r) ? "–" : orDash(r.pe, 1), "q", "pe"),
    col("pb", t("P/B"), 76, 900, r => !isWatchlistEquityRow(r) ? "–" : orDash(r.pb, 2), "q", "pb"),
    col("roe", t("ROE"), 76, 900, r => !isWatchlistEquityRow(r) ? "–" : r.roe == null ? "–" : `${num(r.roe, 1)}%`, "q", "roe"),
  ];
}

export function Watchlists({ width, keys, selectedId, onSelectList }: {
  width: number;
  keys: Keys;
  selectedId: string | null;
  onSelectList: (id: string | null) => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const narrow = width <= 1149;
  const [lists, setLists] = useState<WatchlistRecord[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [quotesById, setQuotesById] = useState<Record<string, { price?: number | null; pct?: number | null; change?: number | null }>>({});
  const [metricsById, setMetricsById] = useState<Record<string, Partial<BoardInstrument>>>({});
  const [perfFill, setPerfFill] = useState<PerformanceFillState | null>(null);
  const [view, setView] = useState<View>("Overview");
  const [selected, setSelected] = useState<string | null>(null);
  const [open, setOpen] = useState(!narrow);
  const [sort, setSort] = useState<Sort | null>(null);
  const [closedSections, setClosedSections] = useState<Set<string>>(() => new Set());
  const [barMode, setBarMode] = useState<BarMode>({ kind: "idle" });
  const [renamingSection, setRenamingSection] = useState<{ id: string; draft: string } | null>(null);
  const [suggestions, setSuggestions] = useState<{ instrument: Instrument; instrumentId: string; symbol: string; name: string; venueId: string }[]>([]);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const scroll = useRef<HTMLDivElement>(null);
  const addBoxRef = useRef<HTMLDivElement>(null);
  const quoteReqId = useRef(0);
  const perfReqId = useRef(0);
  const perfAbortRef = useRef<AbortController | null>(null);
  const metricsAbortsRef = useRef<Set<AbortController>>(new Set());
  const visibleFetchAbortRef = useRef<AbortController | null>(null);
  const fetchedVisibleRef = useRef<Set<string>>(new Set());
  const inflightVisibleRef = useRef<Set<string>>(new Set());
  const activeListRef = useRef<WatchlistRecord | null>(null);
  const viewRef = useRef<View>(view);
  viewRef.current = view;

  // Never keep right Detail drawer open by default in narrow half-screen mode.
  useEffect(() => {
    if (narrow) setOpen(false);
  }, [narrow]);

  useEffect(() => () => {
    perfAbortRef.current?.abort();
    metricsAbortsRef.current.forEach(c => c.abort());
    metricsAbortsRef.current.clear();
    visibleFetchAbortRef.current?.abort();
  }, []);

  useEffect(() => {
    let disposed = false;
    const opened = ctx.streams.subscribe("market.watchlists", {}, item => {
      if (disposed) return;
      const ev = item as unknown as WatchlistsStreamItem;
      if (ev.type === "snapshot") {
        setLists(ev.watchlists);
        setLoaded(true);
      } else if (ev.type === "watchlist") {
        setLoaded(true);
        setLists(prev => prev.some(w => w.id === ev.value.id)
          ? prev.map(w => w.id === ev.value.id ? ev.value : w)
          : [...prev, ev.value]);
      } else if (ev.type === "watchlist_removed") {
        setLists(prev => prev.filter(w => w.id !== ev.id));
      }
    }, { onEnd: err => { if (!disposed && err) { setProblem(err.message); setLoaded(true); } } }).then(
      sub => sub,
      err => { if (!disposed) { setProblem(errorText(err)); setLoaded(true); } return null; },
    );
    return () => { disposed = true; void opened.then(sub => sub?.close()); };
  }, [ctx]);

  const addingSym = barMode.kind === "add-symbol";
  const symDraft = addingSym ? barMode.draft : "";

  useEffect(() => {
    if (!addingSym) { setSuggestions([]); return; }
    const q = symDraft.trim();
    if (!q) { setSuggestions([]); return; }
    let alive = true;
    const timer = window.setTimeout(() => {
      void createClient(ctx)["instruments.search"]({ query: q, limit: 8 }).then(page => {
        if (!alive) return;
        setSuggestions(page.results.map(r => ({
          instrument: r.instrument,
          instrumentId: r.instrument.instrumentId,
          symbol: r.instrument.displaySymbol || r.instrument.symbol,
          name: r.instrument.name || r.instrument.symbol,
          venueId: r.instrument.venueId,
        })));
      }).catch(() => { if (alive) setSuggestions([]); });
    }, 140);
    return () => { alive = false; window.clearTimeout(timer); };
  }, [ctx, addingSym, symDraft]);

  useEffect(() => {
    if (!addingSym || !suggestions.length) return;
    const close = (event: PointerEvent) => {
      if (!addBoxRef.current?.contains(event.target as Node)) setSuggestions([]);
    };
    document.addEventListener("pointerdown", close, true);
    return () => document.removeEventListener("pointerdown", close, true);
  }, [addingSym, suggestions.length]);

  const activeList = useMemo(() => lists.find(w => w.id === selectedId) ?? lists[0] ?? null, [lists, selectedId]);
  activeListRef.current = activeList;

  // Reset transient editing state and stale metrics when switching to a different watchlist.
  useEffect(() => {
    perfAbortRef.current?.abort();
    perfAbortRef.current = null;
    metricsAbortsRef.current.forEach(c => c.abort());
    metricsAbortsRef.current.clear();
    setBarMode(prev => (prev.kind === "create-list" ? prev : { kind: "idle" }));
    setRenamingSection(null);
    setClosedSections(new Set());
    setProblem(null);
    setMetricsById({});
    setQuotesById({});
  }, [activeList?.id]);

  // 1 & 3. Paginate read_watchlist + subscribe to live quotes stream (does NOT tear down on view tab switch).
  useEffect(() => {
    setConfirmDeleteOpen(false);
    if (!activeList) {
      setQuotesById({});
      setMetricsById({});
      return;
    }
    const seq = ++quoteReqId.current;
    const listId = activeList.id;
    const allInsts = activeList.sections.flatMap(sec => sec.members.map(m => m.instrument));
    const allIds = [...new Set(allInsts.map(i => i.instrumentId))];

    if (!allIds.length) {
      setQuotesById({});
      setMetricsById({});
      return;
    }

    // 1. Paginate read_watchlist past 200 using nextCursor loop (up to 500 per page).
    void (async () => {
      const client = createClient(ctx);
      const map: Record<string, { price?: number | null; pct?: number | null; change?: number | null }> = {};
      let cursor: string | null | undefined = undefined;
      for (let page = 0; page < 50; page += 1) {
        const res = await client.read_watchlist({
          view: "one",
          watchlistId: listId,
          includeQuotes: true,
          limit: 500,
          ...(cursor ? { cursor } : {}),
        });
        if (quoteReqId.current !== seq || res.view !== "one") return;
        for (const m of res.members) {
          if (m.quote) {
            map[m.instrumentId] = {
              price: m.quote.price != null ? Number(m.quote.price) : null,
              pct: m.quote.changePercent != null ? Number(m.quote.changePercent) : null,
              change: m.quote.change != null ? Number(m.quote.change) : null,
            };
          }
        }
        setQuotesById(prev => ({ ...prev, ...map }));
        cursor = res.nextCursor;
        if (!cursor) break;
      }
    })().catch(() => undefined);

    // 3. Subscribe to live quotes stream for up to 500 instruments of the active watchlist.
    let disposed = false;
    const liveTargets = allInsts.slice(0, 500);
    const opened = ctx.streams.subscribe("market.quotes", { instruments: liveTargets } as unknown as Json, item => {
      if (disposed || quoteReqId.current !== seq) return;
      const ev = item as unknown as {
        type?: string;
        items?: { instrumentId: string; quote?: { price?: string | number | null; change?: string | number | null; changePercent?: string | number | null; changePct?: string | number | null } | null }[];
      };
      if (ev.type !== "quotes" || !ev.items?.length) return;
      setQuotesById(prev => {
        let changed = false;
        const next = { ...prev };
        for (const it of ev.items ?? []) {
          if (!it.quote) continue;
          const price = it.quote.price != null ? Number(it.quote.price) : prev[it.instrumentId]?.price ?? null;
          const rawPct = it.quote.changePercent ?? it.quote.changePct;
          const pctVal = rawPct != null ? Number(rawPct) : prev[it.instrumentId]?.pct ?? null;
          const change = it.quote.change != null ? Number(it.quote.change) : prev[it.instrumentId]?.change ?? null;
          next[it.instrumentId] = { price, pct: pctVal, change };
          changed = true;
        }
        return changed ? next : prev;
      });
    }).then(sub => sub, () => null);
    return () => {
      disposed = true;
      void opened.then(sub => sub?.close());
    };
  }, [ctx, activeList?.id, activeList?.revision]);

  // 2. Populate Overview/Performance/Fundamentals metrics (merges metrics across view switches without aborting same-list hydration).
  useEffect(() => {
    perfReqId.current += 1;
    setPerfFill(null);
    if (!activeList) return;
    const listId = activeList.id;
    const allInsts = activeList.sections.flatMap(sec => sec.members.map(m => m.instrument));
    const allIds = [...new Set(allInsts.map(i => i.instrumentId))];
    if (!allIds.length) return;

    const hasAnyEquity = allInsts.some(inst => {
      const mkt = venueToMarket(inst.venueId);
      return isWatchlistEquityRow({ market: mkt, crypto: mkt === "CR", assetClass: inst.assetClass, marketType: inst.marketType });
    });
    const viewParam = view === "Performance" ? "perf" : (view === "Fundamentals" && hasAnyEquity) ? "fund" : "overview";
    const initialVisibleIds = allIds.slice(0, 40);
    fetchedVisibleRef.current = new Set(initialVisibleIds);
    inflightVisibleRef.current = new Set();
    visibleFetchAbortRef.current?.abort();
    const ac = new AbortController();
    metricsAbortsRef.current.add(ac);
    const pSeq = perfReqId.current;
    void panelCall<{ metrics: Record<string, Partial<BoardInstrument>>; performanceFill?: PerformanceFillState | null }>(
      ctx, "board_watchlist_metrics", { instrumentIds: allIds, visibleIds: initialVisibleIds, view: viewParam }, ac.signal,
    ).then(res => {
      if (activeListRef.current?.id !== listId) return;
      if (res.metrics && Object.keys(res.metrics).length) {
        setMetricsById(prev => ({ ...prev, ...res.metrics }));
      }
      if (perfReqId.current === pSeq) {
        setPerfFill(viewRef.current === "Performance" ? (res.performanceFill ?? null) : null);
      }
    }).catch(err => {
      if (!isAbortError(err) && perfReqId.current === pSeq && activeListRef.current?.id === listId) {
        setProblem(errorText(err));
      }
    }).finally(() => {
      metricsAbortsRef.current.delete(ac);
    });
  }, [ctx, activeList?.id, activeList?.revision, view]);

  const pollPerfFill = useCallback(async () => {
    const curList = activeListRef.current;
    if (!curList || viewRef.current !== "Performance" || perfFill?.state !== "running") return;
    const listId = curList.id;
    const allIds = [...new Set(curList.sections.flatMap(sec => sec.members.map(m => m.instrument.instrumentId)))];
    if (!allIds.length) {
      setPerfFill(null);
      return;
    }
    perfAbortRef.current?.abort();
    const ac = new AbortController();
    perfAbortRef.current = ac;
    const seq = ++perfReqId.current;
    try {
      const res = await panelCall<{ metrics: Record<string, Partial<BoardInstrument>>; performanceFill?: PerformanceFillState | null }>(
        ctx, "board_watchlist_metrics", { instrumentIds: allIds, visibleIds: allIds.slice(0, 40), view: "perf" }, ac.signal,
      );
      const latestList = activeListRef.current;
      const latestCount = latestList ? latestList.sections.reduce((acc, s) => acc + s.members.length, 0) : 0;
      if (!shouldApplyPerfFillResponse({
        requestSeq: seq,
        currentSeq: perfReqId.current,
        requestListId: listId,
        activeListId: latestList?.id ?? null,
        activeListCount: latestCount,
        activeView: viewRef.current,
      })) {
        return;
      }
      setMetricsById(res.metrics ?? {});
      setPerfFill(res.performanceFill ?? null);
    } catch (err) {
      if (!isAbortError(err) && perfReqId.current === seq) {
        setProblem(errorText(err));
      }
    }
  }, [ctx, perfFill?.state]);

  const activeMemberCount = useMemo(
    () => (activeList ? activeList.sections.reduce((acc, s) => acc + s.members.length, 0) : 0),
    [activeList],
  );

  useBoardPoll(
    pollPerfFill,
    2500,
    Boolean(activeList && activeMemberCount > 0 && view === "Performance" && perfFill?.state === "running"),
  );

  const sectionById = useMemo(
    () => new Map((activeList?.sections ?? []).map(sec => [sec.id, sec])),
    [activeList],
  );

  const existingIds = useMemo(
    () => new Set((activeList?.sections ?? []).flatMap(sec => sec.members.map(m => m.instrument.instrumentId))),
    [activeList],
  );

  const groups: Group<BoardInstrument>[] = useMemo(() => {
    if (!activeList) return [];
    return activeList.sections.map(sec => ({
      id: sec.id,
      name: sectionDisplayName(sec.name),
      rows: sec.members.map(m => {
        const inst = m.instrument;
        const mkt = venueToMarket(inst.venueId);
        const q = quotesById[inst.instrumentId];
        const met = metricsById[inst.instrumentId];
        const lastPx = q?.price ?? met?.last ?? null;
        const ac = String(inst.assetClass ?? "").toLowerCase();
        const mt = String(inst.marketType ?? "").toLowerCase();
        const rowKind: BoardInstrument["kind"] = met?.kind
          ?? (ac === "index"
            ? "index"
            : mkt === "CR"
              ? (mt === "swap" || mt === "perpetual" || mt === "perp" || (mt !== "spot" && isCryptoDerivativeSymbol(inst.symbol)) ? "perp" : "spot")
              : mkt === "FX" || NON_EQUITY_ASSET_CLASSES.has(ac) || mt === "future" || mt === "cfd" || mt === "option"
                ? "fx"
                : "equity");
        return {
          ...met,
          instrumentId: inst.instrumentId,
          symbol: inst.displaySymbol || inst.symbol,
          code: inst.displaySymbol || inst.symbol,
          name: inst.name || inst.displaySymbol || inst.symbol,
          market: mkt,
          venue: inst.venueId,
          kind: rowKind,
          assetClass: inst.assetClass ?? met?.assetClass ?? null,
          marketType: inst.marketType ?? met?.marketType ?? null,
          ccy: resolveWatchlistCurrency(inst, mkt, met?.ccy),
          dp: priceDp(lastPx, met?.dp ?? (mkt === "FX" ? 4 : 2)),
          sym: mkt === "US" || mkt === "CR",
          crypto: mkt === "CR",
          last: lastPx,
          pct: q?.pct ?? met?.pct ?? null,
          chg: q?.change ?? met?.chg ?? null,
        };
      }),
    }));
  }, [activeList, quotesById, metricsById]);

  const allRows = useMemo(() => groups.flatMap(g => g.rows), [groups]);
  const hasEquityRows = useMemo(
    () => allRows.length === 0 || allRows.some(isWatchlistEquityRow),
    [allRows],
  );
  const effectiveView: View = !hasEquityRows && view === "Fundamentals" ? "Overview" : view;

  useEffect(() => {
    if (!hasEquityRows && view === "Fundamentals") {
      setView("Overview");
      setSort(null);
    } else if (!hasEquityRows && sort?.key && EQUITY_ONLY_SORT_KEYS.has(sort.key)) {
      setSort(null);
    }
  }, [hasEquityRows, view, sort?.key]);

  const removeSingleRow = useCallback(async (row: BoardInstrument) => {
    if (!activeList) return;
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({
        operation: buildRemoveWatchlistItemOp(activeList.id, activeList.revision, row),
      });
    } catch (err) {
      setProblem(errorText(err));
    }
  }, [ctx, activeList]);

  const tableWidth = Math.max(300, width - (open && !narrow ? 440 : 0));
  const widths = watchlistColumnWidths(tableWidth, narrow);
  const shown = columns(effectiveView, widths.lastW, widths.pctW, hasEquityRows).filter(([, min]) => tableWidth >= min).map(([column]) => column);
  const sparkCol: Column<BoardInstrument> = {
    key: "spark", label: t("Today"), w: widths.sparkW, thCls: "spark", cls: "spark",
    cell: r => <Spark r={r} w={widths.sparkSvgW} />,
  };
  const nameCol: Column<BoardInstrument> = {
    key: "name", label: t("Instrument"), w: widths.nameW,
    sort: r => r.symbol,
    cell: r => <InstCell r={r} />,
  };
  const removeCol: Column<BoardInstrument> = {
    key: "remove",
    label: "",
    w: widths.removeW,
    cls: "mkb-w-rm-col",
    cell: r => (
      <span className="mkb-w-row-rm" onClick={e => e.stopPropagation()}>
        <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => void removeSingleRow(r)} />
      </span>
    ),
  };
  const allCols = [nameCol, sparkCol, ...shown, removeCol];
  const totalW = allCols.reduce((a, c) => a + c.w, 0) + 8;
  const fixed = totalW + 16 <= tableWidth;

  const visibleRows = groups.flatMap(g => closedSections.has(g.id ?? g.name) ? [] : ordered(g.rows, allCols, sort));
  const visibleRowIdsKey = visibleRows.map(r => r.instrumentId || "").join(",");
  const visibleRowsRef = useRef(visibleRows);
  visibleRowsRef.current = visibleRows;
  const metricsByIdRef = useRef(metricsById);
  metricsByIdRef.current = metricsById;

  // Bounded enrichment of intraday sparklines for rows scrolled into view beyond the initial slice.
  useEffect(() => {
    const el = scroll.current;
    if (!el || !activeList) return;
    let timer: number | null = null;
    const listId = activeList.id;
    const viewParam = effectiveView === "Performance" ? "perf" : effectiveView === "Fundamentals" ? "fund" : "overview";
    const requestVisible = () => {
      const rows = visibleRowsRef.current;
      if (!rows.length) return;
      const rowH = 26;
      const start = Math.max(0, Math.floor(el.scrollTop / rowH) - 6);
      const count = Math.max(20, Math.ceil((el.clientHeight || 600) / rowH) + 12);
      const sliceIds = rows
        .slice(start, start + count)
        .map(r => r.instrumentId)
        .filter((id): id is string => Boolean(id));
      const needed = sliceIds
        .filter(id => !fetchedVisibleRef.current.has(id) && !inflightVisibleRef.current.has(id) && !(metricsByIdRef.current[id]?.intradaySpark?.length))
        .slice(0, 40);
      if (!needed.length) return;
      visibleFetchAbortRef.current?.abort();
      inflightVisibleRef.current.clear();
      needed.forEach(id => inflightVisibleRef.current.add(id));
      const ac = new AbortController();
      visibleFetchAbortRef.current = ac;
      void panelCall<{ metrics: Record<string, Partial<BoardInstrument>> }>(
        ctx, "board_watchlist_metrics", { instrumentIds: needed, visibleIds: needed, view: viewParam }, ac.signal,
      ).then(res => {
        if (activeListRef.current?.id !== listId || ac.signal.aborted) return;
        needed.forEach(id => fetchedVisibleRef.current.add(id));
        if (res.metrics && Object.keys(res.metrics).length) {
          setMetricsById(prev => ({ ...prev, ...res.metrics }));
        }
      }).catch(() => undefined).finally(() => {
        needed.forEach(id => inflightVisibleRef.current.delete(id));
      });
    };
    const onScroll = () => {
      if (timer != null) window.clearTimeout(timer);
      timer = window.setTimeout(requestVisible, 220);
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    timer = window.setTimeout(requestVisible, 220);
    return () => {
      el.removeEventListener("scroll", onScroll);
      if (timer != null) window.clearTimeout(timer);
    };
  }, [ctx, activeList?.id, view, visibleRowIdsKey]);

  const current = allRows.find(r => rowKey(r) === selected) ?? visibleRows[0] ?? null;
  const activeKey = current ? rowKey(current) : null;

  const effectiveAddSectionId = useMemo(() => {
    if (!activeList || barMode.kind !== "add-symbol") return null;
    if (barMode.sectionId && activeList.sections.some(s => s.id === barMode.sectionId)) {
      return barMode.sectionId;
    }
    return activeList.sections[0]?.id ?? null;
  }, [activeList, barMode]);

  const targetAddSection = effectiveAddSectionId ? sectionById.get(effectiveAddSectionId) ?? null : null;

  const move = (step: number) => {
    if (!visibleRows.length) return;
    const at = visibleRows.findIndex(r => rowKey(r) === activeKey);
    const next = visibleRows[Math.max(0, Math.min(visibleRows.length - 1, (at < 0 ? 0 : at) + step))];
    if (next) setSelected(rowKey(next));
  };

  keys.current = event => {
    if (event.key === "Escape") {
      if (confirmDeleteOpen) { setConfirmDeleteOpen(false); return true; }
      if (renamingSection) { setRenamingSection(null); setProblem(null); return true; }
      if (barMode.kind !== "idle") { setBarMode({ kind: "idle" }); setSuggestions([]); setProblem(null); return true; }
      if (open) { setOpen(false); return true; }
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") { move(event.key === "ArrowDown" ? 1 : -1); return true; }
    if (event.key === "Enter" && current) { openInstrumentInChart(ctx, current); return true; }
    if (event.key === " ") { setOpen(v => !v); return true; }
    return false;
  };

  const openBar = (next: BarMode) => {
    if (narrow) setOpen(false);
    setRenamingSection(null);
    setProblem(null);
    setSuggestions([]);
    setBarMode(next);
  };

  const openAddSymbol = (sectionId?: string | null) => {
    if (!activeList) return;
    const resolved = sectionId !== undefined ? sectionId : resolveDefaultAddSectionId(activeList.sections, activeKey);
    openBar({ kind: "add-symbol", draft: "", sectionId: resolved });
  };

  const createList = async () => {
    if (barMode.kind !== "create-list") return;
    const name = barMode.draft.trim();
    if (!name) return;
    setProblem(null);
    try {
      const res = await createClient(ctx).write_watchlist({ operation: { op: "create", name, sections: [{ name: "" }] } });
      if (res.watchlist) onSelectList(res.watchlist.id);
      setBarMode({ kind: "idle" });
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const renameList = async () => {
    if (barMode.kind !== "rename-list" || !activeList) return;
    const name = barMode.draft.trim();
    if (!name) return;
    if (name === activeList.name) {
      setBarMode({ kind: "idle" });
      return;
    }
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({
        operation: buildRenameWatchlistOp(activeList.id, activeList.revision, name),
      });
      setBarMode({ kind: "idle" });
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const createSection = async () => {
    if (barMode.kind !== "add-section" || !activeList) return;
    const result = addWatchlistSection(activeList.sections, barMode.draft);
    if (!result.ok) {
      if (result.reason === "duplicate") {
        setProblem(t("Section \"{name}\" already exists", { name: barMode.draft.trim() }));
      }
      return;
    }
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({
        operation: buildUpdateSectionsOp(activeList.id, activeList.revision, result.sections),
      });
      setBarMode({ kind: "idle" });
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const commitRenameSection = async () => {
    if (!renamingSection || !activeList) return;
    const result = renameWatchlistSection(activeList.sections, renamingSection.id, renamingSection.draft);
    if (!result.ok) {
      if (result.reason === "duplicate") {
        setProblem(t("Section \"{name}\" already exists", { name: renamingSection.draft.trim() }));
      }
      return;
    }
    setProblem(null);
    if (!result.changed) {
      setRenamingSection(null);
      return;
    }
    try {
      await createClient(ctx).write_watchlist({
        operation: buildUpdateSectionsOp(activeList.id, activeList.revision, result.sections),
      });
      setRenamingSection(null);
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const removeSection = async (sectionId: string) => {
    if (!activeList) return;
    const result = deleteWatchlistSection(activeList.sections, sectionId);
    if (!result.changed) return;
    setProblem(null);
    if (renamingSection?.id === sectionId) setRenamingSection(null);
    try {
      await createClient(ctx).write_watchlist({
        operation: buildUpdateSectionsOp(activeList.id, activeList.revision, result.sections),
      });
      setClosedSections(prev => {
        if (!prev.has(sectionId)) return prev;
        const next = new Set(prev);
        next.delete(sectionId);
        return next;
      });
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const addSymbol = async (target?: { symbol?: string; instrument?: Instrument }) => {
    const sym = (target?.symbol ?? symDraft).trim();
    const inst = target?.instrument;
    if ((!sym && !inst) || !activeList) return;
    const built = buildAddWatchlistItemOp(activeList, inst ? { instrument: inst } : { symbol: sym }, effectiveAddSectionId);
    if (!built.ok) {
      const label = inst?.displaySymbol || inst?.symbol || sym;
      setProblem(
        built.existingSection.name
          ? t("{symbol} is already in {section}", { symbol: label, section: localizeDefaultName(built.existingSection.name) })
          : t("{symbol} is already in this watchlist", { symbol: label }),
      );
      return;
    }
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({ operation: built.operation });
      if (effectiveAddSectionId) {
        setClosedSections(prev => {
          if (!prev.has(effectiveAddSectionId)) return prev;
          const next = new Set(prev);
          next.delete(effectiveAddSectionId);
          return next;
        });
      }
      setSuggestions([]);
      setBarMode({ kind: "idle" });
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const handleRowDrop = async (drop: RowDropTarget) => {
    if (!activeList) return;
    const visibleOrderBySectionId = sort
      ? Object.fromEntries(groups.map(g => [g.id ?? g.name, ordered(g.rows, allCols, sort).map(rowKey)]))
      : undefined;
    const result = moveInstrumentByDrop(activeList.sections, drop, visibleOrderBySectionId);
    if (!result.changed) return;
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({
        operation: buildUpdateSectionsOp(activeList.id, activeList.revision, result.sections),
      });
      if (sort) setSort(null);
      setClosedSections(prev => {
        if (!prev.has(drop.targetGroupId)) return prev;
        const next = new Set(prev);
        next.delete(drop.targetGroupId);
        return next;
      });
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const confirmDeleteList = async () => {
    if (!activeList) return;
    setDeleting(true);
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({ operation: { op: "delete", watchlistId: activeList.id } });
      setConfirmDeleteOpen(false);
      if (selectedId === activeList.id) onSelectList(null);
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setDeleting(false);
    }
  };

  const startPerfFillNow = () => {
    if (!activeList) return;
    const listId = activeList.id;
    const allIds = [...new Set(activeList.sections.flatMap(sec => sec.members.map(m => m.instrument.instrumentId)))];
    if (!allIds.length) return;
    perfAbortRef.current?.abort();
    const ac = new AbortController();
    perfAbortRef.current = ac;
    const seq = ++perfReqId.current;
    void panelCall<{ metrics: Record<string, Partial<BoardInstrument>>; performanceFill?: PerformanceFillState | null }>(
      ctx, "board_watchlist_metrics", { instrumentIds: allIds, visibleIds: allIds.slice(0, 40), view: "perf", startFill: true }, ac.signal,
    ).then(res => {
      const latestList = activeListRef.current;
      const latestCount = latestList ? latestList.sections.reduce((acc, s) => acc + s.members.length, 0) : 0;
      if (!shouldApplyPerfFillResponse({
        requestSeq: seq,
        currentSeq: perfReqId.current,
        requestListId: listId,
        activeListId: latestList?.id ?? null,
        activeListCount: latestCount,
        activeView: viewRef.current,
      })) return;
      setMetricsById(res.metrics ?? {});
      setPerfFill(res.performanceFill ?? null);
    }).catch(err => {
      if (!isAbortError(err)) setProblem(errorText(err));
    });
  };

  const listItems: TxMenuItem[] = [
    ...lists.map(w => ({ id: w.id, label: localizeDefaultName(w.name), checked: w.id === activeList?.id, onSelect: () => onSelectList(w.id) })),
    { id: "__new__", label: t("New watchlist"), icon: "plus", separated: true, onSelect: () => openBar({ kind: "create-list", draft: "" }) },
    ...(activeList ? [
      { id: "__rename__", label: t("Rename list…"), icon: "edit" as const, onSelect: () => openBar({ kind: "rename-list", draft: activeList.name }) },
      { id: "__add_section__", label: t("Add section…"), icon: "layers" as const, onSelect: () => openBar({ kind: "add-section", draft: "" }) },
    ] : []),
  ];

  const activeName = activeList ? localizeDefaultName(activeList.name) : t("Watchlists");
  const showEmpty = activeList ? shouldShowEmptyWatchlist(activeList.sections) : false;

  const renderGroupLabel = (group: Group<BoardInstrument>) => {
    const secId = group.id ?? group.name;
    if (!renamingSection || renamingSection.id !== secId) return group.name;
    return (
      <span className="mkb-w-sec-edit" onClick={e => e.stopPropagation()}>
        <TxInput
          autoFocus
          aria-label={t("Section name")}
          placeholder={t("Section name")}
          value={renamingSection.draft}
          onChange={e => setRenamingSection({ ...renamingSection, draft: e.target.value })}
          onKeyDown={e => {
            if (e.key === "Enter") { e.preventDefault(); void commitRenameSection(); }
            if (e.key === "Escape") { e.preventDefault(); setRenamingSection(null); setProblem(null); }
          }}
        />
        <TxIconButton size="sm" icon="check" label={t("Save")} disabled={!renamingSection.draft.trim()} onClick={() => void commitRenameSection()} />
        <TxIconButton size="sm" icon="close" label={t("Cancel")} onClick={() => { setRenamingSection(null); setProblem(null); }} />
      </span>
    );
  };

  const renderGroupActions = (group: Group<BoardInstrument>) => {
    const secId = group.id ?? group.name;
    if (renamingSection?.id === secId) return null;
    const rawSec = sectionById.get(secId);
    const isNamed = Boolean(rawSec && rawSec.name.trim().length > 0);
    const canDelete = isNamed || Boolean(activeList && activeList.sections.length > 1 && rawSec && rawSec.members.length === 0);
    return <>
      <TxIconButton size="sm" icon="plus" label={t("Add to section")} onClick={() => openAddSymbol(secId)} />
      <TxIconButton size="sm" icon="edit" label={t("Rename section")} onClick={() => {
        setBarMode({ kind: "idle" });
        setProblem(null);
        setRenamingSection({ id: secId, draft: rawSec?.name ?? "" });
      }} />
      {canDelete && <TxIconButton size="sm" icon="trash" label={t("Delete section")} onClick={() => void removeSection(secId)} />}
    </>;
  };

  return <div className="mkb-w" data-narrow={narrow ? "" : undefined}>
    <div className="mkb-w-main">
      <div className="mkb-w-bar">
        <TxMenu label={t("Watchlists")} items={listItems} trigger={
          <TxButton variant="row" className="mkb-w-title">
            <span className="mkb-w-name">{activeName}</span>
            <span className="mkb-w-n">{allRows.length}</span>
            <TxIcon name="chevron-down" />
          </TxButton>
        } />
        <TxSegmented value={effectiveView} onChange={next => { setView(next); setSort(null); }}
          options={[
            { value: "Overview", label: t("Overview") },
            { value: "Performance", label: t("Performance") },
            ...(hasEquityRows ? [{ value: "Fundamentals" as const, label: t("Fundamentals") }] : []),
          ]} />
        <div className="mkb-end">
          {barMode.kind === "create-list" ? <>
            <div className="mkb-w-add">
              <TxInput autoFocus value={barMode.draft} onChange={e => setBarMode({ ...barMode, draft: e.target.value })} placeholder={t("List name")}
                onKeyDown={e => { if (e.key === "Enter") void createList(); if (e.key === "Escape") { setBarMode({ kind: "idle" }); setProblem(null); } }} />
            </div>
            <TxButton size="sm" variant="primary" disabled={!barMode.draft.trim()} onClick={() => void createList()}><span>{t("Create")}</span></TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => { setBarMode({ kind: "idle" }); setProblem(null); }}><span>{t("Cancel")}</span></TxButton>
          </> : barMode.kind === "rename-list" ? <>
            <div className="mkb-w-add">
              <TxInput autoFocus value={barMode.draft} onChange={e => setBarMode({ ...barMode, draft: e.target.value })} placeholder={t("List name")}
                onKeyDown={e => { if (e.key === "Enter") void renameList(); if (e.key === "Escape") { setBarMode({ kind: "idle" }); setProblem(null); } }} />
            </div>
            <TxButton size="sm" variant="primary" disabled={!barMode.draft.trim()} onClick={() => void renameList()}><span>{t("Save")}</span></TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => { setBarMode({ kind: "idle" }); setProblem(null); }}><span>{t("Cancel")}</span></TxButton>
          </> : barMode.kind === "add-section" ? <>
            <div className="mkb-w-add">
              <TxInput autoFocus value={barMode.draft} onChange={e => setBarMode({ ...barMode, draft: e.target.value })} placeholder={t("Section name")}
                onKeyDown={e => { if (e.key === "Enter") void createSection(); if (e.key === "Escape") { setBarMode({ kind: "idle" }); setProblem(null); } }} />
            </div>
            <TxButton size="sm" variant="primary" disabled={!barMode.draft.trim()} onClick={() => void createSection()}><span>{t("Add")}</span></TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => { setBarMode({ kind: "idle" }); setProblem(null); }}><span>{t("Cancel")}</span></TxButton>
          </> : barMode.kind === "add-symbol" ? <>
            {activeList && activeList.sections.length > 1 && (
              <TxSelect
                aria-label={t("Target section")}
                className="mkb-w-sec-pick"
                value={effectiveAddSectionId ?? ""}
                onChange={e => setBarMode({ ...barMode, sectionId: e.target.value })}
              >
                {activeList.sections.map(sec => (
                  <option key={sec.id} value={sec.id}>{sectionDisplayName(sec.name)}</option>
                ))}
              </TxSelect>
            )}
            <div className="mkb-w-add" ref={addBoxRef}>
              <TxInput
                autoFocus
                value={barMode.draft}
                onChange={e => setBarMode({ ...barMode, draft: e.target.value })}
                placeholder={targetAddSection?.name
                  ? t("Add to {section}…", { section: localizeDefaultName(targetAddSection.name) })
                  : t("Symbol (e.g. AAPL)")}
                onKeyDown={e => {
                  if (e.key === "Enter") {
                    if (suggestions.length) void addSymbol({ instrument: suggestions[0].instrument });
                    else void addSymbol();
                  }
                  if (e.key === "Escape") { setBarMode({ kind: "idle" }); setSuggestions([]); setProblem(null); }
                }}
              />
              {suggestions.length > 0 && (
                <div className="tx-menu tx-glass mkb-w-suggest" role="listbox" aria-label={t("Add instruments")}>
                  {suggestions.map(item => (
                    <div key={item.instrumentId} className="tx-menu-item" role="option"
                      onClick={() => void addSymbol({ instrument: item.instrument })}>
                      <span className="tx-menu-text">
                        <b>{item.symbol}</b>
                        <span className="mkb-num">{item.name}</span>
                      </span>
                      {existingIds.has(item.instrumentId) && <span className="mkb-w-suggest-tag">{t("Added")}</span>}
                      <span className="w">{item.venueId}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
            <TxButton size="sm" variant="primary" disabled={!barMode.draft.trim()} onClick={() => void addSymbol()}><span>{t("Add")}</span></TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => { setBarMode({ kind: "idle" }); setSuggestions([]); setProblem(null); }}><span>{t("Cancel")}</span></TxButton>
          </> : <>
            {activeList && <TxButton size="sm" onClick={() => openAddSymbol()}><TxIcon name="plus" /><span>{t("Add")}</span></TxButton>}
            {activeList && <TxButton size="sm" variant="quiet" onClick={() => openBar({ kind: "add-section", draft: "" })}><span>{t("Add section")}</span></TxButton>}
            {activeList && <TxIconButton size="sm" icon="trash" label={t("Delete watchlist")} onClick={() => setConfirmDeleteOpen(true)} />}
            <TxIconButton size="sm" icon="sidebar" label={t("Detail")} aria-pressed={open} onClick={() => setOpen(v => !v)} />
          </>}
        </div>
      </div>
      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
      {view === "Performance" && allRows.length > 0 && perfFill && <div className="mkb-perf-bar">
        {perfFill.state === "prompt" ? <>
          <span>{t("{missing} of {total} instruments need 1-year daily history · about {min} min", {
            missing: perfFill.missing, total: perfFill.total, min: Math.max(1, Math.round(perfFill.estimatedSeconds / 60)),
          })}</span>
          <TxButton size="sm" variant="primary" onClick={startPerfFillNow}><span>{t("Start now")}</span></TxButton>
        </> : <>
          <span>{t("Fetching 1-year daily bars ({done}/{total})…", { done: perfFill.done ?? 0, total: perfFill.missing })}</span>
          <TxProgress value={perfFill.missing > 0 ? Math.min(99, Math.round(((perfFill.done ?? 0) / perfFill.missing) * 100)) : 10} />
        </>}
      </div>}
      <div className="mkb-w-body">
        <div className="mkb-scroll" ref={scroll}>
          {!loaded ? (
            <TxEmpty title={t("Loading…")} />
          ) : !activeList ? (
            <TxEmpty title={t("No watchlists yet")} action={<TxButton variant="primary" onClick={() => openBar({ kind: "create-list", draft: "" })}><TxIcon name="plus" /><span>{t("New watchlist")}</span></TxButton>} />
          ) : showEmpty ? (
            <TxEmpty title={t("Nothing in this list yet")} action={<TxButton variant="primary" onClick={() => openAddSymbol()}><TxIcon name="plus" /><span>{t("Add instruments")}</span></TxButton>} />
          ) : (
            <QuoteTable
              columns={allCols}
              groups={groups}
              rowKey={rowKey}
              selected={activeKey}
              width={fixed ? totalW : null}
              off={halted}
              onPick={r => { setSelected(rowKey(r)); setOpen(true); }}
              sort={sort}
              onSort={k => setSort(nextSort(sort, k))}
              closed={closedSections}
              onToggle={section => setClosedSections(value => { const next = new Set(value); if (next.has(section)) next.delete(section); else next.add(section); return next; })}
              renderGroupLabel={renderGroupLabel}
              renderGroupActions={renderGroupActions}
              onRowDrop={drop => void handleRowDrop(drop)}
            />
          )}
        </div>
        {open && narrow && current && <div className="mkb-drawer-scrim" onClick={() => setOpen(false)} />}
        {open && narrow && current && <Detail place="drawer" r={current} w={360} nav onMove={move} onClose={() => setOpen(false)} />}
      </div>
    </div>
    {open && !narrow && current && <Detail place="side" r={current} w={412} onMove={move} onClose={() => setOpen(false)} />}
    <TxDialog
      open={confirmDeleteOpen && Boolean(activeList)}
      onOpenChange={next => { if (!next) setConfirmDeleteOpen(false); }}
      title={t("Delete watchlist")}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" disabled={deleting} onClick={() => setConfirmDeleteOpen(false)}><span>{t("Cancel")}</span></TxButton>
        <TxButton size="sm" variant="primary" loading={deleting} disabled={deleting} onClick={() => void confirmDeleteList()}><span>{t("Delete")}</span></TxButton>
      </>}
    >
      <p className="mkb-w-confirm">{activeList ? formatDeleteWatchlistConfirm(activeName, allRows.length) : ""}</p>
    </TxDialog>
  </div>;
}
