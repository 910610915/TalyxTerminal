/* Live Watchlists page: workspace-isolated watchlists, User Rule 2 (hover quick-remove without confirm,
   whole-list delete confirmation showing name & count, half-screen drawer below toolbar never covering + Add / Chg %,
   race-safe perfFill polling with empty-list reset, and deduplicated instrument labels). */
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxDialog, TxEmpty, TxIcon, TxIconButton, TxInput, TxMenu,
  TxProgress, TxSegmented, type Json,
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
import { nextSort, ordered, QuoteTable, type Column, type Group, type Sort } from "./QuoteTable";
import { isAbortError } from "./screenerModel";
import type { BoardInstrument, MarketCode, PerformanceFillState } from "./types";
import {
  buildRemoveWatchlistItemOp, formatDeleteWatchlistConfirm, shouldApplyPerfFillResponse,
  watchlistColumnWidths,
} from "./watchlistHelpers";

type WatchlistsStreamItem = ContractTypes["stream:watchlists"]["item"];
type WatchlistRecord = Extract<WatchlistsStreamItem, { type: "watchlist" }>["value"];
type View = "Overview" | "Performance" | "Fundamentals";

const orDash = (v: number | null | undefined, dp: number) => (v == null || !Number.isFinite(v) ? "–" : num(v, dp));
const rowKey = (r: BoardInstrument) => r.instrumentId || r.code;
const localizeDefaultName = (name: string) =>
  name === "Watchlist" ? t("Watchlist")
    : name === "Crypto" ? t("Crypto")
    : name === "Stocks" ? t("Stocks")
    : name;

function venueToMarket(venue: string): MarketCode {
  if (venue === "CN") return "CN";
  if (venue === "HK") return "HK";
  if (venue === "US") return "US";
  if (venue === "FX" || venue.startsWith("mt5:")) return "FX";
  return "CR";
}

function columns(view: View, lastW: number, pctW: number): [Column<BoardInstrument>, number][] {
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
    col("turnPct", t("Turn %"), 76, 900, r => r.crypto ? "–" : orDash(r.turnPct, 2), "q", "turnPct"),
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
    col("pe", t("P/E"), 76, 620, r => r.crypto ? "–" : orDash(r.pe, 1), "q", "pe"),
    col("pb", t("P/B"), 76, 900, r => r.crypto ? "–" : orDash(r.pb, 2), "q", "pb"),
    col("roe", t("ROE"), 76, 900, r => r.crypto ? "–" : r.roe == null ? "–" : `${num(r.roe, 1)}%`, "q", "roe"),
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
  const [creating, setCreating] = useState(false);
  const [draftName, setDraftName] = useState("");
  const [addingSym, setAddingSym] = useState(false);
  const [symDraft, setSymDraft] = useState("");
  const [suggestions, setSuggestions] = useState<{ instrument: Instrument; instrumentId: string; symbol: string; name: string; venueId: string }[]>([]);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const scroll = useRef<HTMLDivElement>(null);
  const addBoxRef = useRef<HTMLDivElement>(null);
  const quoteReqId = useRef(0);
  const perfReqId = useRef(0);
  const perfAbortRef = useRef<AbortController | null>(null);
  const activeListRef = useRef<WatchlistRecord | null>(null);
  const viewRef = useRef<View>(view);
  viewRef.current = view;

  // Never keep right Detail drawer open by default in narrow half-screen mode.
  useEffect(() => {
    if (narrow) setOpen(false);
  }, [narrow]);

  useEffect(() => () => {
    perfAbortRef.current?.abort();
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

  useEffect(() => {
    // Abort any in-flight perfFill poll and reset stale progress bar immediately on list/view switch.
    perfAbortRef.current?.abort();
    perfAbortRef.current = null;
    perfReqId.current += 1;
    setPerfFill(null);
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

    // 2. Populate Overview/Performance/Fundamentals metrics (with abort & cross-list race guard).
    const viewParam = view === "Performance" ? "perf" : view === "Fundamentals" ? "fund" : "overview";
    const ac = new AbortController();
    perfAbortRef.current = ac;
    const pSeq = ++perfReqId.current;
    void panelCall<{ metrics: Record<string, Partial<BoardInstrument>>; performanceFill?: PerformanceFillState | null }>(
      ctx, "board_watchlist_metrics", { instrumentIds: allIds, view: viewParam }, ac.signal,
    ).then(res => {
      if (quoteReqId.current !== seq || perfReqId.current !== pSeq) return;
      setMetricsById(res.metrics ?? {});
      setPerfFill(view === "Performance" ? (res.performanceFill ?? null) : null);
    }).catch(err => {
      if (!isAbortError(err) && quoteReqId.current === seq) {
        setProblem(errorText(err));
      }
    });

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
      ac.abort();
      void opened.then(sub => sub?.close());
    };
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
        ctx, "board_watchlist_metrics", { instrumentIds: allIds, view: "perf" }, ac.signal,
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

  const groups: Group<BoardInstrument>[] = useMemo(() => {
    if (!activeList) return [];
    return activeList.sections.map(sec => ({
      name: sec.name ? localizeDefaultName(sec.name) : t("Watchlist"),
      rows: sec.members.map(m => {
        const inst = m.instrument;
        const mkt = venueToMarket(inst.venueId);
        const q = quotesById[inst.instrumentId];
        const met = metricsById[inst.instrumentId];
        const lastPx = q?.price ?? met?.last ?? null;
        return {
          ...met,
          instrumentId: inst.instrumentId,
          symbol: inst.displaySymbol || inst.symbol,
          code: inst.displaySymbol || inst.symbol,
          name: inst.name || inst.displaySymbol || inst.symbol,
          market: mkt,
          venue: inst.venueId,
          ccy: inst.quote || (mkt === "CN" ? "CNY" : mkt === "HK" ? "HKD" : "USD"),
          dp: priceDp(lastPx, mkt === "FX" ? 4 : 2),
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
  const shown = columns(view, widths.lastW, widths.pctW).filter(([, min]) => tableWidth >= min).map(([column]) => column);
  const sparkCol: Column<BoardInstrument> = {
    key: "spark", label: t("Today"), w: widths.sparkW, thCls: "spark", cls: "spark",
    cell: r => <Spark r={r} w={widths.sparkSvgW} />,
  };
  const nameCol: Column<BoardInstrument> = {
    key: "name", label: t("Instrument"), w: widths.nameW,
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

  const visibleRows = groups.flatMap(g => closedSections.has(g.name) ? [] : ordered(g.rows, allCols, sort));
  const current = allRows.find(r => rowKey(r) === selected) ?? visibleRows[0] ?? null;
  const activeKey = current ? rowKey(current) : null;

  const move = (step: number) => {
    if (!visibleRows.length) return;
    const at = visibleRows.findIndex(r => rowKey(r) === activeKey);
    const next = visibleRows[Math.max(0, Math.min(visibleRows.length - 1, (at < 0 ? 0 : at) + step))];
    if (next) setSelected(rowKey(next));
  };

  keys.current = event => {
    if (event.key === "Escape") {
      if (confirmDeleteOpen) { setConfirmDeleteOpen(false); return true; }
      if (open) { setOpen(false); return true; }
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") { move(event.key === "ArrowDown" ? 1 : -1); return true; }
    if (event.key === "Enter" && current) { openInstrumentInChart(ctx, current); return true; }
    if (event.key === " ") { setOpen(v => !v); return true; }
    return false;
  };

  const createList = async () => {
    const name = draftName.trim();
    if (!name) return;
    setProblem(null);
    try {
      const res = await createClient(ctx).write_watchlist({ operation: { op: "create", name, sections: [{ name: "" }] } });
      if (res.watchlist) onSelectList(res.watchlist.id);
      setDraftName("");
      setCreating(false);
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const addSymbol = async (target?: { symbol?: string; instrument?: Instrument }) => {
    const sym = (target?.symbol ?? symDraft).trim();
    const inst = target?.instrument;
    if ((!sym && !inst) || !activeList) return;
    setProblem(null);
    try {
      await createClient(ctx).write_watchlist({
        operation: {
          op: "update",
          watchlistId: activeList.id,
          revision: activeList.revision,
          add: [inst ? { instrument: inst } : { symbol: sym }],
        },
      });
      setSymDraft("");
      setSuggestions([]);
      setAddingSym(false);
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
      ctx, "board_watchlist_metrics", { instrumentIds: allIds, view: "perf", startFill: true }, ac.signal,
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

  const listItems = [
    ...lists.map(w => ({ id: w.id, label: localizeDefaultName(w.name), checked: w.id === activeList?.id, onSelect: () => onSelectList(w.id) })),
    { id: "__new__", label: t("New watchlist"), onSelect: () => setCreating(true) },
  ];

  const activeName = activeList ? localizeDefaultName(activeList.name) : t("Watchlists");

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
        <TxSegmented value={view} onChange={next => { setView(next); setSort(null); }}
          options={[{ value: "Overview", label: t("Overview") }, { value: "Performance", label: t("Performance") }, { value: "Fundamentals", label: t("Fundamentals") }]} />
        <div className="mkb-end">
          {creating ? <>
            <div className="mkb-w-add">
              <TxInput value={draftName} onChange={e => setDraftName(e.target.value)} placeholder={t("List name")}
                onKeyDown={e => { if (e.key === "Enter") void createList(); if (e.key === "Escape") setCreating(false); }} />
            </div>
            <TxButton size="sm" variant="primary" onClick={() => void createList()}><span>{t("Create")}</span></TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => setCreating(false)}><span>{t("Cancel")}</span></TxButton>
          </> : addingSym ? <>
            <div className="mkb-w-add" ref={addBoxRef}>
              <TxInput value={symDraft} onChange={e => setSymDraft(e.target.value)} placeholder={t("Symbol (e.g. AAPL)")}
                onKeyDown={e => {
                  if (e.key === "Enter") {
                    if (suggestions.length) void addSymbol({ instrument: suggestions[0].instrument });
                    else void addSymbol();
                  }
                  if (e.key === "Escape") { setAddingSym(false); setSuggestions([]); }
                }} />
              {suggestions.length > 0 && (
                <div className="tx-menu tx-glass mkb-w-suggest" role="listbox" aria-label={t("Add instruments")}>
                  {suggestions.map(item => (
                    <div key={item.instrumentId} className="tx-menu-item" role="option"
                      onClick={() => void addSymbol({ instrument: item.instrument })}>
                      <span className="tx-menu-text">
                        <b>{item.symbol}</b>
                        <span className="mkb-num">{item.name}</span>
                      </span>
                      <span className="w">{item.venueId}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
            <TxButton size="sm" variant="primary" onClick={() => void addSymbol()}><span>{t("Add")}</span></TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => { setAddingSym(false); setSuggestions([]); }}><span>{t("Cancel")}</span></TxButton>
          </> : <>
            {activeList && <TxButton size="sm" onClick={() => { if (narrow) setOpen(false); setAddingSym(true); }}><TxIcon name="plus" /><span>{t("Add")}</span></TxButton>}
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
            <TxEmpty title={t("No watchlists yet")} action={<TxButton variant="primary" onClick={() => setCreating(true)}><TxIcon name="plus" /><span>{t("New watchlist")}</span></TxButton>} />
          ) : allRows.length === 0 ? (
            <TxEmpty title={t("Nothing in this list yet")} action={<TxButton variant="primary" onClick={() => setAddingSym(true)}><TxIcon name="plus" /><span>{t("Add instruments")}</span></TxButton>} />
          ) : (
            <QuoteTable columns={allCols} groups={groups} rowKey={rowKey} selected={activeKey} width={fixed ? totalW : null} off={halted}
              onPick={r => { setSelected(rowKey(r)); setOpen(true); }}
              sort={sort} onSort={k => setSort(nextSort(sort, k))}
              closed={closedSections}
              onToggle={section => setClosedSections(value => { const next = new Set(value); if (next.has(section)) next.delete(section); else next.add(section); return next; })} />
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
